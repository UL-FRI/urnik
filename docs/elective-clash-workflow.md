# Previous elective-subject clash prevention workflow

Investigation date: 2026-10-01. Sources are the saved notebook,
the FET exporter (also checked in pre-OR-Tools commit `4f7949d`), the current
OR-Tools implementation, read-only database configuration queries, and the
published 2026/2027 lecture allocations.

## What the earlier workflow did

### 1. Separate elective attendance from the whole curriculum

Mandatory subjects received the study/year group. Electives received a
subject-specific child of that group, for example
`1_BMA-RI-RI_IOI(63527)`. This permitted different electives to share slots
unless curriculum rules or actual shared students prevented it.

Source: `friprosveta/models.py:1301–1464`, especially
`create_non_obligatory_top_level_groups_from_studis_predmetnik`.

### 2. Maintain explicit lecture-pair protection

In `.prod/lab/2025_2026_zimski.ipynb`:

- **“Print oficial overlaps”**, around line 12513, intersects subject enrollment
  sets, excludes PAD enrollments, and prints pairs sharing **more than three**
  students.
- **“Make sure official non-overlap is enforced”**, around line 12901, contains
  a separate hard-coded `non_overlap` tuple and creates lecture-level
  `TagDescriptivePreference(typename="NOOVERLAP")` records for its pairs.
- **“Erasmus neprekrivanja”**, around line 12938, creates pairwise no-overlap
  constraints within selected English-language bachelor's and master's subject
  lists.

The report's `official_overlaps` list is not automatically used to populate
`non_overlap`. Maintaining the enforced pair list was a separate step.
The report also has stale 2023/2024 timetable labels and reads enrollments from
the active `tt.groupset`, rather than `tt_semester.groupset`; it needs explicit
scoping when reused as a historical report.

The preferences were stored as `level="WANT"`, but their default weight is 1.0.
The FET exporter translates that to **100% no-overlap constraints**. They were
not merely weak suggestions.

Sources: `timetable/models/preferences.py:24` and
`friprosveta/management/commands/django2fet.py:296–354`.

### 3. Protect compatible master's module combinations

The notebook's **“Moduli”** section, around line 12815, defines the winter
modules:

| Module | Lectures |
|---|---|
| 1 | NPMP (63512), RSO (63541) |
| 2 | OBSS (63514), SB (63554) |
| 3 | IOI (63527), RZP (63523) |
| 4 | SU (63519), UB (63520) |
| 5 | SV (63558), TAP (63542) |
| 6 | KRV (63528), IVZ (63521) |
| 7 | KČR (63550), FP (63507) |

For 18 pairs of compatible modules, it attaches all four lectures to a
`Modul X-Y neprekrivanje` tag and creates a 100% `NOOVERLAP` constraint.
The three module-pair exceptions are **1–2, 3–4, and 5–6**: these combinations
were allowed to overlap. All modules participate in protected combinations,
so the two lectures within each module are also protected by those tags.

The earlier `overlapping` dictionary labels six potentially overlapping
lecture pairs, but that cell only attaches tags. It does not itself force
simultaneous starts.

### 4. Generate additional constraints from actual group memberships

The notebook's FET export, around line 14919, is:

```python
management.call_command("django2fet", tt.slug, 2)
```

The export calls `realizations_must_not_overlap_database`, which intersects the
students assigned to each pair of realizations and emits a hard no-overlap
constraint when the intersection exceeds a threshold:

- **Lecture–lecture:** more than **3** shared students, because the command sets
  `razor_dict = {("P", "P"): 3}`.
- **Other activity-type combinations:** more than **2** shared students, from
  the notebook's positional `2` argument.

Thus 1–3 shared students could be tolerated for a lecture pair, and 1–2 for
other pairs, unless another rule protected the pair. This was a deliberate
feasibility tradeoff, not an objective minimizing the total number of clashes.

The source is **realization group membership**, not the existence of a raw
`StudentEnrollment` row. Students need to be assigned to groups before export.
The command also supports `--enrollments__groupset` to use another group set's
memberships, matched by subject and group short name.

Sources: `friprosveta/management/commands/django2fet.py:982–1002,1365–1439`
and `friprosveta/management/commands/crossections.py:451–555`.

### 5. Relax exceptional cases and repair exercise assignments

The notebook contains a step removing PAD groups from lecture realizations
so they do not contribute to scheduling conflicts. It also contains steps
removing small partner-study groups to gain flexibility; the first such
removal is commented out in the saved copy, while a later step removes groups
of size at most two for selected shared studies.

The post-allocation `fix_overlaps` workflow then swaps exercise attendance
between students, with execution cells for first-year BUN-RI and BVS-RI.
See `docs/student-overlap-audit-2026-10-01.md` for its implementation issues.

## What is present this year

These configuration counts refer to the **available database snapshot**, not
an authenticated read of live server preferences. Only rules attached to
activities in the relevant year's activity set are counted.

| Winter | Applicable legacy `NOOVERLAP` tags | Explicit no-overlap constraints returned by the FET exporter | Active `StudyModule` records |
|---|---:|---:|---:|
| 2024/2025 | 246 | 246 | 0 |
| 2025/2026 | 248 | 248 | 0 |
| 2026/2027 | 0 | 0 | 7 |

Last year's 248 applicable tags have weight 1.0. They represent 246 distinct
lecture-code pairs, of which 244 still have lectures in this year's published
subject set.

The seven current `StudyModule` records exactly reproduce the notebook's
18 compatible module links and its three exceptions. They protect 79 lecture
pairs, including each module's internal pair. **Module rules alone do not
replace the entire old official/Erasmus pair list**: 208 applicable historical
pairs are outside that module protection. Some of these can also be protected
by automatic curriculum or shared-student rules; 208 is not a count of wholly
unprotected pairs.

## Confirmed compatibility gap

The notebook still calls **`django2fet`**. That exporter consumes legacy
`NOOVERLAP` tags and `mustNotOverlap` activity relations, but **does not consume
`StudyModule` or `SolverConstraint` records**. Therefore the seven new module
records do not protect electives if generation follows that notebook's FET
export path without restoring equivalent legacy rules.

**Subsequent clarification:** the user confirmed that the published 2026/2027
timetable was generated using the integrated solver. The FET compatibility gap
therefore does not explain this timetable's generation.

OR-Tools does consume `StudyModule`, legacy descriptive tags, explicit solver
constraints, curriculum ancestry, and populated student memberships. Its
`--cross-section-razor` uses one threshold for all activity types, unlike the
old FET command's separate lecture threshold. Omitting that option prohibits
all shared-student overlaps; supplying it allows intersections up to the
threshold unless another hard rule forbids them.

Sources: `friprosveta/services/ortools_solver.py:714–753,2016–2076,2639–2698,`
`2700–2754,2799–2897`.

## Published allocations inconsistent with earlier protection

Nine current lecture/allocation pairs violate last year's applicable explicit
pair rules:

| Subject codes | Day | Lecture start times |
|---|---|---|
| 63715 / 63740 | Monday | 11:00 / 11:00 |
| 63261 / 63266 | Monday | 14:00 / 14:00 |
| 63716 / 63718 | Monday | 08:00 / 08:00 |
| 63737 / 63738 | Tuesday | 08:00 / 08:00 |
| 63734 / 63749B | Wednesday | 14:00 / 14:00 |
| 63720 / 63749B | Wednesday | 14:00 / 14:00 |
| 63713 / 63768 | Wednesday | 08:00 / 08:00 |
| 63523 / 63527 (RZP / IOI) | Friday | 09:00 / 08:00 |
| 63514 / 63523 (OBSS / RZP) | Friday | 11:00 / 09:00 |

The published timetable also conflicts with three lecture pairs protected by
the current snapshot's module configuration: **IOI/RZP**, **NPMP/RZP**, and
**OBSS/RZP**. These would be prohibited by the current OR-Tools module rule if
both lectures were included in its modeled scheduling scope.

### Focused runtime verification

All seven modules are active in the available snapshot. Their 14 linked
activities are lectures (`P`) in the current activity set (100), and all 14
have `ready_to_schedule=True`. The current readiness flags therefore do not
exclude the three conflicting pairs from a ready-only run.

A read-only check invoked the actual
`ORToolsTimetableSolver._add_study_module_constraints` method using the stored
definitions and start variables fixed to the published lecture times:

| Lecture pair | Module protection | Without module rule | With module rule |
|---|---|---|---|
| IOI / RZP | Both in module 3 | Feasible | Infeasible |
| NPMP / RZP | Modules 1 and 3 are linked | Feasible | Infeasible |
| OBSS / RZP | Modules 2 and 3 are linked | Feasible | Infeasible |

For each pair, separating the lecture times made that focused module-only
model feasible again. This validates the module enforcement itself; it does
not establish the feasibility of a full timetable repair. These constraints
are independent of student memberships and the cross-section razor.

The module definitions currently contain **lectures only**. They do not
directly prevent LV/AV clashes; those depend on the other
curriculum/student constraints and exercise-group assignments.

This establishes configuration/allocation inconsistencies. The user has
confirmed integrated-solver generation; the configuration version and
scheduling scope used for that run, and whether the definitions were added
afterward, are not established by these records.

## Post-generation move investigation

The user confirmed integrated-solver generation and that the original generated
output is unavailable. The available database contains 69 trade requests for
the current timetable, including 35 approved requests, dated between August
and September 2026.

Several approved requests explicitly moved lectures into slots that currently
conflict with another lecture:

| Moved lecture | Recorded original slot | Approved target slot | Current conflicting lecture | Approval date | Request |
|---|---|---|---|---|---:|
| Odločitveni sistemi (63741) | Wednesday 08:00 | Friday 12:00 | DevOps (63781), Friday 12:00 | 2026-08-25 | 105 |
| Tehnologija iger in navidezna resničnost (63740) | Thursday 11:00 | Monday 11:00 | Grafično oblikovanje (63715), Monday 11:00 | 2026-08-25 | 117 |
| Varnost sistemov (63738) | Monday 08:00 | Tuesday 08:00 | Procesna avtomatika (63737), Tuesday 08:00 | 2026-08-31 | 123 |
| Umetna inteligenca (63720) | Wednesday 17:00 | Wednesday 14:00 | Izbrana poglavja (63749B), Wednesday 14:00 | 2026-09-18 | 152 |

Reverting those moved lectures to their recorded original slots removes each
listed pair's overlap against the other lecture's current placement. The
records establish the moved lecture's old and requested new times; they are
not a complete placement history for its counterpart.

**No corresponding move record was found for the master's module clashes.**
IOI (allocation 201469), RZP (201633), NPMP (201532), and OBSS (201538) have
identical day/time/classroom values in the available snapshot and the public
timetable. No trade requests involving those four allocations, relevant admin
edit logs, or alternative saved placements of their realizations were found.
The saved notebook's post-generation edit cells also contain no documented
move of those four lectures.

### Why a later move can bypass generation rules

- `timetable/views.py:1363–1436`: individual trade approval checks teacher and
  room collisions, then saves the new placement. It does not enforce module
  links, legacy elective no-overlap rules, or student conflicts.
- `timetable/models/timetables.py:769–813`: matched-trade approval swaps
  placements directly without re-running solver constraints.
- `friprosveta/views.py:2163–2184` and `friprosveta/forms.py:33–36`: staff manual
  placement uses a basic model form and saves the placement without module
  validation or a dedicated placement-change log.

The integrated solver also applies module relationships only to realizations
modeled in that run. In a ready-only run, preserved allocations receive
teacher/group/student/room occupancy protection, but their module relations
are not included in that fixed-occupancy index. This is a scope gap; the
historical scope of the original generation is unknown. All 14 module lectures
are ready in the current snapshot.

The current implementation cannot produce the three conflicting master's
lecture pairs in a full run with these module definitions and durations.
Without the original run configuration/output or a complete change history,
the available evidence cannot distinguish earlier unlogged edits from changes
to the definitions, durations, scheduling scope, or deployed implementation.

`Allocation` and `StudyModule` have no creation/modification timestamps or full
history. The integrated web runner retains its latest command/output in cache
for only 12 hours (`friprosveta/solver_run_views.py:22–24,105–159`).

A later public-site check also found changes after the initial overlap audit,
including Digitalne strategije (63577) moving from Wednesday 11:00 to Thursday
11:00. The original audit counts are point-in-time results, not continuously
updated totals.

## Practical conclusion

The previous approach was **explicit curriculum/elective pair protection +
shared-student thresholds + limited exercise swaps**. Recovering that policy
requires ensuring the intended rules reach the actual generation engine,
refreshing the official/Erasmus elective pair protection for current subjects,
populating current realization memberships before generating cross-section
constraints, and checking the resulting allocations against those rules.

The read-only investigation script for this workspace session is
`/tmp/opencode/elective_rules_audit.py`. The focused enforcement check is
`/tmp/opencode/verify_module_enforcement.py`. Placement and trade provenance are
checked by `/tmp/opencode/allocation_provenance.py`, with `--lecture-moves` for
the recorded lecture-slot changes.
