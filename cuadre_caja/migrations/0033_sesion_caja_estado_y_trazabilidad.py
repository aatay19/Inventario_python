# Generated manually to introduce the open/closed session lifecycle.

import django.db.models.deletion
import django.utils.timezone
from django.conf import settings
from django.db import migrations, models


def marcar_cierres_historicos_cerrados(apps, schema_editor):
    """Los cierres existentes ya estaban registrados: quedan como CERRADA."""
    CierreCaja = apps.get_model("cuadre_caja", "CierreCaja")
    CierreCaja.objects.all().update(estado="CERRADA")


class Migration(migrations.Migration):

    dependencies = [
        ("cuadre_caja", "0032_add_ajuste_supervisora_append_only"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="cierrecaja",
            name="estado",
            field=models.CharField(
                choices=[("ABIERTA", "Abierta"), ("CERRADA", "Cerrada")],
                default="CERRADA",
                max_length=10,
                verbose_name="Estado",
            ),
        ),
        migrations.AddField(
            model_name="cierrecaja",
            name="revision",
            field=models.PositiveIntegerField(default=0, verbose_name="Revisión"),
        ),
        migrations.AddField(
            model_name="cierrecaja",
            name="cerrado_en",
            field=models.DateTimeField(
                blank=True, null=True, verbose_name="Cerrado en"
            ),
        ),
        migrations.AddField(
            model_name="cierrecaja",
            name="cerrado_por",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="cierres_cerrados",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Cerrado por",
            ),
        ),
        migrations.AddField(
            model_name="cierretransaccion",
            name="creado_por",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="transacciones_cierre_creadas",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Creado por",
            ),
        ),
        migrations.AddField(
            model_name="cierretransaccion",
            name="creado_en",
            field=models.DateTimeField(
                auto_now_add=True,
                default=django.utils.timezone.now,
                verbose_name="Creado en",
            ),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="egresocierre",
            name="creado_por",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="egresos_cierre_creados",
                to=settings.AUTH_USER_MODEL,
                verbose_name="Creado por",
            ),
        ),
        migrations.AddField(
            model_name="egresocierre",
            name="creado_en",
            field=models.DateTimeField(
                auto_now_add=True,
                default=django.utils.timezone.now,
                verbose_name="Creado en",
            ),
            preserve_default=False,
        ),
        migrations.RunPython(
            marcar_cierres_historicos_cerrados,
            migrations.RunPython.noop,
        ),
    ]
