"""Maszyny i przypisania osób wskazują na wspólny departament (te same ID – patrz 0024); stary model znika."""
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('common', '0001_initial'),
        ('ur', '0024_copy_departments_to_common'),
    ]

    operations = [
        migrations.AlterField(
            model_name='currentdepartment',
            name='department',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='currentdepartments',
                                    to='common.department'),
        ),
        migrations.AlterField(
            model_name='machine',
            name='department',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                                    related_name='machines', to='common.department'),
        ),
        migrations.DeleteModel(
            name='Department',
        ),
    ]
