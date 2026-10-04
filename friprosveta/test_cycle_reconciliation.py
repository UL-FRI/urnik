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
from friprosveta.services.cycle_reconciliation import CycleBlocked, CycleReconciler
from friprosveta.services.cycle_source import refresh_cycle_source
from friprosveta.cycle_views import course_cycles, cycle_dashboard
from timetable.models import (
    ActivityRealization, ActivitySet, Allocation, Classroom, ClassroomSet, Group,
    GroupSet, Location, PreferenceSet, Tag, Teacher, TeacherTimePreference, Timetable, TimetableSet,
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
        )
        self.ttset = TimetableSet.objects.create(slug=self.timetable.slug, name="Set")
        self.ttset.timetables.add(self.timetable)
        self.config = CycleReconciliationSettings.objects.create(
            timetable=self.timetable, timetable_set=self.ttset, year=2026, semester=1,
        )
        self.subject = Subject.objects.create(code="CYCLE", name="Exercise subject", short_name="CS")
        self.subject.managers.add(self.manager.pk)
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

    def source_client(self, entries, *, semester=1, include_other_semester=False):
        def entry(teacher, cycles, style):
            return {"delavec_sifra": teacher.code, "cikli_stevilo": str(cycles),
                    "tip_izvajanja": {"id": 3}, "cikli_dvojni": {"id": style} if style else None}
        offerings = [{"id": "2026-101", "sifra_predmeta": "CYCLE", "semester": semester}]
        cycles = [{"izvajanje_id": 101, "predmet_sifra": "CYCLE",
                   "izvajalci": [entry(*values) for values in entries]}]
        if include_other_semester:
            offerings.append({"id": "2026-102", "sifra_predmeta": "CYCLE", "semester": 2})
            cycles.append({"izvajanje_id": 102, "predmet_sifra": "CYCLE", "izvajalci": [entry(self.teacher, 99, 1)]})
        return SimpleNamespace(get_izvajanja=lambda: offerings, get_predmeti_cikli=lambda: cycles)

    def refresh(self, entries):
        return refresh_cycle_source(self.ttset, 2026, 1, subject_codes={"CYCLE"}, actor=self.user,
                                    client=self.source_client(entries))[0]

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

    def test_remote_cycle_is_limited_by_studis_onsite_split(self):
        self.refresh([(self.teacher, 1, 1)])
        remote = Classroom.objects.create(
            name="Virtual room", short_name="VIRTUAL", capacity=30,
            location=self.room.location, is_virtual=True,
        )
        self.roomset.classrooms.add(remote)
        blocked = self.reconcile().preview("add", {**self.add_parameters(), "room": remote.pk})
        self.assertEqual(blocked.status, "BLOCKED")
        self.assertIn("remote", blocked.error)
        self.timetable.min_physical_cycle_percentage = 0
        self.timetable.save(update_fields=("min_physical_cycle_percentage",))
        TeacherSubjectCycles.objects.filter(teacher_code="A").update(cycles_on_site=0)
        proposal = self.reconcile().preview("add", {**self.add_parameters(), "room": remote.pk})
        self.assertEqual(proposal.status, "PREVIEW", proposal.error)
        applied = self.reconcile().apply(proposal)
        self.assertTrue(Allocation.objects.get(activityRealization=applied.realization).classroom.is_virtual)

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

    def test_teacher_unavailability_and_source_onsite_limits_are_checked(self):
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
        blocked = self.reconcile().preview("add", self.add_parameters())
        self.assertIn("remaining entitlement is remote", blocked.error.lower())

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
