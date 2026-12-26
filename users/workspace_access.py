from time import time

from allauth.account import app_settings as account_settings
from allauth.account.authentication import get_authentication_records
from allauth.mfa.utils import is_mfa_enabled
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.http import Http404
from django.core.exceptions import PermissionDenied
from django.db.models import BigIntegerField, Exists, OuterRef, Q
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone

from .access import active_grant, can_manage_legacy_access, can_review
from .case_numbers import ANAND, TF
from .models import Hospital, HospitalDriveConnection, HospitalInvitation, HospitalMembership, PlatformAdministrator, Visit, VisitReviewGrant


def authoritative_google_email(profile, email):
    return email.lower().endswith('@gmail.com') or bool(profile.get('hd'))


def verified_google_accounts(request):
    user = request.user
    if not user.is_authenticated or not user.is_active:
        return {}
    subject = next((record.get('uid') for record in reversed(get_authentication_records(request, user))
                    if record.get('method') == 'socialaccount' and record.get('provider') == 'google'), None)
    if not subject:
        return {}
    accounts = {}
    for account in SocialAccount.objects.filter(user=user, provider='google', uid=subject):
        profile = account.extra_data or {}
        email = profile.get('email', '')
        verified = profile.get('email_verified') is True or profile.get('verified_email') is True
        if isinstance(email, str) and verified and authoritative_google_email(profile, email):
            accounts[email.lower()] = account.uid
    return accounts


def workspace_signin_allowed(sociallogin, verified):
    profile = sociallogin.account.extra_data or {}
    emails = [email.lower() for email in verified if authoritative_google_email(profile, email)]
    if not emails:
        return False
    subject = sociallogin.account.uid
    if PlatformAdministrator.objects.filter(active=True).filter(
            Q(google_subject=subject) | Q(google_subject__isnull=True, email__in=emails)).exists():
        return True
    if HospitalInvitation.pending().filter(email__in=emails).exists():
        return True
    # Memberships belong to an established account, not a matching email string.
    if not sociallogin.is_existing or not sociallogin.user.is_active:
        return False
    return HospitalMembership.objects.filter(user=sociallogin.user, google_subject=subject,
        active=True, hospital__active=True).exists()


def already_associated(user, email, subject):
    return (
        HospitalMembership.objects.filter(active=True).filter(
            Q(user=user) | Q(google_subject=subject)).exists()
        or HospitalInvitation.pending().filter(email__iexact=email).exists()
        or PlatformAdministrator.objects.filter(active=True).filter(
            Q(google_subject=subject) | Q(email__iexact=email)).exists()
        or can_review(user) or can_manage_legacy_access(user) or active_grant(email)
    )


def active_memberships(request):
    subjects = list(verified_google_accounts(request).values())
    if not subjects:
        return HospitalMembership.objects.none()
    return HospitalMembership.objects.filter(user=request.user, google_subject__in=subjects,
        active=True, hospital__active=True)


def workspace_membership(request, hospital_id):
    member = active_memberships(request).select_related('hospital').defer('hospital__logo').filter(
        hospital_id=hospital_id).first()
    if member is None:
        raise Http404
    return member


def pending_platform_admin(request):
    accounts = verified_google_accounts(request)
    return PlatformAdministrator.objects.filter(
        active=True, google_subject__isnull=True, email__in=accounts)


def workspace_invitation_pending(email):
    email = email.lower()
    return (PlatformAdministrator.objects.filter(active=True, google_subject__isnull=True, email=email).exists()
            or HospitalInvitation.pending().filter(email=email).exists())


def is_platform_admin(request):
    return PlatformAdministrator.objects.filter(
        active=True, google_subject__in=verified_google_accounts(request).values()).exists()


def platform_status(request):
    accounts = verified_google_accounts(request)
    if not accounts:
        return None
    entries = list(PlatformAdministrator.objects.filter(active=True).filter(
        Q(google_subject__in=accounts.values()) | Q(google_subject__isnull=True, email__in=accounts)
    ).values_list('google_subject', flat=True))
    if any(entries):
        return 'active'
    return 'pending' if entries else None


def recent_admin_google_signin(request):
    accounts = verified_google_accounts(request)
    if not accounts:
        return False
    if not (PlatformAdministrator.objects.filter(active=True, google_subject__isnull=True, email__in=accounts).exists()
            or HospitalInvitation.pending().filter(email__in=accounts, role__in=(
                HospitalMembership.Role.OWNER, HospitalMembership.Role.MANAGER)).exclude(
                    hospital__workspace_type=Hospital.Type.CLINIC, role=HospitalMembership.Role.OWNER).exists()
            or active_memberships(request).filter(role__in=(
                HospitalMembership.Role.OWNER, HospitalMembership.Role.MANAGER)).exclude(
                    hospital__workspace_type=Hospital.Type.CLINIC, role=HospitalMembership.Role.OWNER).exists()):
        return False
    now = time()
    subjects = accounts.values()
    return any(entry.get('method') == 'socialaccount' and entry.get('provider') == 'google'
        and entry.get('uid') in subjects and isinstance(entry.get('at'), (float, int))
        and 0 <= now - entry['at'] < account_settings.REAUTHENTICATION_TIMEOUT
        for entry in get_authentication_records(request, request.user))


def workspace_label(memberships):
    types = {member.hospital.workspace_type for member in memberships}
    if not types:
        return 'Workspace invitations'
    if len(types) > 1:
        return 'Choose Workspace'
    return 'Clinic Workspace' if memberships[0].hospital.is_clinic else 'Hospital Workspace'


def workspace_display_role(request, *, hospital_id=None):
    accounts = verified_google_accounts(request)
    if not accounts:
        return None
    memberships = HospitalMembership.objects.filter(user=request.user, google_subject__in=accounts.values(),
        active=True, hospital__active=True)
    invitations = HospitalInvitation.pending().filter(email__in=accounts)
    if hospital_id is not None:
        memberships = memberships.filter(hospital_id=hospital_id)
        invitations = invitations.filter(hospital_id=hospital_id)
    roles = {('Clinic doctor' if role == HospitalMembership.Role.OWNER and workspace_type == Hospital.Type.CLINIC
              else HospitalMembership.Role(role).label)
             for role, workspace_type in memberships.values_list('role', 'hospital__workspace_type').distinct()}
    if len(roles) == 1:
        return next(iter(roles))
    if roles:
        return 'Hospital member'
    if invitations.exists():
        return 'Invitation pending'
    return None


def can_manage_staff(member):
    return member.role in (HospitalMembership.Role.OWNER, HospitalMembership.Role.MANAGER)


def has_workspace_mfa(request):
    return is_mfa_enabled(request.user) and any(
        entry.get('method') == 'mfa' for entry in get_authentication_records(request, request.user))


def requires_workspace_mfa(hospital, role):
    return role in (HospitalMembership.Role.OWNER, HospitalMembership.Role.MANAGER) and not (
        hospital.is_clinic and role == HospitalMembership.Role.OWNER)


def meets_workspace_mfa(request, member):
    return not requires_workspace_mfa(member.hospital, member.role) or has_workspace_mfa(request)


def platform_selected_hospital(request, hospital_id):
    if not is_platform_admin(request):
        return None
    if not has_workspace_mfa(request):
        raise PermissionDenied
    return get_object_or_404(Hospital, pk=hospital_id, active=True)


def uses_original_anand_capture(hospital):
    return (hospital.legacy_capture_location == ANAND and hospital.legacy_drive_authorized
            and settings.PHOTO_STORAGE == 'drive' and bool(settings.DRIVE_LOCATION_FOLDER_IDS.get(ANAND)))


def can_review_organization(member):
    return member.role == HospitalMembership.Role.OWNER or (can_manage_staff(member) and member.review_all)


def hospital_clinical_enabled(hospital):
    return hospital.clinical_enabled or (settings.HOSPITAL_WORKSPACES_ENABLED and not hospital.is_clinic)


def enable_ready_workspace(hospital):
    # Called while holding the hospital row lock by the owner setup flows.
    if (not hospital.clinical_enabled and hospital.active and not uses_original_anand_capture(hospital)
            and hospital.default_doctor_id
            and hospital.memberships.filter(pk=hospital.default_doctor_id, active=True,
                user__is_active=True, can_treat=True).exists()
            and hospital.drive_connections.filter(kind=HospitalDriveConnection.Kind.WORKSPACE,
                state=HospitalDriveConnection.State.CONNECTED).exists()):
        hospital.clinical_enabled = True
        hospital.save(update_fields=['clinical_enabled'])
        return True
    return False


def workspace_clinical_available(member):
    return hospital_clinical_enabled(member.hospital) or (
        (member.can_treat or can_review_organization(member)) and uses_original_anand_capture(member.hospital))


def clinical_membership(request, hospital_id):
    member = workspace_membership(request, hospital_id)
    if not workspace_clinical_available(member):
        raise Http404
    if not meets_workspace_mfa(request, member):
        raise PermissionDenied
    return member


def can_review_hospital_visits(member):
    return member.can_treat or can_review_organization(member)


def can_capture_visits(member):
    return member.active and (member.can_treat or (member.role == HospitalMembership.Role.ASSISTANT
        and member.capture_expires_at > timezone.now()))


def allowed_visits(member, *, personal=False):
    if uses_original_anand_capture(member.hospital):
        visits = Visit.objects.filter(patient__location__in=[ANAND, TF], patient__hospital__isnull=True,
                                      treating_doctor__hospital_id=member.hospital_id)
    else:
        visits = Visit.objects.filter(patient__hospital_id=member.hospital_id)
    if not personal and can_review_organization(member):
        return visits
    if not member.can_treat:
        return visits.none()
    now = timezone.now()
    shared = VisitReviewGrant.objects.alias(encounter_event=Coalesce(
        'visit__event_id', 0, output_field=BigIntegerField())).filter(
        Q(visit_id=OuterRef('pk')) | Q(visit__visit_number=OuterRef('visit_number')),
        visit__patient_id=OuterRef('patient_id'),
        encounter_event=Coalesce(OuterRef('event_id'), 0, output_field=BigIntegerField()),
        visit__treating_doctor_id=OuterRef('treating_doctor_id'), grantee=member,
        revoked_at__isnull=True, expires_at__gt=now)
    return visits.filter(Q(treating_doctor=member) | Exists(shared))


def treating_doctors(hospital):
    doctors = hospital.memberships.filter(
        active=True, user__is_active=True, hospital__active=True, can_treat=True,
    ).exclude(role=HospitalMembership.Role.ASSISTANT)
    if hospital.is_clinic:
        doctors = doctors.filter(role=HospitalMembership.Role.OWNER, pk=hospital.default_doctor_id)
    return doctors
