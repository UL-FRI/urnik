"""Choose student-friendly, Studis-authorized retirements in a published timetable."""

from dataclasses import dataclass, field

from django.core.exceptions import PermissionDenied
from django.db import transaction

from friprosveta.models import CycleReconciliationSettings, Subject
from friprosveta.services.automatic_cycle_placement import AutomaticCyclePlacer
from friprosveta.services.cycle_reconciliation import CycleBlocked, CycleReconciler
from friprosveta.services.group_assignment_safety import TimetableOperationBusy
from friprosveta.services.student_schedule_quality import DAY_METRICS
from timetable.models import ActivityRealization


@dataclass
class AutomaticCycleRetirementResult:
    subjects_checked: int = 0
    retirements: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)


class AutomaticCycleRetirer:
    """Compare every eligible next retirement, then re-evaluate after each commit.

    Hard constraints come from /cycles. Among feasible removals, compare remaining
    student clashes, ten-hour days, daily spans/gaps, teaching days and attendance
    disruption, in that order. This is incremental optimization, not a claim of a
    global optimum across all courses and all possible future retirements.
    """

    def __init__(self, timetable, user=None, *, subjects=(), kinds=('LV', 'AV', 'LAB'), realizations=()):
        self.timetable = timetable
        self.user = user
        self.subjects = set(subjects)
        self.kinds = set(kinds)
        self.realizations = set(realizations)

    def run(self, *, apply=False, simulate=False, on_retirement=None):
        if simulate and (apply or not transaction.get_connection().in_atomic_block):
            raise ValueError('Retirement simulation requires an outer rollback transaction.')
        if self.user is not None and (not self.user.is_active or not self.user.is_staff):
            raise PermissionDenied('Choose an active staff user for the retirement audit history.')
        if not self.kinds or self.kinds - {'LV', 'AV', 'LAB'}:
            raise ValueError('Choose LV, AV or LAB exercise types.')
        config = CycleReconciliationSettings.objects.filter(timetable=self.timetable).first()
        if config is None or not config.timetable_set.timetables.filter(pk=self.timetable.pk).exists():
            raise ValueError("Configure the timetable's Studis year, semester and timetable set in /cycles first.")
        courses = Subject.objects.filter(activities__activityset=self.timetable.activityset,
                                         activities__type__in=self.kinds).distinct().order_by('code')
        unknown = self.subjects - set(courses.values_list('code', flat=True))
        if unknown:
            raise ValueError('No matching exercise activities for course(s): {}.'.format(', '.join(sorted(unknown))))
        if self.subjects:
            courses = courses.filter(code__in=self.subjects)
        if self.realizations:
            selected = ActivityRealization.objects.filter(pk__in=self.realizations,
                activity__activityset=self.timetable.activityset, activity__type__in=self.kinds,
                activity__activity__subject__in=courses)
            missing = self.realizations - set(selected.values_list('pk', flat=True))
            if missing:
                raise ValueError('No matching exercise cycles in this scope: {}.'.format(', '.join(map(str, sorted(missing)))))
            courses = courses.filter(pk__in=selected.values('activity__activity__subject_id'))
        courses = list(courses)
        if apply:
            return self._run(courses, self.user or AutomaticCyclePlacer._system_actor(),
                             apply=True, on_retirement=on_retirement)
        if simulate:
            return self._run(courses, self.user or AutomaticCyclePlacer._system_actor(preview=True), apply=False)
        with transaction.atomic():
            result = self._run(courses, self.user or AutomaticCyclePlacer._system_actor(preview=True), apply=False)
            transaction.set_rollback(True)
        return result

    def _run(self, courses, user, *, apply, on_retirement=None):
        result = AutomaticCycleRetirementResult()
        for subject in courses:
            result.subjects_checked += 1
            reconciler = CycleReconciler(self.timetable, subject, user)
            seen = set()
            for activity in reconciler.activities.filter(type__in=self.kinds).order_by('type', 'pk'):
                if activity.lecture_type_id in seen:
                    continue
                seen.add(activity.lecture_type_id)
                try:
                    self._retire_type(reconciler, activity, result, apply, on_retirement)
                except TimetableOperationBusy:
                    raise
                except (CycleBlocked, ValueError) as error:
                    result.unresolved.append({'subject': subject.code, 'type': activity.type,
                                              'activity': activity.pk, 'reason': str(error)})
        return result

    def _retire_type(self, reconciler, activity, result, apply, on_retirement):
        while True:
            _snapshot, rows = reconciler.source()
            required = len(reconciler._desired_units(activity, rows))
            activities = reconciler.activities.filter(lecture_type_id=activity.lecture_type_id)
            cycles = [cycle for entry in activities for cycle in entry.realizations.all()]
            selected = [cycle for cycle in cycles if not self.realizations or cycle.pk in self.realizations]
            if not selected:
                return
            surplus = len(cycles) - required
            if surplus <= 0:
                if self.realizations:
                    result.unresolved.append({'subject': reconciler.subject.code, 'type': activity.type,
                        'activity': activity.pk, 'reason': 'Studis does not authorize another surplus cycle retirement.'})
                return
            world = reconciler._world()
            candidates, failures = [], []
            for cycle in sorted(selected, key=lambda cycle: cycle.pk):
                teacher = cycle.teachers.order_by('pk').first()
                if teacher is None:
                    failures.append(f'#{cycle.pk}: Confirm the teaching team before retiring this cycle.')
                    continue
                parameters = {'activity': cycle.activity_id, 'teacher': teacher.pk,
                              'realization': cycle.pk, 'automatic_retirement': True}
                try:
                    plan = reconciler._project(reconciler.build_plan('retire', parameters, world, rows), world)
                except CycleBlocked as error:
                    failures.append(f'#{cycle.pk}: {error}')
                    continue
                allocated = any(a['realization'] == cycle.pk for a in world.allocations.values())
                score = (*plan['student_metrics_after'],
                         *(plan['student_days_after'][name] for name in DAY_METRICS),
                         plan['students_moved'], int(allocated), cycle.pk)
                candidates.append((score, parameters, plan))
            if not candidates:
                result.unresolved.append({'subject': reconciler.subject.code, 'type': activity.type,
                    'activity': activity.pk, 'remaining': surplus,
                    'reason': f'{surplus} surplus cycle(s) remain. ' + ' '.join(failures)})
                return
            _score, parameters, chosen = min(candidates, key=lambda candidate: candidate[0])
            proposal = reconciler.preview('retire', parameters, pinned=chosen)
            if proposal.status != 'PREVIEW':
                raise CycleBlocked(proposal.error)
            proposal = reconciler.apply(proposal) if apply else AutomaticCyclePlacer._simulate(reconciler, proposal)
            plan = proposal.plan
            retirement = {'subject': reconciler.subject.code, 'type': activity.type,
                'activity': plan['activity'], 'realization': plan['realization'], 'proposal': proposal.pk,
                'groups': len(plan['groups']), 'follows': len(plan['follows']),
                'redistributed_loads': plan.get('attendance_rebalance', {}).get('loads', {}),
                'archived_history': {key: len(plan['retired_history'].get(key, []))
                                     for key in ('trade_requests', 'trade_matches', 'student_exchanges')},
                'students_moved': plan['students_moved'],
                'student_metrics_before': plan['student_metrics_before'],
                'student_metrics_after': plan['student_metrics_after'],
                'student_days_before': plan['student_days_before'], 'student_days_after': plan['student_days_after']}
            result.retirements.append(retirement)
            if on_retirement:
                on_retirement(retirement)
            reconciler = CycleReconciler(self.timetable, reconciler.subject, reconciler.user)
