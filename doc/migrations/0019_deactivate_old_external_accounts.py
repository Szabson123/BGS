from django.db import migrations


def deactivate(apps, schema_editor):
    """
    Stare konta z rolą Outsourcing (sprzed firm zewnętrznych) – dezaktywowane i bez roli.
    Nie usuwamy ich: mogą mieć kroki w historii akceptacji. Usunąć można ręcznie w panelu Django.
    """
    Group = apps.get_model('auth', 'Group')
    group = Group.objects.filter(name='doc_external').first()
    if not group:
        return
    users = list(group.user_set.all())
    for user in users:
        user.is_active = False
        user.save(update_fields=['is_active'])
    group.user_set.remove(*users)


class Migration(migrations.Migration):
    dependencies = [
        ('doc', '0018_external_companies'),
        ('auth', '0012_alter_user_first_name_max_length'),
    ]

    operations = [
        migrations.RunPython(deactivate, migrations.RunPython.noop),
    ]
