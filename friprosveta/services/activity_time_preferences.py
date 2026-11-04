"""Teacher/activity time choices and explanatory, read-only group availability."""

from collections import defaultdict

from django.utils.translation import gettext as _

from timetable.models import (
    Group, GroupTimePreference, TagTimePreference,
    TeacherActivityTimePreference, TeacherTimePreference, WORKHOURS,
)

from .pad_groups import is_pad_group_name


class ActivityTimePreferenceIndex:
    """Bulk-load this timetable's preferences; keys include both activity and teacher."""

    def __init__(self, timetable):
        self.hard = defaultdict(lambda: defaultdict(set))
        self.soft = defaultdict(list)
        if timetable.preferenceset_id is None:
            return
        for preference in TeacherActivityTimePreference.objects.filter(
            preferenceset_id=timetable.preferenceset_id,
            activity__activityset_id=timetable.activityset_id,
        ):
            key = (preference.activity_id, preference.teacher_id)
            hours = set(preference.hours())
            if preference.level == "CANT":
                self.hard[key][preference.day].update(hours)
            else:
                weight = preference.weight if preference.level == "WANT" else -preference.weight
                self.soft[key].append((preference.day, hours, weight))

    def blocked_hours(self, activity_id, teacher_ids, day):
        blocked = set()
        for teacher_id in teacher_ids:
            blocked.update(self.hard.get((activity_id, int(teacher_id)), {}).get(day, ()))
        return blocked

    def score(self, activity_id, teacher_ids, day, hours):
        hours = set(hours)
        return sum(
            weight * len(hours & preferred_hours)
            for teacher_id in teacher_ids
            for preferred_day, preferred_hours, weight in self.soft.get((activity_id, int(teacher_id)), ())
            if preferred_day == day
        )

    def slot_score(self, activity_id, teacher_ids, day, start, duration):
        hours = [hour for hour, _label in WORKHOURS]
        index = hours.index(start)
        return self.score(activity_id, teacher_ids, day, hours[index:index + duration])


def activity_time_overlay(timetable, activity, teacher):
    """Overlay time preferences of groups belonging to this activity.

    Include groups attached directly to its realizations as well as planned
    activity groups. Never use another activity's groups or allocation times.
    """
    realizations = list(activity.realizations.all().prefetch_related("groups"))
    actual_groups = {
        group.pk: group for realization in realizations for group in realization.groups.all()
        if not is_pad_group_name(group.short_name)
    }
    provisional = not bool(actual_groups)
    groups = {
        group.pk: group for group in activity.groups.all()
        if not is_pad_group_name(group.short_name)
    }
    groups.update(actual_groups)
    missing_groups = any(not any(
        not is_pad_group_name(group.short_name) for group in realization.groups.all()
    ) for realization in realizations)

    ancestors = dict(groups)
    pending = {group.parent_id for group in groups.values()} - {None} - ancestors.keys()
    while pending:
        parents = list(Group.objects.filter(pk__in=pending))
        ancestors.update((group.pk, group) for group in parents)
        pending = {group.parent_id for group in parents} - {None} - ancestors.keys()
    lineages = {}
    for group in groups.values():
        lineage = set()
        current = group.pk
        while current is not None and current not in lineage and current in ancestors:
            lineage.add(current)
            current = ancestors[current].parent_id
        lineages[group.pk] = lineage

    slots = defaultdict(list)

    def add_restriction(day, hours, source_ids, source):
        affected = sorted(group.short_name for gid, group in groups.items() if lineages[gid] & source_ids)
        if affected:
            for hour in hours:
                slots[(day, hour)].append({"groups": affected, "source": source})

    if timetable.preferenceset_id is not None:
        for preference in GroupTimePreference.objects.filter(
            preferenceset=timetable.preferenceset, group_id__in=ancestors, level__in=("CANT", "HATE"),
        ):
            add_restriction(
                preference.day, preference.hours(), {preference.group_id},
                _("Group: %(group)s") % {"group": ancestors[preference.group_id].short_name},
            )
        for preference in TagTimePreference.objects.filter(
            preferenceset=timetable.preferenceset, tag__groups__in=ancestors, level__in=("CANT", "HATE"),
        ).distinct().select_related("tag").prefetch_related("tag__groups"):
            add_restriction(
                preference.day, preference.hours(), {group.pk for group in preference.tag.groups.all()},
                _("Tag: %(tag)s") % {"tag": preference.tag.name},
            )

    global_unavailable = set()
    if timetable.preferenceset_id is not None:
        global_preferences = list(TeacherTimePreference.objects.filter(
            preferenceset=timetable.preferenceset, teacher=teacher, level__in=("CANT", "HATE"),
        )) + list(TagTimePreference.objects.filter(
            preferenceset=timetable.preferenceset, tag__teachers=teacher, level__in=("CANT", "HATE"),
        ).distinct())
        for preference in global_preferences:
            global_unavailable.update((preference.day, hour) for hour in preference.hours())

    return {
        "slots": dict(slots), "groups": sorted(groups.values(), key=lambda group: group.short_name),
        "provisional": provisional, "missing_groups": missing_groups,
        "global_unavailable": global_unavailable,
    }
