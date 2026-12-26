from datetime import timedelta
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from allauth.account.internal.flows.login import record_authentication
from allauth.mfa.models import Authenticator
from allauth.socialaccount.models import SocialAccount
from django.contrib.auth import get_user_model
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import ApplicationPayment, Hospital, HospitalInvitation, HospitalMembership, PlatformAdministrator, WorkspaceApplication


@override_settings(WORKSPACE_APPLICATIONS_ENABLED=True,
    APPLICATION_EMAIL_API_KEY='synthetic-key', APPLICATION_EMAIL_FROM='PROGNOS <test@example.test>',
    STORAGES={'default': {'BACKEND': 'users.storage.PrivateFileStorage'},
              'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}},
    SOCIALACCOUNT_PROVIDERS={'google': {'APP': {'client_id': 'synthetic-client', 'secret': 'synthetic-secret', 'key': ''},
                                       'SCOPE': ['profile', 'email']}})
class ApplicationTests(TestCase):
    def user(self, name, mfa=False):
        email = f'{name}@example.test'
        user = get_user_model().objects.create_user(name, email=email, first_name='Synthetic')
        SocialAccount.objects.create(user=user, provider='google', uid=f'subject-{name}',
            extra_data={'email': email, 'email_verified': True, 'hd': 'example.test'})
        if mfa:
            Authenticator.objects.create(user=user, type=Authenticator.Type.TOTP, data={})
        return user

    def login(self, user, mfa=False):
        client = Client()
        client.force_login(user)
        request = RequestFactory().get('/')
        request.session = client.session
        record_authentication(request, user, 'socialaccount', provider='google', uid=f'subject-{user.username}')
        if mfa:
            record_authentication(request, user, 'mfa')
        request.session.save()
        return client

    def create_application(self, client, workspace_type='clinic'):
        response = client.post(reverse('workspace_applications'), {'first_name': 'Synthetic', 'last_name': 'Applicant',
            'workspace_type': workspace_type, 'workspace_name': 'Synthetic Practice', 'city': 'Synthetic City',
            'amount_paise': 1, 'email': 'another@example.test'})
        self.assertEqual(response.status_code, 302)
        return WorkspaceApplication.objects.latest('created_at')

    def test_disabled_feature_hides_public_entry(self):
        with override_settings(WORKSPACE_APPLICATIONS_ENABLED=False):
            self.assertNotContains(self.client.get(reverse('index')), 'Interested? Get Access')
            self.assertEqual(self.client.get(reverse('workspace_interest')).status_code, 404)
            self.assertEqual(self.login(self.user('disabled')).get(reverse('workspace_applications')).status_code, 404)

    def test_prospective_applicant_can_resume_from_home(self):
        client = self.login(self.user('prospective'))
        self.assertContains(client.get(reverse('index')), reverse('workspace_interest'))

    def test_associated_accounts_cannot_apply_or_resume_even_with_direct_urls(self):
        user = self.user('associated')
        client = self.login(user)
        application = self.create_application(client)
        hospital = Hospital.objects.create(name='Synthetic Existing Clinic', workspace_type=Hospital.Type.CLINIC)
        invitation = HospitalInvitation.objects.create(hospital=hospital, email=user.email.upper(), role='assistant')
        url = reverse('workspace_applications')
        self.assertEqual(client.get(url).status_code, 403)
        invitation.revoked_at = timezone.now()
        invitation.save(update_fields=['revoked_at'])
        HospitalMembership.objects.create(hospital=hospital, user=user, role='assistant',
                                          google_subject='subject-associated')
        self.assertEqual(client.post(url, {}).status_code, 403)
        self.assertEqual(client.get(reverse('workspace_application', args=[application.pk])).status_code, 403)
        self.assertEqual(client.get(reverse('workspace_interest')).status_code, 403)
        self.assertEqual(WorkspaceApplication.objects.count(), 1)
        self.assertEqual(self.login(self.user('different-account')).get(url).status_code, 200)

    def test_existing_hospital_administrator_does_not_see_storage_guidance(self):
        owner = self.user('existing-owner')
        hospital = Hospital.objects.create(name='Synthetic Hospital')
        HospitalMembership.objects.create(hospital=hospital, user=owner, role='owner',
                                          google_subject='subject-existing-owner')
        client = self.login(owner)
        for page in ('index', 'workspace_interest', 'workspace_applications'):
            response = client.get(reverse(page))
            self.assertNotContains(response, 'dedicated Gmail account', status_code=200 if page == 'index' else 403)

    def test_actual_google_callback_only_allows_new_applicant_via_application_intent(self):
        page = self.client.get(reverse('workspace_interest'))
        self.assertContains(page, 'creating and signing in through a new Gmail account')
        self.assertContains(page, 'most free storage')
        self.assertContains(page, '₹1,999')
        self.assertContains(page, '₹9,999')
        profile = {'sub': 'synthetic-applicant-google', 'email': 'synthetic-applicant@example.test',
                   'email_verified': True, 'hd': 'example.test', 'given_name': 'Synthetic', 'family_name': 'Applicant'}
        callback = reverse('google_callback')
        for next_url, expected in [('', reverse('access_denied')), (reverse('workspace_applications'), reverse('workspace_applications'))]:
            client = Client()
            start = client.post(reverse('google_login'), {'next': next_url} if next_url else {})
            state = parse_qs(urlsplit(start.url).query)['state'][0]
            with patch('allauth.socialaccount.providers.google.views.GoogleOAuth2Adapter.get_access_token_data',
                       return_value={'access_token': 'synthetic-token'}), \
                 patch('allauth.socialaccount.providers.google.views.GoogleOAuth2Adapter._fetch_user_info', return_value=profile):
                response = client.get(callback, {'state': state, 'code': 'synthetic-code'})
            self.assertEqual(response.status_code, 302)
            self.assertEqual(urlsplit(response.url).path, expected)
            if not next_url:
                self.assertFalse(get_user_model().objects.filter(email=profile['email']).exists())
            else:
                account = SocialAccount.objects.get(uid=profile['sub'])
                self.assertFalse(account.user.is_staff)
                self.assertContains(client.get(next_url), 'Synthetic')
                self.assertEqual(client.get(reverse('doctor_search')).status_code, 403)
                self.assertEqual(client.get(reverse('submit_patient_details')).status_code, 403)

    def test_application_google_callback_rejects_unverified_and_non_authoritative_email(self):
        for profile in (
            {'sub': 'unverified', 'email': 'unverified@example.test', 'email_verified': False, 'hd': 'example.test'},
            {'sub': 'non-authoritative', 'email': 'external@example.test', 'email_verified': True},
        ):
            client = Client()
            start = client.post(reverse('google_login'), {'next': reverse('workspace_applications')})
            state = parse_qs(urlsplit(start.url).query)['state'][0]
            with patch('allauth.socialaccount.providers.google.views.GoogleOAuth2Adapter.get_access_token_data',
                       return_value={'access_token': 'synthetic-token'}), \
                 patch('allauth.socialaccount.providers.google.views.GoogleOAuth2Adapter._fetch_user_info', return_value=profile):
                response = client.get(reverse('google_callback'), {'state': state, 'code': 'synthetic-code'})
            self.assertEqual(urlsplit(response.url).path, reverse('access_denied'))
            self.assertFalse(SocialAccount.objects.filter(uid=profile['sub']).exists())

    def test_application_login_does_not_reopen_existing_privileged_account(self):
        user = self.user('uninvited-staff')
        user.is_staff = True
        user.save(update_fields=['is_staff'])
        account = SocialAccount.objects.get(user=user)
        profile = {**account.extra_data, 'sub': account.uid}
        start = self.client.post(reverse('google_login'), {'next': reverse('workspace_applications')})
        state = parse_qs(urlsplit(start.url).query)['state'][0]
        with patch('allauth.socialaccount.providers.google.views.GoogleOAuth2Adapter.get_access_token_data',
                   return_value={'access_token': 'synthetic-token'}), \
             patch('allauth.socialaccount.providers.google.views.GoogleOAuth2Adapter._fetch_user_info', return_value=profile):
            response = self.client.get(reverse('google_callback'), {'state': state, 'code': 'synthetic-code'})
        self.assertEqual(urlsplit(response.url).path, reverse('access_denied'))
        self.assertNotIn('_auth_user_id', self.client.session)

    def test_email_gate_rate_limits_and_payment_approval(self):
        user = self.user('applicant')
        client = self.login(user)
        application = self.create_application(client)
        self.assertEqual(application.email, user.email)
        self.assertEqual(application.amount_paise, 199900)
        self.assertFalse(Hospital.objects.exists())
        detail = reverse('workspace_application', args=[application.pk])
        self.assertEqual(self.login(self.user('outsider')).get(detail).status_code, 404)
        self.assertRedirects(client.get(reverse('workspace_applications')), detail)
        self.assertIn('no-store', client.get(detail).headers['Cache-Control'])
        edit = {'action': 'edit', 'first_name': 'Synthetic', 'last_name': 'Applicant', 'workspace_name': 'Synthetic Practice',
                'city': 'Synthetic City', 'workspace_type': 'hospital', 'amount_paise': 1}
        self.assertRedirects(client.post(detail, edit), detail)
        application.refresh_from_db()
        self.assertEqual(application.amount_paise, 999900)
        self.assertRedirects(client.post(detail, {**edit, 'workspace_type': 'clinic'}), detail)
        with patch('users.application_views.secrets.randbelow', return_value=123456), \
             patch('users.application_views.send_application_email', return_value=True) as send:
            self.assertRedirects(client.post(detail, {'action': 'send'}), detail)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0], user.email)
            self.assertRedirects(client.post(detail, {'action': 'send'}), detail)
            self.assertEqual(send.call_count, 1)
            application.refresh_from_db()
            self.assertNotEqual(application.otp_digest, '123456')
            for _ in range(5):
                client.post(detail, {'action': 'verify', 'code': '000000'})
            client.post(detail, {'action': 'verify', 'code': '123456'})
            application.refresh_from_db()
            self.assertIsNone(application.email_verified_at)
            WorkspaceApplication.objects.filter(pk=application.pk).update(otp_sent_at=timezone.now()-timedelta(minutes=2))
            client.post(detail, {'action': 'send'})
            WorkspaceApplication.objects.filter(pk=application.pk).update(otp_expires_at=timezone.now()-timedelta(seconds=1))
            client.post(detail, {'action': 'verify', 'code': '123456'})
            application.refresh_from_db()
            self.assertIsNone(application.email_verified_at)
            WorkspaceApplication.objects.filter(pk=application.pk).update(otp_sent_at=timezone.now()-timedelta(minutes=2))
            client.post(detail, {'action': 'send'})
            client.post(detail, {'action': 'verify', 'code': '123456'})
        application.refresh_from_db()
        self.assertIsNotNone(application.email_verified_at)
        self.assertEqual(application.otp_digest, '')
        self.assertRedirects(client.post(detail, edit), detail)
        application.refresh_from_db()
        self.assertEqual(application.amount_paise, 199900)
        self.assertContains(client.get(detail), 'Continue to payment')

        operator = self.user('operator', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-operator')
        grant = reverse('grant_application_access', args=[application.pk])
        platform = self.login(operator, mfa=True)
        self.assertEqual(client.get(reverse('platform_applications')).status_code, 403)
        self.assertEqual(client.post(grant).status_code, 403)
        self.assertEqual(self.login(operator).post(grant).status_code, 403)
        self.assertEqual(platform.post(grant).status_code, 400)
        payment = ApplicationPayment.objects.create(application=application, provider_payment_id='synthetic-pay',
            provider_order_id='synthetic-order', amount_paise=199900, currency='INR', captured_at=timezone.now())
        self.assertEqual(platform.post(grant).status_code, 400)
        payment.live_mode = True
        payment.amount_paise = 1
        payment.save(update_fields=['live_mode', 'amount_paise'])
        self.assertEqual(platform.post(grant).status_code, 400)
        payment.amount_paise = 199900
        payment.refunded_at = timezone.now()
        payment.save(update_fields=['amount_paise', 'refunded_at'])
        self.assertEqual(platform.post(grant).status_code, 400)
        payment.refunded_at = None
        payment.save(update_fields=['refunded_at'])
        existing = Hospital.objects.create(name='Synthetic Existing Hospital')
        invitation = HospitalInvitation.objects.create(hospital=existing, email=user.email, role='doctor')
        self.assertEqual(platform.post(grant).status_code, 400)
        application.refresh_from_db()
        self.assertIsNone(application.approved_invitation_id)
        invitation.delete()
        existing.delete()
        with patch('users.application_views.send_application_email', return_value=True) as send:
            self.assertRedirects(platform.post(grant), reverse('platform_applications'))
            self.assertRedirects(platform.post(grant), reverse('platform_applications'))
            self.assertEqual(send.call_count, 1)
        application.refresh_from_db()
        self.assertEqual(Hospital.objects.count(), 1)
        invitation = application.approved_invitation
        self.assertEqual(invitation.hospital.workspace_type, Hospital.Type.CLINIC)
        self.assertEqual(HospitalInvitation.objects.count(), 1)
        self.assertFalse(invitation.hospital.memberships.exists())
        accept = reverse('accept_hospital_invitation', args=[invitation.pk])
        wrong_user = self.user('wrong-subject')
        wrong_account = SocialAccount.objects.get(user=wrong_user)
        wrong_account.extra_data['email'] = user.email
        wrong_account.save(update_fields=['extra_data'])
        self.assertEqual(self.login(wrong_user).post(accept).status_code, 403)
        self.assertEqual(client.post(accept).status_code, 302)
        self.assertEqual(invitation.hospital.memberships.get().user, user)

    def test_hospital_plan_approval_keeps_authenticator_requirement(self):
        user = self.user('hospital-applicant')
        client = self.login(user)
        application = self.create_application(client, 'hospital')
        self.assertEqual(application.amount_paise, 999900)
        application.email_verified_at = timezone.now()
        application.save(update_fields=['email_verified_at'])
        ApplicationPayment.objects.create(application=application, provider_payment_id='synthetic-hospital-pay',
            provider_order_id='synthetic-hospital-order', amount_paise=999900, currency='INR',
            captured_at=timezone.now(), live_mode=True)
        operator = self.user('hospital-operator', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-hospital-operator')
        with patch('users.application_views.send_application_email', return_value=False):
            self.assertEqual(self.login(operator, mfa=True).post(reverse('grant_application_access', args=[application.pk])).status_code, 302)
        application.refresh_from_db()
        self.assertEqual(application.approved_invitation.hospital.workspace_type, Hospital.Type.HOSPITAL)
        self.assertEqual(client.post(reverse('accept_hospital_invitation', args=[application.approved_invitation_id])).status_code, 403)

    def test_email_delivery_is_configured_and_rate_limited_even_after_failure(self):
        client = self.login(self.user('email-applicant'))
        application = self.create_application(client)
        detail = reverse('workspace_application', args=[application.pk])
        with patch('users.application_views.requests.post') as send:
            with override_settings(APPLICATION_EMAIL_API_KEY=''):
                self.assertContains(client.get(detail), 'Email verification is currently unavailable')
                self.assertContains(client.get(detail), '<button disabled>Send verification code</button>')
                self.assertContains(client.get(reverse('workspace_interest')), 'Email verification and payment collection are currently unavailable')
                self.assertEqual(client.post(detail, {'action': 'send'}).status_code, 302)
                send.assert_not_called()
            send.return_value.status_code = 503
            self.assertEqual(client.post(detail, {'action': 'send'}).status_code, 302)
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[0], 'https://api.resend.com/emails')
            self.assertEqual(send.call_args.kwargs['json']['to'], [application.email])
            self.assertEqual(client.post(detail, {'action': 'send'}).status_code, 302)
            self.assertEqual(send.call_count, 1)
            for _ in range(4):
                WorkspaceApplication.objects.filter(pk=application.pk).update(otp_sent_at=timezone.now()-timedelta(minutes=2))
                client.post(detail, {'action': 'send'})
            self.assertEqual(send.call_count, 5)
            WorkspaceApplication.objects.filter(pk=application.pk).update(otp_sent_at=timezone.now()-timedelta(minutes=2))
            client.post(detail, {'action': 'send'})
            self.assertEqual(send.call_count, 5)
        application.refresh_from_db()
        self.assertIsNone(application.email_verified_at)

    def test_manual_upi_qr_flow_and_authorization(self):
        tiny_png = (
            'data:image/png;base64,'
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
        )
        applicant = self.user('qr-applicant')
        other = self.user('qr-other')
        operator = self.user('qr-operator', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-qr-operator')
        client = self.login(applicant)
        application = self.create_application(client, 'clinic')
        detail = reverse('workspace_application', args=[application.pk])
        qr_url = reverse('workspace_application_qr', args=[application.pk])
        verify_url = reverse('verify_manual_application_payment', args=[application.pk])
        grant_url = reverse('grant_application_access', args=[application.pk])

        # Disabled by default: QR hidden, 404 on QR route, manual actions rejected.
        self.assertEqual(client.get(qr_url).status_code, 404)
        self.assertEqual(client.post(detail, {'action': 'submit_manual_payment', 'sender_name': 'Dr. Test'}).status_code, 400)
        self.assertEqual(self.login(operator, mfa=True).post(verify_url, {'confirm_receipt': str(application.pk)}).status_code, 404)

        with override_settings(
            MANUAL_UPI_QR_ENABLED=True,
            MANUAL_UPI_QR_IMAGE_DATA=tiny_png,
            MANUAL_UPI_PAYEE_NAME='Clinic Payee',
            APPLICATION_EMAIL_API_KEY='',
        ):
            # Available even while email verification is disabled.
            interest = client.get(reverse('workspace_interest'))
            self.assertContains(interest, 'Temporary UPI QR payment is available.')
            page = client.get(detail)
            self.assertContains(page, qr_url)
            self.assertContains(page, 'Clinic Payee')
            self.assertContains(page, '₹1999')

            # QR endpoint is private (no-store, nosniff) and scoped to owner or MFA platform admin.
            qr_resp = client.get(qr_url)
            self.assertEqual(qr_resp.status_code, 200)
            self.assertEqual(qr_resp['Content-Type'], 'image/png')
            self.assertIn('no-store', qr_resp['Cache-Control'])
            self.assertEqual(qr_resp['X-Content-Type-Options'], 'nosniff')
            self.assertEqual(self.login(other).get(qr_url).status_code, 404)
            self.assertEqual(self.login(operator).get(qr_url).status_code, 403)  # MFA required
            self.assertEqual(self.login(operator, mfa=True).get(qr_url).status_code, 200)

            # Invalid sender name is rejected.
            self.assertEqual(client.post(detail, {'action': 'submit_manual_payment', 'sender_name': ''}).status_code, 200)
            application.refresh_from_db()
            self.assertIsNone(application.manual_payment_submitted_at)

            # Applicant submits sender name + optional UTR; cannot self-verify or grant.
            self.assertRedirects(
                client.post(detail, {'action': 'submit_manual_payment', 'sender_name': 'Asha Clinic', 'reference': 'UTR123456'}),
                detail,
            )
            application.refresh_from_db()
            self.assertEqual(application.manual_payment_sender_name, 'Asha Clinic')
            self.assertEqual(application.manual_payment_reference, 'UTR123456')
            self.assertIsNotNone(application.manual_payment_submitted_at)
            self.assertFalse(application.manual_payment_verified)
            self.assertFalse(application.can_grant_access)
            self.assertEqual(client.post(verify_url, {'confirm_receipt': str(application.pk)}).status_code, 403)
            self.assertEqual(self.login(operator).post(verify_url, {'confirm_receipt': str(application.pk)}).status_code, 403)

            # Platform admin with MFA sees details, must confirm checkbox, then verifies.
            platform = self.login(operator, mfa=True)
            listing = platform.get(reverse('platform_applications'))
            self.assertContains(listing, 'Asha Clinic')
            self.assertContains(listing, 'UTR123456')
            self.assertEqual(platform.post(verify_url).status_code, 400)
            self.assertRedirects(
                platform.post(verify_url, {'confirm_receipt': str(application.pk)}),
                reverse('platform_applications'),
            )
            application.refresh_from_db()
            self.assertTrue(application.manual_payment_verified)
            self.assertEqual(application.manual_payment_verified_by, operator)
            self.assertFalse(ApplicationPayment.objects.filter(application=application).exists())

            # Grant Access works idempotently with manual verification and without email verification.
            with patch('users.application_views.send_application_email', return_value=False):
                self.assertRedirects(platform.post(grant_url), reverse('platform_applications'))
                self.assertRedirects(platform.post(grant_url), reverse('platform_applications'))
            application.refresh_from_db()
            self.assertIsNotNone(application.approved_invitation_id)
            self.assertEqual(application.approved_invitation.hospital.workspace_type, Hospital.Type.CLINIC)
            self.assertFalse(application.email_verified_at)

    def test_manual_upi_uri_renders_private_qr_png_with_exact_amount(self):
        applicant = self.user('upi-uri-applicant')
        client = self.login(applicant)
        application = self.create_application(client, 'hospital')
        qr_url = reverse('workspace_application_qr', args=[application.pk])
        with override_settings(
            MANUAL_UPI_QR_ENABLED=True,
            MANUAL_UPI_UPI_URI='upi://pay?pa=synthetic@upi&pn=Clinic&cu=INR',
            MANUAL_UPI_QR_IMAGE_DATA='',
        ):
            page = client.get(reverse('workspace_application', args=[application.pk]))
            self.assertContains(page, qr_url)
            qr_resp = client.get(qr_url)
            self.assertEqual(qr_resp.status_code, 200)
            self.assertEqual(qr_resp['Content-Type'], 'image/png')
            self.assertIn('no-store', qr_resp['Cache-Control'])
            self.assertTrue(qr_resp.content.startswith(b'\x89PNG\r\n\x1a\n'))
            from users.application_views import build_manual_upi_uri
            uri = build_manual_upi_uri(application.amount_rupees)
            self.assertIn('am=9999.00', uri)
            self.assertIn('pa=synthetic%40upi', uri)

    def test_manual_bharatqr_payload_renders_verbatim_png(self):
        applicant = self.user('bharatqr-applicant')
        client = self.login(applicant)
        application = self.create_application(client, 'clinic')
        qr_url = reverse('workspace_application_qr', args=[application.pk])
        sample_payload = '00020101021126SYNTHETICMERCHANTPAYLOAD6304ABCD'
        with override_settings(
            MANUAL_UPI_QR_ENABLED=True,
            MANUAL_UPI_UPI_URI=sample_payload,
            MANUAL_UPI_QR_IMAGE_DATA='',
        ):
            from users.application_views import build_manual_upi_payload
            self.assertEqual(build_manual_upi_payload(application.amount_rupees), sample_payload)
            qr_resp = client.get(qr_url)
            self.assertEqual(qr_resp.status_code, 200)
            self.assertEqual(qr_resp['Content-Type'], 'image/png')
            self.assertTrue(qr_resp.content.startswith(b'\x89PNG\r\n\x1a\n'))

    def test_manual_payment_locks_plan_type_and_supports_flag_mismatch(self):
        applicant = self.user('mismatch-applicant')
        operator = self.user('mismatch-operator', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-mismatch-operator')
        client = self.login(applicant)
        application = self.create_application(client, 'clinic')
        detail = reverse('workspace_application', args=[application.pk])
        reset_url = reverse('reset_manual_application_payment', args=[application.pk])
        with override_settings(MANUAL_UPI_QR_ENABLED=True, MANUAL_UPI_UPI_URI='upi://pay?pa=synthetic@upi&cu=INR'):
            self.assertRedirects(
                client.post(detail, {'action': 'submit_manual_payment', 'sender_name': 'Wrong Name', 'reference': 'BADUTR'}),
                detail,
            )
            # Switching Clinic -> Hospital after submission is blocked.
            resp = client.post(detail, {
                'action': 'edit',
                'first_name': application.first_name,
                'last_name': application.last_name,
                'workspace_type': 'hospital',
                'workspace_name': application.workspace_name,
                'city': application.city,
                'contact_number': '',
            })
            self.assertEqual(resp.status_code, 200)
            self.assertContains(resp, 'cannot be changed after submitting payment details')
            application.refresh_from_db()
            self.assertEqual(application.workspace_type, 'clinic')
            self.assertEqual(application.amount_paise, 199900)

            # Non-admin and non-MFA cannot flag mismatch.
            self.assertEqual(client.post(reset_url).status_code, 403)
            self.assertEqual(self.login(operator).post(reset_url).status_code, 403)

            # MFA platform admin flags mismatch -> clears submitted timestamp for resubmission.
            platform = self.login(operator, mfa=True)
            self.assertRedirects(platform.post(reset_url), reverse('platform_applications'))
            application.refresh_from_db()
            self.assertIsNone(application.manual_payment_submitted_at)
