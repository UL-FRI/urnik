from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("friprosveta", "0017_cycle_reconciliation"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="manualactivity",
            name="unique_manual_activity_per_timetable_subject_type",
        ),
    ]
