# Generated for configurable recent client registration period.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('configuracion', '0014_configuraciongeneral_informe_diario_incluir_formas_pago'),
    ]

    operations = [
        migrations.AddField(
            model_name='configuraciongeneral',
            name='clientes_nuevos_meses',
            field=models.PositiveIntegerField(
                default=2,
                help_text='Cantidad de meses hacia atrás para listar clientes dados de alta recientemente. Default: 2.',
            ),
        ),
    ]
