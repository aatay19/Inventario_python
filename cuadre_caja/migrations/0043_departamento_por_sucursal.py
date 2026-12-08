from django.db import migrations, models
import django.db.models.deletion


def backfill_sucursal_departamentos(apps, schema_editor):
    """Asigna cada departamento existente a su sucursal.

    Si un departamento tenía cajas en varias sucursales, se conserva en la
    primera y se crea una copia para cada sucursal restante, reasignando sus
    cajas. Así cada sucursal queda con sus propios departamentos.
    """
    Departamento = apps.get_model("cuadre_caja", "Departamento")
    Caja = apps.get_model("cuadre_caja", "Caja")
    Sucursal = apps.get_model("cuadre_caja", "Sucursal")

    principal = Sucursal.objects.order_by("id").first()
    if principal is None:
        principal = Sucursal.objects.create(
            nombre="Principal", orden=0, activo=True
        )

    for departamento in Departamento.objects.all().order_by("id"):
        sucursales = list(
            Caja.objects.filter(departamento_id=departamento.id)
            .values_list("sucursal_id", flat=True)
            .distinct()
            .order_by("sucursal_id")
        )
        if not sucursales:
            departamento.sucursal_id = principal.id
            departamento.save(update_fields=["sucursal"])
            continue

        departamento.sucursal_id = sucursales[0]
        departamento.save(update_fields=["sucursal"])

        for sucursal_id in sucursales[1:]:
            slug = departamento.slug
            sufijo = 1
            while Departamento.objects.filter(
                sucursal_id=sucursal_id, slug=slug
            ).exists():
                sufijo += 1
                slug = f"{departamento.slug}-{sufijo}"
            copia = Departamento.objects.create(
                sucursal_id=sucursal_id,
                nombre=departamento.nombre,
                slug=slug,
                orden=departamento.orden,
                activo=departamento.activo,
            )
            Caja.objects.filter(
                departamento_id=departamento.id, sucursal_id=sucursal_id
            ).update(departamento_id=copia.id)


class Migration(migrations.Migration):

    dependencies = [
        ("cuadre_caja", "0042_alter_caja_options"),
    ]

    operations = [
        migrations.AddField(
            model_name="departamento",
            name="sucursal",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="departamentos",
                to="cuadre_caja.sucursal",
                verbose_name="Sucursal",
            ),
        ),
        migrations.AlterField(
            model_name="departamento",
            name="nombre",
            field=models.CharField(max_length=60, verbose_name="Nombre"),
        ),
        migrations.AlterField(
            model_name="departamento",
            name="slug",
            field=models.SlugField(max_length=60, verbose_name="Identificador"),
        ),
        migrations.RunPython(
            backfill_sucursal_departamentos,
            migrations.RunPython.noop,
        ),
        migrations.AlterField(
            model_name="departamento",
            name="sucursal",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="departamentos",
                to="cuadre_caja.sucursal",
                verbose_name="Sucursal",
            ),
        ),
        migrations.AlterModelOptions(
            name="departamento",
            options={
                "ordering": ["sucursal__orden", "orden", "nombre"],
                "verbose_name": "Departamento",
                "verbose_name_plural": "Departamentos",
            },
        ),
        migrations.AddConstraint(
            model_name="departamento",
            constraint=models.UniqueConstraint(
                fields=("sucursal", "nombre"),
                name="unique_departamento_nombre_por_sucursal",
            ),
        ),
        migrations.AddConstraint(
            model_name="departamento",
            constraint=models.UniqueConstraint(
                fields=("sucursal", "slug"),
                name="unique_departamento_slug_por_sucursal",
            ),
        ),
    ]
