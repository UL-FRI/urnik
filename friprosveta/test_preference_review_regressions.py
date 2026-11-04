from importlib import import_module
from types import SimpleNamespace

from django.apps import apps
from django.db import connection
from django.test import TestCase

from friprosveta.activity_time_forms import TeacherActivityTimeForm
from friprosveta.management.commands.django2fet import activity_teacher_time_preferences, l2El, time_constraints_fet
from friprosveta.services.activity_time_preferences import ActivityTimePreferenceIndex
from friprosveta.test_activity_time_preferences import ActivityPreferenceFixtures
from timetable.models import ActivityRealization, TeacherActivityTimePreference, TeacherTimePreference


class PreferenceReviewRegressionTests(ActivityPreferenceFixtures, TestCase):
    def migrate(self):
        module = import_module("timetable.migrations.0032_move_global_time_preferences_to_activities")
        module.move_global_time_preferences(apps, SimpleNamespace(connection=connection))

    def test_a_tuesday_activity_wish_does_not_erase_the_older_monday_hard_block(self):
        TeacherTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher,
            day="MON", start="08:00", duration=2, level="CANT")
        self.preference(day="TUE", start="08:00", weight=.25)
        self.migrate()
        choices = TeacherActivityTimePreference.objects.filter(activity=self.activity, teacher=self.teacher)
        self.assertTrue(choices.filter(day="TUE", level="WANT", weight=.25).exists())
        self.assertEqual(ActivityTimePreferenceIndex(self.timetable).blocked_hours(self.activity.pk, [self.teacher.pk], "MON"), {"08:00", "09:00"})
        self.assertFalse(TeacherTimePreference.objects.exists())

    def test_global_cant_wins_over_overlapping_activity_and_global_wants(self):
        TeacherTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher,
            day="MON", start="08:00", duration=2, level="CANT")
        TeacherTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher,
            day="MON", start="08:00", duration=1, level="WANT")
        self.preference(day="MON", level="WANT")
        self.migrate()
        self.assertEqual(ActivityTimePreferenceIndex(self.timetable).blocked_hours(self.activity.pk, [self.teacher.pk], "MON"), {"08:00", "09:00"})

    def test_saving_another_day_preserves_untouched_weights_and_splits_changed_slots(self):
        self.preference(day="TUE", start="08:00", duration=2, weight=.25)
        form = TeacherActivityTimeForm(data={
            "slot_TUE_1": "WANT", "slot_TUE_2": "WANT", "slot_WED_1": "HATE",
        }, timetable=self.timetable, teacher=self.teacher, activity=self.activity)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, day="TUE", duration=2, weight=.25).exists())
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, day="WED", level="HATE", weight=1).exists())

    def test_editing_one_hour_preserves_the_weight_on_the_rest_of_its_interval(self):
        self.preference(day="TUE", start="08:00", duration=2, weight=.25)
        form = TeacherActivityTimeForm(data={"slot_TUE_1": "HATE", "slot_TUE_2": "WANT"},
            timetable=self.timetable, teacher=self.teacher, activity=self.activity)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, start="08:00", duration=1, weight=1, level="HATE").exists())
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, start="09:00", duration=1, weight=.25, level="WANT").exists())

    def test_followup_migration_merges_retained_sources_and_clears_invalid_lecture_requests(self):
        from timetable.models import TeacherActivityDeliveryPreference

        TeacherTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher,
            day="MON", start="08:00", duration=1, level="CANT")
        self.preference(day="TUE", weight=.25)
        lecture = self.new_activity()
        lecture.type = "P"
        lecture.save(update_fields=["type"])
        invalid = TeacherActivityDeliveryPreference.objects.create(
            timetable=self.timetable, teacher=self.teacher, activity=lecture, online_cycles=1,
        )
        module = import_module("timetable.migrations.0034_repair_preference_merge_and_physical_lectures")
        module.repair_remaining_sources(apps, SimpleNamespace(connection=connection))
        invalid.refresh_from_db()
        self.assertEqual(invalid.online_cycles, 0)
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, day="MON", level="CANT").exists())
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, day="TUE", level="WANT", weight=.25).exists())

    def test_fet_exports_hard_and_soft_choices_only_for_the_taught_realization(self):
        own = ActivityRealization.objects.create(activity=self.activity)
        own.teachers.add(self.teacher)
        colleague = ActivityRealization.objects.create(activity=self.activity)
        colleague.teachers.add(self.other)
        TeacherTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher,
            day="MON", start="08:00", level="CANT")
        self.migrate()
        self.preference(day="TUE", start="08:00", level="WANT")
        self.preference(day="WED", start="08:00", level="HATE")
        constraints = [l2El(item) for item in activity_teacher_time_preferences(self.timetable)]
        self.assertEqual(len(constraints), 3)
        self.assertTrue(all(item.findtext("Activity_Id") == str(own.pk) for item in constraints))
        hard = next(item for item in constraints if item.findtext("Weight_Percentage") == "100")
        slots = {(item.findtext("Preferred_Day"), item.findtext("Preferred_Hour")) for item in hard.findall("Preferred_Time_Slot")}
        self.assertNotIn(("ponedeljek", "08:00"), slots)
        self.assertEqual(len(slots), 74)
        self.assertTrue(all(0 < float(item.findtext("Weight_Percentage")) < 100 for item in constraints if item is not hard))
        exported = time_constraints_fet(self.timetable, self.groupset, 0, {}, {}, [])
        self.assertTrue(exported.findall("ConstraintActivityPreferredTimeSlots"))
