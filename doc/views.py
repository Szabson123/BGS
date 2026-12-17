import hmac
from datetime import date
import os
import secrets
import string

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import ProtectedError, Prefetch, Q, OuterRef, Subquery, Count, Max, Exists
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.clickjacking import xframe_options_sameorigin
from django.utils.decorators import method_decorator
from rest_framework import viewsets, mixins, status
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser, FormParser, JSONParser
from rest_framework.response import Response
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

from user.services import generate_unique_username
from .models import (
    Family, Operation, Phase, Factory, Department, Document, DocumentVersion, ApprovalStep, ApprovalStepAttachment,
    Notification, ChangeType, StepAssignmentLog, Substitution, NewInstructionNotice, VersionRevision,
)
from .withdrawal import ResubmitSerializer, withdraw_version
from . import deletion
from . import conversion
from .notifications import notify_active_steps, notify_assigned, notify_version_finished, mark_step_read
from .permissions import (HasDocAccess, IsDocAdmin, IsDocAdminOrReadOnly, CanAddDocuments, CanBrowseDocuments,
                          IsProductionMember)
from . import production
from .substitutions import (
    away_map, substitution_candidates, resolve_assignee, sync_substitutions, apply_substitution, end_substitution,
)
from .roles import (
    is_doc_admin, can_add_documents, set_user_doc_groups, user_sections, member_sections, managed_sections,
    is_managed, is_external, section_people, DOC_SECTIONS, EXTERNAL_SECTION, SECTION_MANAGERS, ROLE_EXTERNAL,
)
from .serializers import (
    FamilySerializer, OperationSerializer, PhaseSerializer, FactorySerializer, DepartmentSerializer,
    DocumentListSerializer, DocumentDetailSerializer, DocumentCreateSerializer, DocumentVersionCreateSerializer,
    DocumentPlaceSerializer,
    OperatorDocumentSerializer, PendingApprovalSerializer, NotificationSerializer, ChangeTypeSerializer,
    can_reassign_step, can_decide_step, reassign_reason, user_display_name, can_withdraw_version,
    can_resubmit_version,
    DocUserSerializer, DocUserGroupsSerializer, DocUserCreateSerializer,
)

User = get_user_model()

# Notatka do odrzucenia: limity załączników
MAX_NOTE_FILES = 10
MAX_NOTE_FILE_SIZE = 20 * 1024 * 1024


# --- Słowniki --------------------------------------------------------------

class DictionaryViewSet(viewsets.ModelViewSet):
    """
    Odczyt dla wszystkich z DOC, zmiany dla administratora. ?active=1 zwraca tylko aktywne,
    ?search= – po nazwie (także bez rodzica, np. operacje ze wszystkich rodzin).
    """
    permission_classes = [IsDocAdminOrReadOnly]
    parent_field = None

    def get_queryset(self):
        queryset = super().get_queryset()
        if self.request.query_params.get('active') in ('1', 'true'):
            queryset = queryset.filter(is_active=True)
        search = self.request.query_params.get('search', '').strip()
        if search:
            queryset = queryset.filter(name__icontains=search)
        if self.parent_field:
            parent_id = self.request.query_params.get(self.parent_field)
            if parent_id:
                queryset = queryset.filter(**{f"{self.parent_field}_id": parent_id})
        return queryset

    def destroy(self, request, *args, **kwargs):
        try:
            return super().destroy(request, *args, **kwargs)
        except ProtectedError:
            return Response(
                {'detail': 'Nie można usunąć – element jest już używany. Możesz go dezaktywować.'},
                status=status.HTTP_400_BAD_REQUEST,
            )


class FamilyViewSet(DictionaryViewSet):
    queryset = Family.objects.all()
    serializer_class = FamilySerializer


class OperationViewSet(DictionaryViewSet):
    queryset = Operation.objects.select_related('family')
    serializer_class = OperationSerializer
    parent_field = 'family'


class PhaseViewSet(DictionaryViewSet):
    queryset = Phase.objects.select_related('operation__family')
    serializer_class = PhaseSerializer
    parent_field = 'operation'


class FactoryViewSet(DictionaryViewSet):
    queryset = Factory.objects.all()
    serializer_class = FactorySerializer


class DepartmentViewSet(DictionaryViewSet):
    """Departamenty są wspólne z UR (common.Department) – używanego w UR nie da się tu usunąć, tylko dezaktywować."""
    queryset = Department.objects.all()
    serializer_class = DepartmentSerializer

    def destroy(self, request, *args, **kwargs):
        if self.get_object().used_outside_doc():
            return Response(
                {'detail': 'Nie można usunąć – departament jest używany w BGS::UR (maszyny lub pracownicy). '
                           'Możesz go dezaktywować.'},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return super().destroy(request, *args, **kwargs)


class ChangeTypeViewSet(DictionaryViewSet):
    """Typy zmian nowej wersji: odczyt dla DOC, zmiany dla administratora. Użytego typu nie da się usunąć."""
    queryset = ChangeType.objects.all()
    serializer_class = ChangeTypeSerializer


# --- Dokumenty (dodający / administrator) ----------------------------------

def _steps_prefetch():
    """Kroki z decyzjami, załącznikami i historią przypisań (do serialize_steps)."""
    return Prefetch(
        'approval_steps',
        queryset=ApprovalStep.objects.select_related('decided_by', 'assigned_to').prefetch_related(
            'attachments',
            Prefetch('assignment_log', queryset=StepAssignmentLog.objects.select_related('from_user', 'to_user', 'by_user')),
        ),
    )


def _revisions_prefetch():
    """Zamknięte rundy akceptacji (wycofania do poprawy) z ich krokami."""
    return Prefetch(
        'revisions',
        queryset=VersionRevision.objects.select_related('withdrawn_by', 'resubmitted_by').prefetch_related(_steps_prefetch()),
    )


DOCUMENTS_PAGE_SIZE = 50
DOCUMENTS_MAX_PAGE_SIZE = 200


def _int_param(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class DocumentViewSet(mixins.ListModelMixin, mixins.RetrieveModelMixin, mixins.CreateModelMixin,
                      viewsets.GenericViewSet):
    """
    Lista instrukcji dodającego / administratora; akceptujący (bez roli dodającego) widzi tylko instrukcje,
    w których sam zaakceptował jakiś krok – zawsze tylko do podglądu.
    ?scope=mine|all – domyślnie dodający widzi swoje, administrator wszystkie; każdy dodający może dodawać
    wersje także do cudzych instrukcji.
    Filtry: ?search=, ?factory=, ?department=, ?status=, ?family=, ?operation=, ?phase=, ?author=,
    ?change_type=, ?date_from=, ?date_to= (ostatnia wersja), ?awaiting_section=, ?assignee= (aktywny krok).
    """
    permission_classes = [CanBrowseDocuments]
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_permissions(self):
        # Dodawanie dokumentów i wersji – tylko dodający i administratorzy
        if self.action in ('create', 'add_version', 'place', 'withdraw_version', 'resubmit_version', 'remove'):
            return [CanAddDocuments()]
        return super().get_permissions()

    def get_queryset(self):
        latest = DocumentVersion.objects.filter(document=OuterRef('pk')).order_by('-version_number')
        queryset = (
            Document.objects
            .select_related('phase__operation__family', 'factory', 'department', 'created_by')
            .prefetch_related(Prefetch(
                'versions',
                queryset=DocumentVersion.objects.select_related('uploaded_by', 'decided_by', 'change_type')
                .prefetch_related(_steps_prefetch(), _revisions_prefetch()),
            ))
            .annotate(
                latest_status=Subquery(latest.values('status')[:1]),
                latest_change_type=Subquery(latest.values('change_type')[:1]),
                latest_created=Subquery(latest.values('created_at')[:1]),
            )
        )
        user = self.request.user
        if not can_add_documents(user):
            # Akceptujący: tylko instrukcje, w których sam zatwierdził krok (dowolnej wersji, także wycofanej rundy)
            approved_by_user = ApprovalStep.objects.filter(
                Q(version__document=OuterRef('pk'), version__deleted_at__isnull=True)
                | Q(revision__version__document=OuterRef('pk'), revision__version__deleted_at__isnull=True),
                decided_by=user, status=ApprovalStep.Status.APPROVED,
            )
            queryset = queryset.filter(Exists(approved_by_user))
        elif self.action == 'list':
            scope = self.request.query_params.get('scope') or ('all' if is_doc_admin(user) else 'mine')
            if scope != 'all':
                queryset = queryset.filter(created_by=user)

        params = self.request.query_params
        search = params.get('search', '').strip()
        if search:
            search_q = (
                Q(title__icontains=search)
                | Q(phase__name__icontains=search)
                | Q(phase__operation__name__icontains=search)
                | Q(phase__operation__family__name__icontains=search)
            )
            digits = search.upper().removeprefix('INS-').lstrip('0')
            if digits.isdigit():
                search_q |= Q(pk=int(digits))
            queryset = queryset.filter(search_q)
        simple_filters = {
            'factory': 'factory_id', 'department': 'department_id', 'status': 'latest_status',
            'family': 'phase__operation__family_id', 'operation': 'phase__operation_id', 'phase': 'phase_id',
            'author': 'created_by_id', 'change_type': 'latest_change_type',
            'date_from': 'latest_created__date__gte', 'date_to': 'latest_created__date__lte',
        }
        for param, lookup in simple_filters.items():
            if params.get(param):
                queryset = queryset.filter(**{lookup: params[param]})
        return queryset

    def list(self, request, *args, **kwargs):
        """
        Bez ?page – cała lista (np. wybór dokumentu przy dodawaniu wersji).
        Z ?page=N[&page_size=M] – jedna strona: {count, page, page_size, pages, results}; wersje i kroki
        akceptacji są wtedy wczytywane tylko dla dokumentów z tej strony.
        """
        params = request.query_params
        queryset = self.get_queryset().order_by('-created_at', '-id')
        section, assignee = params.get('awaiting_section'), params.get('assignee')
        if section or assignee:
            queryset = queryset.filter(pk__in=self._awaiting_ids(queryset, section, assignee))

        context = {'request': request}
        if 'page' not in params:
            return Response(DocumentListSerializer(queryset, many=True, context=context).data)

        page_size = min(max(_int_param(params.get('page_size'), DOCUMENTS_PAGE_SIZE), 1), DOCUMENTS_MAX_PAGE_SIZE)
        total = queryset.count()
        pages = max(1, -(-total // page_size))
        page = min(max(_int_param(params.get('page'), 1), 1), pages)
        documents = queryset[(page - 1) * page_size:page * page_size]
        return Response({
            'count': total, 'page': page, 'page_size': page_size, 'pages': pages,
            'results': DocumentListSerializer(documents, many=True, context=context).data,
        })

    @staticmethod
    def _awaiting_ids(queryset, section, assignee) -> "list[int]":
        """Dokumenty, których najnowsza wersja czeka na aktywnym kroku danej sekcji / osoby
        (kolejność kroków liczy się w Pythonie – sprawdzane są tylko dokumenty z oczekującą wersją)."""
        candidates = (queryset.filter(latest_status=DocumentVersion.Status.PENDING)
                      .prefetch_related(None)
                      .prefetch_related(Prefetch('versions', queryset=DocumentVersion.objects.prefetch_related('approval_steps'))))
        ids = []
        for document in candidates:
            versions = list(document.versions.all())
            if not versions or versions[0].status != DocumentVersion.Status.PENDING:
                continue
            if any((not section or step.section == section) and (not assignee or str(step.assigned_to_id) == assignee)
                   for step in versions[0].active_steps()):
                ids.append(document.pk)
        return ids

    def get_serializer_class(self):
        if self.action == 'retrieve':
            return DocumentDetailSerializer
        if self.action == 'create':
            return DocumentCreateSerializer
        return DocumentListSerializer

    def create(self, request, *args, **kwargs):
        serializer = DocumentCreateSerializer(data=request.data, context={'request': request})
        serializer.is_valid(raise_exception=True)
        document = serializer.save()
        detail = self.get_queryset().get(pk=document.pk)
        return Response(DocumentDetailSerializer(detail, context={'request': request}).data,
                        status=status.HTTP_201_CREATED)

    @action(detail=True, methods=['post'], url_path='versions')
    def add_version(self, request, pk=None):
        document = self.get_object()
        serializer = DocumentVersionCreateSerializer(
            data=request.data, context={'request': request, 'document': document}
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()
        detail = self.get_queryset().get(pk=document.pk)
        return Response(DocumentDetailSerializer(detail, context={'request': request}).data,
                        status=status.HTTP_201_CREATED)

    def _locked_version(self, document, version_id):
        version = (DocumentVersion.objects.select_for_update()
                   .filter(document=document, pk=_int_param(version_id, 0)).first())
        if not version:
            raise Http404
        return version

    def _detail_response(self, request, document):
        detail = self.get_queryset().get(pk=document.pk)
        return Response(DocumentDetailSerializer(detail, context={'request': request}).data)

    @action(detail=True, methods=['post'], url_path='delete')
    def remove(self, request, pk=None):
        """
        Usunięcie (body: confirm = „TAK JESTEM ŚWIADOMY”, version = id albo brak → cała instrukcja). Znika z widoku
        wszystkich, ale zostaje w bazie jako kopia – przywraca tylko superużytkownik w panelu Django.
        """
        document = self.get_object()
        if is_external(request.user):
            return Response({'detail': 'Nie możesz usuwać instrukcji.'}, status=status.HTTP_403_FORBIDDEN)
        if not deletion.confirmed(request.data.get('confirm')):
            return Response({'confirm': [f'Wpisz „{deletion.CONFIRM_PHRASE}”, żeby potwierdzić.']},
                            status=status.HTTP_400_BAD_REQUEST)
        version_id = request.data.get('version')
        with transaction.atomic():
            Document.objects.select_for_update().filter(pk=document.pk).first()
            if version_id in (None, ''):
                deletion.delete_document(document, request.user)
                return Response({'deleted': 'document'})
            version = self._locked_version(document, version_id)
            if document.versions.count() <= 1:
                return Response({'detail': 'To jedyna wersja tej instrukcji – usuń całą instrukcję.'},
                                status=status.HTTP_400_BAD_REQUEST)
            deletion.delete_version(version, request.user)
        return self._detail_response(request, document)

    @action(detail=True, methods=['post'], url_path=r'versions/(?P<version_id>\d+)/withdraw')
    def withdraw_version(self, request, pk=None, version_id=None):
        """„Wycofaj do poprawy” (body: reason) – wersja w akceptacji wraca do dodającego, akceptacje się zerują."""
        document = self.get_object()
        reason = str(request.data.get('reason', '')).strip()
        if not reason:
            return Response({'reason': ['Napisz, co trzeba poprawić.']}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            version = self._locked_version(document, version_id)
            if not can_withdraw_version(request.user, version):
                return Response({'detail': 'Wycofać można tylko wersję, która czeka na akceptację.'},
                                status=status.HTTP_400_BAD_REQUEST)
            withdraw_version(version, request.user, reason)
        return self._detail_response(request, document)

    @action(detail=True, methods=['post'], url_path=r'versions/(?P<version_id>\d+)/resubmit')
    def resubmit_version(self, request, pk=None, version_id=None):
        """
        Poprawiona wersja wraca do akceptacji – nowa runda. Body jak przy dodawaniu: file?, title, change_description,
        approval_path / change_type, assignees, a z polem factory także miejsce (phase albo family/operation/*_name,
        factory, department) – wszystko zapisuje się razem albo wcale.
        """
        document = self.get_object()
        with transaction.atomic():
            version = self._locked_version(document, version_id)
            if not can_resubmit_version(request.user, version):
                return Response({'detail': 'Ta wersja nie jest wycofana do poprawy.'},
                                status=status.HTTP_400_BAD_REQUEST)
            place = DocumentPlaceSerializer(document, data=request.data) if 'factory' in request.data else None
            if place:
                place.is_valid(raise_exception=True)
            serializer = ResubmitSerializer(data=request.data, context={'request': request, 'version': version})
            serializer.is_valid(raise_exception=True)
            if place:
                place.save()
            serializer.save()
        return self._detail_response(request, document)

    @action(detail=True, methods=['patch'])
    def place(self, request, pk=None):
        """Zmiana miejsca instrukcji (body: phase albo family/operation/*_name, factory, department) – dodający."""
        document = self.get_object()
        serializer = DocumentPlaceSerializer(document, data=request.data)
        serializer.is_valid(raise_exception=True)
        serializer.save()
        updated = self.get_queryset().get(pk=document.pk)
        return Response(DocumentListSerializer(updated, context={'request': request}).data)

    @action(detail=False, methods=['get'])
    def authors(self, request):
        """Twórcy instrukcji – do filtra listy."""
        authors = User.objects.filter(doc_documents__isnull=False).distinct().order_by('last_name', 'first_name')
        return Response([{'id': author.id, 'name': user_display_name(author)} for author in authors])


def _steps_queryset():
    return (
        ApprovalStep.objects
        .select_related(
            'decided_by', 'assigned_to', 'version__uploaded_by', 'version__document__factory', 'version__document__department',
            'version__document__phase__operation__family',
        )
        .prefetch_related(Prefetch(
            'version__approval_steps',
            queryset=ApprovalStep.objects.select_related('decided_by', 'assigned_to').prefetch_related(
                'attachments',
                Prefetch('assignment_log', queryset=StepAssignmentLog.objects.select_related('from_user', 'to_user', 'by_user')),
            ),
        ))
    )


class PendingApprovalsView(APIView):
    """
    Aktywne kroki, przy których użytkownik ma coś do zrobienia:
    - manager sekcji: wszystkie aktywne kroki sekcji (przypisanie i ewentualnie decyzja),
    - osoba wskazana przez managera: kroki przypisane do niej,
    - sekcje bez managera: kroki sekcji, do której należy.
    """
    permission_classes = [HasDocAccess]
    allow_external = True  # firma zewnętrzna: skrzynka akceptacji

    def get(self, request):
        user = request.user
        managed = managed_sections(user)
        # Firma zewnętrzna widzi wyłącznie kroki przypisane do niej (nigdy „dowolna osoba z sekcji”)
        unmanaged_member = {section for section in member_sections(user)
                            if not is_managed(section) and section != EXTERNAL_SECTION}
        sync_substitutions()  # zastępstwa, które właśnie się zaczęły / skończyły
        # Sekcja bez managera: krok widzą wszyscy z sekcji, dopóki nie zostanie przekazany konkretnej osobie
        visibility = (Q(assigned_to=user) | Q(section__in=managed)
                      | Q(section__in=unmanaged_member, assigned_to__isnull=True))
        # Zmianowy: kroki Production przypisane jego supervisorom
        covered = production.covered_supervisor_ids(user)
        if covered:
            visibility |= Q(section=production.PRODUCTION_SECTION, assigned_to_id__in=covered)
        candidates = _steps_queryset().filter(
            visibility,
            status=ApprovalStep.Status.PENDING,
            version__status=DocumentVersion.Status.PENDING,
            version__deleted_at__isnull=True,
        ).order_by('version__created_at')
        active = [step for step in candidates if step in step.version.active_steps()]
        return Response(PendingApprovalSerializer(active, many=True, context={'request': request}).data)


class AssignStepView(APIView):
    """
    Przekazanie oczekującego kroku innej osobie z tej samej sekcji (body: user, comment) – może to zrobić
    każdy z sekcji (także BHP), twórca instrukcji lub administrator. Każda zmiana trafia do logu.
    """
    permission_classes = [HasDocAccess]

    def post(self, request, step_id):
        with transaction.atomic():
            step = get_object_or_404(ApprovalStep.objects.select_related('version'), pk=step_id)
            version = get_object_or_404(DocumentVersion.objects.select_for_update().select_related('document'),
                                        pk=step.version_id)
            step.refresh_from_db()

            if not can_reassign_step(request.user, step, version):
                return Response({'detail': 'Nie możesz zmienić osoby przy tym kroku.'}, status=status.HTTP_403_FORBIDDEN)

            chosen = section_people(step.section).filter(pk=request.data.get('user')).first()
            if not chosen:
                return Response({'detail': 'Wybierz aktywną osobę z tej sekcji.'}, status=status.HTTP_400_BAD_REQUEST)
            # Wybrana osoba ma dziś zastępstwo – krok dostaje zastępca
            assignee, substitution = resolve_assignee(chosen, step.section)
            if assignee.pk == step.assigned_to_id:
                detail = (f'{user_display_name(chosen)} ma zastępstwo – krok i tak jest już u {user_display_name(assignee)}.'
                          if substitution else 'Ta osoba jest już wskazana.')
                return Response({'detail': detail}, status=status.HTTP_400_BAD_REQUEST)

            previous = step.assigned_to
            reason = reassign_reason(request.user, step, version)
            step.assigned_to = assignee
            step.assigned_by = request.user
            step.assigned_at = timezone.now()
            step.save(update_fields=['assigned_to', 'assigned_by', 'assigned_at', 'updated_at'])
            StepAssignmentLog.objects.create(
                step=step, from_user=previous, to_user=chosen, by_user=request.user, reason=reason,
                comment=str(request.data.get('comment', '')).strip()[:2000],
            )
            note = ''
            if substitution:
                StepAssignmentLog.objects.create(
                    step=step, from_user=chosen, to_user=assignee, by_user=request.user,
                    reason=StepAssignmentLog.Reason.SUBSTITUTE, comment='Wybrana osoba ma zastępstwo',
                )
                note = f' – w zastępstwie za {user_display_name(chosen)} do {substitution.date_to:%d.%m.%Y}'
            # Powiadomienie tylko, gdy krok już czeka na decyzję – przyszłe kroki powiadomią po swojej kolejce
            if step in version.active_steps():
                notify_assigned(step, actor=request.user, previous=previous, note=note)

        step = _steps_queryset().get(pk=step.pk)
        return Response(PendingApprovalSerializer(step, context={'request': request}).data)


class SectionPeopleView(APIView):
    """
    Osoby, które mogą rozpatrzyć krok sekcji (?section=), do okna wyboru osoby.
    Na górze proponowane: osoby, które już akceptowały tę sekcję w rodzinie (?family= albo ?document=),
    częściej i ostatnio – wyżej; dalej alfabetycznie.
    """
    permission_classes = [HasDocAccess]

    def get(self, request):
        section = request.query_params.get('section', '')
        if section not in DOC_SECTIONS:
            return Response({'detail': 'Nieznana sekcja.'}, status=status.HTTP_400_BAD_REQUEST)

        family_id = request.query_params.get('family')
        document_id = request.query_params.get('document')
        if not family_id and document_id and str(document_id).isdigit():
            family_id = Document.objects.filter(pk=document_id).values_list('phase__operation__family_id', flat=True).first()

        history = {}
        if family_id and str(family_id).isdigit():
            steps = ApprovalStep.objects.filter(section=section, version__document__phase__operation__family_id=family_id)
            # Wskazane osoby; przy krokach bez wskazania (sprzed zmian) – ten, kto zdecydował
            rows = list(steps.filter(assigned_to__isnull=False).values('assigned_to')
                        .annotate(n=Count('id'), last=Max('created_at')).values_list('assigned_to', 'n', 'last'))
            rows += list(steps.filter(assigned_to__isnull=True, decided_by__isnull=False).values('decided_by')
                         .annotate(n=Count('id'), last=Max('created_at')).values_list('decided_by', 'n', 'last'))
            for user_id, count, last in rows:
                prev_count, prev_last = history.get(user_id, (0, None))
                history[user_id] = (prev_count + count, max(filter(None, [prev_last, last])))

        manager_group = SECTION_MANAGERS.get(section)
        candidates = list(section_people(section).prefetch_related('groups'))
        away = away_map(person.id for person in candidates)
        people = []
        for person in candidates:
            count, last = history.get(person.id, (0, None))
            absence = away.get(person.id)
            people.append({
                'away_until': absence.date_to if absence else None,
                'substitute_name': user_display_name(absence.substitute) if absence else '',
                'id': person.id,
                'name': user_display_name(person),
                'is_manager': bool(manager_group) and any(g.name == manager_group for g in person.groups.all()),
                'suggested': count > 0,
                'suggested_count': count,
                '_last': last,
            })
        suggested = sorted((p for p in people if p['suggested']),
                           key=lambda p: (-p['suggested_count'], -(p['_last'].timestamp() if p['_last'] else 0)))
        others = sorted((p for p in people if not p['suggested']), key=lambda p: p['name'].lower())
        for person in people:
            person.pop('_last')
        return Response(suggested + others)


class ApprovalStepDecisionView(APIView):
    """
    Zatwierdzenie / odrzucenie kroku przez osobę z jego sekcji.
    Odrzucenie (powód + opcjonalne pliki "files", np. zrzuty ekranu) kończy całą wersję;
    zatwierdzenie ostatniego kroku zatwierdza wersję (operatorzy ją widzą).
    """
    permission_classes = [HasDocAccess]
    allow_external = True  # firma zewnętrzna: skrzynka akceptacji
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def post(self, request, step_id, decision):
        files = request.FILES.getlist('files') if decision == 'reject' else []
        if len(files) > MAX_NOTE_FILES:
            return Response({'detail': f'Możesz dołączyć maksymalnie {MAX_NOTE_FILES} plików.'},
                            status=status.HTTP_400_BAD_REQUEST)
        too_big = next((f for f in files if f.size > MAX_NOTE_FILE_SIZE), None)
        if too_big:
            return Response(
                {'detail': f'Plik {too_big.name} jest za duży (maks. {MAX_NOTE_FILE_SIZE // (1024 * 1024)} MB).'},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            # Blokada wersji – dwie osoby z sekcji nie zdecydują jednocześnie
            step = get_object_or_404(ApprovalStep.objects.select_related('version'), pk=step_id)
            version = get_object_or_404(DocumentVersion.objects.select_for_update(), pk=step.version_id)
            step.refresh_from_db()

            if not can_decide_step(request.user, step):
                detail = ('Ten krok rozpatruje osoba wskazana przez managera sekcji.'
                          if is_managed(step.section) and step.section in user_sections(request.user)
                          else 'Ten krok akceptuje inna sekcja.')
                return Response({'detail': detail}, status=status.HTTP_403_FORBIDDEN)
            if step not in version.active_steps():
                return Response(
                    {'detail': 'Ten krok nie czeka teraz na decyzję (został już rozpatrzony albo jeszcze nie jego kolej).'},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            comment = str(request.data.get('comment', '')).strip()
            if decision == 'reject' and not comment:
                return Response({'detail': 'Podaj powód odrzucenia.'}, status=status.HTTP_400_BAD_REQUEST)

            now = timezone.now()
            step.status = ApprovalStep.Status.APPROVED if decision == 'approve' else ApprovalStep.Status.REJECTED
            step.decided_by = request.user
            step.decided_at = now
            step.comment = comment
            step.save(update_fields=['status', 'decided_by', 'decided_at', 'comment', 'updated_at'])

            for uploaded in files:
                ApprovalStepAttachment.objects.create(
                    step=step,
                    file=uploaded,
                    original_filename=os.path.basename(uploaded.name),
                    content_type=uploaded.content_type or '',
                    uploaded_by=request.user,
                )

            version_finished = decision == 'reject' or not version.active_steps()
            if version_finished:
                version.status = (
                    DocumentVersion.Status.REJECTED if decision == 'reject' else DocumentVersion.Status.APPROVED
                )
                version.decided_by = request.user
                version.decided_at = now
                version.decision_comment = comment
                version.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_comment', 'updated_at'])
                # PDF gotowy -> stopka z zatwierdzeniami; jeśli konwersja jeszcze trwa, dołoży ją callback
                conversion.request_approval_footer(version)

            mark_step_read(step)
            if version_finished:
                notify_version_finished(version, actor=request.user, comment=comment)
            else:
                notify_active_steps(version, actor=request.user)

        step = _steps_queryset().get(pk=step.pk)
        return Response(PendingApprovalSerializer(step, context={'request': request}).data)


# --- Powiadomienia -----------------------------------------------------------

NOTIFICATIONS_LIMIT = 30


class NotificationsView(APIView):
    """Ostatnie powiadomienia zalogowanego użytkownika + liczba nieprzeczytanych (front odpytuje cyklicznie)."""
    permission_classes = [HasDocAccess]
    allow_external = True  # firma zewnętrzna: skrzynka akceptacji

    def get(self, request):
        sync_substitutions()
        mine = Notification.objects.filter(recipient=request.user, document__deleted_at__isnull=True).exclude(
            version__deleted_at__isnull=False)
        unread = mine.filter(read_at__isnull=True).count()
        latest = mine.select_related('actor')[:NOTIFICATIONS_LIMIT]
        return Response({'unread_count': unread, 'results': NotificationSerializer(latest, many=True).data})


class NotificationReadView(APIView):
    """Oznaczenie jednego (notification_id) albo wszystkich powiadomień jako przeczytanych."""
    permission_classes = [HasDocAccess]
    allow_external = True  # firma zewnętrzna: skrzynka akceptacji

    def post(self, request, notification_id=None):
        unread = Notification.objects.filter(recipient=request.user, read_at__isnull=True)
        if notification_id is not None:
            get_object_or_404(Notification, pk=notification_id, recipient=request.user)
            unread = unread.filter(pk=notification_id)
        unread.update(read_at=timezone.now())
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- Produkcja: „W realizacji” i „Nowe” ------------------------------------------

class ProductionInProgressView(APIView):
    """Wersje czekające na akceptację w departamentach użytkownika – gdzie utknęły (bez pliku i treści)."""
    permission_classes = [IsProductionMember]

    def get(self, request):
        department_ids = production.user_department_ids(request.user)
        versions = production.in_progress_versions(department_ids) if department_ids else []
        return Response({
            'has_departments': bool(department_ids),
            'results': [production.in_progress_payload(version) for version in versions],
        })


class NewInstructionsView(APIView):
    """Nowe zatwierdzone instrukcje z departamentów użytkownika, jeszcze bez „Zrozumiałem” (front odpytuje cyklicznie)."""
    permission_classes = [IsProductionMember]

    def get(self, request):
        notices = list(production.pending_notices(request.user))
        return Response({
            'count': len(notices),
            'results': [production.new_instruction_payload(notice) for notice in notices],
        })


class NewInstructionAckView(APIView):
    """„Zrozumiałem” – wpis znika z „Nowe” (zostaje data potwierdzenia)."""
    permission_classes = [IsProductionMember]

    def post(self, request, notice_id):
        notice = get_object_or_404(NewInstructionNotice, pk=notice_id, recipient=request.user)
        if notice.acknowledged_at is None:
            notice.acknowledged_at = timezone.now()
            notice.save(update_fields=['acknowledged_at'])
        return Response(status=status.HTTP_204_NO_CONTENT)


def _can_see_unapproved(user, version) -> bool:
    """Niezatwierdzoną wersję (i notatki do niej) widzą dodający, administrator i sekcje z jej ścieżki
    (także z rund zamkniętych wycofaniem do poprawy)."""
    if can_add_documents(user):
        return True
    path_sections = set(
        ApprovalStep.objects.filter(Q(version=version) | Q(revision__version=version)).values_list('section', flat=True)
    )
    return bool(path_sections & user_sections(user))


@method_decorator(xframe_options_sameorigin, name='dispatch')
class StepAttachmentFileView(APIView):
    """Plik z notatki do decyzji (np. zrzut ekranu przy odrzuceniu)."""
    permission_classes = [HasDocAccess]

    def get(self, request, attachment_id):
        attachment = get_object_or_404(
            ApprovalStepAttachment.objects.select_related('step__version', 'step__revision__version'), pk=attachment_id)
        if not _can_see_unapproved(request.user, attachment.step.owner_version):
            raise Http404
        try:
            file = attachment.file.open('rb')
        except FileNotFoundError:
            raise Http404
        return FileResponse(file, as_attachment=False, filename=attachment.original_filename)


@method_decorator(xframe_options_sameorigin, name='dispatch')
class DocumentVersionFileView(APIView):
    """
    Plik wersji do wyświetlenia w przeglądarce.
    Zatwierdzone wersje – każdy z dostępem do DOC; pozostałe – dodający, administrator
    oraz osoby z sekcji, które są w ścieżce akceptacji tej wersji.
    """
    permission_classes = [HasDocAccess]
    allow_external = True  # firma zewnętrzna: skrzynka akceptacji

    def get(self, request, version_id):
        version = get_object_or_404(DocumentVersion.objects.select_related('document'), pk=version_id)
        if is_external(request.user):
            return _external_pdf_response(request, version)
        if version.status != DocumentVersion.Status.APPROVED and not _can_see_unapproved(request.user, version):
            raise Http404
        # ?variant=pdf – PDF z konwertera (arkusze); bez parametru – oryginalny plik
        if request.query_params.get('variant') == 'pdf':
            if version.conversion_status != DocumentVersion.ConversionStatus.DONE or not version.pdf_file:
                raise Http404
            source, filename = version.pdf_file, f"{os.path.splitext(version.original_filename)[0]}.pdf"
        else:
            source, filename = version.file, version.original_filename
        try:
            file = source.open('rb')
        except FileNotFoundError:
            raise Http404
        return FileResponse(file, as_attachment=False, filename=filename)


@method_decorator(xframe_options_sameorigin, name='dispatch')
class RevisionFileView(APIView):
    """Plik (?variant=pdf – PDF) z rundy zamkniętej wycofaniem do poprawy – jak niezatwierdzona wersja."""
    permission_classes = [HasDocAccess]

    def get(self, request, revision_id):
        revision = get_object_or_404(VersionRevision.objects.select_related('version__document'), pk=revision_id)
        if not _can_see_unapproved(request.user, revision.version):
            raise Http404
        if request.query_params.get('variant') == 'pdf':
            if not revision.pdf_file:
                raise Http404
            source, filename = revision.pdf_file, f"{os.path.splitext(revision.original_filename)[0]}.pdf"
        else:
            source, filename = revision.file, revision.original_filename
        try:
            file = source.open('rb')
        except FileNotFoundError:
            raise Http404
        return FileResponse(file, as_attachment=False, filename=filename)


def _external_pdf_response(request, version):
    """Firma zewnętrzna: tylko PDF wersji, w której ma (miała) własny krok – nigdy oryginalny arkusz."""
    if not version.approval_steps.filter(assigned_to=request.user).exists():
        raise Http404
    if version.conversion_status == DocumentVersion.ConversionStatus.DONE and version.pdf_file:
        source = version.pdf_file
    elif version.original_filename.lower().endswith('.pdf'):
        source = version.file
    else:
        raise Http404  # arkusz jeszcze bez PDF
    try:
        file = source.open('rb')
    except FileNotFoundError:
        raise Http404
    return FileResponse(file, as_attachment=False, filename=f"{version.document.number}_v{version.version_number}.pdf")


class ConversionCallbackView(APIView):
    """
    Wynik konwersji z BGS-converter (bez sesji użytkownika – uwierzytelnia wspólny klucz X-Api-Key).
    Przyjmowany tylko dla bieżącego zlecenia wersji (job_id), inaczej 409 – konwerter nie ponawia.
    """
    authentication_classes = []
    permission_classes = [AllowAny]
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, version_id):
        api_key = settings.DOC_CONVERTER_API_KEY
        if not api_key or not hmac.compare_digest(request.headers.get('X-Api-Key', ''), api_key):
            return Response({'detail': 'Nieprawidłowy klucz API.'}, status=status.HTTP_401_UNAUTHORIZED)

        Status = DocumentVersion.ConversionStatus
        with transaction.atomic():
            version = get_object_or_404(DocumentVersion.all_objects.select_for_update(), pk=version_id)
            if version.conversion_status != Status.PENDING or version.conversion_job_id != request.data.get('job_id'):
                return Response({'detail': 'Nieaktualne zlecenie konwersji.'}, status=status.HTTP_409_CONFLICT)

            pdf = request.FILES.get('pdf')
            if request.data.get('status') == 'done' and pdf:
                version.pdf_file.save(f"{os.path.splitext(version.original_filename)[0]}.pdf", pdf, save=False)
                version.conversion_status = Status.DONE
                version.conversion_error = ''
                version.approvals_stamped_at = None  # nowy PDF jest bez stopki
            else:
                version.conversion_status = Status.FAILED
                version.conversion_error = (request.data.get('error') or 'Konwerter nie zwrócił pliku PDF.')[:2000]
            version.save(update_fields=['pdf_file', 'conversion_status', 'conversion_error',
                                        'approvals_stamped_at', 'updated_at'])
            # Wersję zatwierdzono, zanim PDF był gotowy – stopka z zatwierdzeniami teraz
            conversion.request_approval_footer(version)
        return Response(status=status.HTTP_204_NO_CONTENT)


class RetryConversionView(APIView):
    """Ponowienie konwersji po błędzie (lub gdy zlecenie zbyt długo wisi „w toku”)."""
    permission_classes = [CanAddDocuments]

    def post(self, request, version_id):
        version = get_object_or_404(DocumentVersion.objects.select_related('document'), pk=version_id)
        if not conversion.can_retry(version):
            return Response({'detail': 'Tej konwersji nie można teraz ponowić.'}, status=status.HTTP_400_BAD_REQUEST)
        with transaction.atomic():
            conversion.request_conversion(version)
        return Response({'conversion_status': version.conversion_status}, status=status.HTTP_202_ACCEPTED)


# --- Widok operatora -------------------------------------------------------

class OperatorDocumentsView(APIView):
    """
    Panel stanowiska (publiczny, bez logowania): dokumenty fazy z ich najnowszą zatwierdzoną wersją.
    Front odpytuje to cyklicznie (polling). Niezatwierdzone wersje nigdy tu nie trafiają.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        phase_id = request.query_params.get('phase')
        if not phase_id or not str(phase_id).isdigit():
            return Response({'detail': 'Wybierz fazę.'}, status=status.HTTP_400_BAD_REQUEST)

        approved = DocumentVersion.objects.filter(status=DocumentVersion.Status.APPROVED).order_by('-version_number')
        documents = Document.objects.filter(
            phase_id=phase_id, phase__is_active=True, versions__status=DocumentVersion.Status.APPROVED,
            versions__deleted_at__isnull=True,
        )
        # Opcjonalne zawężenie: ?factory=<id>&department=<id> (jak filtry w „Dokumentacji”)
        for param in ('factory', 'department'):
            value = request.query_params.get(param, '').strip()
            if value.isdigit():
                documents = documents.filter(**{f'{param}_id': int(value)})
        documents = (
            documents
            .distinct()
            .order_by('title')
            .prefetch_related(Prefetch('versions', queryset=approved, to_attr='current_versions'))
        )
        return Response(OperatorDocumentSerializer(documents, many=True).data)


# Panel stanowiska: droga od pozycji słownika do jej dokumentów (zawężanie list do fabryki / departamentu)
SCOPED_DOCUMENTS_PATH = {Family: 'phase__operation__family', Operation: 'phase__operation', Phase: 'phase'}


class OperatorDictionaryView(APIView):
    """
    Panel stanowiska: aktywne rodziny / operacje (?family=) / fazy (?operation=) / fabryki / departamenty – tylko do
    odczytu, bez logowania. Rodziny, operacje i fazy z ?factory= / ?department= – tylko te z instrukcjami z zakresu.
    """
    authentication_classes = []
    permission_classes = [AllowAny]
    model = None
    serializer_class = None
    parent_field = None

    def get(self, request):
        queryset = self.model.objects.filter(is_active=True)
        # Serializery operacji i faz podają nazwy rodzica (rodzina, operacja) – bez zapytania na wiersz
        if self.model is Operation:
            queryset = queryset.select_related('family')
        elif self.model is Phase:
            queryset = queryset.select_related('operation__family')
        if self.parent_field:
            parent_id = request.query_params.get(self.parent_field)
            if not parent_id or not str(parent_id).isdigit():
                return Response([])
            queryset = queryset.filter(**{f"{self.parent_field}_id": parent_id, f"{self.parent_field}__is_active": True})
        if self.model in SCOPED_DOCUMENTS_PATH:
            queryset = self._only_with_documents_in_scope(queryset, request.query_params)
        return Response(self.serializer_class(queryset, many=True).data)

    def _only_with_documents_in_scope(self, queryset, params):
        """
        Wybrana fabryka / departament (?factory=, ?department=): tylko rodziny, operacje i fazy, w których są
        zatwierdzone instrukcje z tego zakresu – operator nie wybierze miejsca, w którym nic mu się nie pokaże.
        """
        scope = {f'{param}_id': int(params[param]) for param in ('factory', 'department')
                 if str(params.get(param, '')).strip().isdigit()}
        if not scope:
            return queryset
        documents = Document.objects.filter(
            phase__is_active=True, versions__status=DocumentVersion.Status.APPROVED, versions__deleted_at__isnull=True,
            **{SCOPED_DOCUMENTS_PATH[self.model]: OuterRef('pk')}, **scope,
        )
        return queryset.filter(Exists(documents))


@method_decorator(xframe_options_sameorigin, name='dispatch')
class OperatorVersionFileView(APIView):
    """Panel stanowiska: plik (lub PDF z konwertera, ?variant=pdf) wyłącznie zatwierdzonej wersji – bez logowania."""
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request, version_id):
        version = get_object_or_404(DocumentVersion, pk=version_id, status=DocumentVersion.Status.APPROVED)
        if request.query_params.get('variant') == 'pdf':
            if version.conversion_status != DocumentVersion.ConversionStatus.DONE or not version.pdf_file:
                raise Http404
            source, filename = version.pdf_file, f"{os.path.splitext(version.original_filename)[0]}.pdf"
        else:
            source, filename = version.file, version.original_filename
        try:
            file = source.open('rb')
        except FileNotFoundError:
            raise Http404
        return FileResponse(file, as_attachment=False, filename=filename)


class VerifyDocumentView(APIView):
    """
    Sprawdzenie aktualności wydrukowanej instrukcji po zeskanowaniu kodu DataMatrix z 1. strony
    (publiczne, bez logowania). ?code=<treść kodu> – np. „BGSDOC|INS-0006|2|…” albo ręcznie „INS-0006 v2”.

    status: current – to obowiązująca wersja; outdated – obowiązuje nowsza; pending – wersja jeszcze
    niezatwierdzona; rejected – wersja odrzucona; unknown – nie ma takiego dokumentu / wersji.
    Plik zwracany jest wyłącznie dla zatwierdzonej (obowiązującej) wersji.
    """
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        parsed = conversion.parse_stamp(request.query_params.get('code', ''))
        if not parsed:
            return Response({'detail': 'Nie rozpoznano kodu dokumentu BGS::DOC.'}, status=status.HTTP_400_BAD_REQUEST)
        document_id, version_number = parsed
        scanned = {'number': f"INS-{document_id:04d}", 'version': version_number}

        document = Document.objects.select_related('phase__operation__family').filter(pk=document_id).first()
        scanned_version = document.versions.filter(version_number=version_number).first() if document else None
        if not scanned_version:
            return Response({'status': 'unknown', 'scanned': scanned, 'document': None, 'current': None})

        current = (document.versions.filter(status=DocumentVersion.Status.APPROVED)
                   .order_by('-version_number').first())
        if scanned_version.status in (DocumentVersion.Status.PENDING, DocumentVersion.Status.WITHDRAWN):
            result = 'pending'
        elif scanned_version.status == DocumentVersion.Status.REJECTED:
            result = 'rejected'
        else:
            result = 'current' if current and current.pk == scanned_version.pk else 'outdated'

        phase = document.phase
        return Response({
            'status': result,
            'scanned': scanned,
            'document': {
                'number': document.number,
                'title': document.title,
                'family': phase.operation.family.name,
                'operation': phase.operation.name,
                'phase': phase.name,
            },
            'current': current and {
                'version_number': current.version_number,
                'approved_at': current.decided_at,
                'file_url': _operator_view_url(current),
            },
        })


def _operator_view_url(version) -> str:
    """Publiczny adres zatwierdzonej wersji – PDF z konwertera, jeśli jest, inaczej oryginalny plik."""
    url = f"/api/doc/operator/versions/{version.id}/file/"
    if version.conversion_status == DocumentVersion.ConversionStatus.DONE and version.pdf_file:
        return url + '?variant=pdf'
    return url


# --- Użytkownicy (panel administratora DOC) --------------------------------

class DocUserViewSet(mixins.ListModelMixin, mixins.CreateModelMixin, mixins.UpdateModelMixin,
                     viewsets.GenericViewSet):
    """
    Lista wszystkich użytkowników (żeby można było nadać DOC także osobom z UR),
    zakładanie kont DOC i ustawianie ról / sekcji. ?search=, ?doc_only=1
    """
    permission_classes = [IsDocAdmin]
    serializer_class = DocUserSerializer
    http_method_names = ['get', 'post', 'patch']

    def get_queryset(self):
        queryset = User.objects.prefetch_related('groups').order_by('last_name', 'first_name', 'username')
        # Konta z dostępem do panelu Django (superuser / staff) widzi i edytuje tu tylko superadministrator
        # (jak w managerze warsztatów) – pozostałym nie pokazują się i nie da się ich zmienić
        if not self.request.user.is_superuser:
            queryset = queryset.exclude(Q(is_superuser=True) | Q(is_staff=True))
        # Konta firm zewnętrznych są tylko w „Firmy zewnętrzne” – tu ich nie widać i nie da się ich zmienić
        queryset = queryset.exclude(groups__name=ROLE_EXTERNAL).exclude(external_company__isnull=False)
        params = self.request.query_params
        search = params.get('search', '').strip()
        if search:
            queryset = queryset.filter(
                Q(username__icontains=search) | Q(first_name__icontains=search)
                | Q(last_name__icontains=search) | Q(email__icontains=search)
            )
        if params.get('doc_only') in ('1', 'true'):
            queryset = queryset.filter(groups__name__startswith='doc_').distinct()
        return queryset

    def create(self, request, *args, **kwargs):
        serializer = DocUserCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        password = ''.join(secrets.choice(string.ascii_letters + string.digits) for _ in range(16))
        with transaction.atomic():
            # Konto nieaktywne do czasu ustawienia hasła przez użytkownika ("Nowy użytkownik" na ekranie logowania)
            user = User.objects.create_user(
                username=generate_unique_username(data['first_name'], data['last_name']),
                password=password,
                first_name=data['first_name'],
                last_name=data['last_name'],
                email=data['email'],
                card_code=data['card_code'],
                main_page='DOC',
                is_active=False,
                is_in_change_password=True,
            )
            groups = set(data.get('roles', [])) | set(data.get('sections', [])) | set(data.get('managers', []))
            try:
                set_user_doc_groups(user, groups)
            except ValueError as exc:
                transaction.set_rollback(True)
                return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        user = self.get_queryset().get(pk=user.pk)
        return Response(DocUserSerializer(user).data, status=status.HTTP_201_CREATED)

    def partial_update(self, request, *args, **kwargs):
        user = self.get_object()
        serializer = DocUserGroupsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        current = DocUserSerializer(user).data
        roles = set(data['roles']) if 'roles' in data else set(current['roles'])
        sections = set(data['sections']) if 'sections' in data else set(current['sections'])
        managers = set(data['managers']) if 'managers' in data else set(current['managers'])
        try:
            set_user_doc_groups(user, roles | sections | managers)
        except ValueError as exc:
            return Response({'detail': str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        user = self.get_queryset().get(pk=user.pk)
        return Response(DocUserSerializer(user).data)


class SubstitutionsView(APIView):
    """
    Zastępstwa zalogowanego: GET – moje (nieobecności) i te, w których zastępuję; POST – nowe zastępstwo
    (substitute, date_from, date_to, comment). Zakończone dawniej niż dziś nie są zwracane.
    """
    permission_classes = [HasDocAccess]

    @staticmethod
    def _row(item, today):
        return {
            'id': item.id,
            'user': {'id': item.user_id, 'name': user_display_name(item.user)},
            'substitute': {'id': item.substitute_id, 'name': user_display_name(item.substitute)},
            'date_from': item.date_from,
            'date_to': item.date_to,
            'comment': item.comment,
            'is_active': item.date_from <= today <= item.date_to,
        }

    def get(self, request):
        sync_substitutions()
        today = timezone.localdate()
        current = Substitution.objects.filter(date_to__gte=today).select_related('user', 'substitute')
        return Response({
            'mine': [self._row(item, today) for item in current.filter(user=request.user)],
            'substituting': [self._row(item, today) for item in current.filter(substitute=request.user)],
        })

    def post(self, request):
        today = timezone.localdate()
        try:
            date_from = date.fromisoformat(str(request.data.get('date_from', '')))
            date_to = date.fromisoformat(str(request.data.get('date_to', '')))
        except ValueError:
            return Response({'detail': 'Podaj daty od i do.'}, status=status.HTTP_400_BAD_REQUEST)
        if date_to < date_from:
            return Response({'detail': 'Data „do” nie może być wcześniejsza niż „od”.'}, status=status.HTTP_400_BAD_REQUEST)
        if date_to < today:
            return Response({'detail': 'Ten termin już minął.'}, status=status.HTTP_400_BAD_REQUEST)

        substitute = substitution_candidates(request.user).filter(pk=request.data.get('substitute')).first()
        if not substitute:
            return Response({'detail': 'Wybierz aktywną osobę ze swojej sekcji akceptującej.'},
                            status=status.HTTP_400_BAD_REQUEST)
        overlapping = Substitution.objects.filter(user=request.user, date_from__lte=date_to, date_to__gte=date_from)
        if overlapping.exists():
            return Response({'detail': 'W tym terminie masz już ustawione zastępstwo – usuń je albo wybierz inne daty.'},
                            status=status.HTTP_400_BAD_REQUEST)

        with transaction.atomic():
            item = Substitution.objects.create(
                user=request.user, substitute=substitute, date_from=date_from, date_to=date_to,
                comment=str(request.data.get('comment', '')).strip()[:255],
            )
            if date_from <= today:
                apply_substitution(item)  # zaczyna się dziś – kroki od razu u zastępcy
        return Response(self._row(item, today), status=status.HTTP_201_CREATED)


class SubstitutionDetailView(APIView):
    """
    Usunięcie (zakończenie) własnego zastępstwa; administrator DOC może usunąć dowolne.
    Trwające: nierozpatrzone kroki, które przyszły do zastępcy, wracają do nieobecnego.
    """
    permission_classes = [HasDocAccess]

    def delete(self, request, substitution_id):
        item = get_object_or_404(Substitution, pk=substitution_id)
        if item.user_id != request.user.id and not is_doc_admin(request.user):
            return Response({'detail': 'To nie Twoje zastępstwo.'}, status=status.HTTP_403_FORBIDDEN)
        with transaction.atomic():
            if item.applied_at and not item.returned_at:
                end_substitution(item)  # trwające – nierozpatrzone kroki wracają do nieobecnego
            item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class SubstitutionCandidatesView(APIView):
    """Osoby, które mogą zastępować zalogowanego: aktywne, z co najmniej jednej wspólnej sekcji akceptującej."""
    permission_classes = [HasDocAccess]

    def get(self, request):
        people = list(substitution_candidates(request.user))
        away = away_map(person.id for person in people)
        return Response({
            # Bez sekcji akceptującej zastępstwo nie ma sensu – front pokazuje wtedy wyjaśnienie zamiast formularza
            'has_sections': bool(user_sections(request.user)),
            'people': [
                {'id': person.id, 'name': user_display_name(person),
                 'away_until': away[person.id].date_to if person.id in away else None}
                for person in people
            ],
        })
