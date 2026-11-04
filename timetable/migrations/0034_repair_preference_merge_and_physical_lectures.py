from importlib import import_module

from django.db import migrations
from django.db.models import Q


def repair_remaining_sources(apps, schema_editor):
    # Re-run the corrected merge for retained sources on already-upgraded sites.
    module = import_module("timetable.migrations.0032_move_global_time_preferences_to_activities")
    module.move_global_time_preferences(apps, schema_editor)
    apps.get_model("timetable", "TeacherActivityDeliveryPreference").objects.using(
        schema_editor.connection.alias,
    ).filter(~Q(activity__type__in=("LV", "AV", "LAB"))).update(online_cycles=0)


class Migration(migrations.Migration):
    dependencies = [
        ("timetable", "0033_teacher_activity_delivery_preference"),
    ]
    operations = [migrations.RunPython(repair_remaining_sources, migrations.RunPython.noop)]
