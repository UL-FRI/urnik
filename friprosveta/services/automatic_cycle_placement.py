"""Incrementally place missing Studis exercise cycles across a timetable."""

from dataclasses import dataclass, field
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.exceptions import ObjectDoesNotExist, PermissionDenied
from django.db import transaction
from django.db.models import Q

from frinajave.models import TeacherSubjectCycles
from friprosveta.models import Activity, CycleReconciliationSettings, LectureType, Subject
from friprosveta.services.cycle_reconciliation import CycleBlocked, CycleReconciler
from friprosveta.services.cycle_source import digest
from friprosveta.services.group_assignment_safety import TimetableOperationBusy
from timetable.models import Classroom, Teacher


@dataclass
class AutomaticCyclePlacementResult:
    subjects_checked: int = 0
    placements: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)


class AutomaticCyclePlacer:
    """Reuse /cycles planning and entitlement checks for preview and apply.

    Placements are incremental: each successful cycle becomes an occupied slot
    for subsequent searches. Preview simulates the same sequence in a transaction
    that is rolled back, including proposals and teaching/group assignments.
    Only real Apply uses timetable-wide locks; simulation touches its planned
    cycles without locking unrelated timetable rows.
    """

    def __init__(self, timetable, user=None, *, subjects=(), kinds=("LV", "AV", "LAB")):
        self.timetable = timetable
        self.user = user
        self.subjects = set(subjects)
        self.kinds = set(kinds)

    def run(self, *, apply=False, on_placement=None, simulate=False):
        if simulate and (apply or not transaction.get_connection().in_atomic_block):
            raise ValueError('Placement simulation requires an outer rollback transaction.')
        if self.user is not None and (not self.user.is_active or not self.user.is_staff):
            raise PermissionDenied("Choose an active staff user for the placement audit history.")
        if not self.kinds or self.kinds - {"LV", "AV", "LAB"}:
            raise ValueError("Choose LV, AV or LAB exercise types.")
        config = CycleReconciliationSettings.objects.filter(timetable=self.timetable).first()
        if config is None or not config.timetable_set.timetables.filter(pk=self.timetable.pk).exists():
            raise ValueError("Configure the timetable's Studis year, semester and timetable set in /cycles first.")
        announced = TeacherSubjectCycles.objects.filter(
            timetable_set=config.timetable_set, cycles__gt=0,
            lecture_type__in=LectureType.objects.filter(short_name__in=self.kinds).values('pk'),
        ).values('subject_code')
        exercise_subjects = Activity.objects.filter(activityset=self.timetable.activityset,
                                                    type__in=self.kinds).values('subject_id')
        courses = Subject.objects.filter(activities__activityset=self.timetable.activityset).filter(
            Q(pk__in=exercise_subjects) | Q(code__in=announced),
        ).distinct().order_by('code')
        unknown = self.subjects - set(courses.values_list("code", flat=True))
        if unknown:
            raise ValueError("No matching exercise activities for course(s): {}.".format(", ".join(sorted(unknown))))
        if self.subjects:
            courses = courses.filter(code__in=self.subjects)
        courses = list(courses)
        if apply:
            return self._run(courses, self.user or self._system_actor(), apply=True, on_placement=on_placement)
        if simulate:
            return self._run(courses, self.user or self._system_actor(preview=True), apply=False)
        with transaction.atomic():
            result = self._run(courses, self.user or self._system_actor(preview=True), apply=False)
            transaction.set_rollback(True)
        return result

    @staticmethod
    def _system_actor(*, preview=False):
        User = get_user_model()
        # A preview-only actor must not hold the shared audit username's unique
        # key until rollback and block another command's first real Apply.
        username = "__urnik_preview_{}".format(uuid4().hex) if preview else "__urnik_automatic_cycles__"
        user, _created = User.objects.get_or_create(
            **{User.USERNAME_FIELD: username},
            defaults={"first_name": "Urnik", "last_name": "Automatic cycle placement",
                      "is_active": False, "is_staff": True, "password": make_password(None)},
        )
        if user.is_active or user.has_usable_password() or not user.is_staff:
            raise ValueError("The reserved automatic-cycle audit account is already used by another account.")
        return user

    def _run(self, courses, user, *, apply, on_placement=None):
        result = AutomaticCyclePlacementResult()
        type_ids = dict(LectureType.objects.filter(short_name__in=self.kinds).values_list('short_name', 'pk'))
        for subject in courses:
            result.subjects_checked += 1
            reconciler = CycleReconciler(self.timetable, subject, user)
            activities = list(reconciler.activities.filter(type__in=self.kinds).order_by("type", "pk"))
            missing = self.kinds - {activity.type for activity in activities}
            if missing:
                try:
                    _snapshot, rows = reconciler.source()
                except CycleBlocked as error:
                    if not activities:
                        result.unresolved.append({'subject': subject.code, 'type': '/'.join(sorted(missing)),
                                                  'activity': None, 'reason': str(error)})
                else:
                    for kind in sorted(missing):
                        if any(row.lecture_type == type_ids.get(kind) and row.cycles > 0 for row in rows):
                            result.unresolved.append({'subject': subject.code, 'type': kind, 'activity': None,
                                'reason': 'Studis authorizes exercises, but this timetable has no activity of this type. '
                                          'Import the missing activity definition and duration before preparing groups and placing cycles.'})
            for activity in activities:
                try:
                    self._place_activity(reconciler, activity, result, on_placement, apply=apply)
                except TimetableOperationBusy:
                    raise  # Stop the batch so it can be retried after the other operation.
                except (CycleBlocked, ValueError) as error:
                    result.unresolved.append({"subject": subject.code, "type": activity.type,
                                              "activity": activity.pk, "reason": str(error)})
        return result

    @staticmethod
    def _simulate(reconciler, proposal):
        # run() owns the outer rollback transaction. A savepoint discards a
        # failed candidate without discarding earlier simulated placements.
        changed = "Timetable changed during preview; rerun the command."
        try:
            with transaction.atomic():
                # Recheck the proposal's inputs without Apply's timetable-wide
                # locks: editors can have changed or removed its selected cycle.
                snapshot, rows = reconciler.source()
                world = reconciler._world()
                if (snapshot.pk != proposal.source_snapshot_id or
                        digest(reconciler._state(world, snapshot, rows)) != proposal.baseline):
                    raise CycleBlocked(changed)
                realization = reconciler._commit(proposal.plan)
                world = reconciler._world()
                if reconciler._metrics(world.allocations, world.attendance) != proposal.plan["student_metrics_after"]:
                    raise CycleBlocked(changed)
                proposal.realization = realization
        except ObjectDoesNotExist as error:
            # Also cover deletion after the read-only validation. Let the
            # savepoint roll back before trying another candidate or course.
            raise CycleBlocked(changed) from error
        return proposal

    def _place_activity(self, reconciler, activity, result, on_placement, *, apply):
        while True:
            reconciler = CycleReconciler(self.timetable, reconciler.subject, reconciler.user)
            activity = reconciler.activities.filter(pk=activity.pk, type__in=self.kinds).first()
            if activity is None:
                raise CycleBlocked("The exercise activity changed; rerun placement against the current timetable.")
            _snapshot, rows = reconciler.source()
            quota, _physical = reconciler._quota(rows, activity.lecture_type_id)
            scheduled = reconciler._scheduled_credits(activity, rows)
            needed = {tid for (tid, style), amount in quota.items() if scheduled[(tid, style)] < amount}
            if not needed:
                return
            failures = []
            for teacher in Teacher.objects.filter(pk__in=needed).order_by("pk"):
                try:
                    proposal = reconciler.preview_automatic(activity, teacher)
                    if proposal.status != "PREVIEW":
                        raise CycleBlocked(proposal.error)
                    proposal = reconciler.apply(proposal) if apply else self._simulate(reconciler, proposal)
                except TimetableOperationBusy:
                    raise
                except CycleBlocked as error:
                    failures.append("{}: {}".format(teacher.code, error))
                    continue
                plan = proposal.plan
                room = Classroom.objects.get(pk=plan["room"])
                placement = {"subject": reconciler.subject.code, "type": activity.type,
                             "operation": proposal.operation, "activity": activity.pk,
                             "existing_realization": proposal.parameters.get("realization"),
                             "realization": proposal.realization_id, "proposal": proposal.pk,
                             "day": plan["day"], "start": plan["start"], "room": room.short_name,
                             "groups": len(plan["groups"])}
                result.placements.append(placement)
                if on_placement is not None:
                    on_placement(placement)
                break  # Re-read deficits, attendance and occupied slots after every placement.
            else:
                result.unresolved.append({"subject": reconciler.subject.code, "type": activity.type,
                                          "activity": activity.pk, "reason": " ".join(failures) or
                                          "No eligible teaching team remains; refresh this course."})
                return
