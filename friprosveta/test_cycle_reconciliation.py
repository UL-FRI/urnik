from datetime import date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.core.management import call_command
from django.http import HttpResponse
from django.test import Client, TestCase
from django.utils.translation import override
from django.urls import path, reverse

from frinajave.models import CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.models import (
    Activity, CycleChangeProposal, CycleReconciliationSettings, ExerciseCycleMetadata,
    LectureType, Student, StudentEnrollment, Study, Subject,
    ActivityTypeSchedulingRestriction, ActivityRealizationSchedulingWindow, TeacherSchedulingWindow,
)
from friprosveta.services.cycle_reconciliation import (
    CycleBlocked, CycleReconciler, accessible_subjects, can_manage,
)
from friprosveta.services.cycle_source import refresh_cycle_source
from friprosveta.services.exercise_balancing import ExerciseGroupBalancer
from friprosveta.cycle_views import course_cycles, cycle_dashboard
from timetable.models import (
    ActivityRealization, ActivitySet, Allocation, Classroom, ClassroomSet, Group,
    GroupSet, GroupTimePreference, Location, PreferenceSet, Tag, Teacher, TeacherTimePreference, Timetable, TimetableSet,
)


def placeholder(request, **kwargs):
    return HttpResponse("Navigation placeholder")


urlpatterns = [
    path("cycles/<slug:timetable_slug>/", cycle_dashboard, name="cycle_dashboard"),
    path("cycles/<slug:timetable_slug>/<str:subject_code>/", course_cycles, name="course_cycles"),
] + [path(f"test/{name}/<slug:timetable_slug>/", placeholder, name=name)
     for name in ("results", "my_preferences", "subject_list", "my_trade_requests",
                  "teacher_hours", "teacher_preference_list", "group_preference_list",
                  "tag_preference_list", "solver_dashboard", "trade_match_queue")] + [
    path(f"test/{name}/", placeholder, name=name) for name in ("faq", "timetables", "cookies", "main_redirect_root")
]


class CycleReconciliationFixtures:
    def setUp(self):
        self.enterContext(override('en'))
        self.user = User.objects.create_user("assistant", first_name="Own", last_name="Teacher")
        self.other_user = User.objects.create_user("other", first_name="Other", last_name="Teacher")
        self.manager_user = User.objects.create_user("manager", first_name="Course", last_name="Manager")
        self.teacher = Teacher.objects.create(user=self.user, code="A")
        self.other = Teacher.objects.create(user=self.other_user, code="B")
        self.manager = Teacher.objects.create(user=self.manager_user, code="M")
        self.groupset = GroupSet.objects.create(slug="cycle-groups", name="Groups", created=datetime.now())
        self.activityset = ActivitySet.objects.create(slug="cycle-activities", name="Activities")
        self.prefset = PreferenceSet.objects.create(slug="cycle-prefs", name="Preferences")
        self.roomset = ClassroomSet.objects.create(slug="cycle-rooms", name="Rooms", created=date.today())
        self.timetable = Timetable.objects.create(
            slug="fri-2026_2027-zimski-test", name="Winter", public=True,
            groupset=self.groupset, activityset=self.activityset, preferenceset=self.prefset, classroomset=self.roomset,
            min_physical_cycle_percentage=75,
        )
        self.ttset = TimetableSet.objects.create(slug=self.timetable.slug, name="Set")
        self.ttset.timetables.add(self.timetable)
        self.config = CycleReconciliationSettings.objects.create(
            timetable=self.timetable, timetable_set=self.ttset, year=2026, semester=1,
        )
        self.subject = Subject.objects.create(code="CYCLE", name="Exercise subject", short_name="CS")
        self.lt = LectureType.objects.create(short_name="LV", name="Laboratory", duration=2)
        self.activity = Activity.objects.create(
            activityset=self.activityset, subject=self.subject, lecture_type=self.lt,
            name="Course labs", short_name="CS_LV", type="LV", duration=2,
        )
        self.activity.teachers.add(self.teacher, self.other)
        location = Location.objects.create(name="Cycle campus")
        self.room = Classroom.objects.create(name="Lab", short_name="LAB1", capacity=18, location=location)
        self.roomset.classrooms.add(self.room)
        self.activity.locations.add(location)
        self.study = Study.objects.create(short_name="BUN-RI", name="Study")
        self.parent = Group.objects.create(groupset=self.groupset, name="First year", short_name="1_BUN-RI", size=2)
        self.student = Student.objects.create(studentId="TST00001", name="Student", surname="One")
        StudentEnrollment.objects.create(groupset=self.groupset, student=self.student, subject=self.subject,
                                         study=self.study, classyear=1, enrollment_type=4)
        self.group = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                          name="Lab group", short_name="1_BUN-RI_LV_01", size=1)
        self.group.students.add(self.student)
        self.activity.groups.add(self.group)

    def source_client(self, entries, *, managers=None, semester=1, include_other_semester=False):
        def entry(teacher, cycles, style):
            return {"delavec_sifra": teacher.code, "cikli_stevilo": str(cycles),
                    "tip_izvajanja": {"id": 3}, "cikli_dvojni": {"id": style} if style else None}
        managers = [self.manager] if managers is None else managers
        holders = [
            {"delavec_sifra": teacher.code, "cikli_stevilo": "0",
             "tip_izvajanja": {"id": 7}, "cikli_dvojni": None}
            for teacher in managers
        ]
        offerings = [{"id": "2026-101", "sifra_predmeta": "CYCLE", "semester": semester}]
        cycles = [{"izvajanje_id": 101, "predmet_sifra": "CYCLE",
                   "izvajalci": [entry(*values) for values in entries] + holders}]
        if include_other_semester:
            offerings.append({"id": "2026-102", "sifra_predmeta": "CYCLE", "semester": 2})
            cycles.append({"izvajanje_id": 102, "predmet_sifra": "CYCLE", "izvajalci": [
                entry(self.teacher, 99, 1),
                {"delavec_sifra": self.other.code, "cikli_stevilo": "0",
                 "tip_izvajanja": {"id": 7}, "cikli_dvojni": None},
            ]})
        return SimpleNamespace(get_izvajanja=lambda: offerings, get_predmeti_cikli=lambda: cycles)

    def refresh(self, entries, *, managers=None):
        return refresh_cycle_source(self.ttset, 2026, 1, subject_codes={"CYCLE"}, actor=self.user,
                                    client=self.source_client(entries, managers=managers))[0]

    def reconcile(self, user=None):
        return CycleReconciler(self.timetable, self.subject, user or self.user)

    def cycle(self, teacher=None, *, day="MON", start="08:00", group=None):
        realization = ActivityRealization.objects.create(activity=self.activity, intended_size=18)
        realization.teachers.add(teacher or self.teacher)
        if group is not None:
            realization.groups.add(group)
        allocation = Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                                                classroom=self.room, day=day, start=start)
        return realization, allocation

    def add_parameters(self, *, teacher=None, day="TUE", start="08:00"):
        return {"activity": self.activity.pk, "teacher": (teacher or self.teacher).pk,
                "room": self.room.pk, "day": day, "start": start}


class CycleReconciliationTests(CycleReconciliationFixtures, TestCase):
    def test_studis_holder_gets_manager_access_without_local_subject_assignment(self):
        self.assertFalse(self.subject.managers.exists())
        self.assertFalse(accessible_subjects(self.manager_user, self.timetable).exists())
        snapshot = self.refresh([(self.teacher, 1, 1)])
        self.assertEqual(snapshot.manager_codes, [self.manager.code])
        self.assertFalse(TeacherSubjectCycles.objects.filter(teacher_code=self.manager.code).exists())
        self.assertTrue(can_manage(self.manager_user, self.subject, self.timetable))
        self.assertEqual(list(accessible_subjects(self.manager_user, self.timetable)), [self.subject])
        client = Client()
        client.force_login(self.manager_user)
        response = client.get(reverse('course_cycles', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
        }))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context['form'].fields['operation'].choices), 4)

    def test_latest_studis_holders_replace_old_and_locally_assigned_managers(self):
        self.subject.managers.add(self.manager.pk)
        first = self.refresh([(self.teacher, 1, 1)])
        second = self.refresh([(self.teacher, 1, 1)], managers=[self.other])
        self.assertNotEqual(first.revision, second.revision)
        self.assertEqual(second.manager_codes, [self.other.code])
        self.assertFalse(can_manage(self.manager_user, self.subject, self.timetable))
        self.assertFalse(accessible_subjects(self.manager_user, self.timetable).exists())
        self.assertTrue(can_manage(self.other_user, self.subject, self.timetable))
        self.assertTrue(self.subject.managers.filter(pk=self.manager.pk).exists())
        self.assertEqual(self.refresh([(self.teacher, 1, 1)], managers=[self.other]).pk, second.pk)

    def test_holder_rights_only_apply_to_the_configured_studis_term(self):
        snapshot = refresh_cycle_source(
            self.ttset, 2026, 1, subject_codes={"CYCLE"},
            client=self.source_client([(self.teacher, 1, 1)], include_other_semester=True),
        )[0]
        self.assertEqual(snapshot.manager_codes, [self.manager.code])
        self.assertFalse(can_manage(self.other_user, self.subject, self.timetable))
        self.assertTrue(can_manage(self.manager_user, self.subject, self.timetable))
        self.config.semester = 2
        self.config.save(update_fields=['semester'])
        self.assertFalse(can_manage(self.manager_user, self.subject, self.timetable))
        self.assertFalse(accessible_subjects(self.manager_user, self.timetable).exists())

    def test_removed_studis_holder_cannot_apply_an_existing_preview(self):
        self.refresh([(self.teacher, 1, 1)])
        manager = self.reconcile(self.manager_user)
        proposal = manager.preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.refresh([(self.teacher, 1, 1)], managers=[])
        with self.assertRaises(PermissionDenied):
            manager.apply(proposal)
        self.assertFalse(Allocation.objects.exists())

    def test_incremental_refresh_preserves_record_identity_comments_and_valid_onsite(self):
        snapshot = self.refresh([(self.teacher, 1, 1)])
        row = TeacherSubjectCycles.objects.get(teacher_code="A")
        row.comment = "Keep this teacher note"
        row.cycles_on_site = Decimal(".5")
        row.save()
        newer = refresh_cycle_source(self.ttset, 2026, 1, subject_codes={"CYCLE"}, actor=self.user,
                                     client=self.source_client([(self.teacher, 2, 1)], include_other_semester=True))[0]
        row.refresh_from_db()
        self.assertEqual(row.pk, TeacherSubjectCycles.objects.get(teacher_code="A").pk)
        self.assertEqual(row.cycles, 2)
        self.assertEqual(row.cycles_on_site, Decimal(".5"))
        self.assertEqual(row.comment, "Keep this teacher note")
        self.assertNotEqual(snapshot.pk, newer.pk)
        checked = self.refresh([(self.teacher, 2, 1)])
        self.assertEqual(newer.pk, checked.pk)
        self.assertEqual(CycleSourceSnapshot.objects.count(), 2)

    def test_dashboard_distinguishes_first_refresh_from_synchronized_course(self):
        client = Client()
        client.force_login(self.user)
        url = reverse('cycle_dashboard', kwargs={'timetable_slug': self.timetable.slug})
        response = client.get(url)
        self.assertEqual(response.status_code, 200)
        row = next(row for row in response.context['course_rows'] if row['subject'].pk == self.subject.pk)
        self.assertEqual(row['status'], 'refresh')
        self.assertContains(response, 'cycle-table')
        self.refresh([(self.teacher, 1, 1)])
        self.cycle()
        response = client.get(url)
        row = next(row for row in response.context['course_rows'] if row['subject'].pk == self.subject.pk)
        self.assertEqual(row['status'], 'ready')
        self.assertIsNotNone(row['checked_at'])

    def test_course_preview_renders_names_metrics_and_unchanged_apply_contract(self):
        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        original_plan = proposal.plan
        client = Client()
        client.force_login(self.user)
        response = client.get(reverse('course_cycles', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
        }))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, str(self.room))
        self.assertContains(response, self.group.short_name)
        self.assertContains(response, 'name="action" value="apply"')
        self.assertContains(response, 'name="proposal" value="{}"'.format(proposal.pk))
        self.assertContains(response, 'cycle-metrics')
        proposal.refresh_from_db()
        self.assertEqual(proposal.plan, original_plan)
        self.assertFalse(Allocation.objects.exists())

    def test_automatic_preview_creates_and_places_one_authorized_exercise_cycle(self):
        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.operation, 'add')
        self.assertTrue(proposal.plan['auto_selected'])
        self.assertEqual([item['group'] for item in proposal.plan['groups']], [self.group.pk])
        self.assertFalse(Allocation.objects.exists())
        applied = self.reconcile().apply(proposal)
        self.assertEqual(applied.status, 'APPLIED')
        self.assertEqual(Allocation.objects.filter(timetable=self.timetable).count(), 1)
        self.assertTrue(applied.realization.groups.filter(pk=self.group.pk).exists())

    def test_course_page_can_request_automatic_preview_without_manual_slot_fields(self):
        self.refresh([(self.teacher, 1, 1)])
        client = Client()
        client.force_login(self.user)
        url = reverse('course_cycles', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
        })
        page = client.get(url)
        self.assertContains(page, 'Automatically find and preview a cycle')
        response = client.post(url, {
            'action': 'auto_preview', 'operation': 'add',
            'activity': self.activity.pk, 'teacher': self.teacher.pk,
        })
        self.assertEqual(response.status_code, 302)
        proposal = CycleChangeProposal.objects.get()
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertTrue(proposal.plan['auto_selected'])
        self.assertFalse(Allocation.objects.exists())

    def test_course_page_uses_allocation_list_with_independent_filters(self):
        self.refresh([(self.teacher, 1, 1)])
        self.client.force_login(self.user)
        response = self.client.get(reverse('course_cycles', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
        }))
        self.assertContains(response, 'id="cycle-day-filter"')
        self.assertContains(response, 'id="cycle-room-filter"')
        self.assertContains(response, 'id="cycle-slot-list"')
        self.assertContains(response, 'js/cycle_placement.js')
        self.assertEqual(response.context['form']['activity'].value(), self.activity.pk)
        self.assertEqual(response.context['form']['teacher'].value(), self.teacher.pk)
        for name in ('day', 'start', 'room'):
            self.assertTrue(response.context['form'][name].is_hidden)
        slots = self.reconcile().available_slots(self.activity, self.teacher)
        self.assertTrue(slots)
        self.assertEqual(next(slot['end'] for slot in slots if slot['start'] == '08:00'), '10:00')

    def test_automatic_preview_uses_existing_unscheduled_cycle_first(self):
        self.refresh([(self.teacher, 1, 1)])
        old = ActivityRealization.objects.create(activity=self.activity)
        old.teachers.add(self.teacher)
        old.groups.add(self.group)
        proposal = self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.operation, 'schedule')
        self.assertEqual(proposal.plan['realization'], old.pk)
        self.reconcile().apply(proposal)
        self.assertEqual(ActivityRealization.objects.count(), 1)
        self.assertTrue(Allocation.objects.filter(timetable=self.timetable, activityRealization=old).exists())

    def waiting_cycle_with_direct_group(self):
        self.refresh([(self.teacher, 1, 1)])
        self.activity.groups.remove(self.group)
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.teachers.add(self.teacher)
        waiting.groups.add(self.group)
        return waiting

    def test_direct_realization_group_can_be_scheduled_without_an_activity_link(self):
        waiting = self.waiting_cycle_with_direct_group()
        manual = self.reconcile().preview('schedule', {**self.add_parameters(), 'realization': waiting.pk})
        self.assertEqual(manual.status, 'PREVIEW', manual.error)
        automatic = self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertEqual(automatic.status, 'PREVIEW', automatic.error)
        self.assertEqual(automatic.operation, 'schedule')
        self.assertEqual(automatic.plan['realization'], waiting.pk)
        self.assertEqual([move['group'] for move in automatic.plan['groups']], [self.group.pk])
        self.reconcile().apply(automatic)
        self.assertEqual(ActivityRealization.objects.count(), 1)
        self.assertEqual(list(waiting.groups.all()), [self.group])
        self.assertTrue(waiting.allocations.filter(timetable=self.timetable).exists())
        self.assertFalse(self.activity.groups.filter(pk=self.group.pk).exists())

    def test_direct_realization_groups_still_require_enrollment_capacity_and_availability(self):
        waiting = self.waiting_cycle_with_direct_group()
        reconciler = self.reconcile()
        slot = {'day': 'TUE', 'start': '08:00', 'room_id': self.room.pk}
        for scenario in ('capacity', 'availability', 'enrollment'):
            with self.subTest(scenario=scenario):
                if scenario == 'capacity':
                    self.group.size = self.room.capacity + 1
                    self.group.save(update_fields=['size'])
                elif scenario == 'availability':
                    preference = GroupTimePreference.objects.create(preferenceset=self.prefset, group=self.group,
                                                                   day='TUE', start='08:00', duration=2, level='CANT')
                else:
                    StudentEnrollment.objects.filter(student=self.student, subject=self.subject).delete()
                with patch.object(reconciler, 'available_slots', return_value=[slot]):
                    with self.assertRaisesMessage(CycleBlocked, 'No safe placement'):
                        reconciler.preview_automatic(self.activity, self.teacher, realization=waiting)
                self.assertFalse(Allocation.objects.exists())
                self.assertEqual(list(waiting.groups.all()), [self.group])
                if scenario == 'capacity':
                    self.group.size = 1
                    self.group.save(update_fields=['size'])
                elif scenario == 'availability':
                    preference.delete()

    def test_direct_groups_from_another_groupset_do_not_cause_a_lookup_error(self):
        waiting = self.waiting_cycle_with_direct_group()
        foreign = GroupSet.objects.create(name='Other groups', slug='direct-foreign-groups', created=datetime.now())
        self.group.groupset = foreign
        self.group.save(update_fields=['groupset'])
        with self.assertRaisesMessage(CycleBlocked, 'No safe placement'):
            self.reconcile().preview_automatic(self.activity, self.teacher, realization=waiting)
        manual = self.reconcile().preview('schedule', {**self.add_parameters(), 'realization': waiting.pk})
        self.assertEqual(manual.status, 'BLOCKED')
        self.assertIn('An existing group cannot attend', manual.error)
        self.assertFalse(Allocation.objects.exists())

    def test_automatic_preview_can_schedule_existing_follower_only_cycle(self):
        self.refresh([(self.teacher, 1, 1)])
        old = ActivityRealization.objects.create(activity=self.activity)
        old.teachers.add(self.teacher)
        self.student.follows.add(old)
        self.activity.groups.remove(self.group)
        proposal = self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.operation, 'schedule')
        self.assertFalse(proposal.plan['groups'])
        self.reconcile().apply(proposal)
        self.assertTrue(Allocation.objects.filter(timetable=self.timetable, activityRealization=old).exists())

    def test_automatic_preview_does_not_count_students_already_attending_another_cycle(self):
        self.refresh([(self.teacher, 2, 1)])
        self.cycle(group=self.group)
        duplicate = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                          name='Already covered', short_name='1_BUN-RI_LV_DUP', size=1)
        duplicate.students.add(self.student)
        empty = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                      name='Empty reserve', short_name='1_BUN-RI_LV_EMPTY', size=1)
        self.activity.groups.add(duplicate, empty)
        before = list(Allocation.objects.order_by('pk').values())

        with self.assertRaisesMessage(CycleBlocked, 'No safe placement'):
            self.reconcile().preview_automatic(self.activity, self.teacher)

        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)
        self.assertEqual(ActivityRealization.objects.count(), 1)
        self.assertFalse(CycleChangeProposal.objects.exists())

    def test_automatic_preview_requires_attendance_in_the_selected_groups(self):
        self.refresh([(self.teacher, 1, 1)])
        empty = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                      name='Full reserve', short_name='1_BUN-RI_LV_EMPTY', size=18)
        self.activity.groups.add(empty)
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.teachers.add(self.teacher)
        waiting.groups.add(empty)
        reconciler = self.reconcile()
        slot = {'day': 'TUE', 'start': '08:00', 'room_id': self.room.pk}

        with patch.object(reconciler, 'available_slots', return_value=[slot]):
            with self.assertRaisesMessage(CycleBlocked, 'No safe placement'):
                reconciler.preview_automatic(self.activity, self.teacher, realization=waiting)

        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())
        self.assertEqual(list(waiting.groups.all()), [empty])

    def test_automatic_preview_rechecks_attendance_after_slot_search(self):
        self.refresh([(self.teacher, 1, 1)])
        reconciler = self.reconcile()
        search = reconciler.automatic_placement

        def changed_search(*args, **kwargs):
            selected = search(*args, **kwargs)
            self.group.students.clear()
            return selected

        with patch.object(reconciler, 'automatic_placement', side_effect=changed_search):
            proposal = reconciler.preview_automatic(self.activity, self.teacher)

        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertIn('No safe placement', proposal.error)
        self.assertFalse(ActivityRealization.objects.exists())
        self.assertFalse(Allocation.objects.exists())

    def test_automatic_preview_leaves_database_unchanged_when_no_slot_fits(self):
        self.refresh([(self.teacher, 1, 1)])
        self.roomset.classrooms.clear()
        with self.assertRaisesMessage(CycleBlocked, 'No safe placement'):
            self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertFalse(ActivityRealization.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())

    def test_automatic_preview_requires_preferred_room_but_manual_choice_remains_available(self):
        self.refresh([(self.teacher, 1, 1)])
        other_location = Location.objects.create(name='Other building')
        other_room = Classroom.objects.create(
            name='Discretionary room', short_name='OTHER', capacity=18,
            location=other_location,
        )
        self.roomset.classrooms.remove(self.room)
        self.roomset.classrooms.add(other_room)
        with self.assertRaisesMessage(CycleBlocked, 'No safe placement'):
            self.reconcile().preview_automatic(self.activity, self.teacher)
        proposal = self.reconcile().preview('add', {**self.add_parameters(), 'room': other_room.pk})
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)

    def test_automatic_preview_preserves_published_allocations_and_requires_quota(self):
        self.refresh([(self.teacher, 2, 1)])
        current, existing = self.cycle(group=self.group)
        second_student = Student.objects.create(studentId='TST00002', name='Another', surname='Student')
        StudentEnrollment.objects.create(
            groupset=self.groupset, student=second_student, subject=self.subject,
            study=self.study, classyear=1, enrollment_type=4,
        )
        other_group = Group.objects.create(
            groupset=self.groupset, parent=self.parent, name='Second lab', short_name='1_BUN-RI_LV_02', size=1,
        )
        other_group.students.add(second_student)
        self.activity.groups.add(other_group)
        proposal = self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.operation, 'add')
        self.assertEqual([item['group'] for item in proposal.plan['groups']], [other_group.pk])
        self.reconcile().apply(proposal)
        existing.refresh_from_db()
        self.assertEqual((existing.activityRealization_id, existing.day, existing.start, existing.classroom_id),
                         (current.pk, 'MON', '08:00', self.room.pk))
        self.assertEqual(Allocation.objects.filter(timetable=self.timetable).count(), 2)
        with self.assertRaises(CycleBlocked):
            self.reconcile().preview_automatic(self.activity, self.teacher)

    def test_automatic_preview_does_not_duplicate_surplus_placeholder_cycles(self):
        placeholder = Teacher.objects.create(
            user=User.objects.create_user('placeholder', first_name='PROSTO', last_name='PROSTO'),
            code='PLACEHOLDER',
        )
        self.refresh([(self.teacher, 1, 1), (placeholder, 0, 1)])
        old, allocation = self.cycle(teacher=placeholder, group=self.group)
        with self.assertRaisesMessage(CycleBlocked, 'surplus teaching assignments'):
            self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertTrue(Allocation.objects.filter(pk=allocation.pk, activityRealization=old).exists())
        self.assertFalse(CycleChangeProposal.objects.exists())

    def test_automatic_preview_tries_another_team_of_the_same_instruction_style(self):
        self.refresh([(self.teacher, 2, 2), (self.other, 1, 2), (self.manager, 1, 2)])
        for day in ('MON', 'TUE', 'WED', 'THU', 'FRI'):
            TeacherTimePreference.objects.create(
                preferenceset=self.prefset, teacher=self.other, day=day,
                start='07:00', duration=15, level='CANT',
            )
        reconciler = self.reconcile(self.manager_user)
        proposal = reconciler.preview_automatic(self.activity, self.teacher)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.parameters['unit'], proposal.plan['unit'])
        self.assertEqual(proposal.plan['unit']['style'], 2)
        self.assertEqual(set(proposal.plan['unit']['shares']), {str(self.teacher.pk), str(self.manager.pk)})
        applied = reconciler.apply(proposal)
        self.assertEqual(set(applied.realization.teachers.all()), {self.teacher, self.manager})
        self.assertEqual(applied.realization.cycle_metadata.instruction_type, 2)

    def test_selected_new_unit_must_match_authorized_studis_shares_and_actor(self):
        self.refresh([(self.teacher, 1, 1), (self.other, 1, 1)])
        for unit in ({'style': 3, 'shares': {str(self.teacher.pk): '1'}},
                     {'style': 1, 'shares': {str(self.teacher.pk): '2'}},
                     {'style': 1, 'shares': {str(self.other.pk): '1'}}):
            with self.subTest(unit=unit):
                proposal = self.reconcile(self.manager_user).preview('add', {
                    **self.add_parameters(), 'auto_selected': True, 'unit': unit,
                })
                self.assertEqual(proposal.status, 'BLOCKED')
                self.assertIn('Studis does not authorize', proposal.error)

        self.refresh([(self.teacher, '0.5', 1), (self.other, '0.5', 1)])
        authorized = self.reconcile(self.manager_user).preview_automatic(self.activity, self.teacher)
        self.assertEqual(authorized.status, 'PREVIEW', authorized.error)
        proposal = self.reconcile().preview(authorized.operation, authorized.parameters)
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertIn('A course manager must reconcile', proposal.error)
        self.assertFalse(Allocation.objects.exists())

    def test_automatic_preview_does_not_guess_between_shared_type_activities(self):
        self.refresh([(self.teacher, 1, 1)])
        Activity.objects.create(
            activityset=self.activityset, subject=self.subject,
            lecture_type=self.lt, type='LV', duration=2, name='Second lab activity',
        )
        with self.assertRaisesMessage(CycleBlocked, 'Several exercise activities'):
            self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertFalse(ActivityRealization.objects.exists())

    def test_cycle_add_does_not_attach_pad_lab_descendants(self):
        pad = Study.objects.create(name='PAD', short_name='PAD')
        student = Student.objects.create(studentId='TST00002', name='PAD', surname='Student')
        StudentEnrollment.objects.create(
            groupset=self.groupset, student=student, subject=self.subject,
            study=pad, classyear=8, enrollment_type=5,
        )
        parent = Group.objects.create(
            groupset=self.groupset, name='PAD', short_name='CYCLE_PAD', size=1,
        )
        group = Group.objects.create(
            groupset=self.groupset, parent=parent, name='PAD lab',
            short_name='CYCLE_PAD_LV_01', size=1,
        )
        group.students.add(student)
        self.activity.groups.add(group)
        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual([item['group'] for item in proposal.plan['groups']], [self.group.pk])

    def test_existing_pad_cycle_must_be_reconciled_before_schedule_or_retirement(self):
        pad = Study.objects.create(name='PAD', short_name='PAD')
        student = Student.objects.create(studentId='TST00002', name='PAD', surname='Student')
        StudentEnrollment.objects.create(
            groupset=self.groupset, student=student, subject=self.subject,
            study=pad, classyear=8, enrollment_type=5,
        )
        parent = Group.objects.create(
            groupset=self.groupset, name='PAD', short_name='CYCLE_PAD', size=1,
        )
        group = Group.objects.create(
            groupset=self.groupset, parent=parent, name='PAD lab',
            short_name='CYCLE_PAD_LV_01', size=1,
        )
        group.students.add(student)
        self.activity.groups.add(group)
        self.refresh([(self.teacher, 1, 1)])
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.teachers.add(self.teacher)
        waiting.groups.add(group)
        blocked = self.reconcile().preview('schedule', {
            **self.add_parameters(), 'realization': waiting.pk,
        })
        self.assertEqual(blocked.status, 'BLOCKED')
        self.assertIn('reconcile_pad_exercises', blocked.error)
        self.assertFalse(Allocation.objects.exists())
        with self.assertRaisesMessage(CycleBlocked, 'reconcile_pad_exercises'):
            self.reconcile().preview_automatic(self.activity, self.teacher)

        Allocation.objects.create(
            timetable=self.timetable, activityRealization=waiting,
            classroom=self.room, day='MON', start='08:00',
        )
        blocked = self.reconcile().preview('retire', {
            'activity': self.activity.pk, 'teacher': self.teacher.pk,
            'realization': waiting.pk,
        })
        self.assertEqual(blocked.status, 'BLOCKED')
        self.assertIn('reconcile_pad_exercises', blocked.error)
        self.assertTrue(waiting.groups.filter(pk=group.pk).exists())

    def test_automatic_preview_skips_pad_cycle_and_schedules_clean_cycle(self):
        pad = Study.objects.create(name='PAD', short_name='PAD')
        pad_student = Student.objects.create(studentId='TST00002', name='PAD', surname='Student')
        StudentEnrollment.objects.create(
            groupset=self.groupset, student=pad_student, subject=self.subject,
            study=pad, classyear=8, enrollment_type=5,
        )
        parent = Group.objects.create(groupset=self.groupset, name='PAD', short_name='CYCLE_PAD', size=1)
        pad_group = Group.objects.create(
            groupset=self.groupset, parent=parent, name='PAD lab', short_name='CYCLE_PAD_LV_01', size=1,
        )
        pad_group.students.add(pad_student)
        self.activity.groups.add(pad_group)
        self.refresh([(self.teacher, 2, 1)])
        waiting_pad = ActivityRealization.objects.create(activity=self.activity)
        waiting_pad.teachers.add(self.teacher)
        waiting_pad.groups.add(pad_group)
        waiting_clean = ActivityRealization.objects.create(activity=self.activity)
        waiting_clean.teachers.add(self.teacher)
        waiting_clean.groups.add(self.group)

        proposal = self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.operation, 'schedule')
        self.assertEqual(proposal.plan['realization'], waiting_clean.pk)
        self.reconcile().apply(proposal)
        self.assertFalse(Allocation.objects.filter(activityRealization=waiting_pad).exists())
        self.assertTrue(Allocation.objects.filter(activityRealization=waiting_clean).exists())
        self.assertTrue(waiting_pad.groups.filter(pk=pad_group.pk).exists())

    def test_automatic_preview_skips_pad_cycle_and_adds_when_entitled(self):
        pad = Study.objects.create(name='PAD', short_name='PAD')
        pad_student = Student.objects.create(studentId='TST00002', name='PAD', surname='Student')
        StudentEnrollment.objects.create(
            groupset=self.groupset, student=pad_student, subject=self.subject,
            study=pad, classyear=8, enrollment_type=5,
        )
        parent = Group.objects.create(groupset=self.groupset, name='PAD', short_name='CYCLE_PAD', size=1)
        pad_group = Group.objects.create(
            groupset=self.groupset, parent=parent, name='PAD lab', short_name='CYCLE_PAD_LV_01', size=1,
        )
        pad_group.students.add(pad_student)
        self.activity.groups.add(pad_group)
        self.refresh([(self.teacher, 2, 1)])
        waiting_pad = ActivityRealization.objects.create(activity=self.activity)
        waiting_pad.teachers.add(self.teacher)
        waiting_pad.groups.add(pad_group)

        proposal = self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.operation, 'add')
        self.assertEqual([move['group'] for move in proposal.plan['groups']], [self.group.pk])
        self.assertFalse(Allocation.objects.filter(activityRealization=waiting_pad).exists())

    def test_cycle_dropdown_labels_are_compact_and_keep_full_name_tooltips(self):
        from friprosveta.cycle_forms import CycleChangeForm

        self.refresh([(self.teacher, 1, 1)])
        self.activity.name = 'A very long course activity name ' * 5
        self.activity.save(update_fields=['name'])
        realization, _allocation = self.cycle()
        form = CycleChangeForm(reconciler=self.reconcile())
        label = form.fields['activity'].label_from_instance(self.activity)
        self.assertLessEqual(len(label), 64)
        self.assertIn(self.activity.short_name, label)
        self.assertNotIn(self.activity.name, label)
        self.assertIn('title="{}"'.format(self.activity.name), str(form['activity']))
        self.assertLessEqual(len(form.fields['realization'].label_from_instance(realization)), 80)

    def test_refresh_aggregates_split_entries_and_preserves_ids_comments_and_onsite(self):
        first = TeacherSubjectCycles.objects.create(
            timetable_set=self.ttset, subject_code='CYCLE', teacher_code=self.teacher.code,
            lecture_type=self.lt.pk, instruction_type=1, cycles=Decimal('.9'),
            cycles_on_site=Decimal('.4'), comment='First note',
        )
        second = TeacherSubjectCycles.objects.create(
            timetable_set=self.ttset, subject_code='CYCLE', teacher_code=self.teacher.code,
            lecture_type=self.lt.pk, instruction_type=None, cycles=Decimal('.1'),
            comment='Second note',
        )
        snapshot = self.refresh([(self.teacher, Decimal('.9'), 1), (self.teacher, Decimal('.1'), 1)])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.cycles, first.cycles_on_site, first.comment),
                         (Decimal('1'), Decimal('.5'), 'First note'))
        self.assertEqual((second.cycles, second.instruction_type, second.comment),
                         (Decimal('0'), 1, 'Second note'))
        self.assertEqual(list(TeacherSubjectCycles.objects.order_by('pk').values_list('pk', flat=True)),
                         [first.pk, second.pk])
        self.assertEqual(len(snapshot.previous_entries), 2)
        self.assertEqual(self.reconcile().source()[0].pk, snapshot.pk)
        again = self.refresh([(self.teacher, Decimal('1'), 1)])
        first.refresh_from_db()
        self.assertEqual(again.pk, snapshot.pk)
        self.assertEqual(first.cycles_on_site, Decimal('.5'))

    def test_single_teacher_billing_rounds_up_without_changing_source(self):
        snapshot = self.refresh([(self.teacher, Decimal('.2'), 1)])
        summary = self.reconcile().summary()[1][0]
        self.assertEqual(summary['desired_count'], 1)
        self.assertEqual(summary['items'][0]['entitlement'], Decimal(1))
        self.assertEqual(summary['items'][0]['billing'], Decimal('.2'))
        self.assertEqual(TeacherSubjectCycles.objects.get(teacher_code=self.teacher.code).cycles, Decimal('.2'))
        self.assertEqual(Decimal(snapshot.entries[0]['cycles']), Decimal('.2'))
        proposal = self.reconcile().preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.reconcile().apply(proposal)
        self.assertEqual(ActivityRealization.objects.count(), 1)

    def test_course_total_rounding_preserves_shared_teacher_cycle(self):
        self.refresh([(self.teacher, Decimal('.2'), 1), (self.other, Decimal('.3'), 1)])
        units = self.reconcile(self.manager_user)._desired_units(self.activity, self.reconcile().source()[1])
        self.assertEqual(len(units), 1)
        self.assertEqual({tid: Decimal(credit) for tid, credit in units[0]['shares'].items()},
                         {str(self.teacher.pk): Decimal('.4'), str(self.other.pk): Decimal('.6')})
        own = self.reconcile().preview('add', self.add_parameters())
        self.assertEqual(own.status, 'BLOCKED')
        proposal = self.reconcile(self.manager_user).preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        applied = self.reconcile(self.manager_user).apply(proposal)
        self.assertEqual(set(applied.realization.teachers.values_list('pk', flat=True)),
                         {self.teacher.pk, self.other.pk})
        self.assertEqual(ActivityRealization.objects.count(), 1)

    def test_fractional_total_above_one_produces_exactly_two_whole_cycles(self):
        self.refresh([(self.teacher, Decimal('.6'), 1), (self.other, Decimal('.5'), 1)])
        reconciler = self.reconcile(self.manager_user)
        _snapshot, rows = reconciler.source()
        units = reconciler._desired_units(self.activity, rows)
        self.assertEqual(len(units), 2)
        quota, physical = reconciler._quota(rows, self.lt.pk)
        self.assertEqual(sum(quota.values()), Decimal(2))
        self.assertEqual(physical, quota)
        for unit in units:
            self.assertEqual(sum(Decimal(amount) for amount in unit['shares'].values()), Decimal(1))
            self.assertTrue(all(Decimal(amount) > 0 for amount in unit['shares'].values()))

    def test_rounding_preserves_fractional_onsite_proportion(self):
        self.refresh([(self.teacher, Decimal('.2'), 1), (self.other, Decimal('.3'), 1)])
        TeacherSubjectCycles.objects.filter(teacher_code=self.teacher.code).update(cycles_on_site=Decimal('.1'))
        reconciler = self.reconcile(self.manager_user)
        _snapshot, rows = reconciler.source()
        quota, physical = reconciler._quota(rows, self.lt.pk)
        self.assertEqual(quota[(self.teacher.pk, 1)], Decimal('.4'))
        self.assertEqual(physical[(self.teacher.pk, 1)], Decimal('.2'))
        self.assertEqual(physical[(self.other.pk, 1)], Decimal('.6'))

    def test_rounded_two_assistant_billing_creates_two_sections_not_individual_ceilings(self):
        self.refresh([(self.teacher, Decimal('1.5'), 2), (self.other, Decimal('1'), 2)])
        reconciler = self.reconcile(self.manager_user)
        _snapshot, rows = reconciler.source()
        units = reconciler._desired_units(self.activity, rows)
        self.assertEqual(len(units), 2)
        for unit in units:
            self.assertEqual(unit['style'], 2)
            self.assertEqual({tid: Decimal(amount) for tid, amount in unit['shares'].items()},
                             {str(self.teacher.pk): Decimal(1), str(self.other.pk): Decimal(1)})

    def test_three_teacher_rounding_keeps_exact_section_shares(self):
        self.refresh([(self.teacher, Decimal('.1'), 1), (self.other, Decimal('.1'), 1),
                      (self.manager, Decimal('.1'), 1)])
        reconciler = self.reconcile(self.manager_user)
        _snapshot, rows = reconciler.source()
        units = reconciler._desired_units(self.activity, rows)
        self.assertEqual(len(units), 1)
        self.assertEqual(len(units[0]['shares']), 3)
        self.assertEqual(sum(Decimal(amount) for amount in units[0]['shares'].values()), Decimal(1))

    def test_initial_realization_generation_uses_same_course_rounding(self):
        self.refresh([(self.teacher, Decimal('.2'), 1), (self.other, Decimal('.3'), 1)])
        sections = TeacherSubjectCycles.realizations('CYCLE', self.ttset, lecture_types=[self.lt])
        self.assertEqual(sections[('LV', (1, 'Enojni'))], [[','.join(sorted((self.teacher.code, self.other.code)))]] )
        self.assertEqual(TeacherSubjectCycles.projected_class_size('CYCLE', self.ttset), 18)

    def test_initial_creation_records_shares_that_self_service_can_reconcile(self):
        self.refresh([(self.teacher, Decimal('.2'), 1), (self.other, Decimal('.3'), 1)])

        created = self.activity.create_realizations_from_najave(self.ttset)

        self.assertEqual(len(created), 1)
        reconciler = self.reconcile(self.manager_user)
        _snapshot, rows = reconciler.source()
        self.assertEqual(reconciler._actual_unit(created[0], rows),
                         reconciler._desired_units(self.activity, rows)[0])
        credits, _physical = reconciler._credits(self.activity, rows)
        quota, _onsite = reconciler._quota(rows, self.lt.pk)
        self.assertEqual(credits, quota)

    def test_removal_is_zeroed_and_invalid_onsite_is_reported(self):
        self.refresh([(self.teacher, 2, 1), (self.other, 1, 1)])
        row = TeacherSubjectCycles.objects.get(teacher_code="A")
        row.cycles_on_site = 2
        row.save()
        self.refresh([(self.teacher, 1, 1)])
        row.refresh_from_db()
        self.assertEqual(row.cycles_on_site, 1)
        self.assertIn("was capped", row.source_warning)
        self.assertEqual(TeacherSubjectCycles.objects.get(teacher_code="B").cycles, 0)
        self.refresh([(self.teacher, 1, 1)])
        row.refresh_from_db()
        self.assertEqual(row.source_warning, "")

    def test_incomplete_source_response_does_not_clear_entitlement(self):
        self.refresh([(self.teacher, 1, 1)])
        client = self.source_client([])
        client.get_predmeti_cikli = lambda: []
        with self.assertRaisesRegex(ValueError, "missing offering"):
            refresh_cycle_source(self.ttset, 2026, 1, subject_codes={"CYCLE"}, client=client)
        self.assertEqual(TeacherSubjectCycles.objects.get(teacher_code="A").cycles, 1)
        self.assertEqual(CycleSourceSnapshot.objects.count(), 1)

    def test_existing_import_command_is_incremental_and_semester_scoped(self):
        self.refresh([(self.teacher, 1, 1)])
        row = TeacherSubjectCycles.objects.get(teacher_code="A")
        row.comment = "Preserve local note"
        row.save(update_fields=("comment",))
        fake_client = self.source_client([(self.teacher, 2, 1)], include_other_semester=True)
        with patch("friprosveta.management.commands.import_studis_najave.Najave", return_value=fake_client):
            call_command("import_studis_najave", self.ttset.slug, "2026", "1", "--subject=CYCLE")
        row.refresh_from_db()
        self.assertEqual(row.pk, TeacherSubjectCycles.objects.get(teacher_code="A").pk)
        self.assertEqual((row.cycles, row.comment), (2, "Preserve local note"))
        self.assertEqual(CycleSourceSnapshot.objects.count(), 2)

    def test_preview_and_apply_add_one_cycle_and_preserve_existing_placements(self):
        self.refresh([(self.teacher, 2, 1)])
        old, old_allocation = self.cycle()
        original = (old_allocation.pk, old_allocation.day, old_allocation.start, old_allocation.classroom_id)
        proposal = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.assertEqual(ActivityRealization.objects.count(), 1)
        self.assertEqual(proposal.plan["groups"][0]["group"], self.group.pk)
        applied = self.reconcile().apply(proposal)
        self.assertEqual(applied.status, "APPLIED")
        self.assertIsNotNone(applied.realization_id)
        self.assertTrue(applied.realization.groups.filter(pk=self.group.pk).exists())
        old_allocation.refresh_from_db()
        self.assertEqual(original, (old_allocation.pk, old_allocation.day, old_allocation.start, old_allocation.classroom_id))
        self.assertEqual(ActivityRealization.objects.count(), 2)
        self.assertEqual(ExerciseCycleMetadata.objects.get(realization=applied.realization).shares, {str(self.teacher.pk): "1"})

    def test_schedule_existing_unallocated_cycle_preserves_id_and_groups(self):
        self.refresh([(self.teacher, 1, 1)])
        realization = ActivityRealization.objects.create(activity=self.activity)
        realization.teachers.add(self.teacher)
        realization.groups.add(self.group)
        params = {**self.add_parameters(), "realization": realization.pk}
        proposal = self.reconcile().preview("schedule", params)
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.assertEqual(proposal.plan["groups"], [{"group": self.group.pk, "from": realization.pk, "to": realization.pk}])
        self.assertEqual(ActivityRealization.objects.count(), 1)
        applied = self.reconcile().apply(proposal)
        self.assertEqual(applied.realization_id, realization.pk)
        self.assertEqual(ActivityRealization.objects.count(), 1)
        self.assertTrue(realization.groups.filter(pk=self.group.pk).exists())
        self.assertEqual(Allocation.objects.get(activityRealization=realization).start, params["start"])

    def test_remote_cycle_requires_an_explicit_course_selection(self):
        from friprosveta.course_delivery_forms import CourseExerciseDeliveryForm
        self.refresh([(self.teacher, 3, 1)])
        remote = Classroom.objects.create(
            name="Virtual room", short_name="VIRTUAL", capacity=30,
            location=self.room.location, is_virtual=True,
        )
        self.roomset.classrooms.add(remote)
        blocked = self.reconcile().preview("add", {**self.add_parameters(), "room": remote.pk})
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertIn("online", blocked.error)
        cycles = self.activity.create_realizations_from_najave(self.ttset)
        form = CourseExerciseDeliveryForm(data={"online_cycles": "1", "online_realizations": [cycles[0].pk]},
            timetable=self.timetable, subject=self.subject, user=self.manager_user, require_selection=True)
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        proposal = self.reconcile().preview("schedule", {**self.add_parameters(), "room": remote.pk,
                                                        "realization": cycles[0].pk})
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        applied = self.reconcile().apply(proposal)
        self.assertTrue(Allocation.objects.get(activityRealization=applied.realization).classroom.is_virtual)

    def test_scheduling_preserves_explicit_size_of_an_unplaced_cycle(self):
        self.refresh([(self.teacher, 1, 1)])
        realization = ActivityRealization.objects.create(activity=self.activity, intended_size=1)
        realization.teachers.add(self.teacher)
        realization.groups.add(self.group)
        proposal = self.reconcile().preview_automatic(self.activity, self.teacher, realization=realization)
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.assertEqual(proposal.plan['capacity'], 1)
        self.reconcile().apply(proposal)
        realization.refresh_from_db()
        self.assertEqual(realization.intended_size, 1)
        self.assertEqual(Student.attending([realization.pk]).count(), 1)

    def test_scheduling_cannot_overfill_an_unplaced_cycles_explicit_size(self):
        self.refresh([(self.teacher, 1, 1)])
        realization = ActivityRealization.objects.create(activity=self.activity, intended_size=1)
        realization.teachers.add(self.teacher)
        realization.groups.add(self.group)
        student = Student.objects.create(studentId='TST00002', name='Second', surname='Student')
        StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject, student=student,
                                         study=self.study, classyear=1, enrollment_type=4)
        self.group.students.add(student)
        self.group.size = 2
        self.group.save(update_fields=['size'])
        proposal = self.reconcile().preview('schedule', {**self.add_parameters(), 'realization': realization.pk})
        self.assertEqual(proposal.status, 'BLOCKED')
        with self.assertRaises(CycleBlocked):
            self.reconcile().preview_automatic(self.activity, self.teacher, realization=realization)
        self.assertFalse(realization.allocations.exists())
        realization.refresh_from_db()
        self.assertEqual(realization.intended_size, 1)

    def test_studis_import_refuses_different_bound_semester(self):
        self.config.semester = 2
        self.config.save(update_fields=("semester",))
        with self.assertRaisesRegex(ValueError, "another Studis academic"):
            self.refresh([(self.teacher, 1, 1)])
        self.assertFalse(CycleSourceSnapshot.objects.exists())

    def test_no_local_override_or_extra_cycle_beyond_studis(self):
        self.refresh([(self.teacher, 1, 1)])
        self.cycle()
        blocked = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertIn("does not authorize", blocked.error)
        TeacherSubjectCycles.objects.filter(teacher_code="A").update(cycles=2)
        with self.assertRaisesRegex(CycleBlocked, "differ from their Studis"):
            self.reconcile().preview("add", self.add_parameters())

    def test_own_teacher_cannot_manage_other_teacher_cycles(self):
        self.refresh([(self.teacher, 1, 1), (self.other, 1, 1)])
        with self.assertRaises(PermissionDenied):
            self.reconcile().preview("add", self.add_parameters(teacher=self.other))

    def test_room_and_teacher_conflicts_block_add_and_are_persisted(self):
        self.refresh([(self.teacher, 2, 1)])
        self.cycle(day="TUE", start="08:00")
        blocked = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertIn("occupied", blocked.error)
        self.assertTrue(CycleChangeProposal.objects.filter(pk=blocked.pk, error__contains="already teaches").exists())

    def test_ui_preview_rejects_occupied_room_with_different_teacher(self):
        self.refresh([(self.teacher, 1, 1), (self.other, 1, 1)])
        self.cycle(teacher=self.other, day='TUE', start='08:00')
        before = Allocation.objects.count()
        client = Client()
        client.force_login(self.user)
        url = reverse('course_cycles', kwargs={'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code})
        response = client.post(url, {**self.add_parameters(), 'operation': 'add', 'action': 'preview'}, follow=True)
        proposal = CycleChangeProposal.objects.latest('pk')
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertContains(response, 'selected room is occupied')
        self.assertNotContains(response, 'name="action" value="apply"')
        self.assertEqual(Allocation.objects.count(), before)
        client.post(url, {'action': 'apply', 'proposal': proposal.pk})
        self.assertEqual(Allocation.objects.count(), before)

    def test_available_placements_list_only_empty_rooms_for_the_selected_time(self):
        self.refresh([(self.teacher, 1, 1), (self.other, 1, 1)])
        self.cycle(teacher=self.other, day='TUE', start='08:00')
        other_room = Classroom.objects.create(
            name='Empty room', short_name='EMPTY', capacity=18, location=self.room.location,
        )
        self.roomset.classrooms.add(other_room)
        client = Client()
        client.force_login(self.user)
        response = client.post(reverse('course_cycles', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
        }), {'action': 'available_slots', 'operation': 'add',
             'activity': self.activity.pk, 'teacher': self.teacher.pk})
        self.assertEqual(response.status_code, 200)
        rooms_at_time = {slot['room_id'] for slot in response.json()['slots']
                         if slot['day'] == 'TUE' and slot['start'] == '08:00'}
        self.assertEqual(rooms_at_time, {other_room.pk})
        self.assertEqual(Allocation.objects.count(), 1)
        self.assertFalse(CycleChangeProposal.objects.exists())

    def test_available_placements_exclude_teacher_conflicts_in_every_room(self):
        self.refresh([(self.teacher, 2, 1)])
        self.cycle(day='TUE', start='08:00')
        other_room = Classroom.objects.create(
            name='Empty room', short_name='EMPTY', capacity=18, location=self.room.location,
        )
        self.roomset.classrooms.add(other_room)
        slots = self.reconcile().available_slots(self.activity, self.teacher)
        self.assertFalse(any(slot['day'] == 'TUE' and slot['start'] in ('07:00', '08:00', '09:00')
                             for slot in slots))
        self.assertTrue(any(slot['day'] == 'TUE' and slot['start'] == '10:00'
                            and slot['room_id'] == other_room.pk for slot in slots))

    def test_available_placements_include_nonpreferred_rooms_at_teacher_discretion(self):
        self.refresh([(self.teacher, 1, 1)])
        other_room = Classroom.objects.create(
            name='Discretionary room', short_name='CHOSEN', capacity=18, location=self.room.location,
        )
        self.roomset.classrooms.add(other_room)
        self.activity.required_rooms.add(self.room)
        self.assertFalse(self.activity.preferred_rooms(self.timetable).filter(pk=other_room.pk).exists())
        slots = self.reconcile().available_slots(self.activity, self.teacher)
        self.assertTrue(any(slot['day'] == 'TUE' and slot['start'] == '08:00'
                            and slot['room_id'] == other_room.pk for slot in slots))
        proposal = self.reconcile().preview('add', {**self.add_parameters(), 'room': other_room.pk})
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        applied = self.reconcile().apply(proposal)
        self.assertEqual(Allocation.objects.get(activityRealization=applied.realization).classroom_id,
                         other_room.pk)

    def test_room_booked_after_availability_response_cannot_be_applied(self):
        self.refresh([(self.teacher, 1, 1), (self.other, 1, 1)])
        reconciler = self.reconcile()
        slots = reconciler.available_slots(self.activity, self.teacher)
        self.assertTrue(any(slot['day'] == 'TUE' and slot['start'] == '08:00'
                            and slot['room_id'] == self.room.pk for slot in slots))
        proposal = reconciler.preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.cycle(teacher=self.other, day='TUE', start='08:00')
        with self.assertRaises(CycleBlocked):
            self.reconcile().apply(proposal)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'STALE')
        self.assertEqual(Allocation.objects.count(), 1)

    def test_available_placements_enforce_hard_time_windows(self):
        self.refresh([(self.teacher, 1, 1)])
        TeacherSchedulingWindow.objects.create(
            timetable=self.timetable, teacher=self.teacher, day='TUE',
            start='10:00', end='14:00', weight=100,
        )
        slots = self.reconcile().available_slots(self.activity, self.teacher)
        tuesday = [slot for slot in slots if slot['day'] == 'TUE']
        self.assertTrue(tuesday)
        self.assertTrue(all('10:00' <= slot['start'] <= '12:00' for slot in tuesday))

    def test_available_placements_request_cannot_select_another_teachers_entitlement(self):
        self.refresh([(self.teacher, 1, 1), (self.other, 1, 1)])
        client = Client()
        client.force_login(self.user)
        response = client.post(reverse('course_cycles', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
        }), {'action': 'available_slots', 'operation': 'add',
             'activity': self.activity.pk, 'teacher': self.other.pk})
        self.assertEqual(response.status_code, 400)
        self.assertNotIn('slots', response.json())
        self.assertFalse(Allocation.objects.exists())

    def test_ui_preview_rejects_teacher_overlap_in_another_room(self):
        self.refresh([(self.teacher, 2, 1)])
        self.cycle(day='TUE', start='08:00')
        room = Classroom.objects.create(
            name='Other lab', short_name='OTHER', capacity=18, location=self.room.location,
        )
        self.roomset.classrooms.add(room)
        client = Client()
        client.force_login(self.user)
        url = reverse('course_cycles', kwargs={'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code})
        response = client.post(url, {**self.add_parameters(), 'room': room.pk,
                                    'operation': 'add', 'action': 'preview'}, follow=True)
        self.assertEqual(CycleChangeProposal.objects.latest('pk').status, 'BLOCKED')
        self.assertContains(response, 'already teaches at this time')
        self.assertEqual(Allocation.objects.count(), 1)

    def test_hard_activity_type_time_restriction_blocks_new_cycle(self):
        self.refresh([(self.teacher, 1, 1)])
        ActivityTypeSchedulingRestriction.objects.create(
            timetable=self.timetable, activity_type='LV', day='TUE', start='09:00', weight=100,
        )
        proposal = self.reconcile().preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertFalse(Allocation.objects.exists())

    def test_hard_teacher_scheduling_window_blocks_new_cycle(self):
        self.refresh([(self.teacher, 1, 1)])
        TeacherSchedulingWindow.objects.create(
            timetable=self.timetable, teacher=self.teacher, day='TUE',
            start='10:00', end='12:00', weight=100,
        )
        proposal = self.reconcile().preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertFalse(Allocation.objects.exists())

    def test_existing_cycle_realization_window_is_enforced(self):
        self.refresh([(self.teacher, 1, 1)])
        realization = ActivityRealization.objects.create(activity=self.activity)
        realization.teachers.add(self.teacher)
        ActivityRealizationSchedulingWindow.objects.create(
            timetable=self.timetable, realization=realization, day='TUE',
            start='10:00', end='12:00', weight=100,
        )
        proposal = self.reconcile().preview('schedule', {**self.add_parameters(), 'realization': realization.pk})
        self.assertEqual(proposal.status, 'BLOCKED')
        self.assertFalse(Allocation.objects.exists())

    def test_realization_override_matches_solver_window_precedence(self):
        self.refresh([(self.teacher, 1, 1)])
        realization = ActivityRealization.objects.create(activity=self.activity)
        realization.teachers.add(self.teacher)
        TeacherSchedulingWindow.objects.create(
            timetable=self.timetable, teacher=self.teacher, day='TUE',
            start='10:00', end='12:00', weight=100,
        )
        ActivityRealizationSchedulingWindow.objects.create(
            timetable=self.timetable, realization=realization, day='TUE', unrestricted=True,
        )
        proposal = self.reconcile().preview('schedule', {**self.add_parameters(), 'realization': realization.pk})
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)

    def test_new_hard_time_restriction_invalidates_existing_preview(self):
        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        ActivityTypeSchedulingRestriction.objects.create(
            timetable=self.timetable, activity_type='LV', day='TUE', start='09:00', weight=100,
        )
        with self.assertRaises(CycleBlocked):
            self.reconcile().apply(proposal)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'STALE')
        self.assertFalse(Allocation.objects.exists())

    def test_suggestions_exclude_hard_time_restrictions(self):
        self.refresh([(self.teacher, 1, 1)])
        TeacherSchedulingWindow.objects.create(
            timetable=self.timetable, teacher=self.teacher, day='MON', unavailable=True, weight=100,
        )
        ActivityTypeSchedulingRestriction.objects.create(
            timetable=self.timetable, activity_type='LV', day='TUE', start='09:00', weight=100,
        )
        suggestions = self.reconcile().suggest_slots(self.activity, self.teacher)
        self.assertTrue(suggestions)
        self.assertFalse(any(slot['day'] == 'MON' for slot in suggestions))
        self.assertFalse(any(slot['day'] == 'TUE' and slot['start'] in ('08:00', '09:00')
                             for slot in suggestions))

    def test_soft_time_restrictions_do_not_block_manual_placement(self):
        self.refresh([(self.teacher, 1, 1)])
        ActivityTypeSchedulingRestriction.objects.create(
            timetable=self.timetable, activity_type='LV', day='TUE', start='09:00', weight=50,
        )
        TeacherSchedulingWindow.objects.create(
            timetable=self.timetable, teacher=self.teacher, day='TUE',
            start='10:00', end='12:00', weight=50,
        )
        proposal = self.reconcile().preview('add', self.add_parameters())
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)

    def test_teacher_unavailability_is_checked_and_legacy_onsite_flags_do_not_force_remote(self):
        self.refresh([(self.teacher, 1, 1)])
        TeacherTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher,
                                             day="TUE", start="08:00", duration=2, level="CANT")
        blocked = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertIn("unavailable", blocked.error)
        TeacherTimePreference.objects.all().delete()
        self.timetable.min_physical_cycle_percentage = 0
        self.timetable.save(update_fields=("min_physical_cycle_percentage",))
        TeacherSubjectCycles.objects.filter(teacher_code="A").update(cycles_on_site=0)
        proposal = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)

    def test_stale_proposal_is_not_applied_after_studis_revision_changes(self):
        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.refresh([(self.teacher, 2, 1)])
        with self.assertRaisesRegex(CycleBlocked, "fresh preview"):
            self.reconcile().apply(proposal)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, "STALE")
        self.assertEqual(ActivityRealization.objects.count(), 0)

    def test_stale_proposal_is_not_applied_after_group_or_allocation_changes(self):
        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview("add", self.add_parameters())
        self.group.size = 2
        self.group.save(update_fields=("size",))
        with self.assertRaisesRegex(CycleBlocked, "fresh preview"):
            self.reconcile().apply(proposal)
        self.assertEqual(ActivityRealization.objects.count(), 0)

    def test_teacher_tag_change_invalidates_an_existing_preview(self):
        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        tag = Tag.objects.create(name="Teacher restriction", description="")
        self.teacher.tags.add(tag)
        with self.assertRaisesRegex(CycleBlocked, "fresh preview"):
            self.reconcile().apply(proposal)
        self.assertEqual(ActivityRealization.objects.count(), 0)

    def test_backend_does_not_place_cycles_in_foreign_classroom_set(self):
        self.refresh([(self.teacher, 1, 1)])
        room = Classroom.objects.create(name="Foreign room", short_name="FR",
                                        capacity=18, location=self.room.location)
        self.activity.required_rooms.add(room)
        result = self.reconcile().preview("add", {**self.add_parameters(), "room": room.pk})
        self.assertEqual(result.status, "BLOCKED")
        self.assertIn("classroom set", result.error)
        self.assertEqual(ActivityRealization.objects.count(), 0)

    def test_retirement_reassigns_group_and_keeps_remaining_placement(self):
        self.refresh([(self.teacher, 1, 1)])
        old, _old_allocation = self.cycle(group=self.group)
        target, allocation = self.cycle(day="TUE", start="08:00")
        proposal = self.reconcile().preview("retire", {
            "activity": self.activity.pk, "teacher": self.teacher.pk, "realization": old.pk,
        })
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.assertEqual(proposal.plan["groups"], [{"group": self.group.pk, "from": old.pk, "to": target.pk}])
        applied = self.reconcile().apply(proposal)
        self.assertEqual(applied.status, "APPLIED")
        self.assertIsNone(applied.realization_id)
        self.assertFalse(ActivityRealization.objects.filter(pk=old.pk).exists())
        self.assertTrue(target.groups.filter(pk=self.group.pk).exists())
        allocation.refresh_from_db()
        self.assertEqual((allocation.day, allocation.start), ("TUE", "08:00"))
        self.assertEqual(self.group.students.count(), 1)

    def test_balanced_cycle_can_retire_after_studis_reduces_entitlement(self):
        lecture_type = LectureType.objects.create(short_name='P', name='Lecture', duration=2)
        lecture = Activity.objects.create(activityset=self.activityset, subject=self.subject,
                                           lecture_type=lecture_type, type='P', duration=2, name='Course lecture')
        lecture.groups.add(self.parent)
        students = [self.student]
        for index in range(4):
            student = Student.objects.create(studentId=f'BAL{index:05}', name='Balanced', surname=str(index))
            StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject, student=student,
                                             study=self.study, classyear=1, enrollment_type=4)
            students.append(student)
        self.parent.students.add(*students)
        self.group.students.add(*students[1:3])
        self.group.size = 3
        self.group.save(update_fields=['size'])
        second = Group.objects.create(groupset=self.groupset, parent=self.parent, size=2,
                                      short_name='1_BUN-RI_LV_02', name='Second lab group')
        second.students.add(*students[3:])
        self.activity.groups.add(second)
        source, _source_allocation = self.cycle(group=self.group)
        target, target_allocation = self.cycle(group=second, day='TUE')
        self.refresh([(self.teacher, 2, 1)])

        balancer = ExerciseGroupBalancer(self.timetable, self.subject.code)
        preview = balancer.preview()
        self.assertFalse(preview.error)
        self.assertEqual(sorted(preview.loads.values()), [2, 3])
        balancer.apply(preview.fingerprint)
        for realization in (source, target):
            realization.refresh_from_db()
            self.assertEqual(realization.intended_size, 18)

        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview('retire', {
            'activity': self.activity.pk, 'teacher': self.teacher.pk, 'realization': source.pk,
        })
        self.assertEqual(proposal.status, 'PREVIEW', proposal.error)
        self.reconcile().apply(proposal)
        self.assertFalse(ActivityRealization.objects.filter(pk=source.pk).exists())
        self.assertEqual(set(Student.objects.filter(groups__realizations=target).values_list('pk', flat=True)),
                         {student.pk for student in students})
        target.refresh_from_db()
        self.assertEqual(target.intended_size, 18)
        self.assertEqual(Allocation.objects.get(pk=target_allocation.pk).day, 'TUE')

    def test_retirement_moves_explicit_follower_attendance(self):
        self.refresh([(self.teacher, 1, 1)])
        old, _ = self.cycle()
        target, _ = self.cycle(day="TUE", start="08:00")
        self.student.follows.add(old)
        proposal = self.reconcile().preview("retire", {
            "activity": self.activity.pk, "teacher": self.teacher.pk, "realization": old.pk,
        })
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.reconcile().apply(proposal)
        self.assertEqual(list(self.student.follows.values_list("pk", flat=True)), [target.pk])

    def test_empty_cycle_with_no_groups_or_follows_can_retire(self):
        self.refresh([(self.teacher, 1, 1)])
        empty, _ = self.cycle()
        self.cycle(day="TUE", start="08:00")
        self.assertFalse(empty.groups.exists() or empty.followers.exists())
        proposal = self.reconcile().preview("retire", {
            "activity": self.activity.pk, "teacher": self.teacher.pk,
            "realization": empty.pk,
        })
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.assertEqual(proposal.plan["groups"], [])
        self.assertEqual(proposal.plan["follows"], [])
        self.reconcile().apply(proposal)
        self.assertFalse(ActivityRealization.objects.filter(pk=empty.pk).exists())

    def test_group_free_cycle_can_still_be_blocked_by_explicit_followers(self):
        self.refresh([(self.teacher, 1, 1)])
        old, _ = self.cycle()
        self.cycle(day="TUE", start="08:00")
        self.student.follows.add(old)
        other_subject = Subject.objects.create(code="OTHER", name="Other")
        p = LectureType.objects.create(name="Lecture", short_name="P", duration=2)
        lecture = Activity.objects.create(
            activityset=self.activityset, subject=other_subject, lecture_type=p,
            type="P", duration=2,
        )
        fixed = ActivityRealization.objects.create(activity=lecture)
        self.student.follows.add(fixed)
        Allocation.objects.create(
            timetable=self.timetable, activityRealization=fixed,
            classroom=self.room, day="TUE", start="08:00",
        )
        proposal = self.reconcile().preview("retire", {
            "activity": self.activity.pk, "teacher": self.teacher.pk, "realization": old.pk,
        })
        self.assertFalse(old.groups.exists())
        self.assertEqual(proposal.status, "BLOCKED")
        self.assertIn("explicitly assigned student", proposal.error)
        override = self.reconcile(self.manager_user).preview("retire", {
            "activity": self.activity.pk, "teacher": self.teacher.pk, "realization": old.pk,
            "allow_retirement_clashes": True,
        })
        self.assertEqual(override.status, "PREVIEW", override.error)
        self.assertEqual(override.plan["new_clashes"][0]["student"], self.student.pk)

    def test_manager_can_preview_and_confirm_specific_retirement_clashes(self):
        self.refresh([(self.teacher, 1, 1)])
        old, _ = self.cycle(group=self.group)
        target, _ = self.cycle(day="TUE", start="08:00")
        conflicting_subject = Subject.objects.create(code="OTHER", name="Other lecture")
        lecture_type = LectureType.objects.create(short_name="P", name="Lecture", duration=2)
        lecture = Activity.objects.create(
            activityset=self.activityset, subject=conflicting_subject,
            lecture_type=lecture_type, type="P", duration=2,
        )
        conflict_group = Group.objects.create(
            groupset=self.groupset, parent=self.parent, short_name="1_BUN-RI_OTHER", size=1,
        )
        conflict_group.students.add(self.student)
        other = ActivityRealization.objects.create(activity=lecture)
        other.groups.add(conflict_group)
        Allocation.objects.create(
            timetable=self.timetable, activityRealization=other,
            classroom=self.room, day="TUE", start="08:00",
        )
        parameters = {"activity": self.activity.pk, "teacher": self.teacher.pk, "realization": old.pk}
        blocked = self.reconcile().preview("retire", parameters)
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertIn("Group #", blocked.error)
        with self.assertRaises(PermissionDenied):
            self.reconcile().preview("retire", {**parameters, "allow_retirement_clashes": True})

        proposal = self.reconcile(self.manager_user).preview(
            "retire", {**parameters, "allow_retirement_clashes": True},
        )
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.assertEqual(proposal.plan["student_metrics_before"], [0, 0, 0])
        self.assertEqual(proposal.plan["student_metrics_after"], [1, 1, 120])
        self.assertEqual(len(proposal.plan["new_clashes"]), 1)
        clash = proposal.plan["new_clashes"][0]
        self.assertEqual(clash["student"], self.student.pk)
        self.assertEqual({clash["first"]["subject"], clash["second"]["subject"]}, {"CYCLE", "OTHER"})
        self.assertEqual(clash["minutes"], 120)

        client = Client()
        client.force_login(self.manager_user)
        url = reverse("course_cycles", kwargs={
            "timetable_slug": self.timetable.slug, "subject_code": self.subject.code,
        })
        page = client.get(url)
        self.assertContains(page, self.student.studentId)
        self.assertContains(page, "I accept the new student clashes")
        client.post(url, {"action": "apply", "proposal": proposal.pk})
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, "PREVIEW")
        self.assertTrue(ActivityRealization.objects.filter(pk=old.pk).exists())

        client.post(url, {"action": "apply", "proposal": proposal.pk,
                          "confirm_retirement_clashes": "on"})
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, "APPLIED", proposal.error)
        self.assertFalse(ActivityRealization.objects.filter(pk=old.pk).exists())
        self.assertTrue(target.groups.filter(pk=self.group.pk).exists())

    def test_retirement_blocks_if_remaining_capacity_is_insufficient(self):
        self.refresh([(self.teacher, 1, 1)])
        self.room.capacity = 1
        self.room.save(update_fields=("capacity",))
        old, _ = self.cycle(group=self.group)
        other_student = Student.objects.create(studentId="TST00002", name="Student", surname="Two")
        other_group = Group.objects.create(groupset=self.groupset, parent=self.parent, name="Full", short_name="1_BUN-RI_LV_02", size=1)
        other_group.students.add(other_student)
        self.activity.groups.add(other_group)
        self.cycle(day="TUE", start="08:00", group=other_group)
        proposal = self.reconcile().preview("retire", {
            "activity": self.activity.pk, "teacher": self.teacher.pk, "realization": old.pk,
        })
        self.assertEqual(proposal.status, "BLOCKED")
        self.assertIn("capacity", proposal.error)
        self.assertEqual(ActivityRealization.objects.count(), 2)

    def test_manager_transfer_preserves_groups_and_allocation(self):
        self.refresh([(self.teacher, 0, 1), (self.other, 1, 1)])
        old, allocation = self.cycle(group=self.group)
        params = {"activity": self.activity.pk, "teacher": self.teacher.pk,
                  "realization": old.pk, "replacement_teacher": self.other.pk}
        with self.assertRaises(PermissionDenied):
            self.reconcile().preview("transfer", params)
        proposal = self.reconcile(self.manager_user).preview("transfer", params)
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.reconcile(self.manager_user).apply(proposal)
        self.assertEqual(list(old.teachers.values_list("pk", flat=True)), [self.other.pk])
        self.assertTrue(old.groups.filter(pk=self.group.pk).exists())
        self.assertEqual(Allocation.objects.get(pk=allocation.pk).start, "08:00")

    def test_fractional_add_is_one_co_taught_cycle_with_explicit_shares(self):
        self.refresh([(self.teacher, Decimal(".5"), 1), (self.other, Decimal(".5"), 1)])
        own = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(own.status, "BLOCKED")
        self.assertIn("manager", own.error)
        proposal = self.reconcile(self.manager_user).preview("add", self.add_parameters())
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        applied = self.reconcile(self.manager_user).apply(proposal)
        self.assertEqual(ActivityRealization.objects.count(), 1)
        self.assertEqual(set(applied.realization.teachers.values_list("pk", flat=True)), {self.teacher.pk, self.other.pk})
        self.assertEqual({tid: Decimal(value) for tid, value in applied.realization.cycle_metadata.shares.items()},
                         {str(self.teacher.pk): Decimal(".5"), str(self.other.pk): Decimal(".5")})

    def test_two_assistant_entitlements_are_one_joint_section(self):
        self.refresh([(self.teacher, 1, 2), (self.other, 1, 2)])
        proposal = self.reconcile(self.manager_user).preview("add", self.add_parameters())
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        applied = self.reconcile(self.manager_user).apply(proposal)
        self.assertEqual(applied.realization.intended_size, self.room.capacity)
        self.assertEqual(ActivityRealization.objects.count(), 1)
        self.assertEqual(applied.realization.cycle_metadata.instruction_type, 2)

    def test_manager_can_confirm_fractional_shares_for_existing_cycle(self):
        self.refresh([(self.teacher, Decimal(".5"), 1), (self.other, Decimal(".5"), 1)])
        realization = ActivityRealization.objects.create(activity=self.activity)
        realization.teachers.add(self.teacher, self.other)
        proposal = self.reconcile(self.manager_user).preview("shares", {
            "activity": self.activity.pk, "teacher": self.teacher.pk,
            "realization": realization.pk,
            "style": 1, "shares": {str(self.teacher.pk): "0.5", str(self.other.pk): "0.5"},
        })
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.reconcile(self.manager_user).apply(proposal)
        self.assertEqual(realization.cycle_metadata.shares, {
            str(self.teacher.pk): "0.5", str(self.other.pk): "0.5",
        })
        self.assertEqual(ActivityRealization.objects.count(), 1)

    def test_manager_can_retire_a_legacy_cycle_after_studis_removes_teacher(self):
        self.refresh([])
        realization = ActivityRealization.objects.create(activity=self.activity)
        realization.teachers.add(self.teacher)
        manager = self.reconcile(self.manager_user)
        shares = manager.preview("shares", {
            "activity": self.activity.pk, "teacher": self.teacher.pk,
            "realization": realization.pk,
            "style": 1, "shares": {str(self.teacher.pk): "1"},
        })
        self.assertEqual(shares.status, "PREVIEW", shares.error)
        manager.apply(shares)
        proposal = manager.preview("retire", {
            "activity": self.activity.pk, "teacher": self.teacher.pk,
            "realization": realization.pk,
        })
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        manager.apply(proposal)
        self.assertFalse(ActivityRealization.objects.filter(pk=realization.pk).exists())

    def test_manager_can_transfer_fractional_credit_without_moving_allocation(self):
        third_user = User.objects.create_user("third", first_name="Third", last_name="Teacher")
        third = Teacher.objects.create(user=third_user, code="C")
        self.refresh([(self.teacher, 0, 1), (self.other, Decimal(".5"), 1), (third, Decimal(".5"), 1)])
        realization, allocation = self.cycle()
        realization.teachers.add(self.other)
        ExerciseCycleMetadata.objects.create(
            realization=realization, instruction_type=1,
            shares={str(self.teacher.pk): "0.5", str(self.other.pk): "0.5"},
        )
        proposal = self.reconcile(self.manager_user).preview("transfer", {
            "activity": self.activity.pk, "realization": realization.pk,
            "teacher": self.teacher.pk, "replacement_teacher": third.pk,
        })
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.reconcile(self.manager_user).apply(proposal)
        self.assertEqual(set(realization.teachers.values_list("pk", flat=True)), {self.other.pk, third.pk})
        self.assertEqual(Allocation.objects.get(pk=allocation.pk).start, "08:00")

    def test_slot_suggestions_include_unallocated_cycle_when_selected(self):
        self.refresh([(self.teacher, 1, 1)])
        realization = ActivityRealization.objects.create(activity=self.activity)
        realization.teachers.add(self.teacher)
        realization.groups.add(self.group)
        slots = self.reconcile().suggest_slots(self.activity, self.teacher, realization=realization, limit=3)
        self.assertTrue(slots)
        self.assertTrue(any(slot["students"] >= 1 for slot in slots))

    def test_replay_does_not_create_another_cycle(self):
        self.refresh([(self.teacher, 1, 1)])
        proposal = self.reconcile().preview("add", self.add_parameters())
        self.reconcile().apply(proposal)
        with self.assertRaises(CycleBlocked):
            self.reconcile().apply(proposal)
        self.assertEqual(ActivityRealization.objects.count(), 1)

    def test_slot_suggestions_only_offer_available_teacher_slots(self):
        self.refresh([(self.teacher, 1, 1)])
        TeacherTimePreference.objects.create(preferenceset=self.prefset, teacher=self.teacher,
                                             day="MON", start="07:00", duration=15, level="CANT")
        slots = self.reconcile().suggest_slots(self.activity, self.teacher, limit=2)
        self.assertTrue(slots)
        self.assertTrue(all(slot["day"] != "MON" for slot in slots))

    def test_teacher_page_preview_and_apply_http_flow(self):
        self.refresh([(self.teacher, 2, 1)])
        self.cycle()
        self.client.force_login(self.user, backend="django.contrib.auth.backends.ModelBackend")
        url = reverse("course_cycles", kwargs={"timetable_slug": self.timetable.slug, "subject_code": self.subject.code})
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Refresh this course from Studis")
        self.assertEqual(len(page.context["form"].fields["operation"].choices), 3)
        response = self.client.post(url, {"action": "preview", "operation": "add", **self.add_parameters()})
        self.assertEqual(response.status_code, 302)
        proposal = CycleChangeProposal.objects.get()
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.assertEqual(ActivityRealization.objects.count(), 1)
        response = self.client.post(url, {"action": "apply", "proposal": proposal.pk})
        self.assertEqual(response.status_code, 302)
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, "APPLIED")
        self.assertEqual(ActivityRealization.objects.count(), 2)
        self.assertContains(self.client.get(url), "Applied")

    def test_anonymous_and_unassigned_users_cannot_edit_course(self):
        url = reverse("course_cycles", kwargs={"timetable_slug": self.timetable.slug, "subject_code": self.subject.code})
        self.assertEqual(self.client.get(url).status_code, 302)
        outsider = User.objects.create_user("outsider")
        self.client.force_login(outsider, backend="django.contrib.auth.backends.ModelBackend")
        self.assertEqual(self.client.get(url).status_code, 404)
        response = self.client.post(url, {"action": "refresh"})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(CycleSourceSnapshot.objects.exists())

    def test_teacher_cannot_submit_other_teachers_proposal_or_configure_term(self):
        self.refresh([(self.teacher, 1, 1), (self.other, 1, 1)])
        self.client.force_login(self.user, backend="django.contrib.auth.backends.ModelBackend")
        url = reverse("course_cycles", kwargs={"timetable_slug": self.timetable.slug, "subject_code": self.subject.code})
        response = self.client.post(url, {"action": "preview", "operation": "add", **self.add_parameters(teacher=self.other)})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(CycleChangeProposal.objects.exists())
        other_proposal = self.reconcile(self.other_user).preview("add", self.add_parameters(teacher=self.other))
        response = self.client.post(url, {"action": "apply", "proposal": other_proposal.pk})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(ActivityRealization.objects.count(), 0)
        dashboard = reverse("cycle_dashboard", kwargs={"timetable_slug": self.timetable.slug})
        self.assertEqual(self.client.post(dashboard, {"year": 2026, "semester": 2, "timetable_set": self.ttset.pk}).status_code, 403)

    def test_course_manager_has_exception_dashboard_and_transfer_workflow(self):
        self.refresh([(self.teacher, 0, 1), (self.other, 1, 1)])
        realization, _ = self.cycle()
        blocked = self.reconcile(self.manager_user).preview("add", self.add_parameters())
        self.assertEqual(blocked.status, "BLOCKED")
        self.client.force_login(self.manager_user, backend="django.contrib.auth.backends.ModelBackend")
        dashboard = reverse("cycle_dashboard", kwargs={"timetable_slug": self.timetable.slug})
        self.assertContains(self.client.get(dashboard), blocked.error)
        url = reverse("course_cycles", kwargs={"timetable_slug": self.timetable.slug, "subject_code": self.subject.code})
        response = self.client.post(url, {"action": "preview", "operation": "transfer",
                                         "activity": self.activity.pk, "teacher": self.teacher.pk,
                                         "realization": realization.pk, "replacement_teacher": self.other.pk})
        self.assertEqual(response.status_code, 302)
        proposal = CycleChangeProposal.objects.filter(operation="transfer").get()
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        self.assertEqual(self.client.post(url, {"action": "apply", "proposal": proposal.pk}).status_code, 302)
        self.assertEqual(list(realization.teachers.values_list("pk", flat=True)), [self.other.pk])

    def test_csrf_is_required_for_teacher_refresh(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user, backend="django.contrib.auth.backends.ModelBackend")
        url = reverse("course_cycles", kwargs={"timetable_slug": self.timetable.slug, "subject_code": self.subject.code})
        self.assertEqual(client.get(url).status_code, 200)
        self.assertEqual(client.post(url, {"action": "refresh"}).status_code, 403)
        self.assertFalse(CycleSourceSnapshot.objects.exists())
