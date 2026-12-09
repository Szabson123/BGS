"""
Wysyłka maili z BGS – prosto, jak w FixtureCounter: wewnętrzny serwer SMTP (ustawienia EMAIL_* w .env),
osobny wątek, bez kolejki i ponawiania. Maili jest mało, a błąd wysyłki nie może zatrzymać żądania
użytkownika – trafia tylko do logu.

Mail idzie dopiero po zapisaniu transakcji (wycofana zmiana = brak maila). Adresaci są w BCC,
więc nie widzą siebie nawzajem.
"""
import logging
import threading

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction

logger = logging.getLogger(__name__)

SMTP_BACKEND = 'django.core.mail.backends.smtp.EmailBackend'


def mail_enabled() -> bool:
    """SMTP bez EMAIL_HOST = maile wyłączone (np. lokalnie). Inne backendy (testy, konsola) zawsze działają."""
    return settings.EMAIL_BACKEND != SMTP_BACKEND or bool(settings.EMAIL_HOST)


def app_url(path: str = '') -> str:
    """Pełny adres strony aplikacji do linku w mailu (BGS_APP_URL z .env); bez konfiguracji – pusty."""
    return f"{settings.BGS_APP_URL}{path}" if settings.BGS_APP_URL else ''


def send_mail_async(recipients, subject: str, body: str) -> None:
    """Wysyła jeden mail do adresów z `recipients` (puste i powtórzone pomijane) – w tle, po commicie."""
    emails = sorted({email.strip() for email in recipients if email and email.strip()})
    if not emails:
        return
    if not mail_enabled():
        logger.info('Maile wyłączone (brak EMAIL_HOST) – pominięto: %s → %s', subject, ', '.join(emails))
        return
    subject = ' '.join(subject.split())[:200]
    transaction.on_commit(lambda: start_background(_send, emails, subject, body))


def start_background(target, *args) -> None:
    """Osobny punkt, żeby testy mogły wysłać synchronicznie."""
    threading.Thread(target=target, args=args, daemon=True, name='bgs-mail').start()


def _send(emails: list[str], subject: str, body: str) -> None:
    try:
        EmailMultiAlternatives(subject=subject, body=body, from_email=settings.DEFAULT_FROM_EMAIL,
                               to=[], bcc=emails).send()
        logger.info('Mail wysłany: %s → %d adresów', subject, len(emails))
    except Exception:  # noqa: BLE001 – wątek w tle: błąd SMTP tylko do logu
        logger.exception('Nie udało się wysłać maila: %s', subject)
