"""
Role i sekcje modułu BGS::DOC (grupy Django z prefiksem doc_, więc dają też dostęp do modułu).

- Role (rangi) decydują, co użytkownik może robić w DOC.
- Sekcje to grupy osób akceptujących. Sekcje z managerem (Quality, Production, Engineering) działają
  dwustopniowo: krok trafia najpierw do managera sekcji, a ten wskazuje osobę, która go rozpatrzy
  (manager może też zdecydować sam). W sekcjach bez managera (BHP) decyduje dowolna osoba z sekcji.
- W każdej sekcji każdy jej członek może przekazać krok innej osobie z tej samej sekcji
  (w BHP od tej chwili decyduje tylko ta osoba).
- Firma zewnętrzna (doc_external) to jednocześnie ranga i krok ścieżki: twórca wskazuje konkretną osobę z firmy,
  a ona widzi wyłącznie „Do akceptacji” – tylko swoje kroki, tylko PDF, bez przekazywania i z minimum danych.
"""
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group

ROLE_ADMIN = 'doc_admin'
ROLE_AUTHOR = 'doc_author'
ROLE_OPERATOR = 'doc_operator'
ROLE_EXTERNAL = 'doc_external'
# Operator produkcji: zwykłe logowanie, bez akceptowania; widzi „W realizacji” i „Nowe” swojego departamentu
ROLE_PRODUCTION_OPERATOR = 'doc_production_operator'

DOC_ROLES = {
    ROLE_ADMIN: 'Administrator',
    ROLE_AUTHOR: 'Dodający',
    ROLE_OPERATOR: 'Operator',
    ROLE_EXTERNAL: 'Outsourcing',
    ROLE_PRODUCTION_OPERATOR: 'Operator produkcji',
}

# Krok ścieżki „Firma zewnętrzna” – ta sama grupa co ranga (członkowie to konta firm zewnętrznych)
EXTERNAL_SECTION = ROLE_EXTERNAL

DOC_SECTIONS = {
    'doc_quality': 'Quality',
    'doc_bhp': 'EHS',
    'doc_production': 'Production',
    'doc_engineering': 'Engineering',
    EXTERNAL_SECTION: 'Outsourcing',
}

# Sekcje przypisywane w panelu użytkowników (firma zewnętrzna jest tam rangą, nie sekcją)
INTERNAL_SECTIONS = {key: label for key, label in DOC_SECTIONS.items() if key != EXTERNAL_SECTION}

# Sekcja -> grupa jej managerów (sekcje spoza tej mapy nie mają etapu przypisania)
SECTION_MANAGERS = {
    'doc_quality': 'doc_quality_manager',
    'doc_production': 'doc_production_manager',
    'doc_engineering': 'doc_engineering_manager',
}

DOC_MANAGERS = {
    'doc_quality_manager': 'Quality Manager',
    'doc_production_manager': 'Production Manager',
    'doc_engineering_manager': 'Engineering Manager',
}

ALL_DOC_GROUPS = {**DOC_ROLES, **DOC_SECTIONS, **DOC_MANAGERS}

# Produkcja (sekcja, jej managerowie i operatorzy produkcji): zakładki „W realizacji” i „Nowe”
# – instrukcje z departamentów, do których osoba jest przypisana (ur.CurrentDepartment)
PRODUCTION_GROUPS = ('doc_production', 'doc_production_manager', ROLE_PRODUCTION_OPERATOR)


def user_doc_groups(user) -> set[str]:
    if not user or not user.is_authenticated:
        return set()
    return set(user.groups.filter(name__startswith='doc_').values_list('name', flat=True))


def is_managed(section: str) -> bool:
    return section in SECTION_MANAGERS


def is_external(user) -> bool:
    """Konto firmy zewnętrznej (superuser nigdy nie jest ograniczany)."""
    return bool(user and user.is_authenticated and not user.is_superuser and ROLE_EXTERNAL in user_doc_groups(user))


def requires_assignee(section: str) -> bool:
    """Sekcje z managerem i firma zewnętrzna – twórca musi wskazać konkretną osobę."""
    return is_managed(section) or section == EXTERNAL_SECTION


def managed_sections(user) -> set[str]:
    """Sekcje, w których użytkownik jest managerem."""
    groups = user_doc_groups(user)
    return {section for section, manager in SECTION_MANAGERS.items() if manager in groups}


def member_sections(user) -> set[str]:
    """Sekcje, do których użytkownik należy jako zwykły członek."""
    return user_doc_groups(user) & set(DOC_SECTIONS)


def user_sections(user) -> set[str]:
    """Sekcje, z którymi użytkownik jest związany (członek albo manager) – np. wgląd w niezatwierdzone wersje."""
    return member_sections(user) | managed_sections(user)


def section_people(section: str):
    """
    Aktywne osoby, którym manager może przypisać krok sekcji: jej członkowie i managerowie.
    Outsourcing: konta aktywnych firm zewnętrznych (także te, które jeszcze nie ustawiły hasła).
    """
    if section == EXTERNAL_SECTION:
        return get_user_model().objects.filter(groups__name=ROLE_EXTERNAL, external_company__is_active=True).distinct()
    names = [section] + ([SECTION_MANAGERS[section]] if is_managed(section) else [])
    return get_user_model().objects.filter(groups__name__in=names, is_active=True).distinct()


def section_managers(section: str):
    if not is_managed(section):
        return get_user_model().objects.none()
    return get_user_model().objects.filter(groups__name=SECTION_MANAGERS[section], is_active=True).distinct()


def is_production_member(user) -> bool:
    return bool(user and user.is_authenticated and user_doc_groups(user) & set(PRODUCTION_GROUPS))


def is_doc_admin(user) -> bool:
    return bool(user and user.is_authenticated and (user.is_superuser or ROLE_ADMIN in user_doc_groups(user)))


def can_add_documents(user) -> bool:
    if not user or not user.is_authenticated:
        return False
    return user.is_superuser or bool(user_doc_groups(user) & {ROLE_ADMIN, ROLE_AUTHOR})


def can_browse_documents(user) -> bool:
    """Zakładka „Instrukcje”: dodający i administratorzy – wszystkie; akceptujący – te, które zaakceptowali."""
    if can_add_documents(user):
        return True
    return bool(user and user.is_authenticated and not is_external(user) and user_sections(user))


def set_user_doc_groups(user, group_names: set[str]) -> None:
    """Ustawia grupy DOC użytkownika, nie ruszając grup innych modułów (ur_* itd.)."""
    unknown = group_names - set(ALL_DOC_GROUPS)
    if unknown:
        raise ValueError(f"Nieznane grupy DOC: {', '.join(sorted(unknown))}")
    if ROLE_EXTERNAL in group_names and len(group_names) > 1:
        raise ValueError('Konto firmy zewnętrznej nie może mieć innych ról, sekcji ani funkcji managera.')

    current = set(user.groups.filter(name__startswith='doc_'))
    wanted = {Group.objects.get_or_create(name=name)[0] for name in group_names}
    user.groups.remove(*(current - wanted))
    user.groups.add(*(wanted - current))
