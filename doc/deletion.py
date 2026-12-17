"""
Usuwanie instrukcji przez dodających: cała instrukcja albo jedna wersja.

Nic nie znika z bazy ani z dysku – dokument / wersja dostaje deleted_at i znika z widoku wszystkich
(manager NotDeletedManager). Kopia zapasowa zostaje: przywraca ją wyłącznie superużytkownik w panelu Django.
"""
from django.utils import timezone

from .models import Document, DocumentVersion

CONFIRM_PHRASE = 'TAK JESTEM ŚWIADOMY'


def confirmed(text) -> bool:
    return ' '.join(str(text or '').split()) == CONFIRM_PHRASE


def delete_document(document: Document, user) -> None:
    """Cała instrukcja: dokument i wszystkie jego wersje z tym samym znacznikiem czasu (przywracane razem)."""
    now = timezone.now()
    DocumentVersion.objects.filter(document=document).update(deleted_at=now, deleted_by=user)
    Document.objects.filter(pk=document.pk).update(deleted_at=now, deleted_by=user)


def delete_version(version: DocumentVersion, user) -> None:
    DocumentVersion.objects.filter(pk=version.pk).update(deleted_at=timezone.now(), deleted_by=user)


def restore_document(document: Document) -> None:
    """Panel Django: dokument wraca razem z wersjami usuniętymi w tej samej chwili (nie z usuniętymi wcześniej osobno)."""
    if document.deleted_at is None:
        return
    DocumentVersion.all_objects.filter(document=document, deleted_at=document.deleted_at).update(
        deleted_at=None, deleted_by=None)
    Document.all_objects.filter(pk=document.pk).update(deleted_at=None, deleted_by=None)


def restore_version(version: DocumentVersion) -> None:
    DocumentVersion.all_objects.filter(pk=version.pk).update(deleted_at=None, deleted_by=None)
    # Wersja z usuniętej instrukcji przywraca też samą instrukcję (bez jej pozostałych wersji)
    Document.all_objects.filter(pk=version.document_id).update(deleted_at=None, deleted_by=None)
