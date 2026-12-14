from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework import status

from user.models import CustomUser
from django.contrib.auth.models import Group
from .models import (Workshop, Machine, Department, ProductionTeam,
                     CurrentDepartment, CurrentWorkshop, Breakdown, ResponsibleForBreakdown, BreakdownMove,
                     CancelledBreakdownSnapshot, WorkshopParticipant)


class CurrentDepartmentMachinesTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = CustomUser.objects.create_user(username='deptuser', password='password123')
        self.workshop = Workshop.objects.create(name='Warsztat UR', owner=self.user)

        self.dept1 = Department.objects.create(name='Wytłaczarki')
        self.dept2 = Department.objects.create(name='Wtryskarki')
        self.dept3 = Department.objects.create(name='Pakowanie')

        self.machine_dept1 = Machine.objects.create(name='Wytłaczarka #1', workshop=self.workshop, department=self.dept1)
        self.machine_dept2 = Machine.objects.create(name='Wtryskarka #1', workshop=self.workshop, department=self.dept2)
        self.machine_dept3 = Machine.objects.create(name='Pakowarka #1', workshop=self.workshop, department=self.dept3)

    def test_machines_in_current_departments_empty_when_no_dept(self):
        self.client.force_authenticate(user=self.user)
        response = self.client.get('/api/ur/machines-to-current-departments/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.json()), 0)

    def test_machines_in_current_departments_single_department(self):
        CurrentDepartment.objects.create(user=self.user, department=self.dept1)

        self.client.force_authenticate(user=self.user)
        response = self.client.get('/api/ur/machines-to-current-departments/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual([m['id'] for m in response.json()], [self.machine_dept1.id])

    def test_machines_in_current_departments_multiple_departments(self):
        CurrentDepartment.objects.create(user=self.user, department=self.dept1)
        CurrentDepartment.objects.create(user=self.user, department=self.dept2)

        self.client.force_authenticate(user=self.user)
        response = self.client.get('/api/ur/machines-to-current-departments/')
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual({m['id'] for m in response.json()}, {self.machine_dept1.id, self.machine_dept2.id})


class ProductionTeamTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        prod_group, _ = Group.objects.get_or_create(name='ur_production')
        sup_group, _ = Group.objects.get_or_create(name='ur_production_supervisor')
        admin_group, _ = Group.objects.get_or_create(name='ur_admin')

        self.admin = CustomUser.objects.create_user(username='admin', password='x', is_active=True)
        self.admin.groups.add(admin_group)

        self.sup_a = CustomUser.objects.create_user(username='sup_a', password='x', is_active=True)
        self.sup_b = CustomUser.objects.create_user(username='sup_b', password='x', is_active=True)
        self.sup_c = CustomUser.objects.create_user(username='sup_c', password='x', is_active=True)
        for sup in (self.sup_a, self.sup_b, self.sup_c):
            sup.groups.add(sup_group)

        def worker(username):
            user = CustomUser.objects.create_user(username=username, password='x', is_active=True)
            user.groups.add(prod_group)
            return user

        self.worker_a = worker('worker_a')
        self.worker_b = worker('worker_b')
        self.worker_free = worker('worker_free')

        self.team_a = ProductionTeam.objects.create(name='Zespół A')
        self.team_a.supervisors.add(self.sup_a)
        self.team_a.members.add(self.worker_a)

        self.team_b = ProductionTeam.objects.create(name='Zespół B')
        self.team_b.supervisors.add(self.sup_b)
        self.team_b.members.add(self.worker_b)

        self.team_a2 = ProductionTeam.objects.create(name='Zespół A2')
        self.team_a2.supervisors.add(self.sup_a)

    def _worker_ids(self):
        res = self.client.get('/api/ur/production-workers/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return {w['id'] for w in res.json()}

    def test_supervisor_sees_own_team_and_unassigned_workers(self):
        self.client.force_authenticate(self.sup_a)
        self.assertEqual(self._worker_ids(), {self.worker_a.id, self.worker_free.id})

    def test_admin_sees_all_workers_with_teams(self):
        self.client.force_authenticate(self.admin)
        res = self.client.get('/api/ur/production-workers/')
        by_id = {w['id']: w for w in res.json()}
        self.assertEqual(
            set(by_id),
            {self.worker_a.id, self.worker_b.id, self.worker_free.id, self.sup_a.id, self.sup_b.id, self.sup_c.id},
        )
        self.assertEqual(by_id[self.worker_a.id]['teams'], [{'id': self.team_a.id, 'name': 'Zespół A'}])
        self.assertFalse(by_id[self.worker_a.id]['is_supervisor'])
        self.assertTrue(by_id[self.sup_a.id]['is_supervisor'])
        self.assertEqual({t['id'] for t in by_id[self.sup_a.id]['supervised_teams']}, {self.team_a.id, self.team_a2.id})

    def test_admin_can_add_production_supervisor_as_member(self):
        self.client.force_authenticate(self.admin)
        res = self.client.patch(f'/api/ur/production-teams/{self.team_b.id}/', {
            'member_ids': [self.worker_b.id, self.sup_c.id],
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertTrue(self.team_b.members.filter(id=self.sup_c.id).exists())

    def test_supervisor_cannot_delete_other_team_worker(self):
        self.client.force_authenticate(self.sup_a)
        res = self.client.delete(f'/api/ur/production-workers/{self.worker_b.id}/')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)
        self.assertTrue(CustomUser.objects.filter(id=self.worker_b.id).exists())

    def test_supervisor_lists_only_own_teams(self):
        self.client.force_authenticate(self.sup_a)
        res = self.client.get('/api/ur/production-teams/')
        self.assertEqual({t['id'] for t in res.json()}, {self.team_a.id, self.team_a2.id})
        res_other = self.client.get(f'/api/ur/production-teams/{self.team_b.id}/')
        self.assertEqual(res_other.status_code, status.HTTP_404_NOT_FOUND)

    def test_only_admin_creates_and_deletes_teams(self):
        self.client.force_authenticate(self.sup_a)
        res = self.client.post('/api/ur/production-teams/', {'name': 'Nowy'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        res = self.client.delete(f'/api/ur/production-teams/{self.team_a.id}/')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        self.client.force_authenticate(self.admin)
        res = self.client.post('/api/ur/production-teams/', {
            'name': 'Nowy',
            'supervisor_ids': [self.sup_c.id],
            'member_ids': [self.worker_free.id],
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        team = ProductionTeam.objects.get(name='Nowy')
        self.assertEqual(list(team.supervisors.all()), [self.sup_c])
        self.assertEqual(list(team.members.all()), [self.worker_free])

    def test_supervisor_can_change_members_of_own_team_only(self):
        self.client.force_authenticate(self.sup_a)
        res = self.client.patch(f'/api/ur/production-teams/{self.team_a.id}/', {
            'member_ids': [self.worker_a.id, self.worker_free.id],
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(set(self.team_a.members.values_list('id', flat=True)), {self.worker_a.id, self.worker_free.id})

        res = self.client.patch(f'/api/ur/production-teams/{self.team_a.id}/', {'name': 'Zmiana'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

        res = self.client.patch(f'/api/ur/production-teams/{self.team_a.id}/', {
            'member_ids': [self.worker_a.id, self.worker_b.id],
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        self.assertFalse(self.team_a.members.filter(id=self.worker_b.id).exists())

    def test_admin_transfers_all_teams(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post('/api/ur/production-teams/transfer/', {
            'from_user_id': self.sup_a.id,
            'to_user_id': self.sup_c.id,
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(set(res.json()['moved_team_ids']), {self.team_a.id, self.team_a2.id})
        self.assertFalse(self.sup_a.supervised_production_teams.exists())
        self.assertEqual(set(self.sup_c.supervised_production_teams.values_list('id', flat=True)),
                         {self.team_a.id, self.team_a2.id})

        # Nowy supervisor od razu widzi pracowników przejętego zespołu
        self.client.force_authenticate(self.sup_c)
        self.assertIn(self.worker_a.id, self._worker_ids())

    def test_admin_transfers_selected_teams(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post('/api/ur/production-teams/transfer/', {
            'from_user_id': self.sup_a.id,
            'to_user_id': self.sup_c.id,
            'team_ids': [self.team_a2.id],
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(list(self.sup_a.supervised_production_teams.all()), [self.team_a])
        self.assertEqual(list(self.sup_c.supervised_production_teams.all()), [self.team_a2])

    def test_transfer_validation_and_permissions(self):
        self.client.force_authenticate(self.admin)
        res = self.client.post('/api/ur/production-teams/transfer/', {
            'from_user_id': self.sup_a.id, 'to_user_id': self.sup_a.id,
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        res = self.client.post('/api/ur/production-teams/transfer/', {
            'from_user_id': self.sup_a.id, 'to_user_id': self.sup_c.id, 'team_ids': [self.team_b.id],
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        res = self.client.post('/api/ur/production-teams/transfer/', {
            'from_user_id': self.sup_a.id, 'to_user_id': self.worker_free.id,
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        self.client.force_authenticate(self.sup_a)
        res = self.client.post('/api/ur/production-teams/transfer/', {
            'from_user_id': self.sup_a.id, 'to_user_id': self.sup_c.id,
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)

    def test_supervisor_creates_worker_in_own_team_only(self):
        self.client.force_authenticate(self.sup_a)
        res = self.client.post('/api/user/users/create-production-user/', {
            'first_name': 'Jan', 'last_name': 'Nowak', 'team_id': self.team_a.id,
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED)
        created = CustomUser.objects.get(username=res.json()['generated_username'])
        self.assertTrue(self.team_a.members.filter(id=created.id).exists())

        res = self.client.post('/api/user/users/create-production-user/', {
            'first_name': 'Ewa', 'last_name': 'Kowal', 'team_id': self.team_b.id,
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)


class QualityWorkerReportTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        quality_group, _ = Group.objects.get_or_create(name='ur_quality')

        self.quality = CustomUser.objects.create_user(username='quality', password='x', is_active=True)
        self.quality.groups.add(quality_group)

        self.workshop = Workshop.objects.create(name='Warsztat Q')
        self.dept_in = Department.objects.create(name='Montaż')
        self.dept_out = Department.objects.create(name='Lakiernia')
        CurrentDepartment.objects.create(user=self.quality, department=self.dept_in)

        self.machine_in = Machine.objects.create(name='Prasa M1', workshop=self.workshop, department=self.dept_in)
        self.machine_out = Machine.objects.create(name='Kabina L1', workshop=self.workshop, department=self.dept_out)
        self.breakdown_in = Breakdown.objects.create(machine=self.machine_in, description='Awaria w Montażu')
        self.breakdown_out = Breakdown.objects.create(machine=self.machine_out, description='Awaria w Lakierni')

        self.responsible = ResponsibleForBreakdown.objects.create(workshop=self.workshop, name='Mechanik')

    def _report_ids(self):
        res = self.client.get('/api/ur/all-breakdowns-to-report/?no_pagination=true')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return {b['id'] for b in res.json()}

    def test_quality_sees_breakdowns_from_current_departments_only(self):
        self.client.force_authenticate(self.quality)
        self.assertEqual(self._report_ids(), {self.breakdown_in.id})

    def test_quality_without_departments_sees_nothing(self):
        CurrentDepartment.objects.filter(user=self.quality).delete()
        self.client.force_authenticate(self.quality)
        self.assertEqual(self._report_ids(), set())

    def test_quality_report_options_follow_departments(self):
        self.client.force_authenticate(self.quality)
        res = self.client.get('/api/ur/breakdown/raport/options/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        data = res.json()
        self.assertEqual([m['id'] for m in data['machines']], [self.machine_in.id])
        self.assertEqual([r['name'] for r in data['responsibles']], ['Mechanik'])

    def test_user_without_quality_role_and_workshop_gets_no_report(self):
        other = CustomUser.objects.create_user(username='other', password='x', is_active=True)
        CurrentDepartment.objects.create(user=other, department=self.dept_in)
        self.client.force_authenticate(other)
        self.assertEqual(self._report_ids(), set())
        res = self.client.get('/api/ur/breakdown/raport/options/')
        self.assertEqual(res.status_code, status.HTTP_404_NOT_FOUND)


class ProductionWorkerReportTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        prod_group, _ = Group.objects.get_or_create(name='ur_production')

        self.worker = CustomUser.objects.create_user(username='prod', password='x', is_active=True)
        self.worker.groups.add(prod_group)

        self.workshop_a = Workshop.objects.create(name='Warsztat A')
        self.workshop_b = Workshop.objects.create(name='Warsztat B')
        self.dept_in = Department.objects.create(name='Montaż')
        self.dept_out = Department.objects.create(name='Lakiernia')
        CurrentDepartment.objects.create(user=self.worker, department=self.dept_in)
        # Pracownik ma też warsztat – raport ma mimo to iść za departamentem
        CurrentWorkshop.objects.create(user=self.worker, workshop=self.workshop_a)

        self.machine_in_a = Machine.objects.create(name='M1', workshop=self.workshop_a, department=self.dept_in)
        self.machine_in_b = Machine.objects.create(name='M2', workshop=self.workshop_b, department=self.dept_in)
        self.machine_out_a = Machine.objects.create(name='M3', workshop=self.workshop_a, department=self.dept_out)

        self.bd_in_a = Breakdown.objects.create(machine=self.machine_in_a)
        self.bd_in_b = Breakdown.objects.create(machine=self.machine_in_b)
        self.bd_out_a = Breakdown.objects.create(machine=self.machine_out_a)

    def test_production_report_follows_departments_not_workshop(self):
        self.client.force_authenticate(self.worker)
        res = self.client.get('/api/ur/all-breakdowns-to-report/?no_pagination=true')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual({b['id'] for b in res.json()}, {self.bd_in_a.id, self.bd_in_b.id})

    def test_production_report_options_follow_departments(self):
        self.client.force_authenticate(self.worker)
        res = self.client.get('/api/ur/breakdown/raport/options/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual({m['id'] for m in res.json()['machines']}, {self.machine_in_a.id, self.machine_in_b.id})

    def test_ur_worker_with_production_role_keeps_workshop_scope(self):
        ur_group, _ = Group.objects.get_or_create(name='ur_worker')
        self.worker.groups.add(ur_group)
        self.client.force_authenticate(self.worker)
        res = self.client.get('/api/ur/all-breakdowns-to-report/?no_pagination=true')
        self.assertEqual({b['id'] for b in res.json()}, {self.bd_in_a.id, self.bd_out_a.id})

    def test_production_supervisor_report_follows_departments(self):
        sup_group, _ = Group.objects.get_or_create(name='ur_production_supervisor')
        supervisor = CustomUser.objects.create_user(username='prod_sup', password='x', is_active=True)
        supervisor.groups.add(sup_group)
        CurrentDepartment.objects.create(user=supervisor, department=self.dept_in)
        CurrentWorkshop.objects.create(user=supervisor, workshop=self.workshop_a)

        self.client.force_authenticate(supervisor)
        res = self.client.get('/api/ur/all-breakdowns-to-report/?no_pagination=true')
        self.assertEqual({b['id'] for b in res.json()}, {self.bd_in_a.id, self.bd_in_b.id})

        res = self.client.get('/api/ur/breakdown/raport/options/')
        self.assertEqual({m['id'] for m in res.json()['machines']}, {self.machine_in_a.id, self.machine_in_b.id})

    def test_ur_supervisor_keeps_workshop_scope(self):
        ur_sup_group, _ = Group.objects.get_or_create(name='ur_supervisor')
        ur_supervisor = CustomUser.objects.create_user(username='ur_sup', password='x', is_active=True)
        ur_supervisor.groups.add(ur_sup_group)
        CurrentDepartment.objects.create(user=ur_supervisor, department=self.dept_in)
        CurrentWorkshop.objects.create(user=ur_supervisor, workshop=self.workshop_a)

        self.client.force_authenticate(ur_supervisor)
        res = self.client.get('/api/ur/all-breakdowns-to-report/?no_pagination=true')
        self.assertEqual({b['id'] for b in res.json()}, {self.bd_in_a.id, self.bd_out_a.id})


class BreakdownReportDurationOrderingTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        prod_group, _ = Group.objects.get_or_create(name='ur_production')
        self.worker = CustomUser.objects.create_user(username='prod_sort', password='x', is_active=True)
        self.worker.groups.add(prod_group)
        dept = Department.objects.create(name='Montaż')
        CurrentDepartment.objects.create(user=self.worker, department=dept)
        machine = Machine.objects.create(name='M1', department=dept)

        now = timezone.now()

        def breakdown(created_ago, ended_after=None, description='opis'):
            bd = Breakdown.objects.create(machine=machine, description=description)
            created = now - created_ago
            Breakdown.objects.filter(pk=bd.pk).update(created_at=created)
            BreakdownMove.objects.filter(pk=BreakdownMove.objects.create(
                breakdown=bd, status=BreakdownMove.Status.REPORTED, user=self.worker).pk
            ).update(created_at=created)
            if ended_after is not None:
                move = BreakdownMove.objects.create(breakdown=bd, status=BreakdownMove.Status.ENDED, user=self.worker)
                BreakdownMove.objects.filter(pk=move.pk).update(created_at=created + ended_after)
            return bd

        # najnowsze zgłoszenie, ale trwało najdłużej (nadal otwarte -> liczone do teraz: 3h)
        self.open_3h = breakdown(timedelta(hours=3))
        self.ended_30m = breakdown(timedelta(days=1), ended_after=timedelta(minutes=30))
        self.ended_2h = breakdown(timedelta(days=2), ended_after=timedelta(hours=2), description='szukane')

    def _ids(self, query=''):
        self.client.force_authenticate(self.worker)
        res = self.client.get(f'/api/ur/all-breakdowns-to-report/?no_pagination=true{query}')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return [b['id'] for b in res.json()]

    def test_default_ordering_is_newest_first(self):
        self.assertEqual(self._ids(), [self.open_3h.id, self.ended_30m.id, self.ended_2h.id])

    def test_order_by_duration_desc_and_asc(self):
        self.assertEqual(self._ids('&ordering=-duration'), [self.open_3h.id, self.ended_2h.id, self.ended_30m.id])
        self.assertEqual(self._ids('&ordering=duration'), [self.ended_30m.id, self.ended_2h.id, self.open_3h.id])

    def test_duration_ordering_works_with_filters_and_pagination(self):
        self.assertEqual(self._ids('&ordering=-duration&search=szukane'), [self.ended_2h.id])
        self.assertEqual(self._ids('&ordering=-duration&status=ED'), [self.ended_2h.id, self.ended_30m.id])

        self.client.force_authenticate(self.worker)
        res = self.client.get('/api/ur/all-breakdowns-to-report/?ordering=-duration')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual([b['id'] for b in res.json()['results']], [self.open_3h.id, self.ended_2h.id, self.ended_30m.id])

    def test_unknown_ordering_falls_back_to_default(self):
        self.assertEqual(self._ids('&ordering=password'), [self.open_3h.id, self.ended_30m.id, self.ended_2h.id])


class BreakdownReportSmartSearchTests(TestCase):
    """„Szukaj” w Wszystkich awariach: słowa w dowolnej kolejności, w środku wyrazu, bez polskich znaków."""

    def setUp(self):
        self.client = APIClient()
        prod_group, _ = Group.objects.get_or_create(name='ur_production')
        self.worker = CustomUser.objects.create_user(username='prod_search', password='x', is_active=True,
                                                     first_name='Łukasz', last_name='Wiśniewski')
        self.worker.groups.add(prod_group)
        dept = Department.objects.create(name='Montaż')
        CurrentDepartment.objects.create(user=self.worker, department=dept)
        fvt = Machine.objects.create(name='FVT 6', alias='Tester', sigip_num='SG-9911', department=dept)
        press = Machine.objects.create(name='Wytłaczarka', department=dept)

        self.leak = Breakdown.objects.create(machine=fvt, reporter=self.worker,
                                             description='Wyciek oleju z siłownika pneumatycznego')
        BreakdownMove.objects.create(breakdown=self.leak, status=BreakdownMove.Status.REPORTED, user=self.worker)
        self.press = Breakdown.objects.create(machine=press, description='Nie startuje')
        BreakdownMove.objects.create(breakdown=self.press, status=BreakdownMove.Status.ENDED, user=self.worker,
                                     description='Wymieniono czujnik zbliżeniowy')

    def _ids(self, search):
        self.client.force_authenticate(self.worker)
        res = self.client.get('/api/ur/all-breakdowns-to-report/', {'no_pagination': 'true', 'search': search})
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return sorted(b['id'] for b in res.json())

    def test_words_in_any_order_and_middle_of_word(self):
        self.assertEqual(self._ids('pneumat olej'), [self.leak.id])
        self.assertEqual(self._ids('olej silown'), [self.leak.id])
        self.assertEqual(self._ids('olej czujnik'), [])

    def test_without_polish_characters(self):
        self.assertEqual(self._ids('silownik'), [self.leak.id])
        self.assertEqual(self._ids('wytlaczarka'), [self.press.id])
        self.assertEqual(self._ids('zblizeniowy'), [self.press.id])

    def test_machine_alias_sigip_and_compact_name(self):
        self.assertEqual(self._ids('fvt6'), [self.leak.id])
        self.assertEqual(self._ids('tester wyciek'), [self.leak.id])
        self.assertEqual(self._ids('9911'), [self.leak.id])

    def test_sql_has_no_backslash_escapes(self):
        # django-querycount (DEBUG) wkleja SQL do re.sub jako tekst zastępczy – „\\s” dawało PatternError
        import re
        from .filters import BreakdownFilter
        qs = BreakdownFilter({'search': 'fvt6 olej'}, queryset=Breakdown.objects.all()).qs
        self.assertIsNone(re.search(r'\\[A-Za-z]', str(qs.query)))

    def test_reporter_and_number(self):
        self.assertEqual(self._ids('lukasz wisniew'), [self.leak.id])
        self.assertEqual(self._ids(f'#{self.press.id}'), [self.press.id])


class BreakdownCancelAndAppendTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        sup_group, _ = Group.objects.get_or_create(name='ur_production_supervisor')
        prod_group, _ = Group.objects.get_or_create(name='ur_production')

        self.reporter = CustomUser.objects.create_user(username='reporter', password='x', is_active=True)
        self.reporter.groups.add(prod_group)
        self.other = CustomUser.objects.create_user(username='other', password='x', is_active=True)
        self.other.groups.add(prod_group)
        self.supervisor = CustomUser.objects.create_user(username='supervisor', password='x', is_active=True)
        self.supervisor.groups.add(sup_group)

        self.machine = Machine.objects.create(name='Prasa P1')
        self.breakdown = Breakdown.objects.create(
            machine=self.machine, reporter=self.reporter, priority='HIGH', description='Wyciek oleju'
        )
        BreakdownMove.objects.create(breakdown=self.breakdown, status=BreakdownMove.Status.REPORTED, user=self.reporter)

    def _cancel(self, user):
        self.client.force_authenticate(user)
        return self.client.post(f'/api/ur/breakdowns/{self.breakdown.id}/cancel/', {}, format='json')

    def _append(self, user, text):
        self.client.force_authenticate(user)
        return self.client.post(
            f'/api/ur/breakdowns/{self.breakdown.id}/append-description/', {'text': text}, format='json'
        )

    def test_reporter_cancels_and_snapshot_is_kept(self):
        breakdown_id = self.breakdown.id
        res = self._cancel(self.reporter)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(Breakdown.objects.filter(id=breakdown_id).exists())

        snapshot = CancelledBreakdownSnapshot.objects.get(original_breakdown_id=breakdown_id)
        self.assertEqual(snapshot.machine, self.machine)
        self.assertEqual(snapshot.machine_name, 'Prasa P1')
        self.assertEqual(snapshot.reporter, self.reporter)
        self.assertEqual(snapshot.cancelled_by, self.reporter)
        self.assertEqual(snapshot.description, 'Wyciek oleju')
        self.assertEqual(snapshot.priority, 'HIGH')
        self.assertEqual([m['status'] for m in snapshot.history], ['RP'])

    def test_production_supervisor_can_cancel(self):
        res = self._cancel(self.supervisor)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(CancelledBreakdownSnapshot.objects.get().cancelled_by, self.supervisor)

    def test_other_user_cannot_cancel(self):
        res = self._cancel(self.other)
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Breakdown.objects.filter(id=self.breakdown.id).exists())
        self.assertFalse(CancelledBreakdownSnapshot.objects.exists())

    def test_started_breakdown_cannot_be_cancelled(self):
        BreakdownMove.objects.create(breakdown=self.breakdown, status=BreakdownMove.Status.STARTED, user=self.other)
        res = self._cancel(self.reporter)
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(Breakdown.objects.filter(id=self.breakdown.id).exists())
        self.assertFalse(CancelledBreakdownSnapshot.objects.exists())

    def test_append_adds_new_line_without_editing(self):
        res = self._append(self.reporter, '  Kapie też na podłogę  ')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        res = self._append(self.supervisor, 'Maszyna zatrzymana')
        self.assertEqual(res.status_code, status.HTTP_200_OK)

        self.breakdown.refresh_from_db()
        self.assertEqual(self.breakdown.description, 'Wyciek oleju\nKapie też na podłogę\nMaszyna zatrzymana')

    def test_append_rules(self):
        self.assertEqual(self._append(self.other, 'x').status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(self._append(self.reporter, '   ').status_code, status.HTTP_400_BAD_REQUEST)

        BreakdownMove.objects.create(breakdown=self.breakdown, status=BreakdownMove.Status.ENDED, user=self.other)
        self.assertEqual(self._append(self.reporter, 'za późno').status_code, status.HTTP_400_BAD_REQUEST)

        self.breakdown.refresh_from_db()
        self.assertEqual(self.breakdown.description, 'Wyciek oleju')

    def test_append_allowed_while_in_repair(self):
        BreakdownMove.objects.create(breakdown=self.breakdown, status=BreakdownMove.Status.STARTED, user=self.other)
        self.assertEqual(self._append(self.reporter, 'Dodatkowa informacja').status_code, status.HTTP_200_OK)


class RepairNotesAndCoordinatorTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.worker_group, _ = Group.objects.get_or_create(name='ur_worker')
        self.technician = CustomUser.objects.create_user(username='tech', password='x', is_active=True)
        self.technician.groups.add(self.worker_group)
        self.machine = Machine.objects.create(name='Prasa P2')
        self.breakdown = Breakdown.objects.create(machine=self.machine, description='Brak ciśnienia')
        self.move = BreakdownMove.objects.create(
            breakdown=self.breakdown, status=BreakdownMove.Status.STARTED, user=self.technician, description='Wymiana zaworu'
        )
        self.notes_url = f'/api/ur/breakdowns/{self.breakdown.id}/update-notes/'
        self.client.force_authenticate(self.technician)

    def test_notes_are_appended_and_line_breaks_are_kept(self):
        res = self.client.post(self.notes_url, {'description': 'Test szczelności OK\nCzekamy na część'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.move.refresh_from_db()
        self.assertEqual(self.move.description, 'Wymiana zaworu\nTest szczelności OK\nCzekamy na część')

    def test_other_technician_appends_but_repair_author_stays(self):
        colleague = CustomUser.objects.create_user(username='tech2', password='x', is_active=True)
        colleague.groups.add(self.worker_group)
        started_at = self.move.created_at

        self.client.force_authenticate(colleague)
        res = self.client.post(self.notes_url, {'description': 'Dokręcone złącze'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.move.refresh_from_db()
        self.assertEqual(self.move.description, 'Wymiana zaworu\nDokręcone złącze')
        # „Interweniował” w raporcie nadal wskazuje osobę, która podjęła naprawę
        self.assertEqual((self.move.user, self.move.created_at), (self.technician, started_at))

    def test_user_without_repair_role_cannot_add_notes(self):
        production = CustomUser.objects.create_user(username='prod_notes', password='x', is_active=True)
        production.groups.add(Group.objects.get_or_create(name='ur_production')[0])
        self.client.force_authenticate(production)
        res = self.client.post(self.notes_url, {'description': 'Podmiana'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        self.move.refresh_from_db()
        self.assertEqual(self.move.description, 'Wymiana zaworu')

    def test_notes_only_during_repair_and_not_empty(self):
        self.assertEqual(self.client.post(self.notes_url, {'description': '   '}, format='json').status_code,
                         status.HTTP_400_BAD_REQUEST)

        reported = Breakdown.objects.create(machine=self.machine)
        BreakdownMove.objects.create(breakdown=reported, status=BreakdownMove.Status.REPORTED)
        res = self.client.post(f'/api/ur/breakdowns/{reported.id}/update-notes/', {'description': 'X'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

        BreakdownMove.objects.create(breakdown=self.breakdown, status=BreakdownMove.Status.ENDED, user=self.technician)
        self.assertEqual(self.client.post(self.notes_url, {'description': 'X'}, format='json').status_code,
                         status.HTTP_400_BAD_REQUEST)

    def test_coordinator_can_cancel_reported_breakdown(self):
        coord_group, _ = Group.objects.get_or_create(name='ur_cordinator')
        coordinator = CustomUser.objects.create_user(username='coord', password='x', is_active=True)
        coordinator.groups.add(coord_group)
        reported = Breakdown.objects.create(machine=self.machine, description='Nowa awaria')
        BreakdownMove.objects.create(breakdown=reported, status=BreakdownMove.Status.REPORTED)

        self.client.force_authenticate(coordinator)
        res = self.client.post(f'/api/ur/breakdowns/{reported.id}/cancel/', {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertFalse(Breakdown.objects.filter(id=reported.id).exists())


class BreakdownFinalDescriptionTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.closer = CustomUser.objects.create_user(username='zamykajacy', password='x')
        self.other = CustomUser.objects.create_user(username='inny', password='x')
        self.machine = Machine.objects.create(name='Prasa P9')
        self.breakdown = Breakdown.objects.create(machine=self.machine, description='Wyciek')
        BreakdownMove.objects.create(breakdown=self.breakdown, status=BreakdownMove.Status.REPORTED, user=self.other)
        self.ended = BreakdownMove.objects.create(breakdown=self.breakdown, status=BreakdownMove.Status.ENDED,
                                                  user=self.closer, description='Wymiana uszczelki')
        self.url = f'/api/ur/breakdowns/{self.breakdown.id}/final-description/'

    def test_closer_can_edit_final_description(self):
        created_at = self.ended.created_at
        self.client.force_authenticate(self.closer)
        res = self.client.post(self.url, {'description': '  Wymiana uszczelki i filtra  '}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        self.assertEqual(res.json()['description'], 'Wymiana uszczelki i filtra')
        self.ended.refresh_from_db()
        self.assertEqual(self.ended.description, 'Wymiana uszczelki i filtra')
        # Autor i czas zakończenia bez zmian
        self.assertEqual((self.ended.user, self.ended.created_at), (self.closer, created_at))

    def test_other_user_cannot_edit(self):
        self.client.force_authenticate(self.other)
        res = self.client.post(self.url, {'description': 'Podmiana'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_403_FORBIDDEN)
        self.ended.refresh_from_db()
        self.assertEqual(self.ended.description, 'Wymiana uszczelki')

    def test_not_ended_breakdown_rejected(self):
        open_breakdown = Breakdown.objects.create(machine=self.machine)
        BreakdownMove.objects.create(breakdown=open_breakdown, status=BreakdownMove.Status.STARTED, user=self.closer)
        self.client.force_authenticate(self.closer)
        res = self.client.post(f'/api/ur/breakdowns/{open_breakdown.id}/final-description/',
                               {'description': 'X'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)

    def test_too_long_and_anonymous_rejected(self):
        self.client.force_authenticate(self.closer)
        res = self.client.post(self.url, {'description': 'x' * (BreakdownMove.DESCRIPTION_MAX_LENGTH + 1)},
                               format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.client.force_authenticate(None)
        self.assertIn(self.client.post(self.url, {'description': 'X'}, format='json').status_code,
                      (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))


class BreakdownReportDepartmentFilterTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.workshop = Workshop.objects.create(name='Warsztat D')
        self.other_workshop = Workshop.objects.create(name='Warsztat Inny')
        self.dept_a = Department.objects.create(name='Montaż')
        self.dept_b = Department.objects.create(name='Lakiernia')
        self.dept_c = Department.objects.create(name='Pakowanie')

        machine_a = Machine.objects.create(name='MA', workshop=self.workshop, department=self.dept_a)
        machine_b = Machine.objects.create(name='MB', workshop=self.workshop, department=self.dept_b)
        machine_c = Machine.objects.create(name='MC', workshop=self.other_workshop, department=self.dept_c)
        self.bd_a = Breakdown.objects.create(machine=machine_a)
        self.bd_b = Breakdown.objects.create(machine=machine_b)
        self.bd_c = Breakdown.objects.create(machine=machine_c)

        self.ur_worker = CustomUser.objects.create_user(username='ur_dept', password='x', is_active=True)
        self.ur_worker.groups.add(Group.objects.get_or_create(name='ur_worker')[0])
        CurrentWorkshop.objects.create(user=self.ur_worker, workshop=self.workshop)

        self.production = CustomUser.objects.create_user(username='prod_dept', password='x', is_active=True)
        self.production.groups.add(Group.objects.get_or_create(name='ur_production')[0])
        CurrentDepartment.objects.create(user=self.production, department=self.dept_a)
        CurrentDepartment.objects.create(user=self.production, department=self.dept_c)

    def ids(self, query=''):
        res = self.client.get(f'/api/ur/all-breakdowns-to-report/?no_pagination=true{query}')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return {b['id'] for b in res.json()}

    def option_departments(self):
        res = self.client.get('/api/ur/breakdown/raport/options/')
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return [d['name'] for d in res.json()['departments']]

    def test_workshop_user_options_and_filter(self):
        self.client.force_authenticate(self.ur_worker)
        self.assertEqual(self.option_departments(), ['Lakiernia', 'Montaż'])  # tylko z maszyn warsztatu
        self.assertEqual(self.ids(), {self.bd_a.id, self.bd_b.id})
        self.assertEqual(self.ids(f'&department={self.dept_a.id}'), {self.bd_a.id})
        self.assertEqual(self.ids(f'&department={self.dept_a.id},{self.dept_b.id}'), {self.bd_a.id, self.bd_b.id})
        # Departament spoza warsztatu nie poszerza zakresu
        self.assertEqual(self.ids(f'&department={self.dept_c.id}'), set())

    def test_department_user_options_and_filter(self):
        self.client.force_authenticate(self.production)
        self.assertEqual(self.option_departments(), ['Montaż', 'Pakowanie'])  # z profilu
        self.assertEqual(self.ids(), {self.bd_a.id, self.bd_c.id})
        self.assertEqual(self.ids(f'&department={self.dept_c.id}'), {self.bd_c.id})
        self.assertEqual(self.ids(f'&department={self.dept_b.id}'), set())


class HideDjangoAdminsInWorkshopManagerTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.owner = CustomUser.objects.create_user(username='owner_wm', password='x', is_active=True)
        self.owner.groups.add(Group.objects.get_or_create(name='ur_owner')[0])
        self.worker = CustomUser.objects.create_user(username='worker_wm', password='x', is_active=True)
        self.free_user = CustomUser.objects.create_user(username='free_wm', password='x', is_active=True)
        self.superuser = CustomUser.objects.create_superuser(username='root_wm', password='x')
        self.staff = CustomUser.objects.create_user(username='staff_wm', password='x', is_staff=True)

        self.workshop = Workshop.objects.create(name='Warsztat WM', owner=self.owner)
        self.department = Department.objects.create(name='Dział WM')
        for user in (self.owner, self.worker, self.superuser, self.staff):
            WorkshopParticipant.objects.create(user=user, workshop=self.workshop)
            CurrentDepartment.objects.create(user=user, department=self.department)
        self.client.force_authenticate(self.owner)

    def user_ids(self, url, key=None):
        res = self.client.get(url)
        self.assertEqual(res.status_code, status.HTTP_200_OK)
        return {(row[key]['id'] if key else row['id']) for row in res.json()}

    def test_workshop_participants_and_candidates_hide_django_admins(self):
        participants = self.user_ids(f'/api/ur/participants/{self.workshop.id}/', key='user_full_name')
        self.assertEqual(participants, {self.owner.id, self.worker.id})

        WorkshopParticipant.objects.filter(user__in=[self.superuser, self.staff]).delete()
        candidates = self.user_ids(f'/api/ur/participants/{self.workshop.id}/get_available_users_to_add/')
        self.assertIn(self.free_user.id, candidates)
        self.assertNotIn(self.superuser.id, candidates)
        self.assertNotIn(self.staff.id, candidates)

    def test_department_participants_and_candidates_hide_django_admins(self):
        participants = self.user_ids(f'/api/ur/department-participants/{self.department.id}/', key='user_full_name')
        self.assertEqual(participants, {self.owner.id, self.worker.id})

        CurrentDepartment.objects.filter(user__in=[self.superuser, self.staff]).delete()
        candidates = self.user_ids(f'/api/ur/department-participants/{self.department.id}/get_available_users_to_add/')
        self.assertIn(self.free_user.id, candidates)
        self.assertNotIn(self.superuser.id, candidates)
        self.assertNotIn(self.staff.id, candidates)


class ProductionManagerRoleTests(ProductionTeamTests):
    """Supervisor nadaje/odbiera rolę zmianowego pracownikom ze swojej listy."""

    def _set(self, worker, value):
        return self.client.post(f'/api/ur/production-workers/{worker.id}/set-manager/', {'is_manager': value},
                                format='json')

    def test_supervisor_toggles_manager_role(self):
        self.client.force_authenticate(self.sup_a)
        res = self._set(self.worker_a, True)
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.content)
        self.assertTrue(res.json()['is_manager'])
        self.assertTrue(self.worker_a.groups.filter(name='ur_production_manager').exists())
        # Kierownik dalej jest na liście pracowników z flagą
        listed = {w['id']: w for w in self.client.get('/api/ur/production-workers/').json()}
        self.assertTrue(listed[self.worker_a.id]['is_manager'])

        res = self._set(self.worker_a, False)
        self.assertFalse(res.json()['is_manager'])
        self.assertFalse(self.worker_a.groups.filter(name='ur_production_manager').exists())

    def test_supervisor_cannot_change_other_teams_worker(self):
        self.client.force_authenticate(self.sup_a)
        self.assertEqual(self._set(self.worker_b, True).status_code, status.HTTP_404_NOT_FOUND)

    def test_operator_cannot_set_manager(self):
        self.client.force_authenticate(self.worker_free)
        self.assertEqual(self._set(self.worker_a, True).status_code, status.HTTP_403_FORBIDDEN)

    def test_invalid_value_rejected(self):
        self.client.force_authenticate(self.sup_a)
        self.assertEqual(self._set(self.worker_a, 'tak').status_code, status.HTTP_400_BAD_REQUEST)

    def test_manager_sets_production_priority_window(self):
        dept = Department.objects.create(name='Montaż')
        machine = Machine.objects.create(name='Prasa', department=dept)
        CurrentDepartment.objects.create(user=self.worker_a, department=dept)
        self.worker_a.groups.add(Group.objects.get_or_create(name='ur_production_manager')[0])

        self.client.force_authenticate(self.worker_a)
        now = timezone.now()
        res = self.client.post('/api/ur/machine-priority-windows/', {
            'machine': machine.id, 'priority': 'MID',
            'start_at': (now - timedelta(hours=1)).isoformat(), 'end_at': (now + timedelta(hours=1)).isoformat(),
        }, format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.content)
        self.assertEqual(res.json()['source'], 'production')


class WorkshopOwnerDeleteAndCancelTests(TestCase):
    """Właściciel warsztatu (ur_owner): anuluje nierozpoczęte i usuwa dowolne awarie maszyn ze swoich warsztatów."""

    def setUp(self):
        self.client = APIClient()
        owner_group, _ = Group.objects.get_or_create(name='ur_owner')
        self.owner = CustomUser.objects.create_user(username='wlasciciel', password='x', is_active=True)
        self.owner.groups.add(owner_group)
        self.other_owner = CustomUser.objects.create_user(username='inny_wlasciciel', password='x', is_active=True)
        self.other_owner.groups.add(owner_group)
        self.worker = CustomUser.objects.create_user(username='zwykly', password='x', is_active=True)

        self.workshop = Workshop.objects.create(name='Warsztat właściciela', owner=self.owner)
        other_workshop = Workshop.objects.create(name='Cudzy warsztat', owner=self.other_owner)
        CurrentWorkshop.objects.create(user=self.owner, workshop=self.workshop)
        self.machine = Machine.objects.create(name='M-own', workshop=self.workshop)
        self.foreign_machine = Machine.objects.create(name='M-obca', workshop=other_workshop)

        self.reported = self.make(self.machine)
        self.started = self.make(self.machine, BreakdownMove.Status.STARTED)
        self.ended = self.make(self.machine, BreakdownMove.Status.STARTED, BreakdownMove.Status.ENDED)
        self.foreign = self.make(self.foreign_machine)

    def make(self, machine, *statuses):
        bd = Breakdown.objects.create(machine=machine, reporter=self.worker, description='opis')
        BreakdownMove.objects.create(breakdown=bd, status=BreakdownMove.Status.REPORTED, user=self.worker)
        for st in statuses:
            BreakdownMove.objects.create(breakdown=bd, status=st, user=self.worker)
        return bd

    def post(self, user, breakdown, action):
        self.client.force_authenticate(user)
        return self.client.post(f'/api/ur/breakdowns/{breakdown.pk}/{action}/', {}, format='json')

    def test_owner_deletes_any_status_and_snapshot_is_kept(self):
        for bd in (self.reported, self.started, self.ended):
            self.assertEqual(self.post(self.owner, bd, 'delete').status_code, status.HTTP_200_OK)
            self.assertFalse(Breakdown.objects.filter(pk=bd.pk).exists())
            snap = CancelledBreakdownSnapshot.objects.get(original_breakdown_id=bd.pk)
            self.assertEqual(snap.action, CancelledBreakdownSnapshot.Action.DELETED)
            self.assertEqual(snap.cancelled_by, self.owner)

    def test_owner_cannot_delete_in_foreign_workshop(self):
        self.assertEqual(self.post(self.owner, self.foreign, 'delete').status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Breakdown.objects.filter(pk=self.foreign.pk).exists())

    def test_regular_user_and_reporter_cannot_delete(self):
        self.assertEqual(self.post(self.worker, self.reported, 'delete').status_code, status.HTTP_403_FORBIDDEN)

    def test_owner_cancels_only_not_started(self):
        self.assertEqual(self.post(self.owner, self.reported, 'cancel').status_code, status.HTTP_200_OK)
        snap = CancelledBreakdownSnapshot.objects.get(original_breakdown_id=self.reported.pk)
        self.assertEqual(snap.action, CancelledBreakdownSnapshot.Action.CANCELLED)
        self.assertEqual(self.post(self.owner, self.started, 'cancel').status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(self.post(self.owner, self.foreign, 'cancel').status_code, status.HTTP_403_FORBIDDEN)

    def test_report_rows_carry_permissions(self):
        self.client.force_authenticate(self.owner)
        rows = {b['id']: b for b in self.client.get('/api/ur/all-breakdowns-to-report/?no_pagination=true').json()}
        self.assertEqual((rows[self.reported.pk]['can_delete'], rows[self.reported.pk]['can_cancel']), (True, True))
        self.assertEqual((rows[self.started.pk]['can_delete'], rows[self.started.pk]['can_cancel']), (True, False))
        self.assertEqual((rows[self.ended.pk]['can_delete'], rows[self.ended.pk]['can_cancel']), (True, False))
