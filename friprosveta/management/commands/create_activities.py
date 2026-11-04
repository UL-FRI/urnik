from collections import defaultdict
from decimal import Decimal, InvalidOperation

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from friprosveta.models import Activity, LectureType, Subject, Teacher
from friprosveta.studis import Najave, Sifranti, Studij
from timetable.models import ActivitySet, Location, PreferenceSet, Timetable

STUDIS_ACTIVITY_TYPES = {1: 'P', 2: 'AV', 3: 'LV', 4: 'SEM', 7: 'P', 8: 'LV'}
HOUR_FIELDS = {'P': 'st_ur_predavanj', 'LV': 'st_ur_lab_vaj',
               'AV': 'st_ur_avd_vaj', 'SEM': 'st_ur_seminarja'}


def offering_id(value):
    return str(value).rsplit('-', 1)[-1].strip()


def activity_duration(kind, offering, *, separate_seminar=False):
    """Studis semester hours become whole weekly hours over fifteen weeks.

    Some LV announcements put all their hours in the seminar field. A null
    lab field must not discard those hours. A separately announced SEM keeps
    its own hours, rather than counting them again as labs or tutorials.
    """
    fields = [HOUR_FIELDS[kind]]
    if kind == 'LV' and not separate_seminar:
        fields.append('st_ur_seminarja')
    hours = Decimal(0)
    for name in fields:
        value = offering.get(name)
        if value is None:
            continue
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, ValueError) as error:
            raise ValueError(f'Invalid Studis hours: {name}={value!r}.') from error
        if not amount.is_finite() or amount < 0:
            raise ValueError(f'Invalid Studis hours: {name}={value!r}.')
        hours += amount
    if hours == 0:
        return None
    duration = hours / 15
    if duration != int(duration):
        raise ValueError(f'{hours} semester hours do not define a whole weekly duration over 15 weeks.')
    return int(duration)


class Command(BaseCommand):
    help = ('Import Studis activity definitions and activity teachers for a semester. '
            'Create missing activities; preserve existing realizations, allocations, groups and manual activities.')

    def add_arguments(self, parser):
        parser.add_argument('timetable_slug')
        parser.add_argument('year', type=int)
        parser.add_argument('semester_id', type=str)
        parser.add_argument('--force', action='store_true', help='Create the timetable if it does not exist.')
        parser.add_argument('--subject_code', help='Import only this subject code.')
        parser.add_argument('--location', default='Večna pot FRI')
        parser.add_argument('--details', action='store_true', help='Show matched offering IDs, announced types and Studis hour fields.')

    def get_semester(self, year, semester_id):
        matches = [semester for semester in Sifranti().get_semestri(year)
                   if str(semester['id']) == str(semester_id)]
        if len(matches) != 1:
            raise CommandError(f'No unique Studis semester {semester_id} for {year}.')
        return matches[0]

    @transaction.atomic
    def handle(self, *args, **options):
        slug = options['timetable_slug']
        timetable = Timetable.objects.filter(slug=slug).first()
        if timetable is None:
            if not options['force']:
                raise CommandError(f'Timetable {slug} does not exist.')
            activityset, _ = ActivitySet.objects.get_or_create(name=slug, defaults={'slug': slug})
            preferenceset, _ = PreferenceSet.objects.get_or_create(name=slug, defaults={'slug': slug})
            timetable = Timetable.objects.create(name=slug, slug=slug, activityset=activityset,
                                                 preferenceset=preferenceset)
        try:
            location = Location.objects.get(name=options['location'])
        except Location.DoesNotExist as error:
            raise CommandError(f'Location {options["location"]} does not exist.') from error
        semester = self.get_semester(options['year'], options['semester_id'])
        self.sync_activities_with_fri_najave(timetable, semester, options['year'], location,
                                           options['subject_code'], details=options['details'])

    @staticmethod
    def _hours_description(offerings):
        return '; '.join('{}: {}'.format(row.get('id'), ', '.join(
            f'{field}={row.get(field)!r}' for field in HOUR_FIELDS.values()
        )) for row in offerings)

    @transaction.atomic
    def sync_activities_with_fri_najave(self, timetable, semester, year, location, update_subject, *, details=False):
        offerings = Studij(year).get_izvajanja()
        announcements = Najave(year).get_predmeti_cikli()
        if not isinstance(offerings, list) or not isinstance(announcements, list):
            raise CommandError('Studis returned incomplete activity data.')
        by_offering = defaultdict(list)
        for offering in offerings:
            if str(offering['semester']) == str(semester['id']):
                by_offering[(str(offering['idpredmet']), offering_id(offering['id']))].append(offering)

        # An offering may occur more than once (e.g. different study programmes).
        # Aggregate its teachers, and resolve duration from matching rows only.
        pending = {}
        matched_subjects = set()
        for announcement in announcements:
            code = str(announcement['predmet_sifra'])
            if update_subject is not None and code != str(update_subject):
                continue
            key = (str(announcement['predmet_id']), offering_id(announcement['izvajanje_id']))
            matched = by_offering.get(key, [])
            if not matched:
                if update_subject is not None:
                    self.stdout.write(f'SKIPPED {code} offering {key[1]}: no matching offering in semester {semester["id"]}.')
                continue
            matched_subjects.add(code)
            local = [row for row in matched if not row.get('izvaja_partnerska_institucija')]
            if not local:
                self.stdout.write(f'SKIPPED {code} offering {key[1]}: managed by a partner institution.')
                continue
            teachers_by_kind = defaultdict(set)
            for teacher in announcement['izvajalci']:
                kind = STUDIS_ACTIVITY_TYPES.get(int(teacher['tip_izvajanja']['id']))
                if kind:
                    teachers_by_kind[kind].add(str(teacher['delavec_sifra']))
            announced_types = set(teachers_by_kind)
            # An activity's published hours also establish its type. Staffing
            # may not have been entered yet; that must not suppress the activity.
            hour_types = set()
            for kind, field in HOUR_FIELDS.items():
                for row in local:
                    try:
                        value = Decimal(str(row.get(field) or 0))
                        has_hours = not value.is_finite() or value != 0
                    except InvalidOperation:
                        has_hours = True  # Report the malformed field when resolving duration.
                    if has_hours:
                        hour_types.add(kind)
            separate_seminar = 'SEM' in announced_types
            if not separate_seminar and 'LV' in announced_types | hour_types:
                hour_types.discard('SEM')
            for kind in hour_types:
                teachers_by_kind.setdefault(kind, set())
            if details:
                self.stdout.write(f'SOURCE {code} offering {key[1]}: announced types {", ".join(sorted(announced_types)) or "none"}; '
                                  + self._hours_description(local))
            if not teachers_by_kind:
                self.stdout.write(f'SKIPPED {code} offering {key[1]}: no supported teaching types are announced.')
            for kind, codes in teachers_by_kind.items():
                item = pending.setdefault((code, kind), {'teachers': set(), 'sources': []})
                item['teachers'].update(codes)
                item['sources'].extend((row, separate_seminar) for row in local)

        created = updated = skipped = 0
        for (code, kind), item in sorted(pending.items()):
            subject = Subject.objects.filter(code=code).first()
            if subject is None:
                self.stdout.write(f'SKIPPED {code} {kind}: subject does not exist locally.')
                skipped += 1
                continue
            try:
                lecture_type = LectureType.objects.get(short_name=kind)
            except LectureType.DoesNotExist:
                self.stdout.write(f'SKIPPED {code} {kind}: local lecture type is missing.')
                skipped += 1
                continue
            activities = list(subject.activities.filter(lecture_type=lecture_type, activityset=timetable.activityset)
                              .exclude(manual_definition__isnull=False))
            new = not activities
            if new:
                try:
                    durations = {activity_duration(kind, row, separate_seminar=separate)
                                 for row, separate in item['sources']}
                    durations.discard(None)
                    if len(durations) != 1:
                        reason = ('missing/zero teaching hours' if not durations
                                  else f'conflicting weekly durations {sorted(durations)}')
                        raise ValueError(reason)
                except ValueError as error:
                    self.stdout.write(f'SKIPPED {code} {kind}: {error}. '
                                      + self._hours_description([row for row, _ in item['sources']]))
                    skipped += 1
                    continue
                activity = Activity.objects.create(
                    subject=subject, lecture_type=lecture_type, activityset=timetable.activityset,
                    duration=durations.pop(), name=f'{subject.name}({code})_{kind}',
                    short_name=f'{subject.short_name}_{kind}', type=kind,
                )
                activity.locations.add(location)
                activities = [activity]
                created += 1

            known = dict(Teacher.objects.filter(code__in=item['teachers']).values_list('code', 'pk'))
            teacher_ids = set(known.values())
            missing = item['teachers'] - known.keys()
            if missing:
                placeholders = Teacher.objects.filter(user__first_name__iexact='PROSTO',
                    user__last_name__iexact='PROSTO').order_by('pk')
                placeholder = placeholders.filter(code='000001').first() or placeholders.first()
                if placeholder is not None:
                    teacher_ids.add(placeholder.pk)
                    self.stdout.write(f'{code} {kind}: PROSTO ({placeholder.code}) represents missing teacher codes {", ".join(sorted(missing))}.')
                else:
                    self.stdout.write(f'{code} {kind}: missing local teacher codes {", ".join(sorted(missing))}; no PROSTO teacher is available.')
            for activity in activities:
                activity.name = f'{subject.name}({code})_{kind}'
                activity.short_name = f'{subject.short_name}_{kind}'
                activity.save(update_fields=['name', 'short_name'])
                activity.teachers.set(sorted(teacher_ids))
                if not new:
                    updated += 1
                self.stdout.write('{} {} {}: activity #{}; {} h/week; {} teacher(s).'.format(
                    'CREATED' if new else 'UPDATED', code, kind, activity.pk, activity.duration, len(teacher_ids)))

        if update_subject is not None and str(update_subject) not in matched_subjects:
            self.stdout.write(f'No matching activity announcement for {update_subject} in {year}, semester {semester["id"]}.')
        self.stdout.write(f'Activity import: {created} created; {updated} updated; {skipped} skipped activity type(s).')
