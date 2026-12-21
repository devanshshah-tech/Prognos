from datetime import timedelta

from django.core.management import call_command
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


class AssistantRoleMigrationTests(TransactionTestCase):
    old_version = "0011_configure_original_capture_doctors"
    new_version = "0012_rename_assistant_role"

    def migrate(self, version):
        call_command("migrate", "users", version, interactive=False, verbosity=0)
        return MigrationExecutor(connection).loader.project_state([
            ("users", version),
            ("auth", "0012_alter_user_first_name_max_length"),
            ("contenttypes", "0002_remove_content_type_name"),
        ]).apps

    def test_rename_preserves_records_and_grants_in_both_directions(self):
        self.addCleanup(call_command, "migrate", "users", interactive=False, verbosity=0)
        before = self.migrate(self.old_version)
        user = before.get_model("auth", "User").objects.create(username="synthetic")
        hospital = before.get_model("users", "Hospital").objects.create(name="Synthetic Hospital")
        member_model = before.get_model("users", "HospitalMembership")
        staff = member_model.objects.create(hospital=hospital, user=user, role="intern")
        doctor_user = before.get_model("auth", "User").objects.create(username="synthetic-doctor")
        doctor = member_model.objects.create(hospital=hospital, user=doctor_user, role="doctor", can_treat=True)
        invite = before.get_model("users", "HospitalInvitation").objects.create(
            hospital=hospital, email="invitee@example.test", role="intern",
        )
        event = before.get_model("users", "HospitalEvent").objects.create(
            hospital=hospital, name="Synthetic OPD", kind="opd",
        )
        started = timezone.now()
        expires = started + timedelta(days=14)
        rotation = before.get_model("users", "HospitalAssignment").objects.create(
            event=event, doctor=doctor, intern=staff, starts_at=started, ends_at=expires,
        )
        grant = before.get_model("users", "InternAccess").objects.create(
            email="synthetic@example.test", batch="2026-2027", starts_at=started, expires_at=expires,
            revoked=True, reason="Synthetic reason",
        )
        content_type = before.get_model("contenttypes", "ContentType").objects.get(
            app_label="users", model="internaccess",
        )
        permission = before.get_model("auth", "Permission").objects.get(
            content_type=content_type, codename="change_internaccess",
        )
        group = before.get_model("auth", "Group").objects.create(name="Synthetic reviewer group")
        group.permissions.add(permission)
        doctor_user.user_permissions.add(permission)
        patient = before.get_model("users", "Patient").objects.create(patient_id="000001", hospital=hospital)
        visit = before.get_model("users", "Visit").objects.create(
            patient=patient, submitted_by=user, treating_doctor=doctor, case_year="2026",
            consent_confirmed=True, details={"name_of_intern": "Synthetic name", "diagnosis": "Synthetic reason"},
        )
        photo = before.get_model("users", "Photo").objects.create(
            visit=visit, image="photos/synthetic.jpg", size_bytes=1,
        )
        audit = before.get_model("users", "AuditEvent").objects.create(
            actor=doctor_user, action="account_setup", details={"intern_user_id": user.pk, "reason": "Synthetic reason"},
        )

        for version, role, access_model in (
            (self.new_version, "assistant", "AssistantAccess"),
            (self.old_version, "intern", "InternAccess"),
        ):
            current = self.migrate(version)
            stored_grant = current.get_model("users", access_model).objects.get(pk=grant.pk)
            self.assertEqual(
                (stored_grant.starts_at, stored_grant.expires_at, stored_grant.revoked, stored_grant.batch,
                 stored_grant.email, stored_grant.reason),
                (started, expires, True, "2026-2027", "synthetic@example.test", "Synthetic reason"),
            )
            self.assertEqual(current.get_model("users", "HospitalMembership").objects.get(pk=staff.pk).role, role)
            self.assertEqual(current.get_model("users", "HospitalInvitation").objects.get(pk=invite.pk).role, role)
            stored_rotation = current.get_model("users", "HospitalAssignment").objects.get(pk=rotation.pk)
            self.assertEqual(getattr(stored_rotation, f"{role}_id"), staff.pk)
            self.assertEqual(stored_rotation.doctor_id, doctor.pk)
            stored_type = current.get_model("contenttypes", "ContentType").objects.get(pk=content_type.pk)
            self.assertEqual(stored_type.model, f"{role}access")
            stored_permission = current.get_model("auth", "Permission").objects.get(pk=permission.pk)
            self.assertEqual(stored_permission.codename, f"change_{role}access")
            self.assertEqual(stored_permission.content_type_id, content_type.pk)
            self.assertTrue(current.get_model("auth", "Group").objects.get(pk=group.pk)
                            .permissions.filter(pk=permission.pk).exists())
            self.assertTrue(current.get_model("auth", "User").objects.get(pk=doctor_user.pk)
                            .user_permissions.filter(pk=permission.pk).exists())
            stored_visit = current.get_model("users", "Visit").objects.get(pk=visit.pk)
            self.assertEqual(stored_visit.details, {f"name_of_{role}": "Synthetic name", "diagnosis": "Synthetic reason"})
            self.assertEqual(stored_visit.submitted_by_id, user.pk)
            self.assertEqual(current.get_model("users", "Photo").objects.get(pk=photo.pk).image.name, "photos/synthetic.jpg")
            self.assertEqual(current.get_model("users", "AuditEvent").objects.get(pk=audit.pk).details,
                             {f"{role}_user_id": user.pk, "reason": "Synthetic reason"})

    def test_treatment_site_migration_preserves_legacy_cases_and_assistant_expiry(self):
        latest = "0014_independent_assistant_capture_grant"
        self.addCleanup(call_command, "migrate", "users", interactive=False, verbosity=0)
        before = self.migrate(self.new_version)
        hospital = before.get_model("users", "Hospital").objects.create(
            name="Synthetic Hospital", legacy_capture_location="AnandHospital")
        members = before.get_model("users", "HospitalMembership")
        users = before.get_model("auth", "User")
        doctor = members.objects.create(hospital=hospital, user=users.objects.create(username="synthetic-doctor"),
                                        role="doctor", can_treat=True)
        assistant = members.objects.create(hospital=hospital, user=users.objects.create(username="active-assistant"),
                                           role="assistant")
        expired = members.objects.create(hospital=hospital, user=users.objects.create(username="expired-assistant"),
                                         role="assistant")
        event = before.get_model("users", "HospitalEvent").objects.create(
            hospital=hospital, name="Synthetic Camp", kind="camp")
        before.get_model("users", "HospitalSite").objects.create(hospital=hospital, name="Synthetic Peripheral")
        now = timezone.now()
        assignments = before.get_model("users", "HospitalAssignment")
        end = now + timedelta(days=3)
        assignments.objects.create(event=event, doctor=doctor, assistant=assistant,
                                   starts_at=now-timedelta(days=1), ends_at=end)
        assignments.objects.create(event=event, doctor=doctor, assistant=expired,
                                   starts_at=now-timedelta(days=2), ends_at=now-timedelta(days=1))
        patients = before.get_model("users", "Patient")
        central = patients.objects.create(patient_id="000001", location="AnandHospital")
        foundation = patients.objects.create(patient_id="000001", location="TribhuvandasFoundation")
        visit = before.get_model("users", "Visit").objects.create(patient=foundation, treating_doctor=doctor,
            submitted_by=assistant.user, consent_confirmed=True, case_year="2026", details={})
        after = self.migrate(latest)
        stored = after.get_model("users", "Visit").objects.get(pk=visit.pk)
        self.assertEqual(stored.patient_id, foundation.pk)
        self.assertNotEqual(stored.patient_id, central.pk)
        self.assertEqual(stored.event.name, "Tribhuvandas Foundation")
        self.assertTrue(after.get_model("users", "HospitalEvent").objects.filter(
            hospital_id=hospital.pk, name="Synthetic Peripheral", kind="opd").exists())
        self.assertEqual(stored.treating_doctor_id, doctor.pk)
        memberships = after.get_model("users", "HospitalMembership")
        self.assertEqual(memberships.objects.get(pk=assistant.pk).capture_expires_at, end)
        self.assertLessEqual(memberships.objects.get(pk=expired.pk).capture_expires_at, timezone.now())


    def test_workspace_deletion_migration_preserves_existing_hospitals_and_records(self):
        self.addCleanup(call_command, "migrate", "users", interactive=False, verbosity=0)
        before = self.migrate("0015_assistant_access_batches")
        hospitals = before.get_model("users", "Hospital")
        active = hospitals.objects.create(name="Synthetic active")
        suspended = hospitals.objects.create(name="Synthetic suspended", active=False)
        patient = before.get_model("users", "Patient").objects.create(hospital=suspended, patient_id="000001")
        after = self.migrate("0016_hospital_deleted_at")
        hospitals = after.get_model("users", "Hospital")
        self.assertTrue(hospitals.objects.get(pk=active.pk).active)
        stored = hospitals.objects.get(pk=suspended.pk)
        self.assertFalse(stored.active)
        self.assertIsNone(stored.deleted_at)
        self.assertTrue(after.get_model("users", "Patient").objects.filter(
            pk=patient.pk, hospital_id=suspended.pk).exists())


    def test_individual_workspace_activation_migration_preserves_existing_connections(self):
        self.addCleanup(call_command, "migrate", "users", interactive=False, verbosity=0)
        before = self.migrate("0016_hospital_deleted_at")
        hospitals = before.get_model("users", "Hospital")
        ready = hospitals.objects.create(name="Synthetic ready")
        pending = hospitals.objects.create(name="Synthetic pending")
        user = before.get_model("auth", "User").objects.create(username="synthetic-owner")
        member = before.get_model("users", "HospitalMembership").objects.create(
            hospital=ready, user=user, role="owner", can_treat=True, google_subject="synthetic-subject")
        ready.default_doctor_id = member.pk
        ready.save(update_fields=["default_doctor"])
        drive = before.get_model("users", "HospitalDriveConnection").objects.create(
            hospital=ready, google_subject="synthetic-subject", owner_email="synthetic@example.test",
            root_id="synthetic-root", credential=b"synthetic")
        after = self.migrate("0017_original_drive_and_clinical_activation")
        self.assertTrue(after.get_model("users", "Hospital").objects.get(pk=ready.pk).clinical_enabled)
        self.assertFalse(after.get_model("users", "Hospital").objects.get(pk=pending.pk).clinical_enabled)
        preserved = after.get_model("users", "HospitalDriveConnection").objects.get(pk=drive.pk)
        self.assertEqual(preserved.kind, "workspace")
        self.assertEqual(preserved.root_id, "synthetic-root")
        self.assertEqual(bytes(preserved.credential), b"synthetic")

    def test_workspace_type_defaults_existing_records_to_hospital(self):
        self.addCleanup(call_command, "migrate", "users", interactive=False, verbosity=0)
        before = self.migrate("0017_original_drive_and_clinical_activation")
        hospital = before.get_model("users", "Hospital").objects.create(name="Synthetic existing", clinical_enabled=True)
        patient = before.get_model("users", "Patient").objects.create(hospital=hospital, patient_id="000001")
        after = self.migrate("0018_workspace_type")
        preserved = after.get_model("users", "Hospital").objects.get(pk=hospital.pk)
        self.assertEqual(preserved.workspace_type, "hospital")
        self.assertTrue(preserved.clinical_enabled)
        self.assertTrue(after.get_model("users", "Patient").objects.filter(pk=patient.pk, hospital=preserved).exists())
