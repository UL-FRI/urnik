# Add exercise groups after late Studis enrollment

For the complete lecture, exercise, cycle and clash-reduction workflow, use
[`maintain_published_timetable`](published-timetable-maintenance.md).

Use `prepare_late_exercise_groups` after importing the latest Studis enrollment
records, when students need exercise memberships but the existing groups are
already full or no suitable unplaced groups remain. This is an additive
post-allocation workflow, rather than a rebuild of the course's groups.

Studis is the source of truth for imported student data.
`import_studis_students` matches students by UPN (case-insensitively) first.
A changed student number updates the same student record. A Studis UPN correction
updates the record matched by student number or its historical alias. If the
incoming UPN already belongs to another local record, the records are merged
into that UPN's identity, preserving group memberships, explicit follows,
historical enrollments and exchange history. Missing UPNs fall
back to the current number or a saved historical number alias. Historical-number
rows without a UPN keep the student's current number. Multiple numbers for the
same UPN contribute their course enrollments to one student; later sources for an
identical number determine both enrollment details and the UPN, retaining the
most recent non-empty UPN when a later source omits it. UPNs are normalized for
case and surrounding whitespace; their digits are kept exactly as Studis sends them.
All identity merges finish before current enrollments are written: overlapping
courses produce one enrollment per student, using the last contributing row's
details. Repeated imports reuse that identity. The entire import, including
identity merges and aliases, rolls back if it fails.

When a merged record uses explicit follows, the other record's effective
group-based attendance is added to those follows, including other timetables
and unallocated realizations. Group attendance already overridden by explicit
follows stays overridden. Merging two group-only records keeps group-derived
attendance. This preserves the effective timetable as well as the stored links.

Run `python3 manage.py migrate` before using the updated importer to create the
student-number alias table (`friprosveta.0019_student_number_alias`). Imports
record current and previous numbers as they encounter or change them.

```bash
# Complete lecture-only attendance too, including PAD students.
python3 manage.py reconcile_pad_exercises fri-2026_2027-zimski --apply
python3 manage.py prepare_lecture_memberships fri-2026_2027-zimski --details
python3 manage.py prepare_lecture_memberships fri-2026_2027-zimski --apply

# Read-only preview, optionally restricted to one or several courses.
python3 manage.py prepare_late_exercise_groups fri-2026_2027-zimski --details
python3 manage.py prepare_late_exercise_groups fri-2026_2027-zimski --subject 63577 --details

# Recompute and apply the additions against current data.
python3 manage.py prepare_late_exercise_groups fri-2026_2027-zimski --subject 63577 --apply

# Then preview placement of the prepared groups onto existing scheduled cycles.
python3 manage.py assign_late_exercise_groups fri-2026_2027-zimski --only-clash-free --details
python3 manage.py assign_late_exercise_groups fri-2026_2027-zimski --only-clash-free --apply

# Once the authorized cycles are scheduled, balance actual attendance across all courses.
python3 manage.py balance_exercise_groups fri-2026_2027-zimski --all-subjects
python3 manage.py balance_exercise_groups fri-2026_2027-zimski --all-subjects --apply

# Finally preview/apply redistribution if needed.
python3 manage.py redistribute_students fri-2026_2027-zimski
python3 manage.py redistribute_students fri-2026_2027-zimski --apply
```

`--subject` can be repeated. New-group size limits default to **LV 15, AV 30,
LAB 15** and can be changed with `--lv-size`, `--av-size`, and `--lab-size`.
These limits affect only new groups. The final group's declared size is the
number of students actually assigned to it, so a small remainder does not
reserve an unnecessarily large number of seats during cycle assignment.
If shared groups already exist and one course needs a different, evenly
balanced number of exercise students per authorized cycle, the all-subjects pass
runs [course-specific exercise balancing](course-exercise-balancing.md) after
placing the required cycles. This also handles students left unassigned because
whole groups or their stored size estimates do not fit existing sections.
If full balancing is blocked, a joint completion pass fills safe available
places for individual students, preserving existing attendance. Capacity or
availability shortfalls are reported per student instead of blocking an entire
course. Use `--details` on the all-subjects command to see remaining blockers.
Preparation and whole-group assignment alone do not perform this balancing.

## What preparation changes

For each course, exercise type and enrollment study/year cohort, preparation:

1. Identifies enrolled non-PAD students without an existing group for that
   exercise activity. Duplicate identical enrollments count only once. Retained
   PAD-group memberships do not count as exercise coverage when current Studis
   enrollment is regular; those students receive ordinary exercise groups while
   their historical memberships are preserved.
2. Uses spare declared capacity in an **exclusive, unplaced** group of the same
   activity and parent. Existing members are kept and the declared size is not
   changed. Groups attached to any scheduled cycle are not filled, even if
   they have vacancies; their published attendance is preserved.
3. Creates only the additional course-specific child groups needed for the
   remaining students and links them to the relevant exercise activity.
4. Adds the ungrouped students to those groups. No memberships are removed and
   no existing students are redistributed.
5. Adds enrolled non-PAD exercise-group members (including previously grouped
   students) to their unique matching lecture/cohort parent when missing, and
   raises that parent's declared size to at least its actual membership. It
   does not remove members or change lecture placements. Shared/ambiguous
   parents are filled only when the student has a matching enrollment in **all**
   lecture courses linked to that parent; otherwise they are left for review.
   Explicit personal follows are left for review.
   These additions share the lecture-membership workflow's availability,
   shared-group and clash checks. They cannot silently add a second alternative
   lecture or a new clash; blocked additions are reported for review.

When partial exercise completion has already placed some members of an original
unplaced group, preparation creates an additional unplaced child group for its
remaining students. Original memberships and inherited rules stay intact. This
makes those students eligible
for later authorized cycle placement instead of letting already covered group
members block the whole group. A repeated preparation does not duplicate it.

New group names include the course code, such as
`1_BUN-RI_LV_63577_01`. Names are selected without overwriting an existing group.
Students remain within their enrollment study/year cohort. A unique matching
lecture/cohort parent must already exist for that course; preparation never
creates lecture/curriculum roots.

The command fills the exercise groups it prepares and the eligible lecture
parents; an additional `fill_groups` run is not needed for those memberships.

## What preparation reports instead of changing

- Missing/ambiguous course lecture parents or enrollment study/year data.
- Multiple exercise activities of the same course/type, where the intended
  target cannot be inferred safely.
- Students with explicit personal `follows`; their attendance is not changed.
- Existing occupied groups with invalid sizes or unenrolled members.
- Activities without any scheduled cycle, which will need an allocation before
  the prepared groups can be placed.

Exchange and PAD memberships are preserved. PAD exercise descendants such as
`<code>_PAD_LV_01` and `<code>_PAD_AV_01` are not prepared or placed by this
workflow. Shared groups are not filled,
because adding a member would change attendance in other courses. A group
attached to a cycle scheduled in another timetable is likewise not filled.
Activity sets shared with another scheduled timetable require operator
reconciliation rather than automatic preparation.

## Preview, apply, and repeat runs

Preview performs no database writes. Apply runs in a locked, serializable
PostgreSQL transaction, computes a fresh plan, compares input enrollment/group
state before writing, and verifies the exact expected additions afterward.
Unexpected membership, enrollment, group-definition, or placement changes
roll back the transaction. Concurrent preparations cannot create two new
memberships/groups for the same missing student/activity assignment; a
serialization conflict reports that the operator must retry.

Repeating the command after successful apply is a no-op for the memberships
already prepared. Later enrollment imports are handled by another preview.

**Preparation does not create teaching cycles, move placements, change Studis
entitlements, or guarantee scheduled capacity.** `assign_late_exercise_groups`
checks whether existing cycles can accept the prepared groups, including room
and per-student equipment capacity and time restrictions. If no cycle fits,
create/schedule an authorized cycle through `/cycles`, then rerun assignment.
The preparation command does not manufacture extra teaching entitlement.
