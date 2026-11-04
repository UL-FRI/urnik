from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from friprosveta import test_student_redistribution as redistribution_fixtures
from friprosveta import test_pad_exercise_cleanup as pad_fixtures
from friprosveta.models import Activity, CycleChangeProposal, LectureType, Student, StudentEnrollment, Subject
from friprosveta.services.cycle_reconciliation import CycleReconciler
from friprosveta.services.late_exercise_groups import LateExerciseGroupAssigner
from friprosveta.services.pad_exercise_cleanup import PadExerciseCleanup
from friprosveta.services.student_redistribution import StudentRedistributor
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from friprosveta.test_late_group_preparation import LateGroupPreparationFixtures
from timetable.models import ActivityRealization, Allocation, Classroom, Group, GroupTimePreference, PreferenceSet


class ClashPolicyTests(TestCase):
    setUp = redistribution_fixtures.StudentRedistributionTests.setUp
    subject = redistribution_fixtures.StudentRedistributionTests.subject
    group = redistribution_fixtures.StudentRedistributionTests.group
    place = redistribution_fixtures.StudentRedistributionTests.place
    blocked = redistribution_fixtures.StudentRedistributionTests.blocked

    def test_redistribution_does_not_trade_one_clash_for_another_without_acceptance(self):
        exercise = self.subject('SWAP', students=[self.first, self.second])
        self.place(exercise, self.group('1', self.first), 'MON', '08:00')
        self.place(exercise, self.group('2', self.second), 'TUE', '08:00')
        self.blocked('FIRST', self.first, 'MON', '08:00')
        self.blocked('SECOND', self.second, 'TUE', '08:00')
        self.blocked('NEW', self.first, 'TUE', '09:00')
        strict = StudentRedistributor(self.timetable).run(apply=True)
        self.assertFalse(strict.student_moves or strict.new_clashes)
        accepted = StudentRedistributor(self.timetable, allow_new_clashes=True).run(apply=True)
        self.assertEqual(accepted.before[0], 2)
        self.assertEqual(accepted.after[0], 1)
        self.assertEqual(len(accepted.new_clashes), 1)
        self.assertEqual(accepted.new_clashes[0]['student'], self.first.pk)

    def test_late_assignment_requires_acceptance_even_for_an_already_conflicted_student(self):
        exercise = self.subject('LATE', students=[self.first, self.second])
        target, _ = self.place(exercise, self.group('1', self.first), 'MON', '08:00')
        late = self.group('2', self.second)
        exercise.groups.add(late)
        self.blocked('ONE', self.second, 'MON', '08:00')
        self.blocked('TWO', self.second, 'MON', '08:00')
        self.assertFalse(LateExerciseGroupAssigner(self.timetable).run(apply=True).placements)
        preview = LateExerciseGroupAssigner(self.timetable, only_clash_free=False).run()
        self.assertEqual(preview.newly_affected_students, 0)
        self.assertEqual(len(preview.new_clashes), 2)
        with self.assertRaisesMessage(ValueError, '--accept-clashes'):
            LateExerciseGroupAssigner(self.timetable, only_clash_free=False).run(apply=True)
        result = LateExerciseGroupAssigner(self.timetable, accept_clashes=True).run(apply=True)
        self.assertEqual(result.placements, [(late.pk, target.pk, None)])

    def test_assignment_and_redistribution_respect_intended_section_capacity(self):
        exercise = self.subject('LIMIT', students=[self.first, self.second])
        target, _ = self.place(exercise, self.group('1', self.first), 'MON', '08:00')
        target.intended_size = 1
        target.save(update_fields=['intended_size'])
        late = self.group('2', self.second, size=2)
        exercise.groups.add(late)
        self.assertFalse(LateExerciseGroupAssigner(self.timetable).run().placements)
        self.place(exercise, late, 'TUE', '08:00')
        self.blocked('LATE_BLOCK', self.second, 'TUE', '08:00')
        self.blocked('FIRST_BLOCK', self.first, 'TUE', '08:00')
        self.assertFalse(StudentRedistributor(self.timetable).run().student_moves)

    def test_actual_capacity_counts_follow_overrides_consistently(self):
        exercise = self.subject('FOLLOW', students=[self.first, self.second])
        first, _ = self.place(exercise, self.group('1', self.first), 'MON', '08:00')
        second, _ = self.place(exercise, self.group('2', self.second), 'TUE', '08:00')
        self.first.follows.add(second)
        for world in (LateExerciseGroupAssigner(self.timetable), StudentRedistributor(self.timetable)):
            world._load()
            self.assertEqual(world._realization_loads(first.pk)[1], 0)
            self.assertEqual(world._realization_loads(second.pk)[1], 2)


class PreparationPolicyTests(LateGroupPreparationFixtures, TestCase):
    def test_parent_preparation_uses_lecture_clash_checks(self):
        self.group.students.add(self.late)
        lecture = ActivityRealization.objects.create(activity=self.lecture)
        lecture.groups.add(self.parent)
        Allocation.objects.create(timetable=self.timetable, activityRealization=lecture,
                                  classroom=self.room, day='MON', start='08:00')
        plan = self.preparer().run(apply=True)
        self.assertFalse(plan.parent_additions)
        self.assertTrue(any('student clashes' in row['reason'] for row in plan.warnings))
        self.assertFalse(self.parent.students.filter(pk=self.late.pk).exists())

    def test_partial_completion_keeps_remaining_students_placeable_on_later_cycles(self):
        original = Group.objects.create(groupset=self.groupset, parent=self.parent,
            name='Originally unplaced', short_name='1_BUN-RI_LV_PENDING', size=5)
        original.students.add(self.first, self.late)
        self.exercise.groups.add(original)
        plan = self.preparer().run(apply=True)
        self.assertEqual([row.students for row in plan.new_groups], [[self.late.pk]])
        self.assertEqual(plan.new_groups[0].parent_id, original.pk)
        self.assertEqual(original.students.count(), 2)
        self.assertFalse(self.preparer().run().new_groups)

    def test_partial_preparation_preserves_original_exercise_availability(self):
        self.test_partial_completion_keeps_remaining_students_placeable_on_later_cycles()
        preferences = PreferenceSet.objects.create(name='Rules', slug='partial-preparation')
        self.timetable.preferenceset = preferences
        self.timetable.save(update_fields=['preferenceset'])
        original = Group.objects.get(short_name='1_BUN-RI_LV_PENDING')
        GroupTimePreference.objects.create(preferenceset=preferences, group=original,
            level='CANT', weight=1, day='MON', start='08:00', duration=2)
        plan = LateExerciseGroupAssigner(self.timetable).run(apply=True)
        self.assertFalse(plan.placements)
        self.assertFalse(self.realization.groups.filter(students=self.late).exists())


class PadLinkClashPolicyTests(TestCase):
    setUp = pad_fixtures.PadExerciseCleanupTests.setUp
    place = pad_fixtures.PadExerciseCleanupTests.place

    def test_cleanup_detaches_exercises_and_shows_overlapping_pad_lectures(self):
        self.pad.students.add(self.student)
        other = Subject.objects.create(code='OTHER', name='Other')
        lecture = Activity.objects.create(activityset=self.activityset, subject=other,
            lecture_type=self.lecture.lecture_type, type='P', duration=2, name='Other')
        group = Group.objects.create(groupset=self.groupset, name='Existing', short_name='OTHER')
        group.students.add(self.student)
        self.place(lecture, group, 'MON', '08:00')
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(len(plan.lecture_links), 1)
        self.assertTrue(plan.exercise_links)
        self.assertFalse(plan.skipped)
        self.assertEqual(len(plan.new_clashes), 1)
        self.assertTrue(Student.attending([self.lecture_cycle.pk]).filter(pk=self.student.pk).exists())

    def test_complete_maintenance_restores_overlapping_pad_lectures_and_preview_rolls_back(self):
        other = Subject.objects.create(code='OTHER', name='Other')
        lecture = Activity.objects.create(activityset=self.activityset, subject=other,
            lecture_type=self.lecture.lecture_type, type='P', duration=2, name='Other')
        group = Group.objects.create(groupset=self.groupset, name='Other PAD', short_name='OTHER_PAD')
        lecture.groups.add(group)
        realization = self.place(lecture, None, 'MON', '08:00')
        enrollment = StudentEnrollment.objects.get(student=self.student)
        StudentEnrollment.objects.create(student=self.student, subject=other, groupset=self.groupset,
            study=enrollment.study, classyear=8, enrollment_type=5)
        allocations = list(Allocation.objects.order_by('pk').values())
        memberships = list(Student.groups.through.objects.order_by('pk').values())
        links = list(ActivityRealization.groups.through.objects.order_by('pk').values())
        call_command('maintain_published_timetable', self.timetable.slug, stdout=StringIO())
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), allocations)
        self.assertEqual(list(Student.groups.through.objects.order_by('pk').values()), memberships)
        self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), links)
        call_command('maintain_published_timetable', self.timetable.slug, '--apply', stdout=StringIO())
        for cycle in (self.lecture_cycle, realization):
            self.assertTrue(Student.attending([cycle.pk]).filter(pk=self.student.pk).exists())
        self.assertFalse(Student.attending([self.exercise_cycle.pk]).filter(pk=self.student.pk).exists())
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), allocations)
        memberships = list(Student.groups.through.objects.order_by('pk').values())
        call_command('maintain_published_timetable', self.timetable.slug, '--apply', stdout=StringIO())
        self.assertEqual(list(Student.groups.through.objects.order_by('pk').values()), memberships)


class PublishedMaintenanceTests(CycleReconciliationFixtures, TestCase):
    def test_preview_simulates_lecture_enrollment_before_cycle_placement_and_rolls_back(self):
        self.refresh([(self.teacher, 1, 1)])
        p = LectureType.objects.create(short_name='P', name='Lecture', duration=2)
        lecture = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=p, type='P', duration=2, name='Lecture')
        lecture.groups.add(self.parent)
        realization = ActivityRealization.objects.create(activity=lecture)
        realization.groups.add(self.parent)
        other_room = Classroom.objects.create(location=self.room.location, name='Lecture room', short_name='P', capacity=1)
        original = Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                                             classroom=other_room, day='MON', start='08:00')
        before = list(Student.groups.through.objects.values())
        users = get_user_model().objects.count()
        output = StringIO()
        call_command('maintain_published_timetable', self.timetable.slug, stdout=output)
        self.assertIn('Simulated 1 new cycle placements', output.getvalue())
        self.assertEqual(list(Student.groups.through.objects.values()), before)
        self.assertEqual(Allocation.objects.count(), 1)
        self.assertFalse(CycleChangeProposal.objects.exists())
        self.assertEqual(get_user_model().objects.count(), users)
        call_command('maintain_published_timetable', self.timetable.slug, '--apply', stdout=StringIO())
        self.assertTrue(self.parent.students.filter(pk=self.student.pk).exists())
        placed = Allocation.objects.get(activityRealization__activity=self.activity)
        self.assertFalse(placed.day == 'MON' and placed.start < '10:00' and placed.end > '08:00')
        self.assertEqual(CycleChangeProposal.objects.get(status='APPLIED').realization_id, placed.activityRealization_id)
        self.assertTrue(Allocation.objects.filter(pk=original.pk, day='MON', start='08:00', classroom=other_room).exists())
        after = list(Student.groups.through.objects.values())
        call_command('maintain_published_timetable', self.timetable.slug, '--apply', stdout=StringIO())
        self.assertEqual(list(Student.groups.through.objects.values()), after)
        self.assertEqual(Allocation.objects.count(), 2)

    def test_retirement_cannot_replace_a_preexisting_clash_without_confirmation(self):
        self.refresh([(self.teacher, 1, 1)])
        old, _ = self.cycle(group=self.group)
        self.cycle(day='TUE')
        other = Subject.objects.create(code='OTHER', name='Other')
        p = LectureType.objects.create(short_name='P', name='Lecture', duration=2)
        lecture = Activity.objects.create(activityset=self.activityset, subject=other,
            lecture_type=p, type='P', duration=2, name='Fixed')
        for day, start in (('MON', '08:00'), ('TUE', '09:00')):
            realization = ActivityRealization.objects.create(activity=lecture)
            group = Group.objects.create(groupset=self.groupset, short_name=f'OTHER_{day}', name='Fixed lecture', size=1)
            group.students.add(self.student)
            realization.groups.add(group)
            Allocation.objects.create(timetable=self.timetable, activityRealization=realization,
                                      classroom=self.room, day=day, start=start)
        args = dict(activity=self.activity.pk, teacher=self.teacher.pk, realization=old.pk)
        self.assertEqual(self.reconcile().preview('retire', args).status, 'BLOCKED')
        plan = CycleReconciler(self.timetable, self.subject, self.manager_user).preview(
            'retire', {**args, 'allow_retirement_clashes': True})
        self.assertEqual(plan.status, 'PREVIEW', plan.error)
        self.assertEqual(len(plan.plan['new_clashes']), 1)
        self.assertTrue(plan.plan['new_clashes'][0]['previously_affected'])

    def test_import_defaults_use_the_configured_studis_term(self):
        from friprosveta.studis_workflow_views import _default_form_data
        self.config.year = 2025
        self.config.semester = 1
        self.config.save(update_fields=['year', 'semester'])
        self.assertEqual(_default_form_data(self.timetable), {'year': '2025', 'semester_id': '1'})
