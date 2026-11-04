from django.core.management.base import BaseCommand, CommandError
from django.db import DatabaseError
from django.utils.translation import gettext as _

from friprosveta.services.late_group_preparation import LateExerciseGroupPreparer
from timetable.models import Timetable


class Command(BaseCommand):
    help = _('Prepare only missing late-enrollment exercise groups and memberships. Read-only preview by default.')

    def add_arguments(self, parser):
        parser.add_argument('timetable_slug')
        parser.add_argument('--apply', action='store_true', help=_('Commit the freshly computed additions atomically.'))
        parser.add_argument('--subject', action='append', default=[], help=_('Limit to a course code; repeat for several courses.'))
        parser.add_argument('--lv-size', type=int, default=15, help=_('Maximum size of a newly created LV group (default 15).'))
        parser.add_argument('--av-size', type=int, default=30, help=_('Maximum size of a newly created AV group (default 30).'))
        parser.add_argument('--lab-size', type=int, default=15, help=_('Maximum size of a newly created LAB group (default 15).'))
        parser.add_argument('--details', action='store_true', help=_('List group names, student database IDs and unresolved cases.'))

    def handle(self, *args, **options):
        timetable = Timetable.objects.filter(slug=options['timetable_slug']).first()
        if timetable is None:
            raise CommandError(_('Timetable not found: {}.').format(options['timetable_slug']))
        try:
            result = LateExerciseGroupPreparer(
                timetable, subjects=options['subject'],
                sizes={'LV': options['lv_size'], 'AV': options['av_size'], 'LAB': options['lab_size']},
            ).run(apply=options['apply'])
        except ValueError as error:
            raise CommandError(str(error)) from error
        except DatabaseError as error:
            code = getattr(error.__cause__, 'pgcode', None) or getattr(error.__cause__, 'sqlstate', None)
            if code not in ('40001', '40P01'):
                raise
            raise CommandError(_('Enrollment/group data changed concurrently; rerun the preview and try again.')) from error
        self.stdout.write(_('{} {}: {} missing student/activity memberships; {} new groups; '
                          '{} memberships added to existing unplaced groups; {} memberships prepared; '
                          '{} unresolved memberships.').format(
                              _('Applied') if options['apply'] else _('Preview'), timetable.slug,
                              result.missing_memberships, len(result.new_groups),
                              sum(len(item.students) for item in result.additions),
                              result.prepared_memberships, len(result.skipped),
                          ))
        self.stdout.write(_('Lecture parent groups gained {} memberships; {} parent group sizes reconciled.').format(
            sum(len(item.students) for item in result.parent_additions), len(result.parent_sizes)))
        self.stdout.write(_('Existing placements were preserved. '
                          'New/prepared exercise groups still require assign_late_exercise_groups or a new scheduled cycle.'))
        if result.warnings:
            self.stdout.write(_('Existing group issues needing review: {}. Use --details for reasons.').format(
                len(result.warnings)))
        if result.unscheduled_activities:
            self.stdout.write(_('Prepared groups on activities with no scheduled cycle: {}.').format(
                ', '.join(map(str, result.unscheduled_activities))))
        if options['details']:
            for group in result.new_groups:
                self.stdout.write(_('{}: course {}, activity {}, capacity {}, students {}{}.').format(
                    group.short_name, group.subject_code, group.activity_id, group.size,
                    ', '.join(map(str, group.students)),
                    _(', group ID {}').format(group.group_id) if group.group_id else '',
                ))
            for addition in result.additions:
                self.stdout.write(_('Existing unplaced group {}: add students {}.').format(
                    addition.group_id, ', '.join(map(str, addition.students))))
            for addition in result.parent_additions:
                self.stdout.write(_('Lecture parent group {}: add students {}; size {}.').format(
                    addition.group_id, ', '.join(map(str, addition.students)),
                    result.parent_sizes[addition.group_id]))
            for item in result.skipped:
                self.stdout.write(_('Activity {}, student {}: {}.').format(item['activity'], item['student'], item['reason']))
            for item in result.warnings:
                student = ' student #{}'.format(item['student']) if 'student' in item else ''
                self.stdout.write(_('Activity {}, group {}{}: {}.').format(item['activity'], item['group'], student, item['reason']))
