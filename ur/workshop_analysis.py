"""Analiza Warsztatu – wspólne zapytania dla wykresów (każdy wykres to osobny endpoint).

Okres: ?range=24h|7d|30d|1y albo ?date_from=RRRR-MM-DD&date_to=RRRR-MM-DD (oba dni włącznie, czas zakładu).
Awaria należy do okresu, jeśli została zgłoszona w jego trakcie (created_at).
Czas trwania = od zgłoszenia do zakończenia (ED); niezakończone liczone do chwili zapytania.
"""
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import (Avg, Case, Count, DateTimeField, DurationField, ExpressionWrapper, F, OuterRef, Q,
                              Subquery, Sum, Value, When, CharField)
from django.db.models.functions import Coalesce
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


def parse_period(params, now: datetime | None = None) -> AnalysisPeriod:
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


def analysis_breakdowns(workshop, period: AnalysisPeriod):
    """Awarie warsztatu zgłoszone w okresie, z adnotacjami ended_at i duration.

    Bez warsztatu zwraca pusty zbiór, ale z tymi samymi adnotacjami – agregacje dalej działają."""
    ended_at = (BreakdownMove.objects
                .filter(breakdown=OuterRef('pk'), status=BreakdownMove.Status.ENDED)
                .order_by('created_at')
                .values('created_at')[:1])

    qs = (Breakdown.objects
          .filter(machine__workshop=workshop, created_at__gte=period.start, created_at__lt=period.end)
          .annotate(ended_at=Subquery(ended_at, output_field=DateTimeField()))
          .annotate(duration=ExpressionWrapper(
              Coalesce(F('ended_at'), Value(period.now, output_field=DateTimeField())) - F('created_at'),
              output_field=DurationField(),
          )))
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
