from datetime import datetime
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone

from exchange.models import Exchange
from friprosveta.models import Student, StudentEnrollment, StudentNumberAlias, Study, Subject
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.views import _student_realization_ids
from timetable.models import Activity, ActivityRealization, ActivitySet, Allocation, Group, GroupSet, Timetable


class StudisStudentIdentityTests(TestCase):
    def setUp(self):
        self.study = Study.objects.create(short_name='BUN-RI', name='RI')
        Study.objects.create(short_name='PAD', name='PAD')
        self.groupset = GroupSet.objects.create(slug='import-current', name='Current', created=datetime.now())
        self.old_groupset = GroupSet.objects.create(slug='import-old', name='Old', created=datetime.now())
        self.activityset = ActivitySet.objects.create(slug='import-activities', name='Activities')
        self.timetable = Timetable.objects.create(slug='import-upn', name='Import',
                                                  groupset=self.groupset, activityset=self.activityset)
        self.subjects = [Subject.objects.create(code=code, name=code) for code in ('FIRST', 'SECOND')]
        self.owner = Student.objects.create(studentId='TEST0001', upn='person@students.example.invalid',
                                            name='Existing', surname='Student')
        self.group = Group.objects.create(groupset=self.groupset, name='Current group', short_name='CURRENT', size=5)
        self.owner.groups.add(self.group)
        activity = Activity.objects.create(activityset=self.activityset, name='Labs', type='LV', duration=2)
        self.realization = ActivityRealization.objects.create(activity=activity)
        self.realization.groups.add(self.group)
        self.owner.follows.add(self.realization)
        self.allocation = Allocation.objects.create(timetable=self.timetable, activityRealization=self.realization,
                                                    day='MON', start='08:00')
        self.historical = self.enroll(self.owner, self.subjects[0], self.old_groupset)
        self.enroll(self.owner, self.subjects[0], self.groupset)
        module = 'friprosveta.management.commands.import_studis_students.'
        self.source = self.enterContext(patch(module + 'Studenti')).return_value
        study_api = self.enterContext(patch(module + 'Studij')).return_value
        study_api.get_studijsko_drevo.return_value = []
        study_api.get_predmeti.return_value = [
            {'id': i, 'sifra': subject.code} for i, subject in enumerate(self.subjects)
        ]
        self.enterContext(patch(module + 'Najave'))
        sifranti = self.enterContext(patch(module + 'Sifranti')).return_value
        sifranti.izredni_studij_id = 999
        self.enterContext(patch(module + 'get_study_classyear', return_value=('BUN-RI', 1)))
        self.enterContext(patch.object(Subject, 'get_studis_studies', return_value=[(1, 'BUN-RI')]))

    def enroll(self, student, subject, groupset):
        return StudentEnrollment.objects.create(student=student, subject=subject, groupset=groupset,
                                                study=self.study, classyear=1, enrollment_type=4)

    def entry(self, number='TEST0002', upn='person@students.example.invalid', subjects=(0,), **extra):
        return {
            'vpisna_stevilka': number, 'upn': upn, 'ime': 'Updated', 'priimek': 'Student',
            'id_izvajanje_studija': 1, 'id_nacin_studija': 1, 'id_tip_vpisa': 4,
            'source': 'studis_confirmed',
            'predmetnik': [{'id_predmet': i, 'sifra_predmeta': self.subjects[i].code,
                           'opravlja_vaje': True, 'opravlja_predavanja': True} for i in subjects],
            **extra,
        }

    def run_import(self, *entries):
        self.source.get_student_enrollments.return_value = list(entries)
        output = StringIO()
        call_command('import_studis_students', self.timetable.slug, '2026', '2026-10-11', stdout=output)
        return output.getvalue()

    def grouped_cycle(self, student, label, *, timetable=None, allocated=True):
        timetable = timetable or self.timetable
        group = Group.objects.create(groupset=timetable.groupset, name=label, short_name=label, size=1)
        student.groups.add(group)
        realization = ActivityRealization.objects.create(activity=self.realization.activity)
        realization.groups.add(group)
        if allocated:
            Allocation.objects.create(timetable=timetable, activityRealization=realization,
                                      day='MON', start='08:00')
        return realization

    def _assert_mixed_attendance_merge(self, *, owner_follows):
        duplicate = Student.objects.create(studentId='TEST0002', name='Number', surname='Only')
        other = self.grouped_cycle(duplicate, 'OTHER')
        if owner_follows:
            follower, grouped = self.owner, duplicate
        else:
            self.owner.follows.clear()
            duplicate.follows.add(other)
            follower, grouped = duplicate, self.owner
        ignored = self.grouped_cycle(follower, 'OVERRIDDEN')
        waiting = self.grouped_cycle(grouped, 'UNALLOCATED', allocated=False)
        foreign = Timetable.objects.create(slug='import-foreign', name='Other timetable',
                                           groupset=self.old_groupset, activityset=self.activityset)
        foreign_cycle = self.grouped_cycle(grouped, 'FOREIGN', timetable=foreign)
        expected = {self.realization.pk, other.pk, waiting.pk, foreign_cycle.pk}
        self.assertEqual(_student_realization_ids([self.owner.studentId, duplicate.studentId]), expected)
        allocations = list(Allocation.objects.order_by('pk').values())
        for _ in range(2):
            self.run_import(self.entry())
            self.owner.refresh_from_db()
            self.assertFalse(Student.objects.filter(pk=duplicate.pk).exists())
            self.assertEqual(_student_realization_ids([self.owner.studentId]), expected)
            self.assertEqual(set(self.owner.follows.values_list('pk', flat=True)), expected)
            self.assertNotIn(ignored.pk, expected)
            world = LateExerciseGroupAssigner(self.timetable)
            world._load()
            self.assertEqual(world.attendance[self.owner.pk], set(Allocation.objects.filter(
                timetable=self.timetable, activityRealization_id__in=expected,
            ).values_list('pk', flat=True)))
            self.assertEqual(list(Allocation.objects.order_by('pk').values()), allocations)

    def test_group_attendance_survives_merge_into_upn_owner_with_follows(self):
        self._assert_mixed_attendance_merge(owner_follows=True)

    def test_upn_owners_group_attendance_survives_merging_duplicate_with_follows(self):
        self._assert_mixed_attendance_merge(owner_follows=False)

    def test_two_group_only_records_remain_group_driven_after_merge(self):
        self.owner.follows.clear()
        duplicate = Student.objects.create(studentId='TEST0002', name='Number', surname='Only')
        other = self.grouped_cycle(duplicate, 'OTHER')
        self.run_import(self.entry())
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.follows.exists())
        added = self.grouped_cycle(self.owner, 'ADDED_AFTER_IMPORT')
        self.assertEqual(_student_realization_ids([self.owner.studentId]),
                         {self.realization.pk, other.pk, added.pk})

    def test_changed_number_keeps_upn_identity_attendance_history_and_login_on_rerun(self):
        before = list(Allocation.objects.values())
        for _ in range(2):
            self.run_import(self.entry())
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.studentId, 'TEST0002')
            self.assertEqual(self.owner.name, 'Updated')
            self.assertEqual(Student.objects.count(), 1)
            self.assertEqual(list(self.owner.groups.all()), [self.group])
            self.assertEqual(list(self.owner.follows.all()), [self.realization])
            self.assertEqual(StudentEnrollment.objects.filter(groupset=self.groupset).get().student_id, self.owner.pk)
            self.historical.refresh_from_db()
            self.assertEqual(self.historical.student_id, self.owner.pk)
            self.assertEqual(list(Allocation.objects.values()), before)
            self.group.refresh_from_db()
            self.assertEqual(self.group.size, 5)
        user = User.objects.create_user('login-user', email=self.owner.upn.upper())
        self.assertEqual(Student.from_user(user).pk, self.owner.pk)

    def test_existing_number_only_duplicate_merges_all_links_and_exchange_history(self):
        duplicate = Student.objects.create(studentId='TEST0002', name='Number', surname='Only')
        StudentNumberAlias.objects.create(number='TEST0003', student=duplicate)
        other_group = Group.objects.create(groupset=self.old_groupset, name='Old group', short_name='OLD', size=4)
        duplicate.groups.add(self.group, other_group)
        other_realization = ActivityRealization.objects.create(activity=self.realization.activity)
        duplicate.follows.add(self.realization, other_realization)
        historical = self.enroll(duplicate, self.subjects[1], self.old_groupset)
        exchange = Exchange.objects.create(allocation_from=self.allocation, initiator_student=duplicate,
                                           requested_finalizer_student=duplicate, date_created=timezone.now())
        duplicate_pk = duplicate.pk
        for _ in range(2):
            self.run_import(self.entry(subjects=(1,)))
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.studentId, 'TEST0002')
            self.assertFalse(Student.objects.filter(pk=duplicate_pk).exists())
            self.assertEqual(set(self.owner.groups.all()), {self.group, other_group})
            self.assertEqual(set(self.owner.follows.all()), {self.realization, other_realization})
            historical.refresh_from_db()
            exchange.refresh_from_db()
            self.assertEqual(historical.student_id, self.owner.pk)
            self.assertEqual(exchange.initiator_student_id, self.owner.pk)
            self.assertEqual(exchange.requested_finalizer_student_id, self.owner.pk)
            self.assertEqual(set(self.owner.enrolled_subjects.filter(groupset=self.old_groupset)
                                 .values_list('subject_id', flat=True)), {s.pk for s in self.subjects})
            self.assertTrue(Allocation.objects.filter(pk=self.allocation.pk).exists())
            self.assertEqual(StudentNumberAlias.objects.get(number='TEST0003').student_id, self.owner.pk)

    def test_case_insensitive_upn_and_legacy_case_duplicate_are_one_identity(self):
        duplicate = Student.objects.create(studentId='TEST0004', upn=self.owner.upn.upper(),
                                            name='Case', surname='Variant')
        history = self.enroll(duplicate, self.subjects[1], self.old_groupset)
        self.run_import(self.entry(upn='  PERSON@students.example.invalid  '))
        self.owner.refresh_from_db()
        self.assertEqual(Student.objects.count(), 1)
        self.assertEqual(self.owner.upn, 'person@students.example.invalid')
        self.assertEqual(self.owner.studentId, 'TEST0002')
        history.refresh_from_db()
        self.assertEqual(history.student_id, self.owner.pk)

    def test_two_numbers_with_the_same_upn_keep_both_course_enrollments(self):
        for _ in range(2):
            self.run_import(self.entry(number='TEST0001'), self.entry(subjects=(1, 1)))
            self.assertEqual(Student.objects.count(), 1)
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.studentId, 'TEST0002')
            enrollments = StudentEnrollment.objects.filter(groupset=self.groupset)
            self.assertEqual(enrollments.count(), 2)
            self.assertEqual(set(enrollments.values_list('student_id', flat=True)), {self.owner.pk})
            self.assertEqual(set(enrollments.values_list('subject_id', flat=True)), {s.pk for s in self.subjects})

    def test_late_case_merge_keeps_one_enrollment_per_subject_on_repeat_import(self):
        duplicate = Student.objects.create(studentId='TEST0004', upn=self.owner.upn.upper(),
                                            name='Case', surname='Variant')
        historical = self.enroll(duplicate, self.subjects[0], self.old_groupset)
        entries = [self.entry(number=self.owner.studentId, upn=None),
                   self.entry(number=duplicate.studentId, upn=None),
                   self.entry(subjects=(0, 1))]
        for _ in range(2):
            self.run_import(*entries)
            self.owner.refresh_from_db()
            self.assertEqual(Student.objects.count(), 1)
            self.assertEqual(self.owner.studentId, 'TEST0002')
            enrollments = StudentEnrollment.objects.filter(groupset=self.groupset)
            self.assertEqual(enrollments.count(), 2)
            self.assertEqual(set(enrollments.values_list('student_id', flat=True)), {self.owner.pk})
            self.assertEqual(set(enrollments.values_list('subject_id', flat=True)), {s.pk for s in self.subjects})
            self.assertEqual(set(self.owner.number_aliases.values_list('number', flat=True)),
                              {'TEST0001', 'TEST0004', 'TEST0002'})
            historical.refresh_from_db()
            self.historical.refresh_from_db()
            self.assertEqual(historical.student_id, self.owner.pk)
            self.assertEqual(self.historical.student_id, self.owner.pk)

    def test_late_merge_without_courses_keeps_latest_details_of_earlier_enrollments(self):
        duplicate = Student.objects.create(studentId='TEST0004', upn=self.owner.upn.upper(),
                                            name='Case', surname='Variant')
        entries = [self.entry(number=self.owner.studentId, upn=None, subjects=(0, 1),
                              source='studis_preenrolment'),
                   self.entry(number=duplicate.studentId, upn=None, source='studis_unconfirmed', id_tip_vpisa=1),
                   self.entry(subjects=())]
        for _ in range(2):
            self.run_import(*entries)
            self.assertEqual(Student.objects.count(), 1)
            enrollments = StudentEnrollment.objects.filter(groupset=self.groupset)
            self.assertEqual(enrollments.count(), 2)
            first = enrollments.get(subject=self.subjects[0])
            self.assertEqual(first.student_id, self.owner.pk)
            self.assertEqual(first.source, 'studis_unconfirmed')
            self.assertEqual(first.enrollment_type, '1')
            self.assertEqual(first.study.short_name, 'PAD')
            self.assertEqual(first.classyear, 8)
            second = enrollments.get(subject=self.subjects[1])
            self.assertEqual(second.student_id, self.owner.pk)
            self.assertEqual(second.source, 'studis_preenrolment')
            self.assertEqual(second.enrollment_type, '4')
            self.assertEqual(second.study, self.study)
            self.assertEqual(second.classyear, 1)

    def test_mixed_old_number_without_upn_and_new_number_is_repeatable(self):
        old_number = self.owner.studentId
        entries = [self.entry(number=old_number, upn=None), self.entry(subjects=(1,))]
        for _ in range(3):
            self.run_import(*entries)
            self.owner.refresh_from_db()
            self.assertEqual(Student.objects.count(), 1)
            self.assertEqual(self.owner.studentId, 'TEST0002')
            enrollments = StudentEnrollment.objects.filter(groupset=self.groupset)
            self.assertEqual(set(enrollments.values_list('student_id', flat=True)), {self.owner.pk})
            self.assertEqual(set(enrollments.values_list('subject_id', flat=True)), {s.pk for s in self.subjects})
            self.assertEqual(enrollments.count(), 2)
            self.assertEqual(set(self.owner.number_aliases.values_list('number', flat=True)),
                              {old_number, 'TEST0002'})

    def test_later_import_can_resolve_only_the_old_number_without_upn(self):
        old_number = self.owner.studentId
        self.run_import(self.entry())
        for _ in range(2):
            self.run_import(self.entry(number=old_number, upn=None, subjects=(1,)))
            self.owner.refresh_from_db()
            self.assertEqual(Student.objects.count(), 1)
            self.assertEqual(self.owner.studentId, 'TEST0002')
            self.assertEqual(self.owner.upn, 'person@students.example.invalid')
            enrollment = StudentEnrollment.objects.get(groupset=self.groupset)
            self.assertEqual(enrollment.student_id, self.owner.pk)
            self.assertEqual(enrollment.subject_id, self.subjects[1].pk)

    def test_alias_can_reconcile_a_recreated_number_only_record(self):
        old_number = self.owner.studentId
        self.run_import(self.entry())
        duplicate = Student.objects.create(studentId=old_number, name='Legacy', surname='Number')
        other = self.grouped_cycle(duplicate, 'OLD_ALIAS_GROUP')
        self.run_import(self.entry(number=old_number, upn=None, subjects=(1,)))
        self.owner.refresh_from_db()
        self.assertFalse(Student.objects.filter(pk=duplicate.pk).exists())
        self.assertEqual(self.owner.studentId, 'TEST0002')
        self.assertEqual(StudentEnrollment.objects.get(groupset=self.groupset).student_id, self.owner.pk)
        self.assertIn(other.pk, _student_realization_ids([self.owner.studentId]))

    def test_later_source_for_the_same_number_still_replaces_earlier_courses(self):
        self.run_import(
            self.entry(subjects=(0,), source='studis_unconfirmed'),
            self.entry(subjects=(1,), source='studis_confirmed'),
        )
        enrollment = StudentEnrollment.objects.get(groupset=self.groupset)
        self.assertEqual(enrollment.subject, self.subjects[1])
        self.assertEqual(enrollment.source, 'studis_confirmed')
        self.assertEqual(enrollment.student_id, self.owner.pk)

    def test_missing_upn_in_later_source_preserves_earlier_upn_and_latest_courses(self):
        for missing_upn in (None, '', '  '):
            with self.subTest(missing_upn=missing_upn):
                self.owner.upn = None
                self.owner.save(update_fields=['upn'])
                earlier = self.entry(number=self.owner.studentId, source='studis_unconfirmed')
                later = self.entry(number=self.owner.studentId, upn=missing_upn, subjects=(1,))
                self.run_import(earlier, later)
                self.owner.refresh_from_db()
                self.assertEqual(self.owner.upn, 'person@students.example.invalid')
                self.assertEqual(later['upn'], missing_upn)
                enrollment = StudentEnrollment.objects.get(groupset=self.groupset)
                self.assertEqual(enrollment.subject, self.subjects[1])
                self.assertEqual(enrollment.source, 'studis_confirmed')

    def test_case_variants_across_sources_keep_latest_enrollment_details(self):
        earlier = self.entry(upn='  PERSON@students.example.invalid  ', source='studis_unconfirmed')
        later = self.entry(subjects=(1,), id_tip_vpisa=1)
        self.run_import(earlier, later)
        self.owner.refresh_from_db()
        self.assertEqual(Student.objects.count(), 1)
        self.assertEqual(self.owner.upn, 'person@students.example.invalid')
        self.assertEqual(earlier['upn'], '  PERSON@students.example.invalid  ')
        enrollment = StudentEnrollment.objects.get(groupset=self.groupset)
        self.assertEqual(enrollment.student_id, self.owner.pk)
        self.assertEqual(enrollment.subject, self.subjects[1])
        self.assertEqual(enrollment.source, 'studis_confirmed')
        self.assertEqual(enrollment.enrollment_type, '1')
        self.assertEqual(enrollment.study.short_name, 'PAD')

    def test_earlier_source_upn_still_resolves_a_changed_number(self):
        later = self.entry(subjects=(1,))
        del later['upn']
        for _ in range(2):
            self.run_import(self.entry(source='studis_unconfirmed'), later)
            self.owner.refresh_from_db()
            self.assertEqual(Student.objects.count(), 1)
            self.assertEqual(self.owner.studentId, 'TEST0002')
            self.assertEqual(self.owner.upn, 'person@students.example.invalid')
            self.assertNotIn('upn', later)
            enrollment = StudentEnrollment.objects.get(groupset=self.groupset)
            self.assertEqual(enrollment.student_id, self.owner.pk)
            self.assertEqual(enrollment.subject, self.subjects[1])

    def test_missing_or_blank_upn_keeps_existing_number_identity_and_upn(self):
        for upn in (None, '', '  '):
            with self.subTest(upn=upn):
                self.run_import(self.entry(number=self.owner.studentId, upn=upn))
                self.owner.refresh_from_db()
                self.assertEqual(self.owner.upn, 'person@students.example.invalid')
                self.assertEqual(Student.objects.count(), 1)

    def test_unidentified_number_record_can_acquire_upn(self):
        self.owner.upn = None
        self.owner.save(update_fields=['upn'])
        self.run_import(self.entry(number=self.owner.studentId))
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.upn, 'person@students.example.invalid')
        self.assertEqual(Student.objects.count(), 1)

    def test_new_student_with_blank_upn_uses_null_and_remains_repeatable(self):
        for _ in range(2):
            self.run_import(self.entry(number='TEST0005', upn='  '))
            student = Student.objects.get(studentId='TEST0005')
            self.assertIsNone(student.upn)
            self.assertEqual(Student.objects.count(), 2)

    def test_studis_corrects_reported_upn_by_number_in_either_direction(self):
        self.owner.studentId = 'TEST0006'
        self.owner.upn = 'test123@students.example.invalid'
        self.owner.save(update_fields=['studentId', 'upn'])
        user = User.objects.create_user('corrected-upn-login')
        allocations = list(Allocation.objects.order_by('pk').values())
        for upn in ('test00123@students.example.invalid', 'test123@students.example.invalid'):
            for _ in range(2):
                self.run_import(self.entry(number='TEST0006', upn=upn))
                self.owner.refresh_from_db()
                self.assertEqual(Student.objects.count(), 1)
                self.assertEqual(self.owner.upn, upn)
                self.assertEqual(self.owner.studentId, 'TEST0006')
                self.assertEqual(list(self.owner.groups.all()), [self.group])
                self.assertEqual(_student_realization_ids([self.owner.studentId]), {self.realization.pk})
                self.historical.refresh_from_db()
                self.assertEqual(self.historical.student_id, self.owner.pk)
                self.assertEqual(StudentEnrollment.objects.get(groupset=self.groupset).student_id, self.owner.pk)
                self.assertEqual(list(Allocation.objects.order_by('pk').values()), allocations)
                user.email = upn
                user.save(update_fields=['email'])
                self.assertEqual(Student.from_user(user).pk, self.owner.pk)

    def test_studis_correction_merges_into_existing_upn_owner(self):
        target = Student.objects.create(studentId='TEST0005', upn='corrected@students.example.invalid',
                                         name='Corrected', surname='Identity')
        other_cycle = self.grouped_cycle(target, 'CORRECTED_UPN_GROUP')
        target_history = self.enroll(target, self.subjects[1], self.old_groupset)
        StudentNumberAlias.objects.create(number='TEST0003', student=self.owner)
        exchange = Exchange.objects.create(allocation_from=self.allocation, initiator_student=self.owner,
                                           requested_finalizer_student=self.owner, date_created=timezone.now())
        old_pk = self.owner.pk
        entries = [self.entry(number=self.owner.studentId, upn=target.upn)]
        for _ in range(2):
            self.run_import(*entries)
            target.refresh_from_db()
            self.assertFalse(Student.objects.filter(pk=old_pk).exists())
            self.assertEqual(Student.objects.count(), 1)
            self.assertEqual(target.studentId, 'TEST0001')
            self.assertEqual(target.upn, 'corrected@students.example.invalid')
            self.assertEqual(target.groups.count(), 2)
            self.assertEqual(_student_realization_ids([target.studentId]), {self.realization.pk, other_cycle.pk})
            self.assertEqual(set(target.number_aliases.values_list('number', flat=True)),
                              {'TEST0001', 'TEST0005', 'TEST0003'})
            self.historical.refresh_from_db()
            target_history.refresh_from_db()
            exchange.refresh_from_db()
            self.assertEqual(self.historical.student_id, target.pk)
            self.assertEqual(target_history.student_id, target.pk)
            self.assertEqual(exchange.initiator_student_id, target.pk)
            self.assertEqual(exchange.requested_finalizer_student_id, target.pk)
            self.assertEqual(StudentEnrollment.objects.get(groupset=self.groupset).student_id, target.pk)

    def test_latest_source_upn_corrects_earlier_source_and_database(self):
        number = self.owner.studentId
        earlier = self.entry(number=number, source='studis_unconfirmed')
        later = self.entry(number=number, upn='corrected@students.example.invalid', subjects=(1,), id_tip_vpisa=1)
        blank = {**later, 'upn': None}
        for entries in ((earlier, later), (earlier, blank, later), (earlier, later, blank)):
            with self.subTest(upns=[entry['upn'] for entry in entries]):
                for _ in range(2):
                    self.run_import(*entries)
                    self.owner.refresh_from_db()
                    self.assertEqual(Student.objects.count(), 1)
                    self.assertEqual(self.owner.upn, 'corrected@students.example.invalid')
                    self.assertEqual(earlier['upn'], 'person@students.example.invalid')
                    self.assertIsNone(blank['upn'])
                    enrollment = StudentEnrollment.objects.get(groupset=self.groupset)
                    self.assertEqual(enrollment.student_id, self.owner.pk)
                    self.assertEqual(enrollment.subject, self.subjects[1])
                    self.assertEqual(enrollment.source, 'studis_confirmed')
                    self.assertEqual(enrollment.enrollment_type, '1')
                    self.assertEqual(enrollment.study.short_name, 'PAD')

    def test_superseded_source_upn_does_not_merge_another_identity(self):
        other = Student.objects.create(studentId='TEST0007', upn='other@students.example.invalid',
                                        name='Other', surname='Student')
        other_history = self.enroll(other, self.subjects[1], self.old_groupset)
        for _ in range(2):
            self.run_import(
                self.entry(number=self.owner.studentId, upn=other.upn, source='studis_unconfirmed'),
                self.entry(number=self.owner.studentId, subjects=(1,)),
            )
            self.owner.refresh_from_db()
            other.refresh_from_db()
            other_history.refresh_from_db()
            self.assertEqual(Student.objects.count(), 2)
            self.assertEqual(self.owner.upn, 'person@students.example.invalid')
            self.assertEqual(other.upn, 'other@students.example.invalid')
            self.assertEqual(other.studentId, 'TEST0007')
            self.assertEqual(other_history.student_id, other.pk)
            self.assertEqual(StudentEnrollment.objects.get(groupset=self.groupset).student_id, self.owner.pk)

    def test_upn_correction_can_resolve_a_historical_number_alias(self):
        old_number = self.owner.studentId
        self.run_import(self.entry())
        for _ in range(2):
            self.run_import(self.entry(number=old_number, upn='corrected@students.example.invalid'))
            self.owner.refresh_from_db()
            self.assertEqual(Student.objects.count(), 1)
            self.assertEqual(self.owner.upn, 'corrected@students.example.invalid')
            self.assertEqual(self.owner.studentId, old_number)
            self.assertEqual(set(self.owner.number_aliases.values_list('number', flat=True)),
                              {old_number, 'TEST0002'})

    def test_historical_alias_without_source_upn_cannot_merge_distinct_identities(self):
        old_number = self.owner.studentId
        self.run_import(self.entry())
        other = Student.objects.create(studentId=old_number, upn='other@students.example.invalid',
                                        name='Other', surname='Student')
        enrollments = list(StudentEnrollment.objects.order_by('pk').values())
        with self.assertRaisesMessage(CommandError, 'conflicting identities'):
            self.run_import(self.entry(number=old_number, upn=None))
        self.assertTrue(Student.objects.filter(pk=other.pk).exists())
        self.assertEqual(StudentNumberAlias.objects.get(number=old_number).student_id, self.owner.pk)
        self.assertEqual(list(StudentEnrollment.objects.order_by('pk').values()), enrollments)

    def test_studis_upn_resolves_a_number_and_alias_conflict(self):
        old_number = self.owner.studentId
        self.run_import(self.entry())
        other = Student.objects.create(studentId=old_number, upn='other@students.example.invalid',
                                        name='Other', surname='Student')
        other_cycle = self.grouped_cycle(other, 'ALIAS_CONFLICT')
        for _ in range(2):
            self.run_import(self.entry(number=old_number, upn=self.owner.upn))
            self.owner.refresh_from_db()
            self.assertFalse(Student.objects.filter(pk=other.pk).exists())
            self.assertEqual(Student.objects.count(), 1)
            self.assertEqual(self.owner.upn, 'person@students.example.invalid')
            self.assertEqual(StudentNumberAlias.objects.get(number=old_number).student_id, self.owner.pk)
            self.assertEqual(_student_realization_ids([self.owner.studentId]), {self.realization.pk, other_cycle.pk})

    def test_failure_later_in_import_rolls_back_renumbering_merge_and_enrollments(self):
        duplicate = Student.objects.create(studentId='TEST0002', upn='outdated@students.example.invalid',
                                            name='Outdated', surname='Identity')
        history = self.enroll(duplicate, self.subjects[1], self.old_groupset)
        duplicate.groups.add(self.group)
        self.grouped_cycle(duplicate, 'ROLLBACK_GROUP')
        StudentNumberAlias.objects.create(number='TEST0003', student=duplicate)
        students = list(Student.objects.order_by('pk').values())
        enrollments = list(StudentEnrollment.objects.order_by('pk').values())
        links = list(Student.groups.through.objects.order_by('pk').values())
        follows = list(Student.follows.through.objects.order_by('pk').values())
        aliases = list(StudentNumberAlias.objects.order_by('pk').values())
        broken = self.entry(number='TEST0005', upn='another@students.example.invalid')
        broken['predmetnik'][0]['sifra_predmeta'] = 'INCORRECT'
        with self.assertRaises(AssertionError):
            self.run_import(self.entry(), broken)
        self.assertEqual(list(Student.objects.order_by('pk').values()), students)
        self.assertEqual(list(StudentEnrollment.objects.order_by('pk').values()), enrollments)
        self.assertEqual(list(Student.groups.through.objects.order_by('pk').values()), links)
        self.assertEqual(list(Student.follows.through.objects.order_by('pk').values()), follows)
        self.assertEqual(list(StudentNumberAlias.objects.order_by('pk').values()), aliases)
        history.refresh_from_db()
        self.assertEqual(history.student_id, duplicate.pk)
