from datetime import datetime
from io import StringIO
from unittest.mock import patch
from threading import Barrier, Thread

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from django.utils.translation import override

from friprosveta.models import Activity, LectureType, Student, StudentEnrollment, Study, Subject
from friprosveta.services.late_group_preparation import LateExerciseGroupPreparer
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.group_assignment_safety import TimetableOperationBusy
from timetable.models import (
    ActivityRealization, ActivitySet, Allocation, Classroom, Group, GroupSet, Location, Timetable,
)


class LateGroupPreparationFixtures:
    def setUp(self):
        self.enterContext(override('en'))
        self.groupset = GroupSet.objects.create(name='Groups', slug='late-preparation', created=datetime.now())
        self.activityset = ActivitySet.objects.create(name='Activities', slug='late-preparation')
        self.timetable = Timetable.objects.create(
            name='Timetable', slug='late-preparation', activityset=self.activityset, groupset=self.groupset,
        )
        self.study = Study.objects.create(name='Study', short_name='BUN-RI')
        self.lt_p = LectureType.objects.create(name='Lecture', short_name='P', duration=2)
        self.lt_lv = LectureType.objects.create(name='Lab', short_name='LV', duration=2)
        self.subject = Subject.objects.create(name='Course', short_name='COURSE', code='12345')
        self.lecture, self.exercise = self.activities(self.subject)
        self.parent = Group.objects.create(
            name='First year', short_name='1_BUN-RI', size=1, groupset=self.groupset,
        )
        self.lecture.groups.add(self.parent)
        self.first = self.student('TST00001')
        self.late = self.student('TST00002')
        self.parent.students.add(self.first)
        self.group = Group.objects.create(
            name='Original lab group', short_name='1_BUN-RI_LV_01', size=1,
            parent=self.parent, groupset=self.groupset,
        )
        self.group.students.add(self.first)
        self.exercise.groups.add(self.group)
        self.location = Location.objects.create(name='Campus')
        self.room = Classroom.objects.create(name='Room', short_name='ROOM', capacity=20, location=self.location)
        self.realization = ActivityRealization.objects.create(activity=self.exercise)
        self.realization.groups.add(self.group)
        self.allocation = Allocation.objects.create(
            timetable=self.timetable, activityRealization=self.realization,
            classroom=self.room, day='MON', start='08:00',
        )

    def activities(self, subject):
        lecture = Activity.objects.create(
            name=subject.name + ' lecture', short_name=subject.code + '_P',
            subject=subject, lecture_type=self.lt_p, activityset=self.activityset, type='P', duration=2,
        )
        exercise = Activity.objects.create(
            name=subject.name + ' lab', short_name=subject.code + '_LV',
            subject=subject, lecture_type=self.lt_lv, activityset=self.activityset, type='LV', duration=2,
        )
        return lecture, exercise

    def student(self, number, *, subject=None, study=None, classyear=1):
        student = Student.objects.create(studentId=number, name='Student', surname=number)
        self.enroll(student, subject=subject, study=study, classyear=classyear)
        return student

    def enroll(self, student, *, subject=None, study=None, classyear=1):
        return StudentEnrollment.objects.create(
            student=student, subject=subject or self.subject, groupset=self.groupset,
            study=study or self.study, classyear=classyear, enrollment_type=4,
        )

    def preparer(self, **kwargs):
        return LateExerciseGroupPreparer(self.timetable, **kwargs)


class LateGroupPreparationTests(LateGroupPreparationFixtures, TestCase):
    def test_preview_is_read_only_and_apply_preserves_published_memberships_and_placements(self):
        before_groups = list(Group.objects.order_by('pk').values())
        before_members = list(Student.groups.through.objects.order_by('pk').values())
        before_placements = list(Allocation.objects.values())
        before_links = list(ActivityRealization.groups.through.objects.values())
        result = self.preparer().run()
        self.assertEqual(len(result.new_groups), 1)
        self.assertEqual(result.new_groups[0].students, [self.late.pk])
        self.assertEqual(list(Group.objects.order_by('pk').values()), before_groups)
        self.assertEqual(list(Student.groups.through.objects.order_by('pk').values()), before_members)
        applied = self.preparer().run(apply=True)
        new_group = Group.objects.get(pk=applied.new_groups[0].group_id)
        self.assertEqual(set(new_group.students.values_list('pk', flat=True)), {self.late.pk})
        self.assertEqual([(item.group_id, item.students) for item in applied.parent_additions],
                         [(self.parent.pk, [self.late.pk])])
        self.assertEqual(set(self.parent.students.values_list('pk', flat=True)), {self.first.pk, self.late.pk})
        self.assertEqual(new_group.parent_id, self.parent.pk)
        self.assertEqual(set(new_group.activities.values_list('pk', flat=True)), {self.exercise.pk})
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.size, 2)
        self.assertEqual(list(Group.objects.get(pk=self.group.pk).students.values_list('pk', flat=True)), [self.first.pk])
        self.assertTrue(all(Student.groups.through.objects.filter(
            group_id=row['group_id'], student_id=row['student_id']).exists() for row in before_members))
        self.assertEqual(list(Allocation.objects.values()), before_placements)
        self.assertEqual(list(ActivityRealization.groups.through.objects.values()), before_links)
        self.assertFalse(new_group.realizations.exists())

    def test_rerunning_after_apply_is_a_noop(self):
        self.preparer().run(apply=True)
        groups = Group.objects.count()
        memberships = Student.groups.through.objects.count()
        result = self.preparer().run(apply=True)
        self.assertEqual(result.prepared_memberships, 0)
        self.assertFalse(result.parent_additions)
        self.assertEqual(Group.objects.count(), groups)
        self.assertEqual(Student.groups.through.objects.count(), memberships)

    def test_fills_only_spare_capacity_in_exclusive_unplaced_groups(self):
        spare = Group.objects.create(
            name='Spare unplaced', short_name='1_BUN-RI_LV_02', size=2,
            parent=self.parent, groupset=self.groupset,
        )
        self.exercise.groups.add(spare)
        unplaced = ActivityRealization.objects.create(activity=self.exercise)
        unplaced.groups.add(spare)
        result = self.preparer().run(apply=True)
        self.assertFalse(result.new_groups)
        self.assertEqual(result.additions[0].group_id, spare.pk)
        self.assertEqual(list(spare.students.values_list('pk', flat=True)), [self.late.pk])
        spare.refresh_from_db()
        self.assertEqual(spare.size, 2)
        self.assertTrue(unplaced.groups.filter(pk=spare.pk).exists())

    def test_scheduled_group_spare_memberships_are_not_changed(self):
        self.group.size = 20
        self.group.save(update_fields=['size'])
        result = self.preparer().run(apply=True)
        self.assertEqual(len(result.new_groups), 1)
        self.assertEqual(set(self.group.students.values_list('pk', flat=True)), {self.first.pk})

    def test_existing_scheduled_exercise_students_gain_missing_lecture_parent(self):
        StudentEnrollment.objects.filter(student=self.late).delete()
        self.parent.students.remove(self.first)
        self.parent.size = 0
        self.parent.save(update_fields=['size'])
        result = self.preparer(subjects=[self.subject.code]).run()
        self.assertFalse(result.new_groups or result.additions)
        self.assertEqual([(item.group_id, item.students) for item in result.parent_additions],
                         [(self.parent.pk, [self.first.pk])])
        self.assertFalse(self.parent.students.exists())
        applied = self.preparer(subjects=[self.subject.code]).run(apply=True)
        self.assertEqual(applied.parent_sizes[self.parent.pk], 1)
        self.parent.refresh_from_db()
        self.assertEqual(self.parent.size, 1)
        self.assertEqual(list(self.parent.students.values_list('pk', flat=True)), [self.first.pk])
        self.assertFalse(self.preparer(subjects=[self.subject.code]).run().parent_additions)

    def test_parent_repair_ignores_pad_follows_and_unrelated_exercise_members(self):
        self.parent.students.remove(self.first)
        self.first.follows.add(self.realization)
        self.late.follows.add(self.realization)
        pad = Study.objects.create(name='PAD', short_name='PAD')
        pad_student = self.student('TST00003', study=pad)
        wrong = self.student('TST00004', classyear=2)
        self.group.students.add(pad_student, wrong)
        result = self.preparer(subjects=[self.subject.code]).run()
        self.assertFalse(result.parent_additions)

    def test_shared_lecture_parent_is_not_populated(self):
        self.parent.students.remove(self.first)
        other = Subject.objects.create(name='Other', short_name='OTHER', code='67890')
        lecture, _exercise = self.activities(other)
        lecture.groups.add(self.parent)
        result = self.preparer(subjects=[self.subject.code]).run()
        self.assertFalse(result.parent_additions)
        self.assertFalse(self.parent.students.exists())

    def test_shared_lecture_parent_is_filled_for_students_enrolled_in_every_linked_course(self):
        other = Subject.objects.create(name='Other core lecture', code='67890')
        lecture, _exercise = self.activities(other)
        lecture.groups.add(self.parent)
        self.enroll(self.late, subject=other)
        preview = self.preparer(subjects=[self.subject.code]).run()
        self.assertEqual([(item.group_id, item.students) for item in preview.parent_additions],
                         [(self.parent.pk, [self.late.pk])])
        self.assertFalse(self.parent.students.filter(pk=self.late.pk).exists())
        applied = self.preparer(subjects=[self.subject.code]).run(apply=True)
        self.assertEqual(applied.parent_sizes[self.parent.pk], 2)
        self.assertTrue(self.parent.students.filter(pk=self.late.pk).exists())
        self.assertFalse(self.preparer(subjects=[self.subject.code]).run().parent_additions)

    def test_shared_parent_does_not_add_a_second_alternative_lecture(self):
        other_subject = Subject.objects.create(name='Other core lecture', code='67890')
        lecture, _exercise = self.activities(other_subject)
        lecture.groups.add(self.parent)
        self.enroll(self.late, subject=other_subject)
        alternative = Group.objects.create(
            groupset=self.groupset, name='Alternative lecture group', short_name='1_BUN-RI_OTHER', size=1,
        )
        alternative.students.add(self.late)
        lecture.groups.add(alternative)
        first = ActivityRealization.objects.create(activity=lecture)
        first.groups.add(alternative)
        second = ActivityRealization.objects.create(activity=lecture)
        second.groups.add(self.parent)
        for realization, day in ((first, 'TUE'), (second, 'WED')):
            Allocation.objects.create(
                timetable=self.timetable, activityRealization=realization,
                classroom=self.room, day=day, start='08:00',
            )

        plan = self.preparer(subjects=[self.subject.code]).run(apply=True)
        self.assertFalse(self.parent.students.filter(pk=self.late.pk).exists())
        self.assertTrue(any('another section' in row['reason'] for row in plan.warnings))
        self.timetable.public = True
        self.timetable.save(update_fields=['public'])
        response = self.client.get(
            reverse('allocations', kwargs={'timetable_slug': self.timetable.slug}),
            {'student': self.late.studentId},
            HTTP_USER_AGENT='Mozilla/5.0',
        )
        self.assertEqual(response.status_code, 200)
        shown = {item.object.activityRealization_id
                 for _day, allocations in response.context['allocations_by_day'] for item in allocations}
        self.assertIn(first.pk, shown)
        self.assertNotIn(second.pk, shown)

    def test_shared_lecture_parent_is_not_filled_for_one_course_only(self):
        other = Subject.objects.create(name='Unrelated lecture', code='67890')
        lecture, _exercise = self.activities(other)
        lecture.groups.add(self.parent)
        prepared = self.preparer(subjects=[self.subject.code]).run(apply=True)
        self.assertEqual(len(prepared.new_groups), 1)
        self.assertFalse(prepared.parent_additions)
        self.assertFalse(self.parent.students.filter(pk=self.late.pk).exists())

    def test_shared_unplaced_group_is_not_filled(self):
        other = Subject.objects.create(name='Other', short_name='OTHER', code='67890')
        _lecture, exercise = self.activities(other)
        shared = Group.objects.create(
            name='Shared', short_name='1_BUN-RI_LV_02', size=20, parent=self.parent, groupset=self.groupset,
        )
        self.exercise.groups.add(shared)
        exercise.groups.add(shared)
        result = self.preparer(subjects=[self.subject.code]).run(apply=True)
        self.assertEqual(len(result.new_groups), 1)
        self.assertFalse(shared.students.exists())
        self.assertEqual(set(shared.activities.values_list('pk', flat=True)), {self.exercise.pk, exercise.pk})

    def test_unplaced_group_shared_via_realization_is_not_filled(self):
        other = Subject.objects.create(name='Other', short_name='OTHER', code='67890')
        _lecture, exercise = self.activities(other)
        shared = Group.objects.create(
            name='Shared through cycle', short_name='1_BUN-RI_LV_02', size=20,
            parent=self.parent, groupset=self.groupset,
        )
        self.exercise.groups.add(shared)
        other_cycle = ActivityRealization.objects.create(activity=exercise)
        other_cycle.groups.add(shared)
        result = self.preparer(subjects=[self.subject.code]).run(apply=True)
        self.assertEqual(len(result.new_groups), 1)
        self.assertFalse(shared.students.exists())
        self.assertTrue(other_cycle.groups.filter(pk=shared.pk).exists())

    def test_creates_only_needed_groups_and_reuses_no_colliding_name(self):
        students = [self.late]
        students.extend(self.student('TST00{:03d}'.format(index)) for index in range(103, 108))
        Group.objects.create(name='Reserved', short_name='1_BUN-RI_LV_12345_01',
                             size=0, parent=self.parent, groupset=self.groupset)
        result = self.preparer(sizes={'LV': 2}).run(apply=True)
        self.assertEqual([item.size for item in result.new_groups], [2, 2, 2])
        self.assertEqual({sid for item in result.new_groups for sid in item.students}, {student.pk for student in students})
        self.assertEqual(len({item.short_name for item in result.new_groups}), 3)
        self.assertNotIn('1_BUN-RI_LV_12345_01', {item.short_name for item in result.new_groups})

    def test_preserves_missing_cohort_and_ambiguous_enrollment_for_manual_review(self):
        self.enroll(self.late, classyear=2)
        unknown = self.student('TST00003', classyear=3)
        result = self.preparer().run(apply=True)
        self.assertFalse(result.new_groups)
        self.assertEqual({item['student'] for item in result.skipped}, {self.late.pk, unknown.pk})
        self.assertTrue(any('conflicting' in item['reason'] for item in result.skipped))
        self.assertTrue(any('parent' in item['reason'] for item in result.skipped))

    def test_multiple_activities_of_same_course_type_are_not_guessed(self):
        Activity.objects.create(
            name='Second lab', short_name='SECOND_LV', subject=self.subject,
            lecture_type=self.lt_lv, activityset=self.activityset, type='LV', duration=2,
        )
        result = self.preparer().run(apply=True)
        self.assertFalse(result.new_groups)
        self.assertEqual(len(result.skipped), 1)
        self.assertIn('multiple exercise activities', result.skipped[0]['reason'])

    def test_multiple_matching_lecture_parents_are_not_guessed(self):
        alternative = Group.objects.create(
            name='Alternative', short_name='1_BUN-RI_COURSE', size=1, groupset=self.groupset,
        )
        self.lecture.groups.add(alternative)
        result = self.preparer().run(apply=True)
        self.assertFalse(result.new_groups)
        self.assertEqual(len(result.skipped), 1)
        self.assertIn('ambiguous', result.skipped[0]['reason'])

    def test_explicit_follows_and_pad_students_are_not_grouped(self):
        self.late.follows.add(self.realization)
        pad = Study.objects.create(name='PAD', short_name='PAD')
        self.student('TST00003', study=pad)
        result = self.preparer().run(apply=True)
        self.assertFalse(result.new_groups)
        self.assertEqual(len(result.skipped), 1)
        self.assertIn('follows', result.skipped[0]['reason'])

    def test_pad_exercise_descendants_are_not_used_as_preparation_groups(self):
        pad = Study.objects.create(name='PAD', short_name='PAD')
        pad_student = self.student('TST00003', study=pad)
        pad_parent = Group.objects.create(
            name='PAD', short_name='12345_PAD', groupset=self.groupset, size=1,
        )
        pad_group = Group.objects.create(
            name='PAD lab', short_name='12345_PAD_LV_01', parent=pad_parent,
            groupset=self.groupset, size=2,
        )
        pad_group.students.add(pad_student)
        self.exercise.groups.add(pad_group)
        result = self.preparer().run(apply=True)
        self.assertEqual(len(result.new_groups), 1)
        self.assertFalse(pad_group.students.filter(pk=self.late.pk).exists())
        self.assertFalse(any(item['group'] == pad_group.pk for item in result.warnings))

    def test_regular_enrollment_with_old_pad_membership_gets_a_real_exercise_group(self):
        pad = Study.objects.create(name='PAD', short_name='PAD')
        pad_student = self.student('TST00003', study=pad)
        pad_parent = Group.objects.create(name='PAD', short_name='12345_PAD',
                                          groupset=self.groupset, size=2)
        pad_group = Group.objects.create(name='Old PAD lab', short_name='12345_PAD_LV_01',
                                         groupset=self.groupset, parent=pad_parent, size=2)
        pad_parent.students.add(self.late, pad_student)
        pad_group.students.add(self.late, pad_student)
        self.exercise.groups.add(pad_group)
        self.lecture.groups.add(pad_parent)
        original_allocations = list(Allocation.objects.order_by('pk').values())
        original_enrollments = list(StudentEnrollment.objects.order_by('pk').values())
        original_memberships = set(Student.groups.through.objects.values_list('student_id', 'group_id'))
        self.assertEqual(LateExerciseGroupAssigner(self.timetable).run().missing_group_memberships, 1)
        preview = self.preparer().run()
        self.assertEqual(preview.missing_memberships, 1)
        self.assertEqual([group.students for group in preview.new_groups], [[self.late.pk]])
        applied = self.preparer().run(apply=True)
        group = Group.objects.get(pk=applied.new_groups[0].group_id)
        self.assertEqual(group.parent_id, self.parent.pk)
        self.assertEqual(list(group.students.all()), [self.late])
        self.assertTrue(self.parent.students.filter(pk=self.late.pk).exists())
        self.assertEqual(set(pad_group.students.all()), {self.late, pad_student})
        self.assertTrue(original_memberships <= set(Student.groups.through.objects.values_list('student_id', 'group_id')))
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), original_allocations)
        self.assertEqual(list(StudentEnrollment.objects.order_by('pk').values()), original_enrollments)
        self.assertFalse(self.preparer().run().prepared_memberships)
        self.assertEqual(LateExerciseGroupAssigner(self.timetable).run().missing_group_memberships, 0)

    def test_pad_membership_on_unallocated_realization_does_not_hide_regular_enrollment(self):
        pad_group = Group.objects.create(name='Direct old PAD lab', short_name='12345_PAD_LV_02',
                                         groupset=self.groupset, size=1)
        pad_group.students.add(self.late)
        waiting = ActivityRealization.objects.create(activity=self.exercise)
        waiting.groups.add(pad_group)
        result = self.preparer().run(apply=True)
        self.assertEqual([group.students for group in result.new_groups], [[self.late.pk]])
        self.assertTrue(waiting.groups.filter(pk=pad_group.pk).exists())
        self.assertTrue(pad_group.students.filter(pk=self.late.pk).exists())

    def test_assignment_diagnostic_counts_direct_realization_memberships(self):
        self.exercise.groups.remove(self.group)
        assigner = LateExerciseGroupAssigner(self.timetable)
        result = assigner.run()
        self.assertEqual(result.missing_group_memberships, 1)
        self.assertEqual(assigner.uncovered_enrollments, {(self.late.pk, self.exercise.pk)})
        self.assertTrue(self.realization.groups.filter(pk=self.group.pk).exists())

    def test_exchange_membership_attached_only_to_lecture_realization_is_preserved(self):
        exchange = Group.objects.create(
            name='Exchange', short_name='EX_COURSE', size=1, groupset=self.groupset,
        )
        exchange.students.add(self.late)
        lecture_cycle = ActivityRealization.objects.create(activity=self.lecture)
        lecture_cycle.groups.add(exchange)
        result = self.preparer().run(apply=True)
        self.assertFalse(result.new_groups)
        self.assertEqual(set(exchange.students.values_list('pk', flat=True)), {self.late.pk})

    def test_missing_students_are_kept_in_separate_year_cohorts(self):
        parent = Group.objects.create(
            name='Second year', short_name='2_BUN-RI', size=1, groupset=self.groupset,
        )
        self.lecture.groups.add(parent)
        student = self.student('TST00003', classyear=2)
        result = self.preparer().run(apply=True)
        self.assertEqual(len(result.new_groups), 2)
        by_parent = {group.parent_id: group.students for group in result.new_groups}
        self.assertEqual(by_parent, {self.parent.pk: [self.late.pk], parent.pk: [student.pk]})

    def test_subject_filter_creates_course_specific_groups_without_touching_other_course(self):
        other = Subject.objects.create(name='Other', short_name='OTHER', code='67890')
        lecture, exercise = self.activities(other)
        lecture.groups.add(self.parent)
        self.enroll(self.late, subject=other)
        result = self.preparer(subjects=[other.code]).run(apply=True)
        self.assertEqual(len(result.new_groups), 1)
        new_group = Group.objects.get(pk=result.new_groups[0].group_id)
        self.assertEqual(set(new_group.activities.values_list('pk', flat=True)), {exercise.pk})
        self.assertFalse(self.late.groups.filter(activities=self.exercise).exists())
        followup = self.preparer(subjects=[self.subject.code]).run(apply=True)
        self.assertNotEqual(followup.new_groups[0].short_name, new_group.short_name)
        self.assertEqual(set(new_group.students.values_list('pk', flat=True)), {self.late.pk})

    def test_foreign_scheduled_group_is_not_filled(self):
        group = Group.objects.create(
            name='Elsewhere', short_name='1_BUN-RI_LV_02', size=10,
            parent=self.parent, groupset=self.groupset,
        )
        self.exercise.groups.add(group)
        realization = ActivityRealization.objects.create(activity=self.exercise)
        realization.groups.add(group)
        other_set = ActivitySet.objects.create(name='Other', slug='other')
        other_tt = Timetable.objects.create(name='Other timetable', slug='other', activityset=other_set)
        Allocation.objects.create(timetable=other_tt, activityRealization=realization,
                                  classroom=self.room, day='TUE', start='08:00')
        result = self.preparer().run(apply=True)
        self.assertFalse(group.students.exists())
        self.assertEqual(len(result.new_groups), 1)
        self.assertEqual(Allocation.objects.count(), 2)

    def test_shared_published_activity_set_is_rejected_without_changes(self):
        other_tt = Timetable.objects.create(name='Other timetable', slug='other', activityset=self.activityset)
        Allocation.objects.create(timetable=other_tt, activityRealization=self.realization,
                                  classroom=self.room, day='TUE', start='08:00')
        with self.assertRaisesMessage(ValueError, 'shared with another scheduled timetable'):
            self.preparer().run(apply=True)
        self.assertEqual(Group.objects.count(), 2)

    def test_preparation_reports_activities_requiring_a_scheduled_cycle(self):
        self.allocation.delete()
        result = self.preparer().run(apply=True)
        self.assertEqual(len(result.new_groups), 1)
        self.assertEqual(result.unscheduled_activities, [self.exercise.pk])
        self.assertFalse(Allocation.objects.exists())

    def test_duplicate_identical_enrollments_do_not_create_duplicate_memberships(self):
        self.enroll(self.late)
        result = self.preparer().run(apply=True)
        self.assertEqual(result.prepared_memberships, 1)
        self.assertEqual(self.late.groups.count(), 2)

    def test_corrupt_existing_sizes_are_reported_but_not_rewritten(self):
        self.group.size = 0
        self.group.save(update_fields=['size'])
        result = self.preparer().run(apply=True)
        self.assertTrue(any(item['group'] == self.group.pk for item in result.warnings))
        self.group.refresh_from_db()
        self.assertEqual(self.group.size, 0)
        self.assertEqual(set(self.group.students.values_list('pk', flat=True)), {self.first.pk})

    def test_unknown_course_and_invalid_size_are_rejected(self):
        with self.assertRaises(CommandError):
            call_command('prepare_late_exercise_groups', self.timetable.slug, '--subject', 'UNKNOWN')
        with self.assertRaises(CommandError):
            call_command('prepare_late_exercise_groups', self.timetable.slug, '--lv-size', '0')
        self.assertEqual(Group.objects.count(), 2)

    def test_enrollment_changes_between_runs_are_recomputed(self):
        preview = self.preparer().run()
        self.assertEqual(preview.prepared_memberships, 1)
        StudentEnrollment.objects.filter(student=self.late).delete()
        result = self.preparer().run(apply=True)
        self.assertEqual(result.prepared_memberships, 0)
        self.assertFalse(self.late.groups.exists())

    def test_rollback_on_source_change_during_planning(self):
        preparer = self.preparer()
        original_plan = preparer._plan

        def changed_plan():
            result = original_plan()
            StudentEnrollment.objects.filter(student=self.late).delete()
            return result

        with patch.object(preparer, '_plan', side_effect=changed_plan):
            with self.assertRaisesMessage(ValueError, 'changed during preparation'):
                preparer.run(apply=True)
        self.assertEqual(Group.objects.count(), 2)
        self.assertTrue(StudentEnrollment.objects.filter(student=self.late).exists())

    def test_rollback_if_apply_modifies_existing_membership_unexpectedly(self):
        preparer = self.preparer()
        original_apply = preparer._apply

        def changed_apply(result, original):
            expected = original_apply(result, original)
            self.group.students.remove(self.first)
            return expected

        with patch.object(preparer, '_apply', side_effect=changed_apply):
            with self.assertRaisesMessage(ValueError, 'Unexpected'):
                preparer.run(apply=True)
        self.assertEqual(Group.objects.count(), 2)
        self.assertTrue(self.group.students.filter(pk=self.first.pk).exists())
        self.assertFalse(self.late.groups.exists())

    def test_command_preview_and_apply_are_explicit(self):
        output = StringIO()
        call_command('prepare_late_exercise_groups', self.timetable.slug, '--subject', self.subject.code,
                     '--details', stdout=output)
        self.assertIn('Preview', output.getvalue())
        self.assertEqual(Group.objects.count(), 2)
        output = StringIO()
        call_command('prepare_late_exercise_groups', self.timetable.slug, '--apply', stdout=output)
        self.assertIn('Applied', output.getvalue())
        self.assertEqual(Group.objects.count(), 3)

    def test_prepared_groups_can_be_assigned_by_existing_late_group_command(self):
        prepared = self.preparer().run(apply=True)
        result = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertTrue(any(gid == prepared.new_groups[0].group_id for gid, _rid, _old in result.placements))
        self.assertEqual(Allocation.objects.count(), 1)
        self.assertTrue(self.realization.groups.filter(pk=prepared.new_groups[0].group_id).exists())


class LateGroupPreparationConcurrencyTests(LateGroupPreparationFixtures, TransactionTestCase):
    def test_concurrent_preparation_does_not_create_two_groups_for_one_student(self):
        barrier = Barrier(3)
        outcomes = []

        def prepare():
            try:
                barrier.wait(timeout=5)
                result = self.preparer().run(apply=True)
                outcomes.append(result.prepared_memberships)
            except TimetableOperationBusy:
                outcomes.append('retry')
            except DatabaseError as error:
                code = getattr(error.__cause__, 'pgcode', None) or getattr(error.__cause__, 'sqlstate', None)
                if code not in ('40001', '40P01'):
                    raise
                outcomes.append('retry')
            finally:
                connections.close_all()

        workers = [Thread(target=prepare), Thread(target=prepare)]
        for worker in workers:
            worker.start()
        barrier.wait(timeout=5)
        for worker in workers:
            worker.join(timeout=20)
            self.assertFalse(worker.is_alive())
        self.assertEqual(len(outcomes), 2)
        self.assertIn(1, outcomes)
        self.assertTrue(all(outcome in (1, 0, 'retry') for outcome in outcomes))
        self.assertEqual(Group.objects.count(), 3)
        self.assertEqual(self.late.groups.filter(activities=self.exercise).count(), 1)
