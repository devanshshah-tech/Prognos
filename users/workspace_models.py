"""Hospital ownership, membership, invitations, and clinical assignments."""

from datetime import timedelta
import uuid
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import models
from django.utils import timezone
from .case_numbers import LOCATION_CHOICES


def validate_time_zone(value):
    try:
        ZoneInfo(value)
    except (ValueError, ZoneInfoNotFoundError) as error:
        raise ValidationError('Enter a valid time zone, such as Asia/Kolkata.') from error


def invitation_expiry():
    return timezone.now() + timedelta(days=7)


def assistant_capture_expiry():
    return timezone.now() + timedelta(days=365)


class Hospital(models.Model):
    class Type(models.TextChoices):
        HOSPITAL = 'hospital', 'Hospital'
        CLINIC = 'clinic', 'Clinic'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=150)
    workspace_type = models.CharField(max_length=8, choices=Type.choices, default=Type.HOSPITAL)
    time_zone = models.CharField(max_length=64, default='Asia/Kolkata', validators=[validate_time_zone])
    active = models.BooleanField(default=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    clinical_enabled = models.BooleanField(default=False)
    logo = models.BinaryField(null=True)
    legacy_drive_authorized = models.BooleanField(default=False)
    legacy_capture_location = models.CharField(max_length=32, choices=LOCATION_CHOICES,
                                               unique=True, null=True, blank=True)
    default_doctor = models.ForeignKey('HospitalMembership', on_delete=models.SET_NULL, null=True, blank=True,
                                       related_name='+')
    legacy_tf_doctor = models.ForeignKey('HospitalMembership', on_delete=models.SET_NULL, null=True, blank=True,
                                         related_name='+')

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(deleted_at__isnull=True) | models.Q(active=False),
                                              name='deleted_hospital_inactive')]

    @property
    def status_label(self):
        if self.deleted_at:
            return 'Deleted'
        return 'Active' if self.active else 'Suspended'

    @property
    def is_clinic(self):
        return self.workspace_type == self.Type.CLINIC

    @property
    def central_site_label(self):
        return 'Clinic' if self.is_clinic else 'Hospital (Central OPD)'

    def __str__(self):
        return self.name


class PlatformAdministrator(models.Model):
    email = models.EmailField(unique=True)
    google_subject = models.CharField(max_length=255, unique=True, null=True, blank=True)
    active = models.BooleanField(default=True)


class HospitalMembership(models.Model):
    class Role(models.TextChoices):
        OWNER = 'owner', 'Hospital administrator'
        MANAGER = 'manager', 'Hospital access manager'
        DOCTOR = 'doctor', 'Doctor'
        ASSISTANT = 'assistant', 'Assistant'

    hospital = models.ForeignKey(Hospital, on_delete=models.PROTECT, related_name='memberships')
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                             related_name='hospital_memberships')
    google_subject = models.CharField(max_length=255)
    role = models.CharField(max_length=12, choices=Role.choices)
    active = models.BooleanField(default=True)
    can_treat = models.BooleanField(default=False)
    review_all = models.BooleanField(default=False)
    clinical_name = models.CharField(max_length=150, blank=True)
    capture_expires_at = models.DateTimeField(default=assistant_capture_expiry)
    assistant_batch = models.CharField(max_length=9, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['hospital', 'user'], name='one_membership_per_hospital')]

    def __str__(self):
        return self.clinical_name or self.user.get_full_name() or self.user.email

    @property
    def role_label(self):
        return 'Clinic doctor' if self.role == self.Role.OWNER and self.hospital.is_clinic else self.get_role_display()


class HospitalInvitation(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    hospital = models.ForeignKey(Hospital, on_delete=models.PROTECT, related_name='invitations')
    email = models.EmailField()
    role = models.CharField(max_length=12, choices=HospitalMembership.Role.choices)
    expires_at = models.DateTimeField(default=invitation_expiry)
    revoked_at = models.DateTimeField(null=True, blank=True)
    assistant_batch = models.CharField(max_length=9, blank=True)
    accepted_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                    null=True, blank=True, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['hospital', 'email'],
            condition=models.Q(accepted_by__isnull=True, revoked_at__isnull=True),
            name='one_pending_invitation_per_hospital')]

    @classmethod
    def pending(cls):
        return cls.objects.filter(accepted_by__isnull=True, revoked_at__isnull=True,
                                  expires_at__gt=timezone.now(), hospital__active=True)

    @property
    def role_label(self):
        return 'Clinic doctor' if self.role == HospitalMembership.Role.OWNER and self.hospital.is_clinic else self.get_role_display()


class HospitalSite(models.Model):
    hospital = models.ForeignKey(Hospital, on_delete=models.PROTECT, related_name='sites')
    name = models.CharField(max_length=150)

    def __str__(self):
        return self.name


class HospitalEvent(models.Model):
    class Kind(models.TextChoices):
        OPD = 'opd', 'OPD'
        CAMP = 'camp', 'Camp'

    hospital = models.ForeignKey(Hospital, on_delete=models.PROTECT, related_name='events')
    site = models.ForeignKey(HospitalSite, on_delete=models.PROTECT, null=True, blank=True)
    name = models.CharField(max_length=150)
    kind = models.CharField(max_length=4, choices=Kind.choices)
    archived = models.BooleanField(default=False)

    def __str__(self):
        return self.name


class HospitalAssignment(models.Model):
    event = models.ForeignKey(HospitalEvent, on_delete=models.PROTECT)
    doctor = models.ForeignKey(HospitalMembership, on_delete=models.PROTECT, related_name='doctor_assignments')
    assistant = models.ForeignKey(HospitalMembership, on_delete=models.PROTECT, null=True, blank=True,
                              related_name='assistant_assignments')
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(ends_at__gt=models.F('starts_at')),
                                              name='hospital_assignment_end_after_start')]

    def __str__(self):
        name = self.doctor.clinical_name or self.doctor.user.get_full_name() or 'Treating doctor'
        return f'{name} · {self.event}'


class VisitReviewGrant(models.Model):
    visit = models.ForeignKey('users.Visit', on_delete=models.PROTECT, related_name='review_grants')
    grantee = models.ForeignKey(HospitalMembership, on_delete=models.PROTECT)
    granted_by = models.ForeignKey(HospitalMembership, on_delete=models.PROTECT, related_name='+')
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['visit', 'grantee'], name='one_grant_per_visit_reviewer')]


class HospitalDriveConnection(models.Model):
    class Kind(models.TextChoices):
        WORKSPACE = 'workspace', 'Workspace'
        ORIGINAL = 'original', 'Original records'

    class State(models.TextChoices):
        CONNECTED = 'connected', 'Connected'
        RECONNECT = 'reconnect', 'Reconnect required'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    hospital = models.ForeignKey(Hospital, on_delete=models.PROTECT, related_name='drive_connections')
    owner_email = models.EmailField()
    google_subject = models.CharField(max_length=255)
    kind = models.CharField(max_length=12, choices=Kind.choices, default=Kind.WORKSPACE)
    root_id = models.CharField(max_length=255)
    credential = models.BinaryField()
    version = models.PositiveIntegerField(default=1)
    state = models.CharField(max_length=12, choices=State.choices, default=State.CONNECTED)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['hospital', 'kind'], name='one_drive_connection_per_kind'),
            models.UniqueConstraint(fields=['google_subject', 'kind'], name='one_drive_owner_per_kind'),
        ]


class HospitalDriveAttempt(models.Model):
    state_hash = models.CharField(max_length=64, primary_key=True)
    hospital = models.ForeignKey(Hospital, on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    session_hash = models.CharField(max_length=64)
    expected_email = models.EmailField()
    expected_subject = models.CharField(max_length=255)
    encrypted_verifier = models.BinaryField()
    nonce = models.CharField(max_length=64)
    connection_version = models.PositiveIntegerField(default=0)
    kind = models.CharField(max_length=12, choices=HospitalDriveConnection.Kind.choices,
                            default=HospitalDriveConnection.Kind.WORKSPACE)
    expires_at = models.DateTimeField(db_index=True)
    consumed_at = models.DateTimeField(null=True, blank=True)
