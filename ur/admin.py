from django.contrib import admin
from .models import *


admin.site.register(Workshop)
admin.site.register(Machine)
admin.site.register(Breakdown)
admin.site.register(BreakdownMove)
admin.site.register(WorkshopParticipant)
admin.site.register(CurrentWorkshop)
admin.site.register(Department)
admin.site.register(CurrentDepartment)
admin.site.register(ProductionTeam)
admin.site.register(CancelledBreakdownSnapshot)
admin.site.register(AdditionalEndingBreakdownInfo)
admin.site.register(WorkSchedulePreset)
admin.site.register(ScheduleBreak)
admin.site.register(MachineLineName)


class CycleChannelInline(admin.TabularInline):
    model = CycleChannel
    extra = 0
    readonly_fields = ('counter', 'last_cycle_at', 'last_num_qa', 'num_qa_checked_at')


@admin.register(CycleStation)
class CycleStationAdmin(admin.ModelAdmin):
    list_display = ('name', 'machine', 'is_active', 'last_hostname', 'last_seen_at')
    readonly_fields = ('api_key_hash', 'config_version', 'worker_alive', 'worker_paused',
                       'last_seen_at', 'last_ip', 'last_hostname')
    inlines = [CycleChannelInline]


admin.site.register(CycleStationCommand)
admin.site.register(CycleStationEvent)


@admin.register(CycleChannel)
class CycleChannelAdmin(admin.ModelAdmin):
    list_display = ('station', 'name', 'boxing_code', 'counter', 'max_cycles', 'last_cycle_at', 'last_num_qa')
    list_filter = ('station',)
    search_fields = ('name', 'boxing_code', 'station__name')
    readonly_fields = ('counter', 'last_cycle_at', 'last_num_qa', 'num_qa_checked_at')


@admin.register(MachineModel)
class MachineModelAdmin(admin.ModelAdmin):
    list_display = ('name', 'machine')
    search_fields = ('name', 'machine__name')


@admin.register(ClosingBreakdownTypes, ResponsibleForBreakdown)
class WorkshopDictionaryAdmin(admin.ModelAdmin):
    list_display = ('name', 'workshop')
    list_filter = ('workshop',)
    search_fields = ('name',)


class MachineNoteFileInline(admin.TabularInline):
    model = MachineNoteFile
    extra = 0


@admin.register(MachineNotes)
class MachineNotesAdmin(admin.ModelAdmin):
    list_display = ('machine', 'created_by', 'created_at', 'description')
    list_filter = ('machine__workshop',)
    search_fields = ('description', 'machine__name')
    raw_id_fields = ('created_by',)
    inlines = [MachineNoteFileInline]


@admin.register(MachineNoteFile)
class MachineNoteFileAdmin(admin.ModelAdmin):
    list_display = ('file_name', 'note', 'created_at')
    search_fields = ('file_name',)


@admin.register(MachineInspection)
class MachineInspectionAdmin(admin.ModelAdmin):
    list_display = ('machine', 'date', 'responsible', 'responsible_text')
    search_fields = ('machine__name', 'responsible_text')
    raw_id_fields = ('responsible',)


@admin.register(MachineInspectionMoveDateLog)
class MachineInspectionMoveDateLogAdmin(admin.ModelAdmin):
    list_display = ('machine_inspection', 'old_date', 'who', 'created_at')
    raw_id_fields = ('who',)


class WorkshopInspectionsPresetFieldInline(admin.TabularInline):
    model = WorkshopInspectionsPresetField
    extra = 0


@admin.register(WorkshopInspectionsPreset)
class WorkshopInspectionsPresetAdmin(admin.ModelAdmin):
    list_display = ('name', 'workshop', 'machine')
    list_filter = ('workshop',)
    search_fields = ('name',)
    inlines = [WorkshopInspectionsPresetFieldInline]


@admin.register(WorkshopInspectionsPresetField)
class WorkshopInspectionsPresetFieldAdmin(admin.ModelAdmin):
    list_display = ('text', 'type', 'preset')
    search_fields = ('text',)


@admin.register(WorkshopNotifier)
class WorkshopNotifierAdmin(admin.ModelAdmin):
    list_display = ('workshop', 'code', 'sound', 'last_hostname', 'last_seen_at')
    search_fields = ('workshop__name', 'code', 'last_hostname')
    # Kod zmienia się przyciskiem „Nowy kod” w panelu warsztatu; reszta to ślad aplikacji
    readonly_fields = ('code', 'last_seen_at', 'last_ip', 'last_hostname')
