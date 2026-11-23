# Timetable constraints

This file ships with every CSV export. It describes, in plain language, the rules the OR-Tools
timetable solver enforces (hard rules) and the things it prefers (soft rules), and how it reads each
exported CSV file. It describes the solver code at the time of the export. File and column names are
written like `allocations.day`. Section 6 lists the few solver inputs that are **not** in the export.

## 1. Time grid and what is decided

- **Days:** `MON`, `TUE`, `WED`, `THU`, `FRI`.
- **Hours:** 15 one-hour slots that start at `07:00`, `08:00`, ... `21:00`. The day ends at `22:00`.
  Every start and end in the CSV files is on a full hour.
- **What is scheduled:** every realization (`realizations.csv`) of every activity
  (`activities.csv`). A realization is one concrete session, for example one lecture or one exercise
  cycle. Its length is `activities.duration_hours` of its activity.
- **What is decided:** for each realization, one day, one start hour and one room. The result is
  `allocations.csv` (`day`, `start`, `room_id`; `end` = `start` + `duration_hours`).
- The solver either places **every** realization in the run and satisfies **every** hard rule, or it
  writes nothing. It never saves a partial timetable. Realizations with a duration of 0 or less are
  skipped with a warning. A run fails if a realization is longer than 15 hours.
- Among all valid timetables, the solver picks the one with the highest total score (section 4).

"Overlap" always means two realizations share at least one hour on the same day.

## 2. Hard rules built into the code

These rules always apply. They are not stored as constraint rows.

### 2.1 How teachers, groups and students are counted

- **Placeholder teachers are ignored.** `teachers.is_placeholder = 1` marks a teacher whose first and
  last name are both `PROSTO`. This stands for "not yet assigned" and uses the solver's own rule. Such
  teachers get no no-overlap, time preference, window or workload rules. They do still count in the
  remote-delivery check in 2.5.
- **PAD groups are ignored.** A group whose `groups.short_name` is `VSI_PADALCI`, ends with `_PAD`, or
  contains `_PAD_` is an enrolment placeholder. The solver drops it from every realization, together
  with its students (for room size, overlap and preferences). There is one exception, the
  optional-subject rule in 2.4, which looks at all groups.
- **A realization's groups** are its `realization_groups` rows, minus PAD groups and minus groups removed
  by the group razor (section 5).
- **A realization's students** are all students who belong (`student_groups.csv`) to one of those groups.
  `student_follows.csv` is **not** used by the solver.
- **Group hierarchy:** `groups.parent_group_id` builds a tree. The "top-level group" of a group is the
  ancestor at the top of that tree.

### 2.2 Placement and working time

- Each realization gets exactly one (day, start, room). It must fit inside one day: the start is
  `07:00` or later and the end is `22:00` or earlier.

### 2.3 Room eligibility

A realization may only use a room that passes all of these checks. The room data is in `rooms.csv`
and the files listed in 3.15. The activity data is in the files listed in 3.2 and 3.16.

1. **Candidate rooms.** Candidates come from the timetable's rooms (`rooms.csv`).
   - If an active `FIXEDROOM` or `FIXEDPLACEMENT` constraint (3.6) targets the realization, the
     candidates are only the listed rooms. With several such constraints, only rooms listed in all of
     them qualify. This replaces checks a–c below.
   - Otherwise:
     a. If the activity has rows in `activity_required_rooms`, only those rooms are candidates.
        Otherwise the candidates are the timetable's rooms whose `rooms.location_id` is in
        `activity_locations` for the activity. An activity with neither gets no room, and the run fails.
     b. The room must have every resource in `activity_requirements` for the activity. A matching
        `room_resources` row is enough; its `quantity` is not checked. This check is skipped when the
        activity has required rooms.
     c. For each `activity_resources_per_student` row, the room's `room_resources.quantity` for that
        resource must be at least `quantity_per_student` × the realization size (3.16). This check also
        applies to required rooms.
2. **Size.** The solver size is the sum of `groups.size` over the realization's groups (2.1), after any
   tag size adjustments (3.23). `realizations.intended_size` is **not** used for this check. The size
   must be at least `rooms.minimum_realization_size` and at most `rooms.capacity`.
3. **Activity type.** If a room has rows in `room_activity_types`, the activity's `type` must be one of
   them.
4. **Virtual rooms** (`rooms.is_virtual = 1`) are only used for remote cycles (2.5). They are never
   used for anything else.
5. **Allowed start hours.** If `room_allowed_starts` has rows for this room and the activity's type, the
   realization may only start at one of those `start` hours in that room. This check also applies to
   virtual rooms.

If any realization has no eligible room, the run fails before solving.

### 2.4 No-overlap rules

- **Rooms.** A room hosts at most one realization at a time. Rooms with `is_virtual = 1` or
  `allow_overlaps = 1` have no such limit.
- **Teachers.** A teacher (`realization_teachers`, placeholders excluded) teaches at most one
  realization at a time.
- **Groups.** A group attends at most one realization at a time. A realization of a group also cannot
  overlap a realization of any of that group's ancestors or descendants. Groups that are siblings or
  otherwise unrelated may overlap, unless another rule forbids it.
- **Students.** If two realizations share any student (2.1), they cannot overlap. With the
  cross-section razor (section 5), this rule changes: two realizations cannot overlap only if they share
  **more than** the razor number of students.
- **A subject's lectures and exercises.** A `P` (lecture) realization never overlaps an `LV` or `AV`
  realization of the same subject (`activities.subject_code`), whatever their groups. `LAB` is not
  included.
- **LV and AV in sibling groups.** An `LV` realization and an `AV` realization cannot overlap if one of
  the LV's groups and one of the AV's groups have the same direct parent. This applies across all
  subjects.
- **Optional subjects and mandatory lectures.** Take a realization of subject X. Suppose one of its
  groups (all groups, PAD included), or an ancestor of that group, has `(X)` in its `short_name`. Then
  the realization cannot overlap any `P` realization (of any subject) that is directly attached to a
  strict ancestor of that group.
- Activity links (`activity_no_overlap`, 3.17), workload limits and other relation rules come from the
  exported constraint files (section 3).

### 2.5 Remote delivery of exercise cycles

These rules come from `course_delivery.csv` and `online_realizations.csv`.

- The run fails unless every `course_delivery` row with `online_cycles > 0` is fully approved. That
  needs all of the following:
  - `assignment_confirmed = 1`;
  - `online_cycles` equals the number of selected realizations;
  - every selected realization is an LV/AV/LAB realization of that subject, does not come from a manual
    activity, and has at least one teacher;
  - none of those teachers is a placeholder (`is_placeholder = 1`) or has teacher code `000001`;
  - the assignment has not changed since it was confirmed (a stored signature, not exported);
  - the subject has at least as many eligible realizations as its official cycle count;
  - `online_cycles` does not exceed the course's limit. The limit is computed from the official cycle
    count and the timetable's minimum on-site percentage. Neither is exported (section 6).
- An approved realization (`online_realizations.realization_id`) of type LV, AV or LAB must be placed in
  a virtual room. Any virtual room of the timetable will do, unless a fixed-room constraint narrows
  the choice; capacity and resource checks do not apply. If such realizations exist but there is no
  virtual room, the run fails.
- Every other realization must be in a physical (non-virtual) room.
- For each teacher and activity, the number of physical placements must match the teacher's cycles
  minus their approved online cycles. This is a consistency check. It can fail in a ready-only run
  that does not include all of the teacher's cycles.
- `course_delivery.announced_cycles` is not read by the solver.

### 2.6 Fixed occupancy

- **Ready-only runs (section 5):** realizations left out of the run keep their current allocation. Those
  allocations block their teachers, their groups (including ancestor and descendant groups), their
  students, and their room, unless the room is virtual or has `allow_overlaps = 1`. Pairwise rules
  (order, modules, constraint rows, the subject rules in 2.4) only link realizations that are inside
  the run.
- **Repair mode (section 5):** every realization with an allocation that is not listed for repair must
  stay at exactly that day, start and room.
- **Respected timetables:** `respected_allocations.csv` lists allocations from other timetables. They
  block their teachers, their groups and their rooms (3.18).

## 3. How the solver reads each exported constraint file

### 3.1 `activity_time_preferences.csv` (teacher choices per activity)

A row applies only to realizations of `activity_id` that have `teacher_id` among their teachers. It
covers `duration_hours` slots starting at `start` on `day`.

- `CANT`: **hard**. Such a realization may not occupy any of these hours.
- `WANT`: **soft reward** of `weight` × number of overlapping hours.
- `HATE`: **soft penalty** of `weight` × number of overlapping hours. Here HATE is *not* hard. Group,
  teacher-wide and tag HATE are hard (3.12, 3.19, 3.22).
- For each candidate placement, the values are added up over the realization's teachers. The total is
  multiplied by 100 and rounded (section 4).

### 3.2 `activity_requirements.csv`

The room must have each listed resource (2.3, 1b). It does not apply to activities with explicit required
rooms, or to realizations under a fixed-room constraint.

### 3.3 `activities.lecture_split`

The solver ignores this column. A separate preparation step splits a 3-hour `P` activity with `2-1` or
`1-1-1` into separate 2+1 or 1+1+1 hour activities. Each new activity gets copies of the realizations,
groups, teachers and preferences. The step adds a tag named "12 ur med ..." whose members are the parts.
It also adds a `MINACTIVITYGAP` row with value 13 in `tag_value_preferences`, so the parts must be at
least 13 slots apart (3.23). It then clears the column. A non-empty value in the export
therefore means the split has not been applied yet, and the lecture is scheduled as one block. `3` and
empty mean no split.

### 3.4 `course_delivery.csv`, `online_realizations.csv`

See 2.5.

### 3.5 `teacher_comments.csv`

These are free text. The solver does not use them. Because comments often mention people, the file
only has rows in an export made with `--no-anonymize`; otherwise it contains just the header.

### 3.6 `solver_constraints.csv` + `solver_constraint_targets.csv`

- Rows with `active = 0` are ignored. **Every active row is hard.** The `hard` and `weight` columns are
  not read.
- **Scope:** `activity` targets stand for all realizations of that activity. `realization` targets add
  single realizations. `teacher` and `group` targets apply only to workload types. `room` targets apply
  only to `FIXEDROOM` and `FIXEDPLACEMENT`. Any other target type is ignored for that constraint type.
- **Relation types** need at least 2 realizations in scope, or they do nothing:
  - `NOOVERLAP`: no two realizations in scope overlap.
  - `GROUPED`, `SAMESTARTINGTIME`: all of them start on the same day and hour.
  - `SAMEDAY`: all of them are on the same day.
  - `CONSECUTIVE`: sort the realizations by `realization_id`. Each one starts on the same day exactly
    when the previous one ends.
  - `SAMEROOM`: all of them use one room.
  - `MAXROOMSREALIZATIONS`: together they use at most `value` different rooms.
- **`ENDSSTUDENTSDAY`** (works even with one realization): take another realization outside the scope
  that shares a group or a student with a realization in scope. It may not start at or after that
  realization's end on the same day.
- **Workload types:** these use `teacher`/`group` targets and `value`. A row without a value is ignored.
  For a group, only realizations attached directly to that group count; subgroups and parent groups do
  not.
  - `MAXHOURSDAY`: at most `value` busy hours per day.
  - `MAXHOURSCONT`: at most `value` busy hours in any `value + 1` consecutive hours (so at most `value`
    hours in a row).
  - `MAXSPANDAY`: the first and last busy hour of a day are at most `value` hours apart, counting both
    ends.
  - `MAXDAYSWEEK` / `MINDAYSWEEK`: at most / at least `value` days with any busy hour.
  - `MINCHANGEGAP`: suppose two realizations share the teacher or group, are on the same day, and use
    rooms with different `rooms.location_id`. Then there must be at least `value` free hours between them.
    If several entities apply, the largest value is used.
- **`MAXLECTUREHOURSDAY`** (`group` targets): each target is replaced by its top-level group. On each day,
  the total hours of `P` realizations that have any group under that top-level group must be at most
  `value`.
- **`FIXEDROOM`** (`room` targets): limits the candidate rooms (2.3, 1). If none of the listed rooms
  belongs to the timetable, no room is eligible and the run fails.
- **`FIXEDTIME`** (`day`, `start`): every realization in scope starts exactly then. The room is free.
- **`FIXEDPLACEMENT`** (`day`, `start`, `room` targets): exactly that day and start, in a listed room.
- `FIXEDTIME` and `FIXEDPLACEMENT` need `day` and `start`. `value` is used only by the workload types,
  `MAXROOMSREALIZATIONS` and `MAXLECTUREHOURSDAY`.
- All constraint types that exist in the model are implemented. The same workload limits can also come
  from `teacher_value_preferences` and `group_value_preferences` (3.20). Building-change limits per day
  or per week exist only there; they are not constraint types here.

### 3.7 `activity_order.csv`

For each row, every realization of `activity_id` must end before every realization of
`before_activity_id` starts. In other words, `activity_id` comes first. The comparison is on the week
timeline: an earlier day always counts as earlier. Ending exactly at the other's start is allowed.

### 3.8 `study_modules.csv`, `module_activities.csv`, `module_no_overlap.csv`

Modules with `active = 0` are ignored. For each active module, no two realizations of its activities may
overlap. This includes two cycles of the same activity. For each `module_no_overlap` pair where both
modules are active, no realization of one module may overlap a realization of the other.

### 3.9 `manual_activities.csv` + `manual_activity_targets.csv`

The solver does not read these files directly. When a manual activity is applied, an `enabled` entry
becomes a normal activity (`manual_activities.activity_id`) with one realization:

- the `teacher` and `group` targets become the realization's teachers and groups;
- the `location`, `resource` and `room` targets become the activity's allowed locations, required
  resources and required rooms.

If `fixed_day`, `fixed_start` and `fixed_room_id` are all set, applying the entry also creates an
allocation and an active `FIXEDPLACEMENT` row named "Manual placement ..." in `solver_constraints.csv`.
Applying a disabled entry removes its activity and deactivates that row. The solver sees the state from
the last time the entry was applied.

### 3.10 `activity_type_restrictions.csv`

Each row applies to one hour (`day`, `start`) for all realizations whose activity `type` matches.

- `weight` 100: **hard**. No such realization may occupy that hour.
- 1–99: **soft penalty** for each occupied hour (section 4).
- 0: no effect.

### 3.11 `teacher_windows.csv` and `realization_windows.csv`

For each realization and day, the solver uses one window: an allowed range from `start` up to (not
including) `end`. `end` may be `22:00`.

- **Precedence:** if `realization_windows` has a row for this realization and day, it is used and all
  teacher windows are ignored. `unrestricted = 1` there means "no window" for that day.
- Otherwise the solver combines the teacher windows of the realization's real teachers for that day:
  - the latest `start`, the earliest `end`, and the highest `weight`;
  - `unrestricted = 1` counts as the whole day with weight 0;
  - `unavailable = 1` counts as an empty window with weight 100, so the realization cannot be placed on
    that day at all.
- Days without any row have no window.
- `weight` 100: **hard**. The realization must lie fully inside the window.
- 1–99: **soft**. Each hour inside the window earns a reward (section 4). Hours outside earn nothing,
  so the solver is pulled toward the window, and also toward days that have a window.
- 0: no effect.

### 3.12 `group_time_preferences.csv`

A row on a group also applies to all of its descendant groups. It does not apply to its parent groups.
`teacher_time_preferences` (3.19) and `tag_time_preferences` (3.22) use the same levels.

- `CANT` and `HATE`: both **hard**. Realizations of the group may not occupy those hours. `weight` is
  ignored.
- `WANT`: **soft reward**. For each WANT row whose hours overlap the realization, the solver adds
  `ceil(weight × 100)` once, however many hours overlap.

### 3.13 `solver_weights.csv`

This file overrides five objective weights (section 4). If `customized = 0`, no settings exist and the
listed defaults apply. The room-fit and allocation-retention weights are not in this file.

### 3.14 `activities.ready_to_schedule`

This column is used only in ready-only runs (section 5). Only realizations of activities with value `1`
are scheduled. In a normal run, every realization is scheduled whatever this value is.

### 3.15 Room files: `rooms.csv`, `locations.csv`, `room_activity_types.csv`, `room_allowed_starts.csv`, `room_resources.csv`

All of these are **hard** room-eligibility inputs (2.3).

- `rooms.location_id` (names are in `locations.csv`) is matched against `activity_locations`. It is also
  the "building" for `MINCHANGEGAP` (3.6) and for building-change limits (3.20).
- `rooms.capacity` and `rooms.minimum_realization_size` bound the solver size. A minimum of 0 means no
  minimum.
- `rooms.allow_overlaps = 1` and `is_virtual = 1` both turn off the room no-overlap rule and the
  room-adjacency reward. Preserved ready-only allocations (2.6) block neither kind of room. Respected
  allocations (3.18) do block a virtual room, unless it also has `allow_overlaps = 1`.
- `room_activity_types`: if a room has any rows here, it only accepts activities of those types. Rooms
  without rows accept every type. This filter is not applied to virtual rooms chosen for remote cycles.
- `room_allowed_starts`: if a room has rows for an activity type, realizations of that type may start
  there only at the listed hours.
- `room_resources`: a row counts for `activity_requirements` whatever its quantity. `quantity` matters
  only for `activity_resources_per_student`.

### 3.16 `activity_locations.csv`, `activity_required_rooms.csv`, `activity_resources_per_student.csv`

All three are **hard**. See 2.3, checks a–c. None of them apply when a `FIXEDROOM` or `FIXEDPLACEMENT`
constraint targets the realization.

- Required rooms replace both the location filter and `activity_requirements`. The code does not check
  that required rooms belong to the timetable, so they should be rooms listed in `rooms.csv`.
- For `activity_resources_per_student`, the realization size is the larger of
  `realizations.intended_size` and the sum of `groups.size` over **all** its groups, PAD groups
  included. This differs from the solver size in 2.3, which leaves PAD groups out.

### 3.17 `activity_no_overlap.csv`

This file is **hard** and symmetrical; each pair is written once. No realization of `activity_id` may
overlap any realization of `other_activity_id`.

### 3.18 `respected_allocations.csv` + `respected_allocation_attendees.csv`

These are allocations in other timetables that this timetable respects. They are fixed and **hard**.
Each one occupies `day` from `start` to `end`.

- A `teacher` attendee: no realization of that teacher may use those hours. Placeholder teachers are
  ignored as usual.
- A `group` attendee: no realization attached **directly** to that `group_id` may use those hours.
  Ancestor and descendant groups are not blocked. The group may belong to another group set; it then
  only matters if this timetable's realizations use the same group.
- `room_id`: nobody else may use that room in those hours, unless the room has `allow_overlaps = 1`.
  An empty `room_id` blocks no room.
- Students are not derived from respected allocations.

### 3.19 `teacher_time_preferences.csv` (teacher-wide)

Each row covers `duration_hours` slots from `start` on `day`. It applies to every realization the
teacher teaches, whatever the activity.

- `CANT` and `HATE`: both **hard**. `weight` is ignored.
- `WANT`: **soft reward** of `ceil(weight × 100)` once per row whose hours overlap the realization.

Contrast this with `activity_time_preferences` (3.1), where HATE is soft.

### 3.20 `teacher_value_preferences.csv`, `group_value_preferences.csv`

These are **hard** workload limits per teacher or group. `level` and `weight` are ignored, and rows
with an empty `value` are ignored.

- `rule` values MAXDAYSWEEK, MINDAYSWEEK, MAXHOURSDAY, MAXHOURSCONT, MAXSPANDAY and MINCHANGEGAP mean
  exactly the same as the matching `solver_constraints` types (3.6). They are enforced on top of those
  types.
- `MAXCHANGESDAY` / `MAXCHANGESWEEK`: a limit on building changes per day or per week. A change counts
  when the teacher or group is busy at hour *h* in one `rooms.location_id` and at hour *h + 1* in
  another. Moves across a free hour are **not** counted. If there are several rows, the lowest limit
  wins.
- Other rules (MINHOURSDAY, MAXGAPSDAY, MAXGAPSWEEK) are ignored.
- For groups, only realizations attached directly to the group count. Placeholder teachers are not
  constrained.

### 3.21 `tags.csv` + `tag_members.csv`

A tag groups members together; on its own a tag has no effect. Its preferences (3.22–3.24) decide
what happens.

- The *tagged realizations* of a tag are its `realization` members plus all realizations of its
  `activity` members.
- `group` and `teacher` members are used only where a preference says so.
- Only members inside this timetable are exported.

### 3.22 `tag_time_preferences.csv`

The levels mean the same as in `group_time_preferences`, but the scope depends on the level:

- `CANT` / `HATE` are **hard**. They block the hours for the tag's `teacher` members, and for its
  `group` members together with their descendants. Tagged realizations are **not** blocked by
  themselves.
- `WANT` is a **soft reward** of `ceil(weight × 100)` per overlapping row. It applies to tagged
  realizations, and also to realizations of the tag's `group` members and their descendants. It does
  not apply to the tag's teachers.

### 3.23 `tag_value_preferences.csv`

All rules except the size adjustments are **hard**. `level` and `weight` are ignored.

- `TAGMAXHOURSDAILY`: for each `group` member of the tag, take the tagged realizations attached
  directly to that group. Their total hours on any day must be at most `value`.
- `MAXROOMSREALIZATIONS`: the tagged realizations use at most `value` different rooms. This needs at
  least 2 tagged realizations.
- `MINACTIVITYGAP`: for every two tagged realizations, one must end at least `value` slots before the
  other starts. This needs at least 2 tagged realizations. Slots are counted on the week timeline:
  slot = day × 15 + hour slot, so the night between two days adds nothing. For example, with value 13
  a part ending Monday at 10:00 lets the next part start on Tuesday at 08:00 or later.
- `SHRINKGROUPS` (subtract `value` students) and `MULSIZE` (multiply by `value`/100) change the solver
  size used for room capacity, minimum size and room fit. They apply to tagged realizations. Across a
  realization's tags, the largest subtraction is applied first, then the smallest factor, and the
  result is rounded up. Within one tag, a mix of SHRINKGROUPS and MULSIZE rows is ambiguous: the code
  keeps one SHRINKGROUPS amount, and depending on row order may use the MULSIZE number as that amount.
- Other rules (for example MAXDAYSWEEK or MAXHOURSDAY for a tag) are ignored.

### 3.24 `tag_rules.csv`

These rules are **hard** and apply to the tagged realizations. `value`, `level` and `weight` are
ignored. Each `rule` means the same as the `solver_constraints` type of the same name (3.6):
NOOVERLAP, GROUPED, SAMESTARTINGTIME, SAMEDAY, CONSECUTIVE (ordered by realization ID) and
ENDSSTUDENTSDAY. All of them except ENDSSTUDENTSDAY need at least 2 tagged realizations.

## 4. Objective (soft) terms

The solver maximizes the sum of all terms below. Rewards add points and penalties subtract them.
Weights are whole numbers. "Per placement" means the term applies to the chosen (day, start, room) of a
realization.

| Term | Direction | Size | Override |
|---|---|---|---|
| Activity time preference (3.1) | reward WANT / penalty HATE | round(100 × Σ weight × overlapping hours) per placement | – |
| Teacher-wide, group or tag WANT time preference (3.12, 3.19, 3.22) | reward | ceil(100 × weight) per matching row | – |
| Inside a soft scheduling window (3.11) | reward | `scheduling_window_weight` × window weight ÷ 100 per hour inside (default 10000, so 5000/hour at weight 50) | `scheduling_window_weight` |
| Soft activity-type restriction (3.10) | penalty | `scheduling_window_weight` × weight ÷ 100 per occupied hour | `scheduling_window_weight` |
| Room fit | penalty | 1 × (room `capacity` − solver size) per placement in a non-virtual room, when positive (`ROOM_FIT_WEIGHT` = 1) | – |
| Lecture grid alignment | reward | `lecture_grid_alignment_weight` (default 8) when a 3-hour `P` starts at 08:00, 11:00, 14:00 or 17:00, or a 2-hour `LV`/`AV` starts at 08:00, 10:00, … 20:00 | `lecture_grid_alignment_weight` |
| Same teacher, same room, back-to-back | reward | `consecutive_teacher_room_weight` (default 10). For each teacher and activity, sort the realizations by ID; each neighbouring pair earns this once when placed back-to-back in the same room, in either order | `consecutive_teacher_room_weight` |
| Room adjacency | reward | `room_adjacency_weight` (default 2) for each pair of neighbouring busy hours in a physical room. Hours inside one long realization also count, so the term mainly rewards rooms used without gaps | `room_adjacency_weight` |
| Lecture back-to-back | penalty | `lecture_back_to_back_penalty` (default 10) each time one `P` of a top-level group ends exactly when another `P` of the same top-level group starts | `lecture_back_to_back_penalty` |
| Keep existing time (improve/repair) | reward | `allocation_time_weight` (default 100) if the new day and hours equal the realization's existing allocation | run option |
| Keep existing room (improve/repair) | reward | `allocation_room_weight` (default 25) if the new room equals the existing allocation's room, whatever the time | run option |

At default weights, the scheduling-window and type-restriction terms are much larger than every other
term.

## 5. Run modes and options

The export does **not** record which mode or options were used to produce `allocations.csv`.

- **Modes:**
  - `scratch`: existing allocations are ignored.
  - `improve` (default): the solver rewards keeping existing allocations (section 4).
  - `repair`: existing allocations are hard-locked (2.6), except the realizations listed for repair,
    which may move but still get the improve rewards.
  - If the timetable already has allocations, a run must be told to replace them. They are replaced only
    after a complete solution is found.
- **Ready-only:** only activities with `ready_to_schedule = 1` are scheduled. All other allocations stay
  and act as fixed occupancy (2.6).
- **Cross-section razor N:** the per-student no-overlap rule is replaced by "no overlap when more than N
  students are shared" (2.4). Group rules are unchanged.
- **Group razor N:** realization groups with `size` below N are ignored for this run: no overlap rules,
  no students, no room size, no preferences. The database is not changed.
- Other options (time limit, workers, memory) affect only how hard the solver searches. With a time
  limit, the result is the best timetable found in that time, not necessarily the best possible one.

## 6. Used by the solver but not in the export

The following inputs are still not in the export:

- **Run options** (section 5): mode, repair list, ready-only, razors, retention weights and time
  limit.
- **Allocations before the run.** In improve and repair mode they decide the retention rewards and the
  hard locks. If the export was taken after a run, `allocations.csv` shows the result, not the state
  before it.
- **Remote-delivery inputs** (2.5):
  - the official exercise-cycle counts per course and teacher;
  - the timetable's minimum on-site percentage, which together with the counts sets each course's
    online limit;
  - the stored confirmation signature.

  A run fails if any of these checks fails. With an anonymized export you also cannot see the
  teacher code `000001` check.

Exported but not used by the solver:

- `teacher_comments.csv` and `student_follows.csv`;
- `course_delivery.announced_cycles`;
- `activities.lecture_split` (used only by the preparation step, 3.3);
- the `hard` and `weight` columns of `solver_constraints.csv`;
- `level` and `weight` of the value-preference and tag-rule files;
- `weight` of `CANT` and `HATE` rows.

`realizations.intended_size` is used only for the per-student resource check (3.16).
