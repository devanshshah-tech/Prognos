from django.db import migrations


def configure_treatment_sites(apps, schema_editor):
    Hospital = apps.get_model('users', 'Hospital')
    Event = apps.get_model('users', 'HospitalEvent')
    Visit = apps.get_model('users', 'Visit')
    Site = apps.get_model('users', 'HospitalSite')
    for site in Site.objects.all():
        if not Event.objects.filter(hospital_id=site.hospital_id, site=site).exists() and not Event.objects.filter(
                hospital_id=site.hospital_id, name__iexact=site.name).exists():
            Event.objects.create(hospital_id=site.hospital_id, site=site, name=site.name, kind='opd')
    for hospital in Hospital.objects.filter(legacy_capture_location='AnandHospital'):
        event = Event.objects.filter(hospital=hospital, name__iexact='Tribhuvandas Foundation').order_by('pk').first()
        if event is None:
            event = Event.objects.create(hospital=hospital, name='Tribhuvandas Foundation', kind='opd')
        Visit.objects.filter(patient__hospital__isnull=True, patient__location='TribhuvandasFoundation',
                             treating_doctor__hospital=hospital, event__isnull=True).update(event=event)


class Migration(migrations.Migration):
    dependencies = [('users', '0012_rename_assistant_role')]
    operations = [migrations.RunPython(configure_treatment_sites, migrations.RunPython.noop)]
