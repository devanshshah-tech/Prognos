from io import BytesIO

from django import forms
from django.utils import formats, timezone
from PIL import Image, ImageOps

from .models import Hospital, HospitalEvent, HospitalMembership, validate_assistant_batch
from .forms import PatientDetailsForm
from .workspace_access import treating_doctors


class CreateHospitalForm(forms.ModelForm):
    owner_email = forms.EmailField(label='Hospital administrator or clinic doctor Google email')

    class Meta:
        model = Hospital
        fields = ('workspace_type', 'name', 'time_zone')
        labels = {'workspace_type': 'Workspace type', 'name': 'Workspace name'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.is_bound and 'workspace_type' not in self.data:
            self.fields['workspace_type'].disabled = True


class OwnerInvitationForm(forms.Form):
    owner_email = forms.EmailField(label='Hospital administrator’s Google email')


class PlatformInvitationForm(forms.Form):
    email = forms.EmailField(label='Administrator’s Google email')

    def clean_email(self):
        return self.cleaned_data['email'].strip().lower()


class InvitationForm(forms.Form):
    email = forms.EmailField(label='Google email')

    def __init__(self, *args, invitation_role, **kwargs):
        super().__init__(*args, **kwargs)
        self.invitation_role = invitation_role

    def clean(self):
        data = super().clean()
        if self.data.get('role', self.invitation_role) != self.invitation_role:
            raise forms.ValidationError('This page only invites people for the role shown.')
        return data


class MembershipForm(forms.ModelForm):
    reason = forms.CharField(max_length=2000, widget=forms.Textarea(attrs={'rows': 2}))
    assistant_batch = forms.CharField(label='Batch', max_length=9, required=False, validators=[validate_assistant_batch])

    class Meta:
        model = HospitalMembership
        fields = ('active', 'clinical_name', 'can_treat', 'review_all', 'capture_expires_at', 'assistant_batch')
        widgets = {'capture_expires_at': forms.DateTimeInput(attrs={'type': 'datetime-local'})}
        labels = {'clinical_name': 'Name in the treating doctor dropdown',
                  'can_treat': 'Treat patients', 'review_all': 'Review all hospital visits', 'capture_expires_at': 'Submission access expires'}

    def __init__(self, *args, is_owner, is_self=False, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.role != HospitalMembership.Role.MANAGER:
            self.fields.pop('review_all')
        if self.instance.role == HospitalMembership.Role.ASSISTANT:
            self.fields.pop('clinical_name')
            self.fields.pop('can_treat')
            if self.is_bound and 'capture_expires_at' not in self.data:
                self.fields['capture_expires_at'].disabled = True
            if self.is_bound and 'assistant_batch' not in self.data:
                self.fields['assistant_batch'].disabled = True
        else:
            self.fields.pop('capture_expires_at')
            self.fields.pop('assistant_batch')
            self.fields.pop('reason')
        if self.instance.role != HospitalMembership.Role.ASSISTANT and not is_owner:
            self.fields['can_treat'].disabled = True
        if is_self:
            self.fields['active'].disabled = True
        if self.instance.hospital.is_clinic and self.instance.role == HospitalMembership.Role.OWNER:
            self.fields['can_treat'].disabled = True
        if self.instance.hospital.is_clinic and self.instance.role == HospitalMembership.Role.ASSISTANT:
            self.fields.pop('assistant_batch')


class HospitalSettingsForm(forms.ModelForm):
    logo_upload = forms.FileField(label='Hospital logo (PNG or JPEG)', required=False)
    remove_logo = forms.BooleanField(required=False)

    class Meta:
        model = Hospital
        fields = ('name', 'time_zone', 'default_doctor')
        labels = {'default_doctor': 'Default treating doctor'}
        help_texts = {'default_doctor': 'Preselected for assistants and treating administrators.'}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.is_clinic:
            self.fields['default_doctor'].disabled = True
            self.fields['default_doctor'].widget = forms.HiddenInput()
            self.fields['logo_upload'].label = 'Clinic logo (PNG or JPEG)'
        if self.is_bound and 'default_doctor' not in self.data:
            self.fields['default_doctor'].disabled = True
        self.fields['default_doctor'].queryset = self.instance.memberships.filter(
            active=True, user__is_active=True, can_treat=True).select_related('user').order_by(
                'clinical_name', 'user__first_name', 'user__last_name', 'pk')

    def clean_logo_upload(self):
        upload = self.cleaned_data['logo_upload']
        if upload is None:
            return None
        if upload.size > 2 * 1024 * 1024:
            raise forms.ValidationError('Choose a logo smaller than 2 MB.')
        try:
            with Image.open(upload, formats=['PNG', 'JPEG']) as source, BytesIO() as output:
                if source.width * source.height > 4_000_000 or getattr(source, 'n_frames', 1) != 1:
                    raise forms.ValidationError('Choose a single logo no larger than 4 megapixels.')
                image = ImageOps.exif_transpose(source).convert('RGBA')
                image.thumbnail((640, 320))
                background = Image.new('RGB', image.size, 'white')
                background.paste(image, mask=image.getchannel('A'))
                background.save(output, 'JPEG', quality=85)
                return output.getvalue()
        except (OSError, ValueError, Image.DecompressionBombError) as error:
            raise forms.ValidationError('Choose a valid PNG or JPEG logo.') from error

    def clean(self):
        data = super().clean()
        if data.get('remove_logo') and data.get('logo_upload'):
            raise forms.ValidationError('Choose either a replacement logo or removal.')
        return data


class EventForm(forms.ModelForm):
    class Meta:
        model = HospitalEvent
        fields = ('name', 'kind')
        labels = {'name': 'Treatment site name', 'kind': 'Treatment site type'}

    def __init__(self, *args, hospital, **kwargs):
        super().__init__(*args, **kwargs)
        self.hospital = hospital
        self.fields['kind'].choices = [('opd', 'Peripheral OPD'), ('camp', 'Camp site')]

    def clean_name(self):
        name = self.cleaned_data['name'].strip()
        if name.casefold() == self.hospital.central_site_label.casefold():
            raise forms.ValidationError('The default treatment site already exists.')
        if self.hospital.events.filter(name__iexact=name).exclude(pk=self.instance.pk).exists():
            raise forms.ValidationError('A treatment site with this name already exists.')
        return name


class TreatingDoctorChoice(forms.ModelChoiceField):
    def label_from_instance(self, doctor):
        return doctor.clinical_name or doctor.user.get_full_name() or 'Doctor'


class TreatmentCaptureForm(PatientDetailsForm):
    tf_shift = None
    peripheral_opd = None
    treating_doctor = TreatingDoctorChoice(queryset=HospitalMembership.objects.none(), label='Treating doctor')
    treatment_site = forms.ChoiceField(label='Treatment site', widget=forms.RadioSelect,
                                       required=False, initial='')

    def __init__(self, data=None, *, hospital, member=None, original_capture=False):
        doctors = treating_doctors(hospital).select_related('user').order_by(
            'clinical_name', 'user__first_name', 'user__last_name', 'pk')
        default = hospital.default_doctor_id
        if member and member.can_treat and (member.role == HospitalMembership.Role.DOCTOR
                or not doctors.filter(pk=default).exists()):
            default = member.pk
        if default and not doctors.filter(pk=default).exists():
            default = None
        if data is not None:
            data = data.copy()
            if data.get('assignment') and 'treatment_site' not in data:
                data['treatment_site'] = 'unavailable'
            if 'treating_doctor' not in data and default:
                data['treating_doctor'] = default
            if original_capture and 'treatment_site' not in data and data.get('tf_shift') in ('True', 'true', 'on', '1'):
                data['treatment_site'] = 'unavailable'
        super().__init__(data, initial={'treating_doctor': default, 'treatment_site': ''})
        self.fields['treating_doctor'].queryset = doctors
        if hospital.is_clinic:
            self.fields['treating_doctor'].disabled = True
        choices = [('', hospital.central_site_label)]
        choices.extend((str(event.pk), event.name) for event in hospital.events.filter(archived=False).order_by('name'))
        self.fields['treatment_site'].choices = choices
        self.fields['treatment_site'].error_messages['invalid_choice'] = (
            'Select a valid choice. Reload the visit form if the treatment sites have changed.')
        self.fields['patient_id'].help_text = 'Use the clinic-issued case number at every treatment site (up to 6 digits).' if hospital.is_clinic else 'Use the hospital-issued case number at every treatment site (up to 6 digits).'
        self.order_fields(['treating_doctor', 'treatment_site'])


class AnandCaptureForm(TreatmentCaptureForm):
    def __init__(self, data=None, *, hospital, user, member=None):
        super().__init__(data, hospital=hospital, member=member, original_capture=True)


class HospitalCaptureForm(TreatmentCaptureForm):
    def __init__(self, data=None, *, member, original_capture=False):
        super().__init__(data, hospital=member.hospital, member=member, original_capture=original_capture)
        if member.can_treat:
            for field in ('name_of_assistant', 'roll_number', 'academic_year'):
                self.fields.pop(field)
        elif member.hospital.is_clinic:
            for field in ('roll_number', 'academic_year'):
                self.fields.pop(field)


class VisitShareForm(forms.Form):
    grantee = forms.ModelChoiceField(queryset=HospitalMembership.objects.none(), label='Doctor')
    expires_at = forms.DateTimeField(label='Access expires',
        widget=forms.DateTimeInput(attrs={'type': 'datetime-local'}))
    share_scope = forms.ChoiceField(label='Visits to share', required=False, initial='selected',
        choices=[('all', 'All current visits you treat'), ('selected', 'Only selected visits')], widget=forms.RadioSelect)
    visits = forms.TypedMultipleChoiceField(label='Select visits', required=False, coerce=int,
        widget=forms.CheckboxSelectMultiple)

    def __init__(self, *args, actor, visits, opened_visit_id, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['grantee'].queryset = treating_doctors(actor.hospital).exclude(pk=actor.pk).select_related('user')
        self.opened_visit_id = opened_visit_id
        self.fields['visits'].initial = [opened_visit_id]
        self.fields['visits'].choices = [(visit.pk, self.visit_label(visit)) for visit in visits]

    @staticmethod
    def visit_label(visit):
        number = f'Visit {visit.visit_number}' if visit.visit_number is not None else 'Visit'
        date = formats.date_format(timezone.localtime(visit.created_at), 'j M Y, P')
        return f'{number} · {date}' + (f' · {visit.event.name}' if visit.event_id else '')

    def clean(self):
        data = super().clean()
        if data.get('share_scope') == 'selected' and not data.get('visits') and not self.has_error('visits'):
            self.add_error('visits', 'Select at least one visit.')
        if data.get('share_scope') == '' and not data.get('visits'):
            # Accept the previous single-visit form if it was opened before the update.
            data['visits'] = [self.opened_visit_id]
        return data

    def clean_expires_at(self):
        expiry = self.cleaned_data['expires_at']
        if expiry <= timezone.now():
            raise forms.ValidationError('Choose an expiry in the future.')
        return expiry
