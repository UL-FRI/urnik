"""Place missing exercise cycles incrementally without regenerating allocations."""

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from friprosveta.services.automatic_cycle_placement import AutomaticCyclePlacer
from friprosveta.services.group_assignment_safety import TimetableOperationBusy
from timetable.models import Timetable


class Command(BaseCommand):
    help = ("Preview or apply solver-backed placement of missing Studis exercise cycles across subjects. "
            "Prepare student groups and refresh Studis first; existing placements are preserved.")

    def add_arguments(self, parser):
        parser.add_argument("timetable_slug")
        parser.add_argument("--user", help="Optional staff audit attribution; defaults to the non-login system actor.")
        parser.add_argument("--subject", action="append", default=[], help="Limit to a course code; repeat as needed.")
        parser.add_argument("--type", dest="kinds", choices=("LV", "AV", "LAB"), action="append",
                            help="Limit exercise types; repeat as needed. Default: LV, AV, LAB.")
        parser.add_argument("--apply", action="store_true", help="Commit each successful cycle; default is a rolled-back preview.")

    def handle(self, *args, **options):
        timetable = Timetable.objects.filter(slug=options["timetable_slug"]).first()
        if timetable is None:
            raise CommandError("Timetable not found.")
        user = None
        if options["user"]:
            User = get_user_model()
            user = User.objects.filter(**{User.USERNAME_FIELD: options["user"]}).first()
            if user is None:
                raise CommandError("User not found.")
        apply = options["apply"]

        def report(placement):
            cycle = ("#{}".format(placement["realization"]) if apply else
                     "#{}".format(placement["existing_realization"]) if placement["existing_realization"] else "new")
            self.stdout.write("{} {}: {} cycle {} at {} {} in {} ({} groups){}".format(
                placement["subject"], placement["type"], placement["operation"], cycle,
                placement["day"], placement["start"], placement["room"], placement["groups"],
                "; proposal #{}".format(placement["proposal"]) if apply else "",
            ))

        try:
            result = AutomaticCyclePlacer(timetable, user, subjects=options["subject"],
                                           kinds=options["kinds"] or ("LV", "AV", "LAB")).run(
                apply=apply, on_placement=report if apply else None,
            )
        except (ValueError, PermissionDenied, TimetableOperationBusy) as error:
            raise CommandError(str(error)) from error
        except DatabaseError as error:
            code = getattr(error.__cause__, "pgcode", None) or getattr(error.__cause__, "sqlstate", None)
            if code not in ("40001", "40P01"):
                raise
            raise CommandError("Concurrent changes interrupted placement; rerun the command. Earlier applied cycles remain recorded.") from error
        if not apply:
            for placement in result.placements:
                report(placement)
        for item in result.unresolved:
            activity = 'activity #{}'.format(item['activity']) if item['activity'] is not None else 'missing activity'
            self.stdout.write("UNRESOLVED {} {} ({}): {}".format(
                item["subject"], item["type"], activity, item["reason"],
            ))
        self.stdout.write("{}: {} course(s) checked, {} cycle(s) placed, {} unresolved activity(s).".format(
            "Applied" if apply else "Preview (simulation rolled back)", result.subjects_checked,
            len(result.placements), len(result.unresolved),
        ))
