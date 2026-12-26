import uuid

from django.conf import settings
from django.db import models

from .workspace_models import Hospital, HospitalInvitation


PRICE_PAISE = {Hospital.Type.CLINIC: 199900, Hospital.Type.HOSPITAL: 999900}


class WorkspaceApplication(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    google_subject = models.CharField(max_length=255)
    email = models.EmailField()
    first_name = models.CharField(max_length=150)
    last_name = models.CharField(max_length=150, blank=True)
    workspace_name = models.CharField(max_length=150)
    workspace_type = models.CharField(max_length=8, choices=Hospital.Type.choices)
    city = models.CharField(max_length=100)
    contact_number = models.CharField(max_length=30, blank=True)
    amount_paise = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    otp_digest = models.CharField(max_length=64, blank=True)
    otp_expires_at = models.DateTimeField(null=True, blank=True)
    otp_sent_at = models.DateTimeField(null=True, blank=True)
    otp_attempts = models.PositiveSmallIntegerField(default=0)
    otp_window_start = models.DateTimeField(null=True, blank=True)
    otp_send_count = models.PositiveSmallIntegerField(default=0)
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_invitation = models.OneToOneField(HospitalInvitation, on_delete=models.PROTECT,
                                               null=True, blank=True, related_name='application')
    manual_payment_sender_name = models.CharField(max_length=150, blank=True)
    manual_payment_reference = models.CharField(max_length=100, blank=True)
    manual_payment_submitted_at = models.DateTimeField(null=True, blank=True)
    manual_payment_verified_at = models.DateTimeField(null=True, blank=True)
    manual_payment_verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                                   null=True, blank=True, related_name='+')

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['google_subject'], condition=models.Q(approved_invitation__isnull=True),
                                    name='one_open_workspace_application'),
            models.CheckConstraint(condition=(models.Q(workspace_type=Hospital.Type.CLINIC, amount_paise=199900)
                                              | models.Q(workspace_type=Hospital.Type.HOSPITAL, amount_paise=999900)),
                                   name='application_matches_plan_price'),
        ]

    @property
    def amount_rupees(self):
        return self.amount_paise // 100

    @property
    def manual_payment_verified(self):
        return bool(self.manual_payment_verified_at and self.manual_payment_sender_name)

    def verified_payment(self):
        payment = getattr(self, 'payment', None)
        return bool(payment and payment.live_mode and payment.captured_at and not payment.refunded_at
                    and payment.currency == 'INR' and payment.amount_paise == self.amount_paise)

    @property
    def can_grant_access(self):
        if self.approved_invitation_id:
            return False
        if self.email_verified_at and self.verified_payment():
            return True
        return bool(settings.MANUAL_UPI_QR_ENABLED and self.manual_payment_verified)

    @property
    def status_label(self):
        if self.approved_invitation_id:
            return 'Approved'
        if self.manual_payment_verified:
            return 'Payment verified (manual) · Awaiting approval'
        if self.manual_payment_submitted_at:
            return 'Payment submitted · Awaiting manual verification'
        if not self.email_verified_at:
            return 'Awaiting email verification'
        if self.verified_payment():
            return 'Paid · Awaiting approval'
        payment = getattr(self, 'payment', None)
        if payment and payment.refunded_at:
            return 'Refunded'
        if payment:
            return 'Payment requires review'
        return 'Awaiting payment'


class ApplicationPayment(models.Model):
    """A captured payment verified by the payment integration, never by applicant input."""

    application = models.OneToOneField(WorkspaceApplication, on_delete=models.PROTECT, related_name='payment')
    provider_payment_id = models.CharField(max_length=255, unique=True)
    provider_order_id = models.CharField(max_length=255, unique=True)
    amount_paise = models.PositiveIntegerField()
    currency = models.CharField(max_length=3)
    captured_at = models.DateTimeField()
    live_mode = models.BooleanField(default=False)
    refunded_at = models.DateTimeField(null=True, blank=True)
