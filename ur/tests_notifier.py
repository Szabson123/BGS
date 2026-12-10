from datetime import timedelta

from django.contrib.auth.models import Group
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from user.models import CustomUser
from .models import Breakdown, Machine, MachineLineName, Workshop, WorkshopNotifier, WorkshopParticipant
from .notifier import FEED_LIMIT, SOUND_TONES

FEED = '/api/ur/notifier/feed/'


class NotifierBase(TestCase):
    def setUp(self):
        self.owner_group, _ = Group.objects.get_or_create(name='ur_owner')
        self.owner = CustomUser.objects.create_user(username='kierownik', password='x', first_name='Jan',
                                                    last_name='Kierownik')
        self.owner.groups.add(self.owner_group)

        self.workshop = Workshop.objects.create(name='Hala Główna', owner=self.owner)
        self.other_workshop = Workshop.objects.create(name='Inny')
        line = MachineLineName.objects.create(name='ItalGas')
        self.machine = Machine.objects.create(name='Wytłaczarka', alias='W1', workshop=self.workshop, line=line)
        self.other_machine = Machine.objects.create(name='Obca', workshop=self.other_workshop)

        self.notifier = WorkshopNotifier(workshop=self.workshop)
        self.notifier.regenerate_code()
        self.notifier.save()

        self.app = APIClient()
        self.app.credentials(HTTP_X_WORKSHOP_CODE=self.notifier.code, HTTP_X_CLIENT_HOST='PC-UR-01')

    def feed(self, after=None):
        url = FEED if after is None else f'{FEED}?after={after}'
        response = self.app.get(url)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return response.json()


class NotifierFeedTests(NotifierBase):
    def test_code_format(self):
        self.assertRegex(self.notifier.code, r'^HAL-[A-Z2-9]{4}-[A-Z2-9]{4}$')

    def test_requires_valid_code(self):
        self.assertEqual(APIClient().get(FEED).status_code, status.HTTP_401_UNAUTHORIZED)
        bad = APIClient()
        bad.credentials(HTTP_X_WORKSHOP_CODE='ZLY-KOD')
        self.assertEqual(bad.get(FEED).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_code_is_case_insensitive(self):
        client = APIClient()
        client.credentials(HTTP_X_WORKSHOP_CODE=self.notifier.code.lower())
        self.assertEqual(client.get(FEED).status_code, status.HTTP_200_OK)

    def test_first_call_returns_cursor_without_old_breakdowns(self):
        old = Breakdown.objects.create(machine=self.machine, description='stara')
        data = self.feed()
        self.assertEqual(data['latest_id'], old.id)
        self.assertEqual(data['breakdowns'], [])
        self.assertEqual(data['sound'], 'sms')
        self.assertEqual(data['tones'], SOUND_TONES['sms'])

    def test_new_breakdowns_of_own_workshop_only_once(self):
        cursor = self.feed()['latest_id']
        Breakdown.objects.create(machine=self.other_machine, description='nie nasza')
        mine = Breakdown.objects.create(machine=self.machine, description='Wyciek oleju', priority='HIGH',
                                        reporter=self.owner)

        data = self.feed(cursor)
        self.assertEqual([b['id'] for b in data['breakdowns']], [mine.id])
        item = data['breakdowns'][0]
        self.assertEqual((item['machine'], item['alias'], item['line']), ('Wytłaczarka', 'W1', 'ItalGas'))
        self.assertEqual((item['priority'], item['priority_label']), ('HIGH', 'Wysoki'))
        self.assertEqual(item['reporter'], 'Jan Kierownik')
        self.assertGreaterEqual(data['latest_id'], mine.id)

        # Z nowym kursorem ta sama awaria już nie wraca – aplikacja piszczy tylko raz
        self.assertEqual(self.feed(data['latest_id'])['breakdowns'], [])

    def test_skips_stale_breakdowns_after_long_downtime(self):
        cursor = self.feed()['latest_id']
        stale = Breakdown.objects.create(machine=self.machine)
        Breakdown.objects.filter(pk=stale.pk).update(created_at=timezone.now() - timedelta(hours=2))
        data = self.feed(cursor)
        self.assertEqual(data['breakdowns'], [])
        self.assertEqual(data['latest_id'], stale.id)  # kursor i tak idzie dalej

    def test_limit_moves_cursor_only_to_last_sent(self):
        cursor = self.feed()['latest_id']
        created = [Breakdown.objects.create(machine=self.machine) for _ in range(FEED_LIMIT + 3)]
        first = self.feed(cursor)
        self.assertEqual(len(first['breakdowns']), FEED_LIMIT)
        self.assertEqual(first['latest_id'], created[FEED_LIMIT - 1].id)
        second = self.feed(first['latest_id'])
        self.assertEqual([b['id'] for b in second['breakdowns']], [b.id for b in created[FEED_LIMIT:]])

    def test_cursor_never_goes_back(self):
        self.assertEqual(self.feed(999999)['latest_id'], 999999)

    def test_records_last_contact(self):
        self.feed()
        self.notifier.refresh_from_db()
        self.assertEqual(self.notifier.last_hostname, 'PC-UR-01')
        self.assertIsNotNone(self.notifier.last_seen_at)


class NotifierPanelTests(NotifierBase):
    def url(self, workshop=None, suffix=''):
        return f'/api/ur/workshops/{(workshop or self.workshop).id}/notifier/{suffix}'

    def test_owner_sees_code_and_sounds(self):
        client = APIClient()
        client.force_authenticate(self.owner)
        data = client.get(self.url()).json()
        self.assertEqual(data['code'], self.notifier.code)
        self.assertEqual([s['value'] for s in data['sounds']],
                         ['sms', 'ding', 'triple', 'alarm',
                          'bass_double', 'bass_gong', 'bass_down', 'bass_pulse', 'bass_knock',
                          'retro_bubble'])
        # Każdy dźwięk z listy wyboru ma swoje tony – inaczej aplikacja dostałaby pustą sekwencję
        self.assertTrue(all(s['tones'] for s in data['sounds']))
        self.assertFalse(data['online'])

    def test_code_created_on_first_open(self):
        admin = CustomUser.objects.create_user(username='admin', password='x')
        admin.groups.add(Group.objects.get_or_create(name='ur_admin')[0])
        client = APIClient()
        client.force_authenticate(admin)
        data = client.get(self.url(self.other_workshop)).json()
        self.assertRegex(data['code'], r'^INN-')
        self.assertTrue(WorkshopNotifier.objects.filter(workshop=self.other_workshop).exists())

    def test_change_sound_and_app_gets_it(self):
        client = APIClient()
        client.force_authenticate(self.owner)
        response = client.patch(self.url(), {'sound': 'alarm'}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(self.feed()['tones'], SOUND_TONES['alarm'])
        self.assertEqual(client.patch(self.url(), {'sound': 'syrena'}, format='json').status_code,
                         status.HTTP_400_BAD_REQUEST)

    def test_regenerate_invalidates_old_code(self):
        client = APIClient()
        client.force_authenticate(self.owner)
        old_code = self.notifier.code
        new_code = client.post(self.url(suffix='regenerate/')).json()['code']
        self.assertNotEqual(new_code, old_code)
        self.assertEqual(self.app.get(FEED).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_technician_and_foreign_owner_cannot_see_code(self):
        technician = CustomUser.objects.create_user(username='technik', password='x')
        technician.groups.add(Group.objects.get_or_create(name='ur_worker')[0])
        WorkshopParticipant.objects.create(user=technician, workshop=self.workshop)
        foreign_owner = CustomUser.objects.create_user(username='obcy', password='x')
        foreign_owner.groups.add(self.owner_group)

        for user in (technician, foreign_owner):
            client = APIClient()
            client.force_authenticate(user)
            self.assertEqual(client.get(self.url()).status_code, status.HTTP_403_FORBIDDEN)
