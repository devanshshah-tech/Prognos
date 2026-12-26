import tempfile
import uuid
from datetime import date, datetime, timedelta, timezone as datetime_timezone
from io import BytesIO, StringIO
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from PIL import Image
from allauth.account.models import EmailAddress
from allauth.socialaccount.models import SocialAccount, SocialLogin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission, AnonymousUser
from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from .access import can_submit
from .adapters import ClosedAccountAdapter, InvitedSocialAdapter
from .admin import AccessForm
from .models import Hospital, HospitalMembership, Patient, Visit, Photo, AssistantAccess, AuditEvent, one_year_from_now
from .services import compress_photos, save_submission


def synthetic_photo(size=(64, 64), exif=None):
    output = BytesIO()
    image = Image.new('RGB', size, (120, 160, 180))
    image.save(output, 'JPEG', **({'exif': exif} if exif else {}))
    return SimpleUploadedFile('synthetic.jpg', output.getvalue(), content_type='image/jpeg')


def submission(**kwargs):
    return {'submission_id': str(uuid.uuid4()), 'patient_id': '000001', 'consent_confirmed': True,
        'opd_number': 'OPD-1', 'case_year': '2026', 'name_of_patient': 'Synthetic patient',
        'age': 25, 'gender': 'O', 'diagnosis': 'Synthetic injury', 'name_of_assistant': 'Synthetic assistant',
        'roll_number': '1', **kwargs}


@override_settings(STORAGES={'default': {'BACKEND': 'users.storage.PrivateFileStorage'},
    'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}})
class ClinicalWorkflowTests(TestCase):
    def setUp(self):
        self.media = tempfile.TemporaryDirectory()
        self.addCleanup(self.media.cleanup)
        settings = override_settings(MEDIA_ROOT=self.media.name)
        settings.enable()
        self.addCleanup(settings.disable)
        self.assistant = get_user_model().objects.create_user('assistant', email='assistant@example.test')
        EmailAddress.objects.create(user=self.assistant, email=self.assistant.email, verified=True, primary=True)
        self.grant = AssistantAccess.objects.create(email=self.assistant.email, reason='Synthetic semester')
        self.doctor = get_user_model().objects.create_user('doctor')
        self.doctor.user_permissions.add(Permission.objects.get(codename='compare_patients'))
        self.client.force_login(self.assistant)

    @override_settings(WORKSPACE_APPLICATIONS_ENABLED=True)
    def test_existing_legacy_staff_do_not_see_workspace_applications(self):
        for user in (self.assistant, self.doctor):
            self.client.force_login(user)
            self.assertNotContains(self.client.get(reverse('index')), reverse('workspace_interest'))

    def create_visit(self, **kwargs):
        return save_submission(self.assistant, submission(**kwargs), compress_photos([synthetic_photo()]))

    def test_public_home_and_privacy_need_no_login_and_expose_no_clinical_records(self):
        self.create_visit()
        self.client.logout()
        home = self.client.get(reverse('index'))
        self.assertContains(home, '<h1>PROGNOS</h1>')
        self.assertContains(home, 'propose a diagnosis')
        self.assertContains(home, reverse('privacy_policy'))
        self.assertContains(
            home, '<a href="https://devanshshah-tech.github.io/Prognos/" target="_blank" '
            'rel="noopener noreferrer" aria-label="Help (opens in a new tab)">Help</a>', html=True,
        )
        self.assertNotContains(home, 'Synthetic patient')
        policy = self.client.get(reverse('privacy_policy'))
        self.assertContains(policy, 'Google Drive')
        self.assertContains(policy, 'Retention and deletion')
        self.assertContains(policy, 'Back to home')
        self.assertNotContains(policy, 'Synthetic patient')
        google_login = self.client.get(reverse('google_login'))
        self.assertContains(google_login, 'Continue with Google')
        self.assertContains(home, '<title>PROGNOS</title>')
        self.assertContains(google_login, '<title>Sign in | PROGNOS</title>')
        self.assertContains(policy, '<title>Privacy policy | PROGNOS</title>')
        denied = self.client.get(reverse('access_denied'))
        self.assertContains(denied, '<title>Choose another account | PROGNOS</title>', status_code=403)
        self.assertContains(self.client.get(reverse('admin:login')), 'PROGNOS administration')
        for page in (home, google_login, policy):
            self.assertContains(page, 'class="brand">PROGNOS</a>')
            for hospital_brand in ('Anand Hospital', 'Tribhuvandas Foundation', 'Hospital_Logo.jpg'):
                self.assertNotContains(page, hospital_brand)
        self.assertEqual(self.client.post(reverse('privacy_policy')).status_code, 405)
        health = self.client.get(reverse('health'))
        self.assertEqual(health.content, b'ok')
        self.assertEqual(self.client.get(reverse('doctor_search')).status_code, 302)

    def test_unlisted_and_unverified_users_cannot_submit(self):
        self.assertFalse(can_submit(AnonymousUser()))
        EmailAddress.objects.filter(user=self.assistant).update(verified=False)
        self.assertEqual(self.client.get(reverse('submit_patient_details')).status_code, 403)
        EmailAddress.objects.filter(user=self.assistant).update(verified=True)
        self.grant.delete()
        self.assertEqual(self.client.get(reverse('submit_patient_details')).status_code, 403)

    def test_revocation_rechecks_existing_session(self):
        self.assertEqual(self.client.get(reverse('submit_patient_details')).status_code, 200)
        self.grant.revoked = True
        self.grant.save()
        self.assertEqual(self.client.post(reverse('submit_patient_details'), submission()).status_code, 403)

    def test_expiry_and_extension(self):
        self.grant.starts_at = timezone.now() - timedelta(days=400)
        self.grant.expires_at = timezone.now() - timedelta(seconds=1)
        self.grant.save()
        self.assertFalse(can_submit(self.assistant))
        self.grant.expires_at = timezone.now() + timedelta(days=60)
        self.grant.save()
        self.assertTrue(can_submit(self.assistant))

    def test_future_grant_denied(self):
        self.grant.starts_at = timezone.now() + timedelta(days=1)
        self.grant.save()
        self.assertFalse(can_submit(self.assistant))

    def test_staff_without_doctor_permission_cannot_review(self):
        self.assistant.is_staff = True
        self.assistant.save()
        self.assertEqual(self.client.get(reverse('comparison')).status_code, 403)
        self.assertEqual(self.client.get(reverse('doctor_search')).status_code, 403)

    def test_photos_private_and_no_public_url(self):
        photo = self.create_visit().photos.get()
        url = reverse('private_photo', args=[photo.pk])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(reverse('private_thumbnail', args=[photo.pk])).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.doctor)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store, private')
        self.assertEqual(response['Content-Type'], 'image/jpeg')
        # Consume through Django's test-client wrapper so request-finished cleanup
        # does not close the PostgreSQL transaction shared by this TestCase class.
        self.assertTrue(b''.join(response.streaming_content).startswith(b'\xff\xd8'))
        self.assertTrue(response.closed)
        with self.assertRaises(ValueError):
            _ = photo.image.url
        self.assertEqual(self.client.get('/media/' + photo.image.name).status_code, 404)

    def test_private_thumbnail_is_small_and_reuses_backfilled_bytes(self):
        jpeg = compress_photos([synthetic_photo(size=(1024, 512))])[0]
        photo = save_submission(self.assistant, submission(), [jpeg]).photos.get()
        url = reverse('private_thumbnail', args=[photo.pk])
        self.client.force_login(self.doctor)
        with patch.object(photo.image.storage, 'open', side_effect=OSError) as original:
            response = self.client.get(url)
        original.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['Cache-Control'], 'no-store, private')
        with Image.open(BytesIO(response.content)) as image:
            self.assertEqual(image.size, (256, 128))
            self.assertFalse(image.getexif())

        Photo.objects.filter(pk=photo.pk).update(thumbnail=None)
        with patch.object(photo.image.storage, 'open', side_effect=OSError):
            self.assertEqual(self.client.get(url).status_code, 503)
        self.assertTrue(Photo.objects.filter(pk=photo.pk, thumbnail__isnull=True).exists())
        self.assertEqual(self.client.get(url).content, response.content)
        with patch.object(photo.image.storage, 'open', side_effect=OSError) as original:
            self.assertEqual(self.client.get(url).content, response.content)
        original.assert_not_called()

    def test_consent_required_on_server(self):
        data = submission(consent_confirmed=False)
        data['patient_images'] = synthetic_photo()
        response = self.client.post(reverse('submit_patient_details'), data)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(Visit.objects.exists())
        with self.assertRaises(ValidationError):
            save_submission(self.assistant, submission(consent_confirmed=False), [b'abc'])

    def test_successful_submission_stores_identity_and_never_emails(self):
        data = submission()
        data.pop('opd_number')  # Aadhar/ABHA is optional, including a missing POST key.
        data['patient_images'] = synthetic_photo()
        with patch('django.core.mail.EmailMessage.send') as send:
            response = self.client.post(reverse('submit_patient_details'), data)
        self.assertEqual(response.status_code, 302)
        send.assert_not_called()
        visit = Visit.objects.get()
        self.assertEqual(visit.opd_number, '')
        self.assertEqual(visit.submitted_by, self.assistant)
        self.assertTrue(visit.consent_confirmed)
        self.assertEqual(visit.patient.photo_bytes, visit.photos.get().size_bytes)
        self.assertTrue(AuditEvent.objects.filter(action='submission').exists())

    @override_settings(CLINICAL_UPLOADS_ENABLED=False, PREVIEW_MODE=True)
    def test_preview_camera_page_cannot_persist_visits(self):
        page = self.client.get(reverse('submit_patient_details'))
        self.assertContains(page, 'Camera preview is available')
        self.assertContains(page, 'data-uploads-enabled="false"')
        data = submission()
        data['patient_images'] = synthetic_photo()
        response = self.client.post(reverse('submit_patient_details'), data)
        self.assertContains(response, 'Saving visits is disabled')
        self.assertFalse(Visit.objects.exists())
        self.assertFalse(Photo.objects.exists())
        with self.assertRaises(ValidationError):
            self.create_visit()

    @override_settings(PHOTO_STORAGE='drive')
    def test_drive_upload_reference_is_saved_and_failure_rolls_back(self):
        from .drive_storage import DriveStorageError
        storage_settings = {'default': {'BACKEND': 'users.drive_storage.PrivateDriveStorage',
            'OPTIONS': {'credentials_file': 'synthetic.json', 'root_folder_id': 'synthetic_root'}},
            'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}}
        with override_settings(STORAGES=storage_settings), \
                patch('users.drive_storage.authorized_session'), \
                patch('users.drive_storage.PrivateDriveStorage._folder', return_value='synthetic_folder'), \
                patch('users.drive_storage.PrivateDriveStorage._create', return_value='synthetic_file'):
            visit = self.create_visit()
            self.assertEqual(visit.photos.get().image.name, 'drive/synthetic_file')
        with override_settings(STORAGES=storage_settings), \
                patch('users.drive_storage.authorized_session'), \
                patch('users.drive_storage.PrivateDriveStorage._folder', return_value='synthetic_folder'), \
                patch('users.drive_storage.PrivateDriveStorage._create', side_effect=DriveStorageError('synthetic')):
            with self.assertRaises(DriveStorageError):
                self.create_visit(patient_id='000003')
            self.assertFalse(Patient.objects.filter(patient_id='000003').exists())


    def test_save_service_refuses_an_empty_photo_queue(self):
        for photos in ([], [b'']):
            with self.assertRaises(ValidationError):
                save_submission(self.assistant, submission(), photos)
        self.assertFalse(Patient.objects.exists())
        self.assertFalse(Visit.objects.exists())
        self.assertFalse(Photo.objects.exists())

    @override_settings(PHOTO_STORAGE='drive')
    def test_second_photo_upload_failure_rolls_back_entire_visit_and_quota(self):
        from .drive_storage import DriveStorageError
        storage_settings = {'default': {'BACKEND': 'users.drive_storage.PrivateDriveStorage',
            'OPTIONS': {'credentials_file': 'synthetic.json', 'root_folder_id': 'synthetic_root'}},
            'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'}}
        for existing in (False, True):
            case = '000004' if existing else '000005'
            if existing:
                patient = Patient.objects.create(patient_id=case, photo_bytes=123)
            with override_settings(STORAGES=storage_settings), \
                    patch('users.drive_storage.authorized_session'), \
                    patch('users.drive_storage.PrivateDriveStorage._folder', return_value='synthetic_folder'), \
                    patch('users.drive_storage.PrivateDriveStorage._create',
                        side_effect=['first_synthetic_file', DriveStorageError('second upload failed')]), \
                    patch('users.drive_storage.PrivateDriveStorage.delete') as cleanup:
                with self.assertRaises(DriveStorageError):
                    save_submission(self.assistant, submission(patient_id=case),
                                    compress_photos([synthetic_photo(), synthetic_photo()]))
                cleanup.assert_called_once_with('drive/first_synthetic_file')
            self.assertFalse(Visit.objects.exists())
            self.assertFalse(Photo.objects.exists())
            self.assertFalse(AuditEvent.objects.filter(action='submission').exists())
            if existing:
                patient.refresh_from_db()
                self.assertEqual(patient.photo_bytes, 123)
            else:
                self.assertFalse(Patient.objects.filter(patient_id=case).exists())

    def test_retry_does_not_duplicate_visit_or_quota(self):
        data = submission()
        blobs = compress_photos([synthetic_photo()])
        first = save_submission(self.assistant, data, blobs)
        second = save_submission(self.assistant, data, blobs)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(Visit.objects.count(), 1)
        self.assertEqual(Patient.objects.get().photo_bytes, len(blobs[0]))

    def test_same_patient_links_multiple_visits(self):
        self.create_visit()
        self.create_visit()
        self.assertEqual(Patient.objects.count(), 1)
        self.assertEqual(Visit.objects.count(), 2)

    @override_settings(PATIENT_PHOTO_QUOTA_BYTES=1)
    def test_quota_failure_rolls_back_record(self):
        with self.assertRaises(ValidationError):
            self.create_visit()
        self.assertFalse(Patient.objects.exists())
        self.assertFalse(Visit.objects.exists())

    def test_failure_cleans_up_files_and_quota(self):
        with patch.object(Photo, 'save', side_effect=RuntimeError('Synthetic disk/database failure')):
            with self.assertRaises(RuntimeError):
                self.create_visit()
        self.assertFalse(Patient.objects.exists())
        self.assertFalse(Visit.objects.exists())
        self.assertFalse(any(p.is_file() for p in Path(self.media.name).rglob('*')))

    def test_resize_orientation_and_metadata_stripping(self):
        exif = Image.Exif()
        exif[274] = 6
        exif[315] = 'Synthetic metadata'
        data = compress_photos([synthetic_photo((3000, 1000), exif)])[0]
        with Image.open(BytesIO(data)) as result:
            self.assertEqual(result.height, 2048)
            self.assertLess(result.width, result.height)
            self.assertEqual(len(result.getexif()), 0)

    def test_corrupt_images_rejected(self):
        with self.assertRaises(ValidationError):
            compress_photos([SimpleUploadedFile('spoof.jpg', b'not an image', content_type='image/jpeg')])

    def test_missing_and_excessive_photos_rejected(self):
        for photos in ([], [synthetic_photo() for _ in range(11)]):
            with self.assertRaises(ValidationError):
                compress_photos(photos)

    @override_settings(MAX_IMAGE_BYTES=5)
    def test_image_size_enforced_during_multipart_parse(self):
        data = submission()
        data['patient_images'] = synthetic_photo()
        self.assertEqual(self.client.post(reverse('submit_patient_details'), data).status_code, 400)
        self.assertFalse(Visit.objects.exists())

    def test_animated_images_rejected(self):
        output = BytesIO()
        Image.new('RGB', (10, 10)).save(output, 'PNG', save_all=True,
            append_images=[Image.new('RGB', (10, 10), 'red')], duration=10)
        with self.assertRaises(ValidationError):
            compress_photos([SimpleUploadedFile('animated.png', output.getvalue())])

    def test_recent_visits_authorization_and_home_button(self):
        url = reverse('recent_visits')
        self.assertNotContains(self.client.get(reverse('index')), 'Recent visits')
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assistant.is_staff = True
        self.assistant.save()
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)
        self.client.force_login(self.doctor)
        self.assertContains(self.client.get(reverse('index')), 'Recent visits')
        response = self.client.get(url)
        self.assertContains(response, 'Back to home')
        self.assertContains(response, reverse('index'))
        self.assertContains(response, 'No visits were added')
        self.assertEqual(response['Cache-Control'], 'no-store, private')
        self.doctor.user_permissions.clear()
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_original_anand_capture_allows_any_active_doctor_at_foundation(self):
        from .case_numbers import ANAND
        from .models import HospitalEvent
        hospital = Hospital.objects.create(name='Synthetic Anand', legacy_capture_location=ANAND)
        other_hospital = Hospital.objects.create(name='Synthetic other')
        visiting = HospitalMembership.objects.create(hospital=hospital, user=self.doctor, google_subject='visit-doctor',
            role='owner', can_treat=True, clinical_name='Dr. Default')
        another_user = get_user_model().objects.create_user('other-clinician')
        another = HospitalMembership.objects.create(hospital=hospital, user=another_user,
            google_subject='another-doctor', role='doctor', can_treat=True, clinical_name='Dr. Other')
        foreign = HospitalMembership.objects.create(hospital=other_hospital, user=another_user,
            google_subject='another-doctor', role='doctor', can_treat=True, clinical_name='Dr. Outside')
        hospital.default_doctor = visiting
        hospital.legacy_tf_doctor = visiting
        hospital.save(update_fields=['default_doctor', 'legacy_tf_doctor'])
        site = HospitalEvent.objects.create(hospital=hospital, name='Tribhuvandas Foundation', kind='opd')
        url = reverse('submit_patient_details')
        page = self.client.get(url)
        self.assertEqual(page.context['form'].initial['treating_doctor'], visiting.pk)
        self.assertContains(page, 'Tribhuvandas Foundation')
        self.assertContains(page, 'Hospital (Central OPD)')
        self.assertContains(page, 'Dr. Other')
        self.assertNotContains(page, 'Dr. Outside')

        self.assertContains(self.client.post(url, submission(treating_doctor=foreign.pk, patient_images=synthetic_photo())),
                            'Select a valid choice')
        self.assertFalse(Visit.objects.exists())
        self.assertEqual(self.client.post(url, submission(treating_doctor=another.pk, treatment_site=site.pk,
                                         patient_images=synthetic_photo()), HTTP_ACCEPT='application/json').status_code, 201)
        self.assertEqual(self.client.post(url, submission(treating_doctor=visiting.pk, treatment_site=site.pk,
                                         patient_images=synthetic_photo()), HTTP_ACCEPT='application/json').status_code, 201)
        self.assertEqual(Visit.objects.filter(patient__location=ANAND, event=site).count(), 2)
        self.assertEqual(Patient.objects.count(), 1)
        self.client.force_login(self.doctor)
        self.assertContains(self.client.get(url), 'Tribhuvandas Foundation')

    def test_recent_visits_today_uses_india_midnight_and_latest_first(self):
        from .case_numbers import TF
        first = self.create_visit()
        second = self.create_visit(tf_shift=True)
        before = self.create_visit()
        after = self.create_visit()
        # India 20 October starts at 18:30 UTC on 19 October.
        lower = datetime(2026, 10, 19, 18, 30, tzinfo=datetime_timezone.utc)
        Visit.objects.filter(pk=first.pk).update(created_at=lower)
        Visit.objects.filter(pk=second.pk).update(created_at=lower + timedelta(hours=23, minutes=59))
        Visit.objects.filter(pk=before.pk).update(created_at=lower - timedelta(microseconds=1))
        Visit.objects.filter(pk=after.pk).update(created_at=lower + timedelta(days=1))
        self.client.force_login(self.doctor)
        with patch('users.views.timezone.localdate', return_value=date(2026, 10, 20)) as today:
            response = self.client.get(reverse('recent_visits'))
        self.assertEqual(str(today.call_args.kwargs['timezone']), 'Asia/Kolkata')
        self.assertEqual([v.pk for v in response.context['page']], [second.pk, first.pk])
        self.assertEqual(second.patient.location, TF)
        self.assertContains(response, '2 visits')
        self.assertContains(response, '20 Oct 2026, 00:00')
        self.assertNotContains(response, '<img src="/photos/')
        audit = AuditEvent.objects.filter(action='recent_visits').get()
        self.assertEqual(audit.details, {})

    def test_organization_records_group_and_filter_by_treating_doctor(self):
        hospital = Hospital.objects.create(name='Synthetic Organization')
        doctors = [
            HospitalMembership.objects.create(hospital=hospital, user=user, role='doctor', can_treat=True,
                clinical_name=label, google_subject=label)
            for user, label in (
                (self.doctor, 'Synthetic Doctor One'),
                (get_user_model().objects.create_user('other-doctor'), 'Synthetic Doctor Two'),
            )
        ]
        first, second, unassigned = [self.create_visit() for _ in range(3)]
        for visit, doctor in zip((first, second), doctors):
            visit.treating_doctor = doctor
            visit.save(update_fields=['treating_doctor'])
        self.client.force_login(self.doctor)
        recent = reverse('recent_visits')
        search = reverse('doctor_search')
        page = self.client.get(recent)
        self.assertEqual(set(page.context['doctor_sections']), {*doctors, None})
        for label in ('Synthetic Doctor One', 'Synthetic Doctor Two', 'No treating doctor recorded'):
            self.assertContains(page, label)
        filtered = self.client.get(recent, {'doctor': doctors[0].pk})
        self.assertEqual(list(filtered.context['page']), [first])
        self.assertEqual(list(self.client.get(recent, {'doctor': 'unassigned'}).context['page']), [unassigned])
        detail_url = reverse('visit_detail', args=[first.pk])
        detail = self.client.get(f'{detail_url}?recent=1&{filtered.context["date_query"]}&page=1')
        self.assertEqual(detail.context['recent_return_fields']['recent_doctor'], str(doctors[0].pk))
        self.assertEqual(detail.context['submissions'], [first])
        results = self.client.post(search, {'patient_id': '1'})
        self.assertEqual(len(results.context['patient_groups']), 3)
        self.assertContains(results, f'name="doctor" value="{doctors[0].pk}"')
        filtered_search = self.client.post(search, {'doctor': doctors[1].pk})
        self.assertEqual(filtered_search.context['visits'], [second])
        compare = self.client.post(reverse('comparison'), {
            'patient_id': '1', 'doctor': doctors[0].pk, 'search-doctor': doctors[0].pk, 'return_visit': first.pk,
            **detail.context['recent_return_fields'],
        })
        self.assertEqual(list(compare.context['photos']), [first.photos.get()])
        self.assertEqual(compare.context['return_search_form']['doctor'].value(), str(doctors[0].pk))
        self.assertIn(f'doctor={doctors[0].pk}', compare.context['return_recent_url'])
        self.assertIn(f'doctor={doctors[0].pk}', compare.context['return_visit_url'])

    def test_recent_visits_inclusive_range_pagination_and_return_link(self):
        first = self.create_visit()
        stamp = datetime(2026, 10, 20, 12, tzinfo=datetime_timezone.utc)
        Visit.objects.filter(pk=first.pk).update(created_at=stamp)
        Visit.objects.bulk_create([Visit(patient=first.patient, submitted_by=self.assistant,
            consent_confirmed=True, details=first.details, created_at=stamp, case_year='2026') for _ in range(26)])
        self.client.force_login(self.doctor)
        params = {'start_date': '2026-10-20', 'end_date': '2026-10-21'}
        response = self.client.get(reverse('recent_visits'), params)
        self.assertEqual(response.context['page'].paginator.count, 27)
        self.assertEqual(len(response.context['page']), 25)
        expected = list(Visit.objects.order_by('-created_at', '-pk').values_list('pk', flat=True))
        self.assertEqual([v.pk for v in response.context['page']], expected[:25])
        response = self.client.get(reverse('recent_visits'), {**params, 'page': '2'})
        self.assertEqual([v.pk for v in response.context['page']], expected[25:])
        self.assertContains(response, 'Newer visits')
        visit_url = reverse('visit_detail', args=[first.pk])
        detail = self.client.get(visit_url, {**params, 'recent': '1', 'page': '2'})
        self.assertContains(detail, 'Back to recent visits')
        self.assertEqual(detail.context['recent_url'], reverse('recent_visits') + '?start_date=2026-10-20&end_date=2026-10-21&page=2')
        carried = detail.context['recent_return_fields']
        self.assertContains(detail, f'name="return_visit" value="{first.pk}"')
        self.assertContains(detail, 'name="page" value="2"')
        compare_url = reverse('comparison')
        comparison_data = {'patient_id': first.patient.patient_id, 'location': first.patient.location,
                           'return_visit': first.pk, **carried}
        comparison = self.client.post(compare_url, comparison_data)
        self.assertContains(comparison, 'Back to recent visits')
        self.assertContains(comparison, 'Back to single visit')
        self.assertContains(comparison, 'name="page" value="2"', count=2)
        self.assertContains(comparison, f'name="return_visit" value="{first.pk}"', count=2)
        previous = self.create_visit()
        Visit.objects.filter(pk=previous.pk).update(created_at=stamp - timedelta(days=1))
        comparison = self.client.post(compare_url, {
            **comparison_data, 'photos': [first.photos.get().pk, previous.photos.get().pk]})
        self.assertEqual(len(comparison.context['selected']), 2)
        back_to_recent = comparison.context['return_recent_url']
        self.assertEqual(back_to_recent, detail.context['recent_url'])
        back_to_visit = comparison.context['return_visit_url']
        self.assertEqual(back_to_visit, visit_url + '?recent=1&start_date=2026-10-20&end_date=2026-10-21&page=2')
        self.assertEqual(self.client.get(back_to_visit).context['opened_visit'].pk, first.pk)
        self.assertEqual(self.client.get(back_to_recent).context['page'].number, 2)
        # Both endpoints are inclusive; the following day's midnight is excluded.
        Visit.objects.filter(pk=first.pk).update(created_at=datetime(2026, 10, 21, 18, 29, tzinfo=datetime_timezone.utc))
        response = self.client.get(reverse('recent_visits'), params)
        self.assertEqual(response.context['page'].paginator.count, 27)
        Visit.objects.filter(pk=first.pk).update(created_at=datetime(2026, 10, 21, 18, 30, tzinfo=datetime_timezone.utc))
        response = self.client.get(reverse('recent_visits'), params)
        self.assertEqual(response.context['page'].paginator.count, 26)

    def test_recent_visits_invalid_dates_do_not_query_records(self):
        self.create_visit()
        self.client.force_login(self.doctor)
        for params in [
            {'start_date': '2026-10-22', 'end_date': '2026-10-20'},
            {'start_date': 'invalid', 'end_date': '2026-10-20'},
            {'start_date': '2026-10-20'},
            {'start_date': '2026-10-20', 'end_date': '9999-12-31'},
        ]:
            response = self.client.get(reverse('recent_visits'), params)
            self.assertTrue(response.context['form'].errors)
            self.assertIsNone(response.context['page'])
            self.assertNotContains(response, 'Synthetic patient')
        self.assertFalse(AuditEvent.objects.filter(action='recent_visits').exists())

    def test_doctor_search_and_comparison(self):
        first = self.create_visit()
        second = self.create_visit()
        Visit.objects.filter(pk=first.pk).update(created_at=second.created_at - timedelta(days=1))
        other = self.create_visit(patient_id='000002')
        self.client.force_login(self.doctor)
        response = self.client.post(reverse('doctor_search'), {'opd_number': 'OPD-1', 'diagnosis': 'injury'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['visits']), 3)
        self.assertEqual(len(response.context['patient_groups']), 2)
        self.assertContains(response, 'View this visit', count=3)
        assistant_label = f"Assistant: {first.details['name_of_assistant']}"
        self.assertContains(response, assistant_label)
        self.assertContains(self.client.get(reverse('visit_detail', args=[first.pk])), assistant_label)
        self.assertContains(response, 'Compare across visits', count=2)
        self.assertContains(response, 'data-photo-viewer', count=3)
        self.assertNotContains(response, 'Expand photo')
        self.assertContains(response, 'users/photo_viewer.js')
        self.assertEqual(response['Cache-Control'], 'no-store, private')
        response = self.client.post(reverse('comparison'), {'patient_id': '000001',
            'photos': [str(first.photos.get().pk), str(second.photos.get().pk)]})
        self.assertEqual(len(response.context['selected']), 2)
        self.assertContains(response, 'class="comparison-visit"', count=2)
        self.assertContains(response, 'Rotate left', count=2)
        self.assertContains(response, 'Rotate right', count=2)
        self.assertContains(response, 'Zoom in', count=2)
        self.assertContains(response, 'Zoom out', count=2)
        self.assertNotContains(response, 'users/photo_viewer.js')
        self.assertNotContains(response, 'data-photo-viewer')
        self.assertEqual(response['Cache-Control'], 'no-store, private')
        response = self.client.post(reverse('comparison'), {'patient_id': '000001', 'photos': [str(other.photos.get().pk)]})
        self.assertEqual(response.context['selected'], [])
        response = self.client.post(reverse('comparison'), {'patient_id': '000001', 'photos': ['x' * 36]})
        self.assertEqual(response.status_code, 200)

    def test_comparison_can_restore_the_original_search_after_selecting_photos(self):
        first, second = self.create_visit(), self.create_visit()
        Visit.objects.filter(pk=first.pk).update(created_at=second.created_at - timedelta(days=1))
        self.client.force_login(self.doctor)
        filters = {'patient_id': '1', 'location': '', 'name_of_patient': 'Synthetic',
                   'opd_number': 'OPD-1', 'case_year': '2026', 'diagnosis': 'injury', 'doctor': '', 'treatment_site': 'central'}
        search_url = reverse('doctor_search')
        compare_url = reverse('comparison')
        search = self.client.post(search_url, filters)
        carried = {field.html_name: field.value() for field in search.context['comparison_search_form']}
        self.assertEqual(carried, {f'search-{key}': value for key, value in filters.items()})
        self.assertContains(search, 'name="search-patient_id" value="1"')

        compare_data = {'patient_id': first.patient.patient_id, 'location': first.patient.location, **carried}
        comparison = self.client.post(compare_url, compare_data)
        self.assertContains(comparison, 'Back to search results')
        self.assertContains(comparison, 'name="search-patient_id" value="1"', count=2)
        comparison = self.client.post(compare_url, {
            **compare_data, 'photos': [first.photos.get().pk, second.photos.get().pk]})
        self.assertEqual(len(comparison.context['selected']), 2)
        restored = {field.html_name: field.value() for field in comparison.context['return_search_form']}
        self.assertContains(comparison, f'action="{search_url}"')
        self.assertContains(comparison, 'name="patient_id" value="1"')
        self.assertEqual(restored, filters)
        resumed = self.client.post(search_url, restored)
        self.assertEqual({field.name: field.value() for field in resumed.context['form']}, filters)
        self.assertCountEqual(resumed.context['visits'], [first, second])
        self.assertNotContains(self.client.get(compare_url), 'Back to search results')

    def test_visit_detail_restores_search_and_carries_filters_to_comparison(self):
        visit = self.create_visit()
        self.create_visit(patient_id='000002')
        search_url = reverse('doctor_search')
        visit_url = reverse('visit_detail', args=[visit.pk])
        self.client.force_login(self.doctor)
        filters = {'patient_id': '1', 'name_of_patient': 'Synthetic', 'diagnosis': 'injury',
                   'location': '', 'opd_number': '', 'case_year': '', 'doctor': ''}
        search = self.client.post(search_url, filters)
        self.assertContains(search, f'<form method="post" action="{visit_url}">')
        carried = {field.html_name: field.value() for field in search.context['comparison_search_form']}
        details = self.client.post(visit_url, carried)
        self.assertContains(details, 'Back to search results')
        self.assertContains(details, 'name="patient_id" value="1"')
        restored = {field.html_name: field.value() for field in details.context['return_search_form']}
        self.assertEqual(restored, {**filters, 'treatment_site': ''})
        self.assertEqual(list(self.client.post(search_url, restored).context['visits']), [visit])

        carried = {field.html_name: field.value() for field in details.context['comparison_search_form']}
        comparison = self.client.post(reverse('comparison'), {
            **carried, 'patient_id': visit.patient.patient_id, 'location': visit.patient.location, 'return_visit': visit.pk})
        self.assertContains(comparison, 'Back to search results')
        self.assertContains(comparison, 'Back to single visit')
        self.assertNotContains(comparison, 'Back to recent visits')
        self.assertContains(comparison, f'<form method="post" action="{visit_url}">')
        self.assertEqual({field.html_name: field.value() for field in comparison.context['return_search_form']}, restored)
        self.assertNotContains(self.client.get(visit_url), 'Back to search results')

    def test_single_visit_view_is_private_and_does_not_include_other_visit_photos(self):
        first = self.create_visit(age=24)
        second = self.create_visit(age=25)
        Visit.objects.filter(pk=second.pk).update(created_at=first.created_at + timedelta(days=1))
        url = reverse('visit_detail', args=[first.pk])
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {'search-patient_id': '1'}).status_code, 403)
        self.client.force_login(self.doctor)
        response = self.client.get(url)
        self.assertContains(response, 'Age at visit: 24')
        self.assertContains(response, 'data-photo-viewer', count=1)
        self.assertContains(response, 'users/photo_viewer.js')
        self.assertContains(response, reverse('private_photo', args=[first.photos.get().pk]))
        self.assertNotContains(response, reverse('private_photo', args=[second.photos.get().pk]))
        self.assertEqual(response.headers['Cache-Control'], 'no-store, private')
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_visit_details_and_comparison_group_same_india_day_without_renumbering(self):
        first = self.create_visit(name_of_assistant='First Synthetic Assistant')
        retake = self.create_visit(name_of_assistant='Second Synthetic Assistant')
        historical = self.create_visit()
        followup = self.create_visit()
        other_hospital = self.create_visit(tf_shift=True)
        # The first two timestamps straddle midnight in Los Angeles in January.
        for visit, number, hour, minute in (
            (first, 1, 7, 50), (retake, 1, 8, 10), (historical, 2, 8, 20),
            (followup, 1, 18, 30), (other_hospital, 1, 8, 10),
        ):
            Visit.objects.filter(pk=visit.pk).update(visit_number=number,
                created_at=datetime(2026, 1, 10, hour, minute, tzinfo=datetime_timezone.utc))

        self.client.force_login(self.doctor)
        for visit in (first, retake, historical):
            response = self.client.get(reverse('visit_detail', args=[visit.pk]))
            self.assertContains(response, 'Visit 1')
            self.assertContains(response, 'First Synthetic Assistant')
            self.assertContains(response, 'Second Synthetic Assistant')
            self.assertContains(response, 'data-photo-viewer', count=3)
            for included in (first, retake, historical):
                self.assertContains(response, reverse('private_photo', args=[included.photos.get().pk]))
            for excluded in (followup, other_hospital):
                self.assertNotContains(response, reverse('private_photo', args=[excluded.photos.get().pk]))
        historical.refresh_from_db()
        self.assertEqual(historical.visit_number, 2)
        response = self.client.post(reverse('comparison'), {'patient_id': first.patient.patient_id})
        self.assertContains(response, 'class="comparison-visit"', count=2)
        for other in (retake, historical):
            response = self.client.post(reverse('comparison'), {
                'patient_id': first.patient.patient_id, 'photos': [first.photos.get().pk, other.photos.get().pk]})
            self.assertEqual(response.context['selected'], [])
            self.assertContains(response, 'role="alert"')

    def test_comparison_defers_older_thumbnails_but_can_select_them(self):
        visits = [self.create_visit() for _ in range(3)]
        for index, visit in enumerate(visits, start=1):
            Visit.objects.filter(pk=visit.pk).update(visit_number=index,
                created_at=datetime(2026, 1, index, tzinfo=datetime_timezone.utc))
        photos = [visit.photos.get() for visit in visits]
        self.client.force_login(self.doctor)
        url = reverse('comparison')
        data = {'patient_id': '000001'}
        response = self.client.post(url, data)
        self.assertEqual(list(response.context['photos']), list(reversed(photos)))
        self.assertContains(response, '<details class="comparison-history">')
        self.assertNotContains(response, 'Case year:')
        self.assertNotContains(response, 'Synthetic injury')
        oldest_thumbnail = reverse('private_thumbnail', args=[photos[0].pk])
        self.assertContains(response, f'data-thumbnail="{oldest_thumbnail}"')
        for photo in photos:
            self.assertNotContains(response, reverse('private_photo', args=[photo.pk]) + '"')
        for pair in ([photos[0].pk, photos[2].pk], [photos[2].pk, photos[0].pk]):
            response = self.client.post(url, {**data, 'photos': pair})
            self.assertEqual(response.context['selected'], [photos[0], photos[2]])
            self.assertContains(response, 'name="photos"', count=3)
            self.assertNotContains(response, ' checked')
            self.assertContains(response, '<strong>Before</strong>')
            self.assertContains(response, '<strong>After</strong>')

    def test_fetch_success_message_survives_navigation_and_failures_preserve_form_errors(self):
        data = submission()
        data['patient_images'] = synthetic_photo()
        response = self.client.post(reverse('submit_patient_details'), data, HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 201)
        destination = reverse('submission_success', args=[Visit.objects.get().submission_id])
        self.assertEqual(response.json(), {'redirect_url': destination})
        self.assertNotIn('messages', response.cookies)
        for _ in range(2):
            confirmation = self.client.get(destination)
            self.assertContains(confirmation, 'Visit added for Synthetic patient')
            self.assertContains(confirmation, '1 image uploaded successfully.')
            self.assertEqual(confirmation['Cache-Control'], 'no-store, private')
        invalid = submission(patient_id='')
        invalid['patient_images'] = synthetic_photo()
        response = self.client.post(reverse('submit_patient_details'), invalid, HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context['form'].errors)


    def test_confirmation_reports_actual_count_for_doctor_and_retries(self):
        self.client.force_login(self.doctor)
        data = submission(name_of_patient='<script>synthetic</script>')
        data['patient_images'] = [synthetic_photo() for _ in range(10)]
        saved = self.client.post(reverse('submit_patient_details'), data, HTTP_ACCEPT='application/json')
        self.assertEqual(saved.status_code, 201)
        confirmation = self.client.get(saved.json()['redirect_url'])
        self.assertContains(confirmation, '10 images uploaded successfully.')
        self.assertNotContains(confirmation, '<script>synthetic</script>')
        self.assertContains(confirmation, '&lt;script&gt;synthetic&lt;/script&gt;')
        data['patient_images'] = synthetic_photo()
        retried = self.client.post(reverse('submit_patient_details'), data)
        self.assertRedirects(retried, saved.json()['redirect_url'])
        self.assertContains(self.client.get(retried.url), '10 images uploaded successfully.')
        self.assertEqual(Visit.objects.count(), 1)
        self.client.force_login(self.assistant)
        self.assertEqual(self.client.get(retried.url).status_code, 404)

    def test_confirmation_requires_current_access_and_original_uploader(self):
        visit = self.create_visit()
        url = reverse('submission_success', args=[visit.submission_id])
        self.assertEqual(self.client.get(url).status_code, 200)
        self.client.force_login(self.doctor)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.client.force_login(self.assistant)
        self.grant.revoked = True
        self.grant.save()
        self.assertEqual(self.client.get(url).status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(url).status_code, 302)

    def test_save_failure_returns_plain_retry_message_without_exception_details(self):
        from django.db import OperationalError
        from .drive_storage import DriveStorageError
        for error in (DriveStorageError('technical storage detail'), OperationalError('technical database detail'), OSError('technical disk detail')):
            data = submission()
            data['patient_images'] = synthetic_photo()
            with patch('users.views.save_submission', side_effect=error):
                response = self.client.post(reverse('submit_patient_details'), data, HTTP_ACCEPT='application/json')
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'Please try again.')
            self.assertNotContains(response, 'technical')
            self.assertFalse(Visit.objects.exists())


    def test_save_failure_diagnostics_exclude_clinical_data_and_raw_exception(self):
        from .drive_storage import DriveStorageError
        error = DriveStorageError('PRIVATE provider body with patient name and credential',
            diagnostic_code='rateLimitExceeded', http_status=403, operation='photo_upload')
        data = submission(name_of_patient='PRIVATE Patient Canary')
        data['patient_images'] = synthetic_photo()
        with patch('users.views.save_submission', side_effect=error), self.assertLogs('users.views', level='WARNING') as captured:
            response = self.client.post(reverse('submit_patient_details'), data, HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 200)
        output = ' '.join(captured.output)
        self.assertIn('code=rateLimitExceeded', output)
        self.assertIn('operation=photo_upload', output)
        self.assertIn('http_status=403', output)
        self.assertNotIn('PRIVATE', output)
        self.assertNotIn('credential', output)
        self.assertFalse(Visit.objects.exists())

    def test_drive_http_diagnostics_are_allowlisted_and_survive_write_cleanup(self):
        from unittest.mock import Mock, MagicMock
        from .drive_storage import PrivateDriveStorage, DriveStorageError, API
        storage = PrivateDriveStorage('synthetic.json', 'synthetic_root')
        session = Mock()
        response = Mock(ok=False, status_code=403)
        response.json.return_value = {'error': {'message': 'PRIVATE provider message',
            'errors': [{'reason': 'storageQuotaExceeded'}]}}
        session.request.return_value = response
        with self.assertRaises(DriveStorageError) as captured:
            storage._request(session, 'POST', 'https://www.googleapis.com/upload/drive/v3/files')
        self.assertEqual(captured.exception.diagnostic_code, 'storageQuotaExceeded')
        self.assertEqual(captured.exception.http_status, 403)
        self.assertEqual(captured.exception.operation, 'photo_upload')
        response.json.return_value = {'error': {'errors': [{'reason': 'PRIVATE Patient Canary'}]}}
        with self.assertRaises(DriveStorageError) as captured:
            storage._request(session, 'GET', API)
        self.assertEqual(captured.exception.diagnostic_code, 'http_error')
        generated = MagicMock()
        generated.__enter__.return_value.json.return_value = {'ids': ['synthetic_file']}
        upstream = DriveStorageError('PRIVATE upload body', diagnostic_code='backendError', http_status=503, operation='photo_upload')
        cleanup = MagicMock()
        cleanup.__enter__.return_value.status_code = 204
        session.delete.return_value = cleanup
        with patch.object(storage, '_request', side_effect=[generated, upstream]):
            with self.assertRaises(DriveStorageError) as captured:
                storage._create(session, {'name': 'synthetic.jpg'}, b'synthetic')
        self.assertEqual(captured.exception.diagnostics, upstream.diagnostics)

    def test_google_invitation_requires_verified_email(self):
        login = SocialLogin(user=get_user_model()(username='new'),
            account=SocialAccount(provider='google', uid='synthetic'),
            email_addresses=[EmailAddress(email=self.assistant.email, verified=False)])
        adapter = InvitedSocialAdapter()
        self.assertFalse(adapter.allowed(login))
        login.email_addresses[0].verified = True
        self.assertTrue(adapter.allowed(login))
        self.grant.revoked = True
        self.grant.save()
        self.assertFalse(adapter.allowed(login))
        self.assertFalse(ClosedAccountAdapter().is_open_for_signup(None))

    def test_rejected_google_account_has_clean_retry_route_without_creating_user(self):
        from allauth.core.exceptions import ImmediateHttpResponse
        login = SocialLogin(user=get_user_model()(username='not-invited'),
            account=SocialAccount(provider='google', uid='not-invited'),
            email_addresses=[EmailAddress(email='not-invited@example.test', verified=True)])
        before = get_user_model().objects.count()
        with self.assertRaises(ImmediateHttpResponse) as rejected:
            InvitedSocialAdapter().pre_social_login(None, login)
        self.assertEqual(rejected.exception.response.url, reverse('access_denied'))
        self.client.logout()
        response = self.client.get(reverse('access_denied'))
        self.assertContains(response, 'Try another Google account', status_code=403)
        self.assertContains(response, 'csrfmiddlewaretoken', status_code=403)
        self.assertContains(response, reverse('google_login'), status_code=403)
        self.assertIn('no-store', response.headers['Cache-Control'])
        self.assertEqual(get_user_model().objects.count(), before)
        self.assertEqual(self.client.get(reverse('submit_patient_details')).status_code, 302)
        response = self.client.post(reverse('google_login'))
        self.assertEqual(response.status_code, 302)
        from urllib.parse import urlsplit, parse_qs
        self.assertEqual(parse_qs(urlsplit(response.url).query)['prompt'], ['select_account'])

    def test_preprovisioned_doctor_requires_verified_matching_google_identity(self):
        self.doctor.email = 'synthetic.doctor@gmail.com'
        self.doctor.save()
        login = SocialLogin(user=get_user_model()(username='new'),
            account=SocialAccount(provider='google', uid='synthetic-bootstrap'),
            email_addresses=[EmailAddress(email=self.doctor.email, verified=True)])
        login.lookup()
        self.assertTrue(login.is_existing)
        self.assertEqual(login.user.pk, self.doctor.pk)
        self.assertTrue(InvitedSocialAdapter().allowed(login))

    def test_workspace_doctor_bootstrap_requires_hosted_domain_and_verified_email(self):
        self.doctor.email = 'doctor@clinic.example.test'
        self.doctor.save()
        login = SocialLogin(user=get_user_model()(username='new-workspace'),
            account=SocialAccount(provider='google', uid='synthetic-workspace',
                extra_data={'hd': 'clinic.example.test'}),
            email_addresses=[EmailAddress(email=self.doctor.email, verified=True)])
        adapter = InvitedSocialAdapter()
        self.assertTrue(adapter.can_authenticate_by_email(login, self.doctor.email))
        login.lookup()
        self.assertEqual(login.user.pk, self.doctor.pk)
        adapter.pre_social_login(None, login)
        self.assertTrue(EmailAddress.objects.filter(user=self.doctor, verified=True).exists())
        login.account.extra_data = {}
        self.assertFalse(adapter.can_authenticate_by_email(login, self.doctor.email))
        login.account.extra_data = {'hd': 'clinic.example.test'}
        login.email_addresses[0].verified = False
        self.assertFalse(adapter.can_authenticate_by_email(login, self.doctor.email))

    def test_precreated_assistant_retains_google_verification_for_protected_requests(self):
        user = get_user_model().objects.create_user('precreated', email='precreated@gmail.com')
        grant = AssistantAccess.objects.create(email=user.email, reason='Synthetic preauthorization')
        login = SocialLogin(user=get_user_model()(username='new'),
            account=SocialAccount(provider='google', uid='precreated-google',
                extra_data={'given_name': 'Synthetic', 'family_name': 'Assistant'}),
            email_addresses=[EmailAddress(email=user.email, verified=True)])
        login.lookup()
        self.assertEqual(login.user.pk, user.pk)
        self.assertFalse(can_submit(user))
        InvitedSocialAdapter().pre_social_login(None, login)
        user.refresh_from_db()
        self.assertEqual(user.get_full_name(), 'Synthetic Assistant')
        self.assertTrue(EmailAddress.objects.filter(user=user, email=user.email, verified=True).exists())
        self.assertTrue(can_submit(user))
        self.client.force_login(user)
        home = self.client.get(reverse('index'))
        self.assertContains(home, 'Synthetic Assistant')
        self.assertContains(home, '<span class="role-badge">Assistant</span>')
        from django.template.loader import render_to_string
        notification = render_to_string('account/messages/logged_in.txt', {'user': user})
        self.assertIn('Synthetic Assistant (Assistant)', notification)
        self.assertNotIn(user.username, notification)
        self.assertContains(self.client.get(reverse('submit_patient_details')), '<span class="role-badge">Assistant</span>')
        self.assertEqual(self.client.get(reverse('doctor_search')).status_code, 403)
        grant.revoked = True
        grant.save()
        self.assertEqual(self.client.get(reverse('submit_patient_details')).status_code, 403)

    def test_unverified_google_login_cannot_create_local_verified_email(self):
        user = get_user_model().objects.create_user('unverified-bootstrap', email='unverified@gmail.com')
        AssistantAccess.objects.create(email=user.email, reason='Synthetic preauthorization')
        login = SocialLogin(user=user, account=SocialAccount(provider='google', uid='unverified-google'),
            email_addresses=[EmailAddress(email=user.email, verified=False)])
        from allauth.core.exceptions import ImmediateHttpResponse
        with self.assertRaises(ImmediateHttpResponse):
            InvitedSocialAdapter().pre_social_login(None, login)
        self.assertFalse(EmailAddress.objects.filter(user=user, verified=True).exists())

    def test_google_verification_does_not_reassign_another_accounts_email(self):
        user = get_user_model().objects.create_user('conflicting-bootstrap', email='conflict@gmail.com')
        AssistantAccess.objects.create(email=user.email, reason='Synthetic preauthorization')
        EmailAddress.objects.create(user=self.assistant, email=user.email, verified=True)
        login = SocialLogin(user=user, account=SocialAccount(provider='google', uid='conflict-google'),
            email_addresses=[EmailAddress(email=user.email, verified=True)])
        from allauth.core.exceptions import ImmediateHttpResponse
        with self.assertRaises(ImmediateHttpResponse):
            InvitedSocialAdapter().pre_social_login(None, login)
        self.assertFalse(EmailAddress.objects.filter(user=user, verified=True).exists())

    def test_operator_provisioning_separates_doctor_and_assistant_without_verifying_email(self):
        output = StringIO()
        call_command('configure_local_access', doctor_email='bootstrap.doctor@gmail.com',
            assistant_email='bootstrap.assistant@gmail.com', stdout=output)
        doctor = get_user_model().objects.get(email='bootstrap.doctor@gmail.com')
        assistant = get_user_model().objects.get(email='bootstrap.assistant@gmail.com')
        self.assertTrue(doctor.is_staff)
        self.assertTrue(doctor.has_perm('users.compare_patients'))
        self.assertTrue(doctor.has_perm('users.change_assistantaccess'))
        self.assertFalse(assistant.is_staff)
        self.assertFalse(assistant.has_perm('users.compare_patients'))
        self.assertFalse(assistant.has_usable_password())
        self.assertTrue(AssistantAccess.objects.filter(email=assistant.email, revoked=False).exists())
        self.assertFalse(EmailAddress.objects.filter(user__in=[doctor, assistant], verified=True).exists())

    def test_email_bootstrap_rejects_unverified_unlisted_ambiguous_and_other_providers(self):
        self.assistant.email = 'synthetic.assistant@gmail.com'
        self.assistant.is_staff = True
        self.assistant.save()
        login = SocialLogin(user=get_user_model()(username='new'),
            account=SocialAccount(provider='google', uid='synthetic-bootstrap'),
            email_addresses=[EmailAddress(email=self.assistant.email, verified=True)])
        adapter = InvitedSocialAdapter()
        self.assertFalse(adapter.can_authenticate_by_email(login, self.assistant.email))
        self.grant.email = self.assistant.email
        self.grant.save()
        self.assertTrue(adapter.can_authenticate_by_email(login, self.assistant.email))
        login.email_addresses[0].verified = False
        self.assertFalse(adapter.can_authenticate_by_email(login, self.assistant.email))
        login.email_addresses[0].verified = True
        login.account.provider = 'untrusted'
        self.assertFalse(adapter.can_authenticate_by_email(login, self.assistant.email))
        login.account.provider = 'google'
        get_user_model().objects.create_user('duplicate', email=self.assistant.email)
        self.assertFalse(adapter.can_authenticate_by_email(login, self.assistant.email))

    def test_admin_requires_reason_and_calendar_year_default(self):
        form = AccessForm(data={'email': 'new@example.test', 'starts_at': timezone.now(),
            'expires_at': one_year_from_now(), 'reason': '   '})
        self.assertFalse(form.is_valid())
        self.assertIn('reason', form.errors)
        with patch('users.models.timezone.now', return_value=timezone.datetime(2024, 2, 29, tzinfo=timezone.get_current_timezone())):
            self.assertEqual(one_year_from_now().day, 28)
            self.assertEqual(one_year_from_now().year, 2025)

    def test_entry_page_and_camera_form_render(self):
        self.assertContains(self.client.get(reverse('index')), 'New patient visit')
        self.client.logout()
        self.assertContains(self.client.get(reverse('index')), 'Sign in with Google')
        self.client.force_login(self.assistant)
        response = self.client.get(reverse('submit_patient_details'))
        self.assertContains(response, 'camera.js')
        self.assertContains(response, 'id="camera-dialog"')
        self.assertContains(response, 'id="confirm-photos"')
        self.assertContains(response, 'id="camera-torch"')
        self.assertContains(response, 'id="camera-zoom-in"')
        self.assertContains(response, 'id="camera-flip"')
        self.assertContains(response, 'id="camera-photo-flash"')
        self.assertContains(response, 'id="camera-android-light-help"')
        self.assertNotContains(response, 'id="camera-switch-rear"')
        self.assertNotContains(response, 'type="file"')
        self.assertContains(response, 'name="submission_id"')

    def test_semester_invites_require_permission_and_preserve_existing_grants(self):
        url = reverse('admin:users_assistantaccess_invite')
        self.assistant.is_staff = True
        self.assistant.save()
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assistant.user_permissions.add(Permission.objects.get(codename='add_assistantaccess'))
        original_expiry = self.grant.expires_at
        response = self.client.post(url, {'emails': 'ASSISTANT@example.test\nnew@example.test\nNEW@example.test',
            'reason': 'Synthetic semester roster', 'batch': '2026-2027'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(AssistantAccess.objects.count(), 2)
        self.grant.refresh_from_db()
        self.assertEqual(self.grant.expires_at, original_expiry)
        self.assertEqual(AuditEvent.objects.filter(action='access_change').count(), 1)
        response = self.client.post(url, {'emails': 'invalid address', 'reason': 'Synthetic semester'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(AssistantAccess.objects.count(), 2)

    def test_roster_paste_formats_and_invalid_lines(self):
        from .admin import SemesterInviteForm
        for text in ('FIRST@example.test\r\nSECOND@example.test',
                     'FIRST@example.test\tSECOND@example.test',
                     'FIRST@example.test; SECOND@example.test, first@example.test'):
            form = SemesterInviteForm({'emails': text, 'reason': 'Synthetic roster', 'batch': '2026-2027'})
            self.assertTrue(form.is_valid(), form.errors)
            self.assertEqual(form.cleaned_data['emails'], ['first@example.test', 'second@example.test'])
        self.assistant.is_staff = True
        self.assistant.save()
        self.assistant.user_permissions.add(Permission.objects.get(codename='add_assistantaccess'))
        response = self.client.post(reverse('admin:users_assistantaccess_invite'), {
            'emails': 'Email heading\r\nvalid@example.test\r\nbroken-address', 'reason': 'Synthetic roster'})
        self.assertContains(response, 'Check line(s) 1, 3:')
        self.assertContains(response, 'No invitations have been added.')
        self.assertFalse(AssistantAccess.objects.filter(email='valid@example.test').exists())


    def access_admin_client(self, delete=True):
        from django.test import Client
        self.doctor.is_staff = True
        self.doctor.save()
        codes = ['view_assistantaccess', 'change_assistantaccess', 'add_assistantaccess']
        if delete:
            codes.append('delete_assistantaccess')
        self.doctor.user_permissions.add(*Permission.objects.filter(codename__in=codes))
        client = Client()
        client.force_login(self.doctor)
        return client

    def test_batch_invitation_preserves_existing_batch_and_all_access_settings(self):
        from .admin import SemesterInviteForm
        self.grant.batch = '2025-2026'
        self.grant.revoked = True
        self.grant.save()
        before = (self.grant.starts_at, self.grant.expires_at, self.grant.reason)
        admin = self.access_admin_client()
        response = admin.post(reverse('admin:users_assistantaccess_invite'), {
            'batch': '2027-2028', 'emails': self.grant.email + '\nnewbatch@example.test', 'reason': 'Synthetic new cohort'})
        self.assertEqual(response.status_code, 302)
        self.grant.refresh_from_db()
        self.assertEqual((self.grant.starts_at, self.grant.expires_at, self.grant.reason), before)
        self.assertTrue(self.grant.revoked)
        self.assertEqual(self.grant.batch, '2025-2026')
        self.assertEqual(AssistantAccess.objects.get(email='newbatch@example.test').batch, '2027-2028')
        for invalid in ['2026-2028', '2026/2027', 'bad', '']:
            form = SemesterInviteForm({'batch': invalid, 'emails': 'valid@example.test', 'reason': 'Synthetic'})
            self.assertFalse(form.is_valid())
            self.assertIn('batch', form.errors)

    def test_bulk_deletion_requires_confirmation_and_revokes_existing_session(self):
        visit = self.create_visit()
        other = AssistantAccess.objects.create(email='selected@example.test', reason='Synthetic selected', batch='2026-2027')
        retained = AssistantAccess.objects.create(email='retained@example.test', reason='Synthetic retained', batch='2027-2028')
        self.grant.batch = '2026-2027'; self.grant.save()
        admin = self.access_admin_client()
        url = reverse('admin:users_assistantaccess_changelist')
        page = admin.get(url)
        self.assertContains(page, 'Select all on this page')
        self.assertContains(page, 'Delete selected access')
        self.assertContains(page, 'assistant_access_admin.js')
        data = {'action': 'delete_selected', '_selected_action': [self.grant.pk, other.pk], 'index': '0'}
        preview = admin.post(url, data)
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, 'Yes, I')
        self.assertEqual(AssistantAccess.objects.count(), 3)
        self.assertEqual(AuditEvent.objects.filter(action='access_delete').count(), 0)
        confirmed = admin.post(url, {**data, 'post': 'yes'})
        self.assertEqual(confirmed.status_code, 302)
        self.assertEqual(list(AssistantAccess.objects.values_list('pk', flat=True)), [retained.pk])
        self.assertEqual(AuditEvent.objects.filter(action='access_delete').count(), 2)
        self.assertEqual(self.client.get(reverse('submit_patient_details')).status_code, 403)
        self.assertTrue(get_user_model().objects.filter(pk=self.assistant.pk).exists())
        self.assertTrue(Visit.objects.filter(pk=visit.pk).exists())
        self.assertEqual(Photo.objects.count(), 1)
        self.assertEqual(admin.get(reverse('visit_detail', args=[visit.pk])).status_code, 200)

    def test_select_all_filtered_batch_keeps_other_batches(self):
        self.grant.batch='2026-2027'; self.grant.save()
        AssistantAccess.objects.create(email='samebatch@example.test', reason='Synthetic', batch='2026-2027')
        retained = AssistantAccess.objects.create(email='differentbatch@example.test', reason='Synthetic', batch='2027-2028')
        admin = self.access_admin_client()
        url = reverse('admin:users_assistantaccess_changelist') + '?batch__exact=2026-2027'
        response = admin.post(url, {'action': 'delete_selected', '_selected_action': [self.grant.pk],
            'select_across': '1', 'post': 'yes', 'index': '0'})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(list(AssistantAccess.objects.values_list('pk', flat=True)), [retained.pk])
        self.assertEqual(AuditEvent.objects.filter(action='access_delete').count(), 2)

    def test_single_delete_and_staff_without_delete_permission(self):
        admin = self.access_admin_client(delete=False)
        url = reverse('admin:users_assistantaccess_delete', args=[self.grant.pk])
        self.assertEqual(admin.post(url, {'post': 'yes'}).status_code, 403)
        self.assertTrue(AssistantAccess.objects.filter(pk=self.grant.pk).exists())
        self.assertNotContains(admin.get(reverse('admin:users_assistantaccess_changelist')), 'access-delete-selected')
        self.doctor.user_permissions.add(Permission.objects.get(codename='delete_assistantaccess'))
        self.assertEqual(admin.get(url).status_code, 200)
        self.assertTrue(AssistantAccess.objects.filter(pk=self.grant.pk).exists())
        self.assertEqual(admin.post(url, {'post': 'yes'}).status_code, 302)
        self.assertFalse(AssistantAccess.objects.filter(pk=self.grant.pk).exists())
        self.assertEqual(self.client.get(reverse('submit_patient_details')).status_code, 403)
        self.assertEqual(AuditEvent.objects.filter(action='access_delete').count(), 1)

    def test_grant_deletion_rolls_back_if_audit_fails(self):
        from django.contrib import admin
        from django.test import RequestFactory
        request = RequestFactory().post('/')
        request.user = self.doctor
        with patch('users.admin.AuditEvent.objects.create', side_effect=RuntimeError('Synthetic audit failure')):
            with self.assertRaises(RuntimeError):
                admin.site._registry[AssistantAccess].delete_queryset(request, AssistantAccess.objects.all())
        self.assertTrue(AssistantAccess.objects.filter(pk=self.grant.pk).exists())

    def test_six_digit_case_numbers_optional_shift_and_previous_case(self):
        from .forms import PatientDetailsForm, DoctorSearchForm
        form = PatientDetailsForm(submission(patient_id='2413', previous_opd_number='99'))
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(form.cleaned_data['patient_id'], '002413')
        self.assertEqual(form.cleaned_data['previous_opd_number'], '000099')
        self.assertFalse(form.cleaned_data['tf_shift'])
        for value in ['1000000', '000000', '0', 'ABC', '24/13']:
            form = PatientDetailsForm(submission(patient_id=value))
            self.assertFalse(form.is_valid())
            self.assertIn('patient_id', form.errors)
        form = DoctorSearchForm({'patient_id': '2413'})
        self.assertTrue(form.is_valid())
        self.assertEqual(form.cleaned_data['patient_id'], '002413')
        first = self.create_visit(patient_id='2413')
        again = self.create_visit(patient_id='002413')
        self.assertEqual(first.patient_id, again.patient_id)
        self.assertEqual([first.visit_number, again.visit_number], [1, 1])

    def test_retakes_share_visit_number_and_next_clinic_day_starts_new_visit(self):
        first = self.create_visit()
        retake = self.create_visit(name_of_assistant='Retake Assistant')
        self.assertEqual(retake.visit_number, first.visit_number)
        self.assertEqual(retake.details['name_of_assistant'], 'Retake Assistant')
        for visit in (first, retake):
            Visit.objects.filter(pk=visit.pk).update(created_at=visit.created_at - timedelta(days=1))
        followup = self.create_visit()
        self.assertEqual(followup.visit_number, first.visit_number + 1)

        self.client.force_login(self.doctor)
        response = self.client.post(reverse('comparison'), {'patient_id': first.patient.patient_id})
        self.assertContains(response, 'class="comparison-visit"', count=2)
        self.assertEqual(list(response.context['photos']),
                         [followup.photos.get(), first.photos.get(), retake.photos.get()])

    @override_settings(PHOTO_STORAGE='drive')
    def test_location_folder_names_use_first_visit_and_retry_is_stable(self):
        from .models import photo_path
        from .case_numbers import ANAND, TF
        # Path generation is exercised with private filesystem bytes; Drive calls are mocked elsewhere.
        with override_settings(PHOTO_STORAGE='filesystem'):
            first = self.create_visit(patient_id='2413', name_of_patient='Synthetic Patient Name',
                diagnosis='First Visit Reason', name_of_assistant='Synthetic Assistant Name')
            second = self.create_visit(patient_id='2413', name_of_patient='Changed Patient Name',
                diagnosis='Follow Up Reason', name_of_assistant='Another Assistant Name')
            other = self.create_visit(patient_id='2413', tf_shift=True)
        self.assertEqual(first.patient_folder_name, '002413_Synthetic-Patient-Name_First-Visit-Reason')
        self.assertEqual(second.patient_folder_name, first.patient_folder_name)
        self.assertEqual(first.patient.location, ANAND)
        self.assertEqual(other.patient.location, TF)
        self.assertNotEqual(first.patient_id, other.patient_id)
        self.assertEqual(other.visit_number, 1)
        self.assertTrue(photo_path(second.photos.get(), 'ignored').startswith(
            'AnandHospital/002413_Synthetic-Patient-Name_First-Visit-Reason/1_Follow-Up-Reason_Another-Assistant-Name/'))
        self.assertTrue(photo_path(other.photos.get(), 'ignored').startswith('TribhuvandasFoundation/002413_'))
        self.client.force_login(self.doctor)
        result = self.client.post(reverse('doctor_search'), {'patient_id': '2413'})
        self.assertEqual(len(result.context['patient_groups']), 2)
        self.assertContains(result, 'Tribhuvandas Foundation')
        result = self.client.post(reverse('doctor_search'), {'patient_id': '2413', 'location': TF})
        self.assertEqual(len(result.context['visits']), 1)
        result = self.client.post(reverse('comparison'), {'patient_id': '2413', 'location': TF,
            'photos': [str(first.photos.get().pk), str(second.photos.get().pk)]})
        self.assertEqual(result.context['patient'].pk, other.patient_id)
        self.assertEqual(result.context['selected'], [])
        self.assertEqual(len(result.context['photos']), 1)

    def test_retry_cannot_switch_location(self):
        data = submission()
        photos = compress_photos([synthetic_photo()])
        first = save_submission(self.assistant, data, photos)
        with self.assertRaises(ValidationError):
            save_submission(self.assistant, {**data, 'tf_shift': True}, photos)
        repeated = save_submission(self.assistant, data, photos)
        self.assertEqual(repeated.pk, first.pk)
        self.assertEqual(repeated.visit_number, 1)
        self.assertEqual(Visit.objects.count(), 1)

    def test_folder_punctuation_is_not_a_path_or_query(self):
        from .case_numbers import folder_words
        self.assertEqual(folder_words('  Synthetic   Multi Word  '), 'Synthetic-Multi-Word')
        self.assertEqual(folder_words("../Unsafe / Folder's name"), 'Unsafe-Folder-s-name')
        self.assertEqual(folder_words('word ' * 30), '-'.join(['word'] * 30))
        with self.assertRaises(ValidationError):
            folder_words('a' * 1000)


    def test_drive_storage_routes_only_to_selected_location_and_validates_paths(self):
        from django.core.files.base import ContentFile
        from .drive_storage import PrivateDriveStorage, DriveStorageError
        from .case_numbers import TF
        storage = PrivateDriveStorage('synthetic.json', 'root', {TF: 'tf_folder'})
        path = TF + '/002413_Synthetic-Patient_First-Reason/1_First-Reason_Synthetic-Assistant/' + 'a' * 32 + '.jpg'
        with patch('users.drive_storage.authorized_session'), \
                patch.object(storage, '_folder', return_value='nested_folder') as folder, \
                patch.object(storage, '_create', return_value='synthetic_file'):
            self.assertEqual(storage._save(path, ContentFile(b'synthetic')), 'drive/synthetic_file')
            self.assertEqual(folder.call_args_list[0].args[1:], ('tf_folder', '002413_Synthetic-Patient_First-Reason'))
            self.assertEqual(folder.call_args_list[1].args[1:], ('nested_folder', '1_First-Reason_Synthetic-Assistant'))
            self.assertEqual(folder.call_count, 2)
        for unsafe in ('../' + path, path.replace('TribhuvandasFoundation', 'OtherLocation'),
                       path.replace('1_First', '0_First'), path.replace('Synthetic-Patient', "Unsafe'Name")):
            with patch('users.drive_storage.authorized_session') as session:
                with self.assertRaises(DriveStorageError):
                    storage._save(unsafe, ContentFile(b'synthetic'))
                session.assert_not_called()

    def test_legacy_case_normalization_migration_and_collision_guard(self):
        import importlib
        from django.apps import apps
        from types import SimpleNamespace
        migration = importlib.import_module('users.migrations.0003_patient_location_visit_patient_folder_name_and_more')
        patient = Patient.objects.create(patient_id='45')
        first = Visit.objects.create(patient=patient, submitted_by=self.assistant, consent_confirmed=True,
            opd_number='', case_year='2026', details={})
        second = Visit.objects.create(patient=patient, submitted_by=self.assistant, consent_confirmed=True,
            opd_number='', case_year='2026', details={})
        migration.normalize_existing_records(apps, SimpleNamespace(connection=connection))
        patient.refresh_from_db(); first.refresh_from_db(); second.refresh_from_db()
        self.assertEqual(patient.patient_id, '000045')
        self.assertEqual([first.visit_number, second.visit_number], [1, 2])
        Patient.objects.create(patient_id='45')
        with self.assertRaisesRegex(RuntimeError, 'normalization conflict'):
            migration.normalize_existing_records(apps, SimpleNamespace(connection=connection))
        self.assertTrue(Patient.objects.filter(patient_id='45').exists())


@skipUnless(connection.vendor == 'postgresql', 'Concurrent quota verification requires PostgreSQL; covered in CI.')
class ConcurrentQuotaTests(TransactionTestCase):
    def test_two_concurrent_uploads_cannot_exceed_quota(self):
        user = get_user_model().objects.create_user('concurrent', email='concurrent@example.test')
        EmailAddress.objects.create(user=user, email=user.email, verified=True)
        AssistantAccess.objects.create(email=user.email, reason='Synthetic concurrency test')
        Patient.objects.create(patient_id='000001')
        blob = compress_photos([synthetic_photo()])[0]
        barrier = Barrier(2)
        def upload():
            try:
                worker = get_user_model().objects.get(pk=user.pk)
                barrier.wait(timeout=10)
                save_submission(worker, submission(), [blob])
                return True
            except ValidationError:
                return False
            finally:
                connections.close_all()
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media,
            PATIENT_PHOTO_QUOTA_BYTES=len(blob), STORAGES={'default': {'BACKEND': 'users.storage.PrivateFileStorage'}}):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: upload(), range(2)))
        self.assertEqual(sorted(results), [False, True])
        self.assertEqual(Patient.objects.get().photo_bytes, len(blob))
        self.assertEqual(Visit.objects.count(), 1)


    def test_concurrent_same_day_submissions_share_a_visit_number(self):
        user = get_user_model().objects.create_user('sequence', email='sequence@example.test')
        EmailAddress.objects.create(user=user, email=user.email, verified=True)
        AssistantAccess.objects.create(email=user.email, reason='Synthetic sequence test')
        blob = compress_photos([synthetic_photo()])[0]
        barrier = Barrier(2)
        def upload():
            try:
                worker = get_user_model().objects.get(pk=user.pk)
                barrier.wait(timeout=10)
                return save_submission(worker, submission(), [blob]).visit_number
            finally:
                connections.close_all()
        with tempfile.TemporaryDirectory() as media, override_settings(MEDIA_ROOT=media,
                STORAGES={'default': {'BACKEND': 'users.storage.PrivateFileStorage'}}):
            with ThreadPoolExecutor(max_workers=2) as executor:
                results = list(executor.map(lambda _: upload(), range(2)))
        self.assertEqual(sorted(results), [1, 1])
        self.assertEqual(Patient.objects.count(), 1)
        self.assertEqual(Visit.objects.count(), 2)
