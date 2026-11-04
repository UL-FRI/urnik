"""Student-friendly retirement of surplus Studis exercise cycles."""

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.management.base import BaseCommand, CommandError

from friprosveta.services.automatic_cycle_retirement import AutomaticCycleRetirer
from timetable.models import Timetable


def report_retirement(stream, item, *, apply=False, details=False):
    stream.write('{} {}: retire cycle #{}; {} students change attendance; clash pairs {} -> {}; '
                 '10-hour student-days {} -> {}; daily span minutes {} -> {}.{}'.format(
        item['subject'], item['type'], item['realization'], item['students_moved'],
        item['student_metrics_before'][1], item['student_metrics_after'][1],
        item['student_days_before']['long_days'], item['student_days_after']['long_days'],
        item['student_days_before']['span_minutes'], item['student_days_after']['span_minutes'],
        ' Proposal #{}.'.format(item['proposal']) if apply else '',
    ))
    if details:
        stream.write('  {} group links; {} explicit follows; gap minutes {} -> {}; teaching days {} -> {}.'.format(
            item['groups'], item['follows'], item['student_days_before']['gap_minutes'],
            item['student_days_after']['gap_minutes'], item['student_days_before']['teaching_days'],
            item['student_days_after']['teaching_days'],
        ))
        history = item.get('archived_history', {})
        if item.get('redistributed_loads'):
            stream.write('  Individual course redistribution; actual destination loads: {}.'.format(item['redistributed_loads']))
        if any(history.values()):
            stream.write('  History preserved in cycle audit: {} trade requests; {} trade matches; {} student exchanges.'.format(
                history['trade_requests'], history['trade_matches'], history['student_exchanges'],
            ))


class Command(BaseCommand):
    help = 'Preview or apply student-friendly retirement of surplus Studis exercise cycles without losing coverage or adding clashes.'

    def add_arguments(self, parser):
        parser.add_argument('timetable_slug')
        parser.add_argument('--user', help='Optional active staff audit attribution; defaults to the system actor.')
        parser.add_argument('--subject', action='append', default=[])
        parser.add_argument('--realization', type=int, action='append', default=[],
                            help='Retire only these cycle IDs (repeatable); all entitlement and attendance checks still apply.')
        parser.add_argument('--type', dest='kinds', choices=('LV', 'AV', 'LAB'), action='append')
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--details', action='store_true')

    def handle(self, *args, **options):
        timetable = Timetable.objects.filter(slug=options['timetable_slug']).first()
        if timetable is None:
            raise CommandError('Timetable not found.')
        user = None
        if options['user']:
            User = get_user_model()
            user = User.objects.filter(**{User.USERNAME_FIELD: options['user']}).first()
            if user is None:
                raise CommandError('User not found.')
        apply = options['apply']
        report = lambda item: report_retirement(self.stdout, item, apply=apply, details=options['details'])
        try:
            result = AutomaticCycleRetirer(timetable, user, subjects=options['subject'],
                kinds=options['kinds'] or ('LV', 'AV', 'LAB'), realizations=options['realization']).run(
                    apply=apply, on_retirement=report if apply else None)
        except (ValueError, PermissionDenied) as error:
            raise CommandError(str(error)) from error
        if not apply:
            for item in result.retirements:
                report(item)
        for item in result.unresolved:
            self.stdout.write('UNRESOLVED {} {}: {}'.format(item['subject'], item['type'], item['reason']))
        self.stdout.write('{}: {} course(s) checked, {} cycle(s) retired, {} unresolved course/type(s).'.format(
            'Applied' if apply else 'Preview (simulation rolled back)', result.subjects_checked,
            len(result.retirements), len(result.unresolved),
        ))
