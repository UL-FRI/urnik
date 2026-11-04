from io import StringIO

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from friprosveta.models import Activity, LectureType, Subject, Student
from friprosveta.services.exercise_attendance_completion import ExerciseAttendanceCompleter
from friprosveta.services.exercise_balancing import BalanceBlocked, ExerciseGroupBalancer
from friprosveta.services.group_assignment_safety import (
    OPTIONAL_EXERCISE_TUTORING_TAG, student_clash_pairs,
)
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.student_redistribution import StudentRedistributor
from friprosveta.test_exercise_balancing import ExerciseGroupBalanceFixtures
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import ActivityRealization, Allocation, Classroom, GroupTimePreference, PreferenceSet, Tag


class OptionalTutoringTests(ExerciseGroupBalanceFixtures, TestCase):
    def tutorial(self, day='MON', kind='TUT'):
        subject, _ = Subject.objects.get_or_create(code='TUTOR', defaults={'name': 'Tutoring course'})
        lecture_type, _ = LectureType.objects.get_or_create(short_name=kind,
            defaults={'name': kind, 'duration': 2})
        activity = Activity.objects.create(activityset=self.activityset, subject=subject,
            lecture_type=lecture_type, type=kind, duration=2, name='Optional tutoring')
        realization = ActivityRealization.objects.create(activity=activity)
        realization.groups.add(self.parent)
        Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
            classroom=self.realizations[0].allocations.get().classroom, day=day, start='08:00')
        return realization

    def approve(self, *cycles, apply=True, remove=False):
        call_command('allow_exercise_tutoring_overlap', self.timetable.slug,
            *[str(cycle.pk) for cycle in cycles], apply=apply, remove=remove, stdout=StringIO())

    def balancer(self):
        return ExerciseGroupBalancer(self.timetable, self.subject.code, repair=True, max_extra_students=2)

    def test_command_is_explicit_idempotent_reversible_and_preview_rolls_back(self):
        tutoring = self.tutorial()
        before = list(Allocation.objects.order_by('pk').values())
        self.approve(tutoring, apply=False)
        self.assertFalse(Tag.objects.filter(name=OPTIONAL_EXERCISE_TUTORING_TAG).exists())
        self.approve(tutoring)
        self.approve(tutoring)
        tag = Tag.objects.get(name=OPTIONAL_EXERCISE_TUTORING_TAG)
        self.assertEqual(list(tag.activity_realizations.all()), [tutoring])
        self.assertEqual(list(tutoring.groups.all()), [self.parent])
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        self.approve(tutoring, remove=True)
        self.assertFalse(tag.activity_realizations.exists())

    def test_command_rejects_required_exercises_atomically(self):
        tutoring = self.tutorial()
        with self.assertRaisesMessage(CommandError, 'must be published tutoring'):
            self.approve(tutoring, self.realizations[0])
        self.assertFalse(Tag.objects.filter(name=OPTIONAL_EXERCISE_TUTORING_TAG).exists())

    def test_balancing_uses_nominal_seats_in_tutoring_slot_and_preserves_tutoring(self):
        tutoring = self.tutorial()
        for r in self.realizations:
            r.groups.clear()
        self.approve(tutoring)
        before = list(Allocation.objects.order_by('pk').values())
        plan = self.balancer().preview()
        self.assertFalse(plan.error, plan.error)
        self.assertEqual(sum(plan.loads.values()), 5)
        self.assertTrue(all(0 < load <= 3 for load in plan.loads.values()))
        self.assertFalse(plan.capacity_overruns)
        self.assertFalse(plan.new_clashes)
        self.balancer().apply(plan.fingerprint)
        self.assertEqual(Student.attending([tutoring.pk]).count(), 5)
        self.assertEqual(Student.attending(self.realizations).count(), 5)
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)

    def test_unapproved_tutoring_still_blocks_and_approval_invalidates_preview(self):
        tutoring = self.tutorial()
        for r in self.realizations:
            r.groups.clear()
        before = self.balancer().preview()
        self.assertEqual(before.loads[str(self.realizations[0].pk)], 0)
        self.approve(tutoring)
        with self.assertRaisesMessage(BalanceBlocked, 'preview the balance again'):
            self.balancer().apply(before.fingerprint)

    def test_completion_and_whole_group_assignment_accept_approved_tutoring(self):
        first, second = self.tutorial(), self.tutorial(day='TUE', kind='LV')
        for r in self.realizations:
            r.groups.clear()
        self.assertFalse(ExerciseAttendanceCompleter(self.timetable).run().assignments)
        self.approve(first, second)
        plan = ExerciseAttendanceCompleter(self.timetable).run(apply=True)
        self.assertEqual(len(plan.assignments), 5)
        self.assertFalse(plan.remaining)
        self.assertEqual(Student.attending([first.pk, second.pk]).count(), 5)
        self.assertFalse(ExerciseAttendanceCompleter(self.timetable).run().assignments)

    def test_whole_group_assignment_uses_approved_tutoring_slots(self):
        tutorials = [self.tutorial(), self.tutorial(day='TUE')]
        for r in self.realizations:
            r.groups.clear()
        self.approve(*tutorials)
        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertEqual(Student.attending(self.realizations).count(), 5)
        self.assertFalse(result.new_clashes)

    def test_normal_lectures_remain_blocking_at_an_approved_tutoring_time(self):
        self.approve(self.tutorial())
        lecture = Activity.objects.get(subject=self.subject, type='P')
        realization = ActivityRealization.objects.create(activity=lecture)
        realization.groups.add(self.parent)
        Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
            classroom=self.realizations[0].allocations.get().classroom, day='MON', start='08:00')
        for r in self.realizations:
            r.groups.clear()
        plan = ExerciseAttendanceCompleter(self.timetable).run(apply=True)
        self.assertEqual(len(plan.assignments), 3)
        self.assertTrue(all(row['realization'] == self.realizations[1].pk for row in plan.assignments))

    def test_hard_availability_still_blocks_at_approved_tutoring_time(self):
        self.approve(self.tutorial())
        prefs = PreferenceSet.objects.create(name='Restrictions', slug='optional-tutoring')
        self.timetable.preferenceset = prefs
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=prefs, group=self.parent,
            day='MON', start='08:00', duration=2, level='CANT')
        for r in self.realizations:
            r.groups.clear()
        plan = ExerciseAttendanceCompleter(self.timetable).run()
        self.assertEqual(len(plan.assignments), 3)
        self.assertTrue(all(row['realization'] == self.realizations[1].pk for row in plan.assignments))

    def test_redistribution_does_not_empty_exercises_because_of_approved_tutoring(self):
        self.approve(self.tutorial(), self.tutorial(day='TUE'))
        before = {r.pk: set(Student.attending([r.pk]).values_list('pk', flat=True)) for r in self.realizations}
        result = StudentRedistributor(self.timetable).run(apply=True)
        self.assertEqual(result.before, result.after)
        self.assertFalse(result.new_clashes)
        self.assertEqual({r.pk: set(Student.attending([r.pk]).values_list('pk', flat=True))
                          for r in self.realizations}, before)

    def test_tutoring_exception_does_not_ignore_lecture_or_other_exercise_clashes(self):
        allocation = {'day': 'MON', 'start': 480, 'end': 600}
        rows = {1: dict(allocation, id=1, type='LV'), 2: dict(allocation, id=2, type='TUT',
                    optional_exercise_tutoring=True), 3: dict(allocation, id=3, type='P'),
                4: dict(allocation, id=4, type='AV')}
        pairs = student_clash_pairs(rows, {1: set(rows)})
        self.assertNotIn((1, 1, 2), pairs)
        self.assertNotIn((1, 2, 4), pairs)
        self.assertIn((1, 2, 3), pairs)
        self.assertIn((1, 1, 3), pairs)
        self.assertIn((1, 1, 4), pairs)


class OptionalTutoringPlacementTests(CycleReconciliationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.refresh([(self.teacher, 1, 1)])
        self.parent.students.add(self.student)
        lt = LectureType.objects.create(short_name='TUT', name='Tutoring', duration=2)
        activity = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=lt, type='TUT', duration=2, name='Approved tutoring')
        self.tutoring = ActivityRealization.objects.create(activity=activity)
        self.tutoring.groups.add(self.parent)
        room = Classroom.objects.create(location=self.room.location, name='Tutoring room',
            short_name='TUTOR', capacity=30)
        self.allocation = Allocation.objects.create(timetable=self.timetable, activityRealization=self.tutoring,
            classroom=room, day='MON', start='08:00')
        call_command('allow_exercise_tutoring_overlap', self.timetable.slug, str(self.tutoring.pk),
            apply=True, stdout=StringIO())

    def test_new_cycle_can_receive_attendance_at_approved_tutoring_time(self):
        proposal = self.reconcile().preview('add', self.add_parameters(day='MON'))
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.plan['groups'][0]['group'], self.group.pk)
        applied = self.reconcile().apply(proposal)
        self.assertTrue(Student.attending([applied.realization_id]).filter(pk=self.student.pk).exists())
        self.assertTrue(Student.attending([self.tutoring.pk]).filter(pk=self.student.pk).exists())

    def test_approved_tutoring_still_reserves_its_room(self):
        self.allocation.classroom = self.room
        self.allocation.save(update_fields=['classroom'])
        proposal = self.reconcile().preview('add', self.add_parameters(day='MON'))
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertIn('room', proposal.error.lower())

    def test_approved_tutoring_still_reserves_its_teacher(self):
        self.tutoring.teachers.add(self.teacher)
        proposal = self.reconcile().preview('add', self.add_parameters(day='MON'))
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertIn('teaching team member', proposal.error.lower())
