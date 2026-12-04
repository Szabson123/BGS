from django.utils import timezone
from rest_framework import serializers

from .models import Breakdown, Machine, MachineLineName, MachinePriorityWindow
from .priority_windows import conflicting_high_window, describe_window, lines_in_scope, machines_in_scope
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

    class Meta:
        model = MachinePriorityWindow
        fields = ['id', 'machine', 'line', 'machine_detail', 'line_detail', 'priority', 'start_at', 'end_at',
                  'reason', 'created_by', 'created_at', 'state']
        read_only_fields = ['created_at']

    def get_state(self, obj):
        now = timezone.now()
        if obj.start_at > now:
            return 'upcoming'
        if obj.end_at < now:
            return 'ended'
        return 'active'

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

        # W jednym departamencie naraz może obowiązywać tylko jedno okno z wysokim priorytetem
        priority = attrs.get('priority', getattr(self.instance, 'priority', None))
        if priority == Breakdown.Priority.HIGH and start_at and end_at:
            conflict = conflicting_high_window(machine, line, start_at, end_at,
                                               exclude_id=getattr(self.instance, 'id', None))
            if conflict:
                raise serializers.ValidationError(
                    f"W tym departamencie w tym czasie obowiązuje już wysoki priorytet: {describe_window(conflict)}."
                )
        return attrs
