"""
Podpina pliki (xlsx) do dokumentów zaimportowanych przez import_legacy_docs i konwertuje je do PDF.

    # lokalnie: wybierz z całego śmietnika tylko potrzebne pliki do osobnego folderu (do skopiowania na serwer)
    python manage.py attach_legacy_files --source doc/legacy/xlsx --export-dir doc/legacy/xlsx_needed

    # na serwerze: podgląd, potem właściwe podpięcie + konwersja
    python manage.py attach_legacy_files --source doc/legacy/xlsx_needed --dry-run
    python manage.py attach_legacy_files --source doc/legacy/xlsx_needed

Zasady:
- plik dopasowany po nazwie ze starej ścieżki (Document.legacy_path) bez rozszerzenia; porównanie bez polskich
  znaków, wielkości liter i nadmiarowych spacji; z kilku rozszerzeń wygrywa .xlsx, potem .xlsm, .xls
- każdy dokument bez wersji dostaje wersję 1 „zatwierdzoną” – autor i data jak w dokumencie, bez ścieżki akceptacji
- konwersja jak przy zwykłym wgraniu (BGS-converter, kod DataMatrix na 1. stronie); najwyżej --parallel naraz,
  command czeka na wynik (callback trafia do działającego Django)
- ponowne uruchomienie: dokumenty z wersją są pomijane, a niedokończone konwersje wysyłane ponownie
"""
import os
import shutil
import time
import unicodedata
import uuid
from datetime import timedelta

from django.conf import settings
from django.core.files import File
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from doc import conversion
from doc.models import Document, DocumentVersion

SOURCE_EXTENSIONS = ('.xlsx', '.xlsm', '.xls')  # kolejność = pierwszeństwo przy tej samej nazwie
Status = DocumentVersion.ConversionStatus


def fold(name: str) -> str:
    """Klucz porównania nazw: bez polskich znaków, wielkości liter i nadmiarowych spacji."""
    name = name.replace('ł', 'l').replace('Ł', 'L')
    name = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode('ascii')
    return ' '.join(name.split()).casefold()


def legacy_stem(document) -> str:
    return fold(os.path.splitext(document.legacy_path)[0])


class Command(BaseCommand):
    help = 'Podpina xlsx do zaimportowanych dokumentów (wersja 1) i konwertuje je do PDF.'

    def add_arguments(self, parser):
        parser.add_argument('--source', required=True, help='Folder z plikami (przeszukiwany rekurencyjnie)')
        parser.add_argument('--export-dir', help='Tylko skopiuj potrzebne pliki do tego folderu (nic w bazie)')
        parser.add_argument('--dry-run', action='store_true', help='Tylko raport dopasowania')
        parser.add_argument('--no-convert', action='store_true', help='Podepnij pliki, bez wysyłki do konwertera')
        parser.add_argument('--parallel', type=int, default=2, help='Ile konwersji naraz (jak CONVERTER_MAX_PARALLEL)')
        parser.add_argument('--timeout', type=int, default=600, help='Ile sekund czekać na jedną konwersję')
        parser.add_argument('--limit', type=int, help='Najwyżej tyle dokumentów (np. na próbę)')

    def handle(self, *args, **options):
        if not os.path.isdir(options['source']):
            raise CommandError(f'Nie ma folderu {options["source"]}')
        index = self.index_files(options['source'])
        documents = Document.objects.filter(legacy_id__isnull=False).order_by('legacy_id')
        if not options['export_dir']:
            # Eksport bierze wszystkie (lokalnie część może mieć już wersję z próby), podpinanie – tylko bez wersji
            documents = documents.filter(versions__isnull=True)
        documents = list(documents)
        matched = [(doc, index[legacy_stem(doc)]) for doc in documents if legacy_stem(doc) in index]
        missing = [doc for doc in documents if legacy_stem(doc) not in index]
        if options['limit']:
            matched = matched[:options['limit']]

        self.stdout.write(f'Plików w źródle: {len(index)}; dokumentów do podpięcia: {len(documents)}; '
                          f'z plikiem: {len(matched)}; bez pliku: {len(missing)}')
        for doc in missing:
            self.stdout.write(f'  brak pliku: {doc.number} – {doc.legacy_path}')

        if options['export_dir']:
            self.export(matched, options['export_dir'])
            return
        if options['dry_run']:
            self.stdout.write(self.style.WARNING('=== DRY RUN – nic nie zapisano ==='))
            return

        for position, (doc, path) in enumerate(matched, start=1):
            self.attach(doc, path)
            if position % 100 == 0:
                self.stdout.write(f'  podpięto {position}/{len(matched)}')
        self.stdout.write(self.style.SUCCESS(f'Podpięto pliki: {len(matched)}'))

        if not options['no_convert']:
            self.convert_all(options['parallel'], options['timeout'])

    # --- pliki -----------------------------------------------------------------

    @staticmethod
    def index_files(source: str) -> dict[str, str]:
        index: dict[str, str] = {}
        for root, _, files in os.walk(source):
            for name in files:
                stem, ext = os.path.splitext(name)
                ext = ext.lower()
                if ext not in SOURCE_EXTENSIONS:
                    continue
                key = fold(stem)
                current = index.get(key)
                if current is None or SOURCE_EXTENSIONS.index(ext) < SOURCE_EXTENSIONS.index(
                        os.path.splitext(current)[1].lower()):
                    index[key] = os.path.join(root, name)
        return index

    def export(self, matched, target: str):
        os.makedirs(target, exist_ok=True)
        copied = set()
        for _, path in matched:
            if path in copied:
                continue
            shutil.copy2(path, os.path.join(target, os.path.basename(path)))
            copied.add(path)
        size = sum(os.path.getsize(p) for p in copied)
        self.stdout.write(self.style.SUCCESS(
            f'Skopiowano {len(copied)} plików ({size / 1024 ** 3:.1f} GB) do {os.path.abspath(target)}'))

    @staticmethod
    def attach(document, path: str):
        filename = os.path.basename(path)
        with transaction.atomic():
            version = DocumentVersion(
                document=document,
                version_number=1,
                original_filename=filename[:255],
                status=DocumentVersion.Status.APPROVED,
                uploaded_by=document.created_by,
                decided_by=document.created_by,
                decided_at=document.created_at,
            )
            with open(path, 'rb') as handle:
                version.file.save(filename, File(handle), save=False)  # doc/documents/<id>/v1/<plik>
            version.save()
            # Data wersji jak data dokumentu ze starej bazy (created_at ma auto_now_add)
            DocumentVersion.objects.filter(pk=version.pk).update(created_at=document.created_at)

    # --- konwersja ---------------------------------------------------------------

    def convert_all(self, parallel: int, timeout: int):
        if not settings.DOC_CONVERTER_URL:
            raise CommandError('Brak DOC_CONVERTER_URL w .env – pliki podpięte, konwersję uruchom ponownie później.')
        queue = list(
            DocumentVersion.objects.filter(
                document__legacy_id__isnull=False, version_number=1,
                conversion_status__in=[Status.NOT_NEEDED, Status.FAILED],
            ).order_by('document__legacy_id')
        )
        # Wiszące „w toku” z przerwanego uruchomienia też wysyłamy ponownie
        stale = timezone.now() - timedelta(seconds=timeout)
        queue += list(DocumentVersion.objects.filter(
            document__legacy_id__isnull=False, version_number=1, conversion_status=Status.PENDING,
            conversion_requested_at__lt=stale,
        ))
        queue = [v for v in queue if conversion.needs_conversion(v.original_filename)]
        total = len(queue)
        self.stdout.write(f'Do konwersji: {total} (najwyżej {parallel} naraz)')

        in_flight: dict[int, float] = {}
        done = failed = 0
        while queue or in_flight:
            while queue and len(in_flight) < parallel:
                version = queue.pop(0)
                self.send(version)
                in_flight[version.pk] = time.monotonic()
            time.sleep(2)
            for pk, started in list(in_flight.items()):
                version = DocumentVersion.objects.select_related('document').get(pk=pk)
                if version.conversion_status == Status.DONE:
                    done += 1
                elif version.conversion_status == Status.FAILED:
                    failed += 1
                    self.stdout.write(self.style.ERROR(
                        f'  błąd: {version.document.number} {version.original_filename}: {version.conversion_error}'))
                elif time.monotonic() - started > timeout:
                    failed += 1
                    self.stdout.write(self.style.ERROR(
                        f'  brak wyniku po {timeout} s: {version.document.number} {version.original_filename}'))
                else:
                    continue
                del in_flight[pk]
                if (done + failed) % 25 == 0:
                    self.stdout.write(f'  skonwertowano {done + failed}/{total} (błędy: {failed})')

        style = self.style.SUCCESS if not failed else self.style.WARNING
        self.stdout.write(style(f'Konwersja zakończona: gotowe {done}, błędy {failed}. '
                                f'Błędne wyślesz ponownie, uruchamiając command jeszcze raz.'))

    @staticmethod
    def send(version):
        """Jak conversion.request_conversion, ale wysyłka od razu w tym procesie (wątek w tle zginąłby z commandem)."""
        version.conversion_status = Status.PENDING
        version.conversion_error = ''
        version.conversion_job_id = uuid.uuid4().hex
        version.conversion_requested_at = timezone.now()
        version.save(update_fields=[
            'conversion_status', 'conversion_error', 'conversion_job_id', 'conversion_requested_at', 'updated_at',
        ])
        conversion.send_to_converter(version.pk, version.conversion_job_id)  # z kodem DataMatrix, jak zwykle
