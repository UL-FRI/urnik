from datetime import datetime
from io import StringIO
from threading import Event, Thread
from unittest.mock import patch

from django.core.management import call_command
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.utils.translation import override
from ortools.sat.python import cp_model

from friprosveta.models import Activity, LectureType, Student, StudentEnrollment, Study, Subject
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.student_redistribution import StudentRedistributor
from timetable.models import (
    ActivityRealization, ActivitySet, Allocation, Classroom, ClassroomNResources,
    Group, GroupSet, GroupTimePreference, Location, NRequirementsPerStudent,
    PreferenceSet, Resource, Tag, TagTimePreference, Timetable,
)


class StudentRedistributionTests(TestCase):
    def setUp(self):
        self.enterContext(override('en'))
        self.groupset = GroupSet.objects.create(
            slug="redistribution-groups", name="Groups", created=datetime.now()
        )
        self.activityset = ActivitySet.objects.create(slug="redistribution-activities", name="Activities")
        self.timetable = Timetable.objects.create(
            slug="redistribution-test", name="Test", public=True,
            activityset=self.activityset, groupset=self.groupset,
        )
        self.location = Location.objects.create(name="Test campus")
        self.room = Classroom.objects.create(
            name="Test room", short_name="TR", location=self.location, capacity=2
        )
        self.exercise = LectureType.objects.create(short_name="LV", name="Exercise", duration=2)
        self.lecture = LectureType.objects.create(short_name="P", name="Lecture", duration=2)
        self.study = Study.objects.create(short_name="BUN-RI", name="Study")
        self.parent = Group.objects.create(
            groupset=self.groupset, name="First year", short_name="1_BUN-RI", size=2
        )
        self.first = Student.objects.create(studentId="TST00001", name="First", surname="One")
        self.second = Student.objects.create(studentId="TST00002", name="Second", surname="Two")

    def subject(self, code, *, students=None, activity_type="LV"):
        subject = Subject.objects.create(code=code, name=code, short_name=code)
        for student in students or []:
            StudentEnrollment.objects.create(
                groupset=self.groupset, student=student, subject=subject,
                study=self.study, classyear=1, enrollment_type=4,
            )
        lecture_type = self.exercise if activity_type == "LV" else self.lecture
        activity = Activity.objects.create(
            subject=subject, lecture_type=lecture_type, activityset=self.activityset,
            type=activity_type, name=code, short_name=code,
            duration=2,
        )
        return activity

    def group(self, suffix, student, *, size=1):
        group = Group.objects.create(
            groupset=self.groupset, name=suffix, short_name=f"1_BUN-RI_LV_{suffix}",
            parent=self.parent, size=size,
        )
        group.students.add(student)
        return group

    def place(self, activity, group, day, start):
        activity.groups.add(group)
        realization = ActivityRealization.objects.create(activity=activity)
        realization.groups.add(group)
        allocation = Allocation.objects.create(
            timetable=self.timetable, activityRealization=realization,
            classroom=self.room, day=day, start=start,
        )
        return realization, allocation

    def blocked(self, subject_code, student, day, start):
        activity = self.subject(subject_code, students=[student], activity_type="P")
        group = Group.objects.create(
            groupset=self.groupset, name=subject_code, short_name=f"1_BUN-RI_{subject_code}",
            parent=self.parent, size=1,
        )
        group.students.add(student)
        self.place(activity, group, day, start)

    def preferences(self):
        preference_set = PreferenceSet.objects.create(slug="redistribution-prefs", name="Preferences")
        self.timetable.preferenceset = preference_set
        self.timetable.save(update_fields=("preferenceset",))
        return preference_set

    def test_preview_then_apply_swaps_individual_students_without_moving_allocations(self):
        exercise = self.subject("SWAP", students=[self.first, self.second])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        self.place(exercise, g1, "MON", "08:00")
        self.place(exercise, g2, "TUE", "08:00")
        self.blocked("OTHER1", self.first, "MON", "08:00")
        self.blocked("OTHER2", self.second, "TUE", "08:00")
        placements = list(Allocation.objects.values_list("pk", "day", "start", "classroom_id"))

        output = StringIO()
        call_command("redistribute_students", self.timetable.slug, stdout=output)
        self.assertIn("affected students 2 -> 0", output.getvalue())
        self.assertEqual(set(g1.students.values_list("pk", flat=True)), {self.first.pk})
        self.assertEqual(set(g2.students.values_list("pk", flat=True)), {self.second.pk})

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual(result.before[:2], (2, 2))
        self.assertEqual(result.after[:2], (0, 0))
        self.assertEqual(len(result.student_moves), 2)
        self.assertFalse(result.group_moves)
        self.assertEqual(set(g1.students.values_list("pk", flat=True)), {self.second.pk})
        self.assertEqual(set(g2.students.values_list("pk", flat=True)), {self.first.pk})
        self.assertEqual(placements, list(Allocation.objects.values_list("pk", "day", "start", "classroom_id")))
        self.assertEqual(StudentRedistributor(self.timetable).run(apply=True).student_moves, [])

    def test_shared_groups_move_by_realization_without_changing_other_subject(self):
        exercise = self.subject("SHARED", students=[self.first, self.second])
        other = self.subject("OTHER", students=[self.first, self.second])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        a1, _ = self.place(exercise, g1, "MON", "08:00")
        a2, _ = self.place(exercise, g2, "TUE", "08:00")
        o1, _ = self.place(other, g1, "WED", "08:00")
        o2, _ = self.place(other, g2, "THU", "08:00")
        self.blocked("FIXED1", self.first, "MON", "08:00")
        self.blocked("FIXED2", self.second, "TUE", "08:00")

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual((result.before[0], result.after[0]), (2, 0))
        self.assertEqual(len(result.group_moves), 2)
        self.assertFalse(result.student_moves)
        self.assertEqual(list(g1.students.values_list("pk", flat=True)), [self.first.pk])
        self.assertEqual(list(g2.students.values_list("pk", flat=True)), [self.second.pk])
        self.assertEqual(set(a1.groups.values_list("pk", flat=True)), {g2.pk})
        self.assertEqual(set(a2.groups.values_list("pk", flat=True)), {g1.pk})
        self.assertEqual(set(o1.groups.values_list("pk", flat=True)), {g1.pk})
        self.assertEqual(set(o2.groups.values_list("pk", flat=True)), {g2.pk})

    def test_follows_and_unenrolled_students_are_not_reassigned(self):
        activity = self.subject("RESTRICT", students=[self.first])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        r1, _ = self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("FIXED1", self.first, "MON", "08:00")
        self.first.follows.add(r1)

        result = StudentRedistributor(self.timetable).run(apply=True)
        # Explicit follows override the student's group timetable.
        self.assertEqual((result.before[0], result.after[0]), (0, 0))
        self.assertFalse(result.group_moves)
        self.assertFalse(result.student_moves)
        self.assertEqual(list(g1.students.values_list("pk", flat=True)), [self.first.pk])

    def test_group_targets_respect_room_capacity(self):
        activity = self.subject("CAP", students=[self.first, self.second])
        self.room.capacity = 1
        self.room.save(update_fields=("capacity",))
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("FIXED1", self.first, "MON", "08:00")

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual((result.before[0], result.after[0]), (1, 0))
        self.assertEqual(len(result.student_moves), 2)
        self.assertEqual(g1.students.count(), 1)
        self.assertEqual(g2.students.count(), 1)

    def test_empty_section_can_accept_student_without_disturbing_other_cohorts(self):
        activity = self.subject("EMPTY", students=[self.first])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        g2.students.remove(self.second)
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("FIXED", self.first, "MON", "08:00")

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual((result.before[0], result.after[0]), (1, 0))
        self.assertEqual(len(result.student_moves), 1)
        self.assertEqual(set(g2.students.values_list("pk", flat=True)), {self.first.pk})

    def test_non_enrolled_student_occupying_last_seat_cannot_be_displaced(self):
        activity = self.subject("FILLED", students=[self.first])
        self.room.capacity = 1
        self.room.save(update_fields=("capacity",))
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("FIXED", self.first, "MON", "08:00")

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual((result.before[0], result.after[0]), (1, 1))
        self.assertFalse(result.group_moves or result.student_moves)
        self.assertEqual(set(g2.students.values_list("pk", flat=True)), {self.second.pk})

    def test_late_group_preview_then_apply_keeps_other_subject_and_allocation_fixed(self):
        activity = self.subject("LATE", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        realization, allocation = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        other = self.subject("ALSO", students=[self.second])
        other_realization, _ = self.place(other, late, "WED", "08:00")
        original_placements = list(Allocation.objects.values_list("pk", "day", "start"))

        preview = StringIO()
        call_command("assign_late_exercise_groups", self.timetable.slug, stdout=preview)
        self.assertIn("missing exercise groups 1 (1 with members); proposed assignments 1", preview.getvalue())
        self.assertFalse(realization.groups.filter(pk=late.pk).exists())

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(result.placements, [(late.pk, realization.pk, None)])
        self.assertEqual(result.restored_students, 1)
        self.assertTrue(realization.groups.filter(pk=late.pk).exists())
        self.assertTrue(other_realization.groups.filter(pk=late.pk).exists())
        self.assertEqual(original_placements, list(Allocation.objects.values_list("pk", "day", "start")))
        self.assertFalse(LateExerciseGroupAssigner(self.timetable).run(apply=True).placements)

    def test_late_group_can_move_from_unallocated_cycle(self):
        activity = self.subject("UNPLACED", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        scheduled, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        unscheduled = ActivityRealization.objects.create(activity=activity)
        unscheduled.groups.add(late)

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(result.placements, [(late.pk, scheduled.pk, unscheduled.pk)])
        self.assertFalse(unscheduled.groups.filter(pk=late.pk).exists())
        self.assertTrue(scheduled.groups.filter(pk=late.pk).exists())

    def test_late_group_with_no_room_capacity_remains_unassigned(self):
        activity = self.subject("FULL", students=[self.first, self.second])
        self.room.capacity = 1
        self.room.save(update_fields=("capacity",))
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        scheduled, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(result.placements, [])
        self.assertEqual(result.skipped, [(activity.pk, late.pk, "no remaining section capacity")])
        self.assertFalse(scheduled.groups.filter(pk=late.pk).exists())

    def test_late_group_uses_per_student_resource_capacity(self):
        activity = self.subject("COMPUTERS", students=[self.first, self.second])
        self.room.capacity = 3
        self.room.save(update_fields=("capacity",))
        computers = Resource.objects.create(name="Computers")
        available = ClassroomNResources.objects.create(
            classroom=self.room, resource=computers, n=1,
        )
        NRequirementsPerStudent.objects.create(activity=activity, resource=computers, n=1.0)
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)

        blocked = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertFalse(blocked.placements)
        self.assertFalse(realization.groups.filter(pk=late.pk).exists())
        available.n = 2
        available.save(update_fields=("n",))
        placed = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(placed.placements, [(late.pk, realization.pk, None)])

    def test_redistribution_uses_per_student_resource_capacity(self):
        activity = self.subject("ONE_COMPUTER", students=[self.first])
        self.room.capacity = 2
        self.room.save(update_fields=("capacity",))
        computers = Resource.objects.create(name="Computers")
        available = ClassroomNResources.objects.create(
            classroom=self.room, resource=computers, n=1,
        )
        NRequirementsPerStudent.objects.create(activity=activity, resource=computers, n=1.0)
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second, size=2)
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("FIRST_CONFLICT", self.first, "MON", "08:00")

        blocked = StudentRedistributor(self.timetable).run(apply=True)
        self.assertFalse(blocked.student_moves)
        available.n = 2
        available.save(update_fields=("n",))
        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual(result.before[0], 1)
        self.assertEqual(result.after[0], 0)
        self.assertEqual(len(result.student_moves), 1)

    def test_resource_change_mid_apply_rolls_back_late_group_assignment(self):
        activity = self.subject("RESOURCE_RACE", students=[self.first, self.second])
        computers = Resource.objects.create(name="Computers")
        available = ClassroomNResources.objects.create(
            classroom=self.room, resource=computers, n=2,
        )
        NRequirementsPerStudent.objects.create(activity=activity, resource=computers, n=1.0)
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        original = LateExerciseGroupAssigner._apply

        def reduce_resource_capacity(assigner, result):
            original(assigner, result)
            available.n = 1
            available.save(update_fields=("n",))

        with patch.object(LateExerciseGroupAssigner, "_apply", reduce_resource_capacity):
            with self.assertRaisesRegex(ValueError, "changed during apply"):
                LateExerciseGroupAssigner(self.timetable).run(apply=True)
        available.refresh_from_db()
        self.assertEqual(available.n, 2)
        self.assertFalse(realization.groups.filter(pk=late.pk).exists())

    def test_late_group_prefers_section_without_student_conflicts(self):
        third = Student.objects.create(studentId="TST00003", name="Third", surname="Three")
        activity = self.subject("OPTIONS", students=[self.first, self.second, third])
        existing_1 = self.group("01", self.first)
        existing_2 = self.group("02", self.second)
        late = self.group("03", third)
        self.place(activity, existing_1, "MON", "08:00")
        target, _ = self.place(activity, existing_2, "TUE", "08:00")
        activity.groups.add(late)
        self.blocked("BLOCK", third, "MON", "08:00")

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(result.placements, [(late.pk, target.pk, None)])
        self.assertEqual(result.newly_affected_students, 0)

    def test_late_group_audit_separately_reports_enrollment_without_group(self):
        activity = self.subject("NOT_GROUPED", students=[self.first, self.second])
        existing = self.group("01", self.first)
        self.place(activity, existing, "MON", "08:00")

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(result.missing, [])
        self.assertEqual(result.students_without_exercise_group, 1)
        self.assertEqual(result.missing_group_memberships, 1)
        self.assertEqual(result.restored_students, 0)

    def test_late_group_does_not_assign_unenrolled_student_to_course(self):
        activity = self.subject("DIFFERENT_COURSE", students=[self.first])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(result.placements, [])
        self.assertEqual(result.skipped, [
            (activity.pk, late.pk, "group contains students not enrolled in activity subject")
        ])
        self.assertFalse(realization.groups.filter(pk=late.pk).exists())

    def test_pad_exercise_descendants_are_not_placed_or_counted_as_missing(self):
        pad_study = Study.objects.create(short_name="PAD", name="PAD")
        for kind in ("LV", "AV"):
            activity = self.subject("PAD_" + kind, students=[self.first], activity_type=kind)
            ordinary = self.group(kind, self.first)
            realization, _ = self.place(activity, ordinary, "MON", "08:00")
            parent = Group.objects.create(
                groupset=self.groupset, short_name=f"PAD_{kind}_PAD", name="PAD", size=1,
            )
            placeholder = Group.objects.create(
                groupset=self.groupset, parent=parent,
                short_name=f"PAD_{kind}_PAD_{kind}_01", name="PAD exercises", size=1,
            )
            placeholder.students.add(self.second)
            StudentEnrollment.objects.create(
                groupset=self.groupset, student=self.second, subject=activity.subject,
                study=pad_study, classyear=8, enrollment_type=5,
            )
            activity.groups.add(placeholder)

            result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
            self.assertNotIn((activity.pk, placeholder.pk), result.missing)
            self.assertEqual(result.excluded_pad_groups, 1 if kind == "LV" else 2)
            self.assertFalse(realization.groups.filter(pk=placeholder.pk).exists())

    def test_regular_named_group_containing_pad_student_is_not_placed(self):
        activity = self.subject("PAD_MEMBER", students=[self.first])
        existing = self.group("01", self.first)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        late = self.group("02", self.second)
        activity.groups.add(late)
        pad_study = Study.objects.create(short_name="PAD", name="PAD")
        StudentEnrollment.objects.create(
            groupset=self.groupset, student=self.second, subject=activity.subject,
            study=pad_study, classyear=8, enrollment_type=5,
        )

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(result.placements, [])
        self.assertEqual(result.skipped[0][1], late.pk)
        self.assertIn("PAD", result.skipped[0][2])
        self.assertFalse(realization.groups.filter(pk=late.pk).exists())
        redistributor = StudentRedistributor(self.timetable)
        redistributor._load()
        self.assertFalse(redistributor._eligible_group(late.pk, activity.pk, activity.subject_id))

    def test_late_group_strict_mode_keeps_unavoidable_clash_unassigned(self):
        activity = self.subject("COLLIDES", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        self.blocked("BLOCK", self.second, "MON", "08:00")

        strict = LateExerciseGroupAssigner(self.timetable, only_clash_free=True).run()
        self.assertFalse(strict.placements)
        self.assertEqual(strict.newly_affected_students, 0)
        self.assertFalse(realization.groups.filter(pk=late.pk).exists())

        self.assertFalse(LateExerciseGroupAssigner(self.timetable).run().placements)
        normal = LateExerciseGroupAssigner(self.timetable, accept_clashes=True).run()
        self.assertEqual(normal.placements, [(late.pk, realization.pk, None)])
        self.assertEqual(normal.newly_affected_students, 1)
        self.assertFalse(realization.groups.filter(pk=late.pk).exists())

    def test_late_groups_cannot_schedule_one_student_twice_on_same_activity(self):
        activity = self.subject("DOUBLE", students=[self.first, self.second])
        self.room.capacity = 3
        self.room.save(update_fields=("capacity",))
        existing = self.group("01", self.first)
        first_late = self.group("02", self.second)
        second_late = self.group("03", self.second)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(first_late, second_late)

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(len(result.placements), 1)
        self.assertEqual(result.restored_students, 1)
        self.assertIn("duplicate group membership", result.skipped[0][2])
        self.assertEqual(
            len({first_late.pk, second_late.pk} & set(realization.groups.values_list("pk", flat=True))), 1
        )

    def test_same_cohort_only_can_restrict_cross_program_assignment(self):
        activity = self.subject("MIX", students=[self.first, self.second])
        existing = self.group("01", self.first)
        other_parent = Group.objects.create(
            groupset=self.groupset, name="Another study", short_name="1_BUN-RM", size=1
        )
        late = Group.objects.create(
            groupset=self.groupset, name="Other cohort", short_name="1_BUN-RM_LV_01",
            parent=other_parent, size=1,
        )
        late.students.add(self.second)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)

        strict = LateExerciseGroupAssigner(self.timetable, same_cohort_only=True).run()
        self.assertFalse(strict.placements)
        normal = LateExerciseGroupAssigner(self.timetable).run()
        self.assertEqual(normal.placements, [(late.pk, realization.pk, None)])

    def test_same_cohort_only_limits_initially_empty_cycle_to_one_cohort(self):
        activity = self.subject("EMPTY_COHORT", students=[self.first, self.second])
        first_group = self.group("01", self.first)
        other_parent = Group.objects.create(
            groupset=self.groupset, name="Other cohort", short_name="1_BUN-RM", size=1,
        )
        second_group = Group.objects.create(
            groupset=self.groupset, name="Other group", short_name="1_BUN-RM_LV_01",
            parent=other_parent, size=1,
        )
        second_group.students.add(self.second)
        activity.groups.add(first_group, second_group)
        realization = ActivityRealization.objects.create(activity=activity)
        Allocation.objects.create(
            timetable=self.timetable, activityRealization=realization,
            classroom=self.room, day="MON", start="08:00",
        )

        self.assertEqual(len(LateExerciseGroupAssigner(self.timetable).run().placements), 2)
        strict = LateExerciseGroupAssigner(self.timetable, same_cohort_only=True).run(apply=True)
        self.assertEqual(len(strict.placements), 1)
        self.assertEqual(realization.groups.count(), 1)
        self.assertEqual(len(strict.skipped), 1)

    def test_occupied_zero_and_null_size_groups_are_reported(self):
        third = Student.objects.create(studentId="TST00003", name="Third", surname="Three")
        activity = self.subject("STALE_SIZE", students=[self.first, self.second, third])
        existing = self.group("01", self.first)
        zero = self.group("02", self.second, size=0)
        unknown = self.group("03", third)
        unknown.size = None
        unknown.save(update_fields=("size",))
        self.place(activity, existing, "MON", "08:00")
        activity.groups.add(zero, unknown)
        no_cycle = self.subject("NO_CYCLE", students=[third])
        also_zero = self.group("04", third, size=0)
        no_cycle.groups.add(also_zero)

        result = LateExerciseGroupAssigner(self.timetable).run()
        self.assertEqual({gid for _aid, gid in result.missing}, {zero.pk, unknown.pk})
        self.assertEqual({gid for _aid, gid, _members, _size in result.occupied_invalid_size_groups},
                         {zero.pk, unknown.pk, also_zero.pk})
        self.assertEqual(result.missing_with_members, 2)
        self.assertFalse(result.placements)
        self.assertEqual(result.unscheduled_exercise_groups, 1)
        output = StringIO()
        call_command("assign_late_exercise_groups", self.timetable.slug, stdout=output)
        self.assertIn("Occupied exercise groups needing size reconciliation: 3", output.getvalue())

    def test_two_stage_status_reports_partial_coverage_and_refinement(self):
        activity = self.subject("STAGES", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        actual_solver = cp_model.CpSolver

        for reported, expected_fallback in (
            ((cp_model.FEASIBLE, cp_model.OPTIMAL), 0),
            ((cp_model.OPTIMAL, cp_model.UNKNOWN), 1),
        ):
            with self.subTest(reported=reported):
                instances = []

                class ReportingSolver:
                    def __init__(self):
                        self.inner = actual_solver()
                        self.parameters = self.inner.parameters
                        self.index = len(instances)
                        instances.append(self)

                    def Solve(self, model):
                        actual = self.inner.Solve(model)
                        return reported[self.index] if actual == cp_model.OPTIMAL else actual

                    def Value(self, expression):
                        return self.inner.Value(expression)

                    def StatusName(self, status):
                        return self.inner.StatusName(status)

                with patch("friprosveta.services.late_exercise_groups.cp_model.CpSolver", ReportingSolver):
                    result = LateExerciseGroupAssigner(self.timetable).run()
                self.assertEqual(result.coverage_statuses[actual_solver().StatusName(reported[0])], 1)
                self.assertEqual(result.refinement_statuses[actual_solver().StatusName(reported[1])], 1)
                self.assertEqual(result.solver_statuses["FEASIBLE"], 1)
                self.assertEqual(result.fallback_to_coverage, expected_fallback)
                self.assertEqual(len(result.placements), 1)

    def test_refinement_does_not_replace_better_coverage_incumbent(self):
        activity = self.subject("KEEP_BEST", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        actual_solver = cp_model.CpSolver
        actual_score = LateExerciseGroupAssigner._secondary_score
        calls = []
        instances = []

        class ReportingSolver:
            def __init__(self):
                self.inner = actual_solver()
                self.parameters = self.inner.parameters
                self.index = len(instances)
                instances.append(self)

            def Solve(self, model):
                status = self.inner.Solve(model)
                if self.index == 1 and status == cp_model.OPTIMAL:
                    return cp_model.FEASIBLE
                return status

            def Value(self, expression):
                return self.inner.Value(expression)

            def StatusName(self, status):
                return self.inner.StatusName(status)

        def refinement_worse(solver, options):
            calls.append(solver)
            return actual_score(solver, options) + (1 if len(calls) == 2 else 0)

        with patch("friprosveta.services.late_exercise_groups.cp_model.CpSolver", ReportingSolver):
            with patch.object(LateExerciseGroupAssigner, "_secondary_score", staticmethod(refinement_worse)):
                result = LateExerciseGroupAssigner(self.timetable).run()
        self.assertEqual(result.placements, [(late.pk, realization.pk, None)])
        self.assertEqual(result.coverage_statuses["OPTIMAL"], 1)
        self.assertEqual(result.refinement_statuses["FEASIBLE"], 1)
        self.assertEqual(result.fallback_to_coverage, 1)
        self.assertEqual(result.solver_statuses["FEASIBLE"], 1)

    def test_late_group_respects_inherited_and_tagged_hard_unavailability(self):
        activity = self.subject("UNAVAILABLE", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        realization, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        preference_set = self.preferences()
        preference = GroupTimePreference.objects.create(
            preferenceset=preference_set, group=self.parent, level="CANT",
            day="MON", start="08:00", duration=2,
        )

        blocked = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(blocked.placements, [])
        self.assertFalse(realization.groups.filter(pk=late.pk).exists())

        preference.delete()
        tag = Tag.objects.create(name="Unavailability", description="")
        tag.groups.add(self.parent)
        TagTimePreference.objects.create(
            preferenceset=preference_set, tag=tag, level="HATE",
            day="MON", start="08:00", duration=2,
        )
        tagged = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertFalse(tagged.placements)

    def test_redistribution_respects_parent_and_target_group_unavailability(self):
        activity = self.subject("GROUP_TIME", students=[self.first])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        g2.students.remove(self.second)
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("CONFLICT", self.first, "MON", "08:00")
        preference_set = self.preferences()
        pref = GroupTimePreference.objects.create(
            preferenceset=preference_set, group=self.parent, level="CANT",
            day="TUE", start="08:00", duration=2,
        )
        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual(result.before[0], result.after[0])
        self.assertFalse(result.student_moves)

        pref.delete()
        tag = Tag.objects.create(name="Target group blocked", description="")
        tag.groups.add(g2)
        TagTimePreference.objects.create(
            preferenceset=preference_set, tag=tag, level="HATE",
            day="TUE", start="08:00", duration=2,
        )
        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertFalse(result.student_moves)

    def test_foreign_group_and_followers_consume_redistribution_capacity(self):
        activity = self.subject("FOREIGN", students=[self.first])
        self.room.capacity = 1
        self.room.save(update_fields=("capacity",))
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        g2.students.remove(self.second)
        self.place(activity, g1, "MON", "08:00")
        target, _ = self.place(activity, g2, "TUE", "08:00")
        self.blocked("COLLISION", self.first, "MON", "08:00")
        foreign_set = GroupSet.objects.create(
            slug="foreign-groups", name="Foreign", created=datetime.now()
        )
        foreign = Group.objects.create(
            groupset=foreign_set, name="Other group", short_name="1_BMA-RI", size=1
        )
        foreign.students.add(self.second)
        target.groups.add(foreign)

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual((result.before[0], result.after[0]), (1, 1))
        self.assertFalse(result.student_moves)
        target.groups.remove(foreign)
        self.second.follows.add(target)
        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertFalse(result.student_moves)

    def test_foreign_group_blocks_a_student_conflict_in_redistribution(self):
        activity = self.subject("FOREIGN_BUSY", students=[self.first])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        g2.students.remove(self.second)
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("MONDAY", self.first, "MON", "08:00")
        foreign_set = GroupSet.objects.create(
            slug="outside", name="Outside", created=datetime.now()
        )
        foreign = Group.objects.create(
            groupset=foreign_set, name="Outside", short_name="1_OUTSIDE", size=1
        )
        foreign.students.add(self.first)
        other_activity = self.subject("TUESDAY", students=[self.first], activity_type="P")
        self.place(other_activity, foreign, "TUE", "08:00")

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertFalse(result.student_moves)
        self.assertEqual(result.before[0], result.after[0])

    def test_parentless_group_remains_fixed_without_crashing_redistribution(self):
        activity = self.subject("ROOT", students=[self.first])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        g2.students.remove(self.second)
        root = Group.objects.create(
            groupset=self.groupset, name="Parentless", short_name="ROOT", size=0
        )
        r1, _ = self.place(activity, g1, "MON", "08:00")
        r1.groups.add(root)
        activity.groups.add(root)
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("FIXED_ROOT", self.first, "MON", "08:00")

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual((result.before[0], result.after[0]), (1, 0))
        self.assertTrue(r1.groups.filter(pk=root.pk).exists())

    def test_max_extra_students_is_fixed_across_cohorts_and_passes(self):
        activity = self.subject("CEILING", students=[self.first, self.second])
        other_parent = Group.objects.create(
            groupset=self.groupset, name="Second cohort", short_name="2_BUN-RI", size=1
        )
        self.room.capacity = 5
        self.room.save(update_fields=("capacity",))
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.first)
        g2.students.remove(self.first)
        other_1 = Group.objects.create(
            groupset=self.groupset, parent=other_parent, name="Other source",
            short_name="2_BUN-RI_LV_01", size=1,
        )
        other_2 = Group.objects.create(
            groupset=self.groupset, parent=other_parent, name="Other target",
            short_name="2_BUN-RI_LV_02", size=1,
        )
        other_1.students.add(self.second)
        self.place(activity, g1, "MON", "08:00")
        destination, _ = self.place(activity, g2, "TUE", "08:00")
        destination.groups.add(other_2)
        activity.groups.add(other_2)
        self.place(activity, other_1, "WED", "08:00")
        self.blocked("MON_BLOCK", self.first, "MON", "08:00")
        self.blocked("WED_BLOCK", self.second, "WED", "08:00")

        result = StudentRedistributor(self.timetable, max_extra_students=1, passes=3).run(apply=True)
        self.assertEqual(result.before[0], 2)
        self.assertEqual(result.after[0], 1)
        self.assertEqual(len(result.student_moves), 1)
        self.assertEqual(
            len(set(g2.students.values_list("pk", flat=True)) |
                set(other_2.students.values_list("pk", flat=True))), 1,
        )

    def test_roomless_cycle_is_ignored_when_assigning_late_groups(self):
        activity = self.subject("ROOMLESS", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        good, _ = self.place(activity, existing, "MON", "08:00")
        roomless = ActivityRealization.objects.create(activity=activity)
        Allocation.objects.create(
            timetable=self.timetable, activityRealization=roomless,
            classroom=None, day="TUE", start="08:00",
        )
        activity.groups.add(late)

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(result.placements, [(late.pk, good.pk, None)])
        self.assertFalse(roomless.groups.filter(pk=late.pk).exists())

    def test_apply_rechecks_memberships_and_enrollments_before_commit(self):
        activity = self.subject("CHECK", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        target, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        original = LateExerciseGroupAssigner._apply

        def change_enrollment(assigner, result):
            original(assigner, result)
            StudentEnrollment.objects.filter(
                groupset=self.groupset, student=self.second, subject=activity.subject
            ).delete()

        with patch.object(LateExerciseGroupAssigner, "_apply", change_enrollment):
            with self.assertRaisesRegex(ValueError, "changed during apply"):
                LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertTrue(StudentEnrollment.objects.filter(
            groupset=self.groupset, student=self.second, subject=activity.subject
        ).exists())
        self.assertFalse(target.groups.filter(pk=late.pk).exists())

    def test_redistribution_apply_rechecks_group_sizes_before_commit(self):
        activity = self.subject("CHECK_SIZE", students=[self.first])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        g2.students.remove(self.second)
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("CHECK_FIXED", self.first, "MON", "08:00")
        original = StudentRedistributor._apply

        def change_size(assigner, result):
            original(assigner, result)
            g2.size = 9
            g2.save(update_fields=("size",))

        with patch.object(StudentRedistributor, "_apply", change_size):
            with self.assertRaisesRegex(ValueError, "changed during apply"):
                StudentRedistributor(self.timetable).run(apply=True)
        g2.refresh_from_db()
        self.assertEqual(g2.size, 1)
        self.assertFalse(g2.students.filter(pk=self.first.pk).exists())

    def test_shared_group_move_respects_original_group_unavailability(self):
        exercise = self.subject("SHARED_TIME", students=[self.first, self.second])
        other = self.subject("SECOND_CLASS", students=[self.first, self.second])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        first_realization, _ = self.place(exercise, g1, "MON", "08:00")
        self.place(exercise, g2, "TUE", "08:00")
        self.place(other, g1, "WED", "08:00")
        self.place(other, g2, "THU", "08:00")
        self.blocked("MONDAY", self.first, "MON", "08:00")
        self.blocked("TUESDAY", self.second, "TUE", "08:00")
        prefset = self.preferences()
        GroupTimePreference.objects.create(
            preferenceset=prefset, group=g1, level="CANT",
            day="TUE", start="08:00", duration=2,
        )

        result = StudentRedistributor(self.timetable, max_extra_students=0).run(apply=True)
        self.assertEqual(result.before[0], result.after[0])
        self.assertFalse(result.group_moves)
        self.assertTrue(first_realization.groups.filter(pk=g1.pk).exists())

    def test_private_respected_group_block_prevents_late_assignment(self):
        activity = self.subject("RESPECTED", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        target, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        private = Timetable.objects.create(slug="private-respected", name="Private", public=False)
        self.timetable.respects.add(private)
        foreign_activity = self.subject("BLOCK_PARENT", activity_type="P")
        foreign_realization = ActivityRealization.objects.create(activity=foreign_activity)
        foreign_realization.groups.add(self.parent)
        Allocation.objects.create(
            timetable=private, activityRealization=foreign_realization,
            classroom=self.room, day="MON", start="08:00",
        )

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertFalse(result.placements)
        self.assertFalse(target.groups.filter(pk=late.pk).exists())

    def test_foreign_group_and_follower_occupy_late_group_section_capacity(self):
        activity = self.subject("LATE_OCCUPIED", students=[self.first, self.second])
        self.room.capacity = 2
        self.room.save(update_fields=("capacity",))
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        target, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        outside_set = GroupSet.objects.create(slug="occupant-set", name="Occupants", created=datetime.now())
        outside = Group.objects.create(
            groupset=outside_set, name="Occupant", short_name="1_OTHER", size=1,
        )
        third = Student.objects.create(studentId="TST00003", name="Third", surname="Three")
        outside.students.add(third)
        target.groups.add(outside)

        blocked = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertFalse(blocked.placements)
        target.groups.remove(outside)
        third.follows.add(target)
        blocked_by_follow = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertFalse(blocked_by_follow.placements)

    def test_apply_rechecks_changed_tag_preferences(self):
        activity = self.subject("TAG_RACE", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        target, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        prefset = self.preferences()
        original = LateExerciseGroupAssigner._apply

        def add_restriction(assigner, result):
            original(assigner, result)
            tag = Tag.objects.create(name="Concurrent restriction", description="")
            tag.groups.add(self.parent)
            TagTimePreference.objects.create(
                preferenceset=prefset, tag=tag, level="CANT",
                day="MON", start="08:00", duration=2,
            )

        with patch.object(LateExerciseGroupAssigner, "_apply", add_restriction):
            with self.assertRaisesRegex(ValueError, "changed during apply"):
                LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertFalse(target.groups.filter(pk=late.pk).exists())
        self.assertFalse(TagTimePreference.objects.filter(preferenceset=prefset).exists())

    def test_late_group_apply_rechecks_memberships_before_writing(self):
        activity = self.subject("LATE_RACE", students=[self.first, self.second])
        existing = self.group("01", self.first)
        late = self.group("02", self.second)
        target, _ = self.place(activity, existing, "MON", "08:00")
        activity.groups.add(late)
        original = LateExerciseGroupAssigner._plan

        def change_group(assigner):
            result = original(assigner)
            late.students.remove(self.second)
            return result

        with patch.object(LateExerciseGroupAssigner, "_plan", change_group):
            with self.assertRaisesRegex(ValueError, "changed during planning"):
                LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertTrue(late.students.filter(pk=self.second.pk).exists())
        self.assertFalse(target.groups.filter(pk=late.pk).exists())

    def test_redistribution_apply_rechecks_availability_before_writing(self):
        activity = self.subject("PREF_RACE", students=[self.first])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        g2.students.remove(self.second)
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("RACE_FIXED", self.first, "MON", "08:00")
        prefset = self.preferences()
        original = StudentRedistributor._plan

        def change_preference(assigner):
            result = original(assigner)
            GroupTimePreference.objects.create(
                preferenceset=prefset, group=g2, level="CANT",
                day="TUE", start="08:00", duration=2,
            )
            return result

        with patch.object(StudentRedistributor, "_plan", change_preference):
            with self.assertRaisesRegex(ValueError, "changed during planning"):
                StudentRedistributor(self.timetable).run(apply=True)
        self.assertFalse(g2.students.filter(pk=self.first.pk).exists())
        self.assertFalse(GroupTimePreference.objects.filter(group=g2).exists())

    def test_shared_realization_in_another_timetable_is_never_modified(self):
        activity = self.subject("REUSED", students=[self.first, self.second])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        g2.students.remove(self.second)
        r1, _ = self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.blocked("REUSED_FIXED", self.first, "MON", "08:00")
        other = Timetable.objects.create(
            slug="other-academic-set", name="Other", public=True,
            groupset=GroupSet.objects.create(slug="other-group-set", name="Other", created=datetime.now()),
            activityset=ActivitySet.objects.create(slug="other-activities", name="Other"),
        )
        Allocation.objects.create(
            timetable=other, activityRealization=r1,
            classroom=self.room, day="THU", start="08:00",
        )

        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertFalse(result.group_moves or result.student_moves)
        self.assertTrue(r1.groups.filter(pk=g1.pk).exists())

        extra = self.group("03", self.second)
        activity.groups.add(extra)
        late = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(late.placements, [(extra.pk, activity.realizations.exclude(pk=r1.pk).get().pk, None)])
        self.assertFalse(r1.groups.filter(pk=extra.pk).exists())

    def test_late_group_skips_cycle_allocated_in_another_timetable(self):
        activity = self.subject("OTHER_ALLOCATION", students=[self.first, self.second])
        g1 = self.group("01", self.first)
        g2 = self.group("02", self.second)
        r1, _ = self.place(activity, g1, "MON", "08:00")
        activity.groups.add(g2)
        other = Timetable.objects.create(
            slug="other-only", name="Other", public=False,
            groupset=GroupSet.objects.create(slug="other-only-groups", name="Other", created=datetime.now()),
            activityset=ActivitySet.objects.create(slug="other-only-activities", name="Other"),
        )
        Allocation.objects.create(
            timetable=other, activityRealization=r1,
            classroom=self.room, day="THU", start="08:00",
        )

        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertFalse(result.placements)
        self.assertFalse(r1.groups.filter(pk=g2.pk).exists())

    def test_group_move_preview_enforces_actual_and_declared_section_loads(self):
        members = [self.second] + [
            Student.objects.create(studentId=f"SIM{i:05d}", name="Member", surname=str(i))
            for i in range(14)
        ]
        activity = self.subject("LOAD", students=[self.first, *members])
        other = self.subject("SHARED_LOAD", students=[self.first, *members])
        self.room.capacity = 15
        self.room.save(update_fields=("capacity",))
        g1 = self.group("01", self.first, size=15)
        g2 = self.group("02", self.second, size=15)
        g2.students.add(*members[1:])
        self.place(activity, g1, "MON", "08:00")
        self.place(activity, g2, "TUE", "08:00")
        self.place(other, g1, "WED", "08:00")
        self.place(other, g2, "THU", "08:00")
        self.blocked("FIRST_CONFLICT", self.first, "MON", "08:00")

        preview = StudentRedistributor(self.timetable, max_extra_students=2).run()
        self.assertEqual(preview.before[0], 1)
        self.assertFalse(preview.group_moves)
        self.assertEqual(preview.after[0], 1)
        applied = StudentRedistributor(self.timetable, max_extra_students=2).run(apply=True)
        self.assertFalse(applied.group_moves)

    def test_fixed_lecture_clash_does_not_count_as_student_resolved_by_swap(self):
        activity = self.subject("GLOBAL_COST", students=[self.first, self.second])
        self.room.capacity = 1
        self.room.save(update_fields=("capacity",))
        first_group = self.group("01", self.first)
        second_group = self.group("02", self.second)
        self.place(activity, first_group, "MON", "08:00")
        self.place(activity, second_group, "TUE", "08:00")
        self.blocked("FIRST_MON", self.first, "MON", "08:00")
        self.blocked("FIRST_WED_A", self.first, "WED", "08:00")
        self.blocked("FIRST_WED_B", self.first, "WED", "08:00")
        short = self.subject("SECOND_MON", students=[self.second], activity_type="P")
        short.duration = 1
        short.save(update_fields=("duration",))
        short_group = Group.objects.create(
            groupset=self.groupset, parent=self.parent, name="Second lecture",
            short_name="1_BUN-RI_SECOND_MON", size=1,
        )
        short_group.students.add(self.second)
        self.place(short, short_group, "MON", "08:00")

        preview = StudentRedistributor(self.timetable, allow_new_clashes=True).run()
        self.assertEqual(preview.before[0], 1)
        self.assertEqual(preview.after[0], 1)
        self.assertFalse(preview.student_moves)
        applied = StudentRedistributor(self.timetable, allow_new_clashes=True).run(apply=True)
        self.assertFalse(applied.student_moves)

    def test_late_group_minimizes_overlap_minutes_before_cohort_preference(self):
        third = Student.objects.create(studentId="TST00003", name="Third", surname="Three")
        activity = self.subject("COHORT_TIE", students=[self.first, self.second, third])
        g1 = self.group("01", self.first)
        parent_b = Group.objects.create(
            groupset=self.groupset, short_name="1_BUN-RM", name="Other", size=1
        )
        g2 = Group.objects.create(
            groupset=self.groupset, short_name="1_BUN-RM_LV_01",
            name="Other group", size=1, parent=parent_b,
        )
        g2.students.add(self.second)
        late = self.group("03", third)
        self.place(activity, g1, "MON", "08:00")
        target, _ = self.place(activity, g2, "TUE", "08:00")
        activity.groups.add(late)
        self.blocked("MON_TWO_HOURS", third, "MON", "08:00")
        short = self.subject("TUE_ONE_HOUR", students=[third], activity_type="P")
        short.duration = 1
        short.save(update_fields=("duration",))
        short_group = Group.objects.create(
            groupset=self.groupset, parent=self.parent,
            name="One hour", short_name="1_BUN-RI_TUE_ONE_HOUR", size=1,
        )
        short_group.students.add(third)
        self.place(short, short_group, "TUE", "08:00")

        result = LateExerciseGroupAssigner(self.timetable, accept_clashes=True).run(apply=True)
        self.assertEqual(result.placements, [(late.pk, target.pk, None)])


class PostAllocationTransactionTests(TransactionTestCase):
    """Run apply outside Django's TestCase transaction as management commands do."""

    def test_apply_opens_its_own_transaction(self):
        groupset = GroupSet.objects.create(
            slug="transaction-groups", name="Groups", created=datetime.now()
        )
        activityset = ActivitySet.objects.create(slug="transaction-activities", name="Activities")
        timetable = Timetable.objects.create(
            slug="transaction-tt", name="Timetable", groupset=groupset,
            activityset=activityset,
        )

        self.assertEqual(LateExerciseGroupAssigner(timetable).run(apply=True).placements, [])
        self.assertEqual(StudentRedistributor(timetable).run(apply=True).before, (0, 0, 0))

    def test_concurrent_room_capacity_and_activity_duration_updates_wait_for_apply(self):
        """A second PostgreSQL connection cannot change inputs mid-planning."""
        groupset = GroupSet.objects.create(
            slug="concurrency-groups", name="Groups", created=datetime.now()
        )
        activityset = ActivitySet.objects.create(slug="concurrency-activities", name="Activities")
        timetable = Timetable.objects.create(
            slug="concurrency-tt", name="Timetable", groupset=groupset,
            activityset=activityset,
        )
        location = Location.objects.create(name="Concurrency campus")
        room = Classroom.objects.create(
            name="Concurrency room", short_name="CC", capacity=20, location=location
        )
        subject = Subject.objects.create(code="LOCK", name="Lock")
        lecture_type = LectureType.objects.create(
            name="Concurrency exercise", short_name="LV", duration=2
        )
        activity = Activity.objects.create(
            activityset=activityset, subject=subject, lecture_type=lecture_type,
            name="Lock", short_name="LOCK", type="LV", duration=2,
        )
        realization = ActivityRealization.objects.create(activity=activity)
        Allocation.objects.create(
            timetable=timetable, activityRealization=realization,
            classroom=room, day="MON", start="08:00",
        )
        resource = Resource.objects.create(name="Concurrency computers")
        room_resources = ClassroomNResources.objects.create(
            classroom=room, resource=resource, n=5,
        )
        requirements = NRequirementsPerStudent.objects.create(
            activity=activity, resource=resource, n=1.0,
        )

        for queryset, updates in (
            (Classroom.objects.filter(pk=room.pk), {"capacity": 18}),
            (Activity.objects.filter(pk=activity.pk), {"duration": 3}),
            (ClassroomNResources.objects.filter(pk=room_resources.pk), {"n": 4}),
            (NRequirementsPerStudent.objects.filter(pk=requirements.pk), {"n": 2.0}),
        ):
            planned = Event()
            proceed = Event()
            update_started = Event()
            update_finished = Event()
            failures = []
            original = LateExerciseGroupAssigner._plan

            def pause_after_planning(assigner):
                result = original(assigner)
                planned.set()
                if not proceed.wait(10):
                    raise TimeoutError("Timed out waiting to finish apply")
                return result

            def apply_in_separate_connection():
                close_old_connections()
                try:
                    LateExerciseGroupAssigner(timetable).run(apply=True)
                except Exception as exc:
                    failures.append(exc)
                finally:
                    close_old_connections()

            def update_in_separate_connection():
                close_old_connections()
                try:
                    update_started.set()
                    queryset.update(**updates)
                except Exception as exc:
                    failures.append(exc)
                finally:
                    update_finished.set()
                    close_old_connections()

            updater = None
            with patch.object(LateExerciseGroupAssigner, "_plan", pause_after_planning):
                worker = Thread(target=apply_in_separate_connection)
                worker.start()
                try:
                    self.assertTrue(planned.wait(10))
                    updater = Thread(target=update_in_separate_connection)
                    updater.start()
                    self.assertTrue(update_started.wait(10))
                    self.assertFalse(update_finished.wait(0.2))
                finally:
                    proceed.set()
                    worker.join(10)
                    if updater is not None:
                        updater.join(10)
            self.assertFalse(worker.is_alive())
            self.assertFalse(updater.is_alive())
            self.assertEqual(failures, [])
            self.assertTrue(update_finished.is_set())
