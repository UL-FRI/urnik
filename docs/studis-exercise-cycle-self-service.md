# Studis-backed teacher exercise-cycle self-service

Teachers and assistants use **My exercise cycles** from the navigation, or
`/cycles/<timetable-slug>/`. A course page displays each teacher's Studis
entitlement, current teaching credits, scheduled credits, the last checked
Studis revision, change proposals and history. Course managers can act across
the teaching team. Staff configure the year, semester and matching timetable
set on the dashboard before teachers refresh courses.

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
   the selected teaching team. Occupied rooms, teaching clashes and hard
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

When Studis reduces a teacher's entitlement, the teacher can preview which
of their surplus cycles to retire. The system tries to preserve every affected
group or explicitly followed student by moving attendance to an already
allocated cycle of the same activity. It checks room/equipment and teaching
capacity, group availability and new student clashes. A cycle is removed only
if the preview accounts for its attendance. Relevant trade, exchange, solver,
scheduling-window or realization-tag references block automated retirement.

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
