# Published timetable maintenance contract

After refreshing Studis students and teaching announcements for the timetable's
configured year/semester, use **Solver setup → Published timetable maintenance
→ Run the complete maintenance sequence**, or:

```bash
python3 manage.py maintain_published_timetable <timetable>
python3 manage.py maintain_published_timetable <timetable> --apply
```

`--details` includes individual diagnostics. This is a synchronous workflow. The
default is a simulation: later stages see earlier proposed memberships,
placements and attendance, and the entire simulation is rolled back, including
temporary cycle audit records and users. Apply recomputes; stages commit
independently, with cycle placement/retirement and course balancing retaining their own
per-cycle/per-course commits. A blocked stage is reported while independent
later stages continue. Repeat runs work from current state.

## Order

1. `reconcile_pad_exercises`: attach course PAD groups to lectures and remove
   PAD realization links from exercises. This remains **link-only**; group
   memberships, sizes and activity catalogs are preserved.
2. `prepare_lecture_memberships`: complete lecture enrollment, including PAD.
   It is independent of exercise membership. Lecture enrollment takes priority
   over capacity, and PAD lecture enrollment also takes priority over overlaps
   and inherited availability. Follows and shared-group restrictions still apply.
3. `prepare_late_exercise_groups`: prepare missing ordinary exercise groups and
   memberships. Historical PAD groups do not cover current regular enrollment.
   If a partially placed shared group contains both covered and missing
   students, prepare an additional unplaced child group for the missing students,
   preserving original memberships and inherited exercise rules. Lecture-parent
   additions use the same checks as lecture preparation.
4. `assign_late_exercise_groups`: attach safe whole groups to existing sections.
5. `place_missing_cycles`: place additional Studis-authorized cycles, using
    existing unscheduled cycles first and preserving published placements.
   A course with exercise entitlement but no matching activity is explicitly
   reported. Refreshing cycle counts alone does not import an activity definition
   or its teaching duration; import the missing activity before placing its cycles.
   `create_activities ... --subject_code=<code> --details` prints matched Studis
   offering IDs and hour fields. It resolves duplicate programme rows, uses LV
   hours stored under seminar when SEM is not separately announced, and reports
   missing/conflicting durations instead of silently skipping exercise activities.
6. Retry whole-group assignment after new placements.
7. `balance_exercise_groups --all-subjects`: remove exercise attendance without
   current regular enrollment, balance eligible courses, attempt best-effort
   rebalancing of published cycles when exact balance or Studis counts disagree,
   repair hard availability violations, and jointly fill remaining places.
   Enrollment cleanup proceeds independently of source or balancing blockers.
   Shared memberships and other courses remain intact.
8. `retire_surplus_cycles`: compare safe Studis-authorized surplus removals by
   student impact, move their attendance to remaining published sections, and
   retire each selected cycle with an audit record.
9. `redistribute_students`: reduce clashes through eligible attendance moves.
10. Retry lecture membership and exercise balancing/completion using the newly
    freed choices.
11. Retry surplus retirement against the completed/rebalanced attendance.

## Student-friendly surplus retirement

Retirement is included in complete maintenance. It can also run independently:

```bash
python3 manage.py retire_surplus_cycles <timetable> --details
python3 manage.py retire_surplus_cycles <timetable> --apply --details
```

Optional `--subject=<code>` (repeatable), `--type=LV|AV|LAB` (repeatable), and
`--user=<active-staff-username>` limit scope or set audit attribution. Defaults
cover all exercise courses with the same non-login system actor as placement.
Use repeatable `--realization=<id>` to select particular cycles for retirement;
this filters candidates and retains all Studis and attendance checks.

The configured Studis snapshot must match the imported teaching announcements.
Retirement requires both a surplus physical scheduling cycle for the course/type
and enough surplus credit for every member of its teaching team. A teacher-name
mismatch alone does not authorize removing a needed student section. Manual
activities do not replace required ordinary cycles and are not retired.

Every eligible next removal is compared by the resulting timetable, in order:
students with clashes, exact clash pairs, overlap minutes, student-days lasting
at least ten hours, total daily spans, gaps, teaching days, then students whose
attendance changes. Tutoring is omitted from day-length costs; existing hard
clash protections still cover ordinary attendance; explicitly approved exercise/
tutoring overlaps are exempt. Exact ties prefer unused unplaced
cycles. The destination solver uses the same student costs. This is incremental
optimization, recomputed after each successful removal, not a global optimality
guarantee over every possible combination of courses and removals.

Each affected student retains the exercise activity, and other attendance remains
intact. Destinations must satisfy resources, room and teaching-style capacity,
positive section-size limits, inherited hard availability, and the no-new-clash
rule. Physical teaching requirements are recalculated from the latest rounded
Studis entitlements minus the teaching credits of explicitly selected remote
cycles, including shared teaching teams and parallel activities of the same type.
Legacy per-teacher on-site flags do not override this calculation. Selected
remote cycles are protected from both manual and automatic retirement; the
nosilec must first update the course's remote-cycle selection. A Studis reduction
that makes that selection exceed the current allowance requires an updated
declaration before automatic retirement can continue. Referenced
scheduling rules, realization tags, foreign allocations,
uncertain teaching shares and infeasible attendance moves are reported as blockers.
Multiple meetings of one cycle, deliberate duplicate attendance, and unsupported
custom inherited group rules also require individual review.
If whole groups cannot fit, retirement tries individual redistribution across the
surviving course cycles. It counts actual students, creates/reuses exclusive course
groups and preserves shared memberships. Destination limits remain the minimum of
positive intended section size, nominal teaching capacity, room seats and equipment.
This fallback may move students already attending surviving sections to free seats,
but preserves coverage and other-course attendance and introduces no blocking
clashes. Existing overloads cannot be carried into the individual retirement plan.
The full assignment is audited, revalidated and committed with the retirement.
Each audit records the deleted cycle and allocation IDs, times, rooms, teaching
shares, attendance moves and before/after student metrics. Preview rolls back
deletions, moves, proposals and temporary actors together.

Trade and student-exchange history is automatically archived in the retirement's
`CycleChangeProposal.plan.retired_history`, visible in `/cycles` history. The
snapshot includes both sides of linked trades, decisions, timestamps, participants
and allocation details before deletion. Obsolete pending requests and matches are
closed automatically; completed decisions and surviving allocations are preserved.
Archiving and retirement commit together. A changed trade invalidates its preview.

## Common rules

- **Studis is authoritative** for imported identities, enrollment and teaching
  entitlement. UPN corrections and number aliases preserve historical identity
  relationships. Course manager authority in `/cycles` follows configured-term
  Studis type 7 snapshots. Import forms default to the configured term.
- Missing local teachers use **PROSTO, PROSTO**, preferring code `000001`.
  Original source codes/counts are retained; known teachers take precedence.
- **PAD students receive P, never newly assigned LV/AV/LAB.** Existing explicit
  follows are retained for review. No workflow uses `VSI_PADALCI` as ordinary
  exercise coverage. PAD lecture links and memberships are restored despite
  overlaps or group unavailability, so students can choose which classes to
  attend. These overlaps are reported and need no separate acceptance.
- Surviving allocation IDs, times, rooms and teacher assignments are preserved.
  Automatic placement adds authorized cycles; automatic retirement removes only
  eligible surplus cycles with source, history and attendance checks. Teacher
  transfers and explicit retirement clash overrides remain `/cycles` procedures.
- Actual attendance is distinct and respects explicit follows replacing group
  attendance. Balancing removes exercise attendance without current non-PAD
  enrollment in that course, including from shared groups through course-specific
  child links. Original shared memberships remain for other subjects and history.
  Deliberate duplicate attendance of currently enrolled students remains for review.
- Exercises honor room/resources, positive intended section sizes and inherited
  hard availability. Completion and balancing use teaching-style limits too.
  Attendance balancing/completion allow two students above nominal capacity by
  default; `--max-extra-students=0` restores strict limits. The maintenance form
   exposes the same allowance. Nominal capacity takes priority over day quality
   and equal loads; extra seats are used only when needed for the same coverage
   under the attendance and availability restrictions.
   Zero/unknown capacity is not usable. Best-effort balancing can retain larger
  existing overloads when necessary, but cannot increase them. Other placement,
  retirement and redistribution checks continue using their own capacity rules.
  Planned sizes and effective headcounts remain separate.
  Published cycles can receive attendance without assigned teachers, using
  conservative single-teacher capacity. Their existing attendance counts as
  covered in the course overview as well.
- **Restoring PAD lectures and explicitly approved exercise/tutoring overlaps are
   the exceptions to the no-new-clash rule.** Mark approved optional tutoring with
   `allow_exercise_tutoring_overlap <timetable> <realization> ... --apply`; it keeps
   tutoring attendance visible while allowing required exercises at the same time.
   All other assignments accept no new student/allocation clash pair in the complete sequence.
  A student who already has one clash is not allowed to acquire a different
  one merely because aggregate counts or minutes improve. This rule applies
  to exercise assignment, regular lecture preparation, balancing, redistribution
  and automatic placement/retirement.
- Individual procedures expose explicit clash acceptance where supported and
  report the new pairs. The complete sequence has no clash-acceptance option.
  `/cycles` retirement and single-course balancing retain their preview
  confirmation/fingerprint flows.

Initial-generation commands such as `prepare_ortools_groups`, forced realization
creation and full solver generation rebuild state. They are not used by this
published maintenance sequence. Refresh imports, then use this workflow to
reconcile the published timetable.
