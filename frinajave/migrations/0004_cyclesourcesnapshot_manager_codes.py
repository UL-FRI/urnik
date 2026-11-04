from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("frinajave", "0003_cycle_source"),
    ]

    operations = [
        migrations.AddField(
            model_name="cyclesourcesnapshot",
            name="manager_codes",
            field=models.JSONField(default=list),
        ),
    ]
