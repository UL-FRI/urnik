"""Teacher/activity time choices and explanatory, read-only group availability."""

import re
from collections import defaultdict

from django.db.models import Q
from django.utils.translation import gettext as _

from timetable.models import (
    Group, GroupTimePreference, TagTimePreference,
    TeacherActivityTimePreference, TeacherTimePreference, WORKHOURS,
)

from .pad_groups import is_pad_group_name


EXERCISE_GROUP_SUFFIX = re.compile(r'_(LV|AV|LAB)(?:_\d+)*$')
COURSE_GROUP_CODE = re.compile(r'\(([^()]*)\)')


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


def _group_ancestors(groups):
    ancestors = dict(groups)
    pending = {group.parent_id for group in groups.values()} - {None} - ancestors.keys()
    while pending:
        parents = list(Group.objects.filter(pk__in=pending))
        ancestors.update((group.pk, group) for group in parents)
        pending = {group.parent_id for group in parents} - {None} - ancestors.keys()
    return ancestors


def _exercise_candidate_groups(timetable, activity, groups):
    """Find potential course groups before exercise assignments are complete."""
    from friprosveta.models import Activity, StudentEnrollment

    subject_id = getattr(activity, 'subject_id', None)
    if subject_id is None:
        subject_id = getattr(getattr(activity, 'activity', None), 'subject_id', None)
    if subject_id is None:
        return groups
    activities = Activity.objects.filter(activityset=timetable.activityset, subject_id=subject_id)

    def linked_groups(queryset):
        return Group.objects.filter(groupset=timetable.groupset).filter(
            Q(activities__in=queryset) | Q(realizations__activity__in=queryset),
        ).distinct()

    # Parallel activities of the same teaching type share the potential group pool.
    for group in linked_groups(activities.filter(type=activity.type)):
        if not is_pad_group_name(group.short_name):
            groups[group.pk] = group
    lecture_groups = {
        group.pk: group for group in linked_groups(activities.filter(type='P'))
        if not is_pad_group_name(group.short_name)
    }

    # Before preparation, imported enrollment can identify cohorts whose groups
    # exist but have not yet been linked to an activity.
    cohort_names = {
        f'{year}_{study}' for year, study in StudentEnrollment.objects.filter(
            groupset=timetable.groupset, subject_id=subject_id,
        ).exclude(study__short_name='PAD').values_list('classyear', 'study__short_name').distinct()
    }
    represented = _group_ancestors(lecture_groups)
    roots = {
        group.pk: group for group in Group.objects.filter(
            groupset=timetable.groupset, parent__isnull=True, short_name__in=cohort_names,
        ) if group.pk not in represented and not is_pad_group_name(group.short_name)
    }
    course_code = activity.subject.code if hasattr(activity, 'subject') else activity.activity.subject.code
    course_children = defaultdict(dict)
    for group in Group.objects.filter(groupset=timetable.groupset, parent_id__in=roots,
                                      short_name__endswith=f'({course_code})'):
        if not is_pad_group_name(group.short_name):
            course_children[group.parent_id][group.pk] = group
    for root_id, root in roots.items():
        lecture_groups.update(course_children[root_id] or {root_id: root})

    # Explicit lecture links can intentionally share a course-specific group.
    # Other courses' branches beneath a common cohort are not inferred.
    pending = {}
    for group in lecture_groups.values():
        allowed_codes = {course_code}
        if marker := COURSE_GROUP_CODE.search(group.short_name):
            allowed_codes.add(marker.group(1))
        pending[group.pk] = allowed_codes
    explicit_ids = set(groups)
    inferred = {}
    visited = set()
    while pending:
        parents = set(pending) - visited
        if not parents:
            break
        parent_codes = {pk: pending[pk] for pk in parents}
        visited.update(parents)
        pending = {}
        for group in Group.objects.filter(groupset=timetable.groupset, parent_id__in=parents):
            if group.pk in visited or is_pad_group_name(group.short_name):
                continue
            marker = COURSE_GROUP_CODE.search(group.short_name)
            allowed_codes = parent_codes[group.parent_id]
            if marker and marker.group(1) not in allowed_codes:
                continue
            kind = EXERCISE_GROUP_SUFFIX.search(group.short_name)
            if kind:
                if kind.group(1) != activity.type:
                    continue
                inferred[group.pk] = group
            else:
                # Course/cohort branches also serve as provisional references
                # when their exercise subdivisions have not been created yet.
                lecture_groups[group.pk] = group
            pending[group.pk] = allowed_codes
    # Prefer leaf subdivisions, without removing explicitly linked choices.
    inferred_parent_ids = {group.parent_id for group in _group_ancestors(inferred).values()}
    groups.update({gid: group for gid, group in inferred.items()
                   if gid in explicit_ids or gid not in inferred_parent_ids})
    represented = _group_ancestors(groups)
    for group in lecture_groups.values():
        if group.pk not in represented:
            groups[group.pk] = group
    return groups


def activity_time_overlay(timetable, activity, teacher):
    """Overlay group time preferences, including potential exercise assignments.

    Candidate groups stay scoped to this course and timetable. Allocation times
    never define hatching, and exercise candidates do not constrain saved choices.
    """
    realizations = list(activity.realizations.all().prefetch_related("groups"))
    actual_groups = {
        group.pk: group for realization in realizations for group in realization.groups.all()
        if not is_pad_group_name(group.short_name)
    }
    groups = {
        group.pk: group for group in activity.groups.all()
        if not is_pad_group_name(group.short_name)
    }
    groups.update(actual_groups)
    missing_groups = any(not any(
        not is_pad_group_name(group.short_name) for group in realization.groups.all()
    ) for realization in realizations)
    provisional = not bool(actual_groups) or missing_groups
    if provisional and activity.type in ('LV', 'AV', 'LAB'):
        groups = _exercise_candidate_groups(timetable, activity, groups)

    ancestors = _group_ancestors(groups)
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
        affected = sorted((group for gid, group in groups.items() if lineages[gid] & source_ids),
                          key=lambda group: (group.short_name, group.pk))
        if affected:
            for hour in hours:
                slots[(day, hour)].append({"groups": [group.short_name for group in affected],
                                           "group_ids": [group.pk for group in affected], "source": source})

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

    ordered_groups = sorted(groups.values(), key=lambda group: (group.short_name, group.pk))
    return {
        "slots": dict(slots), "groups": ordered_groups,
        "group_names": [group.short_name for group in ordered_groups],
        "provisional": provisional, "missing_groups": missing_groups,
        "global_unavailable": global_unavailable,
    }
