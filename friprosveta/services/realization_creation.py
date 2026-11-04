"""Create initial teacher-assigned realizations from imported Studis credits."""

from collections import defaultdict
from decimal import Decimal

from django.db import transaction

from frinajave.models import ACTIVITY_TEACHERS_SIZE, INSTRUCTION_STYLE, TeacherSubjectCycles
from friprosveta.models import ActivityRealization, ExerciseCycleMetadata, ManualActivity, Teacher
from timetable.models import Activity as BaseActivity, TimetableSet

from .cycle_rounding import rounded_teaching_credits, teaching_units


@transaction.atomic
def create_realizations_from_najave(activity, timetable_set=None, force=False):
    """Return new realizations, leaving existing work intact on skips or errors.

    Groups and allocations are deliberately handled by later preparation steps.
    Validate the complete teaching plan before replacing any realizations.
    """
    if timetable_set is None:
        candidates = list(TimetableSet.objects.filter(
            timetables__activityset=activity.activityset,
        ).distinct())
        if len(candidates) != 1:
            raise ValueError("Pass an explicit timetable set; this activity has no unique timetable set.")
        timetable_set = candidates[0]
    timetable_set = TimetableSet.objects.select_for_update().get(pk=timetable_set.pk)
    if not timetable_set.timetables.filter(activityset=activity.activityset).exists():
        raise ValueError("The timetable set does not contain this activity's timetable.")
    BaseActivity.objects.select_for_update().get(pk=activity.pk)
    if ManualActivity.objects.filter(activity=activity).exists():
        return []
    if not force and activity.realizations.exists():
        return []

    rows = list(TeacherSubjectCycles.objects.filter(
        timetable_set=timetable_set, subject_code=activity.subject.code,
        lecture_type=activity.lecture_type_id, cycles__gt=0,
    ).order_by("pk"))
    if not rows:
        return []

    styles = dict(INSTRUCTION_STYLE)
    unknown_styles = {row.instruction_type for row in rows if (row.instruction_type or 1) not in styles}
    if unknown_styles:
        raise ValueError("Unknown instruction style(s): {}.".format(
            ", ".join(str(style) for style in sorted(unknown_styles)),
        ))
    codes = {row.teacher_code for row in rows}
    teachers = {teacher.code: teacher for teacher in Teacher.objects.filter(code__in=codes)}
    missing = codes - teachers.keys()
    if missing:
        raise ValueError("Unknown local teacher code(s): {}. Sync teachers before creating realizations.".format(
            ", ".join(sorted(missing)),
        ))

    amounts = defaultdict(lambda: defaultdict(Decimal))
    for row in rows:
        amounts[row.instruction_type or 1][teachers[row.teacher_code].pk] += row.cycles
    quota = {}
    for style, credits in amounts.items():
        for teacher_id, amount in rounded_teaching_credits(
            credits, credits_per_cycle=2 if style == 2 else 1,
        ).items():
            quota[(teacher_id, style)] = amount
    units = teaching_units(activity.type, quota)

    if force:
        activity.realizations.all().delete()
    created = []
    for unit in units:
        intended_size = ACTIVITY_TEACHERS_SIZE[(activity.type, styles[unit["style"]])][1]
        realization = ActivityRealization.objects.create(activity=activity, intended_size=intended_size)
        realization.teachers.add(*unit["shares"])
        ExerciseCycleMetadata.objects.create(
            realization=realization, instruction_type=unit["style"], shares=unit["shares"],
        )
        created.append(realization)
    activity.teachers.add(*(teacher.pk for teacher in teachers.values()))
    return created
