from django import forms
import datetime
import re
import uuid
from django.utils.safestring import mark_safe
from .case_numbers import LOCATION_CHOICES, normalize_case_number
from .models import AssistantAccess, current_assistant_batch, validate_assistant_batch

current_date = datetime.datetime.now()
current_month = current_date.month

if current_month <= 3:  # January to March
    current_year = current_date.year - 1
else:  # April to December
    current_year = current_date.year

academic_year_choices = [(f"{year}-{year + 1}", f"{year}-{year + 1}") for year in range(current_year - 5, current_year + 6)]
default_academic_year = f"{current_year}-{current_year + 1}"

class DoctorSearchForm(forms.Form):
    patient_id = forms.CharField(label='UHID / Case No.', max_length=100, required=False)
    location = forms.ChoiceField(label='Location', choices=[('', 'Both locations')] + LOCATION_CHOICES, required=False, widget=forms.HiddenInput())
    name_of_patient = forms.CharField(label='Patient name', max_length=200, required=False)
    opd_number = forms.CharField(label='Aadhar/ABHA ID', max_length=100, required=False)
    case_year = forms.CharField(label='Case year', max_length=100, required=False)
    diagnosis = forms.CharField(max_length=200, required=False)

    def clean_patient_id(self):
        return normalize_case_number(self.cleaned_data['patient_id'])

    def clean(self):
        cleaned = super().clean()
        if not any(cleaned.values()):
            raise forms.ValidationError('Enter at least one search field.')
        return cleaned

class PatientDetailsForm(forms.Form):
    submission_id = forms.UUIDField(widget=forms.HiddenInput, initial=uuid.uuid4)
    patient_id = forms.CharField(label='UHID / Case No.', max_length=6,
        widget=forms.TextInput(attrs={'inputmode': 'numeric', 'pattern': '[0-9]{1,6}'}),
        help_text='Enter up to 6 digits. For example, 2413 is saved as 002413.')
    opd_number = forms.CharField(label='Aadhar/ABHA ID', max_length=100, required=False)
    case_year = forms.CharField(label='Case Year', max_length=100)
    previous_opd_number = forms.CharField(label='Previous UHID / Case No.', max_length=100, required=False)
    previous_case_year = forms.CharField(label='Previous Case Year', max_length=100, required=False)
    name_of_patient = forms.CharField(label='Name of Patient', max_length=200)
    age = forms.IntegerField(label='Age', min_value=0, max_value=130)
    gender = forms.ChoiceField(label='Gender', choices=[('M', 'Male'), ('F', 'Female'), ('O', 'Other')])
    diagnosis = forms.CharField(label='Visit reason / diagnosis', max_length=200)
    peripheral_opd = forms.CharField(label='Peripheral OPD Name', required=False)
    name_of_assistant = forms.CharField(label='Name of Assistant', max_length=200)
    academic_year = forms.ChoiceField(label="Academic Year", choices=academic_year_choices, initial=default_academic_year, required=False)
    roll_number = forms.CharField(label='Roll Number', max_length=100)
    consent_confirmed = forms.BooleanField(label='I have obtained the patient’s consent for clinical photographs and storage.')
    tf_shift = forms.BooleanField(label='This visit is at Tribhuvandas Foundation', required=False,
        help_text='Leave unticked for Anand Hospital.')

    def clean_patient_id(self):
        return normalize_case_number(self.cleaned_data['patient_id'], strict=True)

    def clean_previous_opd_number(self):
        value = self.cleaned_data['previous_opd_number']
        return normalize_case_number(value, strict=True) if value else ''

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # A capture page opened before the terminology release can still be submitted.
        assistant_field = self.add_prefix('name_of_assistant')
        old_field = self.add_prefix('name_of_intern')
        if 'name_of_assistant' in self.fields and assistant_field not in self.data and old_field in self.data:
            self.data = self.data.copy()
            self.data[assistant_field] = self.data[old_field]
        for field_name, field in self.fields.items():
            if field.required:
                field.label = mark_safe(f"{field.label} <span class='required-marker'>*</span>")


class ComparisonLookupForm(forms.Form):
    patient_id = forms.CharField(label='UHID / Case No.', max_length=100)
    location = forms.ChoiceField(label='Location', choices=LOCATION_CHOICES)

    def clean_patient_id(self):
        return normalize_case_number(self.cleaned_data['patient_id'])


class HospitalDoctorSearchForm(DoctorSearchForm):
    location = None


class HospitalComparisonForm(ComparisonLookupForm):
    location = None


class RecentVisitsForm(forms.Form):
    start_date = forms.DateField(label='From', widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))
    end_date = forms.DateField(label='Through', widget=forms.DateInput(attrs={'type': 'date'}, format='%Y-%m-%d'))

    def clean(self):
        cleaned = super().clean()
        start, end = cleaned.get('start_date'), cleaned.get('end_date')
        if start and end and start > end:
            raise forms.ValidationError('The end date must be on or after the start date.')
        if end == datetime.date.max:
            self.add_error('end_date', 'Choose an earlier end date.')
        return cleaned


class AccessForm(forms.ModelForm):
    class Meta:
        model = AssistantAccess
        fields = '__all__'

    def clean_reason(self):
        reason = self.cleaned_data['reason'].strip()
        if not reason:
            raise forms.ValidationError('Record the reason for this access decision.')
        return reason


class SemesterInviteForm(forms.Form):
    batch = forms.CharField(max_length=9, initial=current_assistant_batch, validators=[validate_assistant_batch],
        help_text="Consecutive batch years, for example 2026-2027. This label does not change grant dates.")
    emails = forms.CharField(widget=forms.Textarea, help_text='Paste an Excel email column. Line breaks, tabs, spaces, commas and semicolons are accepted; up to 500 unique addresses.')
    reason = forms.CharField(widget=forms.Textarea, max_length=2000)

    def clean_emails(self):
        validator = forms.EmailField()
        emails = []
        invalid_lines = []
        for number, line in enumerate(self.cleaned_data['emails'].splitlines(), start=1):
            for token in re.split(r'[\s,;]+', line.strip()):
                if not token:
                    continue
                try:
                    email = validator.clean(token).lower()
                except forms.ValidationError:
                    invalid_lines.append(number)
                    continue
                if email not in emails:
                    emails.append(email)
        if invalid_lines:
            lines = ', '.join(str(number) for number in sorted(set(invalid_lines)))
            raise forms.ValidationError(
                f'Check line(s) {lines}: paste email addresses only, without column headings or names. '
                'No invitations have been added. Correct these lines and submit again.')
        if not 1 <= len(emails) <= 500:
            raise forms.ValidationError('Enter between 1 and 500 unique email addresses.')
        return emails
