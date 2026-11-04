from collections import defaultdict

from django.db import migrations


HOURS = ["{:02d}:00".format(hour) for hour in range(7, 22)]
DAYS = ("MON", "TUE", "WED", "THU", "FRI")


def preference_slots(rows):
    slots = {}
    for row in rows:
        if row["start"] not in HOURS or row["day"] not in DAYS or row["duration"] <= 0:
            continue
        start = HOURS.index(row["start"])
        for hour in HOURS[start:start + row["duration"]]:
            key = (row["day"], hour)
            if key not in slots or slots[key][0] != "CANT" or row["level"] == "CANT":
                slots[key] = (row["level"], row["weight"])
    return slots


def preference_intervals(slots):
    intervals = []
    for day in DAYS:
        previous, start, duration = None, HOURS[0], 0
        for index in range(len(HOURS) + 1):
            value = slots.get((day, HOURS[index])) if index < len(HOURS) else None
            if value != previous:
                if previous is not None:
                    intervals.append((day, start, duration, *previous))
                start = HOURS[index] if index < len(HOURS) else None
                previous, duration = value, 0
            duration += 1
    return intervals


def move_global_time_preferences(apps, schema_editor):
    """Move historical teacher grids to all their assigned activities.

    Merge by slot, preserving local choices and all global hard CANT blocks.
    Only retire source rows after every
    assigned activity in every timetable sharing that preference set is covered.
    Unassigned or malformed source rows are left intact rather than discarded.
    """
    alias = schema_editor.connection.alias
    Timetable = apps.get_model("timetable", "Timetable")
    Activity = apps.get_model("timetable", "Activity")
    Realization = apps.get_model("timetable", "ActivityRealization")
    GlobalPreference = apps.get_model("timetable", "TeacherTimePreference")
    ActivityPreference = apps.get_model("timetable", "TeacherActivityTimePreference")
    contexts = defaultdict(set)
    for preference_set_id, activity_set_id in Timetable.objects.using(alias).exclude(
        preferenceset_id=None,
    ).exclude(activityset_id=None).values_list("preferenceset_id", "activityset_id"):
        contexts[preference_set_id].add(activity_set_id)

    for preference_set_id, activity_set_ids in contexts.items():
        source = defaultdict(list)
        for row in GlobalPreference.objects.using(alias).filter(
            preferenceset_id=preference_set_id,
        ).order_by("pk").values("pk", "teacher_id", "day", "start", "duration", "level", "weight"):
            if row["start"] in HOURS and row["day"] in DAYS and row["duration"] > 0 and row["level"] in ("WANT", "HATE", "CANT"):
                source[row["teacher_id"]].append(row)
        if not source:
            continue

        assignments = defaultdict(set)
        for teacher_id, activity_id in Activity.teachers.through.objects.using(alias).filter(
            activity__activityset_id__in=activity_set_ids, teacher_id__in=source,
        ).values_list("teacher_id", "activity_id"):
            assignments[teacher_id].add(activity_id)
        for teacher_id, activity_id in Realization.teachers.through.objects.using(alias).filter(
            activityrealization__activity__activityset_id__in=activity_set_ids, teacher_id__in=source,
        ).values_list("teacher_id", "activityrealization__activity_id"):
            assignments[teacher_id].add(activity_id)
        existing = defaultdict(list)
        for row in ActivityPreference.objects.using(alias).filter(
            preferenceset_id=preference_set_id,
        ).order_by("pk").values("pk", "teacher_id", "activity_id", "day", "start", "duration", "level", "weight"):
            existing[(row["teacher_id"], row["activity_id"])].append(row)
        created = []
        retired_ids = []
        replaced_ids = []
        for teacher_id, activity_ids in assignments.items():
            global_slots = preference_slots(source[teacher_id])
            for activity_id in activity_ids:
                local_rows = existing[(teacher_id, activity_id)]
                local_slots = preference_slots(local_rows)
                merged = dict(local_slots)
                for slot, value in global_slots.items():
                    if slot not in merged or (value[0] == "CANT" and merged[slot][0] != "CANT"):
                        merged[slot] = value
                if merged == local_slots:
                    continue
                replaced_ids.extend(row["pk"] for row in local_rows)
                for day, start, duration, level, weight in preference_intervals(merged):
                    created.append(ActivityPreference(
                        preferenceset_id=preference_set_id, teacher_id=teacher_id, activity_id=activity_id,
                        day=day, start=start, duration=duration, level=level, weight=weight,
                    ))
            retired_ids.extend(row["pk"] for row in source[teacher_id])
        ActivityPreference.objects.using(alias).filter(pk__in=replaced_ids).delete()
        ActivityPreference.objects.using(alias).bulk_create(created, batch_size=1000)
        GlobalPreference.objects.using(alias).filter(pk__in=retired_ids).delete()


class Migration(migrations.Migration):
    dependencies = [("timetable", "0031_teacher_activity_time_preferences")]
    operations = [migrations.RunPython(move_global_time_preferences)]
