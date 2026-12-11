from django.db import transaction
from django.utils import timezone
from rest_framework import status, viewsets
from rest_framework.decorators import action
from rest_framework.response import Response

from .permissions import CanManagePriorityWindows
from .priority_window_serializers import MachinePriorityWindowSerializer
from .serializers import MachineSerializer
from .priority_windows import (lines_in_scope, machines_in_scope, raise_open_breakdowns, sets_global_windows,
                               user_workshops, windows_in_scope)


class MachinePriorityWindowViewSet(viewsets.ModelViewSet):
    """Okna priorytetu maszyn/linii. Filtr: ?state=active|upcoming|ended."""
    serializer_class = MachinePriorityWindowSerializer
    permission_classes = [CanManagePriorityWindows]
    pagination_class = None

    def get_queryset(self):
        qs = windows_in_scope(self.request.user)
        now = timezone.now()
        state = self.request.query_params.get('state')
        if state == 'active':
            qs = qs.filter(start_at__lte=now, end_at__gte=now)
        elif state == 'upcoming':
            qs = qs.filter(start_at__gt=now)
        elif state == 'ended':
            qs = qs.filter(end_at__lt=now)
        return qs.order_by('-start_at')

    def _save_and_raise(self, serializer, **extra):
        with transaction.atomic():
            window = serializer.save(**extra)
            raised = raise_open_breakdowns(window)
        data = dict(serializer.data)
        # Ile otwartych awarii z tego okna dostało wyższy priorytet
        data['raised_breakdowns'] = raised
        return data

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = self._save_and_raise(serializer, created_by=request.user)
        return Response(data, status=status.HTTP_201_CREATED)

    def update(self, request, *args, **kwargs):
        partial = kwargs.pop('partial', False)
        serializer = self.get_serializer(self.get_object(), data=request.data, partial=partial)
        serializer.is_valid(raise_exception=True)
        return Response(self._save_and_raise(serializer))

    @action(detail=False, methods=['get'])
    def options(self, request):
        # Ten sam kształt co przy zgłaszaniu awarii – front używa wspólnej wyszukiwarki maszyn
        machines = machines_in_scope(request.user).order_by('name')
        lines = lines_in_scope(request.user).order_by('name')
        is_global = sets_global_windows(request.user)
        # Warsztaty kierownika z liniami, na których mają maszyny – front pokazuje wybór warsztatu dla linii
        workshops = [] if is_global else [
            {'id': w.id, 'name': w.name,
             'line_ids': sorted({lid for lid in w.machines.values_list('line_id', flat=True) if lid})}
            for w in user_workshops(request.user).order_by('name')
        ]
        return Response({
            'machines': MachineSerializer(machines, many=True).data,
            'lines': [{'id': line.id, 'name': line.name} for line in lines],
            'scope': 'production' if is_global else 'workshop',
            'workshops': workshops,
        })
