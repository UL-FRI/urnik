from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from frinajave.models import CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import Activity, LectureType, Student, StudentEnrollment
from friprosveta.services.exercise_balance_batch import ExerciseBalanceBatch
from friprosveta.services.exercise_balancing import BalanceBlocked, ExerciseGroupBalancer
from friprosveta.test_exercise_balancing import ExerciseGroupBalanceFixtures
from timetable.models import ActivityRealization, Allocation, Classroom, Group


class ExerciseBalanceBatchTests(ExerciseGroupBalanceFixtures, TestCase):
    def state(self):
        return tuple(list(model.objects.order_by('pk').values()) for model in (
            Group, Student.groups.through, Student.follows.through, Activity.groups.through,
            ActivityRealization, ActivityRealization.groups.through, ActivityRealization.teachers.through,
            Allocation, StudentEnrollment, TeacherSubjectCycles, CycleSourceSnapshot,
        ))

    def row(self, result, code='BAL'):
        return next(row for row in result.activities if row['subject'] == code)

    def batch(self, **kwargs):
        return ExerciseBalanceBatch(self.timetable, **kwargs)

    def unassign_students(self):
        self.realizations[1].groups.clear()
        for group, _r in self.old:
            group.size = 100
            group.save(update_fields=['size'])

    def test_teacherless_published_cycles_can_be_balanced_and_then_left_unchanged(self):
        self.unassign_students()
        for realization in self.realizations:
            realization.teachers.clear()
        before = self.state()
        preview = self.batch().run()
        self.assertEqual(self.row(preview)['status'], 'balanced')
        self.assertEqual(preview.restored_memberships, 2)
        self.assertEqual(self.state(), before)
        result = self.batch().run(apply=True)
        self.assertEqual(self.row(result)['status'], 'balanced')
        self.assertEqual(result.restored_memberships, 2)
        self.assertFalse(result.remaining)
        self.assertEqual(Student.attending(self.realizations).count(), 5)
        after = self.state()
        for index in (2, 4, 6, 7, 8, 9, 10):
            self.assertEqual(before[index], after[index])
        again = self.batch().run(apply=True)
        self.assertEqual(self.row(again)['status'], 'unchanged')
        self.assertEqual(self.state(), after)

    def test_preview_rolls_back_and_apply_restores_missing_attendance_repeatably(self):
        self.unassign_students()
        ActivityRealization.objects.create(activity=self.activity, intended_size=18)
        before = self.state()
        preview = self.batch().run()
        self.assertEqual(self.state(), before)
        self.assertEqual(self.row(preview)['status'], 'balanced')
        self.assertEqual(preview.restored_memberships, 2)
        applied = self.batch().run(apply=True)
        self.assertEqual(self.row(applied)['loads_after'], self.row(preview)['loads_after'])
        self.assertEqual(applied.restored_students, {s.pk for s in self.students[3:]})
        actual = [sid for r in self.realizations for sid in Student.attending([r.pk]).values_list('pk', flat=True)]
        self.assertCountEqual(actual, [s.pk for s in self.students])
        # All original memberships, other-course links, teachers, allocations,
        # source credits and enrollments survive the course-specific split.
        after = self.state()
        self.assertTrue(all(row in after[1] for row in before[1]))
        for index in (2, 4, 6, 7, 8, 9, 10):
            self.assertEqual(before[index], after[index])
        for group, other in self.old:
            self.assertTrue(other.groups.filter(pk=group.pk).exists())
        again = self.batch().run(apply=True)
        self.assertEqual(self.row(again)['status'], 'unchanged')
        self.assertEqual(again.restored_memberships, 0)
        self.assertEqual(self.state(), after)

    def test_later_course_sees_earlier_proposed_assignments_in_preview_and_apply(self):
        self.unassign_students()
        lecture = Activity.objects.get(subject=self.subject, type='P')
        other_lecture = Activity.objects.create(activityset=self.activityset, subject=self.other,
            lecture_type=lecture.lecture_type, type='P', duration=2, name='Other lecture')
        other_lecture.groups.add(self.parent)
        source = TeacherSubjectCycles.objects.get(subject_code=self.subject.code)
        TeacherSubjectCycles.objects.create(timetable_set=source.timetable_set, subject_code=self.other.code,
            teacher_code=source.teacher_code, lecture_type=source.lecture_type, instruction_type=1, cycles=2)
        snapshot = CycleSourceSnapshot.objects.get(subject_code=self.subject.code)
        CycleSourceSnapshot.objects.create(timetable_set=snapshot.timetable_set, subject_code=self.other.code,
            year=snapshot.year, semester=snapshot.semester, revision='other-source', entries=snapshot.entries)
        for student in self.students:
            StudentEnrollment.objects.create(student=student, subject=self.other, study=self.study,
                groupset=self.groupset, classyear=1, enrollment_type=4)
        room = self.realizations[0].allocations.get().classroom
        other_room = Classroom.objects.create(location=room.location, name='Other lab', short_name='OTHER', capacity=3)
        for index, (_group, realization) in enumerate(self.old):
            realization.groups.clear()
            realization.teachers.set(self.realizations[0].teachers.all())
            Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                classroom=other_room, day=('MON', 'TUE')[index], start='08:00')
        before = self.state()
        preview = self.batch().run()
        self.assertEqual(self.state(), before)
        self.assertEqual([row['status'] for row in preview.activities], ['balanced', 'balanced'])
        self.assertEqual(preview.restored_memberships, 7)
        applied = self.batch().run(apply=True)
        self.assertEqual([row['loads_after'] for row in applied.activities],
                         [row['loads_after'] for row in preview.activities])
        for student in self.students:
            placements = [a for a in Allocation.objects.filter(timetable=self.timetable)
                          if Student.attending([a.activityRealization_id]).filter(pk=student.pk).exists()]
            self.assertEqual(len(placements), 2)
            self.assertEqual({a.day for a in placements}, {'MON', 'TUE'})

    def test_blocked_course_is_reported_while_other_course_is_applied(self):
        self.unassign_students()
        for student in self.students:
            StudentEnrollment.objects.create(student=student, subject=self.other, study=self.study,
                groupset=self.groupset, classyear=1, enrollment_type=4)
        result = self.batch().run(apply=True)
        self.assertEqual(self.row(result)['status'], 'balanced')
        self.assertEqual(self.row(result, 'OTHER')['status'], 'unresolved')
        self.assertEqual(self.row(result, 'OTHER')['missing'], 5)
        self.assertEqual(result.restored_memberships, 2)
        self.assertEqual(result.remaining_memberships, 5)

    def test_failed_balance_write_rolls_back_before_coverage_fallback(self):
        self.unassign_students()
        before = self.state()
        commit = ExerciseGroupBalancer._commit

        def failed_commit(balancer, plan):
            commit(balancer, plan)
            raise BalanceBlocked('Attendance verification failed')

        with patch.object(ExerciseGroupBalancer, '_commit', failed_commit):
            result = self.batch().run(apply=True)
        self.assertIn('verification failed', self.row(result)['balance_reason'])
        self.assertEqual(self.row(result)['status'], 'covered')
        self.assertFalse(Group.objects.filter(short_name__contains='_LV_BAL_BAL_').exists())
        after = self.state()
        for index in (0, 1, 3, 5):
            self.assertTrue(all(row in after[index] for row in before[index]))
        for index in (2, 4, 6, 7, 8, 9, 10):
            self.assertEqual(before[index], after[index])

    def test_missing_teachers_do_not_trigger_rebalancing_of_covered_students(self):
        for realization in self.realizations:
            realization.teachers.clear()
        before = self.state()
        with patch.object(ExerciseBalanceBatch, '_course', side_effect=AssertionError('Already covered')):
            result = self.batch().run(apply=True)
        self.assertEqual(self.row(result)['status'], 'unchanged')
        self.assertEqual(result.remaining_memberships, 0)
        self.assertEqual(self.state(), before)

    def test_near_equal_loads_still_correct_avoidable_nominal_overflow(self):
        first, second = self.realizations
        first.intended_size = 2
        first.save(update_fields=['intended_size'])
        # Actual loads 3/2 look balanced, but nominal limits are 2/3. The
        # allowance must not let the shortcut retain this avoidable overload.
        before = self.state()
        preview = self.batch(max_extra_students=2).run()
        self.assertEqual(self.state(), before)
        self.assertEqual(self.row(preview)['loads_after'], {str(first.pk): 2, str(second.pk): 3})
        self.assertFalse(self.row(preview)['capacity_overruns'])
        result = self.batch(max_extra_students=2).run(apply=True)
        self.assertEqual(self.row(result)['loads_after'], self.row(preview)['loads_after'])
        self.assertEqual(Student.attending([first.pk]).count(), 2)
        self.assertEqual(Student.attending([second.pk]).count(), 3)
        after = self.state()
        again = self.batch(max_extra_students=2).run(apply=True)
        self.assertEqual(self.row(again)['status'], 'unchanged')
        self.assertEqual(self.state(), after)

    def test_duplicate_regular_attendance_is_preserved_but_unenrolled_attendance_is_removed(self):
        before = self.state()
        self.realizations[1].groups.add(self.old[0][0])
        duplicate = self.state()
        result = self.batch().run(apply=True)
        self.assertEqual(self.row(result)['status'], 'unresolved')
        self.assertIn('multiple exercise cycles', self.row(result)['reason'])
        self.assertEqual(self.state(), duplicate)
        self.realizations[1].groups.remove(self.old[0][0])
        self.assertEqual(self.state(), before)
        StudentEnrollment.objects.filter(student=self.students[0], subject=self.subject).delete()
        result = self.batch().run(apply=True)
        self.assertEqual(len(self.row(result)['removed_attendees']), 1)
        self.assertFalse(Student.attending([r.pk for r in self.realizations]).filter(pk=self.students[0].pk).exists())
        self.assertTrue(self.old[0][0].students.filter(pk=self.students[0].pk).exists())
        self.assertTrue(self.old[0][1].groups.filter(pk=self.old[0][0].pk).exists())

    def test_new_clashes_require_single_course_confirmation(self):
        for student in self.students:
            StudentEnrollment.objects.create(student=student, subject=self.other, study=self.study,
                groupset=self.groupset, classyear=1, enrollment_type=4)
        first, other = self.old[0]
        second, _other = self.old[1]
        second.students.remove(self.students[3])
        first.students.add(self.students[3])
        room = self.realizations[0].allocations.get().classroom
        room.capacity = 4
        room.save(update_fields=['capacity'])
        other_room = Classroom.objects.create(location=room.location, name='Conflict', short_name='CONFLICT', capacity=20)
        Allocation.objects.create(timetable=self.timetable, activityRealization=other,
            classroom=other_room, day='TUE', start='08:00')
        before = self.state()
        result = self.batch().run(apply=True)
        self.assertIn('requires confirmation', self.row(result)['reason'])
        self.assertEqual(self.state(), before)

    def test_prosto_teaching_style_is_resolved_from_missing_source_teacher(self):
        self.unassign_students()
        teacher = self.realizations[0].teachers.get()
        teacher.code = '000001'
        teacher.save(update_fields=['code'])
        teacher.user.first_name = teacher.user.last_name = 'PROSTO'
        teacher.user.save(update_fields=['first_name', 'last_name'])
        result = self.batch().run(apply=True)
        self.assertEqual(self.row(result)['status'], 'balanced')

    def test_default_batch_includes_av_and_type_filter_is_honored(self):
        lv = self.activity.lecture_type
        av = LectureType.objects.create(short_name='AV', name='Tutorial', duration=2)
        self.activity.type = 'AV'
        self.activity.lecture_type = av
        self.activity.save(update_fields=['type', 'lecture_type'])
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code, lecture_type=lv.pk).update(lecture_type=av.pk)
        snapshot = CycleSourceSnapshot.objects.get(subject_code=self.subject.code)
        snapshot.entries[0]['type'] = 'AV'
        snapshot.save(update_fields=['entries'])
        self.unassign_students()
        filtered = self.batch(kinds=('LV',)).run(apply=True)
        self.assertNotIn('BAL', {row['subject'] for row in filtered.activities})
        result = self.batch().run(apply=True)
        self.assertEqual(self.row(result)['type'], 'AV')
        self.assertEqual(self.row(result)['status'], 'balanced')

    def test_cli_batch_preview_apply_and_invalid_options(self):
        self.unassign_students()
        before = self.state()
        output = StringIO()
        call_command('balance_exercise_groups', self.timetable.slug, '--all-subjects', stdout=output)
        self.assertEqual(self.state(), before)
        self.assertIn('simulation rolled back', output.getvalue())
        self.assertIn('2 exercise assignments', output.getvalue())
        call_command('balance_exercise_groups', self.timetable.slug, '--all-subjects', '--apply', stdout=StringIO())
        self.assertEqual(Student.attending([r.pk for r in self.realizations]).count(), 5)
        for args in ([], ['--all-subjects', '--accept-clashes'], ['BAL', '--all-subjects']):
            with self.subTest(args=args), self.assertRaises(CommandError):
                call_command('balance_exercise_groups', self.timetable.slug, *args, stdout=StringIO())
