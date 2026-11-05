import json
from decimal import Decimal

from bs4 import BeautifulSoup
from django.test import TestCase
from django.urls import reverse

from friprosveta.forms import ActivityMinimalForm
from friprosveta.course_delivery_forms import CourseExerciseDeliveryForm
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import Classroom, Resource, ResourceGroup, ResourceIncompatibility


class ResourcePreferenceValidationTests(CycleReconciliationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.room_type = ResourceGroup.objects.create(name="Room type", required=True)
        self.computer_type = ResourceGroup.objects.create(name="Computer type", required=True)
        self.auditory = Resource.objects.create(name="Avditorna učilnica", group=self.room_type)
        self.computers = Resource.objects.create(name="Računalnik", group=self.room_type)
        self.macos = Resource.objects.create(name="MacOS", group=self.computer_type)
        self.no_computer = Resource.objects.create(name="Brez računalnika", group=self.computer_type)
        self.room.resources.add(self.computers, self.macos, through_defaults={"n": 1})
        self.auditory_room = Classroom.objects.create(
            name="Lecture room", short_name="P1", location=self.room.location, capacity=100,
        )
        self.roomset.classrooms.add(self.auditory_room)
        self.auditory_room.resources.add(self.auditory, self.no_computer, through_defaults={"n": 1})

    def form(self, resources, **kwargs):
        data = {
            "name": self.activity.name, "activityset": self.activityset.pk,
            "type": "LV", "duration": 2, "lecture_split": "", "online_cycles": "0",
            "requirements": [str(resource.pk) for resource in resources],
        }
        data.update(kwargs.pop("data", {}))
        return ActivityMinimalForm(
            data=data, instance=self.activity, timetable=self.timetable, teacher=self.teacher, **kwargs,
        )

    def test_auditory_and_macos_are_rejected_using_room_profiles_even_without_an_explicit_pair(self):
        self.assertFalse(ResourceIncompatibility.objects.exists())
        form = self.form([self.auditory, self.macos])
        self.assertFalse(form.is_valid())
        self.assertIn("No available classroom", str(form.errors["requirements"]))
        self.assertTrue(self.form([self.auditory, self.no_computer]).is_valid())
        self.assertTrue(self.form([self.computers, self.macos]).is_valid())

    def test_explicit_conflicts_and_required_groups_still_validate_on_the_server(self):
        conflict = ResourceIncompatibility.objects.create(resource_a=self.no_computer, resource_b=self.macos)
        form = self.form([self.computers, self.no_computer, self.macos])
        self.assertFalse(form.is_valid())
        self.assertIn(self.macos.name, str(form.errors["requirements"]))
        self.assertIn([conflict.resource_a_id, conflict.resource_b_id], [list(pair) for pair in form.resource_validation_data()["conflicts"]])
        missing = self.form([self.auditory])
        self.assertFalse(missing.is_valid())
        self.assertIn(self.computer_type.name, str(missing.errors["requirements"]))

    def test_rendered_rules_match_the_available_rooms_and_link_is_removed(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("teacher_single_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk,
        }))
        soup = BeautifulSoup(response.content, "html.parser")
        widget = soup.select_one("[data-resource-widget]")
        rules = json.loads(soup.find(id=widget["data-rules-id"]).string)
        self.assertEqual({frozenset(profile) for profile in rules["room_profiles"]}, {
            frozenset((self.auditory.pk, self.no_computer.pk)), frozenset((self.computers.pk, self.macos.pk)),
        })
        self.assertNotContains(response, "Open activity time preferences separately")
        self.assertContains(response, "data-activity-requirements")
        self.assertContains(response, "js/resource_preferences.js")

    def test_radio_selection_is_normalized_on_the_server_without_javascript(self):
        self.room_type.exactly_one = True
        self.room_type.save(update_fields=["exactly_one"])
        form = self.form([self.computers, self.no_computer], data={
            "requirements_group_{}_{}".format(self.room_type.pk, self.activity.pk): str(self.auditory.pk),
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(set(form.cleaned_data["requirements"]), {self.auditory, self.no_computer})

    def test_frontend_messages_are_translated_for_the_slovene_page(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("teacher_single_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk,
        }), HTTP_ACCEPT_LANGUAGE="sl")
        soup = BeautifulSoup(response.content, "html.parser")
        widget = soup.select_one("[data-resource-widget]")
        rules = json.loads(soup.find(id=widget["data-rules-id"]).string)
        self.assertIn("izberite vsaj eno", rules["messages"]["required"])
        self.assertIn("Nobena razpoložljiva učilnica", rules["messages"]["no_room"])
        self.refresh([(self.teacher, 3, 1)])
        self.client.force_login(self.manager_user)
        delivery = self.client.get(reverse("course_exercise_delivery", kwargs={
            "timetable_slug": self.timetable.slug, "subject_code": self.subject.code,
        }), HTTP_ACCEPT_LANGUAGE="sl")
        delivery_soup = BeautifulSoup(delivery.content, "html.parser")
        self.assertIn("Vnesite število ciklov", delivery_soup.select_one("[data-online-cycles]")["data-range-message"])

    def test_bypassing_the_browser_still_rejects_conflicting_requirements_without_saving(self):
        self.activity.requirements.add(self.computers, self.macos)
        self.client.force_login(self.user)
        response = self.client.post(reverse("teacher_single_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk,
        }), {
            "action": "save_activity_requirements", "activity_id": self.activity.pk,
            "resources-{}-requirements".format(self.activity.pk): [self.auditory.pk, self.macos.pk],
            "resources-{}-online_cycles".format(self.activity.pk): "0",
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "No available classroom supports")
        self.assertEqual(set(self.activity.requirements.all()), {self.computers, self.macos})

    def test_online_cycle_bounds_are_whole_sessions_not_fractional_billing_credits(self):
        self.refresh([(self.teacher, Decimal("2.333"), 1)])
        form = CourseExerciseDeliveryForm(data={"online_cycles": "1"}, timetable=self.timetable,
                                          subject=self.subject, user=self.manager_user)
        self.assertEqual(form.fields["online_cycles"].widget.attrs["min"], "0")
        self.assertEqual(form.fields["online_cycles"].widget.attrs["max"], "1")
        self.assertEqual(form.fields["online_cycles"].widget.attrs["step"], "1")
        self.assertEqual(form.total, 3)
        self.assertTrue(form.is_valid(), form.errors)
        invalid = CourseExerciseDeliveryForm(data={"online_cycles": "1.167"}, timetable=self.timetable,
                                             subject=self.subject, user=self.manager_user)
        self.assertFalse(invalid.is_valid())
        self.assertIn("online_cycles", invalid.errors)

    def test_resource_form_cannot_change_delivery_with_a_legacy_online_field(self):
        from frinajave.models import TeacherSubjectCycles
        self.refresh([(self.teacher, 4, 1)])
        form = self.form([self.computers, self.macos], min_physical_cycle_percentage=50, data={"online_cycles": "1"})
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("online_cycles", form.fields)
        form.save()
        self.assertIsNone(TeacherSubjectCycles.objects.get(teacher_code=self.teacher.code).cycles_on_site)
        refreshed = ActivityMinimalForm(instance=self.activity, teacher=self.teacher, timetable=self.timetable,
                                        min_physical_cycle_percentage=50)
        self.assertNotIn("online_cycles", refreshed.fields)

    def test_blank_course_declaration_means_zero_online(self):
        from frinajave.models import TeacherSubjectCycles
        self.refresh([(self.teacher, 4, 1)])
        invalid = CourseExerciseDeliveryForm(data={"online_cycles": "2"}, timetable=self.timetable,
                                             subject=self.subject, user=self.manager_user)
        self.assertFalse(invalid.is_valid())
        zero = CourseExerciseDeliveryForm(data={"online_cycles": ""}, timetable=self.timetable,
                                          subject=self.subject, user=self.manager_user)
        self.assertTrue(zero.is_valid(), zero.errors)
        self.assertEqual(zero.fields["online_cycles"].widget.attrs["max"], "1")
        self.assertEqual(zero.save().online_cycles, 0)
        self.assertIsNone(TeacherSubjectCycles.objects.get(teacher_code=self.teacher.code).cycles_on_site)

    def test_an_already_open_legacy_on_site_form_cannot_change_delivery(self):
        from frinajave.models import TeacherSubjectCycles
        self.refresh([(self.teacher, 4, 1)])
        data = dict(self.form([self.computers, self.macos]).data)
        data.pop("online_cycles")
        data["site_cycles"] = "3"
        legacy = ActivityMinimalForm(data=data, instance=self.activity, teacher=self.teacher, timetable=self.timetable,
                                     min_physical_cycle_percentage=50)
        self.assertTrue(legacy.is_valid(), legacy.errors)
        self.assertNotIn("online_cycles", legacy.cleaned_data)
        legacy.save()
        self.assertIsNone(TeacherSubjectCycles.objects.get(teacher_code=self.teacher.code).cycles_on_site)

    def test_assistant_resource_form_does_not_expose_or_accept_delivery_settings(self):
        from frinajave.models import TeacherSubjectCycles
        self.refresh([(self.teacher, 4, 1)])
        self.timetable.min_physical_cycle_percentage = 50
        self.timetable.save(update_fields=["min_physical_cycle_percentage"])
        self.client.force_login(self.user)
        url = reverse("teacher_single_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk,
        })
        page = self.client.get(url)
        delivery = BeautifulSoup(page.content, "html.parser").select_one("[data-course-delivery-form]")
        self.assertIsNotNone(delivery)
        self.assertTrue(delivery.select_one("[data-online-cycles]").has_attr("disabled"))
        self.assertFalse(delivery.select('button[type="submit"]'))
        response = self.client.post(url, {
            "action": "save_activity_requirements", "activity_id": self.activity.pk,
            "resources-{}-requirements".format(self.activity.pk): [self.computers.pk, self.macos.pk],
            "resources-{}-online_cycles".format(self.activity.pk): "1",
        })
        self.assertEqual(response.status_code, 302)
        self.assertIsNone(TeacherSubjectCycles.objects.get(teacher_code=self.teacher.code).cycles_on_site)

    def test_resource_choices_are_disabled_when_the_preference_set_is_locked(self):
        self.prefset.locked = True
        self.prefset.save(update_fields=["locked"])
        self.client.force_login(self.user)
        response = self.client.get(reverse("teacher_single_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk,
        }))
        soup = BeautifulSoup(response.content, "html.parser")
        self.assertTrue(all(choice.has_attr("disabled") for choice in soup.select("[data-resource-choice]")))

    def test_missing_room_configuration_does_not_prevent_entering_draft_requirements(self):
        self.roomset.classrooms.clear()
        form = self.form([self.auditory, self.macos])
        self.assertIsNone(form.resource_validation_data()["room_profiles"])
        self.assertTrue(form.is_valid(), form.errors)
