from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('doc', '0012_document_legacy_path_db_default'),
    ]

    operations = [
        migrations.AddField(
            model_name='documentversion',
            name='approvals_stamped_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
