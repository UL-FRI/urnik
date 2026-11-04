"""Improve exercise attendance without changing any allocation placements.

Shared groups are moved as whole units between realizations of one activity.
Students are moved individually only between groups exclusive to one realization;
otherwise changing their group would also change attendance in other subjects.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from django.utils.translation import gettext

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
class RedistributionResult:
    before: tuple[int, int, int]
    after: tuple[int, int, int]
    group_moves: list[tuple[int, int, int]] = field(default_factory=list)
    student_moves: list[tuple[int, int, int]] = field(default_factory=list)
    pools_considered: int = 0
    pools_improved: int = 0
    resolved_students: int = 0
    newly_affected_students: int = 0
    new_clashes: list = field(default_factory=list)
    status_counts: Counter = field(default_factory=Counter)


class StudentRedistributor:
    def __init__(self, timetable, *, time_limit=3, max_extra_students=2, allow_new_clashes=False, passes=2):
        self.timetable = timetable
        self.time_limit = time_limit
        self.max_extra_students = max_extra_students
        self.allow_new_clashes = allow_new_clashes
        self.passes = passes

    def run(self, *, apply=False):
        if apply:
            with locked_timetable(self.timetable):
                result = self._plan()
                expected = self._signature()
                self._load()
                if self._signature() != self._original_signature:
                    raise ValueError(gettext("Timetable data changed during planning; rolled back."))
                self._apply(result)
                self._load()
                if self._signature() != expected or self._metrics() != result.after:
                    raise ValueError(gettext("Attendance or constraints changed during apply; rolled back."))
                self._validate_applied_plan(result)
                return result
        return self._plan()

    @staticmethod
    def _overlap_minutes(a, b):
        return attendance_overlap(a, b)

    def _load(self):
        tt = Timetable.objects.get(pk=self.timetable.pk)
        self.timetable = tt
        if tt.activityset_id is None or tt.groupset_id is None:
            raise ValueError(gettext("Timetable must have an activity set and group set."))
        respected = set(tt.respects.values_list("pk", flat=True))
        self.timetable_scope = (
            tt.activityset_id, tt.groupset_id, tt.preferenceset_id,
            tuple(sorted(respected)),
        )
        if Timetable.objects.filter(
            groupset=tt.groupset, activityset=tt.activityset
        ).exclude(pk=tt.pk).filter(own_allocations__isnull=False).exists():
            raise ValueError(gettext("This timetable shares its activity and group sets with another scheduled timetable."))
        allocation_rows = list(Allocation.objects.filter(
            timetable_id__in=[tt.pk, *respected]
        ).values(
            "pk", "timetable_id", "day", "start", "classroom_id",
            "classroom__capacity", "activityRealization_id",
            "activityRealization__activity_id", "activityRealization__activity__duration",
            "activityRealization__activity__type",
            "activityRealization__intended_size",
            "activityRealization__activity__activity__subject_id",
            "activityRealization__activity__activity__subject__code",
        ))
        optional_tutoring = optional_tutoring_realizations(row['activityRealization_id'] for row in allocation_rows)
        self.resource_capacity = EffectiveSectionCapacity(
            {row["activityRealization__activity_id"] for row in allocation_rows},
            {row["classroom_id"] for row in allocation_rows if row["classroom_id"] is not None},
        )
        self.allocations = {}
        self.by_realization = defaultdict(set)
        self.by_activity = defaultdict(list)
        for row in allocation_rows:
            hour, minute = map(int, row["start"].split(":"))
            start = 60 * hour + minute
            a = {
                "id": row["pk"], "timetable": row["timetable_id"],
                "day": row["day"], "start": start,
                "end": start + 60 * row["activityRealization__activity__duration"],
                "realization": row["activityRealization_id"],
                "activity": row["activityRealization__activity_id"],
                "subject": row["activityRealization__activity__activity__subject_id"],
                "code": row["activityRealization__activity__activity__subject__code"],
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
            if a['type'] in ('LV', 'AV', 'LAB') and a['capacity'] is not None and a['intended_size'] > 0:
                a['capacity'] = min(a['capacity'], a['intended_size'])
            self.allocations[a["id"]] = a
            self.by_realization[a["realization"]].add(a["id"])
            if a["timetable"] == tt.pk and a["type"] in ("LV", "AV", "LAB") and a["activity"]:
                self.by_activity[a["activity"]].append(a)
        self.foreign_allocations = foreign_realization_allocations(
            tt, {a["realization"] for rows in self.by_activity.values() for a in rows}
        )
        self.foreign_realization_ids = {rid for _pk, rid, *_other in self.foreign_allocations}

        self.groups = {
            row["id"]: row
            for row in Group.objects.filter(groupset=tt.groupset).values(
                "id", "short_name", "parent_id", "size", "groupset_id"
            )
        }
        self.realization_groups = defaultdict(set)
        self.group_realizations = defaultdict(set)
        through = ActivityRealization.groups.through
        for rid, gid in through.objects.filter(
            group_id__in=self.groups
        ).values_list("activityrealization_id", "group_id"):
            self.group_realizations[gid].add(rid)
            if rid in self.by_realization:
                self.realization_groups[rid].add(gid)
        for rid, gid in through.objects.filter(
            activityrealization_id__in=self.by_realization
        ).values_list("activityrealization_id", "group_id"):
            self.realization_groups[rid].add(gid)
        all_group_ids = set(self.groups) | {
            gid for gids in self.realization_groups.values() for gid in gids
        }
        self.group_details = {
            row["id"]: row
            for row in Group.objects.filter(pk__in=all_group_ids).values(
                "id", "short_name", "parent_id", "size", "groupset_id"
            )
        }
        self.realization_activity = dict(ActivityRealization.objects.filter(
            pk__in={rid for rids in self.group_realizations.values() for rid in rids}
        ).values_list("pk", "activity_id"))
        self.group_activities = defaultdict(set)
        for activity_id, group_id in Activity.groups.through.objects.filter(
            group_id__in=self.groups
        ).values_list("activity_id", "group_id"):
            self.group_activities[group_id].add(activity_id)
        self.members = defaultdict(set)
        for gid, sid in Student.groups.through.objects.filter(
            group_id__in=all_group_ids
        ).values_list("group_id", "student_id"):
            self.members[gid].add(sid)
        self.enrolled = set(StudentEnrollment.objects.filter(
            groupset=tt.groupset
        ).values_list("student_id", "subject_id"))
        self.pad_enrolled = set(StudentEnrollment.objects.filter(
            groupset=tt.groupset, study__short_name="PAD"
        ).values_list("student_id", "subject_id"))
        follows = defaultdict(set)
        followers_by_realization = defaultdict(set)
        self.follow_links = set()
        for sid, rid in Student.follows.through.objects.values_list(
            "student_id", "activityrealization_id"
        ):
            follows[sid].add(rid)
            followers_by_realization[rid].add(sid)
            self.follow_links.add((sid, rid))
        self.followers = set(follows)
        self.followers_by_realization = followers_by_realization
        self.attendance = defaultdict(set)
        for rid, allocation_ids in self.by_realization.items():
            for gid in self.realization_groups[rid]:
                for sid in self.members[gid]:
                    if sid not in self.followers:
                        self.attendance[sid].update(allocation_ids)
            for sid in followers_by_realization[rid]:
                self.attendance[sid].update(allocation_ids)
        self.availability = GroupAssignmentAvailability(
            tt, all_group_ids,
            (
                dict(a, groups=self.realization_groups[a["realization"]])
                for a in self.allocations.values() if a["timetable"] in respected
            ),
        )
        self.initial_loads = {
            rid: self._realization_loads(rid) for rid in self.by_realization
        }

    def _signature(self):
        return (
            assignment_signature(
                allocations=self.allocations, group_details=self.group_details,
                realization_groups=self.realization_groups, members=self.members,
                enrollments=self.enrolled, follows=self.follow_links,
                activity_groups=self.group_activities, availability=self.availability,
            ),
            self.timetable_scope,
            tuple(sorted(self.realization_activity.items())),
            self.resource_capacity.signature,
            self.foreign_allocations,
            tuple(sorted(self.pad_enrolled)),
            tuple(sorted((gid, tuple(sorted(rids)))
                         for gid, rids in self.group_realizations.items() if rids)),
        )

    def _realization_loads(self, rid):
        group_ids = self.realization_groups[rid]
        people = set().union(*(self.members[g] for g in group_ids))
        followers = self.followers_by_realization[rid]
        actual = len((people - self.followers) | followers)
        planned = sum(max(self.group_details[g]["size"] or 0, len(self.members[g]))
                      for g in group_ids)
        return planned + len(followers - people), actual

    def _affected_students(self):
        affected = set()
        for sid, ids in self.attendance.items():
            entries = [self.allocations[aid] for aid in ids]
            if any(
                self._overlap_minutes(a, b)
                for index, a in enumerate(entries)
                for b in entries[index + 1:]
            ):
                affected.add(sid)
        return affected

    def _metrics(self):
        affected = pairs = minutes = 0
        for ids in self.attendance.values():
            if len(ids) < 2:
                continue
            entries = [self.allocations[aid] for aid in ids]
            student_pairs = [
                self._overlap_minutes(a, b)
                for index, a in enumerate(entries)
                for b in entries[index + 1:]
            ]
            if any(student_pairs):
                affected += 1
                pairs += sum(value > 0 for value in student_pairs)
                minutes += sum(student_pairs)
        return affected, pairs, minutes

    def _eligible_group(self, gid, activity_id, subject_id, *, require_members=True):
        group = self.groups[gid]
        if (
            group["parent_id"] is None
            or not group["size"] or group["size"] < 0
            or group["short_name"].startswith("EX")
            or is_pad_group_name(group["short_name"])
            or (require_members and not self.members[gid])
            or activity_id not in self.group_activities[gid]
            or any((sid, subject_id) in self.pad_enrolled for sid in self.members[gid])
        ):
            return False
        return not require_members or all(
            sid not in self.followers and (sid, subject_id) in self.enrolled
            for sid in self.members[gid]
        )

    def _source_realization(self, gid, activity_id):
        realizations = self.group_realizations[gid]
        matching = {
            rid for rid in realizations
            if self.realization_activity.get(rid) == activity_id
        }
        source = next(iter(matching)) if len(matching) == 1 else None
        return source if source in self.by_realization else None

    def _cost(self, students, source_activity, destination, moved):
        # Fixed/fixed clashes cannot be removed by this activity, but they still
        # count when deciding how many distinct students remain affected.
        fixed = {
            sid: [self.allocations[aid] for aid in self.attendance[sid]
                  if self.allocations[aid]["activity"] != source_activity]
            for sid in students
        }
        affected = 0
        minutes = 0
        for sid in students:
            individual = sum(self._overlap_minutes(destination, a) for a in fixed[sid])
            fixed_clash = any(
                self._overlap_minutes(a, b)
                for index, a in enumerate(fixed[sid])
                for b in fixed[sid][index + 1:]
            )
            affected += bool(fixed_clash or individual)
            minutes += individual
        return affected, minutes, moved

    def _solve_pool(self, units, destinations, capacities, result, room_capacities=None, weights=None):
        """Minimize affected students, then overlap minutes, then disruption."""
        if len(destinations) < 2 or not units:
            return {}
        model = cp_model.CpModel()
        options = {}
        costs = {}
        minute_ceiling = 0
        move_ceiling = 0
        for key, (source, students, allowed) in units.items():
            variants = []
            unit_costs = []
            for target in sorted(allowed):
                if target != source and not self.allow_new_clashes and any(
                    destinations[target]['id'] not in self.attendance[sid] and any(
                        self._overlap_minutes(destinations[target], self.allocations[aid])
                        for aid in self.attendance[sid] if aid != destinations[source]['id'])
                    for sid in students
                ):
                    continue
                var = model.NewBoolVar(f"unit_{key}_r{target}")
                variants.append(var)
                options[(key, target)] = var
                costs[(key, target)] = self._cost(
                    students, destinations[source]["activity"],
                    destinations[target], len(students) if target != source else 0,
                )
                unit_costs.append(costs[(key, target)])
            minute_ceiling += max(cost[1] for cost in unit_costs)
            move_ceiling += max(cost[2] for cost in unit_costs)
            model.Add(sum(variants) == 1)
        for rid, capacity in capacities.items():
            fixed_size, movable = capacity
            model.Add(
                fixed_size + sum(
                    (weights[key] if weights is not None else len(units[key][1])) * options[(key, rid)]
                    for key in movable if (key, rid) in options
                ) <= destinations[rid]["limit"]
            )
        if room_capacities:
            for rid, (fixed_size, movable, limit) in room_capacities.items():
                model.Add(fixed_size + sum(
                    len(units[key][1]) * options[(key, target)]
                    for key in movable
                    for target in units[key][2]
                    if destinations[target]["realization"] == rid and (key, target) in options
                ) <= limit)
        minute_weight = move_ceiling + 1
        affected_weight = minute_ceiling * minute_weight + move_ceiling + 1
        def weighted(cost):
            return cost[0] * affected_weight + cost[1] * minute_weight + cost[2]

        baseline = sum(weighted(costs[(key, source)])
                       for key, (source, _, _) in units.items())
        affected_baseline = sum(costs[(key, source)][0]
                                for key, (source, _, _) in units.items())
        model.Add(sum(cost[0] * options[pair] for pair, cost in costs.items())
                  <= affected_baseline)
        objective = sum(weighted(cost) * options[pair] for pair, cost in costs.items())
        model.Add(objective <= baseline)
        model.Minimize(objective)
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = self.time_limit
        solver.parameters.num_search_workers = 4
        status = solver.Solve(model)
        result.status_counts[solver.StatusName(status)] += 1
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            return {}
        selected = {
            key: next(target for target in sorted(allowed)
                      if (key, target) in options and solver.Value(options[(key, target)]))
            for key, (source, _, allowed) in units.items()
        }
        best = sum(weighted(costs[(key, target)]) for key, target in selected.items())
        if best >= baseline:
            return {}
        return {key: target for key, target in selected.items() if target != units[key][0]}

    def _pool(self, activity_id, group_ids, *, individual, result):
        allocations = self.by_activity[activity_id]
        if (len(allocations) < 2
            or len({a["realization"] for a in allocations}) != len(allocations)
            or any(a["realization"] in self.foreign_realization_ids for a in allocations)
            or any(self.by_realization[a["realization"]] != {a["id"]} for a in allocations)):
            return
        destinations = {a["realization"]: dict(a) for a in allocations}
        # A parent represents one curriculum cohort; never cross it.
        for parent_id in sorted({self.groups[gid]["parent_id"]
                                 for gid in group_ids if gid in self.groups
                                 and self.groups[gid]["parent_id"] is not None}):
            cohort = [gid for gid in group_ids if gid in self.groups
                      and self.groups[gid]["parent_id"] == parent_id]
            cohort_rids = {
                self._source_realization(gid, activity_id) for gid in cohort
            } - {None}
            if len(cohort_rids) < 2:
                continue
            if individual:
                self._student_pool(activity_id, parent_id, cohort, destinations, result)
                continue
            units = {}
            for gid in cohort:
                source = self._source_realization(gid, activity_id)
                if source is None or not self._eligible_group(gid, activity_id, destinations[source]["subject"]):
                    continue
                shared = len(self.group_realizations[gid]) != 1 or len(self.group_activities[gid]) != 1
                if not shared:
                    continue
                members = self.members[gid]
                if any(
                    any(
                        other != gid and sid in self.members[other]
                        for rid in destinations for other in self.realization_groups[rid]
                    )
                    for sid in members
                ):
                    continue
                choices = {
                    rid for rid in cohort_rids
                    if rid == source or (
                        self.availability.permits(gid, destinations[rid]) and any(
                        self.group_details[g]["parent_id"] == parent_id
                        for g in self.realization_groups[rid]
                        )
                    )
                }
                if len(choices) < 2:
                    continue
                units[gid] = (source, members, choices)
            if not units:
                continue
            # Candidate realizations must preserve existing capacity limits.
            capacities = {}
            for rid in cohort_rids:
                current, _actual = self._realization_loads(rid)
                room = destinations[rid]["capacity"]
                if room is None:
                    continue
                initial, _initial_actual = self.initial_loads[rid]
                destinations[rid]["limit"] = max(
                    initial, min(room, initial + self.max_extra_students)
                )
                capacities[rid] = (0, [])
            units = {
                key: (source, students, allowed & set(capacities))
                for key, (source, students, allowed) in units.items()
                if source in capacities and len(allowed & set(capacities)) > 1
            }
            if not units:
                continue
            for rid in capacities:
                all_size, _actual = self._realization_loads(rid)
                source_size = sum(
                    max(len(students), self.groups[key]["size"] or 0)
                    for key, (source, students, _allowed) in units.items() if source == rid
                )
                movable = [key for key, (_source, _students, allowed) in units.items() if rid in allowed]
                capacities[rid] = (all_size - source_size, movable)
            actual_capacities = {}
            for rid, (_fixed_size, movable) in capacities.items():
                current_members = set().union(*(
                    self.members[gid] for gid in self.realization_groups[rid]
                )) - self.followers | self.followers_by_realization[rid]
                moving_from = set().union(*(
                    students for source, students, _allowed in units.values() if source == rid
                ))
                initial = self.initial_loads[rid][1]
                room = destinations[rid]["capacity"]
                limit = max(initial, min(room, initial + self.max_extra_students))
                actual_capacities[rid] = (len(current_members - moving_from), movable, limit)
            # Do not allow targets whose allocations include other subjects.
            if any(a["activity"] != activity_id for a in destinations.values()):
                continue
            result.pools_considered += 1
            changes = self._solve_pool(
                units, destinations, capacities, result, actual_capacities,
                weights={key: max(len(students), self.groups[key]["size"] or 0)
                         for key, (_source, students, _allowed) in units.items()},
            )
            if not changes:
                continue
            result.pools_improved += 1
            for key, target in changes.items():
                source, students, _ = units[key]
                source_id = destinations[source]["id"]
                target_id = destinations[target]["id"]
                gid = key
                self.realization_groups[source].remove(gid)
                self.realization_groups[target].add(gid)
                self.group_realizations[gid].remove(source)
                self.group_realizations[gid].add(target)
                result.group_moves.append((gid, source, target))
                for sid in students:
                    self.attendance[sid].discard(source_id)
                    self.attendance[sid].add(target_id)

    def _student_pool(self, activity_id, parent_id, cohort, realization_destinations, result):
        usable = []
        for gid in cohort:
            rid = self._source_realization(gid, activity_id)
            if rid is None or not self._eligible_group(
                gid, activity_id, realization_destinations[rid]["subject"],
                require_members=False,
            ):
                continue
            if len(self.group_realizations[gid]) != 1 or len(self.group_activities[gid]) != 1:
                continue
            usable.append(gid)
        if len(usable) < 2 or len({self._source_realization(gid, activity_id) for gid in usable}) < 2:
            return
        all_groups = set().union(*(self.realization_groups[rid] for rid in realization_destinations))
        singly_assigned = {
            sid for gid in usable for sid in self.members[gid]
            if sum(sid in self.members[other] for other in all_groups) == 1
        }
        group_destinations = {}
        for gid in usable:
            allocation = realization_destinations[self._source_realization(gid, activity_id)]
            group_destinations[gid] = dict(allocation, limit=max(self.groups[gid]["size"], len(self.members[gid])))
        units = {
            (gid, sid): (gid, {sid}, {
                target for target in usable if target == gid
                or (group_destinations[target]["capacity"] is not None
                    and self.availability.permits(target, group_destinations[target]))
            })
            for gid in usable for sid in self.members[gid]
            if sid in singly_assigned and sid not in self.followers
            and (sid, group_destinations[gid]["subject"]) in self.enrolled
            and (sid, group_destinations[gid]["subject"]) not in self.pad_enrolled
        }
        if not units:
            return
        capacity = {
            gid: (len(self.members[gid] - {sid for source, sid in units if source == gid}),
                  [key for key in units if gid in units[key][2]])
            for gid in usable
        }
        room_capacities = {}
        for rid, allocation in realization_destinations.items():
            all_members = set().union(*(self.members[gid] for gid in self.realization_groups[rid]))
            all_members.difference_update(self.followers)
            all_members.update(self.followers_by_realization[rid])
            movable_members = {
                sid for gid, sid in units
                if group_destinations[gid]["realization"] == rid
            }
            initial = self.initial_loads[rid][1]
            room_limit = max(initial, min(
                allocation["capacity"], initial + self.max_extra_students
            )) if allocation["capacity"] is not None else initial
            room_capacities[rid] = (
                len(all_members - movable_members), list(units), room_limit
            )
        result.pools_considered += 1
        changes = self._solve_pool(
            units, group_destinations, capacity, result, room_capacities
        )
        if not changes:
            return
        result.pools_improved += 1
        for (old_gid, sid), new_gid in changes.items():
            self.members[old_gid].remove(sid)
            self.members[new_gid].add(sid)
            self.attendance[sid].discard(group_destinations[old_gid]["id"])
            self.attendance[sid].add(group_destinations[new_gid]["id"])
            result.student_moves.append((sid, old_gid, new_gid))

    def _plan(self):
        self._load()
        self._original_signature = self._signature()
        self._original_loads = dict(self.initial_loads)
        result = RedistributionResult(before=self._metrics(), after=(0, 0, 0))
        before_affected = self._affected_students()
        self._before_affected = before_affected
        self._before_pairs = student_clash_pairs(self.allocations, self.attendance)
        # Whole shared groups first; then individual students in isolated groups.
        for _ in range(self.passes):
            previous_changes = len(result.group_moves) + len(result.student_moves)
            for individual in (False, True):
                for activity_id, allocations in sorted(self.by_activity.items()):
                    if len(allocations) < 2:
                        continue
                    groups = {
                        gid for a in allocations for gid in self.realization_groups[a["realization"]]
                    }
                    self._pool(activity_id, groups, individual=individual, result=result)
            if previous_changes == len(result.group_moves) + len(result.student_moves):
                break
        result.after = self._metrics()
        after_affected = self._affected_students()
        result.resolved_students = len(before_affected - after_affected)
        result.newly_affected_students = len(after_affected - before_affected)
        after_pairs = student_clash_pairs(self.allocations, self.attendance)
        result.new_clashes = [dict(student=sid, first=first, second=second, minutes=after_pairs[(sid, first, second)])
                              for sid, first, second in sorted(after_pairs.keys() - self._before_pairs.keys())]
        if result.after[0] > result.before[0] or (
            result.after[0] == result.before[0] and result.after[2] > result.before[2]
        ):
            raise ValueError(gettext("Redistribution would worsen the timetable."))
        if not self.allow_new_clashes and result.new_clashes:
            raise ValueError(gettext("Redistribution would create new student clashes."))
        self._validate_applied_plan(result)
        return result

    def _validate_applied_plan(self, result):
        pairs = student_clash_pairs(self.allocations, self.attendance)
        new_pairs = pairs.keys() - self._before_pairs.keys()
        if new_pairs != {(row['student'], row['first'], row['second']) for row in result.new_clashes} or (
                new_pairs and not self.allow_new_clashes):
            raise ValueError(gettext('Unconfirmed student clash pairs introduced; rolled back.'))
        changed_realizations = {
            rid for _gid, source, target in result.group_moves
            for rid in (source, target)
        }
        final_student_groups = {}
        for sid, source_gid, target_gid in result.student_moves:
            for gid in (source_gid, target_gid):
                changed_realizations.update(self.group_realizations[gid] & self.by_realization.keys())
            final_student_groups[sid] = target_gid
        for sid, target_gid in final_student_groups.items():
            if sid not in self.members[target_gid]:
                raise ValueError(gettext("Student group assignment changed during apply; rolled back."))
            target_rid = next(iter(self.group_realizations[target_gid] & self.by_realization.keys()))
            allocation_id = next(iter(self.by_realization[target_rid]))
            subject_id = self.allocations[allocation_id]["subject"]
            if (sid, subject_id) not in self.enrolled or not self.availability.permits(
                target_gid, self.allocations[allocation_id]
            ):
                raise ValueError(gettext("Student destination is ineligible or unavailable; rolled back."))
        final_group_realizations = {
            gid: target for gid, _source, target in result.group_moves
        }
        for gid, target in final_group_realizations.items():
            if target not in self.group_realizations[gid]:
                raise ValueError(gettext("Group realization changed during apply; rolled back."))
            allocation_id = next(iter(self.by_realization[target]))
            allocation = self.allocations[allocation_id]
            if not self.availability.permits(gid, allocation) or any(
                (sid, allocation["subject"]) not in self.enrolled for sid in self.members[gid]
            ):
                raise ValueError(gettext("Moved group is ineligible or unavailable; rolled back."))
        for rid in changed_realizations:
            before_planned, before_actual = self._original_loads[rid]
            planned, actual = self._realization_loads(rid)
            allocation_id = next(iter(self.by_realization[rid]))
            room_capacity = self.allocations[allocation_id]["capacity"]
            planned_limit = max(before_planned, min(
                room_capacity, before_planned + self.max_extra_students
            )) if room_capacity is not None else before_planned
            actual_limit = max(before_actual, min(
                room_capacity, before_actual + self.max_extra_students
            )) if room_capacity is not None else before_actual
            if planned > planned_limit or actual > actual_limit:
                raise ValueError(gettext("Realization load exceeded its original capacity limit; rolled back."))
        after_affected = self._affected_students()
        if (len(self._before_affected - after_affected) != result.resolved_students
            or len(after_affected - self._before_affected) != result.newly_affected_students):
            raise ValueError(gettext("Student timetable changed during apply; rolled back."))

    def _apply(self, result):
        # Changes in the same transaction; no timetable allocations are modified.
        for gid, old_rid, new_rid in result.group_moves:
            ActivityRealization.objects.get(pk=old_rid).groups.remove(gid)
            ActivityRealization.objects.get(pk=new_rid).groups.add(gid)
        for sid, old_gid, new_gid in result.student_moves:
            student = Student.objects.get(pk=sid)
            student.groups.remove(old_gid)
            student.groups.add(new_gid)
