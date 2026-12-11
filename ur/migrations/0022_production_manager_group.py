from django.db import migrations


def create_group(apps, schema_editor):
    apps.get_model('auth', 'Group').objects.get_or_create(name='ur_production_manager')


class Migration(migrations.Migration):
    """Rola zmianowego – nadaje ją supervisor produkcji na liście pracowników."""

    dependencies = [
        ('ur', '0021_priority_window_workshop'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]

    operations = [
        migrations.RunPython(create_group, migrations.RunPython.noop),
    ]
