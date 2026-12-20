from allauth.account.models import EmailAddress
from django.utils import timezone
from django.db import transaction
from .models import AssistantAccess, AuditEvent


def can_review(user):
    return user.is_authenticated and user.is_active and user.has_perm('users.compare_patients')


def active_grant(email):
    now = timezone.now()
    return AssistantAccess.objects.filter(email__iexact=email, revoked=False,
        starts_at__lte=now, expires_at__gt=now).exists()


def can_submit(user):
    if not user.is_authenticated or not user.is_active:
        return False
    if can_review(user):
        return True
    return any(active_grant(email) for email in
        EmailAddress.objects.filter(user=user, verified=True).values_list('email', flat=True))


def can_manage_legacy_access(user):
    return user.is_authenticated and user.is_active and user.is_staff and user.has_perm('users.change_assistantaccess')


def legacy_grant_snapshot(grant):
    if grant is None:
        return {}
    return {key: str(getattr(grant, key)) for key in ('email', 'batch', 'starts_at', 'expires_at', 'revoked', 'reason')}


def record_legacy_grant_change(actor, grant, previous):
    AuditEvent.objects.create(actor=actor, action='access_change', object_id=str(grant.pk),
        details={'before': previous, 'after': legacy_grant_snapshot(grant)})


def invite_legacy_assistants(actor, details):
    created_count = 0
    with transaction.atomic():
        for email in details['emails']:
            grant, created = AssistantAccess.objects.get_or_create(email=email,
                defaults={'reason': details['reason'], 'batch': details['batch']})
            if created:
                created_count += 1
                record_legacy_grant_change(actor, grant, {})
    return created_count
