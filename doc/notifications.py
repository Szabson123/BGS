from django.contrib.auth import get_user_model
from django.utils import timezone

from BGS.mailing import app_url, send_mail_async

from .models import Notification, ApprovalStep
from .production import notify_new_instruction, shift_leaders_of
from .external import mail_approval_waiting, notify_external_company
from .roles import DOC_SECTIONS, is_external, is_managed, section_managers

User = get_user_model()
Kind = Notification.Kind


def _label(version) -> str:
    document = version.document
    return f"{document.number} · {document.title} · v{version.version_number}"


MAIL_KINDS = {Kind.ASSIGNED, Kind.TO_ASSIGN, Kind.TO_DECIDE}


def _create(recipients, kind, message, version, step=None, actor=None):
    recipients = [user for user in recipients if not actor or user.pk != actor.pk]
    Notification.objects.bulk_create([
        Notification(recipient=user, kind=kind, message=message[:500], document=version.document,
                     version=version, step=step, actor=actor)
        for user in recipients
    ])
    if kind in MAIL_KINDS:
        _mail(recipients, message, version)


def _mail(recipients, message, version) -> None:
    # Firma zewnętrzna: suchy mail bez żadnych danych instrukcji (external.mail_approval_waiting)
    external_users = [user for user in recipients if is_external(user)]
    if external_users:
        mail_approval_waiting(external_users)
    recipients = [user for user in recipients if not is_external(user)]
    if not recipients:
        return
    document = version.document
    phase = document.phase
    lines = [
        message,
        '',
        f"Dokument: {document.number} · {document.title}",
        f"Miejsce: {phase.operation.family.name} / {phase.operation.name} / {phase.name}",
        f"Wersja: v{version.version_number} - dodał(a) {_person(version.uploaded_by)}",
    ]
    if version.change_type_id:
        lines.append(f"Typ zmiany: {version.change_type.name}")
    if version.change_description.strip():
        lines.append(f"Opis zmiany: {version.change_description.strip()}")
    link = app_url('/doc/approvals')
    if link:
        lines += ['', f"Otwórz akceptacje: {link}"]
    lines += ['', '-', 'Wiadomość wysłana automatycznie z BGS::DOC - nie odpowiadaj na nią.']
    send_mail_async([user.email for user in recipients if user.is_active],
                    f"BGS::DOC - {message}", "\n".join(lines))


def _person(user) -> str:
    return (f"{user.first_name} {user.last_name}".strip() or user.username) if user else ''


def notify_active_steps(version, actor=None) -> None:
    """Kroki, które właśnie stały się aktywne, trafiają do swoich sekcji."""
    for step in version.active_steps():
        section = DOC_SECTIONS.get(step.section, step.section)
        if step.assigned_to_id:
            _create([step.assigned_to], Kind.ASSIGNED,
                    f"{_label(version)} czeka na Twoją akceptację ({section}).", version, step, actor)
            _notify_shift_leaders(step, version, actor)
        elif is_managed(step.section):
            _create(section_managers(step.section), Kind.TO_ASSIGN,
                    f"{_label(version)} - wskaż osobę do akceptacji ({section}).", version, step, actor)
        else:
            members = User.objects.filter(groups__name=step.section, is_active=True).distinct()
            _create(members, Kind.TO_DECIDE,
                    f"{_label(version)} czeka na akceptację sekcji {section}.", version, step, actor)


def notify_assigned(step: ApprovalStep, actor, previous=None, note: str = '') -> None:
    mark_step_read(step, kinds=[Kind.TO_ASSIGN, Kind.TO_DECIDE])
    if previous:
        # Poprzednia osoba i jej zastępcy – krok już nie jest dla nich
        Notification.objects.filter(step=step, read_at__isnull=True).exclude(recipient=step.assigned_to).update(
            read_at=timezone.now())
    section = DOC_SECTIONS.get(step.section, step.section)
    # Kto przekazał – widać w powiadomieniu (actor)
    _create([step.assigned_to], Kind.ASSIGNED,
            f"{_label(step.version)} - przypisano Ci akceptację ({section}){note}.", step.version, step, actor)
    _notify_shift_leaders(step, step.version, actor)


def _notify_shift_leaders(step: ApprovalStep, version, actor) -> None:
    """Krok Production przypisany supervisorowi: jego zmianowi też mogą zdecydować – powiadomienie i mail."""
    if not step.assigned_to_id:
        return
    leaders = [user for user in shift_leaders_of(step.assigned_to_id) if user.pk != step.assigned_to_id]
    if leaders:
        _create(leaders, Kind.ASSIGNED,
                f"{_label(version)} czeka na akceptację {_person(step.assigned_to)} (Production) - "
                f"jako zmianowy też możesz ją zaakceptować.", version, step, actor)


def notify_version_finished(version, actor, comment: str = '') -> None:
    if version.status == version.Status.APPROVED:
        _create([version.uploaded_by], Kind.APPROVED,
                f"{_label(version)} została zatwierdzona - operatorzy ją widzą.", version, actor=actor)
        # Produkcja z departamentu instrukcji: „Nowe” + mail
        notify_new_instruction(version)
        # Firma zewnętrzna ze ścieżki: sucha informacja o wdrożeniu
        notify_external_company(version)
    else:
        reason = f" Powód: {comment}" if comment else ''
        _create([version.uploaded_by], Kind.REJECTED,
                f"{_label(version)} została odrzucona.{reason}", version, actor=actor)


def mark_step_read(step: ApprovalStep, kinds=None) -> None:
    """Powiadomienia o kroku, którego już nie trzeba ruszać (przypisany / rozpatrzony), znikają z nieprzeczytanych."""
    queryset = Notification.objects.filter(step=step, read_at__isnull=True)
    if kinds:
        queryset = queryset.filter(kind__in=kinds)
    queryset.update(read_at=timezone.now())
