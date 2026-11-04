from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import DatabaseError, connection, connections, transaction
from django.test import TestCase, TransactionTestCase

from frinajave.models import CycleSourceSnapshot, TeacherSubjectCycles
from friprosveta.cycle_forms import CycleChangeForm
from friprosveta.models import Activity, CycleChangeProposal, ExerciseCycleMetadata, LectureType, Student, StudentEnrollment, Subject
from friprosveta.services.automatic_cycle_placement import AutomaticCyclePlacer
from friprosveta.services.cycle_reconciliation import CycleBlocked, CycleReconciler
from friprosveta.services.group_assignment_safety import TimetableOperationBusy
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import ActivityRealization, Allocation, Group, Teacher


class AutomaticCyclePlacementTests(CycleReconciliationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.operator = User.objects.create_user('batch-operator', is_staff=True)

    def batch(self, **kwargs):
        return AutomaticCyclePlacer(self.timetable, self.operator, **kwargs)

    def prosto(self):
        return Teacher.objects.create(
            code='000001', user=User.objects.create_user('prosto', first_name='PROSTO', last_name='PROSTO'),
        )

    def test_studis_exercises_without_an_activity_are_reported_in_default_and_filtered_runs(self):
        self.refresh([(self.teacher, 3, 1)])
        lecture_type = LectureType.objects.create(short_name='P', name='Lecture', duration=3)
        self.activity.type = 'P'
        self.activity.lecture_type = lecture_type
        self.activity.save(update_fields=['type', 'lecture_type'])
        for subjects in ([], ['CYCLE']):
            with self.subTest(subjects=subjects):
                result = self.batch(subjects=subjects).run()
                self.assertEqual(result.subjects_checked, 1)
                self.assertFalse(result.placements)
                self.assertEqual(len(result.unresolved), 1)
                self.assertEqual(result.unresolved[0]['type'], 'LV')
                self.assertIn('no activity of this type', result.unresolved[0]['reason'])
        self.assertEqual(Activity.objects.count(), 1)
        self.assertFalse(ActivityRealization.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())

    def test_missing_activity_diagnostic_validates_the_configured_studis_revision(self):
        self.refresh([(self.teacher, 3, 1)])
        self.activity.type = 'P'
        self.activity.save(update_fields=['type'])
        TeacherSubjectCycles.objects.filter(subject_code='CYCLE').update(cycles=4)
        result = self.batch().run()
        self.assertEqual(len(result.unresolved), 1)
        self.assertIn('Studis revision', result.unresolved[0]['reason'])

    def test_unknown_teacher_uses_prosto_preserves_source_and_is_repeatable(self):
        prosto = self.prosto()
        self.refresh([(SimpleNamespace(code='MISSING'), 1, 1)])
        source_rows = list(TeacherSubjectCycles.objects.order_by('pk').values())
        snapshots = list(CycleSourceSnapshot.objects.order_by('pk').values())
        preview = self.batch().run()
        self.assertEqual(len(preview.placements), 1, preview.unresolved)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 1, result.unresolved)
        realization = self.activity.realizations.get()
        self.assertEqual(list(realization.teachers.all()), [prosto])
        self.assertEqual(realization.cycle_metadata.shares, {str(prosto.pk): '1'})
        proposal = CycleChangeProposal.objects.get(status='APPLIED')
        self.assertIn(['MISSING', prosto.pk], proposal.before['teacher_resolution'])
        again = self.batch().run(apply=True)
        self.assertFalse(again.placements or again.unresolved)
        self.assertEqual(list(TeacherSubjectCycles.objects.order_by('pk').values()), source_rows)
        self.assertEqual(list(CycleSourceSnapshot.objects.order_by('pk').values()), snapshots)
        self.assertFalse(Teacher.objects.filter(code='MISSING').exists())

    def test_known_teacher_is_preferred_to_prosto(self):
        prosto = self.prosto()
        self.refresh([(self.teacher, 1, 1)])
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 1, result.unresolved)
        self.assertEqual(list(self.activity.realizations.get().teachers.all()), [self.teacher])
        self.assertFalse(prosto.activity_realizations.exists())

    def test_existing_unallocated_prosto_cycle_uses_missing_teachers_entitlement(self):
        prosto = self.prosto()
        self.refresh([(SimpleNamespace(code='MISSING'), 1, 1)])
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.teachers.add(prosto)
        waiting.groups.add(self.group)
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 1, result.unresolved)
        self.assertEqual(result.placements[0]['operation'], 'schedule')
        self.assertEqual(result.placements[0]['realization'], waiting.pk)
        self.assertEqual(list(waiting.teachers.all()), [prosto])
        self.assertFalse(self.batch().run(apply=True).placements)

    def test_importing_real_teacher_invalidates_pending_placeholder_preview(self):
        prosto = self.prosto()
        self.refresh([(SimpleNamespace(code='MISSING'), 1, 1)])
        reconciler = CycleReconciler(self.timetable, self.subject, self.operator)
        proposal = reconciler.preview_automatic(self.activity, prosto)
        real_teacher = Teacher.objects.create(code='MISSING', user=User.objects.create_user('now-imported'))
        with self.assertRaisesMessage(CycleBlocked, 'changed'):
            reconciler.apply(proposal)
        self.assertFalse(Allocation.objects.exists())
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, 'STALE')
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 1, result.unresolved)
        self.assertEqual(list(self.activity.realizations.get().teachers.all()), [real_teacher])

    def test_missing_teacher_billing_and_form_choices_use_prosto(self):
        prosto = self.prosto()
        self.refresh([(SimpleNamespace(code='MISSING'), '1.5', 1)])
        reconciler = CycleReconciler(self.timetable, self.subject, self.operator)
        _snapshot, summaries, _warnings = reconciler.summary()
        item = summaries[0]['items'][0]
        self.assertEqual(item['teacher'], prosto)
        self.assertEqual(item['billing'], Decimal('1.5'))
        self.assertEqual(item['entitlement'], Decimal(2))
        form = CycleChangeForm(reconciler=reconciler)
        self.assertEqual(list(form.fields['teacher'].queryset), [prosto])

    def test_unknown_teacher_without_prosto_is_reported(self):
        self.refresh([(SimpleNamespace(code='MISSING'), 1, 1)])
        result = self.batch().run()
        self.assertFalse(result.placements)
        self.assertIn('Unknown local teacher code: MISSING', result.unresolved[0]['reason'])
        self.assertFalse(Allocation.objects.exists())

    def test_canonical_prosto_is_preferred_to_external_namesake(self):
        Teacher.objects.create(code='EXT-000001', user=User.objects.create_user(
            'external-prosto', first_name='Prosto', last_name='Prosto',
        ))
        prosto = self.prosto()
        self.refresh([(SimpleNamespace(code='MISSING'), 1, 1)])
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 1, result.unresolved)
        self.assertEqual(list(self.activity.realizations.get().teachers.all()), [prosto])

    def test_multiple_missing_teachers_share_prosto_without_duplicating_entitlement(self):
        waiting, _group = self.two_needed_cycles()
        prosto = self.prosto()
        waiting.teachers.set([prosto])
        self.refresh([(SimpleNamespace(code='MISSING_A'), 1, 1), (SimpleNamespace(code='MISSING_B'), 1, 1)])
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 2, result.unresolved)
        self.assertFalse(result.unresolved)
        for realization in self.activity.realizations.all():
            self.assertEqual(list(realization.teachers.all()), [prosto])
        again = self.batch().run(apply=True)
        self.assertFalse(again.placements or again.unresolved)

    def two_needed_cycles(self):
        self.refresh([(self.teacher, 2, 1)])
        self.group.size = 18
        self.group.save(update_fields=['size'])
        student = Student.objects.create(studentId='BATCH002', name='Second', surname='Student')
        StudentEnrollment.objects.create(groupset=self.groupset, subject=self.subject, student=student,
                                         study=self.study, classyear=1, enrollment_type=4)
        group = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                      short_name='1_BUN-RI_LV_02', name='Second group', size=18)
        group.students.add(student)
        self.activity.groups.add(group)
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.teachers.add(self.teacher)
        waiting.groups.add(self.group)
        return waiting, group

    def test_preview_simulates_all_cycles_together_and_rolls_back_every_change(self):
        waiting, group = self.two_needed_cycles()
        before = list(ActivityRealization.objects.order_by('pk').values())
        links = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        result = self.batch().run()
        self.assertEqual([item['operation'] for item in result.placements], ['schedule', 'add'])
        self.assertFalse(result.unresolved)
        self.assertEqual(len({(p['day'], p['start'], p['room']) for p in result.placements}), 2)
        self.assertEqual(list(ActivityRealization.objects.order_by('pk').values()), before)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), links)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())
        self.assertFalse(ExerciseCycleMetadata.objects.exists())
        self.assertFalse(group.realizations.exists())

    def test_preview_does_not_use_the_apply_locking_path(self):
        self.two_needed_cycles()
        with patch.object(CycleReconciler, 'apply', side_effect=AssertionError('Preview must not call Apply')):
            result = self.batch().run()
        self.assertEqual(len(result.placements), 2)
        self.assertFalse(Allocation.objects.exists())

    def test_apply_places_existing_and_new_cycles_and_rerun_is_a_noop(self):
        waiting, group = self.two_needed_cycles()
        preview = self.batch().run()
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 2)
        self.assertFalse(result.unresolved)
        self.assertEqual(result.placements[0]['realization'], waiting.pk)
        self.assertTrue(group.realizations.filter(allocations__timetable=self.timetable).exists())
        self.assertEqual(CycleChangeProposal.objects.filter(status='APPLIED', applied_by=self.operator).count(), 2)
        details = lambda run: [(p['subject'], p['type'], p['operation'], p['day'], p['start'], p['room'], p['groups'])
                               for p in run.placements]
        self.assertEqual(details(result), details(preview))
        before = list(Allocation.objects.order_by('pk').values())
        again = self.batch().run(apply=True)
        self.assertFalse(again.placements or again.unresolved)
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), before)

    def second_subject(self, *, code='SECOND'):
        subject = Subject.objects.create(code=code, name='Other course')
        activity = Activity.objects.create(activityset=self.activityset, subject=subject, lecture_type=self.lt,
                                            name='Other labs', type='LV', duration=2)
        activity.locations.add(self.room.location)
        activity.teachers.add(self.teacher)
        group = Group.objects.create(groupset=self.groupset, parent=self.parent,
                                      short_name='1_BUN-RI_' + code, name='Other course group', size=1)
        group.students.add(self.student)
        activity.groups.add(group)
        StudentEnrollment.objects.create(groupset=self.groupset, subject=subject, student=self.student,
                                         study=self.study, classyear=1, enrollment_type=4)
        TeacherSubjectCycles.objects.create(timetable_set=self.ttset, subject_code=code, teacher_code=self.teacher.code,
                                             lecture_type=self.lt.pk, instruction_type=1, cycles=1)
        CycleSourceSnapshot.objects.create(timetable_set=self.ttset, subject_code=code, year=2026, semester=1,
                                            revision='second-course',
                                            entries=[{'teacher': self.teacher.code, 'type': 'LV', 'style': 1, 'cycles': '1'}])
        return activity

    def test_courses_share_occupancy_and_existing_allocations_are_preserved(self):
        self.refresh([(self.teacher, 1, 1)])
        second = self.second_subject()
        existing, allocation = self.cycle(group=self.group)
        before = dict(Allocation.objects.filter(pk=allocation.pk).values().get())
        result = self.batch().run(apply=True)
        self.assertEqual(result.subjects_checked, 2)
        self.assertEqual([p['subject'] for p in result.placements], [second.subject.code])
        self.assertEqual(dict(Allocation.objects.filter(pk=allocation.pk).values().get()), before)
        placed = second.realizations.get().allocations.get()
        self.assertTrue(placed.day != allocation.day or placed.start >= allocation.end or placed.end <= allocation.start)
        self.assertTrue(existing.groups.filter(pk=self.group.pk).exists())

    def test_preview_reserves_proposed_slots_between_courses(self):
        self.refresh([(self.teacher, 1, 1)])
        self.second_subject()
        result = self.batch().run()
        self.assertEqual(len(result.placements), 2)
        self.assertFalse(result.unresolved)
        first, second = result.placements
        self.assertTrue(first['day'] != second['day'] or
                        abs(int(first['start'][:2]) - int(second['start'][:2])) >= 2)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())

    def test_batch_places_fractional_teaching_team_as_one_cycle(self):
        self.refresh([(self.teacher, '0.5', 1), (self.other, '0.5', 1)])
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 1)
        self.assertFalse(result.unresolved)
        realization = self.activity.realizations.get()
        self.assertEqual(set(realization.teachers.values_list('pk', flat=True)), {self.teacher.pk, self.other.pk})
        self.assertEqual(realization.cycle_metadata.instruction_type, 1)

    def test_batch_tries_a_larger_authorized_style_when_the_first_cannot_fit(self):
        self.refresh([(self.teacher, 1, 1), (self.teacher, 1, 3)])
        self.room.capacity = 30
        self.room.save(update_fields=['capacity'])
        students = Student.objects.bulk_create([
            Student(studentId=f'STYLE{index:03}', name='Student', surname=str(index))
            for index in range(18)
        ])
        StudentEnrollment.objects.bulk_create([
            StudentEnrollment(groupset=self.groupset, subject=self.subject, student=student,
                              study=self.study, classyear=1, enrollment_type=4)
            for student in students
        ])
        self.group.students.add(*students)
        self.group.size = 19
        self.group.save(update_fields=['size'])

        preview = self.batch().run()
        self.assertEqual(len(preview.placements), 1, preview.unresolved)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())
        result = self.batch().run(apply=True)
        self.assertEqual(len(result.placements), 1, result.unresolved)
        # The remaining single-assistant entitlement still cannot fit this group.
        self.assertEqual(len(result.unresolved), 1)
        proposal = CycleChangeProposal.objects.get(status='APPLIED')
        self.assertEqual(proposal.parameters['unit'], proposal.plan['unit'])
        self.assertEqual(proposal.realization.cycle_metadata.instruction_type, 3)
        self.assertEqual(proposal.realization.groups.get().students.count(), 19)
        for key in ('operation', 'day', 'start', 'room', 'groups'):
            self.assertEqual(preview.placements[0][key], result.placements[0][key])
        self.assertFalse(self.batch().run(apply=True).placements)

    def test_interrupted_preview_rolls_back_earlier_simulated_placements(self):
        waiting, _group = self.two_needed_cycles()
        original_simulate = AutomaticCyclePlacer._simulate
        calls = []

        def interrupted(reconciler, proposal):
            calls.append(proposal)
            if len(calls) == 2:
                raise RuntimeError('Simulation interrupted.')
            return original_simulate(reconciler, proposal)

        with patch.object(AutomaticCyclePlacer, '_simulate', side_effect=interrupted):
            with self.assertRaisesRegex(RuntimeError, 'Simulation interrupted'):
                self.batch().run()
        self.assertEqual(len(calls), 2)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())
        self.assertEqual(list(self.activity.realizations.values_list('pk', flat=True)), [waiting.pk])

    def test_failed_simulation_rolls_back_its_candidate_before_continuing(self):
        waiting, _group = self.two_needed_cycles()
        reconciler = CycleReconciler(self.timetable, self.subject, self.operator)
        proposal = reconciler.preview_automatic(self.activity, self.teacher)
        before = list(ActivityRealization.objects.order_by('pk').values())
        links = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        with patch.object(reconciler, '_metrics', return_value=[9, 9, 9]):
            with self.assertRaisesMessage(CycleBlocked, 'Timetable changed during preview'):
                AutomaticCyclePlacer._simulate(reconciler, proposal)
        self.assertEqual(list(ActivityRealization.objects.order_by('pk').values()), before)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), links)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(ExerciseCycleMetadata.objects.exists())
        simulated = AutomaticCyclePlacer._simulate(reconciler, proposal)
        self.assertEqual(simulated.realization_id, waiting.pk)
        self.assertTrue(Allocation.objects.filter(activityRealization=waiting).exists())

    def test_simulation_rejects_changed_inputs_even_without_new_student_clashes(self):
        waiting, _group = self.two_needed_cycles()
        reconciler = CycleReconciler(self.timetable, self.subject, self.operator)
        proposal = reconciler.preview_automatic(self.activity, self.teacher)
        self.group.size = self.room.capacity + 1
        self.group.save(update_fields=['size'])
        with self.assertRaisesMessage(CycleBlocked, 'Timetable changed during preview'):
            AutomaticCyclePlacer._simulate(reconciler, proposal)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(ExerciseCycleMetadata.objects.exists())
        waiting.refresh_from_db()
        self.assertEqual(waiting.intended_size, 0)

    def test_interrupted_apply_resumes_without_replacing_the_successful_cycle(self):
        self.two_needed_cycles()
        original_apply = CycleReconciler.apply
        calls = []

        def interrupted(reconciler, proposal):
            calls.append(proposal)
            if len(calls) == 2:
                raise TimetableOperationBusy('Retry later.')
            return original_apply(reconciler, proposal)

        with patch.object(CycleReconciler, 'apply', autospec=True, side_effect=interrupted):
            with self.assertRaises(TimetableOperationBusy):
                self.batch().run(apply=True)
        first = Allocation.objects.get()
        placement = (first.pk, first.day, first.start, first.classroom_id)
        resumed = self.batch().run(apply=True)
        self.assertEqual(len(resumed.placements), 1)
        self.assertFalse(resumed.unresolved)
        first.refresh_from_db()
        self.assertEqual((first.pk, first.day, first.start, first.classroom_id), placement)
        self.assertEqual(Allocation.objects.count(), 2)
        self.assertEqual(CycleChangeProposal.objects.filter(status='APPLIED').count(), 2)

    def test_unplaceable_course_is_reported_and_other_courses_continue(self):
        self.refresh([(self.teacher, 1, 1)])
        self.activity.groups.clear()
        second = self.second_subject()
        result = self.batch().run(apply=True)
        self.assertEqual([p['subject'] for p in result.placements], [second.subject.code])
        self.assertEqual([p['subject'] for p in result.unresolved], [self.subject.code])
        self.assertIn('No safe placement', result.unresolved[0]['reason'])
        self.assertFalse(self.activity.realizations.exists())

    def test_subject_and_type_filters_are_respected(self):
        self.refresh([(self.teacher, 1, 1)])
        second = self.second_subject()
        result = self.batch(subjects=[self.subject.code]).run(apply=True)
        self.assertEqual(result.subjects_checked, 1)
        self.assertEqual(len(result.placements), 1)
        self.assertFalse(second.realizations.exists())
        self.assertFalse(self.batch(kinds=['AV']).run().placements)

    def test_missing_source_is_reported_and_preview_creates_no_history(self):
        result = self.batch().run()
        self.assertFalse(result.placements)
        self.assertIn('Refresh', result.unresolved[0]['reason'])
        self.assertFalse(CycleChangeProposal.objects.exists())

    def test_command_defaults_to_preview_and_requires_an_active_staff_actor(self):
        self.refresh([(self.teacher, 1, 1)])
        output = StringIO()
        call_command('place_missing_cycles', self.timetable.slug, '--user=batch-operator', stdout=output)
        self.assertIn('simulation rolled back', output.getvalue())
        self.assertFalse(Allocation.objects.exists())
        with self.assertRaisesRegex(CommandError, 'active staff'):
            call_command('place_missing_cycles', self.timetable.slug, '--user=' + self.user.username)
        with self.assertRaisesRegex(CommandError, 'No matching exercise'):
            call_command('place_missing_cycles', self.timetable.slug, '--user=batch-operator', '--subject=FOREIGN')
        applied = StringIO()
        call_command('place_missing_cycles', self.timetable.slug, '--user=batch-operator', '--apply', stdout=applied)
        self.assertIn('Applied: 1 course(s) checked, 1 cycle(s) placed', applied.getvalue())
        self.assertIn('proposal #', applied.getvalue())
        self.assertNotIn('cycle #None', applied.getvalue())

    def test_command_needs_no_user_and_preview_does_not_create_a_system_account(self):
        self.refresh([(self.teacher, 1, 1)])
        users_before = User.objects.count()
        output = StringIO()
        call_command('place_missing_cycles', self.timetable.slug, stdout=output)
        self.assertIn('1 cycle(s) placed', output.getvalue())
        self.assertEqual(User.objects.count(), users_before)
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())

        call_command('place_missing_cycles', self.timetable.slug, '--apply', stdout=StringIO())
        proposal = CycleChangeProposal.objects.get(status='APPLIED')
        actor = proposal.applied_by
        self.assertEqual(actor.username, '__urnik_automatic_cycles__')
        self.assertEqual(proposal.requested_by_id, actor.pk)
        self.assertFalse(actor.is_active)
        self.assertFalse(actor.has_usable_password())
        self.assertFalse(actor.is_superuser)
        call_command('place_missing_cycles', self.timetable.slug, '--apply', stdout=StringIO())
        self.assertEqual(User.objects.count(), users_before + 1)
        self.assertEqual(Allocation.objects.count(), 1)

    def test_same_placer_can_preview_then_apply_with_a_system_actor(self):
        self.refresh([(self.teacher, 1, 1)])
        placer = AutomaticCyclePlacer(self.timetable)
        self.assertEqual(len(placer.run().placements), 1)
        self.assertFalse(User.objects.filter(username='__urnik_automatic_cycles__').exists())
        self.assertEqual(len(placer.run(apply=True).placements), 1)

    def test_existing_account_is_not_modified_when_system_actor_name_collides(self):
        self.refresh([(self.teacher, 1, 1)])
        existing = User.objects.create_user('__urnik_automatic_cycles__', password='keep-password')
        before = list(User.objects.filter(pk=existing.pk).values())
        with self.assertRaisesRegex(CommandError, 'reserved automatic-cycle audit account'):
            call_command('place_missing_cycles', self.timetable.slug, '--apply')
        self.assertEqual(list(User.objects.filter(pk=existing.pk).values()), before)
        self.assertFalse(Allocation.objects.exists())

    def test_busy_apply_stops_with_a_retry_message(self):
        self.refresh([(self.teacher, 1, 1)])
        with patch('friprosveta.services.cycle_reconciliation.locked_timetable',
                   side_effect=TimetableOperationBusy('Another operation is running; retry later.')):
            with self.assertRaisesRegex(CommandError, 'retry later'):
                call_command('place_missing_cycles', self.timetable.slug, '--user=batch-operator', '--apply')
        self.assertFalse(Allocation.objects.exists())


@skipUnless(connection.vendor == 'postgresql', 'Requires PostgreSQL row locks')
class AutomaticCyclePreviewConcurrencyTests(CycleReconciliationFixtures, TransactionTestCase):
    two_needed_cycles = AutomaticCyclePlacementTests.two_needed_cycles
    second_subject = AutomaticCyclePlacementTests.second_subject

    def _assert_concurrent_deletion_is_reported(self, *, after_validation):
        self.refresh([(self.teacher, 1, 1)])
        first = self.second_subject(code='AAA')
        last = self.second_subject(code='ZZZ')
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.teachers.add(self.teacher)
        waiting.groups.add(self.group)
        waiting_id = waiting.pk
        edits = []

        def concurrent_delete():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '500ms'")
                    ActivityRealization.objects.get(pk=waiting_id).delete()
                return True
            finally:
                connections.close_all()

        target, method = ((CycleReconciler, '_commit') if after_validation
                          else (AutomaticCyclePlacer, '_simulate'))
        original = getattr(target, method)

        def simulate_with_deletion(reconciler, candidate):
            if reconciler.subject.pk == self.subject.pk and not edits:
                plan = candidate if after_validation else candidate.plan
                self.assertEqual(plan['operation'], 'schedule')
                self.assertEqual(plan['realization'], waiting_id)
                with ThreadPoolExecutor(max_workers=1) as pool:
                    edits.append(pool.submit(concurrent_delete).result(timeout=10))
            return original(reconciler, candidate)

        output = StringIO()
        with patch.object(target, method, autospec=True, side_effect=simulate_with_deletion):
            call_command('place_missing_cycles', self.timetable.slug, stdout=output)
        self.assertEqual(edits, [True])
        self.assertIn('AAA LV: add', output.getvalue())
        self.assertIn('ZZZ LV: add', output.getvalue())
        self.assertIn('UNRESOLVED CYCLE LV', output.getvalue())
        self.assertIn('Timetable changed during preview; rerun the command.', output.getvalue())
        self.assertIn('3 course(s) checked, 2 cycle(s) placed, 1 unresolved activity(s)', output.getvalue())
        self.assertFalse(ActivityRealization.objects.filter(pk=waiting_id).exists())
        self.assertFalse(first.realizations.exists() or last.realizations.exists())
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())
        self.assertFalse(ExerciseCycleMetadata.objects.exists())

    def test_deleted_cycle_is_reported_and_other_courses_continue(self):
        self._assert_concurrent_deletion_is_reported(after_validation=False)

    def test_cycle_deleted_after_simulation_validation_is_reported(self):
        self._assert_concurrent_deletion_is_reported(after_validation=True)

    def test_selected_cycle_cannot_be_deleted_between_loading_and_saving_it(self):
        self.refresh([(self.teacher, 1, 1)])
        waiting = ActivityRealization.objects.create(activity=self.activity)
        waiting.teachers.add(self.teacher)
        waiting.groups.add(self.group)
        outcomes = []
        original_save = ActivityRealization.save

        def concurrent_delete():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '300ms'")
                    ActivityRealization.objects.get(pk=waiting.pk).delete()
                return 'deleted'
            except DatabaseError as error:
                return getattr(error.__cause__, 'pgcode', None) or getattr(error.__cause__, 'sqlstate', None)
            finally:
                connections.close_all()

        def save_with_concurrent_delete(realization, *args, **kwargs):
            if realization.pk == waiting.pk and not outcomes:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    outcomes.append(pool.submit(concurrent_delete).result(timeout=10))
            return original_save(realization, *args, **kwargs)

        with patch.object(ActivityRealization, 'save', autospec=True, side_effect=save_with_concurrent_delete):
            result = AutomaticCyclePlacer(self.timetable).run()
        self.assertEqual(outcomes, ['55P03'])
        self.assertFalse(result.unresolved)
        self.assertEqual([p['realization'] for p in result.placements], [waiting.pk])
        waiting.refresh_from_db()
        self.assertEqual(waiting.intended_size, 0)
        self.assertEqual(list(waiting.groups.all()), [self.group])
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(ExerciseCycleMetadata.objects.exists())

    def test_other_edits_and_system_actor_creation_can_commit_between_previewed_cycles(self):
        waiting, _group = self.two_needed_cycles()
        unrelated = Student.objects.create(studentId='UNREL001', name='Unrelated', surname='Student')
        group = Group.objects.create(groupset=self.groupset, name='Unrelated group',
                                      short_name='UNRELATED', size=1)
        group.students.add(unrelated)
        outcomes = []
        original_search = CycleReconciler.automatic_placement

        def concurrent_edit():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '300ms'")
                    Student.objects.filter(pk=unrelated.pk).update(name='Edited concurrently')
                    Group.objects.filter(pk=group.pk).update(name='Edited concurrently')
                    # Another real run can obtain its audit actor while preview
                    # is still running, including the first-ever command run.
                    actor = AutomaticCyclePlacer._system_actor()
                return actor.pk
            except DatabaseError as error:
                return getattr(error.__cause__, 'pgcode', None) or getattr(error.__cause__, 'sqlstate', None)
            finally:
                connections.close_all()

        def search_with_concurrent_edit(reconciler, activity, teacher, **kwargs):
            if Allocation.objects.filter(timetable=self.timetable).exists() and not outcomes:
                with ThreadPoolExecutor(max_workers=1) as pool:
                    outcomes.append(pool.submit(concurrent_edit).result(timeout=10))
                self.assertIsInstance(outcomes[0], int, 'Preview blocked an unrelated edit: {}'.format(outcomes[0]))
            return original_search(reconciler, activity, teacher, **kwargs)

        with patch.object(CycleReconciler, 'automatic_placement', autospec=True, side_effect=search_with_concurrent_edit):
            result = AutomaticCyclePlacer(self.timetable).run()
        self.assertEqual(len(result.placements), 2)
        self.assertEqual(len(outcomes), 1)
        unrelated.refresh_from_db()
        group.refresh_from_db()
        self.assertEqual(unrelated.name, 'Edited concurrently')
        self.assertEqual(group.name, 'Edited concurrently')
        self.assertTrue(User.objects.filter(pk=outcomes[0], username='__urnik_automatic_cycles__').exists())
        self.assertFalse(User.objects.filter(username__startswith='__urnik_preview_').exists())
        self.assertEqual(list(self.activity.realizations.values_list('pk', flat=True)), [waiting.pk])
        self.assertFalse(Allocation.objects.exists())
        self.assertFalse(CycleChangeProposal.objects.exists())
        self.assertFalse(ExerciseCycleMetadata.objects.exists())
