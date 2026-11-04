from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from exchange.models import Exchange
from friprosveta.models import CycleChangeProposal, Student
from friprosveta.services.automatic_cycle_retirement import AutomaticCycleRetirer
from friprosveta.services.cycle_reconciliation import CycleBlocked
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import ActivityRealization, Allocation, Tag, TradeMatch, TradeRequest


class CycleRetirementHistoryTests(CycleReconciliationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.refresh([(self.teacher, 1, 1)])
        self.source, self.old_allocation = self.cycle(group=self.group)
        self.target, self.kept_allocation = self.cycle(day='TUE')
        self.parameters = {'activity': self.activity.pk, 'teacher': self.teacher.pk,
                           'realization': self.source.pk}

    def request(self, allocation=None, **kwargs):
        return TradeRequest.objects.create(requesting_teacher=self.teacher,
            offered_allocation=allocation or self.old_allocation, **kwargs)

    def preview(self):
        proposal = self.reconcile().preview('retire', self.parameters)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        return proposal

    def assert_coverage_and_placement(self):
        self.assertFalse(ActivityRealization.objects.filter(pk=self.source.pk).exists())
        self.assertTrue(Student.attending([self.target.pk]).filter(pk=self.student.pk).exists())
        allocation = Allocation.objects.get(pk=self.kept_allocation.pk)
        self.assertEqual((allocation.day, allocation.start, allocation.classroom_id),
                         ('TUE', '08:00', self.room.pk))

    def test_completed_trade_and_both_sides_are_preserved_before_cascade(self):
        first = self.request(status='APPROVED', reason='Original request', approved_by=self.teacher,
                             approval_date=timezone.now(), approval_notes='Approved decision')
        second = self.request(self.kept_allocation, status='APPROVED')
        match = TradeMatch.objects.create(request_1=first, request_2=second, status='EXECUTED',
            reviewed_by=self.teacher, executed_by=self.teacher, executed_at=timezone.now(), review_notes='Executed')
        proposal = self.reconcile().apply(self.preview())
        proposal.refresh_from_db()
        self.assert_coverage_and_placement()
        self.assertFalse(TradeRequest.objects.filter(pk=first.pk).exists())
        self.assertFalse(TradeMatch.objects.filter(pk=match.pk).exists())
        second.refresh_from_db()
        self.assertEqual(second.status, 'APPROVED')
        history = proposal.plan['retired_history']
        archived = {row['id']: row for row in history['trade_requests']}
        self.assertEqual(set(archived), {first.pk, second.pk})
        self.assertEqual(archived[first.pk]['approval_notes'], 'Approved decision')
        self.assertEqual(archived[first.pk]['offered_allocation_id'], self.old_allocation.pk)
        self.assertEqual(archived[first.pk]['original_offered_day'], 'MON')
        self.assertTrue(archived[first.pk]['created_at'])
        self.assertEqual(history['trade_matches'][0]['executed_by_id'], self.teacher.pk)
        self.assertEqual(history['trade_matches'][0]['status'], 'EXECUTED')
        self.assertEqual({row['pk'] for row in history['allocations']},
                         {self.old_allocation.pk, self.kept_allocation.pk})
        self.assertFalse(history['cancel_trade_requests'])
        self.assertIsNone(proposal.realization_id)

    def test_desired_allocation_reference_is_archived(self):
        request = self.request(self.kept_allocation, desired_allocation=self.old_allocation,
                               status='REJECTED', teacher_rejection_reason='Original rejection')
        proposal = self.reconcile().apply(self.preview())
        self.assert_coverage_and_placement()
        self.assertFalse(TradeRequest.objects.filter(pk=request.pk).exists())
        row = proposal.plan['retired_history']['trade_requests'][0]
        self.assertEqual(row['desired_allocation_id'], self.old_allocation.pk)
        self.assertEqual(row['teacher_rejection_reason'], 'Original rejection')

    def test_pending_counterpart_is_closed_but_unrelated_trade_is_unchanged(self):
        first = self.request(status='MATCHED')
        second = self.request(self.kept_allocation, status='MATCHED', matched_with=first)
        TradeRequest.objects.filter(pk=first.pk).update(matched_with=second)
        match = TradeMatch.objects.create(request_1=first, request_2=second)
        unrelated = self.request(self.kept_allocation, reason='Independent offer')
        before = TradeRequest.objects.filter(pk=unrelated.pk).values().get()
        proposal = self.reconcile().apply(self.preview())
        second.refresh_from_db()
        self.assertEqual(second.status, 'CANCELLED')
        self.assertTrue(second.destination_invalidated)
        self.assertIsNone(second.matched_with_id)
        self.assertEqual(TradeRequest.objects.filter(pk=unrelated.pk).values().get(), before)
        self.assertEqual(proposal.plan['retired_history']['cancel_trade_requests'], [first.pk, second.pk])
        self.assertEqual(proposal.plan['retired_history']['reject_trade_matches'], [match.pk])

    def test_snapshot_only_reference_keeps_records_and_invalidates_pending_pair(self):
        first = self.request(self.kept_allocation, original_desired_allocation=self.old_allocation,
                             status='MATCHED')
        second = self.request(self.kept_allocation, status='MATCHED', matched_with=first)
        TradeRequest.objects.filter(pk=first.pk).update(matched_with=second)
        match = TradeMatch.objects.create(request_1=first, request_2=second)
        proposal = self.reconcile().apply(self.preview())
        first.refresh_from_db()
        second.refresh_from_db()
        match.refresh_from_db()
        self.assertIsNone(first.original_desired_allocation_id)
        self.assertEqual((first.status, second.status, match.status), ('CANCELLED', 'CANCELLED', 'REJECTED'))
        self.assertTrue(first.destination_invalidated)
        archived = proposal.plan['retired_history']['trade_requests'][0]
        self.assertEqual(archived['original_desired_allocation_id'], self.old_allocation.pk)
        self.assertEqual(archived['status'], 'MATCHED')

    def test_student_exchange_cascade_and_surviving_counterpart_are_archived(self):
        now = timezone.now()
        survivor = Exchange.objects.create(allocation_from=self.kept_allocation,
            date_created=now, date_finalized=now)
        removed = Exchange.objects.create(allocation_from=self.old_allocation,
            allocation_to=self.kept_allocation, initiator_student=self.student,
            date_created=now, date_finalized=now, finalizer_exchange=survivor)
        cascading = Exchange.objects.create(allocation_from=self.kept_allocation,
            date_created=now, date_finalized=now, finalizer_exchange=removed)
        pending = Exchange.objects.create(allocation_from=self.kept_allocation,
            allocation_to=self.old_allocation, initiator_student=self.student, date_created=now)
        proposal = self.reconcile().apply(self.preview())
        self.assert_coverage_and_placement()
        self.assertEqual(list(Exchange.objects.values_list('pk', flat=True)), [survivor.pk])
        history = proposal.plan['retired_history']
        self.assertEqual({row['id'] for row in history['student_exchanges']},
                         {survivor.pk, removed.pk, cascading.pk, pending.pk})
        self.assertEqual(history['students'][0]['studentId'], self.student.studentId)
        self.assertEqual(history['cancel_student_exchanges'], [pending.pk])

    def test_changed_history_makes_preview_stale_without_retiring(self):
        request = self.request(status='OPEN')
        proposal = self.preview()
        TradeRequest.objects.filter(pk=request.pk).update(status='CANCELLED')
        with self.assertRaisesMessage(CycleBlocked, 'proposed assignments changed'):
            self.reconcile().apply(proposal)
        self.assertTrue(ActivityRealization.objects.filter(pk=self.source.pk).exists())
        self.assertTrue(Student.attending([self.source.pk]).filter(pk=self.student.pk).exists())
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'STALE')

    def test_failure_after_deletion_rolls_back_history_and_pending_cancellation(self):
        first = self.request(status='MATCHED')
        self.request(self.kept_allocation, status='MATCHED', matched_with=first)
        proposal = self.preview()
        before = list(TradeRequest.objects.order_by('pk').values())
        reconciler = self.reconcile()
        commit = reconciler._commit

        def fail_after_commit(plan):
            commit(plan)
            raise CycleBlocked('Failure after deletion')

        with patch.object(reconciler, '_commit', side_effect=fail_after_commit):
            with self.assertRaisesMessage(CycleBlocked, 'Failure after deletion'):
                reconciler.apply(proposal)
        self.assertEqual(list(TradeRequest.objects.order_by('pk').values()), before)
        self.assertTrue(ActivityRealization.objects.filter(pk=self.source.pk).exists())
        self.assertFalse(self.target.groups.exists())
        self.assertFalse(CycleChangeProposal.objects.filter(status='APPLIED').exists())

    def test_automatic_preview_rolls_back_and_apply_archives_history(self):
        self.manager_user.is_staff = True
        self.manager_user.save(update_fields=['is_staff'])
        tag = Tag.objects.create(name='Keep destination')
        tag.activity_realizations.add(self.target)
        request = self.request(status='OPEN')
        before = list(TradeRequest.objects.order_by('pk').values())
        batch = AutomaticCycleRetirer(self.timetable, self.manager_user)
        result = batch.run()
        self.assertEqual([row['realization'] for row in result.retirements], [self.source.pk])
        self.assertEqual(list(TradeRequest.objects.order_by('pk').values()), before)
        self.assertFalse(CycleChangeProposal.objects.exists())
        result = batch.run(apply=True)
        self.assertEqual(result.retirements[0]['archived_history']['trade_requests'], 1)
        proposal = CycleChangeProposal.objects.get(status='APPLIED')
        self.assertEqual(proposal.plan['retired_history']['trade_requests'][0]['id'], request.pk)
        self.assert_coverage_and_placement()
