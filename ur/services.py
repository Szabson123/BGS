from django.db import transaction
from django.utils import timezone
from django.db.models import Q

from .models import (Breakdown, BreakdownMove, WorkshopParticipant, AdditionalEndingBreakdownInfo, Machine,
                     ProductionTeam, CancelledBreakdownSnapshot)
from rest_framework.exceptions import PermissionDenied, ValidationError
from .priority_windows import ensure_department_free_for_high, resolve_priority
from user.models import CustomUser
from user.permissions import is_production_admin


PRODUCTION_GROUPS = ['ur_production', 'ur_production_supervisor']
NON_PRODUCTION_WORKER_GROUPS = ['ur_admin', 'ur_owner', 'ur_supervisor', 'ur_worker', 'ur_cordinator']


def production_workers_queryset():
    """Pracownicy produkcji razem z supervisorami produkcji (bez ról UR i superuserów)."""
    return (
        CustomUser.objects.filter(groups__name__in=PRODUCTION_GROUPS)
        .exclude(groups__name__in=NON_PRODUCTION_WORKER_GROUPS)
        .exclude(is_superuser=True)
        .distinct()
    )


def production_workers_visible_to(user):
    """Admin widzi wszystkich (także supervisorów); supervisor pracowników ze swoich zespołów oraz nieprzypisanych."""
    qs = production_workers_queryset()
    if is_production_admin(user):
        return qs
    # Supervisor nie widzi (ani nie może usunąć) innych supervisorów
    return qs.exclude(groups__name='ur_production_supervisor').filter(
        Q(production_teams__supervisors=user) | Q(production_teams__isnull=True)
    ).distinct()


def can_manage_reported_breakdown(user, breakdown) -> bool:
    """Anulować zgłoszenie i dopisywać do opisu może zgłaszający, mistrz produkcji, koordynator lub administrator."""
    if not user or not user.is_authenticated:
        return False
    if breakdown.reporter_id == user.id or is_production_admin(user):
        return True
    return user.groups.filter(name__in=['ur_production_supervisor', 'ur_cordinator']).exists()


def is_breakdown_workshop_owner(user, breakdown) -> bool:
    """Właściciel warsztatu (ur_owner) zarządza awariami maszyn ze swoich warsztatów; superuser – wszystkimi."""
    if not user or not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    workshop = breakdown.machine.workshop if breakdown.machine_id else None
    return (workshop is not None and workshop.owner_id == user.id
            and user.groups.filter(name='ur_owner').exists())


def owned_workshop_ids(user) -> set[int] | None:
    """Warsztaty, których awarie użytkownik może usuwać; None = wszystkie (superuser)."""
    if not user or not user.is_authenticated:
        return set()
    if user.is_superuser:
        return None
    if not user.groups.filter(name='ur_owner').exists():
        return set()
    from .models import Workshop
    return set(Workshop.objects.filter(owner=user).values_list('id', flat=True))


def _archive_and_delete(breakdown, user, action):
    history = [
        {
            "status": move.status,
            "user_id": move.user_id,
            "description": move.description,
            "created_at": move.created_at.isoformat(),
        }
        for move in breakdown.history.order_by('created_at')
    ]
    snapshot = CancelledBreakdownSnapshot.objects.create(
        original_breakdown_id=breakdown.id,
        machine=breakdown.machine,
        machine_name=breakdown.machine.name,
        reporter=breakdown.reporter,
        priority=breakdown.priority,
        description=breakdown.description,
        reported_at=breakdown.created_at,
        cancelled_by=user,
        history=history,
        action=action,
    )
    breakdown.delete()
    return snapshot


@transaction.atomic
def cancel_breakdown(breakdown_id, user):
    """Usuwa jeszcze nierozpoczętą awarię i zapisuje jej snapshot."""
    breakdown = Breakdown.objects.select_for_update().select_related('machine').get(pk=breakdown_id)

    if breakdown.history.exclude(status=BreakdownMove.Status.REPORTED).exists():
        raise ValidationError("Nie można anulować awarii, której naprawa została już rozpoczęta.")
    return _archive_and_delete(breakdown, user, CancelledBreakdownSnapshot.Action.CANCELLED)


@transaction.atomic
def delete_breakdown(breakdown_id, user):
    """Właściciel warsztatu usuwa awarię w dowolnym stanie (także zakończoną). Stan z chwili usunięcia
    zostaje w archiwum (CancelledBreakdownSnapshot, action=delete) – kto i kiedy usunął."""
    breakdown = Breakdown.objects.select_for_update().select_related('machine').get(pk=breakdown_id)
    return _archive_and_delete(breakdown, user, CancelledBreakdownSnapshot.Action.DELETED)


@transaction.atomic
def set_high_priority(breakdown_id):
    """Mistrz produkcji podnosi priorytet otwartej awarii do wysokiego."""
    breakdown = Breakdown.objects.select_for_update().select_related('machine').get(pk=breakdown_id)
    if breakdown.history.filter(status=BreakdownMove.Status.ENDED).exists():
        raise ValidationError("Nie można zmienić priorytetu zakończonej awarii.")
    if breakdown.priority != Breakdown.Priority.HIGH:
        ensure_department_free_for_high(breakdown.machine, exclude_id=breakdown.id)
        breakdown.priority = Breakdown.Priority.HIGH
        breakdown.save(update_fields=['priority', 'updated_at'])
    return breakdown


@transaction.atomic
def append_breakdown_description(breakdown_id, text):
    """Dopisuje tekst do opisu usterki w nowej linii – bez możliwości edycji wcześniejszej treści."""
    breakdown = Breakdown.objects.select_for_update().get(pk=breakdown_id)
    addition = (text or '').strip()

    if not addition:
        raise ValidationError("Wpisz treść do dopisania.")
    if breakdown.history.filter(status=BreakdownMove.Status.ENDED).exists():
        raise ValidationError("Nie można dopisywać do zakończonej awarii.")

    current = (breakdown.description or '').rstrip()
    new_description = f"{current}\n{addition}" if current else addition
    if len(new_description) > Breakdown.DESCRIPTION_MAX_LENGTH:
        raise ValidationError(f"Opis usterki może mieć maksymalnie {Breakdown.DESCRIPTION_MAX_LENGTH} znaków.")

    breakdown.description = new_description
    breakdown.save(update_fields=['description', 'updated_at'])
    return breakdown



# Role, które widzą akcje naprawcze w tabeli awarii (jak canDoRepairActions na froncie)
REPAIR_ROLE_GROUPS = ['ur_admin', 'ur_owner', 'ur_supervisor', 'ur_worker']


def has_repair_role(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    return user.is_superuser or user.groups.filter(name__in=REPAIR_ROLE_GROUPS).exists()


@transaction.atomic
def append_repair_notes(breakdown_id, user, text):
    """
    Dopisuje uwagi z naprawy w nowej linii – jak „Dopisz” przy zgłoszeniu: wcześniejszych uwag nie da się
    zmienić ani skasować, a autorem ruchu „Rozpoczęto” zostaje osoba, która podjęła naprawę.
    """
    if not has_repair_role(user):
        raise PermissionDenied("Uwagi z naprawy dopisują serwisanci UR.")

    addition = (text or '').strip()
    if not addition:
        raise ValidationError("Wpisz treść do dopisania.")

    moves = BreakdownMove.objects.select_for_update().filter(breakdown_id=breakdown_id)
    if moves.filter(status=BreakdownMove.Status.ENDED).exists():
        raise ValidationError("Nie można dopisywać uwag do zakończonej awarii.")
    started = moves.filter(status=BreakdownMove.Status.STARTED).order_by('-created_at').first()
    if started is None:
        raise ValidationError("Naprawa nie została jeszcze rozpoczęta.")

    current = (started.description or '').rstrip()
    new_description = f"{current}\n{addition}" if current else addition
    if len(new_description) > BreakdownMove.DESCRIPTION_MAX_LENGTH:
        raise ValidationError(f"Uwagi z naprawy mogą mieć maksymalnie {BreakdownMove.DESCRIPTION_MAX_LENGTH} znaków.")

    started.description = new_description
    started.save(update_fields=['description', 'updated_at'])
    return started

@transaction.atomic
def update_final_description(breakdown_id, user, text):
    """
    Zmienia opis końcowy (opis ruchu „Zakończony”). Może to zrobić tylko osoba, która zakończyła awarię;
    autor i czas zakończenia zostają bez zmian.
    """
    ended = (BreakdownMove.objects.select_for_update()
             .filter(breakdown_id=breakdown_id, status=BreakdownMove.Status.ENDED)
             .order_by('-created_at')
             .first())
    if ended is None:
        raise ValidationError("Awaria nie jest zakończona – nie ma opisu końcowego.")
    if ended.user_id != user.id:
        raise PermissionDenied("Opis końcowy może zmienić tylko osoba, która zakończyła awarię.")

    description = (text or '').strip()
    if len(description) > BreakdownMove.DESCRIPTION_MAX_LENGTH:
        raise ValidationError(f"Opis końcowy może mieć maksymalnie {BreakdownMove.DESCRIPTION_MAX_LENGTH} znaków.")

    ended.description = description
    ended.save(update_fields=['description', 'updated_at'])
    return ended


@transaction.atomic
def transfer_production_teams(from_user, to_user, teams=None):
    """Przekazuje zespoły (wszystkie albo wskazane) od jednego supervisora drugiemu."""
    qs = from_user.supervised_production_teams.all()
    if teams is not None:
        qs = qs.filter(id__in=[team.id for team in teams])

    moved = list(qs)
    for team in moved:
        team.supervisors.remove(from_user)
        team.supervisors.add(to_user)
    return moved


def create_breakdown_with_initial_move(user, Breakdown_data):
    with transaction.atomic():
        # Okno priorytetu maszyny/linii może podnieść priorytet wybrany przez zgłaszającego
        Breakdown_data = {
            **Breakdown_data,
            'priority': resolve_priority(
                Breakdown_data['machine'],
                Breakdown_data.get('priority', Breakdown.Priority.NONE),
                timezone.now(),
            ),
        }
        breakdown = Breakdown.objects.create(reporter=user, **Breakdown_data)
        BreakdownMove.objects.create(
            breakdown=breakdown,
            user=user,
            status=BreakdownMove.Status.REPORTED
        )
    return Breakdown


class MoveBreakdownService():
    def __init__(self, user, status_val, breakdown, description):
        self.status_val = status_val
        self.breakdown = breakdown
        self.description = description
        self.user = user
    
    def execute(self):
        self._move_Breakdown()

    def _move_Breakdown(self):
        self.check_is_user_participant()
        self.check_is_not_ended_Breakdown()
        self.make_move()

    def make_move(self):
        with transaction.atomic():
            obj = BreakdownMove.objects.create(
                breakdown=self.breakdown,
                status=self.status_val,
                user=self.user,
                description=self.description
            )

    def check_is_user_participant(self):
        try:
            participant = WorkshopParticipant.objects.get(
                user = self.user,
                workshop = self.breakdown.machine.workshop
            )
        except:
            raise ValidationError('You are not participant in this workshop you cant move Breakdowns')
    
    def check_is_not_ended_Breakdown(self):
        obj = BreakdownMove.objects.filter(
            breakdown = self.breakdown,
            status = BreakdownMove.Status.ENDED
        ).exists()

        if obj:
            raise ValidationError('This Breakdown is ended')


class EndBreakdownService():
    def __init__(self, user, breakdown, description, closing_breakdown_type, responsible_for_breakdown):
        self.user = user
        self.breakdown = breakdown
        self.description = description
        self.closing_types = closing_breakdown_type
        self.responsible_people = responsible_for_breakdown
    
    @transaction.atomic
    def execute(self):
        self.check_is_user_participant()
        self.check_is_not_ended()

        move = BreakdownMove.objects.create(
            breakdown=self.breakdown,
            user=self.user,
            status=BreakdownMove.Status.ENDED,
            description=self.description
        )
        
        ending_info = AdditionalEndingBreakdownInfo.objects.create(
                breakdown=self.breakdown,
                closing_breakdown_type=self.closing_types,
                responsible_for_breakdown=self.responsible_people
            )
        
        ending_info.save()
    

    def check_is_user_participant(self):
        try:
            participant = WorkshopParticipant.objects.get(
                user = self.user,
                workshop = self.breakdown.machine.workshop
            )

        except:
            raise ValidationError('You are not participant in this workshop you cant move Breakdowns')
    

    def check_is_not_ended(self):
        if BreakdownMove.objects.filter(breakdown=self.breakdown, status=BreakdownMove.Status.ENDED).exists():
            raise ValidationError("Ta awaria została już zakończona.")
        
        if not BreakdownMove.objects.filter(breakdown=self.breakdown, status=BreakdownMove.Status.STARTED).exists():
            raise ValidationError("Ta awaria nie została rozpoczęta (brak statusu ST)")