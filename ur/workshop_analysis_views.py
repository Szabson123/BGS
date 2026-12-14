from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from .mixins import CurrentWorkshopMixin
from .permissions import CanViewWorkshopAnalysis
from .workshop_analysis import (analysis_breakdowns, category_pareto, duration_buckets, machine_reliability,
                                machine_stats, parse_period, period_hours, serialize_machine_row,
                                workshop_summary, workshop_trend, machine_kpi, parse_datetime_period)

DEFAULT_MACHINE_LIMIT = 10
MAX_MACHINE_LIMIT = 50


class WorkshopAnalysisView(CurrentWorkshopMixin, APIView):
    """Baza endpointów Analizy Warsztatu: aktualny warsztat użytkownika + okres z query params."""
    permission_classes = [IsAuthenticated, CanViewWorkshopAnalysis]

    def build(self, qs, request):
        raise NotImplementedError

    def get(self, request):
        period = parse_period(request.query_params)
        qs = analysis_breakdowns(self.get_workshop(), period)
        return Response({
            'date_from': period.start,
            'date_to': period.end,
            **self.build(qs, request),
        })


class FailureCategoriesView(WorkshopAnalysisView):
    """GET /ur/workshop-analysis/categories/ – Pareto kategorii zamknięcia awarii."""

    def build(self, qs, request):
        return category_pareto(qs)


class DurationBucketsView(WorkshopAnalysisView):
    """GET /ur/workshop-analysis/duration-buckets/ – rozkład awarii wg czasu trwania."""

    def build(self, qs, request):
        return duration_buckets(qs)


def machine_limit(request) -> int:
    raw = request.query_params.get('limit', DEFAULT_MACHINE_LIMIT)
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        raise ValidationError({'limit': 'Limit musi być liczbą.'})
    return max(1, min(limit, MAX_MACHINE_LIMIT))


class MachineMttrRankingView(WorkshopAnalysisView):
    """GET /ur/workshop-analysis/machines/mttr/ – maszyny z najdłuższym średnim czasem naprawy."""

    def build(self, qs, request):
        rows = (machine_stats(qs)
                .filter(mttr__isnull=False)
                .order_by('-mttr', 'machine__name')[:machine_limit(request)])
        return {'items': [serialize_machine_row(row) for row in rows]}


class MachineDowntimeRankingView(WorkshopAnalysisView):
    """GET /ur/workshop-analysis/machines/downtime/ – maszyny z największym łącznym przestojem."""

    def build(self, qs, request):
        rows = machine_stats(qs).order_by('-downtime', 'machine__name')[:machine_limit(request)]
        return {'items': [serialize_machine_row(row) for row in rows]}


class MachineReliabilityView(CurrentWorkshopMixin, APIView):
    """Baza dla MTBF: liczy na przestoju przyciętym do okresu, więc nie używa analysis_breakdowns."""
    permission_classes = [IsAuthenticated, CanViewWorkshopAnalysis]

    def select(self, items, request):
        raise NotImplementedError

    def get(self, request):
        period = parse_period(request.query_params)
        items = machine_reliability(self.get_workshop(), period)
        return Response({
            'date_from': period.start,
            'date_to': period.end,
            'period_hours': period_hours(period),
            'items': self.select(items, request),
        })


class MachineMtbfRankingView(MachineReliabilityView):
    """GET /ur/workshop-analysis/machines/mtbf/ – maszyny psujące się najczęściej (najkrótszy MTBF)."""

    def select(self, items, request):
        items.sort(key=lambda i: (i['mtbf_hours'], i['name']))
        return items[:machine_limit(request)]


class MachineMatrixView(MachineReliabilityView):
    """GET /ur/workshop-analysis/machines/matrix/ – matryca MTBF × MTTR, wszystkie maszyny z awariami w okresie."""

    def select(self, items, request):
        items.sort(key=lambda i: i['name'])
        return items


class WorkshopPeriodView(CurrentWorkshopMixin, APIView):
    """Baza dla podsumowania i trendów – liczą przestój przycięty do okresu, jak MTBF."""
    permission_classes = [IsAuthenticated, CanViewWorkshopAnalysis]
    compute = None

    def get(self, request):
        period = parse_period(request.query_params)
        return Response({
            'date_from': period.start,
            'date_to': period.end,
            **type(self).compute(self.get_workshop(), period),
        })


class WorkshopSummaryView(WorkshopPeriodView):
    """GET /ur/workshop-analysis/summary/ – kafelki KPI (awarie, w toku, przestój, MTTR, mikroprzestoje, dostępność)."""
    compute = workshop_summary


class WorkshopTrendView(WorkshopPeriodView):
    """GET /ur/workshop-analysis/trend/ – czas oczekiwania na technika i przestój per godzina/dzień."""
    compute = workshop_trend


class MachineKpiView(APIView):
    """GET /ur/machines/<id>/kpi/?date_from=…&date_to=… – MTBF/MTTR karty maszyny.

    Ta sama definicja co matryca w Analizie Warsztatu (wcześniej liczył to osobno mikroserwis).
    Dostęp jak do historii awarii maszyny (breakdown-to-machine): każdy zalogowany."""
    permission_classes = [IsAuthenticated]

    def get(self, request, machine_id):
        from .models import Machine
        machine = get_object_or_404(Machine, pk=machine_id)
        period = parse_datetime_period(request.query_params)
        return Response({'date_from': period.start, 'date_to': period.end, **machine_kpi(machine, period)})
