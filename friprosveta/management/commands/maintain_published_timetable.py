"""Run published-timetable maintenance in attendance-aware dependency order."""

from io import StringIO

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from friprosveta.services.automatic_cycle_placement import AutomaticCyclePlacer
from friprosveta.services.automatic_cycle_retirement import AutomaticCycleRetirer
from friprosveta.management.commands.retire_surplus_cycles import report_retirement
from timetable.models import Timetable


STEPS = (
    ('reconcile_pad_exercises', {}),
    ('prepare_lecture_memberships', {}),
    ('prepare_late_exercise_groups', {}),
    ('assign_late_exercise_groups', {'only_clash_free': True}),
    ('place_missing_cycles', {}),
    ('assign_late_exercise_groups', {'only_clash_free': True}),
    ('balance_exercise_groups', {'all_subjects': True}),
    ('retire_surplus_cycles', {}),
    ('redistribute_students', {}),
    # Redistribution can free safe lecture/exercise choices for students left
    # unassigned earlier. Approved optional tutoring does not block exercises.
    ('prepare_lecture_memberships', {}),
    ('balance_exercise_groups', {'all_subjects': True}),
    ('retire_surplus_cycles', {}),
)


class Command(BaseCommand):
    help = 'Preview or apply published maintenance. PAD lectures and explicitly approved exercise/tutoring overlaps are allowed; other student clashes are protected.'

    def add_arguments(self, parser):
        parser.add_argument('timetable_slug')
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--details', action='store_true')
        parser.add_argument('--max-extra-students', type=int, default=2,
                            help='Extra students allowed per section during balancing/completion (default: 2; 0 is strict).')

    def handle(self, *args, **options):
        if options['max_extra_students'] < 0:
            raise CommandError('--max-extra-students must be nonnegative.')
        tt = Timetable.objects.filter(slug=options['timetable_slug']).first()
        if tt is None:
            raise CommandError('Timetable not found.')
        self.stdout.write('Applied stages commit independently.' if options['apply'] else
                          'Preview: simulating the full sequence; all writes will be rolled back.')
        if options['apply']:
            self.run_steps(tt, options)
        else:
            with transaction.atomic():
                self.run_steps(tt, options)
                transaction.set_rollback(True)
        self.stdout.write('Maintenance finished. PAD lecture overlaps and explicitly approved exercise/tutoring overlaps are allowed; review the remaining unresolved cases.')

    def run_steps(self, tt, options):
        for index, (command, flags) in enumerate(STEPS, 1):
            self.stdout.write(f'\n{index}. {command}')
            output = StringIO()
            try:
                if command == 'place_missing_cycles' and not options['apply']:
                    result = AutomaticCyclePlacer(tt).run(simulate=True)
                    output.write(f'Simulated {len(result.placements)} new cycle placements.\n')
                    for row in result.placements:
                        output.write('{subject} {type}: {day} {start}, {room}.\n'.format(**row))
                    for row in result.unresolved:
                        output.write('UNRESOLVED {subject} {type}: {reason}\n'.format(**row))
                elif command == 'retire_surplus_cycles' and not options['apply']:
                    result = AutomaticCycleRetirer(tt).run(simulate=True)
                    output.write(f'Simulated {len(result.retirements)} surplus cycle retirements.\n')
                    for row in result.retirements:
                        report_retirement(self.stdout, row, details=options['details'])
                    for row in result.unresolved:
                        output.write('UNRESOLVED {subject} {type}: {reason}\n'.format(**row))
                else:
                    capacity_options = ({'max_extra_students': options['max_extra_students']}
                                        if command == 'balance_exercise_groups' else {})
                    call_command(command, tt.slug, apply=True, stdout=output, stderr=output,
                                 **flags, **capacity_options,
                                 **({'details': options['details']} if command != 'place_missing_cycles' else {}))
            except (CommandError, ValueError) as error:
                # Individual commands already own their transaction boundaries.
                # A blocked stage does not suppress independent later repairs.
                output.write(f'BLOCKED: {error}\n')
            text = output.getvalue()
            self.stdout.write(text if options['apply'] else text.replace('Applied', 'Simulated'))
