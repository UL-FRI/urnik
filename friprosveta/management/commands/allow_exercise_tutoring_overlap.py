"""Mark explicitly approved tutoring cycles as optional for exercise attendance."""

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from friprosveta.services.group_assignment_safety import OPTIONAL_EXERCISE_TUTORING_TAG, locked_timetable
from timetable.models import ActivityRealization, Allocation, Tag, Timetable


class Command(BaseCommand):
    help = 'Allow required exercises to overlap selected optional tutoring cycles. Preview by default.'

    def add_arguments(self, parser):
        parser.add_argument('timetable_slug')
        parser.add_argument('realizations', type=int, nargs='+')
        parser.add_argument('--apply', action='store_true')
        parser.add_argument('--remove', action='store_true', help='Restore normal clash protection for these tutoring cycles.')

    def handle(self, *args, **options):
        timetable = Timetable.objects.filter(slug=options['timetable_slug']).first()
        if timetable is None:
            raise CommandError('Timetable not found.')
        selected = set(options['realizations'])
        with locked_timetable(timetable):
            cycles = ActivityRealization.objects.filter(pk__in=selected, allocations__timetable=timetable).filter(
                Q(activity__type__istartswith='TUT') | Q(activity__name__icontains='tutor')
                | Q(activity__short_name__icontains='TUT')).distinct()
            if set(cycles.values_list('pk', flat=True)) != selected:
                raise CommandError('Every selected realization must be published tutoring in this timetable.')
            if Allocation.objects.filter(activityRealization_id__in=selected).exclude(timetable=timetable).exists():
                raise CommandError('A selected tutoring realization is shared with another timetable.')
            if options['remove']:
                for tag in Tag.objects.filter(name=OPTIONAL_EXERCISE_TUTORING_TAG):
                    tag.activity_realizations.remove(*selected)
            else:
                tag = Tag.objects.filter(name=OPTIONAL_EXERCISE_TUTORING_TAG).order_by('pk').first()
                if tag is None:
                    tag = Tag.objects.create(name=OPTIONAL_EXERCISE_TUTORING_TAG,
                        description='Explicitly approved optional tutoring: required exercises may overlap; lecture, room and teacher rules still apply.')
                tag.activity_realizations.add(*selected)
            if not options['apply']:
                transaction.set_rollback(True)
        self.stdout.write('{}: exercise/tutoring overlap {} for cycles {}.'.format(
            'Applied' if options['apply'] else 'Preview (rolled back)',
            'disabled' if options['remove'] else 'allowed', ', '.join(map(str, sorted(selected)))))
