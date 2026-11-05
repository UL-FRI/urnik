"""Course-level online declarations and explicit cycle selections by the course holder."""

import hashlib
import json
from collections import defaultdict
from decimal import Decimal, ROUND_CEILING

from django.db.models import Q
from django.utils.translation import gettext as _

from frinajave.models import TeacherSubjectCycles
from friprosveta.models import CycleReconciliationSettings, LectureType
from timetable.models import ActivityRealization, CourseExerciseDeliveryPreference


EXERCISE_TYPES = ("LV", "AV", "LAB")


def course_online_limit(total, timetable):
    """Use the timetable's remote share, rounded to nearest with halves up."""
    return (total * (100 - timetable.min_physical_cycle_percentage) + 50) // 100


def course_exercise_count(timetable, subject):
    """N comes from Studis. Two-assistant credits count as one actual cycle."""
    type_ids = LectureType.objects.filter(short_name__in=EXERCISE_TYPES).values("pk")
    rows = TeacherSubjectCycles.objects.filter(subject_code=subject.code, lecture_type__in=type_ids, cycles__gt=0)
    config = CycleReconciliationSettings.objects.filter(timetable=timetable).first()
    if config:
        rows = rows.filter(timetable_set_id=config.timetable_set_id)
    else:
        rows = rows.filter(timetable_set__timetables=timetable)
        sources = list(rows.values_list("timetable_set_id", flat=True).distinct())
        if len(sources) > 1:
            raise ValueError(_("Configure the timetable's Studis source before declaring online exercise cycles."))
    totals = defaultdict(Decimal)
    for lecture_type, style, cycles in rows.values_list("lecture_type", "instruction_type", "cycles"):
        totals[(lecture_type, style or 1)] += cycles
    return sum(int((amount / (2 if style == 2 else 1)).to_integral_value(rounding=ROUND_CEILING))
               for (_lecture_type, style), amount in totals.items())


def can_declare_course_delivery(user, subject, timetable):
    from .cycle_reconciliation import studis_manager_subject_codes
    if studis_manager_subject_codes(user, timetable).filter(subject_code=subject.code).exists():
        return True
    # Older imports may contain entitlement rows but no course-holder metadata.
    # Do not interpret an empty list as an explicit denial of the lecturer's role.
    from frinajave.cycle_source_models import CycleSourceSnapshot
    config = CycleReconciliationSettings.objects.filter(timetable=timetable).first()
    snapshots = CycleSourceSnapshot.objects.filter(subject_code=subject.code)
    if config:
        snapshots = snapshots.filter(timetable_set=config.timetable_set)
    else:
        snapshots = snapshots.filter(timetable_set__timetables=timetable)
    latest = snapshots.order_by("-pk").first()
    if latest and latest.manager_codes:
        return False
    return subject.activities.filter(activityset=timetable.activityset, type="P").filter(
        Q(teachers__user=user) | Q(realizations__teachers__user=user),
    ).exists()


def can_edit_course_delivery(user, subject, timetable, *, profile_teacher=None, allow_staff=False):
    if not user.is_active:
        return False
    if profile_teacher is not None:
        # A staff viewer sees the permissions of the displayed teacher's profile.
        if profile_teacher.user_id is None:
            return False
        return (user.is_staff or user.pk == profile_teacher.user_id) and can_declare_course_delivery(
            profile_teacher.user, subject, timetable,
        )
    return (allow_staff and user.is_staff) or can_declare_course_delivery(user, subject, timetable)


def course_delivery_realizations(timetable, subject):
    return ActivityRealization.objects.filter(
        activity__activityset=timetable.activityset, activity__activity__subject=subject,
        activity__type__in=EXERCISE_TYPES, activity__activity__manual_definition__isnull=True,
    ).distinct().select_related("activity").prefetch_related("teachers__user", "groups").order_by("activity__type", "pk")


def assignment_signature(cycles):
    rows = sorted((cycle.pk, cycle.activity_id, cycle.activity.type, cycle.activity.duration,
                   sorted(teacher.pk for teacher in cycle.teachers.all())) for cycle in cycles)
    return hashlib.sha256(json.dumps(rows, separators=(",", ":")).encode()).hexdigest()


def assistants_are_assigned(cycles):
    for cycle in cycles:
        teachers = list(cycle.teachers.all())
        if not teachers or any(teacher.code == "000001" or teacher.user and
                teacher.user.first_name.casefold() == "prosto" and teacher.user.last_name.casefold() == "prosto"
                for teacher in teachers):
            return False
    return True


def approved_course_online_ids(preference):
    if not preference.online_cycles:
        return set()
    total = course_exercise_count(preference.timetable, preference.subject)
    if preference.online_cycles > course_online_limit(total, preference.timetable):
        raise ValueError(_("The course's online-cycle declaration exceeds the timetable's limit. Update the declaration."))
    eligible = list(course_delivery_realizations(preference.timetable, preference.subject))
    selected_ids = set(preference.online_realizations.values_list("pk", flat=True))
    selected = [cycle for cycle in eligible if cycle.pk in selected_ids]
    if (not preference.assignment_confirmed or len(eligible) < total
            or len(selected) != preference.online_cycles or len(selected_ids) != len(selected)
            or not assistants_are_assigned(selected)
            or assignment_signature(selected) != preference.assignment_signature):
        raise ValueError(_("Online exercise cycles are awaiting manual assistant assignment by the course holder."))
    return selected_ids


def approved_online_ids(timetable):
    result = set()
    for preference in CourseExerciseDeliveryPreference.objects.filter(
        timetable=timetable, online_cycles__gt=0,
    ).select_related("timetable", "subject"):
        result.update(approved_course_online_ids(preference))
    return result


def activity_online_ids(activity, timetable):
    if activity.type not in EXERCISE_TYPES:
        return set()
    if not hasattr(activity, "subject_id"):
        try:
            activity = activity.activity
        except AttributeError:
            return set()
    preference = CourseExerciseDeliveryPreference.objects.filter(timetable=timetable, subject_id=activity.subject_id).select_related("timetable", "subject").first()
    if preference is None:
        return set()
    return approved_course_online_ids(preference) & set(activity.realizations.values_list("pk", flat=True))


def check_delivery_room(activity, timetable, realization_id, is_virtual):
    if activity.type not in EXERCISE_TYPES:
        if is_virtual:
            raise ValueError(_("Only exercise activities can be taught online."))
        return
    online = activity_online_ids(activity, timetable)
    if is_virtual != (realization_id in online):
        raise ValueError(_("The room must match the course's selected on-site/online assignment."))


def course_request_status(preference):
    if preference is None or preference.online_cycles == 0:
        return "physical", ""
    try:
        approved_course_online_ids(preference)
    except ValueError as error:
        return "pending", str(error)
    return "assigned", ""


def pending_course_requests(timetable):
    result = []
    for preference in CourseExerciseDeliveryPreference.objects.filter(
        timetable=timetable, online_cycles__gt=0,
    ).select_related("timetable", "subject", "requested_by"):
        status, error = course_request_status(preference)
        if status == "pending":
            result.append({"preference": preference, "subject": preference.subject, "error": error})
    return result
