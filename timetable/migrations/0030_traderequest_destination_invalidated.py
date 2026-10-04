from django.db import migrations, models


def flag_unverifiable_destinations(apps, schema_editor):
    # SET_NULL erased both room references on historical deletion, regardless of
    # which day/time/duration criteria survived. We cannot distinguish these
    # records from intentionally room-agnostic requests, so require a new request
    # for every ambiguous active flexible destination. Keep the other snapshots.
    TradeRequest = apps.get_model("timetable", "TradeRequest")
    TradeRequest.objects.using(schema_editor.connection.alias).filter(
        status__in=("OPEN", "MATCHED", "PENDING_APPROVAL"),
        desired_allocation__isnull=True,
        desired_classroom__isnull=True,
        original_desired_classroom__isnull=True,
    ).update(destination_invalidated=True)


class Migration(migrations.Migration):
    dependencies = [("timetable", "0029_classroom_minimum_realization_size")]

    operations = [
        migrations.AddField(
            model_name="traderequest",
            name="destination_invalidated",
            field=models.BooleanField(
                default=False,
                editable=False,
                help_text="The requested destination cannot be verified and must be reconfirmed in a new request.",
            ),
        ),
        migrations.RunPython(flag_unverifiable_destinations, migrations.RunPython.noop),
    ]
