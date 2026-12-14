"""Analiza Warsztatu – wspólne zapytania dla wykresów (każdy wykres to osobny endpoint).

Okres: ?range=24h|7d|30d|1y albo ?date_from=RRRR-MM-DD&date_to=RRRR-MM-DD (oba dni włącznie, czas zakładu).
Awaria należy do okresu, jeśli została zgłoszona w jego trakcie (created_at).
Czas trwania = od zgłoszenia do zakończenia (ED); niezakończone liczone do chwili zapytania.
Okres nie zaczyna się wcześniej niż start systemu (settings.UR_ANALYSIS_START_DATE): przed nim nie ma
danych, więc np. „1 rok” przy 20 dniach historii zawyżałby MTBF i dostępność czasem bez zgłoszeń.
"""
from bisect import bisect_right
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import (Avg, Case, Count, DateTimeField, DurationField, ExpressionWrapper, F, OuterRef, Q,
                              Subquery, Sum, Value, When, CharField)
from django.db.models.functions import Coalesce
from django.conf import settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import Breakdown, BreakdownMove

# Zakład pracuje w czasie polskim – własny zakres dat liczymy od północy do północy czasu lokalnego
PLANT_TZ = ZoneInfo('Europe/Warsaw')

RANGE_DELTAS = {
    '24h': timedelta(hours=24),
    '7d': timedelta(days=7),
    '30d': timedelta(days=30),
    '1y': timedelta(days=365),
}
DEFAULT_RANGE = '24h'

# Przedziały czasu trwania awarii: (id, górna granica włącznie); ostatni bez granicy
DURATION_BUCKETS = [
    ('micro', timedelta(minutes=20)),
    ('short', timedelta(hours=1)),
    ('medium', timedelta(hours=4)),
    ('critical', None),
]


@dataclass(frozen=True)
class AnalysisPeriod:
    start: datetime
    end: datetime
    now: datetime


def _parse_date(value: str, field: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise ValidationError({field: 'Niepoprawna data, oczekiwany format RRRR-MM-DD.'})


def system_start() -> datetime | None:
    """Północ (czas zakładu) dnia startu systemu; None = bez ograniczenia."""
    value = getattr(settings, 'UR_ANALYSIS_START_DATE', None)
    if not value:
        return None
    day = value if isinstance(value, date) else date.fromisoformat(str(value))
    return datetime.combine(day, time.min, tzinfo=PLANT_TZ)


def _clamp_to_system_start(period: AnalysisPeriod) -> AnalysisPeriod:
    start = system_start()
    if start is None or period.start >= start:
        return period
    # Cały zakres sprzed startu systemu – pusty okres zamiast odwróconego
    return AnalysisPeriod(start=min(start, period.end), end=period.end, now=period.now)


def parse_period(params, now: datetime | None = None) -> AnalysisPeriod:
    return _clamp_to_system_start(_parse_requested_period(params, now))


def _parse_requested_period(params, now: datetime | None = None) -> AnalysisPeriod:
    now = now or timezone.now()
    date_from, date_to = params.get('date_from'), params.get('date_to')

    if date_from or date_to:
        if not (date_from and date_to):
            raise ValidationError({'date_from': 'Podaj obie daty: date_from i date_to.'})
        day_from = _parse_date(date_from, 'date_from')
        day_to = _parse_date(date_to, 'date_to')
        if day_from > day_to:
            raise ValidationError({'date_from': 'Data początkowa nie może być późniejsza niż końcowa.'})
        start = datetime.combine(day_from, time.min, tzinfo=PLANT_TZ)
        end = datetime.combine(day_to + timedelta(days=1), time.min, tzinfo=PLANT_TZ)
        return AnalysisPeriod(start=start, end=min(end, now), now=now)

    range_key = params.get('range') or DEFAULT_RANGE
    if range_key not in RANGE_DELTAS:
        raise ValidationError({'range': f"Dozwolone zakresy: {', '.join(RANGE_DELTAS)}."})
    return AnalysisPeriod(start=now - RANGE_DELTAS[range_key], end=now, now=now)


def _with_repair_times(qs, period: AnalysisPeriod):
    """Dokleja ended_at (pierwsze ED) i duration (do ED, a dla otwartych do chwili zapytania)."""
    ended_at = (BreakdownMove.objects
                .filter(breakdown=OuterRef('pk'), status=BreakdownMove.Status.ENDED)
                .order_by('created_at')
                .values('created_at')[:1])
    return (qs
            .annotate(ended_at=Subquery(ended_at, output_field=DateTimeField()))
            .annotate(duration=ExpressionWrapper(
                Coalesce(F('ended_at'), Value(period.now, output_field=DateTimeField())) - F('created_at'),
                output_field=DurationField(),
            )))


def analysis_breakdowns(workshop, period: AnalysisPeriod):
    """Awarie warsztatu zgłoszone w okresie, z adnotacjami ended_at i duration.

    Bez warsztatu zwraca pusty zbiór, ale z tymi samymi adnotacjami – agregacje dalej działają."""
    qs = _with_repair_times(
        Breakdown.objects.filter(machine__workshop=workshop, created_at__gte=period.start, created_at__lt=period.end),
        period,
    )
    return qs if workshop is not None else qs.none()


def minutes(value: timedelta | None) -> float:
    return round(value.total_seconds() / 60, 1) if value else 0.0


def hours(value: timedelta | None) -> float:
    return round(value.total_seconds() / 3600, 1) if value else 0.0


def percentage(part: int, total: int) -> float:
    return round(part * 100 / total, 1) if total else 0.0


def category_pareto(qs):
    """Pareto kategorii zamknięcia (ClosingBreakdownTypes). Kategorię ma tylko zakończona awaria."""
    rows = (qs.filter(ended_at__isnull=False)
            .values('additional__closing_breakdown_type_id', 'additional__closing_breakdown_type__name')
            .annotate(count=Count('id'), total=Sum('duration'), avg=Avg('duration'))
            .order_by('-count', 'additional__closing_breakdown_type__name'))

    items = [{
        'id': row['additional__closing_breakdown_type_id'],
        'name': row['additional__closing_breakdown_type__name'] or 'Bez kategorii',
        'count': row['count'],
        'duration_hours': hours(row['total']),
        'avg_duration_minutes': minutes(row['avg']),
    } for row in rows]

    total_count = sum(i['count'] for i in items)
    for item in items:
        item['percentage'] = percentage(item['count'], total_count)

    return {
        'total_count': total_count,
        'total_duration_hours': round(sum(i['duration_hours'] for i in items), 1),
        'open_count': qs.filter(ended_at__isnull=True).count(),
        'items': items,
    }


def duration_buckets(qs):
    """Rozkład awarii wg czasu trwania – zawsze 4 przedziały, w stałej kolejności."""
    bucket_case = Case(
        *[When(duration__lte=limit, then=Value(bucket_id)) for bucket_id, limit in DURATION_BUCKETS if limit],
        default=Value(DURATION_BUCKETS[-1][0]),
        output_field=CharField(),
    )
    rows = {row['bucket']: row for row in (qs.annotate(bucket=bucket_case)
                                           .values('bucket')
                                           .annotate(count=Count('id'), total=Sum('duration'), avg=Avg('duration'))
                                           .order_by())}

    total_count = sum(row['count'] for row in rows.values())
    items = []
    for bucket_id, _ in DURATION_BUCKETS:
        row = rows.get(bucket_id, {})
        count = row.get('count', 0)
        items.append({
            'id': bucket_id,
            'count': count,
            'percentage': percentage(count, total_count),
            'total_duration_hours': hours(row.get('total')),
            'avg_duration_minutes': minutes(row.get('avg')),
        })
    return {'total_count': total_count, 'items': items}


def machine_stats(qs):
    """Statystyki per maszyna: MTTR tylko z zakończonych awarii, przestój ze wszystkich."""
    ended = Q(ended_at__isnull=False)
    return (qs.values('machine_id', 'machine__name', 'machine__alias', 'machine__line__name')
            .annotate(
                breakdown_count=Count('id'),
                open_count=Count('id', filter=~ended),
                mttr=Avg('duration', filter=ended),
                downtime=Sum('duration'),
            ))


def serialize_machine_row(row):
    return {
        'machine_id': row['machine_id'],
        'name': row['machine__name'],
        'alias': row['machine__alias'],
        'line': row['machine__line__name'],
        'breakdown_count': row['breakdown_count'],
        'open_count': row['open_count'],
        'mttr_minutes': minutes(row['mttr']) if row['mttr'] is not None else None,
        'downtime_minutes': round(minutes(row['downtime'])),
        'downtime_hours': hours(row['downtime']),
    }


def _merged_seconds(intervals) -> float:
    """Suma długości przedziałów po scaleniu nakładających się (dwie awarie naraz to jeden postój)."""
    total, current_start, current_end = 0.0, None, None
    for start, end in sorted(intervals):
        if current_end is None or start > current_end:
            if current_end is not None:
                total += (current_end - current_start).total_seconds()
            current_start, current_end = start, end
        else:
            current_end = max(current_end, end)
    if current_end is not None:
        total += (current_end - current_start).total_seconds()
    return total


def machine_reliability(workshop, period: AnalysisPeriod):
    """MTBF i MTTR per maszyna przy pracy 24/7 (czas kalendarzowy).

    MTBF = (długość okresu − przestój maszyny w okresie) / liczba awarii zgłoszonych w okresie.
    Przestój jest przycinany do okresu (awaria sprzed okresu, trwająca w nim, też zabiera czas pracy)
    i scalany, gdy awarie na jednej maszynie się nakładają. Maszyny bez awarii w okresie są pomijane –
    ich MTBF jest nieokreślony (dłuższy niż cały okres).
    MTTR = średnio od zgłoszenia do ED, tylko z awarii zgłoszonych w okresie i zakończonych.
    """
    if workshop is None:
        return []
    return _reliability_items(Breakdown.objects.filter(machine__workshop=workshop), period)


def _reliability_items(breakdowns, period: AnalysisPeriod):
    """Wspólne liczenie MTBF/MTTR dla matrycy warsztatu i karty pojedynczej maszyny – jedna definicja."""
    rows = (_with_repair_times(breakdowns.filter(created_at__lt=period.end), period)
            .filter(Q(ended_at__isnull=True) | Q(ended_at__gt=period.start))
            .values('machine_id', 'machine__name', 'machine__alias', 'machine__line__name', 'created_at', 'ended_at'))

    machines = {}
    for row in rows:
        m = machines.setdefault(row['machine_id'], {
            'row': row, 'intervals': [], 'failures': 0, 'open': 0, 'repair_seconds': [],
        })
        end = row['ended_at'] or period.now
        m['intervals'].append((max(row['created_at'], period.start), min(end, period.end)))
        if row['created_at'] >= period.start:
            m['failures'] += 1
            if row['ended_at'] is None:
                m['open'] += 1
            else:
                m['repair_seconds'].append((row['ended_at'] - row['created_at']).total_seconds())

    period_seconds = (period.end - period.start).total_seconds()
    items = []
    for machine_id, m in machines.items():
        if not m['failures']:
            continue
        downtime = min(_merged_seconds(m['intervals']), period_seconds)
        uptime = period_seconds - downtime
        repairs = m['repair_seconds']
        row = m['row']
        items.append({
            'machine_id': machine_id,
            'name': row['machine__name'],
            'alias': row['machine__alias'],
            'line': row['machine__line__name'],
            'breakdown_count': m['failures'],
            'open_count': m['open'],
            'mtbf_hours': round(uptime / m['failures'] / 3600, 1),
            'mttr_minutes': round(sum(repairs) / len(repairs) / 60, 1) if repairs else None,
            'uptime_hours': round(uptime / 3600, 1),
            'downtime_hours': round(downtime / 3600, 1),
        })
    return items


def period_hours(period: AnalysisPeriod) -> float:
    return round((period.end - period.start).total_seconds() / 3600, 1)


# --- Podsumowanie (kafelki KPI) i trendy -----------------------------------------------------------

# Okres do tylu godzin pokazujemy w trendach godzinowo, dłuższy – dziennie
HOURLY_TREND_MAX_HOURS = 48
MAX_TREND_BUCKETS = 400


def _downtime_intervals(workshop, period: AnalysisPeriod) -> dict[int, list[tuple[datetime, datetime]]]:
    """Przestoje per maszyna przycięte do okresu i scalone (dwie awarie naraz na maszynie = jeden postój).
    Liczą się też awarie zgłoszone przed okresem, jeśli trwały w jego trakcie – jak przy MTBF."""
    rows = (_with_repair_times(Breakdown.objects.filter(machine__workshop=workshop, created_at__lt=period.end), period)
            .filter(Q(ended_at__isnull=True) | Q(ended_at__gt=period.start))
            .values_list('machine_id', 'created_at', 'ended_at'))
    raw: dict[int, list] = {}
    for machine_id, created_at, ended_at in rows:
        start, end = max(created_at, period.start), min(ended_at or period.now, period.end)
        if end > start:
            raw.setdefault(machine_id, []).append((start, end))

    merged = {}
    for machine_id, intervals in raw.items():
        out = []
        for start, end in sorted(intervals):
            if out and start <= out[-1][1]:
                out[-1] = (out[-1][0], max(out[-1][1], end))
            else:
                out.append((start, end))
        merged[machine_id] = out
    return merged


def workshop_summary(workshop, period: AnalysisPeriod):
    """Kafelki KPI: awarie w okresie, w toku teraz, przestój, MTTR, udział mikroprzestojów, dostępność."""
    if workshop is None:
        return {'total_count': 0, 'open_count': 0, 'downtime_hours': 0.0, 'mttr_minutes': None,
                'micro_percentage': 0.0, 'availability_percentage': None, 'machine_count': 0}

    qs = analysis_breakdowns(workshop, period)
    total = qs.count()
    mttr = qs.filter(ended_at__isnull=False).aggregate(avg=Avg('duration'))['avg']
    micro = qs.filter(duration__lte=DURATION_BUCKETS[0][1]).count()
    # „W toku” to stan bieżący warsztatu, niezależnie od wybranego okresu
    open_now = (_with_repair_times(Breakdown.objects.filter(machine__workshop=workshop), period)
                .filter(ended_at__isnull=True).count())

    downtime_seconds = sum((end - start).total_seconds()
                           for intervals in _downtime_intervals(workshop, period).values()
                           for start, end in intervals)
    machine_count = workshop.machines.count()
    capacity_seconds = machine_count * (period.end - period.start).total_seconds()
    availability = (round(max(0.0, 100 * (1 - downtime_seconds / capacity_seconds)), 1)
                    if capacity_seconds > 0 else None)

    return {
        'total_count': total,
        'open_count': open_now,
        'downtime_hours': round(downtime_seconds / 3600, 1),
        'mttr_minutes': minutes(mttr) if mttr is not None else None,
        'micro_percentage': percentage(micro, total),
        'availability_percentage': availability,
        'machine_count': machine_count,
    }


def _trend_buckets(period: AnalysisPeriod) -> tuple[str, list[datetime]]:
    """Początki przedziałów trendu w czasie zakładu: pełne godziny albo północe, od początku okresu."""
    hourly = (period.end - period.start) <= timedelta(hours=HOURLY_TREND_MAX_HOURS)
    local_start = period.start.astimezone(PLANT_TZ)
    starts = []
    if hourly:
        current = local_start.replace(minute=0, second=0, microsecond=0)
        while current < period.end and len(starts) < MAX_TREND_BUCKETS:
            starts.append(current)
            current = (current + timedelta(hours=1)).astimezone(PLANT_TZ)
    else:
        day = local_start.date()
        while len(starts) < MAX_TREND_BUCKETS:
            current = datetime.combine(day, time.min, tzinfo=PLANT_TZ)  # zmiana czasu: zawsze północ lokalna
            if current >= period.end:
                break
            starts.append(current)
            day += timedelta(days=1)
    return ('hour' if hourly else 'day'), starts


def workshop_trend(workshop, period: AnalysisPeriod):
    """Trend per godzina/dzień: średni czas oczekiwania na technika i przestój.

    Oczekiwanie = od zgłoszenia do pierwszej reakcji technika (rozpoczęcie naprawy albo zakończenie),
    przypisane do przedziału zgłoszenia; awarie bez reakcji nie wchodzą do średniej.
    Przestój = przestoje maszyn (przycięte, scalone per maszyna) rozłożone na przedziały."""
    granularity, starts = _trend_buckets(period)
    if not starts:
        return {'granularity': granularity, 'items': []}
    bounds = starts[1:] + [period.end]
    downtime = [0.0] * len(starts)
    waits: list[list[float]] = [[] for _ in starts]

    def bucket_index(moment):
        return max(0, bisect_right(starts, moment) - 1)

    if workshop is not None:
        for intervals in _downtime_intervals(workshop, period).values():
            for start, end in intervals:
                i = bucket_index(start)
                while i < len(starts) and starts[i] < end:
                    overlap = (min(end, bounds[i]) - max(start, starts[i])).total_seconds()
                    if overlap > 0:
                        downtime[i] += overlap
                    i += 1

        first_reaction = (BreakdownMove.objects
                          .filter(breakdown=OuterRef('pk'),
                                  status__in=[BreakdownMove.Status.STARTED, BreakdownMove.Status.ENDED])
                          .order_by('created_at')
                          .values('created_at')[:1])
        rows = (Breakdown.objects
                .filter(machine__workshop=workshop, created_at__gte=period.start, created_at__lt=period.end)
                .annotate(reacted_at=Subquery(first_reaction, output_field=DateTimeField()))
                .filter(reacted_at__isnull=False)
                .values_list('created_at', 'reacted_at'))
        for created_at, reacted_at in rows:
            waits[bucket_index(created_at)].append(max(0.0, (reacted_at - created_at).total_seconds() / 60))

    return {
        'granularity': granularity,
        'items': [{
            'start': start,
            'wait_minutes': round(sum(w) / len(w), 1) if w else None,
            'wait_count': len(w),
            'downtime_minutes': round(downtime[i] / 60, 1),
        } for i, (start, w) in enumerate(zip(starts, waits))],
    }


# --- KPI pojedynczej maszyny (karta Analizy Maszyny) ------------------------------------------------

def _parse_datetime(value: str, field: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
    except ValueError:
        raise ValidationError({field: 'Niepoprawna data, oczekiwany format ISO 8601.'})
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=PLANT_TZ)


def parse_datetime_period(params, now: datetime | None = None) -> AnalysisPeriod:
    """Dowolny przedział z godziną (?date_from=…&date_to=… w ISO 8601) – karta maszyny ma też 90 min i zmianę.
    Koniec nie później niż teraz, początek nie wcześniej niż start systemu – jak w Analizie Warsztatu."""
    now = now or timezone.now()
    date_from, date_to = params.get('date_from'), params.get('date_to')
    if not (date_from and date_to):
        raise ValidationError({'date_from': 'Podaj obie daty: date_from i date_to.'})
    start = _parse_datetime(date_from, 'date_from')
    end = min(_parse_datetime(date_to, 'date_to'), now)
    if start >= end:
        raise ValidationError({'date_from': 'Data początkowa musi być wcześniejsza niż końcowa.'})
    return _clamp_to_system_start(AnalysisPeriod(start=start, end=end, now=now))


def machine_kpi(machine, period: AnalysisPeriod):
    """MTBF/MTTR maszyny liczone tą samą funkcją co matryca warsztatu – liczby muszą się zgadzać.
    Bez awarii w okresie MTBF jest nieokreślony (null), a nie „cały okres”."""
    items = _reliability_items(Breakdown.objects.filter(machine=machine), period)
    item = items[0] if items else None
    return {
        'machine_id': machine.id,
        'machine_name': machine.name,
        'phase_id': machine.phase_id,
        'alias': machine.alias,
        'sigip_num': machine.sigip_num,
        'total_failures': item['breakdown_count'] if item else 0,
        'resolved_failures': (item['breakdown_count'] - item['open_count']) if item else 0,
        'mttr_minutes': item['mttr_minutes'] if item else None,
        'mtbf_hours': item['mtbf_hours'] if item else None,
        'downtime_hours': item['downtime_hours'] if item else 0.0,
        'period_hours': period_hours(period),
    }
