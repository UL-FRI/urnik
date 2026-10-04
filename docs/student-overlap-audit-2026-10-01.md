# Winter timetable student overlap audit

Checked on 2026-10-01. The published 2026/2027 timetable has more student
overlaps than the retained timetables for the preceding three winters, within
the enrollment populations available in the development database.

These are point-in-time results from the initial audit. Later checks during
the investigation found further public allocation changes, including subject
63577's lecture moving from Wednesday 11:00 to Thursday 11:00. See
`docs/elective-clash-workflow.md` for the subsequent placement-history findings.

## Method

- Obtain each year's student identifiers and study/year classifications from
  `StudentEnrollment`, restricted to that timetable's group set.
- Fetch the **published personal timetable for every known enrolled student**
  through `/timetable/<slug>/allocations.json?student=<number>`. The four years
  contain 8,420 student/year records, including students with empty timetables.
- Obtain allocation durations, activity types and subject codes from the public
  allocation page. Check that its allocation IDs match the public JSON response.
- Count a clash only between two different allocation IDs on the same day whose
  time intervals intersect. Deduplicate IDs; adjacent classes do not overlap.
- Count each affected student once, regardless of how many clashes they have.
- The main comparison excludes students whose enrollments are exclusively
  `PAD`, and excludes empty personal timetables from its denominator. This is
  not a filter on the separate `regular_enrollment` Boolean field.
- Assign study/year cohorts using the most frequent non-PAD enrollment
  classification for each student.

The analysis used read-only database transactions and HTTP GET requests.

## Overall results

| Winter | Non-PAD students with a published timetable | Students with at least one overlap | Rate |
|---|---:|---:|---:|
| 2023/2024 | 1,379 | 437 | 31.7% |
| 2024/2025 | 1,410 | 467 | 33.1% |
| 2025/2026 | 1,247 | 506 | 40.6% |
| 2026/2027 | 1,231 | 601 | 48.8% |

Relative to last winter: **95 more affected non-PAD students**, an increase of
**8.2 percentage points**, or approximately **20% in the overlap rate**.

Including PAD-only students, the current audit found **647 / 1,411 (45.9%)**
affected students, compared with **552 / 1,557 (35.5%)** last winter.
Current student/allocation-pair conflicts total 1,418, compared with 1,054 last
winter. Students with at least one lecture–lecture overlap increased from
**95 to 270** across the measured populations.

Published versions compared:

- `fri-2023_2024-zimski-1-12`
- `fri-2024_2025-zimski`
- `fri-2025_2026-zimski`
- `fri-2026_2027-zimski`

The unsuffixed 2023/2024 timetable contains only 13 allocations, so it is not a
suitable full-semester baseline. The suffixed version contains 468 allocations.

## Cohort differences

Denominators are students in that cohort with non-empty published timetables.

| Cohort | 2025/2026 affected / scheduled | 2026/2027 affected / scheduled |
|---|---:|---:|
| BUN-RI, year 1 | 0 / 192 (0.0%) | 0 / 201 (0.0%) |
| BVS-RI, year 1 | 2 / 176 (1.1%) | 32 / 182 (17.6%) |
| BUN-RI, year 2 | 82 / 148 (55.4%) | 44 / 103 (42.7%) |
| BVS-RI, year 2 | 114 / 137 (83.2%) | 109 / 127 (85.8%) |
| BUN-RI, year 3 | 82 / 123 (66.7%) | 98 / 126 (77.8%) |
| BVS-RI, year 3 | 97 / 108 (89.8%) | 148 / 154 (96.1%) |
| BMA-RI-RI, year 1 | 63 / 77 (81.8%) | 78 / 80 (97.5%) |
| BMA-RI-RI, year 2 | 12 / 69 (17.4%) | 40 / 61 (65.6%) |

For first-year BMA-RI-RI, lecture–lecture overlaps increased from **5 / 77**
(6.5%) to **41 / 80** (51.3%). The increase is therefore not limited to
exercise-group assignment problems.

Three prominent current lecture–lecture conflicts, counted across the known
enrollment population:

| Lectures | Overlap interval | Affected students |
|---|---|---:|
| Arhitekture informacijskih sistemov za digitalno transformacijo (63575) / Digitalne strategije in digitalni poslovni modeli (63577) | Wednesday 11:00–14:00 | 36 |
| Razvoj in operacije – DevOps (63781) / Odločitveni sistemi (63741) | Friday 12:00–15:00 | 25 |
| Interaktivnost in oblikovanje informacij (63527) / Računalniška zvočna produkcija (63523) | Friday 09:00–11:00 | 21 |

## Why the local snapshot was misleading

The local 2026/2027 snapshot gives 460 affected students, versus 647 in the
published personal timetables for the same known enrollment population.

The live timetable has 462 allocations rather than 459, three retained
allocation IDs have changed time, and 51 group IDs attached to live allocations
are absent from the local snapshot. Even after combining live allocation/group
information with local memberships, 372 of the 1,474 queried students have a
different actual personal timetable. Fetching personal timetables directly
avoids relying on these outdated memberships.

For each of the three historical years, every queried personal timetable
matched the reconstruction from live allocation/group data and local
memberships.

## Notebook repair script

The script is in `.prod/lab/2025_2026_zimski.ipynb`, under
**“Try to solve overlaps for BUN and BVS”** (around line 13879).

- `possible_realizations`: around line 13946.
- `find_substitution`: around line 13967.
- `fix_overlaps(s, group_base_name, exclude)`: around line 14014.
- BUN execution loop: around line 14103.
- BVS execution loop: around line 14140.

It searches alternative realizations of the same activity for the same
study/year, finds a student who can attend the original allocation, and swaps
the two students through allocation-specific groups. Existing allocation times
stay fixed, and the swap preserves the two realizations' headcounts.

The execution cells target `1_BUN-RI` and `1_BVS-RI`, not master's cohorts.
The saved cells in this section have
null execution counts and no outputs; this does not establish whether the
script was run elsewhere.

Before reusing the code:

1. Explicitly bind `tt` to `fri-2026_2027-zimski`; the notebook's saved bootstrap
   outputs refer to a summer timetable despite its filename.
2. Correct the unconditional outer `break`: each invocation considers only one
   overlapping hour, even if it fails to find a swap. Recompute conflicts after
   successful swaps and iterate until no improvements remain.
3. Restore the `exclude` check; it is currently commented out.
4. Handle multiple student groups and allocations instead of assuming `.get()`
   always returns one object. Ensure the destination exchange group uses the
   destination group's parent, rather than always the source group's parent.
5. Use distinct allocations for overlap detection. `Student.allocations()` in
   `friprosveta/models.py` does not deduplicate its group join, which can produce
   artificial overlaps when a student belongs to multiple groups on one
   realization.
6. Apply each swap atomically and verify both students' resulting schedules.

This algorithm can address exercise assignment clashes, particularly the
first-year BVS cases. Lecture–lecture conflicts between required attendance
slots need allocation-time repair or a correction to attendance assignments.
The existing `ortools_generate --mode repair --repair-realization <id>` workflow
is the allocation-time repair mechanism; it writes allocations when successful.

## Interpretation and limits

The measured increase is real and supports an increase in complaints. The
timetable data cannot establish whether contact details were circulated more
widely as well.

These are comparisons against retained published historical timetables, not
matched first-day/pre-repair snapshots. The enrollment lists come from the
available database snapshot: newly enrolled students missing from those lists
are outside the measured population. Current attendance and allocation times
were verified live for every identifier in those lists. Only classes present
on this timetable service are counted; partner-faculty timetables are outside
the analysis.

The investigation script is available for this workspace session at
`/tmp/opencode/audit_overlaps.py`. Run with `.venv/bin/python`; the default run
verifies current personal timetables, while `--historical` verifies all three
historical populations.
