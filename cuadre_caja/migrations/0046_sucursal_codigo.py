from django.db import migrations, models


def rellenar_codigos(apps, schema_editor):
    """Asigna a cada sede existente el código que antes se derivaba de su pk."""
    Sucursal = apps.get_model("cuadre_caja", "Sucursal")
    for sucursal in Sucursal.objects.order_by("pk"):
        Sucursal.objects.filter(pk=sucursal.pk).update(
            codigo=f"S{sucursal.pk:02d}"
        )


class Migration(migrations.Migration):

    dependencies = [
        ("cuadre_caja", "0045_modificacionegresogeneral"),
    ]

    operations = [
        migrations.AddField(
            model_name="sucursal",
            name="codigo",
            field=models.CharField(
                blank=True,
                default="",
                help_text=(
                    "Identificador corto y estable por sede (por ejemplo S01)."
                ),
                max_length=10,
                verbose_name="Código",
            ),
            preserve_default=False,
        ),
        migrations.RunPython(rellenar_codigos, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="sucursal",
            name="codigo",
            field=models.CharField(
                blank=True,
                help_text=(
                    "Identificador corto y estable por sede (por ejemplo S01)."
                ),
                max_length=10,
                unique=True,
                verbose_name="Código",
            ),
        ),
    ]
