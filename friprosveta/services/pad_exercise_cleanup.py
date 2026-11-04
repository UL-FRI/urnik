"""Reconcile PAD realization/group links, as in the subject realization editor."""

from collections import defaultdict
from dataclasses import dataclass, field

from django.db.models import Q

from friprosveta.models import Student, StudentEnrollment
from friprosveta.services.group_assignment_safety import locked_timetable, student_clash_pairs
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.pad_groups import is_pad_group_name
from timetable.models import Activity, ActivityRealization, Allocation, Group, Timetable


@dataclass
class PadCleanupPlan:
    lecture_links: list[tuple[int, int]] = field(default_factory=list)
    exercise_links: list[tuple[int, int]] = field(default_factory=list)
    skipped: list[tuple[str, str]] = field(default_factory=list)
    warnings: list[tuple[str, str]] = field(default_factory=list)
    courses: int = 0
    new_clashes: list = field(default_factory=list)


class PadExerciseCleanup:
    def __init__(self, timetable, *, subjects=(), accept_clashes=False):
        self.timetable = timetable
        self.subjects = set(subjects)
        self.linked_group_ids = set()
        # accept_clashes remains a compatible argument for older callers. PAD
        # lecture overlaps are always allowed so students see their options.

    def run(self, *, apply=False):
        if not apply:
            self._load()
            return self._plan()
        with locked_timetable(self.timetable):
            self._load()
            before = self._state()
            plan = self._plan()
            self._load()
            if self._state() != before:
                raise ValueError("PAD exercise assignments changed during planning; rolled back.")
            for rid, gid in plan.lecture_links:
                ActivityRealization.groups.through.objects.get_or_create(
                    activityrealization_id=rid, group_id=gid,
                )
            for rid, gid in plan.exercise_links:
                ActivityRealization.groups.through.objects.filter(
                    activityrealization_id=rid, group_id=gid,
                ).delete()
            self._load()
            expected = dict(before)
            expected["links"] = tuple(sorted(
                (set(before["links"]) | set(plan.lecture_links)) - set(plan.exercise_links)
            ))
            if self._state() != expected:
                raise ValueError("PAD cleanup changed unexpected timetable data; rolled back.")
            return plan

    def _load(self):
        tt = Timetable.objects.get(pk=self.timetable.pk)
        self.timetable = tt
        if tt.activityset_id is None or tt.groupset_id is None:
            raise ValueError("Timetable needs an activity set and a group set.")
        if Timetable.objects.filter(activityset=tt.activityset).exclude(pk=tt.pk).filter(
                own_allocations__isnull=False).exists():
            raise ValueError("This activity set is shared with another scheduled timetable.")

        self.subject_codes = dict(Activity.objects.filter(
            activityset=tt.activityset, activity__subject__isnull=False
        ).values_list("activity__subject_id", "activity__subject__code"))
        if self.subjects - set(self.subject_codes.values()):
            raise ValueError("Courses not in this timetable: {}".format(
                ", ".join(sorted(self.subjects - set(self.subject_codes.values())))))
        self.scoped_subjects = {sid for sid, code in self.subject_codes.items()
                                if not self.subjects or code in self.subjects}
        self.allocations = list(Allocation.objects.filter(
            timetable=tt, activityRealization__activity__activityset=tt.activityset,
            activityRealization__activity__activity__subject_id__in=self.scoped_subjects,
            activityRealization__activity__type__in=("P", "LV", "AV", "LAB"),
        ).values_list("pk", "activityRealization_id", "activityRealization__activity__activity__subject_id",
                      "activityRealization__activity__type", "day", "start", "classroom_id", "classroom__capacity"))
        self.exercise_subjects = dict(ActivityRealization.objects.filter(
            activity__activityset=tt.activityset,
            activity__activity__subject_id__in=self.scoped_subjects,
            activity__type__in=("LV", "AV", "LAB"),
        ).values_list("pk", "activity__activity__subject_id"))
        self.lecture_subjects = dict(ActivityRealization.objects.filter(
            activity__activityset=tt.activityset,
            activity__activity__subject_id__in=self.scoped_subjects,
            activity__type="P",
        ).values_list("pk", "activity__activity__subject_id"))
        rids = set(self.lecture_subjects) | set(self.exercise_subjects)
        self.realizations = dict(ActivityRealization.objects.filter(pk__in=rids).values_list(
            "pk", "activity_id"))
        self.links = set(ActivityRealization.groups.through.objects.filter(
            activityrealization_id__in=rids,
        ).values_list("activityrealization_id", "group_id"))
        # Keep detached foreign groups in the post-apply verification scope.
        self.linked_group_ids.update(gid for _rid, gid in self.links)
        self.groups = {row[0]: row[1:] for row in Group.objects.filter(
            Q(groupset=tt.groupset) | Q(pk__in=self.linked_group_ids),
        ).values_list("pk", "short_name", "parent_id", "size", "groupset_id")}
        self.members = defaultdict(set)
        for gid, sid in Student.groups.through.objects.filter(
            group_id__in=self.groups,
        ).values_list("group_id", "student_id"):
            self.members[gid].add(sid)
        self.pad_enrolled = defaultdict(set)
        for subject_id, student_id in StudentEnrollment.objects.filter(
            groupset=tt.groupset, study__short_name="PAD", subject_id__in=self.scoped_subjects,
        ).values_list("subject_id", "student_id"):
            self.pad_enrolled[subject_id].add(student_id)
        self.pad_exercise_follows = {
            (rid, sid) for rid, sid in Student.follows.through.objects.filter(
                activityrealization_id__in=self.exercise_subjects,
            ).values_list("activityrealization_id", "student_id")
            if sid in self.pad_enrolled.get(self.exercise_subjects[rid], ())
        }
        self.other_enrolled = set(StudentEnrollment.objects.filter(
            groupset=tt.groupset, subject_id__in=self.scoped_subjects,
        ).values_list("subject_id", "student_id"))
        self.foreign = set(Allocation.objects.filter(
            activityRealization_id__in=rids,
        ).exclude(timetable=tt).values_list("activityRealization_id", flat=True))
        self.lecture_group_links = set(Activity.groups.through.objects.filter(
            activity_id__in=self.realizations.values(), group_id__in=self.groups,
        ).values_list("activity_id", "group_id"))

    def _state(self):
        return {
            "allocations": tuple(sorted(self.allocations)),
            "realizations": tuple(sorted(self.realizations.items())),
            "exercise_subjects": tuple(sorted(self.exercise_subjects.items())),
            "lecture_subjects": tuple(sorted(self.lecture_subjects.items())),
            "activity_groups": tuple(sorted(self.lecture_group_links)),
            "links": tuple(sorted(self.links)),
            "memberships": tuple(sorted((gid, sid) for gid, ids in self.members.items() for sid in ids)),
            "groups": tuple(sorted(self.groups.items())),
            "sizes": tuple(sorted((gid, group[2]) for gid, group in self.groups.items())),
            "enrollments": tuple(sorted((sid, tuple(sorted(ids))) for sid, ids in self.pad_enrolled.items())),
            "pad_exercise_follows": tuple(sorted(self.pad_exercise_follows)),
            "other_enrollments": tuple(sorted(self.other_enrolled)),
            "foreign": tuple(sorted(self.foreign)),
        }

    def _plan(self):
        plan = PadCleanupPlan()
        by_subject = defaultdict(lambda: {"exercise": set(), "lecture": set()})
        for rid, subject_id in self.lecture_subjects.items():
            by_subject[subject_id]["lecture"].add(rid)
        for rid, subject_id in self.exercise_subjects.items():
            by_subject[subject_id]["exercise"].add(rid)
        followed_subjects = {self.exercise_subjects[rid] for rid, _sid in self.pad_exercise_follows}

        for subject_id, schedules in sorted(by_subject.items()):
            code = self.subject_codes[subject_id]
            pad_exercise = sorted((rid, gid) for rid, gid in self.links
                                  if rid in schedules["exercise"] and gid in self.groups
                                  and is_pad_group_name(self.groups[gid][0]))
            parent_ids = [gid for gid, (name, _parent, _size, groupset) in self.groups.items()
                          if name == f"{code}_PAD" and groupset == self.timetable.groupset_id]
            # PAD groups attend lectures, never exercises. Enrollment mismatches,
            # group hierarchy and activity-level catalogs do not change that rule.
            removals = [(rid, gid) for rid, gid in pad_exercise if rid not in self.foreign]
            additions = [(rid, gid) for rid in sorted(schedules["lecture"]) for gid in sorted(parent_ids)
                         if rid not in self.foreign and (rid, gid) not in self.links]
            plan.exercise_links.extend(removals)
            plan.lecture_links.extend(additions)
            if removals or additions:
                plan.courses += 1
            if any(rid in self.foreign for rid, _gid in pad_exercise) or any(
                    rid in self.foreign and (rid, gid) not in self.links
                    for rid in schedules["lecture"] for gid in parent_ids):
                plan.skipped.append((code, "realization is allocated in another timetable"))
            if not parent_ids and (pad_exercise or self.pad_enrolled[subject_id]):
                plan.warnings.append((code, "no course PAD group to attach to lectures"))
            if not schedules["lecture"] and (parent_ids or pad_exercise or self.pad_enrolled[subject_id]):
                plan.warnings.append((code, "no lecture realizations to receive the course PAD group"))
            if subject_id in followed_subjects:
                plan.warnings.append((code, "explicit PAD exercise follows remain unchanged; review them individually"))
            parent_members = set().union(*(self.members[gid] for gid in parent_ids))
            if parent_ids and self.pad_enrolled[subject_id] - parent_members:
                plan.warnings.append((code, "PAD-enrolled students missing from the lecture PAD group remain unchanged; run prepare_lecture_memberships"))
        self._report_lecture_clashes(plan)
        return plan

    def _report_lecture_clashes(self, plan):
        if not plan.lecture_links:
            return
        world = LateExerciseGroupAssigner(self.timetable)
        world._load()
        before = student_clash_pairs(world.allocations, world.attendance)
        links = {(rid, gid) for rid, gids in world.realization_groups.items() for gid in gids}
        links.difference_update(plan.exercise_links)
        attendance = defaultdict(set)
        for alloc in world.allocations.values():
            rid = alloc['realization']
            members = set(world.followers_by_realization[rid])
            for gid in world.realization_groups[rid]:
                if (rid, gid) in links:
                    members.update(world.members[gid] - world.followers)
            for sid in members:
                attendance[sid].add(alloc['id'])
        for rid, gid in plan.lecture_links:
            proposed = {aid for aid, alloc in world.allocations.items() if alloc['realization'] == rid}
            for sid in world.members[gid] - world.followers:
                attendance[sid].update(proposed)
        pairs = student_clash_pairs(world.allocations, attendance)
        plan.new_clashes = [dict(student=sid, first=first, second=second, minutes=pairs[(sid, first, second)])
                            for sid, first, second in sorted(pairs.keys() - before.keys())]
        plan.courses = len({self.lecture_subjects[rid] for rid, _gid in plan.lecture_links}
                           | {self.exercise_subjects[rid] for rid, _gid in plan.exercise_links})
