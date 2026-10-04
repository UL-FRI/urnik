"""Studis-backed, course-scoped exercise changes with durable previews/history."""

from collections import Counter, defaultdict
from decimal import Decimal, ROUND_DOWN

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from ortools.sat.python import cp_model
from django.db.models import Q

from frinajave.models import ACTIVITY_TEACHERS_SIZE, CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import (
    Activity, CycleChangeProposal, CycleReconciliationSettings, ExerciseCycleMetadata, Student, Subject,
)
from friprosveta.services.cycle_constraints import group_can_attend, overlap, slot_errors
from friprosveta.services.cycle_source import digest, refresh_cycle_source
from friprosveta.services.cycle_rounding import rounded_teaching_credits, SHARE_PRECISION
from friprosveta.services.group_assignment_safety import EffectiveSectionCapacity, _lock_rows, locked_timetable
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from timetable.models import (
    ActivityRealization, Allocation, Group, GroupTimePreference, SolverConstraint,
    StudyModule, TagDescriptivePreference, TagTimePreference, TagValuePreference,
    Teacher, TeacherTimePreference, TeacherValuePreference, Timetable, TimetableSet,
    TradeRequest, Tag, WEEKDAYS, WORKHOURS,
)


class CycleBlocked(ValueError):
    pass


def can_manage(user, subject):
    return user.is_staff or subject.managers.filter(user_id=user.pk).exists()


def accessible_subjects(user, timetable):
    from django.db.models import Q
    from friprosveta.models import Subject
    query = Subject.objects.filter(activities__activityset=timetable.activityset)
    if user.is_staff:
        return query.distinct()
    current_activities = Activity.objects.filter(activityset=timetable.activityset)
    return query.filter(
        Q(managers__user=user)
        | Q(pk__in=current_activities.filter(teachers__user=user).values("subject_id"))
        | Q(pk__in=current_activities.filter(realizations__teachers__user=user).values("subject_id"))
        | Q(code__in=TeacherSubjectCycles.objects.filter(
            timetable_set__timetables=timetable, cycles__gt=0,
            teacher_code__in=Teacher.objects.filter(user=user).values("code")
        ).values("subject_code"))
    ).distinct()


def _normalize_shares(shares):
    try:
        normalized = {str(int(tid)): Decimal(str(value)) for tid, value in shares.items()}
        if not normalized or any(not n.is_finite() or n <= 0 for n in normalized.values()):
            raise ValueError
        return normalized
    except (ValueError, TypeError, ArithmeticError) as error:
        raise CycleBlocked(_("Teaching shares must be positive decimal credits keyed by teacher ID.")) from error


class CycleReconciler:
    def __init__(self, timetable, subject, user):
        self.timetable = Timetable.objects.get(pk=timetable.pk)
        self.subject = subject
        self.user = get_user_model().objects.get(pk=user.pk)
        if not self.user.is_authenticated or not accessible_subjects(self.user, self.timetable).filter(pk=subject.pk).exists():
            raise PermissionDenied
        self.manager = can_manage(self.user, subject)
        self.actor_teacher = Teacher.objects.filter(user_id=self.user.pk).first()
        self.config = CycleReconciliationSettings.objects.filter(timetable=self.timetable).first()
        if self.config is None:
            raise CycleBlocked(_("An operator must configure the Studis academic year, semester and timetable set first."))
        if not self.config.timetable_set.timetables.filter(pk=self.timetable.pk).exists():
            raise CycleBlocked(_("The configured timetable set does not contain this timetable."))
        self.activities = Activity.objects.filter(
            activityset=self.timetable.activityset, subject=subject, type__in=("LV", "AV", "LAB")
        )

    def refresh(self, *, client=None):
        return refresh_cycle_source(
            self.config.timetable_set, self.config.year, self.config.semester,
            subject_codes={self.subject.code}, actor=self.user, client=client,
        )[0]

    def source(self):
        snapshot = CycleSourceSnapshot.objects.filter(
            timetable_set=self.config.timetable_set, subject_code=self.subject.code,
        ).first()
        if snapshot is None or (snapshot.year, snapshot.semester) != (self.config.year, self.config.semester):
            raise CycleBlocked(_("Refresh this course from the configured Studis term first."))
        rows = list(TeacherSubjectCycles.objects.filter(
            timetable_set=self.config.timetable_set, subject_code=self.subject.code,
        ).order_by("pk"))
        from friprosveta.models import LectureType
        types = dict(LectureType.objects.values_list("pk", "short_name"))
        actual = sorted((r.teacher_code, types.get(r.lecture_type), r.instruction_type or 1, Decimal(r.cycles))
                        for r in rows if r.cycles > 0)
        expected = sorted((r["teacher"], r["type"], r["style"], Decimal(r["cycles"]))
                          for r in snapshot.entries if Decimal(r["cycles"]) > 0)
        if actual != expected:
            raise CycleBlocked(_("Local cycle counts differ from their Studis revision. Refresh before changing the timetable."))
        return snapshot, rows

    def _quota(self, rows, lecture_type):
        quota = Counter()
        physical = Counter()
        known = dict(Teacher.objects.values_list("code", "pk"))
        for row in rows:
            if row.lecture_type != lecture_type:
                continue
            if row.teacher_code not in known:
                if row.cycles > 0:
                    raise CycleBlocked(_("Unknown local teacher code: {}.").format(row.teacher_code))
                continue
            key = (known[row.teacher_code], row.instruction_type or 1)
            quota[key] += row.cycles
            physical[key] += row.cycles if row.cycles_on_site is None else row.cycles_on_site
        for style in (1, 2, 3):
            amounts = {tid: amount for (tid, entry_style), amount in quota.items() if entry_style == style}
            rounded = rounded_teaching_credits(amounts, credits_per_cycle=2 if style == 2 else 1)
            for tid, amount in rounded.items():
                key = (tid, style)
                raw = quota[key]
                physical[key] = amount if physical[key] == raw else (
                    amount * physical[key] / raw
                ).quantize(SHARE_PRECISION, rounding=ROUND_DOWN)
                quota[key] = amount
        return quota, physical

    def _desired_units(self, activity, rows):
        quota, _physical = self._quota(rows, activity.lecture_type_id)
        units = []
        for style in (1, 2, 3):
            slots = []
            fractions = []
            for (teacher_id, entry_style), amount in sorted(quota.items()):
                if entry_style != style or amount <= 0:
                    continue
                slots.extend([{str(teacher_id): Decimal(1)} for _ in range(int(amount))])
                if amount % 1:
                    fractions.append((str(teacher_id), amount % 1))
            while fractions:
                # Pack the rounded teaching shares exactly into one-credit
                # units. Do not independently round each teacher or each unit.
                shares = {}
                remaining = Decimal(1)
                while remaining and fractions:
                    tid, amount = fractions[0]
                    credit = min(amount, remaining)
                    shares[tid] = credit
                    remaining -= credit
                    if credit == amount:
                        fractions.pop(0)
                    else:
                        fractions[0] = (tid, amount - credit)
                if remaining:
                    raise CycleBlocked(_("Rounded teaching shares do not form a complete scheduling cycle."))
                slots.append(shares)
            if style == 2:
                if len(slots) % 2:
                    raise CycleBlocked(_("Two-assistant teaching entitlement must cover both assistants on each cycle."))
                paired = []
                while slots:
                    remaining_counts = Counter(tid for shares in slots for tid in shares)
                    slots.sort(key=lambda shares: (-max(remaining_counts[tid] for tid in shares), tuple(shares)))
                    first = slots.pop(0)
                    partner = next((i for i, shares in enumerate(slots) if len(set(first) | set(shares)) >= 2), None)
                    if partner is None:
                        raise CycleBlocked(_("A two-assistant cycle needs at least two distinct teachers."))
                    combined = Counter(first)
                    combined.update(slots.pop(partner))
                    paired.append(dict(combined))
                slots = paired
            if slots and (activity.type, {1: "Enojni", 2: "Dva asistenta", 3: "Z demonstratorjem"}[style]) not in ACTIVITY_TEACHERS_SIZE:
                raise CycleBlocked(_("Instruction style is unsupported for this exercise type."))
            for shares in slots:
                units.append({"style": style, "shares": {tid: str(credit) for tid, credit in shares.items()}})
        return units

    def _actual_unit(self, realization, rows):
        metadata = ExerciseCycleMetadata.objects.filter(realization=realization).first()
        teachers = list(realization.teachers.all())
        if metadata:
            shares = _normalize_shares(metadata.shares)
            style = metadata.instruction_type
        else:
            styles = {
                row.instruction_type or 1 for row in rows
                if row.lecture_type == realization.activity.activity.lecture_type_id
                and row.teacher_code in {t.code for t in teachers}
            }
            if len(teachers) == 1 and len(styles) == 1:
                style = next(iter(styles))
                shares = {str(teachers[0].pk): Decimal(1)}
            elif len(teachers) == 2 and styles == {2}:
                style, shares = 2, {str(t.pk): Decimal(1) for t in teachers}
            else:
                raise CycleBlocked(_("Confirm teaching shares for cycle #{} before reconciling it.").format(realization.pk))
        if (set(shares) != {str(t.pk) for t in teachers} or style not in (1, 2, 3)
            or sum(shares.values()) != (2 if style == 2 else 1)
            or (style == 2 and len(shares) < 2)):
            raise CycleBlocked(_("Invalid teaching-share metadata for cycle #{}.").format(realization.pk))
        return {"style": style, "shares": {tid: str(value) for tid, value in shares.items()}}

    def _credits(self, activity, rows, *, exclude=None):
        counts, physical = Counter(), Counter()
        rids = ActivityRealization.objects.filter(
            activity__activityset=self.timetable.activityset,
            activity__activity__subject=self.subject,
            activity__activity__lecture_type_id=activity.lecture_type_id,
        ).exclude(pk=exclude).prefetch_related("teachers", "activity")
        for realization in rids:
            unit = self._actual_unit(realization, rows)
            on_site = realization.allocations.filter(timetable=self.timetable, classroom__is_virtual=False).exists()
            for tid, credit in unit["shares"].items():
                counts[(int(tid), unit["style"])] += Decimal(credit)
                if on_site:
                    physical[(int(tid), unit["style"])] += Decimal(credit)
        return counts, physical

    def _scheduled_credits(self, activity, rows, *, virtual_only=False, exclude=None):
        counts = Counter()
        query = ActivityRealization.objects.filter(
            activity__activityset=self.timetable.activityset,
            activity__activity__subject=self.subject,
            activity__activity__lecture_type_id=activity.lecture_type_id,
            allocations__timetable=self.timetable,
        ).exclude(pk=exclude).distinct()
        if virtual_only:
            query = query.filter(allocations__classroom__is_virtual=True)
        for realization in query:
            unit = self._actual_unit(realization, rows)
            for tid, credit in unit["shares"].items():
                counts[(int(tid), unit["style"])] += Decimal(credit)
        return counts

    def summary(self):
        snapshot, rows = self.source()
        result = []
        for activity in self.activities.select_related("subject", "lecture_type"):
            try:
                desired = self._desired_units(activity, rows)
                quota, _physical = self._quota(rows, activity.lecture_type_id)
                actual, _actual_physical = self._credits(activity, rows)
                scheduled = self._scheduled_credits(activity, rows)
                issue = ""
            except CycleBlocked as error:
                desired, quota, actual, scheduled, issue = [], Counter(), Counter(), Counter(), str(error)
            rounding = []
            for style in (1, 2, 3):
                billing = sum((row.cycles for row in rows
                    if row.lecture_type == activity.lecture_type_id
                    and (row.instruction_type or 1) == style), Decimal(0))
                credits = sum((amount for (_tid, entry_style), amount in quota.items()
                               if entry_style == style), Decimal(0))
                if billing > 0:
                    rounding.append({"style": style, "billing": billing,
                                     "cycles": credits / (2 if style == 2 else 1)})
            items = []
            for (tid, style) in sorted(set(quota) | set(actual)):
                if not self.manager and (self.actor_teacher is None or tid != self.actor_teacher.pk):
                    continue
                teacher = Teacher.objects.get(pk=tid)
                items.append({"teacher": teacher, "style": style,
                               "billing": sum((row.cycles for row in rows
                                   if row.teacher_code == teacher.code
                                   and row.lecture_type == activity.lecture_type_id
                                   and (row.instruction_type or 1) == style), Decimal(0)),
                              "entitlement": quota[(tid, style)], "current": actual[(tid, style)],
                              "scheduled": scheduled[(tid, style)],
                              "difference": quota[(tid, style)] - actual[(tid, style)]})
            realizations = activity.realizations.prefetch_related("teachers", "groups", "allocations__classroom")
            if not self.manager:
                realizations = realizations.filter(teachers=self.actor_teacher)
            result.append({"activity": activity, "items": items, "issue": issue,
                            "realizations": realizations, "desired_count": len(desired),
                            "rounding": rounding})
        warnings = [row.source_warning for row in rows if row.source_warning]
        for activity in self.activities:
            quota, physical = self._quota(rows, activity.lecture_type_id)
            for tid in {tid for tid, _style in quota}:
                total = sum(amount for (teacher_id, _style), amount in quota.items() if teacher_id == tid)
                onsite = sum(amount for (teacher_id, _style), amount in physical.items() if teacher_id == tid)
                minimum = total * self.timetable.min_physical_cycle_percentage / 100
                if onsite < minimum:
                    warnings.append(_("{}: the preserved on-site choice {} is below the new minimum {}. Update it in Settings.").format(
                        Teacher.objects.get(pk=tid), onsite, minimum,
                    ))
        return snapshot, result, sorted(set(warnings))

    def _world(self):
        world = LateExerciseGroupAssigner(self.timetable)
        world._load()
        return world

    def _state(self, world, snapshot, rows):
        # Include mutable constraints not covered by the attendance helper.
        prefset = self.timetable.preferenceset
        constraint_data = {}
        for model in (TeacherTimePreference, TeacherValuePreference, TagTimePreference,
                      TagValuePreference, TagDescriptivePreference, GroupTimePreference):
            constraint_data[model.__name__] = list(model.objects.filter(preferenceset=prefset).order_by("pk").values())
        rules = []
        for rule in SolverConstraint.objects.filter(timetable=self.timetable).order_by("pk"):
            rules.append({"fields": {name: getattr(rule, name) for name in ("pk", "active", "constraint_type", "value", "day", "start")},
                          "activities": list(rule.activities.values_list("pk", flat=True)),
                          "realizations": list(rule.realizations.values_list("pk", flat=True)),
                          "teachers": list(rule.teachers.values_list("pk", flat=True)),
                          "groups": list(rule.groups.values_list("pk", flat=True)),
                          "rooms": list(rule.classrooms.values_list("pk", flat=True))})
        modules = [{"pk": m.pk, "active": m.active, "activities": list(m.activities.values_list("pk", flat=True)),
                    "links": list(m.non_overlapping_with.values_list("pk", flat=True))}
                   for m in StudyModule.objects.filter(timetable=self.timetable).order_by("pk")]
        activity_data = []
        for activity in self.activities.order_by("pk"):
            activity_data.append({"id": activity.pk, "duration": activity.duration, "type": activity.type,
                                  "teachers": list(activity.teachers.values_list("pk", flat=True)),
                                  "locations": list(activity.locations.values_list("pk", flat=True)),
                                  "rooms": list(activity.required_rooms.values_list("pk", flat=True)),
                                  "resources": list(activity.requirements.values_list("pk", flat=True)),
                                  "before": list(activity.before.values_list("pk", flat=True)),
                                  "nonoverlap": list(activity.mustNotOverlap.values_list("pk", flat=True))})
        current_rids = list(ActivityRealization.objects.filter(activity__activityset=self.timetable.activityset).values_list("pk", flat=True))
        teacher_links = list(ActivityRealization.teachers.through.objects.filter(activityrealization_id__in=current_rids)
                             .order_by("pk").values_list("activityrealization_id", "teacher_id"))
        current_teachers = list(Teacher.objects.filter(
            code__in={row.teacher_code for row in rows}
        ).values("pk", "code", "user_id"))
        teacher_ids = {row["pk"] for row in current_teachers} | {tid for _rid, tid in teacher_links}
        teacher_tags = list(Teacher.tags.through.objects.filter(
            teacher_id__in=teacher_ids
        ).order_by("pk").values_list("teacher_id", "tag_id"))
        tagged_activities = list(Tag.activities.through.objects.filter(
            activity_id__in=[row["id"] for row in activity_data]
        ).order_by("pk").values_list("activity_id", "tag_id"))
        tagged_realizations = list(Tag.activity_realizations.through.objects.filter(
            activityrealization_id__in=current_rids
        ).order_by("pk").values_list("activityrealization_id", "tag_id"))
        return {"world": digest(world._signature()), "source": snapshot.revision,
                "rounding_policy": "course-type-style-ceiling-v1",
                "scheduling_windows": {
                    model.__name__: list(model.objects.filter(timetable=self.timetable).order_by('pk').values())
                    for model in self._window_models()
                },
                "config": [self.config.pk, self.config.year, self.config.semester, self.config.timetable_set_id],
                "cycles": [{"id": r.pk, "teacher": r.teacher_code, "type": r.lecture_type,
                            "style": r.instruction_type, "cycles": str(r.cycles), "on_site": str(r.cycles_on_site)} for r in rows],
                "teachers": teacher_links, "activities": activity_data, "constraints": constraint_data,
                "teacher_profiles": current_teachers, "teacher_tags": teacher_tags,
                "activity_tags": tagged_activities, "realization_tags": tagged_realizations,
                "managers": list(self.subject.managers.values_list("pk", flat=True)),
                "classroom_ids": list(self.timetable.classrooms.values_list("pk", flat=True)),
                "rules": rules, "modules": modules,
                 "metadata": list(ExerciseCycleMetadata.objects.filter(realization_id__in=current_rids).order_by("pk").values())}

    @staticmethod
    def _window_models():
        from friprosveta.models import (
            ActivityTypeSchedulingRestriction, ActivityRealizationSchedulingWindow, TeacherSchedulingWindow,
        )
        return (ActivityTypeSchedulingRestriction, ActivityRealizationSchedulingWindow, TeacherSchedulingWindow)

    def _placement(self, activity, day, start, room, *, capacities=None, eligible_rooms=None, room_discretion=False):
        if day not in dict(WEEKDAYS) or start not in dict(WORKHOURS):
            raise CycleBlocked(_("Invalid timetable day or start time."))
        if not self.timetable.classroomset_id or not (
            room.pk in eligible_rooms if eligible_rooms is not None else
            self.timetable.classrooms.filter(pk=room.pk).exists()
        ):
            raise CycleBlocked(_("The room is not in this timetable's classroom set."))
        if not room_discretion and not (room.pk in eligible_rooms if eligible_rooms is not None
                 else activity.preferred_rooms(self.timetable).filter(pk=room.pk).exists()):
            raise CycleBlocked(_("The room does not satisfy this activity's requirements."))
        minutes = int(start[:2]) * 60 + int(start[3:])
        if room_discretion:
            capacity = room.capacity
        else:
            capacities = capacities or EffectiveSectionCapacity({activity.pk}, {room.pk})
            capacity = capacities.capacity(activity.pk, room.pk, room.capacity)
        if capacity is None or capacity <= 0:
            raise CycleBlocked(_("The room has no usable capacity for this exercise."))
        return {"id": -1, "day": day, "start": minutes, "end": minutes + activity.duration * 60,
                "room": room, "capacity": capacity, "activity": activity.pk, "realization": -1,
                'room_discretion': room_discretion}

    def _check_placement(self, activity, unit, placement, world, *, exclude=None):
        if not hasattr(world, '_cycle_teacher_teams'):
            world._cycle_teacher_teams = {}
        key = tuple(sorted(map(int, unit['shares'])))
        if key not in world._cycle_teacher_teams:
            world._cycle_teacher_teams[key] = list(Teacher.objects.filter(pk__in=key).order_by('pk'))
        teachers = world._cycle_teacher_teams[key]
        errors = slot_errors(self.timetable, activity, teachers, placement, world, exclude_realization=exclude)
        if errors:
            raise CycleBlocked(" ".join(errors))
        return teachers

    def _new_unit(self, activity, rows, primary_teacher):
        desired = self._desired_units(activity, rows)
        quota, _physical = self._quota(rows, activity.lecture_type_id)
        actual, _onsite = self._credits(activity, rows)
        for unit in desired:
            if str(primary_teacher.pk) not in unit["shares"]:
                continue
            if all(quota[(int(tid), unit["style"])] - actual[(int(tid), unit["style"])] >= Decimal(credit)
                   for tid, credit in unit["shares"].items()):
                if not self.manager and set(unit["shares"]) != {str(self.actor_teacher.pk)}:
                    raise CycleBlocked(_("A course manager must reconcile this co-taught or fractional cycle."))
                return unit
        raise CycleBlocked(_("Studis does not authorize an additional cycle for this teacher/team."))

    def _minimum_onsite_ok(self, activity, unit, rows):
        quota, physical = self._quota(rows, activity.lecture_type_id)
        for tid in map(int, unit["shares"]):
            total = sum(amount for (teacher_id, _style), amount in quota.items() if teacher_id == tid)
            onsite = sum(amount for (teacher_id, _style), amount in physical.items() if teacher_id == tid)
            if onsite < total * self.timetable.min_physical_cycle_percentage / 100:
                raise CycleBlocked(_("Update the on-site choice in Settings: it is below the new timetable minimum."))
        return physical

    def _onsite_ok(self, activity, unit, rows, room, *, exclude=None):
        physical = self._minimum_onsite_ok(activity, unit, rows)
        if room.is_virtual:
            quota, _physical = self._quota(rows, activity.lecture_type_id)
            current_remote = self._scheduled_credits(activity, rows, virtual_only=True, exclude=exclude)
            if any(current_remote[(int(tid), unit["style"])] + Decimal(credit)
                   > quota[(int(tid), unit["style"])] - physical[(int(tid), unit["style"])]
                   for tid, credit in unit["shares"].items()):
                raise CycleBlocked(_("Studis/on-site preferences do not authorize another remote cycle."))
            return
        _counts, actual_physical = self._credits(activity, rows, exclude=exclude)
        if any(actual_physical[(int(tid), unit["style"])] + Decimal(credit) > physical[(int(tid), unit["style"])]
               for tid, credit in unit["shares"].items()):
            raise CycleBlocked(_("Remaining entitlement is remote; update the on-site preference or choose a virtual room."))

    def _groups_for_add(self, activity, unit, placement, world, *, pinned=None, required=(), reserved_followers=()):
        capacity = min(placement["capacity"], self._teaching_capacity(activity, unit))
        candidates = []
        for gid in sorted(world.activity_groups[activity.pk]):
            group = world.groups[gid]
            if not (group["size"] or 0) > 0 or group["short_name"].startswith("EX") or group["short_name"].endswith("_PAD"):
                continue
            assigned = [rid for rid in world.realizations[activity.pk] if gid in world.realization_groups[rid]]
            if any(rid in world.allocated_realizations for rid in assigned) or len(assigned) > 1:
                continue
            members = world.members[gid]
            if any((sid, activity.subject_id) not in world.enrolled for sid in members):
                continue
            if any(any(world.allocations[aid]["activity"] == activity.pk for aid in world.attendance[sid])
                   for sid in members - world.followers):
                continue
            if not group_can_attend(gid, placement, world):
                continue
            if any(world._overlap(placement, world.allocations[aid])
                   for sid in members - world.followers for aid in world.attendance[sid]):
                continue
            candidates.append((gid, assigned[0] if assigned else None))
        model = cp_model.CpModel()
        vars_by_group = {gid: model.NewBoolVar(f"group_{gid}") for gid, _source in candidates}
        if set(required) - set(vars_by_group):
            raise CycleBlocked(_("An existing group cannot attend this slot; reconcile its membership or choose another time."))
        for gid in required:
            model.Add(vars_by_group[gid] == 1)
        if pinned is not None:
            selected = {item["group"] for item in pinned}
            if selected - set(vars_by_group):
                raise CycleBlocked(_("A proposed group no longer qualifies for the new cycle."))
            for gid, var in vars_by_group.items():
                model.Add(var == int(gid in selected))
        counted = set().union(*(world.members[gid] for gid in required))
        reserved = len(set(reserved_followers) - counted)
        model.Add(reserved + sum(max(world.groups[gid]["size"], len(world.members[gid])) * var for gid, var in vars_by_group.items()) <= capacity)
        by_student = defaultdict(list)
        for gid, var in vars_by_group.items():
            for sid in world.members[gid]:
                by_student[sid].append(var)
        for options in by_student.values():
            model.Add(sum(options) <= 1)
        model.Maximize(sum((len(world.members[gid] - world.followers) * (len(candidates) + 1) + 1) * var
                           for gid, var in vars_by_group.items()))
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 2
        solver.parameters.num_search_workers = 1
        status = solver.Solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            raise CycleBlocked(_("Unable to produce a feasible group-assignment preview."))
        return [{"group": gid, "from": source, "to": None} for gid, source in candidates if solver.Value(vars_by_group[gid])]

    @staticmethod
    def _teaching_capacity(activity, unit):
        key = (activity.type, {1: "Enojni", 2: "Dva asistenta", 3: "Z demonstratorjem"}[unit["style"]])
        if key not in ACTIVITY_TEACHERS_SIZE:
            raise CycleBlocked(_("Unsupported instruction style."))
        return ACTIVITY_TEACHERS_SIZE[key][1]

    def suggest_slots(self, activity, teacher, *, realization=None, limit=8):
        if not self.activities.filter(pk=activity.pk).exists():
            raise PermissionDenied
        _snapshot, rows = self.source()
        self._authorize_teacher(teacher)
        unit = self._schedule_unit(activity, realization, teacher, rows) if realization is not None else self._new_unit(activity, rows, teacher)
        self._minimum_onsite_ok(activity, unit, rows)
        world = self._world()
        suggestions = []
        rooms = list(self.timetable.classrooms.order_by("is_virtual", "short_name", "pk"))
        room_ids = {room.pk for room in rooms}
        capacities = EffectiveSectionCapacity({activity.pk}, room_ids)
        quota, physical = self._quota(rows, activity.lecture_type_id)
        _credits, current_physical = self._credits(activity, rows)
        current_remote = self._scheduled_credits(activity, rows, virtual_only=True,
                                                 exclude=realization.pk if realization else None)
        physical_authorized = all(current_physical[(int(tid), unit["style"])] + Decimal(credit) <= physical[(int(tid), unit["style"])]
                                  for tid, credit in unit["shares"].items())
        remote_authorized = all(current_remote[(int(tid), unit["style"])] + Decimal(credit)
                                <= quota[(int(tid), unit["style"])] - physical[(int(tid), unit["style"])]
                                for tid, credit in unit["shares"].items())
        for day, _label in WEEKDAYS:
            for start, _label in WORKHOURS:
                for room in rooms:
                    if not room.is_virtual and not physical_authorized:
                        continue
                    if room.is_virtual and not remote_authorized:
                        continue
                    try:
                        placement = self._placement(activity, day, start, room, capacities=capacities,
                                                    eligible_rooms=room_ids, room_discretion=True)
                        if realization is not None:
                            placement['realization'] = realization.pk
                        self._check_placement(activity, unit, placement, world)
                        required = set(realization.groups.values_list("pk", flat=True)) if realization else set()
                        followers = world.followers_by_realization[realization.pk] if realization else set()
                        groups = self._groups_for_add(activity, unit, placement, world, required=required, reserved_followers=followers)
                    except CycleBlocked:
                        continue
                    covered = sum(len(world.members[item["group"]] - world.followers) for item in groups)
                    suggestions.append({"day": day, "start": start, "room": room, "students": covered,
                                        "capacity": min(placement["capacity"], self._teaching_capacity(activity, unit))})
                    # Stop once enough useful choices exist, rather than scanning
                    # every room/hour to find a cosmetic global optimum.
                    if len(suggestions) >= limit * 2:
                        return sorted(suggestions, key=lambda s: -s["students"])[:limit]
        return sorted(suggestions, key=lambda s: -s["students"])[:limit]

    def available_slots(self, activity, teacher, *, realization=None):
        """All permitted empty time/room combinations for the chosen teaching team.

        This is a read-only occupancy check. Attendance/group choices are planned
        separately at preview and revalidated under locks at apply.
        """
        if not self.activities.filter(pk=activity.pk).exists():
            raise PermissionDenied
        _snapshot, rows = self.source()
        self._authorize_teacher(teacher)
        unit = (self._schedule_unit(activity, realization, teacher, rows)
                if realization is not None else self._new_unit(activity, rows, teacher))
        self._minimum_onsite_ok(activity, unit, rows)
        if not self.timetable.classroomset_id:
            raise CycleBlocked(_('No classrooms are configured for this timetable.'))
        world = self._world()
        rooms = list(self.timetable.classrooms.order_by('short_name', 'pk'))
        room_ids = {room.pk for room in rooms}
        quota, physical = self._quota(rows, activity.lecture_type_id)
        _credits, current_physical = self._credits(activity, rows)
        current_remote = self._scheduled_credits(activity, rows, virtual_only=True,
                                                 exclude=realization.pk if realization else None)
        onsite_allowed = all(current_physical[(int(tid), unit['style'])] + Decimal(credit)
                             <= physical[(int(tid), unit['style'])] for tid, credit in unit['shares'].items())
        remote_allowed = all(current_remote[(int(tid), unit['style'])] + Decimal(credit)
                             <= quota[(int(tid), unit['style'])] - physical[(int(tid), unit['style'])]
                             for tid, credit in unit['shares'].items())
        slots = []
        for day, label in WEEKDAYS:
            for start, _label in WORKHOURS:
                for room in rooms:
                    if not (remote_allowed if room.is_virtual else onsite_allowed):
                        continue
                    try:
                        placement = self._placement(activity, day, start, room,
                                                    eligible_rooms=room_ids, room_discretion=True)
                        if realization is not None:
                            placement['realization'] = realization.pk
                        self._check_placement(activity, unit, placement, world)
                    except CycleBlocked:
                        continue
                    slots.append({'day': day, 'day_label': str(label), 'start': start,
                                  'room_id': room.pk, 'room_label': room.short_name,
                                  'room_name': room.name, 'capacity': room.capacity,
                                  'is_virtual': room.is_virtual})
        return slots

    def _authorize_teacher(self, teacher):
        if not self.manager and (self.actor_teacher is None or teacher.pk != self.actor_teacher.pk):
            raise PermissionDenied

    def _schedule_unit(self, activity, realization, teacher, rows):
        if realization.activity_id != activity.pk or not realization.teachers.filter(pk=teacher.pk).exists():
            raise CycleBlocked(_("Choose this teacher's existing exercise cycle."))
        if realization.allocations.exists():
            raise CycleBlocked(_("This cycle already has an allocation; existing placements are not moved here."))
        if not self.manager and set(realization.teachers.values_list("pk", flat=True)) != {teacher.pk}:
            raise CycleBlocked(_("A course manager must schedule this co-taught cycle."))
        unit = self._actual_unit(realization, rows)
        quota, _physical = self._quota(rows, activity.lecture_type_id)
        actual, _actual_physical = self._credits(activity, rows)
        if any(actual[(int(tid), unit["style"])] > quota[(int(tid), unit["style"])] for tid in unit["shares"]):
            raise CycleBlocked(_("Reconcile surplus cycles before scheduling this cycle."))
        return unit

    def _retirement(self, activity, realization, world, *, pinned=None):
        if realization.allocations.exclude(timetable=self.timetable).exists():
            raise CycleBlocked(_("This cycle is allocated in another timetable."))
        if SolverConstraint.objects.filter(timetable=self.timetable, active=True, realizations=realization).exists():
            raise CycleBlocked(_("An explicit solver constraint references this cycle; an operator must reconcile it first."))
        from friprosveta.models import ActivityRealizationSchedulingWindow
        from timetable.models import Tag
        from exchange.models import Exchange
        if ActivityRealizationSchedulingWindow.objects.filter(timetable=self.timetable, realization=realization).exists():
            raise CycleBlocked(_("A scheduling-window rule references this cycle; reconcile it before retiring the cycle."))
        if Tag.objects.filter(activity_realizations=realization).exists():
            raise CycleBlocked(_("A realization-specific tag references this cycle; reconcile its rules first."))
        if TradeRequest.objects.filter(offered_allocation__activityRealization=realization).exists() or TradeRequest.objects.filter(desired_allocation__activityRealization=realization).exists():
            raise CycleBlocked(_("This cycle has trade history; an operator must archive that history before retiring it."))
        if TradeRequest.objects.filter(original_desired_allocation__activityRealization=realization).exists():
            raise CycleBlocked(_("This cycle is referenced by trade history; reconcile it before retiring the cycle."))
        if Exchange.objects.filter(Q(allocation_from__activityRealization=realization) | Q(allocation_to__activityRealization=realization)).exists():
            raise CycleBlocked(_("This cycle has student exchange history; it cannot be retired automatically."))
        targets = {rid: allocation for rid, allocation in world.scheduled[activity.pk].items()
                   if rid != realization.pk and rid not in world.foreign_realization_ids and rid not in world.multiple_allocations[activity.pk]}
        groups = list(realization.groups.all())
        if any(group.groupset_id != self.timetable.groupset_id for group in groups):
            raise CycleBlocked(_("The cycle contains groups owned by another timetable."))
        if any((sid, activity.subject_id) not in world.enrolled for group in groups for sid in world.members[group.pk]):
            raise CycleBlocked(_("Reconcile unenrolled group members before retiring this cycle."))
        source_ids = {a["id"] for a in world.allocations.values() if a["realization"] == realization.pk}
        source_followers = set(Student.follows.through.objects.filter(activityrealization_id=realization.pk).values_list("student_id", flat=True))
        units = {}
        retained = []
        for group in groups:
            gid = group.pk
            other_cycles = [rid for rid in targets if gid in world.realization_groups[rid]]
            if other_cycles:
                retained.append({"group": gid, "from": realization.pk, "to": other_cycles[0]})
            else:
                units[("group", gid)] = set(world.members[gid])
        grouped_students = set().union(*units.values()) if units else set()
        follower_units = source_followers - grouped_students
        for sid in follower_units:
            units[("follow", sid)] = {sid}
        if not units:
            return retained, []
        if not targets:
            raise CycleBlocked(_("No remaining allocated exercise cycle can receive this attendance."))
        model = cp_model.CpModel()
        options = {}
        affected_terms, minute_terms = [], []
        for key, members in units.items():
            valid = []
            for rid, placement in targets.items():
                if placement["capacity"] is None:
                    continue
                if key[0] == "group" and not group_can_attend(key[1], placement, world, exclude_realization=realization.pk):
                    continue
                affected = minutes = 0
                eligible = True
                for sid in members:
                    # Explicit follows suppress group attendance, except followers
                    # of the retiring cycle who must move with their chosen group.
                    if sid in world.followers and sid not in source_followers:
                        continue
                    existing = [world.allocations[aid] for aid in world.attendance[sid] - source_ids]
                    was_affected = any(world._overlap(a, b) for n, a in enumerate([world.allocations[aid] for aid in world.attendance[sid]])
                                       for b in [world.allocations[aid] for aid in world.attendance[sid]][n + 1:])
                    fixed_clash = any(world._overlap(a, b) for n, a in enumerate(existing) for b in existing[n + 1:])
                    new_minutes = sum(world._overlap(placement, a) for a in existing if a["id"] != placement["id"])
                    if not was_affected and (fixed_clash or new_minutes):
                        eligible = False
                        break
                    affected += bool(fixed_clash or new_minutes)
                    minutes += new_minutes
                if not eligible:
                    continue
                var = model.NewBoolVar(f"{key}_target_{rid}")
                options[(key, rid)] = var
                valid.append(var)
                affected_terms.append(affected * var)
                minute_terms.append(minutes * var)
            if not valid:
                raise CycleBlocked(_("Attendance cannot move without a new student clash or availability violation."))
            model.Add(sum(valid) == 1)
        for rid, placement in targets.items():
            group_members = set().union(*(world.members[gid] for gid in world.realization_groups[rid]))
            existing = sum(max(world.group_details[gid]["size"] or 0, len(world.members[gid]))
                           for gid in world.realization_groups[rid])
            existing += len(world.followers_by_realization[rid] - group_members)
            weight = lambda key: max(world.groups[key[1]]["size"] or 0, len(units[key])) if key[0] == "group" else int(key[1] not in group_members | world.followers_by_realization[rid])
            teaching_limit = next((r.intended_size for r in activity.realizations.all() if r.pk == rid), 0)
            limit = min(placement["capacity"], teaching_limit) if teaching_limit > 0 else placement["capacity"]
            model.Add(existing + sum(weight(key) * var for (key, target), var in options.items() if target == rid) <= max(existing, limit))
        student_targets = defaultdict(lambda: defaultdict(list))
        for (key, rid), var in options.items():
            for sid in units[key]:
                if sid not in world.followers or sid in source_followers:
                    student_targets[sid][rid].append(var)
        for sid, targets_for_student in student_targets.items():
            active_targets = []
            for rid, vars_for_student in targets_for_student.items():
                active = model.NewBoolVar(f"student_{sid}_target_{rid}")
                model.AddMaxEquality(active, vars_for_student)
                active_targets.append(active)
            model.Add(sum(active_targets) <= 1)
        if pinned is not None:
            pinned_groups = {item["group"]: item["to"] for item in pinned["groups"]}
            pinned_follows = {item["student"]: item["to"] for item in pinned["follows"]}
            for key in units:
                target = (pinned_groups if key[0] == "group" else pinned_follows).get(key[1])
                if (key, target) not in options:
                    raise CycleBlocked(_("A proposed retirement destination is no longer eligible."))
                model.Add(options[(key, target)] == 1)
        model.Minimize(sum(affected_terms) * 1_000_000_000 + sum(minute_terms))
        solver = cp_model.CpSolver()
        solver.parameters.max_time_in_seconds = 5
        solver.parameters.num_search_workers = 1
        status = solver.Solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            raise CycleBlocked(_("Remaining cycles cannot accommodate these groups/students within capacity."))
        moves = retained[:]
        follow_moves = []
        for key, members in units.items():
            target = next(rid for (unit_key, rid), var in options.items() if unit_key == key and solver.Value(var))
            if key[0] == "group":
                moves.append({"group": key[1], "from": realization.pk, "to": target})
                follow_moves.extend({"student": sid, "from": realization.pk, "to": target} for sid in members & source_followers)
            else:
                follow_moves.append({"student": key[1], "from": realization.pk, "to": target})
        return moves, follow_moves

    @staticmethod
    def _metrics(allocations, attendance):
        affected = pairs = minutes = 0
        for ids in attendance.values():
            entries = [allocations[aid] for aid in ids]
            clashes = [max(0, min(a["end"], b["end"]) - max(a["start"], b["start"]))
                       if a["day"] == b["day"] else 0
                       for n, a in enumerate(entries) for b in entries[n + 1:]]
            affected += any(clashes)
            pairs += sum(value > 0 for value in clashes)
            minutes += sum(clashes)
        return [affected, pairs, minutes]

    def _project(self, plan, world):
        allocations = {aid: dict(a) for aid, a in world.allocations.items()}
        groups = {rid: set(gids) for rid, gids in world.realization_groups.items()}
        follows = set(world.follow_links)
        for item in plan["groups"]:
            if item["from"] is not None:
                groups.setdefault(item["from"], set()).discard(item["group"])
            groups.setdefault(item["to"] if item["to"] is not None else -1, set()).add(item["group"])
        for item in plan["follows"]:
            follows.discard((item["student"], item["from"]))
            follows.add((item["student"], item["to"]))
        if plan["operation"] == "retire":
            allocations = {aid: a for aid, a in allocations.items() if a["realization"] != plan["realization"]}
            follows = {(sid, rid) for sid, rid in follows if rid != plan["realization"]}
        elif plan["operation"] in ("add", "schedule"):
            activity = self.activities.get(pk=plan["activity"])
            minutes = int(plan["start"][:2]) * 60 + int(plan["start"][3:])
            allocations[-1] = {"id": -1, "realization": plan.get("realization", -1), "activity": activity.pk,
                               "day": plan["day"], "start": minutes,
                               "end": minutes + activity.duration * 60}
        followers = {sid for sid, _rid in follows}
        by_rid = defaultdict(set)
        for sid, rid in follows:
            by_rid[rid].add(sid)
        attendance = defaultdict(set)
        for aid, a in allocations.items():
            for sid in by_rid[a["realization"]]:
                attendance[sid].add(aid)
            for gid in groups.get(a["realization"], ()):
                for sid in world.members[gid] - followers:
                    attendance[sid].add(aid)
        before = self._metrics(world.allocations, world.attendance)
        after = self._metrics(allocations, attendance)
        if after[0] > before[0] or (after[0] == before[0] and after[2] > before[2]):
            raise CycleBlocked(_("The change would increase student clashes; choose another cycle or slot."))
        plan["student_metrics_before"], plan["student_metrics_after"] = before, after
        return plan

    def build_plan(self, operation, parameters, world, rows, *, pinned=None):
        activity = self.activities.filter(pk=parameters.get("activity")).first()
        if activity is None:
            raise CycleBlocked(_("Choose an exercise activity from this course and timetable."))
        from timetable.models import Classroom
        teacher = Teacher.objects.filter(pk=parameters.get("teacher")).first()
        if teacher is None:
            raise CycleBlocked(_("Unknown teacher."))
        self._authorize_teacher(teacher)
        realization = None
        plan = {"operation": operation, "activity": activity.pk, "groups": [], "follows": []}
        if operation != "add":
            realization = activity.realizations.filter(pk=parameters.get("realization")).first()
            if realization is None or not realization.teachers.filter(pk=teacher.pk).exists():
                raise CycleBlocked(_("The selected cycle does not belong to this teacher/activity."))
            if not self.manager and set(realization.teachers.values_list("pk", flat=True)) != {teacher.pk}:
                raise CycleBlocked(_("A course manager must change a co-taught or fractional cycle."))
            if realization.allocations.exclude(timetable=self.timetable).exists():
                raise CycleBlocked(_("This cycle is allocated in another timetable."))
            plan["realization"] = realization.pk
        if operation == "shares":
            if not self.manager:
                raise PermissionDenied
            shares = _normalize_shares(parameters.get("shares", {}))
            style = int(parameters.get("style", 1))
            if (style not in (1, 2, 3) or sum(shares.values()) != (2 if style == 2 else 1)
                or set(shares) != {str(tid) for tid in realization.teachers.values_list("pk", flat=True)}
                or (style == 2 and len(shares) < 2)):
                raise CycleBlocked(_("Shares must cover the existing teachers and sum to one cycle (two for a two-assistant cycle)."))
            plan["unit"] = {"style": style, "shares": {tid: str(value) for tid, value in shares.items()}}
            self._teaching_capacity(activity, plan["unit"])
            return plan
        quota, _physical = self._quota(rows, activity.lecture_type_id)
        actual, _actual_physical = self._credits(activity, rows)
        if operation in ("add", "schedule"):
            unit = self._schedule_unit(activity, realization, teacher, rows) if operation == "schedule" else self._new_unit(activity, rows, teacher)
            room = Classroom.objects.filter(pk=parameters.get("room")).first()
            if room is None:
                raise CycleBlocked(_("Choose a room."))
            placement = self._placement(activity, parameters.get("day"), parameters.get("start"), room,
                                        room_discretion=True)
            if realization is not None:
                placement['realization'] = realization.pk
            self._check_placement(activity, unit, placement, world)
            self._onsite_ok(activity, unit, rows, room, exclude=realization.pk if realization else None)
            plan.update(unit=unit, day=parameters["day"], start=parameters["start"], room=room.pk,
                        capacity=min(placement["capacity"], self._teaching_capacity(activity, unit)),
                        room_discretion=True)
            required = set(realization.groups.values_list("pk", flat=True)) if realization else set()
            followers = world.followers_by_realization[realization.pk] if realization else set()
            plan["groups"] = self._groups_for_add(activity, unit, placement, world,
                                                 pinned=pinned["groups"] if pinned else None,
                                                 required=required, reserved_followers=followers)
            if realization:
                for move in plan["groups"]:
                    move["to"] = realization.pk
        elif operation == "retire":
            unit = self._actual_unit(realization, rows)
            if not any(actual[(int(tid), unit["style"])] > quota[(int(tid), unit["style"])] for tid in unit["shares"]):
                raise CycleBlocked(_("Studis does not identify this teacher/team's cycle as surplus."))
            if any(actual[(int(tid), unit["style"])] - Decimal(credit) < quota[(int(tid), unit["style"])]
                   for tid, credit in unit["shares"].items()):
                raise CycleBlocked(_("Retirement would leave a teaching team member below Studis entitlement; use a teacher transfer."))
            plan["unit"] = unit
            plan["groups"], plan["follows"] = self._retirement(activity, realization, world, pinned=pinned)
        elif operation == "transfer":
            if not self.manager:
                raise PermissionDenied
            unit = self._actual_unit(realization, rows)
            target = Teacher.objects.filter(pk=parameters.get("replacement_teacher")).first()
            if target is None or target.pk == teacher.pk:
                raise CycleBlocked(_("Choose a different replacement teacher."))
            style = unit["style"]
            credit = Decimal(unit["shares"][str(teacher.pk)])
            if (actual[(teacher.pk, style)] <= quota[(teacher.pk, style)]
                or actual[(teacher.pk, style)] - credit < quota[(teacher.pk, style)]
                or quota[(target.pk, style)] - actual[(target.pk, style)] < credit):
                raise CycleBlocked(_("Studis must show a source surplus and a replacement-teacher deficit."))
            shares = dict(unit["shares"])
            shares.pop(str(teacher.pk))
            shares[str(target.pk)] = str(Decimal(shares.get(str(target.pk), "0")) + credit)
            if style == 2 and len(shares) < 2:
                raise CycleBlocked(_("A two-assistant cycle cannot be transferred to a one-person team."))
            unit = {"style": style, "shares": shares}
            allocations = list(realization.allocations.filter(timetable=self.timetable).select_related("classroom"))
            for allocation in allocations:
                placement = self._placement(activity, allocation.day, allocation.start, allocation.classroom)
                placement['realization'] = realization.pk
                self._check_placement(activity, unit, placement, world, exclude=realization.pk)
                self._onsite_ok(activity, unit, rows, allocation.classroom, exclude=realization.pk)
            plan["unit"] = unit
        else:
            raise CycleBlocked(_("Unknown operation."))
        return plan

    def preview(self, operation, parameters):
        snapshot, rows = self.source()
        world = self._world()
        state = self._state(world, snapshot, rows)
        try:
            plan = self._project(self.build_plan(operation, parameters, world, rows), world)
            status, error = "PREVIEW", ""
        except CycleBlocked as blocked:
            plan, status, error = {}, "BLOCKED", str(blocked)
        return CycleChangeProposal.objects.create(
            timetable=self.timetable, subject=self.subject, requested_by=self.user,
            source_snapshot=snapshot, activity_id=parameters.get("activity") if self.activities.filter(pk=parameters.get("activity")).exists() else None,
            realization_id=parameters.get("realization") if ActivityRealization.objects.filter(pk=parameters.get("realization"), activity__in=self.activities).exists() else None,
            operation=operation, parameters=parameters, plan=plan, baseline=digest(state),
            before=state, status=status, error=error,
        )

    def apply(self, proposal):
        if proposal.timetable_id != self.timetable.pk or proposal.subject_id != self.subject.pk:
            raise PermissionDenied
        if not self.manager and proposal.requested_by_id != self.user.pk:
            raise PermissionDenied
        try:
            with locked_timetable(self.timetable):
                proposal = CycleChangeProposal.objects.select_for_update().get(pk=proposal.pk)
                if proposal.status != "PREVIEW":
                    raise CycleBlocked(_("This proposal is not pending; create a fresh preview."))
                self.user = get_user_model().objects.select_for_update().get(pk=self.user.pk)
                self.subject = Subject.objects.select_for_update().get(pk=self.subject.pk)
                _lock_rows(Subject.managers.through.objects.filter(subject_id=self.subject.pk))
                self.manager = can_manage(self.user, self.subject)
                self.actor_teacher = Teacher.objects.filter(user_id=self.user.pk).first()
                if not accessible_subjects(self.user, self.timetable).filter(pk=self.subject.pk).exists():
                    raise PermissionDenied
                if not self.manager and proposal.requested_by_id != self.user.pk:
                    raise PermissionDenied
                self.config = CycleReconciliationSettings.objects.select_for_update().get(timetable=self.timetable)
                TimetableSet.objects.select_for_update().get(pk=self.config.timetable_set_id)
                list(TeacherSubjectCycles.objects.select_for_update().filter(timetable_set=self.config.timetable_set, subject_code=self.subject.code))
                _lock_rows(Activity.objects.filter(pk=proposal.parameters.get("activity")))
                from timetable.models import Activity as BaseActivity, Classroom, ClassroomNResources, NRequirementsPerStudent
                _lock_rows(BaseActivity.objects.filter(pk=proposal.parameters.get("activity")))
                room_ids = {proposal.parameters.get("room")} - {None}
                _lock_rows(Classroom.objects.filter(pk__in=room_ids))
                _lock_rows(ClassroomNResources.objects.filter(classroom_id__in=room_ids))
                _lock_rows(NRequirementsPerStudent.objects.filter(activity_id=proposal.parameters.get("activity")))
                _lock_rows(Teacher.objects.filter(code__in=TeacherSubjectCycles.objects.filter(
                    timetable_set=self.config.timetable_set, subject_code=self.subject.code
                ).values_list("teacher_code", flat=True)))
                _lock_rows(Teacher.objects.filter(user_id=self.user.pk))
                self.actor_teacher = Teacher.objects.filter(user_id=self.user.pk).first()
                _lock_rows(Teacher.tags.through.objects.filter(teacher__in=Teacher.objects.filter(
                    code__in=TeacherSubjectCycles.objects.filter(
                        timetable_set=self.config.timetable_set, subject_code=self.subject.code
                    ).values_list("teacher_code", flat=True)
                )))
                _lock_rows(Tag.activities.through.objects.filter(activity_id__in=self.activities.values_list("pk", flat=True)))
                _lock_rows(Tag.activity_realizations.through.objects.filter(
                    activityrealization__activity__in=self.activities
                ))
                _lock_rows(TeacherTimePreference.objects.filter(preferenceset=self.timetable.preferenceset))
                _lock_rows(TeacherValuePreference.objects.filter(preferenceset=self.timetable.preferenceset))
                for window_model in self._window_models():
                    _lock_rows(window_model.objects.filter(timetable=self.timetable))
                _lock_rows(ExerciseCycleMetadata.objects.filter(realization__activity__in=self.activities))
                snapshot, rows = self.source()
                world = self._world()
                state = self._state(world, snapshot, rows)
                if digest(state) != proposal.baseline or snapshot.pk != proposal.source_snapshot_id:
                    raise CycleBlocked(_("The Studis revision or timetable changed. Create a fresh preview."))
                plan = self._project(self.build_plan(proposal.operation, proposal.parameters, world, rows, pinned=proposal.plan), world)
                if plan != proposal.plan:
                    raise CycleBlocked(_("The proposed assignments changed. Create a fresh preview."))
                proposal.realization = self._commit(plan)
                after_world = self._world()
                if self._metrics(after_world.allocations, after_world.attendance) != plan["student_metrics_after"]:
                    raise CycleBlocked(_("Applied attendance does not match the preview; changes were rolled back."))
                proposal.after = self._state(after_world, snapshot, rows)
                proposal.status, proposal.error, proposal.applied_at = "APPLIED", "", timezone.now()
                proposal.applied_by = self.user
                proposal.save(update_fields=("after", "status", "error", "applied_at", "applied_by", "realization"))
                return proposal
        except CycleBlocked as error:
            CycleChangeProposal.objects.filter(pk=proposal.pk, status="PREVIEW").update(status="STALE", error=str(error))
            raise
        except DatabaseError as error:
            code = getattr(error.__cause__, "pgcode", None)
            if code not in ("40001", "40P01"):
                raise
            raise CycleBlocked(_("Concurrent changes prevented apply. Create a fresh preview.")) from error

    def _commit(self, plan):
        activity = self.activities.get(pk=plan["activity"])
        operation = plan["operation"]
        if operation in ("add", "schedule"):
            if operation == "add":
                realization = ActivityRealization.objects.create(activity=activity, intended_size=plan["capacity"])
                realization.teachers.set(plan["unit"]["shares"])
            else:
                realization = activity.realizations.get(pk=plan["realization"])
                realization.intended_size = plan["capacity"]
                realization.save(update_fields=("intended_size",))
            activity.teachers.add(*plan["unit"]["shares"])
            Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                                      day=plan["day"], start=plan["start"], classroom_id=plan["room"])
            for item in plan["groups"]:
                if item["from"] is not None:
                    ActivityRealization.objects.get(pk=item["from"]).groups.remove(item["group"])
                realization.groups.add(item["group"])
        else:
            realization = activity.realizations.get(pk=plan["realization"])
            if operation == "retire":
                for item in plan["groups"]:
                    ActivityRealization.objects.get(pk=item["to"]).groups.add(item["group"])
                for item in plan["follows"]:
                    Student.objects.get(pk=item["student"]).follows.add(item["to"])
                realization.delete()
                return
            if operation == "transfer":
                realization.teachers.set(plan["unit"]["shares"])
                activity.teachers.add(*plan["unit"]["shares"])
        ExerciseCycleMetadata.objects.update_or_create(
            realization=realization,
            defaults={"instruction_type": plan["unit"]["style"], "shares": plan["unit"]["shares"]},
        )
        return realization
