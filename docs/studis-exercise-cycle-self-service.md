# Studis-backed teacher exercise-cycle self-service

Teachers and assistants use **My exercise cycles** from the navigation, or
`/cycles/<timetable-slug>/`. A course page displays each teacher's Studis
entitlement, current teaching credits, scheduled credits, the last checked
Studis revision, change proposals and history. Course managers can act across
the teaching team. Staff configure the year, semester and matching timetable
set on the dashboard before teachers refresh courses.

Operators also see **Cycles to add** and **Cycles to remove** at the top of the
dashboard. These total the positive and negative differences between Studis
scheduling cycles and recorded realizations per course/teaching type. Shared
teaching credits count as cycles, not separate teachers; existing unplaced cycles
are already recorded. Multiple activities sharing one Studis teaching type count
its entitlement once. Courses with unavailable source totals are identified as
incomplete, rather than treating missing entitlement as zero.

Scheduling an existing unplaced cycle preserves its positive section-size limit.
Manual and automatic placement both cap attendance by that limit as well as the
room and teaching-style limits. An unset size is initialized when placed.

For `/cycles`, course-manager access comes from Studis `Nosilec` (teaching type
7) announcements in the latest refresh for the configured year, semester and
timetable set. A holder can manage the course even with zero exercise cycles
and no local activity assignment. Local `Subject.managers` assignments do not
grant `/cycles` manager access; staff retain access. Staff should refresh the
course (or import its Studis announcements) before a newly announced holder
opens `/cycles`. Refreshing a changed holder list updates access immediately
without modifying manager assignments used elsewhere in the application.

On the staff `/najave/.../subjects/<code>` realization editor, the teacher
selector includes both teachers already attached to the activity and teachers
with positive Studis cycles for that course and exercise type. Selecting a
newly announced teacher also attaches them to the activity when saved; a
matching surname with a different Studis teacher code is not sufficient.
Existing teachers and groups assigned directly to a published realization
remain selected in its editor even if the activity-level lists have changed.
Editing another field preserves them; operators can still deselect them.
Existing duplicate group assignments also remain selected. Section sizes are
editable; clearing a size uses zero (no explicit intended size), while older
forms that omit the size keep the existing value.
Cycles with allocations have Delete disabled. A stale deletion request is
rejected with a validation message and preserves the cycle's assignments;
unallocated cycles can still be deleted.
Editor saves lock existing realizations and recheck deletions inside one
transaction for all activity forms. If a cycle is scheduled or removed after
validation, the save is rejected without partially applying other edits.

## Teacher workflow

1. **Refresh this course from Studis.** This fetches the configured academic
   year and semester. It updates existing teaching records in place, retains
   comments/on-site preferences where valid, and records a source revision.
   Incompatible on-site selections are capped and displayed as warnings. If the
   retained on-site choice falls below the timetable minimum, teachers are
   directed to update it in Settings before placing more cycles. A
   missing/incomplete Studis response does not erase local entitlements.
   Legacy split billing rows are aggregated by teacher, course, teaching type
   and instruction style. The first row stores the authoritative Studis sum;
   remaining rows are zeroed while retaining their IDs and comments.
2. **Review the difference.** An additional entitlement can be applied to a
   new exercise cycle, or an existing unallocated cycle can be scheduled
   without replacing its realization ID or preassigned groups.
   The placement picker loads live permitted day/time/room combinations for
   the selected teaching team as a selectable list, with independent **day** and
   **room** filters like the trading page. One click selects the full allocation;
   filtering the list preserves the selected choice. Refreshing availability
   clears a choice if that slot is no longer available.
   Occupied rooms, teaching clashes and hard
   scheduling windows are excluded. All rooms in the timetable are considered,
   including rooms outside the activity's equipment/preferred-room configuration;
   suitability is at the teacher's discretion for add/schedule. Physical room
   seats and teaching/group capacity still limit attendance, while explicit hard
   solver rules and on-site/remote entitlements remain in force. Preview plans
   the groups and checks student clashes; apply rechecks the placement under
   locks in case it became occupied since loading. The page distinguishes
   teaching credits from cycles already allocated to a day and room.
3. **Preview** shows the teacher, teaching credits, time/room, affected groups
   and before/after student overlap totals. It stores a durable proposal with
   the Studis revision and scheduling-input fingerprint. Preview does not
   change allocations.
4. **Apply** refreshes and revalidates the proposal in a locked transaction.
   It creates only the new cycle/allocation or schedules the selected unplaced
   cycle; existing placements keep their IDs, days, hours and rooms. If source
   or timetable inputs changed, the proposal becomes stale instead.

**Automatically find and preview a cycle** on a course's `/cycles` page chooses
a permitted room and time for one authorized exercise cycle without manual slot
selection. It schedules an existing unscheduled realization first, then creates
a new cycle only when Studis entitlement allows one. Group selection uses the
CP-SAT planner; teacher, student, room, PAD and hard timetable constraints are
checked before the preview and again on apply. Automatic room choice is limited
to preferred/equipment-compatible rooms with sufficient resources; the manual
picker still permits a teacher-discretionary non-preferred room. Existing allocations keep their
IDs and placements. Apply the preview and repeat for any further missing cycles.
Automatic placement requires actual attendance in the final selected plan:
empty reserve groups and students already attending another cycle do not count
as new coverage. An existing cycle with explicit followers can still be placed.
Groups assigned directly to an existing cycle are included even without a
matching activity-level link, with the same enrollment, availability, and
capacity checks as other groups.
If one authorized teaching style or team cannot fit, automatic placement tries
the remaining eligible units for that teacher. The selected style and teaching
shares are retained in the preview and revalidated against Studis on apply.
The full `ortools_generate` command is not used for this published-timetable
workflow: it replaces allocations when run on an allocated timetable.

### Place missing cycles across subjects

The complete [`maintain_published_timetable`](published-timetable-maintenance.md)
sequence runs this step after lecture membership and exercise preparation, then
retries assignment and student-level completion. It uses the same Studis source
and audited placement logic described here.

After refreshing Studis and preparing student groups, use:

```bash
# Simulate the complete run; all simulated changes are rolled back.
python3 manage.py place_missing_cycles fri-2026_2027-zimski

# Apply each successful placement, with /cycles audit history.
python3 manage.py place_missing_cycles fri-2026_2027-zimski --apply

# Optional course/type filters; both flags can be repeated.
python3 manage.py place_missing_cycles fri-2026_2027-zimski --subject=63204 --type=LV
```

The command processes LV, AV and LAB activities across the timetable by default.
For each course/type it reads the current configured Studis revision, checks
scheduled teaching credits against entitlement, and repeatedly uses the same
solver-backed automatic placement as `/cycles`. Existing unallocated cycles
are tried before creating new ones. Every successful placement is included in
the occupancy and attendance checks for the next search, including searches
for other courses. This is an incremental search; it does not claim a globally
optimal reordering of all proposed cycles.

Preview simulates this entire sequence inside a transaction and rolls it back,
including proposals and new cycle/group links. It uses a simulation path rather
than the real Apply path, so timetable-wide row locks are not held throughout
the batch. Temporary writes are limited to the cycles and links being simulated;
unrelated timetable edits can continue. Apply recalculates from current
data and commits one audited cycle at a time. Unplaceable activities are listed
as `UNRESOLVED`, while other courses continue. A busy timetable stops the batch;
rerunning resumes from the remaining deficits. Existing allocations keep their
IDs, times and rooms, and a fully completed rerun adds nothing.
Preview rechecks each candidate's source and timetable fingerprint before
simulating it. A cycle deleted concurrently is reported as a stale candidate
with a rerun message; other courses continue and all simulated changes roll back.

Audit records automatically use the inactive, password-disabled
`__urnik_automatic_cycles__` system account. Preview uses a temporary non-login
audit identity and rolls it back too, avoiding contention on the shared system
account. An optional `--user` can attribute an applied run to a staff member.
Courses with
missing/stale source data, ambiguous teams, PAD attendance or insufficient
eligible student groups/capacity are reported. Refresh Studis, reconcile PAD
links and prepare any missing groups before retrying those courses.

If a Studis teacher code has no local teacher record, cycle placement assigns
those credits to the existing **PROSTO, PROSTO** placeholder (preferring code
`000001`). Imported Studis codes and cycle counts remain authoritative and are
retained in their source records. The proposal audit records the source-code to
local-teacher mapping. Known teachers keep their own assignments. Placeholder
placements count against the course's entitlement on subsequent runs, and the
usual room, group, student and hard timetable constraints still apply. Importing
the real teacher changes that mapping and invalidates pending previews; existing
published placeholder cycles can then be transferred through `/cycles`.

Physical and virtual placements each honor the teacher's Studis on-site
choice; virtual cycles cannot exceed the remaining remote entitlement. If no
safe slot can be found, the page reports that issue rather than moving other
published allocations automatically.

### Fractional billing and whole scheduling cycles

Studis billing credits remain unrounded in `TeacherSubjectCycles` and the
source snapshots. Scheduling rounds up the combined course/type/style total
once, rather than rounding every teacher or billing row. Thus two teachers
with 0.5 credits each share one cycle; a total of 1.2 credits needs two cycles.
Different instruction styles are scheduled separately: two-assistant sections
need two teaching credits per cycle, so 2.5 combined credits need two sections.
Whole teacher credits are preserved and the rounding remainder is distributed
proportionally over fractional credits. If all credits are whole, a needed
two-assistant remainder is distributed over the whole credits instead.
Rounding-only excess is redistributed when necessary so no assistant is
assigned more than one teaching credit per two-assistant section. Source teams
that cannot satisfy the two-assistant rule remain blocked for manager review.
On-site preferences keep their proportion of the billing entitlement when
converted to scheduling credits. No rounding step moves an existing placement.
The same total-rounding policy is used for initial realization generation.
Existing previews created before the policy change become stale and must be
previewed again. Fractional/co-taught changes still require a course manager.

A teacher can manage only their **own single-teacher cycle**. A co-taught or
fractional entitlement belongs to the course-manager workflow. Two half-credit
teachers form one section, rather than two independently scheduled sections.

## Retirements and transfers

Operators can use `retire_surplus_cycles <timetable>` (preview) or add `--apply`
for automatic student-friendly selection. The complete published maintenance
sequence includes this step after enrollment cleanup/balancing and retries it
at the end. Candidates are ranked by remaining student clashes, ten-hour days,
daily spans/gaps, teaching days and attendance disruption. The destination solver
uses the same preferences. Each chosen retirement is audited and remaining
entitlement is recomputed before the next one. See
[published maintenance](published-timetable-maintenance.md#student-friendly-surplus-retirement)
for scope, metric definitions and preservation rules.

Cycles selected for remote delivery cannot be retired, including through manual
`/cycles` actions. Update the course's remote selection first. Automatic
retirement derives required physical credits from the latest Studis entitlement
and the selected remote cycles, rather than legacy on-site billing flags. The
calculation follows subsequent Studis increases or decreases; if the remote
declaration no longer fits the timetable's configured allowance, it must be revised first.

When Studis reduces a teacher's entitlement, the teacher can preview which
of their surplus cycles to retire. The system tries to preserve every affected
group or explicitly followed student by moving attendance to an already
allocated cycle of the same activity. It checks room/equipment and teaching
capacity, group availability and new student clashes. When whole groups cannot fit, it tries
repartitioning actual students across the surviving sections within nominal limits,
including moving students between surviving sections. The preview shows the new
loads, and shared groups and attendance at other subjects are preserved. A cycle is
removed only if the preview accounts for its attendance. Trade and exchange history is preserved
automatically in the retirement audit, including linked counterparts; obsolete
pending trades are closed. Solver, scheduling-window or realization-tag references
still block automated retirement.
By default, retirement will also block when moving attendance would newly clash
with another class, including for students who already have other clashes.
Staff/course managers can explicitly request a retirement
clash override in `/cycles`: its preview lists each newly conflicting student,
both classes and their overlap minutes, as well as aggregate before/after
metrics. Applying an override requires a second confirmation on that preview.
Room capacity and group availability restrictions still apply; no other
published allocation is moved.

Course managers can transfer a cycle's teaching credit to another teacher
when Studis shows both a source surplus and recipient deficit. Existing
allocations and student groups remain attached to that cycle. A preview checks
the replacement team's time and teaching-load restrictions. Managers can
confirm explicit teaching shares on previously ambiguous co-taught or
fractional cycles before reconciling them.

## Operator tasks and unresolved changes

The dashboard lists blocked/stale proposals and current differences between
Studis entitlement, recorded teaching credits and allocated cycles. A blocked
proposal explains its capacity, availability, teacher, source or attendance
constraint. Course managers can resolve cross-teacher issues; staff configure
the authoritative term. There are **no local cycle-count overrides**.

The existing `import_studis_najave` command now uses the same incremental
refresh logic. Existing `TeacherSubjectCycles` primary keys, comments and
valid on-site choices survive refreshes; zero entitlement is retained as a
zero-valued record rather than deleting it. The old `create_realizations`
command remains for initial timetable construction; `--force` is not part of
this published-timetable workflow.

Apply history is stored in `CycleChangeProposal`, with source revisions in
`CycleSourceSnapshot`. Configure the timetable's `CycleReconciliationSettings`
through the dashboard after running migrations.
