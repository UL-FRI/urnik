# Create initial realizations from Studis najave

The **Create realizations** action on `/solver/<timetable-slug>/studis-workflow/`
and the management command use the same path as
`Activity.create_realizations_from_najave`:

```bash
uv run python3 manage.py create_realizations fri-2026_2027-letni fri-2026_2027-letni
```

The arguments are the timetable slug and the timetable-set slug containing its
imported `TeacherSubjectCycles`. The selected set must contain the timetable.
The command reads local imported najave; run **Import najave** first to refresh
Studis, and **Create activities** to create the activity definitions.

## What is created

- Teacher-assigned realizations with the announced instruction style and an
  intended section size: LV single-teacher sections have size 18, two-assistant
  and demonstrator LV sections have size 30, and AV sections have size 30.
  Lectures have no fixed intended section size.
- Cycle totals are rounded per course/teaching type/style using the same rules
  as `/cycles`. Fractional teacher credits remain shared; two-assistant sections
  consume two teaching credits. Repeated billing rows are aggregated.
- Teaching-style/share metadata is recorded for later `/cycles` reconciliation.

Creation does not infer teaching styles from historical group sizes, require
student groups to exist, or assign groups, students, rooms, or times.
After importing students, run **Prepare groups**, then **Fill groups**. Existing
activity group links remain in place until the separate preparation step.
Group creation and preparation include elective-only cohorts, even when no
obligatory course creates their parent group. For electives, preparation links
the course-specific child group to the lecture realization, rather than attaching
the entire cohort to every elective lecture.

## Reruns and failures

By default, activities with existing realizations are skipped. Operator-managed
manual activities are always skipped. Zero/missing positive najave is reported
as a skip, including on a forced run, and never erases existing realizations.

Missing local teacher codes, unsupported instruction styles, and impossible
two-assistant teams are reported per activity. Each activity is atomic, so a
failed activity leaves no partial realizations or changed teacher assignments.
Other successful activities are retained; the command exits with an error when
any activity failed. Correct the reported data and rerun normally.

`--force` replaces generated realizations, including their allocations and
group/teacher links. A replacement plan is validated before deletion and each
replacement is atomic. As before, the command refuses a forced run when deleting
realizations would remove allocations owned by another timetable.

Notebook calls may pass the set explicitly:

```python
created = activity.create_realizations_from_najave(timetable_set=ttset)
```

When no set is supplied, exactly one timetable set must contain the activity's
timetable. Existing realizations return an empty list instead of raising an
assertion. Pass an explicit set if there are multiple containing sets.
