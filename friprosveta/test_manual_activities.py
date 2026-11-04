from datetime import date, datetime
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client, TestCase

from friprosveta.management.commands.create_activities import (
    Command as CreateActivitiesCommand,
)
from friprosveta.models import Activity as FriActivity
from friprosveta.models import LectureType, ManualActivity, Subject
from friprosveta.services.manual_activities import apply_manual_activities
from timetable.models import (
    ActivityRealization,
    Allocation,
    ActivitySet,
    Classroom,
    ClassroomNResources,
    ClassroomSet,
    Group,
    GroupSet,
    Location,
    PreferenceSet,
    Resource,
    Teacher,
    Timetable,
)


class ManualActivityTest(TestCase):
    def setUp(self):
        self.location = Location.objects.create(name="FRI")
        classroom_set = ClassroomSet.objects.create(
            slug="manual-rooms", name="Manual rooms", created=date.today()
        )
        self.room = Classroom.objects.create(
            name="Computer room", short_name="PR11", capacity=40, location=self.location
        )
        classroom_set.classrooms.add(self.room)
        self.timetable = Timetable.objects.create(
            slug="manual-tt",
            name="Manual timetable",
            activityset=ActivitySet.objects.create(
                slug="manual-activities", name="Manual activities"
            ),
            groupset=GroupSet.objects.create(
                slug="manual-groups", name="Manual groups", created=datetime.now()
            ),
            preferenceset=PreferenceSet.objects.create(
                slug="manual-prefs", name="Manual preferences"
            ),
            classroomset=classroom_set,
        )
        self.subject = Subject.objects.create(
            code="90066", name="ALUO", short_name="ALUO"
        )
        self.lecture_type = LectureType.objects.create(
            name="Predavanja", short_name="P", duration=3
        )
        self.teacher = Teacher.objects.create(
            user=User.objects.create_user("manual-teacher"), code="MANUAL"
        )
        self.group = Group.objects.create(
            name="Manual group",
            short_name="1_MANUAL",
            size=20,
            groupset=self.timetable.groupset,
        )
        self.computer = Resource.objects.create(name="Računalnik")
        ClassroomNResources.objects.create(
            classroom=self.room, resource=self.computer, n=40
        )

    def create_entry(self, **kwargs):
        entry = ManualActivity.objects.create(
            timetable=self.timetable,
            subject=self.subject,
            lecture_type=self.lecture_type,
            duration=3,
            **kwargs,
        )
        entry.teachers.add(self.teacher)
        entry.groups.add(self.group)
        entry.locations.add(self.location)
        entry.requirements.add(self.computer)
        return entry

    def test_apply_creates_and_reapplies_manual_activity_and_fixed_allocation(self):
        entry = self.create_entry(fixed_day="TUE", fixed_start="17:00", fixed_room=self.room)

        apply_manual_activities(self.timetable)
        apply_manual_activities(self.timetable)

        activity = self.subject.activities.get(
            activityset=self.timetable.activityset, lecture_type=self.lecture_type
        )
        realization = activity.realizations.get()
        allocation = realization.allocations.get(timetable=self.timetable)
        self.assertEqual(activity.duration, 3)
        self.assertEqual(activity.short_name, "ALUO_P")
        self.assertEqual(list(activity.teachers.all()), [self.teacher])
        self.assertEqual(list(activity.requirements.all()), [self.computer])
        self.assertEqual(allocation.day, "TUE")
        self.assertEqual(allocation.start, "17:00")
        self.assertEqual(allocation.classroom, self.room)
        entry.refresh_from_db()
        self.assertEqual(entry.activity_id, activity.pk)
        self.assertEqual(entry.solver_constraint.constraint_type, "FIXEDPLACEMENT")
        self.assertEqual(list(entry.solver_constraint.realizations.all()), [realization])
        self.assertEqual(activity.realizations.count(), 1)

    def test_short_name_uses_subject_code_when_abbreviation_is_empty(self):
        self.subject.short_name = ""
        self.subject.save(update_fields=("short_name",))
        self.create_entry(fixed_day="TUE", fixed_start="17:00", fixed_room=self.room)

        apply_manual_activities(self.timetable)

        self.assertEqual(
            self.subject.activities.get(activityset=self.timetable.activityset).short_name,
            "90066_P",
        )

    def test_disabled_entry_is_not_applied(self):
        self.create_entry(enabled=False)

        apply_manual_activities(self.timetable)

        self.assertFalse(
            self.subject.activities.filter(activityset=self.timetable.activityset).exists()
        )

    def test_manual_activity_ui_requires_superuser_and_saves_entry(self):
        client = Client()
        url = "/solver/{}/manual-activities/new/".format(self.timetable.slug)
        self.assertEqual(client.get(url).status_code, 302)

        client.force_login(User.objects.create_user("operator", is_superuser=True))
        response = client.post(
            url,
            {
                "subject": self.subject.pk,
                "lecture_type": self.lecture_type.pk,
                "duration": 3,
                "enabled": "on",
                "teachers": [self.teacher.pk],
                "groups": [self.group.pk],
                "locations": [self.location.pk],
                "requirements": [self.computer.pk],
                "required_rooms": [self.room.pk],
                "fixed_day": "TUE",
                "fixed_start": "17:00",
                "fixed_room": self.room.pk,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(ManualActivity.objects.count(), 1)
        self.assertTrue(
            self.subject.activities.filter(activityset=self.timetable.activityset).exists()
        )

    def test_two_tutorial_meetings_keep_independent_settings(self):
        tutorial = LectureType.objects.create(name="Tutorske vaje", short_name="TUT", duration=2)
        client = Client()
        client.force_login(User.objects.create_user("tutorial-operator", is_superuser=True))
        url = "/solver/{}/manual-activities/new/".format(self.timetable.slug)
        common = {
            "subject": self.subject.pk, "lecture_type": tutorial.pk, "duration": 2,
            "enabled": "on", "teachers": [self.teacher.pk], "groups": [self.group.pk],
            "locations": [self.location.pk], "requirements": [self.computer.pk],
        }
        first = client.post(url, {
            **common, "name": "Tutorial A", "fixed_day": "TUE", "fixed_start": "17:00",
            "fixed_room": self.room.pk,
        })
        self.assertEqual(first.status_code, 302)
        second = client.post(url, {
            **common, "name": "Tutorial B", "fixed_day": "WED", "fixed_start": "17:00",
            "fixed_room": self.room.pk,
        })
        self.assertEqual(second.status_code, 302, getattr(second, "context", None) and second.context["form"].errors)
        entries = list(ManualActivity.objects.filter(timetable=self.timetable, subject=self.subject,
                                                     lecture_type=tutorial).order_by("pk"))
        self.assertEqual(len(entries), 2)
        self.assertNotEqual(entries[0].activity_id, entries[1].activity_id)
        self.assertEqual([entry.activity.short_name for entry in entries],
                         ["ALUO_TUT", "ALUO_TUT_{}".format(entries[1].pk)])
        for entry, name, day in zip(entries, ("Tutorial A", "Tutorial B"), ("TUE", "WED")):
            activity = entry.activity
            allocation = activity.realizations.get().allocations.get(timetable=self.timetable)
            self.assertEqual((activity.name, allocation.day, allocation.start), (name, day, "17:00"))
            self.assertEqual(list(activity.groups.values_list("pk", flat=True)), [self.group.pk])
        apply_manual_activities(self.timetable)
        entries[0].activity.refresh_from_db()
        self.assertEqual(entries[0].activity.name, "Tutorial A")
        self.assertEqual(entries[0].activity.realizations.get().allocations.get(timetable=self.timetable).day, "TUE")
        edit = client.post("/solver/{}/manual-activities/{}/edit/".format(self.timetable.slug, entries[1].pk), {
            **common, "name": "Tutorial B edited", "fixed_day": "THU", "fixed_start": "17:00",
            "fixed_room": self.room.pk,
        })
        self.assertEqual(edit.status_code, 302)
        entries[0].activity.refresh_from_db()
        entries[1].activity.refresh_from_db()
        self.assertEqual(entries[0].activity.name, "Tutorial A")
        self.assertEqual(entries[0].activity.realizations.get().allocations.get(timetable=self.timetable).day, "TUE")
        self.assertEqual(entries[1].activity.name, "Tutorial B edited")
        self.assertEqual(entries[1].activity.realizations.get().allocations.get(timetable=self.timetable).day, "THU")

    def test_duplicate_manual_activity_prefills_settings_but_not_placement(self):
        original = self.create_entry(name="Tutorial A", fixed_day="TUE", fixed_start="17:00",
                                     fixed_room=self.room)
        apply_manual_activities(self.timetable)
        client = Client()
        client.force_login(User.objects.create_user("copy-operator", is_superuser=True))
        url = "/solver/{}/manual-activities/new/".format(self.timetable.slug)
        response = client.get(url + "?copy={}".format(original.pk))
        self.assertEqual(response.status_code, 200)
        form = response.context["form"]
        self.assertEqual(form["subject"].value(), self.subject.pk)
        self.assertEqual(form["groups"].value(), [self.group.pk])
        self.assertEqual(form["teachers"].value(), [self.teacher.pk])
        self.assertIsNone(form["fixed_day"].value())
        self.assertIsNone(form["fixed_room"].value())

        list_page = client.get("/solver/{}/manual-activities/".format(self.timetable.slug))
        self.assertContains(list_page, "Tutorial A")
        self.assertContains(list_page, "?copy={}".format(original.pk))

    def test_duplicate_manual_activity_rejects_invalid_source_ids(self):
        original = self.create_entry(name="Original session")
        client = Client()
        client.force_login(User.objects.create_user("invalid-copy-operator", is_superuser=True))
        url = "/solver/{}/manual-activities/new/".format(self.timetable.slug)
        before = list(ManualActivity.objects.order_by("pk").values())
        for source_id in ("abc", "", "1.5", "0", "-1", str(original.pk + 1), str(2 ** 100), "9" * 5000):
            with self.subTest(source_id=source_id):
                self.assertEqual(client.get(url, {"copy": source_id}).status_code, 404)
        self.assertEqual(list(ManualActivity.objects.order_by("pk").values()), before)

    def test_duplicate_manual_activity_cannot_copy_another_timetable_entry(self):
        original = self.create_entry(name="Other timetable session")
        other_timetable = Timetable.objects.create(slug="other-manual-tt", name="Other manual timetable")
        original.timetable = other_timetable
        original.save(update_fields=["timetable"])
        client = Client()
        client.force_login(User.objects.create_user("scoped-copy-operator", is_superuser=True))
        url = "/solver/{}/manual-activities/new/".format(self.timetable.slug)
        self.assertEqual(client.get(url, {"copy": original.pk}).status_code, 404)
        original.refresh_from_db()
        self.assertEqual(original.timetable_id, other_timetable.pk)
        self.assertEqual(ManualActivity.objects.count(), 1)

    def test_adding_another_entry_does_not_reapply_unrelated_manual_activities(self):
        first = self.create_entry(name="First session", fixed_day="TUE", fixed_start="17:00",
                                  fixed_room=self.room)
        apply_manual_activities(self.timetable)
        first.refresh_from_db()
        additional_group = Group.objects.create(
            groupset=self.timetable.groupset, name="Added later", short_name="1_LATER", size=1,
        )
        first.activity.groups.add(additional_group)
        first.activity.realizations.get().groups.add(additional_group)

        another_subject = Subject.objects.create(code="90067", name="Another tutorial")
        client = Client()
        client.force_login(User.objects.create_user("second-operator", is_superuser=True))
        response = client.post("/solver/{}/manual-activities/new/".format(self.timetable.slug), {
            "subject": another_subject.pk, "lecture_type": self.lecture_type.pk,
            "duration": 3, "enabled": "on", "teachers": [self.teacher.pk],
            "groups": [self.group.pk], "locations": [self.location.pk],
            "fixed_day": "WED", "fixed_start": "17:00", "fixed_room": self.room.pk,
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(first.activity.groups.filter(pk=additional_group.pk).exists())
        self.assertTrue(first.activity.realizations.get().groups.filter(pk=additional_group.pk).exists())
        self.assertEqual(first.activity.realizations.get().allocations.get(timetable=self.timetable).day, "TUE")

    def test_removing_entry_also_removes_generated_solver_constraint(self):
        entry = self.create_entry(
            fixed_day="TUE", fixed_start="17:00", fixed_room=self.room
        )
        apply_manual_activities(self.timetable)
        entry.refresh_from_db()
        constraint_id = entry.solver_constraint_id
        client = Client()
        client.force_login(
            User.objects.create_user("removing-operator", is_superuser=True)
        )

        response = client.post(
            "/solver/{}/manual-activities/".format(self.timetable.slug),
            {"entry": entry.pk},
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(ManualActivity.objects.filter(pk=entry.pk).exists())
        self.assertFalse(
            self.timetable.solver_constraints.filter(pk=constraint_id).exists()
        )

    def test_post_generation_placement_does_not_change_existing_activity(self):
        generated = FriActivity.objects.create(
            activityset=self.timetable.activityset,
            subject=self.subject,
            lecture_type=self.lecture_type,
            name="Generated lecture",
            short_name="ALUO_P",
            type="P",
            duration=3,
        )
        realization = ActivityRealization.objects.create(activity=generated)
        previous = Allocation.objects.create(
            timetable=self.timetable,
            activityRealization=realization,
            classroom=self.room,
            day="MON",
            start="08:00",
        )
        client = Client()
        client.force_login(
            User.objects.create_user("post-generation-operator", is_superuser=True)
        )

        response = client.post(
            "/solver/{}/manual-activities/new/".format(self.timetable.slug),
            {
                "subject": self.subject.pk,
                "lecture_type": self.lecture_type.pk,
                "name": "Post-generation exception",
                "duration": 2,
                "enabled": "on",
                "teachers": [self.teacher.pk],
                "groups": [self.group.pk],
                "locations": [self.location.pk],
                "requirements": [self.computer.pk],
                "fixed_day": "TUE",
                "fixed_start": "17:00",
                "fixed_room": self.room.pk,
            },
        )

        self.assertEqual(response.status_code, 302)
        generated.refresh_from_db()
        previous.refresh_from_db()
        self.assertEqual((generated.name, generated.duration), ("Generated lecture", 3))
        self.assertEqual((previous.day, previous.start), ("MON", "08:00"))
        manual = FriActivity.objects.exclude(pk=generated.pk).get(
            activityset=self.timetable.activityset,
            subject=self.subject,
            lecture_type=self.lecture_type,
        )
        self.assertEqual(
            manual.realizations.get().allocations.get(timetable=self.timetable).day,
            "TUE",
        )
        self.assertEqual(manual.short_name, "ALUO_P")
        self.assertEqual(ManualActivity.objects.get(timetable=self.timetable).activity_id, manual.pk)

        response = client.post(
            "/solver/{}/manual-activities/".format(self.timetable.slug),
            {"entry": ManualActivity.objects.get(timetable=self.timetable).pk},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(FriActivity.objects.filter(pk=manual.pk).exists())
        previous.refresh_from_db()
        self.assertEqual((previous.day, previous.start), ("MON", "08:00"))

    def test_edit_and_remove_post_generation_manual_allocation(self):
        entry = self.create_entry(
            fixed_day="TUE", fixed_start="17:00", fixed_room=self.room
        )
        apply_manual_activities(self.timetable)
        activity = FriActivity.objects.get(
            activityset=self.timetable.activityset,
            subject=self.subject,
            lecture_type=self.lecture_type,
        )
        client = Client()
        client.force_login(
            User.objects.create_user("post-edit-operator", is_superuser=True)
        )

        response = client.post(
            "/solver/{}/manual-activities/{}/edit/".format(self.timetable.slug, entry.pk),
            {
                "subject": self.subject.pk,
                "lecture_type": self.lecture_type.pk,
                "duration": 3,
                "enabled": "on",
                "teachers": [self.teacher.pk],
                "groups": [self.group.pk],
                "locations": [self.location.pk],
                "fixed_day": "FRI",
                "fixed_start": "08:00",
                "fixed_room": self.room.pk,
            },
        )

        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            activity.realizations.get().allocations.get(timetable=self.timetable).day,
            "FRI",
        )
        response = client.post(
            "/solver/{}/manual-activities/".format(self.timetable.slug),
            {"entry": entry.pk},
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(FriActivity.objects.filter(pk=activity.pk).exists())
        self.assertFalse(Allocation.objects.filter(timetable=self.timetable).exists())

    def test_disabling_and_clearing_fixed_placement_remove_only_manual_allocation(self):
        entry = self.create_entry(
            fixed_day="TUE", fixed_start="17:00", fixed_room=self.room
        )
        apply_manual_activities(self.timetable)
        entry.refresh_from_db()
        constraint = entry.solver_constraint

        entry.fixed_day = ""
        entry.fixed_start = ""
        entry.fixed_room = None
        entry.save(update_fields=("fixed_day", "fixed_start", "fixed_room"))
        apply_manual_activities(self.timetable)

        self.assertFalse(Allocation.objects.filter(timetable=self.timetable).exists())
        constraint.refresh_from_db()
        self.assertFalse(constraint.active)
        self.assertEqual(
            FriActivity.objects.filter(activityset=self.timetable.activityset).count(), 1
        )

        entry.enabled = False
        entry.save(update_fields=("enabled",))
        apply_manual_activities(self.timetable)

        self.assertFalse(
            FriActivity.objects.filter(activityset=self.timetable.activityset).exists()
        )
        entry.refresh_from_db()
        self.assertIsNone(entry.activity_id)

    def test_reapplying_unplaced_entry_preserves_solver_allocation(self):
        entry = self.create_entry()
        apply_manual_activities(self.timetable)
        activity = FriActivity.objects.get(
            activityset=self.timetable.activityset,
            subject=self.subject,
            lecture_type=self.lecture_type,
        )
        allocation = Allocation.objects.create(
            timetable=self.timetable,
            activityRealization=activity.realizations.get(),
            classroom=self.room,
            day="MON",
            start="08:00",
        )

        apply_manual_activities(self.timetable)

        self.assertTrue(Allocation.objects.filter(pk=allocation.pk).exists())
        self.assertIsNone(entry.solver_constraint_id)

    @patch("friprosveta.management.commands.create_activities.Studij")
    @patch("friprosveta.management.commands.create_activities.Najave")
    def test_studis_sync_does_not_replace_manual_activity(self, najave, studij):
        entry = self.create_entry(
            fixed_day="TUE", fixed_start="17:00", fixed_room=self.room
        )
        apply_manual_activities(self.timetable)
        manual = self.subject.activities.get(activityset=self.timetable.activityset)
        najave.return_value.get_predmeti_cikli.return_value = [
            {
                "predmet_sifra": self.subject.code,
                "predmet_id": 123,
                "izvajanje_id": 456,
                "izvajalci": [
                    {"tip_izvajanja": {"id": 1}, "delavec_sifra": self.teacher.code}
                ],
            }
        ]
        studij.return_value.get_izvajanja.return_value = [
            {
                "semester": 1,
                "idpredmet": 123,
                "id": "subject-456",
                "izvaja_partnerska_institucija": False,
                "st_ur_predavanj": 45,
                "st_ur_seminarja": None,
            }
        ]

        with patch(
            "friprosveta.management.commands.create_activities.LectureType.objects.get",
            return_value=self.lecture_type,
        ):
            CreateActivitiesCommand().sync_activities_with_fri_najave(
                self.timetable, {"id": 1}, 2026, self.location, None
            )

        manual.refresh_from_db()
        self.assertEqual(manual.short_name, "ALUO_P")
        self.assertEqual(ManualActivity.objects.get(pk=entry.pk).activity_id, manual.pk)
        self.assertEqual(
            manual.realizations.get().allocations.get(timetable=self.timetable).day,
            "TUE",
        )
        self.assertEqual(
            self.subject.activities.filter(activityset=self.timetable.activityset).count(),
            2,
        )

    def test_existing_manual_marker_is_migrated_without_moving_allocation(self):
        entry = self.create_entry(fixed_day="TUE", fixed_start="17:00", fixed_room=self.room)
        legacy = FriActivity.objects.create(
            activityset=self.timetable.activityset,
            subject=self.subject,
            lecture_type=self.lecture_type,
            name=self.subject.name,
            short_name="MANUAL_{}".format(entry.pk),
            type="P",
            duration=3,
        )
        realization = ActivityRealization.objects.create(activity=legacy)
        allocation = Allocation.objects.create(
            timetable=self.timetable,
            activityRealization=realization,
            classroom=self.room,
            day="TUE",
            start="17:00",
        )

        migration = import_module("friprosveta.migrations.0016_manualactivity_activity")
        migration.link_existing_manual_activities(
            apps, SimpleNamespace(connection=connection)
        )

        entry.refresh_from_db()
        legacy.refresh_from_db()
        allocation.refresh_from_db()
        self.assertEqual(entry.activity_id, legacy.pk)
        self.assertEqual(legacy.short_name, "ALUO_P")
        self.assertEqual((allocation.day, allocation.start), ("TUE", "17:00"))

        apply_manual_activities(self.timetable)
        self.assertEqual(
            self.subject.activities.filter(activityset=self.timetable.activityset).count(),
            1,
        )
        self.assertTrue(Allocation.objects.filter(pk=allocation.pk).exists())
