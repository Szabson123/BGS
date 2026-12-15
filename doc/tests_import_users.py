"""Komenda import_doc_users: konta DOC z JSON-a {sekcja: [emaile]} i maile z danymi do logowania."""
import io
import json
from unittest import mock

from django.core import mail
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from .roles import user_doc_groups
from .tests import User, make_user


def run(data, *args):
    out = io.StringIO()
    raw = data if isinstance(data, str) else json.dumps(data)
    call_command('import_doc_users', raw, *args, stdout=out)
    return out.getvalue()


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend', BGS_APP_URL='http://bgs.test')
class ImportDocUsersTests(TestCase):

    def test_preview_changes_nothing(self):
        output = run({'EHS': ['jan.kowalski@firma.pl']})
        self.assertIn('PODGLĄD', output)
        self.assertIn('jaski', output)  # login z podglądu
        self.assertFalse(User.objects.filter(email='jan.kowalski@firma.pl').exists())
        self.assertEqual(mail.outbox, [])

    def test_creates_inactive_account_with_sections_and_sends_login(self):
        run({'EHS': ['Jan.Kowalski@firma.pl'], 'QUALITY': ['jan.kowalski@firma.pl'],
             'ENGINEERING / TESTING / LL': ['anna.nowak-kowalska@firma.pl']}, '--apply')

        jan = User.objects.get(email='jan.kowalski@firma.pl')
        self.assertEqual((jan.first_name, jan.last_name, jan.username), ('Jan', 'Kowalski', 'jaski'))
        self.assertFalse(jan.is_active)
        self.assertTrue(jan.is_in_change_password)
        self.assertEqual(jan.main_page, 'DOC')
        self.assertEqual(user_doc_groups(jan), {'doc_bhp', 'doc_quality'})
        anna = User.objects.get(email='anna.nowak-kowalska@firma.pl')
        self.assertEqual(anna.last_name, 'Nowak-Kowalska')

        self.assertEqual(len(mail.outbox), 2)  # jeden mail na osobę, mimo dwóch sekcji
        message = next(m for m in mail.outbox if m.to == ['jan.kowalski@firma.pl'])
        self.assertEqual(message.cc, ['Szymon.Zaba@bitron.com'])  # domyślne DW
        self.assertIn('piszcie do: Szymon Żaba, 751.', message.body)
        self.assertIn('Login jest generowany automatycznie', message.body)
        self.assertIn('nowej aplikacji do akceptacji instrukcji stanowiskowych', message.body)
        self.assertIn('udzieli Marta Cedro', message.body)
        self.assertIn('Login: jaski', message.body)
        self.assertIn('Nowy użytkownik', message.body)
        self.assertIn('EHS, Quality', message.body)
        self.assertIn('http://10.140.113.13/login', message.body)
        self.assertIn('Jak korzystać z BGS::DOC', message.body)
        self.assertNotIn('Przechodzenie między modułami', message.body)  # nowe konto bez UR
        self.assertNotIn('W realizacji', message.body)  # nie produkcja

    def test_existing_ur_account_found_by_name_without_polish_letters(self):
        worker = make_user('luzab', 'ur_production')
        User.objects.filter(pk=worker.pk).update(first_name='Łukasz', last_name='Żaba', is_in_change_password=False)

        run({'PRODUCTION': ['lukasz.zaba@firma.pl']}, '--apply')

        worker.refresh_from_db()
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(worker.email, 'lukasz.zaba@firma.pl')  # pusty email uzupełniony
        # zwykły pracownik produkcji z listy PRODUCTION – Operator produkcji (bez akceptacji)
        self.assertEqual(set(worker.groups.values_list('name', flat=True)), {'ur_production', 'doc_production_operator'})
        self.assertTrue(worker.is_active)  # hasło i aktywność bez zmian
        [message] = mail.outbox
        self.assertIn('hasło bez zmian', message.body)
        self.assertIn('login można bez problemu zmienić', message.body)
        self.assertIn('Login: luzab', message.body)
        self.assertIn('Kliknij logo w lewym górnym rogu', message.body)
        self.assertIn('W realizacji', message.body)
        self.assertIn('Aktualne departamenty', message.body)
        self.assertIn('To nie jest ścieżka akceptacji', message.body)

    def test_second_run_does_not_duplicate_or_mail_again(self):
        run({'EHS': ['jan.kowalski@firma.pl']}, '--apply')
        output = run({'EHS': ['jan.kowalski@firma.pl']}, '--apply')
        self.assertIn('bez zmian', output)
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(len(mail.outbox), 1)
        run({'EHS': ['jan.kowalski@firma.pl']}, '--apply', '--resend')
        self.assertEqual(len(mail.outbox), 2)

    def test_existing_account_gets_new_section_added(self):
        run({'EHS': ['jan.kowalski@firma.pl']}, '--apply')
        run({'QUALITY': ['jan.kowalski@firma.pl']}, '--apply')
        self.assertEqual(user_doc_groups(User.objects.get()), {'doc_bhp', 'doc_quality'})

    def test_external_account_is_reported_and_others_continue(self):
        external = make_user('firma', 'doc_external')
        User.objects.filter(pk=external.pk).update(email='jan.kowalski@firma.pl')
        output = run({'EHS': ['jan.kowalski@firma.pl', 'anna.nowak@firma.pl']}, '--apply')
        self.assertIn('błąd', output)
        self.assertEqual(user_doc_groups(User.objects.get(pk=external.pk)), {'doc_external'})
        self.assertTrue(User.objects.filter(email='anna.nowak@firma.pl').exists())

    def test_ambiguous_name_is_skipped(self):
        for username in ('jkow1', 'jkow2'):
            user = make_user(username)
            User.objects.filter(pk=user.pk).update(first_name='Jan', last_name='Kowalski')
        output = run({'EHS': ['jan.kowalski@firma.pl']}, '--apply')
        self.assertIn('kilka kont', output)
        self.assertEqual(User.objects.count(), 2)
        self.assertEqual(mail.outbox, [])

    def test_no_mail_option(self):
        run({'EHS': ['jan.kowalski@firma.pl']}, '--apply', '--no-mail')
        self.assertTrue(User.objects.filter(email='jan.kowalski@firma.pl').exists())
        self.assertEqual(mail.outbox, [])

    def test_mail_error_keeps_account(self):
        with mock.patch('doc.management.commands.import_doc_users.EmailMultiAlternatives.send',
                        side_effect=OSError('smtp down')):
            output = run({'EHS': ['jan.kowalski@firma.pl']}, '--apply')
        self.assertIn('BŁĄD: smtp down', output)
        self.assertTrue(User.objects.filter(email='jan.kowalski@firma.pl').exists())

    def test_invalid_input_stops_before_any_change(self):
        for data in ({'HR': ['jan.kowalski@firma.pl']}, {'EHS': ['zly-adres']}, {'EHS': ['jan@firma.pl']}, 'nie json'):
            with self.assertRaises(CommandError):
                run(data, '--apply')
        self.assertFalse(User.objects.exists())


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ImportDocUsersTestModeTests(TestCase):
    """--test-to: nic nie jest zapisywane, maile wszystkich osób idą tylko na adres testowy."""

    def setUp(self):
        worker = make_user('luzab', 'ur_production')
        User.objects.filter(pk=worker.pk).update(first_name='Łukasz', last_name='Żaba', is_in_change_password=False,
                                                 email='lukasz.zaba@firma.pl')
        self.data = {'EHS': ['jan.kowalski@firma.pl', 'anna.nowak@firma.pl'], 'PRODUCTION': ['lukasz.zaba@firma.pl']}

    def test_all_mails_go_only_to_test_address_and_nothing_is_saved(self):
        output = run(self.data, '--test-to', 'Tester@Firma.pl')
        self.assertIn('TEST – nic nie zapisano', output)
        self.assertEqual(len(mail.outbox), 3)
        self.assertEqual({tuple(m.to) for m in mail.outbox}, {('tester@firma.pl',)})
        self.assertTrue(all(not m.bcc and not m.cc for m in mail.outbox))
        subjects = sorted(m.subject for m in mail.outbox)
        self.assertTrue(subjects[0].startswith('[TEST → anna.nowak@firma.pl] BGS::DOC - Twoje konto'))
        self.assertIn('Login: jaski', next(m.body for m in mail.outbox if 'jan.kowalski' in m.subject))
        # Nic nie zapisane: nowych kont nie ma, istniejące bez grup DOC
        self.assertEqual(User.objects.count(), 1)
        self.assertEqual(user_doc_groups(User.objects.get()), set())

    def test_limit_picks_one_mail_of_each_kind_first(self):
        run(self.data, '--test-to', 'tester@firma.pl', '--test-limit', '2')
        self.assertEqual(len(mail.outbox), 2)
        kinds = {'Twoje konto' in m.subject for m in mail.outbox}
        self.assertEqual(kinds, {True, False})  # nowe konto i istniejące, a nie dwa nowe

    def test_includes_people_who_already_have_groups(self):
        run({'EHS': ['jan.kowalski@firma.pl']}, '--apply', '--no-mail')
        run({'EHS': ['jan.kowalski@firma.pl']}, '--test-to', 'tester@firma.pl')
        self.assertEqual(len(mail.outbox), 1)

    def test_test_mode_cannot_be_combined_with_apply(self):
        with self.assertRaises(CommandError):
            run(self.data, '--test-to', 'tester@firma.pl', '--apply')
        with self.assertRaises(CommandError):
            run(self.data, '--test-limit', '2')
        with self.assertRaises(CommandError):
            run(self.data, '--test-to', 'zly-adres')
        self.assertEqual(mail.outbox, [])


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ImportDocUsersCcTests(TestCase):
    def test_other_cc_and_no_cc(self):
        run({'EHS': ['jan.kowalski@firma.pl']}, '--apply', '--cc', 'kierownik@firma.pl')
        self.assertEqual(mail.outbox[0].cc, ['kierownik@firma.pl'])
        run({'EHS': ['jan.kowalski@firma.pl']}, '--apply', '--resend', '--no-cc')
        self.assertEqual(mail.outbox[1].cc, [])

    def test_no_cc_to_yourself(self):
        run({'EHS': ['szymon.zaba@bitron.com']}, '--apply')
        self.assertEqual(mail.outbox[0].cc, [])

    def test_test_mode_never_adds_cc(self):
        run({'EHS': ['jan.kowalski@firma.pl']}, '--test-to', 'tester@firma.pl')
        self.assertEqual(mail.outbox[0].cc, [])


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ImportProductionRolesTests(TestCase):
    """PRODUCTION: role DOC według ról produkcji w UR; konta ur_production – Operator produkcji bez maila."""

    def make(self, username, first, last, *groups):
        user = make_user(username, *groups)
        User.objects.filter(pk=user.pk).update(first_name=first, last_name=last, is_in_change_password=False)
        return user

    def test_supervisor_becomes_manager_and_shift_leader_member(self):
        supervisor = self.make('adsup', 'Adam', 'Sup', 'ur_production_supervisor')
        shift = self.make('ewzmi', 'Ewa', 'Zmi', 'ur_production_manager', 'ur_production')
        run({'PRODUCTION': ['adam.sup@firma.pl', 'ewa.zmi@firma.pl']}, '--apply')
        self.assertEqual(user_doc_groups(supervisor), {'doc_production_manager'})
        self.assertEqual(user_doc_groups(shift), {'doc_production'})
        bodies = {m.to[0]: m.body for m in mail.outbox}
        self.assertIn('Sekcje: Production Manager', bodies['adam.sup@firma.pl'])
        self.assertIn('Jako Production Manager', bodies['adam.sup@firma.pl'])
        self.assertIn('Jako zmianowy możesz też zaakceptować', bodies['ewa.zmi@firma.pl'])

    def test_production_workers_get_operator_role_without_mail(self):
        worker = self.make('jaope', 'Jan', 'Ope', 'ur_production')
        listed = self.make('anlis', 'Anna', 'Lis', 'ur_production')
        output = run({'PRODUCTION': ['anna.lis@firma.pl']}, '--apply')
        self.assertEqual(user_doc_groups(worker), {'doc_production_operator'})
        self.assertEqual(user_doc_groups(listed), {'doc_production_operator'})
        self.assertIn('Operator produkcji (bez maila) – dopisano: 1', output)
        [message] = mail.outbox
        self.assertEqual(message.to, ['anna.lis@firma.pl'])
        self.assertIn('Rola: Operator produkcji', message.body)
        self.assertIn('W realizacji', message.body)
        self.assertNotIn('Do akceptacji', message.body)
        self.assertNotIn('Zastępstwo w akceptacji', message.body)
        self.assertIn('nowe instrukcje z produkcji', message.subject)

    def test_preview_and_no_operators_option(self):
        worker = self.make('jaope', 'Jan', 'Ope', 'ur_production')
        output = run({'EHS': ['anna.lis@firma.pl']})
        self.assertIn('do dopisania: 1', output)
        self.assertEqual(user_doc_groups(worker), set())
        run({'EHS': ['anna.lis@firma.pl']}, '--apply', '--no-operators')
        self.assertEqual(user_doc_groups(worker), set())


@override_settings(EMAIL_BACKEND='django.core.mail.backends.locmem.EmailBackend')
class ImportOperatorsInTestModeTests(TestCase):
    def test_test_mode_lists_operators_without_saving(self):
        worker = make_user('jaope', 'ur_production')
        User.objects.filter(pk=worker.pk).update(first_name='Jan', last_name='Ope')
        output = run({'EHS': ['anna.lis@firma.pl']}, '--test-to', 'tester@firma.pl')
        self.assertIn('Operator produkcji (bez maila) – do dopisania: 1', output)
        self.assertIn('jaope', output)
        self.assertEqual(user_doc_groups(worker), set())
        self.assertEqual([m.to for m in mail.outbox], [['tester@firma.pl']])
