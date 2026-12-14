from datetime import datetime, timedelta

from django.contrib.auth.models import Group
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from user.models import CustomUser
from .models import (AdditionalEndingBreakdownInfo, Breakdown, BreakdownMove, ClosingBreakdownTypes, CurrentWorkshop,
                     Machine, MachineLineName, ResponsibleForBreakdown, Workshop)
from .workshop_analysis import PLANT_TZ, parse_period

BASE = '/api/ur/workshop-analysis'


# Dane testowe są liczone względem „teraz” – start systemu ma ich nie przycinać
@override_settings(UR_ANALYSIS_START_DATE=None)
class WorkshopAnalysisTestBase(TestCase):
    def setUp(self):
        self.client = APIClient()
        owner_group, _ = Group.objects.get_or_create(name='ur_owner')
        self.owner = CustomUser.objects.create_user(username='owner', password='x', is_active=True)
        self.owner.groups.add(owner_group)

        self.workshop = Workshop.objects.create(name='Warsztat A', owner=self.owner)
        CurrentWorkshop.objects.create(user=self.owner, workshop=self.workshop)
        other_workshop = Workshop.objects.create(name='Warsztat B')

        line = MachineLineName.objects.create(name='Linia L-01')
        self.robot = Machine.objects.create(name='Robot KUKA', alias='ROB-03', workshop=self.workshop, line=line)
        self.feeder = Machine.objects.create(name='Podajnik', alias='FEED-02', workshop=self.workshop)
        self.foreign = Machine.objects.create(name='Obca', workshop=other_workshop)

        self.mech = ClosingBreakdownTypes.objects.create(workshop=self.workshop, name='Mechanika')
        self.elec = ClosingBreakdownTypes.objects.create(workshop=self.workshop, name='Elektryka')
        self.responsible = ResponsibleForBreakdown.objects.create(workshop=self.workshop, name='UR')

        self.now = timezone.now()
        # robot: 2 zakończone (10 min, 2 h) + 1 otwarta (ok. 5 h) ; podajnik: 1 zakończona (30 min)
        self.breakdown(self.robot, timedelta(hours=3), timedelta(minutes=10), self.mech)
        self.breakdown(self.robot, timedelta(hours=10), timedelta(hours=2), self.mech)
        self.breakdown(self.robot, timedelta(hours=5))
        self.breakdown(self.feeder, timedelta(hours=6), timedelta(minutes=30), self.elec)
        # poza okresem 24h oraz z innego warsztatu – nie mogą się liczyć
        self.breakdown(self.robot, timedelta(days=3), timedelta(minutes=5), self.elec)
        self.breakdown(self.foreign, timedelta(hours=2), timedelta(minutes=5))

    def breakdown(self, machine, created_ago, duration=None, closing_type=None):
        bd = Breakdown.objects.create(machine=machine)
        created = self.now - created_ago
        Breakdown.objects.filter(pk=bd.pk).update(created_at=created)
        if duration is not None:
            move = BreakdownMove.objects.create(breakdown=bd, status=BreakdownMove.Status.ENDED)
            BreakdownMove.objects.filter(pk=move.pk).update(created_at=created + duration)
            if closing_type:
                AdditionalEndingBreakdownInfo.objects.create(
                    breakdown=bd, closing_breakdown_type=closing_type, responsible_for_breakdown=self.responsible)
        return bd

    def get(self, path, query='?range=24h', user=None):
        self.client.force_authenticate(user or self.owner)
        return self.client.get(f'{BASE}/{path}/{query}')


class WorkshopAnalysisAccessTests(WorkshopAnalysisTestBase):
    def test_worker_without_owner_role_is_forbidden(self):
        worker = CustomUser.objects.create_user(username='worker', password='x', is_active=True)
        worker.groups.add(Group.objects.get_or_create(name='ur_worker')[0])
        for path in ['categories', 'duration-buckets', 'machines/mttr', 'machines/downtime']:
            self.assertEqual(self.get(path, user=worker).status_code, status.HTTP_403_FORBIDDEN, path)

    def test_invalid_range_returns_400(self):
        self.assertEqual(self.get('categories', '?range=5y').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.get('categories', '?date_from=2026-10-05&date_to=2026-10-01').status_code,
                         status.HTTP_400_BAD_REQUEST)

    def test_user_without_current_workshop_gets_empty_data(self):
        CurrentWorkshop.objects.filter(user=self.owner).delete()
        res = self.get('duration-buckets', user=CustomUser.objects.get(pk=self.owner.pk))
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.json()['total_count'], 0)


class FailureCategoriesTests(WorkshopAnalysisTestBase):
    def test_pareto_of_closing_types_only_for_ended_breakdowns(self):
        data = self.get('categories').json()
        self.assertEqual(data['total_count'], 3)
        self.assertEqual(data['open_count'], 1)
        self.assertEqual([(i['name'], i['count']) for i in data['items']], [('Mechanika', 2), ('Elektryka', 1)])

        mech = data['items'][0]
        self.assertEqual(mech['id'], self.mech.id)
        self.assertEqual(mech['duration_hours'], 2.2)          # 10 min + 2 h
        self.assertEqual(mech['avg_duration_minutes'], 65.0)
        self.assertEqual(mech['percentage'], 66.7)

    def test_longer_range_includes_older_breakdowns(self):
        data = self.get('categories', '?range=7d').json()
        self.assertEqual([(i['name'], i['count']) for i in data['items']], [('Elektryka', 2), ('Mechanika', 2)])


class DurationBucketsTests(WorkshopAnalysisTestBase):
    def test_buckets_include_open_breakdowns_and_keep_fixed_order(self):
        data = self.get('duration-buckets').json()
        self.assertEqual(data['total_count'], 4)
        self.assertEqual([(b['id'], b['count']) for b in data['items']],
                         [('micro', 1), ('short', 1), ('medium', 1), ('critical', 1)])
        self.assertEqual(data['items'][0]['avg_duration_minutes'], 10.0)
        self.assertEqual(data['items'][0]['percentage'], 25.0)


class MachineRankingTests(WorkshopAnalysisTestBase):
    def test_mttr_ranking_uses_only_ended_breakdowns(self):
        items = self.get('machines/mttr').json()['items']
        self.assertEqual([i['machine_id'] for i in items], [self.robot.id, self.feeder.id])
        robot = items[0]
        self.assertEqual(robot['mttr_minutes'], 65.0)
        self.assertEqual(robot['breakdown_count'], 3)
        self.assertEqual(robot['open_count'], 1)
        self.assertEqual(robot['alias'], 'ROB-03')
        self.assertEqual(robot['line'], 'Linia L-01')

    def test_downtime_ranking_counts_open_breakdowns_until_now(self):
        items = self.get('machines/downtime').json()['items']
        self.assertEqual([i['machine_id'] for i in items], [self.robot.id, self.feeder.id])
        self.assertAlmostEqual(items[0]['downtime_hours'], 7.2, delta=0.1)  # 10 min + 2 h + ok. 5 h
        self.assertEqual(items[1]['downtime_minutes'], 30)

    def test_limit(self):
        items = self.get('machines/downtime', '?range=24h&limit=1').json()['items']
        self.assertEqual(len(items), 1)


@override_settings(UR_ANALYSIS_START_DATE=None)
class ParsePeriodTests(TestCase):
    def test_custom_dates_are_whole_days_in_plant_time(self):
        now = datetime(2026, 12, 7, 12, tzinfo=PLANT_TZ)
        period = parse_period({'date_from': '2026-10-01', 'date_to': '2026-10-03'}, now=now)
        self.assertEqual(period.start, datetime(2026, 10, 1, tzinfo=PLANT_TZ))
        self.assertEqual(period.end, datetime(2026, 10, 4, tzinfo=PLANT_TZ))

    def test_custom_end_is_capped_at_now(self):
        now = datetime(2026, 12, 7, 12, tzinfo=PLANT_TZ)
        period = parse_period({'date_from': '2026-12-01', 'date_to': '2026-12-31'}, now=now)
        self.assertEqual(period.end, now)

    def test_missing_second_date_is_rejected(self):
        with self.assertRaises(ValidationError):
            parse_period({'date_from': '2026-10-01'})



@override_settings(UR_ANALYSIS_START_DATE='2026-12-01')
class SystemStartPeriodTests(TestCase):
    """Okres analizy nie sięga przed start systemu – inaczej „1 rok” przy 20 dniach danych zawyża MTBF."""
    now = datetime(2026, 12, 14, 12, tzinfo=PLANT_TZ)
    system_start = datetime(2026, 12, 1, tzinfo=PLANT_TZ)

    def test_long_range_starts_at_system_start(self):
        period = parse_period({'range': '1y'}, now=self.now)
        self.assertEqual(period.start, self.system_start)
        self.assertEqual(period.end, self.now)

    def test_range_after_system_start_is_unchanged(self):
        period = parse_period({'range': '7d'}, now=self.now)
        self.assertEqual(period.start, self.now - timedelta(days=7))

    def test_custom_range_is_clamped(self):
        period = parse_period({'date_from': '2026-11-01', 'date_to': '2026-12-10'}, now=self.now)
        self.assertEqual(period.start, self.system_start)
        self.assertEqual(period.end, datetime(2026, 12, 11, tzinfo=PLANT_TZ))

    def test_range_entirely_before_system_start_is_empty(self):
        period = parse_period({'date_from': '2026-10-01', 'date_to': '2026-10-31'}, now=self.now)
        self.assertEqual(period.start, period.end)

    @override_settings(UR_ANALYSIS_START_DATE=None)
    def test_no_setting_means_no_limit(self):
        period = parse_period({'range': '1y'}, now=self.now)
        self.assertEqual(period.start, self.now - timedelta(days=365))


class MachineReliabilityTests(WorkshopAnalysisTestBase):
    """MTBF przy pracy 24/7: (okres − przestój scalony i przycięty do okresu) / liczba awarii w okresie."""

    def items_by_machine(self, path='machines/matrix', query='?range=24h'):
        data = self.get(path, query).json()
        return data, {i['machine_id']: i for i in data['items']}

    def test_overlapping_breakdowns_are_merged(self):
        data, items = self.items_by_machine()
        self.assertEqual(data['period_hours'], 24.0)
        self.assertEqual(set(items), {self.robot.id, self.feeder.id})  # bez obcego warsztatu

        robot = items[self.robot.id]
        # 2 h + otwarta ok. 5 h; awaria 10-minutowa leży w środku otwartej, więc nie dokłada przestoju
        self.assertAlmostEqual(robot['downtime_hours'], 7.0, delta=0.1)
        self.assertAlmostEqual(robot['mtbf_hours'], 5.7, delta=0.1)  # 17 h / 3 awarie
        self.assertEqual(robot['mttr_minutes'], 65.0)
        self.assertEqual(robot['breakdown_count'], 3)
        self.assertEqual(robot['open_count'], 1)

        self.assertEqual(items[self.feeder.id]['mtbf_hours'], 23.5)

    def test_breakdown_started_before_period_reduces_uptime_but_is_not_counted(self):
        self.breakdown(self.feeder, timedelta(hours=26), timedelta(hours=4))  # 2 h z niej przypada na okres
        _, items = self.items_by_machine()
        feeder = items[self.feeder.id]
        self.assertEqual(feeder['breakdown_count'], 1)
        self.assertEqual(feeder['downtime_hours'], 2.5)
        self.assertEqual(feeder['mtbf_hours'], 21.5)

    def test_machine_without_failures_in_period_is_skipped(self):
        idle = Machine.objects.create(name='Bez awarii w okresie', workshop=self.workshop)
        self.breakdown(idle, timedelta(hours=30), timedelta(hours=8))  # trwa do 22 h temu, ale zgłoszona przed okresem
        _, items = self.items_by_machine()
        self.assertNotIn(idle.id, items)

    def test_mtbf_ranking_shortest_first(self):
        items = self.get('machines/mtbf').json()['items']
        self.assertEqual([i['machine_id'] for i in items], [self.robot.id, self.feeder.id])
