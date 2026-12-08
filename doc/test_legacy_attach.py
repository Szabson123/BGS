import os
import tempfile
from io import StringIO
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase, override_settings

from doc.management.commands.attach_legacy_files import fold
from doc.models import Department, Document, DocumentVersion, Factory, Family, Operation, Phase

User = get_user_model()
Status = DocumentVersion.ConversionStatus


def fake_converter(version_id, job_id):
    """Zamiast HTTP do konwertera: od razu „callback” z gotowym PDF (albo błędem dla pliku *zly*)."""
    version = DocumentVersion.objects.get(pk=version_id)
    if 'zly' in version.original_filename:
        DocumentVersion.objects.filter(pk=version_id).update(conversion_status=Status.FAILED, conversion_error='x')
        return
    version.pdf_file.name = f'doc/documents/{version.document_id}/v1/pdf/out.pdf'
    version.conversion_status = Status.DONE
    version.save()


@override_settings(DOC_CONVERTER_URL='http://converter')
class AttachLegacyFilesTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.media = os.path.join(self.tmp, 'media')
        self.source = os.path.join(self.tmp, 'xlsx')
        os.makedirs(os.path.join(self.source, 'sub'))
        user = User.objects.create(username='author')
        phase = Phase.objects.create(operation=Operation.objects.create(
            family=Family.objects.create(name='F'), name='O'), name='P')
        common = dict(phase=phase, factory=Factory.objects.create(name='U62'),
                      department=Department.objects.create(name='FA1'), created_by=user)
        self.doc_a = Document.objects.create(title='A', legacy_id=1, legacy_path='IO_110_S8_5_Operatorów.pdf', **common)
        self.doc_b = Document.objects.create(title='B', legacy_id=2, legacy_path='WERYFIKACJA WZORCOW_02.pdf', **common)
        self.doc_c = Document.objects.create(title='C', legacy_id=3, legacy_path='BRAK_PLIKU_1.pdf', **common)
        self.doc_d = Document.objects.create(title='D', legacy_id=4, legacy_path='zly_plik_1.pdf', **common)
        Document.objects.filter(pk=self.doc_a.pk).update(created_at='2023-05-04T10:00:00Z')
        for name in ('IO_110_S8_5_Operatorow.xlsx',            # bez polskich znaków na dysku
                     'IO_110_S8_5_Operatorow.pdf',             # PDF w folderze xlsx – ignorowany
                     os.path.join('sub', 'WERYFIKACJA  WZORCÓW_02.xls'),
                     os.path.join('sub', 'WERYFIKACJA WZORCÓW_02.xlsx'),  # .xlsx ma pierwszeństwo przed .xls
                     'zly_plik_1.xlsx',
                     'stara_wersja_1.xlsx'):                   # nie pasuje do niczego
            with open(os.path.join(self.source, name), 'wb') as f:
                f.write(b'xlsx')

    def run_cmd(self, **options):
        out = StringIO()
        with override_settings(MEDIA_ROOT=self.media), \
                mock.patch('doc.conversion.send_to_converter', side_effect=fake_converter), \
                mock.patch('doc.management.commands.attach_legacy_files.time.sleep'):
            call_command('attach_legacy_files', source=self.source, stdout=out, **options)
        return out.getvalue()

    def test_fold(self):
        self.assertEqual(fold('WERYFIKACJA  WZORCÓW Łódź'), fold('weryfikacja wzorcow lodz'))

    def test_attach_and_convert(self):
        out = self.run_cmd()

        version = self.doc_a.versions.get()
        self.assertEqual(version.version_number, 1)
        self.assertEqual(version.status, DocumentVersion.Status.APPROVED)
        self.assertEqual(version.original_filename, 'IO_110_S8_5_Operatorow.xlsx')
        self.assertTrue(version.file.name.startswith(f'doc/documents/{self.doc_a.pk}/v1/'))
        self.assertTrue(os.path.exists(os.path.join(self.media, *version.file.name.split('/'))))
        self.assertEqual(version.uploaded_by, self.doc_a.created_by)
        self.assertEqual(version.created_at.isoformat(), '2023-05-04T10:00:00+00:00')
        self.assertEqual(version.conversion_status, Status.DONE)
        self.assertEqual(version.approval_steps.count(), 0)

        self.assertEqual(self.doc_b.versions.get().original_filename, 'WERYFIKACJA WZORCÓW_02.xlsx')
        self.assertFalse(self.doc_c.versions.exists())
        self.assertIn('brak pliku: ' + self.doc_c.number, out)
        self.assertEqual(self.doc_d.versions.get().conversion_status, Status.FAILED)
        self.assertIn('gotowe 2, błędy 1', out)

        # ponownie: nic nowego do podpięcia, błędna konwersja wysłana jeszcze raz
        with mock.patch('doc.management.commands.attach_legacy_files.Command.send') as send:
            with override_settings(MEDIA_ROOT=self.media):
                call_command('attach_legacy_files', source=self.source, no_convert=True, stdout=StringIO())
            send.assert_not_called()
        self.assertEqual(DocumentVersion.objects.count(), 3)

    def test_dry_run_and_export(self):
        self.run_cmd(dry_run=True)
        self.assertEqual(DocumentVersion.objects.count(), 0)

        target = os.path.join(self.tmp, 'needed')
        self.run_cmd(export_dir=target)
        self.assertEqual(sorted(os.listdir(target)),
                         ['IO_110_S8_5_Operatorow.xlsx', 'WERYFIKACJA WZORCÓW_02.xlsx', 'zly_plik_1.xlsx'])
        self.assertEqual(DocumentVersion.objects.count(), 0)
