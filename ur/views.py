from django.db.models import (Prefetch, Case, When, Value, IntegerField, Q, F, OuterRef, Subquery, ExpressionWrapper,
                              DurationField, ProtectedError)
from django.db.models.functions import Coalesce, Now
from django_filters.rest_framework import DjangoFilterBackend
from django.shortcuts import get_object_or_404
from django.db import transaction

from rest_framework import viewsets, status
from rest_framework.filters import SearchFilter
from rest_framework.generics import ListAPIView, CreateAPIView, GenericAPIView
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.decorators import action
from rest_framework.pagination import PageNumberPagination
from django_filters import rest_framework as filters
from rest_framework.parsers import MultiPartParser, FormParser
from rest_framework.exceptions import PermissionDenied, ValidationError

from django.contrib.auth.models import Group
from .models import (Breakdown, AdditionalEndingBreakdownInfo, BreakdownMove, Machine, ClosingBreakdownTypes, ResponsibleForBreakdown, Workshop, Department, WorkshopParticipant,
                     MachineNotes, MachineNoteFile, CurrentWorkshop, CurrentDepartment, MachineLineName, ProductionTeam)
from .serializers import (BreakdownListSerializer, BreakdownCreateSerializer, BreakdownMovePostSerializer, MachineMainSerializer, EndBreakdownSerializer, WorkshopSerializer,
                          MachineFullListSerializer, ClosingBreakdownTypesSerializer, MachineSerializer, BreakdownListSerializerFullHistory, ResponsibleForBreakdownSerializer,
                          FullBreakdownHistorySerializer, DepartmentSerializer, BreakdownMoveToHistorySerializer, BreakdownOptionsResponseSerializer, BreakdownMoveOptionResponseSerializer,
                          EndBreakdownOptionsSerializer, WorkshopParticipantSerializer, DepartmentParticipantSerializer, UserSerializer, MachineNotesSerializer, URProfilePanelSerializer, DepartmentToggleSerializer,
                          MachineLineNameSerializer, ProductionWorkerSerializer,
                          ProductionTeamSerializer, ProductionTeamTransferSerializer)
from .services import (create_breakdown_with_initial_move, MoveBreakdownService, EndBreakdownService,
                       production_workers_visible_to, transfer_production_teams, can_manage_reported_breakdown,
                       cancel_breakdown, delete_breakdown, is_breakdown_workshop_owner, append_breakdown_description, update_final_description,
                       append_repair_notes, set_high_priority)
from .filters import BreakdownFilter, BreakdownMoveFilter
from .mixins import WorkshopContextMixin, CurrentWorkshopMixin, CurrentDepartmentsMixin
from .permissions import (IsURAdminOrOwnerOrReadOnlyParticipant, can_set_breakdown_priority,
                          PRODUCTION_MANAGER_GROUP, PRODUCTION_SUPERVISOR_GROUP)

from user.models import CustomUser
from user.permissions import IsProductionSupervisorOrAdmin, is_production_admin, is_quality_user, uses_department_scope


def report_department_ids(user, workshop):
    """Departamenty, po których filtrujemy raport awarii; None = zakres warsztatu UR."""
    if uses_department_scope(user) or (workshop is None and is_quality_user(user)):
        return list(user.currentdepartments.values_list('department_id', flat=True))
    return None


class CustomPagination(PageNumberPagination):
    page_size = 20
    max_page_size = 60

    def paginate_queryset(self, queryset, request, view=None):
        no_pagination = request.query_params.get('no_pagination', '')
        if str(no_pagination).lower() in ['true', '1', 'yes']:
            return None
        return super().paginate_queryset(queryset, request, view=view)


def machine_search_q(search_query):
    """Wspólne wyszukiwanie maszyn: nazwa, alias, faza, SIGIP, nazwa linii."""
    return (
        Q(name__icontains=search_query) |
        Q(alias__icontains=search_query) |
        Q(phase_id__icontains=search_query) |
        Q(sigip_num__icontains=search_query) |
        Q(line__name__icontains=search_query)
    )


class DepartmentViewSet(viewsets.ModelViewSet):
    serializer_class = DepartmentSerializer
    queryset = Department.objects.all()

    def destroy(self, request, *args, **kwargs):
        # Departament jest wspólny z BGS::DOC – z instrukcjami nie da się go usunąć (PROTECT)
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {'detail': 'Nie można usunąć – departament ma instrukcje w BGS::DOC.'},
                status=status.HTTP_400_BAD_REQUEST,
            )


class MachineLineNameViewSet(viewsets.ModelViewSet):
    """Linie maszyn: GET /machine-lines/?search=lin (&no_pagination=true dla autocomplete)."""
    serializer_class = MachineLineNameSerializer
    permission_classes = [IsAuthenticated]
    queryset = MachineLineName.objects.all().order_by('name')
    filter_backends = [SearchFilter]
    search_fields = ['name']
    pagination_class = CustomPagination


class MachinesInCurrentWorkshop(CurrentWorkshopMixin, ListAPIView):
    serializer_class = MachineMainSerializer
    permission_classes = [IsAuthenticated]
    queryset = Machine.objects.all()
    workshop_lookup_field = 'workshop'

    def get_queryset(self):
        qs = super().get_queryset()
        search_query = self.request.query_params.get('search') or self.request.query_params.get('q')
        if search_query:
            qs = qs.filter(machine_search_q(search_query.strip()))

        line_id = self.request.query_params.get('line')
        if line_id:
            qs = qs.filter(line_id=line_id)

        return (qs
                .select_related('workshop', 'department', 'line')
                .order_by('name'))


class MachineViewSet(viewsets.ModelViewSet):
    serializer_class = MachineMainSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        workshop_id = self.kwargs.get('workshop_id')
        return (Machine.objects
                .select_related('workshop', 'department', 'line')
                .filter(workshop=workshop_id)
                .order_by('-id'))

    def perform_create(self, serializer):
        workshop_id = self.kwargs.get('workshop_id')
        workshop = get_object_or_404(Workshop, pk=workshop_id)
        serializer.save(workshop=workshop)


class BreakdownListToMachine(ListAPIView):
    serializer_class = FullBreakdownHistorySerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = BreakdownFilter

    def get_queryset(self):
        machine_id = self.kwargs.get('machine_id')
        queryset = Breakdown.objects.select_related('reporter', 'machine').prefetch_related(
            Prefetch(
                'history',
                queryset=BreakdownMove.objects.select_related('user')
            )
        ).filter(machine=machine_id).order_by('-created_at')

        return queryset


class BreakdownListView(CurrentWorkshopMixin, ListAPIView):
    serializer_class = BreakdownListSerializer
    permission_classes = [IsAuthenticated]
    workshop_lookup_field = 'machine__workshop'
    queryset = Breakdown.objects.all()

    def get_queryset(self):
        qs = super().get_queryset()
        return (qs
                .with_last_status()
                .exclude(history__status=BreakdownMove.Status.ENDED)
                .select_related('machine', 'machine__line', 'reporter')
                .order_by('-created_at'))


class BreakdownCreateView(CreateAPIView):
    serializer_class = BreakdownCreateSerializer
    permission_classes = [IsAuthenticated]

    def perform_create(self, serializer):
            data = dict(serializer.validated_data)
            # Pozostali zgłaszają bez priorytetu – może go podnieść jedynie okno priorytetu maszyny
            if not can_set_breakdown_priority(self.request.user):
                data['priority'] = Breakdown.Priority.NONE
            create_breakdown_with_initial_move(user=self.request.user, Breakdown_data=data)


class BreakdownCreateMachineHelper(ListAPIView):
    """Wybór maszyny przy tworzeniu awarii. Filtry: ?search=..., ?line=<id>."""
    serializer_class = MachineSerializer
    permission_classes = [IsAuthenticated]
    filter_backends = [SearchFilter]
    search_fields = ['name', 'alias', 'line__name']

    def get_queryset(self):
        user = self.request.user

        current_department_ids = list(
            user.currentdepartments.values_list('department_id', flat=True)
        )

        if not current_department_ids:
            return Machine.objects.none()

        recent_machine_ids = list(
            Breakdown.objects.filter(reporter=user)
            .order_by('-created_at')
            .values_list('machine_id', flat=True)
            .distinct()[:3]
        )

        qs = Machine.objects.filter(department_id__in=current_department_ids)

        line_id = self.request.query_params.get('line')
        if line_id:
            qs = qs.filter(line_id=line_id)

        return (qs
                .select_related('line')
                .annotate(
                    priority_group=Case(
                        When(id__in=recent_machine_ids, then=Value(1)),
                        default=Value(0),
                        output_field=IntegerField()
                    )
                )
                .order_by('-priority_group', 'name'))


class BreakdownMakeMove(GenericAPIView):
    serializer_class = BreakdownMovePostSerializer
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        move_status = serializer.validated_data['status']
        breakdown = serializer.validated_data['breakdown']
        description = serializer.validated_data['description']

        if move_status == BreakdownMove.Status.ENDED:
            return Response({'error': 'You cant end with this service'}, status=status.HTTP_400_BAD_REQUEST)

        service = MoveBreakdownService(user=self.request.user, status_val=move_status, breakdown=breakdown, description=description)
        service.execute()

        return Response({"detail": "success"}, status=status.HTTP_201_CREATED)


class BreakdownMakeEndedMove(GenericAPIView):
    serializer_class = EndBreakdownSerializer
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        service = EndBreakdownService(user=self.request.user, **serializer.validated_data)
        service.execute()

        return Response({"detail": "success"}, status=status.HTTP_201_CREATED)


class BreakdownUpdateNotesView(GenericAPIView):
    """Uwagi z naprawy – tylko dopisywanie (bez edycji wcześniejszych i bez zmiany rozpoczynającego)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, breakdown_id=None):
        pk = breakdown_id or request.data.get('breakdown') or request.data.get('breakdown_id')
        get_object_or_404(Breakdown, pk=pk)
        started = append_repair_notes(pk, request.user, request.data.get('description'))
        return Response({"detail": "Dopisano uwagi z naprawy.", "description": started.description},
                        status=status.HTTP_200_OK)


class BreakdownCancelView(GenericAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, breakdown_id):
        breakdown = get_object_or_404(Breakdown.objects.select_related('machine__workshop'), pk=breakdown_id)
        if not (can_manage_reported_breakdown(request.user, breakdown)
                or is_breakdown_workshop_owner(request.user, breakdown)):
            raise PermissionDenied("Awarię może anulować tylko zgłaszający, mistrz produkcji lub właściciel warsztatu.")

        snapshot = cancel_breakdown(breakdown_id, request.user)
        return Response(
            {"detail": "Zgłoszenie zostało anulowane.", "snapshot_id": snapshot.id},
            status=status.HTTP_200_OK,
        )


class BreakdownDeleteView(GenericAPIView):
    """POST /ur/breakdowns/<id>/delete/ – właściciel warsztatu usuwa awarię (dowolny stan, nie da się cofnąć)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, breakdown_id):
        breakdown = get_object_or_404(Breakdown.objects.select_related('machine__workshop'), pk=breakdown_id)
        if not is_breakdown_workshop_owner(request.user, breakdown):
            raise PermissionDenied("Awarię może usunąć tylko właściciel warsztatu.")
        snapshot = delete_breakdown(breakdown_id, request.user)
        return Response({"detail": "Awaria została usunięta.", "snapshot_id": snapshot.id}, status=status.HTTP_200_OK)


class BreakdownFinalDescriptionView(GenericAPIView):
    """Zakańczający poprawia opis końcowy zakończonej awarii (długopis w „Wszystkich awariach”)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, breakdown_id):
        get_object_or_404(Breakdown, pk=breakdown_id)
        ended = update_final_description(breakdown_id, request.user, request.data.get('description'))
        return Response({"detail": "Zapisano opis końcowy.", "description": ended.description},
                        status=status.HTTP_200_OK)


class BreakdownAppendDescriptionView(GenericAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, breakdown_id):
        breakdown = get_object_or_404(Breakdown, pk=breakdown_id)
        if not can_manage_reported_breakdown(request.user, breakdown):
            raise PermissionDenied("Do opisu może dopisywać tylko zgłaszający lub mistrz produkcji.")

        updated = append_breakdown_description(breakdown_id, request.data.get('text'))
        return Response({"detail": "Dopisano do opisu.", "description": updated.description}, status=status.HTTP_200_OK)


class BreakdownSetHighPriorityView(GenericAPIView):
    """„Nadaj priorytet” w panelu awarii – mistrz produkcji, zmianowy (oraz superuser)."""
    permission_classes = [IsAuthenticated]

    def post(self, request, breakdown_id):
        get_object_or_404(Breakdown, pk=breakdown_id)
        if not can_set_breakdown_priority(request.user):
            raise PermissionDenied("Priorytet awarii może nadać tylko mistrz produkcji lub zmianowy.")

        updated = set_high_priority(breakdown_id)
        return Response({"detail": "Nadano wysoki priorytet.", "priority": updated.priority}, status=status.HTTP_200_OK)


class BreakdownListViewToReport(CurrentWorkshopMixin, ListAPIView):
    queryset = Breakdown.objects.all()
    serializer_class = BreakdownListSerializerFullHistory
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = BreakdownFilter
    workshop_lookup_field = 'machine__workshop'

    def paginate_queryset(self, queryset):
        no_pagination = self.request.query_params.get('no_pagination', '')
        if str(no_pagination).lower() in ['true', '1', 'yes']:
            return None
        return super().paginate_queryset(queryset)

    def get_workshop_or_department_scope(self):
        # Produkcja i Quality: awarie maszyn z aktualnych departamentów (wybór w profilu)
        dept_ids = report_department_ids(self.request.user, self.get_workshop())
        if dept_ids is not None:
            return Breakdown.objects.filter(machine__department_id__in=dept_ids)
        return super().get_queryset()

    # ?ordering=duration | -duration (czas „Trwało”); domyślnie najnowsze zgłoszenia na górze
    REPORT_ORDERINGS = {
        'duration': ('duration', '-created_at'),
        '-duration': ('-duration', '-created_at'),
    }

    def get_queryset(self):
        qs = self.get_workshop_or_department_scope()

        ordering = self.REPORT_ORDERINGS.get(self.request.query_params.get('ordering', ''))
        if ordering:
            qs = annotate_breakdown_duration(qs)
        else:
            ordering = ('-created_at',)

        return (qs
                .select_related('machine', 'machine__line', 'reporter')
                .prefetch_related(
                    Prefetch('history',
                            BreakdownMove.objects
                            .select_related('user')),
                    Prefetch('additional',
                             AdditionalEndingBreakdownInfo.objects
                            .select_related('closing_breakdown_type', 'responsible_for_breakdown')))
                .order_by(*ordering))


def annotate_breakdown_duration(queryset):
    """Trwało = od zgłoszenia do zakończenia (ED); niezakończone liczone do teraz – jak w raporcie na froncie."""
    ended_at = (BreakdownMove.objects
                .filter(breakdown=OuterRef('pk'), status=BreakdownMove.Status.ENDED)
                .order_by('created_at')
                .values('created_at')[:1])
    return queryset.annotate(
        duration=ExpressionWrapper(
            Coalesce(Subquery(ended_at), Now()) - F('created_at'),
            output_field=DurationField(),
        )
    )


class ClosingBreakdownTypesViewset(WorkshopContextMixin, viewsets.ModelViewSet):
    serializer_class = ClosingBreakdownTypesSerializer
    queryset = ClosingBreakdownTypes.objects.all()


class ResponsibleForBreakdownViewset(WorkshopContextMixin, viewsets.ModelViewSet):
    serializer_class = ResponsibleForBreakdownSerializer
    queryset = ResponsibleForBreakdown.objects.all()


class WorkshopViewset(viewsets.ModelViewSet):
    serializer_class = WorkshopSerializer
    permission_classes = [IsURAdminOrOwnerOrReadOnlyParticipant]

    def get_queryset(self):
        user = self.request.user

        if not user or not user.is_authenticated:
            return Workshop.objects.none()

        if user.is_superuser or user.groups.filter(name__in=['ur_admin', 'ur_owner']).exists():
            return Workshop.objects.filter(
                    Q(workshopparticipant__user=user) | Q(owner=user)
                ).distinct()

    def perform_create(self, serializer):
        user = self.request.user

        with transaction.atomic():
            # 1. Zapisujemy warsztat ustawiając zalogowanego użytkownika jako ownera
            workshop = serializer.save(owner=user)

            # 2. Automatycznie dodajemy twórcę jako uczestnika (WorkshopParticipant)
            WorkshopParticipant.objects.get_or_create(
                user=user,
                workshop=workshop
            )


class ListOfBreakdownsMoves(CurrentWorkshopMixin, ListAPIView):
    serializer_class = BreakdownMoveToHistorySerializer
    pagination_class = CustomPagination
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = BreakdownMoveFilter
    workshop_lookup_field = 'breakdown__machine__workshop'
    queryset = BreakdownMove.objects.all()

    def get_queryset(self):
        qs = super().get_queryset()
        return (qs
                .select_related('user', 'breakdown__reporter', 'breakdown__machine', 'breakdown__machine__department',
                                'breakdown__machine__workshop', 'breakdown__machine__line')
                .order_by('-created_at'))


class BreakdownOptionsView(CurrentWorkshopMixin, GenericAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = BreakdownOptionsResponseSerializer

    def get(self, request):
        workshop = self.get_workshop()
        dept_ids = report_department_ids(request.user, workshop)

        if dept_ids is None and workshop:
            machines = (Machine.objects.filter(workshop=workshop)
                        .values('id', 'name', 'alias', line_name=F('line__name')))
            # Tylko linie, które mają maszyny w bieżącym warsztacie
            # (related_name na Machine.line to 'lines'; jeśli zmienisz na 'machines', popraw lookup)
            lines = (MachineLineName.objects
                     .filter(lines__workshop=workshop)
                     .distinct()
                     .order_by('name')
                     .values('id', 'name'))
            responsibles = ResponsibleForBreakdown.objects.filter(workshop=workshop).values('id', 'name')
            close_types = ClosingBreakdownTypes.objects.filter(workshop=workshop).values('id', 'name')
            # Departamenty, w których są maszyny tego warsztatu – do zawężenia raportu
            departments = (Department.objects
                           .filter(machines__workshop=workshop)
                           .distinct()
                           .order_by('name')
                           .values('id', 'name'))
        elif dept_ids is not None:
            # Produkcja / Quality: maszyny z aktualnych departamentów i słowniki warsztatów tych maszyn
            dept_machines = Machine.objects.filter(department_id__in=dept_ids)
            workshop_ids = dept_machines.exclude(workshop__isnull=True).values_list('workshop_id', flat=True)
            machines = dept_machines.values('id', 'name', 'alias', line_name=F('line__name'))
            lines = (MachineLineName.objects
                     .filter(lines__department_id__in=dept_ids)
                     .distinct()
                     .order_by('name')
                     .values('id', 'name'))
            responsibles = ResponsibleForBreakdown.objects.filter(workshop_id__in=workshop_ids).values('id', 'name')
            close_types = ClosingBreakdownTypes.objects.filter(workshop_id__in=workshop_ids).values('id', 'name')
            # Departamenty zaznaczone w profilu
            departments = Department.objects.filter(id__in=dept_ids).order_by('name').values('id', 'name')
        else:
            return Response({"error": "Workshop not found"}, status=status.HTTP_404_NOT_FOUND)

        priorities = [{"value": k, "label": v} for k, v in Breakdown.Priority.choices]
        statuses = [{"value": k, "label": v} for k, v in BreakdownMove.Status.choices]

        data = {
            "machines": machines,
            "lines": lines,
            "priorities": priorities,
            "statuses": statuses,
            "responsibles": responsibles,
            "close_types": close_types,
            "departments": departments,
        }

        serializer = BreakdownOptionsResponseSerializer(data)
        return Response(serializer.data)


class BreakdownMoveOptionView(CurrentWorkshopMixin, GenericAPIView):
    serializer_class = BreakdownMoveOptionResponseSerializer
    permission_classes = [IsAuthenticated]

    def get(self, request):
        workshop = self.get_workshop()

        if not workshop:
            return Response({"error": "Workshop not found"}, status=status.HTTP_404_NOT_FOUND)

        departments = Department.objects.all().values('id', 'name')
        machines = (Machine.objects.filter(workshop=workshop)
                    .values('id', 'name', 'alias', line_name=F('line__name')))

        users = CustomUser.objects.filter(workshopparticipant__workshop=workshop)

        statuses = [{"value": k, "label": v} for k, v in BreakdownMove.Status.choices]

        data = {
            "departments": departments,
            "machines": machines,
            "users": users,
            "statuses": statuses
        }

        serializer = BreakdownMoveOptionResponseSerializer(data)
        return Response(serializer.data)


class EndBreakdownOptionsView(CurrentWorkshopMixin, GenericAPIView):
    serializer_class = EndBreakdownOptionsSerializer
    permission_classes = [IsAuthenticated]

    def get(self, request):
        workshop = self.get_workshop()

        responsibles = ResponsibleForBreakdown.objects.filter(workshop=workshop).values('id', 'name')
        close_types = ClosingBreakdownTypes.objects.filter(workshop=workshop).values('id', 'name')

        data = {
            "responsibles": responsibles,
            "close_types": close_types
        }

        serializer = EndBreakdownOptionsSerializer(data)
        return Response(serializer.data)


# Konta z dostępem do panelu Django (superuser / staff) nie pokazują się w managerze warsztatów –
# ani na listach uczestników, ani do dodania; zarządza się nimi w panelu administracyjnym.
DJANGO_ADMIN_USERS = Q(is_superuser=True) | Q(is_staff=True)
DJANGO_ADMIN_PARTICIPANTS = Q(user__is_superuser=True) | Q(user__is_staff=True)


class WorkshopParticipantViewset(viewsets.ModelViewSet):
    serializer_class = WorkshopParticipantSerializer
    queryset = WorkshopParticipant.objects.all()

    def get_queryset(self):
        workshop_id = self.kwargs.get('workshop_id')
        qs = (WorkshopParticipant.objects.select_related('user', 'workshop')
              .filter(workshop=workshop_id)
              .exclude(DJANGO_ADMIN_PARTICIPANTS))
        return qs

    def perform_create(self, serializer):
        workshop_id = self.kwargs.get('workshop_id')
        workshop = get_object_or_404(Workshop, pk=workshop_id)
        serializer.save(workshop=workshop)

    @action(detail=False, methods=['get'], serializer_class=UserSerializer)
    def get_available_users_to_add(self, request, *args, **kwargs):
        workshop_id = self.kwargs.get('workshop_id')

        qs = CustomUser.objects.exclude(workshopparticipant__workshop_id=workshop_id).exclude(DJANGO_ADMIN_USERS)

        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class DepartmentParticipantViewset(viewsets.ModelViewSet):
    serializer_class = DepartmentParticipantSerializer
    queryset = CurrentDepartment.objects.all()

    def get_queryset(self):
        department_id = self.kwargs.get('department_id')
        qs = (CurrentDepartment.objects.select_related('user', 'department')
              .filter(department_id=department_id)
              .exclude(DJANGO_ADMIN_PARTICIPANTS))
        return qs

    def perform_create(self, serializer):
        department_id = self.kwargs.get('department_id')
        department = get_object_or_404(Department, pk=department_id)
        user = serializer.validated_data.get('user')
        if user:
            prod_group, _ = Group.objects.get_or_create(name='ur_production')
            user.groups.add(prod_group)
        serializer.save(department=department)

    @action(detail=False, methods=['get'], serializer_class=UserSerializer)
    def get_available_users_to_add(self, request, *args, **kwargs):
        department_id = self.kwargs.get('department_id')

        qs = CustomUser.objects.exclude(currentdepartments__department_id=department_id).exclude(DJANGO_ADMIN_USERS)

        serializer = self.get_serializer(qs, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)


class ProductionWorkerViewSet(viewsets.ModelViewSet):
    serializer_class = ProductionWorkerSerializer
    permission_classes = [IsProductionSupervisorOrAdmin]

    def get_queryset(self):
        # Supervisor widzi (i może usuwać) tylko pracowników swoich zespołów oraz nieprzypisanych
        return (
            production_workers_visible_to(self.request.user)
            .prefetch_related('production_teams', 'supervised_production_teams', 'groups')
            .order_by('-id')
        )

    def destroy(self, request, *args, **kwargs):
        user = self.get_object()
        user.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @action(detail=True, methods=['post'], url_path='set-manager')
    def set_manager(self, request, pk=None):
        """Supervisor (lub admin) nadaje albo odbiera rolę zmianowego: {"is_manager": true|false}."""
        worker = self.get_object()
        if worker.groups.filter(name=PRODUCTION_SUPERVISOR_GROUP).exists():
            raise ValidationError("Supervisor produkcji nie może być jednocześnie zmianowym.")
        is_manager = request.data.get('is_manager')
        if not isinstance(is_manager, bool):
            raise ValidationError({"is_manager": "Podaj true albo false."})

        group, _ = Group.objects.get_or_create(name=PRODUCTION_MANAGER_GROUP)
        if is_manager:
            worker.groups.add(group)
        else:
            worker.groups.remove(group)
        worker = self.get_queryset().get(pk=worker.pk)
        return Response(self.get_serializer(worker).data)


class ProductionTeamViewSet(viewsets.ModelViewSet):
    serializer_class = ProductionTeamSerializer
    permission_classes = [IsProductionSupervisorOrAdmin]

    def get_queryset(self):
        qs = ProductionTeam.objects.prefetch_related('supervisors', 'members')
        if is_production_admin(self.request.user):
            return qs
        return qs.filter(supervisors=self.request.user)

    def _require_admin(self):
        if not is_production_admin(self.request.user):
            raise PermissionDenied("Tylko administrator może zarządzać zespołami.")

    def perform_create(self, serializer):
        self._require_admin()
        serializer.save()

    def perform_update(self, serializer):
        user = self.request.user
        if not is_production_admin(user):
            # Supervisor może zmieniać wyłącznie skład swojego zespołu
            if set(self.request.data.keys()) - {'member_ids'}:
                raise PermissionDenied("Supervisor może zmieniać tylko skład swojego zespołu.")

            # ...i dodawać tylko osoby, które widzi (ze swoich zespołów lub nieprzypisane)
            allowed_ids = set(production_workers_visible_to(user).values_list('id', flat=True))
            current_ids = set(serializer.instance.members.values_list('id', flat=True))
            requested_ids = {member.id for member in serializer.validated_data.get('members', [])}
            if requested_ids - current_ids - allowed_ids:
                raise PermissionDenied("Nie możesz dodać pracownika przypisanego do zespołu innego supervisora.")

        serializer.save()

    def perform_destroy(self, instance):
        self._require_admin()
        instance.delete()

    @action(detail=False, methods=['get'], serializer_class=UserSerializer)
    def supervisors(self, request):
        self._require_admin()
        qs = (
            CustomUser.objects.filter(groups__name='ur_production_supervisor')
            .distinct()
            .order_by('last_name', 'first_name')
        )
        return Response(UserSerializer(qs, many=True).data)

    @action(detail=False, methods=['post'], serializer_class=ProductionTeamTransferSerializer)
    def transfer(self, request):
        self._require_admin()
        serializer = ProductionTeamTransferSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        moved = transfer_production_teams(
            from_user=serializer.validated_data['from_user'],
            to_user=serializer.validated_data['to_user'],
            teams=serializer.validated_data.get('teams'),
        )
        return Response(
            {
                "detail": f"Przekazano zespoły: {len(moved)}",
                "moved_team_ids": [team.id for team in moved],
            },
            status=status.HTTP_200_OK,
        )


class MachineNotesViewSet(viewsets.ModelViewSet):
    serializer_class = MachineNotesSerializer
    permission_classes = [IsAuthenticated]

    parser_classes = [MultiPartParser, FormParser]

    def perform_create(self, serializer):
        machine_id = self.kwargs.get('machine_id')
        machine = get_object_or_404(Machine, pk=machine_id)
        note = serializer.save(created_by=self.request.user, machine=machine)

        # Obsługa wielu załączników przesłanych pod 'files' lub 'file'
        uploaded_files = self.request.FILES.getlist('files') or self.request.FILES.getlist('files[]')
        # Jeśli ktoś przesłał też pojedynczy plik 'file' i nie ma go w 'files'
        single_file = self.request.FILES.get('file')
        if single_file and single_file not in uploaded_files:
            uploaded_files.append(single_file)

        for f in uploaded_files:
            MachineNoteFile.objects.create(
                note=note,
                file=f,
                file_name=f.name
            )

    def get_queryset(self):
        return (MachineNotes.objects
                .select_related('created_by')
                .prefetch_related('files')
                .filter(machine_id=self.kwargs.get('machine_id'))
                .order_by('-created_at'))

    def destroy(self, request, *args, **kwargs):
        note = self.get_object()
        user = request.user
        is_admin = user.is_superuser or user.groups.filter(name__in=['ur_admin', 'ur_owner']).exists()

        if note.created_by != user and not is_admin:
            return Response(
                {"detail": "Tylko autor notatki lub administrator może ją usunąć."},
                status=status.HTTP_403_FORBIDDEN
            )

        for note_file in note.files.all():
            if note_file.file:
                note_file.file.delete(save=False)
        if note.file:
            note.file.delete(save=False)

        note.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class URProfilePanel(GenericAPIView):
    serializer_class = URProfilePanelSerializer
    permission_classes = [IsAuthenticated]

    def get(self, request):
        user = self.request.user

        current_workshop = get_object_or_404(CurrentWorkshop, user=user)
        avaible_workshops = Workshop.objects.filter(workshopparticipant__user=user)

        data = {
            'current_workshop': current_workshop,
            'avaible_workshops': avaible_workshops,
            'user': user
        }

        serializer = URProfilePanelSerializer(data)

        return Response(serializer.data)


class ChangingCurrentWorkshop(GenericAPIView):

    def post(self, request, *args, **kwargs):
        user = self.request.user
        workshop_id = request.data.get('workshop_id')

        if not workshop_id:
            return Response(
                {"error": "Wymagane pole 'workshop_id'."},
                status=status.HTTP_400_BAD_REQUEST
            )

        try:
            workshop_obj = Workshop.objects.get(id=workshop_id)
        except Workshop.DoesNotExist:
            return Response(
                {"error": "Podany warsztat nie istnieje."},
                status=status.HTTP_404_NOT_FOUND
            )

        current_workshop, created = CurrentWorkshop.objects.update_or_create(
            user=user,
            defaults={'workshop': workshop_obj}
        )

        message = "Utworzono nowy aktualny warsztat." if created else "Zaktualizowano aktualny warsztat."

        return Response(
            {"message": message, "workshop_id": current_workshop.workshop.id},
            status=status.HTTP_200_OK if not created else status.HTTP_201_CREATED
        )


class ToggleCurrentDepartmentView(GenericAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        department_id = request.data.get('department_id')
        user = request.user

        if not department_id:
            return Response({"detail": "department_id jest wymagane."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            department = Department.objects.get(id=department_id)
        except Department.DoesNotExist:
            return Response({"detail": "Departament nie istnieje."}, status=status.HTTP_404_NOT_FOUND)

        current_dept = CurrentDepartment.objects.filter(user=user, department=department).first()

        if current_dept:
            current_dept.delete()
            return Response({
                "detail": f"Odłączono z departamentu: {department.name}",
                "department_id": department.id,
                "is_active": False
            }, status=status.HTTP_200_OK)

        else:
            CurrentDepartment.objects.create(user=user, department=department)
            return Response({
                "detail": f"Dołączono do departamentu: {department.name}",
                "department_id": department.id,
                "is_active": True
            }, status=status.HTTP_200_OK)


class DepartmentListView(GenericAPIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        departments = Department.objects.all()

        selected_ids = set(
            CurrentDepartment.objects.filter(user=request.user)
            .values_list('department_id', flat=True)
        )

        serializer = DepartmentToggleSerializer(
            departments,
            many=True,
            context={'request': request, 'selected_department_ids': selected_ids}
        )
        return Response(serializer.data)


class BreakdownListViewForDepartments(CurrentDepartmentsMixin, ListAPIView):
    queryset = Breakdown.objects.all()
    serializer_class = BreakdownListSerializerFullHistory
    pagination_class = CustomPagination
    permission_classes = [IsAuthenticated]
    filter_backends = [filters.DjangoFilterBackend]
    filterset_class = BreakdownFilter
    department_lookup_field = 'machine__department_id__in'

    def get_queryset(self):
        qs = super().get_queryset()

        return (qs
                .exclude(history__status=BreakdownMove.Status.ENDED)
                .select_related('machine', 'machine__line', 'reporter')
                .prefetch_related(
                    Prefetch(
                        'history',
                        queryset=BreakdownMove.objects.select_related('user')
                    ),
                    Prefetch(
                        'additional',
                        queryset=AdditionalEndingBreakdownInfo.objects.select_related(
                            'closing_breakdown_type',
                            'responsible_for_breakdown'
                        )
                    )
                )
                .order_by('-created_at'))


class MachinesInCurrentDepartments(CurrentDepartmentsMixin, ListAPIView):
    serializer_class = MachineMainSerializer
    permission_classes = [IsAuthenticated]
    queryset = Machine.objects.all()
    department_lookup_field = 'department_id__in'

    def get_queryset(self):
        qs = super().get_queryset()
        search_query = self.request.query_params.get('search') or self.request.query_params.get('q')
        if search_query:
            qs = qs.filter(machine_search_q(search_query.strip()))

        line_id = self.request.query_params.get('line')
        if line_id:
            qs = qs.filter(line_id=line_id)

        return (qs
                .select_related('workshop', 'department', 'line')
                .order_by('name'))
