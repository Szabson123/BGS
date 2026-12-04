"""Okna priorytetu maszyn: mistrz produkcji lub kierownik warsztatu ustawia, że awarie zgłoszone w danym czasie
na maszynie (lub na całej linii) mają co najmniej wybrany priorytet."""
from django.db.models import Q

from .models import Breakdown, BreakdownMove, Machine, MachineLineName, MachinePriorityWindow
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


def resolve_priority(machine, chosen_priority, at):
    """Priorytet nowej awarii: wyższy z wybranego przez zgłaszającego i z okna priorytetu."""
    window_priority = window_priority_for(machine, at)
    if window_priority and priority_rank(window_priority) > priority_rank(chosen_priority):
        return window_priority
    return chosen_priority


def raise_open_breakdowns(window) -> int:
    """Podbija priorytet otwartych (niezakończonych) awarii zgłoszonych w czasie okna. Zwraca ich liczbę."""
    qs = Breakdown.objects.filter(
        created_at__gte=window.start_at,
        created_at__lte=window.end_at,
        priority__in=lower_priorities_than(window.priority),
    )
    if window.machine_id:
        qs = qs.filter(machine_id=window.machine_id)
    else:
        qs = qs.filter(machine__line_id=window.line_id)

    ids = list(qs.exclude(history__status=BreakdownMove.Status.ENDED).values_list('id', flat=True))
    if not ids:
        return 0
    return Breakdown.objects.filter(id__in=ids).update(priority=window.priority)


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
