from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.utils.translation import gettext as _

from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from timetable.models import Timetable


class Command(BaseCommand):
    help = _(
        "Attach positive-size exercise groups with no scheduled cycle to an existing "
        "realization; report remaining missing groups. Dry-run by default."
    )

    def add_arguments(self, parser):
        parser.add_argument("timetable_slug")
        parser.add_argument("--apply", action="store_true", help=_("Commit assignments atomically."))
        parser.add_argument("--time-limit", type=int, default=5, help=_("Solver seconds per activity."))
        parser.add_argument("--details", action="store_true", help=_("List each proposed/missing group."))
        parser.add_argument(
            "--same-cohort-only", action="store_true",
            help=_("Only attach to realizations already containing the same study/year (or empty realizations)."),
        )
        clashes = parser.add_mutually_exclusive_group()
        clashes.add_argument(
            "--only-clash-free", action="store_true",
            help=_("Only add clash-free assignments (the default)."),
        )
        clashes.add_argument('--accept-clashes', action='store_true', help='Explicitly accept reported new student clash pairs.')

    def handle(self, *args, **options):
        if options["time_limit"] < 1:
            raise CommandError(_("--time-limit must be positive."))
        timetable = Timetable.objects.filter(slug=options["timetable_slug"]).first()
        if timetable is None:
            raise CommandError(_("Timetable not found: {}").format(options["timetable_slug"]))
        try:
            result = LateExerciseGroupAssigner(
                timetable, time_limit=options["time_limit"],
                same_cohort_only=options["same_cohort_only"],
                only_clash_free=not options['accept_clashes'], accept_clashes=options['accept_clashes'],
            ).run(apply=options["apply"])
        except ValueError as error:
            raise CommandError(str(error)) from error
        except DatabaseError as error:
            code = getattr(error.__cause__, "pgcode", None) or getattr(error.__cause__, "sqlstate", None)
            if code not in ("40001", "40P01"):
                raise
            raise CommandError(_("Timetable changed concurrently; rerun the preview and try again.")) from error
        self.stdout.write(_("{} {}: missing exercise groups {} ({} with members); "
                          "proposed assignments {}; unplaced {}; "
                          "students gaining a scheduled exercise {}; "
                          "newly affected by clashes {}.").format(
                              _("Applied") if options["apply"] else _("Preview"), timetable.slug,
                              len(result.missing), result.missing_with_members,
                              len(result.placements), len(result.skipped),
                              result.restored_students, result.newly_affected_students,
                          ))
        self.stdout.write(_("Positive-size groups belonging to exercises with no allocated cycle: {}. "
                          "These require scheduling an allocation first.").format(
                              result.unscheduled_exercise_groups,
                          ))
        self.stdout.write(_("Unplaced PAD exercise groups excluded from assignment: {}.").format(
            result.excluded_pad_groups))
        self.stdout.write(_("Enrolled non-PAD students without any exercise group: {} "
                          "(student/activity memberships: {}). Fill/create groups first for these students.").format(
                              result.students_without_exercise_group,
                              result.missing_group_memberships,
                          ))
        self.stdout.write(_("Solver statuses: {}").format(dict(result.solver_statuses)))
        self.stdout.write(
            _("Coverage stage: {}; clash-refinement stage: {}; fell back to coverage: {}.").format(
                dict(result.coverage_statuses), dict(result.refinement_statuses),
                result.fallback_to_coverage,
            )
        )
        self.stdout.write(_("Occupied exercise groups needing size reconciliation: {}.").format(
            len(result.occupied_invalid_size_groups),
        ))
        self.stdout.write('Next, after placing any missing authorized cycles: '
                          'balance_exercise_groups {} --all-subjects (preview, then --apply). '
                          'This balances actual student attendance where whole-group assignment cannot.'.format(timetable.slug))
        self.stdout.write('New student clash pairs: {}.'.format(len(result.new_clashes)))
        for row in result.new_clashes:
            self.stdout.write('Student record #{student}: allocations #{first} and #{second}, {minutes} overlap minutes.'.format(**row))
        if options["details"]:
            for gid, rid, old_rid in result.placements:
                self.stdout.write(_("group {}: realization {} -> {}").format(gid, old_rid, rid))
            for aid, gid, reason in result.skipped:
                self.stdout.write(_("activity {}, group {}: {}").format(aid, gid, reason))
            for aid, gid, members, size in result.occupied_invalid_size_groups:
                if (aid, gid) not in result.missing:
                    self.stdout.write(
                        _("activity {}, group {}: {} members but declared size {}; no allocated cycle").format(
                            aid, gid, members, size,
                        )
                    )
