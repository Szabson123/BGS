"""Krok 3/3: instrukcja wskazuje już tylko na wspólny departament; słownik departamentów DOC znika."""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('common', '0001_initial'),
        ('doc', '0015_map_doc_departments'),
    ]

    operations = [
        migrations.RemoveField(
            model_name='document',
            name='department',
        ),
        migrations.DeleteModel(
            name='Department',
        ),
        migrations.RenameField(
            model_name='document',
            old_name='common_department',
            new_name='department',
        ),
        migrations.AlterField(
            model_name='document',
            name='department',
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='documents',
                                    to='common.department'),
        ),
    ]
