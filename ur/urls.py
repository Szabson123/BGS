from django.urls import path, include
from rest_framework.routers import DefaultRouter
from .views import *
from .cycle_guard_views import (CycleStationViewSet, AgentHealthView, AgentConfigView, AgentStatusView,
                                AgentCommandsView, AgentCommandAckView, AgentEventView, EclipseChannelsView,
                                EclipseNumQaView)
from .priority_window_views import MachinePriorityWindowViewSet
from .notifier_views import NotifierFeedView, WorkshopNotifierRegenerateView, WorkshopNotifierView
from .workshop_analysis_views import (FailureCategoriesView, DurationBucketsView, MachineMttrRankingView,
                                      MachineDowntimeRankingView, MachineMtbfRankingView, MachineMatrixView,
                                      WorkshopSummaryView, WorkshopTrendView, MachineKpiView)

router = DefaultRouter()

router.register(r'machines/(?P<workshop_id>\d+)', MachineViewSet, basename='machines')
router.register(r'workshops', WorkshopViewset, basename='workshops')
router.register(r'department', DepartmentViewSet, basename='department')
router.register(r'closing-breakdown-types/(?P<workshop_id>\d+)', ClosingBreakdownTypesViewset, basename='closing-breakdown-types')
router.register(r'responsible-for-breakdown/(?P<workshop_id>\d+)', ResponsibleForBreakdownViewset, basename='responsible-for-breakdown')
router.register(r'participants/(?P<workshop_id>\d+)', WorkshopParticipantViewset, basename='participants')
router.register(r'department-participants/(?P<department_id>\d+)', DepartmentParticipantViewset, basename='department-participants')
router.register(r'production-workers', ProductionWorkerViewSet, basename='production-workers')
router.register(r'production-teams', ProductionTeamViewSet, basename='production-teams')
router.register(r'notes/(?P<machine_id>\d+)', MachineNotesViewSet, basename='notes')
router.register(r'machine-lines', MachineLineNameViewSet, basename='machine-lines')
router.register(r'cycle-guard/stations', CycleStationViewSet, basename='cycle-stations')
router.register(r'machine-priority-windows', MachinePriorityWindowViewSet, basename='machine-priority-windows')


urlpatterns = [
    path('cycle-guard/agent/health/', AgentHealthView.as_view(), name='cycle-agent-health'),
    path('cycle-guard/agent/config/', AgentConfigView.as_view(), name='cycle-agent-config'),
    path('cycle-guard/agent/status/', AgentStatusView.as_view(), name='cycle-agent-status'),
    path('cycle-guard/agent/commands/', AgentCommandsView.as_view(), name='cycle-agent-commands'),
    path('cycle-guard/agent/commands/<int:command_id>/ack/', AgentCommandAckView.as_view(), name='cycle-agent-command-ack'),
    path('cycle-guard/agent/events/', AgentEventView.as_view(), name='cycle-agent-events'),
    path('cycle-guard/eclipse/channels/', EclipseChannelsView.as_view(), name='cycle-eclipse-channels'),
    path('cycle-guard/eclipse/num-qa/', EclipseNumQaView.as_view(), name='cycle-eclipse-num-qa'),

    # UR Notifier – aplikacja w zasobniku (kod warsztatu w X-Workshop-Code) i panel kierownika
    path('notifier/feed/', NotifierFeedView.as_view(), name='notifier-feed'),
    path('workshops/<int:workshop_id>/notifier/', WorkshopNotifierView.as_view(), name='workshop-notifier'),
    path('workshops/<int:workshop_id>/notifier/regenerate/', WorkshopNotifierRegenerateView.as_view(),
         name='workshop-notifier-regenerate'),

    # Analiza Warsztatu – każdy wykres osobnym zapytaniem (?range=24h|7d|30d|1y lub ?date_from=&date_to=)
    path('workshop-analysis/categories/', FailureCategoriesView.as_view(), name='workshop-analysis-categories'),
    path('workshop-analysis/duration-buckets/', DurationBucketsView.as_view(), name='workshop-analysis-duration-buckets'),
    path('workshop-analysis/machines/mttr/', MachineMttrRankingView.as_view(), name='workshop-analysis-machines-mttr'),
    path('workshop-analysis/machines/downtime/', MachineDowntimeRankingView.as_view(),
         name='workshop-analysis-machines-downtime'),
    path('workshop-analysis/machines/mtbf/', MachineMtbfRankingView.as_view(), name='workshop-analysis-machines-mtbf'),
    path('workshop-analysis/machines/matrix/', MachineMatrixView.as_view(), name='workshop-analysis-machines-matrix'),
    path('workshop-analysis/summary/', WorkshopSummaryView.as_view(), name='workshop-analysis-summary'),
    path('workshop-analysis/trend/', WorkshopTrendView.as_view(), name='workshop-analysis-trend'),
    path('machines/<int:machine_id>/kpi/', MachineKpiView.as_view(), name='machine-kpi'),

    path('', include(router.urls)),
    path('create/breakdown/', BreakdownCreateView.as_view(), name='craete-break-down'),
    path('move/breakdown/', BreakdownMakeMove.as_view(), name='move-break-down'),
    path('end/breakdown/', BreakdownMakeEndedMove.as_view(), name='end-break-down'),
    path('breakdowns/<int:breakdown_id>/update-notes/', BreakdownUpdateNotesView.as_view(), name='breakdown-update-notes'),
    path('update-notes/breakdown/', BreakdownUpdateNotesView.as_view(), name='breakdown-update-notes-body'),
    path('breakdowns/<int:breakdown_id>/cancel/', BreakdownCancelView.as_view(), name='breakdown-cancel'),
    path('breakdowns/<int:breakdown_id>/delete/', BreakdownDeleteView.as_view(), name='breakdown-delete'),
    path('breakdowns/<int:breakdown_id>/append-description/', BreakdownAppendDescriptionView.as_view(), name='breakdown-append-description'),
    path('breakdowns/<int:breakdown_id>/set-high-priority/', BreakdownSetHighPriorityView.as_view(), name='breakdown-set-high-priority'),
    path('breakdowns/<int:breakdown_id>/final-description/', BreakdownFinalDescriptionView.as_view(), name='breakdown-final-description'),

    path('machines-to-current-workshop/', MachinesInCurrentWorkshop.as_view(), name='machines-to-current-workshop'),
    path('machines-to-current-departments/', MachinesInCurrentDepartments.as_view(), name='machines-to-current-departments'),
    path('machines-to-current-department/', MachinesInCurrentDepartments.as_view(), name='machines-to-current-department'),
    path('breakdown-to-machine/<int:machine_id>/', BreakdownListToMachine.as_view(), name='breakdown-to-machine'),

    path('all-breakdowns-to-report/', BreakdownListViewToReport.as_view(), name='break-downs'),
    path('history-move/', ListOfBreakdownsMoves.as_view(), name='breakdown-to-machine'),
    path('all-breakdowns/', BreakdownListView.as_view(), name='break-downs'),
    
    path('breakdown/raport/options/', BreakdownOptionsView.as_view(), name='breakdown-raport-options'),
    path('breakdown/moves/options/', BreakdownMoveOptionView.as_view(), name='breakdown-moves-options'),
    path('breakdown/create/options/', BreakdownCreateMachineHelper.as_view(), name='move-break-down'),
    path('breakdown/end-modal/options/', EndBreakdownOptionsView.as_view(), name='move-break-down'),

    path('ur/profile/dashboard/', URProfilePanel.as_view(), name='ur-profile-dashoboard'),
    path('change-current-workshop/', ChangingCurrentWorkshop.as_view(), name='change-current-workshop'),
    path('toggle-department/', ToggleCurrentDepartmentView.as_view(), name='change-current-workshop'),

    path('actuall-departments/', DepartmentListView.as_view(), name='department-list'),
    path('breakdowns/by-departments/', BreakdownListViewForDepartments.as_view(), name='breakdown-list-by-departments'),
]