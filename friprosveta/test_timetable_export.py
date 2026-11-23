import csv
import tempfile
from io import StringIO
from pathlib import Path

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from friprosveta.models import Activity
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import (
    Allocation, CourseExerciseDeliveryPreference, GroupTimePreference, Resource, ResourceGroup, SolverConstraint,
    StudyModule, Tag, TagDescriptivePreference, TeacherActivityTimePreference, TeacherDescriptivePreference, Timetable,
)


class TimetableExportTests(CycleReconciliationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.student.upn = 'student.one@example.invalid'
        self.student.save()
        self.user.email = 'own.teacher@example.invalid'
        self.user.save()
        self.realization, self.allocation = self.cycle(group=self.group, day='TUE', start='10:00')
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def export(self, name='export', **options):
        destination = self.directory / name
        call_command('export_timetable', self.timetable.slug, output=destination, stdout=StringIO(), **options)
        return destination

    def rows(self, path, name):
        with (path / (name + '.csv')).open(encoding='utf-8', newline='') as source:
            return list(csv.DictReader(source))

    def test_timetable_structure_is_exported_with_real_names_and_pseudonymous_people(self):
        path = self.export()
        self.assertEqual(self.rows(path, 'subjects'), [{'subject_code': 'CYCLE', 'name': 'Exercise subject'}])
        self.assertEqual({r['short_name'] for r in self.rows(path, 'groups')}, {'1_BUN-RI', '1_BUN-RI_LV_01'})
        self.assertEqual(self.rows(path, 'rooms')[0]['short_name'], 'LAB1')
        allocation = self.rows(path, 'allocations')[0]
        self.assertEqual((allocation['realization_id'], allocation['room_id'], allocation['day'],
                          allocation['start'], allocation['end']),
                         (str(self.realization.pk), str(self.room.pk), 'TUE', '10:00', '12:00'))
        self.assertEqual(self.rows(path, 'realization_groups'),
                         [{'realization_id': str(self.realization.pk), 'group_id': str(self.group.pk)}])

        student_id = self.rows(path, 'students')[0]['student_id']
        self.assertRegex(student_id, r'^student_[0-9a-f]{16}$')
        self.assertEqual(self.rows(path, 'student_groups'), [{'student_id': student_id, 'group_id': str(self.group.pk)}])
        teacher_id = self.rows(path, 'realization_teachers')[0]['teacher_id']
        self.assertIn(teacher_id, {r['teacher_id'] for r in self.rows(path, 'teachers')})

        combined = '\n'.join(file.read_text(encoding='utf-8') for file in path.glob('*.csv'))
        for private in ('TST00001', 'Student', 'One', 'Own', 'student.one@', 'own.teacher@'):
            self.assertNotIn(private, combined)

    def test_najave_constraints_are_exported(self):
        TeacherActivityTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher,
            activity=self.activity, day='MON', start='08:00', duration=2, level='CANT', weight=1)
        resource = Resource.objects.create(name='Projector', group=ResourceGroup.objects.create(name='Equipment'))
        self.activity.requirements.add(resource)
        self.activity.lecture_split = '2-1'
        self.activity.save(update_fields=['lecture_split'])
        delivery = CourseExerciseDeliveryPreference.objects.create(timetable=self.timetable, subject=self.subject,
                                                                   online_cycles=1, announced_cycles=4)
        delivery.online_realizations.add(self.realization)
        TeacherDescriptivePreference.objects.create(teacher=self.teacher, preferenceset=self.prefset,
            typename='COMMENT', value='Prefer mornings', level='WANT', weight=1)

        path = self.export()
        teacher_id = self.rows(path, 'realization_teachers')[0]['teacher_id']
        preference = self.rows(path, 'activity_time_preferences')[0]
        self.assertEqual(preference, {'teacher_id': teacher_id, 'activity_id': str(self.activity.pk), 'day': 'MON',
                                      'start': '08:00', 'duration_hours': '2', 'level': 'CANT', 'weight': '1.0'})
        self.assertEqual(self.rows(path, 'activity_requirements'),
                         [{'activity_id': str(self.activity.pk), 'resource_id': str(resource.pk)}])
        self.assertEqual(self.rows(path, 'activities')[0]['lecture_split'], '2-1')
        self.assertEqual(self.rows(path, 'course_delivery')[0]['online_cycles'], '1')
        self.assertEqual(self.rows(path, 'online_realizations')[0]['realization_id'], str(self.realization.pk))
        self.assertEqual(self.rows(path, 'teacher_comments'), [])
        identified = self.export('identified', anonymize=False)
        teacher_id = self.rows(identified, 'realization_teachers')[0]['teacher_id']
        self.assertEqual(self.rows(identified, 'teacher_comments'), [{'teacher_id': teacher_id, 'comment': 'Prefer mornings'}])


    def test_study_module_no_overlap_constraints_are_exported(self):
        lecture = Activity.objects.create(activityset=self.activityset, subject=self.subject, lecture_type=self.lt,
                                          name='Course lectures', short_name='CS_P', type='P', duration=2)
        first = StudyModule.objects.create(timetable=self.timetable, name='Module A')
        second = StudyModule.objects.create(timetable=self.timetable, name='Module B')
        inactive = StudyModule.objects.create(timetable=self.timetable, name='Module C', active=False)
        other_timetable = Timetable.objects.create(slug='other-timetable', name='Other', groupset=self.groupset,
                                                   activityset=self.activityset)
        foreign = StudyModule.objects.create(timetable=other_timetable, name='Foreign module')
        first.activities.add(self.activity, lecture)
        second.activities.add(lecture)
        inactive.activities.add(self.activity)
        second.non_overlapping_with.add(first)
        first.non_overlapping_with.add(foreign)

        path = self.export()
        self.assertEqual(self.rows(path, 'study_modules'), [
            {'module_id': str(first.pk), 'name': 'Module A', 'active': '1'},
            {'module_id': str(second.pk), 'name': 'Module B', 'active': '1'},
            {'module_id': str(inactive.pk), 'name': 'Module C', 'active': '0'},
        ])
        self.assertEqual(self.rows(path, 'module_activities'), [
            {'module_id': str(first.pk), 'activity_id': str(self.activity.pk)},
            {'module_id': str(first.pk), 'activity_id': str(lecture.pk)},
            {'module_id': str(second.pk), 'activity_id': str(lecture.pk)},
            {'module_id': str(inactive.pk), 'activity_id': str(self.activity.pk)},
        ])
        self.assertEqual(self.rows(path, 'module_no_overlap'),
                         [{'module_id': str(first.pk), 'other_module_id': str(second.pk)}])

    def test_no_anonymize_adds_identities(self):
        path = self.export(anonymize=False)
        student = self.rows(path, 'students')[0]
        self.assertEqual((student['student_number'], student['name'], student['surname'], student['email']),
                         ('TST00001', 'Student', 'One', 'student.one@example.invalid'))
        teacher = next(r for r in self.rows(path, 'teachers') if r['code'] == 'A')
        self.assertEqual((teacher['first_name'], teacher['last_name'], teacher['email']),
                         ('Own', 'Teacher', 'own.teacher@example.invalid'))
        self.assertEqual(self.rows(path, 'timetable')[0]['anonymized'], '0')

    def test_pseudonyms_change_between_exports(self):
        first = {r['student_id'] for r in self.rows(self.export('first'), 'students')}
        second = {r['student_id'] for r in self.rows(self.export('second'), 'students')}
        self.assertTrue(first.isdisjoint(second))

    def test_existing_output_is_refused_and_failures_leave_nothing_behind(self):
        (self.directory / 'existing').mkdir()
        with self.assertRaises(CommandError):
            self.export('existing')
        with self.assertRaises(CommandError):
            call_command('export_timetable', 'missing-timetable', output=self.directory / 'missing', stdout=StringIO())
        self.assertEqual({p.name for p in self.directory.iterdir()}, {'existing'})

    def test_solver_setup_constraints_and_description_are_exported(self):
        from friprosveta.models import (
            ActivityRealizationSchedulingWindow, ActivityTypeSchedulingRestriction, ManualActivity,
            SolverWeightSettings, TeacherSchedulingWindow,
        )
        other_activity = self.new_activity()
        self.activity.before.add(other_activity)
        rule = SolverConstraint.objects.create(timetable=self.timetable, name='Max hours', constraint_type='MAXHOURSDAY',
                                               value=6, hard=False, weight=3)
        rule.teachers.add(self.teacher)
        rule.groups.add(self.group)
        GroupTimePreference.objects.create(preferenceset=self.prefset, group=self.group, level='CANT', day='FRI',
                                           start='12:00')
        TeacherSchedulingWindow.objects.create(timetable=self.timetable, teacher=self.teacher, day='WED',
                                               start='08:00', end='12:00', weight=100)
        ActivityRealizationSchedulingWindow.objects.create(timetable=self.timetable, realization=self.realization,
                                                           day='WED', unrestricted=True, weight=100)
        ActivityTypeSchedulingRestriction.objects.create(timetable=self.timetable, activity_type='LV', day='MON',
                                                         start='07:00', weight=100)
        manual = ManualActivity.objects.create(timetable=self.timetable, subject=self.subject, lecture_type=self.lt,
                                               name='Consultation', duration=1, fixed_day='THU', fixed_start='09:00')
        manual.teachers.add(self.teacher)
        SolverWeightSettings.objects.create(timetable=self.timetable, room_adjacency_weight=7)

        path = self.export()
        teacher_id = self.rows(path, 'realization_teachers')[0]['teacher_id']
        self.assertEqual(self.rows(path, 'solver_constraints'), [{
            'constraint_id': str(rule.pk), 'name': 'Max hours', 'type': 'MAXHOURSDAY', 'active': '1', 'hard': '0',
            'weight': '3.0', 'value': '6', 'day': '', 'start': ''}])
        self.assertEqual({(r['target_type'], r['target_id']) for r in self.rows(path, 'solver_constraint_targets')},
                         {('teacher', teacher_id), ('group', str(self.group.pk))})
        self.assertEqual(self.rows(path, 'activity_order'),
                         [{'activity_id': str(self.activity.pk), 'before_activity_id': str(other_activity.pk)}])
        self.assertEqual(self.rows(path, 'group_time_preferences')[0]['day'], 'FRI')
        self.assertEqual(self.rows(path, 'teacher_windows')[0]['teacher_id'], teacher_id)
        self.assertEqual(self.rows(path, 'realization_windows')[0]['unrestricted'], '1')
        self.assertEqual(self.rows(path, 'activity_type_restrictions')[0]['start'], '07:00')
        self.assertEqual(self.rows(path, 'manual_activities')[0]['fixed_day'], 'THU')
        self.assertEqual(self.rows(path, 'manual_activity_targets'),
                         [{'manual_id': str(manual.pk), 'target_type': 'teacher', 'target_id': teacher_id}])
        weights = {r['term']: r['weight'] for r in self.rows(path, 'solver_weights')}
        self.assertEqual(weights['room_adjacency_weight'], '7')
        self.assertIn('ready_to_schedule', self.rows(path, 'activities')[0])
        self.assertTrue((path / 'CONSTRAINTS.md').read_text(encoding='utf-8').startswith('#'))

    def new_activity(self):
        from friprosveta.models import Activity
        return Activity.objects.create(activityset=self.activityset, subject=self.subject, lecture_type=self.lt,
                                       name='Course labs 2', short_name='CS_LV2', type='LV', duration=2)

    def test_other_solver_inputs_are_exported(self):
        from timetable.models import (
            ClassroomActivityType, GroupValuePreference, NRequirementsPerStudent, TagTimePreference,
            TagValuePreference, TeacherTimePreference, TeacherValuePreference,
        )
        other_activity = self.new_activity()
        self.activity.mustNotOverlap.add(other_activity)
        TeacherTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher, level='HATE',
                                             day='MON', start='07:00', duration=2)
        TeacherValuePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher, name='MAXHOURSDAY',
                                              value=6, level='CANT')
        GroupValuePreference.objects.create(preferenceset=self.prefset, group=self.group, name='MAXDAYSWEEK',
                                            value=4, level='CANT')
        tag = Tag.objects.create(name='evening', description='PRIVATE note')
        tag.activities.add(self.activity)
        TagTimePreference.objects.create(preferenceset=self.prefset, tag=tag, level='WANT', day='TUE', start='08:00')
        TagValuePreference.objects.create(preferenceset=self.prefset, tag=tag, name='MULSIZE', value=150, level='WANT')
        TagDescriptivePreference.objects.create(preferenceset=self.prefset, tag=tag, typename='SAMEDAY', value='',
                                                level='WANT')
        TagDescriptivePreference.objects.create(preferenceset=self.prefset, tag=tag, typename='COMMENT',
                                                value='PRIVATE text', level='WANT')
        ClassroomActivityType.objects.create(classroom=self.room, activity_type='LV')
        NRequirementsPerStudent.objects.create(activity=self.activity, resource=Resource.objects.create(
            name='Laptop', group=ResourceGroup.objects.create(name='Computers')), n=1)
        respected = Timetable.objects.create(name='Other', slug='other-timetable')
        self.timetable.respects.add(respected)
        foreign_realization, _ = self.cycle(teacher=self.other)
        Allocation.objects.filter(activityRealization=foreign_realization).update(timetable=respected)

        path = self.export()
        teacher_id = self.rows(path, 'realization_teachers')[0]['teacher_id']
        self.assertEqual(self.rows(path, 'activity_no_overlap'), [{
            'activity_id': str(self.activity.pk), 'other_activity_id': str(other_activity.pk)}])
        self.assertEqual(self.rows(path, 'teacher_time_preferences')[0],
                         {'teacher_id': teacher_id, 'day': 'MON', 'start': '07:00', 'duration_hours': '2',
                          'level': 'HATE', 'weight': '1.0'})
        self.assertEqual(self.rows(path, 'teacher_value_preferences')[0]['rule'], 'MAXHOURSDAY')
        self.assertEqual(self.rows(path, 'group_value_preferences')[0]['value'], '4')
        self.assertEqual(self.rows(path, 'tags'), [{'tag_id': str(tag.pk), 'name': 'evening'}])
        self.assertEqual(self.rows(path, 'tag_members'),
                         [{'tag_id': str(tag.pk), 'member_type': 'activity', 'member_id': str(self.activity.pk)}])
        self.assertEqual(self.rows(path, 'tag_time_preferences')[0]['level'], 'WANT')
        self.assertEqual(self.rows(path, 'tag_value_preferences')[0]['value'], '150')
        self.assertEqual([r['rule'] for r in self.rows(path, 'tag_rules')], ['SAMEDAY'])
        self.assertEqual(self.rows(path, 'room_activity_types'), [{'room_id': str(self.room.pk), 'activity_type': 'LV'}])
        self.assertEqual(self.rows(path, 'activity_resources_per_student')[0]['quantity_per_student'], '1.0')
        self.assertEqual(self.rows(path, 'activity_locations')[0]['activity_id'], str(self.activity.pk))
        allocation = self.rows(path, 'respected_allocations')[0]
        self.assertEqual((allocation['timetable_slug'], allocation['day']), ('other-timetable', 'MON'))
        attendees = self.rows(path, 'respected_allocation_attendees')
        self.assertEqual([(r['attendee_type'], r['attendee_id'] in {t['teacher_id'] for t in self.rows(path, 'teachers')})
                          for r in attendees], [('teacher', True)])
        self.assertEqual({r['is_placeholder'] for r in self.rows(path, 'teachers')}, {'0'})
        combined = '\n'.join(file.read_text(encoding='utf-8') for file in path.glob('*.csv'))
        self.assertNotIn('PRIVATE', combined)
