"""Add exercise groups for late enrollment without rebuilding published groups."""

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass, field
import re

from django.db.models import Q
from django.utils.translation import gettext as _

from friprosveta.models import Activity, Student, StudentEnrollment
from friprosveta.services.group_assignment_safety import locked_timetable
from friprosveta.services.pad_groups import is_pad_group_name
from friprosveta.services.lecture_memberships import LectureMembershipPreparer
from timetable.models import Activity as BaseActivity, ActivityRealization, Allocation, Group, Timetable


@dataclass
class NewExerciseGroup:
    activity_id: int
    subject_code: str
    parent_id: int
    name: str
    short_name: str
    size: int
    students: list[int]
    group_id: int | None = None


@dataclass
class MembershipAddition:
    activity_id: int
    group_id: int
    students: list[int]


@dataclass
class LateGroupPreparationResult:
    new_groups: list[NewExerciseGroup] = field(default_factory=list)
    additions: list[MembershipAddition] = field(default_factory=list)
    parent_additions: list[MembershipAddition] = field(default_factory=list)
    parent_sizes: dict[int, int] = field(default_factory=dict)
    skipped: list[dict] = field(default_factory=list)
    warnings: list[dict] = field(default_factory=list)
    missing_memberships: int = 0
    already_grouped: int = 0
    unscheduled_activities: list[int] = field(default_factory=list)

    @property
    def prepared_memberships(self):
        return sum(len(group.students) for group in self.new_groups) + sum(
            len(addition.students) for addition in self.additions
        )


class LateExerciseGroupPreparer:
    def __init__(self, timetable, *, subjects=None, sizes=None):
        self.timetable = timetable
        self.subjects = set(subjects or ())
        self.sizes = {'LV': 15, 'AV': 30, 'LAB': 15}
        self.sizes.update(sizes or {})
        if set(self.sizes) != {'LV', 'AV', 'LAB'} or any(
                not isinstance(value, int) or isinstance(value, bool) or value <= 0
                for value in self.sizes.values()):
            raise ValueError(_('Exercise group sizes must be positive integers for LV, AV and LAB.'))

    def run(self, *, apply=False):
        if not apply:
            self._load()
            return self._plan()
        with locked_timetable(self.timetable):
            self._load()
            original = deepcopy(self.state)
            result = self._plan()
            self._load()
            if self.state != original:
                raise ValueError(_('Enrollment or group data changed during preparation; rolled back.'))
            expected = self._apply(result, original)
            self._load()
            if self.state != expected:
                raise ValueError(_('Unexpected enrollment, membership or placement change during apply; rolled back.'))
            return result

    def _load(self):
        tt = Timetable.objects.get(pk=self.timetable.pk)
        self.timetable = tt
        if not tt.activityset_id or not tt.groupset_id:
            raise ValueError(_('Timetable must have an activity set and group set.'))
        if Timetable.objects.filter(activityset_id=tt.activityset_id).exclude(pk=tt.pk).filter(
                own_allocations__isnull=False).exists():
            raise ValueError(_('This activity set is shared with another scheduled timetable; group preparation is ambiguous.'))

        activity_rows = list(Activity.objects.filter(activityset=tt.activityset).order_by('pk').values(
            'id', 'type', 'subject_id', 'subject__code', 'subject__name',
        ))
        known = {row['subject__code'] for row in activity_rows}
        if self.subjects - known:
            raise ValueError(_('Courses not in this timetable: {}.').format(', '.join(sorted(self.subjects - known))))
        self.activities = {row['id']: row for row in activity_rows}
        self.exercises = {aid: row for aid, row in self.activities.items()
                          if row['type'] in self.sizes and
                          (not self.subjects or row['subject__code'] in self.subjects)}
        scoped_ids = list(self.activities)
        linked_groups = BaseActivity.groups.through.objects.filter(activity_id__in=scoped_ids).values('group_id')
        group_rows = list(Group.objects.filter(
            Q(groupset_id=tt.groupset_id) | Q(pk__in=linked_groups)
        ).order_by('pk').values('id', 'groupset_id', 'parent_id', 'name', 'short_name', 'size', 'visible_in_navigation'))
        self.groups = {row['id']: row for row in group_rows}
        group_ids = set(self.groups)
        links = list(BaseActivity.groups.through.objects.filter(group_id__in=group_ids)
                     .order_by('activity_id', 'group_id').values_list('activity_id', 'group_id'))
        self.activity_groups = defaultdict(set)
        self.group_activities = defaultdict(set)
        for aid, gid in links:
            self.activity_groups[aid].add(gid)
            self.group_activities[gid].add(aid)
        realization_links = list(ActivityRealization.groups.through.objects.filter(group_id__in=group_ids)
                                 .order_by('activityrealization_id', 'group_id')
                                 .values_list('activityrealization_id', 'group_id'))
        linked_rids = {rid for rid, _gid in realization_links}
        realization_rows = list(ActivityRealization.objects.filter(
            Q(activity__activityset_id=tt.activityset_id) | Q(pk__in=linked_rids)
        ).order_by('pk').values_list('pk', 'activity_id'))
        self.realization_activity = dict(realization_rows)
        self.group_realizations = defaultdict(set)
        for rid, gid in realization_links:
            self.group_realizations[gid].add(rid)
        allocation_rows = list(Allocation.objects.filter(activityRealization_id__in=self.realization_activity)
                               .order_by('pk').values_list('pk', 'timetable_id', 'activityRealization_id',
                                                          'day', 'start', 'classroom_id'))
        self.allocated_rids = {row[2] for row in allocation_rows}
        self.scheduled_aids = {self.realization_activity[row[2]] for row in allocation_rows if row[1] == tt.pk}
        enrollments = list(StudentEnrollment.objects.filter(groupset_id=tt.groupset_id)
                           .order_by('pk').values('id', 'student_id', 'subject_id', 'study_id',
                                                'study__short_name', 'classyear', 'enrollment_type'))
        self.enrollments = defaultdict(lambda: defaultdict(set))
        for enrollment in enrollments:
            if enrollment['study__short_name'] == 'PAD':
                continue
            self.enrollments[enrollment['subject_id']][enrollment['student_id']].add(
                (enrollment['classyear'], enrollment['study__short_name'])
            )
        student_ids = {row['student_id'] for row in enrollments}
        self.students = dict(Student.objects.filter(pk__in=student_ids).order_by('pk')
                             .values_list('pk', 'studentId'))
        memberships = list(Student.groups.through.objects.filter(group_id__in=group_ids)
                           .order_by('group_id', 'student_id').values_list('group_id', 'student_id'))
        self.members = defaultdict(set)
        for gid, sid in memberships:
            self.members[gid].add(sid)
        follows = list(Student.follows.through.objects.filter(student_id__in=student_ids)
                       .order_by('student_id', 'activityrealization_id')
                       .values_list('student_id', 'activityrealization_id'))
        self.followers = {sid for sid, _rid in follows}
        self.state = {
            'timetable': (tt.pk, tt.activityset_id, tt.groupset_id, tt.preferenceset_id),
            'activities': activity_rows, 'groups': group_rows, 'activity_links': links,
            'realizations': realization_rows, 'realization_links': realization_links,
            'allocations': allocation_rows, 'enrollments': enrollments,
            'students': sorted(self.students.items()), 'memberships': memberships, 'follows': follows,
        }

    @staticmethod
    def _cohort(group):
        parts = group['short_name'].split('_')
        try:
            return int(parts[0]), parts[1]
        except (ValueError, IndexError):
            return None

    @staticmethod
    def _ordinary(group):
        return not group['short_name'].startswith('EX') and not is_pad_group_name(group['short_name'])

    def _student_order(self, students):
        return sorted(students, key=lambda sid: (self.students.get(sid, ''), sid))

    def _new_groups(self, result, aid, parent_id, students, used_names):
        activity = self.activities[aid]
        kind = activity['type']
        parent = self.groups[parent_id]
        remaining = self._student_order(students)
        suffix_code = re.sub(r'[^0-9A-Za-z-]', '-', activity['subject__code'])
        index = 1
        while remaining:
            batch, remaining = remaining[:self.sizes[kind]], remaining[self.sizes[kind]:]
            while True:
                suffix = '_{}_{}_{}'.format(kind, suffix_code, str(index).zfill(2))
                short_name = parent['short_name'][:64 - len(suffix)] + suffix
                index += 1
                if short_name not in used_names:
                    break
            used_names.add(short_name)
            result.new_groups.append(NewExerciseGroup(
                activity_id=aid, subject_code=activity['subject__code'], parent_id=parent_id,
                name=_('{}, {} {}, late group {}').format(parent['name'][:180], kind, activity['subject__code'], index - 1)[:255],
                short_name=short_name, size=len(batch), students=batch,
            ))

    def _plan(self):
        result = LateGroupPreparationResult()
        self.lecture_planner = LectureMembershipPreparer(self.timetable)
        self.lecture_planner._load()
        world = self.lecture_planner.world
        attending = defaultdict(set)
        for sid, allocations in world.attendance.items():
            for alloc in allocations:
                row = world.allocations[alloc]
                if row['timetable'] == self.timetable.pk:
                    attending[row['activity']].add(sid)
        used_names = {group['short_name'] for group in self.groups.values()
                      if group['groupset_id'] == self.timetable.groupset_id}
        pools = defaultdict(list)
        for aid, activity in self.exercises.items():
            pools[(activity['subject_id'], activity['type'])].append(aid)
        for (subject_id, kind), aids in sorted(pools.items()):
            aid = aids[0]
            activity = self.activities[aid]
            relevant_groups = set(self.activity_groups[aid])
            relevant_groups.update(gid for gid, rids in self.group_realizations.items()
                                   if any(self.realization_activity[rid] == aid for rid in rids))
            # Studis can change a former PAD student to regular enrollment.
            # Retained PAD memberships do not provide exercise coverage.
            covered = set()
            partial_origins = defaultdict(set)
            for gid in relevant_groups:
                if is_pad_group_name(self.groups[gid]['short_name']):
                    continue
                members = self.members[gid]
                # Partial completion leaves original shared memberships intact.
                # Isolate the remaining students into an additional unplaced
                # group so a later authorized cycle can receive them safely.
                mixed = members & attending[aid] and members - attending[aid] - self.followers
                covered.update(members & attending[aid] if mixed else members)
                if mixed:
                    for sid in members - attending[aid] - self.followers:
                        partial_origins[sid].add(gid)
            for gid in sorted(relevant_groups):
                group = self.groups[gid]
                if not self._ordinary(group) or not self.members[gid]:
                    continue
                reasons = []
                if group['size'] is None or group['size'] <= 0:
                    reasons.append(_('occupied group has no positive declared size'))
                elif len(self.members[gid]) > group['size']:
                    reasons.append(_('membership exceeds declared group size'))
                if any(sid not in self.enrollments[subject_id] for sid in self.members[gid]):
                    reasons.append(_('existing group contains unenrolled students'))
                for reason in reasons:
                    result.warnings.append({'activity': aid, 'group': gid, 'reason': reason})
            exchange = set()
            for gid, group in self.groups.items():
                linked_activities = self.group_activities[gid] | {
                    self.realization_activity[rid] for rid in self.group_realizations[gid]
                }
                if group['short_name'].startswith('EX') and any(
                    self.activities.get(linked, {}).get('subject_id') == subject_id
                    for linked in linked_activities
                ):
                    exchange.update(self.members[gid])
            missing_by_cohort = defaultdict(list)
            partial_by_parent = defaultdict(list)
            for sid, cohorts in sorted(self.enrollments[subject_id].items()):
                if sid in covered:
                    result.already_grouped += 1
                    continue
                if sid in exchange:
                    continue
                result.missing_memberships += 1
                reason = ''
                if len(aids) != 1:
                    reason = _('multiple exercise activities for this course/type')
                elif sid in self.followers:
                    reason = _('explicit follows require attendance review')
                elif len(cohorts) != 1:
                    reason = _('conflicting study/year enrollment records')
                else:
                    cohort = next(iter(cohorts))
                    if cohort[0] <= 0 or not cohort[1]:
                        reason = _('missing study/year cohort')
                    elif partial_origins[sid]:
                        origins = partial_origins[sid]
                        if len(origins) != 1:
                            reason = _('multiple existing exercise lineages require review')
                        else:
                            parent_id = next(iter(origins))
                            parent = self.groups[parent_id]
                            if (parent['groupset_id'] != self.timetable.groupset_id or
                                    not self._ordinary(parent) or self._cohort(parent) != cohort):
                                reason = _('existing exercise lineage does not match current enrollment')
                            else:
                                partial_by_parent[parent_id].append(sid)
                    else:
                        missing_by_cohort[cohort].append(sid)
                if reason:
                    result.skipped.append({'activity': aid, 'student': sid, 'reason': reason})
            for parent_id, students in sorted(partial_by_parent.items()):
                # Inherit the original exercise group's rules, including tags
                # and availability, rather than bypassing them via its parent.
                self._new_groups(result, aid, parent_id, students, used_names)
            parents = defaultdict(list)
            for lecture_id, lecture in self.activities.items():
                if lecture['type'] == 'P' and lecture['subject_id'] == subject_id:
                    for gid in self.activity_groups[lecture_id]:
                        group = self.groups[gid]
                        if group['groupset_id'] == self.timetable.groupset_id and self._ordinary(group):
                            parents[self._cohort(group)].append(gid)
            for cohort, students in sorted(missing_by_cohort.items()):
                parent_ids = set(parents[cohort])
                if len(parent_ids) != 1:
                    for sid in students:
                        result.skipped.append({'activity': aid, 'student': sid,
                                               'reason': _('missing or ambiguous course lecture/cohort parent')})
                    continue
                parent_id = next(iter(parent_ids))
                remaining = self._student_order(students)
                for gid in sorted(relevant_groups):
                    group = self.groups[gid]
                    rids = self.group_realizations[gid]
                    if (group['groupset_id'] != self.timetable.groupset_id or
                            group['parent_id'] != parent_id or not self._ordinary(group) or
                            self.group_activities[gid] != {aid} or len(rids) > 1 or
                            any(rid in self.allocated_rids or self.realization_activity[rid] != aid for rid in rids)):
                        continue
                    if not group['size'] or group['size'] < 0 or any(
                            sid not in self.enrollments[subject_id] for sid in self.members[gid]):
                        continue
                    spare = max(0, group['size'] - len(self.members[gid]))
                    additions, remaining = remaining[:spare], remaining[spare:]
                    if additions:
                        result.additions.append(MembershipAddition(aid, gid, additions))
                self._new_groups(result, aid, parent_id, remaining, used_names)
            if (any(group.activity_id == aid for group in result.new_groups) or
                    any(addition.activity_id == aid for addition in result.additions)) and aid not in self.scheduled_aids:
                result.unscheduled_activities.append(aid)
        self._prepare_parents(result)
        return result

    def _prepare_parents(self, result):
        """Mirror eligible exercise members into their course's lecture cohort."""
        planned = defaultdict(set)
        for aid, exercise in self.exercises.items():
            subject_id = exercise['subject_id']
            lectures = {lecture_id for lecture_id, lecture in self.activities.items()
                        if lecture['type'] == 'P' and lecture['subject_id'] == subject_id}
            if not lectures:
                continue
            for gid in self.activity_groups[aid]:
                group = self.groups[gid]
                if (group['groupset_id'] != self.timetable.groupset_id or
                        not self._ordinary(group) or
                        self.group_activities[gid] != {aid} or
                        any(self.realization_activity[rid] != aid for rid in self.group_realizations[gid])):
                    continue
                planned[(subject_id, group['parent_id'])].update(self.members[gid])
        for addition in result.additions:
            planned[(self.activities[addition.activity_id]['subject_id'],
                     self.groups[addition.group_id]['parent_id'])].update(addition.students)
        for group in result.new_groups:
            planned[(self.activities[group.activity_id]['subject_id'], group.parent_id)].update(group.students)

        parents_to_add = defaultdict(set)
        parent_lectures = {}
        for (subject_id, parent_id), student_ids in sorted(planned.items()):
            parent = self.groups.get(parent_id)
            if parent is None or parent['groupset_id'] != self.timetable.groupset_id or not self._ordinary(parent):
                continue
            # Core curricula deliberately reuse one parent on several lectures.
            # Adding a member there changes attendance on *every* linked course,
            # so require a matching enrollment/cohort on every one of them.
            lecture_ids = self.group_activities[parent_id]
            if not lecture_ids or any(aid not in self.activities or self.activities[aid]['type'] != 'P'
                                      for aid in lecture_ids):
                continue
            linked_subjects = {self.activities[aid]['subject_id'] for aid in lecture_ids}
            if (subject_id not in linked_subjects or None in linked_subjects or
                    any(self.realization_activity[rid] not in lecture_ids
                        for rid in self.group_realizations[parent_id])):
                continue
            cohort = self._cohort(parent)
            if cohort is None:
                continue
            eligible = {sid for sid in student_ids - self.followers
                        if all(self.enrollments[linked_subject].get(sid) == {cohort}
                               for linked_subject in linked_subjects)}
            parents_to_add[parent_id].update(eligible)
            parent_lectures[parent_id] = min(lecture_ids)

        lectures = self.lecture_planner
        attendance = defaultdict(set, {sid: set(ids) for sid, ids in lectures.world.attendance.items()})
        for parent_id, students in sorted(parents_to_add.items()):
            parent = self.groups[parent_id]
            missing = []
            for sid in self._student_order(students - self.members[parent_id]):
                additions, _clashes, error = lectures.membership_effect(parent_id, sid, self._cohort(parent), attendance)
                if error:
                    result.warnings.append({'activity': parent_lectures[parent_id], 'group': parent_id,
                                            'student': sid, 'reason': error})
                    continue
                missing.append(sid)
                attendance[sid].update(additions)
            if not missing:
                continue
            result.parent_additions.append(MembershipAddition(parent_lectures[parent_id], parent_id, missing))
            result.parent_sizes[parent_id] = max(parent['size'] or 0, len(self.members[parent_id]) + len(missing))

    def _apply(self, result, original):
        expected = deepcopy(original)
        for addition in result.additions:
            group = Group.objects.get(pk=addition.group_id)
            group.students.add(*addition.students)
            expected['memberships'].extend((group.pk, sid) for sid in addition.students)
        for proposed in result.new_groups:
            group = Group.objects.create(
                groupset_id=self.timetable.groupset_id, parent_id=proposed.parent_id,
                name=proposed.name, short_name=proposed.short_name, size=proposed.size,
            )
            BaseActivity.objects.get(pk=proposed.activity_id).groups.add(group)
            group.students.add(*proposed.students)
            proposed.group_id = group.pk
            expected['groups'].append({
                'id': group.pk, 'groupset_id': group.groupset_id, 'parent_id': group.parent_id,
                'name': group.name, 'short_name': group.short_name, 'size': group.size,
                'visible_in_navigation': group.visible_in_navigation,
            })
            expected['activity_links'].append((proposed.activity_id, group.pk))
            expected['memberships'].extend((group.pk, sid) for sid in proposed.students)
        for addition in result.parent_additions:
            Group.objects.get(pk=addition.group_id).students.add(*addition.students)
            expected['memberships'].extend((addition.group_id, sid) for sid in addition.students)
        for gid, size in result.parent_sizes.items():
            Group.objects.filter(pk=gid).update(size=size)
            for row in expected['groups']:
                if row['id'] == gid:
                    row['size'] = size
                    break
        expected['groups'].sort(key=lambda row: row['id'])
        expected['activity_links'].sort()
        expected['memberships'].sort()
        return expected
