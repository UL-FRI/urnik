import django.core.validators
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("timetable", "0030_traderequest_destination_invalidated")]

    operations = [
        migrations.CreateModel(
            name="TeacherActivityTimePreference",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("level", models.CharField(choices=[("WANT", "Want"), ("HATE", "Hate"), ("CANT", "Unable")], max_length=4)),
                ("weight", models.FloatField(default=1.0, validators=[django.core.validators.MinValueValidator(0)])),
                ("day", models.CharField(choices=[("MON", "ponedeljek"), ("TUE", "torek"), ("WED", "sreda"), ("THU", "četrtek"), ("FRI", "petek")], max_length=3)),
                ("start", models.CharField(choices=[(f"{hour:02d}:00", f"{hour:02d}:00") for hour in range(7, 22)], max_length=5)),
                ("duration", models.PositiveSmallIntegerField(default=1, validators=[django.core.validators.MinValueValidator(1)])),
                ("activity", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="teacher_time_preferences", to="timetable.activity")),
                ("preferenceset", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="teacher_activity_time_preferences", to="timetable.preferenceset")),
                ("teacher", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="activity_time_preferences", to="timetable.teacher")),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("preferenceset", "teacher", "activity", "day", "start"), name="teacher_activity_time_unique"),
                    models.CheckConstraint(condition=models.Q(duration__gte=1), name="teacher_activity_time_duration"),
                ],
            },
        ),
    ]
