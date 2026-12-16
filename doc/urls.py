from django.urls import path, include
from rest_framework.routers import DefaultRouter

from .external import ExternalCompanyViewSet

from .models import Department, Factory, Family, Operation, Phase
from .serializers import DepartmentSerializer, FactorySerializer, FamilySerializer, OperationSerializer, PhaseSerializer

from .views import (
    VerifyDocumentView,
    FamilyViewSet, OperationViewSet, PhaseViewSet, FactoryViewSet, DepartmentViewSet,
    DocumentViewSet, DocumentVersionFileView, PendingApprovalsView, ApprovalStepDecisionView, StepAttachmentFileView,
    OperatorDocumentsView, DocUserViewSet, ConversionCallbackView, RetryConversionView,
    AssignStepView, SectionPeopleView, ChangeTypeViewSet, NotificationsView, NotificationReadView, OperatorDictionaryView, OperatorVersionFileView,
    SubstitutionsView, SubstitutionDetailView, SubstitutionCandidatesView,
    ProductionInProgressView, NewInstructionsView, NewInstructionAckView, RevisionFileView,
)

router = DefaultRouter()
router.register(r'families', FamilyViewSet, basename='doc-families')
router.register(r'operations', OperationViewSet, basename='doc-operations')
router.register(r'phases', PhaseViewSet, basename='doc-phases')
router.register(r'factories', FactoryViewSet, basename='doc-factories')
router.register(r'departments', DepartmentViewSet, basename='doc-departments')
router.register(r'change-types', ChangeTypeViewSet, basename='doc-change-types')
router.register(r'documents', DocumentViewSet, basename='doc-documents')
router.register(r'admin/users', DocUserViewSet, basename='doc-admin-users')
router.register(r'admin/external-companies', ExternalCompanyViewSet, basename='doc-admin-external-companies')

# Endpointy modułu BGS::DOC (/api/doc/...)
urlpatterns = [
    path('operator/documents/', OperatorDocumentsView.as_view(), name='doc-operator-documents'),
    # Panel stanowiska – publiczny, tylko odczyt zatwierdzonych instrukcji (bez logowania)
    path('operator/families/', OperatorDictionaryView.as_view(model=Family, serializer_class=FamilySerializer),
         name='doc-operator-families'),
    path('operator/operations/', OperatorDictionaryView.as_view(
        model=Operation, serializer_class=OperationSerializer, parent_field='family'), name='doc-operator-operations'),
    path('operator/phases/', OperatorDictionaryView.as_view(
        model=Phase, serializer_class=PhaseSerializer, parent_field='operation'), name='doc-operator-phases'),
    # Filtry panelu stanowiska (opcjonalne zawężenie dokumentów fazy)
    path('operator/factories/', OperatorDictionaryView.as_view(model=Factory, serializer_class=FactorySerializer),
         name='doc-operator-factories'),
    path('operator/departments/', OperatorDictionaryView.as_view(model=Department, serializer_class=DepartmentSerializer),
         name='doc-operator-departments'),
    path('operator/versions/<int:version_id>/file/', OperatorVersionFileView.as_view(), name='doc-operator-version-file'),
    # Sprawdzenie aktualności wydruku po zeskanowaniu kodu DataMatrix – publiczne
    path('verify/', VerifyDocumentView.as_view(), name='doc-verify'),
    path('versions/<int:version_id>/file/', DocumentVersionFileView.as_view(), name='doc-version-file'),
    path('revisions/<int:revision_id>/file/', RevisionFileView.as_view(), name='doc-revision-file'),
    path('versions/<int:version_id>/convert/', RetryConversionView.as_view(), name='doc-version-convert'),
    path('versions/<int:version_id>/conversion-callback/', ConversionCallbackView.as_view(),
         name='doc-conversion-callback'),
    path('approvals/', PendingApprovalsView.as_view(), name='doc-pending-approvals'),
    path('step-attachments/<int:attachment_id>/file/', StepAttachmentFileView.as_view(), name='doc-step-attachment-file'),
    path('approval-steps/<int:step_id>/assign/', AssignStepView.as_view(), name='doc-step-assign'),
    path('section-people/', SectionPeopleView.as_view(), name='doc-section-people'),
    path('notifications/', NotificationsView.as_view(), name='doc-notifications'),
    path('substitutions/', SubstitutionsView.as_view(), name='doc-substitutions'),
    path('substitutions/candidates/', SubstitutionCandidatesView.as_view(), name='doc-substitution-candidates'),
    path('substitutions/<int:substitution_id>/', SubstitutionDetailView.as_view(), name='doc-substitution-detail'),
    path('notifications/read-all/', NotificationReadView.as_view(), name='doc-notifications-read-all'),
    path('notifications/<int:notification_id>/read/', NotificationReadView.as_view(), name='doc-notification-read'),
    path('approval-steps/<int:step_id>/approve/', ApprovalStepDecisionView.as_view(),
         {'decision': 'approve'}, name='doc-step-approve'),
    path('approval-steps/<int:step_id>/reject/', ApprovalStepDecisionView.as_view(),
         {'decision': 'reject'}, name='doc-step-reject'),
    # Produkcja: wersje w akceptacji (bez treści) i nowe zatwierdzone instrukcje z departamentu użytkownika
    path('production/in-progress/', ProductionInProgressView.as_view(), name='doc-production-in-progress'),
    path('production/new/', NewInstructionsView.as_view(), name='doc-production-new'),
    path('production/new/<int:notice_id>/ack/', NewInstructionAckView.as_view(), name='doc-production-new-ack'),
    path('', include(router.urls)),
]
