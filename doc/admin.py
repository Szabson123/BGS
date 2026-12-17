from django.contrib import admin, messages

from . import deletion

from .models import (ApprovalStep, ApprovalStepAttachment, ChangeType, Document, DocumentVersion,
                     ExternalCompany, ExternalCompanyEmail,
                     Factory, Family, Operation, Phase, StepAssignmentLog, Substitution)


@admin.register(Family, Factory)
class SimpleDictionaryAdmin(admin.ModelAdmin):
    list_display = ['name', 'is_active']
    search_fields = ['name']


@admin.register(Operation)
class OperationAdmin(admin.ModelAdmin):
    list_display = ['name', 'family', 'is_active']
    list_filter = ['family']
    search_fields = ['name']


@admin.register(Phase)
class PhaseAdmin(admin.ModelAdmin):
    list_display = ['name', 'operation', 'is_active']
    search_fields = ['name']


class DeletedFilter(admin.SimpleListFilter):
    title = 'usunięte'
    parameter_name = 'usuniete'

    def lookups(self, request, model_admin):
        return [('tak', 'Usunięte (kopia)'), ('nie', 'Widoczne')]

    def queryset(self, request, queryset):
        if self.value() == 'tak':
            return queryset.filter(deleted_at__isnull=False)
        if self.value() == 'nie':
            return queryset.filter(deleted_at__isnull=True)
        return queryset


class SoftDeleteAdmin(admin.ModelAdmin):
    """
    Panel widzi też usunięte przez dodających (kopia zapasowa). Przywrócić może tylko superużytkownik – akcją
    „Przywróć usunięte”; pól deleted_* nie da się zmienić ręcznie.
    """
    actions = ['restore_deleted']

    def get_queryset(self, request):
        return self.model.all_objects.get_queryset()

    def get_readonly_fields(self, request, obj=None):
        return [*super().get_readonly_fields(request, obj), 'deleted_at', 'deleted_by']

    def has_restore_permission(self, request):
        return request.user.is_superuser

    @admin.action(description='Przywróć usunięte', permissions=['restore'])
    def restore_deleted(self, request, queryset):
        restored = 0
        for obj in queryset.filter(deleted_at__isnull=False):
            self.restore(obj)
            restored += 1
        self.message_user(request, f'Przywrócono: {restored}.', messages.SUCCESS if restored else messages.WARNING)


class DocumentVersionInline(admin.TabularInline):
    model = DocumentVersion
    extra = 0
    readonly_fields = ['version_number', 'created_at', 'deleted_at', 'deleted_by']

    def get_queryset(self, request):
        return DocumentVersion.all_objects.get_queryset()


@admin.register(Document)
class DocumentAdmin(SoftDeleteAdmin):
    list_display = ['title', 'phase', 'factory', 'department', 'created_by', 'created_at', 'legacy_id', 'deleted_at',
                    'deleted_by']
    list_filter = [DeletedFilter]
    search_fields = ['title', 'legacy_path']
    inlines = [DocumentVersionInline]

    def restore(self, obj):
        deletion.restore_document(obj)


from .models import Notification  # noqa: E402


@admin.register(Notification)
class NotificationAdmin(admin.ModelAdmin):
    list_display = ['created_at', 'recipient', 'kind', 'message', 'read_at']
    list_filter = ['kind']
    search_fields = ['message', 'recipient__username']
    raw_id_fields = ['document', 'version', 'step']


@admin.register(ChangeType)
class ChangeTypeAdmin(admin.ModelAdmin):
    list_display = ['name', 'order', 'is_active']
    list_filter = ['is_active']
    search_fields = ['name']


class ApprovalStepInline(admin.TabularInline):
    model = ApprovalStep
    extra = 0
    fields = ['order', 'section', 'status', 'assigned_to', 'decided_by', 'decided_at']
    raw_id_fields = ['assigned_to', 'decided_by']


@admin.register(DocumentVersion)
class DocumentVersionAdmin(SoftDeleteAdmin):
    list_display = ['document', 'version_number', 'status', 'change_type', 'uploaded_by', 'conversion_status',
                    'created_at', 'deleted_at', 'deleted_by']
    list_filter = [DeletedFilter, 'status', 'conversion_status', 'change_type']
    search_fields = ['document__title', 'original_filename']
    raw_id_fields = ['document', 'uploaded_by', 'decided_by']
    inlines = [ApprovalStepInline]

    def restore(self, obj):
        deletion.restore_version(obj)


class ApprovalStepAttachmentInline(admin.TabularInline):
    model = ApprovalStepAttachment
    extra = 0
    raw_id_fields = ['uploaded_by']


class StepAssignmentLogInline(admin.TabularInline):
    model = StepAssignmentLog
    extra = 0
    raw_id_fields = ['from_user', 'to_user', 'by_user']
    readonly_fields = ['created_at']


@admin.register(ApprovalStep)
class ApprovalStepAdmin(admin.ModelAdmin):
    list_display = ['version', 'order', 'section', 'status', 'assigned_to', 'decided_by', 'decided_at']
    list_filter = ['status', 'section']
    search_fields = ['version__document__title']
    raw_id_fields = ['version', 'assigned_to', 'assigned_by', 'decided_by']
    inlines = [ApprovalStepAttachmentInline, StepAssignmentLogInline]


@admin.register(ApprovalStepAttachment)
class ApprovalStepAttachmentAdmin(admin.ModelAdmin):
    list_display = ['original_filename', 'step', 'uploaded_by', 'created_at']
    search_fields = ['original_filename']
    raw_id_fields = ['step', 'uploaded_by']


@admin.register(StepAssignmentLog)
class StepAssignmentLogAdmin(admin.ModelAdmin):
    list_display = ['created_at', 'step', 'reason', 'from_user', 'to_user', 'by_user']
    list_filter = ['reason']
    raw_id_fields = ['step', 'from_user', 'to_user', 'by_user']
    readonly_fields = ['created_at']


@admin.register(Substitution)
class SubstitutionAdmin(admin.ModelAdmin):
    list_display = ['user', 'substitute', 'date_from', 'date_to', 'applied_at', 'returned_at']
    search_fields = ['user__username', 'user__last_name', 'substitute__username', 'substitute__last_name']
    raw_id_fields = ['user', 'substitute']
    readonly_fields = ['created_at', 'applied_at', 'returned_at']


class ExternalCompanyEmailInline(admin.TabularInline):
    model = ExternalCompanyEmail
    extra = 0


@admin.register(ExternalCompany)
class ExternalCompanyAdmin(admin.ModelAdmin):
    """Podgląd – firmy zakłada się w BGS::DOC (Panel → Firmy zewnętrzne), żeby konto miało właściwą rolę."""
    list_display = ('name', 'user', 'is_active')
    readonly_fields = ('user',)
    inlines = [ExternalCompanyEmailInline]

    def has_add_permission(self, request):
        return False
