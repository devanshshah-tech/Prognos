from contextlib import nullcontext
from uuid import UUID

from allauth.mfa.utils import is_mfa_enabled
from allauth.socialaccount.models import SocialAccount
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.http import Http404, HttpResponse, HttpResponseBadRequest
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import (
    AssistantAccess, AuditEvent, Hospital, HospitalDriveAttempt, HospitalDriveConnection, HospitalInvitation,
    HospitalMembership, Patient, PlatformAdministrator, Visit, VisitReviewGrant,
)
from .workspace_access import (
    active_memberships, allowed_visits, can_manage_staff, can_review_hospital_visits, can_capture_visits, clinical_membership,
    enable_ready_workspace, has_workspace_mfa, hospital_clinical_enabled, is_platform_admin, meets_workspace_mfa,
    pending_platform_admin, platform_selected_hospital, recent_admin_google_signin, verified_google_accounts,
    requires_workspace_mfa, workspace_clinical_available, workspace_label, workspace_membership,
)
from .workspace_forms import (
    CreateHospitalForm, EventForm, HospitalSettingsForm, InvitationForm, MembershipForm,
    OwnerInvitationForm, PlatformInvitationForm, VisitShareForm,
)
from .workspace_models import invitation_expiry
from .case_numbers import ANAND


ROLES = HospitalMembership.Role
ADMIN_ROLES = (ROLES.OWNER, ROLES.MANAGER)


def audit(request, action, hospital=None, object_id='', *, details=None):
    AuditEvent.objects.create(actor=request.user, hospital=hospital, action=action, object_id=str(object_id),
                              details=details or {})


def mfa_required(request, *, member=None):
    verified = meets_workspace_mfa(request, member) if member is not None else has_workspace_mfa(request)
    if not verified:
        return render(request, 'workspaces/mfa_required.html',
                      {'authenticator_active': is_mfa_enabled(request.user),
                       'can_setup_authenticator': recent_admin_google_signin(request)}, status=403)
    return None


def staff_member(request, hospital_id, *, owner_only=False, check_mfa=False):
    member = workspace_membership(request, hospital_id)
    if not can_manage_staff(member) or (owner_only and member.role != ROLES.OWNER):
        raise PermissionDenied
    if check_mfa and not meets_workspace_mfa(request, member):
        raise PermissionDenied
    return member


def render_form(request, title, form, hospital=None, submit='Save'):
    return render(request, 'workspaces/form.html', {
        'title': title, 'form': form, 'hospital': hospital, 'submit': submit,
    })


def new_invitation(hospital, email, role):
    return HospitalInvitation.objects.update_or_create(
        hospital=hospital, email=email.strip().lower(), accepted_by__isnull=True, revoked_at__isnull=True,
        defaults={'role': role, 'expires_at': invitation_expiry()},
    )[0]


@login_required
@require_GET
def workspace_list(request):
    accounts = verified_google_accounts(request)
    memberships = list(active_memberships(request).select_related('hospital').defer('hospital__logo').order_by('hospital__name'))
    invitations = list(HospitalInvitation.pending().filter(email__in=accounts).select_related('hospital').defer('hospital__logo'))
    platform_admin = is_platform_admin(request)
    platform_enrollment = pending_platform_admin(request).exists()
    if (len(memberships) == 1 and can_manage_staff(memberships[0]) and not invitations
            and not platform_admin and not platform_enrollment):
        return redirect('hospital_home', hospital_id=memberships[0].hospital_id)
    return render(request, 'workspaces/directory.html', {
        'workspace_label': workspace_label(memberships),
        'memberships': memberships,
        'invitations': invitations,
        'platform_admin': platform_admin,
        'platform_enrollment': platform_enrollment,
    })


@login_required
@require_http_methods(['GET', 'POST'])
def enroll_platform_admin(request):
    if not pending_platform_admin(request).exists():
        raise Http404
    mfa_verified = has_workspace_mfa(request)
    if request.method == 'GET' or not mfa_verified:
        return render(request, 'workspaces/platform_enrollment.html', {
            'authenticator_active': is_mfa_enabled(request.user),
            'mfa_verified': mfa_verified,
            'recent_google_signin': recent_admin_google_signin(request),
        }, status=403 if request.method == 'POST' else 200)
    accounts = verified_google_accounts(request)
    with transaction.atomic():
        entry = get_object_or_404(pending_platform_admin(request).select_for_update())
        entry.google_subject = accounts[entry.email]
        entry.save(update_fields=['google_subject'])
        audit(request, 'platform_admin_enrolled', object_id=entry.pk)
    return redirect('platform_administrators')


@login_required
@require_http_methods(['GET', 'POST'])
def platform_administrators(request):
    subjects = verified_google_accounts(request).values()
    acting_id = PlatformAdministrator.objects.filter(active=True, google_subject__in=subjects).values_list(
        'pk', flat=True).first()
    if acting_id is None:
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    form = PlatformInvitationForm(request.POST if request.method == 'POST' else None)
    if form.is_valid():
        with transaction.atomic():
            entry, _ = PlatformAdministrator.objects.select_for_update().get_or_create(
                email=form.cleaned_data['email'])
            if entry.google_subject is not None:
                form.add_error('email', 'This account already has active platform administrator access.'
                               if entry.active else 'Platform administrator access for this account was revoked.')
            else:
                if not entry.active:
                    entry.active = True
                    entry.save(update_fields=['active'])
                audit(request, 'platform_admin_invited', object_id=entry.pk)
                messages.success(request, 'Invitation saved. Ask the recipient to sign in with the invited Google account.')
                return redirect('platform_administrators')
    return render(request, 'workspaces/platform_administrators.html', {
        'form': form, 'administrators': PlatformAdministrator.objects.order_by('-active', 'email'),
        'acting_id': acting_id,
    })


@login_required
@require_POST
def revoke_platform_invitation(request, invitation_id):
    if not is_platform_admin(request):
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    with transaction.atomic():
        entry = get_object_or_404(PlatformAdministrator.objects.select_for_update(),
                                  pk=invitation_id, active=True, google_subject__isnull=True)
        entry.active = False
        entry.save(update_fields=['active'])
        audit(request, 'platform_admin_invitation_revoked', object_id=entry.pk)
    return redirect('platform_administrators')


@login_required
@require_http_methods(['GET', 'POST'])
@transaction.atomic
def revoke_platform_administrator(request, administrator_id):
    subjects = verified_google_accounts(request).values()
    enrolled = PlatformAdministrator.objects.filter(active=True, google_subject__isnull=False)
    if request.method == 'POST':
        # Lock both records in the same order so simultaneous revocations
        # cannot remove the authority of both acting administrators.
        enrolled = enrolled.select_for_update()
    entries = {entry.pk: entry for entry in enrolled.filter(
        Q(pk=administrator_id) | Q(google_subject__in=subjects)).order_by('pk')}
    if not any(entry.google_subject in subjects for entry in entries.values()):
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    target = entries.get(administrator_id)
    if target is None:
        raise Http404
    if target.google_subject in subjects:
        raise PermissionDenied
    if request.method == 'GET':
        return render(request, 'workspaces/platform_revoke.html', {'target': target})
    target.active = False
    target.save(update_fields=['active'])
    audit(request, 'platform_admin_revoked', object_id=target.pk)
    messages.success(request, 'Platform administrator access revoked.')
    return redirect('platform_administrators')


@login_required
@require_POST
def accept_hospital_invitation(request, invitation_id):
    accounts = verified_google_accounts(request)
    with transaction.atomic():
        matching = HospitalInvitation.pending().filter(pk=invitation_id, email__in=accounts)
        initial = get_object_or_404(matching)
        hospital = get_object_or_404(Hospital.objects.select_for_update(), pk=initial.hospital_id, active=True)
        invite = get_object_or_404(matching.select_for_update(of=('self',)))
        subject = accounts[invite.email]
        application = getattr(invite, 'application', None)
        if application and application.google_subject != subject:
            raise PermissionDenied
        if requires_workspace_mfa(hospital, invite.role) and (response := mfa_required(request)):
            return response
        if hospital.is_clinic and (invite.role not in (ROLES.OWNER, ROLES.ASSISTANT) or
                (invite.role == ROLES.OWNER and hospital.memberships.filter(role=ROLES.OWNER).exclude(user=request.user).exists())):
            return render(request, 'workspaces/invite_conflict.html', {
                'message': 'This clinic supports one treating doctor. Ask the platform administrator to review the invitation.',
            }, status=409)
        clinical_name = ''
        if invite.role == ROLES.DOCTOR or (hospital.is_clinic and invite.role == ROLES.OWNER):
            profile = SocialAccount.objects.get(user=request.user, provider='google', uid=subject).extra_data or {}
            names = (profile.get('given_name'), profile.get('family_name'))
            clinical_name = ' '.join(name.strip() for name in names if isinstance(name, str) and name.strip())[:150]
        member, created = HospitalMembership.objects.get_or_create(hospital=hospital, user=request.user,
            defaults={'role': invite.role, 'google_subject': subject, 'clinical_name': clinical_name,
                      'can_treat': invite.role in (ROLES.DOCTOR, ROLES.OWNER), 'assistant_batch': invite.assistant_batch})
        if not created:
            if not member.active or member.google_subject != subject:
                return render(request, 'workspaces/invite_conflict.html', {
                    'message': 'Your existing membership must be restored by an authorized administrator.',
                }, status=409)
            if member.role in ADMIN_ROLES and invite.role == ROLES.DOCTOR:
                if response := mfa_required(request, member=member):
                    return response
                invite.revoked_at = timezone.now()
                invite.save(update_fields=['revoked_at'])
                audit(request, 'hospital_redundant_doctor_invitation_removed', hospital, invite.pk)
                messages.info(request, 'You already have an administrator membership. Set yourself as the default treating doctor to use your clinical tools.'
                    if member.role == ROLES.OWNER else
                    'You already have an access manager membership. Your hospital administrator can enable treating access.')
                return redirect('index')
            if member.role != invite.role:
                return render(request, 'workspaces/invite_conflict.html', {
                    'message': 'You already have a different role in this hospital. Ask your hospital administrator to revoke the redundant invitation.',
                }, status=409)
        invite.accepted_by = request.user
        invite.save(update_fields=['accepted_by'])
        if hospital.is_clinic and member.role == ROLES.OWNER:
            hospital.default_doctor = member
            hospital.save(update_fields=['default_doctor'])
            enable_ready_workspace(hospital)
        audit(request, 'hospital_invitation_accepted', hospital, member.pk)
    if can_manage_staff(member):
        return redirect('index')
    return redirect('hospital_home', hospital_id=hospital.pk)


@login_required
@require_http_methods(['GET', 'POST'])
def platform_hospitals(request):
    if not is_platform_admin(request):
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    form = CreateHospitalForm(request.POST if request.method == 'POST' else None)
    if form.is_valid():
        owner_email = form.cleaned_data['owner_email'].strip().lower()
        if HospitalDriveConnection.objects.filter(owner_email__iexact=owner_email).exists():
            form.add_error('owner_email', 'This Google account already stores photos for another workspace. Choose a separate Google account.')
        else:
            with transaction.atomic():
                hospital = form.save()
                invite = new_invitation(hospital, owner_email, ROLES.OWNER)
                audit(request, 'hospital_created', hospital, hospital.pk)
                audit(request, 'hospital_invitation_created', hospital, invite.pk)
            return redirect('platform_hospitals')
    return render(request, 'workspaces/platform.html', {'form': form,
        'hospitals': Hospital.objects.defer('logo').order_by('name')})


def platform_member_groups(hospital):
    now = timezone.now()
    members = list(hospital.memberships.select_related('user').order_by('user__email'))
    invitations = list(hospital.invitations.filter(accepted_by__isnull=True).order_by('email'))
    groups = []
    for label, roles in (
        ('Clinic doctor' if hospital.is_clinic else 'Hospital administrators and access managers', ADMIN_ROLES),
        ('Doctors', (ROLES.DOCTOR,)),
        ('Assistants', (ROLES.ASSISTANT,)),
    ):
        rows = []
        for member in members:
            if member.role not in roles:
                continue
            expires = member.capture_expires_at if member.role == ROLES.ASSISTANT else None
            status = 'Closed' if hospital.deleted_at else (
                'Suspended' if not member.active or not member.user.is_active else (
                    'Expired' if expires and expires <= now else 'Active'))
            rows.append({'name': member.user.get_full_name() or member.clinical_name,
                         'email': member.user.email, 'role': member.role_label,
                         'status': status, 'expires': expires})
        for invite in invitations:
            if invite.role not in roles:
                continue
            status = 'Revoked' if invite.revoked_at else 'Expired' if invite.expires_at <= now else 'Invited'
            rows.append({'email': invite.email, 'role': invite.role_label,
                         'status': status, 'expires': invite.expires_at,
                         'invitation_id': invite.pk if not invite.revoked_at and invite.expires_at > now and invite.role != ROLES.OWNER else None})
        if ROLES.ASSISTANT in roles and hospital.legacy_capture_location == ANAND:
            for grant in AssistantAccess.objects.order_by('email'):
                status = ('Revoked' if grant.revoked else 'Expired' if grant.expires_at <= now
                          else 'Scheduled' if grant.starts_at > now else 'Active')
                rows.append({'email': grant.email, 'role': 'Assistant (original capture grant)',
                             'status': status, 'expires': grant.expires_at})
        groups.append({'label': label, 'rows': rows})
    return groups


@login_required
@require_http_methods(['GET', 'POST'])
def platform_hospital_access(request, hospital_id):
    if not is_platform_admin(request):
        raise PermissionDenied
    if response := mfa_required(request):
        return response
    hospital = get_object_or_404(Hospital.objects.defer('logo'), pk=hospital_id)
    action = request.POST.get('action') if request.method == 'POST' else None
    form = OwnerInvitationForm(request.POST if action == 'invite' else None)
    if hospital.is_clinic:
        form.fields['owner_email'].label = 'Clinic doctor Google email'
    if request.method == 'POST':
        with transaction.atomic():
            hospital = get_object_or_404(Hospital.objects.select_for_update().defer('logo'), pk=hospital_id)
            if hospital.deleted_at:
                return HttpResponseBadRequest('This workspace has been deleted.')
            if action in ('suspend', 'reactivate'):
                active = action == 'reactivate'
                if hospital.active != active:
                    hospital.active = active
                    hospital.save(update_fields=['active'])
                    audit(request, 'hospital_status_changed', hospital, hospital.pk,
                          details={'active': active})
                return redirect('platform_hospitals')
            if action == 'delete':
                if hospital.active or request.POST.get('confirm_delete') != str(hospital.pk):
                    return HttpResponseBadRequest('Suspend the workspace and confirm deletion first.')
                now = timezone.now()
                hospital.deleted_at = now
                hospital.save(update_fields=['deleted_at'])
                hospital.invitations.filter(accepted_by__isnull=True, revoked_at__isnull=True).update(revoked_at=now)
                hospital.memberships.filter(active=True).update(active=False)
                HospitalDriveAttempt.objects.filter(hospital=hospital, consumed_at__isnull=True).update(consumed_at=now)
                if not Patient.objects.filter(hospital=hospital).exists() and not Visit.objects.filter(patient__hospital=hospital).exists():
                    hospital.drive_connections.all().delete()
                audit(request, 'hospital_deleted', hospital, hospital.pk)
                messages.success(request, 'Workspace deleted. Existing records and photographs have been retained.')
                return redirect('platform_hospitals')
            if not hospital.active:
                return HttpResponseBadRequest('Reactivate the workspace before managing administrators.')
            if action == 'upgrade':
                if not hospital.is_clinic or request.POST.get('confirm_upgrade') != str(hospital.pk):
                    return HttpResponseBadRequest('Confirm the clinic upgrade first.')
                hospital.workspace_type = Hospital.Type.HOSPITAL
                hospital.save(update_fields=['workspace_type'])
                audit(request, 'clinic_upgraded_to_hospital', hospital, hospital.pk)
                messages.success(request, 'Clinic upgraded to hospital. Existing records and access have been retained.')
                return redirect('platform_hospital_access', hospital_id=hospital_id)
            if action == 'invite' and form.is_valid():
                email = form.cleaned_data['owner_email'].strip().lower()
                if hospital.is_clinic and (hospital.memberships.filter(role=ROLES.OWNER).exists() or
                        HospitalInvitation.pending().filter(hospital=hospital, role=ROLES.OWNER).exclude(email=email).exists()):
                    form.add_error('owner_email', 'A clinic supports one doctor. Revoke the pending invitation or upgrade the clinic to a hospital to add another doctor.')
                elif hospital.memberships.filter(user__email__iexact=email).exists():
                    form.add_error('owner_email', 'This account already has a membership. Manage its existing access.')
                elif hospital.invitations.filter(email__iexact=email, accepted_by__isnull=True,
                        revoked_at__isnull=True).exclude(role=ROLES.OWNER).exists():
                    form.add_error('owner_email', 'This account already has an invitation for a different role.')
                elif HospitalDriveConnection.objects.filter(owner_email__iexact=email).exclude(hospital=hospital).exists():
                    form.add_error('owner_email', 'This Google account already stores photos for another workspace. Choose a separate Google account.')
                else:
                    invite = new_invitation(hospital, email, ROLES.OWNER)
                    audit(request, 'hospital_owner_invited', hospital, invite.pk)
                    return redirect('platform_hospitals')
            elif action == 'revoke_invitation':
                try:
                    invitation_id = UUID(request.POST.get('invitation_id', ''))
                except (ValueError, TypeError):
                    return HttpResponseBadRequest('Invalid invitation.')
                invite = get_object_or_404(hospital.invitations, pk=invitation_id,
                    accepted_by__isnull=True, revoked_at__isnull=True)
                invite.revoked_at = timezone.now()
                invite.save(update_fields=['revoked_at'])
                audit(request, 'hospital_invitation_revoked', hospital, invite.pk)
                return redirect('platform_hospital_access', hospital_id=hospital_id)
            elif action in ('revoke_owner', 'restore_owner'):
                try:
                    member_id = int(request.POST.get('member_id', ''))
                except (ValueError, TypeError):
                    return HttpResponseBadRequest('Invalid administrator.')
                member = get_object_or_404(hospital.memberships.select_for_update(of=('self',)).select_related('user'),
                    pk=member_id, role=ROLES.OWNER)
                if action == 'revoke_owner':
                    if member.active and not hospital.memberships.filter(role=ROLES.OWNER, active=True,
                            user__is_active=True).exclude(pk=member.pk).exists():
                        messages.error(request, 'The hospital must have at least one active administrator.')
                    elif member.active:
                        member.active = False
                        member.save(update_fields=['active'])
                        hospital_fields = []
                        for field in ('default_doctor', 'legacy_tf_doctor'):
                            if getattr(hospital, field + '_id') == member.pk:
                                setattr(hospital, field, None)
                                hospital_fields.append(field)
                        if hospital_fields:
                            hospital.save(update_fields=hospital_fields)
                        HospitalDriveAttempt.objects.filter(hospital=hospital, actor=member.user,
                            consumed_at__isnull=True).update(consumed_at=timezone.now())
                        audit(request, 'hospital_owner_revoked', hospital, member.pk)
                elif not member.active and member.user.is_active:
                    member.active = True
                    member.save(update_fields=['active'])
                    audit(request, 'hospital_owner_restored', hospital, member.pk)
                return redirect('platform_hospital_access', hospital_id=hospital_id)
            elif action != 'invite':
                return HttpResponseBadRequest('Unknown workspace action.')
    owner_members = hospital.memberships.filter(role=ROLES.OWNER).select_related('user').order_by('user__email')
    owner_invites = hospital.invitations.filter(role=ROLES.OWNER, accepted_by__isnull=True,
                                               revoked_at__isnull=True).order_by('email')
    return render(request, 'workspaces/hospital_status.html', {
        'hospital': hospital, 'form': form, 'owner_members': owner_members, 'owner_invites': owner_invites,
        'active_owner_count': owner_members.filter(active=True, user__is_active=True).count(),
        'now': timezone.now(), 'member_groups': platform_member_groups(hospital),
        'manage_invitations': hospital.active,
        'can_invite_owner': not hospital.is_clinic or (not owner_members.exists() and not owner_invites.filter(expires_at__gt=timezone.now()).exists()),
    })


@login_required
@require_GET
def hospital_home(request, hospital_id, clinical_dashboard=False):
    platform_hospital = platform_selected_hospital(request, hospital_id)
    if platform_hospital:
        hospital = platform_hospital
        member = active_memberships(request).filter(hospital=hospital).first()
    else:
        member = workspace_membership(request, hospital_id)
        hospital = member.hospital
    clinical = hospital_clinical_enabled(hospital) if platform_hospital else workspace_clinical_available(member)
    doctor = member is not None and member.role == ROLES.DOCTOR
    manages_staff = not platform_hospital and member is not None and can_manage_staff(member)
    clinic_owner = manages_staff and hospital.is_clinic and member.role == ROLES.OWNER
    if clinical_dashboard and manages_staff:
        return redirect('index')
    can_review_visits = clinical and (bool(platform_hospital) or can_review_hospital_visits(member))
    can_capture = clinical and not platform_hospital and member is not None and can_capture_visits(member)
    if clinical_dashboard and not (can_review_visits or can_capture):
        raise Http404
    return render(request, 'workspaces/home.html', {'hospital': hospital, 'member': member,
        'from_platform': bool(platform_hospital),
        'member_groups': platform_member_groups(hospital) if platform_hospital else [],
        'choose_hospital': (doctor or hospital.is_clinic) and active_memberships(request).exclude(hospital_id=hospital_id).exists(),
        'hospital_invitations': (doctor or hospital.is_clinic) and HospitalInvitation.pending().filter(
            email__in=verified_google_accounts(request)).exists(),
        'manage_staff': manages_staff,
        'clinic_owner': clinic_owner,
        'clinic_authenticator_enrolled': clinic_owner and is_mfa_enabled(request.user),
        'clinical_ready': clinical,
        'can_review_visits': (clinic_owner or not manages_staff) and can_review_visits,
        'can_capture': (clinic_owner or not manages_staff) and can_capture})


@login_required
@require_GET
def hospital_logo(request, hospital_id):
    hospital = platform_selected_hospital(request, hospital_id) or workspace_membership(request, hospital_id).hospital
    if not hospital.logo:
        raise Http404
    return HttpResponse(bytes(hospital.logo), content_type='image/jpeg')


def revoke_self_doctor_invitations(request, hospital):
    emails = verified_google_accounts(request)
    invitations = hospital.invitations.filter(role=ROLES.DOCTOR, email__in=emails,
        accepted_by__isnull=True, revoked_at__isnull=True)
    for invitation in invitations:
        invitation.revoked_at = timezone.now()
        invitation.save(update_fields=['revoked_at'])
        audit(request, 'hospital_redundant_doctor_invitation_removed', hospital, invitation.pk)


@login_required
@require_http_methods(['GET', 'POST'])
def hospital_settings(request, hospital_id):
    owner = staff_member(request, hospital_id, owner_only=True)
    hospital = owner.hospital
    if response := mfa_required(request, member=owner):
        return response
    form = HospitalSettingsForm(request.POST or None, request.FILES or None, instance=hospital)
    title = 'Clinic settings' if hospital.is_clinic else 'Hospital settings'
    if form.is_valid():
        fields = ['name', 'time_zone', 'default_doctor']
        if form.cleaned_data['remove_logo'] or form.cleaned_data['logo_upload'] is not None:
            hospital.logo = form.cleaned_data['logo_upload']
            fields.append('logo')
        with transaction.atomic():
            Hospital.objects.select_for_update().get(pk=hospital_id)
            owner = staff_member(request, hospital_id, owner_only=True, check_mfa=True)
            if hospital.default_doctor_id and not hospital.memberships.filter(
                    pk=hospital.default_doctor_id, active=True, user__is_active=True, can_treat=True).exists():
                form.add_error('default_doctor', 'Choose an active doctor in this hospital.')
                return render_form(request, title, form, hospital)
            hospital.save(update_fields=fields)
            enable_ready_workspace(hospital)
            if hospital.default_doctor_id == owner.pk and 'default_doctor' in form.changed_data:
                revoke_self_doctor_invitations(request, hospital)
            audit(request, 'hospital_settings_changed', hospital, hospital.pk)
        return redirect('hospital_home', hospital_id=hospital_id)
    return render_form(request, title, form, hospital)


@login_required
@require_POST
def set_self_default_doctor(request, hospital_id):
    member = staff_member(request, hospital_id, owner_only=True)
    if response := mfa_required(request, member=member):
        return response
    with transaction.atomic():
        hospital = get_object_or_404(Hospital.objects.select_for_update(), pk=hospital_id, active=True)
        member = staff_member(request, hospital_id, owner_only=True, check_mfa=True)
        if not member.can_treat:
            member.can_treat = True
            member.save(update_fields=['can_treat'])
        hospital.default_doctor = member
        hospital.save(update_fields=['default_doctor'])
        enable_ready_workspace(hospital)
        revoke_self_doctor_invitations(request, hospital)
        audit(request, 'hospital_default_doctor_selected', hospital, member.pk)
    messages.success(request, 'You are the default treating doctor for this hospital.')
    return redirect('index')


@login_required
@require_http_methods(['GET', 'POST'])
def hospital_staff(request, hospital_id):
    member = staff_member(request, hospital_id)
    if response := mfa_required(request, member=member):
        return response
    hospital = member.hospital
    if hospital.is_clinic:
        if request.method == 'POST':
            return HttpResponseBadRequest('A clinic supports one treating doctor. Upgrade the workspace to add doctors.')
        return redirect('hospital_assistant_access', hospital_id=hospital_id)
    owner = member.role == ROLES.OWNER
    role = ROLES.DOCTOR
    destination = staff_list_route(role)
    form = InvitationForm(request.POST or None, invitation_role=role)
    if form.is_valid():
        with transaction.atomic():
            Hospital.objects.select_for_update().get(pk=hospital_id)
            member = staff_member(request, hospital_id, check_mfa=True)
            email = form.cleaned_data['email'].strip().lower()
            different_role = hospital.invitations.filter(
                Q(role__in=ADMIN_ROLES) | Q(expires_at__gt=timezone.now()),
                email=email, accepted_by__isnull=True, revoked_at__isnull=True,
            ).exclude(role=role).exists()
            if hospital.memberships.filter(user__email__iexact=email).exists():
                form.add_error('email', 'This account already has a hospital membership. Administrators can treat patients using their existing membership and select themselves in Hospital settings.')
            elif different_role:
                form.add_error('email', 'This account already has an invitation for a different role.')
            else:
                invite = new_invitation(hospital, email, role)
                audit(request, 'hospital_invitation_created', hospital, invite.pk)
                return redirect(destination, hospital_id=hospital_id)
    roles = (ROLES.DOCTOR, *ADMIN_ROLES) if owner else (role,)
    staff = hospital.memberships.filter(role__in=roles).select_related('user').order_by('user__email')
    invites = HospitalInvitation.pending().filter(hospital=hospital, role__in=roles).order_by('email')
    return render(request, 'workspaces/staff.html', {
        'hospital': hospital, 'form': form, 'staff': staff, 'invitations': invites,
        'owner': owner,
        'can_set_default': owner and (not member.can_treat or hospital.default_doctor_id != member.pk),
    })


def staff_list_route(role):
    return 'hospital_assistant_access' if role == ROLES.ASSISTANT else 'hospital_staff'


@login_required
@require_POST
def revoke_hospital_invitation(request, hospital_id, invitation_id):
    actor = staff_member(request, hospital_id)
    if response := mfa_required(request, member=actor):
        return response
    with transaction.atomic():
        Hospital.objects.select_for_update().get(pk=hospital_id)
        actor = staff_member(request, hospital_id, check_mfa=True)
        invites = HospitalInvitation.pending().filter(hospital=actor.hospital)
        if actor.role != ROLES.OWNER:
            invites = invites.filter(role__in=(ROLES.DOCTOR, ROLES.ASSISTANT))
        invite = get_object_or_404(invites.select_for_update(of=('self',)), pk=invitation_id)
        invite.revoked_at = timezone.now()
        invite.save(update_fields=['revoked_at'])
        audit(request, 'hospital_invitation_revoked', actor.hospital, invite.pk)
    return redirect(staff_list_route(invite.role), hospital_id=hospital_id)


@login_required
@require_http_methods(['GET', 'POST'])
def hospital_staff_edit(request, hospital_id, member_id):
    actor = staff_member(request, hospital_id)
    if response := mfa_required(request, member=actor):
        return response
    with transaction.atomic():
        hospital = Hospital.objects.select_for_update().defer('logo').get(pk=hospital_id)
        owner = staff_member(request, hospital_id, check_mfa=True).role == ROLES.OWNER
        staff = hospital.memberships.all()
        if not owner:
            staff = staff.filter(role__in=(ROLES.DOCTOR, ROLES.ASSISTANT))
        member = get_object_or_404(staff.select_for_update(), pk=member_id)
        delete_url = (reverse('hospital_staff_delete', args=[hospital_id, member.pk])
                      if not member.active and member.role in (ROLES.DOCTOR, ROLES.ASSISTANT) else '')
        was_owner = member.active and member.role == ROLES.OWNER
        form = MembershipForm(request.POST or None, instance=member, is_owner=owner,
                              is_self=member.user_id == request.user.pk)
        if form.is_valid():
            if (was_owner and not member.active
                    and not staff.filter(role=ROLES.OWNER, active=True, user__is_active=True).exclude(pk=member.pk).exists()):
                form.add_error(None, 'The hospital must have at least one active administrator.')
            else:
                form.save()
                if hospital.default_doctor_id == member.pk and (not member.active or not member.can_treat):
                    hospital.default_doctor = None
                    hospital.save(update_fields=['default_doctor'])
                audit(request, 'hospital_membership_changed', hospital, member.pk,
                      details={'reason': form.cleaned_data.get('reason', '')})
                return redirect(staff_list_route(member.role), hospital_id=hospital_id)
    return render(request, 'workspaces/form.html', {'title': 'Manage staff member',
        'form': form, 'hospital': hospital, 'submit': 'Save', 'delete_url': delete_url,
        'back_url': reverse(staff_list_route(member.role), args=[hospital.pk])})


@login_required
@require_http_methods(['GET', 'POST'])
def hospital_staff_delete(request, hospital_id, member_id):
    actor = staff_member(request, hospital_id)
    if response := mfa_required(request, member=actor):
        return response
    with transaction.atomic():
        hospital = Hospital.objects.select_for_update().defer('logo').get(pk=hospital_id)
        staff_member(request, hospital_id, check_mfa=True)
        member = get_object_or_404(hospital.memberships.select_related('user'),
                                   pk=member_id, active=False, role__in=(ROLES.DOCTOR, ROLES.ASSISTANT))
        destination = staff_list_route(member.role)
        context = {'hospital': hospital, 'member': member,
                   'back_url': reverse(destination, args=[hospital_id])}
        if request.method == 'GET':
            return render(request, 'workspaces/staff_delete.html', context)
        email = member.user.email
        try:
            member.delete()
        except ProtectedError:
            return render(request, 'workspaces/staff_delete.html',
                          {**context, 'has_history': True}, status=409)
        hospital.invitations.filter(email__iexact=email, accepted_by__isnull=True, revoked_at__isnull=True,
                                    role__in=(ROLES.DOCTOR, ROLES.ASSISTANT)).update(revoked_at=timezone.now())
        audit(request, 'hospital_staff_deleted', hospital, member_id)
    messages.success(request, 'Staff membership deleted.')
    return redirect(destination, hospital_id=hospital_id)


@login_required
@require_GET
def hospital_events(request, hospital_id):
    member = staff_member(request, hospital_id)
    hospital = member.hospital
    if response := mfa_required(request, member=member):
        return response
    return render(request, 'workspaces/events.html', {'hospital': hospital,
        'events': hospital.events.select_related('site').order_by('archived', 'name')})


def save_hospital_event_form(request, hospital_id, title):
    member = staff_member(request, hospital_id)
    if response := mfa_required(request, member=member):
        return response
    with transaction.atomic():
        Hospital.objects.select_for_update().get(pk=hospital_id)
        hospital = staff_member(request, hospital_id, check_mfa=True).hospital
        form = EventForm(request.POST or None, hospital=hospital)
        if form.is_valid():
            entry = form.save(commit=False)
            entry.hospital = hospital
            entry.save()
            audit(request, 'hospital_hospitalevent_created', hospital, entry.pk)
            return redirect('hospital_events', hospital_id=hospital_id)
    return render_form(request, title, form, hospital)


@login_required
@require_http_methods(['GET', 'POST'])
def add_hospital_event(request, hospital_id):
    return save_hospital_event_form(request, hospital_id, 'Add treatment site')


@login_required
@require_http_methods(['GET', 'POST'])
def edit_hospital_event(request, hospital_id, event_id):
    member = staff_member(request, hospital_id)
    if response := mfa_required(request, member=member):
        return response
    with transaction.atomic():
        Hospital.objects.select_for_update().get(pk=hospital_id)
        hospital = staff_member(request, hospital_id, check_mfa=True).hospital
        event = get_object_or_404(hospital.events.select_for_update(), pk=event_id, archived=False)
        form = EventForm(request.POST or None, hospital=hospital, instance=event)
        if form.is_valid():
            form.save()
            audit(request, 'hospital_event_changed', hospital, event.pk)
            return redirect('hospital_events', hospital_id=hospital_id)
    return render_form(request, 'Edit treatment site', form, hospital)


@login_required
@require_POST
def archive_hospital_event(request, hospital_id, event_id):
    member = staff_member(request, hospital_id)
    if response := mfa_required(request, member=member):
        return response
    with transaction.atomic():
        Hospital.objects.select_for_update().get(pk=hospital_id)
        hospital = staff_member(request, hospital_id, check_mfa=True).hospital
        event = get_object_or_404(hospital.events.select_for_update(), pk=event_id, archived=False)
        event.archived = True
        event.save(update_fields=['archived'])
        audit(request, 'hospital_event_archived', hospital, event.pk)
    return redirect('hospital_events', hospital_id=hospital_id)


def visit_encounter_key(visit):
    unnumbered_id = visit.pk if visit.visit_number is None else None
    return (visit.event_id, visit.visit_number, unnumbered_id)


@login_required
@require_http_methods(['GET', 'POST'])
def share_hospital_visit(request, hospital_id, visit_id):
    actor = clinical_membership(request, hospital_id)
    if not actor.can_treat or actor.hospital.is_clinic:
        raise PermissionDenied
    own_visits = allowed_visits(actor).filter(treating_doctor=actor)
    visit = get_object_or_404(own_visits.select_related('patient'), pk=visit_id)
    saving = request.method == 'POST'
    with timezone.override(actor.hospital.time_zone), (transaction.atomic() if saving else nullcontext()):
        case_visits = own_visits.filter(patient=visit.patient)
        encounters = {}
        ordered_visits = case_visits.select_related('event').only(
            'created_at', 'visit_number', 'event__name').order_by('created_at', 'pk')
        for item in ordered_visits:
            encounters.setdefault(visit_encounter_key(item), item)
        opened = encounters[visit_encounter_key(visit)]
        choices = list(reversed(encounters.values()))
        form = VisitShareForm(request.POST if saving else None, actor=actor, visits=choices, opened_visit_id=opened.pk)
        if form.is_valid():
            visit_ids = ([item.pk for item in choices] if form.cleaned_data['share_scope'] == 'all'
                         else form.cleaned_data['visits'])
            for shared_visit_id in sorted(visit_ids):
                grant, _ = VisitReviewGrant.objects.update_or_create(visit_id=shared_visit_id,
                    grantee=form.cleaned_data['grantee'],
                    defaults={'granted_by': actor, 'expires_at': form.cleaned_data['expires_at'], 'revoked_at': None})
                audit(request, 'visit_shared', actor.hospital, grant.pk)
            messages.success(request, f'Access granted for {len(visit_ids)} visit{"s" if len(visit_ids) != 1 else ""}.')
            return redirect('share_hospital_visit', hospital_id=hospital_id, visit_id=visit.pk)
        grants = VisitReviewGrant.objects.filter(visit__in=case_visits, grantee__hospital_id=hospital_id,
            revoked_at__isnull=True, expires_at__gt=timezone.now()).select_related('grantee__user', 'visit__event')
        return render(request, 'workspaces/visit_sharing.html', {'hospital': actor.hospital, 'visit': visit,
            'form': form, 'grants': [(grant, VisitShareForm.visit_label(grant.visit)) for grant in grants.order_by(
                '-visit__created_at', 'grantee_id')]})


@login_required
@require_POST
def revoke_visit_grant(request, hospital_id, visit_id, grant_id):
    actor = clinical_membership(request, hospital_id)
    if not actor.can_treat:
        raise PermissionDenied
    visit = get_object_or_404(allowed_visits(actor), pk=visit_id, treating_doctor=actor)
    with transaction.atomic():
        eligible = VisitReviewGrant.objects.select_for_update(of=('self',)).filter(
            visit__patient_id=visit.patient_id, visit__event_id=visit.event_id,
            visit__visit_number=visit.visit_number, visit__treating_doctor=actor,
            grantee__hospital_id=hospital_id, revoked_at__isnull=True)
        if visit.visit_number is None:
            eligible = eligible.filter(visit=visit)
        grant = get_object_or_404(eligible, pk=grant_id)
        grant.revoked_at = timezone.now()
        grant.save(update_fields=['revoked_at'])
        audit(request, 'visit_share_revoked', actor.hospital, grant.pk)
    return redirect('share_hospital_visit', hospital_id=hospital_id, visit_id=visit_id)
