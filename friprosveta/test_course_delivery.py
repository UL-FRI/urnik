from decimal import Decimal

from bs4 import BeautifulSoup
from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import Client, TestCase
from django.urls import reverse

from frinajave.models import TeacherSubjectCycles
from friprosveta.course_delivery_forms import CourseExerciseAssignmentForm, CourseExerciseDeliveryForm
from friprosveta.forms import ActivityMinimalForm
from friprosveta.models import Activity, LectureType, Subject
from friprosveta.services.course_delivery import (
    approved_online_ids, assignment_signature, can_declare_course_delivery, course_exercise_count, course_request_status,
)
from friprosveta.services.ortools_solver import ORToolsSolverOptions, ORToolsTimetableSolver
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import (
    ActivityRealization, Allocation, Classroom, CourseExerciseDeliveryPreference,
    TeacherActivityDeliveryPreference, Timetable, TimetableSet,
)


class CourseDeliveryTests(CycleReconciliationFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.scheduler = User.objects.create_user("course-scheduler", is_staff=True, is_superuser=True)

    def declare(self, number, *, user=None):
        form = CourseExerciseDeliveryForm(data={"online_cycles": str(number)}, timetable=self.timetable,
                                         subject=self.subject, user=user or self.manager_user)
        self.assertTrue(form.is_valid(), form.errors)
        return form.save()

    def create_cycles(self):
        cycles = self.activity.create_realizations_from_najave(self.ttset)
        if cycles:
            cycles[0].groups.add(self.group)
        return cycles

    def confirm(self, preference, cycles):
        form = CourseExerciseAssignmentForm(data={"online_realizations": [str(cycle.pk) for cycle in cycles]},
                                            preference=preference, user=self.manager_user)
        self.assertTrue(form.is_valid(), form.errors)
        return form.save()

    def remote_room(self):
        room = Classroom.objects.create(location=self.room.location, name="Online", short_name="ONLINE", capacity=0, is_virtual=True)
        self.roomset.classrooms.add(room)
        return room

    def solve(self):
        return ORToolsTimetableSolver(self.timetable, ORToolsSolverOptions(
            time_limit=5, num_search_workers=1, scheduling_mode="scratch",
        )).solve()

    def course_url(self):
        return reverse("course_exercise_delivery", kwargs={"timetable_slug": self.timetable.slug, "subject_code": self.subject.code})

    def lecture_for(self, teacher):
        kind = LectureType.objects.create(name="Lecture", short_name="P", duration=3)
        lecture = Activity.objects.create(activityset=self.activityset, subject=self.subject, lecture_type=kind,
                                          type="P", name="Course lecture", duration=3)
        lecture.teachers.add(teacher)
        return lecture

    def test_default_is_zero_and_the_quarter_limit_is_whole_cycles(self):
        self.refresh([(self.teacher, 7, 1)])
        form = CourseExerciseDeliveryForm(timetable=self.timetable, subject=self.subject, user=self.manager_user)
        self.assertEqual((form.total, form.maximum, form.fields["online_cycles"].initial), (7, 2, 0))
        for bad in ("3", "0.3", "-1"):
            with self.subTest(value=bad):
                invalid = CourseExerciseDeliveryForm(data={"online_cycles": bad}, timetable=self.timetable,
                                                    subject=self.subject, user=self.manager_user)
                self.assertFalse(invalid.is_valid())
        preference = self.declare(1)
        self.assertEqual(preference.online_cycles, 1)
        self.assertEqual(preference.announced_cycles, 7)
        self.assertFalse(preference.assignment_confirmed)
        self.assertEqual(preference.online_realizations.count(), 0)

    def test_one_source_cycle_means_zero_allowed_online(self):
        self.refresh([(self.teacher, 1, 1)])
        form = CourseExerciseDeliveryForm(timetable=self.timetable, subject=self.subject, user=self.manager_user)
        self.assertEqual((form.total, form.maximum), (1, 0))

    def test_quarter_limit_rounds_to_nearest_with_halves_up(self):
        for total, maximum in ((0, 0), (1, 0), (2, 1), (3, 1), (4, 1), (5, 1),
                               (6, 2), (7, 2), (8, 2), (9, 2), (10, 3)):
            with self.subTest(total=total):
                self.refresh([(self.teacher, total, 1)])
                form = CourseExerciseDeliveryForm(data={"online_cycles": str(maximum)},
                    timetable=self.timetable, subject=self.subject, user=self.manager_user)
                self.assertEqual(form.maximum, maximum)
                self.assertEqual(form.fields["online_cycles"].widget.attrs["max"], str(maximum))
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.save().online_cycles, maximum)
                invalid = CourseExerciseDeliveryForm(data={"online_cycles": str(maximum + 1)},
                    timetable=self.timetable, subject=self.subject, user=self.manager_user)
                self.assertFalse(invalid.is_valid())

    def test_timetable_percentage_controls_the_course_limit(self):
        self.refresh([(self.teacher, 5, 1)])
        for percentage, maximum in ((100, 0), (75, 1), (70, 2), (50, 3), (0, 5)):
            with self.subTest(percentage=percentage):
                self.timetable.min_physical_cycle_percentage = percentage
                self.timetable.save(update_fields=['min_physical_cycle_percentage'])
                form = CourseExerciseDeliveryForm(data={'online_cycles': str(maximum)},
                    timetable=self.timetable, subject=self.subject, user=self.manager_user)
                self.assertEqual(form.maximum, maximum)
                self.assertEqual(form.fields['online_cycles'].widget.attrs['max'], str(maximum))
                self.assertTrue(form.is_valid(), form.errors)
                self.assertEqual(form.save().online_cycles, maximum)

    def test_changing_timetable_policy_invalidates_excessive_selection_and_solver(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        self.confirm(self.declare(1), cycles[:1])
        Timetable.objects.filter(pk=self.timetable.pk).update(min_physical_cycle_percentage=100)
        with self.assertRaisesMessage(ValueError, "timetable's limit"):
            approved_online_ids(self.timetable)
        result = self.solve()
        self.assertFalse(result.success)
        self.assertIn("timetable's limit", ' '.join(result.messages))

    def test_policy_change_between_validation_and_save_rejects_declaration(self):
        self.refresh([(self.teacher, 4, 1)])
        form = CourseExerciseDeliveryForm(data={'online_cycles': '1'}, timetable=self.timetable,
            subject=self.subject, user=self.manager_user)
        self.assertTrue(form.is_valid(), form.errors)
        Timetable.objects.filter(pk=self.timetable.pk).update(min_physical_cycle_percentage=100)
        with self.assertRaisesMessage(ValueError, "timetable's limit"):
            form.save()
        self.assertFalse(CourseExerciseDeliveryPreference.objects.exists())

    def test_policy_change_between_validation_and_save_rejects_assignment(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        preference = self.declare(1)
        form = CourseExerciseAssignmentForm(data={'online_realizations': [cycles[0].pk]},
            preference=preference, user=self.manager_user)
        self.assertTrue(form.is_valid(), form.errors)
        Timetable.objects.filter(pk=self.timetable.pk).update(min_physical_cycle_percentage=100)
        with self.assertRaisesMessage(ValueError, "timetable's limit"):
            form.save()
        preference.refresh_from_db()
        self.assertFalse(preference.assignment_confirmed)

    def test_maximum_help_is_short_and_translated(self):
        self.refresh([(self.teacher, 5, 1)])
        self.timetable.min_physical_cycle_percentage = 70
        self.timetable.save(update_fields=['min_physical_cycle_percentage'])
        self.client.force_login(self.manager_user)
        response = self.client.get(self.course_url(), HTTP_ACCEPT_LANGUAGE='sl')
        soup = BeautifulSoup(response.content, 'html.parser')
        self.assertEqual(soup.select_one('[data-course-delivery-form] .helptext').get_text(strip=True), 'Največ: 2')
        self.assertNotContains(response, 'N/4')

    def test_percentage_is_editable_in_timetable_admin(self):
        from django.contrib import admin
        from django.test import RequestFactory
        request = RequestFactory().get('/')
        request.user = self.scheduler
        admin_form = admin.site._registry[Timetable].get_form(request)
        self.assertIn('min_physical_cycle_percentage', admin_form.base_fields)

    def test_assistants_can_read_existing_delivery_settings_but_cannot_change_them(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        preference = self.confirm(self.declare(1), cycles[:1])
        self.client.force_login(self.user)
        url = reverse('teacher_single_preferences', kwargs={'timetable_slug': self.timetable.slug,
                                                            'teacher_id': self.teacher.pk})
        for page in (url, self.course_url(), reverse('course_cycles', kwargs={
            'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
        })):
            with self.subTest(page=page):
                response = self.client.get(page)
                self.assertEqual(response.status_code, 200)
                panel = BeautifulSoup(response.content, 'html.parser').select_one('[data-course-delivery-form]')
                self.assertIsNotNone(panel)
                self.assertEqual(panel['data-readonly'], 'true')
                notice = panel.find_parent(class_='course-delivery-panel').select_one('.course-delivery-readonly')
                self.assertIn('managed by the course holder', notice.get_text())
                self.assertTrue(panel.select_one('fieldset[data-course-cycle-choices]').has_attr('disabled'))
                count = panel.select_one('[data-online-cycles]')
                self.assertEqual(count['value'], '1')
                self.assertTrue(count.has_attr('disabled'))
                self.assertEqual(panel.select_one('input[type="checkbox"][checked]')['value'], str(cycles[0].pk))
                self.assertTrue(all(field.has_attr('disabled') for field in panel.select('input[type="checkbox"]')))
                self.assertFalse(panel.select('button[type="submit"]'))
                for action in ('save_course_online', 'assign_course_online'):
                    denied = self.client.post(page, {'action': action, 'subject_id': self.subject.pk,
                                                    'online_cycles': '0', 'online_realizations': []})
                    self.assertEqual(denied.status_code, 403)
        preference.refresh_from_db()
        self.assertEqual(preference.online_cycles, 1)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[0].pk})

    def test_three_announced_cycles_allow_one_remote_cycle_in_form_and_solver(self):
        self.refresh([(self.teacher, 3, 1)])
        cycles = self.create_cycles()
        self.client.force_login(self.manager_user)
        response = self.client.post(self.course_url(), {"action": "save_course_online", "online_cycles": "1",
                                                       "online_realizations": [cycles[0].pk]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[0].pk})
        remote = self.remote_room()
        result = self.solve()
        self.assertTrue(result.success, result.messages)
        self.assertEqual({allocation.activityRealization_id for allocation in result.allocations
                          if allocation.classroom_id == remote.pk}, {cycles[0].pk})

    def test_positive_count_requires_selection_and_supports_multiple_assistants(self):
        self.refresh([(self.teacher, 4, 1), (self.other, 4, 1)])
        cycles = self.create_cycles()
        missing = CourseExerciseDeliveryForm(data={"online_cycles": "2"}, timetable=self.timetable,
            subject=self.subject, user=self.manager_user, require_selection=True)
        self.assertFalse(missing.is_valid())
        self.assertIn("online_realizations", missing.errors)
        selected = [next(cycle for cycle in cycles if cycle.teachers.filter(pk=teacher.pk).exists())
                    for teacher in (self.teacher, self.other)]
        form = CourseExerciseDeliveryForm(data={"online_cycles": "2", "online_realizations": [cycle.pk for cycle in selected]},
            timetable=self.timetable, subject=self.subject, user=self.manager_user, require_selection=True)
        self.assertTrue(form.is_valid(), form.errors)
        preference = form.save()
        self.assertEqual(course_request_status(preference)[0], "assigned")
        self.assertEqual(approved_online_ids(self.timetable), {cycle.pk for cycle in selected})

    def test_missing_studis_holder_metadata_falls_back_to_lecture_assignment(self):
        from frinajave.cycle_source_models import CycleSourceSnapshot
        self.refresh([(self.teacher, 4, 1)])
        lecture = self.lecture_for(self.teacher)
        self.assertFalse(can_declare_course_delivery(self.user, self.subject, self.timetable))
        CycleSourceSnapshot.objects.filter(subject_code=self.subject.code).update(manager_codes=[])
        self.assertTrue(can_declare_course_delivery(self.user, self.subject, self.timetable))
        self.assertFalse(can_declare_course_delivery(self.other_user, self.subject, self.timetable))
        self.assertFalse(can_declare_course_delivery(self.scheduler, self.subject, self.timetable))
        self.client.force_login(self.user)
        url = reverse("teacher_single_preferences", kwargs={"timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk})
        soup = BeautifulSoup(self.client.get(url).content, "html.parser")
        self.assertEqual(len(soup.select(".own_activity [data-course-delivery-form]")), 1)
        self.assertIsNotNone(soup.select_one(f'#activity-{lecture.pk} [data-course-delivery-form]'))

    def test_staff_viewing_holder_profile_can_see_and_save_delivery_controls(self):
        self.refresh([(self.teacher, 4, 1)])
        self.lecture_for(self.manager)
        cycles = self.create_cycles()
        self.client.force_login(self.scheduler)
        url = reverse("teacher_single_preferences", kwargs={"timetable_slug": self.timetable.slug,
                                                            "teacher_id": self.manager.pk})
        response = self.client.get(url)
        soup = BeautifulSoup(response.content, "html.parser")
        self.assertEqual(len(soup.select(".own_activity [data-course-delivery-form]")), 1)
        response = self.client.post(url, {"action": "save_course_online", "subject_id": self.subject.pk,
                                         "online_cycles": "1", "online_realizations": [cycles[0].pk]})
        self.assertEqual(response.status_code, 302)
        preference = CourseExerciseDeliveryPreference.objects.get()
        self.assertEqual(preference.requested_by, self.scheduler)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[0].pk})
        assistant_url = reverse("teacher_single_preferences", kwargs={"timetable_slug": self.timetable.slug,
                                                                      "teacher_id": self.teacher.pk})
        soup = BeautifulSoup(self.client.get(assistant_url).content, "html.parser")
        delivery = soup.select_one("[data-course-delivery-form]")
        self.assertIsNotNone(delivery)
        self.assertTrue(delivery.select_one("[data-online-cycles]").has_attr("disabled"))
        self.assertFalse(delivery.select('button[type="submit"]'))

    def test_professor_viewing_assistant_profile_sees_only_readonly_delivery(self):
        self.refresh([(self.teacher, 4, 1)])
        self.lecture_for(self.manager)
        cycles = self.create_cycles()
        preference = self.confirm(self.declare(1), cycles[:1])
        self.manager_user.is_staff = True
        self.manager_user.save(update_fields=['is_staff'])
        self.assertTrue(can_declare_course_delivery(self.manager_user, self.subject, self.timetable))
        self.assertFalse(can_declare_course_delivery(self.user, self.subject, self.timetable))
        self.client.force_login(self.manager_user)
        assistant_url = reverse('teacher_single_preferences', kwargs={
            'timetable_slug': self.timetable.slug, 'teacher_id': self.teacher.pk,
        })
        response = self.client.get(assistant_url)
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, 'html.parser')
        panel = soup.select_one('[data-course-delivery-form]')
        self.assertEqual(panel['data-readonly'], 'true')
        self.assertTrue(panel.select_one('[data-online-cycles]').has_attr('disabled'))
        self.assertTrue(panel.select_one('fieldset[data-course-cycle-choices]').has_attr('disabled'))
        self.assertFalse(panel.select('button[type="submit"]'))
        for action in ('save_course_online', 'assign_course_online'):
            response = self.client.post(assistant_url, {'action': action, 'subject_id': self.subject.pk,
                'online_cycles': '0', 'online_realizations': []})
            self.assertEqual(response.status_code, 403)
        preference.refresh_from_db()
        self.assertEqual(preference.online_cycles, 1)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[0].pk})
        form = CourseExerciseDeliveryForm(timetable=self.timetable, subject=self.subject,
            user=self.manager_user, profile_teacher=self.teacher, allow_staff=True)
        self.assertFalse(form.can_edit)
        assignment = CourseExerciseAssignmentForm(data={'online_realizations': [cycles[0].pk]},
            preference=preference, user=self.manager_user, profile_teacher=self.teacher, allow_staff=True)
        with self.assertRaisesMessage(ValueError, 'Only the course holder'):
            assignment.save()
        own_url = reverse('teacher_single_preferences', kwargs={
            'timetable_slug': self.timetable.slug, 'teacher_id': self.manager.pk,
        })
        own = BeautifulSoup(self.client.get(own_url).content, 'html.parser').select_one('[data-course-delivery-form]')
        self.assertEqual(own['data-readonly'], 'false')
        self.assertIsNotNone(own.select_one('button[type="submit"]'))

    def test_unlinked_teacher_profile_stays_readonly_for_a_staff_professor(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        preference = self.confirm(self.declare(1), cycles[:1])
        self.teacher.user = None
        self.teacher.save(update_fields=['user'])
        self.manager_user.is_staff = True
        self.manager_user.save(update_fields=['is_staff'])
        self.client.force_login(self.manager_user)
        url = reverse('teacher_single_preferences', kwargs={
            'timetable_slug': self.timetable.slug, 'teacher_id': self.teacher.pk,
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        panel = BeautifulSoup(response.content, 'html.parser').select_one('[data-course-delivery-form]')
        self.assertEqual(panel['data-readonly'], 'true')
        self.assertTrue(panel.select_one('[data-online-cycles]').has_attr('disabled'))
        self.assertTrue(panel.select_one('fieldset').has_attr('disabled'))
        self.assertFalse(panel.select('button[type="submit"]'))
        for action in ('save_course_online', 'assign_course_online'):
            denied = self.client.post(url, {'action': action, 'subject_id': self.subject.pk,
                                           'online_cycles': '0', 'online_realizations': []})
            self.assertEqual(denied.status_code, 403)
        preference.refresh_from_db()
        self.assertEqual(preference.online_cycles, 1)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[0].pk})
        direct = BeautifulSoup(self.client.get(self.course_url()).content, 'html.parser')
        self.assertEqual(direct.select_one('[data-course-delivery-form]')['data-readonly'], 'false')

    def test_declaration_save_rechecks_revoked_holder_permission(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        forms = [CourseExerciseDeliveryForm(
            data={'online_cycles': '1', 'online_realizations': [cycles[0].pk]},
            timetable=self.timetable, subject=self.subject, user=self.manager_user,
            profile_teacher=profile, require_selection=True,
        ) for profile in (None, self.manager)]
        for form in forms:
            self.assertTrue(form.is_valid(), form.errors)
        self.refresh([(self.teacher, 4, 1)], managers=[self.other])
        self.assertFalse(can_declare_course_delivery(self.manager_user, self.subject, self.timetable))
        for form in forms:
            with self.assertRaisesMessage(ValueError, 'Only the course holder'):
                form.save()
        self.assertFalse(CourseExerciseDeliveryPreference.objects.exists())

    def test_declaration_save_rechecks_staff_and_active_status(self):
        self.refresh([(self.teacher, 4, 1)])
        for revoked_field in ('is_staff', 'is_active'):
            with self.subTest(revoked_field=revoked_field):
                User.objects.filter(pk=self.scheduler.pk).update(is_staff=True, is_active=True)
                self.scheduler.refresh_from_db()
                form = CourseExerciseDeliveryForm(data={'online_cycles': '0'}, timetable=self.timetable,
                    subject=self.subject, user=self.scheduler, allow_staff=True)
                self.assertTrue(form.is_valid(), form.errors)
                User.objects.filter(pk=self.scheduler.pk).update(**{revoked_field: False})
                with self.assertRaisesMessage(ValueError, 'Only the course holder'):
                    form.save()
                self.assertFalse(CourseExerciseDeliveryPreference.objects.exists())

    def test_deleted_editor_cannot_save_declarations_or_assignments(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        preference = self.declare(1)
        declaration = CourseExerciseDeliveryForm(data={'online_cycles': '0'}, timetable=self.timetable,
            subject=self.subject, user=self.scheduler, allow_staff=True)
        assignment = CourseExerciseAssignmentForm(data={'online_realizations': [cycles[0].pk]},
            preference=preference, user=self.scheduler, allow_staff=True)
        for form in (declaration, assignment):
            self.assertTrue(form.is_valid(), form.errors)
        User.objects.filter(pk=self.scheduler.pk).delete()
        for form in (declaration, assignment):
            with self.assertRaisesMessage(ValueError, 'Only the course holder'):
                form.save()
        preference.refresh_from_db()
        self.assertEqual(preference.online_cycles, 1)
        self.assertFalse(preference.assignment_confirmed)
        self.assertFalse(preference.online_realizations.exists())

    def test_save_error_is_preserved_in_the_single_inline_delivery_panel(self):
        self.refresh([(self.teacher, 4, 1)])
        self.activity.teachers.add(self.manager)
        self.lecture_for(self.manager)
        cycle = ActivityRealization.objects.create(activity=self.activity)
        cycle.teachers.add(self.teacher)
        self.client.force_login(self.manager_user)
        url = reverse("teacher_single_preferences", kwargs={"timetable_slug": self.timetable.slug,
                                                            "teacher_id": self.manager.pk})
        response = self.client.post(url, {"action": "save_course_online", "subject_id": self.subject.pk,
                                         "online_cycles": "1", "online_realizations": [cycle.pk]})
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, "html.parser")
        panels = soup.select(".own_activity [data-course-delivery-form]")
        self.assertEqual(len(panels), 1)
        for panel in panels:
            self.assertIn("Create the announced exercise realizations", panel.select_one(".errorlist.nonfield").get_text())
            self.assertEqual(panel.select_one('[name="online_cycles"]')["value"], "1")
            self.assertEqual(panel.select_one('[name="online_realizations"][checked]')["value"], str(cycle.pk))
        identifiers = [element["id"] for panel in panels for element in panel.select("[id]")]
        self.assertEqual(len(identifiers), len(set(identifiers)))
        self.assertFalse(CourseExerciseDeliveryPreference.objects.exists())

    def test_inline_field_errors_have_unique_ids_matching_their_activity_inputs(self):
        self.refresh([(self.teacher, 4, 1)])
        self.activity.teachers.add(self.manager)
        self.lecture_for(self.manager)
        self.create_cycles()
        self.client.force_login(self.manager_user)
        url = reverse("teacher_single_preferences", kwargs={"timetable_slug": self.timetable.slug,
                                                            "teacher_id": self.manager.pk})
        for count, field_name in (("2", "online_cycles"), ("1", "online_realizations")):
            with self.subTest(field=field_name):
                response = self.client.post(url, {"action": "save_course_online", "subject_id": self.subject.pk,
                                                 "online_cycles": count})
                self.assertEqual(response.status_code, 200)
                soup = BeautifulSoup(response.content, "html.parser")
                panels = soup.select(".own_activity [data-course-delivery-form]")
                self.assertEqual(len(panels), 1)
                for panel in panels:
                    errors = panel.select_one(".errorlist[id]")
                    self.assertIsNotNone(errors)
                    field_id = errors["id"].removesuffix("_error")
                    self.assertTrue(field_id.endswith("_" + field_name))
                    self.assertIsNotNone(panel.find(id=field_id))
                    if field_name == "online_cycles":
                        field = panel.select_one('[name="online_cycles"]')
                        self.assertEqual(field["id"], field_id)
                        self.assertIn(errors["id"], field.get("aria-describedby", "").split())
                    else:
                        group = panel.select_one("fieldset[data-course-cycle-choices]")
                        self.assertIsNotNone(group)
                        self.assertIn("Select the cycles and assistants", group.select_one("legend").get_text())
                        self.assertEqual(group.get("aria-invalid"), "true")
                        self.assertIn(errors["id"], group.get("aria-describedby", "").split())
                        self.assertIsNotNone(group.find(id=errors["id"]))
                identifiers = [element["id"] for panel in panels for element in panel.select("[id]")]
                self.assertEqual(len(identifiers), len(set(identifiers)))

    def test_two_assistants_are_one_cycle_and_lectures_are_excluded_from_N(self):
        self.refresh([(self.teacher, 4, 2), (self.other, 4, 2)])
        lecture = self.lecture_for(self.teacher)
        TeacherSubjectCycles.objects.create(timetable_set=self.ttset, subject_code=self.subject.code,
            teacher_code=self.teacher.code, lecture_type=lecture.lecture_type_id, cycles=30, instruction_type=1)
        self.assertEqual(course_exercise_count(self.timetable, self.subject), 4)

    def test_N_combines_exercise_types_only_in_the_configured_studis_set(self):
        self.refresh([(self.teacher, 4, 1)])
        av = LectureType.objects.create(name="Tutorial", short_name="AV", duration=2)
        TeacherSubjectCycles.objects.create(timetable_set=self.ttset, subject_code=self.subject.code,
            teacher_code=self.teacher.code, lecture_type=av.pk, cycles=3, instruction_type=1)
        extra = TimetableSet.objects.create(name="Other source", slug="other-source")
        extra.timetables.add(self.timetable)
        TeacherSubjectCycles.objects.create(timetable_set=extra, subject_code=self.subject.code,
            teacher_code=self.teacher.code, lecture_type=self.lt.pk, cycles=100, instruction_type=1)
        self.assertEqual(course_exercise_count(self.timetable, self.subject), 7)

    def test_only_studis_holder_can_declare_and_select_cycles(self):
        self.refresh([(self.teacher, 4, 1)])
        self.assertFalse(can_declare_course_delivery(self.user, self.subject, self.timetable))
        self.lecture_for(self.teacher)
        self.assertFalse(can_declare_course_delivery(self.user, self.subject, self.timetable))
        self.assertFalse(can_declare_course_delivery(self.scheduler, self.subject, self.timetable))
        self.assertTrue(can_declare_course_delivery(self.manager_user, self.subject, self.timetable))
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.post(self.course_url(), {"action": "save_course_online", "online_cycles": "1"}).status_code, 403)
        self.assertEqual(self.client.post(self.course_url(), {"action": "assign_course_online", "online_realizations": []}).status_code, 403)
        self.client.force_login(self.user)
        assistant_page = self.client.get(self.course_url())
        self.assertContains(assistant_page, "data-course-delivery-form")
        assistant_form = BeautifulSoup(assistant_page.content, "html.parser").select_one("[data-course-delivery-form]")
        self.assertTrue(assistant_form.select_one("[data-online-cycles]").has_attr("disabled"))
        self.assertEqual(self.client.post(self.course_url(), {"action": "save_course_online", "online_cycles": "1"}).status_code, 403)
        self.client.force_login(self.manager_user)
        cycles = self.create_cycles()
        self.assertEqual(self.client.post(self.course_url(), {"action": "save_course_online", "online_cycles": "1", "online_realizations": [cycles[0].pk]}).status_code, 302)
        self.assertEqual(self.client.post(self.course_url(), {"action": "assign_course_online", "online_realizations": [cycles[0].pk]}).status_code, 302)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[0].pk})

    def test_holder_can_select_online_cycles_directly_without_scheduler_approval(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        self.declare(1)
        self.client.force_login(self.manager_user)
        response = self.client.get(self.course_url())
        self.assertContains(response, "Select the cycles and assistants for online delivery")
        response = self.client.post(self.course_url(), {"action": "assign_course_online", "online_realizations": [cycles[1].pk]})
        self.assertEqual(response.status_code, 302)
        preference = CourseExerciseDeliveryPreference.objects.get()
        self.assertEqual(preference.assigned_by, self.manager_user)
        self.assertEqual(course_request_status(preference)[0], "assigned")
        self.assertEqual(approved_online_ids(self.timetable), {cycles[1].pk})

    def test_locked_preferences_block_holder_selection_and_hide_editor(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        preference = self.declare(1)
        self.timetable.preferenceset.locked = True
        self.timetable.preferenceset.save()
        self.client.force_login(self.manager_user)
        response = self.client.get(self.course_url())
        self.assertNotContains(response, 'name="action" value="assign_course_online"')
        self.assertEqual(self.client.post(self.course_url(), {"action": "assign_course_online", "online_realizations": [cycles[0].pk]}).status_code, 403)
        form = CourseExerciseAssignmentForm(data={"online_realizations": [cycles[0].pk]}, preference=preference, user=self.manager_user)
        with self.assertRaisesMessage(ValueError, "locked"):
            form.save()

    def test_assistant_cannot_bypass_holder_permission_using_assignment_form(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        form = CourseExerciseAssignmentForm(data={"online_realizations": [cycles[0].pk]}, preference=self.declare(1),
                                            user=self.user, allow_staff=True)
        with self.assertRaisesMessage(ValueError, "Only the course holder"):
            form.save()

    def test_individual_or_legacy_onsite_flags_cannot_automatically_make_a_cycle_online(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        TeacherSubjectCycles.objects.filter(teacher_code=self.teacher.code).update(cycles_on_site=0)
        TeacherActivityDeliveryPreference.objects.create(timetable=self.timetable, teacher=self.teacher,
                                                         activity=self.activity, online_cycles=4)
        self.remote_room()
        self.assertEqual(approved_online_ids(self.timetable), set())
        result = self.solve()
        self.assertTrue(result.success, result.messages)
        self.assertTrue(all(allocation.classroom_id == self.room.pk for allocation in result.allocations))
        self.assertEqual(len(result.allocations), len(cycles))

    def test_positive_request_waits_for_manual_coordination_and_source_realizations(self):
        self.refresh([(self.teacher, 4, 1)])
        preference = self.declare(1)
        self.assertEqual(course_request_status(preference)[0], "pending")
        with self.assertRaisesMessage(ValueError, "manual assistant assignment"):
            approved_online_ids(self.timetable)
        form = CourseExerciseAssignmentForm(data={"online_realizations": []}, preference=preference, user=self.scheduler)
        self.assertFalse(form.is_valid())
        self.create_cycles()
        result = self.solve()
        self.assertFalse(result.success)
        self.assertIn("manual assistant assignment", " ".join(result.messages))

    def test_confirmed_cycles_not_a_random_assistant_are_scheduled_online(self):
        self.refresh([(self.teacher, 1, 1), (self.other, 3, 1)])
        cycles = self.create_cycles()
        selected = next(cycle for cycle in cycles if cycle.teachers.filter(pk=self.teacher.pk).exists())
        preference = self.confirm(self.declare(1), [selected])
        self.assertEqual(course_request_status(preference)[0], "assigned")
        self.assertEqual(approved_online_ids(self.timetable), {selected.pk})
        remote = self.remote_room()
        result = self.solve()
        self.assertTrue(result.success, result.messages)
        self.assertEqual({allocation.activityRealization_id for allocation in result.allocations if allocation.classroom_id == remote.pk}, {selected.pk})
        self.assertEqual(sum(allocation.classroom_id == self.room.pk for allocation in result.allocations), 3)

    def test_shared_online_cycle_counts_once_towards_M(self):
        self.refresh([(self.teacher, 4, 2), (self.other, 4, 2)])
        cycles = self.create_cycles()
        selected = cycles[0]
        self.confirm(self.declare(1), [selected])
        remote = self.remote_room()
        result = self.solve()
        self.assertTrue(result.success, result.messages)
        self.assertEqual(sum(allocation.classroom_id == remote.pk for allocation in result.allocations), 1)

    def test_changing_M_or_the_assistant_requires_a_new_manual_confirmation(self):
        self.refresh([(self.teacher, 8, 1)])
        cycles = self.create_cycles()
        preference = self.confirm(self.declare(1), [cycles[0]])
        self.declare(2)
        preference.refresh_from_db()
        self.assertEqual(course_request_status(preference)[0], "pending")
        preference = self.confirm(preference, cycles[:2])
        cycles[0].teachers.set([self.other])
        self.assertEqual(course_request_status(preference)[0], "pending")

    def test_zero_clears_the_assignment_and_stale_studis_totals_are_not_accepted(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        preference = self.confirm(self.declare(1), [cycles[0]])
        self.refresh([(self.teacher, 1, 1)])
        self.assertEqual(course_request_status(preference)[0], "pending")
        preference = self.declare(0)
        self.assertEqual(preference.online_realizations.count(), 0)
        self.assertEqual(approved_online_ids(self.timetable), set())

    def test_allocation_and_cycle_picker_enforce_the_explicit_manual_assignment(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        self.confirm(self.declare(1), [cycles[0]])
        remote = self.remote_room()
        with self.assertRaises(ValidationError):
            Allocation.objects.create(timetable=self.timetable, activityRealization=cycles[1], classroom=remote, day="MON", start="08:00")
        with self.assertRaises(ValidationError):
            Allocation.objects.create(timetable=self.timetable, activityRealization=cycles[0], classroom=self.room, day="MON", start="08:00")
        slots = self.reconcile().available_slots(self.activity, self.teacher, realization=cycles[0])
        self.assertTrue(slots)
        self.assertTrue(all(slot["is_virtual"] for slot in slots))

    def test_delivery_is_once_per_subject_under_lecture_and_only_holder_can_edit(self):
        self.refresh([(self.teacher, 4, 1)])
        lecture = self.lecture_for(self.manager)
        self.client.force_login(self.user)
        url = reverse("teacher_single_preferences", kwargs={"timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk})
        response = self.client.get(url)
        soup = BeautifulSoup(response.content, "html.parser")
        readonly = soup.select_one(".own_activity [data-course-delivery-form]")
        self.assertIsNotNone(readonly)
        self.assertTrue(readonly.select_one("[data-online-cycles]").has_attr("disabled"))
        self.assertFalse(readonly.select('button[type="submit"]'))
        self.assertEqual(len(soup.select("[data-activity-requirements] [data-online-cycles]")), 0)
        self.assertNotIn("online_cycles", ActivityMinimalForm(instance=self.activity, teacher=self.teacher, timetable=self.timetable).fields)
        self.client.force_login(self.manager_user)
        url = reverse("teacher_single_preferences", kwargs={"timetable_slug": self.timetable.slug, "teacher_id": self.manager.pk})
        soup = BeautifulSoup(self.client.get(url).content, "html.parser")
        self.assertEqual(len(soup.select(".own_activity [data-course-delivery-form]")), 1)
        self.assertFalse(soup.select("[data-preference-paint], [data-preference-cycle]"))
        self.assertFalse(soup.select('.course-delivery-readonly'))
        self.activity.teachers.add(self.manager)
        soup = BeautifulSoup(self.client.get(url).content, "html.parser")
        self.assertEqual(len(soup.select(".own_activity [data-course-delivery-form]")), 1)
        self.assertIsNotNone(soup.select_one(f'#activity-{lecture.pk} [data-course-delivery-form]'))
        self.assertIsNone(soup.select_one(f'#activity-{self.activity.pk} [data-course-delivery-form]'))
        identifiers = [element["id"] for element in soup.select("[data-course-delivery-form] [id]")]
        self.assertEqual(len(identifiers), len(set(identifiers)))
        cycles = self.create_cycles()
        saved = self.client.post(url, {"action": "save_course_online", "subject_id": self.subject.pk, "online_cycles": "1", "online_realizations": [cycles[0].pk]})
        self.assertEqual(saved.status_code, 302)
        self.assertTrue(saved['Location'].endswith(f'#activity-{lecture.pk}'))
        self.assertEqual(CourseExerciseDeliveryPreference.objects.get().online_cycles, 1)
        selected = self.client.post(url, {"action": "assign_course_online", "subject_id": self.subject.pk,
                                          "online_realizations": [cycles[0].pk]})
        self.assertEqual(selected.status_code, 302)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[0].pk})

    def test_multiple_subjects_each_get_one_panel_with_a_fallback_for_exercise_only(self):
        self.refresh([(self.teacher, 4, 1)])
        self.activity.teachers.add(self.manager)
        lecture = self.lecture_for(self.manager)
        continuation = Activity.objects.create(activityset=self.activityset, subject=self.subject,
            lecture_type=lecture.lecture_type, type='P', duration=1, name='Continuation lecture')
        continuation.teachers.add(self.manager)
        other = Subject.objects.create(code='OTHER', name='Other course', short_name='OTHER')
        laboratory = Activity.objects.create(activityset=self.activityset, subject=other,
            lecture_type=self.lt, type='LV', duration=2, name='Other labs')
        laboratory.teachers.add(self.manager)
        tutorial_type = LectureType.objects.create(short_name='AV', name='Tutorial', duration=2)
        tutorial = Activity.objects.create(activityset=self.activityset, subject=other,
            lecture_type=tutorial_type, type='AV', duration=2, name='Other tutorials')
        tutorial.teachers.add(self.manager)
        self.client.force_login(self.manager_user)
        url = reverse('teacher_single_preferences', kwargs={
            'timetable_slug': self.timetable.slug, 'teacher_id': self.manager.pk,
        })
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, 'html.parser')
        panels = soup.select('.own_activity [data-course-delivery-form]')
        self.assertEqual(len(panels), 2)
        self.assertEqual({panel.select_one('[name="subject_id"]')['value'] for panel in panels},
                         {str(self.subject.pk), str(other.pk)})
        self.assertIsNotNone(soup.select_one(f'#activity-{lecture.pk} [data-course-delivery-form]'))
        self.assertIsNotNone(soup.select_one(f'#activity-{laboratory.pk} [data-course-delivery-form]'))
        for activity in (self.activity, continuation, tutorial):
            self.assertIsNone(soup.select_one(f'#activity-{activity.pk} [data-course-delivery-form]'))
        identifiers = [element['id'] for panel in panels for element in panel.select('[id]')]
        self.assertEqual(len(identifiers), len(set(identifiers)))

    def test_source_change_between_validation_and_save_rejects_selection(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        form = CourseExerciseAssignmentForm(data={"online_realizations": [cycles[0].pk]},
                                            preference=self.declare(1), user=self.manager_user)
        self.assertTrue(form.is_valid(), form.errors)
        TeacherSubjectCycles.objects.filter(subject_code=self.subject.code).update(cycles=1)
        with self.assertRaisesMessage(ValueError, "exceeds the timetable's limit"):
            form.save()

    def test_staff_queue_lists_only_positive_requests_needing_coordination(self):
        self.refresh([(self.teacher, 4, 1)])
        self.declare(1)
        self.client.force_login(self.scheduler)
        response = self.client.get(reverse("solver_dashboard", kwargs={"timetable_slug": self.timetable.slug}))
        self.assertContains(response, "Online exercise cycles awaiting course holder selection")
        self.assertContains(response, self.course_url())
        self.assertContains(self.client.get(self.course_url()), "data-course-delivery-form")

    def test_staff_can_resolve_dashboard_requests_with_validation_and_audit(self):
        self.refresh([(self.teacher, 4, 1)])
        cycles = self.create_cycles()
        self.declare(1)
        self.timetable.preferenceset.locked = True
        self.timetable.preferenceset.save()
        self.client.force_login(self.scheduler)
        invalid = self.client.post(self.course_url(), {"action": "save_course_online", "online_cycles": "2",
                                                      "online_realizations": [cycle.pk for cycle in cycles[:2]]})
        self.assertContains(invalid, "At most 1 exercise cycles may be online")
        preference = CourseExerciseDeliveryPreference.objects.get()
        self.assertFalse(preference.assignment_confirmed)
        response = self.client.post(self.course_url(), {"action": "save_course_online", "online_cycles": "1",
                                                       "online_realizations": [cycles[0].pk]})
        self.assertEqual(response.status_code, 302)
        preference.refresh_from_db()
        self.assertEqual(preference.requested_by, self.scheduler)
        self.assertEqual(preference.assigned_by, self.scheduler)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[0].pk})
        response = self.client.post(self.course_url(), {"action": "assign_course_online",
                                                       "online_realizations": [cycles[1].pk]})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(approved_online_ids(self.timetable), {cycles[1].pk})
        dashboard = self.client.get(reverse("solver_dashboard", kwargs={"timetable_slug": self.timetable.slug}))
        self.assertNotContains(dashboard, self.course_url())
