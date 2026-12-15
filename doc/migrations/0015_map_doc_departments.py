"""
Krok 2/3: departamenty DOC → wspólne departamenty. Bazą są departamenty UR (działająca aplikacja):
ta sama nazwa (bez wielkości liter i spacji na końcach) = ten sam departament; brakujący powstaje jako nowy.
Różne nazwy tego samego działu łączy później komenda `manage.py merge_departments`.
"""
from django.db import migrations


def map_departments(apps, schema_editor):
    DocDepartment = apps.get_model('doc', 'Department')
    Department = apps.get_model('common', 'Department')
    Document = apps.get_model('doc', 'Document')

    by_name = {department.name.strip().casefold(): department for department in Department.objects.all()}
    for doc_department in DocDepartment.objects.order_by('id'):
        name = doc_department.name.strip()
        department = by_name.get(name.casefold())
        if department is None:
            department = Department.objects.create(name=name, is_active=doc_department.is_active)
            by_name[name.casefold()] = department
        Document.objects.filter(department_id=doc_department.id).update(common_department=department)


class Migration(migrations.Migration):

    dependencies = [
        ('doc', '0014_document_common_department'),
    ]

    operations = [
        migrations.RunPython(map_departments, migrations.RunPython.noop),
    ]
