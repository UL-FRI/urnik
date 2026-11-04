"""Balance one course's exercise attendance without modifying shared groups."""

from collections import defaultdict
from dataclasses import dataclass, field
from decimal import Decimal

from django.db import DatabaseError
from ortools.sat.python import cp_model

from frinajave.models import ACTIVITY_TEACHERS_SIZE, CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import Activity, CycleReconciliationSettings, ExerciseCycleMetadata, Student, StudentEnrollment
from friprosveta.services.cycle_rounding import rounded_teaching_credits
from friprosveta.services.cycle_source import digest
from friprosveta.services.group_assignment_safety import allows_tutoring_overlap, exercise_group_constraints, locked_timetable
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.pad_groups import is_pad_group_name
from friprosveta.services.student_schedule_quality import day_cost, day_metrics, solve_lexicographic
from timetable.models import (
    ActivityRealization, Group, GroupTimePreference, GroupValuePreference, Tag, TagDescriptivePreference,
    TagValuePreference, Teacher, Timetable,
)


class BalanceBlocked(ValueError):
    pass


@dataclass
class BalancePlan:
    authorized_cycles: int = 0
    scheduled_cycles: int = 0
    students: int = 0
    assignments: dict = field(default_factory=dict)
    loads: dict = field(default_factory=dict)
    new_clashes: list = field(default_factory=list)
    removed_attendees: list = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    capacity_overruns: dict = field(default_factory=dict)
    moved_students: int = 0
    student_days_before: dict = field(default_factory=dict)
    student_days_after: dict = field(default_factory=dict)
    baseline: str = ""
    fingerprint: str = ""
    error: str = ""


class ExerciseGroupBalancer:
    def __init__(self, timetable, subject_code, kind="LV", *, time_limit=10, repair=False,
                 max_extra_students=0):
        self.timetable = timetable
        self.subject_code = subject_code
        self.kind = kind
        self.time_limit = time_limit
        self.repair = repair
        if max_extra_students < 0:
            raise ValueError('Extra students per section must be nonnegative.')
        self.max_extra_students = max_extra_students
        self.destination_limits = None

    def preview(self):
        self._load()
        return self._plan()

    def plan_destinations(self, limits, *, pinned_assignments=None):
        """Repartition attendance into a strict subset of published destinations.

        Retirement supplies validated nominal limits. Keep all original cycle links
        in scope for safety checks and commit, but offer only surviving destinations.
        """
        if not self.repair:
            raise ValueError('Destination planning requires published-attendance repair.')
        self._load()
        if self.removed_attendees or self.invalid_follows:
            raise BalanceBlocked('Reconcile unenrolled attendance before repartitioning for retirement.')
        if set(limits) - self.placements.keys():
            raise BalanceBlocked('A retirement destination is no longer published.')
        self.destination_limits = {rid: max(0, min(limit, self.nominal_limits.get(rid, 0)))
                                   for rid, limit in limits.items()}
        self.placements = {rid: allocation for rid, allocation in self.placements.items() if rid in limits}
        self.baseline = digest((self.baseline, sorted(self.destination_limits.items())))
        return self._plan(pinned_assignments=pinned_assignments)

    def apply(self, fingerprint, *, accept_clashes=False):
        try:
            with locked_timetable(self.timetable):
                self._load()
                plan = self._plan()
                if plan.error:
                    raise BalanceBlocked(plan.error)
                if plan.fingerprint != fingerprint:
                    raise BalanceBlocked("Enrollment or timetable changed; preview the balance again.")
                if plan.new_clashes and not accept_clashes:
                    raise BalanceBlocked("Confirm the listed new student clashes before applying.")
                self._commit(plan)
                return plan
        except DatabaseError as error:
            code = getattr(error.__cause__, "pgcode", None) or getattr(error.__cause__, "sqlstate", None)
            if code not in ("40001", "40P01"):
                raise
            raise BalanceBlocked("Concurrent changes prevented apply; preview the balance again.") from error

    def _load(self):
        self.destination_limits = None
        tt = Timetable.objects.select_related("groupset", "activityset").get(pk=self.timetable.pk)
        self.timetable = tt
        if not tt.groupset_id or not tt.activityset_id:
            raise BalanceBlocked("The timetable needs activity and group sets.")
        if self.kind not in ("LV", "AV"):
            raise BalanceBlocked("Choose an LV or AV exercise activity.")
        activities = list(Activity.objects.filter(activityset=tt.activityset, subject__code=self.subject_code,
                                                  type=self.kind).select_related("subject", "lecture_type"))
        if len(activities) != 1:
            raise BalanceBlocked("Exactly one exercise activity of this type is required for the course.")
        self.activity = activities[0]
        self.world = LateExerciseGroupAssigner(tt)
        try:
            self.world._load()
        except ValueError as error:
            raise BalanceBlocked(str(error)) from error
        self.rids = set(self.world.realizations[self.activity.pk])
        self.placements = self.world.scheduled[self.activity.pk]
        if self.repair:
            self.rids = set(self.placements)
        if self.rids & (self.world.foreign_realization_ids | self.world.multiple_allocations[self.activity.pk]):
            raise BalanceBlocked("An exercise realization has another timetable allocation or multiple placements.")
        if any(gid not in self.world.groups for rid in self.rids for gid in self.world.realization_groups[rid]):
            raise BalanceBlocked("An exercise cycle contains a group from another group set.")
        self.special_links_present = any(
            is_pad_group_name(self.world.group_details[gid]["short_name"]) or
            self.world.group_details[gid]["short_name"].startswith("EX")
            for rid in self.rids for gid in self.world.realization_groups[rid]
        )
        self.cohorts = defaultdict(set)
        by_student = defaultdict(set)
        for sid, study, year in StudentEnrollment.objects.filter(
                groupset=tt.groupset, subject=self.activity.subject).exclude(study__short_name="PAD").values_list(
                "student_id", "study__short_name", "classyear"):
            by_student[sid].add((year, study))
        for sid, records in by_student.items():
            if len(records) != 1 or sid in self.world.followers:
                raise BalanceBlocked("Conflicting enrollments or explicit follows require individual review.")
            if (sid, self.activity.subject_id) in self.world.pad_enrolled:
                raise BalanceBlocked("A student has both PAD and regular enrollment in this course; review before balancing.")
            self.cohorts[next(iter(records))].add(sid)
        self.students = set(by_student)
        self.invalid_follows = {(sid, rid) for sid, rid in self.world.follow_links
                                if rid in self.rids and sid not in self.students}
        for sid in {sid for sid, _rid in self.invalid_follows}:
            remaining = {rid for student, rid in self.world.follow_links if student == sid} - self.rids
            if not remaining and ActivityRealization.objects.filter(groups__students__pk=sid).exclude(pk__in=self.rids).exists():
                raise BalanceBlocked('Removing the final explicit follow would re-enable group attendance; review the personal override.')
        self.removed_attendees = []
        seen = set()
        for rid in self.placements:
            attendees = {sid for sid, ids in self.world.attendance.items()
                         if any(self.world.allocations[aid]['realization'] == rid for aid in ids)}
            self.removed_attendees.extend({'student': sid, 'realization': rid}
                                          for sid in sorted(attendees - self.students))
            attendees &= self.students
            if seen & attendees:
                raise BalanceBlocked('Students attend multiple exercise cycles; preserve these assignments for review.')
            seen.update(attendees)
        lecture_ids = list(Activity.objects.filter(activityset=tt.activityset, subject=self.activity.subject,
                                                   type="P").values_list("pk", flat=True))
        parent_ids = set(Activity.groups.through.objects.filter(activity_id__in=lecture_ids).values_list("group_id", flat=True))
        self.parents = {}
        for year, study in self.cohorts:
            matches = [gid for gid, row in self.world.group_details.items()
                       if gid in parent_ids and row["groupset_id"] == tt.groupset_id
                       and row["short_name"].split("_", 2)[:2] == [str(year), study]]
            if len(matches) != 1:
                raise BalanceBlocked("Each study/year needs one unambiguous lecture parent group.")
            self.parents[(year, study)] = matches[0]
        self.realizations = {r.pk: r for r in ActivityRealization.objects.filter(pk__in=self.rids).prefetch_related("teachers")}
        self._load_source()
        self.original_links = set(ActivityRealization.groups.through.objects.filter(
            activityrealization_id__in=self.rids).values_list("activityrealization_id", "group_id"))
        self.original_activity_groups = set(self.world.activity_groups[self.activity.pk])
        old_groups = self.original_activity_groups | {gid for _rid, gid in self.original_links}
        ordinary = {gid for gid in old_groups
                    if gid in self.world.group_details
                    and not is_pad_group_name(self.world.group_details[gid]["short_name"])
                    and not self.world.group_details[gid]["short_name"].startswith("EX")}
        self.managed_groups = {}
        for group in Group.objects.filter(groupset=tt.groupset, short_name__contains=f"_{self.kind}_{self.subject_code}_BAL_"):
            if group.short_name in self.managed_groups:
                raise BalanceBlocked("Duplicate course balance group names require manual review.")
            other_activities = set(group.activities.values_list("pk", flat=True)) - {self.activity.pk}
            other_realizations = set(group.realizations.values_list("pk", flat=True)) - self.rids
            if other_activities or other_realizations:
                raise BalanceBlocked("A balance group is also used by another activity or realization.")
            self.managed_groups[group.short_name] = group
        # BAL groups attach directly to the lecture parent. Review rules on any
        # old ancestors that would disappear from enrolled students' new lineage.
        retained_lineages = {cohort: self.world.availability.lineage(parent)
                             for cohort, parent in self.parents.items()}
        bypassed_ancestors = set()
        for gid in ordinary:
            ancestors = self.world.availability.lineage(gid) - {gid}
            cohorts = [cohort for cohort, students in self.cohorts.items()
                       if students & self.world.members[gid]]
            if cohorts:
                for cohort in cohorts:
                    bypassed_ancestors.update(ancestors - retained_lineages[cohort])
            else:
                retained = set().union(*(retained_lineages[cohort] for cohort, parent in self.parents.items()
                                         if parent in ancestors))
                bypassed_ancestors.update(ancestors - retained)
        enrollment_sources = set()
        for gid in ordinary:
            group = self.world.group_details[gid]
            parent = self.world.group_details.get(group['parent_id'])
            if parent is None:
                continue
            suffix = f"_ENR_A{self.activity.pk}_G{parent['id']}"
            if (group['short_name'] == parent['short_name'][:64-len(suffix)] + suffix
                    and self.world.members[gid] <= self.world.members[parent['id']]
                    and not Activity.groups.through.objects.filter(group_id=gid).exclude(activity_id=self.activity.pk).exists()
                    and not ActivityRealization.groups.through.objects.filter(group_id=gid).exclude(activityrealization_id__in=self.rids).exists()):
                enrollment_sources.add(parent['id'])
        # Enrollment-only children retain their original shared memberships.
        # Their parents' other classes remain in every retained student's fixed
        # attendance, just as before filtering. Keep checking all custom rules.
        bypassed_ancestors.difference_update(enrollment_sources)
        rule_groups = ordinary | bypassed_ancestors | enrollment_sources | {group.pk for group in self.managed_groups.values()}
        inherited_rule_groups = rule_groups | set().union(*retained_lineages.values())
        inherited_tags = Tag.objects.filter(groups__pk__in=inherited_rule_groups)
        if (GroupTimePreference.objects.filter(preferenceset=tt.preferenceset, group_id__in=rule_groups).exists()
            or GroupValuePreference.objects.filter(preferenceset=tt.preferenceset, group_id__in=inherited_rule_groups).exists()
            or Tag.groups.through.objects.filter(group_id__in=rule_groups).exists()
            or TagValuePreference.objects.filter(preferenceset=tt.preferenceset, tag__in=inherited_tags).exists()
            or TagDescriptivePreference.objects.filter(preferenceset=tt.preferenceset, tag__in=inherited_tags)
                .exclude(typename='COMMENT').exists()
            or exercise_group_constraints(tt).filter(groups__pk__in=inherited_rule_groups).exists()):
            raise BalanceBlocked("Exercise groups or bypassed ancestors have custom preferences, tags or solver rules; review them before replacing their course links.")
        if any(bypassed_ancestors & self.world.realization_groups[allocation["realization"]]
               for allocation in self.world.allocations.values()
               if allocation["realization"] not in self.rids
               and not allows_tutoring_overlap({'type': self.kind}, allocation)):
            raise BalanceBlocked("Exercise groups have bypassed ancestors with scheduled reservations; review them before replacing their course links.")
        self.baseline = digest((self.world._signature(), self.source_revision, self.repair, self.max_extra_students,
                                sorted(self.original_links), sorted(self.original_activity_groups),
                                sorted((rid, r.intended_size, tuple(sorted(r.teachers.values_list("pk", flat=True))))
                                       for rid, r in self.realizations.items()),
                                list(ExerciseCycleMetadata.objects.filter(realization_id__in=self.rids)
                                     .order_by("realization_id").values("realization_id", "instruction_type", "shares"))))

    def _load_source(self):
        if self.repair:
            from friprosveta.services.exercise_attendance_completion import ExerciseAttendanceCompleter
            completion = ExerciseAttendanceCompleter(self.timetable, activity_ids=[self.activity.pk],
                                                     max_extra_students=self.max_extra_students)
            completion._load()
            self.repair_limits = completion.limits
            self.nominal_limits = completion.nominal_limits
            self.existing_loads = {rid: len(completion.attendees[rid] & self.students) for rid in self.rids}
            self.authorized = 0
            self.source_revision = 'published-attendance-repair'
            return
        self.snapshot = None
        config = CycleReconciliationSettings.objects.filter(timetable=self.timetable).first()
        if config:
            self.snapshot = CycleSourceSnapshot.objects.filter(timetable_set=config.timetable_set,
                subject_code=self.subject_code).first()
        if (not config or not self.snapshot or
                (self.snapshot.year, self.snapshot.semester) != (config.year, config.semester)):
            raise BalanceBlocked("Refresh this course's Studis cycles before balancing.")
        credits = defaultdict(lambda: defaultdict(Decimal))
        self.styles_by_code = defaultdict(set)
        source_rows = list(TeacherSubjectCycles.objects.filter(timetable_set=config.timetable_set,
                                                               subject_code=self.subject_code))
        actual_source = sorted((row.teacher_code, row.lecture_type, row.instruction_type or 1, row.cycles)
                               for row in source_rows if row.cycles > 0)
        from friprosveta.models import LectureType
        type_ids = dict(LectureType.objects.values_list("short_name", "pk"))
        expected_source = sorted((row["teacher"], type_ids.get(row["type"]), row["style"],
                                  Decimal(row["cycles"])) for row in self.snapshot.entries if Decimal(row["cycles"]) > 0)
        if actual_source != expected_source:
            raise BalanceBlocked("Local teaching credits differ from the Studis revision; refresh the course.")
        from friprosveta.services.cycle_reconciliation import CycleReconciler
        teacher_ids = CycleReconciler._teacher_ids(source_rows)
        teacher_codes = dict(Teacher.objects.filter(pk__in=teacher_ids.values()).values_list('pk', 'code'))
        for row in source_rows:
            if row.lecture_type != self.activity.lecture_type_id or row.cycles <= 0:
                continue
            credits[row.instruction_type or 1][row.teacher_code] += row.cycles
            resolved_code = teacher_codes.get(teacher_ids.get(row.teacher_code), row.teacher_code)
            self.styles_by_code[resolved_code].add(row.instruction_type or 1)
        self.authorized = 0
        for style, amounts in credits.items():
            total = sum(rounded_teaching_credits(amounts, credits_per_cycle=2 if style == 2 else 1).values())
            count = total / (2 if style == 2 else 1)
            if count != int(count):
                raise BalanceBlocked("Studis teaching shares do not form complete cycles.")
            self.authorized += int(count)
        self.source_revision = self.snapshot.revision

    def _group_name(self, parent_id, rid):
        parent = self.world.group_details[parent_id]["short_name"]
        suffix = f"_{self.kind}_{self.subject_code}_BAL_{rid}_P{parent_id}"
        return parent[:64 - len(suffix)] + suffix

    def _legacy_group_name(self, parent_id, rid):
        parent = self.world.group_details[parent_id]["short_name"]
        suffix = f"_{self.kind}_{self.subject_code}_BAL_{rid}"
        return parent[:64 - len(suffix)] + suffix

    def _existing_group(self, parent_id, rid):
        group = self.managed_groups.get(self._group_name(parent_id, rid))
        if group is None:
            group = self.managed_groups.get(self._legacy_group_name(parent_id, rid))
        if group is not None and group.parent_id != parent_id:
            raise BalanceBlocked("A balance group has an unexpected parent; no course links were changed.")
        return group

    def _plan(self, *, pinned_assignments=None):
        plan = BalancePlan(authorized_cycles=self.authorized, scheduled_cycles=len(self.placements),
                           students=len(self.students), baseline=self.baseline,
                           removed_attendees=self.removed_attendees)
        if plan.removed_attendees:
            plan.warnings.append(
                f"Remove {len(plan.removed_attendees)} exercise attendance assignments without current non-PAD enrollment; shared memberships and other courses remain intact."
            )
        for cohort, parent_id in sorted(self.parents.items()):
            missing = self.cohorts[cohort] - self.world.members[parent_id]
            if missing:
                plan.warnings.append(
                    f"{len(missing)} enrolled {cohort[1]} year {cohort[0]} students are absent from their lecture parent; shared lecture memberships stay unchanged."
                )
        if not self.repair and not self.authorized:
            plan.error = "Studis does not authorize any exercise cycles of this type."
            return plan
        # Empty editor/generation shells consume no teaching entitlement or
        # attendance. Keep them intact while balancing the published cycles.
        with_metadata = set(ExerciseCycleMetadata.objects.filter(
            realization_id__in=self.rids,
        ).values_list('realization_id', flat=True))
        empty_unallocated = {
            rid for rid in self.rids - self.placements.keys()
            if not self.realizations[rid].teachers.all()
            and not self.world.realization_groups[rid]
            and not self.world.followers_by_realization[rid]
            and rid not in with_metadata
        }
        if not self.repair and (len(self.placements) != self.authorized or self.rids - self.placements.keys() - empty_unallocated):
            plan.error = f"Studis authorizes {self.authorized} cycles, but {len(self.placements)} of {len(self.rids)} exercise cycles are scheduled. Place/reconcile them in /cycles first."
            if self.special_links_present:
                plan.error += " Reconcile PAD/exchange exercise links as well."
            return plan
        if empty_unallocated:
            plan.warnings.append(f"{len(empty_unallocated)} empty unallocated exercise cycles remain unchanged.")
        if self.special_links_present:
            plan.error = "Reconcile PAD/exchange exercise links before balancing this course."
            return plan
        if not self.students:
            plan.error = "No non-PAD enrolled students need exercise groups."
            return plan
        if not self.placements:
            plan.error = 'No scheduled exercise cycles exist.'
            return plan
        low, extra = divmod(len(self.students), len(self.placements))
        rids = sorted(self.placements)
        limits = {}
        nominal_limits = {}
        for rid in rids:
            r, placement = self.realizations[rid], self.placements[rid]
            if self.repair:
                nominal_limits[rid] = self.nominal_limits.get(rid, 0)
                allowed = self.repair_limits.get(rid, 0)
                # Existing overfull attendance may remain if no better safe
                # assignment exists. Never increase it beyond the allowance.
                limits[rid] = max(allowed, self.existing_loads[rid]) if allowed else 0
                if self.destination_limits is not None:
                    limits[rid] = self.destination_limits[rid]
                continue
            if placement["capacity"] is None:
                plan.error = f"Realization {rid} has no usable room capacity."
                return plan
            metadata = ExerciseCycleMetadata.objects.filter(realization_id=rid).first()
            teachers = list(r.teachers.all())
            if not teachers:
                # A published cycle can receive attendance before staffing is
                # entered; use the conservative single-teacher capacity.
                style = 1
            elif metadata:
                style = metadata.instruction_type
                teacher_ids = {str(teacher.pk) for teacher in teachers}
                try:
                    shares = [Decimal(str(value)) for value in metadata.shares.values()]
                    valid_shares = (set(metadata.shares) == teacher_ids and
                                    all(value.is_finite() and value > 0 for value in shares) and
                                    sum(shares) == (2 if style == 2 else 1))
                except (AttributeError, TypeError, ValueError, ArithmeticError):
                    valid_shares = False
                if not valid_shares or (style == 2 and len(teacher_ids) < 2):
                    plan.error = f"Cycle {rid} has invalid teaching shares; confirm them in /cycles first."
                    return plan
            else:
                if (len(teachers) == 1 and len(self.styles_by_code[teachers[0].code]) == 1
                        and 2 not in self.styles_by_code[teachers[0].code]):
                    style = next(iter(self.styles_by_code[teachers[0].code]))
                elif len(teachers) == 2 and all(self.styles_by_code[teacher.code] == {2} for teacher in teachers):
                    style = 2
                else:
                    plan.error = f"Confirm the teaching shares/style of cycle {rid} before balancing."
                    return plan
            teaching = ACTIVITY_TEACHERS_SIZE.get((self.activity.type, {1: "Enojni", 2: "Dva asistenta", 3: "Z demonstratorjem"}.get(style)))
            if teaching is None:
                plan.error = f"Realization {rid} has an unsupported teaching style."
                return plan
            nominal_limits[rid] = nominal = min(placement["capacity"], teaching[1])
            limits[rid] = nominal + self.max_extra_students if nominal > 0 else 0
            if limits[rid] < low:
                plan.error = f"Realization {rid} fits only {limits[rid]} students; balance requires at least {low}."
                return plan
        eligible = set()
        for parent_id in set(self.parents.values()):
            for rid in rids:
                group = self._existing_group(parent_id, rid)
                # A fresh child inherits its parent's rules, but not sibling
                # reservations. Reused groups also retain their own descendants.
                group_id = group.pk if group is not None else parent_id
                placement = self.placements[rid]
                if not self.world.availability.permits(group_id, placement, include_descendants=group is not None):
                    continue
                lineage = self.world.availability.lineage(group_id)
                if any(self.world._overlap(placement, other) and any(
                        gid in lineage or (group is not None and group_id in self.world.availability.lineage(gid))
                        for gid in self.world.realization_groups[other["realization"]]
                ) for other in self.world.allocations.values() if other["activity"] != self.activity.pk):
                    continue
                eligible.add((parent_id, rid))
        model = cp_model.CpModel()
        choices, penalties, clashes = {}, {}, {}
        pinned_targets = None
        if pinned_assignments is not None:
            pinned_targets = {}
            for rid, groups in pinned_assignments.items():
                for members in groups.values():
                    for sid in members:
                        if sid in pinned_targets:
                            raise BalanceBlocked('A pinned student has multiple exercise destinations.')
                        pinned_targets[sid] = int(rid)
        day_terms = [[] for _ in range(4)]
        if self.repair:
            from friprosveta.services.cycle_reconciliation import CycleReconciler
            tutoring = CycleReconciler._tutoring_activities(self.world)
        unassigned = []
        current_destinations = {}
        for sid in sorted(self.students):
            cohort = next(cohort for cohort, members in self.cohorts.items() if sid in members)
            parent_id = self.parents[cohort]
            possibilities = []
            fixed = [self.world.allocations[aid] for aid in sorted(self.world.attendance[sid])
                     if self.world.allocations[aid]["activity"] != self.activity.pk]
            previous = {self.world.allocations[aid]["realization"] for aid in self.world.attendance[sid]
                        if self.world.allocations[aid]["activity"] == self.activity.pk}
            if previous:
                current_destinations[sid] = next(iter(previous))
            for rid in rids:
                placement = self.placements[rid]
                if (parent_id, rid) not in eligible:
                    continue
                overlaps = [(a["id"], self.world._overlap(placement, a)) for a in fixed]
                overlaps = [(aid, minutes) for aid, minutes in overlaps if minutes]
                if self.repair and (not limits[rid] or (overlaps and rid not in previous)):
                    continue
                choice = model.NewBoolVar(f"student_{sid}_cycle_{rid}")
                if pinned_targets is not None:
                    model.Add(choice == int(pinned_targets.get(sid) == rid))
                choices[(sid, rid)] = choice
                possibilities.append(choice)
                newly_affected = int(bool(overlaps) and rid not in previous)
                penalties[(sid, rid)] = (newly_affected, sum(minutes for _aid, minutes in overlaps),
                                         int(bool(previous) and rid not in previous))
                clashes[(sid, rid)] = overlaps
                if self.repair:
                    for terms, cost in zip(day_terms, day_cost([
                            event for event in [*fixed, placement] if event['activity'] not in tutoring])):
                        if cost:
                            terms.append(cost * choice)
            if self.repair and not previous:
                missing = model.NewBoolVar(f'unassigned_{sid}')
                unassigned.append(missing)
                model.Add(sum(possibilities) + missing == 1)
            elif not possibilities:
                plan.error = f"Student record #{sid} has no eligible exercise time."
                return plan
            else:
                model.Add(sum(possibilities) == 1)
        overflow, severe_overflow, load_costs = [], [], []
        for rid in rids:
            assigned = sum(choice for (sid, target), choice in choices.items() if target == rid)
            if self.repair:
                load = model.NewIntVar(0, limits[rid], f'load_{rid}')
                model.Add(load == assigned)
                excess = model.NewIntVar(0, limits[rid], f'overflow_{rid}')
                model.AddMaxEquality(excess, [0, load - nominal_limits[rid]])
                overflow.append(excess)
                severe = model.NewIntVar(0, limits[rid], f'severe_overflow_{rid}')
                model.AddMaxEquality(severe, [0, load - self.repair_limits.get(rid, 0)])
                severe_overflow.append(severe)
                cost = model.NewIntVar(0, limits[rid] ** 2, f'load_cost_{rid}')
                model.AddMultiplicationEquality(cost, [load, load])
                load_costs.append(cost)
            else:
                model.Add(assigned >= low)
                model.Add(assigned <= min(low + bool(extra), limits[rid]))
        minute_bound = sum(max((cost[1] for (student, _rid), cost in penalties.items() if student == sid), default=0)
                           for sid in self.students)
        minute_weight = len(self.students) + 1
        if self.repair:
            # Extra places are a coverage fallback. A shorter student day or
            # fewer existing overlaps must not consume avoidable overflow seats.
            # Optimize coverage AND capacity in the first solve: retaining a
            # coverage-only solution on timeout can create needless overloads.
            # Each excess total is bounded by the number of enrolled students.
            capacity_weight = len(self.students) + 1
            capacity_objective = ((sum(unassigned) * capacity_weight + sum(severe_overflow))
                                  * capacity_weight + sum(overflow))
            if (pinned_targets is None and self.destination_limits is None and current_destinations
                    and all((sid, rid) in choices for sid, rid in current_destinations.items())
                    and all(self.existing_loads[rid] <= limits[rid] for rid in rids)):
                # The current assignment is a feasible incumbent. Even an early
                # FEASIBLE result must not worsen its coverage/capacity priority.
                existing_severe = sum(max(0, self.existing_loads[rid] - self.repair_limits.get(rid, 0))
                                      for rid in rids)
                existing_overflow = sum(max(0, self.existing_loads[rid] - nominal_limits[rid])
                                        for rid in rids)
                model.Add(capacity_objective <= (
                    (len(self.students) - len(current_destinations)) * capacity_weight + existing_severe
                ) * capacity_weight + existing_overflow)
                for (sid, rid), choice in choices.items():
                    model.AddHint(choice, int(current_destinations.get(sid) == rid))
                for missing in unassigned:
                    model.AddHint(missing, 1)
            solver, status = solve_lexicographic(model, [
                capacity_objective,
                sum(cost[1] * choices[key] for key, cost in penalties.items()),
                *(sum(terms) for terms in day_terms if terms),
                sum(load_costs),
                sum(cost[2] * choices[key] for key, cost in penalties.items()),
            ], self.time_limit)
        else:
            affected_weight = (minute_bound + 1) * minute_weight
            model.Minimize(sum((cost[0] * affected_weight + cost[1] * minute_weight + cost[2]) * choices[key]
                               for key, cost in penalties.items()))
            solver = cp_model.CpSolver()
            solver.parameters.max_time_in_seconds = self.time_limit
            solver.parameters.num_search_workers = 1
            status = solver.Solve(model)
        if status not in (cp_model.OPTIMAL, cp_model.FEASIBLE):
            plan.error = "No balanced assignment satisfies the hard group availability and section capacity constraints."
            return plan
        by_rid = defaultdict(lambda: defaultdict(list))
        for (sid, rid), choice in sorted(choices.items()):
            if solver.Value(choice):
                cohort = next(cohort for cohort, members in self.cohorts.items() if sid in members)
                parent_id = self.parents[cohort]
                by_rid[rid][parent_id].append(sid)
                for other_aid, minutes in clashes[(sid, rid)]:
                    if rid not in {self.world.allocations[aid]["realization"] for aid in self.world.attendance[sid]
                                   if self.world.allocations[aid]["activity"] == self.activity.pk}:
                        plan.new_clashes.append({"student": sid, "realization": rid,
                                                 "other_allocation": other_aid, "minutes": minutes})
        plan.assignments = {str(rid): {str(parent): members for parent, members in sorted(by_rid[rid].items())}
                            for rid in rids}
        plan.loads = {rid: sum(len(members) for members in groups.values())
                      for rid, groups in plan.assignments.items()}
        plan.capacity_overruns = {rid: {'students': count, 'nominal': nominal_limits[int(rid)]}
                                 for rid, count in plan.loads.items() if count > nominal_limits[int(rid)]}
        if self.repair:
            before = {sid: self.world.attendance[sid] for sid in self.students}
            after = {sid: {aid for aid in ids if self.world.allocations[aid]['activity'] != self.activity.pk}
                     for sid, ids in before.items()}
            for (sid, rid), choice in choices.items():
                if solver.Value(choice):
                    after[sid].add(self.placements[rid]['id'])
                    plan.moved_students += penalties[(sid, rid)][2]
            plan.student_days_before = day_metrics(self.world.allocations, before, tutoring)
            plan.student_days_after = day_metrics(self.world.allocations, after, tutoring)
        plan.new_clashes.sort(key=lambda clash: (
            clash["student"], clash["realization"], clash["other_allocation"], clash["minutes"],
        ))
        plan.fingerprint = digest((plan.baseline, plan.assignments, plan.new_clashes, plan.removed_attendees))
        return plan

    def _commit(self, plan):
        # Keep all existing group/student memberships. Only realization and
        # activity links for this course are replaced; only BAL groups are edited.
        names = set()
        planned_groups = []
        for rid, groups in plan.assignments.items():
            for parent, students in groups.items():
                rid_id, parent_id = int(rid), int(parent)
                name = self._group_name(parent_id, rid_id)
                if name in names:
                    raise BalanceBlocked("Balance group names collide; no course links were changed.")
                names.add(name)
                group = self._existing_group(parent_id, rid_id)
                planned_groups.append((rid_id, parent_id, students, name, group))

        old_groups = {gid for gid in self.original_activity_groups if not
                      is_pad_group_name(self.world.groups[gid]["short_name"])
                      and not self.world.groups[gid]["short_name"].startswith("EX")}
        old_links = {(rid, gid) for rid, gid in self.original_links
                     if not is_pad_group_name(self.world.group_details[gid]["short_name"])
                     and not self.world.group_details[gid]["short_name"].startswith("EX")}
        Activity.groups.through.objects.filter(activity_id=self.activity.pk, group_id__in=old_groups).delete()
        ActivityRealization.groups.through.objects.filter(activityrealization_id__in=self.rids,
                                                          group_id__in={gid for _rid, gid in old_links}).delete()
        for rid_id, parent_id, students, name, group in planned_groups:
            if group is None:
                group = Group.objects.create(groupset=self.timetable.groupset, parent_id=parent_id,
                                             short_name=name, name=f"{self.subject_code} {self.kind} cycle {rid_id}",
                                             size=len(students))
            elif group.short_name != name:
                self.managed_groups.pop(group.short_name)
                group.short_name = name
                group.save(update_fields=["short_name"])
            self.managed_groups[name] = group
            group.students.set(students)
            if group.size != len(students):
                group.size = len(students)
                group.save(update_fields=["size"])
            Activity.groups.through.objects.get_or_create(activity_id=self.activity.pk, group_id=group.pk)
            ActivityRealization.groups.through.objects.get_or_create(activityrealization_id=rid_id, group_id=group.pk)
        for name, group in self.managed_groups.items():
            if name not in names:
                group.students.clear()
                group.size = 0
                group.save(update_fields=["size"])
        for sid, rid in self.invalid_follows:
            Student.follows.through.objects.filter(student_id=sid, activityrealization_id=rid).delete()
