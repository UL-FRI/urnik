import django.core.validators
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("timetable", "0035_course_exercise_delivery_preference")]

    operations = [
        migrations.AlterField(
            model_name="timetable",
            name="min_physical_cycle_percentage",
            field=models.PositiveSmallIntegerField(
                default=100,
                help_text="On-site percentage used to calculate a course's remote exercise-cycle allowance.",
                validators=[django.core.validators.MaxValueValidator(100)],
            ),
        ),
    ]
