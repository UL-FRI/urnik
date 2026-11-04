from io import StringIO

from django.core.management import call_command
from django.test import Client, TestCase
from django.urls import reverse
from django.utils.translation import override

from friprosveta.cycle_forms import CycleChangeForm
from friprosveta.test_cycle_reconciliation import CycleReconciliationFixtures
from friprosveta.test_late_group_preparation import LateGroupPreparationFixtures


class CycleSlovenianTests(CycleReconciliationFixtures, TestCase):
    def test_dashboard_and_course_form_are_translated(self):
        client = Client(HTTP_ACCEPT_LANGUAGE='sl')
        client.force_login(self.user)
        with override('sl'):
            response = client.get(reverse('cycle_dashboard', kwargs={'timetable_slug': self.timetable.slug}))
            self.assertContains(response, 'Moji cikli vaj')
            self.assertContains(response, 'Potrebna osvežitev')
            self.assertNotContains(response, 'My exercise cycles')
            self.refresh([(self.teacher, 1, 1)])
            form = CycleChangeForm(reconciler=self.reconcile())
            self.assertEqual(str(form['teacher'].label), 'Izvajalec')
            self.assertIn('Dodaj manjkajoči cikel', str(form['operation']))
            response = client.get(reverse('course_cycles', kwargs={
                'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
            }))
            self.assertContains(response, 'Obračunski deleži')
            self.assertContains(response, 'Razporedi obstoječi cikel')
            self.assertContains(response, 'Vsi dnevi')
            self.assertContains(response, 'id="cycle-slot-list"')
            self.assertContains(response, 'Primernost prostora in opreme presodite sami.')
            self.assertNotContains(response, 'Choose a teaching type and teacher')

    def test_availability_errors_are_translated(self):
        client = Client(HTTP_ACCEPT_LANGUAGE='sl')
        client.force_login(self.user)
        with override('sl'):
            self.refresh([(self.teacher, 1, 1)])
            self.cycle()
            response = client.post(reverse('course_cycles', kwargs={
                'timetable_slug': self.timetable.slug, 'subject_code': self.subject.code,
            }), {'action': 'available_slots', 'operation': 'add',
                 'activity': self.activity.pk, 'teacher': self.teacher.pk})
            self.assertEqual(response.status_code, 400)
            self.assertIn('ne dopuščajo dodatnega cikla', response.json()['error'])
            self.assertNotIn('does not authorize', response.json()['error'])

    def test_blocked_preview_feedback_is_translated(self):
        with override('sl'):
            self.refresh([(self.teacher, 1, 1), (self.other, 1, 1)])
            self.cycle(teacher=self.other, day='TUE', start='08:00')
            proposal = self.reconcile().preview('add', self.add_parameters())
            self.assertEqual(proposal.status, 'BLOCKED')
            self.assertIn('Izbrani prostor je zaseden.', proposal.error)
            self.assertEqual(proposal.get_status_display(), 'Blokirano')


class GroupPreparationSlovenianTests(LateGroupPreparationFixtures, TestCase):
    def test_summary_and_unresolved_reasons_are_translated(self):
        self.enroll(self.late, classyear=2)
        output = StringIO()
        with override('sl'):
            call_command('prepare_late_exercise_groups', self.timetable.slug,
                         '--details', stdout=output)
        text = output.getvalue()
        self.assertIn('Predogled', text)
        self.assertIn('manjkajoči vpisi študentov po dejavnostih', text)
        self.assertIn('neskladni podatki o vpisu glede študija oziroma letnika', text)
        self.assertNotIn('conflicting study/year enrollment records', text)
