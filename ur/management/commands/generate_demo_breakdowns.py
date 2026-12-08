"""Generuje realistyczne awarie demonstracyjne (np. do Analizy Warsztatu).

    python manage.py generate_demo_breakdowns --count 600 --start 2026-11-01
    python manage.py generate_demo_breakdowns --clear          # usuwa wszystko, co wygenerowała ta komenda

Awarie demo mają opis z prefiksem [DEMO], maszyny demo alias z prefiksem DEMO-.
Typy zamknięcia i odpowiedzialni są tworzeni tylko wtedy, gdy warsztat nie ma żadnych.
"""
import random
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ur.models import (AdditionalEndingBreakdownInfo, Breakdown, BreakdownMove, ClosingBreakdownTypes, Machine,
                       MachineLineName, ResponsibleForBreakdown, Workshop, WorkshopParticipant)

DEMO_PREFIX = '[DEMO]'
DEMO_ALIAS_PREFIX = 'DEMO-'
PLANT_TZ = ZoneInfo('Europe/Warsaw')

DEFAULT_CLOSING_TYPES = ['Mechanika', 'Automatyka & PLC', 'Pneumatyka i Hydraulika', 'Elektryka',
                         'Obsługa / Przezbrojenia']
DEFAULT_RESPONSIBLE = ['UR – mechanik', 'UR – elektryk', 'Produkcja', 'Dostawca zewnętrzny']

# (nazwa, alias, linia, waga częstości awarii, mnożnik czasu naprawy) – profile pod różne kwadranty matrycy
DEMO_MACHINES = [
    ('Gniazdo Zgrzewania KUKA', 'ROB-03', 'Linia Spawania L-01', 6, 2.6),     # krytyczna
    ('Obrabiarka Tokarska VTL', 'LAT-02', 'Linia Obróbki L-02', 5, 2.0),      # krytyczna
    ('Podajnik Wibracyjny B', 'FEED-02', 'Linia Montażu L-05', 9, 0.5),       # mikrozacięcia
    ('Kartoniarka Końcowa', 'PACK-01', 'Linia Montażu L-05', 6, 0.7),         # mikrozacięcia
    ('Prasa Hydrauliczna 500T', 'PRS-02', 'Linia Pras L-03', 1.5, 3.0),       # ryzyko
    ('Piec Hartowniczy A', 'FURN-01', 'Linia Obróbki Cieplnej L-03', 1, 3.5), # ryzyko
    ('Frezarka CNC 5D', 'CNC-01', 'Linia Obróbki L-02', 1.5, 0.8),            # stabilna
]

# Rozkład czasu naprawy (minuty): udział, zakres
DURATION_PROFILE = [
    (0.58, (3, 20)),
    (0.26, (20, 60)),
    (0.12, (60, 240)),
    (0.04, (240, 600)),
]

DESCRIPTIONS = [
    'Zacięcie detalu na podajniku', 'Błąd czujnika obecności', 'Wyciek oleju z siłownika',
    'Brak ciśnienia powietrza', 'Alarm falownika napędu', 'Zerwany pasek transportera',
    'Błąd komunikacji Profinet', 'Przegrzanie silnika', 'Uszkodzony chwytak', 'Zablokowana oś Z',
    'Wybite zabezpieczenie', 'Hałas łożyska wrzeciona',
]

# Czas pracy zakładu – awarie zgłaszane głównie na zmianach I–III, mniej w weekend
HOUR_WEIGHTS = [2, 1, 1, 1, 1, 2, 5, 7, 8, 8, 7, 6, 6, 7, 8, 8, 7, 6, 5, 5, 4, 4, 3, 2]


class Command(BaseCommand):
    help = 'Generuje awarie demonstracyjne z historią statusów (RP → ST → ED) dla wybranego warsztatu.'

    def add_arguments(self, parser):
        parser.add_argument('--count', type=int, default=600, help='Liczba awarii (domyślnie 600).')
        parser.add_argument('--start', type=date.fromisoformat, default=None,
                            help='Początek okresu RRRR-MM-DD (domyślnie 1. dzień poprzedniego miesiąca).')
        parser.add_argument('--end', type=date.fromisoformat, default=None,
                            help='Koniec okresu RRRR-MM-DD włącznie (domyślnie teraz).')
        parser.add_argument('--workshop', type=int, default=None, help='ID warsztatu (domyślnie pierwszy).')
        parser.add_argument('--open', type=int, default=3, help='Ile najnowszych awarii zostawić w toku.')
        parser.add_argument('--seed', type=int, default=None, help='Ziarno losowania (powtarzalne dane).')
        parser.add_argument('--clear', action='store_true', help='Usuń dane wygenerowane wcześniej i zakończ.')

    def handle(self, *args, **opts):
        # Konsola Windows (cp1252) nie zna polskich znaków – zamiast błędu wypisz zamienniki
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, 'reconfigure'):
                stream.reconfigure(errors='replace')

        workshop = self._workshop(opts['workshop'])

        if opts['clear']:
            self._clear(workshop)
            return

        if opts['count'] < 1:
            raise CommandError('--count musi być dodatni.')

        now = timezone.now()
        start, end = self._period(opts['start'], opts['end'], now)
        rng = random.Random(opts['seed'])

        with transaction.atomic():
            machines = self._machines(workshop)
            closing_types = self._ensure(ClosingBreakdownTypes, workshop, DEFAULT_CLOSING_TYPES)
            responsible = self._ensure(ResponsibleForBreakdown, workshop, DEFAULT_RESPONSIBLE)
            users = [p.user for p in WorkshopParticipant.objects.filter(workshop=workshop).select_related('user')]
            created = self._generate(opts['count'], opts['open'], start, end, now, rng,
                                     machines, closing_types, responsible, users)

        self.stdout.write(self.style.SUCCESS(
            f'Warsztat „{workshop.name}”: wygenerowano {created} awarii '
            f'({start.astimezone(PLANT_TZ):%Y-%m-%d} – {end.astimezone(PLANT_TZ):%Y-%m-%d %H:%M}), '
            f'maszyn: {len(machines)}.'))

    # --- przygotowanie -------------------------------------------------------

    def _workshop(self, workshop_id):
        qs = Workshop.objects.order_by('id')
        workshop = qs.filter(pk=workshop_id).first() if workshop_id else qs.first()
        if not workshop:
            raise CommandError('Nie znaleziono warsztatu.')
        return workshop

    def _period(self, day_from, day_to, now):
        if day_from is None:
            first_this_month = now.astimezone(PLANT_TZ).date().replace(day=1)
            day_from = (first_this_month - timedelta(days=1)).replace(day=1)
        start = datetime.combine(day_from, time.min, tzinfo=PLANT_TZ)
        end = datetime.combine(day_to + timedelta(days=1), time.min, tzinfo=PLANT_TZ) if day_to else now
        end = min(end, now)
        if start >= end:
            raise CommandError('Początek okresu musi być wcześniej niż koniec (i nie w przyszłości).')
        return start, end

    def _ensure(self, model, workshop, names):
        existing = list(model.objects.filter(workshop=workshop))
        if existing:
            return existing
        self.stdout.write(f'Tworzę {model.__name__}: {", ".join(names)}')
        return [model.objects.create(workshop=workshop, name=name) for name in names]

    def _machines(self, workshop):
        """Zwraca listę (maszyna, waga, mnożnik czasu). Brakujące maszyny demo są dokładane."""
        result = []
        for name, alias, line_name, weight, repair in DEMO_MACHINES:
            line, _ = MachineLineName.objects.get_or_create(name=line_name)
            machine, made = Machine.objects.get_or_create(
                workshop=workshop, alias=f'{DEMO_ALIAS_PREFIX}{alias}',
                defaults={'name': name, 'line': line})
            if made:
                self.stdout.write(f'Tworzę maszynę demo {machine.alias}')
            result.append((machine, weight, repair))

        demo_ids = {m.id for m, _, _ in result}
        for machine in Machine.objects.filter(workshop=workshop).exclude(id__in=demo_ids):
            result.append((machine, 2, 1.0))
        return result

    # --- generowanie ---------------------------------------------------------

    def _random_created_at(self, rng, start, end):
        span_days = max(1, (end - start).days + 1)
        for _ in range(50):
            day = start.astimezone(PLANT_TZ).date() + timedelta(days=rng.randrange(span_days))
            if day.weekday() >= 5 and rng.random() < 0.6:  # weekend – mniej zgłoszeń
                continue
            hour = rng.choices(range(24), weights=HOUR_WEIGHTS)[0]
            moment = datetime.combine(day, time(hour, rng.randrange(60), rng.randrange(60)), tzinfo=PLANT_TZ)
            if start <= moment < end:
                return moment
        return start + (end - start) * rng.random()

    @staticmethod
    def _repair_minutes(rng, multiplier):
        share = rng.random()
        for weight, (low, high) in DURATION_PROFILE:
            share -= weight
            if share <= 0:
                break
        return max(2.0, rng.uniform(low, high) * multiplier ** rng.uniform(0.6, 1.0))

    @staticmethod
    def _wait_minutes(rng):
        # Reakcja technika: zwykle kilka–kilkanaście minut, sporadycznie długo
        return rng.uniform(30, 180) if rng.random() < 0.04 else rng.uniform(1, 18)

    def _generate(self, count, keep_open, start, end, now, rng, machines, closing_types, responsible, users):
        weights = [w for _, w, _ in machines]
        # Pareto kategorii – pierwsza najczęstsza
        type_weights = [max(1, len(closing_types) - i) ** 1.6 for i in range(len(closing_types))]
        moments = sorted(self._random_created_at(rng, start, end) for _ in range(count))
        open_from = count - max(0, keep_open)

        breakdowns, moves, plan = [], [], []
        for idx, created_at in enumerate(moments):
            machine, _, repair = rng.choices(machines, weights=weights)[0]
            breakdowns.append(Breakdown(
                machine=machine,
                reporter=rng.choice(users) if users else None,
                priority=rng.choices([c for c, _ in Breakdown.Priority.choices], weights=[80, 15, 5])[0],
                description=f'{DEMO_PREFIX} {rng.choice(DESCRIPTIONS)}',
            ))
            plan.append((created_at, repair, idx >= open_from))

        Breakdown.objects.bulk_create(breakdowns)  # auto_now_add nadpisze created_at – poprawiamy niżej
        for bd, (created_at, _, _) in zip(breakdowns, plan):
            bd.created_at = created_at
        Breakdown.objects.bulk_update(breakdowns, ['created_at'], batch_size=500)

        endings = []
        for bd, (created_at, repair, force_open) in zip(breakdowns, plan):
            technician = rng.choice(users) if users else None
            moves.append(BreakdownMove(breakdown=bd, user=bd.reporter, status=BreakdownMove.Status.REPORTED))
            started_at = created_at + timedelta(minutes=self._wait_minutes(rng))
            ended_at = started_at + timedelta(minutes=self._repair_minutes(rng, repair))

            stamps = [created_at]
            if started_at < now and not (force_open and rng.random() < 0.3):
                moves.append(BreakdownMove(breakdown=bd, user=technician, status=BreakdownMove.Status.STARTED))
                stamps.append(started_at)
                if ended_at < now and not force_open:
                    moves.append(BreakdownMove(breakdown=bd, user=technician, status=BreakdownMove.Status.ENDED,
                                               description='Naprawiono'))
                    stamps.append(ended_at)
                    endings.append(AdditionalEndingBreakdownInfo(
                        breakdown=bd,
                        closing_breakdown_type=rng.choices(closing_types, weights=type_weights)[0],
                        responsible_for_breakdown=rng.choice(responsible),
                    ))
            bd._demo_stamps = stamps

        BreakdownMove.objects.bulk_create(moves, batch_size=1000)
        AdditionalEndingBreakdownInfo.objects.bulk_create(endings, batch_size=1000)

        # Ruchy wracają z bulk_create w kolejności utworzenia – przypisujemy im właściwe czasy
        stamp_iter = iter(stamp for bd in breakdowns for stamp in bd._demo_stamps)
        for move in moves:
            move.created_at = next(stamp_iter)
        BreakdownMove.objects.bulk_update(moves, ['created_at'], batch_size=1000)
        return len(breakdowns)

    # --- sprzątanie ----------------------------------------------------------

    def _clear(self, workshop):
        with transaction.atomic():
            deleted_bd, _ = Breakdown.objects.filter(
                machine__workshop=workshop, description__startswith=DEMO_PREFIX).delete()
            demo_machines = Machine.objects.filter(workshop=workshop, alias__startswith=DEMO_ALIAS_PREFIX)
            machine_count = demo_machines.count()
            demo_machines.delete()
        self.stdout.write(self.style.SUCCESS(
            f'Usunięto obiekty awarii demo ({deleted_bd} rekordów łącznie z historią) i {machine_count} maszyn demo. '
            'Typy zamknięcia i odpowiedzialni zostają.'))
