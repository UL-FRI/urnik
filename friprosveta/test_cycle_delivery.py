from decimal import Decimal

from django.core.exceptions import ValidationError
from django.test import TestCase

from frinajave.models import TeacherSubjectCycles
from friprosveta.forms import ActivityMinimalForm
from friprosveta.course_delivery_forms import CourseExerciseDeliveryForm
from friprosveta.services.course_delivery import approved_online_ids
from friprosveta.models import LectureType
from friprosveta.services.cycle_delivery import cycle_delivery_allowance, choose_online_realizations
from friprosveta.services.ortools_solver import ORToolsSolverOptions, ORToolsTimetableSolver
from friprosveta.test_activity_time_preferences import ActivityPreferenceFixtures
from timetable.models import ActivityRealization, Allocation, Classroom, Resource, CourseExerciseDeliveryPreference, TimetableSet
from timetable.trade_validation import validate_trade_room


class WholeCycleDeliveryTests(ActivityPreferenceFixtures, TestCase):
    def policy(self, percentage):
        self.timetable.min_physical_cycle_percentage = percentage
        self.timetable.save(update_fields=["min_physical_cycle_percentage"])

    def request_form(self, online, cycles=None):
        data = {"online_cycles": str(online)}
        if cycles is not None:
            data["online_realizations"] = [cycle.pk for cycle in cycles]
        return CourseExerciseDeliveryForm(data=data, timetable=self.timetable, subject=self.subject,
            user=self.manager_user, require_selection=cycles is not None)

    def virtual_room(self):
        room = Classroom.objects.create(
            location=self.room.location, name="Online", short_name="ONLINE", capacity=0, is_virtual=True,
        )
        self.roomset.classrooms.add(room)
        return room

    def initial_cycles(self):
        cycles = self.activity.create_realizations_from_najave(self.ttset)
        for cycle in cycles:
            cycle.groups.add(self.group)
        return cycles

    def solve(self):
        return ORToolsTimetableSolver(self.timetable, ORToolsSolverOptions(
            time_limit=5, num_search_workers=1, scheduling_mode="scratch",
        )).solve()

    def test_one_cycle_allows_zero_whole_online_cycles(self):
        self.refresh([(self.teacher, 1, 1)])
        self.policy(70)
        form = self.request_form(0)
        self.assertEqual((form.total, form.maximum), (1, 0))
        self.assertFalse(self.request_form("0.3").is_valid())

    def test_generator_honours_explicit_whole_course_cycle_choices(self):
        self.refresh([(self.teacher, 3, 1)])
        self.policy(50)
        cycles = self.initial_cycles()
        remote = self.virtual_room()
        self.assertFalse(self.request_form("1.5").is_valid())
        form = self.request_form(1, cycles[:1])
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        result = self.solve()
        self.assertTrue(result.success, result.messages)
        self.assertEqual(sum(a.classroom_id == remote.pk for a in result.allocations), 1)
        self.assertEqual(sum(a.classroom_id == self.room.pk for a in result.allocations), 2)
        self.assertEqual(CourseExerciseDeliveryPreference.objects.get().online_cycles, 1)

    def test_legacy_fractional_flags_do_not_request_remote_cycles(self):
        self.refresh([(self.teacher, 3, 1)])
        self.policy(50)
        TeacherSubjectCycles.objects.filter(teacher_code=self.teacher.code).update(cycles_on_site=Decimal("1.5"))
        self.initial_cycles()
        remote = self.virtual_room()
        allowance = cycle_delivery_allowance(self.activity, self.timetable, self.teacher)
        self.assertEqual(allowance.requested, 0)
        result = self.solve()
        self.assertTrue(result.success, result.messages)
        self.assertEqual(sum(a.classroom_id == remote.pk for a in result.allocations), 0)

    def test_fractional_billing_counts_one_shared_session_with_zero_online_allowance(self):
        self.refresh([(self.teacher, Decimal(".2"), 1), (self.other, Decimal(".3"), 1)])
        self.policy(75)
        cycles = self.initial_cycles()
        remote = self.virtual_room()
        form = self.request_form(1, cycles)
        self.assertEqual((form.total, form.maximum), (1, 0))
        self.assertFalse(form.is_valid())
        result = self.solve()
        self.assertTrue(result.success, result.messages)
        self.assertEqual(len(result.allocations), 1)
        self.assertEqual(result.allocations[0].classroom_id, self.room.pk)
        slots = self.reconcile(self.manager_user).available_slots(self.activity, self.teacher, realization=cycles[0])
        self.assertTrue(slots)
        self.assertTrue(all(not slot["is_virtual"] for slot in slots))

    def test_reduced_entitlement_rejects_an_outdated_online_request(self):
        self.refresh([(self.teacher, 6, 1)])
        self.policy(0)
        cycles = self.initial_cycles()
        form = self.request_form(2, cycles[:2])
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.virtual_room()
        self.refresh([(self.teacher, 1, 1)])
        result = self.solve()
        self.assertFalse(result.success)
        self.assertIn("timetable's limit", " ".join(result.messages))

    def test_lectures_are_physical_even_with_legacy_remote_preferences_and_zero_physical_minimum(self):
        lecture_type = LectureType.objects.create(name="Lecture", short_name="P", duration=2)
        self.activity.type, self.activity.lecture_type = "P", lecture_type
        self.activity.save(update_fields=["type", "lecture_type"])
        self.policy(0)
        TeacherSubjectCycles.objects.create(
            teacher_code=self.teacher.code, subject_code=self.subject.code, timetable_set=self.ttset,
            lecture_type=lecture_type.pk, instruction_type=1, cycles=1, cycles_on_site=0,
        )
        cycle = ActivityRealization.objects.create(activity=self.activity)
        cycle.teachers.add(self.teacher)
        cycle.groups.add(self.group)
        remote = self.virtual_room()
        form = ActivityMinimalForm(instance=self.activity, teacher=self.teacher, timetable=self.timetable)
        self.assertNotIn("online_cycles", form.fields)
        result = self.solve()
        self.assertTrue(result.success, result.messages)
        self.assertEqual(result.allocations[0].classroom_id, self.room.pk)
        self.assertEqual(choose_online_realizations(self.timetable), set())
        with self.assertRaises(ValidationError):
            Allocation.objects.create(timetable=self.timetable, activityRealization=cycle,
                                      classroom=remote, day="MON", start="08:00")
        allocation = Allocation.objects.create(timetable=self.timetable, activityRealization=cycle,
                                               classroom=self.room, day="MON", start="08:00")
        with self.assertRaisesMessage(ValueError, "Only exercise"):
            validate_trade_room(allocation, remote, "08:00")

    def test_exporter_and_generator_use_the_same_whole_online_count(self):
        self.refresh([(self.teacher, 3, 1)])
        self.policy(50)
        cycles = self.initial_cycles()
        self.virtual_room()
        form = self.request_form(1, cycles[:1])
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(len(choose_online_realizations(self.timetable)), 1)

    def test_other_linked_timetable_sets_do_not_double_the_configured_entitlement(self):
        self.refresh([(self.teacher, 1, 1)])
        self.policy(70)
        another = TimetableSet.objects.create(name="Another source", slug="another-source")
        another.timetables.add(self.timetable)
        extra = TeacherSubjectCycles.objects.create(
            timetable_set=another, subject_code=self.subject.code, teacher_code=self.teacher.code,
            lecture_type=self.lt.pk, cycles=9, instruction_type=1,
        )
        form = self.request_form(0)
        self.assertEqual((form.total, form.maximum), (1, 0))
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        extra.refresh_from_db()
        self.assertIsNone(extra.cycles_on_site)

    def test_fet_room_constraints_export_exact_online_sessions_with_usable_virtual_capacity(self):
        from friprosveta.management.commands.django2fet import activity_requirements_to_preferred_rooms, l2El, room_fet

        self.refresh([(self.teacher, 3, 1)])
        self.policy(50)
        cycles = self.initial_cycles()
        remote = self.virtual_room()
        workplace = Resource.objects.create(name="Delovno mesto")
        self.room.resources.add(workplace, through_defaults={"n": 18})
        form = self.request_form(1, cycles[:1])
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        constraints = [l2El(item) for item in activity_requirements_to_preferred_rooms(self.timetable)]
        self.assertEqual(sum(item.findtext("Room") == remote.short_name for item in constraints), 1)
        self.assertEqual(sum(item.findtext("Room") == self.room.short_name for item in constraints), 2)
        rooms = room_fet(self.timetable)
        exported_remote = next(room for room in rooms.findall("Room") if room.findtext("Name") == remote.short_name)
        self.assertGreaterEqual(int(exported_remote.findtext("Capacity")), 18)

    def test_splitting_exercises_requires_a_fresh_course_cycle_selection(self):
        from friprosveta.services.activity_splitting import split_activity

        self.refresh([(self.teacher, 2, 1)])
        self.policy(0)
        cycles = self.initial_cycles()
        form = self.request_form(1, cycles[:1])
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        _original, split = split_activity(self.timetable, self.activity, [1, 1])
        self.assertFalse(CourseExerciseDeliveryPreference.objects.get().assignment_confirmed)
        with self.assertRaisesMessage(ValueError, "manual assistant assignment"):
            approved_online_ids(self.timetable)
