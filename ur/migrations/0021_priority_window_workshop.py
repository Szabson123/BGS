import django.db.models.deletion
from django.db import migrations, models
from django.db.models import Q


def assign_workshops(apps, schema_editor):
    """Istniejące okna kierowników warsztatu (bez roli mistrza produkcji) przypisujemy do ich warsztatu."""
    Window = apps.get_model('ur', 'MachinePriorityWindow')
    Workshop = apps.get_model('ur', 'Workshop')
    Machine = apps.get_model('ur', 'Machine')
    for window in Window.objects.filter(created_by__isnull=False).select_related('created_by', 'machine'):
        user = window.created_by
        groups = set(user.groups.values_list('name', flat=True))
        if user.is_superuser or 'ur_production_supervisor' in groups or 'ur_owner' not in groups:
            continue
        user_workshops = Workshop.objects.filter(Q(owner=user) | Q(workshopparticipant__user=user)).distinct()
        if window.machine_id:
            workshop_id = window.machine.workshop_id
        else:
            ids = list(user_workshops.filter(
                id__in=Machine.objects.filter(line_id=window.line_id).values('workshop_id')
            ).values_list('id', flat=True))
            workshop_id = ids[0] if len(ids) == 1 else None
        if workshop_id:
            window.workshop_id = workshop_id
            window.save(update_fields=['workshop'])


class Migration(migrations.Migration):

    dependencies = [
        ('ur', '0020_notifier_retro_bubble'),
    ]

    operations = [
        migrations.AddField(
            model_name='machineprioritywindow',
            name='workshop',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE,
                                    related_name='priority_windows', to='ur.workshop'),
        ),
        migrations.RunPython(assign_workshops, migrations.RunPython.noop),
    ]
