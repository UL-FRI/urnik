"""Add missing lecture memberships from current Studis enrollment."""

from collections import Counter

from django.core.management.base import BaseCommand, CommandError

from friprosveta.services.lecture_memberships import LectureMembershipPreparer
from timetable.models import Timetable


class Command(BaseCommand):
    help = 'Complete lecture memberships, including PAD, without changing existing attendance or allocations.'

    def add_arguments(self, parser):
        parser.add_argument('timetable_slug')
        parser.add_argument('--subject', action='append', default=[])
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--details', action='store_true')
        parser.add_argument('--accept-clashes', action='store_true', help='Explicitly accept new regular-student lecture clashes. PAD lecture overlaps are always allowed.')

    def handle(self, *args, **options):
        tt = Timetable.objects.filter(slug=options['timetable_slug']).first()
        if tt is None:
            raise CommandError('Timetable not found.')
        try:
            plan = LectureMembershipPreparer(tt, subjects=options['subject'],
                accept_clashes=options['accept_clashes']).run(apply=options['apply'])
        except ValueError as error:
            raise CommandError(str(error)) from error
        self.stdout.write('{}: {} lecture memberships; {} student/course lecture attendances restored; '
                          '{} remaining; {} new student clash pairs.'.format(
            'Applied' if options['apply'] else 'Preview', len(plan.additions), len(plan.restored),
            len(plan.remaining), len(plan.new_clashes)))
        self.stdout.write('Lecture enrollment takes priority over capacity. Existing memberships, follows and allocations are preserved.')
        self.stdout.write('PAD lecture enrollment also takes priority over overlaps and group unavailability; overlaps are reported below.')
        for reason, count in sorted(Counter(row['reason'] for row in plan.remaining).items()):
            self.stdout.write(f'  {count}: {reason}')
        for row in plan.new_clashes:
            self.stdout.write('  Student record #{student}: allocations #{first} and #{second} overlap.'.format(**row))
        if options['details']:
            for row in plan.additions:
                self.stdout.write('  {subject}: student record #{student} joins lecture group #{group}.'.format(**row))
            for row in plan.remaining:
                self.stdout.write('  {subject}: student record #{student}: {reason}'.format(**row))
