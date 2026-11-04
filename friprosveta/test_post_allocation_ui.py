from datetime import datetime
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.management.base import CommandError
from django.db import close_old_connections
from django.test import Client, TestCase, TransactionTestCase
from django.urls import reverse

from friprosveta.models import Activity, LectureType, Subject
from friprosveta.services.group_assignment_safety import (
    TimetableOperationBusy, locked_timetable, timetable_operation_lock,
)
from friprosveta.services.ortools_solver import ORToolsTimetableSolver
from timetable.models import ActivitySet, GroupSet, Timetable


class PostAllocationWorkflowTests(TestCase):
    def setUp(self):
        groupset = GroupSet.objects.create(name="Maintenance groups", slug="maint-groups", created=datetime.now())
        activityset = ActivitySet.objects.create(name="Maintenance activities", slug="maint-activities")
        self.timetable = Timetable.objects.create(
            name="Maintenance timetable", slug="maint-tt", groupset=groupset, activityset=activityset,
        )
        subject = Subject.objects.create(code="MAINT", name="Maintenance course")
        lecture_type = LectureType.objects.create(short_name="LV", name="Lab", duration=2)
        Activity.objects.create(
            activityset=activityset, subject=subject, lecture_type=lecture_type,
            type="LV", duration=2,
        )
        self.staff = User.objects.create_superuser(username="maint-admin", password="pw", email="staff@example.org")
        self.regular = User.objects.create_user(username="maint-user", password="pw")
        self.url = reverse("post_allocation_workflows", kwargs={"timetable_slug": self.timetable.slug})

    def test_solver_dashboard_links_to_all_maintenance_workflows(self):
        self.client.force_login(self.staff)
        dashboard = self.client.get(reverse("solver_dashboard", kwargs={"timetable_slug": self.timetable.slug}))
        self.assertContains(dashboard, self.url)
        with patch("friprosveta.post_allocation_views.call_command") as command:
            response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertNotEqual(response.context["forms"]["assign_late_exercise_groups"]["details"].id_for_label,
                            response.context["forms"]["redistribute_students"]["details"].id_for_label)
        self.assertNotEqual(response.context["forms"]["assign_late_exercise_groups"]["time_limit"].id_for_label,
                            response.context["forms"]["redistribute_students"]["time_limit"].id_for_label)
        for workflow in (
            'maintain_published_timetable', 'place_missing_cycles', 'retire_surplus_cycles',
            "prepare_lecture_memberships", "prepare_late_exercise_groups", "assign_late_exercise_groups",
            "redistribute_students", "reconcile_pad_exercises", "balance_exercise_groups",
        ):
            self.assertContains(response, 'value="{}"'.format(workflow))
        command.assert_not_called()

    def test_workflows_require_superuser_and_csrf(self):
        payload = {"workflow": "reconcile_pad_exercises", "action": "apply"}
        self.assertEqual(self.client.get(self.url).status_code, 302)
        self.client.force_login(self.regular)
        self.assertEqual(self.client.get(self.url).status_code, 403)
        self.assertEqual(self.client.post(self.url, payload).status_code, 403)
        self.client.force_login(self.staff)
        self.assertEqual(self.client.get(reverse(
            "post_allocation_workflows", kwargs={"timetable_slug": "missing"},
        )).status_code, 404)
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.staff)
        self.assertEqual(protected.post(self.url, payload).status_code, 403)

    @patch("friprosveta.post_allocation_views.call_command")
    def test_preview_and_apply_dispatch_validated_command_options(self, command):
        self.client.force_login(self.staff)
        command.side_effect = lambda *args, **kwargs: kwargs["stdout"].write("Previewed result\n")
        workflows = (
            ('maintain_published_timetable', {'details': True, 'max_extra_students': '0'},
             {'details': True, 'max_extra_students': 0}),
            ('place_missing_cycles', {'subject_code': 'MAINT'}, {'subject': ['MAINT']}),
            ('retire_surplus_cycles', {'subject_code': 'MAINT', 'details': 'on'},
             {'subject': ['MAINT'], 'details': True}),
            ('prepare_lecture_memberships', {'subject_code': 'MAINT', 'accept_clashes': 'on'},
             {'subject': ['MAINT'], 'accept_clashes': True, 'details': False}),
            ("prepare_late_exercise_groups", {"subject_code": "MAINT", "lv_size": "12", "av_size": "30", "lab_size": "15"},
             {"subject": ["MAINT"], "lv_size": 12, "av_size": 30, "lab_size": 15}),
            ("assign_late_exercise_groups", {"time_limit": "8"},
             {"time_limit": 8, "accept_clashes": False}),
            ("balance_exercise_groups", {"time_limit": "10", "type": "AV"},
             {"all_subjects": True, "time_limit": 10, "type": "AV", "details": False, "max_extra_students": 2}),
            ("redistribute_students", {"time_limit": "3", "max_extra_students": "0", "passes": "2"},
             {"max_extra_students": 0, "allow_new_clashes": False}),
            ("reconcile_pad_exercises", {"subject_code": "MAINT", "details": "on"},
             {"subject": ["MAINT"], "details": True}),
        )
        for workflow, fields, expected in workflows:
            for action, apply in (("preview", False), ("apply", True)):
                with self.subTest(workflow=workflow, action=action):
                    response = self.client.post(self.url, {"workflow": workflow, "action": action, **fields})
                    if apply:
                        self.assertRedirects(response, self.url, fetch_redirect_response=False)
                        response = self.client.get(self.url)
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.context["succeeded"])
                    if not apply:
                        self.assertTrue(response.context["forms"][workflow].is_bound)
                        self.assertEqual(response.context["forms"][workflow][next(iter(fields))].value(),
                                         fields[next(iter(fields))])
                    args, options = command.call_args
                    self.assertEqual(args, (workflow, self.timetable.slug))
                    self.assertEqual(options["apply"], apply)
                    for name, value in expected.items():
                        self.assertEqual(options[name], value)
                    self.assertEqual("--apply" in response.context["command"], apply)

    @patch("friprosveta.post_allocation_views.call_command")
    def test_preview_keeps_course_size_and_clash_options_for_apply(self, command):
        self.client.force_login(self.staff)
        command.side_effect = lambda *args, **kwargs: kwargs["stdout"].write("Previewed result\n")
        preview = self.client.post(self.url, {
            "workflow": "prepare_late_exercise_groups", "action": "preview",
            "subject_code": "MAINT", "lv_size": "12", "av_size": "30", "lab_size": "15",
        })
        self.assertEqual(preview.status_code, 200)
        form = preview.context["forms"]["prepare_late_exercise_groups"]
        self.assertEqual(form["subject_code"].value(), "MAINT")
        self.assertEqual(form["lv_size"].value(), "12")
        self.assertContains(preview, "Previewed result")

        clash_preview = self.client.post(self.url, {
            "workflow": "assign_late_exercise_groups", "action": "preview",
            "time_limit": "8", "accept_clashes": "on", "same_cohort_only": "on",
        })
        self.assertEqual(clash_preview.status_code, 200)
        form = clash_preview.context["forms"]["assign_late_exercise_groups"]
        self.assertTrue(form["accept_clashes"].value())
        self.assertTrue(form["same_cohort_only"].value())

    @patch("friprosveta.post_allocation_views.call_command")
    def test_invalid_course_or_parameters_never_execute(self, command):
        self.client.force_login(self.staff)
        for workflow, fields in (
            ("reconcile_pad_exercises", {"subject_code": "FOREIGN"}),
            ("prepare_late_exercise_groups", {"lv_size": "0", "av_size": "30", "lab_size": "15"}),
            ("assign_late_exercise_groups", {"time_limit": "0"}),
            ("balance_exercise_groups", {"time_limit": "10", "type": "P"}),
            ("redistribute_students", {"time_limit": "3", "max_extra_students": "-1", "passes": "2"}),
        ):
            with self.subTest(workflow=workflow):
                response = self.client.post(self.url, {"workflow": workflow, "action": "apply", **fields})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["forms"][workflow].errors)
        command.assert_not_called()

    @patch("friprosveta.post_allocation_views.call_command")
    def test_apply_reports_a_command_failure(self, command):
        self.client.force_login(self.staff)
        command.side_effect = CommandError("Timetable changed; retry the preview")
        response = self.client.post(self.url, {
            "workflow": "reconcile_pad_exercises", "action": "apply", "subject_code": "MAINT",
        })
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["succeeded"])
        self.assertContains(response, "Timetable changed; retry the preview")

    @patch("friprosveta.post_allocation_views.call_command")
    def test_refresh_after_apply_does_not_resubmit_the_command(self, command):
        self.client.force_login(self.staff)
        command.side_effect = lambda *args, **kwargs: kwargs["stdout"].write("Applied one course\n")
        response = self.client.post(self.url, {
            "workflow": "reconcile_pad_exercises", "action": "apply", "subject_code": "MAINT",
        })
        self.assertRedirects(response, self.url, fetch_redirect_response=False)
        self.assertEqual(command.call_count, 1)
        first_get = self.client.get(self.url)
        self.assertContains(first_get, "Applied one course")
        second_get = self.client.get(self.url)
        self.assertIsNone(second_get.context["command"])
        self.assertEqual(command.call_count, 1)


class TimetableOperationCoordinationTests(TransactionTestCase):
    def setUp(self):
        groupset = GroupSet.objects.create(name="Lock groups", slug="lock-groups", created=datetime.now())
        activityset = ActivitySet.objects.create(name="Lock activities", slug="lock-activities")
        self.timetable = Timetable.objects.create(name="Locked", slug="lock-tt", groupset=groupset,
                                                  activityset=activityset)

    def test_fallback_operation_locks_are_released_and_not_retained(self):
        from friprosveta.services import group_assignment_safety
        with patch.object(group_assignment_safety.connection, "vendor", "sqlite"):
            with self.assertRaisesMessage(ValueError, "operation failed"):
                with timetable_operation_lock(self.timetable):
                    self.assertIn(self.timetable.pk, group_assignment_safety._operation_locks)
                    with self.assertRaises(TimetableOperationBusy):
                        with timetable_operation_lock(self.timetable):
                            self.fail("The same timetable must remain locked.")
                    raise ValueError("operation failed")
            self.assertNotIn(self.timetable.pk, group_assignment_safety._operation_locks)
            with timetable_operation_lock(self.timetable):
                self.assertIn(self.timetable.pk, group_assignment_safety._operation_locks)
            self.assertNotIn(self.timetable.pk, group_assignment_safety._operation_locks)

    def test_solver_and_maintenance_cannot_overlap_on_separate_connections(self):
        def try_maintenance():
            close_old_connections()
            try:
                with locked_timetable(self.timetable):
                    return "acquired"
            except TimetableOperationBusy:
                return "busy"
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with timetable_operation_lock(self.timetable):
                self.assertEqual(pool.submit(try_maintenance).result(), "busy")
            self.assertEqual(pool.submit(try_maintenance).result(), "acquired")

        solver = ORToolsTimetableSolver(self.timetable)
        with patch.object(solver, "solve") as solve:
            with locked_timetable(self.timetable):
                with ThreadPoolExecutor(max_workers=1) as pool:
                    def try_solver():
                        close_old_connections()
                        try:
                            solver.solve_and_save()
                        except TimetableOperationBusy:
                            return "busy"
                        finally:
                            close_old_connections()
                    self.assertEqual(pool.submit(try_solver).result(), "busy")
            solve.assert_not_called()
