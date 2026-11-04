"""Whole-session online budgets shared by the preferences UI and schedulers."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING

from django.utils.translation import gettext as _

from frinajave.models import TeacherSubjectCycles
from timetable.models import ActivityRealization, Teacher

from .cycle_rounding import rounded_teaching_credits, teaching_units


ONLINE_ACTIVITY_TYPES = ("LV", "AV", "LAB")


def activity_cycle_rows(activity, timetable):
    from friprosveta.models import CycleReconciliationSettings

    rows = TeacherSubjectCycles.objects.filter(
        subject_code=activity.subject.code, lecture_type=activity.lecture_type_id, cycles__gt=0,
    )
    configured_set = CycleReconciliationSettings.objects.filter(timetable=timetable).values_list("timetable_set_id", flat=True).first()
    rows = rows.filter(timetable_set_id=configured_set) if configured_set else rows.filter(timetable_set__timetables=timetable)
    return list(rows.order_by("pk"))


@dataclass(frozen=True)
class CycleDeliveryAllowance:
    total: int
    maximum: int
    requested: int
    explicit: bool

    def validate(self):
        if not 0 <= self.requested <= self.maximum:
            raise ValueError(_("The online-cycle request exceeds the allowed maximum. Update it in Settings."))


def activity_delivery_counts(activity, timetable):
    """Count actual/announced sessions, not a teacher's fractional billing share."""
    actual = Counter(teacher_id for teacher_id in ActivityRealization.teachers.through.objects.filter(
        activityrealization__activity_id=activity.pk,
    ).values_list("teacher_id", flat=True))
    if not hasattr(activity, "subject_id"):
        try:
            activity = activity.activity
        except AttributeError:
            return actual, []
    rows = activity_cycle_rows(activity, timetable)
    codes = {row.teacher_code for row in rows}
    known = dict(Teacher.objects.filter(code__in=codes).values_list("code", "pk"))
    missing = codes - known.keys()
    if missing:
        placeholders = Teacher.objects.filter(user__first_name__iexact="PROSTO", user__last_name__iexact="PROSTO").order_by("pk")
        placeholder = placeholders.filter(code="000001").first() or placeholders.first()
        for index, code in enumerate(sorted(missing), start=1):
            known[code] = placeholder.pk if placeholder else -index
    amounts = defaultdict(lambda: defaultdict(Decimal))
    for row in rows:
        amounts[row.instruction_type or 1][known[row.teacher_code]] += row.cycles
    quota = {}
    for style, credits in amounts.items():
        for teacher_id, amount in rounded_teaching_credits(credits, credits_per_cycle=2 if style == 2 else 1).items():
            quota[(teacher_id, style)] = amount
    try:
        planned = Counter(int(teacher_id) for unit in teaching_units(activity.type, quota) for teacher_id in unit["shares"])
    except ValueError:
        # Incomplete staffing must not turn the settings page into a server error.
        planned = Counter()
        for (teacher_id, _style), amount in quota.items():
            planned[teacher_id] += int(amount.to_integral_value(rounding=ROUND_CEILING))
    return Counter({teacher_id: max(actual[teacher_id], planned[teacher_id]) for teacher_id in set(actual) | set(planned)}), rows


def cycle_delivery_allowance(activity, timetable, teacher, *, minimum_percentage=None, counts_and_rows=None, preference_map=None, online_ids=None):
    counts, rows = counts_and_rows if counts_and_rows is not None else activity_delivery_counts(activity, timetable)
    total = counts[teacher.pk]
    if activity.type not in ONLINE_ACTIVITY_TYPES:
        return CycleDeliveryAllowance(total, 0, 0, False)
    from .course_delivery import activity_online_ids
    online = activity_online_ids(activity, timetable) if online_ids is None else online_ids
    requested = activity.realizations.filter(pk__in=online, teachers=teacher).distinct().count()
    # The 25% limit belongs to the course. An individually agreed assistant may
    # therefore teach every one of their own sessions online.
    return CycleDeliveryAllowance(total, total, requested, True)


def scheduled_delivery_counts(activity, timetable, teacher_ids, *, exclude=None):
    physical, online = Counter(), Counter()
    cycles = ActivityRealization.objects.filter(
        activity_id=activity.pk, teachers__pk__in=teacher_ids, allocations__timetable=timetable,
    ).exclude(pk=exclude).distinct().prefetch_related("teachers", "allocations__classroom")
    for cycle in cycles:
        allocations = [allocation for allocation in cycle.allocations.all() if allocation.timetable_id == timetable.pk]
        target = online if any(allocation.classroom and allocation.classroom.is_virtual for allocation in allocations) else physical
        for assigned in cycle.teachers.all():
            if assigned.pk in teacher_ids:
                target[assigned.pk] += 1
    return physical, online


def choose_online_realizations(timetable):
    """Return the human-confirmed selection; never choose assistants automatically."""
    from .course_delivery import approved_online_ids
    return approved_online_ids(timetable)
