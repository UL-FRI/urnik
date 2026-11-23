from argparse import BooleanOptionalAction
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from friprosveta.services.timetable_export import export_timetable
from timetable.models import Timetable


class Command(BaseCommand):
    help = ('Export a timetable (allocations, groups, activities, rooms) and every constraint the solver reads '
            '(najave preferences, solver setup and other preferences) as CSV files, with CONSTRAINTS.md describing '
            'the rules. Students and teachers are pseudonymized by default.')

    def add_arguments(self, parser):
        parser.add_argument('timetable_slug')
        parser.add_argument('--output', required=True, type=Path, help='New output directory; its parent must exist.')
        parser.add_argument('--anonymize', action=BooleanOptionalAction, default=True,
            help='Replace student and teacher identities with random IDs (default). --no-anonymize adds '
                 'names, student numbers, teacher codes, e-mail addresses and teacher comments.')

    def handle(self, *args, **options):
        try:
            count = export_timetable(options['timetable_slug'], options['output'], anonymize=options['anonymize'])
        except Timetable.DoesNotExist as error:
            raise CommandError('Timetable not found.') from error
        except (ValueError, OSError) as error:
            raise CommandError(str(error)) from error
        self.stdout.write(self.style.SUCCESS(f'Exported {count} CSV files.'))
        if not options['anonymize']:
            self.stdout.write(self.style.WARNING('This export contains personal data.'))
