from datetime import datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase

from friprosveta.models import Activity, LectureType, Student, StudentEnrollment, Study, Subject
from friprosveta.studis import Najave
from timetable.models import ActivityRealization, ActivitySet, Group, GroupSet, PreferenceSet, Timetable


class ElectiveCohortGroupTests(TestCase):
    def setUp(self):
        self.groupset = GroupSet.objects.create(name='Elective groups', slug='elective-groups', created=datetime.now())
        self.activityset = ActivitySet.objects.create(name='Elective activities', slug='elective-activities')
        self.timetable = Timetable.objects.create(name='Elective timetable', slug='elective-timetable',
            groupset=self.groupset, activityset=self.activityset,
            preferenceset=PreferenceSet.objects.create(name='Preferences', slug='elective-prefs'))
        self.subject = Subject.objects.create(code='OPTML', name='Elective multimedia course', short_name='OPT')
        kind = LectureType.objects.create(name='Lecture', short_name='P', duration=2)
        self.lecture = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=kind, type='P', duration=2, name='Elective lecture')
        self.realization = ActivityRealization.objects.create(activity=self.lecture)
        self.offering = {'obvezen': False, 'semester': 1, 'sifra_predmeta': self.subject.code}
        self.curriculum = {
            1: {'short_title': 'BUN', 'title': {'sl': 'Univerzitetni študij'}},
            2: {'short_title': 'ML', 'title': {'sl': 'Multimedija'}},
            3: {'short_title': None, 'title': {'sl': 'Program'}},
            4: {'short_title': 'LJ', 'title': {'sl': 'Ljubljana'}},
            5: {'short_title': '3', 'title': {'sl': '3. letnik'}},
        }

    def create_groups(self):
        with patch('friprosveta.management.commands.create_top_level_groups.Najave') as source, patch(
            'friprosveta.management.commands.create_top_level_groups.Studij'
        ):
            source.return_value.get_izvajanja.return_value = [self.offering]
            source.return_value.get_predmetnik.return_value = self.curriculum
            call_command('create_top_level_groups', self.timetable.slug, '2026', '1', stdout=StringIO())

    def prepare_groups(self, *args):
        # Keep real curriculum naming while replacing network access.
        source = object.__new__(Najave)
        with patch('friprosveta.management.commands.prepare_ortools_groups.Najave', return_value=source), patch(
            'friprosveta.management.commands.prepare_ortools_groups.Studij'
        ), patch.object(Subject, 'get_studis_predmetnik', return_value=[(self.offering, self.curriculum)]):
            call_command('prepare_ortools_groups', self.timetable.slug, '2026', *args,
                         stdout=StringIO(), stderr=StringIO())

    def test_create_groups_includes_elective_only_cohort_and_preserves_size_on_rerun(self):
        self.create_groups()
        root = Group.objects.get(groupset=self.groupset, short_name='3_BUN-ML', parent=None)
        root.size = 27
        root.save(update_fields=['size'])
        self.create_groups()
        root.refresh_from_db()
        self.assertEqual(root.size, 27)
        self.assertEqual(Group.objects.filter(groupset=self.groupset, short_name='3_BUN-ML').count(), 1)

    def test_create_groups_filters_other_semesters(self):
        self.offering['semester'] = 2
        self.create_groups()
        self.assertFalse(self.groupset.groups.exists())

    def test_incomplete_elective_curriculum_does_not_block_other_groups(self):
        incomplete = {**self.offering, 'id': 'incomplete'}
        complete = {**self.offering, 'id': 'complete'}
        with patch('friprosveta.management.commands.create_top_level_groups.Najave') as source, patch(
            'friprosveta.management.commands.create_top_level_groups.Studij'
        ):
            source.return_value.get_izvajanja.return_value = [incomplete, complete]
            source.return_value.get_predmetnik.side_effect = [
                {key: value for key, value in self.curriculum.items() if key != 1}, self.curriculum,
            ]
            call_command('create_top_level_groups', self.timetable.slug, '2026', '1', stdout=StringIO())
        self.assertTrue(Group.objects.filter(groupset=self.groupset, short_name='3_BUN-ML', parent=None).exists())

    def test_prepare_creates_elective_root_and_selects_course_group_on_lecture(self):
        study = Study.objects.create(short_name='BUN-ML', name='Multimedija')
        student = Student.objects.create(studentId='MLTEST01', name='Test', surname='Student')
        StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject,
            student=student, study=study, classyear=3, enrollment_type=4)
        for _ in range(2):
            self.prepare_groups()
            root = Group.objects.get(groupset=self.groupset, short_name='3_BUN-ML', parent=None)
            course_group = self.lecture.groups.get(parent=root)
            self.assertEqual(course_group.size, 1)
            self.assertTrue(self.realization.groups.filter(pk=course_group.pk).exists())
            self.assertFalse(self.lecture.groups.filter(pk=root.pk).exists())
            self.assertEqual(self.lecture.groups.filter(parent=root).count(), 1)

    def test_prepare_creates_missing_study_for_elective_curriculum(self):
        self.assertFalse(Study.objects.filter(short_name='BUN-ML').exists())
        self.prepare_groups()
        self.assertTrue(Study.objects.filter(short_name='BUN-ML').exists())
        self.assertTrue(Group.objects.filter(groupset=self.groupset, short_name='3_BUN-ML', parent=None).exists())

    def test_prepare_assigns_elective_exercise_subgroups_to_lab_realizations(self):
        study = Study.objects.create(short_name='BUN-ML', name='Multimedija')
        student = Student.objects.create(studentId='MLTEST02', name='Test', surname='Student')
        StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject,
            student=student, study=study, classyear=3, enrollment_type=4)
        kind = LectureType.objects.create(name='Labs', short_name='LV', duration=2)
        activity = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=kind, type='LV', duration=2, name='Elective labs')
        lab = ActivityRealization.objects.create(activity=activity, intended_size=18)
        self.prepare_groups()
        root = Group.objects.get(groupset=self.groupset, short_name='3_BUN-ML', parent=None)
        lecture_group = self.lecture.groups.get(parent=root)
        self.assertTrue(self.realization.groups.filter(pk=lecture_group.pk).exists())
        exercise_group = activity.groups.get(parent=lecture_group)
        self.assertEqual(exercise_group.size, 1)
        self.assertTrue(lab.groups.filter(pk=exercise_group.pk).exists())
        self.assertFalse(lab.groups.filter(pk__in=[root.pk, lecture_group.pk]).exists())

    def test_mixed_obligatory_and_elective_cohorts_keep_distinct_lecture_links(self):
        other = {key: dict(value) for key, value in self.curriculum.items()}
        other[2] = {'short_title': 'RI', 'title': {'sl': 'Računalništvo'}}
        other[5] = {'short_title': '1', 'title': {'sl': '1. letnik'}}
        curricula = [(self.offering, self.curriculum), ({'obvezen': True}, other)]
        source = object.__new__(Najave)
        with patch('friprosveta.management.commands.prepare_ortools_groups.Najave', return_value=source), patch(
            'friprosveta.management.commands.prepare_ortools_groups.Studij'
        ), patch.object(Subject, 'get_studis_predmetnik', return_value=curricula):
            call_command('prepare_ortools_groups', self.timetable.slug, '2026', stdout=StringIO(), stderr=StringIO())
        elective_root = Group.objects.get(groupset=self.groupset, short_name='3_BUN-ML', parent=None)
        obligatory_root = Group.objects.get(groupset=self.groupset, short_name='1_BUN-RI', parent=None)
        self.assertFalse(self.realization.groups.filter(pk=elective_root.pk).exists())
        self.assertTrue(self.realization.groups.filter(parent=elective_root).exists())
        self.assertTrue(self.realization.groups.filter(pk=obligatory_root.pk).exists())

    def test_complete_elective_and_incomplete_obligatory_curricula_are_both_processed(self):
        partial = {key: value for key, value in self.curriculum.items() if key != 1}
        partial[2] = {'short_title': 'RI', 'sifra': 'BUN-RI', 'title': {'sl': 'Računalništvo'}}
        partial[5] = {'short_title': '1', 'title': {'sl': '1. letnik'}}
        source = object.__new__(Najave)
        curricula = [(self.offering, self.curriculum), ({'obvezen': True}, partial)]
        with patch('friprosveta.management.commands.prepare_ortools_groups.Najave', return_value=source), patch(
            'friprosveta.management.commands.prepare_ortools_groups.Studij'
        ), patch.object(Subject, 'get_studis_predmetnik', return_value=curricula):
            call_command('prepare_ortools_groups', self.timetable.slug, '2026', stdout=StringIO(), stderr=StringIO())
        self.assertTrue(Group.objects.filter(groupset=self.groupset, short_name='3_BUN-ML', parent=None).exists())
        fallback = Group.objects.get(groupset=self.groupset, short_name='1_BUN-RI', parent=None)
        self.assertTrue(self.realization.groups.filter(pk=fallback.pk).exists())

    def test_prepare_dry_run_does_not_save_elective_groups(self):
        self.prepare_groups('--dry-run')
        self.assertFalse(self.groupset.groups.exists())
        self.assertFalse(self.lecture.groups.exists())
        self.assertFalse(self.realization.groups.exists())
        self.assertFalse(Study.objects.filter(short_name='BUN-ML').exists())
