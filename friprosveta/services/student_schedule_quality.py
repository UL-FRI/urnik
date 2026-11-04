"""Student-facing costs for choosing among otherwise safe cycle retirements."""

from collections import defaultdict
from time import monotonic

from ortools.sat.python import cp_model

from friprosveta.services.group_assignment_safety import attendance_overlap


DAY_METRICS = ('long_days', 'span_minutes', 'gap_minutes', 'teaching_days')


def day_cost(events):
    """Occupied days only; overlapping classes count once when measuring gaps."""
    days = defaultdict(list)
    for event in events:
        days[event['day']].append((event['start'], event['end']))
    long_days = span_minutes = gap_minutes = 0
    for intervals in days.values():
        intervals.sort()
        span = max(end for _start, end in intervals) - intervals[0][0]
        occupied = 0
        previous_end = -1
        for start, end in intervals:
            occupied += max(0, end - max(start, previous_end))
            previous_end = max(previous_end, end)
        long_days += span >= 600
        span_minutes += span
        gap_minutes += span - occupied
    return (long_days, span_minutes, gap_minutes, len(days))


def day_metrics(allocations, attendance, excluded_activities=()):
    totals = [0] * len(DAY_METRICS)
    for ids in attendance.values():
        cost = day_cost([allocations[aid] for aid in ids
                         if allocations[aid]['activity'] not in excluded_activities])
        totals = [first + second for first, second in zip(totals, cost)]
    return dict(zip(DAY_METRICS, totals))


def solve_student_destinations(model, choices, world, source_ids, targets, excluded_activities):
    """Optimize unique student/destination choices, lexicographically, in five seconds.

    `choices` contains at most one active destination per student. Fixed attendance
    is included in each cost, so shared groups and explicit follows are not counted
    twice. Stop at the best feasible solution if a tier exhausts the time budget.
    """
    objectives = [[] for _ in range(3 + len(DAY_METRICS))]
    for sid, rid, active in choices:
        ids = (world.attendance[sid] - source_ids) | {targets[rid]['id']}
        events = [world.allocations[aid] for aid in sorted(ids)]
        clashes = [attendance_overlap(a, b)
                   for index, a in enumerate(events) for b in events[index + 1:]
                   if attendance_overlap(a, b)]
        cost = (int(bool(clashes)), len(clashes), sum(clashes), *day_cost([
            event for event in events if event['activity'] not in excluded_activities
        ]))
        for terms, value in zip(objectives, cost):
            if value:
                terms.append(value * active)
    return solve_lexicographic(model, [sum(terms) for terms in objectives if terms] or [0], 5)


def solve_lexicographic(model, objectives, time_limit):
    """Keep the best feasible tier if the shared solver budget expires."""
    deadline = monotonic() + time_limit
    best = None
    best_status = cp_model.UNKNOWN
    for objective in objectives:
        remaining = deadline - monotonic()
        if remaining <= 0:
            break
        model.Minimize(objective)
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = remaining
        solver.parameters.num_search_workers = 1
        status = solver.Solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            break
        best, best_status = solver, status
        if status != cp_model.OPTIMAL:
            break
        model.Add(objective == solver.Value(objective))
    return best, best_status
