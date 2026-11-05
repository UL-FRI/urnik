"""Studis-backed, course-scoped exercise changes with durable previews/history."""

from collections import Counter, defaultdict
from decimal import Decimal, ROUND_DOWN

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import DatabaseError, transaction
from django.utils import timezone
from django.utils.translation import gettext as _
from ortools.sat.python import cp_model
from django.db.models import Count, OuterRef, Q, Subquery

from frinajave.models import ACTIVITY_TEACHERS_SIZE, CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import (
    Activity, CycleChangeProposal, CycleReconciliationSettings, ExerciseCycleMetadata, Student, Subject,
)
from friprosveta.services.cycle_constraints import group_can_attend, overlap, slot_errors
from friprosveta.services.cycle_source import digest, refresh_cycle_source
from friprosveta.services.activity_time_preferences import ActivityTimePreferenceIndex
from friprosveta.services.cycle_delivery import (
    ONLINE_ACTIVITY_TYPES, cycle_delivery_allowance, activity_delivery_counts, scheduled_delivery_counts,
)
from friprosveta.services.course_delivery import activity_online_ids
from friprosveta.services.cycle_rounding import rounded_teaching_credits, teaching_units, SHARE_PRECISION
from friprosveta.services.cycle_retirement_history import close_retired_trades, retirement_history
from friprosveta.services.group_assignment_safety import EffectiveSectionCapacity, _lock_rows, locked_timetable
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.pad_groups import is_pad_group_name
from friprosveta.services.student_schedule_quality import day_metrics, solve_student_destinations
from timetable.models import (
    ActivityRealization, Allocation, Group, GroupTimePreference, GroupValuePreference, SolverConstraint,
    StudyModule, TagDescriptivePreference, TagTimePreference, TagValuePreference,
    Teacher, TeacherActivityTimePreference, CourseExerciseDeliveryPreference, TeacherTimePreference, TeacherValuePreference, Timetable, TimetableSet,
    Tag, WEEKDAYS, WORKHOURS,
)


class CycleBlocked(ValueError):
    pass


class RetirementNeedsRepartition(CycleBlocked):
    """Whole groups cannot move, but individual course redistribution may fit."""

    def __init__(self, message, limits):
        super().__init__(message)
        self.limits = limits


def studis_manager_subject_codes(user, timetable):
    """The latest Studis refresh for this timetable's configured term is authoritative."""
    config = CycleReconciliationSettings.objects.filter(timetable=timetable).first()
    teacher_code = Teacher.objects.filter(user_id=user.pk).values_list('code', flat=True).first()
    if config is None or teacher_code is None:
        return CycleSourceSnapshot.objects.none().values('subject_code')
    latest = CycleSourceSnapshot.objects.filter(
        timetable_set=config.timetable_set, subject_code=OuterRef('subject_code'),
    ).order_by('-pk').values('pk')[:1]
    return CycleSourceSnapshot.objects.filter(
        timetable_set=config.timetable_set, year=config.year, semester=config.semester,
        manager_codes__contains=[teacher_code], pk=Subquery(latest),
    ).values('subject_code')


def can_manage(user, subject, timetable):
    return user.is_staff or studis_manager_subject_codes(user, timetable).filter(subject_code=subject.code).exists()


def accessible_subjects(user, timetable):
    query = Subject.objects.filter(activities__activityset=timetable.activityset)
    if user.is_staff:
        return query.distinct()
    current_activities = Activity.objects.filter(activityset=timetable.activityset)
    return query.filter(
        Q(code__in=studis_manager_subject_codes(user, timetable))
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
        self.manager = can_manage(self.user, subject, self.timetable)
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

    @staticmethod
    def _teacher_ids(rows):
        """Resolve Studis codes locally, using PROSTO for unimported teachers."""
        codes = {row.teacher_code for row in rows}
        known = dict(Teacher.objects.filter(code__in=codes).values_list("code", "pk"))
        missing = codes - known.keys()
        if missing:
            placeholders = Teacher.objects.filter(
                user__first_name__iexact="PROSTO", user__last_name__iexact="PROSTO",
            ).order_by("pk")
            placeholder = placeholders.filter(code="000001").first() or placeholders.first()
            if placeholder is not None:
                known.update((code, placeholder.pk) for code in missing)
        return known

    def _quota(self, rows, lecture_type):
        quota = Counter()
        physical = Counter()
        known = self._teacher_ids(rows)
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
        try:
            return teaching_units(activity.type, quota)
        except ValueError as error:
            raise CycleBlocked(str(error)) from error

    def _actual_unit(self, realization, rows):
        metadata = ExerciseCycleMetadata.objects.filter(realization=realization).first()
        teachers = list(realization.teachers.all())
        if metadata:
            shares = _normalize_shares(metadata.shares)
            style = metadata.instruction_type
        else:
            teacher_ids = self._teacher_ids(rows)
            assigned_ids = {teacher.pk for teacher in teachers}
            styles = {
                row.instruction_type or 1 for row in rows
                if row.lecture_type == realization.activity.activity.lecture_type_id
                and teacher_ids.get(row.teacher_code) in assigned_ids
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

    def _retirement_physical_quota(self, activity, rows, quota):
        """Current Studis credits minus explicitly approved remote teaching credits."""
        required = quota.copy()
        online_ids = set()
        try:
            # Entitlements are shared by activities of the same teaching type.
            for sibling in self.activities.filter(lecture_type_id=activity.lecture_type_id):
                online_ids.update(self._online_cycle_ids(sibling))
        except ValueError as error:
            raise CycleBlocked(str(error)) from error
        for realization in ActivityRealization.objects.filter(pk__in=online_ids).prefetch_related('teachers'):
            unit = self._actual_unit(realization, rows)
            for tid, credit in unit['shares'].items():
                required[(int(tid), unit['style'])] -= Decimal(credit)
        return Counter({key: max(Decimal(0), amount) for key, amount in required.items()})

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
        teacher_ids = self._teacher_ids(rows)
        result = []
        for activity in self.activities.select_related("subject", "lecture_type"):
            desired = None
            try:
                desired = self._desired_units(activity, rows)
                quota, _physical = self._quota(rows, activity.lecture_type_id)
                actual, _actual_physical = self._credits(activity, rows)
                scheduled = self._scheduled_credits(activity, rows)
                issue = ""
            except CycleBlocked as error:
                quota, actual, scheduled, issue = Counter(), Counter(), Counter(), str(error)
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
                                    if teacher_ids.get(row.teacher_code) == teacher.pk
                                   and row.lecture_type == activity.lecture_type_id
                                   and (row.instruction_type or 1) == style), Decimal(0)),
                              "entitlement": quota[(tid, style)], "current": actual[(tid, style)],
                              "scheduled": scheduled[(tid, style)],
                              "difference": quota[(tid, style)] - actual[(tid, style)]})
            realizations = activity.realizations.prefetch_related("teachers", "groups", "allocations__classroom")
            if not self.manager:
                realizations = realizations.filter(teachers=self.actor_teacher)
            result.append({"activity": activity, "items": items, "issue": issue,
                            "realizations": realizations,
                            "desired_count": len(desired) if desired is not None else None,
                            "rounding": rounding})
        warnings = [row.source_warning for row in rows if row.source_warning]
        for activity in self.activities:
            quota, _physical = self._quota(rows, activity.lecture_type_id)
            delivery_counts = activity_delivery_counts(activity, self.timetable)
            for tid in {tid for tid, _style in quota}:
                teacher = Teacher.objects.get(pk=tid)
                try:
                    allowance = cycle_delivery_allowance(activity, self.timetable, teacher, counts_and_rows=delivery_counts)
                except ValueError as error:
                    warnings.append(str(error))
                    continue
                if allowance.requested > allowance.maximum:
                    warnings.append(_("The online-cycle request exceeds the allowed maximum. Update it in Settings."))
        return snapshot, result, sorted(set(warnings))

    def _world(self):
        world = LateExerciseGroupAssigner(self.timetable)
        world._load()
        return world

    def _state(self, world, snapshot, rows):
        # Include mutable constraints not covered by the attendance helper.
        prefset = self.timetable.preferenceset
        constraint_data = {}
        for model in (TeacherActivityTimePreference, TeacherTimePreference, TeacherValuePreference, TagTimePreference,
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
        resolved_teachers = self._teacher_ids(rows)
        current_teachers = list(Teacher.objects.filter(
            pk__in=resolved_teachers.values()
        ).order_by("pk").values("pk", "code", "user_id", "user__first_name", "user__last_name"))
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
                "course_delivery_preferences": [{
                    "id": preference.pk, "online_cycles": preference.online_cycles,
                    "confirmed": preference.assignment_confirmed, "signature": preference.assignment_signature,
                    "realizations": list(preference.online_realizations.order_by("pk").values_list("pk", flat=True)),
                } for preference in CourseExerciseDeliveryPreference.objects.filter(timetable=self.timetable, subject=self.subject)],
                "rounding_policy": "course-type-style-ceiling-v1",
                "scheduling_windows": {
                    model.__name__: list(model.objects.filter(timetable=self.timetable).order_by('pk').values())
                    for model in self._window_models()
                },
                "config": [self.config.pk, self.config.year, self.config.semester, self.config.timetable_set_id],
                "cycles": [{"id": r.pk, "teacher": r.teacher_code, "type": r.lecture_type,
                            "style": r.instruction_type, "cycles": str(r.cycles), "on_site": str(r.cycles_on_site)} for r in rows],
                "teachers": teacher_links, "activities": activity_data, "constraints": constraint_data,
                "teacher_resolution": sorted(resolved_teachers.items()),
                "teacher_profiles": current_teachers, "teacher_tags": teacher_tags,
                "activity_tags": tagged_activities, "realization_tags": tagged_realizations,
                "classroom_ids": list(self.timetable.classrooms.values_list("pk", flat=True)),
                "rules": rules, "modules": modules,
                 "metadata": list(ExerciseCycleMetadata.objects.filter(realization_id__in=current_rids).order_by("pk").values())}

    @staticmethod
    def _window_models():
        from friprosveta.models import (
            ActivityTypeSchedulingRestriction, ActivityRealizationSchedulingWindow, TeacherSchedulingWindow,
        )
        return (ActivityTypeSchedulingRestriction, ActivityRealizationSchedulingWindow, TeacherSchedulingWindow)

    def _placement(self, activity, day, start, room, *, capacities=None, eligible_rooms=None, room_discretion=False,
                    realization=None):
        if room.is_virtual and activity.type not in ONLINE_ACTIVITY_TYPES:
            raise CycleBlocked(_("Only exercise activities can be taught online."))
        try:
            online = self._online_cycle_ids(activity)
            if room.is_virtual != (realization is not None and realization.pk in online):
                raise ValueError(_("The room must match the course's selected on-site/online assignment."))
        except ValueError as error:
            raise CycleBlocked(str(error)) from error
        if day not in dict(WEEKDAYS) or start not in dict(WORKHOURS):
            raise CycleBlocked(_("Invalid timetable day or start time."))
        if not self.timetable.classroomset_id or not (
            room.pk in eligible_rooms if eligible_rooms is not None else
            self.timetable.classrooms.filter(pk=room.pk).exists()
        ):
            raise CycleBlocked(_("The room is not in this timetable's classroom set."))
        if not room.is_virtual and not room_discretion and not (room.pk in eligible_rooms if eligible_rooms is not None
                 else activity.preferred_rooms(self.timetable).filter(pk=room.pk).exists()):
            raise CycleBlocked(_("The room does not satisfy this activity's requirements."))
        minutes = int(start[:2]) * 60 + int(start[3:])
        if room.is_virtual:
            capacity = max((size for (kind, _style), (_teachers, size) in ACTIVITY_TEACHERS_SIZE.items() if kind == activity.type), default=room.capacity)
        elif room_discretion:
            capacity = room.capacity
        else:
            capacities = capacities or EffectiveSectionCapacity({activity.pk}, {room.pk})
            capacity = capacities.capacity(activity.pk, room.pk, room.capacity)
        if capacity is None or capacity <= 0:
            raise CycleBlocked(_("The room has no usable capacity for this exercise."))
        if realization is not None and realization.intended_size > 0:
            capacity = min(capacity, realization.intended_size)
        return {"id": -1, "day": day, "start": minutes, "end": minutes + activity.duration * 60,
                "room": room, "capacity": capacity, "activity": activity.pk, 'type': activity.type,
                "realization": realization.pk if realization is not None else -1,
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

    def _new_units(self, activity, rows, primary_teacher):
        """Distinct remaining Studis units containing the selected teacher."""
        desired = self._desired_units(activity, rows)
        quota, _physical = self._quota(rows, activity.lecture_type_id)
        actual, _onsite = self._credits(activity, rows)
        units = []
        for unit in desired:
            if str(primary_teacher.pk) not in unit["shares"]:
                continue
            if all(quota[(int(tid), unit["style"])] - actual[(int(tid), unit["style"])] >= Decimal(credit)
                   for tid, credit in unit["shares"].items()):
                if unit not in units:
                    units.append(unit)
        if not units:
            raise CycleBlocked(_("Studis does not authorize an additional cycle for this teacher/team."))
        return units

    def _new_unit(self, activity, rows, primary_teacher, *, selected=None):
        # Revalidate a searched unit against current entitlement instead of
        # trusting its stored style/shares or reverting to the first unit.
        for unit in self._new_units(activity, rows, primary_teacher):
            if selected is not None and unit != selected:
                continue
            if not self.manager and set(unit["shares"]) != {str(self.actor_teacher.pk)}:
                raise CycleBlocked(_("A course manager must reconcile this co-taught or fractional cycle."))
            return unit
        raise CycleBlocked(_("Studis does not authorize an additional cycle for this teacher/team."))

    def _minimum_onsite_ok(self, activity, unit, rows):
        if not hasattr(self, "_delivery_counts_cache"):
            self._delivery_counts_cache = {}
        if activity.pk not in self._delivery_counts_cache:
            self._delivery_counts_cache[activity.pk] = activity_delivery_counts(activity, self.timetable)
        counts = self._delivery_counts_cache[activity.pk]
        allowances = {}
        for teacher in Teacher.objects.filter(pk__in=unit["shares"]):
            try:
                allowance = cycle_delivery_allowance(activity, self.timetable, teacher, counts_and_rows=counts,
                                                    online_ids=self._online_cycle_ids(activity))
                allowance.validate()
            except ValueError as error:
                raise CycleBlocked(str(error)) from error
            allowances[teacher.pk] = allowance
        return allowances

    def _delivery_options(self, activity, unit, rows, *, exclude=None):
        self._minimum_onsite_ok(activity, unit, rows)
        online = exclude is not None and exclude in self._online_cycle_ids(activity)
        return not online, online

    def _reset_delivery_cache(self):
        self._delivery_ids_cache = {}
        self._delivery_counts_cache = {}

    def _online_cycle_ids(self, activity):
        if not hasattr(self, "_delivery_ids_cache"):
            self._delivery_ids_cache = {}
        if activity.pk not in self._delivery_ids_cache:
            self._delivery_ids_cache[activity.pk] = activity_online_ids(activity, self.timetable)
        return self._delivery_ids_cache[activity.pk]

    def _onsite_ok(self, activity, unit, rows, room, *, exclude=None):
        physical_allowed, online_allowed = self._delivery_options(activity, unit, rows, exclude=exclude)
        if room.is_virtual and not online_allowed:
            raise CycleBlocked(_("The whole online-cycle allowance is already used."))
        if not room.is_virtual and not physical_allowed:
            raise CycleBlocked(_("The remaining cycle must be online; update the online choice or choose a virtual room."))

    def _candidate_groups_for_add(self, activity, placement, world, *, required=()):
        """Share attendance eligibility between slot search and the final planner."""
        placement = dict(placement, type=activity.type)
        candidates = []
        # Existing realizations can carry direct post-generation assignments
        # without a matching activity link. They use the same eligibility rules.
        for gid in sorted(world.activity_groups[activity.pk] | set(required)):
            if gid not in world.groups:
                continue
            group = world.groups[gid]
            if not (group["size"] or 0) > 0 or group["short_name"].startswith("EX") or is_pad_group_name(group["short_name"]):
                continue
            assigned = [rid for rid in world.realizations[activity.pk] if gid in world.realization_groups[rid]]
            if any(rid in world.allocated_realizations for rid in assigned) or len(assigned) > 1:
                continue
            members = world.members[gid]
            if any((sid, activity.subject_id) in world.pad_enrolled for sid in members):
                continue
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
        return candidates

    def _groups_for_add(self, activity, unit, placement, world, *, pinned=None, required=(), reserved_followers=()):
        capacity = min(placement["capacity"], self._teaching_capacity(activity, unit))
        candidates = self._candidate_groups_for_add(activity, placement, world, required=required)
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
        self._reset_delivery_cache()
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
        physical_authorized, remote_authorized = self._delivery_options(
            activity, unit, rows, exclude=realization.pk if realization else None,
        )
        for day, _label in WEEKDAYS:
            for start, _label in WORKHOURS:
                for room in rooms:
                    if not room.is_virtual and not physical_authorized:
                        continue
                    if room.is_virtual and not remote_authorized:
                        continue
                    try:
                        placement = self._placement(activity, day, start, room, capacities=capacities,
                                                    eligible_rooms=room_ids, room_discretion=True,
                                                    realization=realization)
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

    def available_slots(self, activity, teacher, *, realization=None, new_unit=None):
        """All permitted empty time/room combinations for the chosen teaching team.

        This is a read-only occupancy check. Attendance/group choices are planned
        separately at preview and revalidated under locks at apply.
        """
        self._reset_delivery_cache()
        if not self.activities.filter(pk=activity.pk).exists():
            raise PermissionDenied
        _snapshot, rows = self.source()
        self._authorize_teacher(teacher)
        unit = (self._schedule_unit(activity, realization, teacher, rows)
                if realization is not None else self._new_unit(activity, rows, teacher, selected=new_unit))
        self._minimum_onsite_ok(activity, unit, rows)
        if not self.timetable.classroomset_id:
            raise CycleBlocked(_('No classrooms are configured for this timetable.'))
        world = self._world()
        rooms = list(self.timetable.classrooms.order_by('short_name', 'pk'))
        room_ids = {room.pk for room in rooms}
        onsite_allowed, remote_allowed = self._delivery_options(
            activity, unit, rows, exclude=realization.pk if realization else None,
        )
        slots = []
        for day, label in WEEKDAYS:
            for start, _label in WORKHOURS:
                for room in rooms:
                    if not (remote_allowed if room.is_virtual else onsite_allowed):
                        continue
                    try:
                        placement = self._placement(activity, day, start, room,
                                                    eligible_rooms=room_ids, room_discretion=True,
                                                    realization=realization)
                        self._check_placement(activity, unit, placement, world)
                    except CycleBlocked:
                        continue
                    slots.append({'day': day, 'day_label': str(label), 'start': start,
                                  'end': '{:02d}:{:02d}'.format(*divmod(placement['end'], 60)),
                                  'room_id': room.pk, 'room_label': room.short_name,
                                   'room_name': room.name, 'capacity': placement['capacity'],
                                  'is_virtual': room.is_virtual})
        return slots

    def preview_automatic(self, activity, teacher, *, realization=None):
        """Choose a safe slot for one missing or unplaced exercise cycle.

        The existing reconciliation planner uses CP-SAT to select compatible
        student groups at each candidate slot. Only the chosen plan is stored;
        apply rechecks it against the current timetable under locks.
        """
        operation, parameters = self.automatic_placement(activity, teacher, realization=realization)
        return self.preview(operation, parameters)

    def automatic_placement(self, activity, teacher, *, realization=None):
        """Read-only search for a feasible, attendance-bearing placement."""
        self._reset_delivery_cache()
        if not self.activities.filter(pk=activity.pk).exists():
            raise PermissionDenied
        self._authorize_teacher(teacher)
        if self.activities.filter(lecture_type_id=activity.lecture_type_id).count() != 1:
            raise CycleBlocked(_("Several exercise activities share this Studis teaching type; an operator must choose the cycle manually."))
        _snapshot, rows = self.source()
        unplaced = ([realization] if realization is not None else list(
            activity.realizations.filter(teachers=teacher, allocations__isnull=True)
            .order_by('pk').distinct()
        ))
        choices = [('schedule', existing) for existing in unplaced]
        if realization is None:
            choices.append(('add', None))
        world = self._world()
        rooms = {room.pk: room for room in self.timetable.classrooms.all()}
        preferred_rooms = set(activity.preferred_rooms(self.timetable).values_list('pk', flat=True))
        preferred_rooms.update(self.timetable.classrooms.filter(is_virtual=True).values_list('pk', flat=True))
        capacities = EffectiveSectionCapacity({activity.pk}, preferred_rooms)
        time_preferences = ActivityTimePreferenceIndex(self.timetable)
        blocked_reasons = []
        pad_reason = None
        for operation, existing in choices:
            try:
                if existing is not None and (any(
                        is_pad_group_name(group.short_name) or any(
                            (sid, activity.subject_id) in world.pad_enrolled for sid in world.members[group.pk]
                        ) for group in existing.groups.all()
                ) or any(
                        (sid, activity.subject_id) in world.pad_enrolled
                        for sid in world.followers_by_realization[existing.pk]
                )):
                    pad_reason = _("This cycle still has PAD exercise attendance. Run reconcile_pad_exercises and review explicit PAD follows before changing the cycle.")
                    raise CycleBlocked(pad_reason)
                if operation == 'add':
                    quota, _physical = self._quota(rows, activity.lecture_type_id)
                    current, _actual_physical = self._credits(activity, rows)
                    if any(current[key] > quota[key] for key in current):
                        raise CycleBlocked(_("Existing exercise cycles have surplus teaching assignments. Transfer or retire them before automatically creating another cycle."))
                    if activity.realizations.count() >= len(self._desired_units(activity, rows)):
                        raise CycleBlocked(_("Existing exercise cycles already cover this course's Studis entitlement. Reconcile their teaching teams instead of creating another cycle."))
                units = ([self._schedule_unit(activity, existing, teacher, rows)] if existing
                         else self._new_units(activity, rows, teacher))
            except CycleBlocked as error:
                if realization is not None:
                    raise
                blocked_reasons.append(str(error))
                continue
            required = set(existing.groups.values_list('pk', flat=True)) if existing else set()
            followers = world.followers_by_realization[existing.pk] if existing else set()
            # Try every eligible teaching unit, including other styles and teams,
            # before declaring that this teacher cannot be placed.
            for unit in units:
                try:
                    slots = self.available_slots(activity, teacher, realization=existing,
                                                 new_unit=unit if existing is None else None)
                except CycleBlocked as error:
                    if realization is not None:
                        raise
                    blocked_reasons.append(str(error))
                    continue
                candidates = []
                for slot in slots:
                    if slot['room_id'] not in preferred_rooms:
                        continue
                    room = rooms[slot['room_id']]
                    try:
                        placement = self._placement(activity, slot['day'], slot['start'], room,
                                                    capacities=capacities, realization=existing)
                    except CycleBlocked:
                        continue
                    capacity = min(placement['capacity'], self._teaching_capacity(activity, unit))
                    possible = [gid for gid, _source in self._candidate_groups_for_add(activity, placement, world, required=required)
                                if max(world.groups[gid]['size'], len(world.members[gid])) <= capacity]
                    if (not possible and not followers) or required - set(possible):
                        continue
                    covered = len(set(followers) | set().union(*(
                        world.members[gid] - world.followers for gid in possible
                    )))
                    if not covered:
                        continue  # Do not manufacture a new empty teaching cycle.
                    candidates.append((covered, slot))
                # Look at the most promising coverage first; never stop searching
                # merely because the first day/time cannot pass the full planner.
                for _covered, slot in sorted(
                    candidates, key=lambda item: (
                        -item[0],
                        -time_preferences.slot_score(activity.pk, unit['shares'], item[1]['day'], item[1]['start'], activity.duration),
                        item[1]['day'], item[1]['start'], item[1]['room_id'],
                    )
                ):
                    params = {'activity': activity.pk, 'teacher': teacher.pk,
                              'day': slot['day'], 'start': slot['start'], 'room': slot['room_id'],
                              'auto_selected': True}
                    if existing is not None:
                        params['realization'] = existing.pk
                    else:
                        params['unit'] = unit
                    try:
                        self._project(self.build_plan(operation, params, world, rows), world)
                    except CycleBlocked:
                        continue
                    return operation, params
        if pad_reason is not None:
            raise CycleBlocked(pad_reason)
        if blocked_reasons:
            raise CycleBlocked(blocked_reasons[-1])
        raise CycleBlocked(_("No safe placement was found for an authorized exercise cycle with students. Review available rooms, teaching teams and group constraints."))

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

    def _retirement(self, activity, realization, world, rows, *, pinned=None, allow_new_clashes=False,
                    student_friendly=False):
        if realization.allocations.exclude(timetable=self.timetable).exists():
            raise CycleBlocked(_("This cycle is allocated in another timetable."))
        if SolverConstraint.objects.filter(timetable=self.timetable, active=True, realizations=realization).exists():
            raise CycleBlocked(_("An explicit solver constraint references this cycle; an operator must reconcile it first."))
        from friprosveta.models import ActivityRealizationSchedulingWindow
        from timetable.models import Tag
        if ActivityRealizationSchedulingWindow.objects.filter(timetable=self.timetable, realization=realization).exists():
            raise CycleBlocked(_("A scheduling-window rule references this cycle; reconcile it before retiring the cycle."))
        if Tag.objects.filter(activity_realizations=realization).exists():
            raise CycleBlocked(_("A realization-specific tag references this cycle; reconcile its rules first."))
        targets = {rid: allocation for rid, allocation in world.scheduled[activity.pk].items()
                   if rid != realization.pk and rid not in world.foreign_realization_ids and rid not in world.multiple_allocations[activity.pk]}
        target_limits = {}
        for target in activity.realizations.filter(pk__in=targets):
            placement = targets[target.pk]
            try:
                teaching_limit = self._teaching_capacity(activity, self._actual_unit(target, rows))
            except CycleBlocked:
                continue
            if placement['capacity'] is not None:
                target_limits[target.pk] = min(placement['capacity'], teaching_limit,
                                              target.intended_size if target.intended_size > 0 else teaching_limit)
        targets = {rid: placement for rid, placement in targets.items() if rid in target_limits}
        groups = list(realization.groups.all())
        if any(group.groupset_id != self.timetable.groupset_id for group in groups):
            raise CycleBlocked(_("The cycle contains groups owned by another timetable."))
        if any(is_pad_group_name(group.short_name) or any(
                (sid, activity.subject_id) in world.pad_enrolled for sid in world.members[group.pk]
        ) for group in groups):
            raise CycleBlocked(_("PAD exercise attendance requires manual review before retiring this cycle."))
        if any((sid, activity.subject_id) not in world.enrolled for group in groups for sid in world.members[group.pk]):
            raise CycleBlocked(_("Reconcile unenrolled group members before retiring this cycle."))
        source_ids = {a["id"] for a in world.allocations.values() if a["realization"] == realization.pk}
        source_followers = set(Student.follows.through.objects.filter(activityrealization_id=realization.pk).values_list("student_id", flat=True))
        if any((sid, activity.subject_id) not in world.enrolled for sid in source_followers):
            raise CycleBlocked(_('Reconcile unenrolled explicit followers before retiring this cycle.'))
        follower_groups = defaultdict(set)
        relevant_groups = world.activity_groups[activity.pk] | {
            gid for rid in world.realizations[activity.pk] for gid in world.realization_groups[rid]
        }
        for gid in relevant_groups:
            for sid in world.members[gid] & source_followers:
                follower_groups[sid].add(gid)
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
        if student_friendly:
            if not hasattr(world, '_retirement_custom_groups'):
                custom = set(GroupValuePreference.objects.filter(
                    preferenceset=self.timetable.preferenceset).values_list('group_id', flat=True))
                from friprosveta.services.group_assignment_safety import exercise_group_constraints
                custom.update(exercise_group_constraints(self.timetable).values_list('groups__pk', flat=True))
                for model in (TagValuePreference, TagDescriptivePreference):
                    query = model.objects.filter(preferenceset=self.timetable.preferenceset)
                    if model is TagDescriptivePreference:
                        query = query.exclude(typename='COMMENT')
                    custom.update(query.values_list('tag__groups__pk', flat=True))
                world._retirement_custom_groups = custom - {None}
            moving_groups = {key[1] for key in units if key[0] == 'group'}
            moving_groups.update(gid for sid in source_followers for gid in follower_groups[sid])
            if any(world.availability.lineage(gid) & world._retirement_custom_groups for gid in moving_groups):
                raise CycleBlocked(_('Inherited custom group rules need review before automatic retirement.'))
        if pinned is not None and pinned.get('attendance_rebalance'):
            raise RetirementNeedsRepartition(_('Revalidate individual exercise redistribution.'), target_limits)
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
                    if sid in source_followers and placement['id'] not in world.attendance[sid] and any(
                            not group_can_attend(gid, placement, world, exclude_realization=realization.pk)
                            for gid in follower_groups[sid]):
                        eligible = False
                        break
                    existing = [world.allocations[aid] for aid in world.attendance[sid] - source_ids]
                    fixed_clash = any(world._overlap(a, b) for n, a in enumerate(existing) for b in existing[n + 1:])
                    new_minutes = sum(world._overlap(placement, a) for a in existing if a["id"] != placement["id"])
                    if not allow_new_clashes and new_minutes and placement['id'] not in world.attendance[sid]:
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
                if key[0] == "follow":
                    raise RetirementNeedsRepartition(
                        _("An explicitly assigned student has no eligible destination (student record #{}). ")
                        .format(key[1]) + _("Check clashes, capacity and availability."), target_limits)
                raise RetirementNeedsRepartition(
                    _("Group #{} has no eligible destination. ").format(key[1])
                    + _("Check clashes, capacity and availability."), target_limits)
            model.Add(sum(valid) == 1)
        for rid, placement in targets.items():
            group_members = set().union(*(world.members[gid] for gid in world.realization_groups[rid]))
            existing = sum(max(world.group_details[gid]["size"] or 0, len(world.members[gid]))
                           for gid in world.realization_groups[rid])
            existing += len(world.followers_by_realization[rid] - group_members)
            weight = lambda key: max(world.groups[key[1]]["size"] or 0, len(units[key])) if key[0] == "group" else int(key[1] not in group_members | world.followers_by_realization[rid])
            limit = target_limits[rid]
            model.Add(existing + sum(weight(key) * var for (key, target), var in options.items() if target == rid) <= max(existing, limit))
        student_targets = defaultdict(lambda: defaultdict(list))
        for (key, rid), var in options.items():
            for sid in units[key]:
                if sid not in world.followers or sid in source_followers:
                    student_targets[sid][rid].append(var)
        choices = []
        for sid, targets_for_student in student_targets.items():
            active_targets = []
            for rid, vars_for_student in targets_for_student.items():
                active = model.NewBoolVar(f"student_{sid}_target_{rid}")
                model.AddMaxEquality(active, vars_for_student)
                active_targets.append(active)
                choices.append((sid, rid, active))
            model.Add(sum(active_targets) <= 1)
        for rid, placement in targets.items():
            attending = {sid for sid, ids in world.attendance.items() if placement['id'] in ids}
            additions = [active for sid, target, active in choices if target == rid and sid not in attending]
            model.Add(len(attending) + sum(additions) <= max(len(attending), target_limits[rid]))
        if pinned is not None:
            pinned_groups = {item["group"]: item["to"] for item in pinned["groups"]}
            pinned_follows = {item["student"]: item["to"] for item in pinned["follows"]}
            for key in units:
                target = (pinned_groups if key[0] == "group" else pinned_follows).get(key[1])
                if (key, target) not in options:
                    raise CycleBlocked(_("A proposed retirement destination is no longer eligible."))
                model.Add(options[(key, target)] == 1)
        if student_friendly and pinned is None:
            solver, status = solve_student_destinations(
                model, choices, world, source_ids, targets, self._tutoring_activities(world),
            )
        else:
            model.Minimize(sum(affected_terms) * 1_000_000_000 + sum(minute_terms))
            solver = cp_model.CpSolver()
            solver.parameters.max_time_in_seconds = 5
            solver.parameters.num_search_workers = 1
            status = solver.Solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            raise RetirementNeedsRepartition(
                _("Remaining cycles cannot accommodate these groups/students within capacity."), target_limits)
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
    def _tutoring_activities(world):
        if not hasattr(world, '_retirement_tutoring'):
            from timetable.models import Activity as BaseActivity
            world._retirement_tutoring = set(BaseActivity.objects.filter(
                pk__in={a['activity'] for a in world.allocations.values()},
            ).filter(Q(type__istartswith='TUT') | Q(name__icontains='tutor') |
                     Q(short_name__icontains='TUT')).values_list('pk', flat=True))
        return world._retirement_tutoring

    @staticmethod
    def _metrics(allocations, attendance):
        from friprosveta.services.group_assignment_safety import attendance_overlap
        affected = pairs = minutes = 0
        for ids in attendance.values():
            entries = [allocations[aid] for aid in ids]
            clashes = [attendance_overlap(a, b)
                       for n, a in enumerate(entries) for b in entries[n + 1:]]
            affected += any(clashes)
            pairs += sum(value > 0 for value in clashes)
            minutes += sum(clashes)
        return [affected, pairs, minutes]

    @staticmethod
    def _clash_pairs(allocations, attendance):
        from friprosveta.services.group_assignment_safety import student_clash_pairs
        return student_clash_pairs(allocations, attendance)

    @staticmethod
    def _clash_slot(allocation, subject_codes):
        def clock(minutes):
            return "{:02d}:{:02d}".format(*divmod(minutes, 60))
        return {"subject": subject_codes.get(allocation["activity"], "—"),
                "type": allocation.get("type") or "—",
                "day": allocation["day"], "start": clock(allocation["start"]), "end": clock(allocation["end"])}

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
                               'type': activity.type,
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
        if plan.get('attendance_rebalance'):
            # The balancer replaces this course's ordinary links using exclusive
            # course groups. All other activities retain exactly their attendance.
            for sid, ids in attendance.items():
                attendance[sid] = {aid for aid in ids if allocations[aid]['activity'] != plan['activity']}
            allocation_by_rid = {a['realization']: aid for aid, a in allocations.items()
                                 if a['activity'] == plan['activity']}
            for rid, cohorts in plan['attendance_rebalance']['assignments'].items():
                for members in cohorts.values():
                    for sid in members:
                        attendance[sid].add(allocation_by_rid[int(rid)])
        before = self._metrics(world.allocations, world.attendance)
        after = self._metrics(allocations, attendance)
        override = plan["operation"] == "retire" and plan.get("allow_retirement_clashes") is True
        before_pairs = self._clash_pairs(world.allocations, world.attendance)
        after_pairs = self._clash_pairs(allocations, attendance)
        if not override and after_pairs.keys() - before_pairs.keys():
            raise CycleBlocked(_("The change would increase student clashes; choose another cycle or slot."))
        if not override and (after[0] > before[0] or (after[0] == before[0] and after[2] > before[2])):
            raise CycleBlocked(_("The change would increase student clashes; choose another cycle or slot."))
        plan["student_metrics_before"], plan["student_metrics_after"] = before, after
        if plan["operation"] == "retire":
            source_ids = {aid for aid, a in world.allocations.items() if a['realization'] == plan['realization']}
            if plan.get('attendance_rebalance'):
                source_ids = {aid for aid, a in world.allocations.items() if a['activity'] == plan['activity']}
            for sid, ids in world.attendance.items():
                if not ids - source_ids <= attendance[sid]:
                    raise CycleBlocked(_('Retirement would remove attendance outside the selected cycle.'))
                if ids & source_ids and not any(allocations[aid]['activity'] == plan['activity']
                                               for aid in attendance[sid]):
                    raise CycleBlocked(_('Retirement would leave a student without this exercise activity.'))
            if plan.get('automatic_retirement'):
                if any(sum(world.allocations[aid]['activity'] == plan['activity'] for aid in ids) >
                       sum(allocations[aid]['activity'] == plan['activity'] for aid in attendance[sid])
                       for sid, ids in world.attendance.items() if ids & source_ids):
                    raise CycleBlocked(_('Retirement would collapse existing duplicate exercise attendance; review it individually.'))
                excluded = self._tutoring_activities(world)
                plan['student_days_before'] = day_metrics(world.allocations, world.attendance, excluded)
                plan['student_days_after'] = day_metrics(allocations, attendance, excluded)
                plan['students_moved'] = sum(world.attendance[sid] != attendance[sid]
                                             for sid in world.attendance.keys() | attendance.keys())
            subject_codes = dict(Activity.objects.filter(
                pk__in={a["activity"] for a in allocations.values()}
            ).values_list("pk", "subject__code"))
            plan["new_clashes"] = [
                {"student": sid, "first": self._clash_slot(allocations[first_id], subject_codes),
                 "second": self._clash_slot(allocations[second_id], subject_codes), "minutes": after_pairs[key],
                 "previously_affected": any(pair[0] == sid for pair in before_pairs)}
                for key in sorted(after_pairs.keys() - before_pairs.keys())
                for sid, first_id, second_id in [key]
            ]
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
        if parameters.get('auto_selected') is True:
            plan['auto_selected'] = True
        if operation != "add":
            realization = activity.realizations.filter(pk=parameters.get("realization")).first()
            if realization is None or not realization.teachers.filter(pk=teacher.pk).exists():
                raise CycleBlocked(_("The selected cycle does not belong to this teacher/activity."))
            if not self.manager and set(realization.teachers.values_list("pk", flat=True)) != {teacher.pk}:
                raise CycleBlocked(_("A course manager must change a co-taught or fractional cycle."))
            if realization.allocations.exclude(timetable=self.timetable).exists():
                raise CycleBlocked(_("This cycle is allocated in another timetable."))
            plan["realization"] = realization.pk
            if (any(is_pad_group_name(group.short_name) or any(
                    (sid, activity.subject_id) in world.pad_enrolled for sid in world.members[group.pk]
            ) for group in realization.groups.all()) or any(
                    (sid, activity.subject_id) in world.pad_enrolled
                    for sid in world.followers_by_realization[realization.pk])):
                raise CycleBlocked(_("This cycle still has PAD exercise attendance. Run reconcile_pad_exercises and review explicit PAD follows before changing the cycle."))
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
            unit = (self._schedule_unit(activity, realization, teacher, rows) if operation == "schedule"
                    else self._new_unit(activity, rows, teacher, selected=parameters.get("unit")))
            room = Classroom.objects.filter(pk=parameters.get("room")).first()
            if room is None:
                raise CycleBlocked(_("Choose a room."))
            room_discretion = parameters.get('auto_selected') is not True
            placement = self._placement(activity, parameters.get("day"), parameters.get("start"), room,
                                        room_discretion=room_discretion, realization=realization)
            self._check_placement(activity, unit, placement, world)
            self._onsite_ok(activity, unit, rows, room, exclude=realization.pk if realization else None)
            plan.update(unit=unit, day=parameters["day"], start=parameters["start"], room=room.pk,
                        capacity=min(placement["capacity"], self._teaching_capacity(activity, unit)),
                        room_discretion=room_discretion)
            required = set(realization.groups.values_list("pk", flat=True)) if realization else set()
            followers = world.followers_by_realization[realization.pk] if realization else set()
            plan["groups"] = self._groups_for_add(activity, unit, placement, world,
                                                 pinned=pinned["groups"] if pinned else None,
                                                 required=required, reserved_followers=followers)
            if plan.get('auto_selected') and not followers and not any(
                    world.members[move['group']] - world.followers for move in plan['groups']):
                raise CycleBlocked(_("No safe placement was found for an authorized exercise cycle with students. Review available rooms, teaching teams and group constraints."))
            if realization:
                for move in plan["groups"]:
                    move["to"] = realization.pk
        elif operation == "retire":
            if CourseExerciseDeliveryPreference.objects.filter(
                timetable=self.timetable, online_cycles__gt=0, online_realizations=realization,
            ).exists():
                raise CycleBlocked(_("This cycle is selected for online delivery. Update the course's online-cycle selection before retiring it."))
            if parameters.get('automatic_retirement') is True:
                from friprosveta.models import ManualActivity
                if ManualActivity.objects.filter(activity=activity).exists():
                    raise CycleBlocked(_('Manual activities are not retired automatically.'))
                if realization.allocations.count() > 1:
                    raise CycleBlocked(_('Multiple allocations require individual retirement review.'))
                ordinary = self.activities.filter(lecture_type_id=activity.lecture_type_id,
                                                  manual_definition__isnull=True)
                recorded = ordinary.aggregate(
                    count=Count('realizations'))['count']
                if recorded <= len(self._desired_units(activity, rows)):
                    raise CycleBlocked(_('Studis does not identify a surplus scheduling cycle for this course/type.'))
                plan['automatic_retirement'] = True
                plan['retired_allocations'] = list(realization.allocations.order_by('pk').values(
                    'pk', 'timetable_id', 'day', 'start', 'classroom_id',
                ))
                plan['retired_intended_size'] = realization.intended_size
            allow_new_clashes = parameters.get("allow_retirement_clashes") is True
            if allow_new_clashes and not self.manager:
                raise PermissionDenied
            unit = self._actual_unit(realization, rows)
            if not any(actual[(int(tid), unit["style"])] > quota[(int(tid), unit["style"])] for tid in unit["shares"]):
                raise CycleBlocked(_("Studis does not identify this teacher/team's cycle as surplus."))
            if any(actual[(int(tid), unit["style"])] - Decimal(credit) < quota[(int(tid), unit["style"])]
                   for tid, credit in unit["shares"].items()):
                raise CycleBlocked(_("Retirement would leave a teaching team member below Studis entitlement; use a teacher transfer."))
            if plan.get('automatic_retirement'):
                ordinary_credits = Counter()
                for cycle in ActivityRealization.objects.filter(activity__in=ordinary):
                    normal_unit = self._actual_unit(cycle, rows)
                    ordinary_credits.update({(int(tid), normal_unit['style']): Decimal(credit)
                                             for tid, credit in normal_unit['shares'].items()})
                if any(ordinary_credits[(int(tid), unit['style'])] - Decimal(credit)
                       < quota[(int(tid), unit['style'])] for tid, credit in unit['shares'].items()):
                    raise CycleBlocked(_('Retirement would leave a teaching team member below Studis entitlement; use a teacher transfer.'))
                _remaining, physical_after = self._credits(activity, rows, exclude=realization.pk)
                physical_quota = self._retirement_physical_quota(activity, rows, quota)
                if any(physical_after[key] < min(_actual_physical[key], required)
                       for key, required in physical_quota.items()):
                    raise CycleBlocked(_('Retirement would reduce required on-site teaching coverage.'))
            plan["unit"] = unit
            plan["allow_retirement_clashes"] = allow_new_clashes
            try:
                plan["groups"], plan["follows"] = self._retirement(
                    activity, realization, world, rows, pinned=pinned, allow_new_clashes=allow_new_clashes,
                    student_friendly=plan.get('automatic_retirement', False),
                )
            except RetirementNeedsRepartition as blocked:
                from friprosveta.services.exercise_balancing import BalanceBlocked, ExerciseGroupBalancer
                try:
                    balancer = ExerciseGroupBalancer(self.timetable, self.subject.code, activity.type,
                                                      repair=True, time_limit=10)
                    balance = balancer.plan_destinations(blocked.limits, pinned_assignments=(
                        pinned['attendance_rebalance']['assignments']
                        if pinned and pinned.get('attendance_rebalance') else None))
                    if balance.error:
                        raise BalanceBlocked(balance.error)
                    if balance.new_clashes:
                        raise BalanceBlocked('Individual redistribution would introduce new student clashes.')
                except BalanceBlocked as error:
                    raise CycleBlocked(f'{blocked} Individual redistribution: {error}') from error
                plan['attendance_rebalance'] = {
                    'baseline': balance.baseline, 'assignments': balance.assignments, 'loads': balance.loads,
                }
            plan['retired_history'] = retirement_history(realization)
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

    def preview(self, operation, parameters, *, pinned=None):
        self._reset_delivery_cache()
        snapshot, rows = self.source()
        world = self._world()
        state = self._state(world, snapshot, rows)
        try:
            plan = self._project(self.build_plan(operation, parameters, world, rows, pinned=pinned), world)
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
        self._reset_delivery_cache()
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
                self.manager = can_manage(self.user, self.subject, self.timetable)
                self.actor_teacher = Teacher.objects.filter(user_id=self.user.pk).first()
                if not accessible_subjects(self.user, self.timetable).filter(pk=self.subject.pk).exists():
                    raise PermissionDenied
                if not self.manager and proposal.requested_by_id != self.user.pk:
                    raise PermissionDenied
                self.config = CycleReconciliationSettings.objects.select_for_update().get(timetable=self.timetable)
                TimetableSet.objects.select_for_update().get(pk=self.config.timetable_set_id)
                source_rows = list(TeacherSubjectCycles.objects.select_for_update().filter(
                    timetable_set=self.config.timetable_set, subject_code=self.subject.code,
                ))
                _lock_rows(Activity.objects.filter(pk=proposal.parameters.get("activity")))
                from timetable.models import Activity as BaseActivity, Classroom, ClassroomNResources, NRequirementsPerStudent
                _lock_rows(BaseActivity.objects.filter(pk=proposal.parameters.get("activity")))
                room_ids = {proposal.parameters.get("room")} - {None}
                _lock_rows(Classroom.objects.filter(pk__in=room_ids))
                _lock_rows(ClassroomNResources.objects.filter(classroom_id__in=room_ids))
                _lock_rows(NRequirementsPerStudent.objects.filter(activity_id=proposal.parameters.get("activity")))
                source_teachers = Teacher.objects.filter(pk__in=self._teacher_ids(source_rows).values())
                _lock_rows(source_teachers)
                _lock_rows(Teacher.objects.filter(user_id=self.user.pk))
                self.actor_teacher = Teacher.objects.filter(user_id=self.user.pk).first()
                _lock_rows(Teacher.tags.through.objects.filter(teacher__in=source_teachers))
                _lock_rows(Tag.activities.through.objects.filter(activity_id__in=self.activities.values_list("pk", flat=True)))
                _lock_rows(Tag.activity_realizations.through.objects.filter(
                    activityrealization__activity__in=self.activities
                ))
                _lock_rows(TeacherTimePreference.objects.filter(preferenceset=self.timetable.preferenceset))
                _lock_rows(TeacherActivityTimePreference.objects.filter(preferenceset=self.timetable.preferenceset))
                _lock_rows(CourseExerciseDeliveryPreference.objects.filter(timetable=self.timetable))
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
                # Simulation already writes this row; lock it before reading so
                # deletion cannot race with the following intended-size update.
                realization = activity.realizations.select_for_update().get(pk=plan["realization"])
                if realization.intended_size <= 0:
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
                if plan.get('attendance_rebalance'):
                    from friprosveta.services.exercise_balancing import BalancePlan, ExerciseGroupBalancer
                    balancer = ExerciseGroupBalancer(self.timetable, self.subject.code, activity.type, repair=True)
                    balancer._load()
                    balancer._commit(BalancePlan(assignments=plan['attendance_rebalance']['assignments']))
                for item in plan["groups"]:
                    ActivityRealization.objects.get(pk=item["to"]).groups.add(item["group"])
                for item in plan["follows"]:
                    Student.objects.get(pk=item["student"]).follows.add(item["to"])
                close_retired_trades(plan['retired_history'])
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
