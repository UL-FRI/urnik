"""Preserve trade records in the cycle audit before allocation cascades delete them."""

import json

from django.core.serializers.json import DjangoJSONEncoder
from django.db.models import Q
from django.utils import timezone

from exchange.models import Exchange
from friprosveta.models import Student
from timetable.models import Allocation, Teacher, TradeMatch, TradeRequest


ACTIVE_REQUESTS = ('OPEN', 'MATCHED', 'PENDING_APPROVAL')


def retirement_history(realization):
    """Snapshot both sides of related trades, including transitive exchange cascades.

    This is part of the preview plan, so apply rechecks it before deleting anything.
    Counterparts on surviving allocations are archived for context, not deleted.
    """
    allocation_ids = set(realization.allocations.values_list('pk', flat=True))
    affected = set(TradeRequest.objects.filter(
        Q(offered_allocation_id__in=allocation_ids)
        | Q(desired_allocation_id__in=allocation_ids)
        | Q(original_desired_allocation_id__in=allocation_ids)
    ).values_list('pk', flat=True))
    request_ids = set(affected)
    while request_ids:
        linked = TradeRequest.objects.filter(Q(pk__in=request_ids) | Q(matched_with_id__in=request_ids))
        matches = TradeMatch.objects.filter(Q(request_1_id__in=request_ids) | Q(request_2_id__in=request_ids))
        expanded = request_ids | {pk for pair in linked.values_list('pk', 'matched_with_id') for pk in pair if pk}
        expanded.update(pk for pair in matches.values_list('request_1_id', 'request_2_id') for pk in pair)
        if expanded == request_ids:
            break
        request_ids = expanded
    requests = list(TradeRequest.objects.filter(pk__in=request_ids).order_by('pk').values())
    matches = list(TradeMatch.objects.filter(
        Q(request_1_id__in=request_ids) | Q(request_2_id__in=request_ids)
    ).order_by('pk').values())

    exchange_ids = set(Exchange.objects.filter(
        Q(allocation_from_id__in=allocation_ids) | Q(allocation_to_id__in=allocation_ids)
    ).values_list('pk', flat=True))
    while exchange_ids:
        linked = Exchange.objects.filter(Q(pk__in=exchange_ids) | Q(finalizer_exchange_id__in=exchange_ids))
        expanded = exchange_ids | {pk for pair in linked.values_list('pk', 'finalizer_exchange_id')
                                   for pk in pair if pk}
        if expanded == exchange_ids:
            break
        exchange_ids = expanded
    exchanges = list(Exchange.objects.filter(pk__in=exchange_ids).order_by('pk').values())
    if not requests and not exchanges:
        return {}

    # Close obsolete pending pairs, including their surviving counterpart. Completed
    # decisions remain unchanged, and their original status is kept in the snapshot.
    invalidated = set(affected)
    while True:
        expanded = set(invalidated)
        for row in requests:
            if row['status'] in ACTIVE_REQUESTS and (
                row['id'] in invalidated or row['matched_with_id'] in invalidated
            ):
                expanded.update({row['id'], row['matched_with_id']} - {None})
        for row in matches:
            if row['status'] == 'PENDING_APPROVAL' and invalidated & {row['request_1_id'], row['request_2_id']}:
                expanded.update((row['request_1_id'], row['request_2_id']))
        if expanded == invalidated:
            break
        invalidated = expanded

    referenced_allocations = set(allocation_ids)
    teacher_ids, student_ids = set(), set()
    for row in requests:
        referenced_allocations.update(row[key] for key in (
            'offered_allocation_id', 'desired_allocation_id', 'original_desired_allocation_id') if row[key])
        teacher_ids.update(row[key] for key in (
            'requesting_teacher_id', 'approved_by_id', 'teacher_rejected_by_id') if row[key])
    for row in matches:
        teacher_ids.update(row[key] for key in ('reviewed_by_id', 'executed_by_id') if row[key])
    for row in exchanges:
        referenced_allocations.update(row[key] for key in ('allocation_from_id', 'allocation_to_id') if row[key])
        student_ids.update(row[key] for key in ('initiator_student_id', 'requested_finalizer_student_id') if row[key])
    allocations = list(Allocation.objects.filter(pk__in=referenced_allocations).order_by('pk').values(
        'pk', 'timetable_id', 'activityRealization_id', 'day', 'start', 'classroom_id',
        'classroom__name', 'activityRealization__activity_id', 'activityRealization__activity__name',
        'activityRealization__activity__type', 'activityRealization__activity__duration',
    ))
    history = {
        'version': 1, 'trade_requests': requests, 'trade_matches': matches,
        'student_exchanges': exchanges, 'allocations': allocations,
        'teachers': list(Teacher.objects.filter(pk__in=teacher_ids).order_by('pk').values(
            'pk', 'code', 'user__first_name', 'user__last_name')),
        'students': list(Student.objects.filter(pk__in=student_ids).order_by('pk').values(
            'pk', 'studentId', 'name', 'surname')),
        'cancel_trade_requests': [row['id'] for row in requests
                                  if row['id'] in invalidated and row['status'] in ACTIVE_REQUESTS],
        'reject_trade_matches': [row['id'] for row in matches if row['status'] == 'PENDING_APPROVAL'
                                 and invalidated & {row['request_1_id'], row['request_2_id']}],
        'cancel_student_exchanges': [row['id'] for row in exchanges
                                     if row['date_finalized'] is None and row['date_cancelled'] is None],
    }
    # JSON-compatible in memory as well as after a proposal is reloaded from the DB.
    return json.loads(json.dumps(history, cls=DjangoJSONEncoder))


def close_retired_trades(history):
    """Called in the same transaction as the audit and cycle deletion."""
    now = timezone.now()
    TradeRequest.objects.filter(pk__in=history.get('cancel_trade_requests', [])).update(
        status='CANCELLED', matched_with=None, destination_invalidated=True,
    )
    TradeMatch.objects.filter(pk__in=history.get('reject_trade_matches', [])).update(
        status='REJECTED', reviewed_at=now, review_notes='A participating exercise cycle was retired.',
    )
    Exchange.objects.filter(pk__in=history.get('cancel_student_exchanges', [])).update(date_cancelled=now)
