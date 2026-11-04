"""Shared safety checks for changing attendance after allocations are published."""

from collections import defaultdict
from contextlib import contextmanager
from decimal import Decimal
from threading import Lock
from weakref import WeakValueDictionary

from django.db import connection, transaction

from friprosveta.models import Student, StudentEnrollment
from timetable.models import (
    Activity, ActivityRealization, Allocation, Classroom, ClassroomNResources,
    Group, GroupSet, GroupTimePreference, NRequirementsPerStudent, PreferenceSet, SolverConstraint,
    Tag, TagTimePreference, Timetable,
)


def _lock_rows(queryset):
    for _pk in queryset.order_by("pk").select_for_update().values_list(
        "pk", flat=True
    ).iterator(chunk_size=2000):
        pass


class TimetableOperationBusy(ValueError):
    pass


def exercise_group_constraints(timetable):
    """Active solver rules whose scope can be changed by exercise attendance.

    MAXLECTUREHOURSDAY counts only P realizations of the selected root groups in
    the scheduling solver. Changing LV/AV/LAB attendance cannot affect it, even
    when students inherit that rule from their lecture/cohort parent.
    """
    return SolverConstraint.objects.filter(timetable=timetable, active=True).exclude(
        constraint_type='MAXLECTUREHOURSDAY',
    )


OPTIONAL_EXERCISE_TUTORING_TAG = 'optional_exercise_tutoring'


def optional_tutoring_realizations(realization_ids):
    """Explicit operator opt-in, shared by all published attendance workflows."""
    return set(Tag.objects.filter(name=OPTIONAL_EXERCISE_TUTORING_TAG,
        activity_realizations__pk__in=realization_ids).values_list('activity_realizations__pk', flat=True))


def allows_tutoring_overlap(first, second):
    exercises = ('LV', 'AV', 'LAB')
    return ((first.get('optional_exercise_tutoring', False) and second.get('type') in exercises
             and not second.get('optional_exercise_tutoring', False))
            or (second.get('optional_exercise_tutoring', False) and first.get('type') in exercises
                and not first.get('optional_exercise_tutoring', False)))


def attendance_overlap(first, second):
    """Blocking student overlap; room/teacher collision checks stay physical."""
    if (first['day'] != second['day'] or allows_tutoring_overlap(first, second)
            or (first.get('id') is not None and first.get('id') == second.get('id'))):
        return 0
    return max(0, min(first['end'], second['end']) - max(first['start'], second['start']))


_operation_locks = WeakValueDictionary()
_operation_locks_guard = Lock()
_ADVISORY_NAMESPACE = 0x465249  # FRI timetable operations, separate from other advisory locks.


@contextmanager
def timetable_operation_lock(timetable):
    """Keep solver generation and published-timetable edits from overlapping."""
    if connection.vendor != "postgresql":
        with _operation_locks_guard:
            lock = _operation_locks.setdefault(timetable.pk, Lock())
        if not lock.acquire(blocking=False):
            raise TimetableOperationBusy("Another operation is running for this timetable; retry when it finishes.")
        try:
            yield
        finally:
            lock.release()
        return

    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_try_advisory_lock(%s, %s)", [_ADVISORY_NAMESPACE, timetable.pk])
        if not cursor.fetchone()[0]:
            raise TimetableOperationBusy("Another operation is running for this timetable; retry when it finishes.")
    try:
        yield
    finally:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s, %s)", [_ADVISORY_NAMESPACE, timetable.pk])


def foreign_realization_allocations(timetable, realization_ids):
    """Placements elsewhere make a realization's group links shared state."""
    return tuple(sorted(Allocation.objects.filter(
        activityRealization_id__in=realization_ids,
    ).exclude(timetable_id=timetable.pk).values_list(
        "pk", "activityRealization_id", "timetable_id", "day", "start", "classroom_id"
    )))


def student_clash_pairs(allocations, attendance):
    """Identify exact student/allocation clashes, not just affected headcounts."""
    pairs = {}
    for sid, ids in attendance.items():
        ordered = sorted(ids)
        for index, first_id in enumerate(ordered):
            first = allocations[first_id]
            for second_id in ordered[index + 1:]:
                second = allocations[second_id]
                minutes = attendance_overlap(first, second)
                if minutes > 0:
                    pairs[(sid, first_id, second_id)] = minutes
    return pairs


class EffectiveSectionCapacity:
    """Bound a section by seats and resources required per student."""

    def __init__(self, activity_ids, classroom_ids):
        self.requirements = tuple(sorted(NRequirementsPerStudent.objects.filter(
            activity_id__in=activity_ids,
        ).values_list("activity_id", "resource_id", "n")))
        self.resources = tuple(sorted(ClassroomNResources.objects.filter(
            classroom_id__in=classroom_ids,
        ).values_list("classroom_id", "resource_id", "n")))
        self.signature = (self.requirements, self.resources)
        self.by_activity = defaultdict(list)
        self.by_room = {}
        for activity_id, resource_id, amount in self.requirements:
            if amount > 0:
                self.by_activity[activity_id].append((resource_id, Decimal(str(amount))))
        for classroom_id, resource_id, available in self.resources:
            self.by_room[(classroom_id, resource_id)] = available

    def capacity(self, activity_id, classroom_id, seats):
        if seats is None or classroom_id is None:
            return None
        result = seats
        for resource_id, needed in self.by_activity[activity_id]:
            available = max(0, self.by_room.get((classroom_id, resource_id), 0))
            result = min(result, int(Decimal(available) // needed))
        return result


@contextmanager
def locked_timetable(timetable):
    with timetable_operation_lock(timetable):
        with _locked_timetable_rows(timetable):
            yield


@contextmanager
def _locked_timetable_rows(timetable):
    """Lock the source rows read by the post-allocation planning workflows."""
    already_in_transaction = connection.in_atomic_block
    with transaction.atomic():
        if connection.vendor == "postgresql" and not already_in_transaction:
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL SERIALIZABLE")
        scope_ids = [timetable.pk, *timetable.respects.values_list("pk", flat=True)]
        locked_timetables = list(Timetable.objects.filter(pk__in=scope_ids)
                                 .order_by("pk").select_for_update())
        current = next(tt for tt in locked_timetables if tt.pk == timetable.pk)
        if current.groupset_id is not None:
            _lock_rows(GroupSet.objects.filter(pk=current.groupset_id))
        if current.preferenceset_id is not None:
            _lock_rows(PreferenceSet.objects.filter(pk=current.preferenceset_id))

        allocation_ids = list(Allocation.objects.filter(
            timetable_id__in=scope_ids
        ).values_list("pk", flat=True))
        allocation_queryset = Allocation.objects.filter(pk__in=allocation_ids)
        realization_ids = set(allocation_queryset.values_list("activityRealization_id", flat=True))
        _lock_rows(allocation_queryset)
        if current.activityset_id is not None:
            realization_ids.update(ActivityRealization.objects.filter(
                activity__activityset_id=current.activityset_id
            ).values_list("pk", flat=True))
        _lock_rows(ActivityRealization.objects.filter(pk__in=realization_ids))
        _lock_rows(Allocation.objects.filter(activityRealization_id__in=realization_ids)
                   .exclude(pk__in=allocation_ids))
        _lock_rows(Activity.objects.filter(pk__in=ActivityRealization.objects.filter(
            pk__in=realization_ids
        ).values_list("activity_id", flat=True)))
        from friprosveta.models import Activity as FriActivity
        _lock_rows(FriActivity.objects.filter(pk__in=ActivityRealization.objects.filter(
            pk__in=realization_ids
        ).values_list("activity_id", flat=True)))
        _lock_rows(Classroom.objects.filter(pk__in=Allocation.objects.filter(
            activityRealization_id__in=realization_ids
        ).values_list("classroom_id", flat=True)))
        activity_ids = ActivityRealization.objects.filter(
            pk__in=realization_ids
        ).values_list("activity_id", flat=True)
        room_ids = Allocation.objects.filter(
            activityRealization_id__in=realization_ids
        ).values_list("classroom_id", flat=True)
        _lock_rows(NRequirementsPerStudent.objects.filter(activity_id__in=activity_ids))
        _lock_rows(ClassroomNResources.objects.filter(classroom_id__in=room_ids))

        group_ids = set(Group.objects.filter(groupset_id=current.groupset_id)
                        .values_list("pk", flat=True))
        group_ids.update(ActivityRealization.groups.through.objects.filter(
            activityrealization_id__in=realization_ids
        ).values_list("group_id", flat=True))
        # Ancestors can belong to another group set; their preferences still apply.
        pending = set(group_ids)
        while pending:
            parents = Group.objects.filter(pk__in=pending).values_list("parent_id", flat=True)
            new = {parent for parent in parents if parent is not None} - group_ids
            group_ids.update(new)
            pending = new
        _lock_rows(Group.objects.filter(pk__in=group_ids))

        member_rows = Student.groups.through.objects.filter(group_id__in=group_ids)
        member_ids = set(member_rows.values_list("student_id", flat=True))
        if current.groupset_id is not None:
            enrollment_rows = StudentEnrollment.objects.filter(groupset_id=current.groupset_id)
            member_ids.update(enrollment_rows.values_list("student_id", flat=True))
            _lock_rows(enrollment_rows)
        _lock_rows(Student.objects.filter(pk__in=member_ids))
        _lock_rows(member_rows)
        _lock_rows(Student.follows.through.objects.filter(
            student_id__in=member_ids
        ))
        _lock_rows(ActivityRealization.groups.through.objects.filter(
            activityrealization_id__in=realization_ids
        ))
        if current.preferenceset_id is not None:
            _lock_rows(GroupTimePreference.objects.filter(
                preferenceset_id=current.preferenceset_id, group_id__in=group_ids
            ))
            _lock_rows(TagTimePreference.objects.filter(
                preferenceset_id=current.preferenceset_id
            ))
        _lock_rows(Tag.groups.through.objects.filter(
            group_id__in=group_ids
        ))
        yield


def assignment_signature(*, allocations, group_details, realization_groups,
                         members, enrollments, follows, activity_groups,
                         availability):
    """Represent all attendance and constraint inputs, including planned links."""
    return (
        tuple(sorted((aid, tuple(sorted(row.items()))) for aid, row in allocations.items())),
        tuple(sorted((gid, tuple(sorted(row.items()))) for gid, row in group_details.items())),
        tuple(sorted((rid, tuple(sorted(gids))) for rid, gids in realization_groups.items() if gids)),
        tuple(sorted((gid, tuple(sorted(students))) for gid, students in members.items() if students)),
        tuple(sorted(enrollments)),
        tuple(sorted(follows)),
        tuple(sorted((aid, tuple(sorted(gids))) for aid, gids in activity_groups.items() if gids)),
        availability.signature,
    )


class GroupAssignmentAvailability:
    """Match the solver's hard group and inherited tag unavailability rules."""

    def __init__(self, timetable, group_ids, respected_allocations=()):
        pending = set(group_ids)
        self.parents = {}
        while pending:
            rows = dict(Group.objects.filter(pk__in=pending).values_list("pk", "parent_id"))
            self.parents.update(rows)
            pending = {parent for parent in rows.values()
                       if parent is not None and parent not in self.parents}
        ancestor_ids = set(self.parents)
        group_preferences = tuple(sorted(GroupTimePreference.objects.filter(
            preferenceset=timetable.preferenceset, level__in=("CANT", "HATE"),
            group_id__in=ancestor_ids,
        ).values_list("group_id", "day", "start", "duration", "level")))
        tag_links = tuple(sorted(Tag.groups.through.objects.filter(
            group_id__in=ancestor_ids
        ).values_list("group_id", "tag_id")))
        tag_ids = {tag_id for _gid, tag_id in tag_links}
        tag_preferences = tuple(sorted(TagTimePreference.objects.filter(
            preferenceset=timetable.preferenceset, level__in=("CANT", "HATE"),
            tag_id__in=tag_ids,
        ).values_list("tag_id", "day", "start", "duration", "level")))
        respected = tuple(sorted(
            (allocation["id"], allocation["day"], allocation["start"],
             allocation["end"], tuple(sorted(allocation["groups"])),
             allocation.get('optional_exercise_tutoring', False), allocation.get('type', ''))
            for allocation in respected_allocations
        ))
        self.signature = (
            tuple(sorted(self.parents.items())), group_preferences,
            tag_links, tag_preferences, respected,
        )
        self.blocked = defaultdict(lambda: defaultdict(list))
        for gid, day, start, duration, _level in group_preferences:
            hour, minute = map(int, start.split(":"))
            beginning = 60 * hour + minute
            self.blocked[gid][day].append((beginning, beginning + 60 * duration))
        tagged_groups = defaultdict(set)
        for gid, tag_id in tag_links:
            tagged_groups[tag_id].add(gid)
        for tag_id, day, start, duration, _level in tag_preferences:
            hour, minute = map(int, start.split(":"))
            beginning = 60 * hour + minute
            for gid in tagged_groups[tag_id]:
                self.blocked[gid][day].append((beginning, beginning + 60 * duration))
        self.respected = respected

    def lineage(self, group_id):
        lineage = set()
        while group_id is not None and group_id not in lineage:
            lineage.add(group_id)
            group_id = self.parents.get(group_id)
        return lineage

    def permits(self, group_id, allocation, *, include_descendants=True):
        lineage = self.lineage(group_id)
        for ancestor in lineage:
            for start, end in self.blocked[ancestor][allocation["day"]]:
                if start < allocation["end"] and allocation["start"] < end:
                    return False
        for _aid, day, start, end, groups, optional_tutoring, kind in self.respected:
            if allows_tutoring_overlap(allocation, {'type': kind, 'optional_exercise_tutoring': optional_tutoring}):
                continue
            if day != allocation["day"] or start >= allocation["end"] or allocation["start"] >= end:
                continue
            for other_gid in groups:
                other_lineage = self.lineage(other_gid)
                if other_gid in lineage or (include_descendants and group_id in other_lineage):
                    return False
        return True
