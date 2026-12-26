import datetime
from urllib.parse import urlencode
from zoneinfo import ZoneInfo
from django.core.paginator import Paginator
from django.forms import ChoiceField
from django.db.models import Count, F, Prefetch
from django.db.models.functions import TruncDate
from django.utils import timezone
import logging
import uuid
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods
from django.views.decorators.cache import never_cache
from .access import can_manage_legacy_access, can_review, can_submit
from .forms import (
    PatientDetailsForm, DoctorSearchForm, ComparisonLookupForm, RecentVisitsForm,
    HospitalDoctorSearchForm, HospitalComparisonForm,
)
from .case_numbers import ANAND, TF
from .models import Patient, Photo, AuditEvent, Visit, Hospital, HospitalDriveConnection, HospitalMembership, HospitalEvent
from .services import compress_photos, open_photo, photo_thumbnail, save_submission
from .workspace_access import (
    active_memberships, already_associated, allowed_visits, can_manage_staff, can_review_hospital_visits, can_capture_visits, can_review_organization, clinical_membership,
    meets_workspace_mfa, hospital_clinical_enabled, platform_selected_hospital, platform_status,
    uses_original_anand_capture, verified_google_accounts, workspace_clinical_available, workspace_display_role, workspace_label,
)
from .workspace_forms import AnandCaptureForm, HospitalCaptureForm
from .identity import display_name, display_role
from .drive_storage import DriveStorageError
from django.http import HttpResponse, JsonResponse
from django.views.decorators.http import require_GET
from django.urls import reverse
from django.db import DatabaseError


logger = logging.getLogger(__name__)


def record_save_failure(error):
    if isinstance(error, DriveStorageError):
        logger.warning("clinical_save_failed category=drive code=%s operation=%s http_status=%s",
            error.diagnostic_code, error.operation, error.http_status)
    elif isinstance(error, DatabaseError):
        names = {"DatabaseError", "OperationalError", "IntegrityError", "ProgrammingError", "DataError",
            "InternalError", "InterfaceError", "NotSupportedError"}
        name = type(error).__name__
        logger.warning("clinical_save_failed category=database code=%s", name if name in names else "DatabaseError")
    else:
        logger.warning("clinical_save_failed category=filesystem code=OSError")


@never_cache
@require_GET
def health(request):
    return HttpResponse('ok', content_type='text/plain')


@require_GET
@never_cache
def privacy_policy(request):
    return render(request, 'privacy_policy.html', {'applications_enabled': settings.WORKSPACE_APPLICATIONS_ENABLED})


@never_cache
def access_denied(request):
    return render(request, 'access_denied.html', status=403)


@never_cache
def index(request):
    submit, review = can_submit(request.user), can_review(request.user)
    role = ''
    platform = None
    workspace_role = None
    hospital = None
    doctor_only = False
    legacy_access_url = None
    admin_workspaces = []
    memberships = []
    if request.user.is_authenticated:
        platform = platform_status(request)
        workspace_role = workspace_display_role(request)
        if platform:
            role = 'Platform administrator' if platform == 'active' else 'Platform invitation pending'
        else:
            role = workspace_role or display_role(request.user)
            doctor_only = workspace_role == HospitalMembership.Role.DOCTOR.label
            if workspace_role:
                memberships = list(active_memberships(request).select_related('hospital').defer('hospital__logo')
                                   .order_by('hospital__name'))
                for member in memberships:
                    if not can_manage_staff(member):
                        continue
                    mfa = meets_workspace_mfa(request, member)
                    workspace = member.hospital
                    original = uses_original_anand_capture(workspace)
                    legacy_access = workspace.legacy_capture_location == ANAND and can_manage_legacy_access(request.user)
                    admin_workspaces.append({
                        'hospital': workspace,
                        'legacy_access': legacy_access,
                        'available': workspace_clinical_available(member) and mfa,
                        'clinical_enabled': workspace_clinical_available(member),
                        'is_owner': member.role == HospitalMembership.Role.OWNER,
                        'can_set_default': member.role == HospitalMembership.Role.OWNER and
                            (not member.can_treat or workspace.default_doctor_id != member.pk) and mfa,
                        'storage_ready': original or workspace.drive_connections.filter(
                            kind=HospitalDriveConnection.Kind.WORKSPACE,
                            state=HospitalDriveConnection.State.CONNECTED).exists(),
                        'can_capture': can_capture_visits(member) and not (original and submit),
                        'personal': member.can_treat and (member.pk == workspace.default_doctor_id or
                            (member.role == HospitalMembership.Role.MANAGER and not can_review_organization(member))),
                        'organization': not workspace.is_clinic and can_review_organization(member) and not (original and review),
                    })
                if len(memberships) == 1:
                    member = memberships[0]
                    hospital = member.hospital
                    if doctor_only and not review:
                        return redirect('hospital_home', hospital_id=hospital.pk)
                    if hospital.is_clinic and member.role in (HospitalMembership.Role.OWNER, HospitalMembership.Role.ASSISTANT) and not (
                            submit or review or can_manage_legacy_access(request.user)):
                        return redirect('hospital_home', hospital_id=hospital.pk)
            if can_manage_legacy_access(request.user) and not doctor_only and not any(
                    workspace['legacy_access'] for workspace in admin_workspaces):
                legacy_access_url = reverse('legacy_assistant_access')
    show_applications = False
    if settings.WORKSPACE_APPLICATIONS_ENABLED and request.user.is_authenticated and not (
            platform or workspace_role or submit or review or legacy_access_url):
        accounts = verified_google_accounts(request)
        if len(accounts) == 1:
            email, subject = next(iter(accounts.items()))
            show_applications = not already_associated(request.user, email, subject)
    return render(request, 'index.html', {'can_submit': submit, 'can_review': review, 'platform_status': platform,
        'applications_enabled': settings.WORKSPACE_APPLICATIONS_ENABLED,
        'show_applications': show_applications,
        'workspace_role': workspace_role, 'workspace_label': workspace_label(memberships),
        'hospital': hospital, 'doctor_only': doctor_only,
        'legacy_access_url': legacy_access_url,
        'admin_workspaces': admin_workspaces,
        'separate_original_records': any(workspace['organization'] for workspace in admin_workspaces),
        'separate_original_capture': any(workspace['can_capture'] for workspace in admin_workspaces),
        'display_name': display_name(request.user) if request.user.is_authenticated else '',
        'display_role': role})


def review_scope(request, hospital_id, *, personal=False):
    if hospital_id is None:
        if not can_review(request.user):
            raise PermissionDenied
        return None, Visit.objects.filter(patient__hospital__isnull=True), True
    if not personal:
        hospital = platform_selected_hospital(request, hospital_id)
        if hospital is not None and hospital_clinical_enabled(hospital):
            return hospital, Visit.objects.filter(patient__hospital=hospital), False
    member = clinical_membership(request, hospital_id)
    if not (member.can_treat if personal else can_review_hospital_visits(member)):
        raise PermissionDenied
    return member.hospital, allowed_visits(member, personal=personal), uses_original_anand_capture(member.hospital)


def is_organization_review(request, hospital, *, personal=False):
    if hospital is None:
        return True
    if personal or hospital.is_clinic:
        return False
    if platform_status(request) == 'active':
        return True
    member = active_memberships(request).filter(hospital=hospital).first()
    return member is not None and can_review_organization(member)


def clinical_navigation(request, hospital, *, personal=False):
    params = [hospital.pk] if hospital else None
    prefix = 'personal_' if personal else 'workspace_' if hospital else ''
    admin_home = hospital and platform_status(request) != 'active' and active_memberships(request).filter(hospital=hospital,
        role__in=[HospitalMembership.Role.OWNER, HospitalMembership.Role.MANAGER]).exists()
    return {'hospital': hospital, 'personal_review': personal,
        'home_url': reverse('hospital_home', args=params) if hospital and (hospital.is_clinic or (not personal and not admin_home)) else reverse('index'),
        'capture_url': reverse('workspace_submit_patient_details' if hospital else 'submit_patient_details', args=params),
        **{key + '_url': reverse(prefix + name, args=params)
        for key, name in [('search', 'doctor_search'), ('compare', 'comparison'), ('recent', 'recent_visits')]}}


def add_doctor_filter(form, scope):
    assigned = scope.order_by().values('treating_doctor_id')
    doctors = HospitalMembership.objects.filter(pk__in=assigned).select_related('user')
    choices = sorted(((str(doctor.pk), str(doctor)) for doctor in doctors), key=lambda choice: choice[1].casefold())
    form.fields['doctor'] = ChoiceField(label='Treating doctor', required=False,
        choices=[('', 'All doctors'), *choices, ('unassigned', 'No treating doctor recorded')])


def add_site_filter(form, scope, hospital=None):
    events = HospitalEvent.objects.filter(pk__in=scope.order_by().values('event_id')).order_by('name')
    choices = [('', 'All treatment sites'), ('central', hospital.central_site_label if hospital else 'Hospital (Central OPD)')]
    if scope.filter(patient__location=TF, event__isnull=True).exists():
        choices.append(('foundation', 'Tribhuvandas Foundation'))
    choices.extend((str(event.pk), event.name) for event in events)
    form.fields['treatment_site'] = ChoiceField(label='Treatment site', choices=choices, required=False)


def filter_by_site(scope, site):
    if site == 'central':
        return scope.filter(event__isnull=True).exclude(patient__location=TF)
    if site == 'foundation':
        return scope.filter(event__isnull=True, patient__location=TF)
    if site:
        return scope.filter(event_id=site)
    return scope


def filter_by_doctor(scope, doctor):
    if doctor:
        return scope.filter(treating_doctor_id=None if doctor == 'unassigned' else doctor)
    return scope


def visits_by_doctor(visits, *, organization):
    groups = {}
    for visit in visits:
        doctor = visit.treating_doctor if organization else None
        groups.setdefault(doctor, []).append(visit)
    return groups


@login_required
@require_http_methods(['GET', 'POST'])
def doctor_search(request, hospital_id=None, personal=False):
    hospital, scope, show_locations = review_scope(request, hospital_id, personal=personal)
    organization = is_organization_review(request, hospital, personal=personal)
    form_class = DoctorSearchForm if show_locations else HospitalDoctorSearchForm
    form = form_class(request.POST if request.method == 'POST' else None)
    if organization:
        add_doctor_filter(form, scope)
    add_site_filter(form, scope, hospital)
    visits = []
    comparison_search_form = None
    searched = request.method == 'POST' and form.is_valid()
    if searched:
        comparison_search_form = form_class(
            initial={field.name: field.value() or '' for field in form}, prefix='search', auto_id=False)
        if organization:
            add_doctor_filter(comparison_search_form, scope)
        add_site_filter(comparison_search_form, scope, hospital)
        query = filter_by_site(filter_by_doctor(scope, form.cleaned_data.get('doctor')), form.cleaned_data.get('treatment_site')).select_related('patient__hospital', 'event').defer('patient__hospital__logo').prefetch_related(
            Prefetch('photos', queryset=Photo.objects.defer('thumbnail')))
        if organization:
            query = query.select_related('treating_doctor__user')
        for key, value in form.cleaned_data.items():
            if value and key not in ('doctor', 'treatment_site'):
                lookup = ('patient__patient_id' if key == 'patient_id' else 'patient__location') if key in ('patient_id', 'location') else (
                    key if key in ('opd_number', 'case_year') else f'details__{key}__icontains')
                query = query.filter(**{lookup: value})
        visits = list(query[:50])
        AuditEvent.objects.create(actor=request.user, hospital=hospital, action='record_search', object_id='',
            details={'fields': [k for k, v in form.cleaned_data.items() if v]})
    doctor_sections = {}
    for doctor, doctor_visits in visits_by_doctor(visits, organization=organization).items():
        groups = {}
        for visit in doctor_visits:
            group = groups.setdefault(visit.patient_id, {'patient': visit.patient,
                'name': visit.details.get('name_of_patient', ''), 'visits': []})
            group['visits'].append(visit)
        doctor_sections[doctor] = list(groups.values())
    with timezone.override(hospital.time_zone if hospital else 'Asia/Kolkata'):
        return render(request, 'doctor_search.html', {'form': form, 'visits': visits,
            'patient_groups': [group for groups in doctor_sections.values() for group in groups],
            'doctor_sections': doctor_sections, 'searched': searched, 'comparison_search_form': comparison_search_form,
            'show_locations': show_locations, 'organization': organization,
            **clinical_navigation(request, hospital, personal=personal)})


def search_return_context(request, *, show_locations, scope, hospital=None, organization_scope=None):
    form_class = DoctorSearchForm if show_locations else HospitalDoctorSearchForm
    search = form_class(request.POST if request.method == 'POST' else None,
                             prefix='search', auto_id=False)
    if organization_scope is not None:
        add_doctor_filter(search, organization_scope)
    add_site_filter(search, scope, hospital)
    if not search.is_valid():
        return {}
    return_form = form_class(initial={field.name: field.value() or '' for field in search}, auto_id=False)
    if organization_scope is not None:
        add_doctor_filter(return_form, organization_scope)
    add_site_filter(return_form, scope, hospital)
    return {'comparison_search_form': search, 'return_search_form': return_form}


def recent_dates(data=None, clinic_zone=ZoneInfo('Asia/Kolkata')):
    today = timezone.localdate(timezone=clinic_zone)
    return RecentVisitsForm(data if data is not None else {
        'start_date': today.isoformat(), 'end_date': today.isoformat()})


def recent_return_context(data, recent_url, clinic_zone, *, doctor_key='doctor'):
    if data.get('recent') != '1':
        return {}
    dates = recent_dates(data, clinic_zone)
    if not dates.is_valid():
        return {}
    try:
        page = max(1, int(data.get('page', '1')))
    except ValueError:
        page = 1
    fields = {key: value.isoformat() for key, value in dates.cleaned_data.items()}
    fields['page'] = page
    doctor = data.get(doctor_key, '')
    if doctor == 'unassigned' or (doctor.isascii() and doctor.isdecimal()):
        fields['doctor'] = doctor
    site = data.get('treatment_site', '')
    if site in ('central', 'foundation') or (site.isascii() and site.isdecimal()):
        fields['treatment_site'] = site
    hidden = {'recent': '1', **fields}
    if 'doctor' in hidden:
        hidden['recent_doctor'] = hidden.pop('doctor')
    return {'return_recent_url': f'{recent_url}?{urlencode(fields)}', 'recent_return_fields': hidden}


def comparison_return_context(data, hospital, scope, recent_url, clinic_zone, *, personal=False):
    try:
        visit_id = int(data.get('return_visit', ''))
    except ValueError:
        return {}
    if not scope.filter(pk=visit_id).exists():
        return {}
    visit_url = (reverse('personal_visit_detail' if personal else 'workspace_visit_detail', args=[hospital.pk, visit_id])
                 if hospital else reverse('visit_detail', args=[visit_id]))
    recent = recent_return_context(data, recent_url, clinic_zone, doctor_key='recent_doctor')
    if recent:
        fields = recent['recent_return_fields'].copy()
        if 'recent_doctor' in fields:
            fields['doctor'] = fields.pop('recent_doctor')
        visit_url += '?' + urlencode(fields)
    return {'return_visit_id': visit_id, 'return_visit_url': visit_url, **recent}


@login_required
@require_GET
@never_cache
def recent_visits(request, hospital_id=None, personal=False):
    hospital, scope, show_locations = review_scope(request, hospital_id, personal=personal)
    organization = is_organization_review(request, hospital, personal=personal)
    clinic_zone = ZoneInfo(hospital.time_zone if hospital else 'Asia/Kolkata')
    data = request.GET if 'start_date' in request.GET or 'end_date' in request.GET else None
    if data is None and ('doctor' in request.GET or 'treatment_site' in request.GET):
        today = timezone.localdate(timezone=clinic_zone).isoformat()
        data = {'start_date': today, 'end_date': today, 'doctor': request.GET.get('doctor', ''), 'treatment_site': request.GET.get('treatment_site', '')}
    form = recent_dates(data, clinic_zone)
    if organization:
        add_doctor_filter(form, scope)
    add_site_filter(form, scope, hospital)
    page = None
    date_query = ''
    if form.is_valid():
        start, end = form.cleaned_data['start_date'], form.cleaned_data['end_date']
        lower = datetime.datetime.combine(start, datetime.time.min, tzinfo=clinic_zone)
        upper = datetime.datetime.combine(end + datetime.timedelta(days=1), datetime.time.min, tzinfo=clinic_zone)
        doctor = form.cleaned_data.get('doctor')
        site = form.cleaned_data.get('treatment_site')
        visits = filter_by_site(filter_by_doctor(scope, doctor), site).filter(
            created_at__gte=lower, created_at__lt=upper).select_related('patient__hospital', 'event').defer('patient__hospital__logo').annotate(
            photo_count=Count('photos')).order_by('-created_at', '-pk')
        if organization:
            visits = visits.select_related('treating_doctor__user')
        page = Paginator(visits, 25).get_page(request.GET.get('page'))
        fields = {'start_date': start.isoformat(), 'end_date': end.isoformat()}
        if doctor:
            fields['doctor'] = doctor
        if site:
            fields['treatment_site'] = site
        date_query = urlencode(fields)
        AuditEvent.objects.create(actor=request.user, hospital=hospital, action='recent_visits', object_id='')
    with timezone.override(clinic_zone):
        return render(request, 'recent_visits.html', {'form': form, 'page': page, 'date_query': date_query,
            'show_locations': show_locations, 'organization': organization,
            'doctor_sections': visits_by_doctor(page, organization=organization) if page is not None else {},
            **clinical_navigation(request, hospital, personal=personal)})


@login_required
@require_http_methods(['GET', 'POST'])
def visit_detail(request, visit_id, hospital_id=None, personal=False):
    hospital, scope, show_locations = review_scope(request, hospital_id, personal=personal)
    organization = is_organization_review(request, hospital, personal=personal)
    visit = get_object_or_404(scope.select_related('patient__hospital', 'event', 'treating_doctor__user').defer('patient__hospital__logo'), pk=visit_id)
    clinic_zone = ZoneInfo(hospital.time_zone if hospital else 'Asia/Kolkata')
    day = timezone.localdate(visit.created_at, clinic_zone)
    lower = datetime.datetime.combine(day, datetime.time.min, tzinfo=clinic_zone)
    day_visits = scope.filter(patient=visit.patient, created_at__gte=lower,
        created_at__lt=lower + datetime.timedelta(days=1))
    if hospital:
        day_visits = day_visits.filter(event_id=visit.event_id, visit_number=visit.visit_number)
    else:
        day_visits = day_visits.filter(treating_doctor_id=visit.treating_doctor_id, event_id=visit.event_id)
    submissions = list(day_visits.order_by(
            F('visit_number').asc(nulls_last=True), 'created_at', 'pk').prefetch_related(
                Prefetch('photos', queryset=Photo.objects.defer('thumbnail'))))
    first = submissions[0]
    AuditEvent.objects.create(actor=request.user, hospital=hospital, action='visit_view', object_id=str(visit.pk))
    navigation = clinical_navigation(request, hospital, personal=personal)
    recent = recent_return_context(request.GET, navigation['recent_url'], clinic_zone)
    navigation['recent_url'] = recent.get('return_recent_url', '')
    can_share = bool(hospital and not hospital.is_clinic and visit.treating_doctor_id and active_memberships(request).filter(
        pk=visit.treating_doctor_id, can_treat=True).exists())
    with timezone.override(clinic_zone):
        return render(request, 'visit_detail.html', {'visit': first, 'submissions': submissions,
            'opened_visit': visit, 'return_visit_id': visit.pk, 'can_share_visit': can_share,
            'show_locations': show_locations, 'organization': organization,
            **navigation, **recent, **search_return_context(request, show_locations=show_locations, scope=scope, hospital=hospital,
                                                            organization_scope=scope if organization else None)})


@login_required
@require_http_methods(['GET', 'POST'])
def submit_patient_details(request, hospital_id=None):
    member = clinical_membership(request, hospital_id) if hospital_id is not None else None
    if (member and not can_capture_visits(member)) or (
            member is None and not can_submit(request.user)):
        raise PermissionDenied('Your submission access is not active. Contact your administrator.')
    post = request.POST if request.method == 'POST' else None
    original_capture = member is not None and member.can_treat and uses_original_anand_capture(member.hospital)
    if member:
        form = HospitalCaptureForm(post, member=member, original_capture=original_capture)
    else:
        anand = Hospital.objects.defer('logo').filter(legacy_capture_location=ANAND).first()
        if anand:
            clinician = active_memberships(request).filter(hospital=anand, can_treat=True).first()
            form = AnandCaptureForm(post, hospital=anand, user=request.user, member=clinician)
        else:
            form = PatientDetailsForm(post)
    if request.method == 'POST' and form.is_valid():
        try:
            photos = compress_photos(request.FILES.getlist('patient_images'))
            visit = save_submission(request.user, form.cleaned_data, photos, membership=member)
        except ValidationError as error:
            form.add_error(None, error)
        except (DriveStorageError, DatabaseError, OSError) as error:
            record_save_failure(error)
            form.add_error(None, "We couldn't save the visit and photos. Please try again. If this keeps happening, ask your administrator for help.")
        else:
            destination = (reverse('workspace_submission_success', args=[member.hospital_id, visit.submission_id])
                           if member else reverse('submission_success', args=[visit.submission_id]))
            if 'application/json' in request.headers.get('Accept', ''):
                return JsonResponse({'redirect_url': destination}, status=201)
            return redirect(destination)
    if not member or original_capture:
        ready = settings.PHOTO_STORAGE != 'drive' or not HospitalDriveConnection.objects.filter(
            kind=HospitalDriveConnection.Kind.ORIGINAL, hospital__legacy_capture_location=ANAND,
            state=HospitalDriveConnection.State.RECONNECT).exists()
    else:
        ready = member.hospital.drive_connections.filter(kind=HospitalDriveConnection.Kind.WORKSPACE,
            state=HospitalDriveConnection.State.CONNECTED).exists()
    return render(request, 'patient_form.html', {'form': form, 'uploads_enabled': settings.CLINICAL_UPLOADS_ENABLED and ready,
        'workspace_storage_ready': ready,
        **clinical_navigation(request, member.hospital if member else None)})


@login_required
@require_GET
@never_cache
def submission_success(request, submission_id, hospital_id=None):
    member = clinical_membership(request, hospital_id) if hospital_id is not None else None
    if member is None and not can_submit(request.user):
        raise PermissionDenied
    visits = Visit.objects.select_related('patient')
    if member and member.can_treat and uses_original_anand_capture(member.hospital):
        visits = visits.filter(patient__hospital__isnull=True, patient__location__in=[ANAND, TF],
                              treating_doctor__hospital_id=member.hospital_id)
    else:
        visits = visits.filter(patient__hospital_id=hospital_id)
    visit = get_object_or_404(visits, submission_id=submission_id, submitted_by=request.user)
    if member and not can_capture_visits(member):
        raise PermissionDenied
    can_review_visit = (can_review_hospital_visits(member) and allowed_visits(member).filter(pk=visit.pk).exists()
                        if member else can_review(request.user))
    return render(request, 'submission_success.html', {'visit': visit,
        'photo_count': visit.photos.count(), 'can_review': can_review_visit,
        **clinical_navigation(request, member.hospital if member else None)})


@login_required
@require_http_methods(['GET', 'POST'])
def comparison(request, hospital_id=None, personal=False):
    hospital, scope, show_locations = review_scope(request, hospital_id, personal=personal)
    organization = is_organization_review(request, hospital, personal=personal)
    organization_scope = scope if organization else None
    clinic_zone = ZoneInfo(hospital.time_zone if hospital else 'Asia/Kolkata')
    patient = None
    selected = []
    photos = []
    comparison_error = ''
    searched = request.method == 'POST'
    lookup_data = request.POST.copy() if searched else None
    if show_locations and lookup_data is not None and 'location' not in lookup_data:
        lookup_data['location'] = ANAND
    form_class = ComparisonLookupForm if show_locations else HospitalComparisonForm
    lookup_form = form_class(lookup_data, initial={'location': ANAND})
    if organization_scope is not None:
        add_doctor_filter(lookup_form, organization_scope)
    if searched and lookup_form.is_valid():
        patient_filters = lookup_form.cleaned_data.copy()
        comparison_scope = filter_by_doctor(scope, patient_filters.pop('doctor', ''))
        patient = Patient.objects.filter(pk__in=comparison_scope.values('patient_id'), **patient_filters).first()
        if patient:
            photos = (Photo.objects.filter(visit__patient=patient, visit__in=comparison_scope)
                .select_related('visit__event', 'visit__patient__hospital').defer('thumbnail', 'visit__patient__hospital__logo')
                .annotate(clinic_day=TruncDate('visit__created_at', tzinfo=clinic_zone))
                .order_by('-clinic_day', *(['visit__event_id'] if hospital is None else []),
                          F('visit__visit_number').asc(nulls_last=True), 'visit__created_at', 'pk'))
            try:
                ids = [uuid.UUID(i) for i in request.POST.getlist('photos')]
            except ValueError:
                ids = []
                comparison_error = 'Invalid photograph selection.'
            if ids:
                if len(ids) != 2 or len(set(ids)) != 2:
                    comparison_error = 'Select exactly two different photographs to compare.'
                else:
                    selected = list(photos.filter(pk__in=ids).order_by('visit__created_at', 'visit_id'))
                    if len(selected) != 2:
                        selected = []
                        comparison_error = 'Both photographs must belong to this patient.'
                    else:
                        before, after = selected
                        # Match the visit groups in comparison_day.html, including retakes.
                        group_field = 'visit_number' if hospital else 'event_id'
                        if (before.clinic_day == after.clinic_day and
                                getattr(before.visit, group_field) == getattr(after.visit, group_field)):
                            selected = []
                            comparison_error = 'Choose one photograph from each of two different visits.'
            AuditEvent.objects.create(actor=request.user, hospital=hospital, action='comparison', object_id=str(patient.pk))
    navigation = clinical_navigation(request, hospital, personal=personal)
    return_links = comparison_return_context(
        request.POST, hospital, scope, navigation['recent_url'], clinic_zone, personal=personal)
    with timezone.override(clinic_zone):
        return render(request, 'comparison.html', {'patient': patient, 'photos': photos, 'selected': selected,
            'searched': searched, 'comparison_error': comparison_error, 'lookup_form': lookup_form,
            'show_locations': show_locations, 'organization': organization,
            **navigation, **return_links, **search_return_context(request, show_locations=show_locations, scope=scope, hospital=hospital,
                                                                  organization_scope=organization_scope)})


@login_required
@require_http_methods(['GET'])
def private_photo(request, photo_id, thumbnail=False, hospital_id=None, personal=False):
    hospital, scope, _ = review_scope(request, hospital_id, personal=personal)
    photos = Photo.objects.select_related('visit__patient')
    if not thumbnail:
        photos = photos.defer('thumbnail')
    photo = get_object_or_404(photos, pk=photo_id, visit__in=scope)
    AuditEvent.objects.create(actor=request.user, hospital=hospital, action='photo_view', object_id=str(photo.pk))
    try:
        if thumbnail:
            response = HttpResponse(bytes(photo_thumbnail(photo)), content_type='image/jpeg')
        else:
            response = FileResponse(open_photo(photo), content_type='image/jpeg')
    except (OSError, ValueError):
        return HttpResponse('Photo storage is temporarily unavailable. Please try again later.', status=503)
    response['Content-Disposition'] = 'inline; filename="clinical-photo.jpg"'
    return response
