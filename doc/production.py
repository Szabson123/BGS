"""
Produkcja w BGS::DOC (sekcja doc_production, jej managerowie i operatorzy produkcji – roles.PRODUCTION_GROUPS).

Departament osoby to jej przypisania z UR (ur.CurrentDepartment) – departament jest wspólny dla UR i DOC.
- „W realizacji”: wersje czekające na akceptację w departamentach osoby – tylko informacja, gdzie utknęły,
  bez pliku i bez wejścia w dokument.
- „Nowe”: każda zatwierdzona wersja instrukcji z departamentu osoby (wpis + mail); znika po „Zrozumiałem”.
"""
from django.contrib.auth import get_user_model

from BGS.mailing import app_url, send_mail_async
from ur.models import CurrentDepartment, ProductionTeam

from .models import ApprovalStep, DocumentVersion, NewInstructionNotice
from .roles import DOC_SECTIONS, EXTERNAL_SECTION, PRODUCTION_GROUPS, is_managed

User = get_user_model()

NEW_INSTRUCTIONS_PATH = '/doc/nowe'


# --- Zmianowi: akceptacja za swojego supervisora --------------------------------------
# Twórcy zwykle wskazują w kroku Production supervisora produkcji (ur_production_supervisor). Krok może
# rozpatrzyć też zmianowy (ur_production_manager) z zespołu UR, którym ten supervisor kieruje,
# o ile ma sekcję doc_production. Zmianowy dostaje też powiadomienie i mail.

PRODUCTION_SECTION = 'doc_production'
UR_SUPERVISOR = 'ur_production_supervisor'
UR_SHIFT_LEADER = 'ur_production_manager'


def shift_leaders_of(supervisor_id: int):
    """Aktywni zmianowi z zespołów supervisora, którzy mają sekcję Production w DOC."""
    if not User.objects.filter(pk=supervisor_id, groups__name=UR_SUPERVISOR).exists():
        return User.objects.none()
    return (User.objects
            .filter(is_active=True, production_teams__supervisors__id=supervisor_id)
            .filter(groups__name=UR_SHIFT_LEADER)
            .filter(groups__name=PRODUCTION_SECTION)
            .exclude(pk=supervisor_id)
            .distinct())


def covered_supervisor_ids(user) -> set[int]:
    """Supervisorzy, za których zmianowy może akceptować (wynik zapamiętany na obiekcie użytkownika)."""
    if not user or not user.is_authenticated:
        return set()
    cached = getattr(user, '_doc_covered_supervisors', None)
    if cached is not None:
        return cached
    groups = set(user.groups.values_list('name', flat=True))
    ids: set[int] = set()
    if {UR_SHIFT_LEADER, PRODUCTION_SECTION} <= groups:
        ids = set(User.objects
                  .filter(supervised_production_teams__in=ProductionTeam.objects.filter(members=user),
                          groups__name=UR_SUPERVISOR)
                  .exclude(pk=user.pk)
                  .values_list('id', flat=True))
    user._doc_covered_supervisors = ids
    return ids


def is_shift_leader_for(user, step) -> bool:
    """Krok Production przypisany supervisorowi, za którego ten zmianowy może zdecydować."""
    return (step.section == PRODUCTION_SECTION and bool(step.assigned_to_id)
            and step.assigned_to_id != getattr(user, 'id', None)
            and step.assigned_to_id in covered_supervisor_ids(user))


def user_department_ids(user) -> list[int]:
    return list(CurrentDepartment.objects.filter(user=user).values_list('department_id', flat=True))


def production_people(department_id):
    """Aktywne osoby z produkcji przypisane do departamentu."""
    return (User.objects
            .filter(is_active=True, groups__name__in=PRODUCTION_GROUPS, currentdepartments__department_id=department_id)
            .distinct())


def _person(user) -> str:
    return (f"{user.first_name} {user.last_name}".strip() or user.username) if user else ''


def _place(document) -> str:
    phase = document.phase
    return f"{phase.operation.family.name} / {phase.operation.name} / {phase.name}"


def pdf_url(version) -> str | None:
    """PDF zatwierdzonej wersji (z konwertera albo oryginał, jeśli to PDF) – nigdy arkusz. None = PDF jeszcze nie ma."""
    url = f"/api/doc/operator/versions/{version.id}/file/"
    if version.conversion_status == DocumentVersion.ConversionStatus.DONE and version.pdf_file:
        return url + '?variant=pdf'
    if version.original_filename.lower().endswith('.pdf'):
        return url
    return None


# --- „Nowe” ------------------------------------------------------------------

def notify_new_instruction(version) -> None:
    """Zatwierdzona wersja → wpis „Nowe” i mail dla produkcji z departamentu instrukcji."""
    document = version.document
    people = list(production_people(document.department_id))
    # Nowa wersja zastępuje niepotwierdzone wpisy o starszych wersjach tego dokumentu
    (NewInstructionNotice.objects
     .filter(version__document=document, acknowledged_at__isnull=True)
     .exclude(version=version)
     .delete())
    if not people:
        return
    NewInstructionNotice.objects.bulk_create(
        [NewInstructionNotice(recipient=user, version=version) for user in people], ignore_conflicts=True)
    _mail_new_instruction(people, version)


def _mail_new_instruction(people, version) -> None:
    document = version.document
    kind = 'Nowa instrukcja' if version.version_number == 1 else 'Nowa wersja instrukcji'
    lines = [
        f"{kind} została zatwierdzona - zapoznaj się z nią i potwierdź „Zrozumiałem” w BGS::DOC.",
        '',
        f"Dokument: {document.number} · {document.title}",
        f"Miejsce: {_place(document)}",
        f"Departament: {document.department.name}",
        f"Wersja: v{version.version_number}",
    ]
    if version.change_type_id:
        lines.append(f"Typ zmiany: {version.change_type.name}")
    if version.change_description.strip():
        lines.append(f"Opis zmiany: {version.change_description.strip()}")
    link = app_url(NEW_INSTRUCTIONS_PATH)
    if link:
        lines += ['', f"Otwórz nowe instrukcje: {link}"]
    lines += ['', '-', 'Wiadomość wysłana automatycznie z BGS::DOC - nie odpowiadaj na nią.']
    send_mail_async([user.email for user in people],
                    f"BGS::DOC - {kind.lower()}: {document.number} · {document.title} · v{version.version_number}",
                    "\n".join(lines))


def new_instruction_payload(notice: NewInstructionNotice) -> dict:
    version = notice.version
    document = version.document
    return {
        'id': notice.id,
        'version_id': version.id,
        'number': document.number,
        'title': document.title,
        'place': _place(document),
        'department': document.department.name,
        'version_number': version.version_number,
        'change_type': version.change_type.name if version.change_type_id else '',
        'change_description': version.change_description,
        'approved_at': version.decided_at,
        'pdf_url': pdf_url(version),
        'created_at': notice.created_at,
    }


def pending_notices(user):
    return (NewInstructionNotice.objects
            .filter(recipient=user, acknowledged_at__isnull=True, version__deleted_at__isnull=True)
            .select_related('version__document__phase__operation__family', 'version__document__department',
                            'version__change_type'))


# --- „W realizacji” ------------------------------------------------------------

def in_progress_versions(department_ids):
    return (DocumentVersion.objects
            .filter(status=DocumentVersion.Status.PENDING, document__department_id__in=department_ids)
            .select_related('document__phase__operation__family', 'document__department', 'change_type',
                            'uploaded_by')
            .prefetch_related('approval_steps__assigned_to', 'approval_steps__decided_by')
            .order_by('created_at'))


def _waiting_for(step: ApprovalStep) -> str:
    if step.assigned_to_id:
        return _person(step.assigned_to)
    if is_managed(step.section):
        return 'Manager sekcji ma wskazać osobę'
    if step.section == EXTERNAL_SECTION:
        return 'Firma zewnętrzna'
    return 'Dowolna osoba z sekcji'


def in_progress_payload(version: DocumentVersion) -> dict:
    """Same metadane – bez pliku i bez linku do dokumentu."""
    document = version.document
    steps = list(version.approval_steps.all())
    active = version.active_steps()
    active_ids = {step.id for step in active}
    # Od kiedy wersja stoi w obecnym miejscu: ostatnia decyzja albo wysłanie wersji
    decided = [step.decided_at for step in steps if step.decided_at]
    waiting_since = max(decided) if decided else version.created_at

    return {
        'version_id': version.id,
        'number': document.number,
        'title': document.title,
        'place': _place(document),
        'department': document.department.name,
        'version_number': version.version_number,
        'change_type': version.change_type.name if version.change_type_id else '',
        'change_description': version.change_description,
        'uploaded_by': _person(version.uploaded_by),
        'created_at': version.created_at,
        'waiting_since': waiting_since,
        'waiting': [
            {'section': DOC_SECTIONS.get(step.section, step.section), 'who': _waiting_for(step)}
            for step in active
        ],
        'steps': [
            {
                'section': DOC_SECTIONS.get(step.section, step.section),
                'status': step.status,
                'is_active': step.id in active_ids,
                'person': _person(step.decided_by) if step.decided_by_id else _waiting_for(step),
                'decided_at': step.decided_at,
            }
            for step in steps
        ],
    }
