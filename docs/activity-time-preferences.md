# Teacher time preferences per activity

Open **Settings** (`/preferences/<timetable-slug>/my_preferences/`). Every activity
section has its own old-style clickable weekly grid and group overlay. There is
no global grid and no activity selector. Click cells to cycle through the familiar
colours. Each grid, equipment form, and teacher comment form saves independently.

## Meaning and scope

- Green / WANT: soft preference for occupied hours in this activity.
- Yellow / HATE: soft avoidance, rather than a prohibited time.
- Red / CANT: hard unavailability for this activity.
- Neutral: no additional activity-specific choice.

Choices belong to a teacher, an activity and the timetable's preference set.
They apply to the realizations where that teacher is actually assigned, including
co-taught realizations. They do not restrict colleagues' separate cycles or the
teacher's other activities. Centrally managed restrictions still apply. An
activity WANT cannot override hard unavailability or group restrictions. Preferences refer to each occupied
hour, so a two-hour realization must fit both hours.

The teacher editor allows up to 5 yellow hours and 15 green hours per activity.
Adjacent cells with the same choice are saved as one interval. Clearing a grid
removes only that teacher/activity/preference-set combination. The editor binds
ownership and timetable scope on the server and honors the preference-set lock;
staff can edit a teacher's grid even when locked.

Clicks cycle neutral → yellow → red → green → neutral, skipping yellow or green
when that activity's quota is full. There are no colour-selection buttons or
paint modes. Shift-click or Delete clears a cell. Each activity's counters and
validation are independent.
Saving an unrelated cell preserves the weights of unchanged preferences.

## Requirements feedback

The requirements form shows missing mandatory choices immediately. Incompatible
unchecked options are disabled with a reason and become available again when
the conflicting choice is removed. Rules include configured resource
incompatibilities and resource combinations supported by the activity's available
physical classrooms. This prevents combinations such as an auditory room plus
MacOS even without a separately configured pair rule. With no room configuration,
only explicit resource rules apply so draft requirements can still be entered.

Exactly-one resource groups use radio controls and a Clear selection button.
Existing invalid selections stay editable so teachers can repair them.

## Course-level online cycles

Only the Studis course holder (nosilec) declares how many of the course's N
exercise cycles will run online. N comes from imported Studis announcements;
M defaults to zero. Its maximum is N multiplied by the timetable's permitted
remote share (`100 - min_physical_cycle_percentage` percent), rounded to the
nearest whole cycle with halves rounded up. The percentage is editable in
timetable admin; 75% on site gives a 25% remote allowance, 70% gives 30%,
100% gives zero, and 0% allows all cycles remotely. The teacher UI shows only
the resulting maximum.
The declaration is stored in `CourseExerciseDeliveryPreference`, once per course
and timetable. Shared cycles with two assistants count once, rather than once
per assistant. Old individual delivery preferences do not determine online cycles.

The delivery form appears once per subject, inside the teacher's lecture section
when available, otherwise inside their first activity for that subject. The nosilec can edit it;
other assigned teachers and assistants see the declaration and cycle selections
read-only. Server-side permissions also reject their attempted edits.
Staff previews follow the displayed teacher's role, including read-only delivery
controls for profiles without a linked user. Saves recheck current editor and
course-holder permissions, so a Studis holder change invalidates stale edit access.
The holder saves M together with exactly M selected exercise realizations.
Each checkbox identifies the cycle and its assigned assistants, so the holder
decides who teaches online directly, including multiple assistants across the
selected cycles or on a co-taught cycle. A positive M cannot be saved without
the corresponding selection. Retyping M preserves existing selections; a committed
lower count (on change or submit) removes excess selections. Unchecked choices
are disabled at the current limit. Scheduler approval is not required. Staff can
edit on the nosilec's profile or open the dedicated course-delivery page from
the dashboard's pending-request queue. Staff edits retain the timetable limit and exact
selection checks and are recorded under the staff user's identity.
If the Studis import has no nosilec metadata,
the subject's lecture assignment is used as a fallback. An explicit Studis
nosilec list remains authoritative. Preference-set
locks apply to non-staff users. Real assistants must already be assigned.

Scheduling uses these exact selected realizations; every other cycle remains
physical. Positive declarations without a valid selection block scheduling.
Changing M, the selected cycle's assistants or relevant source counts requires
a valid selection again. An assistant may teach their only cycle online if the
course-wide timetable limit allows it.

Only LV/AV/LAB exercise activities may be online. Lectures always use physical
rooms, including manual placements and trades; their settings show an on-site
notice rather than an online request field. An empty online field means zero
online. Legacy `cycles_on_site` billing metadata does not select remote cycles.

## Group overlay

Purple hatching and expandable details explain the groups affected at a time:

- Direct group CANT/HATE restrictions in this timetable's preference set.
- Inherited restrictions on parent groups and group tags.

Timetable allocations are not used to construct this overlay. Darker purple
means all referenced groups are unavailable; lighter purple means some groups
are unavailable. The teacher's own chosen colour is also identified in a blocked
cell, so reference hatching does not erase their choice.

The overlay uses groups attached to that activity, including groups assigned
directly to its realizations. For exercises with incomplete assignments, it also
includes candidate groups on parallel activities of the same course/type,
lecture-group exercise subdivisions, and existing cohorts identified by that
course's imported enrollments. Inference traverses relevant nested cohort/course
branches and matches exercise types by their subgroup suffix, rather than words
in a course abbreviation. Other courses' coded branches are excluded unless the
lecture group is explicitly shared with this course. Inferred exercise leaves
are preferred to their aggregate parents; explicitly linked group choices remain.
Before exercise subdivisions exist, the related
lecture/cohort groups provide a provisional reference. This never assigns groups
or changes attendance. Candidate inference follows the current course's cohorts,
matching exercise type, and current group set. Mandatory and elective course groups are both eligible; synthetic
PAD placeholders are excluded.

The cell's X/Y count means X distinct groups unavailable out of Y groups considered
for this activity. It counts group IDs, so duplicate labels do not undercount.
Group information is displayed in the grid cells, without a separate reference
panel or list above the grid. The details list all considered groups as well as
each restriction's affected groups and source. A restriction on one
exercise group is not presented as a prohibition for every cycle of the activity.
The overlay is never saved as a teacher preference. On exercise activities it is
informational and the teacher can still choose a preference in a hatched cell.
On lectures (P / predavanja), any group-unavailable slot is disabled and neutral:
it cannot be marked by cell clicks, keyboard or day headers, does not consume
the teacher's preference allowance, and submitted values for it are ignored.
Saving a lecture grid removes older teacher choices in those unavailable hours.

## Scheduling and deployment

The OR-Tools generator excludes activity CANT hours for the assigned teaching
team and scores WANT/HATE as per-hour rewards/penalties. Automatic `/cycles`
placement uses the soft choices between equally promising student-coverage
candidates. Manual `/cycles` placement and trade destination checks enforce the
hard choices. Preference edits invalidate pending `/cycles` previews. Lecture
splitting copies teacher-owned preferences to the resulting activities.
The FET exporter includes realization-scoped CANT restrictions and soft WANT/HATE
preferences. It selects a compatible whole-session delivery assignment before
exporting physical/virtual room constraints. Predavanja are physical in both
generators.

Migration `timetable.0032_move_global_time_preferences_to_activities` moves older
global teacher time choices to their assigned activities in each existing
timetable's preference set. Both activity-level and realization-only teacher
assignments are included. Existing activity-specific choices are merged by slot;
global CANT restrictions always survive, even when an activity already has wishes
on other days or overlapping soft choices.
Source global rows are removed only after all their assigned activity grids are
covered, preventing the old global HATE rule from shadowing the new soft HATE
choices. Unassigned or malformed legacy rows are retained. This is a data move;
the migration has no automatic reverse operation.

Migration 0033 adds whole-session delivery preferences. Migration 0034 re-runs the
corrected preference merge for retained legacy sources and clears any online
request on non-exercise delivery records. It does not rearrange allocations.

Apply the timetable migrations and collect the updated static assets:

```bash
uv run python3 manage.py migrate timetable
uv run python3 manage.py collectstatic --noinput
```
