# Elimina los borradores: CierreCaja es ahora la única fuente de verdad.

from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ("cuadre_caja", "0033_sesion_caja_estado_y_trazabilidad"),
    ]

    operations = [
        migrations.DeleteModel(name="BorradorTransaccion"),
        migrations.DeleteModel(name="BorradorCierre"),
    ]
