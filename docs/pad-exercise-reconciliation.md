# Reconcile PAD groups on exercise and lecture realizations

PAD groups attend the course lecture, but not LV, AV or LAB exercises. After
importing enrollments, preview the realization/group link changes against the
published timetable:

Superusers can also run the preview and apply actions from **Solver setup →
Published timetable maintenance**, alongside late exercise group preparation,
assignment, and student redistribution.

```bash
python3 manage.py reconcile_pad_exercises fri-2026_2027-zimski
python3 manage.py reconcile_pad_exercises fri-2026_2027-zimski --subject 63550 --details
python3 manage.py reconcile_pad_exercises fri-2026_2027-zimski --apply
# Link reconciliation does not fill student memberships. Complete them next:
python3 manage.py prepare_lecture_memberships fri-2026_2027-zimski --details
python3 manage.py prepare_lecture_memberships fri-2026_2027-zimski --apply
```

The preview reports group/realization links and totals without student IDs.
Apply recomputes the plan inside a serializable transaction. For each
course it links `<code>_PAD` to its P realizations and detaches
PAD groups (including `<code>_PAD_LV_...` and `<code>_PAD_AV_...`) from exercise realizations, just as
selecting and deselecting groups in the subject realization editor would.
Existing rooms and their capacities never block this link change. A second
preview should propose no further changes.

PAD lecture links are added even when they introduce student clashes or conflict
with group availability, inherited tag restrictions or respected timetable
reservations. Their lectures must remain visible so students can decide which
classes to attend. New clash pairs are reported, without requiring approval.
This also applies in the complete
[`maintain_published_timetable`](published-timetable-maintenance.md) sequence.
The old `--accept-clashes` option remains compatible but is no longer necessary.

The command changes **only group/realization links**. It does not change
student memberships, group sizes, teachers, rooms, allocation placements,
realizations or subject/activity group assignments.
`/cycles` will not schedule or otherwise change an exercise cycle that still
has PAD group attendance; run this reconciliation first. Explicit PAD `follows`
assignments to exercise cycles are reported but left unchanged, because they
override groups on a personal timetable. Similarly, PAD-enrolled students not
already members of the lecture PAD group are reported; link reconciliation
does not add those memberships.
Run [lecture membership preparation](lecture-memberships.md) afterward to add
missing current enrollees, including PAD, without depending on exercise groups.

Enrollment mismatches, missing enrollment rows, stale group hierarchies and
activity-level group catalogs do not block this rule. Exercise detachment is
independent of lecture attachment: missing course PAD groups or missing lecture
realizations are reported, while exercise links are still removed. Groups used
by other timetables are retained; only the selected timetable's realization
links are edited. A realization itself allocated on another timetable is
reported instead of modifying that shared cycle.

For new assignments, `assign_late_exercise_groups` and `/cycles` do not place
PAD descendants. Whole-group assignment is clash-free by default for other students.
