"""Krok 1/3: instrukcja dostaje pole na wspólny departament (common.Department), na razie puste."""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('common', '0001_initial'),
        # Departamenty UR muszą już być we wspólnym modelu – DOC dopasowuje się do nich
        ('ur', '0025_use_common_department'),
        ('doc', '0013_documentversion_approvals_stamped_at'),
    ]

    operations = [
        migrations.AddField(
            model_name='document',
            name='common_department',
            field=models.ForeignKey(null=True, blank=True, on_delete=django.db.models.deletion.PROTECT,
                                    related_name='+', to='common.department'),
        ),
    ]
