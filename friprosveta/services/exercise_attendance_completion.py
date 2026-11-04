"""Fill published exercises by student, preserving every existing attendance link."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from decimal import Decimal
from time import monotonic

from ortools.sat.python import cp_model

from frinajave.models import ACTIVITY_TEACHERS_SIZE
from friprosveta.models import Activity, ExerciseCycleMetadata, Student, StudentEnrollment
from friprosveta.services.group_assignment_safety import exercise_group_constraints, locked_timetable
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.pad_groups import is_pad_group_name
from timetable.models import (
    ActivityRealization, Group, GroupValuePreference,
    TagDescriptivePreference, TagValuePreference, WEEKDAYS,
)


@dataclass
class AttendanceCompletionPlan:
    assignments: list = field(default_factory=list)
    remaining: list = field(default_factory=list)
    loads_before: dict = field(default_factory=dict)
    loads_after: dict = field(default_factory=dict)
    capacity_overruns: dict = field(default_factory=dict)
    solver_status: str = 'OPTIMAL'


class ExerciseAttendanceCompleter:
    """Coverage first, across all courses simultaneously; never move an attendee."""

    def __init__(self, timetable, *, kinds=('LV', 'AV'), time_limit=10, activity_ids=None,
                 max_extra_students=0):
        self.timetable = timetable
        self.kinds = set(kinds)
        self.time_limit = time_limit
        self.activity_ids = activity_ids
        if max_extra_students < 0:
            raise ValueError('Extra students per section must be nonnegative.')
        self.max_extra_students = max_extra_students

    def run(self, *, apply=False):
        if self.time_limit < 1 or not self.kinds or self.kinds - {'LV', 'AV'}:
            raise ValueError('Choose LV/AV and a positive solver time limit.')
        if not apply:
            self._load()
            return self._plan()
        with locked_timetable(self.timetable):
            self._load()
            plan = self._plan()
            self._commit(plan)
            return plan

    @staticmethod
    def _cohort(name):
        parts = name.split('_', 2)
        try:
            return int(parts[0]), parts[1]
        except (ValueError, IndexError):
            return None

    @staticmethod
    def _ordinary(name):
        return not is_pad_group_name(name) and not name.startswith('EX')

    def _load(self):
        self.world = w = LateExerciseGroupAssigner(self.timetable)
        w._load()
        activities = Activity.objects.filter(
            activityset=self.timetable.activityset, type__in=self.kinds,
        )
        if self.activity_ids is not None:
            activities = activities.filter(pk__in=self.activity_ids)
        self.activities = {a.pk: a for a in activities.select_related('subject').order_by('subject__code', 'type', 'pk')}
        self.activity_counts = Counter((a.subject_id, a.type) for a in self.activities.values())
        self.cohorts = defaultdict(lambda: defaultdict(set))
        for sid, subject, study, year in StudentEnrollment.objects.filter(
            groupset=self.timetable.groupset,
        ).exclude(study__short_name='PAD').values_list('student_id', 'subject_id', 'study__short_name', 'classyear'):
            self.cohorts[subject][sid].add((year, study))
        self.parents = defaultdict(set)
        for subject, gid in Activity.groups.through.objects.filter(
            activity__activityset=self.timetable.activityset, activity__type='P',
        ).values_list('activity__activity__subject_id', 'group_id'):
            if gid in w.groups and self._ordinary(w.groups[gid]['short_name']):
                self.parents[(subject, self._cohort(w.groups[gid]['short_name']))].add(gid)
        self.sources = defaultdict(lambda: defaultdict(set))
        self.exchange = defaultdict(set)
        for aid in self.activities:
            gids = w.activity_groups[aid] | {gid for rid in w.realizations[aid] for gid in w.realization_groups[rid]}
            for gid in gids:
                if gid not in w.groups:
                    continue
                name = w.groups[gid]['short_name']
                for sid in w.members[gid]:
                    if name.startswith('EX'):
                        self.exchange[aid].add(sid)
                    elif self._ordinary(name):
                        self.sources[aid][sid].add(gid)
        self.attendees = defaultdict(set)
        for sid, allocations in w.attendance.items():
            for alloc in allocations:
                row = w.allocations[alloc]
                if row['timetable'] == self.timetable.pk:
                    self.attendees[row['realization']].add(sid)
        self.realizations = {r.pk: r for r in ActivityRealization.objects.filter(
            pk__in={rid for aid in self.activities for rid in w.scheduled[aid]},
        ).prefetch_related('teachers')}
        self.metadata = {m.realization_id: m for m in ExerciseCycleMetadata.objects.filter(realization_id__in=self.realizations)}
        self.limits, self.nominal_limits, self.section_errors = {}, {}, {}
        for rid, realization in self.realizations.items():
            aid = realization.activity_id
            placement = w.scheduled[aid][rid]
            error = ''
            if rid in w.foreign_realization_ids or rid in w.multiple_allocations[aid]:
                error = 'Cycle has shared or multiple allocations.'
            elif placement['capacity'] is None:
                error = 'Cycle has no usable room/resource capacity.'
            if error:
                self.section_errors[rid] = error
                continue
            style = 1  # Conservative capacity for unconfirmed existing teaching shares.
            metadata = self.metadata.get(rid)
            teachers = {str(t.pk) for t in realization.teachers.all()}
            # Published attendance does not depend on staffing. Without a
            # teacher roster, stored shares cannot justify a larger section.
            if metadata and teachers:
                style = metadata.instruction_type
                try:
                    shares = [Decimal(str(value)) for value in metadata.shares.values()]
                    valid = (set(metadata.shares) == teachers and shares
                             and all(value.is_finite() and value > 0 for value in shares)
                             and sum(shares) == (2 if style == 2 else 1)
                             and (style != 2 or len(teachers) >= 2))
                except (AttributeError, TypeError, ValueError, ArithmeticError):
                    valid = False
                if not valid:
                    self.section_errors[rid] = 'Cycle has invalid teaching-share metadata.'
                    continue
            teaching = ACTIVITY_TEACHERS_SIZE.get((self.activities[aid].type,
                {1: 'Enojni', 2: 'Dva asistenta', 3: 'Z demonstratorjem'}.get(style)))
            if teaching is None:
                self.section_errors[rid] = 'Cycle has an unsupported teaching style.'
                continue
            limits = [placement['capacity'], teaching[1]]
            if realization.intended_size > 0:
                limits.append(realization.intended_size)
            self.nominal_limits[rid] = nominal = min(limits)
            self.limits[rid] = nominal + self.max_extra_students if nominal > 0 else 0
        # Time and inherited tag unavailability are supported directly. Other
        # custom group rules stay local to affected students, not the course.
        self.custom_groups = set(GroupValuePreference.objects.filter(
            preferenceset=self.timetable.preferenceset,
        ).values_list('group_id', flat=True))
        self.custom_groups.update(exercise_group_constraints(self.timetable).filter(
            groups__isnull=False,
        ).values_list('groups__pk', flat=True))
        for model in (TagValuePreference, TagDescriptivePreference):
            query = model.objects.filter(preferenceset=self.timetable.preferenceset, tag__groups__isnull=False)
            if model is TagDescriptivePreference:
                query = query.exclude(typename='COMMENT')
            self.custom_groups.update(query.values_list('tag__groups__pk', flat=True))
        self.groups_by_name = defaultdict(list)
        for group in Group.objects.filter(groupset=self.timetable.groupset):
            self.groups_by_name[group.short_name].append(group)
        self.group_targets = {}

    def _parent(self, aid, sid, cohort):
        w = self.world
        sources = self.sources[aid][sid]
        if sources:
            # A child of the most specific source retains its complete lineage.
            choices = [gid for gid in sorted(sources)
                       if sources <= w.availability.lineage(gid)
                       and self._cohort(w.groups[gid]['short_name']) == cohort]
            if not choices:
                return None, 'Existing exercise groups have ambiguous or mismatched cohort lineages.'
            return choices[0], ''
        parents = self.parents[(self.activities[aid].subject_id, cohort)]
        if len(parents) != 1:
            return None, 'No unique lecture/cohort parent for this student.'
        return next(iter(parents)), ''

    def _target(self, aid, rid, parent):
        key = (aid, rid, parent)
        if key not in self.group_targets:
            activity = self.activities[aid]
            suffix = f'_{activity.type}_{activity.subject.code}_ADD_{rid}_G{parent}'
            name = self.world.groups[parent]['short_name'][:64-len(suffix)] + suffix
            groups = self.groups_by_name[name]
            group = groups[0] if len(groups) == 1 else None
            error = ''
            if groups and (len(groups) != 1 or group.parent_id != parent
                    or set(group.activities.values_list('pk', flat=True)) != {aid}
                    or set(group.realizations.values_list('pk', flat=True)) != {rid}):
                error = 'Attendance group name is already used by another assignment.'
            self.group_targets[key] = (name, group, error)
        return self.group_targets[key]

    def _eligible(self, aid, sid, rid, parent):
        w = self.world
        _name, group, error = self._target(aid, rid, parent)
        if error:
            return error
        group_id = group.pk if group else parent
        lineage = w.availability.lineage(group_id)
        if lineage & self.custom_groups:
            return 'Inherited custom group rules need individual review.'
        placement = w.scheduled[aid][rid]
        if not w.availability.permits(group_id, placement, include_descendants=group is not None):
            return 'Hard group or inherited availability prohibits this time.'
        for other in w.allocations.values():
            if other['id'] == placement['id'] or not w._overlap(placement, other):
                continue
            other_groups = w.realization_groups[other['realization']]
            if lineage & other_groups or (group is not None and any(
                    group_id in w.availability.lineage(gid) for gid in other_groups)):
                return 'An inherited group reservation occupies this time.'
        if any(w._overlap(placement, w.allocations[other]) for other in w.attendance[sid]):
            return 'Every eligible placement would introduce a student clash.'
        return ''

    def _plan(self):
        w = self.world
        plan = AttendanceCompletionPlan(loads_before={rid: len(self.attendees[rid]) for rid in self.realizations})
        model = cp_model.CpModel()
        variables, parents, missing, reasons = {}, {}, [], defaultdict(set)
        by_realization = defaultdict(list)
        day_index = {day: index for index, (day, _label) in enumerate(WEEKDAYS)}
        intervals = defaultdict(list)
        for aid, activity in self.activities.items():
            scheduled = w.scheduled[aid]
            covered = set().union(*(self.attendees[rid] for rid in scheduled))
            for sid, cohorts in sorted(self.cohorts[activity.subject_id].items()):
                if sid in covered:
                    continue
                key = (aid, sid)
                missing.append(key)
                if self.activity_counts[(activity.subject_id, activity.type)] != 1:
                    reasons[key].add('Multiple exercise activities for this course/type require individual review.')
                    continue
                if sid in w.followers:
                    reasons[key].add('Explicit follows control this student\'s timetable.')
                    continue
                if len(cohorts) != 1 or (sid, activity.subject_id) in w.pad_enrolled:
                    reasons[key].add('Conflicting current enrollment/cohort records.')
                    continue
                if sid in self.exchange[aid]:
                    reasons[key].add('Exchange attendance requires individual review.')
                    continue
                if not scheduled:
                    reasons[key].add('No scheduled exercise cycle exists.')
                    continue
                parent, error = self._parent(aid, sid, next(iter(cohorts)))
                if error:
                    reasons[key].add(error)
                    continue
                parents[key] = parent
                choices = []
                for rid, placement in sorted(scheduled.items()):
                    if rid in self.section_errors:
                        reasons[key].add(self.section_errors[rid])
                        continue
                    if len(self.attendees[rid]) >= self.limits[rid]:
                        reasons[key].add('No remaining actual section capacity.')
                        continue
                    error = self._eligible(aid, sid, rid, parent)
                    if error:
                        reasons[key].add(error)
                        continue
                    var = model.NewBoolVar(f'attend_{aid}_{sid}_{rid}')
                    variables[(aid, sid, rid)] = var
                    choices.append(var)
                    by_realization[rid].append(var)
                    start = day_index[placement['day']] * 1440 + placement['start']
                    intervals[sid].append((start, start + placement['end'] - placement['start'], var))
                if choices:
                    model.Add(sum(choices) <= 1)
        for rid, choices in by_realization.items():
            model.Add(sum(choices) <= self.limits[rid] - len(self.attendees[rid]))
        for slots in intervals.values():
            # These intervals are fixed, so explicit overlap cliques give the
            # optimizer a stronger bound than optional scheduling intervals.
            for beginning in sorted({start for start, _end, _var in slots}):
                choices = [var for start, end, var in slots if start <= beginning < end]
                if len(choices) > 1:
                    model.Add(sum(choices) <= 1)
        if variables:
            # Coverage and nominal excess are one priority objective, so a
            # timeout cannot return an arbitrary coverage-only assignment.
            # Newly introduced excess is bounded by the number of missing
            # memberships; existing overload is constant and remains pinned.
            overflow = []
            for rid, choices in by_realization.items():
                base = len(self.attendees[rid])
                maximum = min(self.limits[rid] - base, len(choices))
                excess = model.NewIntVar(0, maximum, f'overflow_{rid}')
                model.AddMaxEquality(excess, [0, sum(choices) - max(0, self.nominal_limits[rid] - base)])
                overflow.append(excess)
            started = monotonic()
            model.Minimize(-sum(variables.values()) * (len(missing) + 1) + sum(overflow))
            solver = cp_model.CpSolver()
            solver.parameters.max_time_in_seconds = self.time_limit
            solver.parameters.num_search_workers = 1
            solver.parameters.linearization_level = 2
            status = solver.Solve(model)
            plan.solver_status = solver.StatusName(status)
            if status in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                selected = {key for key, var in variables.items() if solver.Value(var)}
                remaining_time = self.time_limit - (monotonic() - started)
                if status == cp_model.OPTIMAL and remaining_time > 0:
                    model.Add(sum(variables.values()) == len(selected))
                    model.Add(sum(overflow) == solver.Value(sum(overflow)))
                    for key, var in variables.items():
                        model.AddHint(var, int(key in selected))
                    costs = []
                    for rid, choices in by_realization.items():
                        base = len(self.attendees[rid])
                        maximum = min(self.limits[rid], base + len(choices))
                        load = model.NewIntVar(base, maximum, f'load_{rid}')
                        cost = model.NewIntVar(base * base, maximum * maximum, f'load_cost_{rid}')
                        model.Add(load == base + sum(choices))
                        model.AddMultiplicationEquality(cost, [load, load])
                        costs.append(cost)
                    # Unequal loads are fine; only refine equality after fixing
                    # the coverage and capacity optimum from the first solve.
                    model.Minimize(sum(costs))
                    solver.parameters.max_time_in_seconds = remaining_time
                    if solver.Solve(model) in (cp_model.OPTIMAL, cp_model.FEASIBLE):
                        selected = {key for key, var in variables.items() if solver.Value(var)}
                for aid, sid, rid in sorted(selected):
                    plan.assignments.append({'activity': aid, 'student': sid, 'realization': rid,
                                             'parent': parents[(aid, sid)]})
        assigned = {(row['activity'], row['student']) for row in plan.assignments}
        candidates = {(aid, sid) for aid, sid, _rid in variables}
        for aid, sid in missing:
            if (aid, sid) in assigned:
                continue
            why = sorted(reasons[(aid, sid)])
            if (aid, sid) in candidates:
                why = ['Available section capacity or conflicting new exercise choices.']
                if plan.solver_status != 'OPTIMAL':
                    why = ['Solver time limit reached; retry with a larger --time-limit.']
            plan.remaining.append({'activity': aid, 'student': sid, 'reasons': why})
        plan.loads_after = dict(plan.loads_before)
        for row in plan.assignments:
            plan.loads_after[row['realization']] += 1
        plan.capacity_overruns = {
            rid: {'students': count, 'nominal': self.nominal_limits[rid]}
            for rid, count in plan.loads_after.items()
            if rid in self.nominal_limits and count > self.nominal_limits[rid]
        }
        return plan

    def _commit(self, plan):
        if not plan.assignments:
            return
        by_group = defaultdict(set)
        for row in plan.assignments:
            by_group[(row['activity'], row['realization'], row['parent'])].add(row['student'])
        for (aid, rid, parent), students in sorted(by_group.items()):
            name, group, error = self._target(aid, rid, parent)
            if error:
                raise ValueError(error)
            if group is None:
                group = Group.objects.create(groupset=self.timetable.groupset, parent_id=parent,
                    short_name=name, name=f'{self.activities[aid].subject.code} {self.activities[aid].type} attendance {rid}',
                    size=len(students))
            group.students.add(*sorted(students))
            size = max(group.size or 0, group.students.count())
            if group.size != size:
                group.size = size
                group.save(update_fields=['size'])
            Activity.groups.through.objects.get_or_create(activity_id=aid, group_id=group.pk)
            ActivityRealization.groups.through.objects.get_or_create(activityrealization_id=rid, group_id=group.pk)
        # Compare exact effective attendance, including respected timetables,
        # overrides, duplicates and attendees absent from current Studis rows.
        before = {(sid, aid) for sid, ids in self.world.attendance.items() for aid in ids}
        expected = before | {(row['student'], self.world.scheduled[row['activity']][row['realization']]['id'])
                             for row in plan.assignments}
        after = LateExerciseGroupAssigner(self.timetable)
        after._load()
        actual = {(sid, aid) for sid, ids in after.attendance.items() for aid in ids}
        if actual != expected:
            raise ValueError('Unexpected attendance change during completion; rolled back.')
        for row in plan.assignments:
            allocation = after.scheduled[row['activity']][row['realization']]
            if any(after._overlap(allocation, after.allocations[other])
                   for other in after.attendance[row['student']] if other != allocation['id']):
                raise ValueError('Completion introduced a student clash; rolled back.')
        for rid in {row['realization'] for row in plan.assignments}:
            if Student.attending([rid]).count() > self.limits[rid]:
                raise ValueError('Completion exceeded actual section capacity; rolled back.')
