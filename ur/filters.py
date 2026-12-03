from django_filters import rest_framework as filters
from django.db import models
from django.db.models import Subquery, OuterRef

from .models import Breakdown, BreakdownMove
from user.models import CustomUser


class NumberInFilter(filters.BaseInFilter, filters.NumberFilter):
    """Kilka liczb po przecinku: ?department=1,3"""


class BreakdownFilter(filters.FilterSet):
    date_range = filters.DateTimeFromToRangeFilter(field_name='created_at', label='Data zgłoszenia (od-do)')

    status = filters.ChoiceFilter(
        choices=BreakdownMove.Status.choices,
        method='filter_by_last_status',
        label='Zawiera status w historii'
    )

    technician = filters.ModelChoiceFilter(
        field_name='history__user',
        queryset=CustomUser.objects.all(),
        label='Serwisant biorący udział'
    )

    search = filters.CharFilter(method='filter_by_all_descriptions', label='Szukaj w opisach')
    close_type = filters.NumberFilter(field_name='additional__closing_breakdown_type__id')
    responsible = filters.NumberFilter(field_name='additional__responsible_for_breakdown__id')

    line = filters.NumberFilter(field_name='machine__line_id', label='Linia (ID)')
    line_name = filters.CharFilter(field_name='machine__line__name', lookup_expr='icontains', label='Linia (nazwa)')
    # Zawężenie do wybranych departamentów (w obrębie zakresu użytkownika – warsztatu albo jego departamentów)
    department = NumberInFilter(field_name='machine__department_id', lookup_expr='in', label='Departamenty (ID po przecinku)')

    class Meta:
        model = Breakdown
        fields = ['priority', 'reporter', 'machine', 'close_type', 'responsible', 'line', 'line_name', 'department']

    def filter_by_all_descriptions(self, queryset, name, value):
        q = (
            models.Q(description__icontains=value) |
            models.Q(history__description__icontains=value) |
            models.Q(reporter__first_name__icontains=value) |
            models.Q(reporter__last_name__icontains=value) |
            models.Q(reporter__username__icontains=value) |
            models.Q(machine__line__name__icontains=value)
        )
        clean_val = value.lstrip('#').strip()
        if clean_val.isdigit():
            q |= models.Q(pk=int(clean_val))
        return queryset.filter(q).distinct()

    def filter_by_last_status(self, queryset, name, value):
        latest_status_subquery = BreakdownMove.objects.filter(
            breakdown=OuterRef('pk')
        ).order_by('-created_at').values('status')[:1]

        return queryset.annotate(
            last_status_val=Subquery(latest_status_subquery)
        ).filter(last_status_val=value)


class BreakdownMoveFilter(filters.FilterSet):
    date = filters.DateTimeFromToRangeFilter(field_name='created_at', label='Data zgłoszenia (od-do)')
    machine = filters.NumberFilter(field_name='breakdown__machine__id')
    department = filters.NumberFilter(field_name='breakdown__machine__department__id')
    line = filters.NumberFilter(field_name='breakdown__machine__line_id', label='Linia (ID)')

    class Meta:
        model = BreakdownMove
        fields = ['status', 'machine', 'department', 'line', 'user']