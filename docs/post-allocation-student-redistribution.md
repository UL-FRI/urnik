# Reduce student timetable overlaps without moving allocations

For the ordered end-to-end workflow, use
[`maintain_published_timetable`](published-timetable-maintenance.md). It completes
lecture memberships (including PAD) before scheduling exercises and retries
coverage after redistribution.

Use `redistribute_students` after student enrollments and groups have been filled
and the timetable has been allocated. The command **does not change allocation
times, rooms, activity definitions, or enrollments**.

If groups are missing from scheduled exercise cycles, run the preview/apply
workflow in `docs/late-exercise-group-assignment.md` **before** redistributing
students. Otherwise the optimizer cannot consider those students' missing
classes.

After whole-group assignment and cycle placement, run
`balance_exercise_groups <timetable> --all-subjects` (preview, then `--apply`).
This completes student-level coverage and balances the scheduled LV/AV cycles
where possible. Redistribution optimizes existing attendance; it does not
replace that timetable-wide balancing pass.

If newly enrolled students do not fit the existing exercise groups, first use
`prepare_late_exercise_groups` to add and fill only the missing course/cohort
groups. See `docs/incremental-late-enrollment-groups.md`; it does not rebuild
published groups or placements.

```bash
python3 manage.py redistribute_students fri-2026_2027-zimski
python3 manage.py redistribute_students fri-2026_2027-zimski --apply
```

The first invocation is a read-only preview. `--apply` computes a fresh plan
from the current database and applies it atomically; it does not simply replay
an earlier preview. Run another preview if enrollments or allocations change.

## Strategy

For each exercise activity (`LV`, `AV`, `LAB`) with more than one scheduled
realization, it optimizes within each *existing parent/curriculum group*:

1. **Move shared groups as whole units** between realizations of that one
   activity. This is needed when, for example, one `LV_01` group participates
   in several subjects: changing its student membership would silently change
   all those other timetables. Its membership stays intact and its association
   with other subjects' realizations is untouched.
2. **Move individual students** between exercise groups only if each group is
   exclusive to one activity and realization. This swaps or rebalances group
   memberships without changing a student's other classes.
3. Repeat these steps twice by default, since an improvement in one activity
   can open up options for another.

The CP-SAT model for each activity/cohort prioritizes the **number of students
with clashes on their whole timetable**, including fixed–fixed clashes that
the exercise change cannot remove, then the total overlapping minutes, then
the number of moves. Each pool constrains the number of affected students not
to increase relative to its input.
Each student keeps exactly one assigned group in the activity. No group or
student crosses a curriculum parent or changes subject.

Safety rules:

- Assignments are only considered for students enrolled in the corresponding
  subject; students with explicit `follows` are left alone. The before/after
  count respects `follows` taking precedence over group membership.
- PAD and exchange groups (including `<code>_PAD_LV_...` and
  `<code>_PAD_AV_...` descendants), unscheduled or ambiguous group assignments, and
  groups without a positive declared size are not moved.
- Individual group headcounts cannot exceed their declared sizes (or their
  existing headcount when already overfull).
- Whole-group moves respect declared group sizes, the existing section load,
  and room capacities, including students from other group sets and students
  attending via explicit `follows`. The `--max-extra-students` limit is based
  on the load at the **start of the entire run** and does not reset between
  cohorts or passes. Use `--max-extra-students=0` to require no load increase.
  Positive intended section sizes also bound available capacity. An already
  overloaded section is not made more overloaded.
- The room's effective capacity also reflects any `NRequirementsPerStudent`
  constraints and its `ClassroomNResources` stock, not just seat count; missing
  required resources provide zero additional capacity. These inputs are
  locked and checked again before commit.
- The optimizer constrains both **declared/planned** and **actual student**
  section loads to the same fixed, per-run ceilings that preview and apply
  validate. Realizations allocated on other timetables are left unchanged,
  even when those timetables use another group set.
- Candidate placements obey each group's own and inherited `CANT`/`HATE` time
  restrictions, inherited tag restrictions, and group reservations from
  respected timetables, including private timetables.
- By default **no new student/allocation clash pair** may be introduced,
  including for students who already have other clashes. The result reports
  resolved students, newly affected students and the exact new pairs.
  `--allow-new-clashes` explicitly accepts those reported new pairs while the
  optimizer still requires an overall improvement.
- Apply uses a serializable PostgreSQL transaction. Before writing and before
  commit it verifies relevant enrollments, memberships, realization-group
  links, allocation placements/capacities and availability restrictions
  against the complete plan. It rolls back on a conflicting change.
  Classrooms and activities are locked while their capacities and durations
  are being used to calculate the plan.

Use `--details` for group/realization and student/group database IDs, and
`--time-limit=SECONDS` to change CP-SAT's per-pool limit. `--passes=N` controls
re-optimization rounds. A solver timeout can yield a feasible but suboptimal
plan; the preview reports solver statuses.

## Historical example preview (before pair-level clash protection)

A read-only dry-run against the **available local database snapshot** for
`fri-2026_2027-zimski`, using `--time-limit=1` and default safety settings,
reported:

| Measure | Before | Proposed after |
|---|---:|---:|
| Students with a clash | 460 | 268 |
| Conflicting student/allocation pairs | 943 | 483 |
| Total student-overlap minutes | 86,940 | 49,680 |

This plan proposed **20 whole-group moves** and **525 individual student
moves**, resolving conflicts for **192 students without giving a previously
clash-free student a new clash**. The actual result on the live server will
differ: its student groups and allocations have changed since this database
snapshot. Run the dry-run where the up-to-date timetable database is hosted.
Equivalent CP-SAT optima may select different groups between previews.

The remaining clashes can include fixed lecture–lecture overlaps, students
without another eligible exercise section, and insufficient section capacity.
This workflow cannot resolve those without moving allocations or changing
available teaching capacity.

`prepare_ortools_groups` may rebuild realization/group assignments;
`fill_groups` may refill membership. If either runs after applying this plan,
re-audit the student timetable and rerun the preview.
