from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from friprosveta.models import Activity, Student, StudentEnrollment, Study, Subject
from friprosveta.services.lecture_memberships import LectureMembershipPreparer
from friprosveta import test_pad_exercise_cleanup as pad_fixtures
from timetable.models import ActivityRealization, Allocation, Group, GroupTimePreference, PreferenceSet, Timetable


class LectureMembershipTests(TestCase):
    place = pad_fixtures.PadExerciseCleanupTests.place

    def setUp(self):
        pad_fixtures.PadExerciseCleanupTests.setUp(self)
        self.lecture_cycle.groups.add(self.pad)
        self.exercise_cycle.groups.clear()

    def run_plan(self, **kwargs):
        return LectureMembershipPreparer(self.timetable, **kwargs).run(apply=True)

    def state(self):
        return {model._meta.label: list(model.objects.order_by('pk').values()) for model in (
            Group, Student.groups.through, Student.follows.through, Activity.groups.through,
            ActivityRealization, ActivityRealization.groups.through, ActivityRealization.teachers.through,
            Allocation, StudentEnrollment,
        )}

    def test_pad_lecture_membership_is_prepared_without_any_exercise_membership(self):
        self.student.groups.clear()
        before = self.state()
        preview = LectureMembershipPreparer(self.timetable).run()
        self.assertEqual(self.state(), before)
        self.assertEqual(len(preview.additions), 1)
        self.assertFalse(preview.remaining)
        self.run_plan()
        self.assertTrue(Student.attending([self.lecture_cycle.pk]).filter(pk=self.student.pk).exists())
        self.assertFalse(Student.attending([self.exercise_cycle.pk]).filter(pk=self.student.pk).exists())
        after = self.state()
        changed = Student.groups.through._meta.label
        for key in before:
            if key != changed:
                self.assertEqual(before[key], after[key])
        self.assertTrue(all(row in after[changed] for row in before[changed]))
        self.assertFalse(self.run_plan().additions)
        self.assertEqual(self.state(), after)

    def test_regular_lecture_membership_does_not_depend_on_exercise_groups(self):
        study = Study.objects.create(short_name='BUN-RI', name='Regular')
        StudentEnrollment.objects.filter(student=self.student).update(study=study, classyear=1)
        plan = self.run_plan()
        self.assertEqual(plan.additions[0]['group'], self.regular.pk)
        self.assertTrue(self.regular.students.filter(pk=self.student.pk).exists())
        self.assertFalse(self.pad.students.exists())

    def test_capacity_is_not_a_lecture_enrollment_limit_and_group_sizes_only_increase(self):
        existing = Student.objects.create(studentId='EXISTING', name='Existing', surname='Member')
        self.pad.students.add(existing)
        self.room.capacity = 1
        self.room.save(update_fields=['capacity'])
        self.run_plan()
        self.assertEqual(self.pad.students.count(), 2)
        self.pad.refresh_from_db()
        self.assertEqual(self.pad.size, 2)
        self.assertTrue(self.pad.students.filter(pk=existing.pk).exists())

    def test_follows_override_is_reported_and_unchanged(self):
        self.student.follows.add(self.exercise_cycle)
        before = self.state()
        plan = self.run_plan()
        self.assertFalse(plan.additions)
        self.assertIn('Explicit follows', plan.remaining[0]['reason'])
        self.assertEqual(self.state(), before)

    def test_direct_realization_group_link_is_enough(self):
        self.lecture.groups.remove(self.pad)
        self.assertEqual(len(self.run_plan().additions), 1)
        self.assertFalse(self.lecture.groups.filter(pk=self.pad.pk).exists())

    def test_missing_and_ambiguous_pad_groups_are_reported(self):
        self.lecture_cycle.groups.remove(self.pad)
        self.assertIn('No unique', self.run_plan().remaining[0]['reason'])
        self.lecture_cycle.groups.add(self.pad)
        duplicate = Group.objects.create(groupset=self.groupset, short_name=self.pad.short_name, name='Ambiguous', size=1)
        self.lecture_cycle.groups.add(duplicate)
        self.assertIn('No unique', self.run_plan().remaining[0]['reason'])
        self.assertFalse(self.pad.students.exists())

    def test_exercise_links_must_be_cleaned_before_adding_lecture_members(self):
        self.exercise_cycle.groups.add(self.pad)
        before = self.state()
        plan = self.run_plan()
        self.assertIn('shared with exercises', plan.remaining[0]['reason'])
        self.assertEqual(self.state(), before)

    def test_shared_group_requires_enrollment_in_every_linked_lecture(self):
        other = Subject.objects.create(code='OTHER', name='Other')
        lecture = Activity.objects.create(activityset=self.activityset, subject=other,
            lecture_type=self.lecture.lecture_type, type='P', duration=2, name='Other lecture')
        self.place(lecture, self.pad, 'THU', '10:00')
        self.assertIn('without matching enrollment', self.run_plan().remaining[0]['reason'])
        enrollment = StudentEnrollment.objects.get(student=self.student)
        StudentEnrollment.objects.create(student=self.student, subject=other, groupset=self.groupset,
            study=enrollment.study, classyear=enrollment.classyear, enrollment_type=5)
        plan = self.run_plan()
        self.assertEqual(len(plan.additions), 1)
        self.assertEqual(len(plan.restored), 2)

    def test_shared_foreign_lecture_membership_is_not_modified(self):
        other = Timetable.objects.create(name='Elsewhere', slug='elsewhere')
        Allocation.objects.create(timetable=other, activityRealization=self.lecture_cycle,
            classroom=self.room, day='FRI', start='08:00')
        plan = self.run_plan()
        self.assertIn('another timetable', plan.remaining[0]['reason'])
        self.assertFalse(self.pad.students.exists())

    def test_new_regular_student_clashes_need_explicit_confirmation(self):
        study = Study.objects.create(short_name='BUN-RI', name='Regular')
        StudentEnrollment.objects.filter(student=self.student).update(study=study, classyear=1)
        self.exercise_cycle.groups.add(self.child)
        allocation = self.exercise_cycle.allocations.get()
        allocation.day = 'MON'
        allocation.save(update_fields=['day'])
        before = self.state()
        plan = self.run_plan()
        self.assertFalse(plan.additions)
        self.assertIn('--accept-clashes', plan.remaining[0]['reason'])
        self.assertEqual(self.state(), before)
        preview = LectureMembershipPreparer(self.timetable, accept_clashes=True).run()
        self.assertEqual(len(preview.new_clashes), 1)
        self.assertEqual(self.state(), before)
        applied = self.run_plan(accept_clashes=True)
        self.assertEqual(applied.new_clashes, preview.new_clashes)
        self.assertTrue(self.regular.students.filter(pk=self.student.pk).exists())

    def test_two_overlapping_pad_lectures_are_both_shown_and_clashes_reported(self):
        other = Subject.objects.create(code='ZZOTHER', name='Other')
        lecture = Activity.objects.create(activityset=self.activityset, subject=other,
            lecture_type=self.lecture.lecture_type, type='P', duration=2, name='Other lecture')
        group = Group.objects.create(groupset=self.groupset, short_name='ZZOTHER_PAD', name='Other PAD', size=1)
        self.place(lecture, group, 'MON', '08:00')
        enrollment = StudentEnrollment.objects.get(student=self.student)
        StudentEnrollment.objects.create(student=self.student, subject=other, groupset=self.groupset,
            study=enrollment.study, classyear=enrollment.classyear, enrollment_type=5)
        plan = self.run_plan()
        self.assertEqual(len(plan.restored), 2)
        self.assertFalse(plan.remaining)
        self.assertEqual(len(plan.new_clashes), 1)
        self.assertTrue(group.students.filter(pk=self.student.pk).exists())
        self.assertTrue(self.pad.students.filter(pk=self.student.pk).exists())
        self.assertFalse(self.run_plan().additions)

    def test_regular_inherited_unavailability_is_respected(self):
        study = Study.objects.create(short_name='BUN-RI', name='Regular')
        StudentEnrollment.objects.filter(student=self.student).update(study=study, classyear=1)
        prefs = PreferenceSet.objects.create(name='Preferences', slug='lecture-memberships')
        self.timetable.preferenceset = prefs
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=prefs, group=self.regular,
            day='MON', start='08:00', duration=2, level='CANT')
        plan = self.run_plan()
        self.assertIn('availability', plan.remaining[0]['reason'])
        self.assertFalse(plan.additions)

    def test_pad_membership_ignores_inherited_unavailability_and_existing_clash(self):
        prefs = PreferenceSet.objects.create(name='Preferences', slug='pad-lecture-memberships')
        self.timetable.preferenceset = prefs
        self.timetable.save(update_fields=['preferenceset'])
        parent = Group.objects.create(groupset=self.groupset, short_name='PAD_PARENT', name='Parent')
        self.pad.parent = parent
        self.pad.save(update_fields=['parent'])
        GroupTimePreference.objects.create(preferenceset=prefs, group=parent,
            day='MON', start='08:00', duration=2, level='CANT')
        self.exercise_cycle.groups.add(self.child)
        self.exercise_cycle.allocations.update(day='MON')
        before = self.state()
        preview = LectureMembershipPreparer(self.timetable).run()
        self.assertEqual(self.state(), before)
        self.assertEqual(len(preview.additions), 1)
        self.assertEqual(len(preview.new_clashes), 1)
        applied = self.run_plan()
        self.assertFalse(applied.remaining)
        self.assertEqual(applied.new_clashes, preview.new_clashes)
        self.assertTrue(Student.attending([self.lecture_cycle.pk]).filter(pk=self.student.pk).exists())
        self.assertEqual(self.state()['timetable.Allocation'], before['timetable.Allocation'])

    def test_conflicting_enrollment_and_multiple_manual_lectures_require_review(self):
        study = Study.objects.create(short_name='BUN-RI', name='Regular')
        extra = StudentEnrollment.objects.create(student=self.student, subject=self.subject,
            study=study, classyear=1, groupset=self.groupset, enrollment_type=4)
        self.assertIn('Conflicting', self.run_plan().remaining[0]['reason'])
        extra.delete()
        Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=self.lecture.lecture_type, type='P', duration=2, name='Manual lecture')
        self.assertIn('Multiple lecture', self.run_plan().remaining[0]['reason'])

    def test_unscheduled_lectures_are_reported_without_creating_allocations(self):
        self.lecture_cycle.allocations.all().delete()
        before = self.state()
        self.assertIn('No scheduled lecture', self.run_plan().remaining[0]['reason'])
        self.assertEqual(self.state(), before)

    def test_unexpected_attendance_change_rolls_back_the_membership(self):
        preparer = LectureMembershipPreparer(self.timetable)
        original = preparer._plan
        def wrong_plan():
            plan = original()
            plan.additions[0]['allocations'] = []
            return plan
        before = self.state()
        with patch.object(preparer, '_plan', side_effect=wrong_plan), self.assertRaisesMessage(ValueError, 'Unexpected attendance'):
            preparer.run(apply=True)
        self.assertEqual(self.state(), before)

    def test_cli_preview_apply_details_and_subject_scope(self):
        before = self.state()
        output = StringIO()
        call_command('prepare_lecture_memberships', self.timetable.slug, '--subject', self.subject.code,
                     '--details', stdout=output)
        self.assertEqual(self.state(), before)
        self.assertIn('1 lecture memberships', output.getvalue())
        self.assertIn('joins lecture group', output.getvalue())
        call_command('prepare_lecture_memberships', self.timetable.slug, '--apply', stdout=StringIO())
        self.assertTrue(self.pad.students.filter(pk=self.student.pk).exists())
