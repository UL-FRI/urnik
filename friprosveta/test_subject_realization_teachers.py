from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import DatabaseError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.urls import reverse

from frinajave.models import TeacherSubjectCycles
from friprosveta.models import Activity, ActivityRealization as FriActivityRealization, LectureType, Student, StudentEnrollment, Study, Subject
import timetable.forms as timetable_forms
from timetable.forms import realization_formset
from timetable.models import ActivityRealization, ActivitySet, Allocation, Classroom, Group, GroupSet, Location, Teacher, Timetable, TimetableSet


class SubjectRealizationTeacherTests(TestCase):
    def test_announced_teacher_can_be_selected_for_matching_exercise(self):
        activityset = ActivitySet.objects.create(name="Winter", slug="announced-teachers")
        timetable = Timetable.objects.create(name="Winter", slug="announced-teachers", activityset=activityset)
        timetable_set = TimetableSet.objects.create(name="Year", slug="announced-teachers")
        timetable_set.timetables.add(timetable)
        subject = Subject.objects.create(code="CLOUD", name="Cloud")
        lecture_type = LectureType.objects.create(short_name="LV", name="Lab", duration=2)
        activity = Activity.objects.create(
            activityset=activityset, subject=subject, lecture_type=lecture_type,
            type="LV", duration=2, name="Cloud lab",
        )
        activity.displayName = activity.get_type_display()
        existing = Teacher.objects.create(
            code="EXISTING", user=User.objects.create_user("existing-teacher"),
        )
        announced = Teacher.objects.create(
            code="ANNOUNCED", user=User.objects.create_user("announced-teacher", last_name="Shared"),
        )
        same_surname = Teacher.objects.create(
            code="OTHER-CODE", user=User.objects.create_user("different-teacher", last_name="Shared"),
        )
        activity.teachers.add(existing)
        realization = ActivityRealization.objects.create(activity=activity)
        realization.teachers.add(existing)
        TeacherSubjectCycles.objects.create(
            timetable_set=timetable_set, subject_code=subject.code,
            teacher_code=announced.code, lecture_type=lecture_type.pk,
            cycles=3, instruction_type=1,
        )
        form_class = realization_formset(activity, timetable)
        choices = form_class(instance=activity).forms[0].fields["teachers"].queryset
        self.assertEqual(set(choices.values_list("pk", flat=True)), {existing.pk, announced.pk})
        self.assertNotIn(same_surname.pk, choices.values_list("pk", flat=True))

        prefix = "act--{}-".format(activity.pk)
        formset = form_class(data={
            prefix + "-TOTAL_FORMS": "1", prefix + "-INITIAL_FORMS": "1",
            prefix + "-MIN_NUM_FORMS": "0", prefix + "-MAX_NUM_FORMS": "1000",
            prefix + "-0-id": str(realization.pk),
            prefix + "-0-activity": str(activity.pk),
            prefix + "-0-teachers": [str(announced.pk)],
            prefix + "-0-intended_size": "0",
        }, instance=activity, prefix=prefix)
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertEqual(list(realization.teachers.values_list("pk", flat=True)), [announced.pk])
        self.assertTrue(activity.teachers.filter(pk=announced.pk).exists())


class SubjectRealizationManualEditFixtures:
    def setUp(self):
        activityset = ActivitySet.objects.create(name='Published activities', slug='manual-edit-activities')
        groupset = GroupSet.objects.create(name='Published groups', slug='manual-edit-groups', created=datetime.now())
        self.timetable = Timetable.objects.create(name='Published', slug='manual-edit-tt',
                                                   activityset=activityset, groupset=groupset)
        subject = Subject.objects.create(code='EDIT', name='Edited course')
        lecture_type = LectureType.objects.create(name='Lab', short_name='LV', duration=2)
        self.activity = Activity.objects.create(activityset=activityset, subject=subject,
                                                 lecture_type=lecture_type, name='Published lab', type='LV', duration=2)
        self.activity.displayName = self.activity.get_type_display()
        self.realization = ActivityRealization.objects.create(activity=self.activity, intended_size=18)
        self.teacher = Teacher.objects.create(user=User.objects.create_user('replacement-teacher'), code='REPLACEMENT')
        self.group = Group.objects.create(groupset=groupset, name='Adjusted group', short_name='1_EDIT_LV', size=12)
        # Direct post-generation edits need not also update activity-level links.
        self.realization.teachers.add(self.teacher)
        self.realization.groups.add(self.group)
        location = Location.objects.create(name='Campus')
        room = Classroom.objects.create(location=location, name='Lab', short_name='LAB', capacity=18)
        self.allocation = Allocation.objects.create(timetable=self.timetable, activityRealization=self.realization,
                                                    classroom=room, day='TUE', start='10:00')
        self.formset_class = realization_formset(self.activity, self.timetable)

    def bound_formset(self, *, teachers=None, groups=None):
        prefix = 'act--{}-'.format(self.activity.pk)
        return self.formset_class(data={
            prefix + '-TOTAL_FORMS': '1', prefix + '-INITIAL_FORMS': '1',
            prefix + '-MIN_NUM_FORMS': '0', prefix + '-MAX_NUM_FORMS': '1000',
            prefix + '-0-id': str(self.realization.pk),
            prefix + '-0-activity': str(self.activity.pk),
            prefix + '-0-teachers': [str(self.teacher.pk)] if teachers is None else teachers,
            prefix + '-0-groups': [str(self.group.pk)] if groups is None else groups,
            prefix + '-0-intended_size': '20',
        }, instance=self.activity, prefix=prefix)


class SubjectRealizationManualEditTests(SubjectRealizationManualEditFixtures, TestCase):
    def test_uncovered_counts_use_current_enrollments_not_group_estimates_or_pad(self):
        study = Study.objects.create(short_name='BUN-RI', name='Regular')
        pad = Study.objects.create(short_name='PAD', name='PAD')
        students = [Student.objects.create(studentId=f'COVER{i:03}', name='Student', surname=str(i))
                    for i in range(4)]
        for student, programme in zip(students, (study, study, study, pad)):
            StudentEnrollment.objects.create(student=student, subject=self.activity.subject,
                groupset=self.timetable.groupset, study=programme, classyear=1, enrollment_type=4)
        students[0].groups.add(self.group)
        unassigned = Group.objects.create(groupset=self.timetable.groupset, name='Unassigned',
                                         short_name='UNASSIGNED', size=100)
        self.activity.groups.add(unassigned)
        students[0].groups.add(unassigned)
        students[2].groups.add(unassigned)
        students[3].groups.add(unassigned)
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.groups.add(unassigned)
        waiting.teachers.add(self.teacher)
        # One student has no group at all; another has only an unscheduled
        # cycle. PAD and stale estimates must not inflate the missing count.
        self.assertEqual(self.activity.subject.number_of_unallocated_students('LV', self.timetable), 2)
        self.assertEqual(self.activity.subject.number_of_unallocated_students('AV', self.timetable), 0)
        self.realization.teachers.clear()
        self.assertEqual(self.activity.subject.number_of_unallocated_students('LV', self.timetable), 2)
        students[1].follows.add(self.realization)
        self.assertEqual(self.activity.subject.number_of_unallocated_students('LV', self.timetable), 1)

    def test_pad_requires_lecture_coverage_in_selected_timetable(self):
        pad = Study.objects.create(short_name='PAD', name='PAD')
        student = Student.objects.create(studentId='COVERPAD', name='PAD', surname='Student')
        StudentEnrollment.objects.create(student=student, subject=self.activity.subject,
            groupset=self.timetable.groupset, study=pad, classyear=8, enrollment_type=4)
        p = LectureType.objects.create(short_name='P', name='Lecture', duration=2)
        lecture = Activity.objects.create(activityset=self.timetable.activityset, subject=self.activity.subject,
            lecture_type=p, type='P', duration=2, name='Lecture')
        cycle = ActivityRealization.objects.create(activity=lecture)
        cycle.teachers.add(self.teacher)
        cycle.groups.add(self.group)
        student.groups.add(self.group)
        other = Timetable.objects.create(name='Other', slug='other-coverage')
        placement = Allocation.objects.create(timetable=other, activityRealization=cycle,
            classroom=self.allocation.classroom, day='WED', start='08:00')
        self.assertEqual(self.activity.subject.number_of_unallocated_students('P', self.timetable), 1)
        placement.timetable = self.timetable
        placement.save(update_fields=['timetable'])
        self.assertEqual(self.activity.subject.number_of_unallocated_students('P', self.timetable), 0)

    def test_subject_count_matches_student_list_instead_of_planned_group_size(self):
        student = Student.objects.create(studentId='COUNT001', name='Actual', surname='Student')
        student.groups.add(self.group)
        self.client.force_login(User.objects.create_user('count-editor', is_staff=True, is_superuser=True))
        subject_url = reverse('subject', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.activity.subject.code,
        })
        roster_url = reverse('students_list', args=[self.timetable.slug, self.realization.pk])
        response = self.client.get(subject_url)
        self.assertContains(response, f'Students: <a href="{roster_url}">1</a>', html=False)
        self.assertContains(response, 'Planned group size: 12')
        roster = self.client.get(roster_url)
        self.assertEqual(list(roster.context['students']), [student])
        self.assertEqual(roster.context['realization'].students.count(), 1)
        self.realization.refresh_from_db()
        self.group.refresh_from_db()
        self.assertEqual(self.realization.intended_size, 18)
        self.assertEqual(self.group.size, 12)

    def test_overlapping_groups_count_student_once_without_losing_other_attendance(self):
        student = Student.objects.create(studentId='COUNT002', name='Shared', surname='Student')
        shared = Group.objects.create(groupset=self.timetable.groupset, name='Shared', short_name='SHARED', size=20)
        self.realization.groups.add(shared)
        student.groups.add(self.group, shared)
        other = FriActivityRealization.objects.create(activity=self.activity)
        other.groups.add(shared)
        realization = FriActivityRealization.objects.get(pk=self.realization.pk)
        self.assertEqual(list(realization.students), [student])
        self.assertEqual(list(other.students), [student])
        self.assertEqual(Student.attending([realization.pk, other.pk]).count(), 1)

    def test_subject_count_html_and_json_rosters_honor_explicit_follows(self):
        group_student = Student.objects.create(studentId='COUNT003', name='Group', surname='Student')
        direct_student = Student.objects.create(studentId='COUNT004', name='Direct', surname='Student')
        overridden_student = Student.objects.create(studentId='COUNT005', name='Elsewhere', surname='Student')
        group_student.groups.add(self.group)
        overridden_student.groups.add(self.group)
        direct_student.follows.add(self.realization)
        other = ActivityRealization.objects.create(activity=self.activity)
        overridden_student.follows.add(other)
        self.client.force_login(User.objects.create_user('roster-editor', is_staff=True, is_superuser=True))
        response = self.client.get(reverse('subject', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.activity.subject.code,
        }))
        roster_url = reverse('students_list', args=[self.timetable.slug, self.realization.pk])
        self.assertContains(response, f'Students: <a href="{roster_url}">2</a>', html=False)
        roster = self.client.get(roster_url)
        self.assertEqual(set(roster.context['students']), {group_student, direct_student})
        payload = self.client.get(reverse('students_list_json', args=[
            self.timetable.slug, self.realization.pk,
        ])).json()
        self.assertEqual({s['name'] for s in payload['realization']['students']}, {'Group', 'Direct'})

    def test_current_assignments_remain_selected_and_survive_other_edits(self):
        self.assertFalse(self.activity.teachers.exists())
        self.assertFalse(self.activity.groups.exists())
        form = self.formset_class(instance=self.activity).forms[0]
        for field, assigned in (('teachers', self.teacher), ('groups', self.group)):
            options = [option for _label, options, _index in form.fields[field].widget.optgroups(
                field, [str(assigned.pk)],
            ) for option in options]
            self.assertTrue(any(str(option['value']) == str(assigned.pk) and option['selected'] for option in options))

        before = list(Allocation.objects.order_by('pk').values())
        formset = self.bound_formset()
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.realization.refresh_from_db()
        self.assertEqual(self.realization.intended_size, 20)
        self.assertEqual(list(self.realization.teachers.all()), [self.teacher])
        self.assertEqual(list(self.realization.groups.all()), [self.group])
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)

    def test_current_assignments_can_still_be_removed_explicitly(self):
        formset = self.bound_formset(teachers=[], groups=[])
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertFalse(self.realization.teachers.exists())
        self.assertFalse(self.realization.groups.exists())
        self.assertTrue(Allocation.objects.filter(pk=self.allocation.pk).exists())

    def test_scheduled_cycle_delete_is_rejected_without_saving_cleared_assignments(self):
        self.client.force_login(User.objects.create_user('delete-subject-editor', is_staff=True, is_superuser=True))
        url = '/najave/{}/subjects/{}/'.format(self.timetable.slug, self.activity.subject.code)
        formset = self.bound_formset(teachers=[], groups=[])
        data = {**formset.data, formset.prefix + '-0-DELETE': 'on',
                'prc--TOTAL_FORMS': '0', 'prc--INITIAL_FORMS': '0',
                'prc--MIN_NUM_FORMS': '0', 'prc--MAX_NUM_FORMS': '1000'}
        response = self.client.post(url, data)
        self.assertContains(response, 'Remove its allocations before deleting this cycle.')
        self.realization.refresh_from_db()
        self.assertEqual(self.realization.intended_size, 18)
        self.assertEqual(list(self.realization.teachers.all()), [self.teacher])
        self.assertEqual(list(self.realization.groups.all()), [self.group])
        self.assertTrue(Allocation.objects.filter(pk=self.allocation.pk).exists())

    def test_delete_is_disabled_and_rejected_for_allocations_in_another_timetable(self):
        other = Timetable.objects.create(name='Other timetable', slug='other-delete-tt')
        self.allocation.timetable = other
        self.allocation.save(update_fields=['timetable'])
        initial = self.formset_class(instance=self.activity).initial_forms[0]
        self.assertTrue(initial.fields['DELETE'].widget.attrs.get('disabled'))
        formset = self.bound_formset()
        formset.data[formset.prefix + '-0-DELETE'] = 'on'
        self.assertFalse(formset.is_valid())
        self.assertIn('Remove its allocations before deleting this cycle.', str(formset.non_form_errors()))

    def test_unallocated_cycle_can_still_be_deleted(self):
        self.allocation.delete()
        initial = self.formset_class(instance=self.activity).initial_forms[0]
        self.assertFalse(initial.fields['DELETE'].widget.attrs.get('disabled'))
        formset = self.bound_formset()
        formset.data[formset.prefix + '-0-DELETE'] = 'on'
        self.assertTrue(formset.is_valid(), formset.errors)
        formset.save()
        self.assertFalse(ActivityRealization.objects.filter(pk=self.realization.pk).exists())
        self.assertTrue(Group.objects.filter(pk=self.group.pk).exists())

    def test_omitted_section_size_is_preserved_and_blank_size_means_zero(self):
        for value, expected in ((None, 18), ('', 0)):
            formset = self.bound_formset()
            key = formset.prefix + '-0-intended_size'
            if value is None:
                del formset.data[key]
            else:
                formset.data[key] = value
            with self.subTest(value=value):
                self.assertTrue(formset.is_valid(), formset.errors)
                formset.save()
                self.realization.refresh_from_db()
                self.assertEqual(self.realization.intended_size, expected)

    def test_subject_editor_submits_section_size_with_current_assignments(self):
        self.client.force_login(User.objects.create_user('subject-editor', is_staff=True, is_superuser=True))
        url = '/najave/{}/subjects/{}/'.format(self.timetable.slug, self.activity.subject.code)
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        prefix = 'act--{}-'.format(self.activity.pk)
        self.assertContains(response, 'name="{}-0-intended_size"'.format(prefix))
        self.assertContains(response, 'name="{}-1-intended_size"'.format(prefix))
        data = {**self.bound_formset().data, 'prc--TOTAL_FORMS': '0', 'prc--INITIAL_FORMS': '0',
                'prc--MIN_NUM_FORMS': '0', 'prc--MAX_NUM_FORMS': '1000'}
        response = self.client.post(url, data)
        self.assertEqual(response.status_code, 200)
        self.realization.refresh_from_db()
        self.assertEqual(self.realization.intended_size, 20)
        self.assertEqual(list(self.realization.teachers.all()), [self.teacher])
        self.assertEqual(list(self.realization.groups.all()), [self.group])
        self.allocation.refresh_from_db()
        self.assertEqual((self.allocation.day, self.allocation.start), ('TUE', '10:00'))

    def test_subject_editor_displays_invalid_section_size_without_changing_assignments(self):
        self.client.force_login(User.objects.create_user('invalid-subject-editor', is_staff=True, is_superuser=True))
        url = '/najave/{}/subjects/{}/'.format(self.timetable.slug, self.activity.subject.code)
        formset = self.bound_formset()
        data = {**formset.data, formset.prefix + '-0-intended_size': 'not-a-number',
                'prc--TOTAL_FORMS': '0', 'prc--INITIAL_FORMS': '0',
                'prc--MIN_NUM_FORMS': '0', 'prc--MAX_NUM_FORMS': '1000'}
        response = self.client.post(url, data)
        self.assertContains(response, 'Enter a whole number.')
        self.realization.refresh_from_db()
        self.assertEqual(self.realization.intended_size, 18)
        self.assertEqual(list(self.realization.teachers.all()), [self.teacher])
        self.assertEqual(list(self.realization.groups.all()), [self.group])

    def test_later_formset_save_failure_rolls_back_earlier_edits(self):
        earlier_type = LectureType.objects.create(name='Tutorial', short_name='AV', duration=2)
        earlier_activity = Activity.objects.create(activityset=self.timetable.activityset, subject=self.activity.subject,
                                                    lecture_type=earlier_type, name='Earlier formset', type='AV', duration=2)
        earlier = ActivityRealization.objects.create(activity=earlier_activity, intended_size=9)
        earlier.teachers.add(self.teacher)
        earlier.groups.add(self.group)
        prefix = 'act--{}-'.format(earlier_activity.pk)
        data = {**self.bound_formset().data,
                prefix + '-TOTAL_FORMS': '1', prefix + '-INITIAL_FORMS': '1',
                prefix + '-MIN_NUM_FORMS': '0', prefix + '-MAX_NUM_FORMS': '1000',
                prefix + '-0-id': str(earlier.pk), prefix + '-0-activity': str(earlier_activity.pk),
                prefix + '-0-intended_size': '99', prefix + '-0-teachers': [], prefix + '-0-groups': [],
                'prc--TOTAL_FORMS': '0', 'prc--INITIAL_FORMS': '0'}
        original_factory = timetable_forms.realization_formset
        reached_later_save = []

        def failing_factory(activity, timetable=None):
            result = original_factory(activity, timetable)
            if activity.pk == self.activity.pk:
                def save(instance, commit=True):
                    self.assertEqual(ActivityRealization.objects.get(pk=earlier.pk).intended_size, 99)
                    self.assertFalse(earlier.groups.exists())
                    reached_later_save.append(True)
                    raise ValidationError('Later realization save failed.')
                result.save = save
            return result

        self.client.force_login(User.objects.create_user('rollback-editor', is_staff=True, is_superuser=True))
        url = '/najave/{}/subjects/{}/'.format(self.timetable.slug, self.activity.subject.code)
        with patch.object(timetable_forms, 'realization_formset', side_effect=failing_factory):
            response = self.client.post(url, data)
        self.assertContains(response, 'Later realization save failed.')
        self.assertEqual(reached_later_save, [True])
        earlier.refresh_from_db()
        self.realization.refresh_from_db()
        self.assertEqual(earlier.intended_size, 9)
        self.assertEqual(self.realization.intended_size, 18)
        self.assertEqual(list(earlier.teachers.all()), [self.teacher])
        self.assertEqual(list(earlier.groups.all()), [self.group])
        self.assertTrue(Allocation.objects.filter(pk=self.allocation.pk).exists())

    def test_extra_form_catalog_retains_current_assignments_but_excludes_other_activities(self):
        other = Activity.objects.create(activityset=self.timetable.activityset, subject=self.activity.subject,
                                         lecture_type=self.activity.lecture_type, name='Other lab', type='LV', duration=2)
        other_realization = ActivityRealization.objects.create(activity=other)
        other_teacher = Teacher.objects.create(user=User.objects.create_user('unrelated-teacher'), code='UNRELATED')
        other_group = Group.objects.create(groupset=self.timetable.groupset, name='Other group', short_name='OTHER', size=2)
        other_realization.teachers.add(other_teacher)
        other_realization.groups.add(other_group)
        blank = self.formset_class(instance=self.activity).extra_forms[0]
        self.assertEqual(list(blank.fields['teachers'].queryset), [self.teacher])
        self.assertEqual(list(blank.fields['groups'].queryset), [self.group])


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
class SubjectRealizationConcurrencyTests(SubjectRealizationManualEditFixtures, TransactionTestCase):
    def setUp(self):
        super().setUp()
        self.room_id = self.allocation.classroom_id
        self.allocation.delete()

    def schedule_on_another_connection(self, *, lock_timeout=False):
        def schedule():
            try:
                with transaction.atomic():
                    if lock_timeout:
                        with connection.cursor() as cursor:
                            cursor.execute("SET LOCAL lock_timeout = '300ms'")
                    allocation = Allocation.objects.create(
                        timetable_id=self.timetable.pk, activityRealization_id=self.realization.pk,
                        classroom_id=self.room_id, day='FRI', start='08:00',
                    )
                return allocation.pk
            except DatabaseError as error:
                if not lock_timeout:
                    raise
                return getattr(error.__cause__, 'pgcode', None) or getattr(error.__cause__, 'sqlstate', None)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            return pool.submit(schedule).result(timeout=10)

    def deleting_formset(self):
        formset = self.bound_formset(teachers=[], groups=[])
        formset.data[formset.prefix + '-0-DELETE'] = 'on'
        self.assertTrue(formset.is_valid(), formset.errors)
        return formset

    def test_allocation_committed_after_validation_prevents_deletion(self):
        formset = self.deleting_formset()
        allocation_id = self.schedule_on_another_connection()
        with self.assertRaisesMessage(ValidationError, 'Remove its allocations before deleting this cycle.'):
            formset.save()
        self.realization.refresh_from_db()
        self.assertEqual(self.realization.intended_size, 18)
        self.assertEqual(list(self.realization.teachers.all()), [self.teacher])
        self.assertEqual(list(self.realization.groups.all()), [self.group])
        self.assertTrue(Allocation.objects.filter(pk=allocation_id).exists())

    def test_validation_lock_is_held_until_deletion_finishes(self):
        formset = self.deleting_formset()
        realization_id = self.realization.pk
        with timetable_forms.locked_realization_formsets([formset]):
            self.assertEqual(self.schedule_on_another_connection(lock_timeout=True), '55P03')
            self.assertFalse(Allocation.objects.filter(activityRealization_id=realization_id).exists())
            formset.save()
        self.assertFalse(ActivityRealization.objects.filter(pk=realization_id).exists())

    def test_concurrent_deletion_does_not_resurrect_an_edited_realization(self):
        formset = self.bound_formset()
        self.assertTrue(formset.is_valid(), formset.errors)
        realization_id = self.realization.pk
        ActivityRealization.objects.filter(pk=realization_id).delete()
        with self.assertRaisesMessage(ValidationError, 'Cycles changed while saving; reload the editor and try again.'):
            formset.save()
        self.assertFalse(ActivityRealization.objects.filter(pk=realization_id).exists())

    def test_concurrent_scheduling_rejects_all_activity_formsets_in_the_editor(self):
        other_type = LectureType.objects.create(name='Tutorial', short_name='AV', duration=2)
        other = Activity.objects.create(activityset=self.timetable.activityset, subject=self.activity.subject,
                                         lecture_type=other_type, name='Earlier activity form', type='AV', duration=2)
        other_realization = ActivityRealization.objects.create(activity=other, intended_size=9)
        other_realization.groups.add(self.group)
        other_realization.teachers.add(self.teacher)
        formset = self.deleting_formset()
        prefix = 'act--{}-'.format(other.pk)
        data = {**formset.data,
                prefix + '-TOTAL_FORMS': '1', prefix + '-INITIAL_FORMS': '1',
                prefix + '-MIN_NUM_FORMS': '0', prefix + '-MAX_NUM_FORMS': '1000',
                prefix + '-0-id': str(other_realization.pk), prefix + '-0-activity': str(other.pk),
                prefix + '-0-intended_size': '99', prefix + '-0-teachers': [], prefix + '-0-groups': [],
                'prc--TOTAL_FORMS': '0', 'prc--INITIAL_FORMS': '0'}
        original_factory = timetable_forms.realization_formset
        allocation_ids = []

        def racing_factory(activity, timetable=None):
            result = original_factory(activity, timetable)
            if activity.pk != self.activity.pk:
                return result
            original_clean = result.clean

            def clean_then_schedule(instance):
                original_clean(instance)
                if not allocation_ids:
                    allocation_ids.append(self.schedule_on_another_connection())

            result.clean = clean_then_schedule
            return result

        self.client.force_login(User.objects.create_user('racing-editor', is_staff=True, is_superuser=True))
        url = '/najave/{}/subjects/{}/'.format(self.timetable.slug, self.activity.subject.code)
        with patch.object(timetable_forms, 'realization_formset', side_effect=racing_factory):
            response = self.client.post(url, data)
        self.assertContains(response, 'Remove its allocations before deleting this cycle.')
        self.assertEqual(len(allocation_ids), 1)
        self.assertTrue(Allocation.objects.filter(pk=allocation_ids[0]).exists())
        self.realization.refresh_from_db()
        other_realization.refresh_from_db()
        self.assertEqual(other_realization.intended_size, 9)
        self.assertEqual(list(other_realization.groups.all()), [self.group])
        self.assertEqual(list(other_realization.teachers.all()), [self.teacher])
