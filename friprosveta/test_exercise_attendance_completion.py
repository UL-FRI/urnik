from unittest.mock import patch

from django.test import TestCase
from ortools.sat.python import cp_model

from frinajave.models import CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import Activity, ExerciseCycleMetadata, Student, StudentEnrollment, Study
from friprosveta.services.exercise_attendance_completion import ExerciseAttendanceCompleter
from friprosveta.services.exercise_balance_batch import ExerciseBalanceBatch
from friprosveta.test_exercise_balancing import ExerciseGroupBalanceFixtures
from timetable.models import (
    ActivityRealization, Allocation, Classroom, ClassroomNResources, Group,
    GroupTimePreference, NRequirementsPerStudent, PreferenceSet, Resource, Tag,
    TagTimePreference, Timetable,
)


class ExerciseAttendanceCompletionTests(ExerciseGroupBalanceFixtures, TestCase):
    def complete(self, *, apply=False):
        return ExerciseAttendanceCompleter(self.timetable).run(apply=apply)

    def state(self):
        return tuple(list(model.objects.order_by('pk').values()) for model in (
            Group, Student.groups.through, Student.follows.through, Activity.groups.through,
            ActivityRealization, ActivityRealization.groups.through, ActivityRealization.teachers.through,
            Allocation, StudentEnrollment, TeacherSubjectCycles, CycleSourceSnapshot,
        ))

    def unassign(self):
        for r in self.realizations:
            r.groups.clear()

    def test_teacherless_cycles_receive_attendance_with_preview_rollback_and_repeatable_apply(self):
        self.unassign()
        for realization in self.realizations:
            realization.teachers.clear()
        before = self.state()
        preview = self.complete()
        self.assertEqual(len(preview.assignments), 5)
        self.assertFalse(preview.remaining)
        self.assertEqual(self.state(), before)
        applied = self.complete(apply=True)
        self.assertEqual(applied.assignments, preview.assignments)
        self.assertEqual(Student.attending(self.realizations).count(), 5)
        after = self.state()
        for index in (2, 4, 6, 7, 8, 9, 10):
            self.assertEqual(before[index], after[index])
        self.assertFalse(self.complete(apply=True).assignments)
        self.assertEqual(self.state(), after)

    def test_teacherless_cycle_uses_conservative_capacity_even_with_old_team_metadata(self):
        self.unassign()
        first, second = self.realizations
        first.teachers.clear()
        first.intended_size = 0
        first.save(update_fields=['intended_size'])
        second.allocations.all().delete()
        room = first.allocations.get().classroom
        room.capacity = 100
        room.save(update_fields=['capacity'])
        metadata = ExerciseCycleMetadata.objects.create(realization=first, instruction_type=2,
                                                        shares={'998': '1', '999': '1'})
        for index in range(15):
            student = Student.objects.create(studentId=f'NOTCH{index:03}', name='Student', surname=str(index))
            StudentEnrollment.objects.create(student=student, subject=self.subject, study=self.study,
                groupset=self.groupset, classyear=1, enrollment_type=4)
            self.parent.students.add(student)
        plan = self.complete(apply=True)
        self.assertEqual(Student.attending([first.pk]).count(), 18)
        self.assertEqual(len(plan.assignments), 18)
        self.assertEqual(len(plan.remaining), 2)
        self.assertFalse(first.teachers.exists())
        metadata.refresh_from_db()
        self.assertEqual(metadata.shares, {'998': '1', '999': '1'})

    def test_large_unplaced_group_is_split_to_fit_actual_seats_without_touching_old_memberships(self):
        self.unassign()
        self.old[0][0].students.add(*self.students)
        self.old[1][0].students.clear()
        self.old[0][0].size = 100
        self.old[0][0].save(update_fields=['size'])
        before = self.state()
        plan = self.complete()
        self.assertEqual(self.state(), before)
        self.assertEqual(len(plan.assignments), 5)
        self.assertEqual(sorted(plan.loads_after.values()), [2, 3])
        self.assertFalse(plan.remaining)
        self.complete(apply=True)
        after = self.state()
        for index in (0, 1, 3, 5):
            self.assertTrue(all(row in after[index] for row in before[index]))
        for index in (2, 4, 6, 7, 8, 9, 10):
            self.assertEqual(before[index], after[index])
        for r in self.realizations:
            group = r.groups.get()
            self.assertEqual(group.parent_id, self.old[0][0].pk)
        self.assertFalse(self.complete(apply=True).assignments)
        self.assertEqual(self.state(), after)

    def test_batch_frees_stale_attendance_seats_before_completing_enrollment(self):
        self.old[0][0].students.set([self.students[0]])
        self.realizations[1].groups.clear()
        outsiders = [Student.objects.create(studentId=f'EXTRA{i:03}', name='Existing', surname='Attendee') for i in range(2)]
        self.old[0][0].students.add(*outsiders)
        # Removing two non-enrolled attendees frees places for all four missing
        # enrolled students while keeping their shared memberships for history.
        before = self.state()
        preview = ExerciseBalanceBatch(self.timetable).run()
        self.assertEqual(preview.restored_memberships, 4)
        self.assertEqual(preview.remaining_memberships, 0)
        self.assertEqual(self.state(), before)
        result = ExerciseBalanceBatch(self.timetable).run(apply=True)
        row = next(row for row in result.activities if row['subject'] == self.subject.code)
        self.assertEqual(row['status'], 'balanced')
        self.assertEqual(row['restored'], 4)
        self.assertEqual(row['missing_after'], 0)
        self.assertEqual(len(row['removed_attendees']), 2)
        self.assertEqual(Student.attending([r.pk for r in self.realizations]).count(), 5)
        self.assertFalse(Student.attending([r.pk for r in self.realizations]).filter(pk__in=[s.pk for s in outsiders]).exists())
        after = self.state()
        for index in (0, 1):
            self.assertTrue(all(row in after[index] for row in before[index]))
        repeated = ExerciseBalanceBatch(self.timetable).run(apply=True)
        self.assertEqual(repeated.restored_memberships, 0)
        self.assertEqual(repeated.remaining_memberships, 0)

    def test_duplicate_attendance_is_pinned_without_blocking_other_students(self):
        for group, _other in self.old:
            group.students.set([self.students[0]])
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 4)
        self.assertFalse(plan.remaining)
        for r in self.realizations:
            self.assertTrue(Student.attending([r.pk]).filter(pk=self.students[0].pk).exists())
            self.assertEqual(Student.attending([r.pk]).count(), 3)

    def test_joint_solver_does_not_let_one_courses_choice_block_another(self):
        self.unassign()
        room = self.realizations[0].allocations.get().classroom
        room.capacity = 5
        room.save(update_fields=['capacity'])
        for r in self.realizations:
            r.intended_size = 5
            r.save(update_fields=['intended_size'])
        lecture = Activity.objects.get(subject=self.subject, type='P')
        other_lecture = Activity.objects.create(activityset=self.activityset, subject=self.other,
            lecture_type=lecture.lecture_type, type='P', duration=2, name='Other lecture')
        other_lecture.groups.add(self.parent)
        for student in self.students:
            StudentEnrollment.objects.create(student=student, subject=self.other, study=self.study,
                groupset=self.groupset, classyear=1, enrollment_type=4)
        other_cycle = self.old[0][1]
        other_cycle.groups.clear()
        other_cycle.teachers.set(self.realizations[0].teachers.all())
        other_room = Classroom.objects.create(location=room.location, name='Other room', short_name='OTHER', capacity=5)
        Allocation.objects.create(timetable=self.timetable, activityRealization=other_cycle,
            classroom=other_room, day='MON', start='08:00')
        plan = self.complete(apply=True)
        self.assertEqual(plan.solver_status, 'OPTIMAL')
        self.assertEqual(len(plan.assignments), 10)
        self.assertFalse(plan.remaining)
        self.assertFalse(Student.attending([self.realizations[0].pk]).exists())
        self.assertEqual(Student.attending([self.realizations[1].pk]).count(), 5)
        self.assertEqual(Student.attending([other_cycle.pk]).count(), 5)

    def test_unplaceable_student_does_not_block_others_and_inherited_tag_rules_are_preserved(self):
        self.unassign()
        for realization in self.realizations:
            realization.teachers.clear()
        prefs = PreferenceSet.objects.create(name='Availability', slug='completion-availability')
        self.timetable.preferenceset = prefs
        self.timetable.save(update_fields=['preferenceset'])
        blocked = self.old[0][0]
        GroupTimePreference.objects.create(preferenceset=prefs, group=blocked,
            day='MON', start='08:00', duration=2, level='CANT')
        tag = Tag.objects.create(name='Tuesday unavailable')
        tag.groups.add(blocked)
        TagTimePreference.objects.create(preferenceset=prefs, tag=tag,
            day='TUE', start='08:00', duration=2, level='HATE')
        plan = self.complete(apply=True)
        self.assertEqual({row['student'] for row in plan.assignments}, {s.pk for s in self.students[3:]})
        self.assertEqual({row['student'] for row in plan.remaining}, {s.pk for s in self.students[:3]})
        for row in plan.assignments:
            child = Group.objects.get(realizations__pk=row['realization'], students__pk=row['student'])
            self.assertEqual(child.parent_id, self.old[1][0].pk)

    def test_explicit_follows_and_pad_enrollments_are_not_overridden(self):
        self.unassign()
        self.students[0].follows.add(self.old[0][1])
        pad = Study.objects.create(short_name='PAD', name='PAD')
        StudentEnrollment.objects.filter(student=self.students[1], subject=self.subject).update(study=pad)
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 3)
        self.assertEqual([row['student'] for row in plan.remaining], [self.students[0].pk])
        self.assertFalse(any(row['student'] == self.students[1].pk for row in plan.assignments))
        self.assertEqual(list(self.students[0].follows.all()), [self.old[0][1]])

    def test_resources_and_intended_section_size_bound_actual_headcounts(self):
        self.unassign()
        for realization in self.realizations:
            realization.teachers.clear()
        computers = Resource.objects.create(name='Computers')
        room = self.realizations[0].allocations.get().classroom
        ClassroomNResources.objects.create(classroom=room, resource=computers, n=2)
        NRequirementsPerStudent.objects.create(activity=self.activity, resource=computers, n=1)
        self.realizations[0].intended_size = 1
        self.realizations[0].save(update_fields=['intended_size'])
        plan = self.complete(apply=True)
        self.assertEqual(sorted(plan.loads_after.values()), [1, 2])
        self.assertEqual(len(plan.remaining), 2)

    def test_timeout_after_first_solve_uses_nominal_seats_before_extra_places(self):
        self.unassign()
        before = self.state()
        with patch('friprosveta.services.exercise_attendance_completion.monotonic', side_effect=[0, 2]):
            plan = ExerciseAttendanceCompleter(self.timetable, max_extra_students=2, time_limit=1).run()
        self.assertEqual(len(plan.assignments), 5)
        self.assertFalse(plan.remaining)
        self.assertFalse(plan.capacity_overruns)
        self.assertEqual(self.state(), before)
        with patch('friprosveta.services.exercise_attendance_completion.monotonic', side_effect=[0, 2]):
            applied = ExerciseAttendanceCompleter(self.timetable, max_extra_students=2, time_limit=1).run(apply=True)
        self.assertEqual(applied.assignments, plan.assignments)
        self.assertEqual(sorted(Student.attending([r.pk]).count() for r in self.realizations), [2, 3])

    def test_timeout_does_not_sacrifice_coverage_to_avoid_necessary_extra_place(self):
        self.unassign()
        for realization in self.realizations:
            realization.intended_size = 2
            realization.save(update_fields=['intended_size'])
        with patch('friprosveta.services.exercise_attendance_completion.monotonic', side_effect=[0, 2]):
            plan = ExerciseAttendanceCompleter(self.timetable, max_extra_students=2, time_limit=1).run(apply=True)
        self.assertEqual(len(plan.assignments), 5)
        self.assertFalse(plan.remaining)
        self.assertEqual(sorted(plan.loads_after.values()), [2, 3])
        self.assertEqual(sum(row['students'] - row['nominal'] for row in plan.capacity_overruns.values()), 1)

    def test_load_refinement_timeout_retains_capacity_aware_assignment(self):
        self.unassign()
        solve = cp_model.CpSolver.Solve
        calls = []

        def timeout_refinement(solver, model):
            calls.append(model)
            return solve(solver, model) if len(calls) == 1 else cp_model.UNKNOWN

        with patch.object(cp_model.CpSolver, 'Solve', timeout_refinement):
            plan = ExerciseAttendanceCompleter(self.timetable, max_extra_students=2).run()
        self.assertEqual(len(calls), 2)
        self.assertEqual(len(plan.assignments), 5)
        self.assertFalse(plan.capacity_overruns)

    def test_first_feasible_solve_already_optimizes_nominal_capacity(self):
        self.unassign()
        solve = cp_model.CpSolver.Solve
        calls = []

        def report_feasible(solver, model):
            calls.append(model)
            self.assertEqual(solve(solver, model), cp_model.OPTIMAL)
            return cp_model.FEASIBLE

        with patch.object(cp_model.CpSolver, 'Solve', report_feasible):
            plan = ExerciseAttendanceCompleter(self.timetable, max_extra_students=2).run()
        self.assertEqual(len(calls), 1)
        self.assertEqual(plan.solver_status, 'FEASIBLE')
        self.assertEqual(len(plan.assignments), 5)
        self.assertFalse(plan.capacity_overruns)

    def test_stale_planned_sizes_on_allocated_groups_do_not_reserve_empty_seats(self):
        self.old[0][0].students.set([self.students[0]])
        self.old[0][0].size = 100
        self.old[0][0].save(update_fields=['size'])
        self.realizations[1].groups.clear()
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 4)
        self.assertFalse(plan.remaining)
        self.assertEqual(sorted(plan.loads_after.values()), [2, 3])
        self.old[0][0].refresh_from_db()
        self.assertEqual(self.old[0][0].size, 100)

    def test_invalid_teaching_metadata_blocks_only_its_section(self):
        self.unassign()
        teacher = self.realizations[0].teachers.get()
        ExerciseCycleMetadata.objects.create(realization=self.realizations[0], instruction_type=2,
                                             shares={str(teacher.pk): '2'})
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 3)
        self.assertEqual({row['realization'] for row in plan.assignments}, {self.realizations[1].pk})
        self.assertEqual(len(plan.remaining), 2)

    def test_inherited_lecture_hour_limit_does_not_block_exercise_completion(self):
        from timetable.models import SolverConstraint
        self.unassign()
        rule = SolverConstraint.objects.create(timetable=self.timetable, name='Lecture hours only',
            constraint_type='MAXLECTUREHOURSDAY', active=True, hard=True, value=6)
        rule.groups.add(self.parent)
        lecture = Activity.objects.get(subject=self.subject, type='P')
        realization = ActivityRealization.objects.create(activity=lecture)
        realization.groups.add(self.parent)
        Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
            classroom=self.realizations[0].allocations.get().classroom, day='WED', start='08:00')
        before = list(Allocation.objects.order_by('pk').values())
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 5)
        self.assertFalse(plan.remaining)
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        self.assertEqual(Student.attending([realization.pk]).count(), 5)
        self.assertEqual(list(rule.groups.all()), [self.parent])
        self.assertFalse(self.complete(apply=True).assignments)

    def test_exercise_relevant_rule_still_blocks_with_a_lecture_only_rule_present(self):
        from timetable.models import SolverConstraint
        self.unassign()
        for kind in ('MAXLECTUREHOURSDAY', 'MAXHOURSDAY'):
            rule = SolverConstraint.objects.create(timetable=self.timetable, name=kind,
                constraint_type=kind, active=True, hard=True, value=6)
            rule.groups.add(self.parent)
        plan = self.complete(apply=True)
        self.assertFalse(plan.assignments)
        self.assertEqual(len(plan.remaining), 5)
        self.assertTrue(all('Inherited custom group rules' in row['reasons'][0] for row in plan.remaining))

    def test_reused_attendance_group_honors_manual_descendant_reservations(self):
        self.unassign()
        completer = ExerciseAttendanceCompleter(self.timetable)
        completer._load()
        parent = self.old[0][0]
        first = self.realizations[0]
        name, _group, _error = completer._target(self.activity.pk, first.pk, parent.pk)
        reuse = Group.objects.create(groupset=self.groupset, parent=parent, short_name=name, name='Attendance', size=3)
        self.activity.groups.add(reuse)
        first.groups.add(reuse)
        child = Group.objects.create(groupset=self.groupset, parent=reuse, short_name='manual-child', name='Manual child', size=0)
        other = self.old[0][1]
        other.groups.set([child])
        Allocation.objects.create(timetable=self.timetable, activityRealization=other,
            classroom=first.allocations.get().classroom, day='MON', start='08:00')
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 5)
        self.assertFalse(reuse.students.exists())
        self.assertEqual({row['realization'] for row in plan.assignments if row['student'] in
                          {s.pk for s in self.students[:3]}}, {self.realizations[1].pk})

    def test_respected_timetable_clashes_block_only_affected_students(self):
        self.unassign()
        for realization in self.realizations:
            realization.teachers.clear()
        other = Timetable.objects.create(name='Respected', slug='completion-respected')
        self.timetable.respects.add(other)
        group = Group.objects.create(groupset=self.groupset, short_name='other-schedule', name='Other schedule', size=1)
        group.students.add(self.students[0])
        realization = self.old[0][1]
        realization.groups.set([group])
        for day in ('MON', 'TUE'):
            Allocation.objects.create(timetable=other, activityRealization=realization,
                classroom=self.realizations[0].allocations.get().classroom, day=day, start='08:00')
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 4)
        self.assertEqual([row['student'] for row in plan.remaining], [self.students[0].pk])

    def test_cycle_revision_mismatch_does_not_block_using_existing_safe_places(self):
        self.unassign()
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code).update(cycles=20)
        before = list(TeacherSubjectCycles.objects.values())
        result = ExerciseBalanceBatch(self.timetable).run(apply=True)
        row = next(row for row in result.activities if row['subject'] == self.subject.code)
        self.assertEqual(row['status'], 'rebalanced')
        self.assertEqual(row['restored'], 5)
        self.assertIn('Studis revision', row['balance_reason'])
        self.assertEqual(list(TeacherSubjectCycles.objects.values()), before)

    def test_independent_manual_activities_do_not_imply_every_student_must_attend_both(self):
        self.unassign()
        Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=self.activity.lecture_type, type='LV', duration=2, name='Independent manual lab')
        before = self.state()
        plan = self.complete(apply=True)
        self.assertFalse(plan.assignments)
        self.assertEqual(len(plan.remaining), 10)
        self.assertTrue(all('Multiple exercise activities' in row['reasons'][0] for row in plan.remaining))
        self.assertEqual(self.state(), before)

    def test_foreign_allocation_blocks_only_its_own_section(self):
        self.unassign()
        other = Timetable.objects.create(name='Other', slug='completion-other')
        Allocation.objects.create(timetable=other, activityRealization=self.realizations[0],
            classroom=self.realizations[0].allocations.get().classroom, day='FRI', start='10:00')
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 3)
        self.assertEqual({row['realization'] for row in plan.assignments}, {self.realizations[1].pk})
        self.assertFalse(self.realizations[0].groups.exists())

    def test_regular_students_with_stale_pad_groups_can_use_their_current_lecture_parent(self):
        self.unassign()
        for group, _other in self.old:
            group.students.clear()
        pad_group = Group.objects.create(groupset=self.groupset, short_name='BAL_PAD_LV_01', name='Old PAD', size=5)
        pad_group.students.add(*self.students)
        self.activity.groups.add(pad_group)
        plan = self.complete(apply=True)
        self.assertEqual(len(plan.assignments), 5)
        self.assertTrue(all(row['parent'] == self.parent.pk for row in plan.assignments))
        self.assertEqual(pad_group.students.count(), 5)

    def test_post_write_verification_failure_rolls_back_new_memberships_and_links(self):
        self.unassign()
        before = self.state()
        # Inject after the real write so the transaction must undo created groups.
        original = ExerciseAttendanceCompleter._commit
        def fail(completer, plan):
            original(completer, plan)
            raise ValueError('Verification failed')
        with patch.object(ExerciseAttendanceCompleter, '_commit', fail), self.assertRaises(ValueError):
            self.complete(apply=True)
        self.assertEqual(self.state(), before)
