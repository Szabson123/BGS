import shutil

from django.test import override_settings
from rest_framework.test import APITestCase

from . import tests as base
from .models import ApprovalStep, ChangeType, DocumentVersion, Notification, VersionRevision

TEMP_MEDIA, make_user = base.TEMP_MEDIA, base.make_user


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class DocWithdrawalTests(APITestCase):
    """Wycofanie wersji do poprawy przez dodającego i ponowna wysyłka (nowa runda, ten sam numer wersji)."""
    # Pomocnicze z testów API (klasa nie jest importowana do modułu – inaczej jej testy szłyby drugi raz)
    setUp = base.DocApiTests.setUp
    upload = base.DocApiTests.upload
    create_document = base.DocApiTests.create_document
    add_version = base.DocApiTests.add_version
    decide = base.DocApiTests.decide
    approve_all = base.DocApiTests.approve_all

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)

    def withdraw(self, document, version, reason='Zła tabela momentów', user=None):
        self.client.force_authenticate(user or self.author)
        return self.client.post(f"/api/doc/documents/{document['id']}/versions/{version['id']}/withdraw/",
                                {'reason': reason}, format='json')

    def resubmit(self, document, version, data, user=None):
        self.client.force_authenticate(user or self.author)
        return self.client.post(f"/api/doc/documents/{document['id']}/versions/{version['id']}/resubmit/",
                                data, format='multipart')

    def _document_after_quality_approved(self):
        document = self.create_document().json()
        version = document['versions'][0]
        quality_step = version['approval_steps'][0]
        self.assertEqual(self.decide(self.quality, quality_step['id']).status_code, 200)
        return document, version

    def test_withdraw_after_partial_approval_archives_round(self):
        document, version = self._document_after_quality_approved()
        unread_before = Notification.objects.filter(read_at__isnull=True).count()

        response = self.withdraw(document, version)
        self.assertEqual(response.status_code, 200, response.content)
        detail = response.json()['versions'][0]
        self.assertEqual(detail['status'], 'WITHDRAWN')
        self.assertEqual(detail['approval_steps'], [])
        self.assertTrue(detail['can_resubmit'])
        self.assertFalse(detail['can_withdraw'])
        self.assertEqual(detail['resubmit_path'], ['doc_quality', 'doc_bhp'])
        self.assertEqual(detail['resubmit_assignees']['doc_quality']['id'], self.quality.id)

        [revision] = detail['revisions']
        self.assertEqual(revision['round'], 1)
        self.assertEqual(revision['reason'], 'Zła tabela momentów')
        statuses = [step['status'] for step in revision['approval_steps']]
        self.assertEqual(statuses, ['APPROVED', 'WITHDRAWN'])
        # Nikt nie dostaje powiadomienia o wycofaniu, a oczekujące znikają z nieprzeczytanych
        self.assertFalse(Notification.objects.filter(kind__in=['REJECTED', 'APPROVED']).exists())
        self.assertLess(Notification.objects.filter(read_at__isnull=True).count(), unread_before)
        self.assertFalse(Notification.objects.filter(read_at__isnull=True, step__revision__isnull=False).exists())

        # Nic nie czeka na akceptację
        self.client.force_authenticate(self.bhp)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])

    def test_resubmit_same_number_new_round_with_new_file(self):
        document, version = self._document_after_quality_approved()
        self.withdraw(document, version)

        response = self.resubmit(document, version, {
            'file': self.upload('poprawiona.pdf'),
            'change_description': 'Poprawiona tabela',
            'assignees': '{"doc_quality": %d}' % self.quality.id,
        })
        self.assertEqual(response.status_code, 200, response.content)
        detail = response.json()
        self.assertEqual(len(detail['versions']), 1)
        current = detail['versions'][0]
        self.assertEqual(current['version_number'], 1)
        self.assertEqual(current['status'], 'PENDING')
        self.assertEqual(current['round'], 2)
        self.assertEqual(current['original_filename'], 'poprawiona.pdf')
        self.assertEqual([s['status'] for s in current['approval_steps']], ['PENDING', 'PENDING'])
        self.assertTrue(current['approval_steps'][0]['is_active'])
        revision = current['revisions'][0]
        self.assertEqual(revision['original_filename'], 'instrukcja.pdf')
        self.assertIsNotNone(revision['resubmitted_at'])

        # Stary plik rundy dalej do pobrania
        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.get(revision['file_url']).status_code, 200)

        # Nowa runda przechodzi normalnie do zatwierdzenia
        self.approve_all(current)
        version_obj = DocumentVersion.objects.get(pk=current['id'])
        self.assertEqual(version_obj.status, DocumentVersion.Status.APPROVED)
        # Stopka zatwierdzeń bierze tylko bieżącą rundę
        self.assertEqual(version_obj.approval_steps.count(), 2)

    def test_resubmit_without_file_keeps_file_and_requires_assignee(self):
        document, version = self._document_after_quality_approved()
        self.withdraw(document, version)
        response = self.resubmit(document, version, {'change_description': 'Bez zmiany pliku', 'assignees': '{}'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('assignees', response.json())

        response = self.resubmit(document, version, {
            'change_description': 'Bez zmiany pliku', 'assignees': '{"doc_quality": %d}' % self.quality.id,
        })
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['versions'][0]['original_filename'], 'instrukcja.pdf')

    def test_withdraw_requires_reason_and_pending_version(self):
        document = self.create_document().json()
        version = document['versions'][0]
        self.assertEqual(self.withdraw(document, version, reason='  ').status_code, 400)

        self.approve_all(version)
        self.assertEqual(self.withdraw(document, version).status_code, 400)

    def test_only_adders_can_withdraw(self):
        document = self.create_document().json()
        version = document['versions'][0]
        self.assertEqual(self.withdraw(document, version, user=self.quality).status_code, 403)
        other_author = make_user('author2', 'doc_author')
        self.assertEqual(self.withdraw(document, version, user=other_author).status_code, 200)

    def test_new_version_blocked_while_withdrawn(self):
        document = self.create_document().json()
        version = document['versions'][0]
        self.withdraw(document, version)
        change_type = ChangeType.objects.create(name='Mała', sections=['doc_bhp'])
        response = self.add_version(document['id'], change_type)
        self.assertEqual(response.status_code, 400)
        self.assertIn('wycofana do poprawy', str(response.json()))

    def test_approver_keeps_access_after_withdrawal(self):
        document, version = self._document_after_quality_approved()
        self.withdraw(document, version)
        # Akceptujący (bez roli dodającego) widzi instrukcję, w której zatwierdził krok wycofanej rundy
        self.client.force_authenticate(self.quality)
        response = self.client.get(f"/api/doc/documents/{document['id']}/")
        self.assertEqual(response.status_code, 200)
        revision = response.json()['versions'][0]['revisions'][0]
        self.assertEqual(self.client.get(revision['file_url']).status_code, 200)

    def test_second_withdrawal_creates_second_round(self):
        document = self.create_document().json()
        version = document['versions'][0]
        self.withdraw(document, version, reason='Pierwszy raz')
        self.resubmit(document, version, {'change_description': 'x', 'assignees': '{"doc_quality": %d}' % self.quality.id})
        response = self.withdraw(document, version, reason='Drugi raz')
        self.assertEqual(response.status_code, 200, response.content)
        rounds = [r['round'] for r in response.json()['versions'][0]['revisions']]
        self.assertEqual(rounds, [1, 2])
        self.assertEqual(VersionRevision.objects.count(), 2)
        self.assertEqual(ApprovalStep.objects.filter(version__isnull=False).count(), 0)

    def test_resubmit_can_change_title_and_path_of_first_version(self):
        document = self.create_document().json()
        version = document['versions'][0]
        self.withdraw(document, version)
        response = self.resubmit(document, version, {
            'title': 'Nowy tytuł', 'approval_path': '["doc_bhp"]', 'assignees': '{}',
        })
        self.assertEqual(response.status_code, 200, response.content)
        detail = response.json()
        self.assertEqual(detail['title'], 'Nowy tytuł')
        self.assertEqual([s['section'] for s in detail['versions'][0]['approval_steps']], ['doc_bhp'])

    def test_resubmit_can_change_change_type_of_next_version(self):
        document = self.create_document().json()
        self.approve_all(document['versions'][0])
        big = ChangeType.objects.create(name='Duża', sections=['doc_quality', 'doc_bhp'])
        small = ChangeType.objects.create(name='Mała', sections=['doc_bhp'])
        response = self.add_version(document['id'], big, assignees={'doc_quality': self.quality.id})
        self.assertEqual(response.status_code, 201, response.content)
        version = response.json()['versions'][0]
        self.withdraw(document, version)
        response = self.resubmit(document, version, {
            'change_description': 'Jednak mała', 'change_type': small.id, 'assignees': '{}',
        })
        self.assertEqual(response.status_code, 200, response.content)
        current = response.json()['versions'][0]
        self.assertEqual(current['change_type']['id'], small.id)
        self.assertEqual([s['section'] for s in current['approval_steps']], ['doc_bhp'])
        # Ścieżka pierwszej wersji nie dotyczy kolejnych
        self.withdraw(document, current)
        response = self.resubmit(document, current, {'change_description': 'x', 'approval_path': '["doc_bhp"]'})
        self.assertEqual(response.status_code, 400)

    def test_resubmit_can_change_place(self):
        document = self.create_document().json()
        version = document['versions'][0]
        self.withdraw(document, version)
        other_factory = base.Factory.objects.create(name='Zakład 2')
        response = self.resubmit(document, version, {
            'assignees': '{"doc_quality": %d}' % self.quality.id,
            'family_name': 'Pizze', 'operation_name': 'Pieczenie', 'phase_name': 'Wyjmowanie',
            'factory': other_factory.id, 'department': self.department.id,
        })
        self.assertEqual(response.status_code, 200, response.content)
        detail = response.json()
        self.assertEqual(detail['family']['name'], 'Pizze')
        self.assertEqual(detail['phase']['name'], 'Wyjmowanie')
        self.assertEqual(detail['factory'], 'Zakład 2')

    def test_invalid_resubmit_does_not_change_place(self):
        document = self.create_document().json()
        version = document['versions'][0]
        self.withdraw(document, version)
        other_factory = base.Factory.objects.create(name='Zakład 2')
        response = self.resubmit(document, version, {
            'assignees': '{}', 'phase': self.phase.id, 'factory': other_factory.id, 'department': self.department.id,
        })
        self.assertEqual(response.status_code, 400)
        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.get(f"/api/doc/documents/{document['id']}/").json()['factory'], 'Zakład 1')
