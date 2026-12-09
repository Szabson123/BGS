"""
Dokłada stopkę z zatwierdzeniami do PDF zatwierdzonych wersji, które jej jeszcze nie mają
(np. konwerter był niedostępny w chwili zatwierdzenia). Wersje bez kroków akceptacji (import ze starej bazy) pomija.

    python manage.py stamp_approval_footers [--dry-run]
"""
from django.core.management.base import BaseCommand

from doc import conversion
from doc.models import ApprovalStep, DocumentVersion


class Command(BaseCommand):
    help = 'Dokłada stopkę z zatwierdzeniami do PDF zatwierdzonych wersji bez stopki.'

    def add_arguments(self, parser):
        parser.add_argument('--dry-run', action='store_true', help='Tylko pokaż, które wersje dostałyby stopkę.')

    def handle(self, *args, dry_run=False, **options):
        versions = (DocumentVersion.objects
                    .filter(status=DocumentVersion.Status.APPROVED,
                            conversion_status=DocumentVersion.ConversionStatus.DONE,
                            approvals_stamped_at__isnull=True,
                            approval_steps__status=ApprovalStep.Status.APPROVED)
                    .exclude(pdf_file='')
                    .select_related('document').distinct().order_by('id'))
        done = failed = 0
        for version in versions:
            label = f'{version.document.number} v{version.version_number}'
            if dry_run:
                names = ', '.join(f"{e['label']}: {e['name']}" for e in conversion.approval_footer_entries(version))
                self.stdout.write(f'{label}: {names}')
                continue
            if conversion.add_approval_footer(version.pk):
                done += 1
                self.stdout.write(f'{label}: OK')
            else:
                failed += 1
                self.stdout.write(self.style.WARNING(f'{label}: nie udało się (szczegóły w logu)'))
        if not dry_run:
            self.stdout.write(self.style.SUCCESS(f'Stopka dodana: {done}, błędy: {failed}'))
