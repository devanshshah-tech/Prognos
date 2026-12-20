from datetime import datetime, time, timedelta
from io import BytesIO
import logging
import warnings
from zoneinfo import ZoneInfo
from PIL import Image, ImageOps, UnidentifiedImageError
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.db import transaction, IntegrityError, connection
from django.db.models import F, Max
from django.utils import timezone
from .case_numbers import ANAND, TF, normalize_case_number, folder_words
from .access import can_submit
from .models import Patient, Visit, Photo, AuditEvent, Hospital, HospitalMembership, HospitalDriveConnection, HospitalEvent
from .workspace_access import can_capture_visits, hospital_clinical_enabled, treating_doctors, uses_original_anand_capture
from .workspace_drive import HospitalDriveStorage, RevokedHospitalDriveGrant


logger = logging.getLogger(__name__)


def make_thumbnail(source):
    try:
        with Image.open(source, formats=['JPEG']) as image, BytesIO() as output:
            if image.width * image.height > 20_000_000:
                raise ValueError('Stored photograph exceeds thumbnail decode bounds.')
            image.draft('RGB', (256, 256))
            image.thumbnail((256, 256))
            image.convert('RGB').save(output, format='JPEG', quality=72, optimize=True)
            return output.getvalue()
    except Image.DecompressionBombError as error:
        raise ValueError('Stored photograph exceeds thumbnail decode bounds.') from error


def photo_thumbnail(photo):
    if photo.thumbnail is not None:
        return photo.thumbnail
    # Older records get a thumbnail on first access. Keep the original reference.
    with open_photo(photo) as source:
        thumbnail = make_thumbnail(source)
    Photo.objects.filter(pk=photo.pk, thumbnail__isnull=True).update(thumbnail=thumbnail)
    return thumbnail


def open_photo(photo):
    hospital_id = photo.visit.patient.hospital_id
    try:
        if hospital_id is None and photo.drive_connection_id is None:
            return photo.image.open('rb')
        if hospital_id is None or photo.drive_connection_id is None or photo.drive_connection.hospital_id != hospital_id:
            raise OSError('Invalid private photo storage reference.')
        return HospitalDriveStorage(photo.drive_connection).open(photo.image.name, 'rb')
    except RevokedHospitalDriveGrant as error:
        error.mark_reconnect_required()
        raise


def compress_photos(files):
    if not 1 <= len(files) <= settings.MAX_PHOTOS_PER_VISIT:
        raise ValidationError('Capture between 1 and 10 photographs.')
    if sum(f.size for f in files) > settings.MAX_UPLOAD_BYTES:
        raise ValidationError('Total upload exceeds 25 MiB.')
    results = []
    for upload in files:
        if upload.size > settings.MAX_IMAGE_BYTES:
            raise ValidationError('Each photograph must be at most 10 MiB.')
        try:
            with warnings.catch_warnings():
                warnings.simplefilter('error', Image.DecompressionBombWarning)
                upload.seek(0)
                with Image.open(upload) as check:
                    if check.format not in ('JPEG', 'PNG', 'WEBP') or getattr(check, 'n_frames', 1) != 1:
                        raise ValidationError('Only single-frame JPEG, PNG or WebP photographs are accepted.')
                    if check.width * check.height > 20_000_000:
                        raise ValidationError('Photograph exceeds the 20 megapixel limit.')
                    check.verify()
                upload.seek(0)
                with Image.open(upload) as source:
                    image = ImageOps.exif_transpose(source).convert('RGB')
                    image.thumbnail((2048, 2048))
                    output = BytesIO()
                    image.save(output, format='JPEG', quality=85, optimize=True)
                    results.append(output.getvalue())
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
            raise ValidationError('Invalid or unsafe photograph. Please capture it again.') from exc
    return results


def save_submission(user, details, photos, *, membership=None):
    if not settings.CLINICAL_UPLOADS_ENABLED:
        raise ValidationError('Saving visits is disabled while private storage is being prepared.')
    if not photos or any(not photo for photo in photos):
        raise ValidationError('At least one photograph is required to save a visit.')
    details = dict(details)
    details['patient_id'] = normalize_case_number(details['patient_id'], strict=True)
    if details.get('previous_opd_number'):
        details['previous_opd_number'] = normalize_case_number(details['previous_opd_number'], strict=True)
    location = TF if details.get('tf_shift') else ANAND
    site = details.pop('treatment_site', '')
    if details.pop('assignment', None):
        raise ValidationError('Reload the visit form to choose a treatment site.')
    doctor_id = getattr(details.pop('treating_doctor', None), 'pk', None)
    event_id = None
    original_clinician = membership is not None and membership.can_treat and uses_original_anand_capture(membership.hospital)
    hospital = membership.hospital if membership and not original_clinician else None
    location_fields = {'hospital': hospital, 'location': location} if hospital is None else {'hospital': hospital}
    written = []
    try:
        with transaction.atomic():
            drive = None
            if membership:
                # Lock the submitter and selected doctor in the same order for concurrent captures.
                locked_members = {item.pk: item for item in HospitalMembership.objects.select_for_update(of=('self',))
                    .filter(pk__in=[membership.pk, doctor_id], hospital_id=membership.hospital_id,
                            active=True, user__is_active=True, hospital__active=True).order_by('pk')}
                membership = locked_members.get(membership.pk)
                if membership is None or membership.user_id != user.pk:
                    raise ValidationError('Your access has expired or been revoked.')
                if not can_capture_visits(membership):
                    raise ValidationError('Your submission access is not active.')
                if original_clinician:
                    if not (membership.can_treat and uses_original_anand_capture(membership.hospital)):
                        raise ValidationError('Your original Anand capture access is unavailable.')
                elif not hospital_clinical_enabled(membership.hospital):
                    raise ValidationError('Workspace capture is unavailable.')
                doctor_hospital = membership.hospital
                if membership.can_treat:
                    details['name_of_assistant'] = ''
            else:
                if not can_submit(user):
                    raise ValidationError('Your access has expired or been revoked.')
                doctor_hospital = Hospital.objects.defer('logo').filter(legacy_capture_location=ANAND).first()
            if doctor_hospital is not None:
                if location == TF:
                    raise ValidationError('Reload the visit form to select a treatment site using the hospital case number.')
                doctor_id = doctor_id or doctor_hospital.default_doctor_id
                doctor = treating_doctors(doctor_hospital).select_for_update(of=('self',)).filter(pk=doctor_id).first()
                if doctor is None:
                    raise ValidationError('Choose an active treating doctor.')
                if site:
                    if not str(site).isascii() or not str(site).isdecimal():
                        raise ValidationError('Choose an active treatment site.')
                    event = HospitalEvent.objects.select_for_update().filter(hospital=doctor_hospital,
                        archived=False, pk=site).first()
                    if event is None:
                        raise ValidationError('Choose an active treatment site.')
                    event_id = event.pk
            elif doctor_id is not None or site:
                raise ValidationError('The treating doctor or site list changed. Reload the form and try again.')
            if not details.get('consent_confirmed'):
                raise ValidationError('Patient consent is required.')
            matching_submission = Visit.objects.filter(submission_id=details['submission_id'], patient__hospital=hospital)
            existing = matching_submission.first()
            if existing:
                if (existing.submitted_by_id != user.pk or existing.patient.patient_id != details['patient_id']
                        or (hospital is None and (existing.patient.location != location
                                                 or existing.treating_doctor_id not in (None, doctor_id) or existing.event_id != event_id))
                        or (hospital and (existing.event_id != event_id or existing.treating_doctor_id != doctor_id))):
                    raise ValidationError('Invalid submission identifier.')
                return existing
            # Serialize same-location Drive folder creation across different patients.
            # Transaction-scoped PostgreSQL advisory locks work through pooling too.
            if (hospital is None and settings.PHOTO_STORAGE == 'drive' and connection.vendor == 'postgresql'
                    and not settings.DRIVE_LOCATION_FOLDER_IDS.get(location)):
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_advisory_xact_lock(%s, %s)', [731420, 1 if location == ANAND else 2])
            patient, _ = Patient.objects.get_or_create(patient_id=details['patient_id'], **location_fields)
            Patient.objects.select_for_update().get(pk=patient.pk)
            # A simultaneous retry can have committed while waiting for this patient lock.
            existing = matching_submission.first()
            if existing:
                if (existing.submitted_by_id != user.pk or existing.patient_id != patient.pk
                        or (hospital is None and (existing.treating_doctor_id not in (None, doctor_id) or existing.event_id != event_id))
                        or (hospital and (existing.event_id != event_id or existing.treating_doctor_id != doctor_id))):
                    raise ValidationError('Invalid submission identifier.')
                return existing
            size = sum(len(photo) for photo in photos)
            reserved = Patient.objects.filter(pk=patient.pk,
                photo_bytes__lte=settings.PATIENT_PHOTO_QUOTA_BYTES - size).update(photo_bytes=F('photo_bytes') + size)
            if not reserved:
                raise ValidationError('This patient has reached the photograph storage limit. Contact a doctor.')
            visits = Visit.objects.filter(patient=patient)
            submitted_at = timezone.now()
            clinic_timezone = ZoneInfo(hospital.time_zone if hospital else 'Asia/Kolkata')
            clinic_day = timezone.localdate(submitted_at, clinic_timezone)
            start = datetime.combine(clinic_day, time.min, clinic_timezone)
            same_encounter = visits.filter(event_id=event_id, treating_doctor_id=doctor_id) if doctor_id else visits
            same_day_number = (same_encounter.filter(created_at__gte=start, created_at__lt=start + timedelta(days=1),
                visit_number__isnull=False).order_by('visit_number').values_list('visit_number', flat=True).first())
            if same_day_number is None:
                visit_number = (visits.aggregate(number=Max('visit_number'))['number'] or 0) + 1
            else:
                visit_number = same_day_number
            previous = visits.order_by('visit_number', 'created_at', 'pk').first()
            patient_folder = previous.patient_folder_name if previous else ''
            if hospital is None and not patient_folder:
                first_details = previous.details if previous else details
                patient_folder = f'{patient.patient_id}_{folder_words(first_details.get("name_of_patient", ""))}_{folder_words(first_details.get("diagnosis", ""))}'
            if hospital:
                drive = HospitalDriveConnection.objects.filter(hospital=hospital,
                    kind=HospitalDriveConnection.Kind.WORKSPACE, state=HospitalDriveConnection.State.CONNECTED).first()
                if drive is None:
                    raise ValidationError('Photo storage is unavailable. Ask your hospital administrator to connect Google Drive.')
                storage = HospitalDriveStorage(drive)
            visit = Visit.objects.create(patient=patient, submitted_by=user, consent_confirmed=True,
                event_id=event_id, treating_doctor_id=doctor_id,
                visit_number=visit_number, created_at=submitted_at, patient_folder_name=patient_folder,
                submission_id=details['submission_id'],
                opd_number=details['opd_number'], case_year=details['case_year'],
                details={k: v for k, v in details.items() if k not in ('patient_id', 'consent_confirmed', 'submission_id')})
            for data in photos:
                photo = Photo(visit=visit, size_bytes=len(data), thumbnail=make_thumbnail(BytesIO(data)),
                              drive_connection=drive)
                if drive:
                    photo.image = storage.save(f'{photo.pk.hex}.jpg', ContentFile(data))
                    written.append((storage, photo.image.name))
                else:
                    photo.image.save('capture.jpg', ContentFile(data), save=False)
                    written.append((photo.image.storage, photo.image.name))
                photo.save()
            AuditEvent.objects.create(actor=user, hospital=membership.hospital if membership else None,
                                      action='submission', object_id=str(visit.pk))
            return visit
    except Exception as error:
        if isinstance(error, RevokedHospitalDriveGrant):
            error.mark_reconnect_required()
        for storage, name in written:
            try:
                storage.delete(name)
            except OSError:
                logger.warning('clinical_photo_cleanup_failed')
        if isinstance(error, IntegrityError) and hospital is None:
            existing = Visit.objects.filter(submission_id=details['submission_id'], submitted_by=user,
                patient__hospital__isnull=True, patient__patient_id=details['patient_id'],
                patient__location=location).first()
            if existing and existing.treating_doctor_id in (None, doctor_id) and existing.event_id == event_id:
                return existing
        raise
