"""
Wycofanie wersji do poprawy i ponowna wysyłka (dodający / administrator).

- Wycofać można wersję w akceptacji – także gdy część sekcji już ją zatwierdziła.
- Wycofanie zamyka bieżącą rundę: powstaje VersionRevision (plik, opis, powód, kto i kiedy), a kroki rundy
  przechodzą do niej (version=None) – zostają z decyzjami, notatkami i historią przypisań. Kroki, które czekały,
  dostają status WITHDRAWN, a ich nieprzeczytane powiadomienia znikają. Nikt nie dostaje powiadomienia o wycofaniu.
- Wersja zachowuje numer i ma status WITHDRAWN, dopóki dodający jej nie poprawi. Operatorzy dalej widzą
  poprzednią zatwierdzoną wersję.
- Ponowna wysyłka (formularz jak przy dodawaniu, wypełniony danymi wersji): można zmienić tytuł, plik, opis,
  ścieżkę (pierwsza wersja) albo typ zmiany (kolejne wersje) i osoby. Bez zmian – ścieżka z poprzedniej rundy.
  Wszystkie kroki od nowa (wcześniejsze zatwierdzenia nie przechodzą na poprawioną treść).
"""
import os

from django.utils import timezone
from rest_framework import serializers

from .conversion import needs_conversion, request_conversion
from .models import ApprovalStep, ChangeType, DocumentVersion, Notification, VersionRevision
from .notifications import notify_active_steps
from .serializers import (
    ApprovalPathField, AssigneesField, create_approval_steps, resolve_assignees, revision_path,
)


def withdraw_version(version: DocumentVersion, user, reason: str) -> VersionRevision:
    """Wywoływać w transakcji, z wersją zablokowaną (select_for_update)."""
    now = timezone.now()
    revision = VersionRevision.objects.create(
        version=version,
        round=version.revisions.count() + 1,
        file=version.file.name,
        pdf_file=version.pdf_file.name if version.pdf_file else '',
        original_filename=version.original_filename,
        change_description=version.change_description,
        withdrawn_by=user,
        withdrawn_at=now,
        reason=reason,
    )
    steps = ApprovalStep.objects.filter(version=version)
    step_ids = list(steps.values_list('id', flat=True))
    steps.filter(status=ApprovalStep.Status.PENDING).update(status=ApprovalStep.Status.WITHDRAWN, updated_at=now)
    steps.update(version=None, revision=revision, updated_at=now)
    # Kroki już na nikogo nie czekają – bez nowego powiadomienia, tylko znikają nieprzeczytane
    Notification.objects.filter(step_id__in=step_ids, read_at__isnull=True).update(read_at=now)

    version.status = DocumentVersion.Status.WITHDRAWN
    version.decided_by = user
    version.decided_at = now
    version.decision_comment = reason
    version.save(update_fields=['status', 'decided_by', 'decided_at', 'decision_comment', 'updated_at'])
    return revision


class ResubmitSerializer(serializers.Serializer):
    """
    Poprawiona wersja: plik opcjonalny (bez pliku zostaje dotychczasowy), tytuł instrukcji, opis zmian, osoby.
    Ścieżka: pierwsza wersja – approval_path (jak przy tworzeniu), kolejne – change_type; bez nich – poprzednia runda.
    """
    file = serializers.FileField(required=False, allow_null=True)
    title = serializers.CharField(required=False, max_length=255)
    change_description = serializers.CharField(required=False, allow_blank=True, default='')
    approval_path = ApprovalPathField(required=False)
    change_type = serializers.PrimaryKeyRelatedField(
        queryset=ChangeType.objects.filter(is_active=True), required=False,
        error_messages={'does_not_exist': 'Ten typ zmiany nie jest już dostępny.'},
    )
    assignees = AssigneesField(required=False, default=dict)
    # Bez pola – zostaje wybór z wycofanej wersji
    add_approval_footer = serializers.BooleanField(required=False)

    def validate(self, attrs):
        version = self.context['version']
        if version.status != DocumentVersion.Status.WITHDRAWN:
            raise serializers.ValidationError({'detail': 'Ta wersja nie jest wycofana do poprawy.'})
        # Kolejne wersje (z typem zmiany) muszą mieć opis – jak przy dodawaniu nowej wersji
        if version.change_type_id and not attrs['change_description'].strip():
            raise serializers.ValidationError({'change_description': 'Opisz, co zmieniło się w tej wersji.'})
        if 'title' in attrs and not attrs['title'].strip():
            raise serializers.ValidationError({'title': 'Podaj tytuł dokumentu.'})
        last = version.revisions.order_by('-round').first()
        change_type = attrs.get('change_type')
        if version.change_type_id:
            if attrs.get('approval_path'):
                raise serializers.ValidationError({'approval_path': 'Sekcje kolejnej wersji wynikają z typu zmiany.'})
            if change_type:
                try:
                    path = ApprovalPathField().run_validation(change_type.sections)
                except serializers.ValidationError as exc:
                    raise serializers.ValidationError({'change_type': exc.detail})
            else:
                path = None
        else:
            if change_type:
                raise serializers.ValidationError({'change_type': 'Pierwsza wersja nie ma typu zmiany.'})
            path = attrs.get('approval_path')
        if path is None:
            try:
                path = ApprovalPathField().run_validation(revision_path(last) if last else [])
            except serializers.ValidationError as exc:
                raise serializers.ValidationError({'detail': exc.detail})
        attrs['approval_path'] = path
        attrs['assignees'] = resolve_assignees(path, attrs.get('assignees') or {})
        attrs['revision'] = last
        return attrs

    def save(self, **kwargs):
        version, user = self.context['version'], self.context['request'].user
        data = self.validated_data
        now = timezone.now()
        fields = ['status', 'decided_by', 'decided_at', 'decision_comment', 'change_description', 'updated_at']

        new_file = data.get('file')
        if new_file:
            version.file = new_file
            version.original_filename = os.path.basename(new_file.name)
            # Stary PDF zostaje przy rundzie; nowy powstanie z nowego pliku
            version.pdf_file = ''
            version.conversion_status = DocumentVersion.ConversionStatus.NOT_NEEDED
            version.conversion_error = ''
            version.conversion_job_id = ''
            version.approvals_stamped_at = None
            fields += ['file', 'original_filename', 'pdf_file', 'conversion_status', 'conversion_error',
                       'conversion_job_id', 'approvals_stamped_at']
        version.change_description = data['change_description'].strip()
        if data.get('change_type'):
            version.change_type = data['change_type']
            fields.append('change_type')
        if 'add_approval_footer' in data:
            version.add_approval_footer = data['add_approval_footer']
            fields.append('add_approval_footer')
        if data.get('title'):
            version.document.title = data['title'].strip()
            version.document.save(update_fields=['title', 'updated_at'])
        version.status = DocumentVersion.Status.PENDING
        version.decided_by = None
        version.decided_at = None
        version.decision_comment = ''
        version.save(update_fields=fields)

        revision = data['revision']
        if revision:
            revision.resubmitted_by = user
            revision.resubmitted_at = now
            revision.save(update_fields=['resubmitted_by', 'resubmitted_at'])

        create_approval_steps(version, data['approval_path'], user, data['assignees'])
        if new_file and needs_conversion(version.original_filename):
            request_conversion(version)
        notify_active_steps(version, actor=user)
        return version
