from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('cliente', '0020_rutasemanalcliente'),
    ]

    operations = [
        migrations.AddField(
            model_name='cliente',
            name='new_client_reviewed',
            field=models.BooleanField(
                db_index=True,
                default=False,
                editable=False,
                help_text='Indica que el alta del cliente ya fue controlada.',
            ),
        ),
        migrations.AddField(
            model_name='cliente',
            name='new_client_reviewed_at',
            field=models.DateTimeField(blank=True, editable=False, null=True),
        ),
        migrations.AddField(
            model_name='cliente',
            name='new_client_reviewed_by',
            field=models.ForeignKey(
                blank=True,
                editable=False,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name='+',
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
