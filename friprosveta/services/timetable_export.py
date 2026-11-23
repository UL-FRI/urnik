"""CSV export of a timetable: its allocations, structure and the constraints teachers fill in during najave.

Only personal data is pseudonymized: students and teachers get random per-export IDs, and their names,
student numbers, codes and e-mail addresses are left out unless ``anonymize=False``. Subjects, rooms,
groups and activities keep their real names and database IDs.

Najave constraints are what a teacher enters on their preference page: activity time preferences,
equipment requirements and lecture split per activity (``activities.lecture_split``), course
remote-delivery declarations, and free-text comments. Comments often name people, so ``teacher_comments``
only has rows when ``anonymize=False``.

Constraints schedulers add on the solver setup pages are exported too: solver constraints and their
targets, activity order (before) relations, study modules, manual activities, activity-type time
restrictions, teacher and realization scheduling windows, group time preferences, objective weights and
the scheduling scope (``activities.ready_to_schedule``). Other solver inputs set elsewhere (admin, group and
tag preference pages) are exported as well: teacher-wide time preferences, teacher and group value
preferences, tags with their members and preferences, activity no-overlap links, activity locations,
required rooms and per-student resources, room attributes, and allocations of respected timetables.

Study modules: for each active module, realizations of the module's activities must not overlap each
other, nor realizations of the active modules it is linked to in ``module_no_overlap`` (symmetrical, so
each pair is written once, lower ID first); inactive modules are exported with ``active=0`` and ignored
by the solver.

``CONSTRAINTS.md`` (from ``timetable_export_constraints.md`` next to this module) is copied into every
export: a plain-language description of the rules the solver applies in code and of how it reads
each exported constraint file.
"""

import csv
import os
import secrets
import shutil
import tempfile
from pathlib import Path

from django.db.models import Q

from friprosveta import models as fm
from timetable import models as tm

CONSTRAINTS_DESCRIPTION = Path(__file__).with_name('timetable_export_constraints.md')
SOLVER_WEIGHT_FIELDS = ('scheduling_window_weight', 'lecture_grid_alignment_weight', 'consecutive_teacher_room_weight',
                        'room_adjacency_weight', 'lecture_back_to_back_penalty')


class Pseudonyms:
    def __init__(self, kind):
        self.kind, self.ids = kind, {}

    def __call__(self, pk):
        if pk not in self.ids:
            self.ids[pk] = '{}_{}'.format(self.kind, secrets.token_hex(8))
        return self.ids[pk]


def is_placeholder(teacher):
    """``PROSTO, PROSTO`` marks an unassigned teacher slot, not a person (same rule as the solver)."""
    user = teacher.user
    return bool(user) and user.first_name.strip().casefold() == 'prosto' and user.last_name.strip().casefold() == 'prosto'


def end_time(start, hours):
    hour, minute = map(int, start.split(':'))
    return '{:02d}:{:02d}'.format(hour + hours, minute)


class TimetableExporter:
    def __init__(self, timetable, directory, anonymize=True):
        self.tt, self.directory, self.anonymize = timetable, directory, anonymize
        self.student, self.teacher = Pseudonyms('student'), Pseudonyms('teacher')
        self.count = 0

    def write(self, name, columns, rows):
        path = self.directory / (name + '.csv')
        with path.open('x', encoding='utf-8', newline='') as output:
            path.chmod(0o600)  # Contains pseudonymized personal data; keep it private to the owner.
            writer = csv.writer(output, lineterminator='\n')
            writer.writerow(columns)
            writer.writerows(rows)
        self.count += 1

    def run(self):
        tt, prefset = self.tt, self.tt.preferenceset
        activities = list(fm.Activity.objects.filter(activityset=tt.activityset).select_related(
            'subject').prefetch_related('requirements', 'teachers', 'locations', 'required_rooms', 'mustNotOverlap',
                                        'before').order_by('pk'))
        realizations = list(tm.ActivityRealization.objects.filter(activity__activityset=tt.activityset).prefetch_related(
            'teachers', 'groups').order_by('pk'))
        groups = list(tm.Group.objects.filter(groupset=tt.groupset).order_by('pk'))
        allocations = list(tm.Allocation.objects.filter(timetable=tt).select_related(
            'activityRealization__activity').order_by('pk'))
        time_preferences = list(tm.TeacherActivityTimePreference.objects.filter(
            preferenceset=prefset, activity__activityset=tt.activityset).order_by('pk')) if prefset else []
        comments = list(tm.TeacherDescriptivePreference.objects.filter(
            preferenceset=prefset, typename='COMMENT').exclude(value='').order_by('pk')) if prefset else []
        deliveries = list(tm.CourseExerciseDeliveryPreference.objects.filter(timetable=tt).select_related(
            'subject').prefetch_related('online_realizations').order_by('pk'))
        modules = list(tm.StudyModule.objects.filter(timetable=tt).prefetch_related(
            'activities', 'non_overlapping_with').order_by('pk'))
        rules = list(tm.SolverConstraint.objects.filter(timetable=tt).prefetch_related(
            'activities', 'realizations', 'teachers', 'groups', 'classrooms').order_by('pk'))
        manual = list(fm.ManualActivity.objects.filter(timetable=tt).select_related('subject', 'lecture_type').prefetch_related(
            'teachers', 'groups', 'locations', 'requirements', 'required_rooms').order_by('pk'))
        teacher_windows = list(fm.TeacherSchedulingWindow.objects.filter(timetable=tt).order_by('pk'))
        realization_windows = list(fm.ActivityRealizationSchedulingWindow.objects.filter(timetable=tt).order_by('pk'))
        type_restrictions = list(fm.ActivityTypeSchedulingRestriction.objects.filter(timetable=tt).order_by('pk'))
        group_preferences = list(tm.GroupTimePreference.objects.filter(
            preferenceset=prefset, group__groupset=tt.groupset).order_by('pk')) if prefset else []
        weights = fm.SolverWeightSettings.objects.filter(timetable=tt).first()
        respected = list(tm.Allocation.objects.filter(timetable__in=tt.respects.all()).select_related(
            'timetable', 'activityRealization__activity').prefetch_related(
            'activityRealization__teachers', 'activityRealization__groups').order_by('pk'))
        per_student = list(tm.NRequirementsPerStudent.objects.filter(activity__activityset=tt.activityset).order_by('pk'))

        # Subjects and teachers referenced by anything exported.
        subjects = {a.subject for a in activities} | {d.subject for d in deliveries}
        teacher_ids = {t.pk for r in realizations for t in r.teachers.all()}
        teacher_ids |= {p.teacher_id for p in time_preferences}
        teacher_ids |= {t.pk for a in activities for t in a.teachers.all()}
        teacher_ids |= {t.pk for r in rules for t in r.teachers.all()} | {t.pk for m in manual for t in m.teachers.all()}
        teacher_ids |= {v.teacher_id for v in teacher_windows}
        teacher_ids |= {t.pk for a in respected for t in a.activityRealization.teachers.all()}
        comments = [c for c in comments if c.teacher_id in teacher_ids]
        teachers = tm.Teacher.objects.filter(pk__in=teacher_ids).select_related('user').order_by('pk')
        memberships = list(fm.Student.groups.through.objects.filter(group__groupset=tt.groupset).values_list(
            'student_id', 'group_id'))
        follows = list(fm.Student.follows.through.objects.filter(
            activityrealization__activity__activityset=tt.activityset).values_list('student_id', 'activityrealization_id'))
        student_ids = {sid for sid, _ in memberships} | {sid for sid, _ in follows}
        students = fm.Student.objects.filter(pk__in=student_ids)
        rooms = list(tt.classrooms.select_related('location').prefetch_related(
            'n_resources', 'supported_activity_types', 'activity_start_times').order_by('pk')) if tt.classroomset_id else []
        resource_ids = {r.pk for a in activities for r in a.requirements.all()}
        resource_ids |= {v.resource_id for room in rooms for v in room.n_resources.all()}
        resource_ids |= {r.pk for m in manual for r in m.requirements.all()}
        resource_ids |= {v.resource_id for v in per_student}
        location_ids = {r.location_id for r in rooms} | {v.pk for a in activities for v in a.locations.all()}
        location_ids |= {v.pk for m in manual for v in m.locations.all()}
        activity_ids, realization_ids = {a.pk for a in activities}, {r.pk for r in realizations}
        group_ids = {g.pk for g in groups}
        tags = list(tm.Tag.objects.filter(
            Q(activities__in=activity_ids) | Q(activity_realizations__in=realization_ids) | Q(groups__in=group_ids)
            | Q(teachers__in=teacher_ids)).distinct().prefetch_related(
            'activities', 'activity_realizations', 'groups', 'teachers').order_by('pk'))
        tag_ids = {t.pk for t in tags}

        w = self.write
        w('timetable', ['slug', 'name', 'start', 'end', 'anonymized'],
          [(tt.slug, tt.name, tt.start, tt.end, int(self.anonymize))])
        w('subjects', ['subject_code', 'name'], sorted((s.code, s.name) for s in subjects))
        w('locations', ['location_id', 'name'],
          tm.Location.objects.filter(pk__in=location_ids).order_by('pk').values_list('pk', 'name'))
        w('rooms', ['room_id', 'short_name', 'name', 'capacity', 'location_id', 'is_virtual', 'allow_overlaps',
                    'minimum_realization_size'],
          ((r.pk, r.short_name, r.name, r.capacity, r.location_id, int(r.is_virtual), int(r.allow_overlaps),
            r.minimum_realization_size) for r in rooms))
        w('room_activity_types', ['room_id', 'activity_type'],
          ((r.pk, v.activity_type) for r in rooms for v in r.supported_activity_types.all()))
        w('room_allowed_starts', ['room_id', 'activity_type', 'start'],
          ((r.pk, v.activity_type, v.start) for r in rooms for v in r.activity_start_times.all()))
        w('resources', ['resource_id', 'name'],
          tm.Resource.objects.filter(pk__in=resource_ids).order_by('pk').values_list('pk', 'name'))
        w('room_resources', ['room_id', 'resource_id', 'quantity'],
          ((r.pk, v.resource_id, v.n) for r in rooms for v in r.n_resources.all()))
        w('groups', ['group_id', 'short_name', 'name', 'parent_group_id', 'size'],
          ((g.pk, g.short_name, g.name, g.parent_id or '', g.size) for g in groups))

        personal = [] if self.anonymize else ['code', 'first_name', 'last_name', 'email']
        w('teachers', ['teacher_id', 'is_placeholder', *personal], (
            (self.teacher(t.pk), int(is_placeholder(t)), *([] if self.anonymize else [
                t.code, t.user.first_name if t.user else '', t.user.last_name if t.user else '',
                t.user.email if t.user else ''])) for t in teachers))
        personal = [] if self.anonymize else ['student_number', 'name', 'surname', 'email']
        w('students', ['student_id', *personal], sorted(
            (self.student(s.pk), *([] if self.anonymize else [s.studentId, s.name, s.surname, s.upn or '']))
            for s in students))
        w('student_groups', ['student_id', 'group_id'], sorted((self.student(s), g) for s, g in memberships))
        w('student_follows', ['student_id', 'realization_id'], sorted((self.student(s), r) for s, r in follows))

        w('activities', ['activity_id', 'subject_code', 'name', 'short_name', 'type', 'duration_hours', 'lecture_split',
                         'ready_to_schedule'],
          ((a.pk, a.subject.code, a.name, a.short_name, a.type, a.duration, a.lecture_split, int(a.ready_to_schedule))
           for a in activities))
        w('realizations', ['realization_id', 'activity_id', 'intended_size'],
          ((r.pk, r.activity_id, r.intended_size) for r in realizations))
        w('realization_teachers', ['realization_id', 'teacher_id'],
          ((r.pk, self.teacher(t.pk)) for r in realizations for t in r.teachers.all()))
        w('realization_groups', ['realization_id', 'group_id'],
          ((r.pk, g.pk) for r in realizations for g in r.groups.all()))
        w('allocations', ['allocation_id', 'realization_id', 'room_id', 'day', 'start', 'end'], (
            (a.pk, a.activityRealization_id, a.classroom_id or '', a.day, a.start,
             end_time(a.start, a.activityRealization.activity.duration)) for a in allocations))

        w('activity_locations', ['activity_id', 'location_id'],
          ((a.pk, v.pk) for a in activities for v in a.locations.all()))
        w('activity_required_rooms', ['activity_id', 'room_id'],
          ((a.pk, v.pk) for a in activities for v in a.required_rooms.all()))
        w('activity_resources_per_student', ['activity_id', 'resource_id', 'quantity_per_student'],
          ((v.activity_id, v.resource_id, v.n) for v in per_student))
        w('respected_allocations', ['allocation_id', 'timetable_slug', 'realization_id', 'activity_name', 'room_id',
                                    'day', 'start', 'end'],
          ((a.pk, a.timetable.slug, a.activityRealization_id, a.activityRealization.activity.name, a.classroom_id or '',
            a.day, a.start, end_time(a.start, a.activityRealization.activity.duration)) for a in respected))
        w('respected_allocation_attendees', ['allocation_id', 'attendee_type', 'attendee_id'], (
            (a.pk, *item) for a in respected for item in (
                *(('teacher', self.teacher(t.pk)) for t in a.activityRealization.teachers.all()),
                *(('group', g.pk) for g in a.activityRealization.groups.all()))))

        # Najave constraints.
        w('activity_time_preferences', ['teacher_id', 'activity_id', 'day', 'start', 'duration_hours', 'level', 'weight'],
          ((self.teacher(p.teacher_id), p.activity_id, p.day, p.start, p.duration, p.level, p.weight)
           for p in time_preferences))
        w('activity_requirements', ['activity_id', 'resource_id'],
          ((a.pk, r.pk) for a in activities for r in a.requirements.all()))
        w('course_delivery', ['subject_code', 'announced_cycles', 'online_cycles', 'assignment_confirmed'],
          ((d.subject.code, d.announced_cycles, d.online_cycles, int(d.assignment_confirmed)) for d in deliveries))
        w('online_realizations', ['subject_code', 'realization_id'],
          ((d.subject.code, r.pk) for d in deliveries for r in d.online_realizations.all()))
        # Free text that often names people: only in identified exports.
        w('teacher_comments', ['teacher_id', 'comment'],
          [] if self.anonymize else ((self.teacher(c.teacher_id), c.value) for c in comments))

        # Study-module no-overlap constraints.
        module_ids = {m.pk for m in modules}
        w('study_modules', ['module_id', 'name', 'active'], ((m.pk, m.name, int(m.active)) for m in modules))
        w('module_activities', ['module_id', 'activity_id'],
          sorted((m.pk, a.pk) for m in modules for a in m.activities.all()))
        w('module_no_overlap', ['module_id', 'other_module_id'], sorted(
            {(min(m.pk, o.pk), max(m.pk, o.pk)) for m in modules for o in m.non_overlapping_with.all()
             if o.pk in module_ids}))

        # Solver setup constraints.
        def target(kind, value):
            return kind, self.teacher(value.pk) if kind == 'teacher' else value.pk
        w('solver_constraints', ['constraint_id', 'name', 'type', 'active', 'hard', 'weight', 'value', 'day', 'start'],
          ((r.pk, r.name, r.constraint_type, int(r.active), int(r.hard), r.weight,
            '' if r.value is None else r.value, r.day or '', r.start or '') for r in rules))
        w('solver_constraint_targets', ['constraint_id', 'target_type', 'target_id'], (
            (r.pk, *target(kind, value)) for r in rules for kind, values in (
                ('activity', r.activities.all()), ('realization', r.realizations.all()), ('teacher', r.teachers.all()),
                ('group', r.groups.all()), ('room', r.classrooms.all())) for value in values))
        w('activity_order', ['activity_id', 'before_activity_id'],
          sorted((a.pk, b.pk) for a in activities for b in a.before.all()))
        w('manual_activities', ['manual_id', 'activity_id', 'subject_code', 'type', 'name', 'duration_hours', 'enabled',
                                'fixed_day', 'fixed_start', 'fixed_room_id'],
          ((m.pk, m.activity_id or '', m.subject.code, m.lecture_type.short_name, m.name, m.duration, int(m.enabled),
            m.fixed_day, m.fixed_start, m.fixed_room_id or '') for m in manual))
        w('manual_activity_targets', ['manual_id', 'target_type', 'target_id'], (
            (m.pk, *target(kind, value)) for m in manual for kind, values in (
                ('teacher', m.teachers.all()), ('group', m.groups.all()), ('location', m.locations.all()),
                ('resource', m.requirements.all()), ('room', m.required_rooms.all())) for value in values))
        w('activity_type_restrictions', ['activity_type', 'day', 'start', 'weight'],
          ((v.activity_type, v.day, v.start, v.weight) for v in type_restrictions))
        w('teacher_windows', ['teacher_id', 'day', 'start', 'end', 'unrestricted', 'unavailable', 'weight'],
          ((self.teacher(v.teacher_id), v.day, v.start or '', v.end or '', int(v.unrestricted), int(v.unavailable),
            v.weight) for v in teacher_windows))
        w('realization_windows', ['realization_id', 'day', 'start', 'end', 'unrestricted', 'weight'],
          ((v.realization_id, v.day, v.start or '', v.end or '', int(v.unrestricted), v.weight)
           for v in realization_windows))
        w('group_time_preferences', ['group_id', 'day', 'start', 'duration_hours', 'level', 'weight'],
          ((p.group_id, p.day, p.start, p.duration, p.level, p.weight) for p in group_preferences))
        w('solver_weights', ['term', 'weight', 'customized'], (
            (name, getattr(weights, name) if weights else fm.SolverWeightSettings._meta.get_field(name).default,
             int(weights is not None)) for name in SOLVER_WEIGHT_FIELDS))

        # Other solver inputs (admin, group and tag preference pages).
        w('activity_no_overlap', ['activity_id', 'other_activity_id'], sorted(
            {(min(a.pk, o.pk), max(a.pk, o.pk)) for a in activities for o in a.mustNotOverlap.all()}))
        if prefset:
            teacher_time = tm.TeacherTimePreference.objects.filter(preferenceset=prefset, teacher__in=teacher_ids)
            teacher_value = tm.TeacherValuePreference.objects.filter(preferenceset=prefset, teacher__in=teacher_ids)
            group_value = tm.GroupValuePreference.objects.filter(preferenceset=prefset, group__in=group_ids)
            tag_time = tm.TagTimePreference.objects.filter(preferenceset=prefset, tag__in=tag_ids)
            tag_value = tm.TagValuePreference.objects.filter(preferenceset=prefset, tag__in=tag_ids)
            # COMMENT rows are free text, not rules.
            tag_rules = tm.TagDescriptivePreference.objects.filter(preferenceset=prefset, tag__in=tag_ids).exclude(
                typename='COMMENT')
        else:
            teacher_time = teacher_value = group_value = tag_time = tag_value = tag_rules = []
        w('teacher_time_preferences', ['teacher_id', 'day', 'start', 'duration_hours', 'level', 'weight'],
          ((self.teacher(p.teacher_id), p.day, p.start, p.duration, p.level, p.weight) for p in teacher_time))
        w('teacher_value_preferences', ['teacher_id', 'rule', 'value', 'level', 'weight'],
          ((self.teacher(p.teacher_id), p.name, p.value, p.level, p.weight) for p in teacher_value))
        w('group_value_preferences', ['group_id', 'rule', 'value', 'level', 'weight'],
          ((p.group_id, p.name, p.value, p.level, p.weight) for p in group_value))
        w('tags', ['tag_id', 'name'], ((t.pk, t.name) for t in tags))
        w('tag_members', ['tag_id', 'member_type', 'member_id'], (
            (t.pk, *target(kind, value)) for t in tags for kind, values, allowed in (
                ('activity', t.activities.all(), activity_ids), ('realization', t.activity_realizations.all(), realization_ids),
                ('group', t.groups.all(), group_ids), ('teacher', t.teachers.all(), teacher_ids))
            for value in values if value.pk in allowed))
        w('tag_time_preferences', ['tag_id', 'day', 'start', 'duration_hours', 'level', 'weight'],
          ((p.tag_id, p.day, p.start, p.duration, p.level, p.weight) for p in tag_time))
        w('tag_value_preferences', ['tag_id', 'rule', 'value', 'level', 'weight'],
          ((p.tag_id, p.name, p.value, p.level, p.weight) for p in tag_value))
        w('tag_rules', ['tag_id', 'rule', 'value', 'level', 'weight'],
          ((p.tag_id, p.typename, p.value, p.level, p.weight) for p in tag_rules))

        shutil.copyfile(CONSTRAINTS_DESCRIPTION, self.directory / 'CONSTRAINTS.md')
        (self.directory / 'CONSTRAINTS.md').chmod(0o600)
        return self.count


def export_timetable(timetable_slug, destination, anonymize=True):
    """Write the CSV files into a new directory; nothing is left behind if the export fails."""
    destination = Path(destination).absolute()
    if destination.exists():
        raise ValueError('The output directory already exists; choose a new one.')
    timetable = tm.Timetable.objects.get(slug=timetable_slug)
    with tempfile.TemporaryDirectory(prefix='.timetable-export-', dir=destination.parent) as temporary:
        stage = Path(temporary) / 'export'
        stage.mkdir(mode=0o700)
        count = TimetableExporter(timetable, stage, anonymize=anonymize).run()
        os.rename(stage, destination)
    return count
