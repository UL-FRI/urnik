from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection, connections
from django.test import TestCase, TransactionTestCase
from django.urls import reverse
from io import StringIO
from unittest import skipUnless
from unittest.mock import patch

from frinajave.models import CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import Activity, CycleReconciliationSettings, ExerciseCycleMetadata, LectureType, Student, StudentEnrollment, Study, Subject
from friprosveta.services.exercise_balancing import BalanceBlocked, ExerciseGroupBalancer
from friprosveta.services.group_assignment_safety import TimetableOperationBusy
from friprosveta.services import group_assignment_safety
from timetable.models import ActivityRealization, ActivitySet, Allocation, Classroom, Group, GroupSet, GroupTimePreference, GroupValuePreference, Location, PreferenceSet, SolverConstraint, Tag, TagTimePreference, Teacher, Timetable, TimetableSet, WEEKDAYS


class ExerciseGroupBalanceFixtures:
    def setUp(self):
        self.groupset = GroupSet.objects.create(name="Groups", slug="balance-groups", created=datetime.now())
        self.activityset = ActivitySet.objects.create(name="Activities", slug="balance-activities")
        self.timetable = Timetable.objects.create(name="Timetable", slug="balance-tt",
                                                  groupset=self.groupset, activityset=self.activityset)
        ttset = TimetableSet.objects.create(name="Term", slug="balance-term")
        ttset.timetables.add(self.timetable)
        CycleReconciliationSettings.objects.create(timetable=self.timetable, timetable_set=ttset, year=2026, semester=1)
        self.subject = Subject.objects.create(code="BAL", name="Balanced course")
        self.other = Subject.objects.create(code="OTHER", name="Other course")
        p = LectureType.objects.create(name="Lecture", short_name="P", duration=2)
        lv = LectureType.objects.create(name="Lab", short_name="LV", duration=2)
        self.activity = Activity.objects.create(activityset=self.activityset, subject=self.subject,
                                                lecture_type=lv, type="LV", duration=2, name="Balanced lab")
        other_activity = Activity.objects.create(activityset=self.activityset, subject=self.other,
                                                 lecture_type=lv, type="LV", duration=2, name="Other lab")
        lecture = Activity.objects.create(activityset=self.activityset, subject=self.subject,
                                          lecture_type=p, type="P", duration=2, name="Lecture")
        self.study = Study.objects.create(name="Study", short_name="BUN-RI")
        self.parent = Group.objects.create(groupset=self.groupset, name="First year", short_name="1_BUN-RI", size=5)
        lecture.groups.add(self.parent)
        self.students = []
        for index in range(5):
            student = Student.objects.create(studentId=f"TST{index:05}", name="Student", surname=str(index))
            self.students.append(student)
            StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject, student=student,
                                             study=self.study, classyear=1, enrollment_type=4)
        self.parent.students.add(*self.students)
        self.old = []
        for number, members in enumerate((self.students[:3], self.students[3:]), 1):
            group = Group.objects.create(groupset=self.groupset, parent=self.parent, size=len(members),
                                         short_name=f"1_BUN-RI_LV_{number:02}", name=f"Shared {number}")
            group.students.add(*members)
            self.activity.groups.add(group)
            other_activity.groups.add(group)
            other_realization = ActivityRealization.objects.create(activity=other_activity)
            other_realization.groups.add(group)
            self.old.append((group, other_realization))
        location = Location.objects.create(name="Campus")
        room = Classroom.objects.create(location=location, name="Lab", short_name="LAB", capacity=3)
        teacher = Teacher.objects.create(user=User.objects.create_user("balance-teacher"), code="BALANCE")
        self.realizations = []
        for index, (group, _other_realization) in enumerate(self.old):
            realization = ActivityRealization.objects.create(activity=self.activity, intended_size=3)
            realization.teachers.add(teacher)
            realization.groups.add(group)
            Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                                      classroom=room, day=("MON", "TUE")[index], start="08:00")
            self.realizations.append(realization)
        TeacherSubjectCycles.objects.create(timetable_set=ttset, subject_code=self.subject.code,
                                            teacher_code=teacher.code, lecture_type=lv.pk,
                                            instruction_type=1, cycles=2)
        CycleSourceSnapshot.objects.create(timetable_set=ttset, subject_code=self.subject.code,
                                           year=2026, semester=1, revision="balanced-source",
                                           entries=[{"teacher": teacher.code, "type": "LV", "style": 1, "cycles": "2"}])

    def balancer(self):
        return ExerciseGroupBalancer(self.timetable, self.subject.code)


class ExerciseGroupBalanceTests(ExerciseGroupBalanceFixtures, TestCase):
    def test_lecture_only_solver_rule_on_an_exercise_group_does_not_block_balancing(self):
        rule = SolverConstraint.objects.create(timetable=self.timetable, name='Root lecture hours',
            constraint_type='MAXLECTUREHOURSDAY', active=True, hard=True, value=6)
        rule.groups.add(self.old[0][0])
        self.realizations[1].groups.clear()
        plan = self.balancer().preview()
        self.assertFalse(plan.error, plan.error)
        self.balancer().apply(plan.fingerprint)
        self.assertEqual(Student.attending(self.realizations).count(), 5)
        self.assertEqual(list(rule.groups.all()), [self.old[0][0]])

    def test_exercise_relevant_rule_on_retained_parent_still_blocks_balancing(self):
        rule = SolverConstraint.objects.create(timetable=self.timetable, name='All hours',
            constraint_type='MAXHOURSDAY', active=True, hard=True, value=2)
        rule.groups.add(self.parent)
        before = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        with self.assertRaisesMessage(BalanceBlocked, 'custom preferences'):
            self.balancer().preview()
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), before)

    def test_teacherless_cycle_can_be_balanced_with_stale_teaching_metadata(self):
        first = self.realizations[0]
        teacher = first.teachers.get()
        metadata = ExerciseCycleMetadata.objects.create(realization=first, instruction_type=1,
                                                        shares={str(teacher.pk): '1'})
        first.teachers.clear()
        plan = self.balancer().preview()
        self.assertFalse(plan.error, plan.error)
        self.balancer().apply(plan.fingerprint)
        self.assertEqual(Student.attending(self.realizations).count(), 5)
        self.assertFalse(first.teachers.exists())
        metadata.refresh_from_db()
        self.assertEqual(metadata.shares, {str(teacher.pk): '1'})

    def test_explicit_section_sizes_limit_balancing_even_in_a_larger_room(self):
        ActivityRealization.objects.filter(pk__in=[r.pk for r in self.realizations]).update(intended_size=2)
        before = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        plan = self.balancer().preview()
        self.assertTrue(plan.error)
        with self.assertRaises(BalanceBlocked):
            self.balancer().apply(plan.fingerprint)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), before)

    def test_balancing_respects_smaller_section_and_unset_section_size(self):
        first, second = self.realizations
        first.intended_size = 2
        first.save(update_fields=['intended_size'])
        second.intended_size = 0
        second.save(update_fields=['intended_size'])
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.assertEqual(plan.loads, {str(first.pk): 2, str(second.pk): 3})
        self.balancer().apply(plan.fingerprint)
        self.assertEqual(Student.attending([first.pk]).count(), 2)
        self.assertEqual(Student.attending([second.pk]).count(), 3)

    def add_intermediate_ancestor(self):
        ancestor = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                        short_name='1_BUN-RI_SECTION', name='Intermediate section', size=5)
        branch = Group.objects.create(groupset=self.groupset, parent=ancestor,
                                      short_name='1_BUN-RI_BRANCH', name='Intermediate branch', size=5)
        for group, _realization in self.old:
            group.parent = branch
            group.save(update_fields=['parent'])
        return ancestor

    def assert_ancestor_rule_blocks_changes(self, fingerprint):
        def attendance_state():
            return (
                list(Group.objects.order_by('pk').values()),
                list(Student.groups.through.objects.order_by('pk').values()),
                list(Activity.groups.through.objects.order_by('pk').values()),
                list(ActivityRealization.groups.through.objects.order_by('pk').values()),
                list(Allocation.objects.order_by('pk').values()),
            )

        before = attendance_state()
        with self.assertRaisesRegex(BalanceBlocked, 'bypassed ancestors'):
            self.balancer().preview()
        with self.assertRaisesRegex(BalanceBlocked, 'bypassed ancestors'):
            self.balancer().apply(fingerprint)
        self.assertEqual(attendance_state(), before)

    def assert_stale_clash_preview_is_rejected(self, change):
        first_group, other_realization = self.old[0]
        second_group, _realization = self.old[1]
        second_group.students.remove(self.students[3])
        first_group.students.add(self.students[3])
        room = Allocation.objects.get(activityRealization=self.realizations[0]).classroom
        other_room = Classroom.objects.create(location=room.location, name='Other room',
                                              short_name='OTHER', capacity=20)
        conflict = Allocation.objects.create(timetable=self.timetable, activityRealization=other_realization,
                                             classroom=other_room, day='TUE', start='08:00')
        self.client.force_login(User.objects.create_user('stale-balance-admin', is_superuser=True))
        url = reverse('exercise_balance_preview', kwargs={'timetable_slug': self.timetable.slug})
        original_preview = ExerciseGroupBalancer.preview

        def changed_preview(balancer):
            plan = original_preview(balancer)
            self.assertFalse(plan.error)
            self.assertTrue(plan.new_clashes)
            if change == 'delete':
                conflict.delete()
            else:
                Allocation.objects.filter(pk=conflict.pk).update(day='WED')
            return plan

        with patch.object(ExerciseGroupBalancer, 'preview', autospec=True, side_effect=changed_preview):
            response = self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                             'time_limit': '10', 'action': 'preview'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Timetable changed while preparing the preview')
        self.assertIsNone(response.context['plan'])
        self.assertNotContains(response, 'Apply this balance')
        self.assertNotIn('exercise_balance_preview_{}'.format(self.timetable.pk), self.client.session)

    def test_balance_replaces_only_course_links_not_shared_memberships_or_allocations(self):
        before_allocations = list(Allocation.objects.order_by('pk').values())
        before_realizations = list(ActivityRealization.objects.order_by('pk').values())
        before_students = {group.pk: list(group.students.values_list('pk', flat=True)) for group, _r in self.old}
        before_other_links = {r.pk: list(r.groups.values_list('pk', flat=True)) for _g, r in self.old}
        preview = self.balancer().preview()
        self.assertFalse(preview.error)
        self.assertEqual(sorted(sum(map(len, groups.values())) for groups in preview.assignments.values()), [2, 3])
        self.assertFalse(preview.new_clashes)
        applied = self.balancer().apply(preview.fingerprint)
        self.assertEqual(applied.fingerprint, preview.fingerprint)
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before_allocations)
        self.assertEqual(list(ActivityRealization.objects.order_by('pk').values()), before_realizations)
        for group, other_realization in self.old:
            self.assertEqual(list(group.students.values_list('pk', flat=True)), before_students[group.pk])
            self.assertEqual(list(other_realization.groups.values_list('pk', flat=True)),
                             before_other_links[other_realization.pk])
            self.assertFalse(self.activity.groups.filter(pk=group.pk).exists())
        membership = []
        for realization in self.realizations:
            groups = list(realization.groups.all())
            self.assertEqual(len(groups), 1)
            membership.extend(groups[0].students.values_list('pk', flat=True))
        self.assertEqual(set(membership), {student.pk for student in self.students})
        self.assertEqual(len(membership), len(self.students))
        again = self.balancer().preview()
        self.assertFalse(again.error)
        self.assertEqual(len(Group.objects.filter(groupset=self.groupset)), 5)
        self.balancer().apply(again.fingerprint)
        self.assertEqual(len(Group.objects.filter(groupset=self.groupset)), 5)
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before_allocations)
        self.assertEqual(list(ActivityRealization.objects.order_by('pk').values()), before_realizations)

    def test_long_programme_names_do_not_collide_and_balance_can_be_reapplied(self):
        old_code = self.subject.code
        self.subject.code = 'ABCDEFGHIJKLMNOP'
        self.subject.save(update_fields=['code'])
        TeacherSubjectCycles.objects.filter(subject_code=old_code).update(subject_code=self.subject.code)
        CycleSourceSnapshot.objects.filter(subject_code=old_code).update(subject_code=self.subject.code)
        self.study.short_name = 'A' * 31 + 'X'
        self.study.save(update_fields=['short_name'])
        self.parent.short_name = '1_' + self.study.short_name
        self.parent.save(update_fields=['short_name'])
        other_study = Study.objects.create(short_name='A' * 31 + 'Y', name='Other programme')
        other_parent = Group.objects.create(groupset=self.groupset, short_name='1_' + other_study.short_name,
                                            name='Other first year', size=2)
        lecture = Activity.objects.get(activityset=self.activityset, subject=self.subject, type='P')
        lecture.groups.add(other_parent)
        for index in range(2):
            student = Student.objects.create(studentId=f'LONG{index:04}', name='Other', surname=str(index))
            StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject,
                                             student=student, study=other_study, classyear=1, enrollment_type=4)
            other_parent.students.add(student)
        preferences = PreferenceSet.objects.create(name='Programme availability', slug='long-programme-availability')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=preferences, group=other_parent,
                                           day='TUE', start='08:00', duration=2, level='CANT')
        old_realization = self.realizations[0]
        teacher = old_realization.teachers.get()
        room = old_realization.allocations.get().classroom
        room.capacity = 4
        room.save(update_fields=['capacity'])
        old_realization.delete()
        large_id = ActivityRealization.objects.create(pk=123456, activity=self.activity, intended_size=4)
        large_id.teachers.add(teacher)
        large_id.groups.add(self.old[0][0])
        Allocation.objects.create(timetable=self.timetable, activityRealization=large_id,
                                  classroom=room, day='MON', start='08:00')
        self.realizations[0] = large_id

        balancer = self.balancer()
        plan = balancer.preview()
        self.assertFalse(plan.error)
        self.assertEqual(len(plan.assignments[str(large_id.pk)]), 2)
        names = [balancer._group_name(parent, large_id.pk) for parent in (self.parent.pk, other_parent.pk)]
        self.assertNotEqual(*names)
        self.assertTrue(all(len(name) <= 64 for name in names))
        balancer.apply(plan.fingerprint)
        group_ids = set(self.activity.groups.values_list('pk', flat=True))
        generated_names = list(self.activity.groups.values_list('short_name', flat=True))
        self.assertEqual(len(generated_names), len(set(generated_names)))
        self.assertEqual(set(large_id.groups.values_list('short_name', flat=True)), set(names))
        repeated = self.balancer().preview()
        self.assertFalse(repeated.error)
        self.balancer().apply(repeated.fingerprint)
        self.assertEqual(set(self.activity.groups.values_list('pk', flat=True)), group_ids)

    def test_name_collision_is_rejected_before_course_links_change(self):
        balancer = self.balancer()
        plan = balancer.preview()
        original_activity_links = list(Activity.groups.through.objects.order_by('pk').values())
        original_realization_links = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        original_groups = list(Group.objects.order_by('pk').values())
        with patch.object(balancer, '_group_name', return_value='COLLISION'):
            with self.assertRaisesRegex(BalanceBlocked, 'names collide'):
                balancer._commit(plan)
        self.assertEqual(list(Activity.groups.through.objects.order_by('pk').values()), original_activity_links)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()),
                         original_realization_links)
        self.assertEqual(list(Group.objects.order_by('pk').values()), original_groups)

    def test_legacy_balance_groups_are_renamed_and_reused(self):
        plan = self.balancer().preview()
        self.balancer().apply(plan.fingerprint)
        group_ids = set(self.activity.groups.values_list('pk', flat=True))
        memberships = {group.pk: set(group.students.values_list('pk', flat=True))
                       for group in self.activity.groups.all()}
        for realization in self.realizations:
            group = realization.groups.get()
            suffix = f'_LV_{self.subject.code}_BAL_{realization.pk}'
            group.short_name = self.parent.short_name[:64 - len(suffix)] + suffix
            group.save(update_fields=['short_name'])

        balancer = self.balancer()
        preview = balancer.preview()
        self.assertFalse(preview.error)
        balancer.apply(preview.fingerprint)

        self.assertEqual(set(self.activity.groups.values_list('pk', flat=True)), group_ids)
        for realization in self.realizations:
            group = realization.groups.get()
            self.assertEqual(group.short_name, balancer._group_name(group.parent_id, realization.pk))
            self.assertEqual(set(group.students.values_list('pk', flat=True)), memberships[group.pk])

    def test_preview_blocks_when_authorized_cycles_are_not_placed(self):
        Allocation.objects.filter(activityRealization=self.realizations[1]).delete()
        plan = self.balancer().preview()
        self.assertIn('2 cycles', plan.error)
        self.assertIn('1 of 2', plan.error)
        with self.assertRaises(BalanceBlocked):
            self.balancer().apply(plan.fingerprint)

    def test_empty_unallocated_shells_and_stale_sizes_do_not_block_unassigned_students(self):
        empty = ActivityRealization.objects.create(activity=self.activity, intended_size=18)
        self.realizations[1].groups.clear()
        for group, _other in self.old:
            group.size = 100
            group.save(update_fields=['size'])
        allocations = list(Allocation.objects.order_by('pk').values())
        cycles = list(ActivityRealization.objects.order_by('pk').values())
        original_memberships = set(Student.groups.through.objects.values_list('student_id', 'group_id'))
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.assertFalse(plan.new_clashes)
        self.assertEqual(plan.students, 5)
        self.assertEqual(sorted(plan.loads.values()), [2, 3])
        self.assertNotIn(str(empty.pk), plan.assignments)
        self.assertTrue(any('empty unallocated' in warning for warning in plan.warnings))
        self.balancer().apply(plan.fingerprint)
        assigned = [sid for r in self.realizations for sid in
                    Student.attending([r.pk]).values_list('pk', flat=True)]
        self.assertCountEqual(assigned, [s.pk for s in self.students])
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), allocations)
        self.assertEqual(list(ActivityRealization.objects.order_by('pk').values()), cycles)
        self.assertTrue(original_memberships <= set(Student.groups.through.objects.values_list('student_id', 'group_id')))
        self.assertFalse(empty.groups.exists())
        self.assertFalse(empty.teachers.exists())

    def test_unallocated_cycles_with_assignments_or_metadata_still_require_review(self):
        teacher = self.realizations[0].teachers.get()
        for assignment in ('teacher', 'group', 'metadata'):
            with self.subTest(assignment=assignment):
                waiting = ActivityRealization.objects.create(activity=self.activity)
                if assignment == 'teacher':
                    waiting.teachers.add(teacher)
                elif assignment == 'group':
                    waiting.groups.add(self.old[0][0])
                else:
                    ExerciseCycleMetadata.objects.create(realization=waiting, instruction_type=1,
                                                         shares={str(teacher.pk): '1'})
                plan = self.balancer().preview()
                self.assertIn('2 of 3', plan.error)
                with self.assertRaises(BalanceBlocked):
                    self.balancer().apply(plan.fingerprint)
                waiting.delete()

    def test_zero_entitlement_reports_a_blocked_preview(self):
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code).update(cycles=0)
        snapshot = CycleSourceSnapshot.objects.get(subject_code=self.subject.code)
        snapshot.entries = []
        snapshot.save(update_fields=['entries'])
        self.assertIn('does not authorize', self.balancer().preview().error)

    def test_invalid_existing_teaching_shares_are_not_used_for_capacity(self):
        ExerciseCycleMetadata.objects.create(realization=self.realizations[0],
                                             instruction_type=2, shares={})
        self.assertIn('invalid teaching shares', self.balancer().preview().error)

    def test_zero_or_negative_teaching_shares_cannot_authorize_two_assistant_capacity(self):
        realization = self.realizations[0]
        teacher = realization.teachers.get()
        second = Teacher.objects.create(user=User.objects.create_user('second-assistant'), code='SECOND')
        realization.teachers.add(second)
        for first_share, second_share in (('2', '0'), ('3', '-1'), ('Infinity', '-Infinity')):
            metadata, _created = ExerciseCycleMetadata.objects.update_or_create(
                realization=realization,
                defaults={'instruction_type': 2, 'shares': {str(teacher.pk): first_share, str(second.pk): second_share}},
            )
            with self.subTest(shares=metadata.shares):
                plan = self.balancer().preview()
                self.assertIn('invalid teaching shares', plan.error)
                with self.assertRaisesRegex(BalanceBlocked, 'invalid teaching shares'):
                    self.balancer().apply(plan.fingerprint)

    def test_two_assistant_style_cannot_be_inferred_for_a_single_teacher(self):
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code).update(instruction_type=2, cycles=4)
        snapshot = CycleSourceSnapshot.objects.get(subject_code=self.subject.code)
        snapshot.entries[0].update(style=2, cycles='4')
        snapshot.save(update_fields=['entries'])
        plan = self.balancer().preview()
        self.assertIn('teaching shares', plan.error)
        with self.assertRaisesRegex(BalanceBlocked, 'teaching shares'):
            self.balancer().apply(plan.fingerprint)

    def test_custom_rules_on_replaced_groups_require_manual_review(self):
        preferences = PreferenceSet.objects.create(name='Custom preferences', slug='balance-custom-preferences')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=preferences, group=self.old[0][0],
                                           day='MON', start='08:00', duration=1, level='HATE')
        with self.assertRaisesRegex(BalanceBlocked, 'custom preferences'):
            self.balancer().preview()

    def test_custom_rules_on_detached_balance_groups_are_checked_before_reuse(self):
        balancer = self.balancer()
        initial = balancer.preview()
        balancer.apply(initial.fingerprint)
        reusable = self.realizations[0].groups.get()
        for realization, (old, _other) in zip(self.realizations, self.old):
            realization.groups.set([old])
        self.activity.groups.set([group for group, _other in self.old])
        preferences = PreferenceSet.objects.create(name='Detached balance rules', slug='detached-balance-rules')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        preview = self.balancer().preview()
        self.assertFalse(preview.error)
        GroupTimePreference.objects.create(preferenceset=preferences, group=reusable,
                                           day='MON', start='08:00', duration=2, level='CANT')

        self.assert_ancestor_rule_blocks_changes(preview.fingerprint)

    def detached_balance_group_with_reservation(self, *, respected=False, legacy=False):
        self.balancer().apply(self.balancer().preview().fingerprint)
        target = self.realizations[0]
        reusable = target.groups.get()
        if legacy:
            balancer = self.balancer()
            balancer.preview()
            reusable.short_name = balancer._legacy_group_name(self.parent.pk, target.pk)
            reusable.save(update_fields=['short_name'])
        for realization, (old, _other) in zip(self.realizations, self.old):
            realization.groups.set([old])
        self.activity.groups.set([group for group, _other in self.old])
        child = Group.objects.create(groupset=self.groupset, parent=reusable,
                                      name='Reserved subgroup', short_name='RESERVED_SUBGROUP', size=1)
        timetable = self.timetable
        if respected:
            activityset = ActivitySet.objects.create(name='Respected', slug='reused-balance-reservations')
            timetable = Timetable.objects.create(name='Respected', slug='reused-balance-reservations',
                                                  groupset=self.groupset, activityset=activityset)
            self.timetable.respects.add(timetable)
        activity = Activity.objects.create(activityset=timetable.activityset, subject=self.other,
                                            lecture_type=self.activity.lecture_type, type='LV', duration=2,
                                            name='Reserved class')
        realization = ActivityRealization.objects.create(activity=activity)
        realization.groups.add(child)
        room = Allocation.objects.get(activityRealization=target).classroom
        other_room = Classroom.objects.create(location=room.location, name='Reserved room',
                                              short_name='RESERVED', capacity=18)
        reservation = Allocation.objects.create(timetable=timetable, activityRealization=realization,
                                                classroom=other_room, day='WED', start='08:00')
        return reusable, reservation

    def assert_reused_group_reservation_blocks_changes(self, *, respected=False, legacy=False):
        reusable, reservation = self.detached_balance_group_with_reservation(respected=respected, legacy=legacy)
        preview = self.balancer().preview()
        self.assertFalse(preview.error)
        reservation.day = 'MON'
        reservation.save(update_fields=['day'])
        before_groups = list(Group.objects.order_by('pk').values())
        before_members = list(Student.groups.through.objects.order_by('pk').values())
        before_links = list(ActivityRealization.groups.through.objects.order_by('pk').values())

        balancer = self.balancer()
        blocked = balancer.preview()
        self.assertIn('hard group availability', blocked.error)
        self.assertFalse(blocked.assignments)
        with self.assertRaisesRegex(BalanceBlocked, 'hard group availability'):
            self.balancer().apply(preview.fingerprint)
        self.assertEqual(list(Group.objects.order_by('pk').values()), before_groups)
        self.assertEqual(list(Student.groups.through.objects.order_by('pk').values()), before_members)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), before_links)

    def test_reused_balance_group_respects_current_descendant_reservations(self):
        self.assert_reused_group_reservation_blocks_changes()

    def test_reused_legacy_balance_group_respects_respected_descendant_reservations(self):
        self.assert_reused_group_reservation_blocks_changes(respected=True, legacy=True)

    def test_nonconflicting_descendant_reservation_allows_balance_group_reuse(self):
        reusable, reservation = self.detached_balance_group_with_reservation(respected=True)
        children = list(Group.objects.filter(parent=reusable).values_list('pk', flat=True))
        balancer = self.balancer()
        preview = balancer.preview()
        self.assertFalse(preview.error)
        balancer.apply(preview.fingerprint)
        self.assertEqual(self.realizations[0].groups.get().pk, reusable.pk)
        self.assertEqual(list(Group.objects.filter(parent=reusable).values_list('pk', flat=True)), children)
        reservation.refresh_from_db()
        self.assertEqual(reservation.day, 'WED')

    def test_time_rules_on_bypassed_ancestors_block_preview_and_apply(self):
        ancestor = self.add_intermediate_ancestor()
        preferences = PreferenceSet.objects.create(name='Inherited preferences', slug='balance-inherited-time')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        for level in ('CANT', 'HATE'):
            preference = GroupTimePreference.objects.create(preferenceset=preferences, group=ancestor,
                                                           day='MON', start='08:00', duration=2, level=level)
            with self.subTest(level=level):
                self.assert_ancestor_rule_blocks_changes(plan.fingerprint)
            preference.delete()

    def test_tag_time_rules_on_bypassed_ancestors_block_preview_and_apply(self):
        ancestor = self.add_intermediate_ancestor()
        preferences = PreferenceSet.objects.create(name='Inherited tags', slug='balance-inherited-tags')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        tag = Tag.objects.create(name='Intermediate unavailability')
        tag.groups.add(ancestor)
        for level in ('CANT', 'HATE'):
            preference = TagTimePreference.objects.create(preferenceset=preferences, tag=tag,
                                                         day='MON', start='08:00', duration=2, level=level)
            with self.subTest(level=level):
                self.assert_ancestor_rule_blocks_changes(plan.fingerprint)
            preference.delete()

    def test_custom_value_and_solver_rules_on_bypassed_ancestors_require_review(self):
        ancestor = self.add_intermediate_ancestor()
        preferences = PreferenceSet.objects.create(name='Inherited rules', slug='balance-inherited-rules')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        preference = GroupValuePreference.objects.create(preferenceset=preferences, group=ancestor,
                                                        name='MAXHOURSDAY', value=4, level='CANT')
        self.assert_ancestor_rule_blocks_changes(plan.fingerprint)
        preference.delete()
        constraint = SolverConstraint.objects.create(timetable=self.timetable, name='Intermediate daily limit',
                                                     constraint_type='MAXHOURSDAY', value=4)
        constraint.groups.add(ancestor)
        self.assert_ancestor_rule_blocks_changes(plan.fingerprint)

    def test_bypassed_ancestor_rules_are_reviewed_even_when_old_groups_are_empty(self):
        ancestor = self.add_intermediate_ancestor()
        for group, _realization in self.old:
            group.students.clear()
        preferences = PreferenceSet.objects.create(name='Empty group rules', slug='balance-empty-ancestor')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        GroupTimePreference.objects.create(preferenceset=preferences, group=ancestor,
                                           day='MON', start='08:00', duration=2, level='CANT')
        self.assert_ancestor_rule_blocks_changes(plan.fingerprint)

    def test_bypassed_ancestor_reservations_block_preview_and_apply(self):
        ancestor = self.add_intermediate_ancestor()
        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.assertFalse(ancestor.students.exists())
        room = Allocation.objects.get(activityRealization=self.realizations[0]).classroom
        other_room = Classroom.objects.create(location=room.location, name='Reserved room',
                                              short_name='RESERVED', capacity=20)
        respected_activityset = ActivitySet.objects.create(name='Respected activities', slug='ancestor-reservations')
        respected = Timetable.objects.create(name='Respected', slug='ancestor-reservations',
                                              activityset=respected_activityset, groupset=self.groupset)
        for timetable in (self.timetable, respected):
            if timetable == respected:
                self.timetable.respects.add(respected)
            activity = Activity.objects.create(activityset=timetable.activityset, subject=self.other,
                                                lecture_type=LectureType.objects.get(short_name='P'),
                                                type='P', duration=2, name='Intermediate reservation')
            realization = ActivityRealization.objects.create(activity=activity)
            realization.groups.add(ancestor)
            allocation = Allocation.objects.create(timetable=timetable, activityRealization=realization,
                                                   classroom=other_room, day='MON', start='08:00')
            with self.subTest(timetable=timetable.slug):
                self.assert_ancestor_rule_blocks_changes(plan.fingerprint)
            allocation.delete()

    def test_rules_on_retained_lecture_parent_and_ancestors_remain_inherited(self):
        root = Group.objects.create(groupset=self.groupset, short_name='ROOT', name='Curriculum root', size=5)
        self.parent.parent = root
        self.parent.save(update_fields=['parent'])
        self.add_intermediate_ancestor()
        preferences = PreferenceSet.objects.create(name='Retained rules', slug='balance-retained-rules')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=preferences, group=self.parent,
                                           day='WED', start='08:00', duration=2, level='CANT')
        tag = Tag.objects.create(name='Curriculum root unavailability')
        tag.groups.add(root)
        TagTimePreference.objects.create(preferenceset=preferences, tag=tag,
                                         day='THU', start='08:00', duration=2, level='HATE')

        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.balancer().apply(plan.fingerprint)
        repeated = self.balancer()
        self.assertFalse(repeated.preview().error)
        for realization in self.realizations:
            group = realization.groups.get()
            self.assertEqual(group.parent_id, self.parent.pk)
            placement = repeated.placements[realization.pk]
            self.assertTrue(repeated.world.availability.permits(group.pk, placement))
            for day in ('WED', 'THU'):
                self.assertFalse(repeated.world.availability.permits(group.pk, {**placement, 'day': day}))

    def test_mixed_programmes_use_separate_child_groups_on_one_cycle(self):
        rm = Study.objects.create(name="Mathematics", short_name="BUN-RM")
        rm_parent = Group.objects.create(groupset=self.groupset, name="Math first year", short_name="1_BUN-RM", size=2)
        lecture = Activity.objects.get(activityset=self.activityset, subject=self.subject, type="P")
        lecture.groups.add(rm_parent)
        rm_students = []
        for index in range(2):
            student = Student.objects.create(studentId=f"RM{index:06}", name="Math", surname=str(index))
            rm_students.append(student)
            StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject, student=student,
                                             study=rm, classyear=1, enrollment_type=4)
        rm_parent.students.add(*rm_students)
        shared_rm = Group.objects.create(groupset=self.groupset, parent=rm_parent, size=2,
                                         short_name="1_BUN-RM_LV_01", name="Shared mathematics")
        shared_rm.students.add(*rm_students)
        self.activity.groups.add(shared_rm)
        other_activity = Activity.objects.get(activityset=self.activityset, subject=self.other, type="LV")
        other_activity.groups.add(shared_rm)
        self.realizations[1].groups.add(shared_rm)
        room = Allocation.objects.get(activityRealization=self.realizations[1]).classroom
        room.capacity = 4
        room.save(update_fields=['capacity'])
        preferences = PreferenceSet.objects.create(name='Programme rules', slug='balance-programme-rules')
        ActivityRealization.objects.filter(pk__in=[r.pk for r in self.realizations]).update(intended_size=4)
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        GroupTimePreference.objects.create(preferenceset=preferences, group=self.parent,
                                           day='WED', start='08:00', duration=2, level='CANT')
        tag = Tag.objects.create(name='Mathematics unavailable')
        tag.groups.add(rm_parent)
        TagTimePreference.objects.create(preferenceset=preferences, tag=tag,
                                         day='TUE', start='08:00', duration=2, level='HATE')

        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.assertEqual(sorted(plan.loads.values()), [3, 4])
        self.assertTrue(any(len(groups) == 2 for groups in plan.assignments.values()))
        self.assertEqual(plan.assignments[str(self.realizations[0].pk)][str(rm_parent.pk)],
                         [student.pk for student in rm_students])
        self.balancer().apply(plan.fingerprint)
        self.assertTrue(other_activity.groups.filter(pk=shared_rm.pk).exists())
        self.assertEqual(list(shared_rm.students.values_list('pk', flat=True)), [s.pk for s in rm_students])
        self.assertFalse(self.activity.groups.filter(pk=shared_rm.pk).exists())

    def test_apply_rejects_changed_enrollment_and_unconfirmed_clashes(self):
        plan = self.balancer().preview()
        StudentEnrollment.objects.filter(student=self.students[0], subject=self.subject).delete()
        with self.assertRaisesRegex(BalanceBlocked, 'changed|enrollment'):
            self.balancer().apply(plan.fingerprint)

    def test_solver_setup_ui_previews_and_rejects_changed_options(self):
        admin = User.objects.create_superuser('balance-admin', 'balance@example.org', 'pw')
        self.client.force_login(admin)
        url = reverse('exercise_balance_preview', kwargs={'timetable_slug': self.timetable.slug})
        preview = self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                         'time_limit': '10', 'action': 'preview'})
        self.assertEqual(preview.status_code, 200)
        plan = preview.context['plan']
        self.assertFalse(plan.error)
        self.assertContains(preview, 'Apply this balance')
        changed = self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                         'time_limit': '11', 'fingerprint': plan.fingerprint,
                                         'action': 'apply'})
        self.assertEqual(changed.status_code, 200)
        self.assertTrue(changed.context['form'].non_field_errors())
        self.assertEqual(len(Group.objects.filter(groupset=self.groupset)), 3)
        self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                               'time_limit': '10', 'action': 'preview'})
        applied = self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                         'time_limit': '10', 'fingerprint': plan.fingerprint,
                                         'action': 'apply'})
        self.assertEqual(applied.status_code, 302)
        self.assertEqual(len(Group.objects.filter(groupset=self.groupset)), 5)

    def test_solver_setup_requires_superuser(self):
        url = reverse('exercise_balance_preview', kwargs={'timetable_slug': self.timetable.slug})
        self.assertEqual(self.client.get(url).status_code, 302)
        regular = User.objects.create_user('balance-regular', password='pw')
        self.client.force_login(regular)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                                 'time_limit': '10', 'action': 'apply'}).status_code, 403)

    def test_deleted_clash_allocation_requires_a_fresh_preview(self):
        self.assert_stale_clash_preview_is_rejected('delete')

    def test_rescheduled_clash_allocation_requires_a_fresh_preview(self):
        self.assert_stale_clash_preview_is_rejected('reschedule')

    def test_busy_apply_reports_retry_and_keeps_preview_available(self):
        admin = User.objects.create_superuser('busy-admin', 'busy@example.org', 'pw')
        self.client.force_login(admin)
        url = reverse('exercise_balance_preview', kwargs={'timetable_slug': self.timetable.slug})
        options = {'subject_code': self.subject.code, 'kind': 'LV', 'time_limit': '10'}
        preview = self.client.post(url, {**options, 'action': 'preview'})
        fingerprint = preview.context['plan'].fingerprint
        key = 'exercise_balance_preview_{}'.format(self.timetable.pk)
        before = list(ActivityRealization.groups.through.objects.order_by('pk').values())

        with patch('friprosveta.services.exercise_balancing.locked_timetable',
                   side_effect=TimetableOperationBusy('Another timetable operation is running; retry later.')):
            response = self.client.post(url, {**options, 'action': 'apply', 'fingerprint': fingerprint})
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, 'Another timetable operation is running; retry later.')
            self.assertEqual(self.client.session[key]['fingerprint'], fingerprint)
            with self.assertRaisesRegex(CommandError, 'retry later'):
                call_command('balance_exercise_groups', self.timetable.slug, self.subject.code,
                             '--apply', '--fingerprint=' + fingerprint)

        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), before)
        applied = self.client.post(url, {**options, 'action': 'apply', 'fingerprint': fingerprint})
        self.assertEqual(applied.status_code, 302)

    def test_command_requires_preview_fingerprint_before_apply(self):
        output = StringIO()
        call_command('balance_exercise_groups', self.timetable.slug, self.subject.code, stdout=output)
        self.assertIn('Cycle loads:', output.getvalue())
        with self.assertRaisesRegex(CommandError, 'Preview first'):
            call_command('balance_exercise_groups', self.timetable.slug, self.subject.code, '--apply')

    def test_retryable_database_errors_roll_back_before_reporting_a_stale_preview(self):
        def state():
            return (
                list(Group.objects.order_by('pk').values()),
                list(Student.groups.through.objects.order_by('pk').values()),
                list(Activity.groups.through.objects.order_by('pk').values()),
                list(ActivityRealization.groups.through.objects.order_by('pk').values()),
            )

        balancer = self.balancer()
        fingerprint = balancer.preview().fingerprint
        before = state()
        commit = balancer._commit
        for attribute, code in (('pgcode', '40001'), ('sqlstate', '40P01')):
            cause = Exception('Concurrent database change')
            setattr(cause, attribute, code)
            error = DatabaseError('Transaction aborted')
            error.__cause__ = cause

            def failing_commit(plan):
                commit(plan)
                raise error

            with self.subTest(code=code), patch.object(balancer, '_commit', side_effect=failing_commit):
                with self.assertRaisesRegex(BalanceBlocked, 'Concurrent changes prevented apply'):
                    balancer.apply(fingerprint)
                self.assertEqual(state(), before)

    def test_unrelated_database_errors_are_not_hidden_as_retryable(self):
        balancer = self.balancer()
        fingerprint = balancer.preview().fingerprint
        error = DatabaseError('Unrelated database failure')
        with patch.object(balancer, '_commit', side_effect=error):
            with self.assertRaises(DatabaseError) as failure:
                balancer.apply(fingerprint)
        self.assertIs(failure.exception, error)

    def test_shared_scheduled_timetable_reports_a_block_in_ui_and_cli(self):
        self.client.force_login(User.objects.create_user('shared-balance-admin', is_superuser=True))
        url = reverse('exercise_balance_preview', kwargs={'timetable_slug': self.timetable.slug})
        options = {'subject_code': self.subject.code, 'kind': 'LV', 'time_limit': '10'}
        preview = self.client.post(url, {**options, 'action': 'preview'})
        fingerprint = preview.context['plan'].fingerprint
        shared = Timetable.objects.create(name='Shared timetable', slug='shared-balance-tt',
                                           groupset=self.groupset, activityset=self.activityset)
        Allocation.objects.create(timetable=shared, activityRealization=self.old[0][1],
                                   classroom=Allocation.objects.first().classroom, day='FRI', start='08:00')
        before = list(ActivityRealization.groups.through.objects.order_by('pk').values())

        for action in ('preview', 'apply'):
            with self.subTest(action=action):
                response = self.client.post(url, {**options, 'action': action, 'fingerprint': fingerprint})
                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'shares its activity and group sets')
                with self.assertRaisesRegex(CommandError, 'shares its activity and group sets'):
                    args = ['--apply', '--fingerprint=' + fingerprint] if action == 'apply' else []
                    call_command('balance_exercise_groups', self.timetable.slug, self.subject.code, *args)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), before)
        self.assertNotIn('exercise_balance_preview_{}'.format(self.timetable.pk), self.client.session)

    def test_inherited_lecture_group_unavailability_is_hard(self):
        self.add_intermediate_ancestor()
        lecture = Activity.objects.get(activityset=self.activityset, subject=self.subject, type='P')
        realization = ActivityRealization.objects.create(activity=lecture)
        realization.groups.add(self.parent)
        other_room = Classroom.objects.create(location=Allocation.objects.first().classroom.location,
                                              name='Lecture room', short_name='LECTURE', capacity=30)
        Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                                  classroom=other_room, day='MON', start='08:00')
        plan = self.balancer().preview()
        self.assertIn('No balanced assignment', plan.error)

    def test_disjoint_sibling_group_does_not_block_clean_balanced_schedule(self):
        _group, other_realization = self.old[0]
        room = Allocation.objects.get(activityRealization=self.realizations[0]).classroom
        other_room = Classroom.objects.create(location=room.location, name='Other class',
                                              short_name='OTHER', capacity=20)
        Allocation.objects.create(timetable=self.timetable, activityRealization=other_realization,
                                  classroom=other_room, day='TUE', start='08:00')

        plan = self.balancer().preview()

        self.assertFalse(plan.error)
        self.assertFalse(plan.new_clashes)
        self.assertEqual(plan.assignments[str(self.realizations[0].pk)][str(self.parent.pk)],
                         [student.pk for student in self.students[:3]])
        self.assertEqual(plan.assignments[str(self.realizations[1].pk)][str(self.parent.pk)],
                         [student.pk for student in self.students[3:]])
        self.balancer().apply(plan.fingerprint)

    def test_respected_sibling_group_does_not_block_unrelated_students(self):
        activityset = ActivitySet.objects.create(name='Respected activities', slug='balance-respected-activities')
        respected = Timetable.objects.create(name='Respected', slug='balance-respected',
                                              activityset=activityset, groupset=self.groupset)
        self.timetable.respects.add(respected)
        activity = Activity.objects.create(activityset=activityset, subject=self.other,
                                            lecture_type=self.activity.lecture_type,
                                            type='LV', duration=2, name='Respected lab')
        realization = ActivityRealization.objects.create(activity=activity)
        realization.groups.add(self.old[0][0])
        room = Allocation.objects.get(activityRealization=self.realizations[0]).classroom
        other_room = Classroom.objects.create(location=room.location, name='Respected room',
                                              short_name='RESPECTED', capacity=20)
        Allocation.objects.create(timetable=respected, activityRealization=realization,
                                  classroom=other_room, day='TUE', start='08:00')

        plan = self.balancer().preview()

        self.assertFalse(plan.error)
        self.assertFalse(plan.new_clashes)
        self.assertEqual(plan.loads[str(self.realizations[1].pk)], 2)

    def test_elective_lecture_child_is_used_as_balance_parent(self):
        lecture = Activity.objects.get(activityset=self.activityset, subject=self.subject, type='P')
        elective = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                         name='Elective lecture cohort',
                                         short_name='1_BUN-RI_ELECTIVE(BAL)', size=5)
        elective.students.add(*self.students)
        lecture.groups.set([elective])
        for group, _realization in self.old:
            group.parent = elective
            group.save(update_fields=['parent'])

        plan = self.balancer().preview()

        self.assertFalse(plan.error)
        self.assertTrue(all(set(groups) == {str(elective.pk)} for groups in plan.assignments.values()))
        self.balancer().apply(plan.fingerprint)
        for realization in self.realizations:
            self.assertEqual(realization.groups.get().parent_id, elective.pk)
        self.assertEqual(set(elective.students.values_list('pk', flat=True)),
                         {student.pk for student in self.students})

    def test_ambiguous_elective_lecture_parents_require_review(self):
        lecture = Activity.objects.get(activityset=self.activityset, subject=self.subject, type='P')
        for suffix in ('A', 'B'):
            group = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                          name='Elective ' + suffix,
                                          short_name='1_BUN-RI_' + suffix, size=5)
            lecture.groups.add(group)
        with self.assertRaisesRegex(BalanceBlocked, 'unambiguous lecture parent'):
            self.balancer().preview()

    def test_pad_and_unenrolled_exercise_followers_are_removed_on_confirmed_balance(self):
        pad = Study.objects.create(name='PAD', short_name='PAD')
        for index, study in enumerate((pad, None)):
            with self.subTest(study=study):
                preview = self.balancer().preview()
                original_links = list(ActivityRealization.groups.through.objects.order_by('pk').values())
                follower = Student.objects.create(studentId=f'FOLLOW{index:02}', name='Explicit', surname='Follower')
                if study is not None:
                    StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject,
                                                     student=follower, study=study, classyear=8, enrollment_type=5)
                follower.follows.add(self.realizations[1])
                current = self.balancer().preview()
                self.assertEqual(current.removed_attendees, [{'student': follower.pk, 'realization': self.realizations[1].pk}])
                with self.assertRaisesRegex(BalanceBlocked, 'changed'):
                    self.balancer().apply(preview.fingerprint)
                self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()),
                                 original_links)
                self.assertTrue(follower.follows.filter(pk=self.realizations[1].pk).exists())
                self.balancer().apply(current.fingerprint)
                self.assertFalse(follower.follows.exists())
                self.assertFalse(Student.attending([r.pk for r in self.realizations]).filter(pk=follower.pk).exists())
                follower.delete()

    def test_new_student_clash_requires_explicit_confirmation(self):
        moved_into_first = self.students[3]
        first_group, other_realization = self.old[0]
        second_group, _ = self.old[1]
        second_group.students.remove(moved_into_first)
        first_group.students.add(moved_into_first)
        first_group.size = 4
        first_group.save(update_fields=['size'])
        second_group.size = 1
        second_group.save(update_fields=['size'])
        room = Allocation.objects.get(activityRealization=self.realizations[0]).classroom
        room.capacity = 4
        room.save(update_fields=['capacity'])
        other_room = Classroom.objects.create(location=room.location, name='Other room', short_name='OTHER', capacity=10)
        blocker = Group.objects.create(groupset=self.groupset, short_name='BLOCK', name='Other course group', size=4)
        blocker.students.add(*self.students[:4])
        other_realization.groups.clear()
        other_realization.groups.add(blocker)
        Allocation.objects.create(timetable=self.timetable, activityRealization=other_realization,
                                  classroom=other_room, day='TUE', start='08:00')

        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.assertTrue(plan.new_clashes)
        admin = User.objects.create_superuser('clash-admin', 'clash@example.org', 'pw')
        self.client.force_login(admin)
        url = reverse('exercise_balance_preview', kwargs={'timetable_slug': self.timetable.slug})
        page = self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                      'time_limit': '10', 'action': 'preview'})
        self.assertContains(page, 'I accept the new student timetable overlaps')
        selected = page.context['plan'].new_clashes[0]['student']
        self.assertContains(page, Student.objects.get(pk=selected).studentId)
        blocked = self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                         'time_limit': '10', 'action': 'apply',
                                         'fingerprint': page.context['plan'].fingerprint})
        self.assertTrue(blocked.context['form'].non_field_errors())
        with self.assertRaisesRegex(BalanceBlocked, 'Confirm'):
            self.balancer().apply(plan.fingerprint)
        fresh = self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                       'time_limit': '10', 'action': 'preview'})
        accepted = self.client.post(url, {'subject_code': self.subject.code, 'kind': 'LV',
                                          'time_limit': '10', 'action': 'apply',
                                          'fingerprint': fresh.context['plan'].fingerprint,
                                          'accept_clashes': 'on'})
        self.assertEqual(accepted.status_code, 302)
        self.assertFalse(self.activity.groups.filter(pk=first_group.pk).exists())

    def test_clash_order_does_not_change_fingerprint_or_prevent_apply(self):
        first_group, other_realization = self.old[0]
        second_group, _ = self.old[1]
        second_group.students.remove(self.students[3])
        first_group.students.add(self.students[3])
        first_group.size = 4
        first_group.save(update_fields=['size'])
        second_group.size = 1
        second_group.save(update_fields=['size'])
        room = Allocation.objects.get(activityRealization=self.realizations[0]).classroom
        room.capacity = 4
        room.save(update_fields=['capacity'])
        blocker = Group.objects.create(groupset=self.groupset, short_name='BLOCK', name='Other class group', size=4)
        blocker.students.add(*self.students[:4])
        other_realization.groups.set([blocker])
        second_class = ActivityRealization.objects.create(activity=other_realization.activity)
        second_class.groups.add(blocker)
        other_room = Classroom.objects.create(location=room.location, name='Other room', short_name='OTHER', capacity=20)
        allocation_ids = (1_000_008, 1_000_016)
        for aid, realization, start in ((allocation_ids[0], other_realization, '08:00'),
                                        (allocation_ids[1], second_class, '09:00')):
            Allocation.objects.create(pk=aid, timetable=self.timetable, activityRealization=realization,
                                      classroom=other_room, day='TUE', start=start)
        balancer = self.balancer()
        load = balancer._load
        attendance_orders = []

        def reordered_load(reverse):
            load()
            for sid, attendance in balancer.world.attendance.items():
                balancer.world.attendance[sid] = set(sorted(attendance, reverse=reverse))
            attendance_orders.append(list(balancer.world.attendance[self.students[0].pk]))

        with patch.object(balancer, '_load', side_effect=lambda: reordered_load(False)):
            first = balancer.preview()
        with patch.object(balancer, '_load', side_effect=lambda: reordered_load(True)):
            second = balancer.preview()
            self.assertFalse(first.error)
            self.assertFalse(second.error)
            self.assertNotEqual(attendance_orders[0], attendance_orders[1])
            self.assertEqual(first.baseline, second.baseline)
            self.assertEqual(first.assignments, second.assignments)
            self.assertEqual({clash['other_allocation'] for clash in first.new_clashes}, set(allocation_ids))
            self.assertEqual(first.new_clashes, second.new_clashes)
            self.assertEqual(first.fingerprint, second.fingerprint)
            applied = balancer.apply(first.fingerprint, accept_clashes=True)
        self.assertEqual(applied.fingerprint, first.fingerprint)

    def test_large_course_balances_247_students_across_14_placed_cycles(self):
        source = TeacherSubjectCycles.objects.get(subject_code=self.subject.code)
        source.cycles = 14
        source.save(update_fields=['cycles'])
        snapshot = CycleSourceSnapshot.objects.get(subject_code=self.subject.code)
        snapshot.entries[0]['cycles'] = '14'
        snapshot.save(update_fields=['entries'])
        other_study = Study.objects.create(name='Mathematics', short_name='BUN-RM')
        other_parent = Group.objects.create(groupset=self.groupset, name='Math first year',
                                            short_name='1_BUN-RM', size=44)
        lecture = Activity.objects.get(activityset=self.activityset, subject=self.subject, type='P')
        lecture.groups.add(other_parent)
        students = [Student(studentId=f'R{index:07}', name='Student', surname=str(index)) for index in range(242)]
        Student.objects.bulk_create(students)
        StudentEnrollment.objects.bulk_create([
            StudentEnrollment(groupset=self.groupset, subject=self.subject, student=student,
                              study=self.study if index < 198 else other_study,
                              classyear=1, enrollment_type=4)
            for index, student in enumerate(students)
        ])
        room = Allocation.objects.get(activityRealization=self.realizations[0]).classroom
        room.capacity = 18
        room.save(update_fields=['capacity'])
        teacher = self.realizations[0].teachers.get()
        ActivityRealization.objects.filter(pk__in=[r.pk for r in self.realizations]).update(intended_size=18)
        for index in range(12):
            realization = ActivityRealization.objects.create(activity=self.activity, intended_size=18)
            realization.teachers.add(teacher)
            Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                                      classroom=room, day=WEEKDAYS[index // 4][0],
                                      start=('10:00', '12:00', '14:00', '16:00')[index % 4])

        plan = self.balancer().preview()
        self.assertFalse(plan.error)
        self.assertEqual((plan.students, plan.authorized_cycles, plan.scheduled_cycles), (247, 14, 14))
        self.assertEqual(sorted(plan.loads.values()), [17] * 5 + [18] * 9)
        self.assertTrue(any(len(groups) > 1 for groups in plan.assignments.values()))


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL serializable transactions')
class ExerciseGroupBalanceConcurrencyTests(ExerciseGroupBalanceFixtures, TransactionTestCase):
    def during_concurrent_import(self, operation):
        original_lock_rows = group_assignment_safety._lock_rows
        updates = []

        def update_student():
            try:
                return Student.objects.filter(pk=self.students[0].pk).update(name='Concurrent import')
            finally:
                connections.close_all()

        def lock_rows(queryset):
            if queryset.model is Student and not updates:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    updates.append(pool.submit(update_student).result(timeout=10))
            return original_lock_rows(queryset)

        with patch.object(group_assignment_safety, '_lock_rows', side_effect=lock_rows):
            try:
                return operation()
            finally:
                self.assertEqual(updates, [1])

    def test_concurrent_import_reports_a_fresh_preview_in_ui_and_allows_retry(self):
        self.client.force_login(User.objects.create_user('concurrent-balance-admin', is_superuser=True))
        url = reverse('exercise_balance_preview', kwargs={'timetable_slug': self.timetable.slug})
        options = {'subject_code': self.subject.code, 'kind': 'LV', 'time_limit': '10'}
        preview = self.client.post(url, {**options, 'action': 'preview'})
        fingerprint = preview.context['plan'].fingerprint
        before = list(ActivityRealization.groups.through.objects.order_by('pk').values())

        response = self.during_concurrent_import(lambda: self.client.post(
            url, {**options, 'action': 'apply', 'fingerprint': fingerprint},
        ))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Concurrent changes prevented apply')
        self.assertNotIn('exercise_balance_preview_{}'.format(self.timetable.pk), self.client.session)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), before)
        fresh = self.client.post(url, {**options, 'action': 'preview'})
        self.assertFalse(fresh.context['plan'].error)
        applied = self.client.post(url, {**options, 'action': 'apply',
                                         'fingerprint': fresh.context['plan'].fingerprint})
        self.assertEqual(applied.status_code, 302)
        self.assertEqual(Group.objects.filter(groupset=self.groupset).count(), 5)

    def test_concurrent_import_is_a_command_error_in_cli(self):
        fingerprint = self.balancer().preview().fingerprint
        before = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        with self.assertRaisesRegex(CommandError, 'Concurrent changes prevented apply'):
            self.during_concurrent_import(lambda: call_command(
                'balance_exercise_groups', self.timetable.slug, self.subject.code,
                '--apply', '--fingerprint=' + fingerprint,
            ))
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), before)
