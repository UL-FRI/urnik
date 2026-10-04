# Late student enrollment: exercise groups without a scheduled cycle

Late student imports update `StudentEnrollment`, and `fill_groups` fills student
memberships and reports when the available exercise groups are too small. It
does **not** attach an exercise group to an `ActivityRealization`. The general
`prepare_ortools_groups` workflow does attach groups, but it **clears and
rebuilds all realization/group links**; it is unsuitable for a targeted
post-allocation fix. The existing `missing_realization_groups` diagnostic
misses groups that *are* attached to a realization which has no allocation.

Use the targeted management command after refreshing enrollment data and group
memberships:

If enrollment requires more exercise groups, use the new additive
`prepare_late_exercise_groups` preview/apply workflow first. It fills exclusive
unplaced vacancies and creates course-specific groups for the remaining
ungrouped students without resetting existing memberships or group sizes.
See [incremental late-enrollment group preparation](incremental-late-enrollment-groups.md).
Groups prepared this way are already filled; proceed directly to assignment.

```bash
python3 manage.py fill_groups fri-2026_2027-zimski True False
python3 manage.py assign_late_exercise_groups fri-2026_2027-zimski
python3 manage.py assign_late_exercise_groups fri-2026_2027-zimski --details
python3 manage.py assign_late_exercise_groups fri-2026_2027-zimski --apply
```

`fill_groups` must run **after** importing the latest enrollment data and
after refreshing group size hints if the existing exercise groups have become
too small. The `True False` arguments write memberships while preserving
existing assignments where possible. Review its warnings about students who
do not fit; the late-group command does not create exercise groups or assign
students who belong to no group.

Dry-run is the default. `--apply` recomputes against the current database and
commits the result atomically. It **never moves or creates an allocation**, and
does not change student memberships, study groups, or subject enrollments.

## What the command does

- Finds positive-size, non-PAD/non-exchange groups on exercise activities
  (`LV`, `AV`, `LAB`) which are on **no allocated realization** for that
  activity. This includes groups still attached only to an unallocated
  realization; when placed, that stale link is removed. Occupied groups with
  zero or unknown declared size are reported separately for size reconciliation
  instead of silently disappearing or being placed automatically.
- Assigns each eligible group to **at most one** existing allocated cycle of
  the same activity. Room capacity counts the entire group's declared size or
  actual membership, whichever is larger, as well as other group-set members
  and students attending via explicit `follows`. Previously over-capacity
  cycles cannot be made more overfull. Multiple groups containing the same
  student cannot be assigned to different cycles of the same activity.
- Available seats are also bounded by configured per-student resources: for
  each required resource, the section can accommodate at most the room's stock
  divided by the amount needed per student (rounded down). Resource
  requirements and room stock are included in the apply-time checks and locks.
- Excludes candidate cycles that violate the group's or its ancestors' `CANT`
  or `HATE` time preferences, inherited tag restrictions, or group reservations
  from respected timetables (including private timetables).
- Rejects groups containing a member not enrolled in the activity's subject,
  to avoid attaching incorrectly reused groups to a different course (for
  example, a group from 63506 that is incorrectly attached to 63506A).
- Chooses sections that fit the most students first, then reduces new clashes
  with their current timetables. Among similarly good sections, prefers those
  already containing the same study/year cohort. A section of the same subject
  may mix cohorts if that is the only way to cover students; use
  `--same-cohort-only` to restrict this. With that flag, an initially empty
  realization accepts groups from **at most one** cohort in each solve.
- Uses successive solver objectives: maximize covered students/groups first,
  then minimize affected students and overlapping minutes, using matching
  cohorts only to break ties after those costs. A realization allocated on any
  other timetable is excluded because its group links are shared state.
- Reports groups it cannot assign and the separate problem of enrolled students
  not belonging to **any** exercise group. The latter requires refreshing or
  creating groups and rerunning `fill_groups` before this command can help.

The command reports separate statuses for the **coverage** and **clash-refinement**
solver stages. `OPTIMAL` overall requires both stages to prove optimality; a
timeout with a feasible solution is reported as `FEASIBLE`. If refinement finds
no solution within its limit, it explicitly reports fallback to the coverage
solution. The coverage solution is supplied as a hint and a bound; refinement
is only selected when its secondary clash score is no worse.

To leave any group unassigned if every available section clashes with one of
its members' existing timetable events, add `--only-clash-free`. Without that
flag, **coverage takes priority**, and the preview states how many students
would newly have a clash. Students with explicit `follows` have their existing
personal timetable respected; the command does not change their follows.
Apply uses a serializable PostgreSQL transaction and compares the relevant
enrollments, group memberships, allocations, capacities and time restrictions
to its plan both before writing and before commit. A conflicting update aborts
and rolls back the plan. It locks the rooms and activities furnishing capacity
and duration, plus per-student resource requirements and room resource stocks,
including when they are also referenced by another timetable.

Once missing groups are attached, run `redistribute_students` to reduce the
remaining student overlaps, first in preview mode. Re-run both previews if
enrollments, group memberships, or allocations change.

## Local snapshot preview

A read-only preview against the available database snapshot of
`fri-2026_2027-zimski` found:

| | Coverage-first | `--only-clash-free` |
|---|---:|---:|
| Positive-size exercise groups with no scheduled cycle | 497 | 497 |
| Groups proposed for assignment | 438 | 408 |
| Distinct students gaining a scheduled exercise | 352 | 320 |
| Students who newly acquire an overlap | 26 | 0 |

Of those 497 groups, 272 already have members. **275 enrolled non-PAD
students** lack membership in at least one exercise activity (611
student/activity memberships), which attachment of existing groups alone
cannot solve. One positive-size group belongs to an exercise activity with
no allocated cycle at all, which would require a new allocation.

These counts come from the available **local snapshot**; the live production
database has newer assignments. The preview against that up-to-date database
is the one to use before applying. Equally good CP-SAT solutions can differ
slightly in which groups are placed, so group and student counts may vary
between runs even if the database has not changed.
