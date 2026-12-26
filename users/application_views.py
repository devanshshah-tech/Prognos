import base64
import binascii
from datetime import timedelta
import io
import secrets
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import qrcode
import requests
from allauth.socialaccount.models import SocialAccount
from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.crypto import constant_time_compare, salted_hmac
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .application_models import ApplicationPayment, PRICE_PAISE, WorkspaceApplication
from .models import Hospital, HospitalMembership
from .workspace_access import already_associated, authoritative_google_email, is_platform_admin, verified_google_accounts
from .workspace_views import audit, mfa_required, new_invitation


PRICE_LABELS = {plan: f'{paise // 100:,}' for plan, paise in PRICE_PAISE.items()}


class ApplicationForm(forms.ModelForm):
    class Meta:
        model = WorkspaceApplication
        fields = ('first_name', 'last_name', 'workspace_type', 'workspace_name', 'city', 'contact_number')
        labels = {'workspace_name': 'Clinic or hospital name', 'workspace_type': 'Workspace type',
                  'contact_number': 'Contact number (optional)'}


class VerificationForm(forms.Form):
    code = forms.RegexField(regex=r'^[0-9]{6}$', label='Email verification code', max_length=6,
                            widget=forms.TextInput(attrs={'inputmode': 'numeric', 'autocomplete': 'one-time-code'}))


class ManualPaymentForm(forms.Form):
    sender_name = forms.CharField(
        max_length=150,
        label='Sender name (as shown in your UPI app)',
        help_text='Used by the administrator to match your payment.',
    )
    reference = forms.CharField(
        max_length=100,
        required=False,
        label='UPI reference / UTR number (optional)',
        help_text='Helps speed up manual confirmation if available.',
    )


MAX_MANUAL_QR_BYTES = 2 * 1024 * 1024


def manual_qr_enabled():
    return bool(settings.MANUAL_UPI_QR_ENABLED)


def decode_manual_qr_image():
    raw = (settings.MANUAL_UPI_QR_IMAGE_DATA or '').strip()
    if not raw:
        return None, None
    if raw.startswith('data:'):
        try:
            header, payload = raw.split(',', 1)
        except ValueError:
            return None, None
        if ';base64' not in header:
            return None, None
        raw = payload.strip()
    try:
        data = base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return None, None
    if not data or len(data) > MAX_MANUAL_QR_BYTES:
        return None, None
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return data, 'image/png'
    if data.startswith(b'\xff\xd8\xff'):
        return data, 'image/jpeg'
    if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
        return data, 'image/webp'
    return None, None


def build_manual_upi_uri(amount_rupees=None):
    raw = (settings.MANUAL_UPI_UPI_URI or '').strip()
    if not raw:
        return ''
    parts = urlsplit(raw)
    if parts.scheme.lower() != 'upi' or parts.netloc.lower() != 'pay':
        return ''
    params = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False) if k.lower() != 'am']
    if not any(k.lower() == 'pa' and v.strip() for k, v in params):
        return ''
    if amount_rupees is not None:
        params.append(('am', f'{amount_rupees:.2f}'))
    if not any(k.lower() == 'cu' for k, _ in params):
        params.append(('cu', 'INR'))
    return urlunsplit(('upi', 'pay', '', urlencode(params), ''))


def build_manual_upi_payload(amount_rupees=None):
    raw = (settings.MANUAL_UPI_UPI_URI or '').strip()
    if not raw:
        return ''
    if raw.startswith('000201') and raw.isascii() and '\n' not in raw and '\r' not in raw and len(raw) <= 2048:
        # Preserve EMVCo / BharatQR merchant payloads verbatim so the CRC checksum stays valid.
        return raw
    return build_manual_upi_uri(amount_rupees)


def render_manual_qr_png(amount_rupees):
    payload = build_manual_upi_payload(amount_rupees)
    if not payload:
        return None
    img = qrcode.make(payload)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return buf.getvalue()


def manual_qr_configured():
    if build_manual_upi_payload():
        return True
    data, _ = decode_manual_qr_image()
    return data is not None


def require_applications_enabled():
    if not settings.WORKSPACE_APPLICATIONS_ENABLED:
        raise Http404


def applicant_identity(request):
    accounts = verified_google_accounts(request)
    if len(accounts) != 1:
        raise PermissionDenied
    return next(iter(accounts.items()))


def application_email_configured():
    return bool(settings.APPLICATION_EMAIL_API_KEY and settings.APPLICATION_EMAIL_FROM)


def send_application_email(email, subject, body):
    if not application_email_configured():
        return False
    try:
        response = requests.post('https://api.resend.com/emails', timeout=(3, 8),
            headers={'Authorization': f'Bearer {settings.APPLICATION_EMAIL_API_KEY}'},
            json={'from': settings.APPLICATION_EMAIL_FROM, 'to': [email], 'subject': subject, 'text': body},
            allow_redirects=False)
        return response.status_code in (200, 201, 202)
    except requests.RequestException:
        return False


def otp_digest(application, code):
    return salted_hmac('workspace_application_otp', f'{application.pk}:{code}', algorithm='sha256').hexdigest()


@never_cache
@require_GET
def interest(request):
    require_applications_enabled()
    if request.user.is_authenticated:
        email, subject = applicant_identity(request)
        if already_associated(request.user, email, subject):
            return render(request, 'applications/associated.html', status=403)
    return render(request, 'applications/interest.html', {'prices': PRICE_LABELS,
                                                         'email_configured': application_email_configured(),
                                                         'manual_qr_enabled': manual_qr_enabled()})


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def applications(request):
    require_applications_enabled()
    email, subject = applicant_identity(request)
    if already_associated(request.user, email, subject):
        return render(request, 'applications/associated.html', status=403)
    records = WorkspaceApplication.objects.filter(user=request.user, google_subject=subject, email=email).order_by('-created_at')
    existing = records.filter(approved_invitation__isnull=True).first()
    if existing:
        return redirect('workspace_application', application_id=existing.pk)
    profile = SocialAccount.objects.get(user=request.user, provider='google', uid=subject).extra_data or {}
    form = ApplicationForm(request.POST if request.method == 'POST' else None, initial={
        'first_name': request.user.first_name or profile.get('given_name', ''),
        'last_name': request.user.last_name or profile.get('family_name', '')})
    if form.is_valid():
        try:
            with transaction.atomic():
                application = form.save(commit=False)
                application.user = request.user
                application.google_subject = subject
                application.email = email
                application.amount_paise = PRICE_PAISE[application.workspace_type]
                application.save()
                audit(request, 'workspace_application_created', object_id=application.pk)
        except IntegrityError:
            application = records.filter(approved_invitation__isnull=True).first()
            if application is None:
                form.add_error(None, 'An application for this Google identity already exists. Contact support if your email has changed.')
            else:
                return redirect('workspace_application', application_id=application.pk)
        else:
            return redirect('workspace_application', application_id=application.pk)
    return render(request, 'applications/list.html', {'form': form, 'applications': records, 'email': email, 'prices': PRICE_LABELS,
                                                     'display_role': 'Applicant'})


def send_verification(request, application):
    now = timezone.now()
    if not application_email_configured():
        messages.error(request, 'Email verification is temporarily unavailable.')
        return None
    if application.otp_sent_at and now - application.otp_sent_at < timedelta(minutes=1):
        messages.error(request, 'Wait one minute before requesting another code.')
        return None
    if not application.otp_window_start or now - application.otp_window_start >= timedelta(days=1):
        application.otp_window_start = now
        application.otp_send_count = 0
    if application.otp_send_count >= 5:
        messages.error(request, 'The daily verification code limit has been reached. Try again tomorrow.')
        return None
    code = f'{secrets.randbelow(1000000):06d}'
    application.otp_digest = otp_digest(application, code)
    application.otp_expires_at = now + timedelta(minutes=5)
    application.otp_sent_at = now
    application.otp_attempts = 0
    application.otp_send_count += 1
    application.save(update_fields=['otp_digest', 'otp_expires_at', 'otp_sent_at', 'otp_attempts',
                                    'otp_window_start', 'otp_send_count'])
    return code


def verify_code(request, application, code):
    now = timezone.now()
    if (not application.otp_digest or not application.otp_expires_at or application.otp_expires_at <= now
            or application.otp_attempts >= 5):
        messages.error(request, 'Request a new verification code.')
        return
    if not constant_time_compare(application.otp_digest, otp_digest(application, code)):
        application.otp_attempts += 1
        application.save(update_fields=['otp_attempts'])
        messages.error(request, 'The code is incorrect. Request a new code after five incorrect attempts.')
        return
    application.email_verified_at = now
    application.otp_digest = ''
    application.otp_expires_at = None
    application.save(update_fields=['email_verified_at', 'otp_digest', 'otp_expires_at'])
    audit(request, 'workspace_application_email_verified', object_id=application.pk)
    messages.success(request, 'Your email address is verified.')


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def application_detail(request, application_id):
    require_applications_enabled()
    email, subject = applicant_identity(request)
    records = WorkspaceApplication.objects.filter(user=request.user, google_subject=subject, email=email)
    form = VerificationForm()
    application = get_object_or_404(records, pk=application_id)
    if not application.approved_invitation_id and already_associated(request.user, email, subject):
        return render(request, 'applications/associated.html', status=403)
    edit_form = ApplicationForm(instance=application) if not (application.email_verified_at or application.manual_payment_verified) else None
    manual_form = ManualPaymentForm(initial={
        'sender_name': application.manual_payment_sender_name,
        'reference': application.manual_payment_reference,
    })
    qr_enabled = manual_qr_enabled()
    qr_configured = qr_enabled and manual_qr_configured()
    payee_name = (settings.MANUAL_UPI_PAYEE_NAME or '').strip()

    def render_detail():
        return render(request, 'applications/detail.html', {
            'application': application,
            'form': form,
            'edit_form': edit_form,
            'manual_form': manual_form,
            'manual_qr_enabled': qr_enabled,
            'manual_qr_configured': qr_configured,
            'manual_payee_name': payee_name,
            'display_role': 'Applicant',
            'email_configured': application_email_configured(),
        })

    if request.method == 'POST':
        code_to_send = None
        with transaction.atomic():
            application = get_object_or_404(records.select_for_update(), pk=application_id)
            if application.approved_invitation_id:
                return redirect('workspace_application', application_id=application_id)
            action = request.POST.get('action')
            if action == 'submit_manual_payment':
                if not qr_enabled:
                    return HttpResponseBadRequest('Manual QR payment is not enabled.')
                if application.manual_payment_verified:
                    messages.info(request, 'Your payment has already been verified.')
                    return redirect('workspace_application', application_id=application_id)
                manual_form = ManualPaymentForm(request.POST)
                if not manual_form.is_valid():
                    return render_detail()
                application.manual_payment_sender_name = manual_form.cleaned_data['sender_name'].strip()
                application.manual_payment_reference = manual_form.cleaned_data['reference'].strip()
                application.manual_payment_submitted_at = timezone.now()
                application.save(update_fields=[
                    'manual_payment_sender_name',
                    'manual_payment_reference',
                    'manual_payment_submitted_at',
                ])
                audit(request, 'workspace_application_manual_payment_submitted', object_id=application.pk)
                messages.success(request, 'Payment details submitted. A platform administrator will verify receipt.')
                return redirect('workspace_application', application_id=application_id)
            if application.email_verified_at:
                return redirect('workspace_application', application_id=application_id)
            if action == 'edit':
                if application.manual_payment_verified:
                    return HttpResponseBadRequest('Application details cannot be changed after payment verification.')
                original_workspace_type = application.workspace_type
                edit_form = ApplicationForm(request.POST, instance=application)
                if not edit_form.is_valid():
                    return render_detail()
                if application.manual_payment_submitted_at and edit_form.cleaned_data['workspace_type'] != original_workspace_type:
                    edit_form.add_error(
                        'workspace_type',
                        'The plan type cannot be changed after submitting payment details. Contact the helpline if you paid for a different plan.',
                    )
                    return render_detail()
                application = edit_form.save(commit=False)
                application.amount_paise = PRICE_PAISE[application.workspace_type]
                application.save(update_fields=[*edit_form.fields, 'amount_paise'])
                audit(request, 'workspace_application_updated', object_id=application.pk)
                messages.success(request, 'Application details updated.')
            elif action == 'send':
                code_to_send = send_verification(request, application)
            elif action == 'verify':
                form = VerificationForm(request.POST)
                if form.is_valid():
                    verify_code(request, application, form.cleaned_data['code'])
                else:
                    return render_detail()
            else:
                return HttpResponseBadRequest('Unknown application action.')
        if code_to_send is not None:
            if send_application_email(email, 'PROGNOS email verification',
                    f'Your PROGNOS verification code is {code_to_send}. It expires in five minutes.'):
                messages.success(request, 'A verification code has been sent to your Google email address.')
            else:
                messages.error(request, 'We could not confirm email delivery. Try requesting another code in one minute.')
        return redirect('workspace_application', application_id=application_id)
    return render_detail()


@login_required
@never_cache
@require_GET
def application_payment_qr(request, application_id):
    require_applications_enabled()
    if not manual_qr_enabled():
        raise Http404
    if is_platform_admin(request):
        if response := mfa_required(request):
            return response
        application = get_object_or_404(WorkspaceApplication, pk=application_id)
    else:
        email, subject = applicant_identity(request)
        application = get_object_or_404(
            WorkspaceApplication,
            pk=application_id,
            user=request.user,
            google_subject=subject,
            email=email,
        )
        if not application.approved_invitation_id and already_associated(request.user, email, subject):
            raise PermissionDenied
    generated = render_manual_qr_png(application.amount_rupees)
    if generated is not None:
        data, content_type = generated, 'image/png'
    else:
        data, content_type = decode_manual_qr_image()
    if data is None:
        raise Http404
    response = HttpResponse(data, content_type=content_type)
    response['Cache-Control'] = 'no-store'
    response['X-Content-Type-Options'] = 'nosniff'
    return response


@login_required
@never_cache
@require_GET
def platform_applications(request):
    require_applications_enabled()
    if not is_platform_admin(request):
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    records = WorkspaceApplication.objects.select_related(
        'payment', 'approved_invitation__hospital', 'manual_payment_verified_by'
    ).defer('approved_invitation__hospital__logo').order_by('-created_at')
    return render(request, 'applications/platform.html', {
        'applications': records,
        'manual_qr_enabled': manual_qr_enabled(),
    })


@login_required
@require_POST
def verify_manual_application_payment(request, application_id):
    require_applications_enabled()
    if not manual_qr_enabled():
        raise Http404
    if not is_platform_admin(request):
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    if request.POST.get('confirm_receipt') != str(application_id):
        return HttpResponseBadRequest('Confirm that the payment was received before verifying.')
    with transaction.atomic():
        application = get_object_or_404(WorkspaceApplication.objects.select_for_update(), pk=application_id)
        if application.approved_invitation_id or application.manual_payment_verified:
            return redirect('platform_applications')
        if not application.manual_payment_submitted_at or not application.manual_payment_sender_name:
            return HttpResponseBadRequest('No manual payment submission is waiting for verification.')
        application.manual_payment_verified_at = timezone.now()
        application.manual_payment_verified_by = request.user
        application.save(update_fields=['manual_payment_verified_at', 'manual_payment_verified_by'])
        audit(request, 'workspace_application_manual_payment_verified', object_id=application.pk)
    messages.success(request, 'Manual payment verified. You can now grant access.')
    return redirect('platform_applications')


@login_required
@require_POST
def reset_manual_application_payment(request, application_id):
    require_applications_enabled()
    if not manual_qr_enabled():
        raise Http404
    if not is_platform_admin(request):
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    with transaction.atomic():
        application = get_object_or_404(WorkspaceApplication.objects.select_for_update(), pk=application_id)
        if application.approved_invitation_id or application.manual_payment_verified:
            return redirect('platform_applications')
        if not application.manual_payment_submitted_at:
            return redirect('platform_applications')
        application.manual_payment_submitted_at = None
        application.save(update_fields=['manual_payment_submitted_at'])
        audit(request, 'workspace_application_manual_payment_rejected', object_id=application.pk)
    messages.info(request, 'Payment submission cleared. Ask the applicant to verify and resubmit their sender details.')
    return redirect('platform_applications')


@login_required
@require_POST
def grant_application_access(request, application_id):
    require_applications_enabled()
    if not is_platform_admin(request):
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    with transaction.atomic():
        application = get_object_or_404(WorkspaceApplication.objects.select_for_update().select_related('user'), pk=application_id)
        if application.approved_invitation_id:
            return redirect('platform_applications')
        payment = ApplicationPayment.objects.select_for_update().filter(application=application).first()
        provider_ok = bool(application.email_verified_at and payment and payment.live_mode and not payment.refunded_at
                           and payment.currency == 'INR' and payment.amount_paise == application.amount_paise)
        manual_ok = bool(manual_qr_enabled() and application.manual_payment_verified)
        if not (provider_ok or manual_ok):
            return HttpResponseBadRequest('A verified payment is required.')
        account = SocialAccount.objects.filter(user=application.user, provider='google', uid=application.google_subject).first()
        profile = (account.extra_data or {}) if account else {}
        if not (application.user.is_active and isinstance(profile.get('email'), str)
                and profile['email'].lower() == application.email
                and authoritative_google_email(profile, application.email)
                and (profile.get('email_verified') is True or profile.get('verified_email') is True)):
            return HttpResponseBadRequest('The applicant Google identity must be reviewed first.')
        if already_associated(application.user, application.email, application.google_subject):
            return HttpResponseBadRequest('This Google account already has access or an invitation. Use a different account.')
        hospital = Hospital.objects.create(name=application.workspace_name, workspace_type=application.workspace_type)
        application.approved_invitation = new_invitation(hospital, application.email, HospitalMembership.Role.OWNER)
        application.approved_at = timezone.now()
        application.save(update_fields=['approved_invitation', 'approved_at'])
        audit(request, 'workspace_application_approved', hospital, application.pk)
    if not send_application_email(application.email, 'PROGNOS workspace approved',
            'Your PROGNOS workspace application has been approved. Sign in at https://prognos.sureshots.in/ to accept your invitation.'):
        messages.warning(request, 'Access granted. Approval email delivery could not be confirmed.')
    else:
        messages.success(request, 'Access granted and approval email sent.')
    return redirect('platform_applications')
