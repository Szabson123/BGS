"""
Zakładanie kont BGS::DOC z listy sekcji (JSON z Excela) i mail z danymi do logowania.

    python manage.py import_doc_users '{"EHS": ["jan.kowalski@firma.pl"], "QUALITY": ["anna.nowak@firma.pl"]}'
    python manage.py import_doc_users - --apply < lista.json      # zapis + maile
    python manage.py import_doc_users - --apply --no-mail < lista.json

Klucze: EHS, QUALITY, ENGINEERING / TESTING / LL, PRODUCTION (sekcje akceptujące).
Imię i nazwisko z adresu: jan.kowalski@... → Jan Kowalski.

Dla każdej osoby:
- jest konto (ten sam email albo to samo imię i nazwisko, bez polskich znaków – „lukasz.zaba” = „Łukasz Żaba”)
  → dopisujemy grupy DOC; grup UR, hasła i loginu nie ruszamy, brakujący email uzupełniamy;
- nie ma konta → nowe, nieaktywne do czasu ustawienia hasła („Nowy użytkownik” na ekranie logowania).
Mail idzie osobno do każdej osoby (ma jej login), od razu – bez wątku w tle. Osoba, która już ma wszystkie
grupy, jest pomijana i nie dostaje drugiego maila (chyba że --resend).

PRODUCTION a role z UR: supervisor produkcji (ur_production_supervisor) dostaje Production Manager,
zmianowy (ur_production_manager) – sekcję Production (może akceptować kroki swojego supervisora),
pozostali z listy – Operator produkcji (bez akceptacji: „W realizacji” i „Nowe”). Dodatkowo każde konto
z ur_production dostaje po cichu (bez maila) rolę Operator produkcji – chyba że --no-operators.

Bez --apply: podgląd – nic nie jest zapisywane ani wysyłane.

Test maili (nic nie jest zapisywane, nikt z listy nic nie dostaje – wszystko idzie tylko na podany adres):
    python manage.py import_doc_users - --test-to ja@firma.pl < lista.json
    python manage.py import_doc_users - --test-to ja@firma.pl --test-limit 3 < lista.json   # po 1 z każdego rodzaju
"""
import json
import secrets
import string
import sys
import unicodedata
from dataclasses import dataclass, field

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.core.management.base import BaseCommand, CommandError
from django.core.validators import validate_email
from django.db import transaction

from BGS.mailing import mail_enabled
from doc.roles import (ALL_DOC_GROUPS, PRODUCTION_GROUPS, ROLE_EXTERNAL, ROLE_PRODUCTION_OPERATOR,
                       set_user_doc_groups, user_doc_groups)
from user.services import generate_unique_username

User = get_user_model()

# Adres BGS w sieci firmowej – link w mailu powitalnym
BGS_URL = 'http://10.140.113.13'

# DW (kopia) każdego maila powitalnego – podgląd wysyłki; inny adres: --cc, bez kopii: --no-cc.
# Tryb --test-to nigdy nie dodaje DW.
DEFAULT_CC = 'Szymon.Zaba@bitron.com'

# Klucze z Excela → sekcje akceptujące DOC
SECTION_KEYS = {
    'EHS': 'doc_bhp',
    'QUALITY': 'doc_quality',
    'ENGINEERING / TESTING / LL': 'doc_engineering',
    'PRODUCTION': 'doc_production',
}

# Pod loginem w mailu powitalnym (nowe i istniejące konta)
LOGIN_NOTE = (
    '  Login jest generowany automatycznie: 2 pierwsze litery imienia + 3 ostatnie litery nazwiska',
    '  (przy powtórzeniu z cyfrą na końcu). Jeśli wolisz inny, napisz w wiadomości prywatnej',
    '  do Szymona Żaby - login można bez problemu zmienić.',
)

UR_PRODUCTION = 'ur_production'
UR_SUPERVISOR = 'ur_production_supervisor'
UR_SHIFT_LEADER = 'ur_production_manager'


def group_labels(groups) -> str:
    return ', '.join(ALL_DOC_GROUPS.get(group, group) for group in groups)


# Litery, których NFKD nie rozkłada na literę + ogonek
EXTRA_FOLD = str.maketrans({'ł': 'l', 'Ł': 'L', 'ø': 'o', 'Ø': 'O', 'ß': 'ss'})


def fold(text: str) -> str:
    """Do porównań: bez polskich znaków, wielkości liter i zbędnych spacji."""
    text = unicodedata.normalize('NFKD', text.translate(EXTRA_FOLD))
    text = ''.join(char for char in text if not unicodedata.combining(char))
    return ' '.join(text.casefold().split())


def name_from_email(email: str) -> tuple[str, str]:
    """jan.kowalski@... → (Jan, Kowalski); anna.nowak-kowalska → (Anna, Nowak-Kowalska); cyfry na końcu pomijane."""
    parts = [part.strip('0123456789_') for part in email.split('@')[0].split('.')]
    parts = [part for part in parts if part]
    if len(parts) < 2:
        raise CommandError(f"{email}: z adresu nie da się odczytać imienia i nazwiska (oczekiwane imie.nazwisko@...).")

    def title(part: str) -> str:
        return '-'.join(piece.capitalize() for piece in part.split('-'))

    return title(parts[0]), ' '.join(title(part) for part in parts[1:])


def random_password() -> str:
    return ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))


@dataclass
class Person:
    email: str
    sections: list[str]
    first_name: str
    last_name: str
    user: object = None
    status: str = ''          # nowe / dopisano / bez zmian / błąd
    detail: str = ''
    send_mail: bool = False
    mail_result: str = ''
    subject: str = ''
    body: str = ''
    variant: tuple = ()       # rodzaj maila (nowe konto, UR, produkcja, supervisor, zmianowy) – do --test-limit
    added: list[str] = field(default_factory=list)


class Command(BaseCommand):
    help = 'Zakłada konta DOC z JSON-a {sekcja: [emaile]} i wysyła maile z danymi do logowania.'

    def add_arguments(self, parser):
        parser.add_argument('data', help='JSON {"EHS": ["imie.nazwisko@..."], ...} albo "-" (stdin)')
        parser.add_argument('--apply', action='store_true', help='Zapisz konta i wyślij maile (bez tego – podgląd)')
        parser.add_argument('--no-mail', action='store_true', help='Zapisz konta bez wysyłania maili')
        parser.add_argument('--resend', action='store_true',
                            help='Wyślij mail także osobom, które już miały wszystkie grupy')
        parser.add_argument('--test-to', metavar='EMAIL',
                            help='Test: nic nie zapisuje, maile wszystkich osób idą TYLKO na ten adres')
        parser.add_argument('--cc', metavar='EMAIL', default=DEFAULT_CC,
                            help=f'DW każdego maila powitalnego (domyślnie {DEFAULT_CC})')
        parser.add_argument('--no-cc', action='store_true', help='Maile powitalne bez DW')
        parser.add_argument('--no-operators', action='store_true',
                            help='Nie dopisuj roli Operator produkcji kontom z ur_production')
        parser.add_argument('--test-limit', type=int, metavar='N',
                            help='Test: najwyżej N maili, najpierw po jednym z każdego rodzaju')

    def handle(self, *args, **options):
        test_to = (options['test_to'] or '').strip().lower()
        if test_to:
            if options['apply']:
                raise CommandError('--test-to nic nie zapisuje – nie łącz go z --apply.')
            try:
                validate_email(test_to)
            except ValidationError as exc:
                raise CommandError(f"--test-to: niepoprawny adres „{test_to}”.") from exc
        elif options['test_limit'] is not None:
            raise CommandError('--test-limit działa tylko z --test-to.')

        self.cc = '' if options['no_cc'] else (options['cc'] or '').strip()
        if self.cc:
            try:
                validate_email(self.cc)
            except ValidationError as exc:
                raise CommandError(f"--cc: niepoprawny adres „{self.cc}”.") from exc

        people = self.parse(options['data'])
        apply = options['apply']
        operators: list = []

        with transaction.atomic():
            for person in people:
                # Test pokazuje mail każdej osoby, także tej, która już ma wszystkie grupy
                self.process(person, resend=options['resend'] or bool(test_to))
            if not options['no_operators']:
                operators = self.add_production_operators()
            # Treść budujemy przed ewentualnym wycofaniem – login i grupy są wtedy takie, jak po zapisie
            for person in people:
                if person.send_mail:
                    person.subject, person.body, person.variant = self.mail_content(person)
            if not apply:
                transaction.set_rollback(True)

        if test_to:
            return self.send_test(people, test_to, options['test_limit'], operators)

        will_mail = apply and not options['no_mail']
        if will_mail and not mail_enabled():
            self.stdout.write(self.style.WARNING('Maile wyłączone (brak EMAIL_HOST w .env) – konta zapisane bez maili.'))
            will_mail = False
        for person in people:
            if not person.send_mail:
                continue
            person.mail_result = self.send(person) if will_mail else 'do wysłania'

        self.report(people)
        self.report_operators(operators, apply)
        if not apply:
            self.stdout.write(self.style.WARNING('\nPODGLĄD – nic nie zapisano ani nie wysłano. Dodaj --apply.'))

    # --- Wejście -------------------------------------------------------------------

    def parse(self, raw: str) -> list[Person]:
        if raw == '-':
            raw = sys.stdin.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CommandError(f"Niepoprawny JSON: {exc}") from exc
        if not isinstance(data, dict) or not data:
            raise CommandError('JSON musi być obiektem {"SEKCJA": ["email", ...]}.')

        by_email: dict[str, list[str]] = {}
        for key, emails in data.items():
            section = SECTION_KEYS.get(' '.join(str(key).upper().split()))
            if section is None:
                raise CommandError(f"Nieznana sekcja „{key}”. Dozwolone: {', '.join(SECTION_KEYS)}.")
            if not isinstance(emails, list):
                raise CommandError(f"„{key}”: oczekiwana lista adresów email.")
            for email in emails:
                email = str(email).strip().lower()
                try:
                    validate_email(email)
                except ValidationError as exc:
                    raise CommandError(f"„{key}”: niepoprawny adres „{email}”.") from exc
                sections = by_email.setdefault(email, [])
                if section not in sections:
                    sections.append(section)

        people = []
        for email, sections in by_email.items():
            first_name, last_name = name_from_email(email)
            people.append(Person(email=email, sections=sections, first_name=first_name, last_name=last_name))
        return people

    # --- Konta ---------------------------------------------------------------------

    def find_user(self, person: Person):
        by_email = list(User.objects.filter(email__iexact=person.email))
        if len(by_email) > 1:
            raise ValueError(f"kilka kont z tym adresem ({', '.join(u.username for u in by_email)})")
        if by_email:
            return by_email[0]
        first, last = fold(person.first_name), fold(person.last_name)
        # Porównanie bez polskich znaków – w bazie „Łukasz Żaba”, w adresie „lukasz.zaba”
        matches = [user for user in User.objects.all().only('id', 'username', 'first_name', 'last_name', 'email')
                   if fold(user.first_name) == first and fold(user.last_name) == last]
        if len(matches) > 1:
            raise ValueError(f"kilka kont „{person.first_name} {person.last_name}” "
                             f"({', '.join(u.username for u in matches)}) – dopisz ręcznie")
        return matches[0] if matches else None

    def process(self, person: Person, resend: bool) -> None:
        try:
            with transaction.atomic():
                user = self.find_user(person)
                if user is None:
                    user = User.objects.create_user(
                        username=generate_unique_username(person.first_name, person.last_name),
                        password=random_password(),
                        first_name=person.first_name,
                        last_name=person.last_name,
                        email=person.email,
                        main_page='DOC',
                        is_active=False,
                        is_in_change_password=True,
                    )
                    person.status = 'nowe'
                self.map_production_role(person, user)
                current = user_doc_groups(user)
                person.added = [section for section in person.sections if section not in current]
                set_user_doc_groups(user, current | set(person.sections))
                if not user.email:
                    user.email = person.email
                    user.save(update_fields=['email'])
                elif user.email.lower() != person.email:
                    note = f"w bazie inny email: {user.email} (mail idzie na adres z listy)"
                    person.detail = f"{person.detail}; {note}" if person.detail else note
                if not person.status:
                    person.status = 'dopisano' if person.added else 'bez zmian'
                person.user = user
                person.send_mail = person.status != 'bez zmian' or resend
        except ValueError as exc:
            person.status, person.detail = 'błąd', str(exc)

    def map_production_role(self, person: Person, user) -> None:
        """
        PRODUCTION: supervisor z UR → Production Manager, zmianowy z UR → Production,
        pozostali → Operator produkcji (bez akceptacji).
        """
        if 'doc_production' not in person.sections:
            return
        if user.pk and user.groups.filter(name=UR_SUPERVISOR).exists():
            role, note = 'doc_production_manager', 'supervisor UR → Production Manager'
        elif user.pk and user.groups.filter(name=UR_SHIFT_LEADER).exists():
            role, note = 'doc_production', 'zmianowy UR → Production'
        else:
            role, note = ROLE_PRODUCTION_OPERATOR, 'nie supervisor/zmianowy → Operator produkcji'
        person.sections = [role if s == 'doc_production' else s for s in person.sections]
        person.detail = (person.detail + '; ' if person.detail else '') + note

    def add_production_operators(self) -> list:
        """Konta z ur_production bez roli produkcji w DOC dostają Operatora produkcji – bez maila."""
        added = []
        candidates = (User.objects.filter(groups__name=UR_PRODUCTION).distinct()
                      .prefetch_related('groups').order_by('last_name', 'first_name'))
        for user in candidates:
            current = user_doc_groups(user)
            if current & set(PRODUCTION_GROUPS) or ROLE_EXTERNAL in current:
                continue
            set_user_doc_groups(user, current | {ROLE_PRODUCTION_OPERATOR})
            added.append(user)
        return added

    def report_operators(self, operators: list, apply: bool) -> None:
        if not operators:
            return
        verb = 'dopisano' if apply else 'do dopisania'
        self.stdout.write(f"\nOperator produkcji (bez maila) – {verb}: {len(operators)}")
        for user in operators:
            self.stdout.write(f"    {user.username:<14} {user.first_name} {user.last_name}")

    # --- Maile ----------------------------------------------------------------------

    def send(self, person: Person) -> str:
        cc = [self.cc] if self.cc and self.cc.lower() != person.email else []
        return self.deliver(person.subject, person.body, person.email, 'wysłany', cc=cc)

    def deliver(self, subject: str, body: str, to: str, ok: str, cc: list[str] | None = None) -> str:
        try:
            EmailMultiAlternatives(subject=subject, body=body, from_email=settings.DEFAULT_FROM_EMAIL,
                                   to=[to], cc=cc or []).send()
            return ok
        except Exception as exc:  # noqa: BLE001 – konto zostaje, błąd do raportu (można --resend)
            return f'BŁĄD: {exc}'

    def send_test(self, people: list[Person], test_to: str, limit: int | None, operators: list) -> None:
        """Maile z listy tylko na adres testowy; przy limicie najpierw po jednym z każdego rodzaju."""
        candidates = [person for person in people if person.send_mail]
        if limit is not None:
            seen, first, rest = set(), [], []
            for person in candidates:
                (rest if person.variant in seen else first).append(person)
                seen.add(person.variant)
            candidates = (first + rest)[:max(limit, 0)]
        if candidates and not mail_enabled():
            raise CommandError('Maile wyłączone (brak EMAIL_HOST w .env) – nie ma czym wysłać testu.')
        for person in candidates:
            person.mail_result = self.deliver(f"[TEST → {person.email}] {person.subject}", person.body, test_to,
                                              f'test → {test_to}')
        self.report(people)
        self.report_operators(operators, apply=False)
        self.stdout.write(self.style.WARNING(
            f"\nTEST – nic nie zapisano; {len(candidates)} mail(i) wysłano tylko na {test_to}, nikt z listy nic nie dostał."))

    def mail_content(self, person: Person) -> tuple[str, str, tuple]:
        user = person.user
        sections = group_labels(person.sections)
        groups = set(user.groups.values_list('name', flat=True))
        has_ur = any(name.startswith('ur_') for name in groups)
        production = bool(groups & set(PRODUCTION_GROUPS))
        shift_leader = {UR_SHIFT_LEADER, 'doc_production'} <= groups
        supervisor = 'doc_production_manager' in groups
        # Sam Operator produkcji nie akceptuje – w mailu bez punktów o akceptacji
        approver = any(group != ROLE_PRODUCTION_OPERATOR for group in user_doc_groups(user))
        roles_line = f"Sekcje: {sections}" if approver else f"Rola: {sections}"
        link = f"{BGS_URL}/login"

        lines = [f"Dzień dobry {user.first_name},", '']
        if user.is_in_change_password:
            subject = ('BGS::DOC - Twoje konto do akceptacji instrukcji' if approver
                       else 'BGS::DOC - Twoje konto: nowe instrukcje z produkcji')
            lines += [
                'założyliśmy Ci konto w BGS::DOC - nowej aplikacji do akceptacji instrukcji stanowiskowych.',
                'Więcej szczegółów o nowym sposobie akceptacji instrukcji udzieli Marta Cedro.',
                '',
                f"Login: {user.username}",
                *LOGIN_NOTE,
                roles_line,
                '',
                'Jak zacząć:',
                f"1. Wejdź na stronę BGS: {link}",
                '2. Kliknij „Nowy użytkownik / Zapomniałem hasła”.',
                '3. Podaj swój login i ustaw hasło - od tej chwili możesz się logować.',
            ]
        else:
            subject = ('BGS::DOC - dostęp do akceptacji instrukcji' if approver
                       else 'BGS::DOC - dostęp: nowe instrukcje z produkcji')
            lines += [
                'Twoje konto BGS dostało dostęp do modułu BGS::DOC - nowej aplikacji do akceptacji instrukcji',
                'stanowiskowych. Więcej szczegółów o nowym sposobie akceptacji instrukcji udzieli Marta Cedro.',
                '',
                f"Login: {user.username} (hasło bez zmian - to samo co dotychczas)",
                *LOGIN_NOTE,
                roles_line,
                '',
                f"Zaloguj się: {link}",
            ]
        if has_ur:
            lines += [
                '',
                'Przechodzenie między modułami BGS:',
                'Kliknij logo w lewym górnym rogu i wybierz moduł. Obecnie są dwa: BGS::UR i BGS::DOC.',
                'W profilu możesz też ustawić, który moduł otwiera się od razu po zalogowaniu.',
            ]

        lines += ['', 'Jak korzystać z BGS::DOC (w skrócie):']
        if approver:
            lines += [
                '• Do akceptacji - instrukcje, które czekają na Twoją decyzję. Otwórz PDF, sprawdź i kliknij',
                '  „Zaakceptuj” albo „Odrzuć…” (podaj powód; możesz dołączyć np. zrzut ekranu z uwagami).',
                '• Przekieruj - jeśli instrukcja nie jest do Ciebie, przekaż ją innej osobie z Twojej sekcji.',
            ]
        if supervisor:
            lines.append('• Jako Production Manager widzisz wszystkie instrukcje Production do akceptacji - możesz'
                         ' zdecydować sam albo wskazać osobę.')
        if shift_leader:
            lines.append('• Jako zmianowy możesz też zaakceptować instrukcje przypisane Twojemu supervisorowi -'
                         ' dostaniesz o nich mail.')
        if approver:
            lines += [
                '• Dzwonek (prawy górny róg) - powiadomienia: co czeka na Ciebie, co zostało zatwierdzone lub odrzucone.',
                '• Instrukcje - instrukcje, które już zaakceptowałeś.',
            ]
        lines.append('• Dokumentacja - aktualne, zatwierdzone instrukcje dla stanowisk.')
        if production:
            lines += [
                '• W realizacji - instrukcje z Twojego departamentu, które są w trakcie akceptacji, i na kim teraz czekają.',
                '• Nowe* - nowo zatwierdzone instrukcje z Twojego departamentu: zapoznaj się i kliknij „Zrozumiałem”.',
                '  * To nie jest ścieżka akceptacji, tylko informacja, że nowa wersja instrukcji została wdrożona.',
            ]
            if has_ur:
                lines.append('  Departament wybierasz w BGS::UR → profil → „Aktualne departamenty”.')
        if approver:
            lines += [
                '• Urlop lub wyjazd? W profilu (imię i nazwisko w prawym górnym rogu) ustaw „Zastępstwo w akceptacji” -',
                '  w tym czasie Twoje instrukcje trafią do wskazanej osoby z sekcji.',
                '',
                'Gdy instrukcja będzie czekała na Twoją akceptację, dostaniesz osobny mail.',
            ]
        else:
            lines += ['', 'Gdy w Twoim departamencie zostanie wdrożona nowa instrukcja, dostaniesz osobny mail.']
        lines += [
            '',
            'Gdyby były jakieś pytania, błędy albo problemy z działaniem aplikacji, piszcie do: Szymon Żaba, 751.',
            '',
            '-',
            'Wiadomość wysłana automatycznie z BGS::DOC - nie odpowiadaj na nią.',
        ]
        return subject, '\n'.join(lines), (user.is_in_change_password, has_ur, production, supervisor, shift_leader, approver)

    # --- Raport ---------------------------------------------------------------------

    def report(self, people: list[Person]) -> None:
        style = {'nowe': self.style.SUCCESS, 'dopisano': self.style.SUCCESS, 'błąd': self.style.ERROR}
        for person in people:
            login = person.user.username if person.user else '–'
            sections = group_labels(person.sections)
            line = f"{person.email:<40} {login:<14} {person.status:<10} {sections}"
            if person.detail:
                line += f"  – {person.detail}"
            if person.mail_result:
                line += f"  [mail: {person.mail_result}]"
            self.stdout.write(style.get(person.status, str)(line))

        counts = {status: sum(p.status == status for p in people) for status in ('nowe', 'dopisano', 'bez zmian', 'błąd')}
        failed = sum(p.mail_result.startswith('BŁĄD') for p in people)
        self.stdout.write(
            f"\nRazem {len(people)}: nowe {counts['nowe']}, dopisano {counts['dopisano']}, "
            f"bez zmian {counts['bez zmian']}, błędy {counts['błąd']}"
            + (f", nieudane maile {failed} (uruchom ponownie z --resend)" if failed else '')
        )
