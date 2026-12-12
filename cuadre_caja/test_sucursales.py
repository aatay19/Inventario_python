"""Aislamiento de datos por sucursal en el módulo de cuadre de caja."""

import json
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
    Sucursal,
)


class SucursalAislamientoTests(TestCase):
    """Un usuario solo puede ver y operar las cajas de su sucursal."""

    def setUp(self):
        self.sucursal_a = Sucursal.objects.create(nombre="Sucursal A")
        self.sucursal_b = Sucursal.objects.create(nombre="Sucursal B")

        self.departamento = Departamento.objects.create(
            sucursal=self.sucursal_a,
            nombre="Departamento compartido",
            slug="departamento-compartido",
        )
        self.departamento_b = Departamento.objects.create(
            sucursal=self.sucursal_b,
            nombre="Departamento compartido",
            slug="departamento-compartido",
        )
        self.caja_a = Caja.objects.create(
            sucursal=self.sucursal_a,
            departamento=self.departamento,
            nombre="Caja A",
            numero=1,
        )
        self.caja_b = Caja.objects.create(
            sucursal=self.sucursal_b,
            departamento=self.departamento_b,
            nombre="Caja B",
            numero=1,
        )

        self.usuario = get_user_model().objects.create_user(
            username="supervisor_sucursal_a", password="clave123"
        )
        perfil = self.usuario.perfilusuario
        perfil.rol = "supervisor_cuadre_caja"
        perfil.sucursal = self.sucursal_a
        perfil.save()

        self.cierre_b = CierreCaja.objects.create(
            caja=self.caja_b,
            fecha=timezone.localdate(),
            turno="AM",
            nombre_cajera="Cajera B",
            estado=EstadoSesionChoices.CERRADA,
            total_bs=Decimal("50.00"),
        )
        self.cierre_a = CierreCaja.objects.create(
            caja=self.caja_a,
            fecha=timezone.localdate(),
            turno="AM",
            nombre_cajera="Cajera A",
            estado=EstadoSesionChoices.CERRADA,
            total_bs=Decimal("80.00"),
        )

        self.client.force_login(self.usuario)

    def test_departamento_detalle_solo_muestra_cajas_de_su_sucursal(self):
        respuesta = self.client.get(
            reverse(
                "cuadre_caja:departamento_detalle",
                args=[self.departamento.sucursal_id, self.departamento.slug],
            )
        )

        self.assertEqual(respuesta.status_code, 200)
        cajas = [item["caja"].id for item in respuesta.context["cajas"]]
        self.assertEqual(cajas, [self.caja_a.id])
        self.assertNotContains(respuesta, "Caja B")

    def test_no_puede_abrir_caja_de_otra_sucursal(self):
        respuesta = self.client.get(
            reverse("cuadre_caja:cerrar_caja", args=[self.caja_b.id])
        )

        self.assertRedirects(respuesta, reverse("cuadre_caja:index"))

    def test_sesion_guardar_rechaza_caja_de_otra_sucursal(self):
        respuesta = self.client.post(
            reverse("cuadre_caja:sesion_guardar", args=[self.caja_b.id, "AM"]),
            data=json.dumps({}),
            content_type="application/json",
        )

        self.assertEqual(respuesta.status_code, 403)
        self.assertFalse(respuesta.json()["ok"])

    def test_sesion_estado_rechaza_caja_de_otra_sucursal(self):
        respuesta = self.client.get(
            reverse("cuadre_caja:sesion_estado", args=[self.caja_b.id, "AM"])
        )

        self.assertEqual(respuesta.status_code, 403)
        self.assertFalse(respuesta.json()["ok"])

    def test_cierre_detalle_de_otra_sucursal_da_404(self):
        respuesta = self.client.get(
            reverse("cuadre_caja:cierre_detalle", args=[self.cierre_b.id])
        )

        self.assertEqual(respuesta.status_code, 404)

    def test_historial_no_incluye_otra_sucursal(self):
        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Caja A")
        self.assertNotContains(respuesta, "Caja B")

    def test_historial_oculta_totales_generales_al_supervisor(self):
        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.context["ocultar_totales_generales"])
        self.assertContains(respuesta, "Caja A")
        self.assertContains(respuesta, "Resumen del día")
        self.assertContains(respuesta, "80,00")
        self.assertNotContains(respuesta, "Total en bolívares")
        self.assertNotContains(respuesta, "Total en dólares")
        self.assertNotContains(respuesta, "Total del día")

    def test_historial_muestra_totales_generales_al_admin(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_totales_historial", password="clave123"
        )
        self.client.force_login(admin)

        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(respuesta.context["ocultar_totales_generales"])
        self.assertContains(respuesta, "Total en bolívares")
        self.assertContains(respuesta, "Total en dólares")
        self.assertContains(respuesta, "Total del día")

    def test_historial_oculta_revision_banco_al_supervisor(self):
        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertFalse(respuesta.context["puede_revisar_banco"])
        self.assertNotContains(respuesta, "data-cierre-id")

    def test_historial_muestra_revision_banco_al_admin(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_revision_historial", password="clave123"
        )
        self.client.force_login(admin)

        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertTrue(respuesta.context["puede_revisar_banco"])
        self.assertContains(respuesta, "data-cierre-id")

    def test_cuadre_bloquea_confirmado_por_para_supervisor(self):
        respuesta = self.client.get(
            reverse("cuadre_caja:cerrar_caja", args=[self.caja_a.id])
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.context["confirmado_por_bloqueado"])
        self.assertTrue(respuesta.context["confirmado_por_requiere_clave"])
        self.assertContains(respuesta, 'id="modal-clave-confirmado-por"')
        self.assertContains(respuesta, 'id="clave-confirmado-por"')
        self.assertContains(respuesta, "btn-desbloquear-linea")
        self.assertNotContains(respuesta, 'id="panel-clave-confirmado-por"')

    def test_cuadre_muestra_confirmado_por_habilitado_para_admin(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_confirmado_por", password="clave123"
        )
        self.client.force_login(admin)

        respuesta = self.client.get(
            reverse("cuadre_caja:cerrar_caja", args=[self.caja_a.id])
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(respuesta.context["confirmado_por_bloqueado"])
        self.assertFalse(respuesta.context["confirmado_por_requiere_clave"])
        self.assertNotContains(respuesta, 'id="modal-clave-confirmado-por"')

    def test_supervisor_en_todas_tambien_requiere_clave_confirmado_por(self):
        supervisor = get_user_model().objects.create_user(
            username="supervisor_confirmado_todas", password="clave123"
        )
        perfil = supervisor.perfilusuario
        perfil.rol = "supervisor_cuadre_caja"
        perfil.sucursal = None
        perfil.save()
        self.client.force_login(supervisor)

        respuesta = self.client.get(
            reverse("cuadre_caja:cerrar_caja", args=[self.caja_a.id])
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.context["confirmado_por_bloqueado"])

    def test_supervisor_en_todas_oculta_revision_banco(self):
        supervisor = get_user_model().objects.create_user(
            username="supervisor_revision_todas", password="clave123"
        )
        perfil = supervisor.perfilusuario
        perfil.rol = "supervisor_cuadre_caja"
        perfil.sucursal = None
        perfil.save()
        self.client.force_login(supervisor)

        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertFalse(respuesta.context["puede_revisar_banco"])
        self.assertNotContains(respuesta, "data-cierre-id")

    def test_reportes_no_incluye_otra_sucursal(self):
        respuesta = self.client.get(reverse("cuadre_caja:reportes"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.context["total_cierres"], 1)
        cajas = {
            seccion["caja"].id
            for grupo in respuesta.context["grupos"]
            for seccion in grupo["lista_cajas"]
        }
        self.assertEqual(cajas, {self.caja_a.id})

    def test_egresos_filtra_por_sucursal(self):
        EgresoGeneral.objects.create(
            sucursal=self.sucursal_a,
            usuario=self.usuario,
            tipo="EGRESO",
            motivo="Egreso visible de A",
            monto=Decimal("10.00"),
        )
        EgresoGeneral.objects.create(
            sucursal=self.sucursal_b,
            tipo="EGRESO",
            motivo="Egreso oculto de B",
            monto=Decimal("20.00"),
        )

        respuesta = self.client.get(reverse("cuadre_caja:egresos"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Egreso visible de A")
        self.assertNotContains(respuesta, "Egreso oculto de B")

    def test_historial_muestra_identificador_de_sucursal(self):
        respuesta = self.client.get(reverse("cuadre_caja:historial"))

        self.assertContains(respuesta, self.sucursal_a.codigo)
        self.assertContains(respuesta, "Sucursal A")
        self.assertNotContains(respuesta, self.sucursal_b.codigo)

    def test_egresos_muestra_resumen_por_sucursal(self):
        EgresoGeneral.objects.create(
            sucursal=self.sucursal_a,
            usuario=self.usuario,
            tipo="EGRESO",
            motivo="Egreso para resumen",
            monto=Decimal("15.00"),
        )

        respuesta = self.client.get(reverse("cuadre_caja:egresos"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Resumen por sucursal")
        self.assertContains(respuesta, self.sucursal_a.codigo)
        self.assertNotContains(respuesta, self.sucursal_b.codigo)

    def test_reportes_muestra_resumen_por_sucursal_para_admin(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_resumen_sucursales", password="clave123"
        )
        self.client.force_login(admin)

        respuesta = self.client.get(reverse("cuadre_caja:reportes"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Resumen por sucursal")
        secciones = respuesta.context["secciones_sucursal"]
        ids = [seccion["sucursal"].id for seccion in secciones]
        self.assertTrue({self.sucursal_a.id, self.sucursal_b.id} <= set(ids))
        self.assertLess(
            ids.index(self.sucursal_a.id), ids.index(self.sucursal_b.id)
        )

    def test_admin_ve_todas_las_sucursales(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_sucursales", password="clave123"
        )
        self.client.force_login(admin)

        menu = self.client.get(reverse("cuadre_caja:index"))
        self.assertEqual(menu.status_code, 200)
        departamentos = {
            item["departamento"].id for item in menu.context["departamentos"]
        }
        self.assertTrue(
            {self.departamento.id, self.departamento_b.id} <= departamentos
        )

        respuesta = self.client.get(
            reverse(
                "cuadre_caja:departamento_detalle",
                args=[self.departamento.sucursal_id, self.departamento.slug],
            )
        )
        self.assertEqual(respuesta.status_code, 200)
        cajas = {item["caja"].id for item in respuesta.context["cajas"]}
        self.assertEqual(cajas, {self.caja_a.id})

    def test_historial_filtra_por_sucursal_seleccionada(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_filtro_historial", password="clave123"
        )
        self.client.force_login(admin)

        respuesta = self.client.get(
            reverse("cuadre_caja:historial"),
            {"sucursal": self.sucursal_b.id},
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Caja B")
        self.assertNotContains(respuesta, "Caja A")

    def test_sucursal_no_visible_no_filtra_datos(self):
        """Un intento manual de filtrar otra sucursal no debe filtrar nada."""
        respuesta = self.client.get(
            reverse("cuadre_caja:historial"),
            {"sucursal": self.sucursal_b.id},
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Caja A")
        self.assertNotContains(respuesta, "Caja B")

    def test_gestion_de_sucursales_solo_soporte(self):
        respuesta = self.client.get(reverse("usuarios.sucursales"))

        self.assertEqual(respuesta.status_code, 302)
        self.assertTrue(respuesta.url.startswith(reverse("index")))
        self.assertIn("next=", respuesta.url)

    def test_eliminar_cierre_de_otra_sucursal_da_404(self):
        respuesta = self.client.post(
            reverse("cuadre_caja:cierre_eliminar", args=[self.cierre_b.id])
        )

        self.assertEqual(respuesta.status_code, 404)

    def test_selector_de_sede_disponible_para_supervisores(self):
        respuesta = self.client.get(reverse("cuadre_caja:seleccionar_sucursal"))

        self.assertEqual(respuesta.status_code, 200)
        sedes = {sucursal.id for sucursal in respuesta.context["sucursales"]}
        self.assertTrue({self.sucursal_a.id, self.sucursal_b.id} <= sedes)

    def test_selector_de_sede_no_disponible_para_rol_normal(self):
        usuario = get_user_model().objects.create_user(
            username="cuadre_normal_selector", password="clave123"
        )
        perfil = usuario.perfilusuario
        perfil.rol = "cuadre_caja"
        perfil.sucursal = self.sucursal_a
        perfil.save()
        self.client.force_login(usuario)

        respuesta = self.client.get(reverse("cuadre_caja:seleccionar_sucursal"))

        self.assertRedirects(respuesta, reverse("cuadre_caja:index"))

    def test_supervisor_opera_caja_de_otra_sede_al_seleccionarla(self):
        respuesta = self.client.post(
            reverse("cuadre_caja:seleccionar_sucursal"),
            {"accion": "seleccionar", "sucursal": self.sucursal_b.id},
        )
        self.assertRedirects(respuesta, reverse("cuadre_caja:index"))

        respuesta = self.client.get(
            reverse("cuadre_caja:cerrar_caja", args=[self.caja_b.id])
        )

        self.assertEqual(respuesta.status_code, 200)

    def test_admin_ve_selector_con_sus_sedes(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_selector", password="clave123"
        )
        self.client.force_login(admin)

        respuesta = self.client.get(reverse("cuadre_caja:seleccionar_sucursal"))

        self.assertEqual(respuesta.status_code, 200)
        sedes = {sucursal.id for sucursal in respuesta.context["sucursales"]}
        self.assertTrue({self.sucursal_a.id, self.sucursal_b.id} <= sedes)
        self.assertContains(respuesta, "Sucursal A")
        self.assertContains(respuesta, "Sucursal B")

    def test_sede_seleccionada_filtra_el_menu(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_selecciona_sede", password="clave123"
        )
        self.client.force_login(admin)

        respuesta = self.client.post(
            reverse("cuadre_caja:seleccionar_sucursal"),
            {"accion": "seleccionar", "sucursal": self.sucursal_b.id},
        )
        self.assertRedirects(respuesta, reverse("cuadre_caja:index"))

        menu = self.client.get(
            reverse(
                "cuadre_caja:departamento_detalle",
                args=[self.departamento_b.sucursal_id, self.departamento_b.slug],
            )
        )
        cajas = {item["caja"].id for item in menu.context["cajas"]}
        self.assertEqual(cajas, {self.caja_b.id})

    def test_ver_todas_las_sedes_limpia_la_seleccion(self):
        admin = get_user_model().objects.create_superuser(
            username="admin_todas_sedes", password="clave123"
        )
        self.client.force_login(admin)
        self.client.post(
            reverse("cuadre_caja:seleccionar_sucursal"),
            {"accion": "seleccionar", "sucursal": self.sucursal_b.id},
        )

        respuesta = self.client.post(
            reverse("cuadre_caja:seleccionar_sucursal"),
            {"accion": "todas"},
        )
        self.assertRedirects(respuesta, reverse("cuadre_caja:index"))

        menu = self.client.get(reverse("cuadre_caja:index"))
        departamentos = {
            item["departamento"].id for item in menu.context["departamentos"]
        }
        self.assertTrue(
            {self.departamento.id, self.departamento_b.id} <= departamentos
        )

    def test_sesion_de_sede_ignorada_para_usuario_normal(self):
        usuario = get_user_model().objects.create_user(
            username="cuadre_normal_sesion", password="clave123"
        )
        perfil = usuario.perfilusuario
        perfil.rol = "cuadre_caja"
        perfil.sucursal = self.sucursal_a
        perfil.save()
        self.client.force_login(usuario)

        session = self.client.session
        session["cuadre_sucursal_id"] = self.sucursal_b.id
        session.save()

        respuesta = self.client.get(
            reverse(
                "cuadre_caja:departamento_detalle",
                args=[self.departamento.sucursal_id, self.departamento.slug],
            )
        )

        cajas = {item["caja"].id for item in respuesta.context["cajas"]}
        self.assertEqual(cajas, {self.caja_a.id})

    def test_usuario_sin_sucursal_no_ve_datos(self):
        sin_sucursal = get_user_model().objects.create_user(
            username="usuario_sin_sucursal", password="clave123"
        )
        perfil = sin_sucursal.perfilusuario
        perfil.rol = "cuadre_caja"
        perfil.sucursal = None
        perfil.save()
        self.client.force_login(sin_sucursal)

        respuesta = self.client.get(reverse("cuadre_caja:index"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertTrue(respuesta.context["sin_sucursal"])
        self.assertEqual(len(respuesta.context["departamentos"]), 0)

    def test_supervisor_sin_sucursal_ve_todas_las_sedes(self):
        supervisor = get_user_model().objects.create_user(
            username="supervisor_todas_sedes", password="clave123"
        )
        perfil = supervisor.perfilusuario
        perfil.rol = "supervisor_cuadre_caja"
        perfil.sucursal = None
        perfil.save()
        self.client.force_login(supervisor)

        respuesta = self.client.get(reverse("cuadre_caja:index"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertFalse(respuesta.context["sin_sucursal"])
        departamentos = {
            item["departamento"].id for item in respuesta.context["departamentos"]
        }
        self.assertTrue(
            {self.departamento.id, self.departamento_b.id} <= departamentos
        )

        respuesta = self.client.get(
            reverse("cuadre_caja:cerrar_caja", args=[self.caja_b.id])
        )
        self.assertEqual(respuesta.status_code, 200)


class GestionSucursalesSoloSoporteTests(TestCase):
    """La creación de sucursales solo está disponible para el rol Soporte."""

    def _usuario(self, username, rol):
        usuario = get_user_model().objects.create_user(
            username=username, password="clave123"
        )
        perfil = usuario.perfilusuario
        perfil.rol = rol
        perfil.save()
        return usuario

    def test_soporte_puede_crear_varias_sucursales(self):
        self.client.force_login(self._usuario("soporte_sedes", "soporte"))

        respuesta = self.client.get(reverse("usuarios.sucursales"))
        self.assertEqual(respuesta.status_code, 200)

        for nombre, codigo in (("Sede Norte", "NORTE"), ("Sede Sur", "SUR")):
            alta = self.client.post(
                reverse("usuarios.sucursales"),
                {
                    "codigo": codigo,
                    "nombre": nombre,
                    "direccion": "",
                    "orden": 0,
                    "activo": "on",
                },
            )
            self.assertRedirects(alta, reverse("usuarios.sucursales"))

        self.assertTrue(Sucursal.objects.filter(nombre="Sede Norte").exists())
        self.assertTrue(Sucursal.objects.filter(nombre="Sede Sur").exists())

    def test_admin_no_puede_entrar_a_sucursales(self):
        admin = self._usuario("admin_sin_sedes", "admin")
        self.client.force_login(admin)

        respuesta = self.client.get(reverse("usuarios.sucursales"))

        self.assertEqual(respuesta.status_code, 302)
        self.assertTrue(respuesta.url.startswith(reverse("index")))

    def test_soporte_ve_acceso_desde_usuarios_y_sidebar(self):
        self.client.force_login(self._usuario("soporte_enlaces", "soporte"))
        enlace = reverse("usuarios.sucursales")

        usuarios = self.client.get(reverse("usuarios.index"))
        self.assertEqual(usuarios.status_code, 200)
        self.assertContains(usuarios, enlace)

        inventario = self.client.get(reverse("index"))
        self.assertEqual(inventario.status_code, 200)
        self.assertContains(inventario, enlace)

    def test_admin_no_ve_el_enlace_de_sucursales_en_el_sidebar(self):
        admin = self._usuario("admin_sin_enlace", "admin")
        self.client.force_login(admin)

        inventario = self.client.get(reverse("index"))

        self.assertEqual(inventario.status_code, 200)
        self.assertNotContains(inventario, reverse("usuarios.sucursales"))


class DepartamentosPorSucursalTests(TestCase):
    """Cada sucursal tiene sus propios departamentos y cajas."""

    def setUp(self):
        self.sucursal_a = Sucursal.objects.create(nombre="Norte")
        self.sucursal_b = Sucursal.objects.create(nombre="Sur")
        self.admin = get_user_model().objects.create_superuser(
            username="admin_deptos", password="clave123"
        )
        self.client.force_login(self.admin)

    def _crear_departamento(self, sucursal, nombre, slug):
        return self.client.post(
            reverse("cuadre_caja:departamento_crear"),
            {
                "sucursal": sucursal.id,
                "nombre": nombre,
                "slug": slug,
                "orden": 0,
                "activo": "on",
            },
        )

    def test_mismo_nombre_y_slug_en_sucursales_distintas(self):
        for sucursal in (self.sucursal_a, self.sucursal_b):
            respuesta = self._crear_departamento(
                sucursal, "Supermercado", "supermercado"
            )
            self.assertRedirects(respuesta, reverse("cuadre_caja:index"))

        departamentos = Departamento.objects.filter(
            nombre="Supermercado",
            slug="supermercado",
            sucursal__in=(self.sucursal_a, self.sucursal_b),
        )
        self.assertEqual(departamentos.count(), 2)
        self.assertEqual(
            set(departamentos.values_list("sucursal_id", flat=True)),
            {self.sucursal_a.id, self.sucursal_b.id},
        )

    def test_duplicado_en_la_misma_sucursal_se_rechaza(self):
        self._crear_departamento(self.sucursal_a, "Supermercado", "supermercado")

        respuesta = self._crear_departamento(
            self.sucursal_a, "Supermercado", "supermercado"
        )

        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(
            Departamento.objects.filter(
                sucursal=self.sucursal_a, slug="supermercado"
            ).count(),
            1,
        )
        self.assertContains(
            respuesta,
            "Ya existe un departamento con ese nombre en esta sucursal.",
        )

    def test_cajas_con_el_mismo_nombre_en_sucursales_distintas(self):
        depto_a = Departamento.objects.create(
            sucursal=self.sucursal_a, nombre="Cafetín", slug="cafetin"
        )
        depto_b = Departamento.objects.create(
            sucursal=self.sucursal_b, nombre="Cafetín", slug="cafetin"
        )

        caja_a = Caja.objects.create(
            sucursal=self.sucursal_a,
            departamento=depto_a,
            nombre="Caja 1",
            numero=1,
        )
        caja_b = Caja.objects.create(
            sucursal=self.sucursal_b,
            departamento=depto_b,
            nombre="Caja 1",
            numero=1,
        )

        self.assertEqual(
            Caja.objects.filter(
                nombre="Caja 1", sucursal__in=(self.sucursal_a, self.sucursal_b)
            ).count(),
            2,
        )
        self.assertEqual(caja_a.nombre, caja_b.nombre)


class AjustarCodigosSucursalesTests(TestCase):
    """Admin, soporte y superusuario pueden ajustar los códigos de las sedes."""

    def setUp(self):
        self.sede_1 = Sucursal.objects.create(
            nombre="Sede 01", codigo="T01"
        )
        self.sede_2 = Sucursal.objects.create(
            nombre="Sede 02", codigo="T02"
        )

        self.admin = get_user_model().objects.create_user(
            username="admin_codigos", password="clave123"
        )
        self.admin.perfilusuario.rol = "admin"
        self.admin.perfilusuario.save()

        self.soporte = get_user_model().objects.create_user(
            username="soporte_codigos", password="clave123"
        )
        self.soporte.perfilusuario.rol = "soporte"
        self.soporte.perfilusuario.save()

        self.supervisor = get_user_model().objects.create_user(
            username="supervisor_codigos", password="clave123"
        )
        self.supervisor.perfilusuario.rol = "supervisor_cuadre_caja"
        self.supervisor.perfilusuario.save()

        self.url = reverse("cuadre_caja:ajustar_codigos_sucursales")

    def _post_codigos(self, usuario, codigo_1, codigo_2):
        self.client.force_login(usuario)
        return self.client.post(
            self.url,
            {
                f"codigo_{self.sede_1.id}": codigo_1,
                f"codigo_{self.sede_2.id}": codigo_2,
            },
        )

    def test_admin_puede_ajustar_los_codigos(self):
        respuesta = self._post_codigos(self.admin, "C01", "c02")

        self.assertRedirects(
            respuesta, reverse("cuadre_caja:seleccionar_sucursal")
        )
        self.sede_1.refresh_from_db()
        self.sede_2.refresh_from_db()
        self.assertEqual(self.sede_1.codigo, "C01")
        self.assertEqual(self.sede_2.codigo, "C02")

    def test_soporte_puede_ajustar_los_codigos(self):
        respuesta = self._post_codigos(self.soporte, "NORTE", "SUR")

        self.assertRedirects(
            respuesta, reverse("cuadre_caja:seleccionar_sucursal")
        )
        self.sede_1.refresh_from_db()
        self.sede_2.refresh_from_db()
        self.assertEqual(self.sede_1.codigo, "NORTE")
        self.assertEqual(self.sede_2.codigo, "SUR")

    def test_supervisor_no_puede_ajustar_los_codigos(self):
        respuesta = self._post_codigos(self.supervisor, "X01", "X02")

        self.assertRedirects(respuesta, reverse("cuadre_caja:index"))
        self.sede_1.refresh_from_db()
        self.sede_2.refresh_from_db()
        self.assertEqual(self.sede_1.codigo, "T01")
        self.assertEqual(self.sede_2.codigo, "T02")

    def test_rechaza_codigos_repetidos(self):
        respuesta = self._post_codigos(self.admin, "UNICO", "unico")

        self.assertRedirects(
            respuesta, reverse("cuadre_caja:seleccionar_sucursal")
        )
        self.sede_1.refresh_from_db()
        self.sede_2.refresh_from_db()
        self.assertEqual(self.sede_1.codigo, "T01")
        self.assertEqual(self.sede_2.codigo, "T02")

    def test_rechaza_codigos_vacios(self):
        respuesta = self._post_codigos(self.admin, "C01", "   ")

        self.assertRedirects(
            respuesta, reverse("cuadre_caja:seleccionar_sucursal")
        )
        self.sede_1.refresh_from_db()
        self.sede_2.refresh_from_db()
        self.assertEqual(self.sede_1.codigo, "T01")
        self.assertEqual(self.sede_2.codigo, "T02")

    def test_rechaza_codigos_demasiado_largos(self):
        respuesta = self._post_codigos(self.admin, "C01", "CODIGO-LARGO")

        self.assertRedirects(
            respuesta, reverse("cuadre_caja:seleccionar_sucursal")
        )
        self.sede_2.refresh_from_db()
        self.assertEqual(self.sede_2.codigo, "T02")

    def test_no_permite_repetir_un_codigo_de_otra_sede(self):
        respuesta = self._post_codigos(self.admin, "C01", "C01")

        self.assertRedirects(
            respuesta, reverse("cuadre_caja:seleccionar_sucursal")
        )
        self.sede_1.refresh_from_db()
        self.assertEqual(self.sede_1.codigo, "T01")

    def test_sucursal_nueva_genera_codigo_automatico(self):
        nueva = Sucursal.objects.create(nombre="Sede nueva")

        self.assertTrue(nueva.codigo.startswith("S"))
        self.assertNotIn(nueva.codigo, {"T01", "T02"})

    def test_selector_muestra_el_panel_solo_a_admin_y_soporte(self):
        self.client.force_login(self.admin)
        respuesta = self.client.get(
            reverse("cuadre_caja:seleccionar_sucursal")
        )
        self.assertTrue(respuesta.context["puede_ajustar_codigos"])
        self.assertContains(respuesta, 'id="modal-codigos-sedes"')

        self.client.force_login(self.supervisor)
        respuesta = self.client.get(
            reverse("cuadre_caja:seleccionar_sucursal")
        )
        self.assertFalse(respuesta.context["puede_ajustar_codigos"])
        self.assertNotContains(respuesta, 'id="modal-codigos-sedes"')

    def test_get_redirige_al_selector(self):
        self.client.force_login(self.admin)

        respuesta = self.client.get(self.url)

        self.assertRedirects(
            respuesta, reverse("cuadre_caja:seleccionar_sucursal")
        )


