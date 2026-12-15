"""
Departamenty UR → wspólny common.Department z tymi samymi ID (przypisania osób i maszyn się nie zmieniają).
Dwa departamenty UR o tej samej nazwie zatrzymują migrację – trzeba je najpierw połączyć albo przemianować.
"""
from django.core.management.color import no_style
from django.db import migrations


def copy_departments(apps, schema_editor):
    URDepartment = apps.get_model('ur', 'Department')
    Department = apps.get_model('common', 'Department')

    departments = list(URDepartment.objects.order_by('id'))
    seen: dict[str, int] = {}
    duplicates = []
    for department in departments:
        key = department.name.strip().casefold()
        if key in seen:
            duplicates.append(f"'{department.name}' (ID {seen[key]} i {department.id})")
        seen.setdefault(key, department.id)
    if duplicates:
        raise RuntimeError(
            'Departamenty UR o tej samej nazwie – połącz je albo zmień nazwę przed migracją: ' + ', '.join(duplicates))

    Department.objects.bulk_create([
        Department(id=department.id, name=department.name.strip(), is_active=True)
        for department in departments
    ])
    # Daty z UR (auto_now_add przy bulk_create nadpisuje created_at)
    for department in departments:
        Department.objects.filter(pk=department.id).update(
            created_at=department.created_at, updated_at=department.updated_at)

    # Licznik ID po wstawieniu rekordów z jawnym ID – kolejny departament nie może dostać zajętego numeru
    with schema_editor.connection.cursor() as cursor:
        for sql in schema_editor.connection.ops.sequence_reset_sql(no_style(), [Department]):
            cursor.execute(sql)


class Migration(migrations.Migration):

    dependencies = [
        ('common', '0001_initial'),
        ('ur', '0023_breakdown_snapshot_action'),
    ]

    operations = [
        migrations.RunPython(copy_departments, migrations.RunPython.noop),
    ]
