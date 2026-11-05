from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase

from friprosveta.models import (
    Activity, CycleChangeProposal, ExerciseCycleMetadata, LectureType, ManualActivity,
    Student, StudentEnrollment, Subject,
)
from friprosveta.services.automatic_cycle_placement import AutomaticCyclePlacer
from friprosveta.services.automatic_cycle_retirement import AutomaticCycleRetirer
from friprosveta.services.cycle_reconciliation import CycleBlocked, CycleReconciler
from friprosveta.services.group_assignment_safety import TimetableOperationBusy
from friprosveta.services.student_schedule_quality import day_cost
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import ActivityRealization, Allocation, Group, GroupTimePreference, Tag


class AutomaticCycleRetirementTests(CycleReconciliationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.operator = get_user_model().objects.create_user('retirement-operator', is_staff=True)
        self.refresh([(self.teacher, 1, 1)])

    def batch(self, **kwargs):
        return AutomaticCycleRetirer(self.timetable, self.operator, **kwargs)

    def protect(self, *cycles):
        tag = Tag.objects.create(name='Preserve cycle history/rules')
        tag.activity_realizations.add(*cycles)

    def fixed(self, day, start, *, student=None, duration=2, tutoring=False):
        student = student or self.student
        subject = Subject.objects.create(code=f'FIX{Activity.objects.count()}', name='Fixed activity')
        lt, _ = LectureType.objects.get_or_create(short_name='P', defaults={'name': 'Lecture', 'duration': 2})
        activity = Activity.objects.create(activityset=self.activityset, subject=subject,
            lecture_type=lt, type='P', duration=duration, name='Tutorstvo' if tutoring else 'Fixed lecture')
        group = Group.objects.create(groupset=self.groupset, name='Fixed', short_name=f'FIX{activity.pk}', size=1)
        group.students.add(student)
        cycle = ActivityRealization.objects.create(activity=activity)
        cycle.groups.add(group)
        Allocation.objects.create(timetable=self.timetable, activityRealization=cycle,
                                  classroom=self.room, day=day, start=start)
        return cycle

    def second_group(self, size=1):
        student = Student.objects.create(studentId='RET00002', name='Second', surname='Student')
        StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject, student=student,
                                         study=self.study, classyear=1, enrollment_type=4)
        group = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                     name='Second', short_name='1_BUN-RI_LV_02', size=size)
        group.students.add(student)
        self.activity.groups.add(group)
        return student, group

    def remote_course(self, *, announced=3, physical_count=3, shared=False):
        from friprosveta.course_delivery_forms import CourseExerciseDeliveryForm
        from timetable.models import Classroom
        rows = [(self.teacher, announced, 2 if shared else 1)]
        if shared:
            rows.append((self.other, announced, 2))
        self.refresh(rows)
        physical = []
        for index in range(physical_count):
            cycle, _allocation = self.cycle(day='MON', start=f'{8 + index * 2:02}:00',
                                            group=self.group if index == 0 else None)
            if shared:
                cycle.teachers.add(self.other)
                ExerciseCycleMetadata.objects.create(realization=cycle, instruction_type=2,
                    shares={str(self.teacher.pk): '1', str(self.other.pk): '1'})
            physical.append(cycle)
        remote, allocation = self.cycle(day='TUE')
        if shared:
            remote.teachers.add(self.other)
            ExerciseCycleMetadata.objects.create(realization=remote, instruction_type=2,
                shares={str(self.teacher.pk): '1', str(self.other.pk): '1'})
        form = CourseExerciseDeliveryForm(data={'online_cycles': '1', 'online_realizations': [remote.pk]},
            timetable=self.timetable, subject=self.subject, user=self.manager_user, require_selection=True)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        room = Classroom.objects.create(location=self.room.location, name='Online', short_name='WEB',
                                         capacity=100, is_virtual=True)
        self.roomset.classrooms.add(room)
        allocation.classroom = room
        allocation.save(update_fields=['classroom'])
        return physical, remote

    def test_manual_retirement_protects_selected_online_cycle(self):
        from friprosveta.services.course_delivery import approved_online_ids
        _physical, remote = self.remote_course()
        proposal = self.reconcile(self.manager_user).preview('retire', {
            'activity': self.activity.pk, 'teacher': self.teacher.pk, 'realization': remote.pk,
        })
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertIn('selected for online delivery', proposal.error)
        self.assertEqual(approved_online_ids(self.timetable), {remote.pk})
        self.assertTrue(remote.allocations.filter(timetable=self.timetable).exists())

    def test_explicit_batch_retirement_protects_selected_online_cycle(self):
        from friprosveta.services.course_delivery import approved_online_ids
        physical, remote = self.remote_course()
        result = self.batch(realizations=[remote.pk]).run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('selected for online delivery', str(result.unresolved))
        self.assertEqual(self.activity.realizations.count(), len(physical) + 1)
        self.assertEqual(approved_online_ids(self.timetable), {remote.pk})

    def test_batch_retires_surplus_physical_cycle_and_preserves_remote_approval(self):
        from friprosveta.services.course_delivery import approved_online_ids
        physical, remote = self.remote_course()
        result = self.batch().run(apply=True)
        self.assertFalse(result.unresolved)
        self.assertEqual(len(result.retirements), 1)
        self.assertIn(result.retirements[0]['realization'], [cycle.pk for cycle in physical])
        self.assertEqual(self.activity.realizations.count(), 3)
        self.assertEqual(self.activity.realizations.filter(
            allocations__timetable=self.timetable, allocations__classroom__is_virtual=False,
        ).distinct().count(), 2)
        self.assertEqual(approved_online_ids(self.timetable), {remote.pk})

    def test_retirement_quota_tracks_studis_decreases_and_increases(self):
        from friprosveta.services.course_delivery import approved_online_ids
        physical, remote = self.remote_course(announced=4, physical_count=4)
        extra, _ = self.cycle(day='WED')
        physical.append(extra)
        # The latest revision raises N from 4 to 5: retain four physical and one remote.
        self.refresh([(self.teacher, 5, 1)])
        raised = self.batch().run(apply=True)
        self.assertFalse(raised.unresolved)
        self.assertEqual(len(raised.retirements), 1)
        self.assertEqual(self.activity.realizations.count(), 5)
        self.assertEqual(approved_online_ids(self.timetable), {remote.pk})
        # A later revision lowers N to 3: two more physical cycles may be retired.
        self.refresh([(self.teacher, 3, 1)])
        lowered = self.batch().run(apply=True)
        self.assertFalse(lowered.unresolved)
        self.assertEqual(len(lowered.retirements), 2)
        self.assertEqual(self.activity.realizations.count(), 3)
        self.assertEqual(approved_online_ids(self.timetable), {remote.pk})

    def test_shared_remote_cycle_reduces_physical_credit_for_both_assistants(self):
        from friprosveta.services.course_delivery import approved_online_ids
        _physical, remote = self.remote_course(shared=True)
        result = self.batch().run(apply=True)
        self.assertFalse(result.unresolved)
        self.assertEqual(len(result.retirements), 1)
        reconciler = self.reconcile(self.manager_user)
        _snapshot, rows = reconciler.source()
        _total, physical = reconciler._credits(self.activity, rows)
        self.assertEqual(physical[(self.teacher.pk, 2)], 2)
        self.assertEqual(physical[(self.other.pk, 2)], 2)
        self.assertEqual(approved_online_ids(self.timetable), {remote.pk})

    def test_physical_quota_includes_remote_cycles_on_sibling_activities(self):
        from friprosveta.course_delivery_forms import CourseExerciseDeliveryForm
        from friprosveta.services.course_delivery import approved_online_ids
        physical, remote = self.remote_course()
        sibling = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=self.lt, type='LV', duration=2, name='Parallel labs')
        remote.activity = sibling
        remote.save(update_fields=['activity'])
        form = CourseExerciseDeliveryForm(data={'online_cycles': '1', 'online_realizations': [remote.pk]},
            timetable=self.timetable, subject=self.subject, user=self.manager_user, require_selection=True)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        result = self.batch(realizations=[physical[-1].pk]).run(apply=True)
        self.assertFalse(result.unresolved)
        self.assertEqual(len(result.retirements), 1)
        self.assertEqual(approved_online_ids(self.timetable), {remote.pk})

    def test_studis_reduction_below_remote_allowance_requires_updated_selection(self):
        from timetable.models import CourseExerciseDeliveryPreference
        physical, remote = self.remote_course()
        self.refresh([(self.teacher, 1, 1)])
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn("timetable's limit", str(result.unresolved))
        self.assertEqual(self.activity.realizations.count(), len(physical) + 1)
        preference = CourseExerciseDeliveryPreference.objects.get()
        self.assertEqual(set(preference.online_realizations.values_list('pk', flat=True)), {remote.pk})

    def test_preview_rolls_back_cycles_links_history_and_system_actor(self):
        old, _ = self.cycle(group=self.group, start='18:00')
        target, _ = self.cycle(start='10:00')
        self.fixed('MON', '08:00')
        before = list(Allocation.objects.order_by('pk').values())
        links = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        users = get_user_model().objects.count()
        with patch.object(CycleReconciler, 'apply', side_effect=AssertionError('Preview must simulate')):
            result = AutomaticCycleRetirer(self.timetable).run()
        self.assertEqual([row['realization'] for row in result.retirements], [old.pk])
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), links)
        self.assertFalse(CycleChangeProposal.objects.exists())
        self.assertEqual(get_user_model().objects.count(), users)
        self.assertEqual(ActivityRealization.objects.filter(pk__in=[old.pk, target.pk]).count(), 2)

    def test_apply_chooses_shorter_day_over_leaving_attendance_on_a_bad_cycle(self):
        old, old_allocation = self.cycle(group=self.group, start='18:00')
        target, allocation = self.cycle(start='10:00')
        fixed = self.fixed('MON', '08:00')
        before = list(Allocation.objects.exclude(pk=old_allocation.pk).order_by('pk').values())
        result = self.batch().run(apply=True)
        self.assertEqual([row['realization'] for row in result.retirements], [old.pk])
        self.assertFalse(result.unresolved)
        item = result.retirements[0]
        self.assertEqual(item['student_days_before']['long_days'], 1)
        self.assertEqual(item['student_days_after']['long_days'], 0)
        self.assertEqual(item['student_days_before']['span_minutes'], 720)
        self.assertEqual(item['student_days_after']['span_minutes'], 240)
        self.assertTrue(target.groups.filter(pk=self.group.pk).exists())
        self.assertTrue(Student.attending([fixed.pk]).filter(pk=self.student.pk).exists())
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        proposal = CycleChangeProposal.objects.get(status='APPLIED')
        self.assertEqual(proposal.applied_by, self.operator)
        self.assertEqual(proposal.plan['realization'], old.pk)
        self.assertEqual(proposal.plan['retired_allocations'], [{'pk': old_allocation.pk,
            'timetable_id': self.timetable.pk, 'day': 'MON', 'start': '18:00', 'classroom_id': self.room.pk}])
        self.assertIsNone(proposal.realization_id)
        self.assertEqual(proposal.plan['new_clashes'], [])
        again = self.batch().run(apply=True)
        self.assertFalse(again.retirements or again.unresolved)

    def test_destination_solver_chooses_shorter_day_rather_than_first_target(self):
        self.refresh([(self.teacher, 2, 1)])
        source, _ = self.cycle(group=self.group, start='18:00')
        distant, _ = self.cycle(start='14:00')
        nearby, _ = self.cycle(start='10:00')
        self.fixed('MON', '08:00')
        result = self.batch().run(apply=True)
        self.assertEqual([item['realization'] for item in result.retirements], [source.pk])
        self.assertEqual(result.retirements[0]['student_days_after']['gap_minutes'], 0)
        self.assertTrue(nearby.groups.filter(pk=self.group.pk).exists())
        self.assertFalse(distant.groups.filter(pk=self.group.pk).exists())

    def test_clash_reduction_has_priority_over_day_length(self):
        source, _ = self.cycle(group=self.group)
        target, _ = self.cycle(day='TUE', start='18:00')
        self.fixed('MON', '08:00')
        self.fixed('TUE', '08:00')
        result = self.batch().run(apply=True)
        self.assertEqual([item['realization'] for item in result.retirements], [source.pk])
        item = result.retirements[0]
        self.assertEqual(item['student_metrics_before'][1], 1)
        self.assertEqual(item['student_metrics_after'][1], 0)
        self.assertEqual(item['student_days_after']['long_days'], 1)
        self.assertTrue(target.groups.filter(pk=self.group.pk).exists())

    def test_optional_tutoring_does_not_determine_day_length_preference(self):
        self.refresh([(self.teacher, 2, 1)])
        source, _ = self.cycle(group=self.group, day='WED')
        nearby, _ = self.cycle(start='10:00')
        distant, _ = self.cycle(start='16:00')
        self.fixed('MON', '08:00')
        self.fixed('MON', '18:00', tutoring=True)
        result = self.batch().run(apply=True)
        self.assertEqual([item['realization'] for item in result.retirements], [source.pk])
        self.assertTrue(nearby.groups.filter(pk=self.group.pk).exists())
        self.assertFalse(distant.groups.filter(pk=self.group.pk).exists())
        self.assertEqual(result.retirements[0]['student_days_after']['span_minutes'], 240)

    def test_retirement_can_use_a_destination_overlapping_approved_tutoring(self):
        source, _ = self.cycle(group=self.group)
        target, _ = self.cycle(day='TUE')
        self.protect(target)
        tutoring = self.fixed('TUE', '08:00', tutoring=True)
        tutoring.groups.add(self.parent)
        call_command('allow_exercise_tutoring_overlap', self.timetable.slug, str(tutoring.pk),
            apply=True, stdout=StringIO())
        result = self.batch().run(apply=True)
        self.assertEqual([row['realization'] for row in result.retirements], [source.pk])
        self.assertTrue(target.groups.filter(pk=self.group.pk).exists())
        self.assertTrue(Student.attending([tutoring.pk]).filter(pk=self.student.pk).exists())
        self.assertFalse(CycleChangeProposal.objects.get(status='APPLIED').plan['new_clashes'])

    def test_ties_prefer_unused_unplaced_cycles_and_do_not_move_students(self):
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.teachers.add(self.teacher)
        occupied, allocation = self.cycle(group=self.group)
        result = self.batch().run(apply=True)
        self.assertEqual([item['realization'] for item in result.retirements], [waiting.pk])
        self.assertEqual(result.retirements[0]['students_moved'], 0)
        self.assertTrue(Allocation.objects.filter(pk=allocation.pk, activityRealization=occupied).exists())

    def test_multiple_removals_recompute_entitlement_and_keep_coverage(self):
        occupied, _ = self.cycle(group=self.group)
        self.cycle(day='TUE')
        self.cycle(day='WED')
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.retirements), 2)
        self.assertFalse(result.unresolved)
        self.assertEqual(list(self.activity.realizations.values_list('pk', flat=True)), [occupied.pk])
        self.assertEqual(CycleChangeProposal.objects.filter(status='APPLIED').count(), 2)
        self.assertTrue(Student.attending([occupied.pk]).filter(pk=self.student.pk).exists())

    def test_staffing_mismatch_alone_is_not_a_removable_cycle(self):
        self.refresh([(self.teacher, 0, 1), (self.other, 1, 1)])
        source, _ = self.cycle(group=self.group)
        ExerciseCycleMetadata.objects.create(realization=source, instruction_type=1,
                                            shares={str(self.teacher.pk): '1'})
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertTrue(ActivityRealization.objects.filter(pk=source.pk).exists())

    def test_total_entitlement_is_counted_once_across_same_type_activities(self):
        other_activity = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=self.lt, type='LV', duration=2, name='Second activity')
        extra = ActivityRealization.objects.create(activity=other_activity)
        extra.teachers.add(self.teacher)
        occupied, _ = self.cycle(group=self.group)
        result = self.batch().run(apply=True)
        self.assertEqual([item['realization'] for item in result.retirements], [extra.pk])
        self.assertEqual(list(self.activity.realizations.values_list('pk', flat=True)), [occupied.pk])
        self.assertFalse(self.batch().run(apply=True).retirements)

    def test_room_and_section_capacity_can_block_all_removals(self):
        self.room.capacity = 1
        self.room.save(update_fields=['capacity'])
        self.cycle(group=self.group)
        _student, group = self.second_group()
        self.cycle(group=group, day='TUE')
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('capacity', result.unresolved[0]['reason'])
        self.assertEqual(self.activity.realizations.count(), 2)

    def test_unset_section_sizes_still_honor_teaching_style_capacity(self):
        self.room.capacity = 100
        self.room.save(update_fields=['capacity'])
        self.group.size = 15
        self.group.save(update_fields=['size'])
        first, _ = self.cycle(group=self.group)
        _student, group = self.second_group(size=15)
        second, _ = self.cycle(group=group, day='TUE')
        self.activity.realizations.update(intended_size=0)
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('capacity', result.unresolved[0]['reason'])
        self.assertEqual(set(self.activity.realizations.values_list('pk', flat=True)), {first.pk, second.pk})

    def test_retirement_does_not_trade_an_existing_clash_for_a_new_pair(self):
        source, _ = self.cycle(group=self.group)
        target, _ = self.cycle(day='TUE')
        self.protect(target)
        self.fixed('MON', '08:00')
        self.fixed('TUE', '09:00')
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('eligible destination', result.unresolved[0]['reason'])
        self.assertTrue(source.groups.filter(pk=self.group.pk).exists())

    def test_explicit_follows_move_without_reactivating_group_attendance(self):
        source, _ = self.cycle()
        target, _ = self.cycle(day='TUE')
        self.protect(target)
        self.student.follows.add(source)
        unrelated = self.fixed('WED', '08:00')
        result = self.batch().run(apply=True)
        self.assertEqual([item['realization'] for item in result.retirements], [source.pk])
        self.assertEqual(list(self.student.follows.values_list('pk', flat=True)), [target.pk])
        self.assertFalse(Student.attending([unrelated.pk]).filter(pk=self.student.pk).exists())

    def test_explicit_followers_inherit_their_exercise_groups_hard_availability(self):
        source, _ = self.cycle()
        target, _ = self.cycle(day='TUE')
        self.protect(target)
        self.student.follows.add(source)
        GroupTimePreference.objects.create(preferenceset=self.prefset, group=self.parent,
            level='CANT', weight=1, day='TUE', start='08:00', duration=2)
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertEqual(list(self.student.follows.values_list('pk', flat=True)), [source.pk])

    def test_manual_cycles_do_not_replace_the_required_ordinary_cycle(self):
        manual_activity = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=self.lt, type='LV', duration=2, name='Manual tutoring')
        ManualActivity.objects.create(timetable=self.timetable, subject=self.subject,
            lecture_type=self.lt, activity=manual_activity, duration=2)
        manual = ActivityRealization.objects.create(activity=manual_activity)
        manual.teachers.add(self.teacher)
        ordinary, _ = self.cycle()
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertTrue(ActivityRealization.objects.filter(pk=ordinary.pk).exists())
        self.assertTrue(ActivityRealization.objects.filter(pk=manual.pk).exists())

    def test_followers_cannot_use_an_inherited_reserved_time(self):
        source, _ = self.cycle()
        target, _ = self.cycle(day='TUE')
        self.protect(target)
        self.student.follows.add(source)
        reservation = self.fixed('TUE', '08:00')
        reservation.groups.set([self.parent])
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertEqual(list(self.student.follows.values_list('pk', flat=True)), [source.pk])

    def test_follow_override_does_not_hide_an_actual_capacity_increase(self):
        self.room.capacity = 1
        self.room.save(update_fields=['capacity'])
        source, _ = self.cycle()
        _other_student, group = self.second_group(size=2)
        group.students.add(self.student)
        target, _ = self.cycle(group=group, day='TUE')
        self.protect(target)
        self.student.follows.add(source)
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('capacity', result.unresolved[0]['reason'])
        self.assertEqual(list(self.student.follows.values_list('pk', flat=True)), [source.pk])

    def test_referenced_history_is_preserved(self):
        first, _ = self.cycle()
        second, _ = self.cycle(day='TUE')
        self.protect(first, second)
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('tag', result.unresolved[0]['reason'])
        self.assertEqual(self.activity.realizations.count(), 2)

    def test_existing_duplicate_attendance_is_not_silently_collapsed(self):
        first, _ = self.cycle(group=self.group)
        second, _ = self.cycle(group=self.group, day='TUE')
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('duplicate exercise attendance', result.unresolved[0]['reason'])
        self.assertEqual(self.activity.realizations.count(), 2)
        self.assertEqual(Student.attending([first.pk, second.pk]).count(), 1)

    def test_multi_meeting_cycles_require_individual_review(self):
        source, _ = self.cycle(group=self.group)
        Allocation.objects.create(timetable=self.timetable, activityRealization=source,
                                  classroom=self.room, day='WED', start='08:00')
        target, _ = self.cycle(day='TUE')
        self.protect(target)
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('Multiple allocations', result.unresolved[0]['reason'])
        self.assertEqual(source.allocations.count(), 2)

    def test_inherited_custom_group_rules_are_preserved(self):
        from timetable.models import GroupValuePreference
        source, _ = self.cycle(group=self.group)
        target, _ = self.cycle(day='TUE')
        self.protect(target)
        GroupValuePreference.objects.create(preferenceset=self.prefset, group=self.parent,
                                            name='MAXDAYSWEEK', value=1, weight=1)
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('custom group rules', result.unresolved[0]['reason'])
        self.assertTrue(source.groups.filter(pk=self.group.pk).exists())

    def test_inherited_lecture_only_rule_does_not_block_exercise_retirement(self):
        from timetable.models import SolverConstraint
        source, _ = self.cycle(group=self.group)
        target, _ = self.cycle(day='TUE')
        self.protect(target)
        rule = SolverConstraint.objects.create(timetable=self.timetable, name='Lecture hours only',
            constraint_type='MAXLECTUREHOURSDAY', active=True, hard=True, value=6)
        rule.groups.add(self.parent)
        result = self.batch().run(apply=True)
        self.assertEqual([item['realization'] for item in result.retirements], [source.pk])
        self.assertTrue(target.groups.filter(pk=self.group.pk).exists())
        self.assertEqual(list(rule.groups.all()), [self.parent])

    def test_required_on_site_coverage_is_preserved(self):
        self.refresh([(self.teacher, 2, 1)])
        from friprosveta.course_delivery_forms import CourseExerciseDeliveryForm
        onsite, _ = self.cycle(group=self.group)
        from timetable.models import Classroom
        virtual = Classroom.objects.create(location=self.room.location, name='Online', short_name='WEB',
                                           capacity=100, is_virtual=True)
        self.roomset.classrooms.add(virtual)
        remote_cycle, allocation = self.cycle(day='TUE')
        self.cycle(day='WED')
        form = CourseExerciseDeliveryForm(data={'online_cycles': '1', 'online_realizations': [remote_cycle.pk]},
            timetable=self.timetable, subject=self.subject, user=self.manager_user, require_selection=True)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        allocation.classroom = virtual
        allocation.save(update_fields=['classroom'])
        self.fixed('MON', '08:00')
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.retirements), 1, result.unresolved)
        self.assertTrue(self.activity.realizations.filter(pk=remote_cycle.pk).exists())
        self.assertEqual(self.activity.realizations.filter(
            allocations__timetable=self.timetable, allocations__classroom__is_virtual=False,
        ).distinct().count(), 1)
        self.assertTrue(self.activity.realizations.filter(groups=self.group).exists())

    def test_inconsistent_studis_source_blocks_removal(self):
        from frinajave.models import TeacherSubjectCycles
        self.cycle()
        self.cycle(day='TUE')
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code).update(cycles=0)
        result = self.batch().run(apply=True)
        self.assertFalse(result.retirements)
        self.assertIn('Studis revision', result.unresolved[0]['reason'])
        self.assertEqual(self.activity.realizations.count(), 2)

    def test_interrupted_preview_rolls_back_earlier_removals(self):
        self.cycle(group=self.group)
        self.cycle(day='TUE')
        self.cycle(day='WED')
        before = list(Allocation.objects.order_by('pk').values())
        simulate = AutomaticCyclePlacer._simulate
        calls = []

        def interrupted(reconciler, proposal):
            calls.append(proposal)
            if len(calls) == 2:
                raise RuntimeError('Interrupted')
            return simulate(reconciler, proposal)

        with patch.object(AutomaticCyclePlacer, '_simulate', side_effect=interrupted):
            with self.assertRaisesMessage(RuntimeError, 'Interrupted'):
                self.batch().run()
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        self.assertFalse(CycleChangeProposal.objects.exists())

    def test_apply_can_resume_after_an_interruption(self):
        self.cycle(group=self.group)
        self.cycle(day='TUE')
        self.cycle(day='WED')
        apply = CycleReconciler.apply
        calls = []

        def interrupted(reconciler, proposal):
            calls.append(proposal)
            if len(calls) == 2:
                raise TimetableOperationBusy('Interrupted')
            return apply(reconciler, proposal)

        with patch.object(CycleReconciler, 'apply', autospec=True, side_effect=interrupted):
            with self.assertRaisesMessage(TimetableOperationBusy, 'Interrupted'):
                self.batch().run(apply=True)
        self.assertEqual(self.activity.realizations.count(), 2)
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.retirements), 1)
        self.assertEqual(self.activity.realizations.count(), 1)

    def test_command_preview_apply_and_filters(self):
        self.cycle(group=self.group)
        self.cycle(day='TUE')
        output = StringIO()
        call_command('retire_surplus_cycles', self.timetable.slug, '--details', stdout=output)
        self.assertIn('simulation rolled back', output.getvalue())
        self.assertEqual(self.activity.realizations.count(), 2)
        self.assertFalse(self.batch(kinds=['AV']).run().retirements)
        call_command('retire_surplus_cycles', self.timetable.slug, '--apply', '--subject=CYCLE', stdout=StringIO())
        self.assertEqual(self.activity.realizations.count(), 1)
        with self.assertRaises(CommandError):
            call_command('retire_surplus_cycles', self.timetable.slug, '--user=assistant', stdout=StringIO())
        with self.assertRaises(CommandError):
            call_command('retire_surplus_cycles', self.timetable.slug, '--subject=OTHER', stdout=StringIO())

    def test_full_maintenance_simulates_retirement_and_remains_repeatable(self):
        first, _ = self.cycle(group=self.group)
        second, _ = self.cycle(day='TUE')
        before = list(Allocation.objects.order_by('pk').values())
        output = StringIO()
        call_command('maintain_published_timetable', self.timetable.slug, stdout=output)
        self.assertIn('Simulated 1 surplus cycle retirements', output.getvalue())
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        self.assertFalse(CycleChangeProposal.objects.exists())
        call_command('maintain_published_timetable', self.timetable.slug, '--apply', stdout=StringIO())
        self.assertEqual(self.activity.realizations.count(), 1)
        remaining = self.activity.realizations.get()
        self.assertTrue(Student.attending([remaining.pk]).filter(pk=self.student.pk).exists())
        after = list(Allocation.objects.order_by('pk').values())
        call_command('maintain_published_timetable', self.timetable.slug, '--apply', stdout=StringIO())
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), after)

    def test_day_cost_uses_union_of_classes_and_includes_gaps(self):
        events = [dict(day='MON', start=480, end=600), dict(day='MON', start=540, end=660),
                  dict(day='MON', start=1020, end=1080), dict(day='TUE', start=480, end=600)]
        self.assertEqual(day_cost(events), (1, 720, 360, 2))
