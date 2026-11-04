from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from friprosveta.models import Activity, CycleChangeProposal, LectureType, Student, StudentEnrollment, Subject
from friprosveta.services.automatic_cycle_retirement import AutomaticCycleRetirer
from friprosveta.services.cycle_reconciliation import CycleBlocked
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import ActivityRealization, Allocation, Group, GroupTimePreference, Tag, TradeRequest


class IndividualCycleRetirementTests(CycleReconciliationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.refresh([(self.teacher, 2, 1)])
        self.manager_user.is_staff = True
        self.manager_user.save(update_fields=['is_staff'])
        lecture_type = LectureType.objects.create(short_name='P', name='Lecture', duration=2)
        lecture = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=lecture_type, type='P', duration=2, name='Course lecture')
        lecture.groups.add(self.parent)
        self.students = [self.student] + [self.enroll(index) for index in range(1, 5)]
        self.parent.students.add(*self.students)
        self.group.students.set(self.students[:3])
        self.group.size = 3
        self.group.save(update_fields=['size'])
        self.source, self.source_allocation = self.cycle(group=self.group)
        self.targets = []
        for index, day in enumerate(('TUE', 'WED')):
            group = Group.objects.create(groupset=self.groupset, parent=self.parent, size=1,
                name='Existing target', short_name=f'1_BUN-RI_LV_{index + 2:02}')
            group.students.add(self.students[index + 3])
            self.activity.groups.add(group)
            target, _ = self.cycle(group=group, day=day)
            self.targets.append(target)
        self.activity.realizations.update(intended_size=3)
        self.parameters = {'activity': self.activity.pk, 'teacher': self.teacher.pk,
                           'realization': self.source.pk, 'automatic_retirement': True}

    def enroll(self, index):
        student = Student.objects.create(studentId=f'RET{index:05}', name='Retirement', surname=str(index))
        StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject, student=student,
            study=self.study, classyear=1, enrollment_type=4)
        return student

    def preview(self):
        return self.reconcile(self.manager_user).preview('retire', self.parameters)

    def apply(self):
        proposal = self.preview()
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertTrue(proposal.plan['attendance_rebalance'])
        return self.reconcile(self.manager_user).apply(proposal)

    def test_split_group_with_actual_counts_keeps_other_course_and_history(self):
        # None of the original three-student group can move intact into either
        # target: both have only two free places. A 2/3 repartition is feasible.
        other = Subject.objects.create(code='SHARED', name='Other course')
        activity = Activity.objects.create(activityset=self.activityset, subject=other,
            lecture_type=self.lt, type='LV', duration=2, name='Shared attendance')
        activity.groups.add(self.group)
        realization = ActivityRealization.objects.create(activity=activity)
        realization.groups.add(self.group)
        Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                                  classroom=self.room, day='THU', start='08:00')
        trade = TradeRequest.objects.create(requesting_teacher=self.teacher,
            offered_allocation=self.source_allocation, status='APPROVED')
        before = list(Allocation.objects.exclude(pk=self.source_allocation.pk).order_by('pk').values())
        membership = set(self.group.students.values_list('pk', flat=True))
        proposal = self.apply()
        self.assertEqual(sorted(proposal.plan['attendance_rebalance']['loads'].values()), [2, 3])
        self.assertEqual(sorted(Student.attending([r.pk]).count() for r in self.targets), [2, 3])
        self.assertEqual(set(Student.attending([r.pk for r in self.targets]).values_list('pk', flat=True)),
                         {student.pk for student in self.students})
        self.assertEqual(set(Student.attending([realization.pk]).values_list('pk', flat=True)), membership)
        self.assertEqual(set(self.group.students.values_list('pk', flat=True)), membership)
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        self.assertFalse(proposal.plan['new_clashes'])
        self.assertEqual(proposal.plan['retired_history']['trade_requests'][0]['id'], trade.pk)
        self.assertFalse(ActivityRealization.objects.filter(pk=self.source.pk).exists())

    def test_stale_group_size_does_not_reserve_nonexistent_students_in_repartition(self):
        self.group.size = 18
        self.group.save(update_fields=['size'])
        for target in self.targets:
            target.groups.update(size=18)
        proposal = self.apply()
        self.assertEqual(sum(proposal.plan['attendance_rebalance']['loads'].values()), 5)
        for target in self.targets:
            self.assertLessEqual(Student.attending([target.pk]).count(), 3)

    def test_two_selected_retirements_repartition_and_leave_other_cycles(self):
        extra_student = self.enroll(5)
        self.parent.students.add(extra_student)
        group = Group.objects.create(groupset=self.groupset, parent=self.parent, size=1,
            name='Second retiring group', short_name='1_BUN-RI_LV_04')
        group.students.add(extra_student)
        self.activity.groups.add(group)
        second, second_allocation = self.cycle(group=group, day='FRI')
        args = (self.timetable.slug, '--subject=CYCLE', f'--realization={self.source.pk}',
                f'--realization={second.pk}', '--details')
        before = list(Allocation.objects.order_by('pk').values())
        links = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        output = StringIO()
        call_command('retire_surplus_cycles', *args, stdout=output)
        self.assertIn('2 cycle(s) retired', output.getvalue())
        self.assertIn('Individual course redistribution', output.getvalue())
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), links)
        self.assertFalse(CycleChangeProposal.objects.exists())
        call_command('retire_surplus_cycles', *args, '--apply', stdout=StringIO())
        self.assertEqual(set(self.activity.realizations.values_list('pk', flat=True)), {r.pk for r in self.targets})
        self.assertEqual([Student.attending([r.pk]).count() for r in self.targets], [3, 3])
        self.assertEqual(list(Allocation.objects.order_by('pk').values()),
                         [row for row in before if row['id'] not in (self.source_allocation.pk, second_allocation.pk)])

    def test_selection_never_bypasses_studis_entitlement(self):
        self.refresh([(self.teacher, 3, 1)])
        result = AutomaticCycleRetirer(self.timetable, self.manager_user,
                                       realizations=[self.source.pk]).run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('Studis', result.unresolved[0]['reason'])
        self.assertEqual(self.activity.realizations.count(), 3)
        with self.assertRaises(CommandError):
            call_command('retire_surplus_cycles', self.timetable.slug,
                         '--subject=OTHER', f'--realization={self.source.pk}', stdout=StringIO())

    def test_repartition_respects_intended_and_room_capacity(self):
        self.activity.realizations.filter(pk__in=[r.pk for r in self.targets]).update(intended_size=2)
        proposal = self.preview()
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertIn('capacity', proposal.error)
        self.activity.realizations.update(intended_size=3)
        self.room.capacity = 2
        self.room.save(update_fields=['capacity'])
        proposal = self.preview()
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertIn('capacity', proposal.error)

    def test_repartition_respects_inherited_availability(self):
        GroupTimePreference.objects.create(preferenceset=self.prefset, group=self.parent,
            level='CANT', weight=1, day='TUE', start='08:00', duration=2)
        proposal = self.preview()
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertTrue(self.source.groups.filter(pk=self.group.pk).exists())

    def test_repartition_does_not_bypass_source_tags(self):
        tag = Tag.objects.create(name='Source rule')
        tag.activity_realizations.add(self.source)
        proposal = self.preview()
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertIn('tag', proposal.error)

    def test_failed_apply_restores_all_group_memberships_and_links(self):
        proposal = self.preview()
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        memberships = list(Student.groups.through.objects.order_by('pk').values())
        links = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        reconciler = self.reconcile(self.manager_user)
        commit = reconciler._commit

        def interrupted(plan):
            commit(plan)
            raise CycleBlocked('Interrupted after repartition')

        with patch.object(reconciler, '_commit', side_effect=interrupted):
            with self.assertRaisesMessage(CycleBlocked, 'Interrupted after repartition'):
                reconciler.apply(proposal)
        self.assertEqual(list(Student.groups.through.objects.order_by('pk').values()), memberships)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), links)
        self.assertTrue(ActivityRealization.objects.filter(pk=self.source.pk).exists())
