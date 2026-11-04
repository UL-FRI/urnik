import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("timetable", "0032_move_global_time_preferences_to_activities")]
    operations = [migrations.CreateModel(
        name="TeacherActivityDeliveryPreference",
        fields=[
            ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
            ("online_cycles", models.PositiveIntegerField(default=0)),
            ("activity", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="delivery_preferences", to="timetable.activity")),
            ("teacher", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="delivery_preferences", to="timetable.teacher")),
            ("timetable", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="teacher_delivery_preferences", to="timetable.timetable")),
        ],
        options={"constraints": [models.UniqueConstraint(
            fields=("timetable", "teacher", "activity"), name="teacher_activity_delivery_unique",
        )]},
    )]
