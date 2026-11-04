# Balance a course's exercise cycles without resizing shared groups

## Timetable-wide maintenance pass

Before exercise maintenance, run `prepare_lecture_memberships <timetable>`
(preview, then `--apply`) after PAD link reconciliation. It fills lecture
memberships directly from enrollment, including PAD students who intentionally
have no exercise entitlement. See [lecture memberships](lecture-memberships.md).

After preparing and assigning groups and placing missing authorized cycles, run:

```bash
python3 manage.py balance_exercise_groups fri-2026_2027-zimski --all-subjects
python3 manage.py balance_exercise_groups fri-2026_2027-zimski --all-subjects --apply
```

The same pass is available under **Solver setup → Published timetable maintenance
→ Balance exercise attendance across all courses**. It covers both LV and AV;
`--type LV` or `--type AV` narrows it. It uses actual enrollment and attendance,
including students who lack groups or whose whole groups could not be assigned.
The pass first removes exercise attendance without current non-PAD enrollment
in that course. This includes PAD-only enrollment and missing enrollment.
Shared groups are filtered through course-specific children, retaining original
memberships, inherited restrictions, other subjects and lecture attendance.
This reconciliation commits independently of later source/capacity blockers;
stale attendees do not keep reserving seats or block the whole course.
Removal counts and, with `--details`, student/realization IDs are reported.

Already covered, evenly balanced activities are left unchanged only when their
existing group placements also satisfy hard availability and every section is
within its nominal capacity. An extra-place allowance does not exempt an existing
overload from correction, even when section headcounts differ by only one.
Each other course is
balanced using the rules below, or reported with its missing headcount and reason.
Deliberate duplicate attendance of currently enrolled students remains for review.

When a published assignment violates hard group availability and full balancing
cannot run, an attendance-repair pass tries the existing published cycles. It
requires existing eligible attendees to retain coverage, permits unequal loads,
and introduces no new student clashes. Room/resource, intended size and teaching
limits still apply. This can repair attendance even when published cycle counts
differ from Studis; cycle entitlement and teaching-source discrepancies remain
reported, and no allocations, teachers or source credits are changed.

The same **best-effort rebalancing** runs whenever full balancing is blocked,
including a Studis/published cycle-count mismatch or an impossible perfectly equal
split. It redistributes existing attendance as well as adding missing students.
It retains coverage for every existing regular attendee and introduces no new
clash pairs. After maximizing coverage, it minimizes overload beyond the allowance
and then all nominal-capacity excess. Only then does it optimize remaining overlaps,
long days, daily spans/gaps and occupied days (excluding tutoring), followed by
unequal loads and attendance moves. Extra seats cannot be used just to shorten days.
It does not fill an empty late section merely to achieve equal headcounts at the
expense of student timetables.
The original full-balancing discrepancy remains in the report.
When an exact split is feasible, batch maintenance also compares it with the
student-friendly best-effort plan and uses the latter if it retains the same
coverage. Identical effective attendance is left in place without rewriting groups.

Maintenance and the balance command allow **two extra students per section** by
default, above the nominal minimum of room/resource, teaching and intended-size
limits. Set `--max-extra-students=0` for strict limits, or choose another allowance
in the maintenance form. Zero/unknown capacity is not made usable by this allowance.
Completion and best-effort rebalancing prefer nominal seats before overflow;
the allowance is only a fallback when nominal seats cannot deliver the same coverage
under the attendance and availability restrictions. Best-effort rebalancing may
retain existing excess above the allowance when removing it would lose coverage
or introduce clashes, but cannot increase that section's existing overload.
The printout lists the resulting above-nominal loads.

Coverage and capacity excess are optimized together in the first solver objective,
with coverage taking priority, so expiration of the shared time budget cannot fall
back to a coverage-only plan that ignores nominal seats. Later student-day and
load refinements preserve that objective. Best-effort balancing also bounds this
priority by the current attendance when it is a feasible assignment, preventing
even an early feasible result from increasing overflow at unchanged coverage.

Explicitly approved optional tutoring does not block required exercises, either
through individual attendance or an inherited parent-group reservation. Mark the
approved cycles once (omit `--apply` for a rollback preview):

```bash
python3 manage.py allow_exercise_tutoring_overlap fri-2026_2027-zimski 51845 51846 --apply
```

This stores an `optional_exercise_tutoring` realization tag; `--remove --apply`
restores normal clash checks. The setting is shared by completion, balancing,
whole-group assignment, cycle placement/retirement and redistribution. Tutoring
attendance remains visible. Ordinary lectures/exercises, teacher/room collisions
and hard group availability retain their protections. Reported student clashes
exclude these approved exercise/tutoring pairs.

For a single course, use the existing preview/apply flow with `--best-effort`:

```bash
python3 manage.py balance_exercise_groups <timetable> 63213 --best-effort --max-extra-students=2
python3 manage.py balance_exercise_groups <timetable> 63213 --best-effort --max-extra-students=2 --apply --fingerprint=<preview-fingerprint>
```

After balancing and best-effort rebalancing, a **joint student-level completion
pass** fills safe places across the timetable. A ten-person group with nine
available places can receive nine assignments rather than leaving all ten
students unassigned. Candidate choices across courses are solved together to
avoid new student clashes. Coverage takes priority over equal section loads.

Completion preserves every existing attendance link and adds subject-specific
child groups beneath the students' existing exercise groups (or their unique
current lecture/cohort parent). Shared memberships and group lineages remain
intact. It uses distinct effective headcounts after enrollment reconciliation
against room/resource, teaching-style and intended section capacity;
stale planned group sizes do not reserve empty seats in this pass. Unconfirmed
teaching styles use conservative single-teacher capacity. A published cycle
without assigned teachers is also eligible at this conservative capacity;
stored teaching shares cannot raise its limit until staffing is known. With an
assigned teaching team, invalid explicit metadata requires review. Existing
Studis cycle-count discrepancies do not prevent using safe seats in already
published cycles.

Enrollment reconciliation also checks explicit exercise follows. Invalid follows
are removed while retaining other follows. Removing a final follow that would
silently re-enable group attendance requires review; valid personal overrides
are preserved. Hard inherited availability and scheduled ancestor reservations
still apply. Unsupported custom group rules and ambiguous cohort lineages are
reported for the affected students. They no longer block unrelated students in a course.
Rule scope also matters: `MAXLECTUREHOURSDAY` constrains P allocations only, so
it does not block LV/AV/LAB completion, balancing or retirement. Its group links
and the lecture timetable remain intact. Rules that can affect exercises still
require enforcement or review.
Multiple independent activities for the same course/type require review rather
than assuming every enrolled student must attend all of them.
Use `--details` to list the remaining student/activity blockers. `--time-limit`
also bounds the joint solver; a feasible result is safe to apply, but a time
limit without an optimal coverage result may leave additional opportunities.

Preview simulates the courses in order inside a rolled-back transaction, so
later courses see earlier proposed attendance. Apply recomputes under the
timetable lock and commits each successful course separately; later blocked
courses do not undo completed work. The joint completion pass commits atomically
after checking exact effective attendance, capacity and student clashes. Batch
mode adds **no new student clashes**.
Cases requiring clash confirmation remain for the single-course workflow below.
Batch mode uses fresh plans rather than a single-course fingerprint. Repeat runs
are a no-op for already covered and balanced activities.

## Single-course preview and clash confirmation

Open **Solver setup → Balance course exercise cycles** as a superuser, select
the subject and LV/AV type, and preview. The same functionality is available
from the CLI:

```bash
python3 manage.py balance_exercise_groups fri-2026_2027-zimski 63204 --type LV
# Once the preview is acceptable, pass its reported fingerprint:
python3 manage.py balance_exercise_groups fri-2026_2027-zimski 63204 --type LV --apply --fingerprint=<preview-fingerprint>
```

The planner uses the current Studis cycle entitlement, enrollment, and
already scheduled exercise realizations. It requires exactly the entitled
number of cycles to be placed **before** applying. For example, Osnove
digitalnih vezij currently has 247 enrolled non-PAD students and 14 announced
LV cycles, but only 12 scheduled LV realizations. Schedule two authorized
cycles in `/cycles` and reconcile existing PAD exercise links first. With 14
usable 18-seat placements, nine cycles can contain 18 students and five can
contain 17.

Empty unscheduled cycle records without teachers, groups, explicit followers or
teaching-share metadata do not block balancing. They are retained unchanged;
only the scheduled, Studis-authorized cycles receive the balanced attendance.
Stored group-size estimates do not substitute for current enrolled headcounts.

The subject editor shows actual distinct attendees with a link to the student
list, separately from planned group sizes and section capacity. Both use the
same attendance rule: explicit follows replace group-driven attendance for that
student. The subjects overview counts currently enrolled students lacking
attendance at a scheduled cycle, including cycles without teachers; PAD students
require lectures but not exercises.

Preview lists exercise attendees without current regular enrollment to remove,
then assigns enrolled students to the existing placements, with cycle
headcounts differing by no more than one. It makes **new subject-specific
exercise groups** beneath each student's own study/year lecture parent;
students from different programmes may share one realization without being
put in the same group. Apply removes the selected exercise activity's links to
the old shared LV/AV groups and attaches the new course-specific groups. The
old groups and their student memberships remain available to other courses.
Lecture parent memberships, section capacity settings, existing room/time
allocations, teachers and Studis credits are not changed.

Hard group and inherited availability constraints still apply. The preview
lists newly introduced student timetable overlaps. Applying a preview with
new overlaps requires checking its explicit confirmation (or passing
`--accept-clashes` to the CLI). A changed source or timetable, multiple
placements, foreign allocations, PAD/exchange exercise links, ambiguous
enrollments, valid explicit `follows`, final-follow removals that would re-enable
group attendance, or old exercise groups with custom
preferences, tags or solver rules require review rather than a guessed change.
This also includes detached BAL groups that would be reused. Teaching shares
must be positive and finite, and two-assistant capacity requires two teachers.
The same review is required for intermediate ancestors that would be bypassed
when the new BAL groups attach directly to the lecture parent. Rules on the
retained lecture parent and its ancestors continue to apply normally.
Scheduled reservations on bypassed ancestors, including allocations in
respected timetables, also require review.
When a BAL group is reused, preview checks its actual hierarchy, including
reservations on any descendants added since generation. Non-conflicting
descendants do not prevent reuse.
The course's lecture parent may be a top-level curriculum group or the
subject-specific child used for an elective. Scheduled lectures and inherited
hard time preferences remain restrictions; disjoint sibling exercise groups
are evaluated by their students' actual attendance rather than blocking the
whole programme.
The single-course CLI and UI recompute under timetable locks and compare the exact preview
fingerprint before applying. Later enrollment changes can be balanced again
with a fresh preview.
If a concurrent database update interrupts Apply, the operation rolls back and
asks for a fresh preview in both the UI and CLI.
