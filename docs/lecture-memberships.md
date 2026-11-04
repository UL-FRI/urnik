# Complete lecture attendance after enrollment imports

PAD enrollment requires the course's **lecture**, but not its exercises.
Attaching a PAD group to a lecture does not make its enrolled students members
of that group. Exercise preparation also excludes PAD students, so it cannot
repair these missing lecture memberships.

After importing Studis enrollment and reconciling PAD realization links, run:

```bash
python3 manage.py prepare_lecture_memberships fri-2026_2027-zimski --details
python3 manage.py prepare_lecture_memberships fri-2026_2027-zimski --apply
```

The same workflow is available in **Solver setup → Published timetable
maintenance → Complete lecture memberships**. `--subject <code>` restricts it
to a course and may be repeated.

The command works directly from current enrollment, independently of exercise
memberships. Missing PAD students join the course's existing `<code>_PAD`
lecture group. Regular students use their unique study/year lecture group.
Direct realization/group links are supported, even without activity-catalog
links. Existing attendance, memberships, follows, group hierarchy, activity and
realization links, teachers, rooms and allocations are preserved. Group sizes
only increase where necessary to reflect actual membership.

**Lecture enrollment takes priority over room and planned group capacity.**
**PAD lectures also take priority over overlaps and inherited unavailability.**
Their timetable shows the lectures so students can choose which classes to attend.
Regular lecture memberships retain inherited hard availability checks.
A shared group is eligible only if
all linked activities are lectures in the selected activity set and the student
has matching enrollment in every linked course. Groups shared with exercises or
another scheduled timetable, explicit-follow overrides, conflicting enrollment,
ambiguous lecture groups and multiple independent lecture activities require
review. The command does not invent missing groups or scheduled lectures.

PAD lecture overlaps are allowed automatically and reported. For regular lecture
memberships, new student clashes are skipped and reported by default. Plans include earlier
proposed lecture additions when checking later ones. To review and explicitly
accept regular-student conflicts for a selected course:

```bash
python3 manage.py prepare_lecture_memberships <timetable> --subject <code> --accept-clashes --details
python3 manage.py prepare_lecture_memberships <timetable> --subject <code> --accept-clashes --apply
```

Preview makes no writes. Apply recomputes under the timetable lock, writes
memberships atomically and verifies exact expected effective attendance before
committing. Repeating the operation does not duplicate memberships or attendance.
