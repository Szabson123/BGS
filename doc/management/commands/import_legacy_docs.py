"""
Import dokumentacji ze starej bazy (MSSQL, tabela dbo.Documentation) do modułu BGS::DOC.

    python manage.py import_legacy_docs --documents documentation.json --users users_map.csv --dry-run
    python manage.py import_legacy_docs --documents documentation.json --users users_map.csv --fallback-user admin

Wejście:
- documents: JSON z doc/legacy/export_documentation.sql (FOR JSON PATH; linie pocięte przez sqlcmd są sklejane)
- users: CSV (separator ; lub ,) z kolumnami: login;first_name;last_name;email
  – stary login z UserAdded -> nowe konto (login generowany jak przy kontach UR)

Zasady:
- Product_Family -> Family, Product_Name -> Operation, Phase -> Phase (nazwy bez nadmiarowych białych znaków,
  dopasowanie bez rozróżniania wielkości liter, brak wartości -> "Nieprzypisane")
- tytuł = nazwa pliku z Path bez rozszerzenia i bez sufiksu wersji "_N"
- z kilku wierszy tego samego dokumentu (rodzina/operacja/faza/tytuł) bierzemy tylko najwyższy sufiks "_N"
- data utworzenia = Date_Modify, a gdy brak – Date_add
- importujemy same dokumenty, bez wersji i plików: przerobione pliki (PDF) dochodzą później jako wersja 1;
  stary Path i ID zostają w Document.legacy_path / legacy_id, a mapa (CSV) INS-xxxx <-> stary Path ułatwia dopasowanie
- ponowne uruchomienie pomija dokumenty, które już istnieją (to samo legacy_id albo ta sama faza + tytuł)
"""
import csv
import json
import ntpath
import os
import re
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from doc.models import Department, Document, Factory, Family, Operation, Phase
from user.services import generate_unique_username

UNASSIGNED = 'Nieprzypisane'
LEGACY_TZ = ZoneInfo('Europe/Warsaw')  # stara baza trzymała czas lokalny bez strefy
# Sufiks wersji na końcu nazwy: "_05", "_5", "_v5", " v32"
_VERSION_SUFFIX = re.compile(r'^(.*?)(?:_v?|\s+v)(\d+)$', re.IGNORECASE)

# Stara baza zapisała część polskich liter jako "?" (kolumny varchar). Pliki na dysku mają poprawne nazwy.
LOST_CHARS = {
    'monta?': 'montaż', 'podmonta?': 'podmontaż', 'demonta?': 'demontaż', 'monta?owej': 'montażowej',
    'r?czne': 'ręczne', 'wkr?tak': 'wkrętak', 'wkr?cenie': 'wkręcenie', '?ruby': 'śruby', '?rubki': 'śrubki',
    'uszczelk?': 'uszczelkę', 'poło?enia': 'położenia', 'ta?my': 'taśmy', 'wy?wietlacza': 'wyświetlacza',
    'szczelno?ci': 'szczelności', 'podpi?cia': 'podpięcia', 'usuni?cia': 'usunięcia',
    'bezpiecze?stwa': 'bezpieczeństwa',
}
_LOST_WORD = re.compile(r'(?:[^\W_]|\?)*\?(?:[^\W_]|\?)*')


def repair(text: str) -> str:
    """Przywraca polskie litery w znanych słowach z "?" (wielkość liter jak w oryginale)."""
    def fix(match):
        word = match.group(0)
        fixed = LOST_CHARS.get(word.lower())
        if fixed is None:
            return word
        return fixed.upper() if word.isupper() else fixed
    return _LOST_WORD.sub(fix, text) if '?' in text else text


def norm(value) -> str:
    """Usuwa białe znaki z początku i końca, a wielokrotne (spacje, taby, twarde spacje) zamienia na jedną spację."""
    return ' '.join(str(value).split()) if value is not None else ''


def clean(value) -> str:
    return repair(norm(value))


def key(value) -> str:
    return norm(value).casefold()


def login_key(value) -> str:
    """Stary login bez domeny (DOMENA\\login -> login), bez rozróżniania wielkości liter."""
    return key(norm(value).split('\\')[-1])


def parse_date(value):
    if not value:
        return None
    parsed = datetime.fromisoformat(str(value))
    return parsed.replace(tzinfo=LEGACY_TZ) if parsed.tzinfo is None else parsed


def split_filename(path: str) -> tuple[str, str, int]:
    """(nazwa pliku, tytuł, numer wersji z sufiksu "_N" albo 0)."""
    filename = norm(ntpath.basename(norm(path).replace('/', '\\')))
    stem = os.path.splitext(filename)[0]
    match = _VERSION_SUFFIX.match(stem)
    if match and norm(match.group(1)):
        return filename, norm(match.group(1)), int(match.group(2))
    return filename, norm(stem), 0


def read_text(path: str) -> str:
    raw = Path(path).read_bytes()
    for bom, encoding in ((b'\xef\xbb\xbf', 'utf-8-sig'), (b'\xff\xfe', 'utf-16'), (b'\xfe\xff', 'utf-16')):
        if raw.startswith(bom):
            return raw.decode(encoding)
    try:
        return raw.decode('utf-8')
    except UnicodeDecodeError:
        return raw.decode('cp1250')


def load_json(path: str) -> list[dict]:
    text = read_text(path)
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        # sqlcmd tnie wynik FOR JSON na wiersze po ~2033 znaki; w JSON-ie nowe linie w tekstach są zawsze escapowane
        data = json.loads(text.replace('\r', '').replace('\n', ''))
    if not isinstance(data, list):
        raise CommandError('Plik dokumentów musi zawierać listę rekordów (FOR JSON PATH).')
    return data


@dataclass
class LegacyRow:
    legacy_id: int
    family: str
    operation: str
    phase: str
    factory: str
    department: str
    path: str
    filename: str
    title: str
    suffix: int
    added_by: str
    date: datetime | None

    @property
    def group_key(self):
        return key(self.family), key(self.operation), key(self.phase), key(self.title)


class Command(BaseCommand):
    help = 'Import dokumentacji ze starej bazy (JSON z MSSQL) do modułu DOC.'

    def add_arguments(self, parser):
        parser.add_argument('--documents', required=True, help='JSON z export_documentation.sql')
        parser.add_argument('--users', required=True, help='CSV: login;first_name;last_name;email')
        parser.add_argument('--fallback-user', help='Login konta (w nowym systemie) dla wierszy bez zmapowanego usera')
        parser.add_argument('--manifest', default='legacy_docs_map.csv', help='Mapa INS-xxxx <-> stary Path (CSV)')
        parser.add_argument('--dry-run', action='store_true', help='Tylko raport – nic nie zapisuje')

    def handle(self, *args, **options):
        self.dry_run = options['dry_run']
        self.issues: list[str] = []
        rows = self.parse_rows(load_json(options['documents']))
        users_map = self.load_users_map(options['users'])
        latest, superseded = self.pick_latest(rows)

        with transaction.atomic():
            self.users = self.resolve_users(users_map, latest, options['fallback_user'])
            manifest = self.import_documents(latest)
            if self.dry_run:
                transaction.set_rollback(True)

        if not self.dry_run:
            self.write_manifest(options['manifest'], manifest)
        self.report(rows, latest, superseded, manifest, options['manifest'])

    # --- wejście -------------------------------------------------------------

    def parse_rows(self, records: list[dict]) -> list[LegacyRow]:
        rows = []
        for record in records:
            legacy_id = record.get('ID')
            path = clean(record.get('Path'))
            if not path:
                self.issues.append(f'ID {legacy_id}: brak Path – pominięty')
                continue
            filename, title, suffix = split_filename(path)
            if not title:
                self.issues.append(f'ID {legacy_id}: nie da się wyciągnąć tytułu z "{path}" – pominięty')
                continue
            rows.append(LegacyRow(
                legacy_id=legacy_id,
                family=clean(record.get('Product_Family')) or UNASSIGNED,
                operation=clean(record.get('Product_Name')) or UNASSIGNED,
                phase=clean(record.get('Phase')) or UNASSIGNED,
                factory=norm(record.get('Plant')) or UNASSIGNED,
                department=norm(record.get('Department')) or UNASSIGNED,
                path=path,
                filename=filename,
                title=title,
                suffix=suffix,
                added_by=norm(record.get('UserAdded')),
                date=parse_date(record.get('Date_Modify')) or parse_date(record.get('Date_add')),
            ))
            row = rows[-1]
            if '?' in row.family + row.operation + row.phase + row.path:
                self.issues.append(f'ID {legacy_id}: zostało "?" (nieznane słowo w LOST_CHARS) – '
                                   f'{row.family} / {row.operation} / {row.phase} / {row.path}')
        return rows

    def load_users_map(self, path: str) -> dict[str, dict]:
        text = read_text(path)
        first_line = text.splitlines()[0] if text else ''
        delimiter = ';' if first_line.count(';') >= first_line.count(',') else ','
        reader = csv.DictReader(text.splitlines(), delimiter=delimiter)
        required = {'login', 'first_name', 'last_name', 'email'}
        columns = {key(name) for name in (reader.fieldnames or [])}
        if not required <= columns:
            raise CommandError(f'CSV userów musi mieć kolumny: {", ".join(sorted(required))} (ma: {reader.fieldnames})')
        users_map = {}
        for raw in reader:
            row = {key(k): norm(v) for k, v in raw.items() if k}
            if not row['login']:
                continue
            if not row['first_name'] or not row['last_name']:
                raise CommandError(f'CSV userów: login "{row["login"]}" bez imienia lub nazwiska')
            users_map[login_key(row['login'])] = row
        return users_map

    def pick_latest(self, rows: list[LegacyRow]):
        """Z wierszy tego samego dokumentu zostaje ten z najwyższym sufiksem "_N" (przy remisie – najnowszy)."""
        groups: dict[tuple, list[LegacyRow]] = {}
        for row in rows:
            groups.setdefault(row.group_key, []).append(row)
        latest, superseded = [], []
        oldest = datetime.min.replace(tzinfo=LEGACY_TZ)
        for group in groups.values():
            group.sort(key=lambda r: (r.suffix, r.date or oldest, r.legacy_id or 0), reverse=True)
            latest.append(group[0])
            superseded.extend(group[1:])
        latest.sort(key=lambda r: r.legacy_id or 0)
        self.apply_canonical_spelling(rows)
        return latest, superseded

    @staticmethod
    def apply_canonical_spelling(rows: list[LegacyRow]):
        """"Pompy" / "pompy" / "POMPY" -> najczęstsza pisownia w całej starej tabeli (przy remisie – pierwsza)."""
        fields = ('family', 'operation', 'phase', 'factory', 'department')
        counts: dict[tuple, dict[str, int]] = {}
        for row in rows:
            for field in fields:
                value = getattr(row, field)
                spellings = counts.setdefault((field, key(value)), {})
                spellings[value] = spellings.get(value, 0) + 1
        canonical = {k: max(v, key=v.get) for k, v in counts.items()}
        for row in rows:
            for field in fields:
                setattr(row, field, canonical[(field, key(getattr(row, field)))])

    # --- użytkownicy -----------------------------------------------------------

    def resolve_users(self, users_map, rows, fallback_username):
        User = get_user_model()
        needed = {login_key(row.added_by) for row in rows if row.added_by}
        missing = sorted(needed - users_map.keys())

        fallback = None
        if fallback_username:
            fallback = User.objects.filter(username=fallback_username).first()
            if not fallback:
                raise CommandError(f'Nie ma użytkownika --fallback-user "{fallback_username}"')
        if missing:
            message = f'Loginy bez wpisu w CSV userów ({len(missing)}): {", ".join(missing)}'
            if fallback:
                self.issues.append(message + f' -> przypisane do "{fallback.username}"')
            elif self.dry_run:
                self.issues.append(message + ' -> podaj je w CSV albo użyj --fallback-user')
            else:
                raise CommandError(message + '. Dopisz je do CSV albo podaj --fallback-user.')
        has_empty = any(not row.added_by for row in rows)
        if has_empty and not fallback:
            if self.dry_run:
                self.issues.append('Są wiersze bez UserAdded -> potrzebny --fallback-user')
            else:
                raise CommandError('Są wiersze bez UserAdded – podaj --fallback-user.')

        resolved = {}
        self.created_users = []
        for login in sorted(needed & users_map.keys()):
            data = users_map[login]
            user = User.objects.filter(email__iexact=data['email']).first() if data['email'] else None
            if user is None:
                user = User.objects.create_user(
                    username=generate_unique_username(data['first_name'], data['last_name']),
                    password=None,  # konto bez hasła i nieaktywne – administrator aktywuje i nada role
                    first_name=data['first_name'],
                    last_name=data['last_name'],
                    email=data['email'],
                    is_active=False,
                    is_in_change_password=True,
                )
                self.created_users.append((login, user.username))
            resolved[login] = user
        if fallback is None and self.dry_run:
            # Tylko na potrzeby raportu – transakcja dry-run i tak zostanie wycofana
            fallback = User.objects.create(username='__legacy_import_dry_run__', is_active=False)
        self.fallback = fallback
        return resolved

    def user_for(self, login: str):
        return self.users.get(login_key(login)) if login else None

    # --- dokumenty -----------------------------------------------------------

    def import_documents(self, rows: list[LegacyRow]) -> list[dict]:
        self.cache = {}
        self.created_dicts = {'rodziny': 0, 'operacje': 0, 'fazy': 0, 'fabryki': 0, 'departamenty': 0}
        manifest = []
        for row in rows:
            phase = self.get_phase(row.family, row.operation, row.phase)
            # all_objects: instrukcja usunięta w BGS nie wraca przy ponownym imporcie
            existing = (Document.all_objects.filter(legacy_id=row.legacy_id).first()
                        or Document.all_objects.filter(phase=phase, title__iexact=row.title).first())
            if existing:
                manifest.append(self.manifest_row(row, existing, 'istniał'))
                continue

            document = Document.objects.create(
                title=row.title[:255],
                phase=phase,
                factory=self.get_simple(Factory, 'fabryki', row.factory),
                department=self.get_simple(Department, 'departamenty', row.department),
                created_by=self.user_for(row.added_by) or self.fallback,
                legacy_id=row.legacy_id,
                legacy_path=row.path[:255],
            )
            if row.date:  # created_at/updated_at mają auto_now – oryginalną datę wpisujemy osobno
                Document.objects.filter(pk=document.pk).update(created_at=row.date, updated_at=row.date)
            manifest.append(self.manifest_row(row, document, 'nowy'))
        return manifest

    @staticmethod
    def manifest_row(row: LegacyRow, document, status: str) -> dict:
        return {
            'status': status,
            'numer': document.number,
            'document_id': document.pk,
            'legacy_id': row.legacy_id,
            'rodzina': row.family,
            'operacja': row.operation,
            'faza': row.phase,
            'tytul': document.title,
            'plik': row.filename,
            'sciezka': row.path,
        }

    def get_simple(self, model, label: str, name: str):
        cache_key = (model, key(name))
        if cache_key not in self.cache:
            obj = model.objects.filter(name__iexact=name).first()
            if obj is None:
                obj = model.objects.create(name=name)
                self.created_dicts[label] += 1
            self.cache[cache_key] = obj
        return self.cache[cache_key]

    def get_phase(self, family_name: str, operation_name: str, phase_name: str):
        cache_key = ('phase', key(family_name), key(operation_name), key(phase_name))
        if cache_key in self.cache:
            return self.cache[cache_key]
        family = self.get_simple(Family, 'rodziny', family_name)

        op_key = ('op', family.pk, key(operation_name))
        if op_key not in self.cache:
            operation = Operation.objects.filter(family=family, name__iexact=operation_name).first()
            if operation is None:
                operation = Operation.objects.create(family=family, name=operation_name)
                self.created_dicts['operacje'] += 1
            self.cache[op_key] = operation
        operation = self.cache[op_key]

        phase = Phase.objects.filter(operation=operation, name__iexact=phase_name).first()
        if phase is None:
            phase = Phase.objects.create(operation=operation, name=phase_name)
            self.created_dicts['fazy'] += 1
        self.cache[cache_key] = phase
        return phase

    # --- wyjście -------------------------------------------------------------

    @staticmethod
    def write_manifest(path: str, manifest: list[dict]):
        with open(path, 'w', newline='', encoding='utf-8-sig') as handle:  # BOM – Excel poprawnie pokaże polskie znaki
            writer = csv.DictWriter(handle, fieldnames=list(manifest[0].keys()) if manifest else ['status'],
                                    delimiter=';')
            writer.writeheader()
            writer.writerows(manifest)

    def report(self, rows, latest, superseded, manifest, manifest_path):
        out = self.stdout
        out.write(self.style.WARNING('=== DRY RUN – nic nie zapisano ===') if self.dry_run else '=== Import zakończony ===')
        out.write(f'Wierszy w JSON (z Path): {len(rows)}')
        out.write(f'Dokumentów (najnowsze wersje): {len(latest)}; pominięte starsze wersje i duplikaty: {len(superseded)}')
        out.write(f'Nowe dokumenty: {sum(m["status"] == "nowy" for m in manifest)}; '
                  f'już istniały: {sum(m["status"] == "istniał" for m in manifest)}')
        out.write('Nowe słowniki: ' + ', '.join(f'{k} {v}' for k, v in self.created_dicts.items()))
        out.write(f'Nowe konta ({len(self.created_users)}): '
                  + ', '.join(f'{old} -> {new}' for old, new in self.created_users))
        if superseded:
            out.write('Pominięte starsze wersje i duplikaty:')
            for row in superseded:
                out.write(f'  ID {row.legacy_id}: {row.path}')
        if self.issues:
            out.write(self.style.WARNING(f'Uwagi ({len(self.issues)}):'))
            for issue in self.issues:
                out.write(f'  {issue}')
        if not self.dry_run:
            out.write(self.style.SUCCESS(f'Mapa INS <-> stary Path: {os.path.abspath(manifest_path)}'))
