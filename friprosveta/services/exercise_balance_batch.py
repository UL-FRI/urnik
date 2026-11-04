"""Balance published exercise attendance across a timetable, course by course."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field

from django.db import transaction

from friprosveta.models import Activity, Student, StudentEnrollment
from friprosveta.services.exercise_balancing import BalanceBlocked, ExerciseGroupBalancer
from friprosveta.services.exercise_attendance_completion import ExerciseAttendanceCompleter
from friprosveta.services.exercise_enrollment import ExerciseEnrollmentReconciler
from friprosveta.services.group_assignment_safety import locked_timetable


@dataclass
class ExerciseBalanceBatchResult:
    activities: list = field(default_factory=list)
    restored_students: set = field(default_factory=set)
    remaining: list = field(default_factory=list)
    completion_solver_status: str = 'OPTIMAL'
    enrollment_skipped: list = field(default_factory=list)

    @property
    def restored_memberships(self):
        return sum(row.get('restored', 0) for row in self.activities)

    @property
    def remaining_memberships(self):
        return sum(row.get('missing_after', row['missing'] if row['status'] != 'balanced' else 0)
                   for row in self.activities)


class ExerciseBalanceBatch:
    def __init__(self, timetable, *, kinds=('LV', 'AV'), time_limit=10, max_extra_students=0):
        self.timetable = timetable
        self.kinds = set(kinds)
        self.time_limit = time_limit
        if max_extra_students < 0:
            raise ValueError('Extra students per section must be nonnegative.')
        self.max_extra_students = max_extra_students

    def run(self, *, apply=False, on_result=None):
        if not self.kinds or self.kinds - {'LV', 'AV'}:
            raise ValueError('Choose LV or AV exercise types.')
        if self.time_limit < 1:
            raise ValueError('Solver time limit must be positive.')
        if apply:
            return self._run(apply=True, on_result=on_result)
        # Later previews must see earlier proposed attendance, just as Apply
        # does. Roll back the entire simulation, including generated BAL groups.
        with transaction.atomic():
            result = self._run(apply=False, on_result=on_result)
            transaction.set_rollback(True)
        return result

    @staticmethod
    def _attendance(world, activity_id):
        result = {rid: set() for rid in world.scheduled[activity_id]}
        for sid, allocations in world.attendance.items():
            for aid in allocations:
                row = world.allocations[aid]
                if row['activity'] == activity_id and row['realization'] in result:
                    result[row['realization']].add(sid)
        return result

    @staticmethod
    def _check_attendance(students, attendance):
        seen = set()
        for members in attendance.values():
            members = members & students
            if seen & members:
                raise BalanceBlocked('Students attend multiple exercise cycles; preserve these assignments for individual review.')
            seen.update(members)
        return students - seen

    def _course(self, subject_code, kind, *, repair=False):
        balancer = ExerciseGroupBalancer(self.timetable, subject_code, kind, time_limit=self.time_limit, repair=repair,
                                        max_extra_students=self.max_extra_students)
        balancer._load()
        attendance = self._attendance(balancer.world, balancer.activity.pk)
        missing = self._check_attendance(balancer.students, attendance)
        plan = balancer._plan()
        if plan.error:
            raise BalanceBlocked(plan.error)
        if plan.new_clashes:
            raise BalanceBlocked(
                f'Balancing requires confirmation of {len(plan.new_clashes)} new student clashes; use the single-course preview.'
            )
        if not repair:
            # Prefer better student days over exact equality, but never trade
            # nominal seats for overflow at the same coverage. A time-limited
            # flexible solve may not have reached its overflow objective yet.
            flexible = ExerciseGroupBalancer(self.timetable, subject_code, kind, time_limit=self.time_limit,
                                              repair=True, max_extra_students=self.max_extra_students)
            try:
                candidate = flexible.preview()
            except BalanceBlocked:
                candidate = None
            def capacity_excess(proposal):
                return sum(row['students'] - row['nominal'] for row in proposal.capacity_overruns.values())
            if (candidate is not None and not candidate.error and not candidate.new_clashes
                    and (sum(candidate.loads.values()) > sum(plan.loads.values())
                         or (sum(candidate.loads.values()) == sum(plan.loads.values())
                             and capacity_excess(candidate) <= capacity_excess(plan)))):
                balancer, plan = flexible, candidate
        expected_attendance = {int(rid): {sid for members in groups.values() for sid in members}
                               for rid, groups in plan.assignments.items()}
        if expected_attendance != attendance or plan.removed_attendees:
            balancer._commit(plan)
        for rid, groups in plan.assignments.items():
            expected = {sid for students in groups.values() for sid in students}
            actual = set(Student.attending([int(rid)]).values_list('pk', flat=True))
            if actual != expected:
                raise BalanceBlocked('Attendance changed during balancing; this course was rolled back.')
        assigned = {sid for groups in plan.assignments.values() for members in groups.values() for sid in members}
        return plan, missing & assigned

    def _run(self, *, apply, on_result):
        # Reconcile enrollment independently of source/capacity blockers. In a
        # preview the caller's outer transaction rolls these changes back too.
        enrollment = ExerciseEnrollmentReconciler(self.timetable, kinds=self.kinds).run(apply=True)
        removed = defaultdict(list)
        for item in enrollment.removed:
            removed[item['activity']].append(item)
        capacity = ExerciseAttendanceCompleter(self.timetable, kinds=self.kinds,
                                               max_extra_students=self.max_extra_students)
        capacity._load()
        world = capacity.world
        activities = list(Activity.objects.filter(
            activityset=self.timetable.activityset, type__in=self.kinds,
        ).select_related('subject').order_by('subject__code', 'type', 'pk'))
        enrolled = defaultdict(set)
        for sid, subject_id in StudentEnrollment.objects.filter(
            groupset=self.timetable.groupset,
        ).exclude(study__short_name='PAD').values_list('student_id', 'subject_id'):
            enrolled[subject_id].add(sid)
        result = ExerciseBalanceBatchResult(enrollment_skipped=enrollment.skipped)
        for activity in activities:
            attendance = self._attendance(world, activity.pk)
            students = enrolled[activity.subject_id]
            covered = set().union(*attendance.values())
            loads = {rid: len(members) for rid, members in attendance.items()}
            row = {'subject': activity.subject.code, 'type': activity.type, 'activity': activity.pk,
                   'students': len(students), 'missing': len(students - covered), 'loads_before': loads,
                   'removed_attendees': removed[activity.pk]}
            available = all(world.availability.permits(gid, placement)
                            for rid, placement in world.scheduled[activity.pk].items()
                            for gid in world.realization_groups[rid]
                             if world.members[gid] - world.followers)
            within_nominal = all(rid in capacity.nominal_limits and count <= capacity.nominal_limits[rid]
                                 for rid, count in loads.items())
            try:
                self._check_attendance(students, attendance)
                if not covered - students and (not students or (
                        not row['missing'] and loads and available and within_nominal
                        and max(loads.values()) - min(loads.values()) <= 1)):
                    row.update(status='unchanged', restored=0)
                else:
                    # Each successful course commits independently. Failure in a
                    # later course does not undo the completed courses.
                    context = locked_timetable(self.timetable) if apply else transaction.atomic()
                    with context:
                        plan, missing = self._course(activity.subject.code, activity.type)
                    row.update(status='balanced', restored=len(missing), loads_after=plan.loads,
                                warnings=plan.warnings, capacity_overruns=plan.capacity_overruns)
                    row['removed_attendees'].extend(plan.removed_attendees)
                    result.restored_students.update(missing)
            except BalanceBlocked as error:
                row.update(status='unresolved', reason=str(error), restored=0)
                # Entitlement discrepancies and an impossible perfectly equal
                # split must not prevent improvements to published attendance.
                try:
                    context = locked_timetable(self.timetable) if apply else transaction.atomic()
                    with context:
                        plan, missing = self._course(activity.subject.code, activity.type, repair=True)
                    row.update(status='repaired' if not available else 'rebalanced', restored=len(missing),
                               loads_after=plan.loads, warnings=plan.warnings, balance_reason=str(error),
                               capacity_overruns=plan.capacity_overruns)
                    result.restored_students.update(missing)
                except BalanceBlocked as repair_error:
                    row['availability_reason' if not available else 'rebalance_reason'] = str(repair_error)
            result.activities.append(row)

        # Whole-course balance is optional for coverage. Fill remaining students
        # jointly, including courses with stale group estimates, incomplete
        # teaching revisions or unavoidable shortfalls.
        completion = ExerciseAttendanceCompleter(self.timetable, kinds=self.kinds, time_limit=self.time_limit,
                                                 max_extra_students=self.max_extra_students).run(apply=apply)
        result.remaining = completion.remaining
        result.completion_solver_status = completion.solver_status
        gained = Counter(row['activity'] for row in completion.assignments)
        remaining = Counter(row['activity'] for row in completion.remaining)
        reasons = defaultdict(Counter)
        for item in completion.remaining:
            reasons[item['activity']].update(item['reasons'])
        result.restored_students.update(row['student'] for row in completion.assignments)
        for row in result.activities:
            aid = row['activity']
            row['missing_after'] = remaining[aid]
            row['coverage_reasons'] = dict(reasons[aid])
            row['capacity_overruns'] = {str(rid): values for rid, values in completion.capacity_overruns.items()
                                       if rid in world.realizations[aid]}
            if gained[aid]:
                if row.get('reason'):
                    row['balance_reason'] = row['reason']
                row.update(status='partial' if remaining[aid] else 'covered',
                           restored=row['restored'] + gained[aid],
                           loads_after={str(rid): load for rid, load in completion.loads_after.items()
                                        if rid in world.realizations[aid]})
            if on_result is not None:
                on_result(row)
        return result
