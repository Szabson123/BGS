import io
import json
import shutil
import tempfile
from datetime import datetime, timedelta
from unittest import mock

import httpx

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core import mail
from django.core.management import call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import (
    Family, Operation, Phase, Factory, Department, Document, DocumentVersion, ApprovalStep, Notification, ChangeType,
    StepAssignmentLog,
)

User = get_user_model()
TEMP_MEDIA = tempfile.mkdtemp()


def make_user(username, *groups):
    # Bez hasła: testy logują przez force_authenticate, a hashowanie PBKDF2 to kilka sekund na konto
    user = User.objects.create_user(username=username, password=None, is_active=True)
    for name in groups:
        user.groups.add(Group.objects.get_or_create(name=name)[0])
    return user


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class DocApiTests(APITestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(TEMP_MEDIA, ignore_errors=True)

    def setUp(self):
        self.admin = make_user('admin', 'doc_admin')
        self.author = make_user('author', 'doc_author')
        self.operator = make_user('operator', 'doc_operator')
        self.ur_only = make_user('urworker', 'ur_worker')
        # Quality ma managera: manager może zdecydować sam albo wskazać osobę z sekcji
        self.quality = make_user('quality', 'doc_quality', 'doc_quality_manager')
        self.quality_member = make_user('qmember', 'doc_quality')
        self.bhp = make_user('bhp', 'doc_bhp')

        family = Family.objects.create(name='Kebaby')
        operation = Operation.objects.create(family=family, name='Nakładanie kebaba')
        self.phase = Phase.objects.create(operation=operation, name='Wydanie dla klienta')
        self.factory = Factory.objects.create(name='Zakład 1')
        self.department = Department.objects.create(name='Montaż')

    def upload(self, name='instrukcja.pdf'):
        return SimpleUploadedFile(name, b'%PDF-1.4 test', content_type='application/pdf')

    def create_document(self, user=None, path=('doc_quality', 'doc_bhp'), assignees=None):
        """Domyślnie krok Quality rozpatruje self.quality (wybór twórcy przy wysyłce)."""
        if assignees is None:
            assignees = {'doc_quality': self.quality.id} if 'doc_quality' in path else {}
        self.client.force_authenticate(user or self.author)
        return self.client.post('/api/doc/documents/', {
            'title': 'Wydawanie kebaba',
            'phase': self.phase.id,
            'factory': self.factory.id,
            'department': self.department.id,
            'file': self.upload(),
            'change_description': 'Pierwsza wersja',
            'approval_path': json.dumps(list(path)),
            'assignees': json.dumps(assignees),
        }, format='multipart')

    def add_version(self, document_id, change_type, assignees=None, user=None, description='Poprawka'):
        self.client.force_authenticate(user or self.author)
        data = {'file': self.upload('v2.pdf'), 'change_description': description, 'assignees': json.dumps(assignees or {})}
        if change_type is not None:
            data['change_type'] = change_type.id
        return self.client.post(f'/api/doc/documents/{document_id}/versions/', data, format='multipart')

    def decide(self, user, step_id, decision='approve', comment=''):
        self.client.force_authenticate(user)
        return self.client.post(f'/api/doc/approval-steps/{step_id}/{decision}/', {'comment': comment}, format='json')

    def approve_all(self, version):
        """Zatwierdza wszystkie kroki wersji po kolei (dane z odpowiedzi API)."""
        users = {'doc_quality': self.quality, 'doc_bhp': self.bhp}
        for step in version['approval_steps']:
            self.assertEqual(self.decide(users[step['section']], step['id']).status_code, 200)

    def test_approval_footer_choice_is_per_version(self):
        """Wybór „bez stopki” dotyczy jednej wersji – kolejna domyślnie znów ma stopkę."""
        response = self.create_document()
        document = response.json()
        self.assertTrue(document['versions'][0]['add_approval_footer'])
        self.approve_all(document['versions'][0])
        small = ChangeType.objects.create(name='Mała', sections=['doc_bhp'])
        self.client.force_authenticate(self.author)
        response = self.client.post(f"/api/doc/documents/{document['id']}/versions/", {
            'file': self.upload('v2.pdf'), 'change_description': 'x', 'change_type': small.id,
            'add_approval_footer': 'false',
        }, format='multipart')
        self.assertEqual(response.status_code, 201, response.content)
        v2 = response.json()['versions'][0]
        self.assertFalse(v2['add_approval_footer'])
        self.approve_all(v2)
        response = self.add_version(document['id'], small)
        self.assertTrue(response.json()['versions'][0]['add_approval_footer'])

    def test_dictionaries_read_for_doc_users_write_for_admin(self):
        self.client.force_authenticate(self.operator)
        self.assertEqual(self.client.get('/api/doc/families/').status_code, 200)
        self.assertEqual(self.client.post('/api/doc/families/', {'name': 'X'}).status_code, 403)

        self.client.force_authenticate(self.ur_only)
        self.assertEqual(self.client.get('/api/doc/families/').status_code, 403)

        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post('/api/doc/families/', {'name': 'Pizze'}).status_code, 201)

    def test_used_dictionary_cannot_be_deleted(self):
        self.client.force_authenticate(self.admin)
        response = self.client.delete(f'/api/doc/families/{self.phase.operation.family_id}/')
        self.assertEqual(response.status_code, 400)

    def test_operations_filtered_by_family(self):
        other = Family.objects.create(name='Pizze')
        Operation.objects.create(family=other, name='Pieczenie')
        self.client.force_authenticate(self.operator)
        names = [o['name'] for o in self.client.get(f'/api/doc/operations/?family={other.id}').json()]
        self.assertEqual(names, ['Pieczenie'])

    def test_create_document_and_versions(self):
        response = self.create_document()
        self.assertEqual(response.status_code, 201, response.content)
        document = response.json()
        self.assertEqual(document['number'], f"INS-{document['id']:04d}")
        self.assertEqual(document['latest_version']['status'], 'PENDING')
        self.assertTrue(document['can_edit'])

        steps = document['versions'][0]['approval_steps']
        self.assertEqual([step['section'] for step in steps], ['doc_quality', 'doc_bhp'])
        # Osoba wybrana przy wysyłce jest zapisana i zalogowana
        self.assertEqual(steps[0]['assigned_to_id'], self.quality.id)
        self.assertEqual([e['reason'] for e in steps[0]['assignment_log']], ['CREATED'])
        self.assertIsNone(steps[1]['assigned_to_id'])  # BHP nie ma managera – decyduje dowolna osoba z sekcji

        small = ChangeType.objects.create(name='Tylko BHP', sections=['doc_bhp'])
        # Kolejna wersja zablokowana, dopóki poprzednia czeka na akceptację
        self.assertEqual(self.add_version(document['id'], small).status_code, 400)

        self.approve_all(document['versions'][0])

        # Opis zmian i typ zmiany są obowiązkowe
        response = self.add_version(document['id'], small, description='  ')
        self.assertIn('change_description', response.json())
        response = self.add_version(document['id'], None)
        self.assertEqual(response.status_code, 400)
        self.assertIn('change_type', response.json())

        response = self.add_version(document['id'], small)
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual(body['latest_version']['version_number'], 2)
        self.assertEqual(body['latest_version']['change_type']['name'], 'Tylko BHP')
        self.assertEqual(body['current_version_number'], 1)
        self.assertEqual([s['section'] for s in body['latest_version']['approval_steps']], ['doc_bhp'])

    def test_change_type_path_requires_people_and_assignees(self):
        document = self.create_document(path=('doc_bhp',)).json()
        DocumentVersion.objects.filter(pk=document['versions'][0]['id']).update(status='APPROVED')

        # Domyślne typy z migracji: Mała zmiana = Engineering + Production – nikogo tam nie ma
        small = ChangeType.objects.get(name='Mała zmiana')
        self.assertEqual(small.sections, ['doc_engineering', 'doc_production'])
        response = self.add_version(document['id'], small)
        self.assertEqual(response.status_code, 400)
        self.assertIn('Engineering', str(response.json()['change_type']))

        quality_type = ChangeType.objects.create(name='Q', sections=['doc_quality', 'doc_bhp'])
        # Sekcja z managerem wymaga wybranej osoby – i to z tej sekcji
        self.assertIn('assignees', self.add_version(document['id'], quality_type).json())
        self.assertIn('assignees', self.add_version(document['id'], quality_type, {'doc_quality': self.bhp.id}).json())
        response = self.add_version(document['id'], quality_type, {'doc_quality': self.quality_member.id})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['latest_version']['approval_steps'][0]['assigned_to_id'], self.quality_member.id)

        # Nieaktywny typ nie jest dostępny
        ChangeType.objects.filter(pk=small.pk).update(is_active=False)
        self.client.force_authenticate(self.author)
        names = [t['name'] for t in self.client.get('/api/doc/change-types/?active=1').json()]
        self.assertNotIn('Mała zmiana', names)

    def test_admin_manages_change_types(self):
        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.post('/api/doc/change-types/', {'name': 'X', 'sections': ['doc_bhp']},
                                          format='json').status_code, 403)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.post('/api/doc/change-types/', {'name': 'X', 'sections': []},
                                          format='json').status_code, 400)
        self.assertEqual(self.client.post('/api/doc/change-types/', {'name': 'X', 'sections': ['doc_bhp', 'doc_bhp']},
                                          format='json').status_code, 400)
        response = self.client.post('/api/doc/change-types/',
                                    {'name': 'Zmiana BHP', 'sections': ['doc_bhp', 'doc_quality']}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['section_labels'], ['EHS', 'Quality'])

        # Użyty typ: nie da się usunąć, można dezaktywować
        change_type = ChangeType.objects.get(pk=response.json()['id'])
        document = self.create_document(path=('doc_bhp',)).json()
        DocumentVersion.objects.filter(pk=document['versions'][0]['id']).update(status='APPROVED')
        self.assertEqual(self.add_version(document['id'], change_type, {'doc_quality': self.quality.id}).status_code, 201)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete(f'/api/doc/change-types/{change_type.id}/').status_code, 400)
        self.assertEqual(self.client.patch(f'/api/doc/change-types/{change_type.id}/', {'is_active': False},
                                           format='json').status_code, 200)

    def post_with_place(self, place, user=None):
        self.client.force_authenticate(user or self.author)
        return self.client.post('/api/doc/documents/', {
            'title': 'Nowe miejsce', 'factory': self.factory.id, 'department': self.department.id,
            'file': self.upload(), 'approval_path': json.dumps(['doc_quality']),
            'assignees': json.dumps({'doc_quality': self.quality.id}), **place,
        }, format='multipart')

    def test_create_document_creates_missing_family_operation_phase(self):
        response = self.post_with_place({'family_name': ' Pizze ', 'operation_name': 'Pieczenie', 'phase_name': 'Wyjęcie'})
        self.assertEqual(response.status_code, 201, response.content)
        body = response.json()
        self.assertEqual([body['family']['name'], body['operation']['name'], body['phase']['name']],
                         ['Pizze', 'Pieczenie', 'Wyjęcie'])

        # Istniejąca rodzina (id) + nowa operacja i faza
        family = self.phase.operation.family
        response = self.post_with_place({'family': family.id, 'operation_name': 'Pakowanie', 'phase_name': 'Folia'})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(Operation.objects.filter(family=family).count(), 2)

    def test_typed_names_reuse_existing_entries_case_insensitive(self):
        response = self.post_with_place({'family_name': 'kebaby', 'operation_name': 'NAKŁADANIE KEBABA',
                                         'phase_name': 'wydanie dla klienta'})
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(response.json()['phase']['id'], self.phase.id)
        self.assertEqual((Family.objects.count(), Operation.objects.count(), Phase.objects.count()), (1, 1, 1))

    def test_missing_place_or_failed_document_creates_nothing(self):
        response = self.post_with_place({'family_name': 'Pizze', 'operation_name': 'Pieczenie'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('phase_name', response.json())

        # Błędna ścieżka akceptacji – nowe pozycje nie mogą zostać w słownikach
        self.client.force_authenticate(self.author)
        response = self.client.post('/api/doc/documents/', {
            'title': 'X', 'factory': self.factory.id, 'department': self.department.id, 'file': self.upload(),
            'approval_path': '[]', 'family_name': 'Pizze', 'operation_name': 'Pieczenie', 'phase_name': 'Wyjęcie',
        }, format='multipart')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Family.objects.filter(name='Pizze').exists())

    def test_inactive_typed_name_is_rejected(self):
        Family.objects.create(name='Stare', is_active=False)
        response = self.post_with_place({'family_name': 'stare', 'operation_name': 'A', 'phase_name': 'B'})
        self.assertEqual(response.status_code, 400)
        self.assertIn('family_name', response.json())

    def test_author_sees_own_documents_and_can_edit_others(self):
        document = self.create_document().json()
        other_author = make_user('author2', 'doc_author')
        self.client.force_authenticate(other_author)
        self.assertEqual(self.client.get('/api/doc/documents/').json(), [])
        self.assertEqual(self.client.get('/api/doc/documents/?scope=mine').json(), [])

        # „Pokaż nie moje instrukcje” – każdy dodający ma prawa twórcy także do cudzych instrukcji
        others = self.client.get('/api/doc/documents/?scope=all').json()
        self.assertEqual([(d['id'], d['can_edit']) for d in others], [(document['id'], True)])
        detail = self.client.get(f"/api/doc/documents/{document['id']}/").json()
        self.assertTrue(detail['can_edit'])
        self.assertTrue(detail['versions'][0]['approval_steps'][0]['can_reassign'])
        DocumentVersion.objects.filter(pk=document['versions'][0]['id']).update(status='APPROVED')
        change_type = ChangeType.objects.create(name='BHP', sections=['doc_bhp'])
        self.assertEqual(self.add_version(document['id'], change_type, user=other_author).status_code, 201)

        self.client.force_authenticate(self.admin)
        self.assertEqual(len(self.client.get('/api/doc/documents/').json()), 1)
        self.assertEqual(self.client.get('/api/doc/documents/?scope=mine').json(), [])

    def test_document_list_filters(self):
        first = self.create_document().json()
        second = self.create_document(path=('doc_bhp',)).json()
        other_phase = Phase.objects.create(operation=self.phase.operation, name='Pakowanie')
        DocumentVersion.objects.filter(pk=second['versions'][0]['id']).update(status='APPROVED')
        from .models import Document
        Document.objects.filter(pk=second['id']).update(phase=other_phase)

        self.client.force_authenticate(self.admin)

        def ids(query):
            return [d['id'] for d in self.client.get(f'/api/doc/documents/?{query}').json()]

        self.assertEqual(ids(f'phase={other_phase.id}'), [second['id']])
        self.assertEqual(sorted(ids(f'family={self.phase.operation.family_id}')), sorted([first['id'], second['id']]))
        self.assertEqual(ids(f'author={self.author.id}&status=PENDING'), [first['id']])
        self.assertEqual(ids('awaiting_section=doc_quality'), [first['id']])
        self.assertEqual(ids('awaiting_section=doc_bhp'), [])  # BHP to drugi krok – jeszcze nie jego kolej
        self.assertEqual(ids(f'assignee={self.quality.id}'), [first['id']])
        today = timezone.now().date().isoformat()
        self.assertEqual(len(ids(f'date_from={today}&date_to={today}')), 2)
        self.assertEqual(ids('date_from=2000-01-01&date_to=2000-01-02'), [])
        authors = self.client.get('/api/doc/documents/authors/').json()
        self.assertEqual([a['id'] for a in authors], [self.author.id])

    def test_document_list_pagination(self):
        created = [self.create_document().json()['id'] for _ in range(5)]
        self.client.force_authenticate(self.admin)

        first = self.client.get('/api/doc/documents/?page=1&page_size=2').json()
        self.assertEqual((first['count'], first['page'], first['page_size'], first['pages']), (5, 1, 2, 3))
        self.assertEqual([d['id'] for d in first['results']], created[::-1][:2])  # najnowsze najpierw
        last = self.client.get('/api/doc/documents/?page=3&page_size=2').json()
        self.assertEqual([d['id'] for d in last['results']], [created[0]])
        # Strona poza zakresem -> ostatnia; nieprawidłowe wartości -> domyślne
        self.assertEqual(self.client.get('/api/doc/documents/?page=99&page_size=2').json()['page'], 3)
        self.assertEqual(self.client.get('/api/doc/documents/?page=x&page_size=y').json()['page_size'], 50)
        # Filtry działają razem ze stronicowaniem
        awaiting = self.client.get('/api/doc/documents/?page=1&page_size=2&awaiting_section=doc_quality').json()
        self.assertEqual(awaiting['count'], 5)
        # Bez ?page – cała lista jak dotąd
        self.assertEqual(len(self.client.get('/api/doc/documents/').json()), 5)

    def test_operator_cannot_add_documents(self):
        self.assertEqual(self.create_document(self.operator).status_code, 403)

    def test_operator_sees_only_latest_approved_version(self):
        document = self.create_document().json()
        v1 = document['versions'][0]['id']

        # Panel stanowiska działa bez logowania
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f'/api/doc/operator/documents/?phase={self.phase.id}').json(), [])
        self.assertEqual(self.client.get(f'/api/doc/operator/versions/{v1}/file/').status_code, 404)

        DocumentVersion.objects.filter(pk=v1).update(status='APPROVED')
        v2 = DocumentVersion.objects.create(
            document_id=document['id'], version_number=2, file=self.upload(), original_filename='v2.pdf',
            uploaded_by=self.author,
        )
        docs = self.client.get(f'/api/doc/operator/documents/?phase={self.phase.id}').json()
        self.assertEqual(docs[0]['current_version']['id'], v1)
        # Oczekująca v2 nie jest dostępna publicznie
        self.assertEqual(self.client.get(f'/api/doc/operator/versions/{v2.pk}/file/').status_code, 404)

        DocumentVersion.objects.filter(pk=v2.pk).update(status='APPROVED')
        docs = self.client.get(f'/api/doc/operator/documents/?phase={self.phase.id}').json()
        current = docs[0]['current_version']
        self.assertEqual(current['id'], v2.pk)
        self.assertEqual(current['file_url'], f'/api/doc/operator/versions/{v2.pk}/file/')
        self.assertIsNone(current['pdf_url'])

        response = self.client.get(current['file_url'])
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['X-Frame-Options'], 'SAMEORIGIN')
        # Bez logowania nadal nie ma dostępu do reszty modułu
        self.assertIn(self.client.get(f'/api/doc/versions/{v2.pk}/file/').status_code, (401, 403))
        self.assertIn(self.client.get('/api/doc/families/').status_code, (401, 403))

    def test_operator_dictionaries_are_public_and_active_only(self):
        operation = self.phase.operation
        Phase.objects.create(operation=operation, name='Stara faza', is_active=False)
        Family.objects.create(name='Wycofana', is_active=False)
        self.client.force_authenticate(None)

        families = self.client.get('/api/doc/operator/families/').json()
        self.assertEqual([f['name'] for f in families], ['Kebaby'])
        operations = self.client.get(f'/api/doc/operator/operations/?family={operation.family_id}').json()
        self.assertEqual([o['id'] for o in operations], [operation.id])
        phases = self.client.get(f'/api/doc/operator/phases/?operation={operation.id}').json()
        self.assertEqual([p['name'] for p in phases], ['Wydanie dla klienta'])
        self.assertEqual(self.client.get('/api/doc/operator/phases/').json(), [])
        self.assertEqual(self.client.get('/api/doc/operator/documents/?phase=abc').status_code, 400)
        # Tylko odczyt
        self.assertEqual(self.client.post('/api/doc/operator/families/', {'name': 'X'}).status_code, 405)

    def test_operator_filters_by_factory_and_department(self):
        other_factory = Factory.objects.create(name='Zakład 2')
        other_department = Department.objects.create(name='Lakiernia')
        Factory.objects.create(name='Zamknięty zakład', is_active=False)

        first = self.create_document().json()
        second = self.create_document().json()
        Document.objects.filter(pk=second['id']).update(factory=other_factory, department=other_department)
        DocumentVersion.objects.filter(document_id__in=[first['id'], second['id']]).update(status='APPROVED')

        self.client.force_authenticate(None)
        # Słowniki filtrów – publiczne i tylko aktywne
        factories = [f['name'] for f in self.client.get('/api/doc/operator/factories/').json()]
        self.assertEqual(factories, ['Zakład 1', 'Zakład 2'])
        departments = [d['name'] for d in self.client.get('/api/doc/operator/departments/').json()]
        self.assertEqual(departments, ['Lakiernia', 'Montaż'])

        url = f'/api/doc/operator/documents/?phase={self.phase.id}'
        ids = lambda query='': {d['id'] for d in self.client.get(url + query).json()}
        self.assertEqual(ids(), {first['id'], second['id']})
        self.assertEqual(ids(f'&factory={self.factory.id}'), {first['id']})
        self.assertEqual(ids(f'&department={other_department.id}'), {second['id']})
        self.assertEqual(ids(f'&factory={self.factory.id}&department={other_department.id}'), set())
        # Puste / błędne wartości filtra są ignorowane
        self.assertEqual(ids('&factory=&department=abc'), {first['id'], second['id']})

    def test_operator_lists_narrowed_to_factory_and_department(self):
        """Po wyborze fabryki / departamentu listy rodzin, operacji i faz mają tylko miejsca z instrukcjami z zakresu."""
        other_department = Department.objects.create(name='Lakiernia')
        other_family = Family.objects.create(name='Pizze')
        other_operation = Operation.objects.create(family=other_family, name='Pieczenie')
        other_phase = Phase.objects.create(operation=other_operation, name='Wyjmowanie')
        Phase.objects.create(operation=self.phase.operation, name='Pusta faza')

        first = self.create_document().json()
        second = self.create_document().json()
        pending = self.create_document().json()  # niezatwierdzona – nie liczy się
        Document.objects.filter(pk=second['id']).update(phase=other_phase, department=other_department)
        Document.objects.filter(pk=pending['id']).update(phase=other_phase)
        DocumentVersion.objects.filter(document_id__in=[first['id'], second['id']]).update(status='APPROVED')

        self.client.force_authenticate(None)
        names = lambda url: [item['name'] for item in self.client.get(url).json()]
        # Bez zakresu – wszystkie aktywne, jak dotąd
        self.assertEqual(names('/api/doc/operator/families/'), ['Kebaby', 'Pizze'])
        self.assertEqual(names(f'/api/doc/operator/families/?department={other_department.id}'), ['Pizze'])
        self.assertEqual(names(f'/api/doc/operator/families/?department={self.department.id}'), ['Kebaby'])
        self.assertEqual(
            names(f'/api/doc/operator/families/?factory={self.factory.id}&department={self.department.id}'), ['Kebaby'])
        operation_id = self.phase.operation_id
        self.assertEqual(names(f'/api/doc/operator/phases/?operation={operation_id}'),
                         ['Pusta faza', 'Wydanie dla klienta'])
        self.assertEqual(names(f'/api/doc/operator/phases/?operation={operation_id}&department={self.department.id}'),
                         ['Wydanie dla klienta'])
        self.assertEqual(names(f'/api/doc/operator/operations/?family={other_family.id}&department={self.department.id}'),
                         [])

    def test_approval_path_validation(self):
        self.assertEqual(self.create_document(path=()).status_code, 400)
        self.assertEqual(self.create_document(path=('doc_quality', 'doc_quality')).status_code, 400)
        self.assertEqual(self.create_document(path=('doc_unknown',)).status_code, 400)
        # Sekcja Production nie ma nikogo – nikt nie mógłby zaakceptować
        response = self.create_document(path=('doc_production',))
        self.assertEqual(response.status_code, 400)
        self.assertIn('Production', response.json()['approval_path'][0])
        # Sekcja z managerem: wystarczą członkowie, ale twórca musi wybrać osobę
        engineer = make_user('engineer', 'doc_engineering')
        response = self.create_document(path=('doc_engineering',))
        self.assertEqual(response.status_code, 400)
        self.assertIn('Engineering', response.json()['assignees'][0])
        self.assertEqual(self.create_document(path=('doc_engineering',),
                                              assignees={'doc_engineering': engineer.id}).status_code, 201)

    def test_steps_are_approved_in_order_by_section_members(self):
        version = self.create_document().json()['versions'][0]
        quality_step, bhp_step = version['approval_steps']
        self.assertTrue(quality_step['is_active'])
        self.assertFalse(bhp_step['is_active'])

        # BHP widzi pustą skrzynkę i nie może jeszcze decydować; Quality widzi swój krok
        self.client.force_authenticate(self.bhp)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])
        self.assertEqual(self.decide(self.bhp, bhp_step['id']).status_code, 400)
        self.assertEqual(self.decide(self.bhp, quality_step['id']).status_code, 403)

        self.client.force_authenticate(self.quality)
        inbox = self.client.get('/api/doc/approvals/').json()
        self.assertEqual([item['id'] for item in inbox], [quality_step['id']])
        # Akceptujący może otworzyć plik oczekującej wersji
        self.assertEqual(self.client.get(f"/api/doc/versions/{version['id']}/file/").status_code, 200)

        self.assertEqual(self.decide(self.quality, quality_step['id']).status_code, 200)
        self.assertEqual(self.decide(self.quality, quality_step['id']).status_code, 400)  # już rozpatrzony
        self.assertEqual(DocumentVersion.objects.get(pk=version['id']).status, 'PENDING')

        self.client.force_authenticate(self.bhp)
        self.assertEqual(len(self.client.get('/api/doc/approvals/').json()), 1)
        self.assertEqual(self.decide(self.bhp, bhp_step['id']).status_code, 200)
        self.assertEqual(DocumentVersion.objects.get(pk=version['id']).status, 'APPROVED')

    def test_rejection_requires_comment_and_ends_version(self):
        version = self.create_document().json()['versions'][0]
        quality_step = version['approval_steps'][0]
        self.assertEqual(self.decide(self.quality, quality_step['id'], 'reject').status_code, 400)
        self.assertEqual(self.decide(self.quality, quality_step['id'], 'reject', 'Zła kolejność').status_code, 200)

        rejected = DocumentVersion.objects.get(pk=version['id'])
        self.assertEqual(rejected.status, 'REJECTED')
        self.assertEqual(rejected.decision_comment, 'Zła kolejność')
        self.client.force_authenticate(self.bhp)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])

    def test_rejection_note_with_screenshots(self):
        document = self.create_document().json()
        quality_step = document['versions'][0]['approval_steps'][0]

        self.client.force_authenticate(self.quality)
        response = self.client.post(f"/api/doc/approval-steps/{quality_step['id']}/reject/", {
            'comment': 'Złe zdjęcie w kroku 2',
            'files': [
                SimpleUploadedFile('zrzut-1.png', b'\x89PNG fake', content_type='image/png'),
                SimpleUploadedFile('uwagi.txt', b'tekst', content_type='text/plain'),
            ],
        }, format='multipart')
        self.assertEqual(response.status_code, 200, response.content)

        # Notatka jest widoczna w szczegółach dokumentu dodającego
        self.client.force_authenticate(self.author)
        detail = self.client.get(f"/api/doc/documents/{document['id']}/").json()
        step = detail['versions'][0]['approval_steps'][0]
        self.assertEqual(step['comment'], 'Złe zdjęcie w kroku 2')
        self.assertEqual([(a['original_filename'], a['is_image']) for a in step['attachments']],
                         [('zrzut-1.png', True), ('uwagi.txt', False)])
        self.assertEqual(self.client.get(step['attachments'][0]['url']).status_code, 200)

        # Operator nie ma dostępu do notatek odrzuconej wersji
        self.client.force_authenticate(self.operator)
        self.assertEqual(self.client.get(step['attachments'][0]['url']).status_code, 404)

    def test_rejection_rejects_too_many_files(self):
        quality_step = self.create_document().json()['versions'][0]['approval_steps'][0]
        self.client.force_authenticate(self.quality)
        files = [SimpleUploadedFile(f'z{i}.png', b'x', content_type='image/png') for i in range(11)]
        response = self.client.post(f"/api/doc/approval-steps/{quality_step['id']}/reject/",
                                    {'comment': 'Za dużo', 'files': files}, format='multipart')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(ApprovalStep.objects.get(pk=quality_step['id']).status, 'PENDING')

    def test_admin_creates_user_and_sets_groups_without_touching_ur_groups(self):
        self.client.force_authenticate(self.admin)
        response = self.client.post('/api/doc/admin/users/', {
            'first_name': 'Anna', 'last_name': 'Nowak', 'roles': ['doc_author'], 'sections': ['doc_quality'],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        created = response.json()
        self.assertEqual(created['username'], 'anwak')
        self.assertEqual(created['roles'], ['doc_author'])
        self.assertFalse(created['is_active'])

        response = self.client.patch(f'/api/doc/admin/users/{self.ur_only.id}/',
                                     {'roles': ['doc_operator'], 'sections': ['doc_bhp']}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        groups = set(self.ur_only.groups.values_list('name', flat=True))
        self.assertEqual(groups, {'ur_worker', 'doc_operator', 'doc_bhp'})

        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.get('/api/doc/admin/users/').status_code, 403)

    def test_superusers_visible_only_to_superusers(self):
        root = User.objects.create_superuser(username='root', password=None, email='root@example.com')
        staff = make_user('staff', 'doc_quality')
        User.objects.filter(pk=staff.pk).update(is_staff=True)

        def usernames():
            return {u['username'] for u in self.client.get('/api/doc/admin/users/').json()}

        self.client.force_authenticate(self.admin)
        self.assertFalse({'root', 'staff'} & usernames())
        self.assertEqual(self.client.patch(f'/api/doc/admin/users/{root.id}/', {'roles': ['doc_operator']},
                                           format='json').status_code, 404)

        self.client.force_authenticate(root)
        self.assertLessEqual({'root', 'staff', self.admin.username}, usernames())


    def assign(self, user, step_id, assignee, comment=''):
        self.client.force_authenticate(user)
        return self.client.post(f'/api/doc/approval-steps/{step_id}/assign/',
                                {'user': assignee.id, 'comment': comment}, format='json')

    def notifications(self, user):
        self.client.force_authenticate(user)
        return self.client.get('/api/doc/notifications/').json()

    def test_author_picks_person_who_decides_and_can_forward(self):
        version = self.create_document(assignees={'doc_quality': self.quality_member.id}).json()['versions'][0]
        quality_step = version['approval_steps'][0]
        other = make_user('qmember2', 'doc_quality')

        # Wybrana osoba widzi krok i może go rozpatrzyć; inny członek sekcji – nie
        self.client.force_authenticate(other)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])
        self.assertEqual(self.decide(other, quality_step['id']).status_code, 403)
        self.client.force_authenticate(self.quality_member)
        inbox = self.client.get('/api/doc/approvals/').json()
        self.assertEqual([(i['id'], i['can_decide'], i['can_reassign'], i['is_my_team']) for i in inbox],
                         [(quality_step['id'], True, True, False)])
        self.assertEqual(self.client.get(f"/api/doc/versions/{version['id']}/file/").status_code, 200)

        # Przekierowanie: tylko do osoby z tej samej sekcji, z komentarzem w logu
        self.assertEqual(self.assign(self.quality_member, quality_step['id'], self.bhp).status_code, 400)
        response = self.assign(self.quality_member, quality_step['id'], other, 'Urlop')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['assigned_to']['id'], other.id)
        # Po przekierowaniu poprzednia osoba nie decyduje – rozpatruje nowa
        self.assertEqual(self.decide(self.quality_member, quality_step['id']).status_code, 403)
        self.assertEqual(self.decide(other, quality_step['id']).status_code, 200)

        log = list(StepAssignmentLog.objects.filter(step_id=quality_step['id']).values_list(
            'reason', 'from_user__username', 'to_user__username', 'by_user__username', 'comment'))
        self.assertEqual(log, [
            ('CREATED', None, 'qmember', 'author', ''),
            ('FORWARD', 'qmember', 'qmember2', 'qmember', 'Urlop'),
        ])
        # Rozpatrzonego kroku nie da się już przekierować
        self.assertEqual(self.assign(self.quality, quality_step['id'], self.quality_member).status_code, 403)

    def test_any_section_member_can_pass_step_within_section(self):
        version = self.create_document(assignees={'doc_quality': self.quality_member.id}).json()['versions'][0]
        quality_step = version['approval_steps'][0]
        other = make_user('qmember2', 'doc_quality')

        # Każdy z Quality może przekazać krok osobie z Quality – także ten, kto go nie ma (i ponownie poprzednik)
        self.assertEqual(self.assign(other, quality_step['id'], other).status_code, 200)
        self.assertEqual(self.assign(self.quality_member, quality_step['id'], self.quality_member).status_code, 200)
        self.assertEqual(StepAssignmentLog.objects.filter(step_id=quality_step['id']).last().reason, 'FORWARD')
        # Spoza sekcji – nie; do osoby spoza sekcji – nie
        self.assertEqual(self.assign(self.bhp, quality_step['id'], other).status_code, 403)
        self.assertEqual(self.assign(other, quality_step['id'], self.bhp).status_code, 400)

    def test_author_may_pick_bhp_person_optionally(self):
        other = make_user('bhp2', 'doc_bhp')
        # Bez wyboru – krok BHP czeka na dowolną osobę z sekcji
        step = self.create_document(path=('doc_bhp',)).json()['versions'][0]['approval_steps'][0]
        self.assertFalse(step['assigned_to_name'])

        # Z wyborem – decyduje tylko wskazana osoba
        response = self.create_document(path=('doc_bhp',), assignees={'doc_bhp': other.id})
        self.assertEqual(response.status_code, 201, response.content)
        step = response.json()['versions'][0]['approval_steps'][0]
        self.assertEqual(step['assigned_to_name'], 'bhp2')
        self.assertEqual(self.decide(self.bhp, step['id']).status_code, 403)
        self.assertEqual(self.decide(other, step['id']).status_code, 200)

        # Osoba spoza BHP – błąd
        response = self.create_document(path=('doc_bhp',), assignees={'doc_bhp': self.quality_member.id})
        self.assertEqual(response.status_code, 400)

    def test_bhp_member_passes_step_to_another_bhp_member(self):
        other = make_user('bhp2', 'doc_bhp')
        version = self.create_document(path=('doc_bhp',)).json()['versions'][0]
        bhp_step = version['approval_steps'][0]

        # Krok BHP czeka na całą sekcję – każdy z BHP widzi go i może przekazać
        self.client.force_authenticate(self.bhp)
        item = self.client.get('/api/doc/approvals/').json()[0]
        self.assertEqual((item['can_decide'], item['can_reassign']), (True, True))
        self.assertTrue(any(n['kind'] == 'TO_DECIDE' and not n['is_read'] for n in self.notifications(other)['results']))

        response = self.assign(self.bhp, bhp_step['id'], other, 'To Twój obszar')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['assigned_to']['id'], other.id)

        # Teraz decyduje tylko wskazana osoba; reszta BHP nie ma kroku w skrzynce, ale może go dalej przekazać
        self.client.force_authenticate(self.bhp)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])
        self.assertEqual(self.decide(self.bhp, bhp_step['id']).status_code, 403)
        self.assertTrue(any(n['kind'] == 'ASSIGNED' and not n['is_read'] for n in self.notifications(other)['results']))
        self.assertFalse(any(n['kind'] == 'TO_DECIDE' and not n['is_read'] for n in self.notifications(other)['results']))
        self.client.force_authenticate(other)
        self.assertEqual([i['id'] for i in self.client.get('/api/doc/approvals/').json()], [bhp_step['id']])
        self.assertEqual(self.assign(other, bhp_step['id'], self.bhp).status_code, 200)
        self.assertEqual(self.decide(self.bhp, bhp_step['id']).status_code, 200)

    def substitute(self, user, stand_in, days_from=0, days_to=3):
        today = timezone.localdate()
        self.client.force_authenticate(user)
        return self.client.post('/api/doc/substitutions/', {
            'substitute': stand_in.id, 'date_from': str(today + timedelta(days=days_from)),
            'date_to': str(today + timedelta(days=days_to)), 'comment': 'Urlop',
        }, format='json')

    def step_of(self, document_id, index=0):
        self.client.force_authenticate(self.admin)
        return self.client.get(f'/api/doc/documents/{document_id}/').json()['versions'][0]['approval_steps'][index]

    def test_substitution_validation(self):
        stand_in = make_user('qmember2', 'doc_quality')
        self.client.force_authenticate(self.quality_member)
        response = self.client.get('/api/doc/substitutions/candidates/').json()
        self.assertTrue(response['has_sections'])
        self.assertIn(stand_in.id, [p['id'] for p in response['people']])
        self.assertNotIn(self.bhp.id, [p['id'] for p in response['people']])
        self.assertEqual(self.substitute(self.quality_member, self.bhp).status_code, 400)  # spoza sekcji
        self.assertEqual(self.substitute(self.quality_member, stand_in, 0, -1).status_code, 400)  # do < od
        self.assertEqual(self.substitute(self.quality_member, stand_in).status_code, 201)
        self.assertEqual(self.substitute(self.quality_member, stand_in, 2, 5).status_code, 400)  # nakłada się
        # Obcy nie usunie cudzego zastępstwa
        substitution_id = self.client.get('/api/doc/substitutions/').json()['mine'][0]['id']
        self.client.force_authenticate(make_user('author2', 'doc_author'))
        self.assertEqual(self.client.delete(f'/api/doc/substitutions/{substitution_id}/').status_code, 403)

    def test_substitution_moves_pending_steps_and_returns_them(self):
        stand_in = make_user('qmember2', 'doc_quality')
        document = self.create_document(assignees={'doc_quality': self.quality_member.id}).json()
        step_id = document['versions'][0]['approval_steps'][0]['id']

        # Start dziś: oczekujący krok przechodzi na zastępcę – jest „przypisany” do niego
        self.assertEqual(self.substitute(self.quality_member, stand_in).status_code, 201)
        step = self.step_of(document['id'])
        self.assertEqual((step['assigned_to_name'], step['substitute_for_name']), ('qmember2', 'qmember'))
        self.assertTrue(any('w zastępstwie' in n['message'] for n in self.notifications(stand_in)['results']))
        self.client.force_authenticate(stand_in)
        inbox = self.client.get('/api/doc/approvals/').json()
        self.assertEqual([(i['id'], i['can_decide'], i['substitute_for']) for i in inbox], [(step_id, True, 'qmember')])
        self.client.force_authenticate(self.quality_member)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])

        # „Zakończ”: nierozpatrzony krok wraca do nieobecnego
        substitution_id = self.client.get('/api/doc/substitutions/').json()['mine'][0]['id']
        self.assertEqual(self.client.delete(f'/api/doc/substitutions/{substitution_id}/').status_code, 204)
        step = self.step_of(document['id'])
        self.assertEqual((step['assigned_to_name'], step['substitute_for_name']), ('qmember', None))
        reasons = [entry['reason'] for entry in step['assignment_log']]
        self.assertEqual(reasons, ['CREATED', 'SUBSTITUTE', 'SUBSTITUTE_END'])
        self.assertEqual(self.decide(stand_in, step_id).status_code, 403)
        self.assertEqual(self.decide(self.quality_member, step_id).status_code, 200)

    def test_choosing_absent_person_assigns_substitute(self):
        stand_in = make_user('qmember2', 'doc_quality')
        self.substitute(self.quality_member, stand_in)

        # Twórca wybiera nieobecną osobę – krok od razu u zastępcy
        document = self.create_document(assignees={'doc_quality': self.quality_member.id}).json()
        step = document['versions'][0]['approval_steps'][0]
        self.assertEqual((step['assigned_to_name'], step['substitute_for_name']), ('qmember2', 'qmember'))
        # Okno wyboru osoby pokazuje nieobecność i do kogo trafi krok
        self.client.force_authenticate(self.author)
        people = {p['id']: p for p in self.client.get('/api/doc/section-people/?section=doc_quality').json()}
        self.assertEqual(people[self.quality_member.id]['substitute_name'], 'qmember2')

        # Przekierowanie na nieobecną osobę – też trafia do zastępcy
        other = self.create_document(assignees={'doc_quality': self.quality.id}).json()
        other_step = other['versions'][0]['approval_steps'][0]
        response = self.assign(self.quality, other_step['id'], self.quality_member)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['assigned_to']['id'], stand_in.id)
        self.assertEqual(response.json()['substitute_for'], 'qmember')

    def test_future_substitution_starts_and_ends_on_its_dates(self):
        stand_in = make_user('qmember2', 'doc_quality')
        document = self.create_document(assignees={'doc_quality': self.quality_member.id}).json()
        self.assertEqual(self.substitute(self.quality_member, stand_in, 1, 2).status_code, 201)
        self.assertEqual(self.step_of(document['id'])['assigned_to_name'], 'qmember')  # jeszcze nie dziś

        today = timezone.localdate()
        with mock.patch('doc.substitutions.timezone.localdate', return_value=today + timedelta(days=1)):
            self.notifications(stand_in)  # dzwonek odpytuje – zastępstwo startuje
        self.assertEqual(self.step_of(document['id'])['assigned_to_name'], 'qmember2')
        with mock.patch('doc.substitutions.timezone.localdate', return_value=today + timedelta(days=3)):
            self.notifications(stand_in)  # po terminie – krok wraca
        self.assertEqual(self.step_of(document['id'])['assigned_to_name'], 'qmember')

    def test_substitute_outside_step_section_does_not_take_it(self):
        # Zastępca z Quality nie przejmie kroku BHP nieobecnego
        both = make_user('both', 'doc_quality', 'doc_bhp')
        stand_in = make_user('qmember2', 'doc_quality')
        document = self.create_document(path=('doc_bhp',), assignees={'doc_bhp': both.id}).json()
        self.assertEqual(self.substitute(both, stand_in).status_code, 201)
        self.assertEqual(self.step_of(document['id'])['assigned_to_name'], 'both')

    def test_manager_sees_team_steps_and_redirects(self):
        version = self.create_document(assignees={'doc_quality': self.quality_member.id}).json()['versions'][0]
        quality_step = version['approval_steps'][0]

        # Manager widzi krok swojego człowieka na liście „Mój zespół”, może go przekierować albo zdecydować sam
        self.client.force_authenticate(self.quality)
        item = self.client.get('/api/doc/approvals/').json()[0]
        self.assertEqual((item['is_my_team'], item['can_reassign'], item['can_decide']), (True, True, True))
        self.assertEqual(self.assign(self.quality, quality_step['id'], self.quality).status_code, 200)
        self.assertEqual(StepAssignmentLog.objects.filter(step_id=quality_step['id']).last().reason, 'MANAGER')
        self.client.force_authenticate(self.quality_member)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])

    def test_author_changes_person_during_approval_and_it_is_logged(self):
        document = self.create_document(assignees={'doc_quality': self.quality_member.id}).json()
        quality_step = document['versions'][0]['approval_steps'][0]
        other = make_user('qmember2', 'doc_quality')

        # Twórca widzi w szczegółach, że może zmienić osobę; osoba spoza sekcji bez roli dodającego – nie
        self.client.force_authenticate(self.author)
        detail = self.client.get(f"/api/doc/documents/{document['id']}/").json()
        self.assertTrue(detail['versions'][0]['approval_steps'][0]['can_reassign'])
        self.assertEqual(self.assign(self.operator, quality_step['id'], other).status_code, 403)

        response = self.assign(self.author, quality_step['id'], other, 'Kolega ma urlop')
        self.assertEqual(response.status_code, 200, response.content)
        self.client.force_authenticate(self.author)
        step = self.client.get(f"/api/doc/documents/{document['id']}/").json()['versions'][0]['approval_steps'][0]
        self.assertEqual(step['assigned_to_name'], 'qmember2')
        self.assertEqual([(e['reason'], e['from_name'], e['to_name'], e['by_name'], e['comment'])
                          for e in step['assignment_log']], [
            ('CREATED', '', 'qmember', 'author', ''),
            ('AUTHOR', 'qmember', 'qmember2', 'author', 'Kolega ma urlop'),
        ])
        # Nowa osoba dostaje powiadomienie, poprzednia ma je oznaczone jako przeczytane
        self.assertEqual(self.notifications(other)['results'][0]['kind'], 'ASSIGNED')
        self.assertEqual(self.notifications(self.quality_member)['unread_count'], 0)

    def test_section_people_suggests_people_from_same_family(self):
        zenon = make_user('zenon', 'doc_quality')
        adam = make_user('adam', 'doc_quality')
        for person in (zenon, zenon, adam):
            version = self.create_document(path=('doc_quality',), assignees={'doc_quality': person.id}).json()
            DocumentVersion.objects.filter(pk=version['versions'][0]['id']).update(status='APPROVED')
        other_family = Family.objects.create(name='Pizza')

        self.client.force_authenticate(self.author)
        url = '/api/doc/section-people/?section=doc_quality'
        people = self.client.get(f'{url}&family={self.phase.operation.family_id}').json()
        self.assertEqual([(p['name'], p['suggested_count']) for p in people[:2]], [('zenon', 2), ('adam', 1)])
        rest = [p['name'] for p in people[2:]]
        self.assertEqual(rest, sorted(rest, key=str.lower))
        self.assertTrue(next(p for p in people if p['name'] == 'quality')['is_manager'])
        # Inna rodzina – brak propozycji, wszyscy alfabetycznie
        people = self.client.get(f'{url}&family={other_family.id}').json()
        self.assertFalse(any(p['suggested'] for p in people))
        self.assertEqual(self.client.get('/api/doc/section-people/?section=x').status_code, 400)

    def test_notifications_follow_the_approval_flow(self):
        document = self.create_document(assignees={'doc_quality': self.quality_member.id}).json()
        quality_step, bhp_step = document['versions'][0]['approval_steps']

        # Nowa wersja: wybrana osoba Quality od razu dostaje powiadomienie; manager i BHP – nic
        data = self.notifications(self.quality_member)
        self.assertEqual([(n['kind'], n['link']) for n in data['results']], [('ASSIGNED', '/doc/approvals')])
        self.assertEqual(self.notifications(self.quality)['unread_count'], 0)
        self.assertEqual(self.notifications(self.bhp)['unread_count'], 0)

        # Decyzja: krok BHP aktywny – sekcja bez managera dostaje „do akceptacji”
        self.decide(self.quality_member, quality_step['id'])
        self.assertEqual(self.notifications(self.quality_member)['unread_count'], 0)
        self.assertEqual(self.notifications(self.bhp)['results'][0]['kind'], 'TO_DECIDE')

        # Odrzucenie: autor dostaje wynik z powodem i linkiem do dokumentu
        self.decide(self.bhp, bhp_step['id'], 'reject', 'Brak zdjęć')
        result = self.notifications(self.author)['results'][0]
        self.assertEqual(result['kind'], 'REJECTED')
        self.assertIn('Brak zdjęć', result['message'])
        self.assertEqual(result['link'], f"/doc/documents/{document['id']}")

        # Oznaczanie jako przeczytane – tylko własne
        foreign = Notification.objects.filter(recipient=self.author).first()
        self.client.force_authenticate(self.bhp)
        self.assertEqual(self.client.post(f'/api/doc/notifications/{foreign.id}/read/').status_code, 404)
        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.post(f'/api/doc/notifications/{foreign.id}/read/').status_code, 204)
        self.assertEqual(self.notifications(self.author)['unread_count'], 0)

    def test_future_step_notifies_only_when_its_turn_comes(self):
        # Krok Quality jako drugi: osoba wybrana przy wysyłce dostaje powiadomienie dopiero po BHP
        document = self.create_document(path=('doc_bhp', 'doc_quality'),
                                        assignees={'doc_quality': self.quality_member.id}).json()
        bhp_step, quality_step = document['versions'][0]['approval_steps']
        self.assertEqual(self.notifications(self.quality_member)['unread_count'], 0)
        # Twórca może zmienić osobę zawczasu – bez powiadomienia, za to z logiem
        other = make_user('qmember2', 'doc_quality')
        self.assertEqual(self.assign(self.author, quality_step['id'], other).status_code, 200)
        self.assertEqual(self.notifications(other)['unread_count'], 0)
        self.decide(self.bhp, bhp_step['id'])
        self.assertEqual(self.notifications(other)['results'][0]['kind'], 'ASSIGNED')
        self.assertEqual(self.notifications(self.quality_member)['unread_count'], 0)

    def test_self_actions_do_not_notify_and_read_all(self):
        # Twórca, który wybiera siebie, nie dostaje powiadomienia o własnej akcji
        manager_author = make_user('qboss', 'doc_author', 'doc_quality_manager')
        self.create_document(user=manager_author, assignees={'doc_quality': manager_author.id})
        self.assertEqual(self.notifications(manager_author)['unread_count'], 0)
        self.create_document(user=manager_author, assignees={'doc_quality': self.quality.id})
        self.assertEqual(self.notifications(self.quality)['unread_count'], 1)

        self.client.force_authenticate(self.quality)
        self.assertEqual(self.client.post('/api/doc/notifications/read-all/').status_code, 204)
        self.assertEqual(self.notifications(self.quality)['unread_count'], 0)

    def test_admin_sets_manager_roles(self):
        self.client.force_authenticate(self.admin)
        response = self.client.patch(f'/api/doc/admin/users/{self.ur_only.id}/',
                                     {'sections': ['doc_engineering'], 'managers': ['doc_engineering_manager']},
                                     format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['managers'], ['doc_engineering_manager'])
        response = self.client.patch(f'/api/doc/admin/users/{self.ur_only.id}/', {'roles': ['doc_operator']}, format='json')
        self.assertEqual(response.json()['managers'], ['doc_engineering_manager'])  # nie znika przy zmianie roli
        self.assertEqual(self.client.patch(f'/api/doc/admin/users/{self.ur_only.id}/',
                                           {'managers': ['doc_bhp_manager']}, format='json').status_code, 400)


@override_settings(MEDIA_ROOT=TEMP_MEDIA, DOC_CONVERTER_URL='http://converter', DOC_CONVERTER_API_KEY='secret',
                   DOC_CONVERTER_CALLBACK_BASE='http://django')
class DocConversionTests(APITestCase):
    """Arkusze idą do BGS-converter (fire & forget), wynik wraca callbackiem."""

    def setUp(self):
        self.author = make_user('author', 'doc_author')
        self.quality = make_user('quality', 'doc_quality', 'doc_quality_manager')
        family = Family.objects.create(name='Kebaby')
        operation = Operation.objects.create(family=family, name='Nakładanie')
        self.phase = Phase.objects.create(operation=operation, name='Wydanie')
        self.factory = Factory.objects.create(name='Zakład 1')
        self.department = Department.objects.create(name='Montaż')
        # Wątek w tle wykonujemy od razu, w tym samym wątku testu
        patcher = mock.patch('doc.conversion.start_background', lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)

    def create(self, filename='instrukcja.xlsx', converter_response=None, **extra):
        post = mock.Mock(return_value=converter_response or httpx.Response(202, json={'status': 'accepted'}))
        if isinstance(converter_response, Exception):
            post = mock.Mock(side_effect=converter_response)
        self.client.force_authenticate(self.author)
        with mock.patch('doc.conversion.httpx.post', post), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post('/api/doc/documents/', {
                'title': 'T', 'phase': self.phase.id, 'factory': self.factory.id, 'department': self.department.id,
                'file': SimpleUploadedFile(filename, b'xlsx-bytes'), 'approval_path': '["doc_quality"]',
                'assignees': json.dumps({'doc_quality': self.quality.id}), **extra,
            }, format='multipart')
        self.assertEqual(response.status_code, 201, response.content)
        return DocumentVersion.objects.get(document_id=response.json()['id']), post

    def callback(self, version, key='secret', **data):
        self.client.force_authenticate(None)
        payload = {'job_id': version.conversion_job_id, 'status': 'done', **data}
        return self.client.post(f'/api/doc/versions/{version.id}/conversion-callback/', payload,
                                format='multipart', HTTP_X_API_KEY=key)

    def test_spreadsheet_is_sent_and_pdf_callback_saved(self):
        version, post = self.create()
        self.assertEqual(version.conversion_status, 'PENDING')
        url = post.call_args.args[0]
        sent = post.call_args.kwargs
        self.assertEqual(url, 'http://converter/convert')
        self.assertEqual(sent['headers'], {'X-Api-Key': 'secret'})
        self.assertEqual(sent['data']['callback_url'], f'http://django/api/doc/versions/{version.id}/conversion-callback/')
        self.assertEqual(sent['data']['stamp_text'], f'BGSDOC|INS-{version.document_id:04d}|1|Kebaby|Nakladanie|Wydanie')
        self.assertEqual(sent['data']['stamp_label'], f'INS-{version.document_id:04d} v1')

        response = self.callback(version, pdf=SimpleUploadedFile('document.pdf', b'%PDF-1.4 ok'))
        self.assertEqual(response.status_code, 204, response.content)
        version.refresh_from_db()
        self.assertEqual(version.conversion_status, 'DONE')

        self.client.force_authenticate(self.author)
        detail = self.client.get(f'/api/doc/documents/{version.document_id}/').json()['versions'][0]
        self.assertEqual(detail['pdf_url'], f'/api/doc/versions/{version.id}/file/?variant=pdf')
        pdf = self.client.get(detail['pdf_url'])
        self.assertEqual(b''.join(pdf.streaming_content), b'%PDF-1.4 ok')
        self.assertIn('instrukcja.pdf', pdf.headers['Content-Disposition'])

    def test_pdf_upload_is_not_converted(self):
        version, post = self.create('instrukcja.pdf')
        self.assertEqual(version.conversion_status, 'NOT_NEEDED')
        post.assert_not_called()

    def test_failed_conversion_is_saved_and_can_be_retried(self):
        version, _ = self.create()
        response = self.callback(version, status='failed', error='Przekroczono limit czasu konwersji (180 s).')
        self.assertEqual(response.status_code, 204)
        version.refresh_from_db()
        self.assertEqual((version.conversion_status, version.conversion_error),
                         ('FAILED', 'Przekroczono limit czasu konwersji (180 s).'))

        old_job = version.conversion_job_id
        self.client.force_authenticate(self.author)
        post = mock.Mock(return_value=httpx.Response(202))
        with mock.patch('doc.conversion.httpx.post', post), self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(f'/api/doc/versions/{version.id}/convert/').status_code, 202)
        version.refresh_from_db()
        self.assertEqual(version.conversion_status, 'PENDING')
        self.assertNotEqual(version.conversion_job_id, old_job)
        post.assert_called_once()

        # Callback starego zlecenia jest odrzucany
        stale = self.callback(version, pdf=SimpleUploadedFile('d.pdf', b'%PDF'), job_id=old_job)
        self.assertEqual(stale.status_code, 409)

    def test_converter_down_marks_failed(self):
        version, _ = self.create(converter_response=httpx.ConnectError('connection refused'))
        version.refresh_from_db()
        self.assertEqual(version.conversion_status, 'FAILED')
        self.assertIn('niedostępny', version.conversion_error)

    def test_converter_rejection_marks_failed(self):
        version, _ = self.create(converter_response=httpx.Response(400, json={'detail': 'Nieobsługiwany typ pliku'}))
        version.refresh_from_db()
        self.assertEqual(version.conversion_status, 'FAILED')
        self.assertIn('Nieobsługiwany typ pliku', version.conversion_error)

    @override_settings(DOC_CONVERTER_URL='')
    def test_missing_configuration_marks_failed(self):
        version, post = self.create()
        version.refresh_from_db()
        self.assertEqual(version.conversion_status, 'FAILED')
        post.assert_not_called()

    def test_callback_requires_key(self):
        version, _ = self.create()
        self.assertEqual(self.callback(version, key='zly', status='failed').status_code, 401)
        version.refresh_from_db()
        self.assertEqual(version.conversion_status, 'PENDING')

    def test_retry_only_after_failure_or_when_stale(self):
        version, _ = self.create()
        self.client.force_authenticate(self.author)
        url = f'/api/doc/versions/{version.id}/convert/'
        self.assertEqual(self.client.post(url).status_code, 400)  # świeżo „w toku”

        DocumentVersion.objects.filter(pk=version.pk).update(
            conversion_requested_at=timezone.now() - timedelta(minutes=30))
        with mock.patch('doc.conversion.httpx.post', mock.Mock(return_value=httpx.Response(202))), \
                self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.client.post(url).status_code, 202)


    # --- Stopka z zatwierdzeniami ---

    def approve(self, version, footer_response=None):
        """Zatwierdza jedyny krok (Quality); zwraca mock httpx.post użyty do wysłania PDF po stopkę."""
        step = version.approval_steps.get()
        post = mock.Mock(return_value=footer_response or httpx.Response(200, content=b'%PDF-1.4 ze stopka'))
        self.client.force_authenticate(self.quality)
        with mock.patch('doc.conversion.httpx.post', post), self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f'/api/doc/approval-steps/{step.id}/approve/', {}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        version.refresh_from_db()
        return post

    def named_users(self):
        User.objects.filter(pk=self.author.pk).update(first_name='Jan', last_name='Kowalski')
        User.objects.filter(pk=self.quality.pk).update(first_name='Łucja', last_name='Żółć')

    def test_full_approval_replaces_pdf_with_footer_version(self):
        self.named_users()
        version, _ = self.create()
        self.callback(version, pdf=SimpleUploadedFile('document.pdf', b'%PDF-1.4 bez stopki'))
        version.refresh_from_db()
        old_pdf = version.pdf_file.name

        post = self.approve(version)

        url = post.call_args.args[0]
        data = post.call_args.kwargs['data']
        self.assertEqual(url, 'http://converter/footer')
        today = timezone.localtime().strftime('%d.%m.%Y')
        self.assertEqual(data['title'], f'INS-{version.document_id:04d} v1')
        self.assertEqual(json.loads(data['entries']), [
            {'label': 'Opracowanie', 'name': 'Jan Kowalski', 'date': today},
            {'label': 'Quality', 'name': 'Łucja Żółć', 'date': today},
        ])
        self.assertIsNotNone(version.approvals_stamped_at)
        with version.pdf_file.open('rb') as handle:
            self.assertEqual(handle.read(), b'%PDF-1.4 ze stopka')
        self.assertFalse(version.pdf_file.storage.exists(old_pdf))  # stary PDF usunięty

    def test_footer_of_short_path_version_carries_earlier_approvals(self):
        """Mała zmiana (tylko BHP): sekcje spoza ścieżki z ostatniej wcześniejszej zatwierdzonej wersji."""
        from doc.conversion import approval_footer_entries
        self.named_users()
        v1, _ = self.create()
        when = timezone.make_aware(datetime(2026, 3, 2, 10, 0))
        v1.approval_steps.update(status='APPROVED', decided_by=self.quality, decided_at=when)
        ApprovalStep.objects.create(version=v1, order=2, section='doc_bhp', status='APPROVED',
                                    decided_by=self.author, decided_at=when)
        DocumentVersion.objects.filter(pk=v1.pk).update(status='APPROVED')
        v2 = DocumentVersion.objects.create(document=v1.document, version_number=2, file=v1.file.name,
                                            original_filename='v2.pdf', uploaded_by_id=self.author.pk, status='APPROVED')
        ApprovalStep.objects.create(version=v2, order=1, section='doc_bhp', status='APPROVED',
                                    decided_by=self.quality, decided_at=timezone.now())
        today = timezone.localtime().strftime('%d.%m.%Y')
        self.assertEqual([(e['label'], e['name'], e['date']) for e in approval_footer_entries(v2)], [
            ('Opracowanie', 'Jan Kowalski', today),
            ('EHS', 'Łucja Żółć', today),
            ('Quality (v1)', 'Łucja Żółć', '02.03.2026'),
        ])

    def test_approval_before_pdf_ready_adds_footer_on_callback(self):
        version, _ = self.create()
        post = self.approve(version)
        post.assert_not_called()  # PDF jeszcze się konwertuje
        self.assertEqual(version.status, 'APPROVED')

        post = mock.Mock(return_value=httpx.Response(200, content=b'%PDF-1.4 ze stopka'))
        with mock.patch('doc.conversion.httpx.post', post), self.captureOnCommitCallbacks(execute=True):
            self.callback(version, pdf=SimpleUploadedFile('document.pdf', b'%PDF-1.4 bez stopki'))
        version.refresh_from_db()
        self.assertEqual(post.call_args.args[0], 'http://converter/footer')
        self.assertIsNotNone(version.approvals_stamped_at)

    def test_footer_failure_keeps_old_pdf_and_command_retries(self):
        version, _ = self.create()
        self.callback(version, pdf=SimpleUploadedFile('document.pdf', b'%PDF-1.4 bez stopki'))
        self.approve(version, footer_response=httpx.Response(503, json={'detail': 'niedostępny'}))
        self.assertIsNone(version.approvals_stamped_at)
        with version.pdf_file.open('rb') as handle:
            self.assertEqual(handle.read(), b'%PDF-1.4 bez stopki')  # operator dalej widzi stary PDF

        post = mock.Mock(return_value=httpx.Response(200, content=b'%PDF-1.4 ze stopka'))
        with mock.patch('doc.conversion.httpx.post', post), self.captureOnCommitCallbacks(execute=True):
            call_command('stamp_approval_footers', stdout=io.StringIO())
        version.refresh_from_db()
        self.assertIsNotNone(version.approvals_stamped_at)
        post.assert_called_once()

    def test_no_footer_when_author_unchecked_it(self):
        """„Nie wprowadzaj ścieżki akceptacji na dole pliku” – PDF zostaje bez stopki, także przy poleceniu."""
        version, _ = self.create(add_approval_footer='false', change_description='Komentarz dla akceptujących')
        self.assertFalse(version.add_approval_footer)
        self.assertEqual(version.change_description, 'Komentarz dla akceptujących')
        self.callback(version, pdf=SimpleUploadedFile('document.pdf', b'%PDF-1.4 bez stopki'))
        post = self.approve(version)
        post.assert_not_called()
        self.assertEqual(version.status, 'APPROVED')
        self.assertIsNone(version.approvals_stamped_at)
        with mock.patch('doc.conversion.httpx.post', post):
            call_command('stamp_approval_footers', stdout=io.StringIO())
        post.assert_not_called()

    def test_no_footer_for_versions_without_approval_steps(self):
        """Wersje z importu ze starej bazy (bez kroków akceptacji) zostają bez stopki."""
        version, _ = self.create()
        self.callback(version, pdf=SimpleUploadedFile('document.pdf', b'%PDF-1.4'))
        version.approval_steps.all().delete()
        DocumentVersion.objects.filter(pk=version.pk).update(status='APPROVED')
        post = mock.Mock()
        with mock.patch('doc.conversion.httpx.post', post):
            call_command('stamp_approval_footers', stdout=io.StringIO())
        post.assert_not_called()


class DocStampTests(APITestCase):
    """Treść kodu DataMatrix i publiczne sprawdzanie aktualności wydruku."""

    def setUp(self):
        self.author = make_user('author', 'doc_author')
        family = Family.objects.create(name='Łączenie | płyt')
        operation = Operation.objects.create(family=family, name='Zgrzewanie żółte')
        self.phase = Phase.objects.create(operation=operation, name='190')
        self.document = Document.objects.create(
            title='Instrukcja', phase=self.phase, created_by=self.author,
            factory=Factory.objects.create(name='Z1'), department=Department.objects.create(name='D1'),
        )

    def version(self, number, status):
        return DocumentVersion.objects.create(
            document=self.document, version_number=number, file=SimpleUploadedFile('a.xlsx', b'x'),
            original_filename='a.xlsx', uploaded_by=self.author, status=status,
        )

    def verify(self, code):
        return self.client.get('/api/doc/verify/', {'code': code})

    def test_payload_is_ascii_without_separator(self):
        from .conversion import stamp_payload
        text, label = stamp_payload(self.version(2, 'PENDING'))
        number = self.document.number
        self.assertEqual(text, f'BGSDOC|{number}|2|Laczenie / plyt|Zgrzewanie zolte|190')
        self.assertTrue(text.isascii())
        self.assertEqual(label, f'{number} v2')

    def test_parse_accepts_scanned_and_typed_codes(self):
        from .conversion import parse_stamp
        self.assertEqual(parse_stamp('BGSDOC|INS-0006|2|A|B|C'), (6, 2))
        self.assertEqual(parse_stamp('ins-0006 v12'), (6, 12))
        self.assertEqual(parse_stamp('INS-6/3'), (6, 3))
        self.assertIsNone(parse_stamp('cokolwiek'))

    def test_verify_statuses(self):
        v1 = self.version(1, 'APPROVED')
        number = self.document.number
        body = self.verify(f'BGSDOC|{number}|1|x|y|z').json()
        self.assertEqual(body['status'], 'current')
        self.assertEqual(body['current']['file_url'], f'/api/doc/operator/versions/{v1.id}/file/')
        self.assertEqual(body['document']['family'], 'Łączenie | płyt')

        self.version(2, 'PENDING')
        self.assertEqual(self.verify(f'{number} v2').json()['status'], 'pending')
        self.assertEqual(self.verify(f'{number} v1').json()['status'], 'current')

        DocumentVersion.objects.filter(document=self.document, version_number=2).update(status='APPROVED')
        body = self.verify(f'{number} v1').json()
        self.assertEqual(body['status'], 'outdated')
        self.assertEqual(body['current']['version_number'], 2)

        self.version(3, 'REJECTED')
        self.assertEqual(self.verify(f'{number} v3').json()['status'], 'rejected')

    def test_verify_unknown_and_invalid(self):
        self.assertEqual(self.verify('INS-9999 v1').json()['status'], 'unknown')
        self.assertEqual(self.verify(f'{self.document.number} v7').json()['status'], 'unknown')
        self.assertEqual(self.verify('xyz').status_code, 400)

    def test_pending_only_document_exposes_no_file(self):
        self.version(1, 'PENDING')
        body = self.verify(f'{self.document.number} v1').json()
        self.assertEqual(body['status'], 'pending')
        self.assertIsNone(body['current'])



@override_settings(MEDIA_ROOT=TEMP_MEDIA, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend',
                   BGS_APP_URL='http://bgs.test', DEFAULT_FROM_EMAIL='BGS <noreply@bgs.test>')
class DocMailTests(APITestCase):
    """Maile „do akceptacji” – przy tych samych zdarzeniach co powiadomienia ASSIGNED / TO_ASSIGN / TO_DECIDE."""
    setUp_base = DocApiTests.setUp
    upload = DocApiTests.upload
    create_document = DocApiTests.create_document
    decide = DocApiTests.decide

    def setUp(self):
        self.setUp_base()
        for user in (self.author, self.quality, self.quality_member, self.bhp):
            User.objects.filter(pk=user.pk).update(email=f'{user.username}@bgs.test', first_name=user.username.title())
        # Wysyłka w tle – w testach od razu, w tym samym wątku
        patcher = mock.patch('BGS.mailing.start_background', lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_and_commit(self, action):
        with self.captureOnCommitCallbacks(execute=True):
            return action()

    def test_mail_to_assigned_person_when_document_is_sent(self):
        response = self.run_and_commit(self.create_document)
        self.assertEqual(response.status_code, 201, response.content)
        number = response.json()['number']

        self.assertEqual(len(mail.outbox), 1)
        message = mail.outbox[0]
        self.assertEqual(message.bcc, ['quality@bgs.test'])
        self.assertEqual(message.to, [])
        self.assertEqual(message.from_email, 'BGS <noreply@bgs.test>')
        self.assertIn(number, message.subject)
        self.assertIn('czeka na Twoją akceptację (Quality)', message.subject)
        self.assertIn('Kebaby / Nakładanie kebaba / Wydanie dla klienta', message.body)
        self.assertIn('Opis zmiany: Pierwsza wersja', message.body)
        self.assertIn('http://bgs.test/doc/approvals', message.body)

    def test_next_step_mails_section_members_but_not_the_actor(self):
        document = self.run_and_commit(self.create_document).json()
        mail.outbox.clear()
        quality_step = document['versions'][0]['approval_steps'][0]

        # BHP nie ma managera – mail do wszystkich członków sekcji
        self.run_and_commit(lambda: self.decide(self.quality, quality_step['id']))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].bcc, ['bhp@bgs.test'])
        self.assertIn('czeka na akceptację sekcji EHS', mail.outbox[0].subject)

    def test_no_mail_when_version_is_approved_or_rejected(self):
        document = self.run_and_commit(lambda: self.create_document(path=('doc_quality',))).json()
        mail.outbox.clear()
        step = document['versions'][0]['approval_steps'][0]
        self.run_and_commit(lambda: self.decide(self.quality, step['id']))
        self.assertEqual(mail.outbox, [])

    def test_manager_gets_mail_to_assign_when_step_has_no_person(self):
        from .notifications import notify_active_steps
        document = self.run_and_commit(lambda: self.create_document(path=('doc_quality',))).json()
        mail.outbox.clear()
        version = DocumentVersion.objects.get(pk=document['versions'][0]['id'])
        version.approval_steps.update(assigned_to=None)

        self.run_and_commit(lambda: notify_active_steps(version, actor=self.author))
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].bcc, ['quality@bgs.test'])  # manager sekcji Quality
        self.assertIn('wskaż osobę do akceptacji (Quality)', mail.outbox[0].subject)

    def test_user_without_email_is_skipped(self):
        User.objects.filter(pk=self.quality.pk).update(email='')
        self.run_and_commit(self.create_document)
        self.assertEqual(mail.outbox, [])

    @override_settings(EMAIL_BACKEND='django.core.mail.backends.smtp.EmailBackend', EMAIL_HOST='')
    def test_no_mail_when_smtp_not_configured(self):
        with mock.patch('BGS.mailing.EmailMultiAlternatives') as message:
            response = self.run_and_commit(self.create_document)
        self.assertEqual(response.status_code, 201)
        message.assert_not_called()

    def test_smtp_error_does_not_break_request(self):
        with mock.patch('BGS.mailing.EmailMultiAlternatives.send', side_effect=OSError('smtp down')), \
                self.assertLogs('BGS.mailing', level='ERROR'):
            response = self.run_and_commit(self.create_document)
        self.assertEqual(response.status_code, 201)


@override_settings(MEDIA_ROOT=TEMP_MEDIA, EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class DocExternalTests(APITestCase):
    """Firma zewnętrzna: krok w ścieżce z wskazaną osobą; widzi tylko „Do akceptacji”, tylko PDF, bez przekazywania."""
    setUp_base = DocApiTests.setUp
    upload = DocApiTests.upload
    create_document = DocApiTests.create_document
    decide = DocApiTests.decide

    def setUp(self):
        self.setUp_base()
        from .models import ExternalCompany
        self.external = make_user('firma', 'doc_external')
        self.other_external = make_user('firma2', 'doc_external')
        ExternalCompany.objects.create(name='Firma', user=self.external)
        ExternalCompany.objects.create(name='Firma 2', user=self.other_external)
        User.objects.filter(pk=self.external.pk).update(email='firma@zewn.test')
        User.objects.filter(pk=self.author.pk).update(first_name='Jan', last_name='Kowalski')
        patcher = mock.patch('BGS.mailing.start_background', lambda target, *args: target(*args))
        patcher.start()
        self.addCleanup(patcher.stop)

    def send_to_external(self):
        """Dokument Quality → Firma zewnętrzna; Quality zatwierdza, krok czeka na firmę."""
        response = self.create_document(path=('doc_quality', 'doc_external'),
                                        assignees={'doc_quality': self.quality.id, 'doc_external': self.external.id})
        self.assertEqual(response.status_code, 201, response.content)
        document = response.json()
        steps = document['versions'][0]['approval_steps']
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.decide(self.quality, steps[0]['id']).status_code, 200)
        return document, steps[1]

    def test_external_step_requires_chosen_person(self):
        response = self.create_document(path=('doc_external',), assignees={})
        self.assertEqual(response.status_code, 400)
        self.assertIn('Outsourcing', str(response.json()))

    def test_external_sees_only_own_step_with_minimum_data(self):
        document, step = self.send_to_external()
        self.client.force_authenticate(self.external)
        items = self.client.get('/api/doc/approvals/').json()
        self.assertEqual([item['id'] for item in items], [step['id']])
        item = items[0]
        self.assertEqual(item['document']['family'], 'Kebaby')  # miejsce widoczne
        self.assertIsNone(item['document']['factory'])
        self.assertIsNone(item['document']['department'])
        self.assertIsNone(item['version']['file_url'])
        self.assertIsNone(item['version']['original_filename'])
        self.assertIsNone(item['version']['uploaded_by_name'])
        self.assertEqual(item['version']['pdf_url'], f"/api/doc/versions/{item['version']['id']}/file/")
        self.assertEqual(item['steps'], [])
        self.assertFalse(item['can_reassign'])
        self.assertTrue(item['can_decide'])

        # Inna firma nie widzi cudzego kroku
        self.client.force_authenticate(self.other_external)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])

    def test_external_can_approve(self):
        document, step = self.send_to_external()
        self.assertEqual(self.decide(self.external, step['id']).status_code, 200)
        self.assertEqual(DocumentVersion.objects.get(pk=document['versions'][0]['id']).status, 'APPROVED')

    def test_external_cannot_forward_or_browse(self):
        document, step = self.send_to_external()
        self.client.force_authenticate(self.external)
        response = self.client.post(f"/api/doc/approval-steps/{step['id']}/assign/",
                                    {'user': self.other_external.id}, format='json')
        self.assertEqual(response.status_code, 403)
        for url in ['/api/doc/documents/', f"/api/doc/documents/{document['id']}/", '/api/doc/families/',
                    '/api/doc/section-people/?section=doc_external', '/api/doc/substitutions/',
                    '/api/doc/substitutions/candidates/', '/api/doc/change-types/']:
            self.assertEqual(self.client.get(url).status_code, 403, url)
        self.assertEqual(self.client.get('/api/doc/notifications/').status_code, 200)

    def test_external_gets_only_pdf_of_own_version(self):
        document, step = self.send_to_external()
        version_id = document['versions'][0]['id']
        self.client.force_authenticate(self.external)
        response = self.client.get(f'/api/doc/versions/{version_id}/file/')
        self.assertEqual(response.status_code, 200)
        self.assertIn('.pdf', response.headers['Content-Disposition'])

        # Arkusz bez gotowego PDF – oryginału nie dostanie
        DocumentVersion.objects.filter(pk=version_id).update(original_filename='instrukcja.xlsx')
        self.assertEqual(self.client.get(f'/api/doc/versions/{version_id}/file/').status_code, 404)

        # Cudza wersja (bez jego kroku) – nawet zatwierdzona
        other = self.create_document(path=('doc_quality',)).json()['versions'][0]['id']
        DocumentVersion.objects.filter(pk=other).update(status='APPROVED')
        self.client.force_authenticate(self.external)
        self.assertEqual(self.client.get(f'/api/doc/versions/{other}/file/').status_code, 404)

    def test_mail_to_external_has_no_instruction_data(self):
        document, _ = self.send_to_external()
        external_mail = [m for m in mail.outbox if 'firma@zewn.test' in m.bcc]
        self.assertEqual(len(external_mail), 1)
        message = external_mail[0]
        self.assertEqual(message.subject, 'Instrukcja do akceptacji')
        text = message.subject + message.body
        for secret in ('Kebaby', 'Kowalski', document['number'], document['title'], 'http', 'BGS::DOC'):
            self.assertNotIn(secret, text)
        self.assertEqual(message.bcc, ['firma@zewn.test'])  # osobny mail – nie razem z pracownikami

    def test_outsourcing_cannot_be_given_in_users_panel(self):
        """Konto firmy powstaje tylko w „Firmy zewnętrzne” – w „Użytkownicy i role” roli nie da się nadać."""
        self.client.force_authenticate(self.admin)
        for payload in ({'roles': ['doc_external']}, {'roles': ['doc_external', 'doc_author']},
                        {'sections': ['doc_external']}):
            response = self.client.patch(f'/api/doc/admin/users/{self.ur_only.id}/', payload, format='json')
            self.assertEqual(response.status_code, 400, payload)
        response = self.client.post('/api/doc/admin/users/', {'first_name': 'A', 'last_name': 'B',
                                                              'roles': ['doc_external']}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(User.objects.filter(groups__name='doc_external').exclude(
            pk__in=[self.external.pk, self.other_external.pk]).exists())
        # Konta firm nie ma na liście i nie da się go zmienić
        listed = self.client.get('/api/doc/admin/users/').json()
        self.assertNotIn(self.external.id, [user['id'] for user in listed])
        response = self.client.patch(f'/api/doc/admin/users/{self.external.id}/', {'roles': ['doc_admin']}, format='json')
        self.assertEqual(response.status_code, 404)


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class DocApproverBrowseTests(APITestCase):
    """Akceptujący bez roli dodającego: zakładka „Instrukcje” tylko z tym, co sam zaakceptował; bez dodawania."""
    setUp = DocApiTests.setUp
    upload = DocApiTests.upload
    create_document = DocApiTests.create_document
    add_version = DocApiTests.add_version
    decide = DocApiTests.decide

    def test_approver_lists_only_documents_he_approved(self):
        approved = self.create_document().json()
        self.create_document()  # czeka na Quality – nie zaakceptowany
        self.decide(self.quality, approved['versions'][0]['approval_steps'][0]['id'])

        self.client.force_authenticate(self.quality)
        listed = self.client.get('/api/doc/documents/', {'page': 1}).json()
        self.assertEqual([doc['id'] for doc in listed['results']], [approved['id']])
        # scope=all niczego nie poszerza
        listed = self.client.get('/api/doc/documents/', {'page': 1, 'scope': 'all'}).json()
        self.assertEqual(listed['count'], 1)
        self.assertEqual(self.client.get(f"/api/doc/documents/{approved['id']}/").status_code, 200)

        # BHP jeszcze nie zdecydował – nic nie widzi
        self.client.force_authenticate(self.bhp)
        self.assertEqual(self.client.get('/api/doc/documents/', {'page': 1}).json()['count'], 0)
        self.assertEqual(self.client.get(f"/api/doc/documents/{approved['id']}/").status_code, 404)

    def test_approver_cannot_add(self):
        self.assertEqual(self.create_document(user=self.quality).status_code, 403)
        document = self.create_document().json()
        self.decide(self.quality, document['versions'][0]['approval_steps'][0]['id'])
        self.assertEqual(self.add_version(document['id'], None, user=self.quality).status_code, 403)

    def test_operator_and_external_have_no_list(self):
        external = make_user('firma', 'doc_external')
        for user in (self.operator, external):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get('/api/doc/documents/').status_code, 403)


class DocDictionarySearchTests(APITestCase):
    """Wyszukiwarka w słownikach administratora – także bez wybranego rodzica (np. operacje ze wszystkich rodzin)."""

    def test_search_operations_and_phases_across_parents(self):
        admin = make_user('admin', 'doc_admin')
        first, second = Family.objects.create(name='Aidon'), Family.objects.create(name='Marelli')
        cal_a = Operation.objects.create(family=first, name='Callibration')
        Operation.objects.create(family=second, name='Callibration')
        Operation.objects.create(family=second, name='Montaż')
        Phase.objects.create(operation=cal_a, name='Callibration check')
        self.client.force_authenticate(admin)

        operations = self.client.get('/api/doc/operations/', {'search': 'callib'}).json()
        self.assertEqual(sorted(o['family_name'] for o in operations), ['Aidon', 'Marelli'])
        self.assertEqual(len(self.client.get('/api/doc/operations/', {'search': 'callib', 'family': second.id}).json()), 1)

        phases = self.client.get('/api/doc/phases/', {'search': 'CHECK'}).json()
        self.assertEqual([(p['family_name'], p['operation_name'], p['family']) for p in phases],
                         [('Aidon', 'Callibration', first.id)])
        self.assertEqual(self.client.get('/api/doc/families/', {'search': 'mar'}).json()[0]['name'], 'Marelli')


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class DocPlaceEditTests(APITestCase):
    """Zmiana miejsca instrukcji z listy: rodzina/operacja/faza (także nowe), fabryka, dział – tylko dodający."""
    setUp = DocApiTests.setUp
    upload = DocApiTests.upload
    create_document = DocApiTests.create_document
    decide = DocApiTests.decide

    def test_author_moves_document_to_other_place(self):
        document = self.create_document().json()
        other_phase = Phase.objects.create(operation=Operation.objects.create(
            family=Family.objects.create(name='Marelli'), name='Calibration'), name='90')
        factory2, department2 = Factory.objects.create(name='Zakład 2'), Department.objects.create(name='SMT')
        self.client.force_authenticate(make_user('author2', 'doc_author'))  # każdy dodający
        response = self.client.patch(f"/api/doc/documents/{document['id']}/place/",
                                     {'phase': other_phase.id, 'factory': factory2.id, 'department': department2.id},
                                     format='json')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual((data['family']['name'], data['operation']['name'], data['phase']['name']),
                         ('Marelli', 'Calibration', '90'))
        self.assertEqual((data['factory'], data['department_id']), ('Zakład 2', department2.id))

    def test_new_names_create_place_and_validation(self):
        document = self.create_document().json()
        family = Family.objects.get(name='Kebaby')
        self.client.force_authenticate(self.author)
        url = f"/api/doc/documents/{document['id']}/place/"
        response = self.client.patch(url, {'family': family.id, 'operation_name': 'Nowa operacja', 'phase_name': '10',
                                           'factory': self.factory.id, 'department': self.department.id}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertTrue(Phase.objects.filter(name='10', operation__name='Nowa operacja', operation__family=family).exists())
        self.assertEqual(self.client.patch(url, {'family': family.id, 'factory': self.factory.id,
                                                 'department': self.department.id}, format='json').status_code, 400)

    def test_approver_cannot_move(self):
        document = self.create_document().json()
        self.decide(self.quality, document['versions'][0]['approval_steps'][0]['id'])
        self.client.force_authenticate(self.quality)
        response = self.client.patch(f"/api/doc/documents/{document['id']}/place/",
                                     {'phase': self.phase.id, 'factory': self.factory.id,
                                      'department': self.department.id}, format='json')
        self.assertEqual(response.status_code, 403)
