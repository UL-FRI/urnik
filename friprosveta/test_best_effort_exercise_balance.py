from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from ortools.sat.python import cp_model

from frinajave.models import CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import Student
from friprosveta.services.exercise_attendance_completion import ExerciseAttendanceCompleter
from friprosveta.services.exercise_balance_batch import ExerciseBalanceBatch
from friprosveta.services.exercise_balancing import BalanceBlocked, ExerciseGroupBalancer
from friprosveta.test_exercise_balancing import ExerciseGroupBalanceFixtures
from timetable.models import Allocation, Classroom, GroupTimePreference, PreferenceSet


class BestEffortExerciseBalanceTests(ExerciseGroupBalanceFixtures, TestCase):
    def crowded(self):
        self.old[0][0].students.set(self.students)
        self.old[1][0].students.clear()
        self.realizations[1].groups.clear()

    def balancer(self, **options):
        return ExerciseGroupBalancer(self.timetable, self.subject.code, repair=True, **options)

    def forbid_tuesday(self):
        prefs = PreferenceSet.objects.create(name='Hard availability', slug='best-effort')
        self.timetable.preferenceset = prefs
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=prefs, group=self.parent,
            day='TUE', start='08:00', duration=2, level='CANT')

    def test_batch_rebalances_published_cycles_despite_studis_count_mismatch(self):
        self.crowded()
        self.realizations[1].teachers.clear()
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code).update(cycles=1)
        snapshot = CycleSourceSnapshot.objects.get(subject_code=self.subject.code)
        snapshot.entries[0]['cycles'] = '1'
        snapshot.save(update_fields=['entries'])
        allocations = list(Allocation.objects.order_by('pk').values())
        memberships = list(Student.groups.through.objects.order_by('pk').values())
        preview = ExerciseBalanceBatch(self.timetable, max_extra_students=2).run()
        row = next(row for row in preview.activities if row['subject'] == self.subject.code)
        self.assertEqual(row['status'], 'rebalanced')
        self.assertIn('1 cycles', row['balance_reason'])
        self.assertEqual(sorted(row['loads_after'].values()), [2, 3])
        self.assertEqual(Student.attending([self.realizations[0].pk]).count(), 5)
        self.assertEqual(list(Student.groups.through.objects.order_by('pk').values()), memberships)
        ExerciseBalanceBatch(self.timetable, max_extra_students=2).run(apply=True)
        self.assertEqual(sorted(Student.attending([r.pk]).count() for r in self.realizations), [2, 3])
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), allocations)
        self.assertFalse(self.realizations[1].teachers.exists())
        self.assertEqual(TeacherSubjectCycles.objects.get(subject_code=self.subject.code).cycles, 1)
        again = ExerciseBalanceBatch(self.timetable, max_extra_students=2).run(apply=True)
        self.assertEqual(next(row for row in again.activities if row['subject'] == self.subject.code)['status'], 'unchanged')

    def test_unequal_capacity_does_not_require_a_perfectly_equal_split(self):
        self.crowded()
        first, second = self.realizations
        room = first.allocations.get().classroom
        room.capacity = 4
        room.save(update_fields=['capacity'])
        first.intended_size = 4
        first.save(update_fields=['intended_size'])
        small = Classroom.objects.create(location=room.location, name='Small', short_name='SMALL', capacity=1)
        second.allocations.update(classroom=small)
        self.assertTrue(ExerciseGroupBalancer(self.timetable, self.subject.code).preview().error)
        plan = self.balancer().preview()
        self.assertFalse(plan.error, plan.error)
        self.assertEqual(plan.loads, {str(first.pk): 4, str(second.pk): 1})
        self.assertFalse(plan.new_clashes)
        self.balancer().apply(plan.fingerprint)
        self.assertEqual(Student.attending(self.realizations).count(), 5)

    def test_existing_overflow_can_remain_when_moving_it_would_create_clashes(self):
        self.crowded()
        other = self.old[0][1]
        Allocation.objects.create(timetable=self.timetable, activityRealization=other,
            classroom=self.realizations[0].allocations.get().classroom, day='TUE', start='08:00')
        plan = self.balancer().preview()
        self.assertFalse(plan.error, plan.error)
        self.assertFalse(plan.new_clashes)
        self.assertEqual(plan.loads, {str(self.realizations[0].pk): 5, str(self.realizations[1].pk): 0})
        self.assertEqual(plan.capacity_overruns[str(self.realizations[0].pk)], {'students': 5, 'nominal': 3})
        self.balancer().apply(plan.fingerprint)
        self.assertEqual(Student.attending(self.realizations).count(), 5)

    def test_small_capacity_allowance_enables_coverage_without_ignoring_availability(self):
        for r in self.realizations:
            r.groups.clear()
        self.forbid_tuesday()
        strict = ExerciseAttendanceCompleter(self.timetable).run()
        self.assertEqual(len(strict.assignments), 3)
        modest = ExerciseAttendanceCompleter(self.timetable, max_extra_students=1).run(apply=True)
        self.assertEqual(len(modest.assignments), 4)
        self.assertEqual(len(modest.remaining), 1)
        self.assertEqual(Student.attending([self.realizations[0].pk]).count(), 4)
        self.assertEqual(Student.attending([self.realizations[1].pk]).count(), 0)
        self.assertFalse(ExerciseAttendanceCompleter(self.timetable, max_extra_students=1).run().assignments)

    def test_zero_capacity_is_not_made_usable_by_extra_student_allowance(self):
        for r in self.realizations:
            r.groups.clear()
        room = self.realizations[0].allocations.get().classroom
        room.capacity = 0
        room.save(update_fields=['capacity'])
        plan = ExerciseAttendanceCompleter(self.timetable, max_extra_students=2).run()
        self.assertFalse(plan.assignments)
        self.assertEqual(len(plan.remaining), 5)

    def test_nominal_capacity_takes_priority_over_shorter_student_days(self):
        from friprosveta.models import Activity
        from timetable.models import ActivityRealization
        for realization in self.realizations:
            realization.groups.clear()
        lecture = Activity.objects.get(subject=self.subject, type='P')
        fixed = ActivityRealization.objects.create(activity=lecture)
        fixed.groups.add(self.parent)
        Allocation.objects.create(timetable=self.timetable, activityRealization=fixed,
            classroom=self.realizations[0].allocations.get().classroom, day='MON', start='10:00')
        strict = self.balancer(max_extra_students=0).preview()
        self.assertEqual(sorted(strict.loads.values()), [2, 3])
        flexible = self.balancer(max_extra_students=2).preview()
        self.assertEqual(flexible.loads, {str(self.realizations[0].pk): 3, str(self.realizations[1].pk): 2})
        self.assertFalse(flexible.capacity_overruns)
        self.assertEqual(flexible.student_days_after['teaching_days'], 7)
        self.assertEqual(strict.student_days_after['teaching_days'], 7)
        result = ExerciseBalanceBatch(self.timetable, max_extra_students=2).run(apply=True)
        self.assertEqual(result.restored_memberships, 5)
        self.assertEqual(Student.attending([self.realizations[0].pk]).count(), 3)
        self.assertEqual(Student.attending([self.realizations[1].pk]).count(), 2)

    def test_rebalancing_uses_only_the_overflow_needed_for_coverage(self):
        first, second = self.realizations
        first.intended_size = 2
        second.intended_size = 2
        first.save(update_fields=['intended_size'])
        second.save(update_fields=['intended_size'])
        # All five prefer Monday, but four nominal places must be used before
        # the single extra place that is genuinely needed to cover everyone.
        from friprosveta.models import Activity
        from timetable.models import ActivityRealization
        lecture = Activity.objects.get(subject=self.subject, type='P')
        fixed = ActivityRealization.objects.create(activity=lecture)
        fixed.groups.add(self.parent)
        Allocation.objects.create(timetable=self.timetable, activityRealization=fixed,
            classroom=first.allocations.get().classroom, day='MON', start='10:00')
        plan = self.balancer(max_extra_students=2).preview()
        self.assertFalse(plan.error, plan.error)
        self.assertEqual(plan.loads, {str(first.pk): 3, str(second.pk): 2})
        self.assertEqual(plan.capacity_overruns, {str(first.pk): {'students': 3, 'nominal': 2}})
        self.assertFalse(plan.new_clashes)

    def test_timeout_after_first_solve_preserves_nominal_attendance(self):
        # Exhaust the shared budget before student-day/load refinement. The
        # first real solve must already include the nominal-capacity policy.
        with patch('friprosveta.services.student_schedule_quality.monotonic', side_effect=[0, 0, 2]):
            plan = self.balancer(max_extra_students=2, time_limit=1).preview()
        self.assertFalse(plan.error, plan.error)
        self.assertEqual(sum(plan.loads.values()), 5)
        self.assertFalse(plan.capacity_overruns)
        self.assertFalse(plan.new_clashes)
        with patch('friprosveta.services.student_schedule_quality.monotonic', side_effect=[0, 0, 2]):
            self.balancer(max_extra_students=2, time_limit=1).apply(plan.fingerprint)
        self.assertEqual(sorted(Student.attending([r.pk]).count() for r in self.realizations), [2, 3])

    def test_timeout_restores_missing_attendance_without_avoidable_overflow(self):
        for realization in self.realizations:
            realization.groups.clear()
        with patch('friprosveta.services.student_schedule_quality.monotonic', side_effect=[0, 0, 2]):
            plan = self.balancer(max_extra_students=2, time_limit=1).preview()
        self.assertFalse(plan.error, plan.error)
        self.assertEqual(sum(plan.loads.values()), 5)
        self.assertFalse(plan.capacity_overruns)
        self.assertFalse(Student.attending(self.realizations).exists())

    def test_timeout_retains_only_the_extra_place_needed_for_coverage(self):
        for realization in self.realizations:
            realization.groups.clear()
            realization.intended_size = 2
            realization.save(update_fields=['intended_size'])
        with patch('friprosveta.services.student_schedule_quality.monotonic', side_effect=[0, 0, 2]):
            plan = self.balancer(max_extra_students=2, time_limit=1).preview()
        self.assertFalse(plan.error, plan.error)
        self.assertEqual(sorted(plan.loads.values()), [2, 3])
        self.assertEqual(sum(row['students'] - row['nominal'] for row in plan.capacity_overruns.values()), 1)

    def test_first_feasible_result_cannot_worsen_current_capacity_priority(self):
        solve = cp_model.CpSolver.Solve
        calls = []

        def stop_at_feasible(solver, model):
            calls.append(model)
            # Simulate an early, poor incumbent rather than relying on machine
            # speed. The hard incumbent bound must reject a nominal regression
            # even if the search tries to put everyone in the second section.
            load = next(model.GetIntVarFromProtoIndex(index)
                        for index, var in enumerate(model.Proto().variables)
                        if var.name == f'load_{self.realizations[1].pk}')
            model.Maximize(load)
            self.assertEqual(solve(solver, model), cp_model.OPTIMAL)
            return cp_model.FEASIBLE

        with patch.object(cp_model.CpSolver, 'Solve', stop_at_feasible):
            plan = self.balancer(max_extra_students=2).preview()
        self.assertEqual(len(calls), 1)
        self.assertFalse(plan.error, plan.error)
        self.assertEqual(sum(plan.loads.values()), 5)
        self.assertFalse(plan.capacity_overruns)

    def test_rebalancing_can_use_overflow_when_other_nominal_seats_are_unavailable(self):
        for realization in self.realizations:
            realization.groups.clear()
        self.forbid_tuesday()
        plan = self.balancer(max_extra_students=2).preview()
        self.assertFalse(plan.error, plan.error)
        self.assertEqual(plan.loads, {str(self.realizations[0].pk): 5, str(self.realizations[1].pk): 0})
        self.assertFalse(plan.new_clashes)

    def test_capacity_policy_is_part_of_preview_fingerprint(self):
        plan = self.balancer(max_extra_students=2).preview()
        with self.assertRaisesMessage(BalanceBlocked, 'preview the balance again'):
            self.balancer(max_extra_students=0).apply(plan.fingerprint)

    def test_best_effort_command_preview_and_apply(self):
        self.crowded()
        output = StringIO()
        call_command('balance_exercise_groups', self.timetable.slug, self.subject.code,
                     '--best-effort', '--max-extra-students=1', stdout=output)
        self.assertIn('best-effort published attendance', output.getvalue())
        fingerprint = output.getvalue().split('--fingerprint=')[1].strip()
        call_command('balance_exercise_groups', self.timetable.slug, self.subject.code,
                     '--best-effort', '--max-extra-students=1', '--apply', f'--fingerprint={fingerprint}',
                     stdout=StringIO())
        self.assertEqual(sorted(Student.attending([r.pk]).count() for r in self.realizations), [2, 3])
