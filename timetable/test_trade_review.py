"""Regression tests for the teacher trade workflow and approval boundary."""

import json
import threading
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.db import connections, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import override

from timetable.models import (
    Activity, ActivityRealization, ActivitySet, Allocation, Classroom, ClassroomSet,
    ClassroomActivityStartTime,
    Location, Teacher, Timetable,
)
from timetable.models.timetables import TradeMatch, TradeRequest


class TradeFixtures:
    def setUp(self):
        self.enterContext(override('en'))
        self.user = User.objects.create_user('first', password='password')
        self.other_user = User.objects.create_user('second', password='password')
        self.staff_user = User.objects.create_user('staff', password='password', is_staff=True)
        self.teacher = Teacher.objects.create(user=self.user, code='FIRST')
        self.other_teacher = Teacher.objects.create(user=self.other_user, code='SECOND')
        Teacher.objects.create(user=self.staff_user, code='STAFF')
        self.timetable = Timetable.objects.create(name='Trade timetable', slug='trade-review')
        self.location = Location.objects.create(name='Trade building')
        self.room = Classroom.objects.create(
            name='Trade room', short_name='TR', capacity=40, location=self.location,
        )
        self.other_room = Classroom.objects.create(
            name='Other room', short_name='OR', capacity=40, location=self.location,
        )
        self.activityset = ActivitySet.objects.create(name='Trade activities', slug='trade-review')
        self.offered = self.make_allocation(self.teacher, 'Math', 'MON', '08:00', self.room)
        self.other = self.make_allocation(self.other_teacher, 'Physics', 'WED', '10:00', self.room)

    def make_allocation(self, teacher, name, day, start, room, duration=2):
        activity = Activity.objects.create(
            activityset=self.activityset, name=name, short_name=name[:4],
            type='P', duration=duration,
        )
        activity.locations.add(self.location)
        realization = ActivityRealization.objects.create(activity=activity)
        realization.teachers.add(teacher)
        return Allocation.objects.create(
            timetable=self.timetable, activityRealization=realization,
            classroom=room, day=day, start=start,
        )

    def request(self, **kwargs):
        return TradeRequest.objects.create(
            requesting_teacher=self.teacher, offered_allocation=self.offered, **kwargs,
        )

    def match(self):
        first = self.request(desired_allocation=self.other, status='OPEN')
        second = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_allocation=self.offered, status='OPEN',
        )
        return first.create_match(second)

    def url(self, name, **kwargs):
        return reverse(name, kwargs={'timetable_slug': self.timetable.slug, **kwargs})


@override_settings(LANGUAGE_CODE='en')
class TradeReviewTests(TradeFixtures, TestCase):
    def test_invalidation_backfill_requires_reconfirmation_for_erased_room_only_request(self):
        import importlib
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection

        erased = self.request(status='OPEN')
        valid = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_day='MON', desired_classroom=self.room, status='OPEN',
        )
        migration = importlib.import_module('timetable.migrations.0030_traderequest_destination_invalidated')
        migration.flag_unverifiable_destinations(apps, SimpleNamespace(connection=connection))
        erased.refresh_from_db()
        valid.refresh_from_db()
        self.assertTrue(erased.destination_invalidated)
        self.assertFalse(valid.destination_invalidated)

    def test_backfilled_room_plus_duration_cannot_match(self):
        import importlib
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection

        request = self.request(desired_duration=2, status='OPEN')
        counterpart = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_allocation=self.offered, status='OPEN',
        )
        migration = importlib.import_module('timetable.migrations.0030_traderequest_destination_invalidated')
        migration.flag_unverifiable_destinations(apps, SimpleNamespace(connection=connection))
        request.refresh_from_db()
        self.assertTrue(request.destination_invalidated)
        self.assertEqual(request.original_desired_duration, 2)
        self.assertFalse(request.can_match_with(counterpart))
        with self.assertRaises(ValueError):
            request.create_match(counterpart)

    def test_backfilled_preserved_day_time_snapshot_cannot_be_approved(self):
        import importlib
        from types import SimpleNamespace
        from django.apps import apps
        from django.db import connection

        request = self.request(
            desired_day='TUE', desired_start_time='14:00', desired_duration=2,
            status='PENDING_APPROVAL',
        )
        migration = importlib.import_module('timetable.migrations.0030_traderequest_destination_invalidated')
        migration.flag_unverifiable_destinations(apps, SimpleNamespace(connection=connection))
        request.refresh_from_db()
        self.assertTrue(request.destination_invalidated)
        self.assertEqual((request.original_desired_day, request.original_desired_start_time), ('TUE', '14:00'))
        self.client.force_login(self.staff_user)
        response = self.client.post(
            self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'}, follow=True,
        )
        self.assertContains(response, 'destination cannot be verified')
        request.refresh_from_db()
        self.offered.refresh_from_db()
        self.assertEqual((request.status, self.offered.day), ('PENDING_APPROVAL', 'MON'))

    def test_deleted_requested_room_blocks_approval_without_fallback(self):
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.other_room, status='PENDING_APPROVAL',
        )
        self.other_room.delete()
        request.refresh_from_db()
        self.assertIsNone(request.desired_classroom_id)
        self.assertTrue(request.destination_invalidated)
        self.assertEqual(request.original_desired_day, 'TUE')
        self.client.force_login(self.staff_user)
        response = self.client.post(
            self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'},
            follow=True,
        )
        self.assertContains(response, 'Please create a new request')
        request.refresh_from_db()
        self.offered.refresh_from_db()
        self.assertEqual(request.status, 'PENDING_APPROVAL')
        self.assertEqual((self.offered.day, self.offered.classroom_id), ('MON', self.room.pk))

    def test_room_only_destination_deletion_blocks_matching_and_terms(self):
        from timetable.trade_validation import validate_trade_terms

        request = self.request(desired_classroom=self.other_room, status='OPEN')
        counterpart = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_allocation=self.offered, status='OPEN',
        )
        self.other_room.delete()
        request.refresh_from_db()
        self.assertTrue(request.destination_invalidated)
        self.assertIsNone(request.desired_classroom_id)
        self.assertFalse(request.can_match_with(counterpart))
        self.assertEqual(request.find_potential_matches(), [])
        with self.assertRaisesMessage(ValueError, 'destination cannot be verified'):
            validate_trade_terms(request, self.offered, self.other)
        with self.assertRaises(ValueError):
            request.create_match(counterpart)
        self.assertFalse(TradeMatch.objects.exists())

    def test_bulk_room_deletion_invalidates_requests_without_erasing_times(self):
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.other_room, status='PENDING_APPROVAL',
        )
        Classroom.objects.filter(pk=self.other_room.pk).delete()
        request.refresh_from_db()
        self.assertTrue(request.destination_invalidated)
        self.assertEqual((request.original_desired_day, request.original_desired_start_time), ('TUE', '14:00'))
        self.client.force_login(self.staff_user)
        response = self.client.post(
            self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'}, follow=True,
        )
        self.assertContains(response, 'destination cannot be verified')
        self.offered.refresh_from_db()
        self.assertEqual(self.offered.day, 'MON')

    def test_reassigned_teacher_can_cancel_obsolete_match(self):
        match = self.match()
        self.offered.teachers.remove(self.teacher)
        self.other.teachers.remove(self.other_teacher)
        self.client.force_login(self.user)
        response = self.client.post(self.url('cancel_trade_request', pk=match.request_1_id))
        self.assertEqual(response.status_code, 302)
        match.refresh_from_db()
        first = TradeRequest.objects.get(pk=match.request_1_id)
        second = TradeRequest.objects.get(pk=match.request_2_id)
        self.assertEqual((match.status, first.status, second.status), ('REJECTED', 'CANCELLED', 'OPEN'))
        self.assertIsNone(first.matched_with_id)
        self.assertIsNone(second.matched_with_id)

    def test_staff_can_reject_match_after_teacher_reassignment(self):
        match = self.match()
        self.offered.teachers.remove(self.teacher)
        self.other.teachers.remove(self.other_teacher)
        match.reject(self.staff_user.teacher)
        self.assertEqual(TradeRequest.objects.get(pk=match.request_1_id).status, 'REJECTED')
        self.assertEqual(TradeRequest.objects.get(pk=match.request_2_id).status, 'REJECTED')

    def test_teacher_can_reject_obsolete_offer(self):
        request = self.request(desired_allocation=self.other, status='OPEN')
        self.offered.teachers.remove(self.teacher)
        self.client.force_login(self.other_user)
        response = self.client.post(self.url('reject_trade_request', pk=request.pk), {'reason': 'Declined'})
        self.assertEqual(response.status_code, 302)
        request.refresh_from_db()
        self.assertEqual(request.status, 'REJECTED')

    def test_staff_can_reject_obsolete_free_move(self):
        request = self.request(desired_day='TUE', desired_start_time='14:00', status='PENDING_APPROVAL')
        self.offered.teachers.remove(self.teacher)
        self.client.force_login(self.staff_user)
        self.client.post(self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'reject'})
        request.refresh_from_db()
        self.assertEqual(request.status, 'REJECTED')

    def test_potential_matches_exclude_other_timetables(self):
        first = self.request(desired_day='WED', status='OPEN')
        local = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_day='MON', status='OPEN',
        )
        other_timetable = Timetable.objects.create(name='Other', slug='unrelated-trades')
        allocation = Allocation.objects.create(
            timetable=other_timetable, activityRealization=self.other.activityRealization,
            classroom=self.room, day='WED', start='10:00',
        )
        foreign = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=allocation,
            desired_day='MON', status='OPEN',
        )
        self.assertFalse(first.can_match_with(foreign))
        self.assertEqual([item.pk for item in first.find_potential_matches()], [local.pk])

    def test_create_script_data_does_not_escape_into_html(self):
        self.offered.activityRealization.activity.name = '</script><img src=x onerror=alert(1)>'
        self.offered.activityRealization.activity.save(update_fields=['name'])
        self.client.force_login(self.user)
        response = self.client.get(self.url('create_trade_request'))
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, '</script><img src=x onerror=alert(1)>')
        self.assertContains(response, '"activity": "\\u003C/script\\u003E')
        self.assertContains(response, 'id="id_offered_allocation"')

    def test_cancel_uses_post_csrf_and_invalidates_match(self):
        match = self.match()
        url = self.url('cancel_trade_request', pk=match.request_1_id)
        self.client.force_login(self.user)
        self.assertEqual(self.client.get(url).status_code, 405)
        match.refresh_from_db()
        self.assertEqual(match.status, 'PENDING_APPROVAL')

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        self.assertEqual(csrf_client.post(url).status_code, 403)
        self.assertEqual(self.client.post(url).status_code, 302)
        match.refresh_from_db()
        self.assertEqual(match.status, 'REJECTED')
        match.request_1.refresh_from_db()
        match.request_2.refresh_from_db()
        self.assertEqual(match.request_1.status, 'CANCELLED')
        self.assertEqual(match.request_2.status, 'OPEN')
        with self.assertRaises(ValueError):
            match.approve(self.staff_user.teacher)
        self.offered.refresh_from_db()
        self.assertEqual(self.offered.day, 'MON')

    def test_approving_match_twice_cannot_swap_back(self):
        match = self.match()
        match.approve(self.staff_user.teacher)
        with self.assertRaises(ValueError):
            match.approve(self.staff_user.teacher)
        self.offered.refresh_from_db()
        self.other.refresh_from_db()
        self.assertEqual((self.offered.day, self.offered.start), ('WED', '10:00'))
        self.assertEqual((self.other.day, self.other.start), ('MON', '08:00'))

    def test_executing_match_twice_does_not_reassign_teachers(self):
        match = self.match()
        match.approve(self.staff_user.teacher)
        stale_match = TradeMatch.objects.get(pk=match.pk)
        match.execute_trade(self.staff_user.teacher)
        with self.assertRaises(ValueError):
            stale_match.execute_trade(self.staff_user.teacher)
        self.assertTrue(self.offered.teachers.filter(pk=self.teacher.pk).exists())
        self.assertFalse(self.offered.teachers.filter(pk=self.other_teacher.pk).exists())

    def test_swap_checks_overlapping_teacher_interval(self):
        match = self.match()
        self.make_allocation(self.teacher, 'Later class', 'WED', '11:00', self.other_room)
        with self.assertRaises(ValueError):
            match.approve(self.staff_user.teacher)
        match.refresh_from_db()
        self.assertEqual(match.status, 'PENDING_APPROVAL')
        self.offered.refresh_from_db()
        self.assertEqual(self.offered.day, 'MON')

    def test_swap_refuses_offered_slot_changed_since_request(self):
        match = self.match()
        self.offered.classroom = self.other_room
        self.offered.save(update_fields=['classroom'])
        with self.assertRaises(ValueError):
            match.approve(self.staff_user.teacher)
        match.refresh_from_db()
        self.assertEqual(match.status, 'PENDING_APPROVAL')

    def test_swap_refuses_desired_slot_changed_before_matching(self):
        first = self.request(desired_allocation=self.other, status='OPEN')
        self.other.day, self.other.start = 'THU', '12:00'
        self.other.save(update_fields=['day', 'start'])
        second = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_allocation=self.offered, status='OPEN',
        )
        with self.assertRaisesMessage(ValueError, 'desired slot changed'):
            first.create_match(second)
        first.refresh_from_db()
        self.assertEqual(first.status, 'OPEN')

    def test_matching_reloads_stale_requests_after_cancellation(self):
        first = self.request(desired_allocation=self.other, status='OPEN')
        second = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_allocation=self.offered, status='OPEN',
        )
        stale = TradeRequest.objects.get(pk=first.pk)
        first.status = 'CANCELLED'
        first.save()
        with self.assertRaisesMessage(ValueError, 'Cannot match'):
            stale.create_match(second)
        first.refresh_from_db()
        self.assertEqual(first.status, 'CANCELLED')
        self.assertFalse(TradeMatch.objects.exists())

    def test_approval_refuses_different_original_desired_slot(self):
        match = self.match()
        TradeRequest.objects.filter(pk=match.request_1_id).update(original_desired_start_time='12:00')
        with self.assertRaisesMessage(ValueError, 'desired slot changed'):
            match.approve(self.staff_user.teacher)
        match.refresh_from_db()
        self.assertEqual(match.status, 'PENDING_APPROVAL')

    def test_expired_request_cannot_be_matched(self):
        first = self.request(
            desired_allocation=self.other, expires_at=timezone.now() - timedelta(days=1),
            status='OPEN',
        )
        second = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_allocation=self.offered, status='OPEN',
        )
        with self.assertRaisesMessage(ValueError, 'expired'):
            first.create_match(second)

    def test_legacy_request_without_snapshot_needs_reconfirmation(self):
        match = self.match()
        TradeRequest.objects.filter(pk=match.request_1_id).update(original_offered_day=None)
        with self.assertRaisesMessage(ValueError, 'Please create a new request'):
            match.approve(self.staff_user.teacher)
        match.refresh_from_db()
        self.assertEqual(match.status, 'PENDING_APPROVAL')

    def test_expired_free_move_cannot_be_approved(self):
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
            expires_at=timezone.now() - timedelta(days=1),
        )
        self.client.force_login(self.staff_user)
        response = self.client.post(
            self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'},
            follow=True,
        )
        self.assertContains(response, 'expired')
        request.refresh_from_db()
        self.offered.refresh_from_db()
        self.assertEqual((request.status, self.offered.day), ('PENDING_APPROVAL', 'MON'))

    def test_changed_free_move_destination_cannot_be_approved(self):
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
        )
        request.desired_day = 'FRI'
        request.save()
        self.client.force_login(self.staff_user)
        response = self.client.post(
            self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'},
            follow=True,
        )
        self.assertContains(response, 'requested slot changed')
        request.refresh_from_db()
        self.offered.refresh_from_db()
        self.assertEqual((request.status, self.offered.day), ('PENDING_APPROVAL', 'MON'))

    def test_legacy_free_move_without_desired_snapshot_needs_new_request(self):
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
        )
        TradeRequest.objects.filter(pk=request.pk).update(original_desired_day=None)
        self.client.force_login(self.staff_user)
        response = self.client.post(
            self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'},
            follow=True,
        )
        self.assertContains(response, 'Please create a new request')
        self.offered.refresh_from_db()
        self.assertEqual(self.offered.day, 'MON')

    def test_free_move_checks_complete_interval_and_replay(self):
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
        )
        blocker = self.make_allocation(self.other_teacher, 'Earlier class', 'TUE', '13:00', self.room)
        self.client.force_login(self.staff_user)
        url = self.url('trade_match_queue')
        self.assertEqual(self.client.post(url, {'request_id': request.pk, 'action': 'approve'}).status_code, 302)
        request.refresh_from_db()
        self.assertEqual(request.status, 'PENDING_APPROVAL')
        blocker.delete()
        self.client.post(url, {'request_id': request.pk, 'action': 'approve'})
        request.refresh_from_db()
        self.assertEqual(request.status, 'APPROVED')
        self.client.post(url, {'request_id': request.pk, 'action': 'approve'})
        request.refresh_from_db()
        self.assertEqual(request.status, 'APPROVED')

    def test_free_move_checks_respected_timetable(self):
        other_timetable = Timetable.objects.create(name='Respected', slug='respected')
        self.timetable.respects.add(other_timetable)
        Allocation.objects.create(
            timetable=other_timetable, activityRealization=self.other.activityRealization,
            classroom=self.room, day='TUE', start='13:00',
        )
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
        )
        self.client.force_login(self.user)
        preview = self.client.get(self.url('create_trade_request'))
        self.assertFalse(any(
            slot['day'] == 'TUE' and slot['start'] == '14:00' and
            slot['classroom_id'] == self.room.pk
            for slot in preview.context['free_slots_data']
        ))
        self.client.force_login(self.staff_user)
        self.client.post(self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'})
        request.refresh_from_db()
        self.assertEqual(request.status, 'PENDING_APPROVAL')

    def test_free_move_respects_virtual_room_overlap_policy(self):
        self.room.allow_overlaps = True
        self.room.save(update_fields=['allow_overlaps'])
        self.make_allocation(self.other_teacher, 'At same time', 'TUE', '13:00', self.room)
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
        )
        self.client.force_login(self.staff_user)
        self.client.post(self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'})
        request.refresh_from_db()
        self.assertEqual(request.status, 'APPROVED')

    def test_shareable_room_can_be_requested_through_form(self):
        self.room.allow_overlaps = True
        self.room.save(update_fields=['allow_overlaps'])
        self.make_allocation(self.other_teacher, 'Overlapping room', 'TUE', '13:00', self.room)
        self.client.force_login(self.user)
        response = self.client.post(self.url('create_trade_request'), {
            'offered_allocation': self.offered.pk, 'desired_day': 'TUE',
            'desired_start_time': '14:00', 'desired_classroom': self.room.pk,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TradeRequest.objects.get(requesting_teacher=self.teacher).status, 'PENDING_APPROVAL')

    def test_free_move_rejects_unsuitable_classroom(self):
        self.other_room.minimum_realization_size = 10
        self.other_room.save(update_fields=['minimum_realization_size'])
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.other_room, status='PENDING_APPROVAL',
        )
        self.client.force_login(self.staff_user)
        self.client.post(self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'})
        request.refresh_from_db()
        self.assertEqual(request.status, 'PENDING_APPROVAL')

    def test_unused_classroom_can_be_selected_and_validated(self):
        classroomset = ClassroomSet.objects.create(
            name='Trade rooms', slug='trade-rooms', created=date.today(),
        )
        classroomset.classrooms.add(self.room, self.other_room)
        self.timetable.classroomset = classroomset
        self.timetable.save(update_fields=['classroomset'])
        self.client.force_login(self.user)
        preview = self.client.get(self.url('create_trade_request'))
        offered_data = next(item for item in preview.context['teacher_allocations_data'] if item['id'] == self.offered.pk)
        self.assertIn(self.other_room.pk, offered_data['preferred_classroom_ids'])
        self.assertTrue(any(slot['classroom_id'] == self.other_room.pk for slot in preview.context['free_slots_data']))
        response = self.client.post(self.url('create_trade_request'), {
            'offered_allocation': self.offered.pk,
            'desired_day': 'TUE', 'desired_start_time': '14:00',
            'desired_duration': self.offered.duration,
            'desired_classroom': self.other_room.pk,
        })
        self.assertEqual(response.status_code, 302)
        created = TradeRequest.objects.get(requesting_teacher=self.teacher)
        self.assertEqual(created.desired_classroom_id, self.other_room.pk)

    def test_automatic_classroom_choice_checks_room_policy(self):
        self.room.minimum_realization_size = 10
        self.room.save(update_fields=['minimum_realization_size'])
        ClassroomActivityStartTime.objects.create(
            classroom=self.other_room, activity_type='P', start='08:00',
        )
        self.client.force_login(self.user)
        response = self.client.post(self.url('create_trade_request'), {
            'offered_allocation': self.offered.pk,
            'desired_day': 'TUE', 'desired_start_time': '14:00',
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(TradeRequest.objects.get(requesting_teacher=self.teacher).status, 'OPEN')
        # It remains open for a swap; no invalid room is auto-approved.

    def test_preferred_day_link_loads_create_page(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url('create_trade_request'), {'desired_day': 'MON'})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="id_desired_day"')

    def test_unsuitable_classroom_is_rejected_before_creating_request(self):
        self.other_room.minimum_realization_size = 10
        self.other_room.save(update_fields=['minimum_realization_size'])
        classroomset = ClassroomSet.objects.create(
            name='Trade rooms', slug='trade-rooms', created=date.today(),
        )
        classroomset.classrooms.add(self.room, self.other_room)
        self.timetable.classroomset = classroomset
        self.timetable.save(update_fields=['classroomset'])
        self.client.force_login(self.user)
        response = self.client.post(self.url('create_trade_request'), {
            'offered_allocation': self.offered.pk, 'desired_day': 'TUE',
            'desired_start_time': '14:00', 'desired_classroom': self.other_room.pk,
        })
        self.assertEqual(response.status_code, 200)
        self.assertIn('desired_classroom', response.context['form'].errors)
        self.assertFalse(TradeRequest.objects.exists())

    def test_hidden_classroom_validation_error_is_rendered(self):
        self.client.force_login(self.user)
        response = self.client.post(self.url('create_trade_request'), {
            'offered_allocation': self.offered.pk,
            'desired_day': 'TUE', 'desired_start_time': '14:00',
            'desired_classroom': 9999999,
        })
        self.assertEqual(response.status_code, 200)
        error = str(response.context['form'].errors['desired_classroom'][0])
        self.assertContains(response, error)

    def test_approval_failure_message_is_visible(self):
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
        )
        self.make_allocation(self.other_teacher, 'Blocking', 'TUE', '13:00', self.room)
        self.client.force_login(self.staff_user)
        response = self.client.post(
            self.url('trade_match_queue'), {'request_id': request.pk, 'action': 'approve'},
            follow=True,
        )
        self.assertContains(response, 'already occupied')

    def test_disabled_timetable_rejects_direct_create_post(self):
        self.timetable.trading_enabled = False
        self.timetable.save(update_fields=['trading_enabled'])
        self.client.force_login(self.user)
        self.assertContains(self.client.get(self.url('create_trade_request')), 'class="trade-page disabled-container"')
        response = self.client.post(self.url('create_trade_request'), {
            'offered_allocation': self.offered.pk, 'desired_day': 'TUE',
            'desired_start_time': '14:00',
        })
        self.assertEqual(response.status_code, 403)
        self.assertFalse(TradeRequest.objects.exists())

    def test_teacher_rejection_confirmation_renders(self):
        request = self.request(desired_allocation=self.other, status='OPEN')
        self.client.force_login(self.other_user)
        response = self.client.get(self.url('reject_trade_request', pk=request.pk))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'name="reason"')
        self.assertContains(response, 'name="csrfmiddlewaretoken"')

    def test_user_without_teacher_account_sees_explanation(self):
        user = User.objects.create_user('visitor', password='password')
        self.client.force_login(user)
        for name in ('my_trade_requests', 'create_trade_request'):
            response = self.client.get(self.url(name))
            self.assertContains(response, 'A teacher account is required')

    def test_cancelled_request_remains_visible_in_history(self):
        request = self.request(desired_day='TUE', status='CANCELLED')
        self.client.force_login(self.user)
        response = self.client.get(self.url('my_trade_requests'))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'#{request.pk}')

    def test_flexible_response_requires_owned_matching_allocation(self):
        request = self.request(desired_day='WED', desired_start_time='10:00', status='OPEN')
        self.client.force_login(self.other_user)
        url = self.url('respond_to_trade_request', pk=request.pk)
        self.assertEqual(self.client.get(url).status_code, 405)
        self.client.post(url, {'offered_allocation': self.offered.pk})
        request.refresh_from_db()
        self.assertEqual(request.status, 'OPEN')
        self.client.post(url, {'offered_allocation': self.other.pk})
        request.refresh_from_db()
        self.assertEqual(request.status, 'MATCHED')
        self.assertEqual(request.matched_with.offered_allocation_id, self.other.pk)

    def test_relevant_teacher_can_open_request_details(self):
        request = self.request(desired_allocation=self.other, status='OPEN')
        self.client.force_login(self.other_user)
        response = self.client.get(self.url('trade_request_detail', pk=request.pk))
        self.assertEqual(response.status_code, 200)
        match = self.match()
        response = self.client.get(self.url('trade_request_detail', pk=match.request_1_id))
        self.assertEqual(response.status_code, 200)

    def test_unrelated_teacher_cannot_open_request_details(self):
        request = self.request(desired_allocation=self.other, status='OPEN')
        outsider_user = User.objects.create_user('outsider', password='password')
        Teacher.objects.create(user=outsider_user, code='OUT')
        self.client.force_login(outsider_user)
        response = self.client.get(self.url('trade_request_detail', pk=request.pk))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, self.url('my_trade_requests'))

    def test_student_stats_require_own_allocation(self):
        self.client.force_login(self.other_user)
        response = self.client.post(
            self.url('trade_request_free_slot_stats'),
            json.dumps({'offered_allocation_id': self.offered.pk,
                        'slot': {'day': 'TUE', 'start': '14:00', 'duration': 2}}),
            content_type='application/json',
        )
        self.assertEqual(response.status_code, 403)

    def test_queue_renders_actions_and_restricts_timetable_scope(self):
        request = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
            reason='<b>reason</b>',
        )
        self.client.force_login(self.staff_user)
        queue = self.url('trade_match_queue')
        response = self.client.get(queue)
        self.assertContains(response, 'name="request_id"')
        self.assertGreaterEqual(response.content.decode().count('name="csrfmiddlewaretoken"'), 2)
        self.assertContains(response, '&lt;b&gt;reason&lt;/b&gt;')
        other_timetable = Timetable.objects.create(name='Other', slug='trade-other')
        other_queue = reverse('trade_match_queue', kwargs={'timetable_slug': other_timetable.slug})
        self.client.post(other_queue, {'request_id': request.pk, 'action': 'approve'})
        request.refresh_from_db()
        self.assertEqual(request.status, 'PENDING_APPROVAL')

    def test_filter_button_has_visible_text(self):
        self.client.force_login(self.staff_user)
        response = self.client.get(self.url('trade_request_list'))
        self.assertContains(response, '>Filter</button>')

    def test_flexible_request_form_renders_matching_choices(self):
        request = self.request(desired_day='WED', desired_start_time='10:00', status='OPEN')
        self.client.force_login(self.other_user)
        response = self.client.get(self.url('my_trade_requests'))
        self.assertContains(response, f'id="offered-{request.pk}"')
        self.assertContains(response, f'value="{self.other.pk}"')
        self.assertNotContains(response, f'value="{self.offered.pk}"')

    def test_reject_match_cannot_be_replayed(self):
        match = self.match()
        match.reject(self.staff_user.teacher)
        with self.assertRaises(ValueError):
            match.reject(self.staff_user.teacher)
        match.refresh_from_db()
        self.assertEqual(match.status, 'REJECTED')


@override_settings(LANGUAGE_CODE='en')
class TradeDestinationMigrationTests(TradeFixtures, TransactionTestCase):
    def test_0030_schema_and_backfill_with_historical_models(self):
        import importlib
        from django.apps import apps
        from django.db import connection
        from django.db.migrations.state import ProjectState

        ambiguous = [
            self.request(status='OPEN'),
            self.request(desired_duration=2, status='MATCHED'),
            self.request(desired_day='TUE', status='OPEN'),
            self.request(desired_day='TUE', desired_start_time='14:00',
                         desired_duration=2, status='PENDING_APPROVAL'),
        ]
        retained_room = self.request(desired_day='TUE', desired_classroom=self.other_room, status='OPEN')
        retained_snapshot = self.request(desired_day='TUE', desired_classroom=self.other_room, status='OPEN')
        TradeRequest.objects.filter(pk=retained_snapshot.pk).update(desired_classroom=None)
        specific = self.request(desired_allocation=self.other, status='OPEN')
        closed = [self.request(desired_day='TUE', status=status)
                  for status in ('APPROVED', 'REJECTED', 'CANCELLED', 'EXPIRED')]

        module = importlib.import_module('timetable.migrations.0030_traderequest_destination_invalidated')
        migration = module.Migration('0030_traderequest_destination_invalidated', 'timetable')
        before = ProjectState.from_apps(apps)
        before.remove_field('timetable', 'traderequest', 'destination_invalidated')
        field = TradeRequest._meta.get_field('destination_invalidated')
        # The lightweight suite starts with model-created tables. Reconstruct the
        # pre-0030 table in this disposable test database, then apply the actual
        # AddField and RunPython operations using historical model state.
        with connection.schema_editor() as editor:
            editor.remove_field(TradeRequest, field)
            after = migration.apply(before, editor)

        historical = after.apps.get_model('timetable', 'TradeRequest')
        for request in ambiguous:
            self.assertTrue(historical.objects.get(pk=request.pk).destination_invalidated)
        for request in (retained_room, retained_snapshot, specific, *closed):
            self.assertFalse(historical.objects.get(pk=request.pk).destination_invalidated)
        full_slot = historical.objects.get(pk=ambiguous[-1].pk)
        self.assertEqual((full_slot.original_desired_day, full_slot.original_desired_start_time), ('TUE', '14:00'))
        self.assertEqual(full_slot.original_desired_duration, 2)


@override_settings(LANGUAGE_CODE='en')
class TradeConcurrencyTests(TradeFixtures, TransactionTestCase):
    def test_matching_cannot_revive_cancellation_while_waiting_on_timetable_lock(self):
        first = self.request(desired_allocation=self.other, status='OPEN')
        second = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=self.other,
            desired_allocation=self.offered, status='OPEN',
        )
        stale = TradeRequest.objects.get(pk=first.pk)
        started = threading.Event()
        outcome = []

        def match_in_other_connection():
            try:
                started.set()
                stale.create_match(second)
                outcome.append('matched')
            except ValueError:
                outcome.append('blocked')
            finally:
                connections.close_all()

        with transaction.atomic():
            Timetable.objects.select_for_update().get(pk=self.timetable.pk)
            worker = threading.Thread(target=match_in_other_connection)
            worker.start()
            self.assertTrue(started.wait(timeout=5))
            first.cancel()
        worker.join(timeout=10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(outcome, ['blocked'])
        first.refresh_from_db()
        self.assertEqual(first.status, 'CANCELLED')
        self.assertFalse(TradeMatch.objects.exists())

    def test_related_timetables_cannot_approve_same_empty_room(self):
        from timetable.trade_validation import lock_trade_scope

        related = Timetable.objects.create(name='Related', slug='trade-related')
        self.timetable.respects.add(related)
        offered_in_related = Allocation.objects.create(
            timetable=related, activityRealization=self.other.activityRealization,
            classroom=self.other_room, day='WED', start='10:00',
        )
        first = self.request(
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
        )
        second = TradeRequest.objects.create(
            requesting_teacher=self.other_teacher, offered_allocation=offered_in_related,
            desired_day='TUE', desired_start_time='14:00',
            desired_classroom=self.room, status='PENDING_APPROVAL',
        )
        barrier = threading.Barrier(3)
        outcomes = []

        def approve(request_id, slug):
            try:
                client = Client()
                client.force_login(self.staff_user)
                barrier.wait(timeout=5)
                url = reverse('trade_match_queue', kwargs={'timetable_slug': slug})
                outcomes.append(client.post(url, {'request_id': request_id, 'action': 'approve'}).status_code)
            finally:
                connections.close_all()

        with transaction.atomic():
            lock_trade_scope(self.timetable.pk)
            threads = [
                threading.Thread(target=approve, args=(first.pk, self.timetable.slug)),
                threading.Thread(target=approve, args=(second.pk, related.slug)),
            ]
            for worker in threads:
                worker.start()
            barrier.wait(timeout=5)
        for worker in threads:
            worker.join(timeout=15)
            self.assertFalse(worker.is_alive())
        self.assertEqual(outcomes, [302, 302])
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(
            sorted((first.status, second.status)), ['APPROVED', 'PENDING_APPROVAL']
        )
