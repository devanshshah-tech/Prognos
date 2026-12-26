from datetime import timedelta
from io import StringIO
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlencode, urlsplit

from allauth.account.internal.flows.login import record_authentication
from allauth.account.models import EmailAddress
from allauth.core.context import request_context
from allauth.mfa.models import Authenticator
from allauth.mfa.totp.internal.auth import format_hotp_value, hotp_value, yield_hotp_counters_from_time
from allauth.socialaccount.models import SocialAccount, SocialLogin
from cryptography.fernet import Fernet
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, RequestFactory, TestCase, override_settings
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from .adapters import InvitedSocialAdapter
from .models import (
    AssistantAccess, AuditEvent, Hospital, HospitalAssignment, HospitalDriveAttempt, HospitalDriveConnection, HospitalEvent, HospitalInvitation,
    HospitalMembership, Patient, Photo, PlatformAdministrator, Visit, VisitReviewGrant,
)
from .drive_storage import DriveStorageError
from .workspace_drive import SCOPES, RevokedHospitalDriveGrant, configured, credentials_for, encrypt_credentials
from .tests import submission, synthetic_photo


@override_settings(HOSPITAL_WORKSPACES_ENABLED=True, STORAGES={
    'default': {'BACKEND': 'users.storage.PrivateFileStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
})
class HospitalWorkspaceTests(TestCase):
    def setUp(self):
        self.anand = Hospital.objects.create(name='Synthetic Anand')
        self.other = Hospital.objects.create(name='Synthetic Other')
        self.owner = self.user('owner', mfa=True)
        self.other_owner = self.user('other-owner', mfa=True)
        self.member(self.anand, self.owner, 'owner')
        self.member(self.other, self.other_owner, 'owner')

    def user(self, label, *, mfa=False):
        address = f'{label}@example.test'
        user = get_user_model().objects.create_user(label, email=address)
        SocialAccount.objects.create(user=user, provider='google', uid=f'subject-{label}',
            extra_data={'email': address, 'email_verified': True, 'hd': 'example.test'})
        if mfa:
            Authenticator.objects.create(user=user, type=Authenticator.Type.TOTP, data={})
        return user

    def member(self, hospital, user, role, **kwargs):
        return HospitalMembership.objects.create(hospital=hospital, user=user, role=role,
            google_subject=f'subject-{user.username}', can_treat=role == 'doctor', **kwargs)

    def login(self, user, *, mfa=False, client=None, subject=None):
        client = client or self.client
        client.force_login(user)
        request = RequestFactory().get('/')
        request.session = client.session
        record_authentication(request, user, 'socialaccount', provider='google',
                              uid=subject or f'subject-{user.username}')
        if mfa:
            record_authentication(request, user, 'mfa')
        request.session.save()
        return client

    def test_doctor_can_sign_out_from_the_workspace_home(self):
        doctor = self.user('workspace-doctor')
        self.member(self.anand, doctor, 'doctor')
        client = self.login(doctor, client=Client(enforce_csrf_checks=True))
        home = reverse('index')
        workspace = reverse('hospital_home', args=[self.anand.pk])
        logout = reverse('account_logout')
        self.assertRedirects(client.get(home), workspace)
        dashboard = client.get(workspace)
        self.assertContains(dashboard, f'<form method="post" action="{logout}">')
        self.assertContains(dashboard, '>Sign out</button>')
        self.assertEqual(client.post(logout).status_code, 403)
        self.assertRedirects(client.post(logout, HTTP_X_CSRFTOKEN=client.cookies['csrftoken'].value), home)
        public_home = client.get(home)
        self.assertContains(public_home, 'Sign in with Google')
        self.assertNotContains(public_home, f'action="{logout}"')
        self.assertEqual(client.get(workspace).status_code, 302)

    @override_settings(WORKSPACE_APPLICATIONS_ENABLED=True)
    def test_member_navigation_uses_workspace_type_and_hides_applications(self):
        clinic = Hospital.objects.create(name='Synthetic Clinic', workspace_type=Hospital.Type.CLINIC)
        self.member(clinic, self.other_owner, 'owner')
        for role in ('doctor', 'assistant'):
            self.member(self.anand, self.user(role), role)
        for member in HospitalMembership.objects.filter(hospital=self.anand):
            self.login(member.user, mfa=member.role == 'owner')
            page = self.client.get(reverse('index'), follow=True)
            self.assertNotContains(page, reverse('workspace_interest'))
            self.assertNotContains(page, 'Hospital and clinic workspaces')
            if member.role == 'owner':
                self.assertContains(page, '>Hospital Workspace</a>')
        self.login(self.other_owner, mfa=True)
        self.assertContains(self.client.get(reverse('index')), '>Choose Workspace</a>')
        HospitalMembership.objects.filter(user=self.other_owner, hospital=self.other).update(active=False)
        page = self.client.get(reverse('index'), follow=True)
        self.assertNotContains(page, reverse('workspace_interest'))
        self.assertContains(page, 'Clinic settings')
        self.other_owner.user_permissions.add(Permission.objects.get(codename='compare_patients'))
        page = self.client.get(reverse('index'))
        self.assertContains(page, '>Clinic Workspace</a>')
        self.assertNotContains(page, reverse('workspace_interest'))
        self.member(clinic, self.owner, 'assistant')
        HospitalMembership.objects.filter(user=self.owner, hospital=self.anand).update(active=False)
        self.login(self.owner)
        self.assertContains(self.client.get(reverse('workspace_list')), '<h1>Clinic Workspace</h1>')

    def test_workspace_directory_opens_only_active_admin_workspace_without_pending_invitations(self):
        self.login(self.owner, mfa=True)
        directory = reverse('workspace_list')
        home = reverse('hospital_home', args=[self.anand.pk])
        self.assertContains(self.client.get(reverse('index')), f'href="{directory}"')
        self.assertRedirects(self.client.get(directory), home)

        invitation = HospitalInvitation.objects.create(hospital=self.other, email=self.owner.email, role='owner')
        page = self.client.get(directory)
        self.assertContains(page, home)
        self.assertContains(page, reverse('accept_hospital_invitation', args=[invitation.pk]))
        invitation.expires_at = timezone.now() - timedelta(seconds=1)
        invitation.save(update_fields=['expires_at'])
        self.assertRedirects(self.client.get(directory), home)

        # Any additional membership must remain selectable, even with a different role.
        second = self.member(self.other, self.owner, 'doctor')
        self.assertContains(self.client.get(directory), reverse('hospital_home', args=[self.other.pk]))
        second.active = False
        second.save(update_fields=['active'])
        self.assertRedirects(self.client.get(directory), home)
        second.active = True
        second.save(update_fields=['active'])
        self.other.active = False
        self.other.save(update_fields=['active'])
        self.assertRedirects(self.client.get(directory), home)

        # Platform enrollment and management remain accessible from the directory.
        platform = PlatformAdministrator.objects.create(email=self.owner.email)
        self.assertContains(self.client.get(directory), 'Activate platform administrator access')
        platform.google_subject = 'subject-owner'
        platform.save(update_fields=['google_subject'])
        self.assertContains(self.client.get(directory), 'Platform administrators')

    def test_workspace_directory_does_not_redirect_unverified_or_non_admin_members(self):
        directory = reverse('workspace_list')
        self.login(self.owner, mfa=True, subject='unverified-subject')
        self.assertContains(self.client.get(directory), 'You have no active workspace memberships')
        doctor = self.user('directory-doctor')
        self.member(self.anand, doctor, 'doctor')
        self.login(doctor)
        self.assertContains(self.client.get(directory), reverse('hospital_home', args=[self.anand.pk]))

    @override_settings(HOSPITAL_WORKSPACES_ENABLED=False)
    def test_clinic_owner_onboarding_capture_assistant_and_revocation(self):
        operator = self.user('clinic-operator', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-clinic-operator')
        doctor = self.user('clinic-doctor')
        assistant = self.user('clinic-assistant')
        platform = self.login(operator, mfa=True, client=Client())
        self.assertEqual(platform.post(reverse('platform_hospitals'), {
            'name': 'Synthetic Clinic', 'workspace_type': 'clinic', 'time_zone': 'Asia/Kolkata',
            'owner_email': doctor.email}).status_code, 302)
        clinic = Hospital.objects.get(name='Synthetic Clinic')
        invitation = HospitalInvitation.pending().get(hospital=clinic)
        self.assertEqual(invitation.role_label, 'Clinic doctor')
        owner_client = self.login(doctor, client=Client())
        accept = reverse('accept_hospital_invitation', args=[invitation.pk])
        self.assertEqual(owner_client.post(accept).status_code, 302)
        self.assertFalse(Authenticator.objects.filter(user=doctor).exists())
        clinic.refresh_from_db()
        member = clinic.memberships.get(user=doctor)
        self.assertTrue(member.can_treat)
        self.assertEqual(clinic.default_doctor, member)
        home = reverse('hospital_home', args=[clinic.pk])
        capture = reverse('workspace_submit_patient_details', args=[clinic.pk])
        access = reverse('hospital_assistant_access', args=[clinic.pk])
        self.assertRedirects(owner_client.get(reverse('index')), home)
        self.assertContains(owner_client.get(home), 'Clinic doctor')
        self.assertContains(owner_client.get(home), 'Photo storage')
        self.assertContains(owner_client.get(home), 'connect Google Drive using your same Gmail account')
        self.assertNotContains(owner_client.get(home), 'Sign in with your authenticator')
        self.assertEqual(owner_client.get(capture).status_code, 404)
        redirect_uri = 'https://records.example.test' + reverse('hospital_drive_callback')
        with override_settings(HOSPITAL_DRIVE_CLIENT_ID='synthetic-client', HOSPITAL_DRIVE_CLIENT_SECRET='test-secret',
                HOSPITAL_DRIVE_REDIRECT_URI=redirect_uri, HOSPITAL_DRIVE_KEYS=[Fernet.generate_key().decode()]):
            start = owner_client.post(reverse('begin_drive_connection', args=[clinic.pk]))
            state = parse_qs(urlsplit(start.url).query)['state'][0]
            def verify(connection, credentials, known, sample):
                connection.root_id = 'synthetic_root'
            with patch('users.workspace_drive_views.verified_credentials', return_value=Credentials(
                    'synthetic-access', refresh_token='synthetic-refresh', scopes=SCOPES)), \
                    patch('users.workspace_drive_views.verify_drive', side_effect=verify):
                self.assertEqual(owner_client.get(reverse('hospital_drive_callback'), {'state':state, 'code':'test'}).status_code, 302)
        clinic.refresh_from_db()
        self.assertTrue(clinic.clinical_enabled)
        page = owner_client.get(home)
        for button in ('New patient visit', 'Recent visits', 'Find records and compare photos', 'Manage Assistants', 'Clinic settings'):
            self.assertContains(page, button)
        self.assertNotContains(page, 'Manage staff')
        self.assertNotContains(page, 'Organization Records')
        settings_url = reverse('hospital_settings', args=[clinic.pk])
        self.assertEqual(owner_client.post(settings_url, {'name':clinic.name, 'time_zone':clinic.time_zone,
            'default_doctor': self.anand.memberships.get().pk}).status_code, 302)
        clinic.refresh_from_db()
        self.assertEqual(clinic.default_doctor, member)
        self.assertEqual(owner_client.post(reverse('hospital_staff', args=[clinic.pk]), {'email':assistant.email}).status_code, 400)
        sites = reverse('hospital_events', args=[clinic.pk])
        self.assertEqual(owner_client.get(sites).status_code, 200)
        self.assertEqual(owner_client.post(reverse('add_hospital_event', args=[clinic.pk]), {
            'name':'Synthetic camp', 'kind':'camp'}).status_code, 302)
        event = clinic.events.get(name='Synthetic camp')
        self.assertEqual(owner_client.post(reverse('edit_hospital_event', args=[clinic.pk, event.pk]), {
            'name':'Synthetic changed camp', 'kind':'camp'}).status_code, 302)
        self.assertEqual(owner_client.post(reverse('archive_hospital_event', args=[clinic.pk, event.pk])).status_code, 302)
        self.assertEqual(owner_client.post(access, {'emails':assistant.email, 'reason':'Synthetic assistant'}).status_code, 302)
        invited = HospitalInvitation.pending().get(hospital=clinic, email=assistant.email)
        self.assertEqual(invited.assistant_batch, '')
        assistant_client = self.login(assistant, client=Client())
        self.assertEqual(assistant_client.post(reverse('accept_hospital_invitation', args=[invited.pk])).status_code, 302)
        self.assertEqual(assistant_client.get(access).status_code, 403)
        form = assistant_client.get(capture).context['form']
        self.assertTrue(form.fields['treating_doctor'].disabled)
        self.assertEqual(form['treating_doctor'].value(), member.pk)
        self.assertNotIn('roll_number', form.fields)
        self.assertNotIn('academic_year', form.fields)
        foreign = self.member(self.other, self.user('clinic-foreign-doctor'), 'doctor')
        with patch('users.workspace_drive.HospitalDriveStorage.save', return_value='drive/synthetic_photo'):
            for client in (owner_client, assistant_client):
                payload = submission(treating_doctor=foreign.pk, patient_images=synthetic_photo())
                payload.pop('roll_number', None)
                payload.pop('academic_year', None)
                result = client.post(capture, payload, HTTP_ACCEPT='application/json')
                self.assertEqual(result.status_code, 201)
        self.assertEqual(Visit.objects.filter(patient__hospital=clinic, treating_doctor=member).count(), 2)
        visit = Visit.objects.filter(patient__hospital=clinic).first()
        self.assertEqual(visit.treatment_site_name, 'Clinic')
        recent = reverse('workspace_recent_visits', args=[clinic.pk])
        self.assertContains(owner_client.get(recent), 'Clinic')
        self.assertEqual(assistant_client.get(recent).status_code, 403)
        outsider = self.login(self.other_owner, mfa=True, client=Client())
        self.assertEqual(outsider.get(recent).status_code, 404)
        thumbnail = reverse('workspace_private_thumbnail', args=[clinic.pk, visit.photos.first().pk])
        self.assertEqual(owner_client.get(thumbnail).status_code, 200)
        self.assertEqual(assistant_client.get(thumbnail).status_code, 403)
        self.assertEqual(outsider.get(thumbnail).status_code, 404)
        self.assertEqual(self.login(doctor, client=Client()).get(thumbnail).status_code, 200)
        self.assertEqual(self.login(doctor, client=Client(), subject='unverified-subject').get(thumbnail).status_code, 404)
        self.member(self.anand, doctor, 'owner')
        Hospital.objects.filter(pk=self.anand.pk).update(clinical_enabled=True)
        self.assertEqual(owner_client.get(reverse('hospital_settings', args=[self.anand.pk])).status_code, 403)
        self.assertEqual(owner_client.get(reverse('hospital_drive_settings', args=[self.anand.pk])).status_code, 403)
        self.assertEqual(owner_client.get(reverse('workspace_recent_visits', args=[self.anand.pk])).status_code, 403)
        self.assertEqual(owner_client.get(recent).status_code, 200)
        assistant_member = clinic.memberships.get(user=assistant)
        self.assertEqual(owner_client.post(access, {'action':'revoke', 'members':[assistant_member.pk], 'reason':'Synthetic revoke'}).status_code, 302)
        self.assertEqual(assistant_client.get(capture).status_code, 404)
        connection_id = clinic.drive_connections.get().pk
        photo_ids = set(Photo.objects.filter(visit__patient__hospital=clinic).values_list('pk', flat=True))
        self.assertEqual(platform.post(reverse('platform_hospital_access', args=[clinic.pk]), {
            'action':'upgrade', 'confirm_upgrade':clinic.pk}).status_code, 302)
        clinic.refresh_from_db()
        self.assertEqual(clinic.workspace_type, Hospital.Type.HOSPITAL)
        self.assertEqual(clinic.drive_connections.get().pk, connection_id)
        self.assertEqual(clinic.default_doctor_id, member.pk)
        self.assertEqual(set(Photo.objects.filter(visit__patient__hospital=clinic).values_list('pk', flat=True)), photo_ids)
        self.assertEqual(owner_client.get(recent).status_code, 403)
        self.assertContains(owner_client.get(settings_url), 'Set up authenticator', status_code=403)
        self.assertEqual(owner_client.get(reverse('mfa_activate_totp')).status_code, 200)
        Authenticator.objects.create(user=doctor, type=Authenticator.Type.TOTP, data={})
        self.login(doctor, mfa=True, client=owner_client)
        self.assertEqual(owner_client.get(recent).status_code, 200)

    def test_clinic_single_owner_and_confirmed_upgrade(self):
        operator = self.user('clinic-upgrade-operator', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-clinic-upgrade-operator')
        doctor = self.user('clinic-upgrade-doctor', mfa=True)
        another = self.user('clinic-upgrade-other', mfa=True)
        clinic = Hospital.objects.create(name='Synthetic Upgrade Clinic', workspace_type=Hospital.Type.CLINIC)
        invitation = HospitalInvitation.objects.create(hospital=clinic, email=doctor.email, role='owner')
        platform = self.login(operator, mfa=True, client=Client())
        manage = reverse('platform_hospital_access', args=[clinic.pk])
        self.assertContains(platform.post(manage, {'action':'invite', 'owner_email':another.email}), 'A clinic supports one doctor')
        doctor_client = self.login(doctor, mfa=True, client=Client())
        self.assertEqual(doctor_client.post(reverse('accept_hospital_invitation', args=[invitation.pk])).status_code, 302)
        self.assertContains(doctor_client.get(reverse('hospital_home', args=[clinic.pk])), 'Manage sign-in authenticator')
        self.assertTrue(Authenticator.objects.filter(user=doctor).exists())
        clinic.refresh_from_db()
        member = clinic.default_doctor
        redundant = HospitalInvitation.objects.create(hospital=clinic, email=another.email, role='owner')
        self.assertEqual(self.login(another, mfa=True, client=Client()).post(
            reverse('accept_hospital_invitation', args=[redundant.pk])).status_code, 409)
        self.assertEqual(platform.post(manage, {'action':'revoke_owner', 'member_id':member.pk}).status_code, 302)
        member.refresh_from_db()
        self.assertTrue(member.active)
        self.assertEqual(doctor_client.post(manage, {'action':'upgrade','confirm_upgrade':clinic.pk}).status_code, 403)
        self.assertEqual(platform.post(manage, {'action':'upgrade'}).status_code, 400)
        self.assertEqual(platform.post(manage, {'action':'upgrade','confirm_upgrade':clinic.pk}).status_code, 302)
        clinic.refresh_from_db()
        self.assertFalse(clinic.is_clinic)
        self.assertEqual(clinic.default_doctor_id, member.pk)
        self.assertEqual(clinic.memberships.count(), 1)
        self.assertEqual(self.login(another, mfa=True, client=Client()).post(
            reverse('accept_hospital_invitation', args=[redundant.pk])).status_code, 302)
        self.assertEqual(clinic.memberships.filter(role='owner').count(), 2)

    def test_clinic_drive_callback_rechecks_mfa_after_upgrade(self):
        operator = self.user('clinic-drive-upgrade-platform', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-clinic-drive-upgrade-platform')
        doctor = self.user('clinic-drive-upgrade-doctor')
        clinic = Hospital.objects.create(name='Synthetic Clinic', workspace_type=Hospital.Type.CLINIC)
        invitation = HospitalInvitation.objects.create(hospital=clinic, email=doctor.email, role='owner')
        client = self.login(doctor, client=Client())
        self.assertEqual(client.post(reverse('accept_hospital_invitation', args=[invitation.pk])).status_code, 302)
        callback = reverse('hospital_drive_callback')
        with override_settings(HOSPITAL_DRIVE_CLIENT_ID='synthetic-client', HOSPITAL_DRIVE_CLIENT_SECRET='test-secret',
                HOSPITAL_DRIVE_REDIRECT_URI='https://records.example.test' + callback,
                HOSPITAL_DRIVE_KEYS=[Fernet.generate_key().decode()]):
            start = client.post(reverse('begin_drive_connection', args=[clinic.pk]))
            self.assertEqual(start.status_code, 302)
            state = parse_qs(urlsplit(start.url).query)['state'][0]
            platform = self.login(operator, mfa=True, client=Client())
            self.assertEqual(platform.post(reverse('platform_hospital_access', args=[clinic.pk]), {
                'action':'upgrade', 'confirm_upgrade':clinic.pk}).status_code, 302)
            with patch('users.workspace_drive_views.verified_credentials') as verify:
                self.assertEqual(client.get(callback, {'state':state, 'code':'test'}).status_code, 403)
                verify.assert_not_called()
            self.assertContains(client.get(reverse('hospital_settings', args=[clinic.pk])), 'Set up authenticator', status_code=403)
            self.assertEqual(client.get(reverse('mfa_activate_totp')).status_code, 200)
        self.assertFalse(clinic.drive_connections.exists())

    def test_signed_in_header_shows_the_role_for_the_current_hospital(self):
        clinician = self.user('multiple-workspace-roles')
        self.member(self.anand, clinician, 'doctor')
        self.member(self.other, clinician, 'assistant')
        self.login(clinician)
        capture = reverse('workspace_submit_patient_details', args=[self.anand.pk])
        self.assertContains(self.client.get(capture), '<span class="role-badge">Doctor</span>')
        assistant_home = reverse('hospital_home', args=[self.other.pk])
        self.assertContains(self.client.get(assistant_home), '<span class="role-badge">Assistant</span>')
        self.assertNotContains(self.client.get(assistant_home), '<span class="role-badge">Doctor</span>')
        admin = self.login(self.owner, mfa=True, client=Client())
        staff = admin.get(reverse('hospital_staff', args=[self.anand.pk]))
        self.assertContains(staff, '<span class="role-badge">Hospital administrator</span>')
        admin_site_user = self.user('legacy-django-admin')
        admin_site_user.is_staff = True
        admin_site_user.save(update_fields=['is_staff'])
        admin_site_user.user_permissions.add(Permission.objects.get(codename='change_assistantaccess'))
        admin.force_login(admin_site_user)
        self.assertContains(admin.get(reverse('admin:index')), '<strong>Admin</strong>')

    def test_platform_bootstrap_requires_verified_google_subject_and_mfa(self):
        operator = self.user('operator', mfa=True)
        with patch.dict('os.environ', {'PLATFORM_SUPERADMIN_EMAILS': f'{operator.email},other-operator@example.test'}):
            output = StringIO()
            call_command('bootstrap_platform_admins', stdout=output)
            call_command('bootstrap_platform_admins', stdout=output)
        self.assertEqual(PlatformAdministrator.objects.count(), 2)
        self.assertNotIn(operator.email, output.getvalue())
        self.login(operator)
        self.assertEqual(self.client.post(reverse('enroll_platform_admin')).status_code, 403)
        self.login(operator, mfa=True)
        self.assertEqual(self.client.post(reverse('enroll_platform_admin')).status_code, 302)
        self.assertEqual(PlatformAdministrator.objects.get(email=operator.email).google_subject, 'subject-operator')
        response = self.client.post(reverse('platform_hospitals'), {
            'name': 'Synthetic Client', 'time_zone': 'Asia/Kolkata', 'owner_email': self.other_owner.email,
        })
        self.assertEqual(response.status_code, 302)
        hospital = Hospital.objects.get(name='Synthetic Client')
        self.assertTrue(HospitalInvitation.pending().filter(hospital=hospital, email=self.other_owner.email).exists())
        self.assertContains(self.client.get(reverse('hospital_home', args=[hospital.pk])), 'Read-only clinical access')
        self.assertEqual(self.client.get('/accounts/password/reset/').status_code, 404)

    @override_settings(HOSPITAL_WORKSPACES_ENABLED=False)
    def test_platform_invitation_and_first_authenticator_with_workspaces_disabled(self):
        operator = get_user_model().objects.create_user('standalone-operator', email='synthetic-operator@gmail.com')
        invited = self.user('standalone-invited', mfa=True)
        with patch.dict('os.environ', {'PLATFORM_SUPERADMIN_EMAILS': operator.email}):
            call_command('bootstrap_platform_admins', stdout=StringIO())
        administrators = reverse('platform_administrators')
        enroll = reverse('enroll_platform_admin')
        totp = reverse('mfa_activate_totp')
        recovery = reverse('mfa_view_recovery_codes')
        reauthenticate = reverse('mfa_reauthenticate')

        subject = 'subject-standalone-operator'
        google_login = SocialLogin(
            user=get_user_model()(email=operator.email),
            account=SocialAccount(provider='google', uid=subject,
                                  extra_data={'email': operator.email, 'email_verified': True}),
            email_addresses=[EmailAddress(email=operator.email, verified=True)],
        )
        google_login.lookup()
        self.assertEqual(google_login.user.pk, operator.pk)
        self.assertFalse(SocialAccount.objects.filter(user=operator).exists())
        InvitedSocialAdapter().pre_social_login(None, google_login)
        self.assertTrue(SocialAccount.objects.filter(user=operator, provider='google', uid=subject).exists())

        self.login(invited, mfa=True)
        self.assertEqual(self.client.get(administrators).status_code, 403)
        self.assertEqual(self.client.get(enroll).status_code, 404)
        self.login(operator)
        self.assertContains(self.client.get(reverse('index')), 'Activate platform administrator access')
        self.assertContains(self.client.get(enroll), 'Set up authenticator')
        self.assertEqual(self.client.get(totp).status_code, 200)
        with override_settings(ACCOUNT_REAUTHENTICATION_TIMEOUT=0):
            self.assertNotContains(self.client.get(enroll), 'Set up authenticator')
            self.assertEqual(self.client.get(totp).status_code, 403)
        self.assertEqual(self.client.post(enroll).status_code, 403)

        secret = self.client.get(totp).context['form'].secret
        counter = next(yield_hotp_counters_from_time())
        code = format_hotp_value(hotp_value(secret, counter))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertRedirects(self.client.post(totp, {'code': code}), recovery, fetch_redirect_response=False)
        self.assertTrue(Authenticator.objects.filter(user=operator, type=Authenticator.Type.TOTP).exists())
        self.assertEqual(self.client.post(enroll).status_code, 403)
        self.assertContains(self.client.get(enroll), 'Verify with authenticator')

        challenge = f'{reauthenticate}?{urlencode({"next": recovery})}'
        self.assertRedirects(self.client.get(recovery), challenge)
        prompt = self.client.get(challenge)
        self.assertContains(prompt, 'Enter a code from your authenticator app to view your recovery codes.')
        self.assertNotContains(prompt, 'A new set of recovery codes has been generated')
        self.assertNotContains(prompt, 'Unused recovery codes')
        self.assertEqual(self.client.post(reverse('account_request_reauthentication_code')).status_code, 403)
        verification_code = format_hotp_value(hotp_value(secret, next(yield_hotp_counters_from_time())))
        self.assertRedirects(self.client.post(reauthenticate, {'code': verification_code, 'next': recovery}),
                             recovery, fetch_redirect_response=False)
        recovered = self.client.get(recovery)
        self.assertContains(recovered, 'This is the only time this set will be shown.')
        self.assertContains(recovered, 'Unused recovery codes')
        self.assertContains(recovered, '<a class="button secondary" href="/">Back to home</a>', html=True)
        self.assertTrue(recovered.context['can_view_codes'])
        self.assertIn('no-store', recovered.headers['Cache-Control'])
        self.assertNotContains(self.client.get(recovery), 'Unused recovery codes')
        self.assertRedirects(self.client.post(enroll), administrators)
        self.assertContains(self.client.get(reverse('index')), 'Platform administrator')
        self.assertEqual(self.client.get(reverse('platform_hospitals')).status_code, 200)
        self.assertEqual(self.client.get(reverse('doctor_search')).status_code, 403)

        self.assertRedirects(self.client.post(administrators, {'email': invited.email.upper()}), administrators)
        pending = PlatformAdministrator.objects.get(email=invited.email)
        self.assertIsNone(pending.google_subject)
        revoke = reverse('revoke_platform_invitation', args=[pending.pk])
        self.assertRedirects(self.client.post(revoke), administrators)
        pending.refresh_from_db()
        self.assertFalse(pending.active)
        self.assertRedirects(self.client.post(administrators, {'email': invited.email}), administrators)
        self.login(invited, mfa=True)
        self.assertRedirects(self.client.post(enroll), administrators)
        self.assertEqual(self.client.post(revoke).status_code, 404)
        self.client.logout()
        self.login(invited)
        self.assertEqual(self.client.get(administrators).status_code, 403)

    @override_settings(HOSPITAL_WORKSPACES_ENABLED=False)
    def test_revoke_another_platform_administrator_ends_existing_platform_session(self):
        operator = self.user('revoking-admin', mfa=True)
        removed = self.user('removed-admin', mfa=True)
        operator_role = PlatformAdministrator.objects.create(
            email=operator.email, google_subject='subject-revoking-admin')
        removed_role = PlatformAdministrator.objects.create(
            email=removed.email, google_subject='subject-removed-admin')
        removed.user_permissions.add(Permission.objects.get(codename='compare_patients'))
        administrators = reverse('platform_administrators')
        revoke = reverse('revoke_platform_administrator', args=[removed_role.pk])
        self_revoke = reverse('revoke_platform_administrator', args=[operator_role.pk])
        removed_client = self.login(removed, mfa=True, client=Client())
        self.assertEqual(removed_client.get(administrators).status_code, 200)

        self.login(self.owner, mfa=True)
        self.assertEqual(self.client.post(revoke).status_code, 403)
        self.login(operator)
        self.assertEqual(self.client.post(revoke).status_code, 403)
        self.client.logout()
        self.login(operator, mfa=True)
        self.assertContains(self.client.get(administrators), revoke)
        self.assertNotContains(self.client.get(administrators), self_revoke)
        self.assertContains(self.client.get(revoke), removed.email)
        self.assertEqual(self.client.post(self_revoke).status_code, 403)
        self.assertTrue(PlatformAdministrator.objects.get(pk=removed_role.pk).active)
        self.assertRedirects(self.client.post(revoke), administrators)
        self.assertEqual(removed_client.get(administrators).status_code, 403)
        self.assertEqual(removed_client.get(reverse('doctor_search')).status_code, 200)
        overview = self.client.get(administrators)
        self.assertContains(overview, f'<p>{removed.email} &middot; Access revoked</p>', html=True)
        self.assertNotContains(overview, revoke)
        duplicate = self.client.post(administrators, {'email': removed.email})
        self.assertContains(duplicate, 'Platform administrator access for this account was revoked.')
        self.assertFalse(PlatformAdministrator.objects.get(pk=removed_role.pk).active)
        self.assertTrue(AuditEvent.objects.filter(
            actor=operator, action='platform_admin_revoked', object_id=str(removed_role.pk)).exists())

    def test_staff_invites_one_doctor_and_manages_assistants_under_access(self):
        assistant_user = self.user('workspace-assistant')
        assistant = self.member(self.anand, assistant_user, 'assistant')
        doctor_email = 'invite-doctor@example.test'
        assistant_email = 'invite-assistant@example.test'
        self.login(self.owner, mfa=True)
        staff = reverse('hospital_staff', args=[self.anand.pk])
        access = reverse('hospital_assistant_access', args=[self.anand.pk])
        self.assertNotContains(self.client.get(reverse('index')), f'href="{access}"')
        self.assertContains(self.client.get(reverse('hospital_home', args=[self.anand.pk])), f'href="{access}">Manage Assistants')
        response = self.client.get(staff)
        self.assertContains(response, 'Invite doctor')
        self.assertNotContains(response, 'name="role"')
        self.assertNotContains(response, assistant_user.email)
        self.assertContains(self.client.post(staff, {'email': assistant_email, 'role': 'assistant'}),
                            'This page only invites people for the role shown.')
        self.assertContains(self.client.post(staff, {'email': f'{doctor_email}, {assistant_email}'}),
                            'Enter a valid email address.')
        self.assertRedirects(self.client.post(staff, {'email': doctor_email}), staff)
        self.assertEqual(HospitalInvitation.pending().get(email=doctor_email).role, 'doctor')
        self.assertContains(self.client.get(access), assistant_user.email)
        self.assertRedirects(self.client.post(access, {'emails': assistant_email, 'batch': '2026-2027',
            'reason': 'Synthetic roster'}), access)
        self.assertEqual(HospitalInvitation.pending().get(email=assistant_email).role, 'assistant')
        self.assertContains(self.client.post(staff, {'email': assistant_email}),
                            'This account already has an invitation for a different role.')
        self.assertEqual(HospitalInvitation.pending().get(email=assistant_email).role, 'assistant')
        edit = reverse('hospital_staff_edit', args=[self.anand.pk, assistant.pk])
        self.assertNotContains(self.client.get(edit), 'Treat patients')
        self.assertRedirects(self.client.post(edit, {'active': 'on', 'can_treat': 'on', 'role': 'doctor', 'reason': 'Synthetic access decision'}), access)
        assistant.refresh_from_db()
        self.assertEqual(assistant.role, 'assistant')
        self.assertFalse(assistant.can_treat)

    def test_bulk_workspace_assistant_access_is_scoped_and_preserves_existing_grants(self):
        existing_user = self.user('existing-assistant')
        existing = self.member(self.anand, existing_user, 'assistant', assistant_batch='2025-2026')
        foreign_user = self.user('foreign-assistant')
        foreign = self.member(self.other, foreign_user, 'assistant')
        invitee = self.user('bulk-invited')
        pending = HospitalInvitation.objects.create(hospital=self.anand, email='pending@example.test',
            role='assistant', assistant_batch='2025-2026')
        self.login(self.owner, mfa=True)
        access = reverse('hospital_assistant_access', args=[self.anand.pk])
        self.assertEqual(self.client.get(access)['Cache-Control'], 'no-store, private')
        self.assertNotContains(self.client.get(access), foreign_user.email)
        batch = {'batch': '2026-2027', 'reason': 'Synthetic roster'}
        response = self.client.post(access, {**batch, 'emails': 'new@example.test\ninvalid'})
        self.assertContains(response, 'Check line(s) 2')
        self.assertFalse(HospitalInvitation.objects.filter(email='new@example.test').exists())
        doctor = self.member(self.anand, self.user('roster-doctor'), 'doctor')
        self.assertContains(self.client.post(access, {**batch, 'emails': f'new@example.test {doctor.user.email}'}),
                            'different hospital role or invitation')
        self.assertFalse(HospitalInvitation.objects.filter(email='new@example.test').exists())
        response = self.client.post(access, {**batch, 'emails': '\n'.join([
            invitee.email.upper(), invitee.email, existing_user.email, pending.email, 'new@example.test'])})
        self.assertRedirects(response, access)
        self.assertEqual(HospitalInvitation.objects.filter(hospital=self.anand, role='assistant').count(), 3)
        invite = HospitalInvitation.objects.get(hospital=self.anand, email=invitee.email)
        new_invite = HospitalInvitation.objects.get(hospital=self.anand, email='new@example.test')
        self.assertEqual(invite.assistant_batch, '2026-2027')
        existing.refresh_from_db()
        pending.refresh_from_db()
        self.assertEqual(existing.assistant_batch, '2025-2026')
        self.assertEqual(pending.assistant_batch, '2025-2026')
        filtered = self.client.get(access, {'batch': '2025-2026'})
        self.assertContains(filtered, existing_user.email)
        self.assertNotContains(filtered, invitee.email)
        assistant_client = self.login(invitee, client=Client())
        self.assertEqual(assistant_client.post(reverse('accept_hospital_invitation', args=[invite.pk])).status_code, 302)
        membership = HospitalMembership.objects.get(hospital=self.anand, user=invitee)
        self.assertEqual(membership.assistant_batch, '2026-2027')
        capture = reverse('workspace_submit_patient_details', args=[self.anand.pk])
        self.assertEqual(assistant_client.get(capture).status_code, 200)
        revoke = {'action': 'revoke', 'reason': 'Synthetic revocation', 'members': [membership.pk],
                  'invitations': [new_invite.pk]}
        self.assertContains(self.client.post(access, {**revoke, 'members': [membership.pk, foreign.pk]}),
                            'Select a valid choice')
        membership.refresh_from_db()
        self.assertTrue(membership.active)
        self.assertRedirects(self.client.post(access, revoke), access)
        membership.refresh_from_db()
        new_invite.refresh_from_db()
        self.assertFalse(membership.active)
        self.assertIsNotNone(new_invite.revoked_at)
        self.assertEqual(assistant_client.get(capture).status_code, 404)
        self.assertRedirects(self.client.post(access, {**batch, 'emails': 'new@example.test'}), access)
        self.assertFalse(HospitalInvitation.pending().filter(hospital=self.anand, email='new@example.test').exists())
        self.assertRedirects(self.client.post(access, {**batch, 'emails': 'new@example.test', 'reissue': 'on'}), access)
        self.assertTrue(HospitalInvitation.pending().filter(hospital=self.anand, email='new@example.test').exists())
        foreign.refresh_from_db()
        self.assertTrue(foreign.active)
        self.assertTrue(AuditEvent.objects.filter(hospital=self.anand, object_id=str(membership.pk),
            action='hospital_membership_changed', details__reason='Synthetic revocation').exists())

    def test_original_assistant_grants_use_same_management_screen_and_legacy_permissions(self):
        self.anand.legacy_capture_location = 'AnandHospital'
        self.anand.save(update_fields=['legacy_capture_location'])
        self.owner.is_staff = True
        self.owner.save(update_fields=['is_staff'])
        self.owner.user_permissions.add(*Permission.objects.filter(codename__in=[
            'change_assistantaccess', 'add_assistantaccess']))
        existing = AssistantAccess.objects.create(email='original-existing@example.test', reason='Synthetic grant',
                                                   batch='2025-2026')
        self.login(self.owner, mfa=True)
        access = reverse('hospital_assistant_access', args=[self.anand.pk]) + '?scope=legacy'
        self.assertNotContains(self.client.get(reverse('index')), f'href="{access}"')
        self.assertContains(self.client.get(reverse('hospital_home', args=[self.anand.pk])), f'href="{access}">Manage Assistants')
        self.assertRedirects(self.client.get(reverse('legacy_assistant_access')), access)
        page = self.client.get(access)
        self.assertContains(page, 'Workspace assistants')
        self.assertContains(page, existing.email)
        self.assertContains(page, 'Invite assistants')
        roster = {'emails': f'{existing.email}\noriginal-new@example.test', 'batch': '2026-2027',
                  'reason': 'Synthetic original roster'}
        self.assertRedirects(self.client.post(access, roster), access)
        new_grant = AssistantAccess.objects.get(email='original-new@example.test')
        self.assertEqual(new_grant.batch, '2026-2027')
        assistant_user = self.user('original-new')
        EmailAddress.objects.create(user=assistant_user, email=assistant_user.email, verified=True)
        assistant_client = self.login(assistant_user, client=Client())
        capture = reverse('submit_patient_details')
        self.assertEqual(assistant_client.get(capture).status_code, 200)
        existing.refresh_from_db()
        self.assertEqual(existing.batch, '2025-2026')
        self.assertEqual(HospitalInvitation.objects.count(), 0)
        self.assertRedirects(self.client.post(access, {'action': 'revoke', 'grants': [new_grant.pk],
            'reason': 'Synthetic original revoke'}), access)
        new_grant.refresh_from_db()
        self.assertTrue(new_grant.revoked)
        self.assertEqual(assistant_client.get(capture).status_code, 403)
        self.assertTrue(AuditEvent.objects.filter(action='access_change', object_id=str(new_grant.pk),
            details__after__revoked='True').exists())
        self.assertRedirects(self.client.post(access, roster), access)
        new_grant.refresh_from_db()
        self.assertTrue(new_grant.revoked)
        edit = reverse('hospital_legacy_grant_edit', args=[self.anand.pk, new_grant.pk])
        self.assertContains(self.client.get(edit), 'Manage assistant access')
        self.assertRedirects(self.client.post(edit, {'batch': new_grant.batch,
            'starts_at': new_grant.starts_at.isoformat(), 'expires_at': (timezone.now()+timedelta(days=30)).isoformat(),
            'reason': 'Synthetic renewal'}), access)
        self.assertEqual(assistant_client.get(capture).status_code, 200)
        other_access = reverse('hospital_assistant_access', args=[self.other.pk])
        self.login(self.other_owner, mfa=True)
        self.assertNotContains(self.client.get(other_access), existing.email)
        self.assertEqual(self.client.get(other_access + '?scope=legacy').status_code, 403)
        self.assertEqual(self.client.get(reverse('legacy_assistant_access')).status_code, 403)
        self.assertEqual(self.client.get(edit).status_code, 403)

    def test_homepage_omits_workspace_assistant_shortcuts_and_retains_independent_legacy_access(self):
        self.member(self.other, self.owner, 'owner')
        self.login(self.owner, mfa=True)
        homepage = self.client.get(reverse('index'))
        for hospital in (self.anand, self.other):
            access = reverse('hospital_assistant_access', args=[hospital.pk])
            self.assertNotContains(homepage, f'href="{access}"')
            self.assertContains(self.client.get(reverse('hospital_home', args=[hospital.pk])),
                                f'href="{access}">Manage Assistants')
        self.assertNotContains(homepage, 'Manage Assistants')
        legacy_user = self.user('original-access-only')
        legacy_user.is_staff = True
        legacy_user.save(update_fields=['is_staff'])
        legacy_user.user_permissions.add(Permission.objects.get(codename='change_assistantaccess'))
        self.login(legacy_user)
        legacy_access = reverse('legacy_assistant_access')
        self.assertContains(self.client.get(reverse('index')), f'href="{legacy_access}">Manage Assistants')
        self.assertEqual(self.client.get(legacy_access).status_code, 200)

    def test_invitation_can_only_be_accepted_once_by_invited_identity(self):
        invited = self.user('invited')
        self.login(self.owner, mfa=True)
        response = self.client.post(reverse('hospital_staff', args=[self.anand.pk]),
                                    {'email': invited.email.upper(), 'role': 'doctor'})
        self.assertEqual(response.status_code, 302)
        invite = HospitalInvitation.pending().get(hospital=self.anand)
        url = reverse('accept_hospital_invitation', args=[invite.pk])
        self.login(self.other_owner, mfa=True)
        self.assertEqual(self.client.post(url).status_code, 404)
        self.login(invited)
        self.assertContains(self.client.get(reverse('index')), '<span class="role-badge">Invitation pending</span>')
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertEqual(self.client.post(url).status_code, 404)
        home = reverse('hospital_home', args=[self.anand.pk])
        self.assertRedirects(self.client.get(reverse('index')), home)
        request = RequestFactory().get('/')
        request.user = invited
        request.session = self.client.session
        with request_context(request):
            notification = render_to_string('account/messages/logged_in.txt', {'user': invited})
        self.assertIn('(Doctor)', notification)
        self.assertNotIn('Access inactive', notification)
        member = HospitalMembership.objects.get(hospital=self.anand, user=invited)
        event = HospitalEvent.objects.create(hospital=self.anand, name='Synthetic OPD', kind='opd')
        HospitalAssignment.objects.create(event=event, doctor=member, starts_at=timezone.now()-timedelta(days=1),
                                          ends_at=timezone.now()+timedelta(days=1))
        dashboard = self.client.get(home)
        self.assertContains(dashboard, '<span class="role-badge">Doctor</span>')
        for action in ('New patient visit', 'Recent visits', 'Find records and compare photos'):
            self.assertContains(dashboard, action)
        for administrative_action in ('Manage staff', 'Manage Assistants', 'Hospital workspaces'):
            self.assertNotContains(dashboard, administrative_action)
        with override_settings(HOSPITAL_WORKSPACES_ENABLED=False):
            unavailable = self.client.get(home)
            self.assertNotContains(unavailable, 'Clinical tools for this workspace are currently disabled.')
            self.assertNotContains(unavailable, 'New patient visit')
        invited.user_permissions.add(Permission.objects.get(codename='compare_patients'))
        original_home = self.client.get(reverse('index'))
        self.assertContains(original_home, 'Hospital Workspace')
        self.assertContains(original_home, f'href="{reverse("doctor_search")}"')
        self.assertNotContains(original_home, 'Hospital workspaces')
        self.assertEqual(self.client.get(reverse('hospital_staff', args=[self.anand.pk])).status_code, 403)
        self.login(invited, subject='synthetic-other-subject')
        self.assertEqual(self.client.get(reverse('hospital_home', args=[self.anand.pk])).status_code, 404)

    def test_owner_enrollment_distinguishes_authenticator_setup_from_a_verified_signin(self):
        invited = self.user('new-owner', mfa=True)
        invitation = HospitalInvitation.objects.create(hospital=self.anand, email=invited.email, role='owner')
        self.login(invited)
        url = reverse('accept_hospital_invitation', args=[invitation.pk])
        response = self.client.post(url)
        self.assertContains(response, 'Your authenticator is active.', status_code=403)
        self.assertContains(self.client.get(reverse('index')), '<span class="role-badge">Invitation pending</span>')
        self.login(invited, mfa=True)
        self.assertEqual(self.client.post(url).status_code, 302)
        self.assertContains(self.client.get(reverse('index')), '<span class="role-badge">Hospital administrator</span>')
        member = HospitalMembership.objects.get(hospital=self.anand, user=invited)
        self.assertTrue(member.can_treat)
        edit = reverse('hospital_staff_edit', args=[self.anand.pk, member.pk])
        self.assertEqual(self.client.post(edit, {'can_treat': ''}).status_code, 302)
        member.refresh_from_db()
        self.assertTrue(member.active)
        self.assertFalse(member.can_treat)

    @override_settings(HOSPITAL_WORKSPACES_ENABLED=False, PHOTO_STORAGE='drive',
                       DRIVE_LOCATION_FOLDER_IDS={'AnandHospital': 'synthetic-folder'})
    def test_foundation_visits_follow_treating_doctor_and_shares(self):
        doctor = HospitalMembership.objects.get(hospital=self.anand, user=self.owner)
        doctor.can_treat = doctor.review_all = True
        doctor.save(update_fields=['can_treat', 'review_all'])
        self.anand.legacy_capture_location = 'AnandHospital'
        self.anand.legacy_drive_authorized = True
        self.anand.legacy_tf_doctor = doctor
        self.anand.save(update_fields=['legacy_capture_location', 'legacy_drive_authorized', 'legacy_tf_doctor'])
        colleague = self.member(self.anand, self.user('foundation-colleague'), 'doctor')
        anand = Patient.objects.create(patient_id='000001')
        foundation = Patient.objects.create(patient_id='000001', location='TribhuvandasFoundation')
        own, other = [
            Visit.objects.create(patient=patient, submitted_by=colleague.user, treating_doctor=treating,
                case_year='2026', consent_confirmed=True, visit_number=1, details={'name_of_patient': label})
            for patient, treating, label in (
                (foundation, doctor, 'Foundation synthetic case'), (anand, doctor, 'Anand synthetic case'))
        ]
        unrelated = Visit.objects.create(patient=foundation, submitted_by=colleague.user, treating_doctor=colleague,
            case_year='2026', consent_confirmed=True, visit_number=2, details={'name_of_patient': 'Unrelated visit'})
        photo = Photo.objects.create(visit=own, image='synthetic.jpg', thumbnail=b'thumbnail', size_bytes=1)
        VisitReviewGrant.objects.create(visit=own, granted_by=doctor, grantee=colleague,
            expires_at=timezone.now() + timedelta(days=1))
        self.login(self.owner, mfa=True)
        hospital = self.anand.pk
        self.assertContains(self.client.get(reverse('personal_recent_visits', args=[hospital])),
                            'Foundation synthetic case')
        search = self.client.post(reverse('personal_doctor_search', args=[hospital]), {'patient_id': '1'})
        self.assertEqual({group['patient'].pk for group in search.context['patient_groups']},
                         {anand.pk, foundation.pk})
        location_field = '<input type="hidden" name="location" value="TribhuvandasFoundation">'
        self.assertContains(search, location_field)
        detail = self.client.get(reverse('personal_visit_detail', args=[hospital, own.pk]))
        self.assertContains(detail, location_field)
        self.assertContains(detail, 'Share patient visits')
        comparison = self.client.post(reverse('personal_comparison', args=[hospital]),
                                      {'patient_id': '1', 'location': 'TribhuvandasFoundation'})
        self.assertEqual(comparison.context['patient'], foundation)
        self.assertEqual(list(comparison.context['photos']), [photo])
        self.assertContains(comparison, location_field)
        thumbnail = reverse('personal_private_thumbnail', args=[hospital, photo.pk])
        self.assertEqual(self.client.get(thumbnail).status_code, 200)
        self.assertEqual(self.client.get(reverse('personal_visit_detail', args=[hospital, unrelated.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('workspace_visit_detail', args=[hospital, own.pk])).status_code, 200)
        self.assertEqual(self.login(colleague.user, client=Client()).get(thumbnail).status_code, 200)

    @override_settings(HOSPITAL_WORKSPACES_ENABLED=False, PHOTO_STORAGE='drive',
                       DRIVE_LOCATION_FOLDER_IDS={'AnandHospital': 'synthetic-folder'})
    def test_default_treating_admin_home_links_review_only_assigned_and_shared_visits(self):
        admin = HospitalMembership.objects.get(user=self.owner, hospital=self.anand)
        admin.can_treat = admin.review_all = True
        admin.save(update_fields=['can_treat', 'review_all'])
        self.anand.legacy_capture_location = 'AnandHospital'
        self.anand.legacy_drive_authorized = True
        self.anand.default_doctor = admin
        self.anand.save(update_fields=['legacy_capture_location', 'legacy_drive_authorized', 'default_doctor'])
        self.owner.user_permissions.add(Permission.objects.get(codename='compare_patients'))
        doctor_user = self.user('other-treating-doctor')
        doctor = self.member(self.anand, doctor_user, 'doctor')
        patient = Patient.objects.create(patient_id='000001')
        visits = [
            Visit.objects.create(patient=patient, submitted_by=self.owner, treating_doctor=assigned,
                case_year='2026', consent_confirmed=True, visit_number=number,
                details={'name_of_patient': label, 'diagnosis': label})
            for number, (assigned, label) in enumerate(
                [(admin, 'My own visit'), (doctor, 'Shared visit'), (doctor, 'Hospital-wide visit')], start=1)
        ]
        own, shared, other = visits
        grant = VisitReviewGrant.objects.create(visit=shared, grantee=admin, granted_by=doctor,
                                               expires_at=timezone.now() + timedelta(days=1))
        own_photo, shared_photo, other_photo = [
            Photo.objects.create(visit=visit, image='synthetic.jpg', thumbnail=b'thumbnail', size_bytes=1)
            for visit in visits
        ]
        self.login(self.owner, mfa=True)
        hospital = self.anand.pk
        recent = reverse('personal_recent_visits', args=[hospital])
        search = reverse('personal_doctor_search', args=[hospital])
        compare = reverse('personal_comparison', args=[hospital])
        home = self.client.get(reverse('index'))
        self.assertContains(home, f'href="{recent}"')
        self.assertContains(home, f'href="{search}"')
        self.assertContains(home, f'href="{reverse("doctor_search")}"')
        self.assertContains(home, '<summary>Organization Records</summary>')
        self.assertRedirects(self.client.get(reverse('hospital_clinical_dashboard', args=[hospital])), reverse('index'))
        recent_page = self.client.get(recent)
        for response in (recent_page, self.client.post(search, {'patient_id': '1'})):
            self.assertContains(response, 'My own visit')
            self.assertContains(response, 'Shared visit')
            self.assertNotContains(response, 'Hospital-wide visit')
        detail = reverse('personal_visit_detail', args=[hospital, own.pk])
        self.assertContains(recent_page, f'href="{detail}?recent=1&amp;')
        original = reverse('personal_private_photo', args=[hospital, own_photo.pk])
        thumbnail = reverse('personal_private_thumbnail', args=[hospital, own_photo.pk])
        response = self.client.get(f'{detail}?recent=1&{recent_page.context["date_query"]}&page=1')
        self.assertContains(response, f'href="{original}" data-photo-viewer')
        self.assertContains(response, thumbnail)
        self.assertContains(response, 'id="photo-viewer"')
        self.assertContains(response, 'users/photo_viewer.js')
        self.assertContains(response, 'Back to recent visits')
        self.assertContains(response, f'href="{reverse("index")}"')
        self.assertEqual(self.client.get(thumbnail).status_code, 200)
        for route, pk in (
            ('personal_visit_detail', other.pk), ('personal_private_thumbnail', other_photo.pk),
            ('personal_private_photo', other_photo.pk),
        ):
            self.assertEqual(self.client.get(reverse(route, args=[hospital, pk])).status_code, 404)
        response = self.client.post(compare, {'patient_id': '1', 'return_visit': own.pk,
                                              'photos': [own_photo.pk, shared_photo.pk]})
        self.assertContains(response, detail)
        self.assertContains(response, reverse('personal_private_photo', args=[hospital, shared_photo.pk]))
        self.assertNotContains(response, str(other_photo.pk))
        response = self.client.post(compare, {'patient_id': '1', 'photos': [own_photo.pk, other_photo.pk]})
        self.assertEqual(response.context['selected'], [])
        self.assertContains(self.client.get(reverse('workspace_recent_visits', args=[hospital])), 'Hospital-wide visit')
        grant.revoked_at = timezone.now()
        grant.save(update_fields=['revoked_at'])
        self.assertNotContains(self.client.get(recent), 'Shared visit')
        self.assertEqual(self.client.get(
            reverse('personal_private_thumbnail', args=[hospital, shared_photo.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('personal_recent_visits', args=[self.other.pk])).status_code, 404)
        without_mfa = self.login(self.owner, client=Client())
        self.assertEqual(without_mfa.get(recent).status_code, 403)

    @override_settings(HOSPITAL_WORKSPACES_ENABLED=False, PHOTO_STORAGE='drive',
                       DRIVE_LOCATION_FOLDER_IDS={'AnandHospital': 'synthetic-folder'})
    def test_anand_doctor_can_capture_and_review_only_assigned_or_shared_original_visits(self):
        default_doctor = HospitalMembership.objects.get(hospital=self.anand, user=self.owner)
        default_doctor.can_treat = True
        default_doctor.clinical_name = 'Synthetic Default Doctor'
        default_doctor.save(update_fields=['can_treat', 'clinical_name'])
        self.anand.legacy_capture_location = 'AnandHospital'
        self.anand.legacy_drive_authorized = True
        self.anand.default_doctor = default_doctor
        self.anand.save(update_fields=['legacy_capture_location', 'legacy_drive_authorized', 'default_doctor'])
        clinician = self.user('newly-invited-clinician')
        social = SocialAccount.objects.get(user=clinician)
        social.extra_data.update(given_name='Synthetic', family_name='Clinician')
        social.save(update_fields=['extra_data'])
        invitation = HospitalInvitation.objects.create(hospital=self.anand, email=clinician.email, role='doctor')
        self.login(clinician)
        home = reverse('hospital_home', args=[self.anand.pk])
        self.assertRedirects(self.client.post(reverse('accept_hospital_invitation', args=[invitation.pk])), home)
        doctor = HospitalMembership.objects.get(hospital=self.anand, user=clinician)
        self.assertEqual(doctor.clinical_name, 'Synthetic Clinician')
        doctor.clinical_name = 'Synthetic Updated Roster Name'
        doctor.save(update_fields=['clinical_name'])
        scope = [self.anand.pk]
        capture = reverse('workspace_submit_patient_details', args=scope)
        recent = reverse('workspace_recent_visits', args=scope)
        search = reverse('workspace_doctor_search', args=scope)
        response = self.client.get(home)
        for route in (capture, recent, search):
            self.assertContains(response, f'href="{route}"')
        response = self.client.get(capture)
        self.assertContains(response, 'Synthetic Updated Roster Name')
        self.assertNotContains(response, 'Synthetic Clinician')
        self.assertEqual(response.context['form']['treating_doctor'].value(), doctor.pk)
        self.assertFalse(response.context['form'].fields['treating_doctor'].disabled)
        self.assertContains(response, 'Synthetic Default Doctor')
        self.assertNotContains(response, 'This visit is at Tribhuvandas Foundation')
        admin_client = self.login(self.owner, mfa=True, client=Client())
        self.assertEqual(admin_client.get(capture).context['form']['treating_doctor'].value(), default_doctor.pk)
        foreign_doctor = self.member(self.other, self.user('different-hospital-doctor'), 'doctor')
        rejected = self.client.post(capture, submission(treating_doctor=foreign_doctor.pk,
            patient_images=synthetic_photo()))
        self.assertContains(rejected, 'Select a valid choice.')
        self.assertFalse(Visit.objects.exists())
        with TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media):
            result = self.client.post(capture, submission(treating_doctor=doctor.pk,
                patient_images=synthetic_photo()), HTTP_ACCEPT='application/json')
            self.assertEqual(result.status_code, 201)
            self.assertEqual(self.client.get(result.json()['redirect_url']).status_code, 200)
            result = self.client.post(capture, submission(patient_id='2', treating_doctor=default_doctor.pk,
                patient_images=synthetic_photo()), HTTP_ACCEPT='application/json')
            self.assertEqual(result.status_code, 201)
            reassigned = Visit.objects.get(treating_doctor=default_doctor)
            self.assertEqual(reassigned.submitted_by, clinician)
            receipt = self.client.get(result.json()['redirect_url'])
            self.assertContains(receipt, '1 image uploaded successfully.')
            self.assertNotContains(receipt, 'View saved visit')
            detail = reverse('workspace_visit_detail', args=[self.anand.pk, reassigned.pk])
            self.assertEqual(self.client.get(detail).status_code, 404)
            self.assertEqual(admin_client.get(detail).status_code, 200)
        own = Visit.objects.get(treating_doctor=doctor)
        self.assertIsNone(own.patient.hospital_id)
        self.assertEqual(own.patient.location, 'AnandHospital')
        self.assertIsNone(own.event_id)
        colleague_user = self.user('sharing-clinician')
        colleague = self.member(self.anand, colleague_user, 'doctor')
        other, unassigned = [
            Visit.objects.create(patient=own.patient, submitted_by=colleague_user, treating_doctor=assigned,
                case_year='2026', consent_confirmed=True, visit_number=2, details={'name_of_patient': label})
            for assigned, label in ((colleague, 'Synthetic shared encounter'), (None, 'Synthetic original history'))
        ]
        route = reverse('workspace_visit_detail', args=[self.anand.pk, other.pk])
        self.assertEqual(self.client.get(route).status_code, 404)
        colleague_client = self.login(colleague_user, client=Client())
        share = reverse('share_hospital_visit', args=[self.anand.pk, other.pk])
        self.assertEqual(colleague_client.post(share, {
            'grantee': doctor.pk, 'expires_at': (timezone.now()+timedelta(days=1)).isoformat(),
        }).status_code, 302)
        self.assertContains(self.client.get(route), 'Synthetic shared encounter')
        self.assertEqual(self.client.get(reverse('workspace_visit_detail', args=[self.anand.pk, unassigned.pk])).status_code, 404)
        self.assertContains(self.client.post(search, {'patient_id': '1'}), 'Synthetic shared encounter')
        self.assertIsNotNone(self.client.post(reverse('workspace_comparison', args=scope),
                                             {'patient_id': '1'}).context['patient'])
        clinician.user_permissions.add(Permission.objects.get(codename='compare_patients'))
        original = self.client.get(reverse('submit_patient_details'))
        self.assertEqual(original.context['form']['treating_doctor'].value(), doctor.pk)
        self.assertContains(original, 'Synthetic Updated Roster Name')
        self.assertContains(original, 'Synthetic Default Doctor')
        self.assertNotContains(original, 'This visit is at Tribhuvandas Foundation')
        doctor.active = False
        doctor.save(update_fields=['active'])
        self.assertEqual(self.client.get(route).status_code, 404)

    @override_settings(HOSPITAL_WORKSPACES_ENABLED=False)
    def test_revoked_platform_user_can_accept_only_a_hospital_admin_invitation(self):
        platform = self.user('platform-host', mfa=True)
        operator = PlatformAdministrator.objects.create(email=platform.email, google_subject='subject-platform-host')
        invited = self.user('clinic-manager')
        prior = PlatformAdministrator.objects.create(
            email=invited.email, google_subject='subject-clinic-manager', active=False)
        self.login(platform, mfa=True)
        self.assertRedirects(self.client.post(reverse('platform_hospital_access', args=[self.anand.pk]),
            {'action': 'invite', 'owner_email': invited.email}), reverse('platform_hospitals'))
        invitation = HospitalInvitation.pending().get(hospital=self.anand, email=invited.email)
        EmailAddress.objects.create(user=invited, email=invited.email, verified=True)
        self.login(invited)
        accept = reverse('accept_hospital_invitation', args=[invitation.pk])
        self.assertContains(self.client.post(accept), 'Set up authenticator', status_code=403)
        self.assertEqual(self.client.get(reverse('mfa_activate_totp')).status_code, 200)
        Authenticator.objects.create(user=invited, type=Authenticator.Type.TOTP, data={})
        self.client.logout()
        self.login(invited, mfa=True)
        home = reverse('hospital_home', args=[self.anand.pk])
        self.assertRedirects(self.client.post(accept), reverse('index'))
        dashboard = self.client.get(home)
        self.assertContains(dashboard, 'Hospital administrator')
        self.assertNotContains(dashboard, 'awaiting rollout')
        drive_settings = reverse('hospital_drive_settings', args=[self.anand.pk])
        self.assertContains(self.client.get(drive_settings), 'Google Drive has not been authorized for this workspace.')
        staff = reverse('hospital_staff', args=[self.anand.pk])
        self.assertContains(self.client.post(staff, {'email': 'synthetic-admin@example.test', 'role': 'owner'}),
                            'This page only invites people for the role shown.')
        self.assertRedirects(self.client.post(staff, {'email': 'synthetic-doctor@example.test', 'role': 'doctor'}), staff)
        self.assertEqual(self.client.get(reverse('hospital_staff', args=[self.other.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('workspace_doctor_search', args=[self.anand.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('platform_administrators')).status_code, 403)
        self.assertEqual(self.client.post(reverse('revoke_platform_administrator', args=[operator.pk])).status_code, 403)
        operator.refresh_from_db()
        prior.refresh_from_db()
        self.assertTrue(operator.active)
        self.assertFalse(prior.active)

    def test_staff_and_branding_are_isolated_even_with_two_memberships(self):
        self.member(self.other, self.owner, 'doctor')
        self.login(self.owner, mfa=True)
        own_settings = reverse('hospital_settings', args=[self.anand.pk])
        foreign_settings = reverse('hospital_settings', args=[self.other.pk])
        info = {'name': 'Synthetic Rename', 'time_zone': 'Asia/Kolkata'}
        self.assertEqual(self.client.post(foreign_settings, info).status_code, 403)
        other_member = HospitalMembership.objects.get(user=self.other_owner)
        edit_foreign_in_anand = reverse('hospital_staff_edit', args=[self.anand.pk, other_member.pk])
        self.assertEqual(self.client.post(edit_foreign_in_anand, {'role': 'doctor'}).status_code, 404)
        fake_logo = SimpleUploadedFile('synthetic.svg', b'<svg/>')
        self.assertContains(self.client.post(own_settings, {**info, 'logo_upload': fake_logo}),
                            'Choose a valid PNG or JPEG logo.')
        self.assertEqual(self.client.post(own_settings, {**info, 'logo_upload': synthetic_photo()}).status_code, 302)
        logo_url = reverse('hospital_logo', args=[self.anand.pk])
        self.assertEqual(self.client.get(logo_url)['Content-Type'], 'image/jpeg')
        owner_workspace = self.client.get(reverse('hospital_home', args=[self.anand.pk]))
        self.assertContains(owner_workspace, f'<img src="{logo_url}" alt="Synthetic Rename">', html=True)
        self.assertNotContains(self.client.get(reverse('index')), f'src="{logo_url}"')
        doctor = self.user('logo-doctor')
        assistant = self.user('logo-assistant')
        self.member(self.anand, doctor, 'doctor')
        self.member(self.anand, assistant, 'assistant')
        for member in (doctor, assistant):
            self.login(member)
            self.assertContains(self.client.get(reverse('index'), follow=True), f'src="{logo_url}"')
        self.login(self.other_owner, mfa=True)
        self.assertNotContains(self.client.get(reverse('index')), f'src="{logo_url}"')
        self.assertEqual(self.client.get(logo_url).status_code, 404)

    def test_existing_drive_status_follows_each_hospitals_stored_authorization(self):
        self.login(self.owner, mfa=True)
        url = reverse('hospital_drive_settings', args=[self.anand.pk])
        self.assertContains(self.client.get(url), 'Google Drive has not been authorized for this workspace.')
        Hospital.objects.filter(pk=self.anand.pk).update(legacy_drive_authorized=True)
        authorized = self.client.get(url)
        self.assertContains(authorized, '<strong>Google Drive is authorized</strong>', html=True)
        self.assertNotContains(authorized, 'Google Drive has not been authorized')
        self.assertNotContains(authorized, reverse('begin_drive_connection', args=[self.anand.pk]))
        self.login(self.other_owner, mfa=True)
        other_url = reverse('hospital_drive_settings', args=[self.other.pk])
        other = self.client.get(other_url)
        self.assertNotContains(other, 'Google Drive is authorized')
        self.assertContains(other, 'Google Drive has not been authorized for this workspace.')
        HospitalDriveConnection.objects.create(hospital=self.other, owner_email=self.other_owner.email,
            google_subject='subject-other-owner', root_id='synthetic-root', credential=b'synthetic')
        connected = self.client.get(other_url)
        self.assertContains(connected, 'Connected')
        self.assertNotContains(connected, 'Google Drive has not been authorized')

    @override_settings(PHOTO_STORAGE='drive', DRIVE_LOCATION_FOLDER_IDS={'AnandHospital': 'synthetic-folder'},
                       DRIVE_STORAGE_OWNER_EMAIL='synthetic-storage@example.test')
    @patch('users.workspace_drive_views.configured', return_value=True)
    def test_photo_storage_actions_follow_active_storage_and_connection_state(self, configured_mock):
        Hospital.objects.filter(pk=self.anand.pk).update(
            legacy_drive_authorized=True, legacy_capture_location='AnandHospital')
        self.login(self.owner, mfa=True)
        url = reverse('hospital_drive_settings', args=[self.anand.pk])
        central = self.client.get(url)
        self.assertContains(central, 'Google Drive is authorized')
        self.assertContains(central, 'existing Google Drive connection')
        self.assertContains(central, 'synthetic-storage@example.test')
        self.assertNotContains(central, 'Contact the platform administrator')
        self.assertNotContains(central, reverse('begin_drive_connection', args=[self.anand.pk]))

        self.login(self.other_owner, mfa=True)
        other_url = reverse('hospital_drive_settings', args=[self.other.pk])
        new = self.client.get(other_url)
        self.assertContains(new, '<button>Connect Google Drive</button>', html=True)
        connection = HospitalDriveConnection.objects.create(hospital=self.other,
            owner_email=self.other_owner.email, google_subject='subject-other-owner',
            root_id='synthetic-root', credential=b'synthetic')
        connected = self.client.get(other_url)
        self.assertContains(connected, '<strong>Connected</strong>', html=True)
        self.assertContains(connected, self.other_owner.email)
        self.assertContains(connected, '<button class="secondary">Reconnect Google Drive</button>', html=True)
        self.assertNotContains(connected, '<button>Connect Google Drive</button>', html=True)

        connection.state = HospitalDriveConnection.State.RECONNECT
        connection.save(update_fields=['state'])
        expired = self.client.get(other_url)
        self.assertContains(expired, 'Reconnect required')
        self.assertContains(expired, '<button>Reconnect Google Drive</button>', html=True)
        self.assertContains(expired, 'restore access to workspace photographs')

        another_owner = self.user('additional-owner', mfa=True)
        self.member(self.other, another_owner, 'owner')
        self.login(another_owner, mfa=True)
        restricted = self.client.get(other_url)
        self.assertContains(restricted, 'The connected Google account must be used')
        self.assertNotContains(restricted, reverse('begin_drive_connection', args=[self.other.pk]))
        self.assertEqual(self.client.get(url).status_code, 404)

    @patch('users.workspace_drive_views.configured', return_value=True)
    def test_legacy_authorization_without_original_capture_shows_separate_workspace_setup(self, configured_mock):
        Hospital.objects.filter(pk=self.anand.pk).update(legacy_drive_authorized=True)
        self.login(self.owner, mfa=True)
        response = self.client.get(reverse('hospital_drive_settings', args=[self.anand.pk]))
        self.assertContains(response, 'Google Drive is authorized')
        self.assertContains(response, 'Workspace uploads use a separate connection')
        self.assertContains(response, 'Separate workspace Drive is not connected')
        self.assertContains(response, '<button>Connect Google Drive</button>', html=True)

    def test_new_admin_has_homepage_clinical_tools_and_separate_workspace_settings(self):
        invited = self.user('new-hospital-owner', mfa=True)
        invitation = HospitalInvitation.objects.create(hospital=self.anand, email=invited.email, role='owner')
        self.login(invited, mfa=True)
        home = reverse('hospital_home', args=[self.anand.pk])
        self.assertRedirects(self.client.post(reverse('accept_hospital_invitation', args=[invitation.pk])), reverse('index'))
        member = HospitalMembership.objects.get(hospital=self.anand, user=invited)
        capture = reverse('workspace_submit_patient_details', args=[self.anand.pk])
        recent = reverse('workspace_recent_visits', args=[self.anand.pk])
        search = reverse('workspace_doctor_search', args=[self.anand.pk])
        personal = reverse('personal_recent_visits', args=[self.anand.pk])
        index = reverse('index')
        clinical = reverse('hospital_clinical_dashboard', args=[self.anand.pk])
        dashboard = self.client.get(index)
        for route in (capture, recent, search):
            self.assertContains(dashboard, f'href="{route}"')
        self.assertNotContains(dashboard, personal)
        self.assertContains(dashboard, 'Organization Records')
        self.assertContains(self.client.get(capture), 'Photo storage is unavailable')
        self.assertContains(self.client.get(search), 'Treating doctor')
        self.assertEqual(self.client.get(recent).status_code, 200)
        self.assertEqual(self.client.get(reverse('workspace_recent_visits', args=[self.other.pk])).status_code, 404)
        Hospital.objects.filter(pk=self.anand.pk).update(default_doctor=member)
        self.assertContains(self.client.get(index), personal)
        other_doctor = self.member(self.anand, self.user('organization-doctor'), 'doctor')
        patient = Patient.objects.create(hospital=self.anand, patient_id='000001')
        own = Visit.objects.create(patient=patient, treating_doctor=member, submitted_by=invited,
            consent_confirmed=True, case_year='2026', details={'name_of_patient': 'Synthetic own visit'})
        colleague = Visit.objects.create(patient=patient, treating_doctor=other_doctor, submitted_by=other_doctor.user,
            consent_confirmed=True, case_year='2026', details={'name_of_patient': 'Synthetic colleague visit'})
        all_records = self.client.post(search, {'patient_id': '1'})
        self.assertCountEqual(all_records.context['visits'], [own, colleague])
        self.assertEqual(self.client.post(search, {'doctor': other_doctor.pk}).context['visits'], [colleague])
        self.assertContains(self.client.get(personal), 'Synthetic own visit')
        self.assertNotContains(self.client.get(personal), 'Synthetic colleague visit')
        self.assertRedirects(self.client.get(clinical), index)
        workspace = self.client.get(home)
        self.assertContains(workspace, 'Manage staff')
        self.assertNotContains(workspace, 'Clinical dashboard')
        self.assertNotContains(workspace, 'New patient visit')
        with override_settings(HOSPITAL_WORKSPACES_ENABLED=False):
            dashboard = self.client.get(index)
            self.assertContains(dashboard, 'awaiting activation')
            self.assertContains(dashboard, '<button disabled>New patient visit</button>', html=True)
            self.assertNotContains(dashboard, f'href="{capture}"')
            self.assertEqual(self.client.get(capture).status_code, 404)
            self.assertEqual(self.client.get(recent).status_code, 404)
        self.client.logout()
        self.login(invited)
        self.assertNotContains(self.client.get(index), f'href="{recent}"')
        self.assertEqual(self.client.get(recent).status_code, 403)

    def test_delete_suspended_staff_is_scoped_and_retains_clinical_history(self):
        doctor = self.user('delete-staff')
        inactive = self.member(self.anand, doctor, 'doctor')
        other = self.member(self.other, doctor, 'doctor')
        edit = reverse('hospital_staff_edit', args=[self.anand.pk, inactive.pk])
        delete = reverse('hospital_staff_delete', args=[self.anand.pk, inactive.pk])
        self.login(self.owner, mfa=True)
        self.assertNotContains(self.client.get(edit), f'href="{delete}"')
        self.assertEqual(self.client.post(delete).status_code, 404)
        inactive.active = False
        inactive.save(update_fields=['active'])
        invite = HospitalInvitation.objects.create(hospital=self.anand, email=doctor.email, role='doctor')
        self.assertContains(self.client.get(edit), f'href="{delete}"')
        self.assertContains(self.client.get(delete), 'Delete staff membership')
        self.assertTrue(HospitalMembership.objects.filter(pk=inactive.pk).exists())
        self.assertRedirects(self.client.post(delete), reverse('hospital_staff', args=[self.anand.pk]))
        self.assertFalse(HospitalMembership.objects.filter(pk=inactive.pk).exists())
        self.assertTrue(HospitalMembership.objects.filter(pk=other.pk, active=True).exists())
        self.assertFalse(HospitalInvitation.pending().filter(pk=invite.pk).exists())
        self.assertTrue(AuditEvent.objects.filter(actor=self.owner, action='hospital_staff_deleted',
                                                  object_id=str(inactive.pk)).exists())

        restored = self.member(self.anand, doctor, 'doctor', active=False)
        event = HospitalEvent.objects.create(hospital=self.anand, name='Synthetic OPD', kind='opd')
        HospitalAssignment.objects.create(event=event, doctor=restored, starts_at=timezone.now()-timedelta(days=2),
                                          ends_at=timezone.now()-timedelta(days=1))
        protected = reverse('hospital_staff_delete', args=[self.anand.pk, restored.pk])
        self.assertContains(self.client.post(protected), 'linked to clinical or rotation history', status_code=409)
        self.assertTrue(HospitalMembership.objects.filter(pk=restored.pk).exists())

    def test_platform_dashboard_and_selected_hospital_read_only_access(self):
        operator = self.user('platform-reviewer', mfa=True)
        operator.is_staff = True
        operator.save(update_fields=['is_staff'])
        review_permission = Permission.objects.get(codename='compare_patients')
        operator.user_permissions.add(review_permission)
        role = PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-platform-reviewer')
        doctor = self.member(self.anand, self.user('assigned-doctor'), 'doctor')
        visit_a, visit_b = [
            Visit.objects.create(patient=Patient.objects.create(hospital=hospital, patient_id='000001'),
                submitted_by=doctor.user if hospital == self.anand else self.other_owner,
                treating_doctor=doctor if hospital == self.anand else None,
                case_year='2026', consent_confirmed=True, visit_number=1, details={'name_of_patient': name})
            for hospital, name in ((self.anand, 'Synthetic local patient'), (self.other, 'Synthetic outside patient'))
        ]
        photo = Photo.objects.create(visit=visit_b, image='drive/synthetic', thumbnail=b'synthetic', size_bytes=9)
        home = reverse('hospital_home', args=[self.anand.pk])
        visit = reverse('workspace_visit_detail', args=[self.anand.pk, visit_a.pk])
        thumbnail = reverse('workspace_private_thumbnail', args=[self.other.pk, photo.pk])
        self.login(operator)
        self.assertEqual(self.client.get(visit).status_code, 403)
        self.client.logout()
        self.login(operator, mfa=True)
        with override_settings(HOSPITAL_WORKSPACES_ENABLED=False):
            dashboard = self.client.get(reverse('index'))
            self.assertContains(dashboard, 'Manage hospitals')
            for text in ('Hospital_Logo.jpg', 'New patient visit', 'Recent visits',
                         'Find records and compare photos', 'Manage Assistants'):
                self.assertNotContains(dashboard, text)
            self.assertEqual(self.client.get(visit).status_code, 404)
        self.assertContains(self.client.get(reverse('platform_hospitals')), home)
        selected = self.client.get(home)
        self.assertContains(selected, 'Find records and compare photos')
        self.assertNotContains(selected, 'New patient visit')
        self.assertNotContains(selected, 'Manage staff')
        search = self.client.post(reverse('workspace_doctor_search', args=[self.anand.pk]), {'patient_id': '1'})
        self.assertContains(search, 'Synthetic local patient')
        self.assertNotContains(search, 'Synthetic outside patient')
        self.assertContains(self.client.get(visit), 'Synthetic local patient')
        self.assertEqual(self.client.get(reverse('workspace_visit_detail', args=[self.anand.pk, visit_b.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('workspace_private_thumbnail', args=[self.anand.pk, photo.pk])).status_code, 404)
        self.assertEqual(self.client.get(thumbnail).content, b'synthetic')
        self.assertTrue(AuditEvent.objects.filter(actor=operator, hospital=self.other, action='photo_view').exists())
        self.assertEqual(self.client.post(reverse('workspace_submit_patient_details', args=[self.anand.pk])).status_code, 404)
        self.assertEqual(self.client.get(reverse('hospital_staff', args=[self.anand.pk])).status_code, 404)
        role.active = False
        role.save(update_fields=['active'])
        self.assertEqual(self.client.get(thumbnail).status_code, 404)

    def test_platform_member_hierarchy_is_scoped_and_read_only(self):
        operator = self.user('hierarchy-platform', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-hierarchy-platform')
        doctor = self.member(self.anand, self.user('hierarchy-doctor'), 'doctor')
        assistant = self.member(self.anand, self.user('hierarchy-assistant'), 'assistant',
                                capture_expires_at=timezone.now()-timedelta(days=1))
        suspended = self.member(self.anand, self.user('hierarchy-suspended'), 'doctor', active=False)
        invite = HospitalInvitation.objects.create(hospital=self.anand, email='hierarchy-invited@example.test',
                                                  role='owner')
        home = reverse('hospital_home', args=[self.anand.pk])
        self.login(operator, mfa=True)
        response = self.client.get(home)
        self.assertContains(response, 'Members &amp; access')
        for address in (self.owner.email, doctor.user.email, assistant.user.email, suspended.user.email, invite.email):
            self.assertContains(response, address)
        self.assertContains(response, 'Expired')
        self.assertContains(response, 'Suspended')
        self.assertContains(response, 'Invited')
        self.assertNotContains(response, self.other_owner.email)
        grant = AssistantAccess.objects.create(email='synthetic-original-grant@example.test', reason='Synthetic test')
        self.assertNotContains(response, grant.email)
        Hospital.objects.filter(pk=self.anand.pk).update(legacy_capture_location='AnandHospital')
        self.assertContains(self.client.get(home), grant.email)
        self.assertNotContains(self.client.get(reverse('hospital_home', args=[self.other.pk])), grant.email)
        self.login(self.owner, mfa=True)
        self.assertNotContains(self.client.get(home), 'Members &amp; access')
        self.assertEqual(self.client.get(reverse('platform_hospital_access', args=[self.anand.pk])).status_code, 403)

    def test_platform_owner_management_preserves_last_active_owner_and_other_roles(self):
        operator = self.user('owner-platform', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-owner-platform')
        original = self.anand.memberships.get(user=self.owner)
        other = self.member(self.anand, self.user('second-owner'), 'owner')
        doctor = self.member(self.anand, self.user('owner-management-doctor'), 'doctor')
        self.login(operator, mfa=True)
        url = reverse('platform_hospital_access', args=[self.anand.pk])
        self.assertContains(self.client.get(url), 'Manage hospital administrators')
        self.assertContains(self.client.post(url, {'action':'invite', 'owner_email':doctor.user.email}),
                            'already has a membership')
        pending_doctor = HospitalInvitation.objects.create(hospital=self.anand, email='pending-doctor@example.test',
                                                           role='doctor')
        self.assertContains(self.client.post(url, {'action':'invite', 'owner_email':pending_doctor.email}),
                            'different role')
        self.assertRedirects(self.client.post(url, {'action':'invite', 'owner_email':'additional-owner@example.test'}),
                             reverse('platform_hospitals'))
        pending = HospitalInvitation.pending().get(hospital=self.anand, email='additional-owner@example.test')
        self.assertEqual(self.client.post(url, {'action':'revoke_invitation', 'invitation_id':pending.pk}).status_code, 302)
        pending.refresh_from_db()
        self.assertIsNotNone(pending.revoked_at)
        self.assertEqual(self.client.post(url, {'action':'revoke_owner', 'member_id':doctor.pk}).status_code, 404)
        self.assertEqual(self.client.post(url, {'action':'revoke_owner', 'member_id':self.other.memberships.get().pk}).status_code, 404)
        owner_client = self.login(self.owner, mfa=True, client=Client())
        self.assertEqual(self.client.post(url, {'action':'revoke_owner', 'member_id':original.pk}).status_code, 302)
        original.refresh_from_db()
        self.assertFalse(original.active)
        self.assertEqual(owner_client.get(reverse('hospital_home', args=[self.anand.pk])).status_code, 404)
        self.assertEqual(self.client.post(url, {'action':'revoke_owner', 'member_id':other.pk}).status_code, 302)
        other.refresh_from_db()
        self.assertTrue(other.active)
        self.assertEqual(self.client.post(url, {'action':'restore_owner', 'member_id':original.pk}).status_code, 302)
        original.refresh_from_db()
        self.assertTrue(original.active)
        self.assertTrue(AuditEvent.objects.filter(hospital=self.anand, action='hospital_owner_revoked').exists())

    def test_platform_delete_requires_suspension_confirmation_and_retains_records(self):
        operator = self.user('delete-platform', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-delete-platform')
        doctor = self.member(self.anand, self.user('delete-doctor'), 'doctor')
        patient = Patient.objects.create(hospital=self.anand, patient_id='000001')
        visit = Visit.objects.create(patient=patient, treating_doctor=doctor, submitted_by=doctor.user,
            case_year='2026', consent_confirmed=True, visit_number=1, details={'name_of_patient':'Synthetic retained'})
        photo = Photo.objects.create(visit=visit, image='drive/synthetic', thumbnail=b'synthetic', size_bytes=9)
        invite = HospitalInvitation.objects.create(hospital=self.anand, email='delete-invite@example.test', role='owner')
        self.login(operator, mfa=True)
        url = reverse('platform_hospital_access', args=[self.anand.pk])
        home = reverse('hospital_home', args=[self.anand.pk])
        doctor_client = self.login(doctor.user, client=Client())
        self.assertEqual(self.client.post(url, {'action':'delete', 'confirm_delete':self.anand.pk}).status_code, 400)
        self.assertRedirects(self.client.post(url, {'action':'suspend'}), reverse('platform_hospitals'))
        self.assertEqual(doctor_client.get(home).status_code, 404)
        self.assertContains(self.client.get(url), 'Delete workspace')
        self.assertEqual(self.client.post(url, {'action':'delete'}).status_code, 400)
        self.assertRedirects(self.client.post(url, {'action':'reactivate'}), reverse('platform_hospitals'))
        self.assertEqual(doctor_client.get(home).status_code, 200)
        self.client.post(url, {'action':'suspend'})
        self.assertRedirects(self.client.post(url, {'action':'delete', 'confirm_delete':self.anand.pk}),
                             reverse('platform_hospitals'))
        self.anand.refresh_from_db()
        invite.refresh_from_db()
        self.assertFalse(self.anand.active)
        self.assertIsNotNone(self.anand.deleted_at)
        self.assertIsNotNone(invite.revoked_at)
        self.assertTrue(Photo.objects.filter(pk=photo.pk, image='drive/synthetic').exists())
        self.assertTrue(Visit.objects.filter(pk=visit.pk, patient=patient).exists())
        self.assertEqual(doctor_client.get(reverse('workspace_private_thumbnail', args=[self.anand.pk, photo.pk])).status_code, 404)
        self.assertEqual(self.client.post(url, {'action':'reactivate'}).status_code, 400)
        self.assertEqual(self.client.get(home).status_code, 404)
        self.assertContains(self.client.get(url), 'Deleted')
        self.assertTrue(AuditEvent.objects.filter(hospital=self.anand, action='hospital_deleted').exists())

    def test_visit_and_photo_authorization_is_scoped_and_grants_revoke_immediately(self):
        treating, reviewer = self.user('treating'), self.user('reviewer')
        doctor = self.member(self.anand, treating, 'doctor')
        guest = self.member(self.anand, reviewer, 'doctor')
        reviewer.user_permissions.add(Permission.objects.get(codename='compare_patients'))
        event = HospitalEvent.objects.create(hospital=self.anand, name='Synthetic camp', kind='camp')
        patient = Patient.objects.create(hospital=self.anand, patient_id='000001')
        visit = Visit.objects.create(patient=patient, event=event, treating_doctor=doctor, submitted_by=treating,
            case_year='2026', consent_confirmed=True, visit_number=1, details={'name_of_patient': 'Synthetic Case'})
        retake = Visit.objects.create(patient=patient, event=event, treating_doctor=doctor, submitted_by=treating,
            case_year='2026', consent_confirmed=True, visit_number=1, details={'name_of_patient': 'Synthetic Case'})
        photo = Photo.objects.create(visit=visit, image='drive/synthetic', thumbnail=b'synthetic', size_bytes=9)
        retake_photo = Photo.objects.create(visit=retake, image='drive/synthetic_retake', thumbnail=b'retake', size_bytes=6)
        foreign_patient = Patient.objects.create(hospital=self.other, patient_id='000001')
        foreign_visit = Visit.objects.create(patient=foreign_patient, submitted_by=self.other_owner,
            case_year='2026', consent_confirmed=True, visit_number=1, details={'name_of_patient': 'Different Hospital'})
        foreign_photo = Photo.objects.create(visit=foreign_visit, image='drive/synthetic_foreign', thumbnail=b'foreign', size_bytes=7)
        detail_url = reverse('workspace_visit_detail', args=[self.anand.pk, visit.pk])
        photo_url = reverse('workspace_private_thumbnail', args=[self.anand.pk, photo.pk])
        self.login(reviewer)
        self.assertEqual(self.client.get(detail_url).status_code, 404)
        self.assertEqual(self.client.get(photo_url).status_code, 404)
        self.assertEqual(self.client.get(reverse('private_thumbnail', args=[photo.pk])).status_code, 404)
        self.login(treating)
        share_url = reverse('share_hospital_visit', args=[self.anand.pk, visit.pk])
        self.assertEqual(self.client.post(share_url, {
            'grantee': guest.pk, 'expires_at': (timezone.now() + timedelta(days=1)).isoformat(),
        }).status_code, 302)
        reviewing_client = self.login(reviewer, client=Client())
        self.assertContains(reviewing_client.get(detail_url), 'Synthetic Case')
        delivered = reviewing_client.get(photo_url)
        self.assertEqual(delivered.content, b'synthetic')
        self.assertEqual(delivered['Cache-Control'], 'no-store, private')
        self.assertEqual(reviewing_client.get(reverse('workspace_private_thumbnail',
            args=[self.anand.pk, retake_photo.pk])).content, b'retake')
        compare_url = reverse('workspace_comparison', args=[self.anand.pk])
        recent_context = {'recent': '1', 'start_date': '2026-10-20', 'end_date': '2026-10-21', 'page': 2}
        comparison = reviewing_client.post(compare_url, {'patient_id': '1', 'return_visit': foreign_visit.pk,
            'photos': [photo.pk, foreign_photo.pk], **recent_context})
        self.assertEqual(comparison.context['selected'], [])
        self.assertNotContains(comparison, 'Different Hospital')
        self.assertNotContains(comparison, 'Back to single visit')
        comparison = reviewing_client.post(compare_url, {'patient_id': '1', 'return_visit': visit.pk,
            **recent_context})
        self.assertTrue(comparison.context['return_visit_url'].startswith(detail_url + '?recent=1&'))
        self.assertTrue(comparison.context['return_recent_url'].startswith(
            reverse('workspace_recent_visits', args=[self.anand.pk]) + '?'))
        legacy_search = reviewing_client.post(reverse('doctor_search'), {'patient_id': '1'})
        self.assertNotContains(legacy_search, 'Synthetic Case')
        grant = visit.review_grants.get()
        revoke_url = reverse('revoke_visit_grant', args=[self.anand.pk, visit.pk, grant.pk])
        self.assertEqual(self.client.post(revoke_url).status_code, 302)
        self.assertEqual(reviewing_client.get(photo_url).status_code, 404)

    def test_share_patient_visits_selectively_or_all_and_keep_case_access_scoped(self):
        treating = self.user('sharing-doctor')
        reviewer = self.user('reviewing-doctor')
        doctor = self.member(self.anand, treating, 'doctor')
        grantee = self.member(self.anand, reviewer, 'doctor')
        patient = Patient.objects.create(hospital=self.anand, patient_id='000021')
        different_patient = Patient.objects.create(hospital=self.anand, patient_id='000022')
        date = timezone.now() - timedelta(days=7)

        def make_visit(case, assigned, number, days):
            return Visit.objects.create(patient=case, treating_doctor=assigned, submitted_by=treating,
                created_at=date + timedelta(days=days), case_year='2026', consent_confirmed=True,
                visit_number=number, details={'name_of_patient': 'Synthetic Sharing Case'})

        first = make_visit(patient, doctor, 1, 0)
        retake = make_visit(patient, doctor, 1, 0)
        second = make_visit(patient, doctor, 2, 1)
        unnumbered = make_visit(patient, doctor, None, 2)
        outside = make_visit(different_patient, doctor, 3, 3)
        make_visit(patient, grantee, 4, 4)
        self.login(treating)
        share = reverse('share_hospital_visit', args=[self.anand.pk, retake.pk])
        response = self.client.get(share)
        self.assertContains(response, 'Synthetic Sharing Case')
        self.assertContains(response, '000021')
        self.assertEqual({pk for pk, _ in response.context['form'].fields['visits'].choices},
                         {first.pk, second.pk, unnumbered.pk})
        self.assertEqual(response.context['form'].fields['visits'].initial, [first.pk])
        fields = {'grantee': grantee.pk, 'expires_at': (timezone.now() + timedelta(days=1)).isoformat()}
        rejected = self.client.post(share, {**fields, 'share_scope': 'selected', 'visits': [outside.pk]})
        self.assertContains(rejected, 'Select a valid choice.')
        self.assertContains(self.client.post(share, {**fields, 'share_scope': 'selected'}), 'Select at least one visit.')
        self.assertFalse(VisitReviewGrant.objects.exists())
        self.assertRedirects(self.client.post(share, {**fields, 'share_scope': 'selected', 'visits': [second.pk]}), share)
        self.assertEqual(set(VisitReviewGrant.objects.values_list('visit_id', flat=True)), {second.pk})
        reviewing_client = self.login(reviewer, client=Client())

        def detail(visit):
            return reverse('workspace_visit_detail', args=[self.anand.pk, visit.pk])

        self.assertEqual(reviewing_client.get(detail(first)).status_code, 404)
        self.assertEqual(reviewing_client.get(detail(second)).status_code, 200)
        self.assertRedirects(self.client.post(share, {**fields, 'share_scope': 'all'}), share)
        self.assertEqual(set(VisitReviewGrant.objects.values_list('visit_id', flat=True)),
                         {first.pk, second.pk, unnumbered.pk})
        for visit in (first, retake, second, unnumbered):
            self.assertEqual(reviewing_client.get(detail(visit)).status_code, 200)
        self.assertEqual(reviewing_client.get(detail(outside)).status_code, 404)
        future = make_visit(patient, doctor, 5, 7)
        self.assertEqual(reviewing_client.get(detail(future)).status_code, 404)
        grant = VisitReviewGrant.objects.get(visit=second)
        revoke = reverse('revoke_visit_grant', args=[self.anand.pk, second.pk, grant.pk])
        self.assertContains(self.client.get(share), revoke)
        self.assertEqual(self.client.post(revoke).status_code, 302)
        self.assertEqual(reviewing_client.get(detail(second)).status_code, 404)
        self.assertEqual(reviewing_client.get(detail(first)).status_code, 200)

    def test_admin_manages_treatment_sites_without_doctor_assignments(self):
        self.login(self.owner, mfa=True)
        url = reverse('add_hospital_event', args=[self.anand.pk])
        listing = reverse('hospital_events', args=[self.anand.pk])
        self.assertContains(self.client.get(listing), 'Hospital (Central OPD)')
        self.assertRedirects(self.client.post(url, {'name': 'Synthetic Peripheral', 'kind': 'opd'}), listing)
        self.assertRedirects(self.client.post(url, {'name': 'Synthetic Camp', 'kind': 'camp'}), listing)
        self.assertContains(self.client.get(listing), 'Synthetic Peripheral')
        self.assertContains(self.client.post(url, {'name': 'Synthetic Camp', 'kind': 'camp'}),
                            'A treatment site with this name already exists.')
        self.assertFalse(HospitalAssignment.objects.exists())
        assistant = self.user('site-assistant')
        self.member(self.anand, assistant, 'assistant')
        self.member(self.anand, self.user('site-doctor'), 'doctor')
        self.login(assistant)
        capture = reverse('workspace_submit_patient_details', args=[self.anand.pk])
        page = self.client.get(capture)
        self.assertContains(page, 'Synthetic Peripheral')
        self.assertContains(page, 'Synthetic Camp')
        self.assertEqual(page.context['form']['treatment_site'].value(), '')
        self.assertEqual(self.client.post(url, {'name': 'Unauthorized site', 'kind': 'camp'}).status_code, 403)

    def test_doctor_can_select_another_treating_doctor_for_a_regular_workspace_visit(self):
        capturing_user = self.user('capturing-doctor')
        clinician = self.member(self.anand, capturing_user, 'doctor')
        colleague = self.member(self.anand, self.user('selected-doctor'), 'doctor')
        event = HospitalEvent.objects.create(hospital=self.anand, name='Synthetic OPD', kind='opd')
        HospitalDriveConnection.objects.create(hospital=self.anand, owner_email=self.owner.email,
            google_subject='synthetic-storage', root_id='synthetic_root', credential=b'test')
        self.login(capturing_user)
        capture = reverse('workspace_submit_patient_details', args=[self.anand.pk])
        form = self.client.get(capture).context['form']
        self.assertEqual(form['treating_doctor'].value(), clinician.pk)
        self.assertEqual(form['treatment_site'].value(), '')
        self.assertContains(self.client.get(capture), 'Hospital (Central OPD)')
        foreign = HospitalEvent.objects.create(hospital=self.other, name='Foreign camp', kind='camp')
        self.assertContains(self.client.post(capture, submission(treating_doctor=colleague.pk,
            treatment_site=foreign.pk, patient_images=synthetic_photo())), 'Select a valid choice')
        self.assertFalse(Visit.objects.exists())
        with patch('users.workspace_drive.HospitalDriveStorage.save', return_value='drive/synthetic_photo'):
            result = self.client.post(capture, submission(treating_doctor=colleague.pk,
                treatment_site=event.pk, patient_images=synthetic_photo()), HTTP_ACCEPT='application/json')
            self.assertEqual(result.status_code, 201)
            central = self.client.post(capture, submission(treating_doctor=colleague.pk,
                patient_images=synthetic_photo()), HTTP_ACCEPT='application/json')
        self.assertEqual(central.status_code, 201)
        saved = Visit.objects.get(event=event)
        self.assertEqual(saved.treating_doctor, colleague)
        self.assertEqual(saved.patient, Visit.objects.get(event=None).patient)
        self.assertContains(self.client.get(result.json()['redirect_url']), '1 image uploaded successfully.')
        search = reverse('workspace_doctor_search', args=[self.anand.pk])
        colleague_client = self.login(colleague.user, client=Client())
        result = colleague_client.post(search, {'treatment_site': event.pk})
        self.assertEqual(result.context['visits'], [saved])
        recent = colleague_client.get(reverse('workspace_recent_visits', args=[self.anand.pk]),
                                      {'treatment_site': event.pk})
        self.assertEqual(list(recent.context['page']), [saved])
        self.assertIn(f'treatment_site={event.pk}', recent.context['date_query'])
        self.assertEqual(self.client.get(reverse('workspace_visit_detail', args=[self.anand.pk, saved.pk])).status_code, 404)
        event.archived = True
        event.save(update_fields=['archived'])
        self.assertContains(self.client.post(capture, submission(treating_doctor=colleague.pk,
            treatment_site=event.pk, patient_images=synthetic_photo())), 'Select a valid choice')

    def test_assistant_grant_expiry_blocks_submission_and_scopes_external_storage(self):
        assistant, doctor = self.user('assistant'), self.user('doctor')
        member = self.member(self.anand, assistant, 'assistant')
        clinician = self.member(self.anand, doctor, 'doctor')
        event = HospitalEvent.objects.create(hospital=self.anand, name='Synthetic OPD', kind='opd')
        foreign_doctor = self.member(self.other, doctor, 'doctor')
        clinician.clinical_name = 'Dr. Synthetic'
        clinician.save(update_fields=['clinical_name'])
        self.login(self.owner, mfa=True)
        settings_url = reverse('hospital_settings', args=[self.anand.pk])
        hospital_fields = {'name': self.anand.name, 'time_zone': self.anand.time_zone}
        self.assertContains(self.client.post(settings_url, {**hospital_fields, 'default_doctor': foreign_doctor.pk}),
                            'Select a valid choice.')
        self.assertEqual(self.client.post(settings_url, {**hospital_fields, 'default_doctor': clinician.pk}).status_code, 302)
        Patient.objects.create(hospital=self.other, patient_id='000001')
        drive = HospitalDriveConnection.objects.create(hospital=self.anand, owner_email=self.owner.email,
            google_subject='synthetic-storage', root_id='synthetic_root', credential=b'test')
        self.login(assistant)
        url = reverse('workspace_submit_patient_details', args=[self.anand.pk])
        capture = self.client.get(url)
        self.assertContains(capture, 'Dr. Synthetic')
        self.assertContains(capture, 'id="visit-details"')
        self.assertEqual(capture.context['form'].initial['treating_doctor'], clinician.pk)
        self.assertEqual(capture.context['form']['treatment_site'].value(), '')
        data = submission(treating_doctor=clinician.pk, treatment_site=event.pk, patient_images=synthetic_photo())
        with patch('users.workspace_drive.HospitalDriveStorage.save', return_value='drive/synthetic_photo') as save:
            response = self.client.post(url, data, HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 201)
        photo = Photo.objects.get(drive_connection=drive)
        self.assertEqual(photo.visit.patient.hospital, self.anand)
        self.assertEqual(photo.visit.treating_doctor, clinician)
        self.assertEqual(photo.visit.submitted_by, assistant)
        save.assert_called_once()
        member.capture_expires_at = timezone.now()
        member.save(update_fields=['capture_expires_at'])
        self.assertEqual(self.client.get(response.json()['redirect_url']).status_code, 403)
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_drive_reconnect_cancellation_and_replay_preserve_working_credentials(self):
        self.login(self.owner, mfa=True)
        redirect_uri = 'https://records.example.test' + reverse('hospital_drive_callback')
        with override_settings(HOSPITAL_DRIVE_CLIENT_ID='synthetic-client', HOSPITAL_DRIVE_CLIENT_SECRET='test-secret',
                               HOSPITAL_DRIVE_REDIRECT_URI=redirect_uri, HOSPITAL_DRIVE_KEYS=[Fernet.generate_key().decode()]):
            drive = HospitalDriveConnection(hospital=self.anand, owner_email=self.owner.email,
                google_subject='subject-owner', root_id='synthetic_root')
            original = Credentials('synthetic-access', refresh_token='synthetic-refresh', scopes=SCOPES)
            drive.credential = encrypt_credentials(drive, original)
            drive.save()
            url = reverse('begin_drive_connection', args=[self.anand.pk])
            start = self.client.post(url)
            self.assertEqual(start.status_code, 302)
            authorization = parse_qs(urlsplit(start.url).query)
            self.assertEqual(authorization['code_challenge_method'], ['S256'])
            callback = reverse('hospital_drive_callback')
            state = authorization['state'][0]
            self.assertEqual(self.client.get(callback, {'state': state, 'error': 'access_denied'}).status_code, 302)
            self.assertEqual(self.client.get(callback, {'state': state, 'code': 'test'}).status_code, 404)
            self.assertEqual(HospitalDriveAttempt.objects.filter(consumed_at__isnull=False).count(), 1)
            drive.refresh_from_db()
            self.assertEqual(drive.version, 1)
            self.assertEqual(credentials_for(drive).refresh_token, 'synthetic-refresh')
            self.assertNotIn(b'synthetic-refresh', bytes(drive.credential))
            state = parse_qs(urlsplit(self.client.post(url).url).query)['state'][0]
            refreshed = Credentials('new-access', refresh_token='new-refresh', scopes=SCOPES)
            with (patch('users.workspace_drive_views.verified_credentials', return_value=refreshed),
                  patch('users.workspace_drive_views.verify_drive') as verify):
                self.assertEqual(self.client.get(callback, {'state': state, 'code': 'test'}).status_code, 302)
            drive.refresh_from_db()
            verify.assert_called_once()
            self.assertEqual(drive.version, 2)
            self.assertEqual(drive.root_id, 'synthetic_root')
            self.assertEqual(credentials_for(drive).refresh_token, 'new-refresh')

    def test_original_drive_reconnect_preserves_legacy_references_and_separate_workspace_connection(self):
        from .workspace_drive import OriginalDriveStorage
        Hospital.objects.filter(pk=self.anand.pk).update(
            legacy_drive_authorized=True, legacy_capture_location='AnandHospital')
        self.member(self.anand, self.other_owner, 'owner')
        doctor = self.anand.memberships.get(user=self.owner)
        patient = Patient.objects.create(patient_id='000001', location='AnandHospital')
        visit = Visit.objects.create(patient=patient, treating_doctor=doctor, submitted_by=self.owner,
            case_year='2026', consent_confirmed=True, visit_number=1, details={'name_of_patient':'Synthetic'})
        photo = Photo.objects.create(visit=visit, image='drive/synthetic_photo', thumbnail=b'synthetic', size_bytes=9)
        separate = HospitalDriveConnection.objects.create(hospital=self.anand, owner_email=self.owner.email,
            google_subject='subject-owner', root_id='separate_root', credential=b'separate')
        redirect_uri = 'https://records.example.test' + reverse('hospital_drive_callback')
        with override_settings(PHOTO_STORAGE='drive', DRIVE_STORAGE_OWNER_EMAIL=self.owner.email,
                DRIVE_ROOT_FOLDER_ID='original_root', DRIVE_LOCATION_FOLDER_IDS={'AnandHospital':'original_location'},
                HOSPITAL_DRIVE_CLIENT_ID='synthetic-client', HOSPITAL_DRIVE_CLIENT_SECRET='synthetic-secret',
                HOSPITAL_DRIVE_REDIRECT_URI=redirect_uri, HOSPITAL_DRIVE_KEYS=[Fernet.generate_key().decode()]):
            start_url = reverse('begin_drive_connection', args=[self.anand.pk])
            page = reverse('hospital_drive_settings', args=[self.anand.pk])
            callback = reverse('hospital_drive_callback')
            self.login(self.other_owner, mfa=True)
            self.assertNotContains(self.client.get(page), 'name="kind" value="original"')
            self.assertEqual(self.client.post(start_url, {'kind':'original'}).status_code, 403)
            self.login(self.owner, mfa=True)
            self.assertContains(self.client.get(page), 'name="kind" value="original"')
            storage = OriginalDriveStorage('synthetic-host-token', 'original_root',
                                           {'AnandHospital':'original_location'})
            with patch('users.drive_storage.authorized_session', return_value='host-session') as host:
                self.assertEqual(storage.session(), 'host-session')
                host.assert_called_once()
            state = parse_qs(urlsplit(self.client.post(start_url, {'kind':'original'}).url).query)['state'][0]
            self.assertEqual(self.client.get(callback, {'state':state, 'error':'access_denied'}).status_code, 302)
            self.assertFalse(self.anand.drive_connections.filter(kind='original').exists())
            state = parse_qs(urlsplit(self.client.post(start_url, {'kind':'original'}).url).query)['state'][0]
            refreshed = Credentials('synthetic-access', refresh_token='synthetic-refresh', scopes=SCOPES)
            with patch('users.workspace_drive_views.verified_credentials', return_value=refreshed), \
                    patch('users.workspace_drive_views.verify_original_drive',
                          side_effect=DriveStorageError('Synthetic failed verification')):
                self.assertEqual(self.client.get(callback, {'state':state, 'code':'test'}).status_code, 302)
            self.assertFalse(self.anand.drive_connections.filter(kind='original').exists())
            def verify(connection, credentials, known, sample):
                self.assertEqual(known, ['drive/synthetic_photo'])
                connection.root_id = 'original_root'
            state = parse_qs(urlsplit(self.client.post(start_url, {'kind':'original'}).url).query)['state'][0]
            with patch('users.workspace_drive_views.verified_credentials', return_value=refreshed), \
                    patch('users.workspace_drive_views.verify_original_drive', side_effect=verify):
                self.assertEqual(self.client.get(callback, {'state':state, 'code':'test'}).status_code, 302)
            original = self.anand.drive_connections.get(kind='original')
            self.assertEqual(original.root_id, 'original_root')
            self.assertEqual(credentials_for(original).refresh_token, 'synthetic-refresh')
            separate.refresh_from_db()
            self.assertEqual(separate.root_id, 'separate_root')
            photo.refresh_from_db()
            self.assertEqual(photo.image.name, 'drive/synthetic_photo')
            self.assertIsNone(photo.drive_connection_id)
            with patch('users.workspace_drive.drive_session', return_value='new-session') as session:
                self.assertEqual(storage.session(), 'new-session')
                self.assertEqual(session.call_args.args[0].connection.pk, original.pk)
            original.state = HospitalDriveConnection.State.RECONNECT
            original.save(update_fields=['state'])
            self.assertContains(self.client.get(page), 'Google Drive needs reconnection')
            with self.assertRaises(DriveStorageError):
                storage.session()

    @override_settings(HOSPITAL_WORKSPACES_ENABLED=False)
    def test_admin_default_selection_and_verified_storage_enable_only_selected_workspace(self):
        member = self.anand.memberships.get(user=self.owner)
        self.login(self.owner, mfa=True)
        index = reverse('index')
        capture = reverse('workspace_submit_patient_details', args=[self.anand.pk])
        personal = reverse('personal_doctor_search', args=[self.anand.pk])
        recent = reverse('personal_recent_visits', args=[self.anand.pk])
        organization = reverse('workspace_doctor_search', args=[self.anand.pk])
        staff = reverse('hospital_staff', args=[self.anand.pk])
        self.assertContains(self.client.get(index), 'Set myself as default treating doctor')
        self.assertContains(self.client.post(staff, {'email':self.owner.email, 'role':'doctor'}),
                            'already has a hospital membership')
        self.assertFalse(HospitalInvitation.pending().filter(hospital=self.anand, email=self.owner.email).exists())
        duplicate = HospitalInvitation.objects.create(hospital=self.anand, email=self.owner.email, role='doctor')
        self.assertRedirects(self.client.post(reverse('accept_hospital_invitation', args=[duplicate.pk])), index)
        duplicate.refresh_from_db()
        self.assertIsNotNone(duplicate.revoked_at)
        member.refresh_from_db()
        self.assertEqual(member.role, 'owner')
        redundant = HospitalInvitation.objects.create(hospital=self.anand, email=self.owner.email, role='doctor')
        self.assertRedirects(self.client.post(reverse('set_self_default_doctor', args=[self.anand.pk])), index)
        redundant.refresh_from_db()
        self.assertIsNotNone(redundant.revoked_at)
        self.anand.refresh_from_db()
        self.assertEqual(self.anand.default_doctor_id, member.pk)
        self.assertFalse(self.anand.clinical_enabled)
        self.assertEqual(self.client.get(capture).status_code, 404)
        redirect_uri = 'https://records.example.test' + reverse('hospital_drive_callback')
        with override_settings(HOSPITAL_DRIVE_CLIENT_ID='synthetic-client', HOSPITAL_DRIVE_CLIENT_SECRET='test-secret',
                HOSPITAL_DRIVE_REDIRECT_URI=redirect_uri, HOSPITAL_DRIVE_KEYS=[Fernet.generate_key().decode()]):
            start = self.client.post(reverse('begin_drive_connection', args=[self.anand.pk]))
            state = parse_qs(urlsplit(start.url).query)['state'][0]
            def verify(connection, credentials, known, sample):
                connection.root_id = 'synthetic_root'
            with patch('users.workspace_drive_views.verified_credentials', return_value=Credentials(
                    'synthetic-access', refresh_token='synthetic-refresh', scopes=SCOPES)), \
                    patch('users.workspace_drive_views.verify_drive', side_effect=verify):
                self.assertEqual(self.client.get(reverse('hospital_drive_callback'), {'state':state, 'code':'test'}).status_code, 302)
        self.anand.refresh_from_db()
        self.other.refresh_from_db()
        member.refresh_from_db()
        self.assertTrue(member.can_treat)
        self.assertTrue(self.anand.clinical_enabled)
        self.assertFalse(self.other.clinical_enabled)
        dashboard = self.client.get(index)
        for url in (capture, personal, recent, organization):
            self.assertContains(dashboard, f'href="{url}"')
            self.assertEqual(self.client.get(url).status_code, 200)
        self.assertEqual(self.client.get(reverse('workspace_recent_visits', args=[self.other.pk])).status_code, 404)

    def test_platform_can_remove_conflicting_doctor_invitation_without_changing_owner(self):
        operator = self.user('invitation-platform', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-invitation-platform')
        invite = HospitalInvitation.objects.create(hospital=self.anand, email=self.owner.email, role='doctor')
        other_invite = HospitalInvitation.objects.create(hospital=self.other, email=self.owner.email, role='doctor')
        self.login(operator, mfa=True)
        workspace = reverse('platform_hospital_access', args=[self.anand.pk])
        self.assertContains(self.client.get(workspace), str(invite.pk))
        self.assertEqual(self.client.post(workspace, {'action':'revoke_invitation', 'invitation_id':other_invite.pk}).status_code, 404)
        self.assertEqual(self.client.post(workspace, {'action':'revoke_invitation', 'invitation_id':invite.pk}).status_code, 302)
        invite.refresh_from_db()
        other_invite.refresh_from_db()
        self.assertIsNotNone(invite.revoked_at)
        self.assertIsNone(other_invite.revoked_at)
        self.assertTrue(self.anand.memberships.filter(user=self.owner, role='owner', active=True).exists())

    def test_http_oauth_callback_is_only_allowed_for_an_opted_in_local_pilot(self):
        path = reverse('hospital_drive_callback')
        with override_settings(DEBUG=True, HOSPITAL_DRIVE_ALLOW_LOCAL_HTTP=True,
                HOSPITAL_DRIVE_CLIENT_ID='synthetic', HOSPITAL_DRIVE_CLIENT_SECRET='synthetic',
                HOSPITAL_DRIVE_KEYS=[Fernet.generate_key().decode()],
                HOSPITAL_DRIVE_REDIRECT_URI=f'http://localhost:8765{path}'):
            self.assertTrue(configured())
            with override_settings(DEBUG=False):
                self.assertFalse(configured())
            with override_settings(HOSPITAL_DRIVE_ALLOW_LOCAL_HTTP=False):
                self.assertFalse(configured())
            with override_settings(HOSPITAL_DRIVE_REDIRECT_URI=f'http://localhost.example.test:8765{path}'):
                self.assertFalse(configured())

    def test_stale_revocation_cannot_overwrite_a_new_drive_connection(self):
        original = Credentials('synthetic-access', refresh_token='synthetic-refresh', scopes=SCOPES)
        with override_settings(HOSPITAL_DRIVE_KEYS=[Fernet.generate_key().decode()],
                               HOSPITAL_DRIVE_CLIENT_ID='synthetic', HOSPITAL_DRIVE_CLIENT_SECRET='synthetic'):
            drive = HospitalDriveConnection(hospital=self.anand, owner_email=self.owner.email,
                google_subject='subject-owner', root_id='synthetic_root')
            drive.credential = encrypt_credentials(drive, original)
            drive.save()
            credentials = credentials_for(drive)
            with patch.object(Credentials, 'refresh',
                              side_effect=RefreshError('synthetic', {'error': 'invalid_grant'})):
                with self.assertRaises(RevokedHospitalDriveGrant) as failure:
                    credentials.refresh(None)
            HospitalDriveConnection.objects.filter(pk=drive.pk).update(version=2)
            failure.exception.mark_reconnect_required()
            drive.refresh_from_db()
            self.assertEqual(drive.state, HospitalDriveConnection.State.CONNECTED)

            with patch.object(Credentials, 'refresh',
                              side_effect=RefreshError('synthetic', {'error': 'invalid_grant'})):
                with self.assertRaises(RevokedHospitalDriveGrant) as failure:
                    credentials_for(drive).refresh(None)
            failure.exception.mark_reconnect_required()
            drive.refresh_from_db()
            self.assertEqual(drive.state, HospitalDriveConnection.State.RECONNECT)

    def test_deleting_empty_workspace_deactivates_members_and_releases_drive_owner(self):
        operator = self.user('delete-operator', mfa=True)
        PlatformAdministrator.objects.create(email=operator.email, google_subject='subject-delete-operator')
        self.login(operator, mfa=True)
        empty = Hospital.objects.create(name='Empty Workspace', workspace_type=Hospital.Type.CLINIC, active=False)
        owner_user = self.user('empty-owner')
        member = self.member(empty, owner_user, 'owner')
        HospitalDriveConnection.objects.create(
            hospital=empty, owner_email=owner_user.email, google_subject='subject-empty-owner',
            root_id='empty-root', credential=b'synthetic',
        )
        # Active Drive owner email is blocked when creating a new workspace.
        create_resp = self.client.post(reverse('platform_hospitals'), {
            'name': 'Second Workspace',
            'workspace_type': Hospital.Type.CLINIC,
            'time_zone': 'Asia/Kolkata',
            'owner_email': owner_user.email,
        })
        self.assertEqual(create_resp.status_code, 200)
        self.assertContains(create_resp, 'already stores photos for another workspace')

        # Deleting the empty workspace deactivates memberships and releases the Drive row.
        url = reverse('platform_hospital_access', args=[empty.pk])
        self.assertRedirects(self.client.post(url, {'action': 'delete', 'confirm_delete': str(empty.pk)}),
                             reverse('platform_hospitals'))
        member.refresh_from_db()
        self.assertFalse(member.active)
        self.assertFalse(HospitalDriveConnection.objects.filter(hospital=empty).exists())
        self.assertContains(self.client.get(url), 'Closed')
