from rest_framework.permissions import BasePermission, SAFE_METHODS

from user.modules import get_user_modules
from .roles import is_doc_admin, can_add_documents, can_browse_documents, is_external, is_production_member


def external_allowed(request, view) -> bool:
    """Konto firmy zewnętrznej ma dostęp tylko do widoków oznaczonych allow_external (skrzynka akceptacji)."""
    return not is_external(request.user) or getattr(view, 'allow_external', False)


class HasDocAccess(BasePermission):
    """Dowolna rola/sekcja DOC (lub superuser); firma zewnętrzna – tylko widoki z allow_external."""
    def has_permission(self, request, view):
        return 'DOC' in get_user_modules(request.user) and external_allowed(request, view)


class IsDocAdmin(BasePermission):
    def has_permission(self, request, view):
        return is_doc_admin(request.user)


class IsDocAdminOrReadOnly(BasePermission):
    """Słowniki: odczyt dla każdego z dostępem do DOC, zmiany tylko administrator."""
    def has_permission(self, request, view):
        if request.method in SAFE_METHODS:
            return 'DOC' in get_user_modules(request.user) and external_allowed(request, view)
        return is_doc_admin(request.user)


class CanBrowseDocuments(BasePermission):
    """Lista i szczegóły instrukcji: dodający, administratorzy i akceptujący (ci – tylko zaakceptowane przez siebie)."""
    def has_permission(self, request, view):
        return can_browse_documents(request.user)


class CanAddDocuments(BasePermission):
    def has_permission(self, request, view):
        return can_add_documents(request.user)


class IsProductionMember(BasePermission):
    """Produkcja (sekcja, managerowie, operatorzy produkcji): „W realizacji” i „Nowe”."""
    def has_permission(self, request, view):
        return 'DOC' in get_user_modules(request.user) and is_production_member(request.user)
