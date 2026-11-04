from datetime import datetime
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase
from django.urls import reverse
from django.contrib.auth.models import User

from friprosveta.models import Activity, LectureType, Student, StudentEnrollment, Study, Subject
from friprosveta.services.pad_exercise_cleanup import PadExerciseCleanup
from timetable.models import (
    ActivityRealization, ActivitySet, Allocation, Classroom, Group, GroupSet,
    GroupTimePreference, Location, PreferenceSet, Tag, TagTimePreference, Timetable,
)


class PadExerciseCleanupTests(TestCase):
    def setUp(self):
        self.groupset = GroupSet.objects.create(name="Groups", slug="pad-cleanup", created=datetime.now())
        self.activityset = ActivitySet.objects.create(name="Activities", slug="pad-cleanup")
        self.timetable = Timetable.objects.create(
            name="Winter", slug="pad-cleanup", groupset=self.groupset, activityset=self.activityset,
        )
        self.subject = Subject.objects.create(code="PADTEST", name="Course")
        p = LectureType.objects.create(short_name="P", name="Lecture", duration=2)
        lv = LectureType.objects.create(short_name="LV", name="Lab", duration=2)
        self.lecture = Activity.objects.create(
            activityset=self.activityset, subject=self.subject, lecture_type=p,
            type="P", duration=2, name="Lecture",
        )
        self.exercise = Activity.objects.create(
            activityset=self.activityset, subject=self.subject, lecture_type=lv,
            type="LV", duration=2, name="Lab",
        )
        location = Location.objects.create(name="Campus")
        self.room = Classroom.objects.create(name="Room", short_name="ROOM", capacity=30, location=location)
        self.regular = Group.objects.create(
            groupset=self.groupset, name="Regular", short_name="1_BUN-RI", size=1,
        )
        self.pad = Group.objects.create(
            groupset=self.groupset, name="PAD", short_name="PADTEST_PAD", size=1,
        )
        self.lecture.groups.add(self.pad, self.regular)
        self.student = Student.objects.create(studentId="TST00001", name="PAD", surname="One")
        pad_study = Study.objects.create(name="PAD", short_name="PAD")
        StudentEnrollment.objects.create(
            groupset=self.groupset, student=self.student, subject=self.subject,
            study=pad_study, classyear=8, enrollment_type=5,
        )
        self.child = Group.objects.create(
            groupset=self.groupset, parent=self.pad, name="PAD lab",
            short_name="PADTEST_PAD_LV_01", size=1,
        )
        self.child.students.add(self.student)
        self.exercise.groups.add(self.child)
        self.lecture_cycle = self.place(self.lecture, self.regular, "MON", "08:00")
        self.exercise_cycle = self.place(self.exercise, self.child, "TUE", "08:00")

    def place(self, activity, group, day, start):
        realization = ActivityRealization.objects.create(activity=activity)
        if group:
            realization.groups.add(group)
        Allocation.objects.create(
            timetable=self.timetable, activityRealization=realization,
            classroom=self.room, day=day, start=start,
        )
        return realization

    def test_preview_is_read_only_and_apply_preserves_allocations(self):
        original = list(Allocation.objects.order_by("pk").values())
        original_realizations = list(ActivityRealization.objects.order_by("pk").values())
        output = StringIO()
        call_command("reconcile_pad_exercises", self.timetable.slug, stdout=output)
        self.assertIn("1 PAD exercise link(s) to remove", output.getvalue())
        self.assertFalse(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())
        self.assertFalse(self.pad.students.exists())
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(plan.exercise_links, [(self.exercise_cycle.pk, self.child.pk)])
        self.assertEqual(plan.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
        self.assertEqual(len(plan.warnings), 1)
        self.assertTrue(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
        self.assertFalse(self.pad.students.exists())
        self.assertEqual(self.pad.size, 1)
        self.assertEqual(list(self.child.students.values_list("pk", flat=True)), [self.student.pk])
        self.assertEqual(list(Allocation.objects.order_by("pk").values()), original)
        self.assertEqual(list(ActivityRealization.objects.order_by("pk").values()), original_realizations)
        again = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertFalse(again.lecture_links or again.exercise_links)

    def test_pad_lecture_links_ignore_inherited_hard_availability(self):
        prefs = PreferenceSet.objects.create(name='PAD availability', slug='pad-availability')
        self.timetable.preferenceset = prefs
        self.timetable.save(update_fields=['preferenceset'])
        ancestor = Group.objects.create(groupset=self.groupset, short_name='PAD_ROOT', name='PAD parent')
        self.pad.parent = ancestor
        self.pad.save(update_fields=['parent'])
        self.pad.students.add(self.student)
        tag = Tag.objects.create(name='PAD restriction')
        tag.groups.add(ancestor)
        for kind in ('CANT', 'HATE', 'tag'):
            with self.subTest(kind=kind):
                if kind == 'tag':
                    restriction = TagTimePreference.objects.create(
                        preferenceset=prefs, tag=tag, level='CANT', weight=1,
                        day='MON', start='08:00', duration=2)
                else:
                    restriction = GroupTimePreference.objects.create(
                        preferenceset=prefs, group=ancestor, level=kind, weight=1,
                        day='MON', start='08:00', duration=2)
                before = list(ActivityRealization.groups.through.objects.order_by('pk').values())
                preview = PadExerciseCleanup(self.timetable).run()
                self.assertEqual(preview.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
                self.assertFalse(preview.skipped)
                self.assertEqual(list(ActivityRealization.groups.through.objects.order_by('pk').values()), before)
                applied = PadExerciseCleanup(self.timetable).run(apply=True)
                self.assertEqual(applied.lecture_links, preview.lecture_links)
                self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
                self.assertTrue(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())
                self.assertTrue(self.child.students.filter(pk=self.student.pk).exists())
                restriction.delete()
                self.exercise_cycle.groups.add(self.child)
                self.lecture_cycle.groups.remove(self.pad)

    def test_solver_setup_preview_and_apply_pad_cleanup(self):
        user = User.objects.create_superuser('pad-operator', 'operator@example.org', 'pw')
        self.client.force_login(user)
        url = reverse('post_allocation_workflows', kwargs={'timetable_slug': self.timetable.slug})
        options = {'workflow': 'reconcile_pad_exercises', 'subject_code': self.subject.code}
        preview = self.client.post(url, {**options, 'action': 'preview'})
        self.assertEqual(preview.status_code, 200)
        self.assertTrue(preview.context['succeeded'])
        self.assertEqual(preview.context['forms']['reconcile_pad_exercises']['subject_code'].value(), self.subject.code)
        self.assertContains(preview, '1 PAD exercise link(s) to remove')
        self.assertTrue(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
        self.assertFalse(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())
        applied = self.client.post(url, {**options, 'action': 'apply'})
        self.assertRedirects(applied, url, fetch_redirect_response=False)
        applied = self.client.get(url)
        self.assertContains(applied, '1 PAD exercise link(s) to remove')
        self.assertTrue(applied.context['succeeded'])
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
        self.assertTrue(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())

    def test_two_matching_lecture_cycles_both_receive_pad_parent(self):
        other = self.place(self.lecture, self.regular, "THU", "08:00")
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(set(plan.lecture_links), {
            (self.lecture_cycle.pk, self.pad.pk), (other.pk, self.pad.pk),
        })

    def test_unallocated_lecture_receives_pad_parent_too(self):
        waiting = ActivityRealization.objects.create(activity=self.lecture)
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertIn((waiting.pk, self.pad.pk), plan.lecture_links)
        self.assertTrue(waiting.groups.filter(pk=self.pad.pk).exists())

    def test_single_empty_lecture_cycle_can_receive_pad_parent(self):
        self.lecture_cycle.groups.remove(self.regular)
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(plan.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())

    def test_unallocated_exercise_pad_links_are_removed_without_deleting_cycle(self):
        waiting = ActivityRealization.objects.create(activity=self.exercise)
        waiting.groups.add(self.child)
        original_realizations = list(ActivityRealization.objects.order_by("pk").values())
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(set(plan.exercise_links), {
            (self.exercise_cycle.pk, self.child.pk), (waiting.pk, self.child.pk),
        })
        self.assertFalse(waiting.groups.filter(pk=self.child.pk).exists())
        self.assertTrue(ActivityRealization.objects.filter(pk=waiting.pk).exists())
        self.assertEqual(list(ActivityRealization.objects.order_by("pk").values()), original_realizations)

    def test_explicit_pad_exercise_follow_is_reported_but_links_are_reconciled(self):
        self.student.follows.add(self.exercise_cycle)
        output = StringIO()
        call_command("reconcile_pad_exercises", self.timetable.slug, "--apply", stdout=output)
        self.assertIn("explicit PAD exercise follows remain unchanged", output.getvalue())
        self.assertNotIn(self.student.studentId, output.getvalue())
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
        self.assertTrue(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())
        self.assertTrue(self.student.follows.filter(pk=self.exercise_cycle.pk).exists())

    def test_explicit_pad_exercise_follow_is_reported_without_group_links(self):
        self.exercise_cycle.groups.remove(self.child)
        self.student.follows.add(self.exercise_cycle)
        plan = PadExerciseCleanup(self.timetable).run()
        self.assertFalse(plan.exercise_links)
        self.assertEqual(plan.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
        self.assertTrue(any("explicit PAD exercise follows" in reason for _code, reason in plan.warnings))

    def test_different_lecture_cohorts_both_receive_course_pad_group(self):
        other = Group.objects.create(groupset=self.groupset, name="Other", short_name="2_BUN-RI", size=1)
        second = self.place(self.lecture, other, "THU", "08:00")
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(set(plan.lecture_links), {(self.lecture_cycle.pk, self.pad.pk), (second.pk, self.pad.pk)})
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())

    def test_other_group_sets_on_lectures_do_not_block_pad_links(self):
        foreign_set = GroupSet.objects.create(name="Other groups", slug="other-pad-groups", created=datetime.now())
        foreign_group = Group.objects.create(
            groupset=foreign_set, name="Foreign", short_name="OTHER_COHORT", size=1,
        )
        second = self.place(self.lecture, foreign_group, "THU", "08:00")
        original_realizations = list(ActivityRealization.objects.order_by("pk").values())
        original_allocations = list(Allocation.objects.order_by("pk").values())
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertFalse(plan.skipped)
        self.assertTrue(second.groups.filter(pk=self.pad.pk).exists())
        self.assertTrue(second.groups.filter(pk=foreign_group.pk).exists())
        self.assertTrue(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
        self.assertEqual(list(ActivityRealization.objects.order_by("pk").values()), original_realizations)
        self.assertEqual(list(Allocation.objects.order_by("pk").values()), original_allocations)

    def test_stale_pad_members_and_room_capacity_do_not_block_link_changes(self):
        stale = Student.objects.create(studentId="TST00002", name="Not", surname="PAD")
        self.pad.students.add(stale)
        self.child.students.add(stale)
        self.room.capacity = 1
        self.room.save(update_fields=("capacity",))
        original = list(Allocation.objects.order_by('pk').values())
        members = list(Student.groups.through.objects.order_by('pk').values())
        groups = list(Group.objects.order_by('pk').values())
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertFalse(plan.skipped)
        self.assertEqual(plan.courses, 1)
        self.assertTrue(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), original)
        self.assertEqual(list(Student.groups.through.objects.order_by('pk').values()), members)
        self.assertEqual(list(Group.objects.order_by('pk').values()), groups)

    def test_multiple_lecture_allocations_do_not_block_link_edit(self):
        small_room = Classroom.objects.create(name="Small", short_name="SMALL", capacity=1, location=self.room.location)
        Allocation.objects.create(timetable=self.timetable, activityRealization=self.lecture_cycle,
                                  classroom=small_room, day="THU", start="08:00")
        original = list(Allocation.objects.order_by('pk').values())
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(plan.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), original)

    def test_shared_pad_group_changes_only_the_enrolled_course_realizations(self):
        other_subject = Subject.objects.create(code="OTHER", name="Other course")
        other_lecture = Activity.objects.create(
            activityset=self.activityset, subject=other_subject, lecture_type=self.lecture.lecture_type,
            type="P", duration=2, name="Other lecture",
        )
        other_lecture.groups.add(self.pad)
        other_cycle = self.place(other_lecture, None, "FRI", "08:00")
        self.pad.students.add(self.student)
        original_members = list(self.pad.students.values_list('pk', flat=True))
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(plan.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
        self.assertFalse(other_cycle.groups.filter(pk=self.pad.pk).exists())
        self.assertEqual(list(self.pad.students.values_list('pk', flat=True)), original_members)

    def test_course_without_pad_enrollment_still_gets_lecture_only_pad_links(self):
        StudentEnrollment.objects.filter(student=self.student, subject=self.subject).delete()
        preview = PadExerciseCleanup(self.timetable).run()
        self.assertFalse(preview.skipped)
        output = StringIO()
        call_command("reconcile_pad_exercises", self.timetable.slug, stdout=output)
        self.assertIn("1 PAD exercise link(s) to remove", output.getvalue())
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(plan.lecture_links, preview.lecture_links)
        self.assertEqual(plan.exercise_links, preview.exercise_links)
        self.assertTrue(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
        self.assertFalse(StudentEnrollment.objects.exists())

    def test_missing_lecture_does_not_prevent_exercise_detachment(self):
        self.lecture_cycle.delete()
        original = list(Allocation.objects.order_by('pk').values())
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(plan.exercise_links, [(self.exercise_cycle.pk, self.child.pk)])
        self.assertFalse(plan.lecture_links)
        self.assertTrue(any('no lecture realizations' in reason for _code, reason in plan.warnings))
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
        self.assertEqual(list(Allocation.objects.order_by('pk').values()), original)

    def test_missing_course_pad_parent_does_not_prevent_exercise_detachment(self):
        self.child.parent = self.regular
        self.child.save(update_fields=['parent'])
        self.pad.delete()
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(plan.exercise_links, [(self.exercise_cycle.pk, self.child.pk)])
        self.assertFalse(plan.lecture_links)
        self.assertTrue(any('no course PAD group' in reason for _code, reason in plan.warnings))
        self.assertFalse(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())

    def test_activity_catalog_and_child_hierarchy_do_not_block_realization_links(self):
        self.lecture.groups.remove(self.pad)
        self.child.parent = self.regular
        self.child.save(update_fields=['parent'])
        activity_links = list(Activity.groups.through.objects.order_by('pk').values())
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(plan.exercise_links, [(self.exercise_cycle.pk, self.child.pk)])
        self.assertEqual(plan.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
        self.assertEqual(list(Activity.groups.through.objects.order_by('pk').values()), activity_links)

    def test_pad_parent_and_lab_descendants_are_removed_from_exercises(self):
        self.exercise_cycle.groups.add(self.pad)
        lab_type = LectureType.objects.create(short_name='LAB', name='LAB', duration=2)
        lab = Activity.objects.create(activityset=self.activityset, subject=self.subject,
                                      lecture_type=lab_type, type='LAB', duration=2, name='LAB')
        child = Group.objects.create(groupset=self.groupset, parent=self.pad, name='PAD LAB',
                                     short_name='PADTEST_PAD_LAB_01', size=1)
        lab_cycle = self.place(lab, child, 'WED', '08:00')
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertEqual(set(plan.exercise_links), {
            (self.exercise_cycle.pk, self.pad.pk), (self.exercise_cycle.pk, self.child.pk),
            (lab_cycle.pk, child.pk),
        })
        self.assertFalse(lab_cycle.groups.exists())
        self.assertTrue(self.lecture_cycle.groups.filter(pk=self.pad.pk).exists())

    def test_foreign_group_set_pad_link_on_target_exercise_is_removed(self):
        foreign_set = GroupSet.objects.create(name='Foreign', slug='foreign-pad', created=datetime.now())
        foreign_pad = Group.objects.create(groupset=foreign_set, name='Foreign PAD', short_name='OTHER_PAD_LV_01')
        self.exercise_cycle.groups.add(foreign_pad)
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertIn((self.exercise_cycle.pk, foreign_pad.pk), plan.exercise_links)
        self.assertFalse(self.exercise_cycle.groups.exists())

    def test_source_change_during_planning_rolls_back(self):
        cleaner = PadExerciseCleanup(self.timetable)
        original_plan = cleaner._plan

        def changed():
            plan = original_plan()
            self.pad.size = 2
            self.pad.save(update_fields=("size",))
            return plan

        with patch.object(cleaner, "_plan", side_effect=changed):
            with self.assertRaisesMessage(ValueError, "changed during planning"):
                cleaner.run(apply=True)
        self.pad.refresh_from_db()
        self.assertEqual(self.pad.size, 1)
        self.assertTrue(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())

    def test_new_explicit_pad_follow_during_planning_rolls_back(self):
        cleaner = PadExerciseCleanup(self.timetable)
        original_plan = cleaner._plan

        def changed():
            plan = original_plan()
            self.student.follows.add(self.exercise_cycle)
            return plan

        with patch.object(cleaner, "_plan", side_effect=changed):
            with self.assertRaisesMessage(ValueError, "changed during planning"):
                cleaner.run(apply=True)
        self.assertFalse(self.student.follows.filter(pk=self.exercise_cycle.pk).exists())
        self.assertTrue(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())

    def test_shared_parent_does_not_block_current_timetable_link_changes(self):
        other_set = ActivitySet.objects.create(name="Other", slug="other-pad-cleanup")
        other_timetable = Timetable.objects.create(name="Other", slug="other-pad-cleanup", activityset=other_set)
        other_activity = Activity.objects.create(
            activityset=other_set, subject=self.subject, lecture_type=self.lecture.lecture_type,
            type="P", duration=2, name="Elsewhere",
        )
        realization = ActivityRealization.objects.create(activity=other_activity)
        realization.groups.add(self.pad)
        Allocation.objects.create(
            timetable=other_timetable, activityRealization=realization,
            classroom=self.room, day="FRI", start="10:00",
        )
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertFalse(plan.skipped)
        self.assertEqual(plan.exercise_links, [(self.exercise_cycle.pk, self.child.pk)])
        self.assertEqual(plan.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
        self.assertTrue(realization.groups.filter(pk=self.pad.pk).exists())

    def test_realization_allocated_elsewhere_is_preserved_while_local_lecture_is_linked(self):
        other_timetable = Timetable.objects.create(name='Other', slug='shared-pad-cycle')
        Allocation.objects.create(timetable=other_timetable, activityRealization=self.exercise_cycle,
                                  classroom=self.room, day='FRI', start='10:00')
        plan = PadExerciseCleanup(self.timetable).run(apply=True)
        self.assertFalse(plan.exercise_links)
        self.assertEqual(plan.lecture_links, [(self.lecture_cycle.pk, self.pad.pk)])
        self.assertIn('another timetable', plan.skipped[0][1])
        self.assertTrue(self.exercise_cycle.groups.filter(pk=self.child.pk).exists())
