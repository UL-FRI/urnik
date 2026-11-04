from django.test import TestCase

from frinajave.models import CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import Activity, Student, StudentEnrollment, Study
from friprosveta.services.exercise_balance_batch import ExerciseBalanceBatch
from friprosveta.services.exercise_enrollment import ExerciseEnrollmentReconciler
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.test_exercise_balancing import ExerciseGroupBalanceFixtures
from timetable.models import ActivityRealization, Allocation, Group, GroupTimePreference, PreferenceSet


class ExerciseEnrollmentTests(ExerciseGroupBalanceFixtures, TestCase):
    def state(self):
        return tuple(list(model.objects.order_by('pk').values()) for model in (
            Group, Student.groups.through, Student.follows.through, Activity.groups.through,
            ActivityRealization.groups.through, Allocation, StudentEnrollment))

    def test_cleanup_removes_only_course_attendance_preserving_shared_membership_and_lectures(self):
        student = self.students[0]
        StudentEnrollment.objects.filter(student=student, subject=self.subject).delete()
        lecture = ActivityRealization.objects.create(activity=Activity.objects.get(subject=self.subject, type='P'))
        lecture.groups.add(self.parent)
        room = self.realizations[0].allocations.get().classroom
        Allocation.objects.create(timetable=self.timetable, activityRealization=lecture,
                                  classroom=room, day='FRI', start='08:00')
        before = self.state()
        preview = ExerciseEnrollmentReconciler(self.timetable).run()
        self.assertEqual(self.state(), before)
        self.assertEqual(preview.removed, [dict(activity=self.activity.pk, realization=self.realizations[0].pk, student=student.pk)])
        result = ExerciseEnrollmentReconciler(self.timetable).run(apply=True)
        self.assertEqual(result.removed, preview.removed)
        self.assertFalse(Student.attending([r.pk for r in self.realizations]).filter(pk=student.pk).exists())
        self.assertTrue(Student.attending([lecture.pk]).filter(pk=student.pk).exists())
        self.assertTrue(Student.attending([self.old[0][1].pk]).filter(pk=student.pk).exists())
        for group, other in self.old:
            self.assertTrue(other.groups.filter(pk=group.pk).exists())
        for row in before[1]:
            self.assertIn(row, self.state()[1])
        self.assertEqual(self.state()[5:], before[5:])
        child = self.realizations[0].groups.get()
        self.assertEqual(child.parent_id, self.old[0][0].pk)
        after = self.state()
        self.assertFalse(ExerciseEnrollmentReconciler(self.timetable).run(apply=True).removed)
        self.assertEqual(self.state(), after)

    def test_pad_enrollment_removes_exercises_even_when_teaching_source_blocks_balance(self):
        pad = Study.objects.create(name='PAD', short_name='PAD')
        StudentEnrollment.objects.filter(student=self.students[0], subject=self.subject).update(study=pad)
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code).delete()
        result = ExerciseBalanceBatch(self.timetable).run(apply=True)
        row = next(row for row in result.activities if row['activity'] == self.activity.pk)
        self.assertEqual(len(row['removed_attendees']), 1)
        self.assertFalse(Student.attending([r.pk for r in self.realizations]).filter(pk=self.students[0].pk).exists())
        self.assertTrue(self.parent.students.filter(pk=self.students[0].pk).exists())

    def test_course_with_no_current_enrollment_is_cleared_without_removing_allocations(self):
        StudentEnrollment.objects.filter(subject=self.subject).delete()
        before_allocations = list(Allocation.objects.values())
        result = ExerciseBalanceBatch(self.timetable).run(apply=True)
        self.assertEqual(sum(len(row['removed_attendees']) for row in result.activities), 5)
        self.assertFalse(Student.attending([r.pk for r in self.realizations]).exists())
        self.assertEqual(list(Allocation.objects.values()), before_allocations)
        self.assertEqual(self.parent.students.count(), 5)

    def test_invalid_explicit_follow_is_removed_while_other_follows_are_preserved(self):
        student = self.students[0]
        StudentEnrollment.objects.filter(student=student, subject=self.subject).delete()
        student.follows.add(self.realizations[0], self.old[0][1])
        result = ExerciseEnrollmentReconciler(self.timetable).run(apply=True)
        self.assertEqual(len(result.removed), 1)
        self.assertEqual(list(student.follows.values_list('pk', flat=True)), [self.old[0][1].pk])
        self.assertTrue(self.old[0][0].students.filter(pk=student.pk).exists())

    def test_final_follow_cannot_silently_restore_group_attendance(self):
        student = self.students[0]
        StudentEnrollment.objects.filter(student=student, subject=self.subject).delete()
        student.follows.add(self.realizations[0])
        result = ExerciseEnrollmentReconciler(self.timetable).run(apply=True)
        self.assertFalse(result.removed)
        self.assertIn('final explicit follow', result.skipped[0]['reason'])
        self.assertEqual(list(student.follows.values_list('pk', flat=True)), [self.realizations[0].pk])
        from friprosveta.services.exercise_balancing import BalanceBlocked
        with self.assertRaisesMessage(BalanceBlocked, 'final explicit follow'):
            self.balancer().preview()

    def test_single_course_preview_lists_and_applies_enrollment_removals(self):
        StudentEnrollment.objects.filter(student=self.students[0], subject=self.subject).delete()
        before = self.state()
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.assertEqual(len(plan.removed_attendees), 1)
        self.assertEqual(self.state(), before)
        self.balancer().apply(plan.fingerprint)
        self.assertFalse(Student.attending([r.pk for r in self.realizations]).filter(pk=self.students[0].pk).exists())
        self.assertTrue(self.old[0][0].students.filter(pk=self.students[0].pk).exists())

    def test_enrollment_children_keep_other_course_attendance_without_artificial_balance_blockers(self):
        StudentEnrollment.objects.filter(student=self.students[0], subject=self.subject).delete()
        for student in self.students:
            StudentEnrollment.objects.create(student=student, subject=self.other, study=self.study,
                groupset=self.groupset, classyear=1, enrollment_type=4)
        room = self.realizations[0].allocations.get().classroom
        Allocation.objects.create(timetable=self.timetable, activityRealization=self.old[0][1],
                                  classroom=room, day='FRI', start='08:00')
        before = set(Student.attending([self.old[0][1].pk]).values_list('pk', flat=True))
        ExerciseEnrollmentReconciler(self.timetable).run(apply=True)
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.balancer().apply(plan.fingerprint)
        self.assertEqual(set(Student.attending([self.old[0][1].pk]).values_list('pk', flat=True)), before)

    def test_enrollment_child_parent_custom_rules_still_block_replacement(self):
        StudentEnrollment.objects.filter(student=self.students[0], subject=self.subject).delete()
        preferences = PreferenceSet.objects.create(name='Custom', slug='custom-enrollment-parent')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=preferences, group=self.old[0][0],
            level='CANT', weight=1, day='FRI', start='07:00', duration=15)
        ExerciseEnrollmentReconciler(self.timetable).run(apply=True)
        from friprosveta.services.exercise_balancing import BalanceBlocked
        with self.assertRaisesMessage(BalanceBlocked, 'custom preferences'):
            self.balancer().preview()

    def unavailable_cohort(self, count):
        rm = Study.objects.create(name='RM', short_name='BUN-RM')
        parent = Group.objects.create(groupset=self.groupset, short_name='1_BUN-RM', name='RM', size=count)
        lecture = Activity.objects.get(subject=self.subject, type='P')
        lecture.groups.add(parent)
        StudentEnrollment.objects.filter(student__in=self.students[:count], subject=self.subject).update(study=rm)
        first, second = self.old[0][0], self.old[1][0]
        first.parent = parent
        first.short_name = '1_BUN-RM_LV_01'
        first.save(update_fields=['parent', 'short_name'])
        first.students.set(self.students[:count])
        second.students.set(self.students[count:])
        preferences = PreferenceSet.objects.create(name='Availability', slug='repair-availability')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=preferences, group=parent,
            level='CANT', weight=1, day='MON', start='07:00', duration=15)

    def test_even_loads_do_not_hide_existing_hard_availability_violations(self):
        self.unavailable_cohort(3)
        result = ExerciseBalanceBatch(self.timetable).run(apply=True)
        row = next(row for row in result.activities if row['activity'] == self.activity.pk)
        self.assertEqual(row['status'], 'balanced')
        self.assertCountEqual(Student.attending([self.realizations[1].pk]), self.students[:3])

    def test_availability_repair_uses_uneven_existing_cycles_without_rewriting_studis(self):
        self.unavailable_cohort(4)
        room = self.realizations[0].allocations.get().classroom
        room.capacity = 4
        room.save(update_fields=['capacity'])
        ActivityRealization.objects.filter(pk__in=[r.pk for r in self.realizations]).update(intended_size=4)
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code).update(cycles=1)
        snapshot = CycleSourceSnapshot.objects.get(subject_code=self.subject.code)
        snapshot.entries[0]['cycles'] = '1'
        snapshot.save(update_fields=['entries'])
        before = self.state()
        preview = ExerciseBalanceBatch(self.timetable).run()
        row = next(row for row in preview.activities if row['activity'] == self.activity.pk)
        self.assertEqual(row['status'], 'repaired', row)
        self.assertEqual(self.state(), before)
        result = ExerciseBalanceBatch(self.timetable).run(apply=True)
        self.assertEqual(next(row for row in result.activities if row['activity'] == self.activity.pk)['status'], 'repaired')
        self.assertCountEqual(Student.attending([self.realizations[1].pk]), self.students[:4])
        self.assertCountEqual(Student.attending([self.realizations[0].pk]), self.students[4:])
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before[5])
        self.assertEqual(TeacherSubjectCycles.objects.get(subject_code=self.subject.code).cycles, 1)
        after = self.state()
        ExerciseBalanceBatch(self.timetable).run(apply=True)
        self.assertEqual(self.state(), after)
