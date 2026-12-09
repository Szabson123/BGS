"""
Terminowe zastępstwa w akceptacji (models.Substitution).

Zastępstwo przepisuje kroki na zastępcę – w sekcjach, do których zastępca należy:
- start (date_from): oczekujące kroki nieobecnego trafiają do zastępcy (log SUBSTITUTE, powiadomienie),
- w trakcie: kto wskaże nieobecnego (twórca przy wysyłce, przekierowanie), przypisuje krok od razu zastępcy,
- koniec (po date_to albo „Zakończ”): nierozpatrzone kroki, które przyszły przez zastępstwo, wracają (SUBSTITUTE_END).

Start i koniec wykonuje sync_substitutions() – wołana przy zapisie zastępstwa oraz przy odpytywaniu
skrzynki i powiadomień (dzwonek robi to co kilkadziesiąt sekund), więc nie potrzeba zadania w tle.
"""
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from .models import ApprovalStep, DocumentVersion, StepAssignmentLog, Substitution
from .roles import DOC_SECTIONS, ROLE_EXTERNAL, SECTION_MANAGERS

Reason = StepAssignmentLog.Reason


def _today():
    return timezone.localdate()


def _name(user) -> str:
    return (f"{user.first_name} {user.last_name}".strip() or user.username) if user else ''


def _section_groups(section: str) -> list[str]:
    return [section] + ([SECTION_MANAGERS[section]] if section in SECTION_MANAGERS else [])


def _in_section(user, section: str) -> bool:
    return user.is_active and user.groups.filter(name__in=_section_groups(section)).exists()


def active_substitutions(day=None):
    day = day or _today()
    return Substitution.objects.filter(date_from__lte=day, date_to__gte=day)


def away_map(user_ids, day=None) -> dict[int, Substitution]:
    """Dzisiejsze zastępstwo (z zastępcą) dla każdej z podanych osób, która jest nieobecna."""
    result = {}
    for item in active_substitutions(day).filter(user_id__in=list(user_ids)).select_related('substitute'):
        result.setdefault(item.user_id, item)
    return result


def resolve_assignee(person, section: str):
    """
    Kto faktycznie dostanie krok, gdy wskazano `person`: ona sama, a jeśli jest dziś nieobecna
    i jej zastępca należy do sekcji – zastępca. Zwraca (osoba, zastępstwo albo None).
    """
    if not person:
        return person, None
    for item in active_substitutions().filter(user=person).select_related('substitute'):
        if _in_section(item.substitute, section):
            return item.substitute, item
    return person, None


def substitution_candidates(user):
    """Kto może zastępować: aktywne osoby z co najmniej jednej wspólnej sekcji akceptującej."""
    groups = set(user.groups.values_list('name', flat=True))
    sections = [section for section in DOC_SECTIONS if groups & set(_section_groups(section))]
    if not sections:
        return get_user_model().objects.none()
    names = [name for section in sections for name in _section_groups(section)]
    # Firmy zewnętrzne nie zastępują (ani siebie nawzajem – to mogą być różne firmy)
    return (get_user_model().objects.filter(groups__name__in=names, is_active=True)
            .exclude(pk=user.pk).exclude(groups__name=ROLE_EXTERNAL)
            .distinct().order_by('first_name', 'last_name', 'username'))


def _pending_steps():
    return ApprovalStep.objects.filter(
        status=ApprovalStep.Status.PENDING, version__status=DocumentVersion.Status.PENDING,
    ).select_related('version__document', 'assigned_to')


def _move(step, to_user, by_user, reason, comment, note):
    from .notifications import notify_assigned  # import tu – notifications nie zależy od zastępstw

    previous = step.assigned_to
    step.assigned_to = to_user
    step.assigned_by = by_user
    step.assigned_at = timezone.now()
    step.save(update_fields=['assigned_to', 'assigned_by', 'assigned_at', 'updated_at'])
    StepAssignmentLog.objects.create(step=step, from_user=previous, to_user=to_user, by_user=by_user,
                                     reason=reason, comment=comment)
    if step in step.version.active_steps():
        notify_assigned(step, actor=by_user, previous=previous, note=note)


def apply_substitution(item: Substitution) -> None:
    """Start: oczekujące kroki nieobecnego (w sekcjach zastępcy) przechodzą na zastępcę."""
    note = f" – w zastępstwie za {_name(item.user)} do {item.date_to:%d.%m.%Y}"
    for step in _pending_steps().filter(assigned_to=item.user):
        if _in_section(item.substitute, step.section):
            _move(step, item.substitute, item.user, Reason.SUBSTITUTE, item.comment, note)
    item.applied_at = timezone.now()
    item.save(update_fields=['applied_at'])


def end_substitution(item: Substitution) -> None:
    """Koniec: nierozpatrzone kroki, które przyszły do zastępcy przez to zastępstwo, wracają do nieobecnego."""
    if item.applied_at and item.user.is_active:
        for step in _pending_steps().filter(assigned_to=item.substitute).prefetch_related('assignment_log'):
            last = list(step.assignment_log.all())[-1:]
            if last and last[0].reason == Reason.SUBSTITUTE and last[0].from_user_id == item.user_id:
                _move(step, item.user, item.user, Reason.SUBSTITUTE_END, '', ' – koniec zastępstwa')
    item.returned_at = timezone.now()
    item.save(update_fields=['returned_at'])


def sync_substitutions() -> None:
    """Wykonuje starty i końce zastępstw, które przypadły od ostatniego wywołania (bezpieczne równolegle)."""
    today = _today()
    with transaction.atomic():
        due = (Substitution.objects.select_for_update(skip_locked=True)
               .filter(applied_at__isnull=True, date_from__lte=today, date_to__gte=today)
               .select_related('user', 'substitute'))
        for item in due:
            apply_substitution(item)
        ended = (Substitution.objects.select_for_update(skip_locked=True)
                 .filter(returned_at__isnull=True, date_to__lt=today)
                 .select_related('user', 'substitute'))
        for item in ended:
            end_substitution(item)
