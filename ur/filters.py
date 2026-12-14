from django_filters import rest_framework as filters
import re
import unicodedata

from django.db import models
from django.db.models import CharField, Exists, Func, OuterRef, Subquery, Value
from django.db.models.functions import Concat, Lower

from .models import Breakdown, BreakdownMove
from user.models import CustomUser


# Spacje, myślniki, podkreślenia, kropki, ukośniki – pomijane w nazwie maszyny („fvt6” = „FVT 6”).
# Wzorzec SQL celowo bez backslashy: django-querycount (DEBUG) wkleja treść SQL do re.sub
# jako tekst zastępczy, a „\s” wywala tam „bad escape”.
SEARCH_SEPARATORS = r'[\s_./-]+'
SQL_SEARCH_SEPARATORS = '[[:space:]_./-]+'
_PL_FROM = 'ąćęłńóśźżĄĆĘŁŃÓŚŹŻ'
_PL_TO = 'acelnoszzacelnoszz'


def normalize_search_text(text):
    """Jak na froncie: małe litery bez polskich znaków – „Wytłaczarka” → „wytlaczarka”."""
    text = unicodedata.normalize('NFD', text.lower().replace('ł', 'l'))
    return ''.join(c for c in text if not unicodedata.combining(c))


def _sql_normalize(expr):
    return Func(Lower(expr), Value(_PL_FROM), Value(_PL_TO), function='TRANSLATE', output_field=CharField())


def _sql_compact(expr):
    return Func(expr, Value(SQL_SEARCH_SEPARATORS), Value(''), Value('g'),
                function='REGEXP_REPLACE', output_field=CharField())


def _join(*fields):
    parts = []
    for f in fields:
        parts += [models.F(f), Value(' ')]
    return Concat(*parts, output_field=CharField())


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
        """
        Sprytne wyszukiwanie – jak wyszukiwarka maszyn przy zgłaszaniu:
        każde słowo musi wystąpić gdziekolwiek (opisy, zgłaszający, maszyna, alias, nr SIGIP, linia,
        typ zamknięcia, odpowiedzialny), w dowolnej kolejności, także w środku wyrazu,
        bez względu na wielkość liter i polskie znaki; w maszynie/linii także bez spacji i myślników
        („fvt6” = „FVT 6”). Sama liczba (lub #liczba) trafia też w numer zgłoszenia.
        """
        tokens = normalize_search_text(value).split()
        if not tokens:
            return queryset

        machine_text = _sql_normalize(_join('machine__name', 'machine__alias', 'machine__sigip_num',
                                            'machine__line__name'))
        queryset = queryset.annotate(
            _search_text=_sql_normalize(_join(
                'description',
                'reporter__first_name', 'reporter__last_name', 'reporter__username',
                'additional__closing_breakdown_type__name',
                'additional__responsible_for_breakdown__name',
            )),
            _search_machine=machine_text,
            _search_machine_compact=_sql_compact(machine_text),
        )

        for token in tokens:
            compact = re.sub(SEARCH_SEPARATORS, '', token)
            history_hit = (BreakdownMove.objects
                           .filter(breakdown=OuterRef('pk'))
                           .annotate(_norm=_sql_normalize(models.F('description')))
                           .filter(_norm__contains=token))
            q = (models.Q(_search_text__contains=token) |
                 models.Q(_search_machine__contains=token) |
                 Exists(history_hit))
            if compact:
                q |= models.Q(_search_machine_compact__contains=compact)
            number = token.lstrip('#')
            if number.isdigit():
                q |= models.Q(pk=int(number))
            queryset = queryset.filter(q)
        return queryset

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