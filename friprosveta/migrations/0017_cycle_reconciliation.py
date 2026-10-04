import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("frinajave", "0003_cycle_source"),
        ("friprosveta", "0016_manualactivity_activity"),
        ("timetable", "0029_classroom_minimum_realization_size"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="CycleChangeProposal",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("operation", models.CharField(choices=[("add", "Add"), ("schedule", "Schedule existing"), ("retire", "Retire"), ("transfer", "Transfer"), ("shares", "Confirm shares")], max_length=12)),
                ("status", models.CharField(choices=[("PREVIEW", "Preview"), ("APPLIED", "Applied"), ("BLOCKED", "Blocked"), ("STALE", "Stale"), ("CANCELLED", "Cancelled")], default="PREVIEW", max_length=12)),
                ("parameters", models.JSONField(default=dict)),
                ("plan", models.JSONField(default=dict)),
                ("baseline", models.CharField(blank=True, max_length=64)),
                ("before", models.JSONField(default=dict)),
                ("after", models.JSONField(default=dict)),
                ("error", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("applied_at", models.DateTimeField(blank=True, null=True)),
                ("applied_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="applied_cycle_changes", to=settings.AUTH_USER_MODEL)),
                ("activity", models.ForeignKey(null=True, on_delete=django.db.models.deletion.SET_NULL, to="friprosveta.activity")),
                ("realization", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to="timetable.activityrealization")),
                ("requested_by", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL)),
                ("source_snapshot", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="frinajave.cyclesourcesnapshot")),
                ("subject", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="friprosveta.subject")),
                ("timetable", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="cycle_proposals", to="timetable.timetable")),
            ],
            options={"ordering": ("-created_at", "-pk")},
        ),
        migrations.CreateModel(
            name="CycleReconciliationSettings",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("year", models.PositiveSmallIntegerField()),
                ("semester", models.PositiveSmallIntegerField(choices=[(1, "Zimski"), (2, "Letni"), (3, "Celoletni"), (4, "Bločni")])),
                ("timetable", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="cycle_settings", to="timetable.timetable")),
                ("timetable_set", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="timetable.timetableset")),
            ],
        ),
        migrations.CreateModel(
            name="ExerciseCycleMetadata",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("instruction_type", models.PositiveSmallIntegerField()),
                ("shares", models.JSONField(default=dict)),
                ("realization", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="cycle_metadata", to="timetable.activityrealization")),
            ],
        ),
    ]
