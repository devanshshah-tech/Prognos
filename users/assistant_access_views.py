from urllib.parse import urlencode

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .access import (can_manage_legacy_access, invite_legacy_assistants, legacy_grant_snapshot,
                     record_legacy_grant_change)
from .case_numbers import ANAND
from .forms import AccessForm, SemesterInviteForm
from .models import AssistantAccess, Hospital, HospitalInvitation, HospitalMembership
from .workspace_access import active_memberships, can_manage_staff
from .workspace_views import audit, mfa_required, new_invitation, staff_member


ASSISTANT = HospitalMembership.Role.ASSISTANT


class WorkspaceInviteForm(SemesterInviteForm):
    reissue = forms.BooleanField(required=False, label='Reissue expired or revoked invitations',
        help_text='Existing memberships, including suspended ones, retain their current access.')

    def __init__(self, *args, clinic=False, **kwargs):
        super().__init__(*args, **kwargs)
        if clinic:
            self.fields.pop('batch')

    def clean(self):
        data = super().clean()
        if self.data.get('role', ASSISTANT) != ASSISTANT:
            raise forms.ValidationError('This page only invites assistants.')
        return data


class RevokeAccessForm(forms.Form):
    reason = forms.CharField(max_length=2000, widget=forms.Textarea(attrs={'rows': 2}))

    def __init__(self, *args, grants=None, members=None, invitations=None, **kwargs):
        super().__init__(*args, **kwargs)
        for name, queryset in (('grants', grants), ('members', members), ('invitations', invitations)):
            if queryset is not None:
                self.fields[name] = forms.ModelMultipleChoiceField(queryset=queryset, required=False)

    def clean(self):
        data = super().clean()
        if not self.errors and not any(data.get(name) for name in ('grants', 'members', 'invitations')):
            raise forms.ValidationError('Select at least one assistant or invitation to revoke.')
        return data


def workspace_has_legacy_access(user, hospital):
    return hospital.legacy_capture_location == ANAND and can_manage_legacy_access(user)


def legacy_access_workspace(request):
    if not can_manage_legacy_access(request.user):
        return None
    return next((member.hospital for member in active_memberships(request).select_related('hospital').defer('hospital__logo')
                 .filter(hospital__legacy_capture_location=ANAND) if can_manage_staff(member)), None)


def assistant_access_url(hospital=None, *, legacy=False):
    if hospital is None:
        return reverse('legacy_assistant_access')
    url = reverse('hospital_assistant_access', args=[hospital.pk])
    return f'{url}?scope=legacy' if legacy else url


def invite_workspace_assistants(request, hospital, form):
    data = form.cleaned_data
    emails = data['emails']
    members = hospital.memberships.annotate(normalized_email=Lower('user__email')).filter(
        normalized_email__in=emails).select_related('user')
    existing_members = {member.user.email.lower(): member for member in members}
    invitations = hospital.invitations.filter(email__in=emails)
    if (any(member.role != ASSISTANT for member in existing_members.values()) or
            invitations.filter(accepted_by__isnull=True, revoked_at__isnull=True)
                       .exclude(role=ASSISTANT).exists()):
        form.add_error('emails', 'One or more addresses already have a different hospital role or invitation. No invitations were added.')
        return None
    prior_emails = set(invitations.filter(role=ASSISTANT).values_list('email', flat=True))
    pending_emails = set(HospitalInvitation.pending().filter(hospital=hospital, email__in=emails)
                         .values_list('email', flat=True))
    created = 0
    for email in emails:
        if email in existing_members or email in pending_emails or (email in prior_emails and not data['reissue']):
            continue
        invite = new_invitation(hospital, email, ASSISTANT)
        invite.assistant_batch = data.get('batch', '')
        invite.save(update_fields=['assistant_batch'])
        audit(request, 'hospital_invitation_created', hospital, invite.pk,
              details={'batch': invite.assistant_batch, 'reason': data['reason']})
        created += 1
    return created


def revoke_workspace_access(request, hospital, data):
    now = timezone.now()
    for member in data['members'].select_for_update(of=('self',)).order_by('pk'):
        member.active = False
        member.save(update_fields=['active'])
        audit(request, 'hospital_membership_changed', hospital, member.pk,
              details={'active': False, 'reason': data['reason']})
    for invitation in data['invitations'].select_for_update().order_by('pk'):
        invitation.revoked_at = now
        invitation.save(update_fields=['revoked_at'])
        audit(request, 'hospital_invitation_revoked', hospital, invitation.pk,
              details={'reason': data['reason']})


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def assistant_access(request, hospital_id=None):
    hospital = None
    if hospital_id is not None:
        member = staff_member(request, hospital_id)
        hospital = member.hospital
        if response := mfa_required(request, member=member):
            return response
        legacy_available = workspace_has_legacy_access(request.user, hospital)
        legacy = request.GET.get('scope') == 'legacy'
        if legacy and not legacy_available:
            raise PermissionDenied
    else:
        if not can_manage_legacy_access(request.user):
            raise PermissionDenied
        if mapped := legacy_access_workspace(request):
            return redirect(assistant_access_url(mapped, legacy=True))
        legacy = legacy_available = True

    url = assistant_access_url(hospital, legacy=legacy)
    action = request.POST.get('action', 'invite') if request.method == 'POST' else ''
    invite_data = request.POST if action == 'invite' else None
    revoke_data = request.POST if action == 'revoke' else None
    if request.method == 'POST' and action not in ('invite', 'revoke'):
        raise PermissionDenied

    with transaction.atomic():
        if hospital is not None and request.method == 'POST':
            Hospital.objects.select_for_update().get(pk=hospital.pk)
            staff_member(request, hospital.pk, check_mfa=True)
            if legacy and not workspace_has_legacy_access(request.user, hospital):
                raise PermissionDenied
        grants = AssistantAccess.objects.order_by('batch', 'email') if legacy else None
        members = (hospital.memberships.filter(role=ASSISTANT).select_related('user')
                   .order_by('assistant_batch', 'user__email')) if not legacy else None
        invitations = (hospital.invitations.filter(role=ASSISTANT, accepted_by__isnull=True)
                       .order_by('assistant_batch', 'email', '-expires_at')) if not legacy else None
        batches = (set(grants.values_list('batch', flat=True)) if legacy else
                   set(members.values_list('assistant_batch', flat=True)) |
                   set(invitations.values_list('assistant_batch', flat=True)))
        batches.discard('')
        batch = request.GET.get('batch', '')
        if batch not in batches:
            batch = ''
        if batch:
            url += ('&' if '?' in url else '?') + urlencode({'batch': batch})
            if legacy:
                grants = grants.filter(batch=batch)
            else:
                members = members.filter(assistant_batch=batch)
                invitations = invitations.filter(assistant_batch=batch)
        invite_form = SemesterInviteForm(invite_data) if legacy else WorkspaceInviteForm(invite_data, clinic=hospital.is_clinic)
        revoke_form = RevokeAccessForm(revoke_data, auto_id='revoke_%s',
            grants=grants.filter(revoked=False) if legacy else None,
            members=members.filter(active=True) if not legacy else None,
            invitations=invitations.filter(revoked_at__isnull=True, expires_at__gt=timezone.now()) if not legacy else None)
        can_invite = not legacy or request.user.has_perm('users.add_assistantaccess')
        if action == 'invite':
            if not can_invite:
                raise PermissionDenied
            if invite_form.is_valid():
                count = (invite_legacy_assistants(request.user, invite_form.cleaned_data) if legacy else
                         invite_workspace_assistants(request, hospital, invite_form))
                if count is not None:
                    existing = len(invite_form.cleaned_data['emails']) - count
                    label = 'grants' if legacy else 'invitations'
                    messages.success(request, f'{count} {label} created. {existing} existing entries kept.')
                    return redirect(url)
        elif action == 'revoke' and revoke_form.is_valid():
            data = revoke_form.cleaned_data
            if legacy:
                for grant in data['grants'].select_for_update().order_by('pk'):
                    previous = legacy_grant_snapshot(grant)
                    grant.revoked = True
                    grant.reason = data['reason']
                    grant.save(update_fields=['revoked', 'reason'])
                    record_legacy_grant_change(request.user, grant, previous)
            else:
                revoke_workspace_access(request, hospital, data)
            messages.success(request, 'Selected assistant access and invitations revoked.')
            return redirect(url)
        return render(request, 'workspaces/assistant_access.html', {
            'hospital': hospital, 'legacy': legacy, 'legacy_available': legacy_available,
            'invite_form': invite_form, 'revoke_form': revoke_form, 'can_invite': can_invite,
            'grants': grants, 'members': members, 'invitations': invitations, 'now': timezone.now(),
            'access_url': url, 'batches': sorted(batches), 'selected_batch': batch,
        })


@login_required
@never_cache
@require_http_methods(['GET', 'POST'])
def edit_legacy_grant(request, grant_id, hospital_id=None):
    if not can_manage_legacy_access(request.user):
        raise PermissionDenied
    hospital = None
    if hospital_id is not None:
        hospital = staff_member(request, hospital_id).hospital
        if not workspace_has_legacy_access(request.user, hospital):
            raise PermissionDenied
        if response := mfa_required(request):
            return response
    elif mapped := legacy_access_workspace(request):
        return redirect('hospital_legacy_grant_edit', hospital_id=mapped.pk, grant_id=grant_id)
    with transaction.atomic():
        if hospital is not None and request.method == 'POST':
            Hospital.objects.select_for_update().get(pk=hospital.pk)
            staff_member(request, hospital.pk, check_mfa=True)
            if not workspace_has_legacy_access(request.user, hospital):
                raise PermissionDenied
        grant = get_object_or_404(AssistantAccess.objects.select_for_update(), pk=grant_id)
        previous = legacy_grant_snapshot(grant)
        form = AccessForm(request.POST or None, instance=grant)
        form.fields['email'].disabled = True
        if form.is_valid():
            form.save()
            record_legacy_grant_change(request.user, grant, previous)
            return redirect(assistant_access_url(hospital, legacy=True))
    return render(request, 'workspaces/form.html', {'hospital': hospital, 'form': form,
        'title': 'Manage assistant access', 'submit': 'Save', 'back_url': assistant_access_url(hospital, legacy=True)})
