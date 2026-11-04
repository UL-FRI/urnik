from django.core.management.base import BaseCommand, CommandError

from friprosveta.models import Activity, Timetable
from timetable.models import Allocation, TimetableSet


class Command(BaseCommand):
    help = (
        "Create teacher-assigned realizations from imported Studis najave. "
        "Use announced instruction styles and cycle counts; assign student groups "
        "afterwards with Prepare groups. Existing realizations and manual activities are skipped."
    )

    def add_arguments(self, parser):
        parser.add_argument("timetable_slug")
        parser.add_argument("timetable_set_slug", help="Timetable set containing the imported najave.")
        parser.add_argument(
            "--force", action="store_true",
            help="Replace generated realizations and their allocations after validating each activity's najave.",
        )

    def handle(self, *args, **options):
        try:
            timetable = Timetable.objects.get(slug=options["timetable_slug"])
            timetable_set = TimetableSet.objects.get(slug=options["timetable_set_slug"])
        except (Timetable.DoesNotExist, TimetableSet.DoesNotExist) as error:
            raise CommandError(str(error)) from error
        if timetable.activityset_id is None:
            raise CommandError("The timetable has no activity set.")
        if not timetable_set.timetables.filter(pk=timetable.pk).exists():
            raise CommandError("The selected timetable set does not contain this timetable.")

        activities = Activity.objects.filter(activityset=timetable.activityset).select_related(
            "subject", "lecture_type", "manual_definition",
        ).order_by("subject__code", "type", "pk")
        if options["force"]:
            foreign_timetable_slugs = list(
                Allocation.objects.filter(
                    activityRealization__activity__in=activities.filter(manual_definition__isnull=True),
                ).exclude(timetable=timetable).order_by("timetable__slug")
                .values_list("timetable__slug", flat=True).distinct()
            )
            if foreign_timetable_slugs:
                raise CommandError(
                    "Refusing to recreate realizations because they have allocations "
                    "owned by other timetables: {}. Deleting a realization would "
                    "cascade-delete those allocations.".format(", ".join(foreign_timetable_slugs))
                )

        created_count = skipped_count = failed_count = 0
        for activity in activities:
            label = "{} {} (activity #{})".format(activity.subject.code, activity.type, activity.pk)
            if hasattr(activity, "manual_definition"):
                self.stdout.write("Skipped {}: operator-managed activity.".format(label))
                skipped_count += 1
                continue
            if not options["force"] and activity.realizations.exists():
                self.stdout.write("Skipped {}: realizations already exist.".format(label))
                skipped_count += 1
                continue
            try:
                created = activity.create_realizations_from_najave(timetable_set, force=options["force"])
            except ValueError as error:
                self.stderr.write("Failed {}: {}".format(label, error))
                failed_count += 1
                continue
            if not created:
                self.stdout.write("Skipped {}: no positive imported cycles or already created.".format(label))
                skipped_count += 1
            else:
                self.stdout.write("Created {} realization(s) for {} from najave.".format(len(created), label))
                created_count += len(created)
        self.stdout.write("Realizations: {} created; {} activities skipped; {} failed.".format(
            created_count, skipped_count, failed_count,
        ))
        if failed_count:
            raise CommandError(
                "Realization creation failed for {} activity/activities; see the errors above. "
                "Successful activities were retained; fix the source data and rerun.".format(failed_count)
            )
        if created_count:
            self.stdout.write("Next: run Prepare groups, then Fill groups to assign students.")
