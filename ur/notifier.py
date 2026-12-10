from datetime import timedelta

from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .models import Breakdown, WorkshopNotifier

# Ton: [Hz, ms] albo [Hz od, ms, Hz do] – płynne przejście; Hz = 0 to cisza
SOUND_TONES: dict[str, list[list[int]]] = {
    WorkshopNotifier.Sound.SMS: [[1760, 90], [0, 70], [1760, 90]],
    WorkshopNotifier.Sound.DING: [[1320, 220]],
    WorkshopNotifier.Sound.TRIPLE: [[2000, 70], [0, 60], [2000, 70], [0, 60], [2000, 70]],
    WorkshopNotifier.Sound.ALARM: [[880, 140], [0, 40], [1175, 140], [0, 40], [1568, 220]],
    # Basowe: 180–330 Hz i dłuższe tony – niżej małe głośniki monitorów prawie nie grają
    WorkshopNotifier.Sound.BASS_DOUBLE: [[220, 170], [0, 100], [220, 170]],
    WorkshopNotifier.Sound.BASS_GONG: [[196, 500]],
    WorkshopNotifier.Sound.BASS_DOWN: [[330, 150], [0, 40], [247, 150], [0, 40], [196, 280]],
    WorkshopNotifier.Sound.BASS_PULSE: [[185, 120], [0, 80], [185, 120], [0, 80], [185, 120]],
    WorkshopNotifier.Sound.BASS_KNOCK: [[262, 100], [0, 130], [196, 160]],
    # Przybliżenie retro dźwięku komunikatora (z analizy FFT nagrania): seria ~10 „bąbelków”,
    # każdy to jedno płynne przejście w górę [Hz od, ms, Hz do]. Starsza aplikacja zagra je płasko.
    WorkshopNotifier.Sound.RETRO_BUBBLE: [
        [1000, 90, 1270], [0, 15],
        [570, 80, 610], [0, 10],
        [530, 120, 710], [0, 10],
        [740, 80, 860], [0, 10],
        [620, 90, 710], [0, 10],
        [950, 25, 1050], [0, 10],
        [620, 120, 890], [0, 15],
        [1150, 60, 1220], [0, 30],
        [750, 60, 820], [0, 40],
        [800, 70, 1400],
    ],
}

FEED_LIMIT = 20
FEED_MAX_AGE = timedelta(minutes=15)
LAST_SEEN_THROTTLE_SECONDS = 15
ONLINE_SECONDS = 30


def sound_options() -> list[dict]:
    return [
        {'value': value, 'label': label, 'tones': SOUND_TONES[value]}
        for value, label in WorkshopNotifier.Sound.choices
    ]


def is_online(notifier: WorkshopNotifier) -> bool:
    if not notifier.last_seen_at:
        return False
    return (timezone.now() - notifier.last_seen_at).total_seconds() <= ONLINE_SECONDS


class WorkshopCodeAuthentication(BaseAuthentication):
    def authenticate(self, request):
        code = (request.headers.get('X-Workshop-Code') or '').strip().upper()
        if not code:
            raise AuthenticationFailed('Brak kodu warsztatu.')
        notifier = WorkshopNotifier.objects.select_related('workshop').filter(code=code).first()
        if notifier is None:
            raise AuthenticationFailed('Nieprawidłowy kod warsztatu.')
        return None, notifier

    def authenticate_header(self, request):
        return 'X-Workshop-Code'


def touch_last_seen(notifier: WorkshopNotifier, ip: str | None, hostname: str) -> None:
    now = timezone.now()
    hostname = (hostname or '').strip()[:255]
    stale = not notifier.last_seen_at or (now - notifier.last_seen_at).total_seconds() >= LAST_SEEN_THROTTLE_SECONDS
    if not (stale or notifier.last_hostname != hostname or notifier.last_ip != ip):
        return
    notifier.last_seen_at = now
    notifier.last_ip = ip
    notifier.last_hostname = hostname
    notifier.save(update_fields=['last_seen_at', 'last_ip', 'last_hostname', 'updated_at'])


def _person(user) -> str:
    if not user:
        return ''
    return f'{user.first_name} {user.last_name}'.strip() or user.username


def breakdown_payload(breakdown: Breakdown) -> dict:
    machine = breakdown.machine
    description = (breakdown.description or '').strip()
    return {
        'id': breakdown.id,
        'machine': machine.name,
        'alias': machine.alias or '',
        'line': machine.line.name if machine.line else '',
        'priority': breakdown.priority,
        'priority_label': breakdown.get_priority_display(),
        'description': description[:200],
        'reporter': _person(breakdown.reporter),
        'created_at': breakdown.created_at.isoformat(),
    }


def build_feed(notifier: WorkshopNotifier, after: int | None) -> dict:
    workshop_breakdowns = Breakdown.objects.filter(machine__workshop=notifier.workshop)
    latest_id = workshop_breakdowns.order_by('-id').values_list('id', flat=True).first() or 0

    items: list[dict] = []
    if after is not None:
        fresh = (workshop_breakdowns
                 .filter(id__gt=after, created_at__gte=timezone.now() - FEED_MAX_AGE)
                 .select_related('machine', 'machine__line', 'reporter')
                 .order_by('id')[:FEED_LIMIT])
        items = [breakdown_payload(b) for b in fresh]
        if len(items) == FEED_LIMIT:
            # Więcej nowych niż limit – kursor tylko do ostatniej wysłanej, resztę dostanie przy kolejnym pytaniu
            latest_id = items[-1]['id']

    return {
        'workshop': notifier.workshop.name,
        'sound': notifier.sound,
        'tones': SOUND_TONES.get(notifier.sound, SOUND_TONES[WorkshopNotifier.Sound.SMS]),
        # Nigdy nie cofamy kursora aplikacji (np. po usunięciu ostatniej awarii)
        'latest_id': max(latest_id, after or 0),
        'breakdowns': items,
    }
