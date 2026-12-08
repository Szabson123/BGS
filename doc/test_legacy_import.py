import csv
import json
import os
import tempfile
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import CommandError, call_command
from django.test import TestCase, override_settings

from doc.models import Department, Document, Factory, Family, Operation, Phase

User = get_user_model()

PATH_V5 = r'\\srv\docs\Pompy\Instrukcja montażu_5.xlsx'
PATH_V6 = r'\\srv\docs\Pompy\Instrukcja montażu_6.xlsx'
PATH_PDF = r'\\srv\docs\Pompy\Kontrola\Kontrola końcowa.pdf'

ROWS = [
    # dwie wersje tego samego dokumentu – zostaje _6
    {'ID': 1, 'Product_Family': 'Pompy ', 'Product_Name': 'Montaż  A', 'Phase': 'F1', 'UserAdded': 'mcedro',
     'Date_add': '2020-01-01T08:00:00', 'UserModify': None, 'Date_Modify': None,
     'Path': PATH_V5, 'Plant': 'Zakład 1', 'Department': 'Produkcja'},
    {'ID': 2, 'Product_Family': 'pompy', 'Product_Name': 'Montaż A', 'Phase': ' F1', 'UserAdded': 'DOM\\MCedro',
     'Date_add': '2020-01-01T08:00:00', 'UserModify': 'akowal', 'Date_Modify': '2023-05-04T10:22:33.120',
     'Path': PATH_V6, 'Plant': 'Zakład 1', 'Department': 'Produkcja'},
    # bez sufiksu, puste słowniki -> Nieprzypisane, niezmapowany user -> fallback
    {'ID': 3, 'Product_Family': 'Pompy', 'Product_Name': 'Montaż A', 'Phase': None, 'UserAdded': 'nieznany',
     'Date_add': '2021-02-02T09:00:00', 'UserModify': None, 'Date_Modify': None,
     'Path': PATH_PDF, 'Plant': None, 'Department': None},
    # bez ścieżki – pomijany
    {'ID': 4, 'Product_Family': 'Pompy', 'Product_Name': 'X', 'Phase': 'F1', 'UserAdded': 'mcedro',
     'Date_add': None, 'UserModify': None, 'Date_Modify': None, 'Path': '  ', 'Plant': None, 'Department': None},
]

USERS_CSV = 'login;first_name;last_name;email\nmcedro;Marek;Cedro;marek@example.com\nakowal;Anna;Kowalska;anna@example.com\n'


class LegacyImportTests(TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.media = os.path.join(self.tmp, 'media')
        self.docs = os.path.join(self.tmp, 'documentation.json')
        self.users = os.path.join(self.tmp, 'users.csv')
        self.manifest = os.path.join(self.tmp, 'manifest.csv')
        text = json.dumps(ROWS, ensure_ascii=False)
        # jak z sqlcmd: JSON pocięty na wiersze
        with open(self.docs, 'w', encoding='utf-8') as f:
            f.write('\n'.join(text[i:i + 50] for i in range(0, len(text), 50)))
        with open(self.users, 'w', encoding='utf-8') as f:
            f.write(USERS_CSV)
        self.admin = User.objects.create(username='admin')

    def run_import(self, **extra):
        out = StringIO()
        with override_settings(MEDIA_ROOT=self.media):
            call_command('import_legacy_docs', documents=self.docs, users=self.users, manifest=self.manifest,
                         stdout=out, **extra)
        return out.getvalue()

    def test_import(self):
        self.run_import(fallback_user='admin')

        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(Family.objects.get().name, 'Pompy')
        self.assertEqual(Operation.objects.get().name, 'Montaż A')
        self.assertEqual(sorted(Phase.objects.values_list('name', flat=True)), ['F1', 'Nieprzypisane'])
        self.assertEqual(sorted(Factory.objects.values_list('name', flat=True)), ['Nieprzypisane', 'Zakład 1'])
        self.assertEqual(Department.objects.count(), 2)

        doc = Document.objects.get(title='Instrukcja montażu')
        self.assertFalse(doc.versions.exists())  # pliki dochodzą później, po przerobieniu na PDF
        self.assertEqual(doc.legacy_id, 2)
        self.assertEqual(doc.legacy_path, PATH_V6)
        self.assertEqual(doc.created_by.email, 'marek@example.com')
        self.assertEqual(doc.created_at.isoformat(), '2023-05-04T08:22:33.120000+00:00')  # Date_Modify, czas PL
        self.assertFalse(os.path.exists(self.media))  # żadnych katalogów na pliki

        new_user = User.objects.get(email='marek@example.com')
        self.assertEqual(new_user.username, 'madro')
        self.assertFalse(new_user.is_active)
        self.assertFalse(new_user.has_usable_password())
        self.assertFalse(User.objects.filter(email='anna@example.com').exists())  # UserModify nie tworzy kont

        other = Document.objects.get(title='Kontrola końcowa')
        self.assertEqual(other.created_by, self.admin)
        self.assertEqual(other.phase.name, 'Nieprzypisane')

        with open(self.manifest, encoding='utf-8-sig') as f:
            manifest = list(csv.DictReader(f, delimiter=';'))
        self.assertEqual([m['sciezka'] for m in manifest], [PATH_V6, PATH_PDF])
        self.assertEqual(manifest[0]['numer'], doc.number)
        self.assertEqual(manifest[0]['status'], 'nowy')

        # drugie uruchomienie nic nie duplikuje
        self.run_import(fallback_user='admin')
        self.assertEqual(Document.objects.count(), 2)
        self.assertEqual(User.objects.filter(email='marek@example.com').count(), 1)

    def test_version_suffixes(self):
        from doc.management.commands.import_legacy_docs import split_filename
        self.assertEqual(split_filename('IO_180A_CERT_Type1_00.pdf')[1:], ('IO_180A_CERT_Type1', 0))
        self.assertEqual(split_filename('62Q_PRO_IPC_Nexy-M_v5.pdf')[1:], ('62Q_PRO_IPC_Nexy-M', 5))
        self.assertEqual(split_filename('62Q_PRO_FPC_MM_M10-11 v32.pdf')[1:], ('62Q_PRO_FPC_MM_M10-11', 32))
        self.assertEqual(split_filename('IO_90_HORNET 592_1 - (LINIA A6).pdf')[1:], ('IO_90_HORNET 592_1 - (LINIA A6)', 0))
        self.assertEqual(split_filename('62Q_PRO_IPC_Nexy_MAIN.pdf')[1:], ('62Q_PRO_IPC_Nexy_MAIN', 0))

    def test_repair_lost_polish_chars(self):
        from doc.management.commands.import_legacy_docs import repair
        self.assertEqual(repair('MONTA? ?RUBKI'), 'MONTAŻ ŚRUBKI')
        self.assertEqual(repair('USZCZELK?_MONTA?'), 'USZCZELKĘ_MONTAŻ')
        self.assertEqual(repair('180I_WKR?TAK AUTOMATYCZNY'), '180I_WKRĘTAK AUTOMATYCZNY')
        self.assertEqual(repair('IO_180i_ASSY_ITALGAS_wkr?tak_manualny_4.pdf'),
                         'IO_180i_ASSY_ITALGAS_wkrętak_manualny_4.pdf')
        self.assertEqual(repair('NIEZNANE? SŁOWO'), 'NIEZNANE? SŁOWO')

    def test_dry_run_saves_nothing(self):
        out = self.run_import(dry_run=True)
        self.assertIn('DRY RUN', out)
        self.assertIn('nieznany', out)
        self.assertEqual(Document.objects.count(), 0)
        self.assertEqual(User.objects.count(), 1)
        self.assertFalse(os.path.exists(self.manifest))

    def test_missing_users_without_fallback_fails(self):
        with self.assertRaises(CommandError):
            self.run_import()
        self.assertEqual(Document.objects.count(), 0)
