"""Edición auditada de egresos independientes y visibilidad de sucursales."""

from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import (
    Caja,
    CierreCaja,
    Departamento,
    EgresoGeneral,
    EstadoSesionChoices,
    ModificacionEgresoGeneral,
    Sucursal,
)
from .permissions import (
    puede_acceder_todas_sucursales,
    sucursales_visibles,
    tiene_facultades_admin,
    ver_todas_sucursales,
)


def _crear_usuario(username, rol, sucursal=None):
    usuario = get_user_model().objects.create_user(
        username=username, password="clave123"
    )
    perfil = usuario.perfilusuario
    perfil.rol = rol
    perfil.sucursal = sucursal
    perfil.save()
    return usuario


class EdicionEgresoGeneralTests(TestCase):
    """Solo admin/soporte o el creador pueden modificar, siempre con motivo."""

    def setUp(self):
        self.sucursal_a = Sucursal.objects.create(nombre="Sucursal A")
        self.sucursal_b = Sucursal.objects.create(nombre="Sucursal B")

        self.departamento_a = Departamento.objects.create(
            sucursal=self.sucursal_a, nombre="Depto A", slug="depto-a"
        )
        self.departamento_b = Departamento.objects.create(
            sucursal=self.sucursal_b, nombre="Depto B", slug="depto-b"
        )
        self.caja_a = Caja.objects.create(
            sucursal=self.sucursal_a,
            departamento=self.departamento_a,
            nombre="Caja A",
            numero=1,
        )
        self.caja_b = Caja.objects.create(
            sucursal=self.sucursal_b,
            departamento=self.departamento_b,
            nombre="Caja B",
            numero=1,
        )

        self.dueno = _crear_usuario("dueno_egreso", "cuadre_caja", self.sucursal_a)
        self.companero = _crear_usuario(
            "companero_egreso", "cuadre_caja", self.sucursal_a
        )
        self.admin = _crear_usuario("admin_egreso", "admin")

        self.egreso = EgresoGeneral.objects.create(
            sucursal=self.sucursal_a,
            usuario=self.dueno,
            tipo="EGRESO",
            motivo="Motivo original",
            monto=Decimal("10.00"),
            moneda="BS",
        )
        self.egreso_b = EgresoGeneral.objects.create(
            sucursal=self.sucursal_b,
            usuario=self.dueno,
            tipo="EGRESO",
            motivo="Motivo sucursal B",
            monto=Decimal("20.00"),
            moneda="BS",
        )

    def _datos_edicion(self, **cambios):
        datos = {
            "sucursal": str(self.egreso.sucursal_id),
            "tipo": self.egreso.tipo,
            "cedula": self.egreso.cedula,
            "telefono": self.egreso.telefono,
            "banco": self.egreso.banco,
            "moneda": self.egreso.moneda,
            "monto": "25.00",
            "tasa_dia": "",
            "referencia": "",
            "motivo": "Motivo corregido",
            "motivo_modificacion": "Se corrigió el monto declarado",
        }
        datos.update(cambios)
        return datos

    def test_admin_puede_editar_y_registra_el_motivo(self):
        self.client.force_login(self.admin)

        respuesta = self.client.get(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso.id])
        )
        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Motivo de la modificación")

        respuesta = self.client.post(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso.id]),
            self._datos_edicion(),
        )
        self.assertRedirects(respuesta, reverse("cuadre_caja:egresos"))

        self.egreso.refresh_from_db()
        self.assertEqual(self.egreso.monto, Decimal("25.00"))
        self.assertEqual(self.egreso.motivo, "Motivo corregido")

        modificacion = ModificacionEgresoGeneral.objects.get(egreso=self.egreso)
        self.assertEqual(modificacion.usuario, self.admin)
        self.assertEqual(modificacion.motivo, "Se corrigió el monto declarado")
        self.assertIn("Monto", modificacion.detalle)
        self.assertIn("25.00", modificacion.detalle)

    def test_dueno_puede_editar_su_propio_egreso(self):
        self.client.force_login(self.dueno)

        respuesta = self.client.post(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso.id]),
            self._datos_edicion(),
        )
        self.assertRedirects(respuesta, reverse("cuadre_caja:egresos"))
        self.egreso.refresh_from_db()
        self.assertEqual(self.egreso.monto, Decimal("25.00"))
        self.assertTrue(
            ModificacionEgresoGeneral.objects.filter(
                egreso=self.egreso, usuario=self.dueno
            ).exists()
        )

    def test_otro_usuario_no_puede_editar_el_egreso(self):
        self.client.force_login(self.companero)

        respuesta = self.client.get(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso.id])
        )
        self.assertRedirects(respuesta, reverse("cuadre_caja:egresos"))

        respuesta = self.client.post(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso.id]),
            self._datos_edicion(),
        )
        self.assertRedirects(respuesta, reverse("cuadre_caja:egresos"))

        self.egreso.refresh_from_db()
        self.assertEqual(self.egreso.monto, Decimal("10.00"))
        self.assertFalse(
            ModificacionEgresoGeneral.objects.filter(egreso=self.egreso).exists()
        )

    def test_supervisor_no_edita_egresos_de_otros(self):
        supervisor = _crear_usuario(
            "supervisor_egreso", "supervisor_cuadre_caja", self.sucursal_a
        )
        self.client.force_login(supervisor)

        respuesta = self.client.get(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso.id])
        )

        self.assertRedirects(respuesta, reverse("cuadre_caja:egresos"))
        self.egreso.refresh_from_db()
        self.assertEqual(self.egreso.monto, Decimal("10.00"))

    def test_supervisor_en_todas_las_sucursales_edita_como_admin(self):
        supervisor = _crear_usuario(
            "supervisor_todas", "supervisor_cuadre_caja", sucursal=None
        )
        self.assertTrue(ver_todas_sucursales(supervisor))
        self.assertTrue(tiene_facultades_admin(supervisor))

        self.client.force_login(supervisor)

        listado = self.client.get(reverse("cuadre_caja:egresos"))
        self.assertContains(listado, "Motivo original")
        self.assertContains(listado, "Motivo sucursal B")

        respuesta = self.client.get(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso_b.id])
        )
        self.assertEqual(respuesta.status_code, 200)

        datos = {
            "sucursal": str(self.egreso_b.sucursal_id),
            "tipo": self.egreso_b.tipo,
            "cedula": self.egreso_b.cedula,
            "telefono": self.egreso_b.telefono,
            "banco": self.egreso_b.banco,
            "moneda": self.egreso_b.moneda,
            "monto": "30.00",
            "tasa_dia": "",
            "referencia": "",
            "motivo": "Motivo corregido B",
            "motivo_modificacion": "Ajuste como admin",
        }
        respuesta = self.client.post(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso_b.id]),
            datos,
        )
        self.assertRedirects(respuesta, reverse("cuadre_caja:egresos"))

        self.egreso_b.refresh_from_db()
        self.assertEqual(self.egreso_b.monto, Decimal("30.00"))
        self.assertTrue(
            ModificacionEgresoGeneral.objects.filter(
                egreso=self.egreso_b, usuario=supervisor
            ).exists()
        )

    def test_el_motivo_de_la_modificacion_es_obligatorio(self):
        self.client.force_login(self.admin)

        respuesta = self.client.post(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso.id]),
            self._datos_edicion(motivo_modificacion=""),
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Este campo es obligatorio")
        self.egreso.refresh_from_db()
        self.assertEqual(self.egreso.monto, Decimal("10.00"))
        self.assertFalse(
            ModificacionEgresoGeneral.objects.filter(egreso=self.egreso).exists()
        )

    def test_no_puede_editar_un_egreso_de_otra_sucursal(self):
        self.client.force_login(self.dueno)

        respuesta = self.client.get(
            reverse("cuadre_caja:egreso_editar", args=[self.egreso_b.id])
        )

        self.assertEqual(respuesta.status_code, 404)


class VisibilidadSucursalesTests(TestCase):
    """Admin/soporte y supervisores ven todas las sedes; el resto ve la suya."""

    def setUp(self):
        self.sucursal_a = Sucursal.objects.create(nombre="Sucursal A")
        self.sucursal_b = Sucursal.objects.create(nombre="Sucursal B")

        for sucursal, sufijo in (
            (self.sucursal_a, "a"),
            (self.sucursal_b, "b"),
        ):
            departamento = Departamento.objects.create(
                sucursal=sucursal, nombre="Depto", slug=f"depto-{sufijo}"
            )
            caja = Caja.objects.create(
                sucursal=sucursal,
                departamento=departamento,
                nombre=f"Caja {sufijo.upper()}",
                numero=1,
            )
            CierreCaja.objects.create(
                caja=caja,
                fecha=timezone.localdate(),
                turno="AM",
                nombre_cajera=f"Cajera {sufijo.upper()}",
                estado=EstadoSesionChoices.CERRADA,
                total_bs=Decimal("10.00"),
            )

    def test_historial_abonos_solo_ve_su_sucursal(self):
        usuario = _crear_usuario(
            "historial_sucursal_a", "historial_abonos", self.sucursal_a
        )

        self.assertFalse(ver_todas_sucursales(usuario))
        self.assertEqual(
            list(sucursales_visibles(usuario).values_list("id", flat=True)),
            [self.sucursal_a.id],
        )

        self.client.force_login(usuario)
        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Caja A")
        self.assertNotContains(respuesta, "Caja B")

    def test_usuario_sin_sucursal_no_ve_ninguna_sede(self):
        usuario = _crear_usuario("sin_sucursal", "historial_abonos")

        self.assertFalse(ver_todas_sucursales(usuario))
        self.assertFalse(sucursales_visibles(usuario).exists())

        self.client.force_login(usuario)
        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertNotContains(respuesta, "Caja A")
        self.assertNotContains(respuesta, "Caja B")

    def test_admin_ve_todas_las_sedes(self):
        admin = _crear_usuario("admin_sedes", "admin")

        self.assertTrue(ver_todas_sucursales(admin))
        ids_visibles = set(sucursales_visibles(admin).values_list("id", flat=True))
        self.assertTrue({self.sucursal_a.id, self.sucursal_b.id} <= ids_visibles)

    def test_supervisores_pueden_elegir_cualquier_sede(self):
        for rol in ("supervisor_caja", "supervisor_cuadre_caja"):
            with self.subTest(rol=rol):
                supervisor = _crear_usuario(
                    f"{rol}_sedes", rol, self.sucursal_a
                )

                self.assertTrue(puede_acceder_todas_sucursales(supervisor))
                self.assertFalse(ver_todas_sucursales(supervisor))
                self.assertFalse(tiene_facultades_admin(supervisor))
                self.assertEqual(
                    list(
                        sucursales_visibles(supervisor).values_list(
                            "id", flat=True
                        )
                    ),
                    [self.sucursal_a.id],
                )

                self.client.force_login(supervisor)
                respuesta = self.client.post(
                    reverse("cuadre_caja:seleccionar_sucursal"),
                    {"accion": "seleccionar", "sucursal": self.sucursal_b.id},
                )
                self.assertRedirects(
                    respuesta, reverse("cuadre_caja:index")
                )

                historial = self.client.get(reverse("cuadre_caja:historial"))
                self.assertEqual(historial.status_code, 200)
                self.assertContains(historial, "Caja B")
                self.assertNotContains(historial, "Caja A")

