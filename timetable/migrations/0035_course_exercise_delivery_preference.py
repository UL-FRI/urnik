import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("timetable", "0034_repair_preference_merge_and_physical_lectures"),
        ("friprosveta", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations = [migrations.CreateModel(
        name="CourseExerciseDeliveryPreference",
        fields=[
            ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("online_cycles", models.PositiveIntegerField(default=0)),
            ("announced_cycles", models.PositiveIntegerField(default=0)),
            ("updated_at", models.DateTimeField(auto_now=True)),
            ("assignment_confirmed", models.BooleanField(default=False)),
            ("assigned_at", models.DateTimeField(blank=True, null=True)),
            ("assignment_signature", models.CharField(blank=True, max_length=64)),
            ("assigned_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="course_delivery_assignments", to=settings.AUTH_USER_MODEL)),
            ("requested_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="course_delivery_requests", to=settings.AUTH_USER_MODEL)),
            ("online_realizations", models.ManyToManyField(blank=True, related_name="course_online_assignments", to="timetable.activityrealization")),
            ("subject", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="delivery_preferences", to="friprosveta.subject")),
            ("timetable", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="course_delivery_preferences", to="timetable.timetable")),
        ],
        options={"constraints": [models.UniqueConstraint(fields=("timetable", "subject"), name="course_exercise_delivery_unique")]},
    )]
