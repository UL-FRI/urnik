from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import Client, TestCase
from django.urls import reverse

from friprosveta.models import Activity, LectureType
from friprosveta.services.activity_splitting import split_activity
from friprosveta.services.activity_time_preferences import ActivityTimePreferenceIndex, activity_time_overlay
from friprosveta.services.cycle_reconciliation import CycleBlocked
from friprosveta.services.ortools_solver import ORToolsSolverOptions, ORToolsTimetableSolver
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from timetable.models import (
    ActivityRealization, ActivitySet, Allocation, Group, GroupTimePreference, PreferenceSet, Resource,
    Tag, TagTimePreference, Teacher, TeacherActivityTimePreference, TeacherDescriptivePreference, TeacherTimePreference, Timetable,
    WEEKDAYS, WORKHOURS,
)
from timetable.trade_validation import validate_trade_destinations


class ActivityPreferenceFixtures(CycleReconciliationFixtures):
    def preference(self, *, teacher=None, activity=None, preferenceset=None, **kwargs):
        values = {"day": "MON", "start": "08:00", "duration": 1, "level": "WANT"}
        values.update(kwargs)
        return TeacherActivityTimePreference.objects.create(
            preferenceset=preferenceset or self.prefset, teacher=teacher or self.teacher,
            activity=activity or self.activity, **values,
        )

    def editor_url(self, *, teacher=None, activity=None):
        return reverse("teacher_activity_time_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": (teacher or self.teacher).pk,
            "activity_id": (activity or self.activity).pk,
        })

    def new_activity(self, *, activityset=None):
        return Activity.objects.create(
            activityset=activityset or self.activityset, subject=self.subject,
            lecture_type=self.lt, type="LV", duration=2, name="Other labs", short_name="OTHER_LV",
        )


class ActivityTimeEditorTests(ActivityPreferenceFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)

    def test_editor_renders_group_reference_and_saves_only_this_teacher_activity_and_set(self):
        global_preference = TeacherTimePreference.objects.create(
            preferenceset=self.prefset, teacher=self.teacher, day="FRI", start="08:00", level="CANT",
        )
        colleague = self.preference(teacher=self.other)
        other_activity = self.preference(activity=self.new_activity())
        other_set = PreferenceSet.objects.create(name="Other", slug="other")
        other_period = self.preference(preferenceset=other_set)

        response = self.client.post(self.editor_url(), {
            "slot_MON_1": "CANT", "slot_MON_2": "CANT", "slot_TUE_3": "WANT", "slot_FRI_14": "HATE",
            "teacher": self.other.pk, "preferenceset": other_set.pk,
        }, follow=True)

        self.assertContains(response, "Activity time preferences saved.")
        self.assertNotContains(response, 'id="activity-group-reference')
        preferences = TeacherActivityTimePreference.objects.filter(
            teacher=self.teacher, activity=self.activity, preferenceset=self.prefset,
        )
        self.assertEqual(set(preferences.values_list("day", "start", "duration", "level")), {
            ("MON", "08:00", 2, "CANT"), ("TUE", "10:00", 1, "WANT"), ("FRI", "21:00", 1, "HATE"),
        })
        for model, record in ((TeacherTimePreference, global_preference),
                              (TeacherActivityTimePreference, colleague),
                              (TeacherActivityTimePreference, other_activity),
                              (TeacherActivityTimePreference, other_period)):
            self.assertTrue(model.objects.filter(pk=record.pk).exists())
        self.assertContains(response, 'value="CANT" selected')

    def test_limits_and_invalid_values_preserve_existing_choices(self):
        preference = self.preference()
        for level, count in (("HATE", 6), ("WANT", 16), ("INVALID", 1)):
            with self.subTest(level=level):
                slots = [(day, i) for day, _label in WEEKDAYS for i in range(len(WORKHOURS))]
                response = self.client.post(self.editor_url(), {
                    "slot_{}_{}".format(day, index): level for day, index in slots[:count]
                })
                self.assertEqual(response.status_code, 200)
                self.assertTrue(response.context["form"].errors)
                self.assertTrue(TeacherActivityTimePreference.objects.filter(pk=preference.pk, level="WANT").exists())

    def test_limits_are_independent_per_activity_and_clearing_is_scoped(self):
        first = self.preference(day="FRI", start="16:00", duration=5, level="HATE")
        second_activity = self.new_activity()
        second_activity.teachers.add(self.teacher)
        response = self.client.post(self.editor_url(activity=second_activity), {
            "slot_MON_{}".format(index): "HATE" for index in range(5)
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(TeacherActivityTimePreference.objects.filter(pk=first.pk).exists())
        self.client.post(self.editor_url(), {})
        self.assertFalse(TeacherActivityTimePreference.objects.filter(pk=first.pk).exists())
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=second_activity).exists())

    def test_colleague_access_and_unassigned_or_foreign_activities_are_rejected(self):
        self.assertEqual(self.client.get(self.editor_url(teacher=self.other)).status_code, 403)
        self.assertEqual(self.client.post(self.editor_url(teacher=self.other), {"slot_MON_1": "WANT"}).status_code, 403)
        self.assertEqual(self.client.get(self.editor_url(activity=self.new_activity())).status_code, 404)
        foreign = self.new_activity(activityset=ActivitySet.objects.create(name="Other", slug="other"))
        foreign.teachers.add(self.teacher)
        self.assertEqual(self.client.post(self.editor_url(activity=foreign), {}).status_code, 404)

    def test_locked_preferences_are_read_only_and_staff_without_a_teacher_can_edit(self):
        self.prefset.locked = True
        self.prefset.save(update_fields=["locked"])
        response = self.client.get(self.editor_url())
        self.assertContains(response, "Settings are locked.")
        self.assertContains(response, "disabled")
        self.assertNotContains(response, "Save activity time preferences")
        self.assertEqual(self.client.post(self.editor_url(), {"slot_MON_1": "CANT"}).status_code, 403)

        self.client.force_login(User.objects.create_user("time-staff", is_staff=True))
        self.assertEqual(self.client.post(self.editor_url(), {"slot_MON_1": "CANT"}).status_code, 302)
        self.assertEqual(TeacherActivityTimePreference.objects.get().teacher_id, self.teacher.pk)

    def test_csrf_is_required(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        self.assertEqual(client.post(self.editor_url(), {"slot_MON_1": "CANT"}).status_code, 403)

    def test_editor_has_slovenian_labels(self):
        response = self.client.get(self.editor_url(), HTTP_ACCEPT_LANGUAGE="sl")
        self.assertContains(response, "Časovne preference dejavnosti")
        self.assertContains(response, "Vijolična šrafura")
        self.assertContains(response, "Shrani časovne preference dejavnosti")

    def test_inline_grid_covers_realization_only_assignments_without_a_standalone_link(self):
        self.activity.teachers.remove(self.teacher)
        realization = ActivityRealization.objects.create(activity=self.activity)
        realization.teachers.add(self.teacher)
        response = self.client.get(reverse("teacher_single_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk,
        }))
        self.assertNotContains(response, self.editor_url())
        self.assertContains(response, 'class="time_preferences activity-time-grid"')
        self.assertEqual(self.client.get(self.editor_url()).status_code, 200)

    def test_duration_bounds_and_unique_teacher_activity_slot_are_enforced(self):
        with self.assertRaises(ValidationError):
            TeacherActivityTimePreference(
                preferenceset=self.prefset, teacher=self.teacher, activity=self.activity,
                day="MON", start="21:00", duration=2, level="WANT",
            ).full_clean()
        self.preference()
        with transaction.atomic():
            with self.assertRaises(IntegrityError):
                self.preference()


class ActivityGroupOverlayTests(ActivityPreferenceFixtures, TestCase):
    def test_inherited_and_tag_restrictions_use_the_groups_of_this_activity(self):
        my_cycle = ActivityRealization.objects.create(activity=self.activity)
        my_cycle.teachers.add(self.teacher)
        my_cycle.groups.add(self.group)
        other_group = Group.objects.create(
            groupset=self.groupset, name="Other cohort", short_name="2_OTHER_LV", size=20,
        )
        other_cycle = ActivityRealization.objects.create(activity=self.activity)
        other_cycle.teachers.add(self.other)
        other_cycle.groups.add(other_group)
        self.activity.groups.add(other_group)
        GroupTimePreference.objects.create(
            preferenceset=self.prefset, group=self.parent, level="CANT", day="MON", start="08:00", duration=2,
        )
        GroupTimePreference.objects.create(
            preferenceset=self.prefset, group=other_group, level="CANT", day="TUE", start="08:00",
        )
        tag = Tag.objects.create(name="Group reservation")
        tag.groups.add(self.parent)
        TagTimePreference.objects.create(
            preferenceset=self.prefset, tag=tag, level="HATE", day="WED", start="10:00",
        )
        foreign_set = PreferenceSet.objects.create(name="Foreign", slug="foreign")
        GroupTimePreference.objects.create(
            preferenceset=foreign_set, group=self.group, level="CANT", day="FRI", start="08:00",
        )

        overlay = activity_time_overlay(self.timetable, self.activity, self.teacher)

        self.assertFalse(overlay["provisional"])
        self.assertEqual(set(overlay["groups"]), {self.group, other_group})
        self.assertEqual(set(overlay["slots"]), {("MON", "08:00"), ("MON", "09:00"), ("TUE", "08:00"), ("WED", "10:00")})
        self.assertEqual(overlay["slots"][("MON", "08:00")][0]["groups"], [self.group.short_name])
        self.assertIn(self.parent.short_name, overlay["slots"][("MON", "08:00")][0]["source"])
        self.assertIn(tag.name, overlay["slots"][("WED", "10:00")][0]["source"])

        self.client.force_login(self.user)
        response = self.client.get(self.editor_url())
        self.assertContains(response, "group-blocked")
        self.assertContains(response, self.parent.short_name)
        self.assertContains(response, tag.name)
        self.assertFalse(TeacherActivityTimePreference.objects.exists())

    def test_group_reference_is_only_in_the_grid_and_missing_groups_are_explicit(self):
        self.client.force_login(self.user)
        response = self.client.get(self.editor_url())
        self.assertNotContains(response, "Group availability reference")
        cycle = ActivityRealization.objects.create(activity=self.activity)
        cycle.teachers.add(self.teacher)
        response = self.client.get(self.editor_url())
        self.assertNotContains(response, "Group availability reference")
        self.activity.groups.clear()
        response = self.client.get(self.editor_url())
        self.assertContains(response, "Groups are not assigned yet")

    def test_pad_placeholders_are_excluded_and_global_unavailability_remains_distinct(self):
        pad = Group.objects.create(groupset=self.groupset, name="PAD", short_name="CYCLE_PAD", size=10)
        self.activity.groups.add(pad)
        GroupTimePreference.objects.create(
            preferenceset=self.prefset, group=pad, level="CANT", day="MON", start="08:00",
        )
        TeacherTimePreference.objects.create(
            preferenceset=self.prefset, teacher=self.teacher, level="HATE", day="TUE", start="09:00",
        )
        overlay = activity_time_overlay(self.timetable, self.activity, self.teacher)
        self.assertNotIn(pad, overlay["groups"])
        self.assertNotIn(("MON", "08:00"), overlay["slots"])
        self.assertIn(("TUE", "09:00"), overlay["global_unavailable"])

    def test_respected_timetable_occupancy_does_not_define_group_time_preferences(self):
        respected = Timetable.objects.create(name="Partner timetable", slug="partner")
        self.timetable.respects.add(respected)
        cycle = ActivityRealization.objects.create(activity=self.activity)
        cycle.groups.add(self.group)
        Allocation.objects.create(
            timetable=respected, activityRealization=cycle, day="THU", start="10:00", classroom=self.room,
        )
        overlay = activity_time_overlay(self.timetable, self.activity, self.teacher)
        self.assertEqual(overlay["slots"], {})

    def test_current_allocations_do_not_define_group_time_preferences(self):
        own_cycle, _allocation = self.cycle(day="MON", start="08:00", group=self.group)
        other = ActivityRealization.objects.create(activity=self.new_activity())
        other.groups.add(self.group)
        Allocation.objects.create(
            timetable=self.timetable, activityRealization=other, classroom=self.room, day="TUE", start="10:00",
        )
        overlay = activity_time_overlay(self.timetable, self.activity, self.teacher)
        self.assertNotIn(("MON", "08:00"), overlay["slots"])
        self.assertEqual(overlay["slots"], {})


class LectureGroupAvailabilityTests(ActivityPreferenceFixtures, TestCase):
    def setUp(self):
        super().setUp()
        lecture_type = LectureType.objects.create(name="Lecture", short_name="P", duration=2)
        self.activity.type = "P"
        self.activity.lecture_type = lecture_type
        self.activity.save(update_fields=["type", "lecture_type"])
        self.client.force_login(self.user)
        self.page_url = reverse("teacher_single_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk,
        })
        GroupTimePreference.objects.create(
            preferenceset=self.prefset, group=self.parent, level="CANT", day="MON", start="08:00", duration=2,
        )

    def test_lecture_group_slots_are_disabled_neutral_and_excluded_from_preference_counts(self):
        self.preference(level="WANT", duration=2)
        response = self.client.get(self.page_url)
        soup = BeautifulSoup(response.content, "html.parser")
        blocked = soup.select('td[data-group-locked="true"]')
        self.assertEqual(len(blocked), 2)
        for cell in blocked:
            self.assertTrue(cell.select_one("select").has_attr("disabled"))
            self.assertEqual(cell.select_one("option[selected]")["value"], "")
        self.assertContains(response, "For lectures, slots where any attending group is unavailable cannot be marked")

    def test_forged_colours_for_blocked_lecture_hours_are_not_saved(self):
        for level in ("WANT", "HATE", "CANT"):
            with self.subTest(level=level):
                self.preference(level=level)
                response = self.client.post(self.page_url, {
                    "action": "save_activity_times", "activity_id": self.activity.pk,
                    "slot_MON_1": level, "slot_WED_3": "WANT",
                })
                self.assertEqual(response.status_code, 302)
                self.assertFalse(TeacherActivityTimePreference.objects.filter(activity=self.activity, day="MON").exists())
                self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, day="WED", level="WANT").exists())

    def test_even_a_partial_group_tag_restriction_blocks_lecture_choices(self):
        second = Group.objects.create(groupset=self.groupset, name="Second cohort", short_name="2_OTHER", size=20)
        self.activity.groups.add(second)
        tag = Tag.objects.create(name="Second cohort restriction")
        tag.groups.add(second)
        TagTimePreference.objects.create(
            preferenceset=self.prefset, tag=tag, level="HATE", day="TUE", start="10:00",
        )
        response = self.client.get(self.editor_url())
        form = response.context["form"]
        self.assertTrue(form.fields["slot_TUE_3"].disabled)
        self.assertFalse(form.fields["slot_WED_3"].disabled)

    def test_exercise_overlay_cells_remain_selectable(self):
        self.activity.type, self.activity.lecture_type = "LV", self.lt
        self.activity.save(update_fields=["type", "lecture_type"])
        page = self.client.get(self.editor_url())
        self.assertFalse(page.context["form"].fields["slot_MON_1"].disabled)
        response = self.client.post(self.page_url, {
            "action": "save_activity_times", "activity_id": self.activity.pk, "slot_MON_1": "WANT",
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, day="MON", level="WANT").exists())

    def test_allocations_do_not_lock_lecture_cells_without_group_time_preferences(self):
        GroupTimePreference.objects.all().delete()
        cycle = ActivityRealization.objects.create(activity=self.new_activity())
        cycle.groups.add(self.group)
        Allocation.objects.create(
            timetable=self.timetable, activityRealization=cycle, classroom=self.room, day="MON", start="08:00",
        )
        response = self.client.get(self.editor_url())
        self.assertFalse(response.context["form"].fields["slot_MON_1"].disabled)


class ActivityTimeSchedulingTests(ActivityPreferenceFixtures, TestCase):
    def two_time_choices(self):
        allowed = {(day, hour) for day in ("MON", "TUE") for hour in ("08:00", "09:00")}
        for day, _label in WEEKDAYS:
            for hour, _label in WORKHOURS:
                if (day, hour) not in allowed:
                    TeacherTimePreference.objects.create(
                        preferenceset=self.prefset, teacher=self.teacher, day=day, start=hour, level="CANT",
                    )
        cycle = ActivityRealization.objects.create(activity=self.activity)
        cycle.teachers.add(self.teacher)
        cycle.groups.add(self.group)
        return cycle

    def solve(self):
        result = ORToolsTimetableSolver(self.timetable, ORToolsSolverOptions(
            time_limit=5, num_search_workers=1, scheduling_mode="scratch",
        )).solve()
        self.assertTrue(result.success, result.messages)
        return result.allocations[0]

    def test_solver_hard_restriction_checks_all_occupied_hours(self):
        self.two_time_choices()
        self.preference(level="CANT", day="MON", start="09:00")
        allocation = self.solve()
        self.assertEqual((allocation.day, allocation.start), ("TUE", "08:00"))

    def test_a_coteachers_activity_restriction_applies_to_the_shared_realization(self):
        realization = self.two_time_choices()
        realization.teachers.add(self.other)
        self.preference(teacher=self.other, level="CANT", day="MON", start="09:00")
        self.assertEqual(self.solve().day, "TUE")

    def test_solver_rewards_activity_wants_and_penalizes_hates(self):
        self.two_time_choices()
        preference = self.preference(level="WANT", day="TUE", duration=2)
        self.assertEqual(self.solve().day, "TUE")
        preference.level = "HATE"
        preference.save(update_fields=["level"])
        self.assertEqual(self.solve().day, "MON")

    def test_activity_hate_is_soft_even_when_all_candidate_hours_are_yellow(self):
        self.two_time_choices()
        for day in ("MON", "TUE"):
            self.preference(level="HATE", day=day, duration=2)
        self.assertIn(self.solve().day, {"MON", "TUE"})

    def test_global_hard_unavailability_cannot_be_overridden_by_an_activity_want(self):
        self.two_time_choices()
        TeacherTimePreference.objects.create(
            preferenceset=self.prefset, teacher=self.teacher, day="TUE", start="09:00", level="HATE",
        )
        self.preference(level="WANT", day="TUE", duration=2)
        self.assertEqual(self.solve().day, "MON")

    def test_global_restrictions_also_apply_to_realization_only_teacher_assignments(self):
        self.two_time_choices()
        self.activity.teachers.remove(self.teacher)
        TeacherTimePreference.objects.create(
            preferenceset=self.prefset, teacher=self.teacher, day="TUE", start="09:00", level="CANT",
        )
        self.preference(level="WANT", day="TUE", duration=2)
        self.assertEqual(self.solve().day, "MON")

    def test_preferences_do_not_leak_to_colleagues_other_activities_or_preference_sets(self):
        self.two_time_choices()
        self.preference(teacher=self.other, level="CANT", day="MON", duration=2)
        self.preference(teacher=self.other, level="CANT", day="TUE", duration=2)
        self.preference(activity=self.new_activity(), level="CANT", day="MON", duration=2)
        foreign_set = PreferenceSet.objects.create(name="Other", slug="other")
        self.preference(preferenceset=foreign_set, level="CANT", day="TUE", duration=2)
        self.assertIn(self.solve().day, {"MON", "TUE"})
        index = ActivityTimePreferenceIndex(self.timetable)
        self.assertFalse(index.blocked_hours(self.activity.pk, [self.teacher.pk], "MON"))

    def test_cycle_placement_checks_local_cants_but_keeps_yellow_slots_available(self):
        self.refresh([(self.teacher, 1, 1)])
        preference = self.preference(level="CANT", day="TUE", start="09:00")
        blocked = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(blocked.status, "BLOCKED")
        preference.level = "HATE"
        preference.save(update_fields=["level"])
        preview = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(preview.status, "PREVIEW", preview.error)

    def test_activity_preference_changes_invalidate_existing_cycle_previews(self):
        self.refresh([(self.teacher, 1, 1)])
        preview = self.reconcile().preview("add", self.add_parameters())
        self.assertEqual(preview.status, "PREVIEW", preview.error)
        self.preference(level="CANT", day="TUE", start="09:00")
        with self.assertRaises(CycleBlocked):
            self.reconcile().apply(preview)
        self.assertFalse(Allocation.objects.exists())

    def test_automatic_placement_uses_activity_preferences_between_equal_coverage_choices(self):
        self.refresh([(self.teacher, 1, 1)])
        self.preference(level="WANT", day="TUE", start="13:00", duration=2)
        preview = self.reconcile().preview_automatic(self.activity, self.teacher)
        self.assertEqual(preview.status, "PREVIEW", preview.error)
        self.assertEqual((preview.plan["day"], preview.plan["start"]), ("TUE", "13:00"))

    def test_splitting_copies_all_teacher_owned_preferences_to_each_new_activity(self):
        lt = LectureType.objects.create(name="Lecture", short_name="P", duration=3)
        self.activity.lecture_type, self.activity.type, self.activity.duration = lt, "P", 3
        self.activity.save(update_fields=["lecture_type", "type", "duration"])
        self.preference(duration=2)
        self.preference(teacher=self.other, level="CANT", day="FRI")

        activities = split_activity(self.timetable, self.activity, [2, 1])

        self.assertEqual(len(activities), 2)
        expected = set(TeacherActivityTimePreference.objects.filter(activity=activities[0]).values_list(
            "teacher_id", "preferenceset_id", "day", "start", "duration", "level", "weight",
        ))
        self.assertEqual(expected, set(TeacherActivityTimePreference.objects.filter(activity=activities[1]).values_list(
            "teacher_id", "preferenceset_id", "day", "start", "duration", "level", "weight",
        )))

    def test_trade_destinations_honour_activity_hard_unavailability(self):
        _cycle, allocation = self.cycle()
        preference = self.preference(level="CANT", day="TUE", start="09:00")
        with self.assertRaisesMessage(ValueError, "unavailable for this activity"):
            validate_trade_destinations([(allocation, "TUE", "08:00", self.room)])
        preference.level = "HATE"
        preference.save(update_fields=["level"])
        validate_trade_destinations([(allocation, "TUE", "08:00", self.room)])


class TeacherActivitySectionTests(ActivityPreferenceFixtures, TestCase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.user)
        self.other_activity = self.new_activity()
        self.other_activity.teachers.add(self.teacher)
        self.page_url = reverse("teacher_single_preferences", kwargs={
            "timetable_slug": self.timetable.slug, "teacher_id": self.teacher.pk,
        })

    def test_every_activity_has_an_old_style_grid_and_independent_forms_without_a_global_grid(self):
        response = self.client.get(self.page_url)
        self.assertEqual(response.status_code, 200)
        soup = BeautifulSoup(response.content, "html.parser")
        self.assertEqual(len(soup.select("section.own_activity table.time_preferences")), 2)
        self.assertEqual(len(soup.select("input.TTablePrefWeight")), 150)
        self.assertFalse(soup.select("#time-preference-activity"))
        self.assertNotContains(response, "Global time preferences")
        self.assertNotContains(response, "pref-tp")
        ids = [field["id"] for field in soup.select("select.activity-time-choice")]
        self.assertEqual(len(ids), len(set(ids)))
        for form in soup.select("form"):
            self.assertIsNone(form.find_parent("form"))
        self.assertEqual(len(soup.select("form.activity-time-form")), 2)

    def test_saving_one_inline_time_grid_does_not_submit_equipment_comments_or_other_grids(self):
        other_preference = self.preference(activity=self.other_activity, level="HATE")
        resource = Resource.objects.create(name="Projector")
        self.activity.requirements.add(resource)
        response = self.client.post(self.page_url, {
            "action": "save_activity_times", "activity_id": self.activity.pk, "slot_MON_1": "WANT",
        })
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.url.endswith("#activity-{}".format(self.activity.pk)))
        self.assertTrue(TeacherActivityTimePreference.objects.filter(
            activity=self.activity, teacher=self.teacher, day="MON", start="08:00", level="WANT",
        ).exists())
        self.assertTrue(TeacherActivityTimePreference.objects.filter(pk=other_preference.pk).exists())
        self.assertEqual(list(self.activity.requirements.all()), [resource])

    def test_resource_save_is_independent_of_time_grids_and_binds_the_activity_on_the_server(self):
        preference = self.preference()
        resource = Resource.objects.create(name="Projector")
        self.room.resources.add(resource, through_defaults={"n": 1})
        foreign_set = ActivitySet.objects.create(name="Foreign", slug="foreign")
        prefix = "resources-{}-".format(self.activity.pk)
        response = self.client.post(self.page_url, {
            "action": "save_activity_requirements", "activity_id": self.activity.pk,
            prefix + "requirements": [resource.pk], prefix + "online_cycles": "0",
            prefix + "activityset": foreign_set.pk,
        })
        self.assertEqual(response.status_code, 302)
        self.activity.refresh_from_db()
        self.assertEqual(self.activity.activityset_id, self.activityset.pk)
        self.assertEqual(list(self.activity.requirements.all()), [resource])
        self.assertTrue(TeacherActivityTimePreference.objects.filter(pk=preference.pk).exists())

    def test_comments_save_without_any_time_fields_and_remain_teacher_owned(self):
        preference = self.preference()
        response = self.client.post(self.page_url, {
            "action": "save_comments", "comments-TOTAL_FORMS": "1", "comments-INITIAL_FORMS": "0",
            "comments-MIN_NUM_FORMS": "0", "comments-MAX_NUM_FORMS": "1",
            "comments-0-value": "My timetable comment", "comments-0-level": "WANT",
            "comments-0-typename": "COMMENT", "comments-0-weight": "1",
            "comments-0-teacher": self.other.pk, "comments-0-preferenceset": self.prefset.pk,
        })
        self.assertEqual(response.status_code, 302)
        comment = TeacherDescriptivePreference.objects.get()
        self.assertEqual(comment.teacher_id, self.teacher.pk)
        self.assertEqual(comment.value, "My timetable comment")
        self.assertTrue(TeacherActivityTimePreference.objects.filter(pk=preference.pk).exists())

    def test_partial_and_complete_group_restrictions_have_distinct_overlay_strength(self):
        second = Group.objects.create(
            groupset=self.groupset, parent=self.parent, name="Second lab", short_name="1_BUN-RI_LV_02", size=10,
        )
        cycle = ActivityRealization.objects.create(activity=self.activity)
        cycle.teachers.add(self.teacher)
        cycle.groups.add(self.group, second)
        GroupTimePreference.objects.create(
            preferenceset=self.prefset, group=self.group, day="MON", start="08:00", level="CANT",
        )
        GroupTimePreference.objects.create(
            preferenceset=self.prefset, group=self.parent, day="TUE", start="08:00", level="CANT",
        )
        response = self.client.get(self.page_url)
        self.assertContains(response, 'data-group-availability="some"')
        self.assertContains(response, 'data-group-availability="all"')
        self.assertContains(response, "1/2 Groups unavailable")
        self.assertContains(response, "2/2 Groups unavailable")

    def test_locked_inline_grid_and_other_teachers_cannot_be_changed(self):
        self.prefset.locked = True
        self.prefset.save(update_fields=["locked"])
        self.assertEqual(self.client.post(self.page_url, {
            "action": "save_activity_times", "activity_id": self.activity.pk, "slot_MON_1": "WANT",
        }).status_code, 403)
        self.client.force_login(self.other_user)
        self.assertEqual(self.client.get(self.page_url).status_code, 403)


class GlobalTimePreferenceMigrationTests(ActivityPreferenceFixtures, TestCase):
    def migrate_preferences(self):
        migration = import_module("timetable.migrations.0032_move_global_time_preferences_to_activities")
        migration.move_global_time_preferences(apps, SimpleNamespace(connection=connection))

    def global_preference(self, **kwargs):
        values = {
            "teacher": self.teacher, "preferenceset": self.prefset,
            "day": "MON", "start": "08:00", "duration": 2, "level": "HATE", "weight": .7,
        }
        values.update(kwargs)
        return TeacherTimePreference.objects.create(**values)

    def test_moves_old_global_choices_to_activity_and_realization_assignments_and_is_idempotent(self):
        source = self.global_preference()
        direct_only = self.new_activity()
        direct_only.teachers.add(self.teacher)
        realization_only = self.new_activity()
        cycle = ActivityRealization.objects.create(activity=realization_only)
        cycle.teachers.add(self.teacher)
        # Duplicate timetable contexts sharing a set must not duplicate choices.
        Timetable.objects.create(name="Shared", slug="shared", preferenceset=self.prefset, activityset=self.activityset)

        self.migrate_preferences()

        choices = TeacherActivityTimePreference.objects.filter(teacher=self.teacher, preferenceset=self.prefset)
        self.assertEqual(set(choices.values_list("activity_id", flat=True)), {
            self.activity.pk, direct_only.pk, realization_only.pk,
        })
        self.assertEqual(set(choices.values_list("day", "start", "duration", "level", "weight")), {
            ("MON", "08:00", 2, "HATE", .7),
        })
        self.assertFalse(TeacherTimePreference.objects.filter(pk=source.pk).exists())
        self.migrate_preferences()
        self.assertEqual(choices.count(), 3)

    def test_keeps_existing_activity_choices_and_unassigned_or_other_period_sources(self):
        existing = self.preference(level="WANT", day="FRI")
        source = self.global_preference()
        other_activity = self.new_activity()
        other_activity.teachers.add(self.teacher)
        unassigned = Teacher.objects.create(user=User.objects.create_user("unassigned-times"), code="UNASSIGNED")
        unassigned_source = self.global_preference(teacher=unassigned)
        other_prefset = PreferenceSet.objects.create(name="Other period", slug="other-period")
        untouched = self.global_preference(preferenceset=other_prefset)

        self.migrate_preferences()

        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=self.activity, teacher=self.teacher, level="WANT", day="FRI").exists())
        self.assertEqual(TeacherActivityTimePreference.objects.filter(activity=self.activity, teacher=self.teacher).count(), 2)
        self.assertTrue(TeacherActivityTimePreference.objects.filter(activity=other_activity, level="HATE").exists())
        self.assertFalse(TeacherTimePreference.objects.filter(pk=source.pk).exists())
        self.assertTrue(TeacherTimePreference.objects.filter(pk=unassigned_source.pk).exists())
        self.assertTrue(TeacherTimePreference.objects.filter(pk=untouched.pk).exists())

    def test_teacher_overview_counts_the_migrated_activity_grids(self):
        self.global_preference()
        another = self.new_activity()
        another.teachers.add(self.teacher)
        self.migrate_preferences()
        self.client.force_login(self.user)

        response = self.client.get(reverse("teacher_preference_list", kwargs={"timetable_slug": self.timetable.slug}))

        self.assertEqual(response.status_code, 200)
        teacher = list(response.context["object_list"])[0]
        self.assertEqual(teacher.pk, self.teacher.pk)
        self.assertEqual(teacher.hate_hours(), 4)
from importlib import import_module
from types import SimpleNamespace

from bs4 import BeautifulSoup
from django.apps import apps
