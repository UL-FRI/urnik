from copy import deepcopy
from io import StringIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.test import TestCase

from friprosveta.models import Activity, LectureType, Subject
from timetable.models import ActivityRealization, ActivitySet, Allocation, Classroom, Location, Teacher, Timetable


class CreateActivitiesTests(TestCase):
    def setUp(self):
        self.location = Location.objects.create(name='Večna pot FRI')
        self.timetable = Timetable.objects.create(slug='activity-import', name='Activity import',
            activityset=ActivitySet.objects.create(slug='activity-import', name='Activities'))
        self.subject = Subject.objects.create(code='63575', name='Arhitekture informacijskih sistemov', short_name='AIS')
        # IDs deliberately differ from Studis IDs and historical database IDs.
        self.types = {kind: LectureType.objects.create(pk=100 + index, short_name=kind, name=kind, duration=2)
                      for index, kind in enumerate(('P', 'LV', 'AV', 'SEM'))}
        self.teacher = Teacher.objects.create(code='TEACHER1', user=User.objects.create_user('activity-teacher'))
        self.prosto = Teacher.objects.create(code='000001', user=User.objects.create_user(
            'activity-prosto', first_name='PROSTO', last_name='PROSTO'))
        self.lecture = Activity.objects.create(activityset=self.timetable.activityset, subject=self.subject,
            lecture_type=self.types['P'], type='P', name='Existing lecture', short_name='P', duration=3)
        self.cycle = ActivityRealization.objects.create(activity=self.lecture)
        self.cycle.teachers.add(self.teacher)
        room = Classroom.objects.create(name='P03', short_name='P03', capacity=60, location=self.location)
        self.allocation = Allocation.objects.create(timetable=self.timetable, activityRealization=self.cycle,
                                                   classroom=room, day='WED', start='11:00')
        self.offerings = [{
            'id': '2026-82679', 'idpredmet': 123, 'sifra_predmeta': '63575', 'semester': '1',
            'izvaja_partnerska_institucija': False, 'st_ur_predavanj': 45,
            'st_ur_lab_vaj': None, 'st_ur_avd_vaj': None, 'st_ur_seminarja': 30,
        }]
        self.announcements = [{
            'predmet_sifra': '63575', 'predmet_id': '123', 'izvajanje_id': 82679,
            'izvajalci': [self.entry('1', self.teacher.code), self.entry('3', 'YYYYYY')],
        }]

    @staticmethod
    def entry(kind, code):
        return {'tip_izvajanja': {'id': kind}, 'delavec_sifra': code, 'cikli_stevilo': '1'}

    def run_import(self, *options):
        output = StringIO()
        with patch('friprosveta.management.commands.create_activities.Studij') as studij, \
                patch('friprosveta.management.commands.create_activities.Najave') as najave, \
                patch('friprosveta.management.commands.create_activities.Sifranti') as sifranti:
            studij.return_value.get_izvajanja.return_value = self.offerings
            najave.return_value.get_predmeti_cikli.return_value = self.announcements
            sifranti.return_value.get_semestri.return_value = [{'id': '1'}]
            call_command('create_activities', self.timetable.slug, '2026', '1',
                         '--subject_code=63575', *options, stdout=output)
        return output.getvalue()

    def test_null_lab_hours_use_seminar_hours_and_prosto_without_changing_published_lecture(self):
        before = list(Allocation.objects.values())
        output = self.run_import('--details')
        lab = Activity.objects.get(subject=self.subject, type='LV')
        self.assertEqual(lab.duration, 2)
        self.assertEqual(list(lab.teachers.all()), [self.prosto])
        self.assertEqual(list(lab.locations.all()), [self.location])
        self.assertIn('CREATED 63575 LV', output)
        self.assertIn('st_ur_lab_vaj=None', output)
        self.assertIn('st_ur_seminarja=30', output)
        self.assertIn('PROSTO (000001)', output)
        self.assertNotIn("<class 'str'>", output)
        self.assertEqual(list(Allocation.objects.values()), before)
        self.assertEqual(list(self.cycle.teachers.all()), [self.teacher])
        self.assertEqual(ActivityRealization.objects.count(), 1)
        self.assertFalse(lab.realizations.exists())

    def test_uses_the_matched_offering_not_the_first_row_for_the_subject(self):
        unrelated = {**self.offerings[0], 'id': '2026-11111', 'st_ur_seminarja': None,
                     'izvaja_partnerska_institucija': True}
        self.offerings.insert(0, unrelated)
        self.run_import()
        self.assertEqual(Activity.objects.get(subject=self.subject, type='LV').duration, 2)

    def test_duplicate_matching_rows_can_supply_missing_hours_without_creating_duplicate_activities(self):
        self.offerings.insert(0, {**self.offerings[0], 'st_ur_seminarja': None})
        output = self.run_import()
        self.assertEqual(Activity.objects.filter(subject=self.subject, type='LV').count(), 1)
        self.assertIn('1 created', output)

    def test_conflicting_matching_durations_are_reported_with_the_source_fields(self):
        self.offerings.append({**self.offerings[0], 'st_ur_seminarja': 45})
        output = self.run_import()
        self.assertIn('SKIPPED 63575 LV: conflicting weekly durations [2, 3]', output)
        self.assertIn('st_ur_seminarja=30', output)
        self.assertIn('st_ur_seminarja=45', output)
        self.assertFalse(Activity.objects.filter(type='LV').exists())
        self.assertTrue(Allocation.objects.filter(pk=self.allocation.pk).exists())

    def test_missing_hours_are_reported_instead_of_using_a_default_duration(self):
        self.offerings[0]['st_ur_seminarja'] = None
        output = self.run_import()
        self.assertIn('SKIPPED 63575 LV: missing/zero teaching hours', output)
        self.assertIn('st_ur_lab_vaj=None', output)
        self.assertFalse(Activity.objects.filter(type='LV').exists())

    def test_fractional_weekly_duration_is_not_silently_truncated(self):
        self.offerings[0]['st_ur_seminarja'] = 20
        output = self.run_import()
        self.assertIn('20 semester hours do not define a whole weekly duration', output)
        self.assertFalse(Activity.objects.filter(type='LV').exists())

    def test_string_hours_and_ids_are_supported(self):
        self.offerings[0]['st_ur_seminarja'] = '30.0'
        self.announcements[0]['izvajanje_id'] = '2026-82679'
        self.run_import()
        self.assertEqual(Activity.objects.get(type='LV').duration, 2)

    def test_explicit_lab_hours_create_an_activity_even_without_assigned_teachers(self):
        self.offerings[0].update(st_ur_lab_vaj=30, st_ur_seminarja=None)
        self.announcements[0]['izvajalci'] = [self.entry(1, self.teacher.code)]
        self.run_import()
        lab = Activity.objects.get(type='LV')
        self.assertEqual(lab.duration, 2)
        self.assertFalse(lab.teachers.exists())

    def test_separately_announced_seminar_is_not_counted_as_lab_hours(self):
        self.offerings[0]['st_ur_lab_vaj'] = 15
        self.announcements[0]['izvajalci'].append(self.entry(4, self.teacher.code))
        self.run_import()
        self.assertEqual(Activity.objects.get(type='LV').duration, 1)
        self.assertEqual(Activity.objects.get(type='SEM').duration, 2)

    def test_av_does_not_absorb_seminar_hours_assigned_to_lv(self):
        self.offerings[0]['st_ur_avd_vaj'] = 15
        self.announcements[0]['izvajalci'].append(self.entry(2, self.teacher.code))
        self.run_import()
        self.assertEqual(Activity.objects.get(type='AV').duration, 1)
        self.assertEqual(Activity.objects.get(type='LV').duration, 2)
        self.assertFalse(Activity.objects.filter(type='SEM').exists())

    def test_multiple_offerings_merge_activity_teachers_instead_of_overwriting_each_other(self):
        other = Teacher.objects.create(code='SECOND', user=User.objects.create_user('second-activity-teacher'))
        self.offerings.append({**self.offerings[0], 'id': '2026-82680'})
        announcement = deepcopy(self.announcements[0])
        announcement.update(izvajanje_id=82680, izvajalci=[self.entry(3, other.code)])
        self.announcements.append(announcement)
        self.run_import()
        self.assertCountEqual(Activity.objects.get(type='LV').teachers.all(), [self.prosto, other])
        self.assertEqual(list(self.lecture.teachers.all()), [self.teacher])

    def test_repeat_import_preserves_existing_durations_and_realizations(self):
        self.run_import()
        lab = Activity.objects.get(type='LV')
        lab.duration = 1
        lab.save(update_fields=['duration'])
        realization = ActivityRealization.objects.create(activity=lab)
        output = self.run_import()
        lab.refresh_from_db()
        self.assertEqual(lab.duration, 1)
        self.assertEqual(list(lab.realizations.all()), [realization])
        self.assertIn('0 created; 2 updated', output)

    def test_other_semester_and_subject_are_not_imported(self):
        self.offerings[0]['semester'] = '2'
        other = Subject.objects.create(code='OTHER', name='Other course')
        self.offerings.append({**self.offerings[0], 'id': '2026-99', 'idpredmet': 999, 'semester': 1})
        self.announcements.append({'predmet_sifra': other.code, 'predmet_id': 999, 'izvajanje_id': 99,
                                   'izvajalci': [self.entry(3, self.teacher.code)]})
        output = self.run_import()
        self.assertIn('no matching offering in semester 1', output)
        self.assertEqual(Activity.objects.count(), 1)
