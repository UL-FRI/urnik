"""Final timetable checks for approving proposed allocation moves."""

from timetable.models import Allocation, Timetable, WEEKDAYS, WORKHOURS
from django.utils.translation import gettext as _


def lock_trade_scope(timetable_id):
    """Lock every timetable sharing respected-timetable allocations, in ID order.

    Trade operations must call this before locking requests or allocations so
    transactions acting on related timetables cannot approve the same free room.
    """
    neighbors = {}
    for source, target in Timetable.objects.values_list('pk', 'respects__pk'):
        neighbors.setdefault(source, set())
        if target is not None:
            neighbors[source].add(target)
            neighbors.setdefault(target, set()).add(source)
    connected = set()
    remaining = [timetable_id]
    while remaining:
        current = remaining.pop()
        if current not in connected:
            connected.add(current)
            remaining.extend(neighbors.get(current, ()))
    locked = list(Timetable.objects.filter(pk__in=connected).order_by('pk').select_for_update())
    if not any(timetable.pk == timetable_id for timetable in locked):
        raise Timetable.DoesNotExist(timetable_id)


def validate_trade_room(allocation, classroom, start=None):
    """Apply the same room restrictions to requests and final approvals."""
    if classroom is None:
        return
    realization = allocation.activityRealization
    if classroom.is_virtual and realization.activity.type not in ("LV", "AV", "LAB"):
        raise ValueError(_("Only exercise activities can be taught online."))
    from friprosveta.services.course_delivery import check_delivery_room
    check_delivery_room(realization.activity, allocation.timetable, realization.pk, classroom.is_virtual)
    size = realization.size
    if not classroom.is_virtual and (classroom.capacity < max(size - 15, 0) or
            classroom.minimum_realization_size > size):
        raise ValueError(_("The destination classroom is not suitable for this class size."))
    if (classroom.supported_activity_types.exists() and
            not classroom.supported_activity_types.filter(
                activity_type=realization.activity.type
            ).exists()):
        raise ValueError(_("The destination classroom does not support this activity type."))
    starts = classroom.activity_start_times.filter(activity_type=realization.activity.type)
    if start and starts.exists() and not starts.filter(start=start).exists():
        raise ValueError(_("The classroom does not allow this activity start time."))
    timetable = allocation.timetable
    if timetable.classroomset_id and not timetable.classroomset.classrooms.filter(pk=classroom.pk).exists():
        raise ValueError(_("The destination classroom does not belong to this timetable."))
    if not classroom.is_virtual and not realization.preferred_rooms(timetable if timetable.classroomset_id else None).filter(
            pk=classroom.pk).exists():
        raise ValueError(_("The destination classroom does not meet the activity requirements."))


def validate_offered_terms(request, offered):
    """Require a verifiable, still-current offered slot for every trade action."""
    if request.destination_invalidated:
        raise ValueError(_("The requested destination cannot be verified. Please create a new request."))
    if request.is_expired():
        raise ValueError(_("This trade request has expired."))
    if request.original_offered_day is None or request.original_offered_start is None:
        raise ValueError(_("The original request has no slot snapshot. Please create a new request."))
    if (offered.day != request.original_offered_day or
            offered.start != request.original_offered_start or
            offered.classroom_id != request.original_offered_classroom_id):
        raise ValueError(_("The offered slot changed. Please create a new request."))


def validate_free_move_terms(request, offered):
    """Do not approve an expired, changed, or unverifiable free-slot request."""
    validate_offered_terms(request, offered)
    if request.desired_allocation_id:
        validate_trade_terms(request, offered, request.desired_allocation)
        return
    if request.original_desired_day is None or request.original_desired_start_time is None:
        raise ValueError(_("The requested slot has no snapshot. Please create a new request."))
    if (request.desired_day != request.original_desired_day or
            request.desired_start_time != request.original_desired_start_time or
            request.desired_duration != request.original_desired_duration or
            request.desired_classroom_id != request.original_desired_classroom_id):
        raise ValueError(_("The requested slot changed. Please create a new request."))


def validate_trade_terms(request, offered, received):
    """Only approve/match the exact terms confirmed when the request was made."""
    validate_offered_terms(request, offered)
    if offered.timetable_id != received.timetable_id or offered.pk == received.pk:
        raise ValueError(_("The trade must use two different allocations in one timetable."))
    if request.desired_allocation_id:
        if (request.original_desired_allocation_id != received.pk or
                request.desired_allocation_id != received.pk or
                request.original_desired_day is None or
                request.original_desired_start_time is None):
            raise ValueError(_("The desired slot cannot be verified. Please create a new request."))
        if (received.day != request.original_desired_day or
                received.start != request.original_desired_start_time or
                received.classroom_id != request.original_desired_classroom_id or
                received.duration != request.original_desired_duration):
            raise ValueError(_("The desired slot changed. Please create a new request."))
    else:
        if (request.desired_day != request.original_desired_day or
                request.desired_start_time != request.original_desired_start_time or
                request.desired_duration != request.original_desired_duration or
                request.desired_classroom_id != request.original_desired_classroom_id or
                not request._matches_criteria(request, received)):
            raise ValueError(_("The requested trade terms changed. Please create a new request."))


def validate_trade_destinations(moves):
    """Validate complete time intervals for [(allocation, day, start, classroom), ...].

    All moving allocations are checked at their destinations, not at their old
    positions. This is also used for swaps, where both old positions are vacated.
    """
    if not moves:
        raise ValueError(_("No allocations to move."))

    timetable_id = moves[0][0].timetable_id
    workhours = [hour[0] for hour in WORKHOURS]
    valid_days = {day for day, _label in WEEKDAYS}
    moving_ids = {allocation.pk for allocation, _day, _start, _room in moves}
    destinations = []

    for allocation, day, start, classroom in moves:
        if allocation.timetable_id != timetable_id:
            raise ValueError(_("Allocations must belong to the same timetable."))
        if day not in valid_days or start not in workhours:
            raise ValueError(_("Invalid trade destination."))
        index = workhours.index(start)
        duration = allocation.duration
        if not duration or index + duration > len(workhours):
            raise ValueError(_("The class extends beyond working hours."))
        validate_trade_room(allocation, classroom, start)
        destinations.append((allocation, day, set(workhours[index:index + duration]), classroom))

    # All trade callers acquire the connected timetable scope before row locks.
    lock_trade_scope(timetable_id)
    timetable = Timetable.objects.get(pk=timetable_id)
    from friprosveta.services.activity_time_preferences import ActivityTimePreferenceIndex
    activity_preferences = ActivityTimePreferenceIndex(timetable)
    for allocation, day, hours, _room in destinations:
        if hours & activity_preferences.blocked_hours(
            allocation.activityRealization.activity_id,
            allocation.teachers.values_list('pk', flat=True), day,
        ):
            raise ValueError(_("A teacher is unavailable for this activity at the requested time."))
    related_ids = set(timetable.respects.values_list('pk', flat=True))
    related_ids.update(timetable.respected_by.values_list('pk', flat=True))
    existing = Allocation.objects.filter(
        timetable_id__in=[timetable_id, *related_ids],
        day__in={day for _allocation, day, _hours, _room in destinations},
    ).exclude(pk__in=moving_ids).select_related(
        'activityRealization'
    ).prefetch_related('activityRealization__teachers').select_for_update()

    def conflicts(first, second):
        alloc1, day1, hours1, room1 = first
        alloc2, day2, hours2, room2 = second
        if day1 != day2 or not hours1.intersection(hours2):
            return False
        if (room1 is not None and room2 is not None and room1.pk == room2.pk and
                not (room1.allow_overlaps or room1.is_virtual)):
            return True
        teacher_ids_1 = {teacher.pk for teacher in alloc1.teachers.all()}
        teacher_ids_2 = {teacher.pk for teacher in alloc2.teachers.all()}
        return bool(teacher_ids_1.intersection(teacher_ids_2))

    for other in existing:
        old = (other, other.day, set(other.hours), other.classroom)
        if any(conflicts(destination, old) for destination in destinations):
            raise ValueError(_("A classroom or teacher is already occupied during this time slot."))

    for i, destination in enumerate(destinations):
        if any(conflicts(destination, other) for other in destinations[i + 1:]):
            raise ValueError(_("The two proposed allocations overlap in a classroom or for a teacher."))
