from datetime import timedelta

from django.contrib.auth.models import Group
from django.test import TestCase
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from user.models import CustomUser
from .models import (Breakdown, BreakdownMove, CurrentDepartment, Department, Machine, MachineLineName,
                     MachinePriorityWindow, Workshop, WorkshopParticipant)

URL = '/api/ur/machine-priority-windows/'
CREATE = '/api/ur/create/breakdown/'


class PriorityWindowBase(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name='Montaż')
        self.other_dept = Department.objects.create(name='Lakiernia')
        self.line = MachineLineName.objects.create(name='Linia A')
        self.machine = Machine.objects.create(name='Prasa', department=self.dept, line=self.line)
        self.line_machine = Machine.objects.create(name='Zgrzewarka', department=self.dept, line=self.line)
        self.other_machine = Machine.objects.create(name='Obca', department=self.other_dept)

        self.supervisor = self._user('mistrz', 'ur_production_supervisor')
        self.operator = self._user('operator', 'ur_production')
        self.admin = self._user('admin', 'ur_admin')
        self.manager = self._user('kierownik', 'ur_owner')
        self.workshop = Workshop.objects.create(name='Hala A', owner=self.manager)
        self.other_workshop = Workshop.objects.create(name='Hala B')
        self.workshop_machine = Machine.objects.create(name='Tokarka', workshop=self.workshop, line=self.line)
        self.participant_machine = Machine.objects.create(name='Frezarka', workshop=self.other_workshop)
        for u in (self.supervisor, self.operator):
            CurrentDepartment.objects.create(user=u, department=self.dept)

        self.client = APIClient()
        self.now = timezone.now()

    def _user(self, username, group):
        user = CustomUser.objects.create_user(username=username, password='x')
        user.groups.add(Group.objects.get_or_create(name=group)[0])
        return user

    def window(self, **kwargs):
        data = dict(machine=self.machine, priority=Breakdown.Priority.HIGH,
                    start_at=self.now - timedelta(hours=1), end_at=self.now + timedelta(hours=1))
        data.update(kwargs)
        return MachinePriorityWindow.objects.create(**data)

    def report(self, machine, priority='NONE', user=None):
        self.client.force_authenticate(user or self.operator)
        response = self.client.post(CREATE, {'machine': machine.id, 'priority': priority, 'description': 'x'},
                                    format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        return Breakdown.objects.filter(machine=machine).latest('created_at')


class AutoPriorityOnReportTests(PriorityWindowBase):
    def test_active_machine_window_raises_priority(self):
        self.window()
        self.assertEqual(self.report(self.machine).priority, 'HIGH')

    def test_line_window_applies_to_all_line_machines(self):
        self.window(machine=None, line=self.line, priority='MID')
        self.assertEqual(self.report(self.line_machine).priority, 'MID')

    def test_window_never_lowers_priority(self):
        self.window(priority='MID')
        self.assertEqual(self.report(self.machine, priority='HIGH', user=self.supervisor).priority, 'HIGH')

    def test_inactive_window_is_ignored(self):
        self.window(start_at=self.now + timedelta(hours=1), end_at=self.now + timedelta(hours=2))
        self.window(start_at=self.now - timedelta(hours=3), end_at=self.now - timedelta(hours=2))
        self.assertEqual(self.report(self.machine).priority, 'NONE')

    def test_other_machine_not_affected(self):
        self.window()
        self.assertEqual(self.report(self.line_machine).priority, 'NONE')


class ReporterPriorityTests(PriorityWindowBase):
    def test_production_supervisor_can_set_priority(self):
        self.assertEqual(self.report(self.machine, priority='HIGH', user=self.supervisor).priority, 'HIGH')

    def test_other_roles_priority_is_ignored(self):
        for user in (self.operator, self.manager):
            self.assertEqual(self.report(self.machine, priority='HIGH', user=user).priority, 'NONE')

    def test_window_still_raises_priority_for_operator(self):
        self.window(priority='MID')
        self.assertEqual(self.report(self.machine, priority='HIGH').priority, 'MID')

    def test_supervisor_priority_higher_than_window_stays(self):
        self.window(priority='MID')
        self.assertEqual(self.report(self.machine, priority='HIGH', user=self.supervisor).priority, 'HIGH')


class SetHighPriorityTests(PriorityWindowBase):
    def url(self, bd):
        return f'/api/ur/breakdowns/{bd.id}/set-high-priority/'

    def test_supervisor_sets_high_priority(self):
        bd = Breakdown.objects.create(machine=self.machine, priority='MID')
        self.client.force_authenticate(self.supervisor)
        response = self.client.post(self.url(bd), {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)
        bd.refresh_from_db()
        self.assertEqual(bd.priority, 'HIGH')

    def test_other_roles_forbidden(self):
        bd = Breakdown.objects.create(machine=self.machine)
        for user in (self.operator, self.manager, self.admin):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.post(self.url(bd), {}, format='json').status_code,
                             status.HTTP_403_FORBIDDEN)
        bd.refresh_from_db()
        self.assertEqual(bd.priority, 'NONE')

    def test_ended_breakdown_rejected(self):
        bd = Breakdown.objects.create(machine=self.machine)
        BreakdownMove.objects.create(breakdown=bd, status=BreakdownMove.Status.ENDED)
        self.client.force_authenticate(self.supervisor)
        self.assertEqual(self.client.post(self.url(bd), {}, format='json').status_code,
                         status.HTTP_400_BAD_REQUEST)


class PriorityWindowApiTests(PriorityWindowBase):
    def payload(self, **kwargs):
        data = {'machine': self.machine.id, 'priority': 'HIGH',
                'start_at': (self.now - timedelta(hours=2)).isoformat(),
                'end_at': (self.now + timedelta(hours=2)).isoformat(), 'reason': 'Pilne zamówienie'}
        data.update(kwargs)
        return data

    def test_only_production_supervisor_has_access(self):
        for user in (self.operator, self.admin):
            self.client.force_authenticate(user)
            self.assertEqual(self.client.get(URL).status_code, status.HTTP_403_FORBIDDEN)
        self.client.force_authenticate(self.supervisor)
        self.assertEqual(self.client.get(URL).status_code, status.HTTP_200_OK)

    def test_create_raises_open_breakdowns_in_window_only(self):
        open_bd = Breakdown.objects.create(machine=self.machine)
        ended_bd = Breakdown.objects.create(machine=self.machine)
        BreakdownMove.objects.create(breakdown=ended_bd, status=BreakdownMove.Status.ENDED)
        old_bd = Breakdown.objects.create(machine=self.machine)
        Breakdown.objects.filter(id=old_bd.id).update(created_at=self.now - timedelta(days=1))

        self.client.force_authenticate(self.supervisor)
        response = self.client.post(URL, self.payload(), format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        self.assertEqual(response.json()['raised_breakdowns'], 1)
        self.assertEqual(response.json()['state'], 'active')

        for bd, expected in ((open_bd, 'HIGH'), (ended_bd, 'NONE'), (old_bd, 'NONE')):
            bd.refresh_from_db()
            self.assertEqual(bd.priority, expected)

    def test_requires_exactly_one_target(self):
        self.client.force_authenticate(self.supervisor)
        both = self.client.post(URL, self.payload(line=self.line.id), format='json')
        # Podanie obu: maszyna wygrywa (linia jest czyszczona)
        self.assertEqual(both.status_code, status.HTTP_201_CREATED)
        self.assertIsNone(both.json()['line'])
        none = self.client.post(URL, self.payload(machine=None), format='json')
        self.assertEqual(none.status_code, status.HTTP_400_BAD_REQUEST)

    def test_end_must_be_after_start(self):
        self.client.force_authenticate(self.supervisor)
        response = self.client.post(URL, self.payload(end_at=(self.now - timedelta(hours=3)).isoformat()),
                                    format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_cannot_target_machine_outside_departments(self):
        self.client.force_authenticate(self.supervisor)
        response = self.client.post(URL, self.payload(machine=self.other_machine.id), format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_list_scoped_to_departments(self):
        self.window()
        self.window(machine=self.other_machine)
        self.client.force_authenticate(self.supervisor)
        data = self.client.get(URL).json()
        self.assertEqual([w['machine'] for w in data], [self.machine.id])

    def test_options_lists_machines_and_lines(self):
        self.client.force_authenticate(self.supervisor)
        data = self.client.get(f'{URL}options/').json()
        self.assertEqual({m['id'] for m in data['machines']}, {self.machine.id, self.line_machine.id})
        self.assertEqual([line['id'] for line in data['lines']], [self.line.id])

    def test_workshop_manager_scoped_to_own_workshops(self):
        self.client.force_authenticate(self.manager)
        ids = {m['id'] for m in self.client.get(f'{URL}options/').json()['machines']}
        self.assertEqual(ids, {self.workshop_machine.id})

        WorkshopParticipant.objects.create(user=self.manager, workshop=self.other_workshop)
        ids = {m['id'] for m in self.client.get(f'{URL}options/').json()['machines']}
        self.assertEqual(ids, {self.workshop_machine.id, self.participant_machine.id})

        ok = self.client.post(URL, self.payload(machine=self.workshop_machine.id), format='json')
        self.assertEqual(ok.status_code, status.HTTP_201_CREATED, ok.content)
        denied = self.client.post(URL, self.payload(machine=self.machine.id), format='json')
        self.assertEqual(denied.status_code, status.HTTP_400_BAD_REQUEST)

    def test_options_machine_shape_matches_breakdown_picker(self):
        self.client.force_authenticate(self.supervisor)
        machine = self.client.get(f'{URL}options/').json()['machines'][0]
        self.assertEqual(set(machine), {'id', 'name', 'alias', 'sigip_num', 'line'})

    def test_delete(self):
        w = self.window()
        self.client.force_authenticate(self.supervisor)
        self.assertEqual(self.client.delete(f'{URL}{w.id}/').status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(MachinePriorityWindow.objects.exists())


class DepartmentHighLimitTests(PriorityWindowBase):
    """W departamencie naraz tylko jedna otwarta awaria z wysokim priorytetem i jedno okno Wysoki."""

    def end(self, bd):
        BreakdownMove.objects.create(breakdown=bd, status=BreakdownMove.Status.ENDED)

    def post_report(self, machine, priority, user):
        self.client.force_authenticate(user)
        return self.client.post(CREATE, {'machine': machine.id, 'priority': priority, 'description': 'x'},
                                format='json')

    def test_second_high_report_in_department_blocked(self):
        self.report(self.machine, priority='HIGH', user=self.supervisor)
        response = self.post_report(self.line_machine, 'HIGH', self.supervisor)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Prasa', response.content.decode())
        self.assertFalse(Breakdown.objects.filter(machine=self.line_machine).exists())

    def test_high_in_other_department_allowed(self):
        self.report(self.machine, priority='HIGH', user=self.supervisor)
        self.assertEqual(self.report(self.other_machine, priority='HIGH', user=self.supervisor).priority, 'HIGH')

    def test_high_allowed_again_after_previous_ended(self):
        first = self.report(self.machine, priority='HIGH', user=self.supervisor)
        self.end(first)
        self.assertEqual(self.report(self.line_machine, priority='HIGH', user=self.supervisor).priority, 'HIGH')

    def test_window_gives_mid_when_department_busy(self):
        self.report(self.machine, priority='HIGH', user=self.supervisor)
        self.window(machine=self.line_machine)
        self.assertEqual(self.report(self.line_machine).priority, 'MID')

    def test_set_high_blocked_when_department_busy(self):
        Breakdown.objects.create(machine=self.machine, priority='HIGH')
        other = Breakdown.objects.create(machine=self.line_machine)
        self.client.force_authenticate(self.supervisor)
        response = self.client.post(f'/api/ur/breakdowns/{other.id}/set-high-priority/', {}, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        other.refresh_from_db()
        self.assertEqual(other.priority, 'NONE')

    def test_window_raising_gives_high_to_oldest_only(self):
        older = Breakdown.objects.create(machine=self.machine)
        newer = Breakdown.objects.create(machine=self.line_machine)
        self.client.force_authenticate(self.supervisor)
        response = self.client.post(URL, {
            'line': self.line.id, 'priority': 'HIGH',
            'start_at': (self.now - timedelta(hours=1)).isoformat(),
            'end_at': (self.now + timedelta(hours=1)).isoformat(),
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.content)
        self.assertEqual(response.json()['raised_breakdowns'], 2)
        older.refresh_from_db()
        newer.refresh_from_db()
        self.assertEqual((older.priority, newer.priority), ('HIGH', 'MID'))

    def window_payload(self, machine, start_h, end_h, priority='HIGH'):
        return {'machine': machine.id, 'priority': priority,
                'start_at': (self.now + timedelta(hours=start_h)).isoformat(),
                'end_at': (self.now + timedelta(hours=end_h)).isoformat()}

    def test_overlapping_high_windows_in_department_blocked(self):
        self.window(start_at=self.now, end_at=self.now + timedelta(hours=4))
        self.client.force_authenticate(self.supervisor)
        response = self.client.post(URL, self.window_payload(self.line_machine, 2, 6), format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('Prasa', response.content.decode())

    def test_non_overlapping_or_mid_windows_allowed(self):
        self.window(start_at=self.now, end_at=self.now + timedelta(hours=4))
        self.client.force_authenticate(self.supervisor)
        later = self.client.post(URL, self.window_payload(self.line_machine, 4, 8), format='json')
        self.assertEqual(later.status_code, status.HTTP_201_CREATED, later.content)
        mid = self.client.post(URL, self.window_payload(self.line_machine, 1, 3, priority='MID'), format='json')
        self.assertEqual(mid.status_code, status.HTTP_201_CREATED, mid.content)

    def test_line_window_conflicts_with_machine_window_in_department(self):
        self.window(start_at=self.now, end_at=self.now + timedelta(hours=4))
        self.client.force_authenticate(self.supervisor)
        response = self.client.post(URL, {
            'line': self.line.id, 'priority': 'HIGH',
            'start_at': (self.now + timedelta(hours=1)).isoformat(),
            'end_at': (self.now + timedelta(hours=2)).isoformat(),
        }, format='json')
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_editing_window_does_not_conflict_with_itself(self):
        w = self.window(start_at=self.now, end_at=self.now + timedelta(hours=4))
        self.client.force_authenticate(self.supervisor)
        response = self.client.put(f'{URL}{w.id}/', self.window_payload(self.machine, 0, 6), format='json')
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.content)


class WindowSourceTests(PriorityWindowBase):
    """Kto ustawił okno: produkcja – wszystkie warsztaty, kierownik warsztatu – tylko jego warsztat."""

    def setUp(self):
        super().setUp()
        self.other_manager = self._user('kierownik_b', 'ur_owner')
        self.other_workshop.owner = self.other_manager
        self.other_workshop.save()
        # Maszyna warsztatu B na tej samej linii co Tokarka warsztatu A
        self.other_line_machine = Machine.objects.create(name='Wiertarka', workshop=self.other_workshop, line=self.line)

    def line_payload(self, **extra):
        data = {'line': self.line.id, 'priority': 'MID',
                'start_at': (self.now - timedelta(hours=1)).isoformat(),
                'end_at': (self.now + timedelta(hours=1)).isoformat()}
        data.update(extra)
        return data

    def visible_ids(self, user):
        self.client.force_authenticate(user)
        return {w['id'] for w in self.client.get(URL).json()}

    def test_workshop_manager_line_window_scoped_to_own_workshop(self):
        self.client.force_authenticate(self.manager)
        res = self.client.post(URL, self.line_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.content)
        self.assertEqual(res.json()['source'], 'workshop')
        self.assertEqual(res.json()['workshop_detail']['name'], 'Hala A')

        self.assertIn(res.json()['id'], self.visible_ids(self.manager))
        self.assertNotIn(res.json()['id'], self.visible_ids(self.other_manager))

        self.assertEqual(self.report(self.workshop_machine).priority, 'MID')
        self.assertEqual(self.report(self.other_line_machine).priority, 'NONE')

    def test_production_line_window_applies_to_all_workshops(self):
        window = self.window(machine=None, line=self.line, priority='MID', created_by=self.supervisor)
        self.assertIn(window.id, self.visible_ids(self.manager))
        self.assertIn(window.id, self.visible_ids(self.other_manager))
        self.assertEqual(self.report(self.workshop_machine).priority, 'MID')
        self.assertEqual(self.report(self.other_line_machine).priority, 'MID')

    def test_supervisor_creates_production_window(self):
        self.client.force_authenticate(self.supervisor)
        res = self.client.post(URL, self.line_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.content)
        self.assertEqual(res.json()['source'], 'production')
        self.assertIsNone(MachinePriorityWindow.objects.get(id=res.json()['id']).workshop)

    def test_workshop_window_raises_only_own_open_breakdowns(self):
        own = self.report(self.workshop_machine)
        foreign = self.report(self.other_line_machine)
        self.client.force_authenticate(self.manager)
        res = self.client.post(URL, self.line_payload(), format='json')
        self.assertEqual(res.json()['raised_breakdowns'], 1)
        own.refresh_from_db()
        foreign.refresh_from_db()
        self.assertEqual((own.priority, foreign.priority), ('MID', 'NONE'))

    def test_manager_with_two_workshops_on_line_must_choose(self):
        WorkshopParticipant.objects.create(user=self.manager, workshop=self.other_workshop)
        self.client.force_authenticate(self.manager)
        res = self.client.post(URL, self.line_payload(), format='json')
        self.assertEqual(res.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn('workshop', res.json())
        res = self.client.post(URL, self.line_payload(workshop=self.other_workshop.id), format='json')
        self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.content)
        self.assertEqual(res.json()['workshop'], self.other_workshop.id)

    def test_edit_keeps_window_source(self):
        window = self.window(machine=None, line=self.line, priority='MID', workshop=self.workshop,
                             created_by=self.manager)
        self.client.force_authenticate(self.manager)
        res = self.client.patch(f'{URL}{window.id}/', {'reason': 'audyt'}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.content)
        window.refresh_from_db()
        self.assertEqual(window.workshop, self.workshop)


class ProductionManagerPriorityTests(PriorityWindowBase):
    """Zmianowy: priorytety maszyn/linii, przycisk „Nadaj priorytet” i wybór przy zgłaszaniu."""

    def setUp(self):
        super().setUp()
        self.prod_manager = self._user('kierownik_prod', 'ur_production')
        self.prod_manager.groups.add(Group.objects.get_or_create(name='ur_production_manager')[0])
        CurrentDepartment.objects.create(user=self.prod_manager, department=self.dept)

    def test_sets_priority_when_reporting(self):
        self.assertEqual(self.report(self.machine, priority='HIGH', user=self.prod_manager).priority, 'HIGH')

    def test_sets_high_priority_with_button(self):
        bd = Breakdown.objects.create(machine=self.machine, priority='MID')
        self.client.force_authenticate(self.prod_manager)
        res = self.client.post(f'/api/ur/breakdowns/{bd.id}/set-high-priority/', {}, format='json')
        self.assertEqual(res.status_code, status.HTTP_200_OK, res.content)
        bd.refresh_from_db()
        self.assertEqual(bd.priority, 'HIGH')

    def test_sets_machine_and_line_windows_for_all_workshops(self):
        self.client.force_authenticate(self.prod_manager)
        for target in ({'machine': self.machine.id}, {'line': self.line.id}):
            res = self.client.post(URL, {**target, 'priority': 'MID',
                                         'start_at': (self.now - timedelta(hours=1)).isoformat(),
                                         'end_at': (self.now + timedelta(hours=1)).isoformat()}, format='json')
            self.assertEqual(res.status_code, status.HTTP_201_CREATED, res.content)
            self.assertEqual(res.json()['source'], 'production')
