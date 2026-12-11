from django.utils import timezone
from rest_framework import serializers

from .models import Breakdown, Machine, MachineLineName, MachinePriorityWindow, Workshop
from .priority_windows import (conflicting_high_window, describe_window, lines_in_scope, machines_in_scope,
                               sets_global_windows, user_workshops)
from .serializers import MachineSerializer, MachineLineNameSerializer, UserSerializer


class MachinePriorityWindowSerializer(serializers.ModelSerializer):
    machine = serializers.PrimaryKeyRelatedField(queryset=Machine.objects.all(), required=False, allow_null=True)
    line = serializers.PrimaryKeyRelatedField(queryset=MachineLineName.objects.all(), required=False, allow_null=True)
    priority = serializers.ChoiceField(choices=[
        (Breakdown.Priority.MID, Breakdown.Priority.MID.label),
        (Breakdown.Priority.HIGH, Breakdown.Priority.HIGH.label),
    ])
    machine_detail = MachineSerializer(source='machine', read_only=True)
    line_detail = MachineLineNameSerializer(source='line', read_only=True)
    created_by = UserSerializer(read_only=True)
    state = serializers.SerializerMethodField()
    # Kierownik warsztatu z kilkoma warsztatami na linii wskazuje, dla którego ustawia okno
    workshop = serializers.PrimaryKeyRelatedField(queryset=Workshop.objects.all(), required=False, allow_null=True)
    workshop_detail = serializers.SerializerMethodField()
    # Kto zgłosił: 'production' – mistrz produkcji (wszystkie warsztaty), 'workshop' – kierownik warsztatu
    source = serializers.SerializerMethodField()

    class Meta:
        model = MachinePriorityWindow
        fields = ['id', 'machine', 'line', 'machine_detail', 'line_detail', 'priority', 'start_at', 'end_at',
                  'reason', 'created_by', 'created_at', 'state', 'workshop', 'workshop_detail', 'source']
        read_only_fields = ['created_at']

    def get_state(self, obj):
        now = timezone.now()
        if obj.start_at > now:
            return 'upcoming'
        if obj.end_at < now:
            return 'ended'
        return 'active'

    def get_workshop_detail(self, obj):
        return {'id': obj.workshop.id, 'name': obj.workshop.name} if obj.workshop_id else None

    def get_source(self, obj):
        return 'workshop' if obj.workshop_id else 'production'

    def _resolve_workshop(self, user, machine, line, requested):
        """Warsztat okna: None = okno produkcji (wszystkie warsztaty)."""
        if self.instance is not None:
            # Edycja nie zmienia, kto ustawił okno: okno produkcji zostaje okno produkcji
            if self.instance.workshop_id is None:
                return None
            allowed = Workshop.objects.filter(id=self.instance.workshop_id)
        elif sets_global_windows(user):
            return None
        else:
            allowed = user_workshops(user)

        if machine:
            if machine.workshop_id and allowed.filter(id=machine.workshop_id).exists():
                return machine.workshop
            raise serializers.ValidationError({'machine': "Ta maszyna nie należy do Twojego warsztatu."})

        candidates = allowed.filter(machines__line=line).distinct()
        if requested is not None:
            if candidates.filter(id=requested.id).exists():
                return requested
            raise serializers.ValidationError({'workshop': "Ten warsztat nie ma maszyn na wybranej linii."})
        if self.instance is not None and candidates.filter(id=self.instance.workshop_id).exists():
            return self.instance.workshop
        count = candidates.count()
        if count == 1:
            return candidates.first()
        if count == 0:
            raise serializers.ValidationError({'line': "Twój warsztat nie ma maszyn na tej linii."})
        raise serializers.ValidationError({'workshop': "Wybierz warsztat, dla którego ustawiasz priorytet linii."})

    def validate(self, attrs):
        machine = attrs.get('machine', getattr(self.instance, 'machine', None))
        line = attrs.get('line', getattr(self.instance, 'line', None))
        # Zmiana zakresu w edycji: wybranie maszyny czyści linię i odwrotnie
        if 'machine' in attrs and attrs['machine'] is not None:
            line = None
            attrs['line'] = None
        elif 'line' in attrs and attrs['line'] is not None:
            machine = None
            attrs['machine'] = None

        if bool(machine) == bool(line):
            raise serializers.ValidationError("Wybierz maszynę albo linię.")

        start_at = attrs.get('start_at', getattr(self.instance, 'start_at', None))
        end_at = attrs.get('end_at', getattr(self.instance, 'end_at', None))
        if start_at and end_at and end_at <= start_at:
            raise serializers.ValidationError({'end_at': "Koniec musi być później niż początek."})

        user = self.context['request'].user
        if machine and not machines_in_scope(user).filter(id=machine.id).exists():
            raise serializers.ValidationError({'machine': "Nie możesz ustawić priorytetu tej maszyny (spoza Twoich departamentów/warsztatów)."})
        if line and not lines_in_scope(user).filter(id=line.id).exists():
            raise serializers.ValidationError({'line': "Nie możesz ustawić priorytetu tej linii (spoza Twoich departamentów/warsztatów)."})

        workshop = self._resolve_workshop(user, machine, line, attrs.get('workshop'))
        attrs['workshop'] = workshop

        # W jednym departamencie naraz może obowiązywać tylko jedno okno z wysokim priorytetem
        priority = attrs.get('priority', getattr(self.instance, 'priority', None))
        if priority == Breakdown.Priority.HIGH and start_at and end_at:
            conflict = conflicting_high_window(machine, line, start_at, end_at,
                                               exclude_id=getattr(self.instance, 'id', None), workshop=workshop)
            if conflict:
                raise serializers.ValidationError(
                    f"W tym departamencie w tym czasie obowiązuje już wysoki priorytet: {describe_window(conflict)}."
                )
        return attrs
