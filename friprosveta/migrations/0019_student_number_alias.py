import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("friprosveta", "0018_allow_multiple_manual_activities"),
    ]

    operations = [
        migrations.CreateModel(
            name="StudentNumberAlias",
            fields=[
                ("id", models.AutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("number", models.CharField(max_length=8, unique=True)),
                ("student", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                              related_name="number_aliases", to="friprosveta.student")),
            ],
        ),
    ]
