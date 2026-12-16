"""Firmy zewnętrzne: panel administratora, konto firmy, wybór w ścieżce i suche maile."""
from unittest import mock

from django.contrib.auth import get_user_model
from django.core import mail
from django.test import override_settings
from rest_framework.test import APITestCase

from . import tests as base
from .models import DocumentVersion, ExternalCompany

User = get_user_model()
URL = '/api/doc/admin/external-companies/'


@override_settings(MEDIA_ROOT=base.TEMP_MEDIA, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ExternalCompanyTests(APITestCase):
    setUp_base = base.DocApiTests.setUp
    upload = base.DocApiTests.upload
    create_document = base.DocApiTests.create_document
    add_version = base.DocApiTests.add_version
    decide = base.DocApiTests.decide

    def setUp(self):
        self.setUp_base()
        User.objects.filter(pk=self.author.pk).update(first_name='Jan', last_name='Kowalski')
        patcher = mock.patch('BGS.mailing.start_background', lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_company(self, **extra):
        self.client.force_authenticate(self.admin)
        payload = {'name': 'Acme Sp. z o.o.', 'username': 'acme', 'email': 'Biuro@Acme.test',
                   'extra_emails': ['jan@gmail.test', 'ewa@acme.test', 'JAN@gmail.test'], **extra}
        response = self.client.post(URL, payload, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return ExternalCompany.objects.get(pk=response.json()['id'])

    def set_password(self, username, password='tajne-haslo-1'):
        self.client.force_authenticate(None)
        return self.client.post('/api/user/users/first-password-set/',
                                {'username': username, 'password': password, 'confirm_password': password},
                                format='json')

    def send_through_company(self, company, path=('doc_quality', 'doc_external')):
        assignees = {'doc_quality': self.quality.id, 'doc_external': company.user_id}
        with self.captureOnCommitCallbacks(execute=True):
            response = self.create_document(path=path, assignees=assignees)
        self.assertEqual(response.status_code, 201, response.content)
        document = response.json()
        steps = document['versions'][0]['approval_steps']
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.decide(self.quality, steps[0]['id']).status_code, 200)
        return document, steps[1]

    # --- Panel ----------------------------------------------------------------

    def test_only_doc_admin_manages_companies(self):
        for user in (self.author, self.quality, self.operator):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(URL).status_code, 403)
            self.assertEqual(self.client.post(URL, {'name': 'X', 'username': 'xxx', 'email': 'x@x.test'},
                                              format='json').status_code, 403)
        company = self.add_company()
        self.client.force_authenticate(company.user)
        self.assertEqual(self.client.get(URL).status_code, 403)

    def test_create_company_makes_locked_until_password_external_account(self):
        company = self.add_company()
        user = company.user
        self.assertEqual(user.username, 'acme')
        self.assertEqual(user.email, 'biuro@acme.test')
        self.assertEqual(user.first_name, 'Acme Sp. z o.o.')
        self.assertEqual(set(user.groups.values_list('name', flat=True)), {'doc_external'})
        self.assertFalse(user.is_active)
        self.assertTrue(user.is_in_change_password)
        self.assertEqual(sorted(company.extra_emails.values_list('email', flat=True)),
                         ['ewa@acme.test', 'jan@gmail.test'])
        self.client.force_authenticate(self.admin)
        [row] = self.client.get(URL).json()
        self.assertEqual(row['account'], 'waiting')
        # Firma ustawia hasło sama i może się logować
        self.assertEqual(self.set_password('acme').status_code, 200)
        user.refresh_from_db()
        self.assertTrue(user.is_active)

    def test_validation(self):
        self.add_company()
        self.client.force_authenticate(self.admin)
        cases = [
            {'name': 'acme sp. z o.o.', 'username': 'inna', 'email': 'a@a.test'},   # nazwa zajęta
            {'name': 'Inna', 'username': 'ACME', 'email': 'a@a.test'},             # login zajęty
            {'name': 'Inna', 'username': 'author', 'email': 'a@a.test'},           # login pracownika
            {'name': 'Inna', 'username': 'zła nazwa', 'email': 'a@a.test'},        # znaki
            {'name': 'Inna', 'username': 'ok_login', 'email': 'nie-email'},
            {'name': 'Inna', 'username': 'ok_login', 'email': 'a@a.test', 'extra_emails': ['zly']},
        ]
        for payload in cases:
            self.assertEqual(self.client.post(URL, payload, format='json').status_code, 400, payload)
        self.assertEqual(ExternalCompany.objects.count(), 1)

    def test_edit_updates_account_and_emails(self):
        company = self.add_company()
        self.client.force_authenticate(self.admin)
        response = self.client.patch(f'{URL}{company.pk}/', {'name': 'Acme 2', 'email': 'nowy@acme.test',
                                                             'extra_emails': ['a@acme.test']}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        company.refresh_from_db()
        company.user.refresh_from_db()
        self.assertEqual((company.name, company.user.first_name, company.user.email),
                         ('Acme 2', 'Acme 2', 'nowy@acme.test'))
        self.assertEqual(list(company.extra_emails.values_list('email', flat=True)), ['a@acme.test'])

    def test_reset_password_requires_new_password(self):
        company = self.add_company()
        self.set_password('acme')
        self.client.force_authenticate(self.admin)
        response = self.client.post(f'{URL}{company.pk}/reset-password/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['account'], 'waiting')
        company.user.refresh_from_db()
        self.assertFalse(company.user.is_active)
        self.assertFalse(company.user.check_password('tajne-haslo-1'))
        self.assertEqual(self.set_password('acme', 'nowe-haslo-2').status_code, 200)

    def test_disabled_company_cannot_log_in_set_password_or_be_chosen(self):
        company = self.add_company()
        self.set_password('acme')
        self.client.force_authenticate(self.admin)
        response = self.client.patch(f'{URL}{company.pk}/', {'is_active': False}, format='json')
        self.assertEqual(response.json()['account'], 'locked')
        company.user.refresh_from_db()
        self.assertFalse(company.user.is_active)
        self.assertFalse(company.user.check_password('tajne-haslo-1'))
        # „Nowy użytkownik” nie włączy wyłączonej firmy
        self.assertEqual(self.set_password('acme').status_code, 400)
        company.user.refresh_from_db()
        self.assertFalse(company.user.is_active)
        # Resetu nie ma, dopóki firma jest wyłączona
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post(f'{URL}{company.pk}/reset-password/').status_code, 400)
        # Twórca jej nie widzi i nie może jej wybrać
        self.client.force_authenticate(self.author)
        people = self.client.get('/api/doc/section-people/?section=doc_external').json()
        self.assertEqual(people, [])
        response = self.create_document(path=('doc_external',), assignees={'doc_external': company.user_id})
        self.assertEqual(response.status_code, 400)
        # Ponowne włączenie – firma ustawia nowe hasło
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.patch(f'{URL}{company.pk}/', {'is_active': True}, format='json')
                         .json()['account'], 'waiting')
        self.assertEqual(self.set_password('acme', 'nowe-haslo-2').status_code, 200)

    # --- Ścieżka i maile ---------------------------------------------------------

    def test_author_picks_company_by_name_and_only_external_accounts(self):
        company = self.add_company()  # bez hasła – i tak do wyboru
        self.client.force_authenticate(self.author)
        people = self.client.get('/api/doc/section-people/?section=doc_external').json()
        self.assertEqual([(p['id'], p['name']) for p in people], [(company.user_id, 'Acme Sp. z o.o.')])
        # Pracownika nie da się wskazać jako firmy
        response = self.create_document(path=('doc_external',), assignees={'doc_external': self.quality.id})
        self.assertEqual(response.status_code, 400)

    def test_waiting_mail_to_company_is_dry(self):
        company = self.add_company()
        document, _ = self.send_through_company(company)
        [message] = [m for m in mail.outbox if 'biuro@acme.test' in m.bcc]
        self.assertEqual(message.bcc, ['biuro@acme.test'])  # adresy dodatkowe nie dostają „do akceptacji”
        self.assertEqual(message.subject, 'Instrukcja do akceptacji')
        text = message.subject + message.body
        for secret in (document['number'], document['title'], 'Kebaby', 'Kowalski', 'Pierwsza wersja', 'http'):
            self.assertNotIn(secret, text)
        self.assertIn('prosimy nie odpowiadać', message.body)

    def test_approval_sends_dry_info_only_to_that_company(self):
        company = self.add_company()
        other = ExternalCompany.objects.get(pk=self.add_company(
            name='Inna', username='inna', email='inna@inna.test', extra_emails=['x@inna.test']).pk)
        document, step = self.send_through_company(company)
        self.set_password('acme')
        company.user.refresh_from_db()
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.decide(company.user, step['id']).status_code, 200)
        self.assertEqual(DocumentVersion.objects.get(pk=document['versions'][0]['id']).status, 'APPROVED')

        info = [m for m in mail.outbox if 'biuro@acme.test' in m.bcc]
        self.assertEqual(len(info), 1)
        message = info[0]
        self.assertEqual(message.subject, 'Nowa instrukcja')
        self.assertEqual(message.to, [])
        self.assertEqual(sorted(message.bcc), ['biuro@acme.test', 'ewa@acme.test', 'jan@gmail.test'])
        self.assertEqual(message.body, 'Została wprowadzona nowa instrukcja.\n\n'
                                       'Wiadomość automatyczna - prosimy nie odpowiadać.')
        all_external = [address for m in mail.outbox for address in m.bcc]
        self.assertFalse({'inna@inna.test', 'x@inna.test'} & set(all_external))
        self.assertTrue(other.is_active)

    def test_next_version_is_announced_as_new_version(self):
        company = self.add_company()
        self.set_password('acme')
        company.user.refresh_from_db()
        document, step = self.send_through_company(company)
        with self.captureOnCommitCallbacks(execute=True):
            self.decide(company.user, step['id'])
        mail.outbox.clear()

        from .models import ChangeType
        change_type = ChangeType.objects.create(name='Zmiana z firmą', sections=['doc_quality', 'doc_external'])
        with self.captureOnCommitCallbacks(execute=True):
            response = self.add_version(document['id'], change_type,
                                        assignees={'doc_quality': self.quality.id, 'doc_external': company.user_id})
        self.assertEqual(response.status_code, 201, response.content)
        steps = response.json()['versions'][0]['approval_steps']
        for step in steps:
            user = company.user if step['section'] == 'doc_external' else self.quality
            with self.captureOnCommitCallbacks(execute=True):
                self.assertEqual(self.decide(user, step['id']).status_code, 200)
        subjects = [m.subject for m in mail.outbox if 'ewa@acme.test' in m.bcc]
        self.assertEqual(subjects, ['Nowa wersja instrukcji'])

    def test_rejection_and_path_without_company_send_no_info(self):
        company = self.add_company()
        self.set_password('acme')
        company.user.refresh_from_db()
        _, step = self.send_through_company(company)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            self.decide(company.user, step['id'], 'reject', 'Błąd w opisie')
        self.assertFalse([m for m in mail.outbox if 'ewa@acme.test' in m.bcc])

        with self.captureOnCommitCallbacks(execute=True):
            document = self.create_document(path=('doc_quality',)).json()
            self.decide(self.quality, document['versions'][0]['approval_steps'][0]['id'])
        self.assertFalse([m for m in mail.outbox if 'ewa@acme.test' in m.bcc])

    def test_company_account_sees_only_its_inbox(self):
        company = self.add_company()
        self.set_password('acme')
        company.user.refresh_from_db()
        document, step = self.send_through_company(company)
        self.client.force_authenticate(company.user)
        items = self.client.get('/api/doc/approvals/').json()
        self.assertEqual([item['id'] for item in items], [step['id']])
        self.assertIsNone(items[0]['version']['file_url'])
        self.assertIsNone(items[0]['version']['uploaded_by_name'])
        for url in ['/api/doc/documents/', f"/api/doc/documents/{document['id']}/", URL,
                    '/api/doc/admin/users/', '/api/doc/production/new/', '/api/doc/production/in-progress/']:
            self.assertEqual(self.client.get(url).status_code, 403, url)
