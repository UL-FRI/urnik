"""Change PAD realization/group links without modifying group membership."""

from collections import Counter

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from friprosveta.services.pad_exercise_cleanup import PadExerciseCleanup
from timetable.models import Timetable


class Command(BaseCommand):
    help = (
        "Preview or remove PAD group links from LV/AV/LAB realizations and attach "
        "the course PAD group to P realizations; preserve group memberships."
    )

    def add_arguments(self, parser):
        parser.add_argument("timetable_slug")
        parser.add_argument("--subject", action="append", default=[], help="Limit to a course code; repeat as needed.")
        parser.add_argument("--apply", action="store_true", help="Commit the freshly computed plan atomically.")
        parser.add_argument('--accept-clashes', action='store_true', help='Compatibility option; PAD lecture overlaps are always allowed.')
        parser.add_argument("--details", action="store_true", help="Show course codes, realization and group IDs (no student IDs).")

    def handle(self, *args, **options):
        tt = Timetable.objects.filter(slug=options["timetable_slug"]).first()
        if tt is None:
            raise CommandError("Timetable not found: {}".format(options["timetable_slug"]))
        try:
            plan = PadExerciseCleanup(tt, subjects=options["subject"], accept_clashes=options['accept_clashes']).run(apply=options["apply"])
        except ValueError as error:
            raise CommandError(str(error)) from error
        except DatabaseError as error:
            code = getattr(error.__cause__, "pgcode", None) or getattr(error.__cause__, "sqlstate", None)
            if code not in ("40001", "40P01"):
                raise
            raise CommandError("Timetable changed concurrently; rerun the preview and try again.") from error
        self.stdout.write(
            "{} {}: {} course(s); {} PAD exercise link(s) to remove; "
                "{} lecture link(s) to add; {} course(s) skipped; {} warning(s).".format(
                "Applied" if options["apply"] else "Preview", tt.slug, plan.courses,
                len(plan.exercise_links), len(plan.lecture_links), len(plan.skipped), len(plan.warnings),
            )
        )
        self.stdout.write("Group memberships, sizes, allocation times and rooms remain unchanged.")
        self.stdout.write('PAD lectures remain visible despite overlaps or group unavailability; students choose which to attend.')
        for row in plan.new_clashes:
            self.stdout.write('Student record #{student}: allocations #{first} and #{second}, {minutes} overlap minutes.'.format(**row))
        for reason, count in sorted(Counter(reason for _code, reason in plan.skipped + plan.warnings).items()):
            self.stdout.write("  {}: {}".format(reason, count))
        if options["details"]:
            for rid, gid in plan.lecture_links:
                self.stdout.write("  lecture realization {}: add PAD group {}".format(rid, gid))
            for rid, gid in plan.exercise_links:
                self.stdout.write("  exercise realization {}: remove PAD group {}".format(rid, gid))
            for code, reason in plan.skipped:
                self.stdout.write("  course {}: {}".format(code, reason))
            for code, reason in plan.warnings:
                self.stdout.write("  course {} warning: {}".format(code, reason))
