"""Produkcja w BGS::DOC: rola operatora produkcji, „W realizacji”, „Nowe” (+ mail) i wspólne departamenty z UR."""
import io
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from rest_framework.test import APITestCase

from common.models import Department
from ur.models import CurrentDepartment, Machine
from .models import Document, DocumentVersion, NewInstructionNotice
# Moduł, nie klasa – inaczej testy DocApiTests uruchomiłyby się drugi raz
from . import tests as base
from .tests import TEMP_MEDIA, User, make_user


@override_settings(MEDIA_ROOT=TEMP_MEDIA, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
                   BGS_APP_URL='http://bgs.test')
class ProductionTests(APITestCase):
    setUp_base = base.DocApiTests.setUp
    upload = base.DocApiTests.upload
    create_document = base.DocApiTests.create_document
    add_version = base.DocApiTests.add_version
    decide = base.DocApiTests.decide

    def setUp(self):
        self.setUp_base()
        self.other_department = Department.objects.create(name='Lakiernia')
        # Operator produkcji i manager produkcji z departamentu instrukcji, operator z innego departamentu
        self.prod_operator = make_user('prodop', 'doc_production_operator', 'ur_production')
        self.prod_manager = make_user('prodman', 'doc_production_manager')
        self.foreign_operator = make_user('obcy', 'doc_production_operator')
        for user, department in ((self.prod_operator, self.department), (self.prod_manager, self.department),
                                 (self.foreign_operator, self.other_department)):
            CurrentDepartment.objects.create(user=user, department=department)
            User.objects.filter(pk=user.pk).update(email=f'{user.username}@bgs.test')
        patcher = mock.patch('BGS.mailing.start_background', lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)

    def approve_new_document(self):
        with self.captureOnCommitCallbacks(execute=True):
            document = self.create_document(path=('doc_quality',)).json()
            step = document['versions'][0]['approval_steps'][0]
            self.assertEqual(self.decide(self.quality, step['id']).status_code, 200)
        return document

    def get(self, user, url):
        self.client.force_authenticate(user)
        return self.client.get(url)

    # --- Rola -------------------------------------------------------------------

    def test_production_operator_is_a_doc_role_without_approvals(self):
        self.client.force_authenticate(self.admin)
        users = {u['username']: u for u in self.client.get('/api/doc/admin/users/').json()}
        self.assertEqual(users['prodop']['roles'], ['doc_production_operator'])
        self.assertEqual(self.get(self.prod_operator, '/api/doc/approvals/').json(), [])
        self.assertEqual(self.get(self.prod_operator, '/api/doc/documents/').status_code, 403)

    def test_tabs_only_for_production(self):
        for user in (self.operator, self.author, self.quality):
            self.assertEqual(self.get(user, '/api/doc/production/in-progress/').status_code, 403, user)
            self.assertEqual(self.get(user, '/api/doc/production/new/').status_code, 403, user)

    # --- W realizacji -----------------------------------------------------------------

    def test_in_progress_shows_where_version_is_stuck_without_file(self):
        document = self.create_document().json()  # Quality (self.quality) → BHP
        data = self.get(self.prod_operator, '/api/doc/production/in-progress/').json()
        self.assertTrue(data['has_departments'])
        [item] = data['results']
        self.assertEqual(item['number'], document['number'])
        self.assertEqual(item['change_description'], 'Pierwsza wersja')
        self.assertEqual(item['waiting'], [{'section': 'Quality', 'who': 'quality'}])
        self.assertEqual([s['is_active'] for s in item['steps']], [True, False])
        self.assertNotIn('file', str(item.keys()))
        self.assertNotIn('pdf_url', item)

        # Po decyzji Quality czeka BHP (dowolna osoba z sekcji)
        self.decide(self.quality, document['versions'][0]['approval_steps'][0]['id'])
        [item] = self.get(self.prod_operator, '/api/doc/production/in-progress/').json()['results']
        self.assertEqual(item['waiting'], [{'section': 'EHS', 'who': 'Dowolna osoba z sekcji'}])
        self.assertEqual(item['steps'][0]['status'], 'APPROVED')

    def test_in_progress_only_from_own_departments(self):
        self.create_document()
        self.assertEqual(self.get(self.foreign_operator, '/api/doc/production/in-progress/').json()['results'], [])
        lonely = make_user('bezdzialu', 'doc_production_operator')
        self.assertFalse(self.get(lonely, '/api/doc/production/in-progress/').json()['has_departments'])

    # --- Nowe ---------------------------------------------------------------------------

    def test_approved_version_goes_to_new_tab_and_mail_for_department(self):
        document = self.approve_new_document()

        [message] = [m for m in mail.outbox if 'nowa instrukcja' in m.subject]
        self.assertEqual(message.bcc, ['prodman@bgs.test', 'prodop@bgs.test'])
        self.assertIn(document['number'], message.subject)
        self.assertIn('Departament: Montaż', message.body)
        self.assertIn('http://bgs.test/doc/nowe', message.body)

        data = self.get(self.prod_operator, '/api/doc/production/new/').json()
        self.assertEqual(data['count'], 1)
        item = data['results'][0]
        self.assertEqual(item['number'], document['number'])
        self.assertTrue(item['pdf_url'].startswith('/api/doc/operator/versions/'))
        self.assertEqual(self.get(self.foreign_operator, '/api/doc/production/new/').json()['count'], 0)

    def test_acknowledge_hides_item_only_for_that_person(self):
        self.approve_new_document()
        notice = NewInstructionNotice.objects.get(recipient=self.prod_operator)
        self.client.force_authenticate(self.prod_operator)
        self.assertEqual(self.client.post(f'/api/doc/production/new/{notice.id}/ack/').status_code, 204)
        self.assertEqual(self.get(self.prod_operator, '/api/doc/production/new/').json()['count'], 0)
        self.assertEqual(self.get(self.prod_manager, '/api/doc/production/new/').json()['count'], 1)
        notice.refresh_from_db()
        self.assertIsNotNone(notice.acknowledged_at)
        # Cudzego wpisu nie da się potwierdzić
        other = NewInstructionNotice.objects.get(recipient=self.prod_manager)
        self.client.force_authenticate(self.prod_operator)
        self.assertEqual(self.client.post(f'/api/doc/production/new/{other.id}/ack/').status_code, 404)

    def test_every_approved_version_is_new_and_replaces_unconfirmed_older(self):
        from .models import ChangeType
        document = self.approve_new_document()
        change = ChangeType.objects.create(name='Mała', sections=['doc_quality'])
        with self.captureOnCommitCallbacks(execute=True):
            version = self.add_version(document['id'], change, assignees={'doc_quality': self.quality.id}).json()['latest_version']
            step = version['approval_steps'][0]
            self.decide(self.quality, step['id'])
        [item] = self.get(self.prod_operator, '/api/doc/production/new/').json()['results']
        self.assertEqual(item['version_number'], 2)
        self.assertEqual(item['change_type'], 'Mała')

    def test_spreadsheet_without_pdf_has_no_open_button(self):
        self.approve_new_document()
        DocumentVersion.objects.update(original_filename='instrukcja.xlsx')
        item = self.get(self.prod_operator, '/api/doc/production/new/').json()['results'][0]
        self.assertIsNone(item['pdf_url'])


class SharedDepartmentTests(APITestCase):
    """Departament wspólny dla UR i DOC: usuwanie i łączenie."""

    def setUp(self):
        self.admin = make_user('admin', 'doc_admin')
        self.fa1 = Department.objects.create(name='FA1')
        self.fa1_doc = Department.objects.create(name='FA 1')
        self.worker = make_user('pracownik', 'ur_production')
        self.both = make_user('obaj', 'ur_production')
        CurrentDepartment.objects.create(user=self.worker, department=self.fa1_doc)
        CurrentDepartment.objects.create(user=self.both, department=self.fa1_doc)
        CurrentDepartment.objects.create(user=self.both, department=self.fa1)
        self.machine = Machine.objects.create(name='Prasa', department=self.fa1_doc)

    def test_doc_admin_cannot_delete_department_used_in_ur(self):
        self.client.force_authenticate(self.admin)
        response = self.client.delete(f'/api/doc/departments/{self.fa1_doc.id}/')
        self.assertEqual(response.status_code, 400)
        self.assertTrue(Department.objects.filter(pk=self.fa1_doc.pk).exists())

    def test_merge_preview_changes_nothing(self):
        call_command('merge_departments', '{"FA 1": "FA1"}', stdout=io.StringIO())
        self.assertTrue(Department.objects.filter(pk=self.fa1_doc.pk).exists())

    def test_merge_moves_people_and_machines(self):
        call_command('merge_departments', '{"fa 1 ": "FA1"}', '--apply', stdout=io.StringIO())
        self.assertFalse(Department.objects.filter(pk=self.fa1_doc.pk).exists())
        self.machine.refresh_from_db()
        self.assertEqual(self.machine.department, self.fa1)
        self.assertEqual(set(CurrentDepartment.objects.filter(department=self.fa1).values_list('user__username', flat=True)),
                         {'pracownik', 'obaj'})
        self.assertEqual(CurrentDepartment.objects.count(), 2)

    def test_merge_rejects_unknown_and_chains(self):
        with self.assertRaises(CommandError):
            call_command('merge_departments', '{"Nie ma": "FA1"}', stdout=io.StringIO())
        with self.assertRaises(CommandError):
            call_command('merge_departments', '{"FA 1": "FA1", "FA1": "FA 1"}', stdout=io.StringIO())

    def test_document_keeps_working_with_shared_department(self):
        self.assertEqual(Document._meta.get_field('department').related_model, Department)


@override_settings(MEDIA_ROOT=TEMP_MEDIA, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ShiftLeaderTests(APITestCase):
    """Krok Production przypisany supervisorowi – może go rozpatrzyć też zmianowy z jego zespołu UR."""
    setUp_base = base.DocApiTests.setUp
    upload = base.DocApiTests.upload
    create_document = base.DocApiTests.create_document
    decide = base.DocApiTests.decide

    def setUp(self):
        from ur.models import ProductionTeam
        self.setUp_base()
        self.supervisor = make_user('superv', 'ur_production_supervisor', 'doc_production_manager')
        self.shift = make_user('zmianowy', 'ur_production_manager', 'ur_production', 'doc_production')
        self.other_shift = make_user('obcyzmian', 'ur_production_manager', 'doc_production')
        self.no_doc_shift = make_user('bezdoc', 'ur_production_manager')
        User.objects.filter(pk=self.supervisor.pk).update(first_name='Adam', last_name='Supervisor')
        for user in (self.supervisor, self.shift, self.other_shift):
            User.objects.filter(pk=user.pk).update(email=f'{user.username}@bgs.test')
        team = ProductionTeam.objects.create(name='Zmiana A')
        team.supervisors.add(self.supervisor)
        team.members.add(self.shift, self.no_doc_shift)
        ProductionTeam.objects.create(name='Zmiana B').members.add(self.other_shift)
        patcher = mock.patch('BGS.mailing.start_background', lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)

    def send_to_supervisor(self):
        with self.captureOnCommitCallbacks(execute=True):
            response = self.create_document(path=('doc_production',), assignees={'doc_production': self.supervisor.id})
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['versions'][0]['approval_steps'][0]

    def inbox(self, user):
        self.client.force_authenticate(user)
        return self.client.get('/api/doc/approvals/').json()

    def test_shift_leader_sees_and_can_approve_supervisor_step(self):
        step = self.send_to_supervisor()
        [item] = self.inbox(self.shift)
        self.assertEqual(item['shift_leader_for'], 'Adam Supervisor')
        self.assertTrue(item['can_decide'])
        self.assertEqual(self.decide(self.shift, step['id']).status_code, 200)
        self.assertEqual(DocumentVersion.objects.get().approval_steps.get().decided_by, self.shift)

    def test_other_team_and_shift_without_doc_section_cannot(self):
        step = self.send_to_supervisor()
        self.assertEqual(self.inbox(self.other_shift), [])
        self.assertEqual(self.decide(self.other_shift, step['id']).status_code, 403)
        self.assertEqual(self.decide(self.no_doc_shift, step['id']).status_code, 403)

    def test_shift_leader_gets_notification_and_mail(self):
        self.send_to_supervisor()
        recipients = sorted(address for message in mail.outbox for address in message.bcc)
        self.assertEqual(recipients, ['superv@bgs.test', 'zmianowy@bgs.test'])
        shift_mail = next(m for m in mail.outbox if m.bcc == ['zmianowy@bgs.test'])
        self.assertIn('jako zmianowy też możesz ją zaakceptować', shift_mail.subject)

    def test_supervisor_still_decides_and_sees_no_shift_badge(self):
        step = self.send_to_supervisor()
        [item] = self.inbox(self.supervisor)
        self.assertIsNone(item['shift_leader_for'])
        self.assertEqual(self.decide(self.supervisor, step['id']).status_code, 200)
