from datetime import timedelta
from hashlib import sha256
from io import BytesIO
import secrets

from cryptography.fernet import InvalidToken
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request
from google.oauth2 import id_token
from oauthlib.oauth2 import OAuth2Error
from PIL import Image
from requests import RequestException

from .drive_storage import DriveStorageError
from .models import Hospital, HospitalDriveAttempt, HospitalDriveConnection, Photo
from .workspace_access import has_workspace_mfa, uses_original_anand_capture, verified_google_accounts
from .workspace_drive import (
    DRIVE_ACTIVATION_SCOPE, configured, credential_cipher, encrypt_credentials, oauth_flow, verify_drive,
)
from .workspace_views import audit, mfa_required, staff_member


def session_hash(request):
    if request.session.session_key is None:
        raise PermissionDenied
    return sha256(request.session.session_key.encode()).hexdigest()


@login_required
@require_GET
def hospital_drive_settings(request, hospital_id):
    owner = staff_member(request, hospital_id, owner_only=True)
    if response := mfa_required(request):
        return response
    connection = owner.hospital.drive_connections.defer('credential').first()
    return render(request, 'workspaces/drive.html', {
        'hospital': owner.hospital,
        'connection': connection,
        'uses_original_storage': uses_original_anand_capture(owner.hospital),
        'original_storage_email': settings.DRIVE_STORAGE_OWNER_EMAIL if owner.hospital.legacy_drive_authorized else '',
        'drive_configured': configured(),
        'can_reconnect': bool(connection and connection.google_subject == owner.google_subject),
    })


@login_required
@require_POST
def begin_drive_connection(request, hospital_id):
    owner = staff_member(request, hospital_id, owner_only=True)
    if response := mfa_required(request):
        return response
    if not configured():
        raise Http404
    (email, subject), = verified_google_accounts(request).items()
    previous = owner.hospital.drive_connections.defer('credential').first()
    if previous and previous.google_subject != subject:
        messages.error(request, 'The original storage owner must reconnect this Google account.')
        return redirect('hospital_drive_settings', hospital_id=hospital_id)
    if HospitalDriveConnection.objects.filter(google_subject=subject).exclude(hospital_id=hospital_id).exists():
        messages.error(request, 'Choose a separate hospital-controlled Google account for this workspace.')
        return redirect('hospital_drive_settings', hospital_id=hospital_id)
    state, verifier, nonce = secrets.token_urlsafe(32), secrets.token_urlsafe(64), secrets.token_urlsafe(32)
    digest = session_hash(request)
    HospitalDriveAttempt.objects.filter(expires_at__lte=timezone.now()).delete()
    HospitalDriveAttempt.objects.create(
        state_hash=sha256(state.encode()).hexdigest(), hospital=owner.hospital, actor=request.user,
        session_hash=digest, expected_email=email, expected_subject=subject, nonce=nonce,
        encrypted_verifier=credential_cipher().encrypt(verifier.encode()),
        connection_version=previous.version if previous else 0, expires_at=timezone.now() + timedelta(minutes=10),
    )
    url, _ = oauth_flow(state=state, verifier=verifier).authorization_url(
        access_type='offline', prompt='consent select_account', state=state, nonce=nonce, login_hint=email)
    return redirect(url)


def consume_attempt(request, state):
    if not 32 <= len(state) <= 64 or not has_workspace_mfa(request):
        raise PermissionDenied
    with transaction.atomic():
        attempt = get_object_or_404(HospitalDriveAttempt.objects.select_for_update(),
            state_hash=sha256(state.encode()).hexdigest(), actor=request.user, session_hash=session_hash(request),
            expires_at__gt=timezone.now(), consumed_at__isnull=True)
        owner = staff_member(request, attempt.hospital_id, owner_only=True)
        if verified_google_accounts(request).get(attempt.expected_email) != attempt.expected_subject:
            raise PermissionDenied
        attempt.consumed_at = timezone.now()
        attempt.save(update_fields=['consumed_at'])
        return attempt, owner


def verified_credentials(attempt, state, code):
    if not code or len(code) > 4096:
        raise ValueError
    verifier = credential_cipher().decrypt(bytes(attempt.encrypted_verifier)).decode()
    flow = oauth_flow(state=state, verifier=verifier)
    flow.fetch_token(code=code, timeout=(8, 20))
    credentials = flow.credentials
    if not credentials.id_token or not credentials.refresh_token:
        raise ValueError
    if DRIVE_ACTIVATION_SCOPE not in (credentials.granted_scopes or ()):
        raise ValueError
    identity = id_token.verify_oauth2_token(
        credentials.id_token, Request(), audience=settings.HOSPITAL_DRIVE_CLIENT_ID)
    if (identity.get('email_verified') is not True or identity.get('sub') != attempt.expected_subject
            or identity.get('email', '').lower() != attempt.expected_email or identity.get('nonce') != attempt.nonce):
        raise PermissionDenied
    return credentials


def activate_drive(request, attempt, credentials):
    with transaction.atomic():
        hospital = get_object_or_404(Hospital.objects.select_for_update(), pk=attempt.hospital_id, active=True)
        staff_member(request, hospital.pk, owner_only=True)
        if not has_workspace_mfa(request):
            raise PermissionDenied
        existing = HospitalDriveConnection.objects.select_for_update().filter(hospital=hospital).first()
        if (existing.version if existing else 0) != attempt.connection_version:
            raise ValueError('The connection changed while authorization was in progress.')
        if HospitalDriveConnection.objects.filter(google_subject=attempt.expected_subject).exclude(hospital=hospital).exists():
            raise ValueError('The Google account belongs to another hospital connection.')
        connection = existing or HospitalDriveConnection(
            hospital=hospital, google_subject=attempt.expected_subject, owner_email=attempt.expected_email)
        known = (Photo.objects.filter(drive_connection=connection, visit__patient__hospital=hospital)
                 .values_list('image', flat=True).first()) if existing else None
        with BytesIO() as output:
            Image.new('RGB', (8, 8), '#eee').save(output, format='JPEG')
            verify_drive(connection, credentials, known, output.getvalue())
        connection.owner_email = attempt.expected_email
        connection.credential = encrypt_credentials(connection, credentials)
        connection.version = attempt.connection_version + 1
        connection.state = HospitalDriveConnection.State.CONNECTED
        connection.save()
        audit(request, 'hospital_drive_connected', hospital, connection.pk)


@login_required
@require_GET
def hospital_drive_callback(request):
    if not configured():
        raise Http404
    state = request.GET.get('state', '')
    attempt, owner = consume_attempt(request, state)
    if request.GET.get('error'):
        messages.info(request, 'Google Drive setup was canceled or denied. You can try again.')
    else:
        try:
            credentials = verified_credentials(attempt, state, request.GET.get('code'))
            activate_drive(request, attempt, credentials)
        except PermissionDenied:
            messages.error(request, 'Use the expected hospital Google account and try again.')
        except (DriveStorageError, GoogleAuthError, OAuth2Error, RequestException, ValueError, InvalidToken, IntegrityError):
            messages.error(request, 'Google Drive could not be verified. Check your Google account and try again.')
        else:
            messages.success(request, 'The hospital’s Google Drive connection is ready.')
    response = redirect('hospital_drive_settings', hospital_id=owner.hospital_id)
    response['Referrer-Policy'] = 'no-referrer'
    return response
