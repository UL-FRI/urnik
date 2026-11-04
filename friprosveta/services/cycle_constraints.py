"""Local checks for a proposed exercise placement in a published timetable."""

from collections import defaultdict
from django.utils.translation import gettext as _

from timetable.models import (
    ActivityRealization, Allocation, GroupTimePreference, SolverConstraint,
    StudyModule, TagDescriptivePreference, TagTimePreference, TagValuePreference,
    TeacherActivityTimePreference, TeacherTimePreference, TeacherValuePreference, WEEKDAYS, WORKHOURS,
)
from friprosveta.models import (
    ActivityTypeSchedulingRestriction, ActivityRealizationSchedulingWindow, TeacherSchedulingWindow,
)
from friprosveta.services.group_assignment_safety import attendance_overlap


def overlap(a, b):
    return a["day"] == b["day"] and a["start"] < b["end"] and b["start"] < a["end"]


def position(a):
    days = {day: n for n, (day, _label) in enumerate(WEEKDAYS)}
    return days[a["day"]] * 24 * 60 + a["start"]


def slot_errors(timetable, activity, teachers, placement, world, *, exclude_realization=None):
    """Check only the proposed change; existing unrelated violations do not gate it."""
    errors = []
    room = placement["room"]
    if room.is_virtual and activity.type not in ("LV", "AV", "LAB"):
        errors.append(_("Only exercise activities can be taught online."))
    teacher_ids = {teacher.pk for teacher in teachers}
    allocations = [a for a in world.allocations.values() if a["realization"] != exclude_realization]
    rids = {a["realization"] for a in allocations}
    if not hasattr(world, "_cycle_slot_contexts"):
        world._cycle_slot_contexts = {}
    realization_id = placement.get('realization', -1)
    key = (activity.pk, tuple(sorted(teacher_ids)), exclude_realization, realization_id)
    if key not in world._cycle_slot_contexts:
        teachers_by_rid = defaultdict(set)
        for rid, tid in ActivityRealization.teachers.through.objects.filter(
            activityrealization_id__in=rids
        ).values_list("activityrealization_id", "teacher_id"):
            teachers_by_rid[rid].add(tid)
        subjects_by_rid = dict(ActivityRealization.objects.filter(pk__in=rids).values_list(
            "pk", "activity__activity__subject_id"
        ))
        teacher_tags = {tag.pk for teacher in teachers for tag in teacher.tags.all()}
        restrictions = list(TeacherTimePreference.objects.filter(
            teacher_id__in=teacher_ids, preferenceset=timetable.preferenceset, level__in=("CANT", "HATE")
        )) + list(TagTimePreference.objects.filter(
            tag_id__in=teacher_tags, preferenceset=timetable.preferenceset, level__in=("CANT", "HATE")
        )) + list(TeacherActivityTimePreference.objects.filter(
            teacher_id__in=teacher_ids, activity=activity, preferenceset=timetable.preferenceset, level="CANT",
        ))
        not_overlap = set(activity.mustNotOverlap.values_list("pk", flat=True))
        for module in StudyModule.objects.filter(timetable=timetable, active=True, activities=activity).prefetch_related("activities", "non_overlapping_with__activities"):
            not_overlap.update(a.pk for a in module.activities.all())
            for related in module.non_overlapping_with.all():
                not_overlap.update(a.pk for a in related.activities.all())
        descriptive = list(TagDescriptivePreference.objects.filter(
            preferenceset=timetable.preferenceset, tag__activities=activity
        ).distinct().prefetch_related("tag__activities", "tag__activity_realizations"))
        from django.db.models import Q
        rules = list(SolverConstraint.objects.filter(timetable=timetable, active=True).filter(
            Q(activities=activity) | Q(realizations__pk=realization_id)
        ).distinct().prefetch_related("activities", "realizations", "classrooms"))
        workloads = {}
        for teacher in teachers:
            workloads[teacher.pk] = list(TeacherValuePreference.objects.filter(teacher=teacher, preferenceset=timetable.preferenceset))
            workloads[teacher.pk] += list(TagValuePreference.objects.filter(tag__teachers=teacher, preferenceset=timetable.preferenceset))
            workloads[teacher.pk] += list(SolverConstraint.objects.filter(timetable=timetable, active=True, teachers=teacher, value__isnull=False))
        world._cycle_slot_contexts[key] = {
            "teachers": teachers_by_rid, "subjects": subjects_by_rid, "restrictions": restrictions,
            "not_overlap": not_overlap, "descriptive": descriptive, "rules": rules, "workloads": workloads,
            "before": set(activity.before.values_list("pk", flat=True)),
            "after": set(activity.after.values_list("pk", flat=True)), "rooms": {},
            'hard_type_slots': list(ActivityTypeSchedulingRestriction.objects.filter(
                timetable=timetable, activity_type=activity.type, weight=100,
            ).values_list('day', 'start')),
            'teacher_windows': list(TeacherSchedulingWindow.objects.filter(
                timetable=timetable, teacher_id__in=teacher_ids,
            )),
            'realization_windows': {window.day: window for window in ActivityRealizationSchedulingWindow.objects.filter(
                timetable=timetable, realization_id=realization_id,
            )},
        }
    context = world._cycle_slot_contexts[key]
    teachers_by_rid = context["teachers"]
    for allocation in allocations:
        if overlap(placement, allocation):
            if teachers_by_rid[allocation["realization"]] & teacher_ids:
                errors.append(_("A teaching team member already teaches at this time."))
            if allocation.get("classroom") == room.pk and not (room.allow_overlaps or room.is_virtual):
                errors.append(_("The selected room is occupied."))
            if allocation.get("type") == "P" and context["subjects"].get(allocation["realization"]) == activity.subject_id:
                errors.append(_("The exercise would overlap its subject's lecture."))
    for pref in context["restrictions"]:
        start = int(pref.start[:2]) * 60 + int(pref.start[3:])
        if overlap(placement, {"day": pref.day, "start": start, "end": start + 60 * pref.duration}):
            errors.append(_("A teaching team member is unavailable at this time."))

    for restricted_day, restricted_start in context['hard_type_slots']:
        restricted_minutes = int(restricted_start[:2]) * 60 + int(restricted_start[3:])
        if overlap(placement, {'day': restricted_day, 'start': restricted_minutes, 'end': restricted_minutes + 60}):
            errors.append(_("A hard activity-type time restriction prohibits this placement."))

    # Match solver precedence: a realization override replaces the combined
    # teacher window for that day. It never removes actual occupancy, CANT
    # preferences, or activity-type hard unavailable slots.
    realization_window = context['realization_windows'].get(placement['day'])
    windows = ([realization_window] if realization_window is not None else
               [window for window in context['teacher_windows'] if window.day == placement['day']])
    bounds = []
    for window in windows:
        if window.unrestricted:
            bounds.append((7 * 60, 22 * 60, 0))
        elif getattr(window, 'unavailable', False):
            bounds.append((0, 0, 100))
        else:
            bounds.append((int(window.start[:2]) * 60 + int(window.start[3:]),
                           int(window.end[:2]) * 60 + int(window.end[3:]), window.weight))
    if bounds and max(weight for _start, _end, weight in bounds) == 100:
        if (placement['start'] < max(start for start, _end, _weight in bounds) or
                placement['end'] > min(end for _start, end, _weight in bounds)):
            errors.append(_("A hard scheduling window prohibits this day/time for the teaching team or cycle."))
    if room.pk not in context["rooms"]:
        context["rooms"][room.pk] = (
            list(room.supported_activity_types.values_list("activity_type", flat=True)),
            list(room.activity_start_times.filter(activity_type=activity.type).values_list("start", flat=True)),
        )
    supported, starts = context["rooms"][room.pk]
    if not placement.get('room_discretion') and supported and activity.type not in supported:
        errors.append(_("The room does not support this activity type."))
    start_string = "{:02d}:{:02d}".format(*divmod(placement["start"], 60))
    if not placement.get('room_discretion') and starts and start_string not in starts:
        errors.append(_("The room does not allow this exercise start time."))
    if placement["end"] > 22 * 60 or placement["start"] < 7 * 60:
        errors.append(_("The exercise must finish within timetable working hours."))

    not_overlap = set(context["not_overlap"])
    for preference in context["descriptive"]:
        if preference.typename == "NOOVERLAP":
            not_overlap.update(a.pk for a in preference.tag.activities.all())
            tagged_rids = {r.pk for r in preference.tag.activity_realizations.all()}
            for other in allocations:
                if other["realization"] in tagged_rids and overlap(placement, other):
                    errors.append(_("A tagged no-overlap rule prohibits this placement."))
        elif preference.typename not in ("COMMENT",):
            errors.append(_("A descriptive activity relation needs operator reconciliation: {}.").format(preference.typename))
    for other in allocations:
        if other["activity"] in not_overlap and overlap(placement, other):
            errors.append(_("A module/activity no-overlap rule prohibits this placement."))
        if other["activity"] in context["before"] and position(placement) + activity.duration * 60 > position(other):
            errors.append(_("The exercise must precede a related activity."))
        if other["activity"] in context["after"] and position(other) + other["end"] - other["start"] > position(placement):
            errors.append(_("The exercise must follow a related activity."))
    for rule in context["rules"]:
        if rule.constraint_type == "FIXEDROOM":
            if room.pk not in {r.pk for r in rule.classrooms.all()}:
                errors.append(_("A fixed-room rule prohibits this room."))
        elif rule.constraint_type in ("FIXEDTIME", "FIXEDPLACEMENT"):
            if rule.day != placement["day"] or rule.start != start_string:
                errors.append(_("A fixed-time rule prohibits this time."))
            if rule.constraint_type == "FIXEDPLACEMENT" and room.pk not in {r.pk for r in rule.classrooms.all()}:
                errors.append(_("A fixed-placement rule prohibits this room."))
        elif rule.constraint_type == "NOOVERLAP":
            other_activities = {a.pk for a in rule.activities.all()}
            other_rids = {r.pk for r in rule.realizations.all()}
            if any(overlap(placement, a) and (a["activity"] in other_activities or a["realization"] in other_rids) for a in allocations):
                errors.append(_("An explicit no-overlap rule prohibits this time."))
        else:
            errors.append(_("An explicit activity rule needs operator reconciliation: {}.").format(rule.constraint_type))

    # Workload safeguards are localized: adding to an existing violation must
    # not increase it. This preserves unrelated published exceptions.
    for teacher in teachers:
        before = [a for a in allocations if teacher.pk in teachers_by_rid[a["realization"]]]
        after = before + [placement]
        for pref in context["workloads"][teacher.pk]:
            name = getattr(pref, "constraint_type", None) or pref.name
            limit = pref.value
            def measure(events):
                if name == "MAXDAYSWEEK":
                    return len({a["day"] for a in events})
                day_events = [a for a in events if a["day"] == placement["day"]]
                if name == "MAXHOURSDAY":
                    return sum(a["end"] - a["start"] for a in day_events) / 60
                if name == "MAXSPANDAY":
                    return (max((a["end"] for a in day_events), default=0) - min((a["start"] for a in day_events), default=0)) / 60
                if name == "MAXHOURSCONT":
                    longest = end = start = 0
                    for a in sorted(day_events, key=lambda a: a["start"]):
                        if a["start"] > end:
                            start = a["start"]
                        end = max(end, a["end"])
                        longest = max(longest, end - start)
                    return longest / 60
                return None
            old, new = measure(before), measure(after)
            if old is None:
                if name not in ("MINDAYSWEEK",):
                    errors.append(_("A teacher workload rule needs operator reconciliation: {}.").format(name))
            elif new > limit and new > old:
                errors.append(_("Teacher workload would exceed {} ({}).").format(name, limit))
    return sorted(set(errors))


def group_can_attend(gid, placement, world, *, exclude_realization=None):
    if not world.availability.permits(gid, placement):
        return False
    lineage = world.availability.lineage(gid)
    for a in world.allocations.values():
        if (a["realization"] == exclude_realization or a['id'] == placement.get('id')
                or not attendance_overlap(placement, a)):
            continue
        for other in world.realization_groups[a["realization"]]:
            if other in lineage or gid in world.availability.lineage(other):
                return False
    return True
