from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.utils.translation import gettext as _

from friprosveta.services.student_redistribution import StudentRedistributor
from timetable.models import Timetable


class Command(BaseCommand):
    help = _(
        "Minimize student exercise overlaps by redistributing students or shared groups "
        "between already scheduled realizations. Dry-run by default; never moves allocations."
    )

    def add_arguments(self, parser):
        parser.add_argument("timetable_slug")
        parser.add_argument("--apply", action="store_true", help=_("Commit the proposed group changes."))
        parser.add_argument(
            "--time-limit", type=int, default=3,
            help=_("CP-SAT seconds per cohort/activity (default: 3)."),
        )
        parser.add_argument(
            "--max-extra-students", type=int, default=2,
            help=_("Additional students per realization above current attendance, subject to room capacity (default: 2)."),
        )
        parser.add_argument(
            "--passes", type=int, default=2,
            help=_("Repeat optimization after changes in other activities (default: 2)."),
        )
        parser.add_argument(
            "--details", action="store_true", help=_("List moved group/student database IDs."),
        )
        parser.add_argument(
            "--allow-new-clashes", action="store_true",
            help=_("Explicitly accept reported new clash pairs, including for students who already have other clashes."),
        )

    def handle(self, *args, **options):
        if options["time_limit"] < 1 or options["max_extra_students"] < 0 or options["passes"] < 1:
            raise CommandError(_("--time-limit and --passes must be positive; --max-extra-students nonnegative."))
        timetable = Timetable.objects.filter(slug=options["timetable_slug"]).first()
        if timetable is None:
            raise CommandError(_("Timetable not found: {}").format(options["timetable_slug"]))
        try:
            result = StudentRedistributor(
                timetable, time_limit=options["time_limit"],
                max_extra_students=options["max_extra_students"],
                allow_new_clashes=options["allow_new_clashes"],
                passes=options["passes"],
            ).run(apply=options["apply"])
        except ValueError as error:
            raise CommandError(str(error)) from error
        except DatabaseError as error:
            code = getattr(error.__cause__, "pgcode", None) or getattr(error.__cause__, "sqlstate", None)
            if code not in ("40001", "40P01"):
                raise
            raise CommandError(_("Timetable changed concurrently; rerun the preview and try again.")) from error
        self.stdout.write(_("{} {}: affected students {} -> {}; overlapping pairs {} -> {}; "
                          "student-overlap minutes {} -> {}.").format(
                               _("Applied") if options["apply"] else _("Preview"),
                              timetable.slug, result.before[0], result.after[0],
                              result.before[1], result.after[1], result.before[2], result.after[2],
                          ))
        self.stdout.write(_("Proposed group moves: {}; student moves: {}; "
                          "resolved students: {}; newly affected: {}; "
                           "cohort/activity pools improved: {}/{}; solver statuses: {}.").format(
                              len(result.group_moves), len(result.student_moves),
                              result.resolved_students, result.newly_affected_students,
                              result.pools_improved, result.pools_considered, dict(result.status_counts),
                          ))
        self.stdout.write('New student clash pairs: {}.'.format(len(result.new_clashes)))
        for row in result.new_clashes:
            self.stdout.write('Student record #{student}: allocations #{first} and #{second}, {minutes} overlap minutes.'.format(**row))
        if options["details"]:
            for gid, old_rid, new_rid in result.group_moves:
                self.stdout.write(_("group {}: realization {} -> {}").format(gid, old_rid, new_rid))
            for sid, old_gid, new_gid in result.student_moves:
                self.stdout.write(_("student {}: group {} -> {}").format(sid, old_gid, new_gid))
