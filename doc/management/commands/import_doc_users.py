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
from doc.roles import DOC_SECTIONS, set_user_doc_groups, user_doc_groups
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
    variant: tuple = ()       # rodzaj maila: (nowe konto, ma UR, produkcja) – do --test-limit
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

        people = self.parse(options['data'])
        apply = options['apply']

        with transaction.atomic():
            for person in people:
                # Test pokazuje mail każdej osoby, także tej, która już ma wszystkie grupy
                self.process(person, resend=options['resend'] or bool(test_to))
            # Treść budujemy przed ewentualnym wycofaniem – login i grupy są wtedy takie, jak po zapisie
            for person in people:
                if person.send_mail:
                    person.subject, person.body, person.variant = self.mail_content(person)
            if not apply:
                transaction.set_rollback(True)

        if test_to:
            return self.send_test(people, test_to, options['test_limit'])

        self.cc = '' if options['no_cc'] else (options['cc'] or '').strip()
        if self.cc:
            try:
                validate_email(self.cc)
            except ValidationError as exc:
                raise CommandError(f"--cc: niepoprawny adres „{self.cc}”.") from exc

        will_mail = apply and not options['no_mail']
        if will_mail and not mail_enabled():
            self.stdout.write(self.style.WARNING('Maile wyłączone (brak EMAIL_HOST w .env) – konta zapisane bez maili.'))
            will_mail = False
        for person in people:
            if not person.send_mail:
                continue
            person.mail_result = self.send(person) if will_mail else 'do wysłania'

        self.report(people)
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
                current = user_doc_groups(user)
                person.added = [section for section in person.sections if section not in current]
                set_user_doc_groups(user, current | set(person.sections))
                if not user.email:
                    user.email = person.email
                    user.save(update_fields=['email'])
                elif user.email.lower() != person.email:
                    person.detail = f"w bazie inny email: {user.email} (mail idzie na adres z listy)"
                if not person.status:
                    person.status = 'dopisano' if person.added else 'bez zmian'
                person.user = user
                person.send_mail = person.status != 'bez zmian' or resend
        except ValueError as exc:
            person.status, person.detail = 'błąd', str(exc)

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

    def send_test(self, people: list[Person], test_to: str, limit: int | None) -> None:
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
        self.stdout.write(self.style.WARNING(
            f"\nTEST – nic nie zapisano; {len(candidates)} mail(i) wysłano tylko na {test_to}, nikt z listy nic nie dostał."))

    def mail_content(self, person: Person) -> tuple[str, str, tuple]:
        user = person.user
        sections = ', '.join(DOC_SECTIONS.get(section, section) for section in person.sections)
        groups = set(user.groups.values_list('name', flat=True))
        has_ur = any(name.startswith('ur_') for name in groups)
        production = 'doc_production' in groups
        link = f"{BGS_URL}/login"

        lines = [f"Dzień dobry {user.first_name},", '']
        if user.is_in_change_password:
            subject = 'BGS::DOC - Twoje konto do akceptacji instrukcji'
            lines += [
                'założyliśmy Ci konto w BGS::DOC - nowej aplikacji do akceptacji instrukcji stanowiskowych.',
                'Więcej szczegółów o nowym sposobie akceptacji instrukcji udzieli Marta Cedro.',
                '',
                f"Login: {user.username}",
                f"Sekcje: {sections}",
                '',
                'Jak zacząć:',
                f"1. Wejdź na stronę BGS: {link}",
                '2. Kliknij „Nowy użytkownik / Zapomniałem hasła”.',
                '3. Podaj swój login i ustaw hasło - od tej chwili możesz się logować.',
            ]
        else:
            subject = 'BGS::DOC - dostęp do akceptacji instrukcji'
            lines += [
                'Twoje konto BGS dostało dostęp do modułu BGS::DOC - nowej aplikacji do akceptacji instrukcji',
                'stanowiskowych. Więcej szczegółów o nowym sposobie akceptacji instrukcji udzieli Marta Cedro.',
                '',
                f"Login: {user.username} (hasło bez zmian - to samo co dotychczas)",
                f"Sekcje: {sections}",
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

        lines += [
            '',
            'Jak korzystać z BGS::DOC (w skrócie):',
            '• Do akceptacji - instrukcje, które czekają na Twoją decyzję. Otwórz PDF, sprawdź i kliknij',
            '  „Zaakceptuj” albo „Odrzuć…” (podaj powód; możesz dołączyć np. zrzut ekranu z uwagami).',
            '• Przekieruj - jeśli instrukcja nie jest do Ciebie, przekaż ją innej osobie z Twojej sekcji.',
            '• Dzwonek (prawy górny róg) - powiadomienia: co czeka na Ciebie, co zostało zatwierdzone lub odrzucone.',
            '• Instrukcje - instrukcje, które już zaakceptowałeś.',
            '• Dokumentacja - aktualne, zatwierdzone instrukcje dla stanowisk.',
        ]
        if production:
            lines += [
                '• W realizacji - instrukcje z Twojego departamentu, które są w trakcie akceptacji, i na kim teraz czekają.',
                '• Nowe* - nowo zatwierdzone instrukcje z Twojego departamentu: zapoznaj się i kliknij „Zrozumiałem”.',
                '  * To nie jest ścieżka akceptacji, tylko informacja, że nowa wersja instrukcji została wdrożona.',
            ]
            if has_ur:
                lines.append('  Departament wybierasz w BGS::UR → profil → „Aktualne departamenty”.')
        lines += [
            '• Urlop lub wyjazd? W profilu (imię i nazwisko w prawym górnym rogu) ustaw „Zastępstwo w akceptacji” -',
            '  w tym czasie Twoje instrukcje trafią do wskazanej osoby z sekcji.',
            '',
            'Gdy instrukcja będzie czekała na Twoją akceptację, dostaniesz osobny mail.',
            '',
            'Gdyby były jakieś pytania, błędy albo problemy z działaniem aplikacji, piszcie do: Szymon Żaba, 751.',
            '',
            '-',
            'Wiadomość wysłana automatycznie z BGS::DOC - nie odpowiadaj na nią.',
        ]
        return subject, '\n'.join(lines), (user.is_in_change_password, has_ur, production)

    # --- Raport ---------------------------------------------------------------------

    def report(self, people: list[Person]) -> None:
        style = {'nowe': self.style.SUCCESS, 'dopisano': self.style.SUCCESS, 'błąd': self.style.ERROR}
        for person in people:
            login = person.user.username if person.user else '–'
            sections = ', '.join(DOC_SECTIONS.get(s, s) for s in person.sections)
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
