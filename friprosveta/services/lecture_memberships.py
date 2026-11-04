"""Complete lecture memberships from current enrollment, including PAD students."""

from collections import defaultdict
from dataclasses import dataclass, field

from friprosveta.models import Activity, Student, StudentEnrollment
from friprosveta.services.group_assignment_safety import locked_timetable
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.pad_groups import is_pad_group_name
from timetable.models import Activity as BaseActivity, ActivityRealization, Allocation, Group


@dataclass
class LectureMembershipPlan:
    additions: list = field(default_factory=list)
    restored: list = field(default_factory=list)
    remaining: list = field(default_factory=list)
    new_clashes: list = field(default_factory=list)


class LectureMembershipPreparer:
    def __init__(self, timetable, *, subjects=(), accept_clashes=False):
        self.timetable = timetable
        self.subjects = set(subjects)
        self.accept_clashes = accept_clashes

    def run(self, *, apply=False):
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

    def _load(self):
        self.world = w = LateExerciseGroupAssigner(self.timetable)
        w._load()
        self.activities = {a.pk: a for a in Activity.objects.filter(
            activityset=self.timetable.activityset,
        ).select_related('subject')}
        known = {a.subject.code for a in self.activities.values()}
        if self.subjects - known:
            raise ValueError('Courses not in this timetable: ' + ', '.join(sorted(self.subjects - known)))
        self.lectures = defaultdict(list)
        self.codes = {}
        for aid, activity in self.activities.items():
            self.codes[activity.subject_id] = activity.subject.code
            if activity.type == 'P' and (not self.subjects or activity.subject.code in self.subjects):
                self.lectures[activity.subject_id].append(aid)
        self.enrolled = defaultdict(lambda: defaultdict(set))
        for subject, sid, year, study in StudentEnrollment.objects.filter(
                groupset=self.timetable.groupset).values_list(
                'subject_id', 'student_id', 'classyear', 'study__short_name'):
            self.enrolled[subject][sid].add((year, study))
        self.group_activities = defaultdict(set)
        for aid, gid in BaseActivity.groups.through.objects.filter(group_id__in=w.groups).values_list('activity_id', 'group_id'):
            self.group_activities[gid].add(aid)
        self.group_realizations = defaultdict(set)
        self.realization_activity = {}
        for rid, gid, aid in ActivityRealization.groups.through.objects.filter(group_id__in=w.groups).values_list(
                'activityrealization_id', 'group_id', 'activityrealization__activity_id'):
            self.group_realizations[gid].add(rid)
            self.realization_activity[rid] = aid
            self.group_activities[gid].add(aid)
        self.foreign = set(Allocation.objects.filter(activityRealization_id__in=self.realization_activity)
                           .exclude(timetable=self.timetable).values_list('activityRealization_id', flat=True))
        self.group_allocations = defaultdict(set)
        self.subject_allocations = defaultdict(set)
        self.lecture_groups = defaultdict(set)
        for alloc in w.allocations.values():
            if alloc['timetable'] != self.timetable.pk:
                continue
            activity = self.activities.get(alloc['activity'])
            if activity and activity.type == 'P':
                self.subject_allocations[activity.subject_id].add(alloc['id'])
                for gid in w.realization_groups[alloc['realization']] & w.groups.keys():
                    self.lecture_groups[activity.subject_id].add(gid)
            for gid in w.realization_groups[alloc['realization']]:
                self.group_allocations[gid].add(alloc['id'])

    def _group_error(self, gid, sid, cohort):
        w = self.world
        if self.group_realizations[gid] & self.foreign:
            return 'Lecture group is also scheduled in another timetable.'
        for aid in self.group_activities[gid]:
            activity = self.activities.get(aid)
            if activity is None or activity.type != 'P':
                return 'Lecture group is shared with exercises or another activity set.'
            if self.enrolled[activity.subject_id].get(sid) != {cohort}:
                return 'Shared lecture group includes a course without matching enrollment.'
        if cohort[1] != 'PAD' and any(
                not w.availability.permits(gid, w.allocations[aid]) for aid in self.group_allocations[gid]):
            return 'Hard inherited group availability prohibits this lecture.'
        return ''

    def membership_effect(self, gid, sid, cohort, attendance):
        """Shared checks for lecture repair and exercise-parent preparation."""
        w = self.world
        error = self._group_error(gid, sid, cohort)
        if error:
            return set(), [], error
        additions = self.group_allocations[gid] - attendance[sid]
        linked_subjects = {self.activities[aid].subject_id for aid in self.group_activities[gid]}
        if any(self.subject_allocations[other] & attendance[sid]
               and self.subject_allocations[other] & additions for other in linked_subjects):
            return set(), [], 'Shared group would add another section of an already attended lecture.'
        combined = sorted(attendance[sid] | additions)
        clashes = [(first, second) for index, first in enumerate(combined) for second in combined[index + 1:]
                   if (first in additions or second in additions)
                   and w._overlap(w.allocations[first], w.allocations[second])]
        # PAD lectures remain visible even when students cannot attend every
        # meeting. Enrollment takes priority over availability and overlaps.
        if clashes and cohort[1] != 'PAD' and not self.accept_clashes:
            return set(), [], 'Lecture introduces student clashes; preview prepare_lecture_memberships with --accept-clashes to review.'
        return additions, clashes, ''

    def _plan(self):
        w = self.world
        plan = LectureMembershipPlan()
        attendance = defaultdict(set, {sid: set(ids) for sid, ids in w.attendance.items()})
        missing = []
        reasons = {}
        for subject in sorted(self.lectures, key=lambda subject: self.codes[subject]):
            scheduled = self.subject_allocations[subject]
            for sid, cohorts in sorted(self.enrolled[subject].items()):
                if scheduled & w.attendance[sid]:
                    continue
                key = (subject, sid)
                missing.append(key)
                if scheduled & attendance[sid]:
                    continue
                error = ''
                if len(self.lectures[subject]) != 1:
                    error = 'Multiple lecture activities require individual review.'
                elif not scheduled:
                    error = 'No scheduled lecture exists.'
                elif sid in w.followers:
                    error = 'Explicit follows control this student\'s timetable.'
                elif len(cohorts) != 1:
                    error = 'Conflicting current enrollment/cohort records.'
                if error:
                    reasons[key] = error
                    continue
                cohort = next(iter(cohorts))
                pad = cohort[1] == 'PAD'
                groups = [gid for gid in self.lecture_groups[subject]
                          if (w.groups[gid]['short_name'] == f'{self.codes[subject]}_PAD' if pad else
                              not is_pad_group_name(w.groups[gid]['short_name'])
                              and not w.groups[gid]['short_name'].startswith('EX')
                              and self._cohort(w.groups[gid]['short_name']) == cohort)]
                if len(groups) != 1:
                    reasons[key] = 'No unique scheduled lecture group for this enrollment/cohort.'
                    continue
                gid = groups[0]
                additions, clashes, error = self.membership_effect(gid, sid, cohort, attendance)
                if error:
                    reasons[key] = error
                    continue
                plan.additions.append({'subject': self.codes[subject], 'student': sid, 'group': gid,
                                       'allocations': sorted(additions)})
                plan.new_clashes.extend({'student': sid, 'first': first, 'second': second} for first, second in clashes)
                attendance[sid].update(additions)
        for subject, sid in missing:
            row = {'subject': self.codes[subject], 'student': sid}
            if self.subject_allocations[subject] & attendance[sid]:
                plan.restored.append(row)
            else:
                plan.remaining.append({**row, 'reason': reasons[(subject, sid)]})
        return plan

    def _commit(self, plan):
        if not plan.additions:
            return
        by_group = defaultdict(set)
        for row in plan.additions:
            by_group[row['group']].add(row['student'])
        for gid, students in sorted(by_group.items()):
            group = Group.objects.get(pk=gid)
            group.students.add(*sorted(students))
            size = max(group.size or 0, group.students.count())
            if group.size != size:
                group.size = size
                group.save(update_fields=['size'])
        expected = {(sid, aid) for sid, ids in self.world.attendance.items() for aid in ids}
        expected.update((row['student'], aid) for row in plan.additions for aid in row['allocations'])
        after = LateExerciseGroupAssigner(self.timetable)
        after._load()
        actual = {(sid, aid) for sid, ids in after.attendance.items() for aid in ids}
        if actual != expected:
            raise ValueError('Unexpected attendance change while preparing lecture memberships; rolled back.')
