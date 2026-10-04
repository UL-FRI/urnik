import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("frinajave", "0002_teachersubjectcycles_cycles_on_site"),
        ("timetable", "0029_classroom_minimum_realization_size"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [
        migrations.CreateModel(
            name="CycleSourceSnapshot",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("subject_code", models.CharField(max_length=16)),
                ("year", models.PositiveSmallIntegerField()),
                ("semester", models.PositiveSmallIntegerField()),
                ("revision", models.CharField(max_length=64)),
                ("entries", models.JSONField(default=list)),
                ("previous_entries", models.JSONField(default=list)),
                ("imported_at", models.DateTimeField(auto_now_add=True)),
                ("checked_at", models.DateTimeField(auto_now_add=True)),
                ("imported_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ("timetable_set", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="timetable.timetableset")),
            ],
            options={"ordering": ("-pk",)},
        ),
        migrations.AddField(
            model_name="teachersubjectcycles", name="source_snapshot",
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="cycle_entries", to="frinajave.cyclesourcesnapshot"),
        ),
        migrations.AddField(
            model_name="teachersubjectcycles", name="source_warning",
            field=models.TextField(blank=True),
        ),
    ]
