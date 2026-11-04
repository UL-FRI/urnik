"""Preview or apply per-course exercise groups balanced across existing cycles."""

from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError

from friprosveta.services.exercise_balance_batch import ExerciseBalanceBatch
from friprosveta.services.exercise_balancing import BalanceBlocked, ExerciseGroupBalancer
from friprosveta.services.group_assignment_safety import TimetableOperationBusy, optional_tutoring_realizations
from timetable.models import Timetable


class Command(BaseCommand):
    help = "Balance LV/AV attendance for one course or the whole timetable, preserving shared memberships and allocation placements."

    def add_arguments(self, parser):
        parser.add_argument("timetable_slug")
        parser.add_argument("subject_code", nargs="?")
        parser.add_argument("--all-subjects", action="store_true", help="Balance all courses and fill remaining students up to actual capacity, without new clashes.")
        parser.add_argument('--details', action='store_true', help='Report each remaining student/activity and its placement blockers.')
        parser.add_argument("--type", choices=("LV", "AV"), help="Single-course default: LV. All-subjects default: both LV and AV.")
        parser.add_argument("--time-limit", type=int, default=10)
        parser.add_argument('--max-extra-students', type=int, default=2,
                            help='Allow at most this many extra students above nominal section capacity (default: 2; 0 is strict).')
        parser.add_argument('--best-effort', action='store_true',
                            help='Rebalance existing published cycles without requiring equal loads or matching Studis cycle counts.')
        parser.add_argument("--apply", action="store_true")
        parser.add_argument("--fingerprint", help="Fingerprint printed by a successful preview; required to apply.")
        parser.add_argument("--accept-clashes", action="store_true", help="Accept listed new student clashes.")

    def handle(self, *args, **options):
        timetable = Timetable.objects.filter(slug=options["timetable_slug"]).first()
        if timetable is None:
            raise CommandError("Timetable not found.")
        if optional_tutoring_realizations(timetable.own_allocations.values_list('activityRealization_id', flat=True)):
            self.stdout.write('Clash checks exclude explicitly approved exercise/tutoring overlaps.')
        if options["time_limit"] < 1:
            raise CommandError("--time-limit must be positive.")
        if options['max_extra_students'] < 0:
            raise CommandError('--max-extra-students must be nonnegative.')
        if options['all_subjects']:
            if options['subject_code'] or options['fingerprint'] or options['accept_clashes']:
                raise CommandError('--all-subjects uses fresh clash-free plans; use single-course mode for fingerprints or clash confirmation.')
            return self.balance_all(timetable, options)
        if not options['subject_code']:
            raise CommandError('Provide a subject code or --all-subjects.')
        balancer = ExerciseGroupBalancer(
            timetable, options["subject_code"], options["type"] or 'LV', time_limit=options["time_limit"],
            repair=options['best_effort'], max_extra_students=options['max_extra_students'],
        )
        try:
            if options["apply"]:
                if not options["fingerprint"]:
                    raise CommandError("Preview first and provide its --fingerprint to apply.")
                plan = balancer.apply(options["fingerprint"], accept_clashes=options["accept_clashes"])
            else:
                plan = balancer.preview()
        except (BalanceBlocked, TimetableOperationBusy) as error:
            raise CommandError(str(error)) from error
        self.stdout.write("{}: {} non-PAD students; {}; {} scheduled cycles.".format(
            "Applied" if options["apply"] else "Preview", plan.students,
            'best-effort published attendance' if options['best_effort'] else f'{plan.authorized_cycles} Studis cycles',
            plan.scheduled_cycles,
        ))
        if plan.error:
            self.stdout.write("BLOCKED: " + plan.error)
            return
        self.stdout.write("Cycle loads: {}. New student clashes: {}.".format(plan.loads, len(plan.new_clashes)))
        if options['best_effort']:
            self.stdout.write('Existing students moving sections: {}. Student-days before: {}; after: {}.'.format(
                plan.moved_students, plan.student_days_before, plan.student_days_after))
        if plan.capacity_overruns:
            self.stdout.write(f'Above nominal capacity: {plan.capacity_overruns}. Extra-student allowance: {options["max_extra_students"]}.')
        self.stdout.write('Exercise attendance removals without current non-PAD enrollment: {}.'.format(len(plan.removed_attendees)))
        for row in plan.removed_attendees:
            self.stdout.write('Student record #{student}: remove attendance from cycle #{realization}.'.format(**row))
        for clash in plan.new_clashes:
            self.stdout.write("Student record #{student}: cycle #{realization} overlaps allocation #{other_allocation} by {minutes} minutes.".format(**clash))
        if not options["apply"]:
            self.stdout.write("To apply, rerun with --apply --fingerprint={}{}".format(
                plan.fingerprint, " --accept-clashes" if plan.new_clashes else "",
            ))

    def balance_all(self, timetable, options):
        def report(row):
            prefix = '{} {} {}'.format(row['status'].upper(), row['subject'], row['type'])
            if row['removed_attendees']:
                self.stdout.write('{}: {} exercise attendance assignments removed without current non-PAD enrollment.'.format(
                    prefix, len(row['removed_attendees'])))
                if options['details']:
                    for removed in row['removed_attendees']:
                        self.stdout.write('  Student record #{student}: cycle #{realization}.'.format(**removed))
            if row['status'] in ('balanced', 'repaired', 'rebalanced', 'covered', 'partial'):
                self.stdout.write('{}: {} students; {} gaining exercises; loads {} -> {}.'.format(
                    prefix, row['students'], row['restored'], row['loads_before'], row['loads_after']))
                if row['missing_after']:
                    self.stdout.write('  {} still missing: {}'.format(row['missing_after'], row['coverage_reasons']))
                if row.get('balance_reason'):
                    self.stdout.write('  Full balancing still needs review: {}'.format(row['balance_reason']))
            elif row['status'] == 'unresolved':
                self.stdout.write('{}: {} missing exercise attendance. {}'.format(prefix, row['missing_after'], row['reason']))
                if row['missing_after']:
                    self.stdout.write('  Coverage blockers: {}'.format(row['coverage_reasons']))
                if row.get('availability_reason'):
                    self.stdout.write('  Existing unavailable attendance: {}'.format(row['availability_reason']))
                if row.get('rebalance_reason'):
                    self.stdout.write('  Best-effort balancing: {}'.format(row['rebalance_reason']))
            if row.get('capacity_overruns'):
                self.stdout.write('  Above nominal capacity: {}.'.format(row['capacity_overruns']))

        try:
            result = ExerciseBalanceBatch(timetable, time_limit=options['time_limit'],
                kinds=(options['type'],) if options['type'] else ('LV', 'AV'),
                max_extra_students=options['max_extra_students'],
            ).run(apply=options['apply'], on_result=report)
        except (ValueError, TimetableOperationBusy) as error:
            raise CommandError(str(error)) from error
        except DatabaseError as error:
            code = getattr(error.__cause__, 'pgcode', None) or getattr(error.__cause__, 'sqlstate', None)
            if code not in ('40001', '40P01'):
                raise
            raise CommandError('Timetable changed; rerun balancing. Previously completed courses are retained.') from error
        counts = {status: sum(row['status'] == status for row in result.activities)
                  for status in ('balanced', 'repaired', 'rebalanced', 'covered', 'partial', 'unchanged', 'unresolved')}
        self.stdout.write('{}: {} activities checked; {} balanced; {} coverage completed; {} partially filled; {} unchanged; {} unresolved; '
                          '{} students gaining {} exercise assignments; no new student clashes.'.format(
            'Applied' if options['apply'] else 'Preview (simulation rolled back)', len(result.activities),
            counts['balanced'], counts['covered'], counts['partial'], counts['unchanged'], counts['unresolved'],
            len(result.restored_students), result.restored_memberships))
        self.stdout.write('{} exercise assignments remain missing. Joint coverage solver: {}.'.format(
            result.remaining_memberships, result.completion_solver_status))
        self.stdout.write('Enrollment reconciliation: {} exercise attendance assignments removed; {} cases require review.'.format(
            sum(len(row['removed_attendees']) for row in result.activities), len(result.enrollment_skipped)))
        self.stdout.write('Existing unavailable attendance repaired in {} activities.'.format(counts['repaired']))
        self.stdout.write('Best-effort rebalanced {} activities; extra-student allowance: {} per section.'.format(
            counts['rebalanced'], options['max_extra_students']))
        for row in result.enrollment_skipped:
            self.stdout.write('Enrollment review: {}.'.format(row))
        if options['details']:
            courses = {row['activity']: row for row in result.activities}
            for item in result.remaining:
                course = courses[item['activity']]
                self.stdout.write('{} {} student record #{}: {}'.format(
                    course['subject'], course['type'], item['student'], '; '.join(item['reasons'])))
        if not options['apply']:
            self.stdout.write('Rerun with --all-subjects --apply to recompute and apply eligible courses.')
