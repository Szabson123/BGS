"""
Łączenie departamentów po ujednoliceniu UR i DOC (common.Department).

Migracja dopasowała departamenty DOC do UR po nazwie; różnie nazwane działy (np. DOC „FA 1”, UR „FA1”)
zostały osobno. Ta komenda przenosi wszystko z departamentu źródłowego do docelowego i usuwa źródłowy:
instrukcje DOC, maszyny UR i przypisania osób (osoba już przypisana do docelowego – duplikat jest pomijany).

    python manage.py merge_departments --list
    python manage.py merge_departments '{"FA 1": "FA1", "Produkcja": "Enel"}'          # podgląd
    python manage.py merge_departments '{"FA 1": "FA1", "Produkcja": "Enel"}' --apply  # zapis
    python manage.py merge_departments - --apply < mapa.json                           # JSON ze stdin

Klucz = departament, który znika; wartość = departament, który zostaje (zwykle ten z UR).
Nazwy porównywane bez wielkości liter i spacji na końcach. Wszystko albo nic – jedna transakcja.
"""
import json
import sys

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from common.models import Department
from ur.models import CurrentDepartment


def find_department(name: str) -> Department:
    matches = [d for d in Department.objects.all() if d.name.strip().casefold() == name.strip().casefold()]
    if not matches:
        raise CommandError(f"Nie ma departamentu „{name}”. Sprawdź nazwy: --list")
    return matches[0]


def usage(department: Department) -> dict[str, int]:
    """Liczba powiązanych rekordów w każdym module (każda relacja do departamentu)."""
    counts = {}
    for relation in department._meta.related_objects:
        model = relation.related_model
        counts[model._meta.label] = model._default_manager.filter(**{relation.field.name: department}).count()
    return counts


class Command(BaseCommand):
    help = 'Łączy departamenty (common.Department): wszystko ze źródłowego przechodzi do docelowego.'

    def add_arguments(self, parser):
        parser.add_argument('mapping', nargs='?', help='JSON {"znika": "zostaje", ...} albo "-" (stdin)')
        parser.add_argument('--list', action='store_true', help='Wypisz departamenty z liczbą powiązań')
        parser.add_argument('--apply', action='store_true', help='Zapisz zmiany (bez tego tylko podgląd)')

    def handle(self, *args, **options):
        if options['list']:
            return self.list_departments()
        if not options['mapping']:
            raise CommandError('Podaj mapę JSON albo --list.')

        pairs = self.parse(options['mapping'])
        plan = self.build_plan(pairs)

        apply = options['apply']
        with transaction.atomic():
            for source, target in plan:
                self.merge(source, target)
            if not apply:
                transaction.set_rollback(True)

        if apply:
            self.stdout.write(self.style.SUCCESS(f"Połączono {len(plan)} departament(y)."))
        else:
            self.stdout.write(self.style.WARNING('PODGLĄD – nic nie zapisano. Dodaj --apply, żeby połączyć.'))

    def list_departments(self):
        for department in Department.objects.all():
            counts = ', '.join(f"{label}: {count}" for label, count in usage(department).items() if count)
            state = '' if department.is_active else ' [nieaktywny]'
            self.stdout.write(f"{department.id:>4}  {department.name}{state}  –  {counts or 'nieużywany'}")

    def parse(self, raw: str) -> list[tuple[str, str]]:
        if raw == '-':
            raw = sys.stdin.read()
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CommandError(f"Niepoprawny JSON: {exc}") from exc
        if not isinstance(data, dict) or not data:
            raise CommandError('JSON musi być niepustym obiektem {"znika": "zostaje"}.')
        if not all(isinstance(k, str) and isinstance(v, str) for k, v in data.items()):
            raise CommandError('Klucze i wartości muszą być nazwami departamentów (tekst).')
        return list(data.items())

    def build_plan(self, pairs) -> list[tuple[Department, Department]]:
        plan = [(find_department(source), find_department(target)) for source, target in pairs]
        sources = {source.pk for source, _ in plan}
        for source, target in plan:
            if source.pk == target.pk:
                raise CommandError(f"„{source.name}” – źródło i cel to ten sam departament.")
            if target.pk in sources:
                raise CommandError(f"„{target.name}” jest celem i jednocześnie znika – połącz w jednym kroku.")
        if len(sources) != len(plan):
            raise CommandError('Ten sam departament źródłowy podany kilka razy.')
        return plan

    def merge(self, source: Department, target: Department) -> None:
        self.stdout.write(f"„{source.name}” → „{target.name}”")

        # Przypisania osób: kto już jest w docelowym, traci tylko zdublowany wpis
        assignments = CurrentDepartment.objects.filter(department=source)
        duplicate = assignments.filter(user__in=CurrentDepartment.objects.filter(department=target).values('user'))
        skipped = duplicate.count()
        duplicate.delete()
        moved_people = assignments.update(department=target)
        self.stdout.write(f"    osoby: {moved_people} przeniesionych, {skipped} już było w docelowym")

        # Pozostałe relacje (instrukcje DOC, maszyny UR, przyszłe moduły) – po prostu na docelowy
        for relation in source._meta.related_objects:
            model = relation.related_model
            if model is CurrentDepartment:
                continue
            moved = model._default_manager.filter(**{relation.field.name: source}).update(
                **{relation.field.name: target})
            self.stdout.write(f"    {model._meta.label}: {moved}")

        source.delete()
