"""Okna priorytetu maszyn: mistrz produkcji lub kierownik warsztatu ustawia, że awarie zgłoszone w danym czasie
na maszynie (lub na całej linii) mają co najmniej wybrany priorytet."""
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import Breakdown, BreakdownMove, Department, Machine, MachineLineName, MachinePriorityWindow
from .permissions import PRODUCTION_SUPERVISOR_GROUP, WORKSHOP_MANAGER_GROUP

PRIORITY_RANK = {
    Breakdown.Priority.NONE: 0,
    Breakdown.Priority.MID: 1,
    Breakdown.Priority.HIGH: 2,
}


def priority_rank(priority) -> int:
    return PRIORITY_RANK.get(priority, 0)


def lower_priorities_than(priority):
    """Priorytety niższe od podanego – tylko takie okno może podnieść."""
    rank = priority_rank(priority)
    return [p for p, r in PRIORITY_RANK.items() if r < rank]


def window_priority_for(machine, at):
    """Najwyższy priorytet z okien obowiązujących dla maszyny w chwili `at` (None, gdy brak okna)."""
    target_q = Q(machine_id=machine.id)
    if machine.line_id:
        target_q |= Q(line_id=machine.line_id)

    priorities = MachinePriorityWindow.objects.filter(
        target_q, start_at__lte=at, end_at__gte=at
    ).values_list('priority', flat=True)
    return max(priorities, key=priority_rank, default=None)


# --- Limit: jedna otwarta awaria z wysokim priorytetem na departament ---

def lock_department(department_id):
    """Blokuje wiersz departamentu do końca transakcji – dwie równoległe operacje nie nadadzą dwóch wysokich."""
    if department_id:
        Department.objects.select_for_update().filter(pk=department_id).first()


def open_high_breakdown_in_department(department_id, exclude_id=None):
    """Otwarta (niezakończona) awaria z wysokim priorytetem w departamencie albo None."""
    if not department_id:
        return None
    qs = (Breakdown.objects
          .filter(machine__department_id=department_id, priority=Breakdown.Priority.HIGH)
          .exclude(history__status=BreakdownMove.Status.ENDED)
          .select_related('machine', 'machine__department'))
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    return qs.order_by('created_at').first()


def ensure_department_free_for_high(machine, exclude_id=None):
    """Ręczne nadanie wysokiego priorytetu: blokada, gdy w departamencie jest już otwarta wysoka awaria."""
    lock_department(machine.department_id)
    existing = open_high_breakdown_in_department(machine.department_id, exclude_id=exclude_id)
    if existing:
        raise ValidationError(
            f"W departamencie {existing.machine.department.name} jest już otwarta awaria z wysokim priorytetem: "
            f"{existing.machine.name} (#{existing.id}). Najpierw musi zostać zakończona."
        )


def capped_auto_priority(machine, priority, exclude_id=None):
    """Priorytet nadawany automatycznie (z okna): wysoki, gdy departament jest wolny, inaczej średni."""
    if priority != Breakdown.Priority.HIGH:
        return priority
    lock_department(machine.department_id)
    if open_high_breakdown_in_department(machine.department_id, exclude_id=exclude_id):
        return Breakdown.Priority.MID
    return priority


def resolve_priority(machine, chosen_priority, at):
    """Priorytet nowej awarii: wyższy z wybranego przez zgłaszającego i z okna priorytetu.
    Wysoki wybrany ręcznie przy zajętym departamencie – błąd; wysoki z okna – obniżony do średniego."""
    if chosen_priority == Breakdown.Priority.HIGH:
        ensure_department_free_for_high(machine)
        return chosen_priority

    window_priority = window_priority_for(machine, at)
    if window_priority and priority_rank(window_priority) > priority_rank(chosen_priority):
        return capped_auto_priority(machine, window_priority)
    return chosen_priority


def raise_open_breakdowns(window) -> int:
    """Podbija priorytet otwartych (niezakończonych) awarii zgłoszonych w czasie okna. Zwraca ich liczbę.
    Wysoki dostaje najstarsza awaria w departamencie bez otwartej wysokiej, pozostałe – średni."""
    qs = Breakdown.objects.filter(
        created_at__gte=window.start_at,
        created_at__lte=window.end_at,
        priority__in=lower_priorities_than(window.priority),
    )
    if window.machine_id:
        qs = qs.filter(machine_id=window.machine_id)
    else:
        qs = qs.filter(machine__line_id=window.line_id)

    raised = 0
    candidates = qs.exclude(history__status=BreakdownMove.Status.ENDED).select_related('machine').order_by('created_at')
    for breakdown in candidates:
        new_priority = capped_auto_priority(breakdown.machine, window.priority, exclude_id=breakdown.id)
        if priority_rank(new_priority) > priority_rank(breakdown.priority):
            breakdown.priority = new_priority
            breakdown.save(update_fields=['priority', 'updated_at'])
            raised += 1
    return raised


# --- Limit: jedno okno z wysokim priorytetem naraz na departament ---

def window_department_ids(machine=None, line=None):
    """Departamenty maszyn objętych oknem (maszyna albo wszystkie maszyny linii)."""
    qs = Machine.objects.filter(pk=machine.pk) if machine else Machine.objects.filter(line=line)
    return set(qs.exclude(department__isnull=True).values_list('department_id', flat=True))


def conflicting_high_window(machine, line, start_at, end_at, exclude_id=None):
    """Inne okno Wysoki nakładające się w czasie na maszyny z tych samych departamentów albo None."""
    dept_ids = window_department_ids(machine, line)
    if not dept_ids:
        return None
    qs = (MachinePriorityWindow.objects
          .filter(priority=Breakdown.Priority.HIGH, start_at__lt=end_at, end_at__gt=start_at)
          .filter(Q(machine__department_id__in=dept_ids) | Q(line__lines__department_id__in=dept_ids))
          .select_related('machine', 'line')
          .distinct())
    if exclude_id:
        qs = qs.exclude(pk=exclude_id)
    return qs.order_by('start_at').first()


# Serwer pracuje w UTC – w komunikatach pokazujemy czas polski
LOCAL_TZ = ZoneInfo('Europe/Warsaw')


def describe_window(window):
    target = window.machine.name if window.machine_id else f"linia {window.line.name}"
    start = timezone.localtime(window.start_at, LOCAL_TZ).strftime('%d.%m.%Y %H:%M')
    end = timezone.localtime(window.end_at, LOCAL_TZ).strftime('%d.%m.%Y %H:%M')
    return f"{target} ({start} – {end})"


def machine_scope_q(user):
    """Maszyny, którymi użytkownik może zarządzać (None = bez ograniczeń dla superusera):
    mistrz produkcji – z aktualnych departamentów, kierownik warsztatu – ze swoich warsztatów."""
    if user.is_superuser:
        return None
    groups = set(user.groups.values_list('name', flat=True))
    q = Q(pk__in=[])
    if PRODUCTION_SUPERVISOR_GROUP in groups:
        dept_ids = list(user.currentdepartments.values_list('department_id', flat=True))
        q |= Q(department_id__in=dept_ids)
    if WORKSHOP_MANAGER_GROUP in groups:
        q |= Q(workshop__owner=user) | Q(workshop__workshopparticipant__user=user)
    return q


def machines_in_scope(user):
    qs = Machine.objects.select_related('line')
    q = machine_scope_q(user)
    if q is None:
        return qs
    return qs.filter(id__in=Machine.objects.filter(q).values('id'))


def lines_in_scope(user):
    q = machine_scope_q(user)
    if q is None:
        return MachineLineName.objects.all()
    return MachineLineName.objects.filter(id__in=Machine.objects.filter(q).values('line_id'))


def windows_in_scope(user):
    qs = MachinePriorityWindow.objects.select_related('machine', 'machine__line', 'line', 'created_by')
    q = machine_scope_q(user)
    if q is None:
        return qs
    machine_ids = Machine.objects.filter(q).values('id')
    line_ids = Machine.objects.filter(q).values('line_id')
    return qs.filter(Q(machine_id__in=machine_ids) | Q(line_id__in=line_ids))
