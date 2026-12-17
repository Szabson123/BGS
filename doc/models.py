import os

from django.conf import settings
from django.db import models

# Departament jest wspólny dla UR i DOC (common.Department)
from common.models import Department


class BaseModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


# --- Słowniki (zarządza administrator DOC) ---------------------------------
# Hierarchia: Rodzina -> Operacja -> Faza. Fabryka i Departament są niezależne.

class Family(BaseModel):
    name = models.CharField(max_length=255, unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']

    def __str__(self):
        return self.name


class Operation(BaseModel):
    family = models.ForeignKey(Family, on_delete=models.PROTECT, related_name='operations')
    name = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['family', 'name'], name='doc_operation_unique_in_family'),
        ]

    def __str__(self):
        return f"{self.family} / {self.name}"


class Phase(BaseModel):
    operation = models.ForeignKey(Operation, on_delete=models.PROTECT, related_name='phases')
    name = models.CharField(max_length=255)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        constraints = [
            models.UniqueConstraint(fields=['operation', 'name'], name='doc_phase_unique_in_operation'),
        ]

    def __str__(self):
        return f"{self.operation} / {self.name}"


class Factory(BaseModel):
    name = models.CharField(max_length=255, unique=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'factories'

    def __str__(self):
        return self.name


# --- Dokumenty i wersje ----------------------------------------------------

class NotDeletedManager(models.Manager):
    """
    Domyślny manager dokumentów i wersji: bez usuniętych (deleted_at). Usunięte zostają w bazie i na dysku
    jako kopia zapasowa – przywraca je tylko superużytkownik w panelu Django (all_objects).
    Uwaga: złączenia (np. versions__status) nie przechodzą przez manager – tam trzeba dopisać deleted_at__isnull.
    """
    def get_queryset(self):
        return super().get_queryset().filter(deleted_at__isnull=True)


class SoftDeleteFields(models.Model):
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+'
    )

    objects = NotDeletedManager()
    all_objects = models.Manager()

    class Meta:
        abstract = True
        # Dostęp przez klucz obcy (np. step.version) widzi też usunięte – kroki i powiadomienia się nie sypią
        base_manager_name = 'all_objects'

class Document(SoftDeleteFields, BaseModel):
    """Dokument przypięty do fazy (a przez nią do operacji i rodziny). Kilka dokumentów może mieć tę samą fazę."""
    title = models.CharField(max_length=255)
    phase = models.ForeignKey(Phase, on_delete=models.PROTECT, related_name='documents')
    # Fabryka i departament – informacja dla dodającego, operator ich nie widzi
    factory = models.ForeignKey(Factory, on_delete=models.PROTECT, related_name='documents')
    department = models.ForeignKey(Department, on_delete=models.PROTECT, related_name='documents')
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='doc_documents')
    # Pochodzenie ze starej bazy (dbo.Documentation) – do dopasowania przerobionych plików (import_legacy_docs)
    legacy_id = models.IntegerField(null=True, blank=True, unique=True)
    # db_default – INSERT bez tej kolumny (np. proces sprzed migracji) nie łamie NOT NULL
    legacy_path = models.CharField(max_length=255, blank=True, default='', db_default='')

    class Meta(SoftDeleteFields.Meta):
        ordering = ['-created_at']

    @property
    def number(self) -> str:
        return f"INS-{self.pk:04d}"

    def __str__(self):
        return f"{self.number} {self.title}"


class ChangeType(BaseModel):
    """
    Typ zmiany przy nowej wersji instrukcji (np. mała / jakościowa / duża) – ustala administrator.
    `sections` to sekcje akceptujące w kolejności (klucze grup doc_*), np. ["doc_engineering", "doc_production"].
    """
    name = models.CharField(max_length=120, unique=True)
    description = models.TextField(blank=True)
    sections = models.JSONField(default=list)
    order = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['order', 'name']

    def __str__(self):
        return self.name


def document_version_upload_to(instance, filename):
    return os.path.join('doc', 'documents', str(instance.document_id), f"v{instance.version_number}", filename)


def document_version_pdf_upload_to(instance, filename):
    return os.path.join('doc', 'documents', str(instance.document_id), f"v{instance.version_number}", 'pdf', filename)


class DocumentVersion(SoftDeleteFields, BaseModel):
    """
    Kolejna wersja pliku dokumentu. Wersji się nie nadpisuje.
    Operator widzi tylko najnowszą zatwierdzoną wersję dokumentu.
    """
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Oczekuje na akceptację'
        APPROVED = 'APPROVED', 'Zatwierdzona'
        REJECTED = 'REJECTED', 'Odrzucona'
        # Dodający cofnął wersję z akceptacji, żeby ją poprawić – po poprawie wraca do akceptacji (nowa runda)
        WITHDRAWN = 'WITHDRAWN', 'Wycofana do poprawy'

    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='versions')
    version_number = models.PositiveIntegerField()
    file = models.FileField(upload_to=document_version_upload_to)
    original_filename = models.CharField(max_length=255)
    change_description = models.TextField(blank=True)
    # Typ zmiany (kolejne wersje); pierwsza wersja dokumentu ma ścieżkę ułożoną przez twórcę
    change_type = models.ForeignKey(ChangeType, on_delete=models.PROTECT, null=True, blank=True, related_name='versions')
    status = models.CharField(max_length=20, choices=Status, default=Status.PENDING)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='doc_uploaded_versions')
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='doc_decided_versions'
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    decision_comment = models.TextField(blank=True)

    # Konwersja arkuszy do PDF w mikroserwisie BGS-converter (fire & forget + callback)
    class ConversionStatus(models.TextChoices):
        NOT_NEEDED = 'NOT_NEEDED', 'Nie dotyczy'
        PENDING = 'PENDING', 'Konwersja do PDF w toku'
        DONE = 'DONE', 'PDF gotowy'
        FAILED = 'FAILED', 'Błąd konwersji do PDF'

    conversion_status = models.CharField(max_length=20, choices=ConversionStatus, default=ConversionStatus.NOT_NEEDED)
    conversion_error = models.TextField(blank=True)
    # Identyfikator bieżącego zlecenia – callback ze starego (np. sprzed ponowienia) jest odrzucany
    conversion_job_id = models.CharField(max_length=64, blank=True)
    conversion_requested_at = models.DateTimeField(null=True, blank=True)
    pdf_file = models.FileField(upload_to=document_version_pdf_upload_to, blank=True)
    # Kiedy PDF dostał stopkę z zatwierdzeniami (po akceptacji wszystkich sekcji); null = PDF bez stopki
    approvals_stamped_at = models.DateTimeField(null=True, blank=True)
    # Dodający może przy wersji zaznaczyć „Nie wprowadzaj ścieżki akceptacji na dole pliku” – PDF bez stopki
    add_approval_footer = models.BooleanField(default=True)

    class Meta(SoftDeleteFields.Meta):
        ordering = ['-version_number']
        constraints = [
            models.UniqueConstraint(fields=['document', 'version_number'], name='doc_version_unique_number'),
        ]

    def __str__(self):
        return f"{self.document.number} v{self.version_number} ({self.status})"

    def active_steps(self):
        """Kroki, które teraz czekają na decyzję: oczekujące z najniższym numerem kolejności.
        Kroki z tym samym numerem to kroki równoległe (na razie interfejs tworzy tylko kolejne)."""
        if self.status != self.Status.PENDING:
            return []
        pending = [step for step in self.approval_steps.all() if step.status == ApprovalStep.Status.PENDING]
        if not pending:
            return []
        first_order = min(step.order for step in pending)
        return [step for step in pending if step.order == first_order]


def revision_upload_to(instance, filename):
    return os.path.join('doc', 'documents', str(instance.version.document_id),
                        f"v{instance.version.version_number}", f"runda{instance.round}", filename)


class VersionRevision(models.Model):
    """
    Zamknięta runda akceptacji wersji – zapis stanu w chwili „Wycofaj do poprawy”: plik, opis, powód
    i kroki tej rundy (ApprovalStep.revision; decyzje, notatki i historia przypisań zostają przy krokach).
    Wersja zachowuje numer, po poprawie dostaje nowe kroki od pierwszej sekcji.
    """
    version = models.ForeignKey(DocumentVersion, on_delete=models.CASCADE, related_name='revisions')
    round = models.PositiveIntegerField()
    # Plik i PDF z tej rundy – ta sama ścieżka w magazynie co wtedy (pliki się nie kopiuje ani nie usuwa)
    file = models.FileField(upload_to=revision_upload_to, max_length=255)
    pdf_file = models.FileField(upload_to=revision_upload_to, max_length=255, blank=True)
    original_filename = models.CharField(max_length=255)
    change_description = models.TextField(blank=True)
    withdrawn_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    withdrawn_at = models.DateTimeField()
    reason = models.TextField()
    # Kto i kiedy wysłał poprawioną wersję (puste, dopóki wersja czeka na poprawę)
    resubmitted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+'
    )
    resubmitted_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['round']
        constraints = [
            models.UniqueConstraint(fields=['version', 'round'], name='doc_revision_unique_round'),
        ]

    def __str__(self):
        return f"{self.version} · runda {self.round}"


class ApprovalStep(BaseModel):
    """Krok ścieżki akceptacji wersji – decyduje dowolna osoba z danej sekcji (grupa doc_quality / doc_bhp / ...)."""
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Oczekuje'
        APPROVED = 'APPROVED', 'Zatwierdzony'
        REJECTED = 'REJECTED', 'Odrzucony'
        # Krok czekał na decyzję, gdy wersję wycofano do poprawy
        WITHDRAWN = 'WITHDRAWN', 'Unieważniony (wycofanie)'

    # Kroki bieżącej rundy wiszą na wersji; po wycofaniu przechodzą do rundy (version=None, revision=...),
    # więc wszystkie zapytania o version.approval_steps widzą tylko bieżącą rundę
    version = models.ForeignKey(
        DocumentVersion, on_delete=models.CASCADE, null=True, blank=True, related_name='approval_steps'
    )
    revision = models.ForeignKey(
        VersionRevision, on_delete=models.CASCADE, null=True, blank=True, related_name='approval_steps'
    )
    order = models.PositiveIntegerField()
    section = models.CharField(max_length=50)
    status = models.CharField(max_length=20, choices=Status, default=Status.PENDING)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='doc_approval_decisions'
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    comment = models.TextField(blank=True)
    # Sekcje z managerem: osoba wskazana przez managera do rozpatrzenia kroku
    assigned_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='doc_assigned_steps'
    )
    assigned_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='doc_step_assignments'
    )
    assigned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['order', 'id']
        constraints = [
            models.UniqueConstraint(fields=['version', 'section'], name='doc_step_unique_section_in_version'),
        ]

    @property
    def owner_version(self):
        """Wersja kroku – także kroku z zamkniętej rundy."""
        return self.version if self.version_id else self.revision.version

    def __str__(self):
        return f"{self.owner_version} · {self.order}. {self.section} ({self.status})"


def step_attachment_upload_to(instance, filename):
    return os.path.join('doc', 'approval-notes', str(instance.step_id), filename)


class ApprovalStepAttachment(BaseModel):
    """Plik do notatki przy decyzji (np. zrzut ekranu dołączony do odrzucenia)."""
    step = models.ForeignKey(ApprovalStep, on_delete=models.CASCADE, related_name='attachments')
    file = models.FileField(upload_to=step_attachment_upload_to)
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100, blank=True)
    uploaded_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='doc_step_attachments')

    class Meta:
        ordering = ['id']

    @property
    def is_image(self) -> bool:
        return self.content_type.startswith('image/')

    def __str__(self):
        return f"{self.step} · {self.original_filename}"


class StepAssignmentLog(models.Model):
    """Historia osób przypisanych do kroku: wybór przy wysyłce, przypisanie managera, przekierowanie, zmiana przez twórcę."""
    class Reason(models.TextChoices):
        CREATED = 'CREATED', 'Wybrana przy wysyłce'
        MANAGER = 'MANAGER', 'Przypisanie przez managera'
        FORWARD = 'FORWARD', 'Przekierowanie'
        AUTHOR = 'AUTHOR', 'Zmiana przez twórcę instrukcji'
        ADMIN = 'ADMIN', 'Zmiana przez administratora'
        SUBSTITUTE = 'SUBSTITUTE', 'Zastępstwo'
        SUBSTITUTE_END = 'SUBSTITUTE_END', 'Koniec zastępstwa'

    step = models.ForeignKey(ApprovalStep, on_delete=models.CASCADE, related_name='assignment_log')
    from_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+')
    to_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    by_user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='+')
    reason = models.CharField(max_length=20, choices=Reason)
    comment = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'id']

    def __str__(self):
        return f"{self.step} · {self.from_user} → {self.to_user} ({self.reason})"


class Notification(models.Model):
    """Powiadomienie w module DOC (dzwonek w nawigacji): coś czeka na użytkownika albo zakończyło się."""
    class Kind(models.TextChoices):
        TO_ASSIGN = 'TO_ASSIGN', 'Do przypisania'
        TO_DECIDE = 'TO_DECIDE', 'Do akceptacji'
        ASSIGNED = 'ASSIGNED', 'Przypisano do Ciebie'
        APPROVED = 'APPROVED', 'Wersja zatwierdzona'
        REJECTED = 'REJECTED', 'Wersja odrzucona'

    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='doc_notifications')
    kind = models.CharField(max_length=20, choices=Kind)
    message = models.CharField(max_length=500)
    document = models.ForeignKey(Document, on_delete=models.CASCADE, related_name='notifications')
    version = models.ForeignKey(DocumentVersion, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    step = models.ForeignKey(ApprovalStep, on_delete=models.CASCADE, null=True, blank=True, related_name='notifications')
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name='doc_caused_notifications'
    )
    created_at = models.DateTimeField(auto_now_add=True)
    read_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        indexes = [models.Index(fields=['recipient', 'read_at'], name='doc_notif_recipient_read')]

    def __str__(self):
        return f"{self.recipient} · {self.kind} · {self.message}"


class NewInstructionNotice(models.Model):
    """
    „Nowe” dla produkcji: zatwierdzona wersja instrukcji z departamentu osoby (każda wersja, nie tylko pierwsza).
    Znika po „Zrozumiałem” (acknowledged_at – zostaje ślad, kto i kiedy się zapoznał). Nowsza wersja tego samego
    dokumentu zastępuje niepotwierdzone wpisy o starszej.
    """
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='doc_new_instructions')
    version = models.ForeignKey(DocumentVersion, on_delete=models.CASCADE, related_name='new_instruction_notices')
    created_at = models.DateTimeField(auto_now_add=True)
    acknowledged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at', '-id']
        constraints = [
            models.UniqueConstraint(fields=['recipient', 'version'], name='doc_new_instruction_unique'),
        ]
        indexes = [models.Index(fields=['recipient', 'acknowledged_at'], name='doc_new_instr_recipient_ack')]

    def __str__(self):
        return f"{self.recipient} · {self.version} · {'potwierdzone' if self.acknowledged_at else 'nowe'}"


class Substitution(models.Model):
    """
    Terminowe zastępstwo w akceptacji: w dniach od–do (włącznie) oczekujące kroki nieobecnej osoby
    są przypisane do zastępcy (tylko w sekcjach, do których zastępca należy), a nowe wskazania tej osoby
    trafiają od razu do zastępcy. Po końcu nierozpatrzone kroki wracają do nieobecnego.
    """
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='doc_substitutions')
    substitute = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='doc_substituting')
    date_from = models.DateField()
    date_to = models.DateField()
    comment = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # Kiedy kroki zostały przepisane na zastępcę i kiedy wróciły (patrz substitutions.sync_substitutions)
    applied_at = models.DateTimeField(null=True, blank=True)
    returned_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['date_from', 'id']
        constraints = [
            models.CheckConstraint(condition=models.Q(date_to__gte=models.F('date_from')), name='doc_substitution_dates'),
            models.CheckConstraint(condition=~models.Q(user=models.F('substitute')), name='doc_substitution_not_self'),
        ]

    def __str__(self):
        return f"{self.user} → {self.substitute} ({self.date_from}–{self.date_to})"


# --- Firmy zewnętrzne ---------------------------------------------------------
# Firma ma jedno konto (rola doc_external) – login, email główny, hasło ustawiane przez „Nowy użytkownik”.
# Twórca wybiera firmę w kroku Outsourcing ścieżki akceptacji. Dodatkowe adresy (bez konta) dostają
# po zatwierdzeniu całej ścieżki suchą informację o nowej instrukcji – bez numeru, tytułu i linku.

class ExternalCompany(BaseModel):
    name = models.CharField(max_length=150, unique=True)
    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='external_company')
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['name']
        verbose_name_plural = 'external companies'

    def __str__(self):
        return self.name


class ExternalCompanyEmail(models.Model):
    """Dodatkowy adres firmy bez konta – tylko informacja o wdrożonej instrukcji."""
    company = models.ForeignKey(ExternalCompany, on_delete=models.CASCADE, related_name='extra_emails')
    email = models.EmailField()

    class Meta:
        ordering = ['email']
        constraints = [models.UniqueConstraint(fields=['company', 'email'], name='doc_unique_company_email')]

    def __str__(self):
        return f"{self.company} · {self.email}"
