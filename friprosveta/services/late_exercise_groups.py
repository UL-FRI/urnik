"""Attach late-arriving exercise groups to existing scheduled realizations.

This deliberately changes only realization/group links. It neither creates
allocations nor alters group membership, so shared exercise groups keep their
assignments in every other subject.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from django.utils.translation import gettext as _

from ortools.sat.python import cp_model

from friprosveta.models import Student, StudentEnrollment
from friprosveta.services.group_assignment_safety import (
    EffectiveSectionCapacity, GroupAssignmentAvailability, assignment_signature,
    attendance_overlap, foreign_realization_allocations, locked_timetable,
    optional_tutoring_realizations, student_clash_pairs,
)
from friprosveta.services.pad_groups import is_pad_group_name
from timetable.models import Activity, ActivityRealization, Allocation, Group, Timetable


@dataclass
class LateGroupResult:
    missing: list[tuple[int, int]] = field(default_factory=list)
    placements: list[tuple[int, int, int | None]] = field(default_factory=list)
    skipped: list[tuple[int, int, str]] = field(default_factory=list)
    restored_students: int = 0
    newly_affected_students: int = 0
    new_clashes: list = field(default_factory=list)
    missing_with_members: int = 0
    unscheduled_exercise_groups: int = 0
    students_without_exercise_group: int = 0
    missing_group_memberships: int = 0
    excluded_pad_groups: int = 0
    occupied_invalid_size_groups: list[tuple[int, int, int, int | None]] = field(default_factory=list)
    coverage_statuses: Counter = field(default_factory=Counter)
    refinement_statuses: Counter = field(default_factory=Counter)
    fallback_to_coverage: int = 0
    solver_statuses: Counter = field(default_factory=Counter)


class LateExerciseGroupAssigner:
    def __init__(self, timetable, *, time_limit=5, same_cohort_only=False, only_clash_free=True, accept_clashes=False):
        self.timetable = timetable
        self.time_limit = time_limit
        self.same_cohort_only = same_cohort_only
        self.only_clash_free = only_clash_free and not accept_clashes
        self.accept_clashes = accept_clashes

    def run(self, *, apply=False):
        if apply:
            with locked_timetable(self.timetable):
                result = self._plan()
                if result.new_clashes and not self.accept_clashes:
                    raise ValueError(_('New student clashes require explicit --accept-clashes.'))
                expected = self._signature()
                self._load()
                if self._signature() != self._original_signature:
                    raise ValueError(_("Timetable data changed during planning; rolled back."))
                self._apply(result)
                self._load()
                if self._signature() != expected:
                    raise ValueError(_("Attendance or constraints changed during apply; rolled back."))
                self._validate_applied_plan(result)
                return result
        return self._plan()

    @staticmethod
    def _overlap(a, b):
        return attendance_overlap(a, b)

    @staticmethod
    def _cohort(group):
        return tuple(group["short_name"].split("_")[:2])

    def _load(self):
        tt = Timetable.objects.get(pk=self.timetable.pk)
        self.timetable = tt
        if tt.activityset_id is None or tt.groupset_id is None:
            raise ValueError(_("Timetable must have an activity set and group set."))
        if Timetable.objects.filter(
            groupset=tt.groupset, activityset=tt.activityset
        ).exclude(pk=tt.pk).filter(own_allocations__isnull=False).exists():
            raise ValueError(_("This timetable shares its activity and group sets with another scheduled timetable."))

        self.activities = dict(Activity.objects.filter(
            activityset=tt.activityset, type__in=("LV", "AV", "LAB")
        ).values_list("pk", "type"))
        self.subject_by_activity = dict(Activity.objects.filter(
            pk__in=self.activities
        ).values_list("pk", "activity__subject_id"))
        activities_by_subject = defaultdict(set)
        for aid, sid in self.subject_by_activity.items():
            if sid is not None:
                activities_by_subject[sid].add(aid)
        self.groups = dict(
            (row["id"], row) for row in Group.objects.filter(groupset=tt.groupset).values(
                "id", "short_name", "size", "parent_id"
            )
        )
        self.activity_groups = defaultdict(set)
        for aid, gid in Activity.groups.through.objects.filter(
            activity_id__in=self.activities, group_id__in=self.groups
        ).values_list("activity_id", "group_id"):
            self.activity_groups[aid].add(gid)
        self.realizations = defaultdict(set)
        self.realization_activity = {}
        for rid, aid in ActivityRealization.objects.filter(
            activity_id__in=self.activities
        ).values_list("pk", "activity_id"):
            self.realizations[aid].add(rid)
            self.realization_activity[rid] = aid
        self.foreign_allocations = foreign_realization_allocations(
            tt, self.realization_activity
        )
        self.foreign_realization_ids = {rid for _pk, rid, *_other in self.foreign_allocations}
        self.allocated_realizations = set(Allocation.objects.filter(
            activityRealization_id__in=self.realization_activity
        ).values_list("activityRealization_id", flat=True))
        respected = set(tt.respects.values_list("pk", flat=True))
        self.timetable_scope = (
            tt.activityset_id, tt.groupset_id, tt.preferenceset_id,
            tuple(sorted(respected)),
        )
        self.allocations = {}
        self.scheduled = defaultdict(dict)
        self.multiple_allocations = defaultdict(set)
        self.attendance = defaultdict(set)
        allocation_rows = list(Allocation.objects.filter(
            timetable_id__in=[tt.pk, *respected]
        ).values(
            "pk", "timetable_id", "day", "start", "classroom_id", "classroom__capacity",
            "activityRealization_id", "activityRealization__activity_id",
             "activityRealization__activity__duration", "activityRealization__activity__type",
             "activityRealization__intended_size",
        ))
        optional_tutoring = optional_tutoring_realizations(row['activityRealization_id'] for row in allocation_rows)
        self.resource_capacity = EffectiveSectionCapacity(
            {row["activityRealization__activity_id"] for row in allocation_rows},
            {row["classroom_id"] for row in allocation_rows if row["classroom_id"] is not None},
        )
        for row in allocation_rows:
            hour, minute = map(int, row["start"].split(":"))
            start = 60 * hour + minute
            allocation = {
                "id": row["pk"], "timetable": row["timetable_id"],
                "day": row["day"], "start": start,
                "end": start + 60 * row["activityRealization__activity__duration"],
                "realization": row["activityRealization_id"],
                "activity": row["activityRealization__activity_id"],
                "type": row["activityRealization__activity__type"],
                'optional_exercise_tutoring': row['activityRealization_id'] in optional_tutoring,
                "classroom": row["classroom_id"],
                "seat_capacity": row["classroom__capacity"],
                "intended_size": row['activityRealization__intended_size'],
                "capacity": self.resource_capacity.capacity(
                    row["activityRealization__activity_id"], row["classroom_id"],
                    row["classroom__capacity"],
                ),
            }
            if allocation['type'] in ('LV', 'AV', 'LAB') and allocation['capacity'] is not None and allocation['intended_size'] > 0:
                allocation['capacity'] = min(allocation['capacity'], allocation['intended_size'])
            self.allocations[row["pk"]] = allocation
            if row["timetable_id"] == tt.pk and allocation["activity"] in self.activities:
                if allocation["realization"] in self.scheduled[allocation["activity"]]:
                    self.multiple_allocations[allocation["activity"]].add(allocation["realization"])
                self.scheduled[allocation["activity"]][allocation["realization"]] = allocation
        self.realization_groups = defaultdict(set)
        scoped_rids = set(self.realization_activity) | {
            a["realization"] for a in self.allocations.values()
        }
        for rid, gid in ActivityRealization.groups.through.objects.filter(
            activityrealization_id__in=scoped_rids
        ).values_list("activityrealization_id", "group_id"):
            self.realization_groups[rid].add(gid)
        all_group_ids = set(self.groups) | {
            gid for gids in self.realization_groups.values() for gid in gids
        }
        self.group_details = {
            row["id"]: row for row in Group.objects.filter(pk__in=all_group_ids).values(
                "id", "short_name", "size", "parent_id", "groupset_id"
            )
        }
        self.members = defaultdict(set)
        for gid, sid in Student.groups.through.objects.filter(
            group_id__in=all_group_ids
        ).values_list("group_id", "student_id"):
            self.members[gid].add(sid)
        follows = defaultdict(set)
        self.follow_links = set()
        for sid, rid in Student.follows.through.objects.values_list(
            "student_id", "activityrealization_id"
        ):
            follows[rid].add(sid)
            self.follow_links.add((sid, rid))
        self.followers_by_realization = follows
        followers = set().union(*follows.values()) if follows else set()
        for allocation in self.allocations.values():
            for sid in follows[allocation["realization"]]:
                self.attendance[sid].add(allocation["id"])
            for gid in self.realization_groups[allocation["realization"]]:
                for sid in self.members[gid] - followers:
                    self.attendance[sid].add(allocation["id"])
        self.followers = followers
        self.availability = GroupAssignmentAvailability(
            tt, all_group_ids,
            (
                dict(a, groups=self.realization_groups[a["realization"]])
                for a in self.allocations.values() if a["timetable"] in respected
            ),
        )
        self.enrolled = set(StudentEnrollment.objects.filter(
            groupset=tt.groupset
        ).values_list("student_id", "subject_id"))
        self.pad_enrolled = set(StudentEnrollment.objects.filter(
            groupset=tt.groupset, study__short_name="PAD"
        ).values_list("student_id", "subject_id"))
        exercise_members = defaultdict(set)
        for aid in self.activities:
            linked_groups = self.activity_groups[aid] | {
                gid for rid in self.realizations[aid] for gid in self.realization_groups[rid]
            }
            for gid in linked_groups:
                if not is_pad_group_name(self.group_details[gid]['short_name']):
                    exercise_members[aid].update(self.members[gid])
        self.uncovered_enrollments = set()
        for sid, subject_id in set(StudentEnrollment.objects.filter(
            groupset=tt.groupset
        ).exclude(study__short_name="PAD").values_list("student_id", "subject_id")):
            if sid in followers:
                continue
            for aid in activities_by_subject[subject_id]:
                if sid not in exercise_members[aid]:
                    self.uncovered_enrollments.add((sid, aid))

    def _signature(self):
        return (
            assignment_signature(
                allocations=self.allocations, group_details=self.group_details,
                realization_groups=self.realization_groups, members=self.members,
                enrollments=self.enrolled, follows=self.follow_links,
                activity_groups=self.activity_groups, availability=self.availability,
            ),
            self.timetable_scope,
            tuple(sorted(self.activities.items())),
            tuple(sorted(self.subject_by_activity.items())),
            tuple(sorted(self.realization_activity.items())),
            tuple(sorted(self.allocated_realizations)),
            self.foreign_allocations,
            self.resource_capacity.signature,
            tuple(sorted(self.pad_enrolled)),
        )

    def _candidate_realizations(self, activity_id, gid):
        group = self.groups[gid]
        cohort = self._cohort(group)
        compatible = []
        for rid, allocation in self.scheduled[activity_id].items():
            if rid in self.foreign_realization_ids:
                continue
            if rid in self.multiple_allocations[activity_id]:
                continue
            if allocation["capacity"] is None:
                continue
            if not self.availability.permits(gid, allocation):
                continue
            assigned = self.realization_groups[rid]
            if self.same_cohort_only and assigned and not any(
                self._cohort(self.group_details[other]) == cohort for other in assigned
            ):
                continue
            compatible.append(rid)
        return compatible

    @staticmethod
    def _secondary_score(solver, options):
        return sum(cost for var, cost in options if solver.Value(var))

    def _solve_activity(self, aid, result):
        scheduled = self.scheduled[aid]
        if not scheduled:
            result.unscheduled_exercise_groups += sum(
                ((self.groups[gid]["size"] or 0) > 0 or bool(self.members[gid]))
                and not is_pad_group_name(self.groups[gid]["short_name"])
                and not self.groups[gid]["short_name"].startswith("EX")
                for gid in self.activity_groups[aid]
            )
            return
        # Only assignments absent from every scheduled cycle are repairable.
        missing = []
        for gid in sorted(self.activity_groups[aid]):
            group = self.groups[gid]
            if group["short_name"].startswith("EX") or is_pad_group_name(group["short_name"]):
                continue
            sources = [rid for rid in self.realizations[aid] if gid in self.realization_groups[rid]]
            if any(rid in scheduled for rid in sources):
                continue
            if (group["size"] or 0) <= 0 and not self.members[gid]:
                continue
            result.missing.append((aid, gid))
            result.missing_with_members += bool(self.members[gid])
            if (group["size"] or 0) <= 0:
                result.skipped.append((aid, gid, _("occupied group has no positive declared size")))
                continue
            if any(rid in self.foreign_realization_ids for rid in sources):
                result.skipped.append((aid, gid, _("realization is allocated in another timetable")))
                continue
            if len(sources) > 1:
                result.skipped.append((aid, gid, _("ambiguous: assigned to multiple unallocated realizations")))
                continue
            subject_id = self.subject_by_activity.get(aid)
            if any((sid, subject_id) in self.pad_enrolled for sid in self.members[gid]):
                result.skipped.append((aid, gid, _("group contains PAD students who do not attend exercises")))
                continue
            if subject_id is None or any(
                (sid, subject_id) not in self.enrolled for sid in self.members[gid]
            ):
                result.skipped.append((aid, gid, _("group contains students not enrolled in activity subject")))
                continue
            if any(sid not in self.followers and any(
                self.allocations[alloc_id]["activity"] == aid
                for alloc_id in self.attendance[sid]
            ) for sid in self.members[gid]):
                result.skipped.append((aid, gid, _("student already attends another section of this activity")))
                continue
            candidates = self._candidate_realizations(aid, gid)
            if self.only_clash_free:
                candidates = [
                    rid for rid in candidates
                    if not any(
                        self._overlap(scheduled[rid], self.allocations[alloc_id])
                        for sid in self.members[gid] - self.followers
                        for alloc_id in self.attendance[sid]
                    )
                ]
            if not candidates:
                result.skipped.append((aid, gid, _("no compatible clash-free section") if self.only_clash_free else _("no compatible allocated exercise realization")))
                continue
            missing.append((gid, sources[0] if sources else None, candidates))
        if not missing:
            return

        model = cp_model.CpModel()
        choices = {}
        for gid, _source, candidates in missing:
            vars_for_group = []
            for rid in candidates:
                choices[(gid, rid)] = model.NewBoolVar(f"group_{gid}_realization_{rid}")
                vars_for_group.append(choices[(gid, rid)])
            model.Add(sum(vars_for_group) <= 1)
        if self.same_cohort_only:
            for rid in scheduled:
                if self.realization_groups[rid]:
                    continue
                cohort_vars = {}
                for gid, _source, candidates in missing:
                    if rid not in candidates:
                        continue
                    cohort = self._cohort(self.groups[gid])
                    if cohort not in cohort_vars:
                        cohort_vars[cohort] = model.NewBoolVar(
                            f"realization_{rid}_cohort_{len(cohort_vars)}"
                        )
                    model.Add(choices[(gid, rid)] <= cohort_vars[cohort])
                if cohort_vars:
                    model.Add(sum(cohort_vars.values()) <= 1)
        for rid, allocation in scheduled.items():
            if allocation["capacity"] is None:
                continue
            existing = sum(max(self.group_details[g]["size"] or 0, len(self.members[g]))
                           for g in self.realization_groups[rid])
            already_counted = set().union(*(
                self.members[g] for g in self.realization_groups[rid]
            ))
            existing += len(self.followers_by_realization[rid] - already_counted)
            model.Add(existing + sum(
                max(self.groups[gid]["size"], len(self.members[gid])) * choices[(gid, rid)]
                for gid, _source, _candidates in missing if (gid, rid) in choices
            ) <= max(existing, allocation["capacity"]))
        by_student = defaultdict(list)
        for gid, _source, candidates in missing:
            for sid in self.members[gid] - self.followers:
                by_student[sid].extend(choices[(gid, rid)] for rid in candidates)
        for vars_for_student in by_student.values():
            if len(vars_for_student) > 1:
                model.Add(sum(vars_for_student) <= 1)
        coverage_terms = []
        options = []
        minute_upper_bound = 0
        for gid, _source, candidates in missing:
            members = self.members[gid] - self.followers
            group_minutes = []
            for rid in candidates:
                placement = scheduled[rid]
                minutes = sum(
                    self._overlap(placement, self.allocations[alloc_id])
                    for sid in members for alloc_id in self.attendance[sid]
                )
                affected = sum(any(
                    self._overlap(placement, self.allocations[alloc_id])
                    for alloc_id in self.attendance[sid]
                ) for sid in members)
                # Coverage dominates overlap cost, which dominates empty-group placement.
                same_cohort = any(
                    self._cohort(self.group_details[other]) == self._cohort(self.groups[gid])
                    for other in self.realization_groups[rid]
                )
                coverage_terms.append(
                    (len(members) * (len(missing) + 1) + 1) * choices[(gid, rid)]
                )
                options.append((choices[(gid, rid)], affected, minutes, same_cohort))
                group_minutes.append(minutes)
            minute_upper_bound += max(group_minutes)
        coverage = sum(coverage_terms)
        model.Maximize(coverage)
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = self.time_limit
        solver.parameters.num_search_workers = 4
        status = solver.Solve(model)
        result.coverage_statuses[solver.StatusName(status)] += 1
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            result.solver_statuses[solver.StatusName(status)] += 1
            for gid, _source, _candidates in missing:
                result.skipped.append((aid, gid, _("optimizer could not find a feasible assignment")))
            return
        model.Add(coverage == solver.Value(coverage))
        # Each affected student dominates every possible minute and cohort bonus.
        # Each minute dominates all same-cohort bonuses in this activity.
        minute_weight = len(missing) + 1
        affected_weight = minute_upper_bound * minute_weight + len(missing) + 1
        secondary_options = [
            (var, affected * affected_weight + minutes * minute_weight - int(same_cohort))
            for var, affected, minutes, same_cohort in options
        ]
        coverage_score = self._secondary_score(solver, secondary_options)
        secondary_objective = sum(cost * var for var, cost in secondary_options)
        for var in choices.values():
            model.AddHint(var, solver.Value(var))
        model.Add(secondary_objective <= coverage_score)
        model.Minimize(secondary_objective)
        refined = cp_model.CpSolver()
        refined.parameters.max_time_in_seconds = self.time_limit
        refined.parameters.num_search_workers = 4
        refined_status = refined.Solve(model)
        result.refinement_statuses[refined.StatusName(refined_status)] += 1
        if (refined_status in (cp_model.OPTIMAL, cp_model.FEASIBLE)
            and self._secondary_score(refined, secondary_options) <= coverage_score):
            selected_solver = refined
        else:
            selected_solver = solver
            result.fallback_to_coverage += 1
        overall_status = (
            "OPTIMAL" if (status == cp_model.OPTIMAL
                          and refined_status == cp_model.OPTIMAL
                          and selected_solver is refined)
            else "FEASIBLE"
        )
        result.solver_statuses[overall_status] += 1
        chosen_groups = {
            gid for gid, _source, candidates in missing
            if any(selected_solver.Value(choices[(gid, rid)]) for rid in candidates)
        }
        for gid, source, candidates in missing:
            selected = next((rid for rid in candidates if selected_solver.Value(choices[(gid, rid)])), None)
            if selected is None:
                duplicate = any(
                    (self.members[gid] & self.members[other]) - self.followers
                    for other in chosen_groups - {gid}
                )
                reason = (
                    _("duplicate group membership: another group scheduled for the same student")
                    if duplicate else _("no remaining section capacity")
                )
                result.skipped.append((aid, gid, reason))
                continue
            result.placements.append((gid, selected, source))
            if source is not None:
                self.realization_groups[source].remove(gid)
            self.realization_groups[selected].add(gid)
            for sid in self.members[gid] - self.followers:
                self.attendance[sid].add(scheduled[selected]["id"])

    def _plan(self):
        self._load()
        self._original_signature = self._signature()
        before_affected = self._affected()
        before_attendance = {
            sid: set(ids) for sid, ids in self.attendance.items()
        }
        self._before_affected = before_affected
        self._before_attendance = before_attendance
        self._before_pairs = student_clash_pairs(self.allocations, self.attendance)
        self._original_loads = {
            rid: self._realization_loads(rid)
            for allocations in self.scheduled.values() for rid in allocations
        }
        result = LateGroupResult()
        for aid in sorted(self.activities):
            for gid in sorted(self.activity_groups[aid]):
                group = self.groups[gid]
                if (is_pad_group_name(group["short_name"])
                    and ((group["size"] or 0) > 0 or self.members[gid])
                    and not any(gid in self.realization_groups[rid] for rid in self.scheduled[aid])):
                    result.excluded_pad_groups += 1
                if (group["size"] or 0) > 0 or not self.members[gid] or (
                    group["short_name"].startswith("EX") or is_pad_group_name(group["short_name"])
                ):
                    continue
                if not any(
                    gid in self.realization_groups[rid]
                    for rid in self.scheduled[aid]
                ):
                    result.occupied_invalid_size_groups.append(
                        (aid, gid, len(self.members[gid]), group["size"])
                    )
        result.students_without_exercise_group = len({
            sid for sid, _aid in self.uncovered_enrollments
        })
        result.missing_group_memberships = len(self.uncovered_enrollments)
        for aid in sorted(self.activities):
            self._solve_activity(aid, result)
        after_affected = self._affected()
        result.newly_affected_students = len(after_affected - before_affected)
        pairs = student_clash_pairs(self.allocations, self.attendance)
        result.new_clashes = [dict(student=sid, first=first, second=second, minutes=pairs[(sid, first, second)])
                              for sid, first, second in sorted(pairs.keys() - self._before_pairs.keys())]
        if self.only_clash_free and result.new_clashes:
            raise ValueError(_("Clash-free placement would introduce student clashes; no groups were changed."))
        result.restored_students = len({
            sid for sid, ids in self.attendance.items()
            if ids - before_attendance.get(sid, set())
        })
        self._validate_applied_plan(result)
        return result

    def _realization_loads(self, rid):
        groups = self.realization_groups[rid]
        members = set().union(*(self.members[gid] for gid in groups))
        followers = self.followers_by_realization[rid]
        planned = sum(max(self.group_details[gid]["size"] or 0, len(self.members[gid]))
                      for gid in groups)
        return planned + len(followers - members), len((members - self.followers) | followers)

    def _validate_applied_plan(self, result):
        pairs = student_clash_pairs(self.allocations, self.attendance)
        new_pairs = pairs.keys() - self._before_pairs.keys()
        if new_pairs != {(row['student'], row['first'], row['second']) for row in result.new_clashes} or (
                self.only_clash_free and new_pairs):
            raise ValueError(_('Unexpected student clash pairs during assignment; rolled back.'))
        for gid, rid, old_rid in result.placements:
            if gid not in self.realization_groups[rid] or (
                old_rid is not None and gid in self.realization_groups[old_rid]
            ):
                raise ValueError(_("Late group assignment changed during apply; rolled back."))
            activity_id = self.realization_activity[rid]
            subject_id = self.subject_by_activity[activity_id]
            if any((sid, subject_id) not in self.enrolled for sid in self.members[gid]):
                raise ValueError(_("Group now contains students not enrolled in the subject; rolled back."))
            if not self.availability.permits(gid, self.scheduled[activity_id][rid]):
                raise ValueError(_("Group became unavailable at its assigned time; rolled back."))
        for rid in {rid for _gid, rid, _source in result.placements}:
            activity_id = self.realization_activity[rid]
            room_capacity = self.scheduled[activity_id][rid]["capacity"]
            if room_capacity is None:
                raise ValueError(_("Assigned exercise has no room; rolled back."))
            previous_planned, previous_actual = self._original_loads[rid]
            planned, actual = self._realization_loads(rid)
            if (planned > max(previous_planned, room_capacity)
                or actual > max(previous_actual, room_capacity)):
                raise ValueError(_("Assigned exercise exceeded room capacity; rolled back."))
        gained = sum(bool(ids - self._before_attendance.get(sid, set()))
                     for sid, ids in self.attendance.items())
        if (gained != result.restored_students
            or len(self._affected() - self._before_affected) != result.newly_affected_students):
            raise ValueError(_("Student timetable changed during apply; rolled back."))

    def _affected(self):
        affected = set()
        for sid, ids in self.attendance.items():
            ordered = sorted(ids)
            if any(
                self._overlap(self.allocations[a], self.allocations[b])
                for index, a in enumerate(ordered)
                for b in ordered[index + 1:]
            ):
                affected.add(sid)
        return affected

    def _apply(self, result):
        for gid, rid, old_rid in result.placements:
            if old_rid is not None:
                ActivityRealization.objects.get(pk=old_rid).groups.remove(gid)
            ActivityRealization.objects.get(pk=rid).groups.add(gid)
