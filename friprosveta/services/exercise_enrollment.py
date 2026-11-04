"""Reconcile published exercise attendance with current regular enrollment."""

from dataclasses import dataclass, field

from django.db import transaction

from friprosveta.models import Activity, Student, StudentEnrollment
from friprosveta.services.group_assignment_safety import locked_timetable
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from timetable.models import ActivityRealization, Group


@dataclass
class ExerciseEnrollmentResult:
    removed: list = field(default_factory=list)
    skipped: list = field(default_factory=list)


class ExerciseEnrollmentReconciler:
    def __init__(self, timetable, *, kinds=('LV', 'AV')):
        self.timetable = timetable
        self.kinds = set(kinds)

    def run(self, *, apply=False):
        with locked_timetable(self.timetable):
            result = self._run()
            if not apply:
                transaction.set_rollback(True)
            return result

    def _run(self):
        w = LateExerciseGroupAssigner(self.timetable)
        w._load()
        result = ExerciseEnrollmentResult()
        activities = Activity.objects.filter(activityset=self.timetable.activityset, type__in=self.kinds)
        regular = set(StudentEnrollment.objects.filter(groupset=self.timetable.groupset)
                      .exclude(study__short_name='PAD').values_list('student_id', 'subject_id'))
        processed = {}
        invalid_follows = set()
        for activity in activities.order_by('pk'):
            aid = activity.pk
            if not w.scheduled[aid]:
                continue
            rids = w.realizations[aid]
            if rids & w.foreign_realization_ids:
                result.skipped.append({'activity': aid, 'reason': 'Exercise realizations are allocated in another timetable.'})
                continue
            gids = {gid for rid in rids for gid in w.realization_groups[rid]}
            if gids - w.groups.keys():
                result.skipped.append({'activity': aid, 'reason': 'Exercise groups belong to another group set.'})
                continue
            processed[aid] = activity.subject_id
            for gid in sorted(gids):
                members = w.members[gid]
                retained = {sid for sid in members if (sid, activity.subject_id) in regular}
                if retained == members:
                    continue
                targets = [rid for rid in rids if gid in w.realization_groups[rid]]
                child = None
                if retained:
                    parent = w.groups[gid]
                    suffix = f'_ENR_A{aid}_G{gid}'
                    name = parent['short_name'][:64-len(suffix)] + suffix
                    if Group.objects.filter(groupset=self.timetable.groupset, short_name=name).exists():
                        raise ValueError('Enrollment-reconciled group name is already in use; review its course links.')
                    child = Group.objects.create(groupset=self.timetable.groupset, parent_id=gid,
                        name=f'{activity.subject.code} {activity.type} enrolled students',
                        short_name=name, size=len(retained))
                    child.students.add(*sorted(retained))
                ActivityRealization.groups.through.objects.filter(
                    activityrealization_id__in=targets, group_id=gid).delete()
                if child is not None:
                    ActivityRealization.groups.through.objects.bulk_create([
                        ActivityRealization.groups.through(activityrealization_id=rid, group_id=child.pk)
                        for rid in targets])
                if gid in w.activity_groups[aid]:
                    activity.groups.remove(gid)
                    if child is not None:
                        activity.groups.add(child)
            invalid_follows.update((sid, rid) for sid, rid in w.follow_links
                                   if rid in rids and (sid, activity.subject_id) not in regular)

        for sid in sorted({sid for sid, _rid in invalid_follows}):
            removed_rids = {rid for student, rid in invalid_follows if student == sid}
            remaining = {rid for student, rid in w.follow_links if student == sid} - removed_rids
            if not remaining and ActivityRealization.objects.filter(groups__students__pk=sid).exists():
                # An empty follows relation means "use all groups", not "attend
                # nothing". Do not silently re-enable a different timetable.
                result.skipped.append({'student': sid, 'reason': 'Removing the final explicit follow would re-enable group attendance; review the personal override.'})
                continue
            Student.follows.through.objects.filter(student_id=sid, activityrealization_id__in=removed_rids).delete()

        current = LateExerciseGroupAssigner(self.timetable)
        current._load()
        before = {(sid, alloc) for sid, ids in w.attendance.items() for alloc in ids}
        after = {(sid, alloc) for sid, ids in current.attendance.items() for alloc in ids}
        if after - before:
            raise ValueError('Enrollment cleanup introduced attendance; rolled back.')
        removed = set()
        for sid, alloc in before - after:
            row = w.allocations[alloc]
            subject = processed.get(row['activity'])
            if subject is None or (sid, subject) in regular:
                raise ValueError('Enrollment cleanup changed protected attendance; rolled back.')
            removed.add((row['activity'], row['realization'], sid))
        result.removed = [dict(activity=aid, realization=rid, student=sid)
                          for aid, rid, sid in sorted(removed)]
        return result
