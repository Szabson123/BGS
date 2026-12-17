import shutil

from django.contrib.admin.sites import AdminSite
from django.test import RequestFactory, override_settings
from rest_framework.test import APITestCase

from . import tests as base
from .admin import DocumentAdmin, DocumentVersionAdmin
from .models import ChangeType, Document, DocumentVersion

TEMP_MEDIA, make_user = base.TEMP_MEDIA, base.make_user
CONFIRM = 'TAK JESTEM ŚWIADOMY'


@override_settings(MEDIA_ROOT=TEMP_MEDIA)
class DocDeletionTests(APITestCase):
    """Usuwanie instrukcji / wersji przez dodających – znika z widoku, zostaje kopia dla superużytkownika."""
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

    def delete(self, document_id, version_id=None, confirm=CONFIRM, user=None):
        self.client.force_authenticate(user or self.author)
        data = {'confirm': confirm}
        if version_id is not None:
            data['version'] = version_id
        return self.client.post(f'/api/doc/documents/{document_id}/delete/', data, format='json')

    def approved_document_with_two_versions(self):
        document = self.create_document().json()
        self.approve_all(document['versions'][0])
        small = ChangeType.objects.create(name='Mała', sections=['doc_quality'])
        v2 = self.add_version(document['id'], small, assignees={'doc_quality': self.quality.id}).json()['versions'][0]
        return document, document['versions'][0], v2

    def test_requires_exact_confirmation_phrase(self):
        document = self.create_document().json()
        for wrong in ('', 'tak jestem świadomy', 'TAK'):
            self.assertEqual(self.delete(document['id'], confirm=wrong).status_code, 400)
        self.assertTrue(Document.objects.filter(pk=document['id']).exists())
        self.assertEqual(self.delete(document['id'], confirm='  TAK  JESTEM ŚWIADOMY ').status_code, 200)

    def test_only_adding_roles_can_delete(self):
        document = self.create_document().json()
        self.assertTrue(self.client.get(f"/api/doc/documents/{document['id']}/").json()['can_delete'])
        for user in (self.quality, self.operator):
            self.assertIn(self.delete(document['id'], user=user).status_code, (403, 404))
        self.assertTrue(Document.objects.filter(pk=document['id']).exists())

    def test_delete_whole_document_hides_it_everywhere_but_keeps_backup(self):
        document, v1, v2 = self.approved_document_with_two_versions()
        self.client.force_authenticate(self.quality)
        self.assertEqual(len(self.client.get('/api/doc/approvals/').json()), 1)  # v2 czeka na Quality

        self.assertEqual(self.delete(document['id']).json(), {'deleted': 'document'})

        self.client.force_authenticate(self.author)
        self.assertEqual(self.client.get(f"/api/doc/documents/{document['id']}/").status_code, 404)
        self.assertNotIn(document['id'], [d['id'] for d in self.client.get('/api/doc/documents/?scope=all').json()])
        self.client.force_authenticate(self.quality)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])
        self.assertEqual(self.client.get('/api/doc/notifications/').json()['unread_count'], 0)
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(f'/api/doc/operator/documents/?phase={self.phase.id}').json(), [])
        self.assertEqual(self.client.get(f"/api/doc/operator/versions/{v1['id']}/file/").status_code, 404)

        # Kopia: wszystko w bazie z jednym znacznikiem czasu
        backup = Document.all_objects.get(pk=document['id'])
        self.assertEqual(backup.deleted_by, self.author)
        versions = DocumentVersion.all_objects.filter(document=backup)
        self.assertEqual({v.deleted_at for v in versions}, {backup.deleted_at})

    def test_delete_single_version_keeps_the_rest(self):
        document, v1, v2 = self.approved_document_with_two_versions()
        response = self.delete(document['id'], v2['id'])
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([v['id'] for v in response.json()['versions']], [v1['id']])

        self.client.force_authenticate(self.quality)
        self.assertEqual(self.client.get('/api/doc/approvals/').json(), [])
        self.client.force_authenticate(None)
        docs = self.client.get(f'/api/doc/operator/documents/?phase={self.phase.id}').json()
        self.assertEqual(docs[0]['current_version']['id'], v1['id'])

        # Usunięta oczekująca wersja nie blokuje nowej – i numer się nie powtarza
        small = ChangeType.objects.get(name='Mała')
        v3 = self.add_version(document['id'], small, assignees={'doc_quality': self.quality.id}).json()['versions'][0]
        self.assertEqual(v3['version_number'], 3)

    def test_last_version_needs_whole_document_delete(self):
        document = self.create_document().json()
        response = self.delete(document['id'], document['versions'][0]['id'])
        self.assertEqual(response.status_code, 400)
        self.assertTrue(DocumentVersion.objects.filter(pk=document['versions'][0]['id']).exists())

    def test_deleting_approved_version_makes_operator_fall_back(self):
        document, v1, v2 = self.approved_document_with_two_versions()
        self.approve_all(v2)
        self.client.force_authenticate(None)
        docs = self.client.get(f'/api/doc/operator/documents/?phase={self.phase.id}').json()
        self.assertEqual(docs[0]['current_version']['id'], v2['id'])
        self.delete(document['id'], v2['id'])
        self.client.force_authenticate(None)
        docs = self.client.get(f'/api/doc/operator/documents/?phase={self.phase.id}').json()
        self.assertEqual(docs[0]['current_version']['id'], v1['id'])

    def test_restore_only_by_superuser_in_admin(self):
        document, v1, v2 = self.approved_document_with_two_versions()
        self.delete(document['id'], v2['id'])  # wcześniej osobno usunięta v2
        self.delete(document['id'])

        site = AdminSite()
        doc_admin = DocumentAdmin(Document, site)
        request = RequestFactory().get('/admin/')
        request.user = self.admin  # administrator DOC, nie superużytkownik
        request.user.is_staff = True
        self.assertNotIn('restore_deleted', doc_admin.get_actions(request))

        superuser = make_user('root')
        superuser.is_superuser = superuser.is_staff = True
        superuser.save()
        request.user = superuser
        request._messages = type('M', (), {'add': lambda *a, **k: None})()
        self.assertIn('restore_deleted', doc_admin.get_actions(request))
        self.assertIn(document['id'], doc_admin.get_queryset(request).values_list('pk', flat=True))

        doc_admin.restore_deleted(request, Document.all_objects.filter(pk=document['id']))
        self.assertTrue(Document.objects.filter(pk=document['id']).exists())
        # Wraca razem z wersjami usuniętymi w tej samej chwili; osobno usunięta v2 zostaje w kopii
        self.assertEqual(list(DocumentVersion.objects.filter(document_id=document['id']).values_list('pk', flat=True)),
                         [v1['id']])

        DocumentVersionAdmin(DocumentVersion, site).restore_deleted(
            request, DocumentVersion.all_objects.filter(pk=v2['id']))
        self.assertEqual(DocumentVersion.objects.filter(document_id=document['id']).count(), 2)
