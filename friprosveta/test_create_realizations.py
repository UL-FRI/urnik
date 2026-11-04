from datetime import datetime
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from frinajave.models import TeacherSubjectCycles
from friprosveta.models import Activity, ActivityRealization, ExerciseCycleMetadata, LectureType, ManualActivity, Subject
from timetable.models import ActivitySet, Allocation, Group, GroupSet, Teacher, Timetable, TimetableSet


@override_settings(LANGUAGE_CODE="en")
class CreateRealizationsTests(TestCase):
    def setUp(self):
        self.activityset = ActivitySet.objects.create(name="Summer", slug="summer")
        self.groupset = GroupSet.objects.create(name="Summer", slug="summer", created=datetime.now())
        self.timetable = Timetable.objects.create(
            name="Summer", slug="summer", activityset=self.activityset, groupset=self.groupset,
        )
        self.timetable_set = TimetableSet.objects.create(name="Summer", slug="summer")
        self.timetable_set.timetables.add(self.timetable)
        self.subject = Subject.objects.create(code="63280", name="Algorithms and data structures 2")
        self.lecture_type = LectureType.objects.create(name="Lab", short_name="LV", duration=2)
        self.activity = self._activity(self.activityset)
        self.teachers = [
            Teacher.objects.create(code=f"LAB{i}", user=User.objects.create_user(f"lab-teacher-{i}"))
            for i in range(2)
        ]

    def _activity(self, activityset, *, kind="LV", subject=None):
        lecture_type, _created = LectureType.objects.get_or_create(
            short_name=kind, defaults={"name": kind, "duration": 2},
        )
        return Activity.objects.create(
            name="Algorithms " + kind, short_name="APS2_" + kind, type=kind, duration=2,
            subject=subject or self.subject, lecture_type=lecture_type, activityset=activityset,
        )

    def _group(self, name, size, groupset=None):
        return Group.objects.create(
            name=name, short_name=name, size=size, groupset=groupset or self.groupset,
        )

    def _historical_realization(self, size, teachers):
        activityset = ActivitySet.objects.create(name="Previous", slug="previous")
        groupset = GroupSet.objects.create(name="Previous", slug="previous", created=datetime.now())
        timetable = Timetable.objects.create(
            name="Previous", slug="previous", activityset=activityset, groupset=groupset,
        )
        realization = ActivityRealization.objects.create(activity=self._activity(activityset))
        realization.teachers.add(*teachers)
        realization.groups.add(self._group("PREVIOUS_LV", size, groupset))
        allocation = Allocation.objects.create(
            timetable=timetable, activityRealization=realization, day="MON", start="08:00",
        )
        return realization, allocation

    def _cycles(self, teacher, cycles, *, style=1, activity=None, timetable_set=None):
        activity = activity or self.activity
        TeacherSubjectCycles.objects.create(
            teacher_code=teacher if isinstance(teacher, str) else teacher.code,
            subject_code=activity.subject.code,
            timetable_set=timetable_set or self.timetable_set, lecture_type=activity.lecture_type_id,
            instruction_type=style, cycles=cycles,
        )

    def _run_command(self, *options):
        self.output, self.errors = StringIO(), StringIO()
        call_command(
            "create_realizations", self.timetable.slug, self.timetable_set.slug, *options,
            stdout=self.output, stderr=self.errors,
        )

    def test_teaching_style_uses_group_size_before_students_are_assigned(self):
        cases = (
            (23, 1, "MAJHNE"),
            (24, 1, "DEMONSTRATOR"),
            (24, 2, "ASISTENTA"),
            (23, 2, "DRUGO"),
        )
        for index, (size, teacher_count, expected) in enumerate(cases):
            with self.subTest(size=size, teachers=teacher_count):
                realization = ActivityRealization.objects.create(activity=self.activity)
                realization.groups.add(self._group(f"GROUP_{index}", size))
                realization.teachers.add(*self.teachers[:teacher_count])

                self.assertFalse(realization.students.exists())
                self.assertEqual(realization.tip_skupin[0], expected)

    def test_teaching_style_uses_intended_size_without_group_sizes(self):
        realization = ActivityRealization.objects.create(activity=self.activity, intended_size=30)
        realization.teachers.add(*self.teachers)
        realization.groups.add(self._group("UNKNOWN_SIZE", None))

        self.assertEqual(realization.tip_skupin[0], "ASISTENTA")

    def test_announced_single_teacher_style_ignores_historical_large_labs_and_group_sizes(self):
        previous, allocation = self._historical_realization(30, self.teachers)
        group = self._group("CURRENT", 100)
        self.activity.groups.add(group)
        self._cycles(self.teachers[0], 2)

        self._run_command()

        realizations = list(self.activity.realizations.all())
        self.assertEqual(len(realizations), 2)
        for realization in realizations:
            self.assertEqual(list(realization.teachers.all()), self.teachers[:1])
            self.assertEqual(realization.intended_size, 18)
            self.assertFalse(realization.groups.exists())
            self.assertEqual(realization.cycle_metadata.instruction_type, 1)
        self.assertEqual(list(self.activity.groups.all()), [group])
        self.assertTrue(Allocation.objects.filter(pk=allocation.pk, activityRealization=previous).exists())
        self.assertEqual(set(previous.teachers.all()), set(self.teachers))
        self.assertIn("2 created", self.output.getvalue())
        self.assertIn("Prepare groups", self.output.getvalue())

    def test_rerun_preserves_existing_realizations_allocations_groups_and_teachers(self):
        existing = ActivityRealization.objects.create(activity=self.activity, intended_size=23)
        group = self._group("EXISTING", 23)
        existing.groups.add(group)
        existing.teachers.add(self.teachers[1])
        allocation = Allocation.objects.create(
            timetable=self.timetable, activityRealization=existing, day="TUE", start="10:00",
        )
        self._cycles(self.teachers[0], 2)

        self._run_command()

        self.assertEqual(list(self.activity.realizations.values_list("pk", flat=True)), [existing.pk])
        self.assertEqual(list(existing.groups.all()), [group])
        self.assertEqual(list(existing.teachers.all()), self.teachers[1:])
        allocation.refresh_from_db()
        self.assertEqual((allocation.day, allocation.start), ("TUE", "10:00"))
        self.assertIn("realizations already exist", self.output.getvalue())

    def test_all_announced_lab_styles_work_before_any_groups_exist(self):
        self._cycles(self.teachers[0], 2)
        for teacher in self.teachers:
            self._cycles(teacher, 1, style=2)
        self._cycles(self.teachers[1], 1, style=3)

        self._run_command()

        realizations = list(self.activity.realizations.order_by("pk"))
        self.assertEqual([r.intended_size for r in realizations], [18, 18, 30, 30])
        self.assertEqual([r.teachers.count() for r in realizations], [1, 1, 2, 1])
        self.assertEqual([r.cycle_metadata.instruction_type for r in realizations], [1, 1, 2, 3])
        for realization in realizations:
            self.assertFalse(realization.groups.exists())
        self.assertEqual(set(self.activity.teachers.all()), set(self.teachers))

    def test_fractional_billing_rows_share_a_cycle_and_record_exact_credits(self):
        self._cycles(self.teachers[0], Decimal(".1"))
        self._cycles(self.teachers[0], Decimal(".1"))
        self._cycles(self.teachers[1], Decimal(".3"))

        self._run_command()

        realization = self.activity.realizations.get()
        shares = {tid: Decimal(amount) for tid, amount in realization.cycle_metadata.shares.items()}
        self.assertEqual(shares, {str(self.teachers[0].pk): Decimal(".4"),
                                  str(self.teachers[1].pk): Decimal(".6")})
        self.assertEqual(set(realization.teachers.all()), set(self.teachers))
        self.assertEqual(realization.intended_size, 18)

    def test_two_assistant_fractional_total_rounds_per_course_not_per_teacher(self):
        self._cycles(self.teachers[0], Decimal("1.5"), style=2)
        self._cycles(self.teachers[1], 1, style=2)

        self._run_command()

        self.assertEqual(self.activity.realizations.count(), 2)
        for realization in self.activity.realizations.all():
            self.assertEqual(set(realization.teachers.all()), set(self.teachers))
            self.assertEqual(realization.intended_size, 30)
            self.assertEqual(realization.cycle_metadata.shares, {str(t.pk): "1" for t in self.teachers})

    def test_group_assignment_remains_a_separate_step_and_survives_reruns(self):
        group = self._group("1_BUN-RI_LV_01", 18)
        self.activity.groups.add(group)
        self._cycles(self.teachers[0], 1)

        self._run_command()
        realization = ActivityRealization.objects.get(activity=self.activity)
        self.assertFalse(realization.groups.exists())
        realization.assign_groups()
        self._run_command()

        self.assertEqual(list(realization.groups.all()), [group])
        self.assertEqual(self.activity.realizations.get().pk, realization.pk)

    def test_lecture_shares_and_auditory_exercises_use_their_own_najave(self):
        lecture = self._activity(self.activityset, kind="P")
        auditory = self._activity(self.activityset, kind="AV")
        for teacher in self.teachers:
            self._cycles(teacher, Decimal(".5"), activity=lecture)
        self._cycles(self.teachers[1], 2, activity=auditory)

        self._run_command()

        realization = lecture.realizations.get()
        self.assertEqual(set(realization.teachers.all()), set(self.teachers))
        self.assertEqual(realization.intended_size, 0)
        self.assertEqual(auditory.realizations.count(), 2)
        for realization in auditory.realizations.all():
            self.assertEqual(list(realization.teachers.all()), self.teachers[1:])
            self.assertEqual(realization.intended_size, 30)
        self.assertFalse(self.activity.realizations.exists())

    def test_only_selected_timetable_set_cycles_are_used(self):
        other_set = TimetableSet.objects.create(name="Other", slug="other")
        self._cycles(self.teachers[0], 1)
        self._cycles(self.teachers[1], 5, timetable_set=other_set)

        self._run_command()

        self.assertEqual(list(self.activity.realizations.get().teachers.all()), self.teachers[:1])

    def test_model_method_resolves_a_unique_timetable_set_and_reruns_are_noops(self):
        self._cycles(self.teachers[0], 2)

        created = self.activity.create_realizations_from_najave()

        self.assertEqual(len(created), 2)
        self.assertEqual(self.activity.create_realizations_from_najave(), [])
        self.assertEqual(self.activity.realizations.count(), 2)

    def test_model_method_requires_explicit_set_when_membership_is_ambiguous(self):
        other_set = TimetableSet.objects.create(name="Other", slug="other")
        other_set.timetables.add(self.timetable)
        self._cycles(self.teachers[0], 1)

        with self.assertRaisesRegex(ValueError, "explicit timetable set"):
            self.activity.create_realizations_from_najave()
        self.assertFalse(self.activity.realizations.exists())

    def test_missing_teacher_is_reported_without_partial_creation_and_other_activities_continue(self):
        self._cycles(self.teachers[0], 1)
        self._cycles("MISSING", 1)
        subject = Subject.objects.create(code="63281", name="Another course")
        other = self._activity(self.activityset, subject=subject)
        self._cycles(self.teachers[1], 1, activity=other)

        with self.assertRaisesRegex(CommandError, "failed for 1"):
            self._run_command()

        self.assertIn("63280 LV", self.errors.getvalue())
        self.assertIn("MISSING", self.errors.getvalue())
        self.assertFalse(self.activity.realizations.exists())
        self.assertFalse(self.activity.teachers.exists())
        self.assertEqual(other.realizations.count(), 1)

    def test_impossible_two_assistant_team_is_reported(self):
        self._cycles(self.teachers[0], 2, style=2)

        with self.assertRaises(CommandError):
            self._run_command()

        self.assertIn("two distinct teachers", self.errors.getvalue())
        self.assertFalse(self.activity.realizations.exists())

    def test_force_with_missing_teacher_validates_before_replacing_existing_work(self):
        existing = ActivityRealization.objects.create(activity=self.activity)
        existing.teachers.add(self.teachers[0])
        self._cycles("MISSING", 1)

        with self.assertRaises(CommandError):
            self._run_command("--force")

        self.assertEqual(list(self.activity.realizations.values_list("pk", flat=True)), [existing.pk])
        self.assertEqual(list(existing.teachers.all()), self.teachers[:1])

    def test_unsupported_positive_teaching_type_is_reported(self):
        seminar = self._activity(self.activityset, kind="SEM")
        self._cycles(self.teachers[0], 1, activity=seminar)

        with self.assertRaises(CommandError):
            self._run_command()

        self.assertIn("unsupported", self.errors.getvalue())
        self.assertFalse(seminar.realizations.exists())

    def test_force_without_positive_najave_preserves_existing_realizations(self):
        existing = ActivityRealization.objects.create(activity=self.activity)
        self._cycles(self.teachers[0], 0)

        self._run_command("--force")

        self.assertEqual(list(self.activity.realizations.values_list("pk", flat=True)), [existing.pk])
        self.assertIn("no positive imported cycles", self.output.getvalue())

    def test_force_replaces_current_generated_realizations_from_validated_najave(self):
        existing = ActivityRealization.objects.create(activity=self.activity)
        allocation = Allocation.objects.create(
            timetable=self.timetable, activityRealization=existing, day="MON", start="08:00",
        )
        self._cycles(self.teachers[0], 2)

        self._run_command("--force")

        self.assertFalse(ActivityRealization.objects.filter(pk=existing.pk).exists())
        self.assertFalse(Allocation.objects.filter(pk=allocation.pk).exists())
        self.assertEqual(self.activity.realizations.count(), 2)

    def test_failed_force_write_rolls_back_realizations_and_allocations(self):
        existing = ActivityRealization.objects.create(activity=self.activity)
        allocation = Allocation.objects.create(
            timetable=self.timetable, activityRealization=existing, day="MON", start="08:00",
        )
        self._cycles(self.teachers[0], 2)

        with patch("friprosveta.services.realization_creation.ExerciseCycleMetadata.objects.create",
                   side_effect=ValueError("metadata could not be saved")):
            with self.assertRaises(CommandError):
                self._run_command("--force")

        self.assertEqual(list(self.activity.realizations.values_list("pk", flat=True)), [existing.pk])
        self.assertTrue(Allocation.objects.filter(pk=allocation.pk).exists())
        self.assertFalse(self.activity.teachers.exists())

    def test_force_skips_operator_managed_manual_activities(self):
        existing = ActivityRealization.objects.create(activity=self.activity)
        ManualActivity.objects.create(
            timetable=self.timetable, activity=self.activity, subject=self.subject,
            lecture_type=self.lecture_type, duration=2,
        )
        self._cycles(self.teachers[0], 2)

        self._run_command("--force")

        self.assertEqual(list(self.activity.realizations.values_list("pk", flat=True)), [existing.pk])
        self.assertIn("operator-managed", self.output.getvalue())

    def test_command_rejects_a_timetable_set_that_does_not_contain_the_timetable(self):
        self.timetable_set.timetables.clear()
        self._cycles(self.teachers[0], 1)

        with self.assertRaisesRegex(CommandError, "does not contain"):
            self._run_command()
        self.assertFalse(self.activity.realizations.exists())
