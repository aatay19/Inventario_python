"""Pruebas del cierre de caja, ajustes de supervisora y concurrencia.

Cubre la Tarea 5:

1. Registro de movimientos y ajustes de supervisora con historial
   append-only y auditoría.
2. Cierre atómico con cálculo exacto de totales y persistencia del snapshot.
3. Rechazo de movimientos o ajustes cuando la caja ya está cerrada.
4. Escenarios de concurrencia y bloqueo (cierres simultáneos, movimiento
   durante el cierre y ajustes concurrentes).

Se usan pruebas de servicio (unitarias) y de vista (integración).  Las de
concurrencia requieren una base de datos con bloqueo real de filas
(``select_for_update``), por eso se ejecutan con ``TransactionTestCase`` y se
omiten en motores que no lo soportan (por ejemplo SQLite).
"""

import json
import re
import threading
import time
from decimal import Decimal
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone

from .forms import (
    CierreCajaForm,
    CierreTransaccionAjusteFormSet,
    CierreTransaccionFormSet,
    EgresoCierreFormSet,
    ImagenCierreFormSet,
)
from .models import (
    AjusteSupervisora,
    Caja,
    CierreCaja,
    CierreTransaccion,
    Departamento,
    EgresoCierre,
    EstadoSesionChoices,
    NovedadCierre,
    Sucursal,
    TipoAjusteChoices,
)
from .services import (
    CierreAprobadoError,
    ConflictoRevisionError,
    DatosInvalidosError,
    SesionCerradaError,
    abrir_o_obtener_sesion,
    aplicar_ajuste_cierre,
    cerrar_sesion_caja,
    marcar_cuadre,
    registrar_movimiento_sesion,
)


# ──────────────────────────────────────────────────────────────────────────────
# Helpers de construcción de formularios y POST
# ──────────────────────────────────────────────────────────────────────────────


def _sucursal_prueba():
    """Sucursal por defecto para las cajas creadas en las pruebas."""
    return Sucursal.objects.get_or_create(nombre="Sucursal de prueba")[0]


def _crear_usuario(username, rol=None, superuser=False):
    """Crea un usuario con perfil de caja y, opcionalmente, permisos de admin."""
    usuario = get_user_model().objects.create_user(username=username, password="clave123")
    if rol:
        usuario.perfilusuario.rol = rol
        usuario.perfilusuario.sucursal = _sucursal_prueba()
        usuario.perfilusuario.save(update_fields=["rol", "sucursal"])
    if superuser:
        usuario.is_superuser = True
        usuario.is_staff = True
        usuario.save(update_fields=["is_superuser", "is_staff"])
    return usuario


def _management(prefix, total, initial=0, max_num=5000):
    return {
        f"{prefix}-TOTAL_FORMS": str(total),
        f"{prefix}-INITIAL_FORMS": str(initial),
        f"{prefix}-MIN_NUM_FORMS": "0",
        f"{prefix}-MAX_NUM_FORMS": str(max_num),
    }


def _post_cierre(
    *,
    turno="AM",
    tasa="40.00",
    fondo_caja_bs="100.00",
    transacciones=(),
    egresos=(),
    imagenes=(),
):
    """POST completo para cerrar una caja con sus formsets."""
    datos = {
        "turno": turno,
        "nombre_cajera": "Ana Pérez",
        "tasa": tasa,
        "fondo_caja_bs": fondo_caja_bs,
        "observaciones": "",
        "novedades_json": "[]",
    }
    datos.update(_management("transacciones", len(transacciones)))
    datos.update(_management("egresos", len(egresos), max_num=1000))
    datos.update(_management("imagenes", len(imagenes), max_num=5))

    for indice, fila in enumerate(transacciones):
        datos.update(
            {
                f"transacciones-{indice}-metodo_pago": fila["metodo_pago"],
                f"transacciones-{indice}-banco": fila.get("banco", ""),
                f"transacciones-{indice}-monto": fila["monto"],
                f"transacciones-{indice}-ref": fila.get("ref", ""),
                f"transacciones-{indice}-notas": fila.get("notas", ""),
                f"transacciones-{indice}-confirmado_banco": fila.get("confirmado_banco", "NO"),
                f"transacciones-{indice}-confirmado_por": fila.get("confirmado_por", ""),
                f"transacciones-{indice}-confirmado_por_habilitado": fila.get(
                    "confirmado_por_habilitado", "1"
                ),
            }
        )

    for indice, fila in enumerate(egresos):
        datos.update(
            {
                f"egresos-{indice}-tipo": fila.get("tipo", "EGRESO"),
                f"egresos-{indice}-cedula": fila.get("cedula", ""),
                f"egresos-{indice}-telefono": fila.get("telefono", ""),
                f"egresos-{indice}-banco": fila.get("banco", ""),
                f"egresos-{indice}-moneda": fila.get("moneda", "BS"),
                f"egresos-{indice}-monto": fila["monto"],
                f"egresos-{indice}-referencia": fila.get("referencia", ""),
                f"egresos-{indice}-motivo": fila.get("motivo", ""),
                f"egresos-{indice}-confirmado_por": fila.get("confirmado_por", ""),
                f"egresos-{indice}-confirmado_por_habilitado": fila.get(
                    "confirmado_por_habilitado", "1"
                ),
            }
        )

    return datos


def _formularios_cierre(caja, datos, turno="AM", instance=None):
    """Construye y valida los cuatro formularios del cierre."""
    cierre_form = CierreCajaForm(datos, caja=caja, turno=turno, instance=instance)
    egresos_formset = EgresoCierreFormSet(
        datos, prefix="egresos", instance=instance or CierreCaja()
    )
    transacciones_formset = CierreTransaccionFormSet(
        datos, prefix="transacciones", instance=instance or CierreCaja()
    )
    imagenes_formset = ImagenCierreFormSet(
        datos, prefix="imagenes", instance=instance or CierreCaja()
    )

    assert cierre_form.is_valid(), cierre_form.errors
    assert egresos_formset.is_valid(), egresos_formset.errors
    assert transacciones_formset.is_valid(), transacciones_formset.errors
    assert imagenes_formset.is_valid(), imagenes_formset.errors

    return cierre_form, egresos_formset, transacciones_formset, imagenes_formset


def _post_ajuste(
    cierre,
    motivo,
    *,
    nuevas=(),
    existentes=None,
    eliminar_ids=(),
    puede_confirmar=False,
):
    """POST para el formset de ajuste de un cierre ya registrado."""
    existentes = (
        list(cierre.transacciones.order_by("id"))
        if existentes is None
        else list(existentes)
    )
    total = len(existentes) + len(nuevas)
    datos = {"motivo": motivo}
    datos.update(_management("transacciones", total, initial=len(existentes)))

    for indice, fila in enumerate(existentes):
        datos.update(
            {
                f"transacciones-{indice}-id": str(fila.pk),
                f"transacciones-{indice}-metodo_pago": fila.metodo_pago,
                f"transacciones-{indice}-banco": fila.banco,
                f"transacciones-{indice}-monto": str(fila.monto),
                f"transacciones-{indice}-ref": fila.ref,
                f"transacciones-{indice}-notas": fila.notas,
            }
        )
        if puede_confirmar:
            datos[f"transacciones-{indice}-confirmado_banco"] = fila.confirmado_banco
        if fila.pk in eliminar_ids:
            datos[f"transacciones-{indice}-DELETE"] = "on"

    for offset, fila in enumerate(nuevas):
        indice = len(existentes) + offset
        datos.update(
            {
                f"transacciones-{indice}-metodo_pago": fila["metodo_pago"],
                f"transacciones-{indice}-banco": fila.get("banco", ""),
                f"transacciones-{indice}-monto": fila["monto"],
                f"transacciones-{indice}-ref": fila.get("ref", ""),
                f"transacciones-{indice}-notas": fila.get("notas", ""),
            }
        )
        if puede_confirmar:
            datos[f"transacciones-{indice}-confirmado_banco"] = fila.get(
                "confirmado_banco", ""
            )

    return datos


def _formset_ajuste(cierre, datos, puede_confirmar=False):
    formset = CierreTransaccionAjusteFormSet(
        datos,
        instance=cierre,
        prefix="transacciones",
        form_kwargs={"puede_confirmar": puede_confirmar},
    )
    assert formset.is_valid(), formset.errors
    return formset


# ──────────────────────────────────────────────────────────────────────────────
# 2. Cierre atómico: totales exactos y snapshot
# ──────────────────────────────────────────────────────────────────────────────


class CierreAtomicoTests(TestCase):
    """El cierre debe guardar totales exactos y hacerlo todo o nada."""

    def setUp(self):
        self.usuario = _crear_usuario("cierre_admin", superuser=True)
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Cierre atómico", slug="cierre-atomico"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja 1", numero=1
        )

    def test_guarda_snapshot_exacto_y_cierra_la_sesion(self):
        hoy = timezone.localdate()
        sesion = abrir_o_obtener_sesion(
            caja=self.caja,
            fecha=hoy,
            turno="AM",
            usuario=self.usuario,
            nombre_cajera="Ana Pérez",
        )
        datos = _post_cierre(
            tasa="40.00",
            fondo_caja_bs="100.00",
            transacciones=[
                {"metodo_pago": "EFECTIVO_BS", "monto": "250.50", "ref": "1"},
                {"metodo_pago": "PUNTO_VENTA", "monto": "100.25", "ref": "2"},
                {"metodo_pago": "EFECTIVO_USD", "monto": "20.00"},
                {"metodo_pago": "ZELLE", "monto": "9.75", "ref": "3"},
            ],
            egresos=[{"monto": "30.00", "moneda": "BS"}],
        )
        cierre_form, egresos_fs, trans_fs, imagenes_fs = _formularios_cierre(
            self.caja, datos, instance=sesion
        )
        cierre = cerrar_sesion_caja(
            cierre_id=sesion.id,
            usuario=self.usuario,
            cierre_form=cierre_form,
            egresos_formset=egresos_fs,
            transacciones_formset=trans_fs,
            imagenes_formset=imagenes_fs,
        )

        cierre.refresh_from_db()
        # 250.50 + 100.25 + fondo 100.00
        self.assertEqual(cierre.total_bs, Decimal("450.75"))
        # Solo los métodos en USD: 20.00 + 9.75
        self.assertEqual(cierre.total_usd, Decimal("29.75"))
        self.assertEqual(cierre.transacciones.count(), 4)
        self.assertEqual(cierre.egresos.count(), 1)
        # El total equivalente descuenta el vuelto de caja.
        self.assertEqual(cierre.total_equivalente_bs, Decimal("1610.75"))
        self.assertEqual(
            cierre.total_equivalente_usd, Decimal("40.27")
        )
        self.assertEqual(cierre.estado, EstadoSesionChoices.CERRADA)
        self.assertEqual(cierre.cerrado_por, self.usuario)
        self.assertIsNotNone(cierre.cerrado_en)

    def test_guarda_motivo_y_confirmado_por_del_vuelto(self):
        hoy = timezone.localdate()
        sesion = abrir_o_obtener_sesion(
            caja=self.caja,
            fecha=hoy,
            turno="AM",
            usuario=self.usuario,
            nombre_cajera="Ana Pérez",
        )
        datos = _post_cierre(
            transacciones=[{"metodo_pago": "EFECTIVO_BS", "monto": "100.00"}],
            egresos=[
                {
                    "tipo": "EGRESO",
                    "monto": "30.00",
                    "moneda": "BS",
                    "motivo": "Pago al proveedor",
                    "confirmado_por": "Barbara",
                }
            ],
        )
        (
            cierre_form,
            egresos_fs,
            trans_fs,
            imagenes_fs,
        ) = _formularios_cierre(self.caja, datos, instance=sesion)
        cierre = cerrar_sesion_caja(
            cierre_id=sesion.id,
            usuario=self.usuario,
            cierre_form=cierre_form,
            egresos_formset=egresos_fs,
            transacciones_formset=trans_fs,
            imagenes_formset=imagenes_fs,
        )

        egreso = cierre.egresos.get()
        self.assertEqual(egreso.motivo, "Pago al proveedor")
        self.assertEqual(egreso.confirmado_por, "Barbara")

    def test_un_fallo_al_guardar_transacciones_revierte_todo(self):
        hoy = timezone.localdate()
        sesion = abrir_o_obtener_sesion(
            caja=self.caja,
            fecha=hoy,
            turno="AM",
            usuario=self.usuario,
        )
        datos = _post_cierre(
            transacciones=[{"metodo_pago": "EFECTIVO_BS", "monto": "100.00"}],
            egresos=[{"monto": "10.00", "moneda": "BS"}],
        )
        formularios = _formularios_cierre(self.caja, datos, instance=sesion)

        cierre_form, egresos_fs, trans_fs, imagenes_fs = formularios
        with patch.object(
            CierreTransaccion.objects,
            "bulk_create",
            side_effect=RuntimeError("fallo simulado"),
        ):
            with self.assertRaises(RuntimeError):
                cerrar_sesion_caja(
                    cierre_id=sesion.id,
                    usuario=self.usuario,
                    cierre_form=cierre_form,
                    egresos_formset=egresos_fs,
                    transacciones_formset=trans_fs,
                    imagenes_formset=imagenes_fs,
                )

        # Ninguna escritura parcial debe sobrevivir al rollback.
        sesion.refresh_from_db()
        self.assertEqual(sesion.estado, EstadoSesionChoices.ABIERTA)
        self.assertFalse(
            CierreCaja.objects.filter(
                caja=self.caja,
                fecha=hoy,
                turno="AM",
                estado=EstadoSesionChoices.CERRADA,
            ).exists()
        )
        self.assertFalse(CierreTransaccion.objects.filter(cierre__caja=self.caja).exists())
        self.assertFalse(EgresoCierre.objects.filter(cierre__caja=self.caja).exists())


# ──────────────────────────────────────────────────────────────────────────────
# 1. Movimientos y ajustes de supervisora: historial append-only
# ──────────────────────────────────────────────────────────────────────────────


class AjustesSupervisoraTests(TestCase):
    """Cada ajuste deja una fila nueva y nunca reescribe la anterior."""

    def setUp(self):
        self.admin = _crear_usuario("ajuste_admin", superuser=True)
        self.supervisor = _crear_usuario(
            "ajuste_supervisor", rol="supervisor_cuadre_caja"
        )
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Ajustes caja", slug="ajustes-caja"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja ajustes", numero=2
        )
        self.cierre = CierreCaja.objects.create(
            caja=self.caja,
            fecha=timezone.localdate(),
            turno="PM",
            nombre_cajera="Ana Pérez",
            fondo_caja_bs=Decimal("50.00"),
            total_bs=Decimal("50.00"),
            usuario=self.supervisor,
        )

    def _agregar_transaccion(
        self,
        *,
        motivo="Faltaba una transacción",
        monto="125.50",
        ref="9001",
        usuario=None,
    ):
        """Ajuste reutilizable: agrega una transacción en Bs y devuelve la fila."""
        datos = _post_ajuste(
            self.cierre,
            motivo,
            nuevas=[
                {
                    "metodo_pago": "EFECTIVO_BS",
                    "banco": "Banesco",
                    "monto": monto,
                    "ref": ref,
                }
            ],
        )
        formset = _formset_ajuste(self.cierre, datos)
        aplicar_ajuste_cierre(
            cierre_id=self.cierre.id,
            usuario=usuario or self.supervisor,
            motivo=motivo,
            formset=formset,
        )
        self.cierre.refresh_from_db()
        return self.cierre.transacciones.get()

    def test_agregar_transaccion_audita_y_recalcula_totales(self):
        self._agregar_transaccion()

        self.assertEqual(self.cierre.transacciones.count(), 1)
        self.assertEqual(self.cierre.total_bs, Decimal("175.50"))
        self.assertEqual(self.cierre.total_usd, Decimal("0.00"))

        ajuste = AjusteSupervisora.objects.get(cierre=self.cierre)
        self.assertEqual(ajuste.tipo, TipoAjusteChoices.AGREGAR)
        self.assertEqual(ajuste.usuario, self.supervisor)
        self.assertEqual(ajuste.motivo, "Faltaba una transacción")
        self.assertIn("EFECTIVO_BS", ajuste.detalle)
        self.assertIn("125.50", ajuste.detalle)

    def test_varios_ajustes_conservan_todo_el_historial(self):
        # Primer ajuste: agregar.
        transaccion = self._agregar_transaccion()
        ajuste_agregar = AjusteSupervisora.objects.get(
            cierre=self.cierre, tipo=TipoAjusteChoices.AGREGAR
        )
        motivo_original = ajuste_agregar.motivo
        detalle_original = ajuste_agregar.detalle

        # Segundo ajuste: editar el monto de la transacción agregada.
        datos = _post_ajuste(
            self.cierre,
            "Corrección de monto",
            existentes=[transaccion],
        )
        datos["transacciones-0-monto"] = "150.00"
        formset = _formset_ajuste(self.cierre, datos)

        aplicar_ajuste_cierre(
            cierre_id=self.cierre.id,
            usuario=self.admin,
            motivo="Corrección de monto",
            formset=formset,
        )

        self.cierre.refresh_from_db()
        self.assertEqual(self.cierre.total_bs, Decimal("200.00"))
        self.assertEqual(
            list(
                AjusteSupervisora.objects.filter(cierre=self.cierre)
                .order_by("id")
                .values_list("tipo", flat=True)
            ),
            [TipoAjusteChoices.AGREGAR, TipoAjusteChoices.EDITAR],
        )

        # La fila original no se modificó: el historial es append-only.
        ajuste_agregar.refresh_from_db()
        self.assertEqual(ajuste_agregar.motivo, motivo_original)
        self.assertEqual(ajuste_agregar.detalle, detalle_original)
        ajuste_editar = AjusteSupervisora.objects.get(
            cierre=self.cierre, tipo=TipoAjusteChoices.EDITAR
        )
        self.assertEqual(ajuste_editar.usuario, self.admin)
        self.assertIn("monto", ajuste_editar.detalle)

    def test_eliminar_transaccion_crea_novedad_y_auditoria(self):
        transaccion = CierreTransaccion.objects.create(
            cierre=self.cierre,
            metodo_pago="PAGO_MOVIL",
            banco="Mercantil",
            monto=Decimal("75.00"),
            ref="REF9",
        )
        self.cierre.total_bs = Decimal("125.00")
        self.cierre.save(update_fields=["total_bs"])

        datos = _post_ajuste(
            self.cierre,
            "Transacción duplicada",
            existentes=[transaccion],
            eliminar_ids={transaccion.pk},
        )
        formset = _formset_ajuste(self.cierre, datos)

        aplicar_ajuste_cierre(
            cierre_id=self.cierre.id,
            usuario=self.supervisor,
            motivo="Transacción duplicada",
            formset=formset,
        )

        self.cierre.refresh_from_db()
        self.assertFalse(CierreTransaccion.objects.filter(pk=transaccion.pk).exists())
        self.assertEqual(self.cierre.total_bs, Decimal("50.00"))

        novedad = NovedadCierre.objects.get(cierre=self.cierre)
        self.assertEqual(
            (novedad.metodo_pago, novedad.monto, novedad.ref),
            ("PAGO_MOVIL", Decimal("75.00"), "REF9"),
        )
        ajuste = AjusteSupervisora.objects.get(cierre=self.cierre)
        self.assertEqual(ajuste.tipo, TipoAjusteChoices.ELIMINAR)
        self.assertIn("REF9", ajuste.detalle)

    def test_ajuste_sin_motivo_no_escribe_nada(self):
        transaccion = CierreTransaccion.objects.create(
            cierre=self.cierre,
            metodo_pago="EFECTIVO_BS",
            monto=Decimal("10.00"),
        )
        datos = _post_ajuste(
            self.cierre,
            "",
            existentes=[transaccion],
        )
        datos["transacciones-0-monto"] = "99.00"
        formset = _formset_ajuste(self.cierre, datos)

        with self.assertRaises(DatosInvalidosError):
            aplicar_ajuste_cierre(
                cierre_id=self.cierre.id,
                usuario=self.supervisor,
                motivo="   ",
                formset=formset,
            )

        transaccion.refresh_from_db()
        self.assertEqual(transaccion.monto, Decimal("10.00"))
        self.assertFalse(AjusteSupervisora.objects.filter(cierre=self.cierre).exists())

    def test_cierre_aprobado_solo_lo_ajusta_admin(self):
        self.cierre.cuadre_si_no = "SI"
        self.cierre.save(update_fields=["cuadre_si_no"])
        datos = _post_ajuste(
            self.cierre,
            "Ajuste posterior a la aprobación",
            nuevas=[{"metodo_pago": "EFECTIVO_BS", "monto": "5.00"}],
        )
        formset = _formset_ajuste(self.cierre, datos)

        with self.assertRaises(CierreAprobadoError):
            aplicar_ajuste_cierre(
                cierre_id=self.cierre.id,
                usuario=self.supervisor,
                motivo="Ajuste posterior a la aprobación",
                formset=formset,
            )
        self.assertEqual(self.cierre.transacciones.count(), 0)
        self.assertFalse(AjusteSupervisora.objects.filter(cierre=self.cierre).exists())

        # El admin sí puede y el ajuste queda auditado.
        datos_admin = _post_ajuste(
            self.cierre,
            "Corrección autorizada",
            nuevas=[{"metodo_pago": "EFECTIVO_BS", "monto": "5.00"}],
            puede_confirmar=True,
        )
        formset_admin = _formset_ajuste(
            self.cierre, datos_admin, puede_confirmar=True
        )
        aplicar_ajuste_cierre(
            cierre_id=self.cierre.id,
            usuario=self.admin,
            motivo="Corrección autorizada",
            formset=formset_admin,
        )
        self.assertEqual(self.cierre.transacciones.count(), 1)
        self.assertTrue(
            AjusteSupervisora.objects.filter(
                cierre=self.cierre, usuario=self.admin
            ).exists()
        )

    def test_el_modelo_de_auditoria_es_append_only(self):
        ajuste = AjusteSupervisora.objects.create(
            cierre=self.cierre,
            usuario=self.supervisor,
            tipo=TipoAjusteChoices.CUADRE,
            motivo="Registro inicial",
            detalle="Estado inicial",
        )

        ajuste.motivo = "Intento de edición"
        with self.assertRaisesMessage(ValueError, "append-only"):
            ajuste.save()

        with self.assertRaisesMessage(ValueError, "append-only"):
            ajuste.delete()

        ajuste.refresh_from_db()
        self.assertEqual(ajuste.motivo, "Registro inicial")
        self.assertEqual(
            AjusteSupervisora.objects.filter(cierre=self.cierre).count(), 1
        )

    def test_marcar_cuadre_varias_veces_agrega_auditoria(self):
        marcar_cuadre(
            cierre_id=self.cierre.id,
            valor="SI",
            usuario=self.admin,
            motivo="Verificado",
        )
        marcar_cuadre(
            cierre_id=self.cierre.id,
            valor="NO",
            usuario=self.admin,
            motivo="Faltante detectado",
        )
        marcar_cuadre(
            cierre_id=self.cierre.id,
            valor="SI",
            usuario=self.admin,
            motivo="Faltante corregido",
        )

        self.cierre.refresh_from_db()
        self.assertEqual(self.cierre.cuadre_si_no, "SI")
        ajustes = list(
            AjusteSupervisora.objects.filter(cierre=self.cierre).order_by("id")
        )
        self.assertEqual(len(ajustes), 3)
        self.assertTrue(all(a.tipo == TipoAjusteChoices.CUADRE for a in ajustes))
        self.assertIn("'Sin definir' a 'SI'", ajustes[0].detalle)
        self.assertIn("'SI' a 'NO'", ajustes[1].detalle)
        self.assertIn("'NO' a 'SI'", ajustes[2].detalle)

    def test_ajuste_agrega_edita_y_elimina_movimientos_egreso_y_salida(self):
        egreso_existente = EgresoCierre.objects.create(
            cierre=self.cierre,
            tipo="EGRESO",
            cedula="V-12345678",
            banco="Banesco",
            moneda="BS",
            monto=Decimal("10.00"),
            referencia="1111",
        )
        salida_existente = EgresoCierre.objects.create(
            cierre=self.cierre,
            tipo="DEVOLUCION",
            moneda="BS",
            monto=Decimal("15.00"),
            referencia="2222",
        )
        self.client.force_login(self.supervisor)

        # GET muestra la tabla editable de movimientos.
        get_resp = self.client.get(
            reverse("cuadre_caja:cierre_ajustar", args=[self.cierre.id])
        )
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "egresos-TOTAL_FORMS")
        self.assertContains(get_resp, "btn-agregar-egreso")

        # POST: edita el egreso (10 -> 20), elimina la salida, agrega un nuevo egreso (5) y una salida (8).
        datos = _post_ajuste(self.cierre, "Ajuste de movimientos de caja")
        datos.update(_management("egresos", 4, initial=2, max_num=1000))
        datos.update(
            {
                "egresos-0-id": str(egreso_existente.pk),
                "egresos-0-tipo": "EGRESO",
                "egresos-0-cedula": "V-12345678",
                "egresos-0-telefono": "",
                "egresos-0-banco": "Banesco",
                "egresos-0-moneda": "BS",
                "egresos-0-monto": "20.00",
                "egresos-0-referencia": "1111",
                "egresos-1-id": str(salida_existente.pk),
                "egresos-1-tipo": "DEVOLUCION",
                "egresos-1-cedula": "",
                "egresos-1-telefono": "",
                "egresos-1-banco": "",
                "egresos-1-moneda": "BS",
                "egresos-1-monto": "15.00",
                "egresos-1-referencia": "2222",
                "egresos-1-DELETE": "on",
                "egresos-2-tipo": "EGRESO",
                "egresos-2-cedula": "V-99999999",
                "egresos-2-telefono": "04141234567",
                "egresos-2-banco": "Mercantil",
                "egresos-2-moneda": "BS",
                "egresos-2-monto": "5.00",
                "egresos-2-referencia": "3333",
                "egresos-3-tipo": "DEVOLUCION",
                "egresos-3-cedula": "",
                "egresos-3-telefono": "",
                "egresos-3-banco": "",
                "egresos-3-moneda": "BS",
                "egresos-3-monto": "8.00",
                "egresos-3-referencia": "4444",
            }
        )

        post_resp = self.client.post(
            reverse("cuadre_caja:cierre_ajustar", args=[self.cierre.id]),
            datos,
        )
        self.assertEqual(post_resp.status_code, 302)

        self.cierre.refresh_from_db()
        self.assertFalse(EgresoCierre.objects.filter(pk=salida_existente.pk).exists())
        egreso_existente.refresh_from_db()
        self.assertEqual(egreso_existente.monto, Decimal("20.00"))
        # Vueltos que restan: 20.00 + 5.00 = 25.00 (la salida de 8.00 es informativa).
        self.assertEqual(self.cierre.total_vueltos_bs, Decimal("25.00"))
        # fondo_caja_bs = 50.00 - 25.00 vueltos = 25.00
        self.assertEqual(self.cierre.total_equivalente_bs, Decimal("25.00"))

        ajustes = list(
            AjusteSupervisora.objects.filter(cierre=self.cierre).order_by("id")
        )
        tipos = [a.tipo for a in ajustes]
        self.assertIn(TipoAjusteChoices.AGREGAR, tipos)
        self.assertIn(TipoAjusteChoices.EDITAR, tipos)
        self.assertIn(TipoAjusteChoices.ELIMINAR, tipos)
        self.assertTrue(any("Movimiento" in a.detalle for a in ajustes))

    def test_novedades_muestra_si_la_caja_fue_ajustada_o_no(self):
        cierre_sin_ajuste = CierreCaja.objects.create(
            caja=self.caja,
            fecha=timezone.localdate(),
            turno="AM",
            nombre_cajera="María López",
            usuario=self.supervisor,
        )
        NovedadCierre.objects.create(
            cierre=cierre_sin_ajuste,
            metodo_pago="EFECTIVO_BS",
            monto=Decimal("25.00"),
            ref="SIN01",
            usuario=self.supervisor,
        )
        NovedadCierre.objects.create(
            cierre=self.cierre,
            metodo_pago="PAGO_MOVIL",
            monto=Decimal("40.00"),
            ref="CON01",
            usuario=self.supervisor,
        )
        AjusteSupervisora.objects.create(
            cierre=self.cierre,
            usuario=self.supervisor,
            tipo=TipoAjusteChoices.EDITAR,
            motivo="Corrección verificada",
            detalle="Transacción #1 | Campos modificados: monto",
        )

        self.client.force_login(self.supervisor)
        resp = self.client.get(reverse("cuadre_caja:novedades"))

        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Caja ajustada")
        self.assertContains(resp, "Sí (1)")
        self.assertContains(resp, ">No<")
        self.assertContains(resp, "Cajas ajustadas (Auditoría)")
        self.assertContains(resp, "Corrección verificada")


# ──────────────────────────────────────────────────────────────────────────────
# 3. Rechazo cuando la caja ya está cerrada
# ──────────────────────────────────────────────────────────────────────────────


class RechazoCajaCerradaTests(TestCase):
    """Un turno cerrado no admite movimientos ni ajustes no autorizados."""

    def setUp(self):
        self.admin = _crear_usuario("rechazo_admin", superuser=True)
        self.supervisor = _crear_usuario(
            "rechazo_supervisor", rol="supervisor_cuadre_caja"
        )
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Rechazos", slug="rechazos"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja rechazos", numero=3
        )

    def _crear_cierre(self, turno="AM", cuadre=""):
        return CierreCaja.objects.create(
            caja=self.caja,
            fecha=timezone.localdate(),
            turno=turno,
            nombre_cajera="Ana Pérez",
            cuadre_si_no=cuadre,
            usuario=self.admin,
        )

    def test_servicio_de_sesion_rechaza_turno_ya_cerrado(self):
        hoy = timezone.localdate()
        self._crear_cierre("AM")

        with self.assertRaises(SesionCerradaError):
            registrar_movimiento_sesion(
                caja=self.caja,
                fecha=hoy,
                turno="AM",
                usuario=self.supervisor,
                nombre_cajera="Ana Pérez",
            )
        self.assertEqual(
            CierreCaja.objects.filter(
                caja=self.caja, fecha=hoy, turno="AM"
            ).count(),
            1,
        )

    def test_endpoint_de_sesion_responde_409_tras_el_cierre(self):
        self._crear_cierre("AM")
        self.client.force_login(self.supervisor)

        respuesta = self.client.post(
            reverse("cuadre_caja:sesion_guardar", args=[self.caja.id, "AM"]),
            data='{"nombre_cajera": "Ana", "transacciones": []}',
            content_type="application/json",
        )

        self.assertEqual(respuesta.status_code, 409)
        self.assertTrue(respuesta.json()["cerrado"])
        self.assertEqual(respuesta.json()["codigo"], "SESION_CERRADA")

    def test_post_de_cierre_duplicado_no_crea_un_segundo_cierre(self):
        self.client.force_login(self.supervisor)
        datos = _post_cierre(
            transacciones=[{"metodo_pago": "EFECTIVO_BS", "monto": "100.00"}]
        )
        url = reverse("cuadre_caja:cerrar_caja", args=[self.caja.id])

        primera = self.client.post(url, datos)
        self.assertEqual(primera.status_code, 302)
        self.assertEqual(CierreCaja.objects.filter(caja=self.caja).count(), 1)

        segunda = self.client.post(url, datos, follow=True)
        self.assertEqual(segunda.status_code, 200)
        self.assertEqual(CierreCaja.objects.filter(caja=self.caja).count(), 1)
        mensajes = [str(m) for m in get_messages(segunda.wsgi_request)]
        self.assertTrue(
            any(
                "ya tiene registrado el turno AM" in mensaje
                or "Ya existe un cierre" in mensaje
                or "ya fue cerrada" in mensaje
                for mensaje in mensajes
            ),
            mensajes,
        )

    def test_aprobacion_tardia_hace_fallar_el_ajuste_sin_escribir(self):
        cierre = self._crear_cierre("PM")
        transaccion = CierreTransaccion.objects.create(
            cierre=cierre,
            metodo_pago="EFECTIVO_BS",
            monto=Decimal("20.00"),
        )
        datos = _post_ajuste(cierre, "Cambio de monto", existentes=[transaccion])
        datos["transacciones-0-monto"] = "999.00"
        formset = _formset_ajuste(cierre, datos)

        # Otro usuario aprueba el cierre después de que el formulario se validó.
        cierre.cuadre_si_no = "SI"
        cierre.save(update_fields=["cuadre_si_no"])

        with self.assertRaises(CierreAprobadoError):
            aplicar_ajuste_cierre(
                cierre_id=cierre.id,
                usuario=self.supervisor,
                motivo="Cambio de monto",
                formset=formset,
            )

        transaccion.refresh_from_db()
        self.assertEqual(transaccion.monto, Decimal("20.00"))
        self.assertFalse(AjusteSupervisora.objects.filter(cierre=cierre).exists())

    def test_endpoint_de_ajuste_aprobado_redirige_sin_cambios(self):
        cierre = self._crear_cierre("PM", cuadre="SI")
        transaccion = CierreTransaccion.objects.create(
            cierre=cierre,
            metodo_pago="EFECTIVO_BS",
            monto=Decimal("20.00"),
        )
        self.client.force_login(self.supervisor)
        datos = _post_ajuste(cierre, "Intento", existentes=[transaccion])
        datos["transacciones-0-monto"] = "999.00"

        respuesta = self.client.post(
            reverse("cuadre_caja:cierre_ajustar", args=[cierre.id]),
            datos,
            follow=True,
        )

        self.assertEqual(respuesta.status_code, 200)
        transaccion.refresh_from_db()
        self.assertEqual(transaccion.monto, Decimal("20.00"))
        mensajes = [str(m) for m in get_messages(respuesta.wsgi_request)]
        self.assertTrue(any("ya fue aprobado" in mensaje for mensaje in mensajes))

    def test_revision_obsoleta_de_la_sesion_se_rechaza(self):
        hoy = timezone.localdate()
        sesion = registrar_movimiento_sesion(
            caja=self.caja,
            fecha=hoy,
            turno="AM",
            usuario=self.supervisor,
            nombre_cajera="Ana Pérez",
            observaciones="primera versión",
        )
        self.assertEqual(sesion.revision, 1)

        with self.assertRaises(ConflictoRevisionError):
            registrar_movimiento_sesion(
                caja=self.caja,
                fecha=hoy,
                turno="AM",
                usuario=self.admin,
                nombre_cajera="Otra persona",
                observaciones="segunda versión",
                revision_cliente=0,
            )

        sesion.refresh_from_db()
        self.assertEqual(sesion.revision, 1)
        self.assertEqual(sesion.nombre_cajera, "Ana Pérez")
        self.assertEqual(sesion.observaciones, "primera versión")

        # Con la revisión correcta el guardado procede y sube la revisión.
        sesion = registrar_movimiento_sesion(
            caja=self.caja,
            fecha=hoy,
            turno="AM",
            usuario=self.supervisor,
            nombre_cajera="Ana Pérez",
            observaciones="segunda versión",
            revision_cliente=sesion.revision,
        )
        self.assertEqual(sesion.revision, 2)
        self.assertEqual(sesion.observaciones, "segunda versión")

    def test_cierre_aprobado_no_se_puede_eliminar(self):
        cierre = self._crear_cierre("AM", cuadre="SI")
        self.client.force_login(self.admin)

        respuesta = self.client.post(
            reverse("cuadre_caja:cierre_eliminar", args=[cierre.id]),
            follow=True,
        )

        self.assertTrue(CierreCaja.objects.filter(pk=cierre.id).exists())
        mensajes = [str(m) for m in get_messages(respuesta.wsgi_request)]
        self.assertTrue(
            any("ya fue aprobado y no puede eliminarse" in m for m in mensajes),
            mensajes,
        )


# ──────────────────────────────────────────────────────────────────────────────
# 4. Concurrencia y bloqueo
# ──────────────────────────────────────────────────────────────────────────────


class ConcurrenciaCierreTests(TransactionTestCase):
    """Escenarios de carrera sobre el cierre y los ajustes.

    Se ejecutan con ``TransactionTestCase`` porque los hilos deben ver las
    escrituras confirmadas por los demás y ``TestCase`` encierra la prueba en
    una transacción que nunca se confirma.
    """

    def setUp(self):
        self.admin = _crear_usuario("concurrencia_admin", superuser=True)
        self.supervisor = _crear_usuario(
            "concurrencia_supervisor", rol="supervisor_cuadre_caja"
        )
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Concurrencia", slug="concurrencia"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja concurrente", numero=4
        )

    def _ejecutar_hilos(self, cantidad, objetivo, timeout=40):
        """Lanza hilos sincronizados con una barrera y devuelve sus resultados."""
        barrera = threading.Barrier(cantidad)
        resultados = []
        candado = threading.Lock()

        def envoltura(indice):
            connections.close_all()
            try:
                barrera.wait(timeout=15)
                objetivo(indice)
            except Exception as exc:  # se reporta como resultado, no se oculta
                with candado:
                    resultados.append(("excepcion", type(exc).__name__, str(exc)))
            finally:
                connections.close_all()

        hilos = [
            threading.Thread(target=envoltura, args=(indice,), daemon=True)
            for indice in range(cantidad)
        ]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join(timeout)
        vivos = [hilo for hilo in hilos if hilo.is_alive()]
        self.assertFalse(vivos, "Quedaron hilos bloqueados")
        return resultados

    @skipUnlessDBFeature("has_select_for_update")
    def test_cierres_simultaneos_solo_registran_uno(self):
        hoy = timezone.localdate()
        sesion = abrir_o_obtener_sesion(
            caja=self.caja,
            fecha=hoy,
            turno="AM",
            usuario=self.admin,
        )
        cantidad = 4
        # Se validan los formularios antes de la carrera: así todos los hilos
        # llegan al servicio con datos válidos y la decisión depende del lock.
        formularios = [
            _formularios_cierre(
                self.caja,
                _post_cierre(
                    transacciones=[
                        {"metodo_pago": "EFECTIVO_BS", "monto": "100.00"}
                    ]
                ),
                instance=sesion,
            )
            for _ in range(cantidad)
        ]
        resultados = []

        def objetivo(indice):
            cierre_form, egresos_fs, trans_fs, imagenes_fs = formularios[indice]
            try:
                cierre = cerrar_sesion_caja(
                    cierre_id=sesion.id,
                    usuario=self.admin,
                    cierre_form=cierre_form,
                    egresos_formset=egresos_fs,
                    transacciones_formset=trans_fs,
                    imagenes_formset=imagenes_fs,
                )
                resultados.append(("ok", cierre.id))
            except SesionCerradaError:
                resultados.append(("cerrada", None))

        errores = self._ejecutar_hilos(cantidad, objetivo)

        self.assertEqual(errores, [], errores)
        exitos = [r for r in resultados if r[0] == "ok"]
        rechazos = [r for r in resultados if r[0] == "cerrada"]
        self.assertEqual(len(exitos), 1, resultados)
        self.assertEqual(len(rechazos), cantidad - 1, resultados)

        cierres = CierreCaja.objects.filter(caja=self.caja, fecha=hoy, turno="AM")
        self.assertEqual(cierres.count(), 1)
        self.assertEqual(cierres.get().transacciones.count(), 1)
        self.assertEqual(
            CierreTransaccion.objects.filter(cierre__caja=self.caja).count(), 1
        )

    @skipUnlessDBFeature("has_select_for_update")
    def test_movimiento_espera_al_cierre_y_luego_es_rechazado(self):
        hoy = timezone.localdate()
        sesion = CierreCaja.objects.create(
            caja=self.caja,
            fecha=hoy,
            turno="AM",
            usuario=self.supervisor,
            nombre_cajera="Ana Pérez",
            estado=EstadoSesionChoices.ABIERTA,
        )
        listo = threading.Event()
        resultado = []

        def mover():
            connections.close_all()
            try:
                listo.set()
                registrar_movimiento_sesion(
                    caja=self.caja,
                    fecha=hoy,
                    turno="AM",
                    usuario=self.supervisor,
                    nombre_cajera="Ana Pérez",
                    observaciones="movimiento durante el cierre",
                )
                resultado.append("ok")
            except SesionCerradaError:
                resultado.append("cerrada")
            except Exception as exc:
                resultado.append(f"error:{type(exc).__name__}")
            finally:
                connections.close_all()

        with transaction.atomic():
            # Se bloquea la sesión abierta, igual que hace el cierre real.
            sesion_bloqueada = CierreCaja.objects.select_for_update().get(pk=sesion.pk)
            hilo = threading.Thread(target=mover, daemon=True)
            hilo.start()
            self.assertTrue(listo.wait(timeout=5))

            # Mientras el lock está tomado, el movimiento no debe completarse.
            time.sleep(0.5)
            self.assertEqual(resultado, [])

            sesion_bloqueada.estado = EstadoSesionChoices.CERRADA
            sesion_bloqueada.cerrado_por = self.admin
            sesion_bloqueada.cerrado_en = timezone.now()
            sesion_bloqueada.save(update_fields=["estado", "cerrado_por", "cerrado_en"])

        hilo.join(timeout=15)
        self.assertFalse(hilo.is_alive())
        self.assertEqual(resultado, ["cerrada"])

        # El rechazo no altera la sesión cerrada ni crea una nueva.
        sesion.refresh_from_db()
        self.assertEqual(sesion.observaciones, "")
        self.assertEqual(sesion.estado, EstadoSesionChoices.CERRADA)
        self.assertEqual(
            CierreCaja.objects.filter(caja=self.caja, fecha=hoy, turno="AM").count(), 1
        )

    @skipUnlessDBFeature("has_select_for_update")
    def test_ajustes_simultaneos_se_serializan_y_auditan_todos(self):
        cierre = CierreCaja.objects.create(
            caja=self.caja,
            fecha=timezone.localdate(),
            turno="PM",
            nombre_cajera="Ana Pérez",
            fondo_caja_bs=Decimal("0.00"),
            usuario=self.supervisor,
        )
        cantidad = 3
        nuevos = [
            {"metodo_pago": "EFECTIVO_BS", "monto": "10.00", "ref": "1"},
            {"metodo_pago": "PUNTO_VENTA", "monto": "20.00", "ref": "2"},
            {"metodo_pago": "EFECTIVO_USD", "monto": "5.00", "ref": "3"},
        ]
        formsets = [
            _formset_ajuste(
                cierre,
                _post_ajuste(cierre, f"Ajuste concurrente {indice}", nuevas=[fila]),
            )
            for indice, fila in enumerate(nuevos)
        ]
        resultados = []

        def objetivo(indice):
            try:
                aplicar_ajuste_cierre(
                    cierre_id=cierre.id,
                    usuario=self.supervisor,
                    motivo=f"Ajuste concurrente {indice}",
                    formset=formsets[indice],
                )
                resultados.append("ok")
            except Exception as exc:
                resultados.append(f"error:{type(exc).__name__}")

        errores = self._ejecutar_hilos(cantidad, objetivo)

        self.assertEqual(errores, [], errores)
        self.assertEqual(resultados, ["ok"] * cantidad, resultados)
        cierre.refresh_from_db()
        self.assertEqual(cierre.transacciones.count(), cantidad)
        self.assertEqual(
            cierre.total_bs, Decimal("30.00")
        )
        self.assertEqual(cierre.total_usd, Decimal("5.00"))
        self.assertEqual(
            AjusteSupervisora.objects.filter(
                cierre=cierre, tipo=TipoAjusteChoices.AGREGAR
            ).count(),
            cantidad,
        )


class RolesRestringidosTests(TestCase):
    """Verifica el aislamiento de los roles historial_abonos y abonos_estadisticas_nino."""

    def setUp(self):
        self.usuario_historial_abonos = _crear_usuario(
            "rol_historial_abonos", rol="historial_abonos"
        )
        self.usuario_abonos_nino = _crear_usuario(
            "rol_abonos_nino", rol="abonos_estadisticas_nino"
        )
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Depto Roles", slug="depto-roles"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja Roles", numero=9
        )
        self.cierre = CierreCaja.objects.create(
            caja=self.caja,
            fecha=timezone.localdate(),
            turno="AM",
            nombre_cajera="Ana Pérez",
            usuario=self.usuario_historial_abonos,
        )

    def test_rol_historial_abonos_solo_ve_historial_y_abonos_fiesta(self):
        self.client.force_login(self.usuario_historial_abonos)

        hub = self.client.get(reverse("hub"))
        self.assertEqual(hub.status_code, 200)
        self.assertContains(hub, "Historial Cuadre de Caja")
        self.assertContains(hub, "Abonos de Fiesta")
        self.assertNotContains(hub, "Control Inventario")
        self.assertNotContains(hub, "Control Niño")

        resp_historial = self.client.get(reverse("cuadre_caja:historial"))
        self.assertEqual(resp_historial.status_code, 200)
        self.assertNotContains(resp_historial, "Ajuste caja")

        resp_detalle = self.client.get(
            reverse("cuadre_caja:cierre_detalle", args=[self.cierre.id])
        )
        self.assertEqual(resp_detalle.status_code, 200)

        resp_abonos = self.client.get(reverse("parque:lista_abonos"))
        self.assertEqual(resp_abonos.status_code, 200)

        # Vistas bloqueadas
        for url in (
            reverse("cuadre_caja:index"),
            reverse("cuadre_caja:reportes"),
            reverse("cuadre_caja:cierre_ajustar", args=[self.cierre.id]),
            reverse("parque:calendario"),
            reverse("control_nino:estadisticas_control_ninos"),
        ):
            self.assertEqual(self.client.get(url).status_code, 302, url)

    def test_rol_abonos_estadisticas_nino_solo_ve_abonos_y_estadisticas(self):
        self.client.force_login(self.usuario_abonos_nino)

        hub = self.client.get(reverse("hub"))
        self.assertEqual(hub.status_code, 200)
        self.assertContains(hub, "Abonos de Fiesta")
        self.assertContains(hub, "Estadísticas Control Niño")
        self.assertNotContains(hub, "Control Inventario")
        self.assertNotContains(hub, "Cuadre de Caja")

        resp_abonos = self.client.get(reverse("parque:lista_abonos"))
        self.assertEqual(resp_abonos.status_code, 200)

        resp_estadisticas = self.client.get(
            reverse("control_nino:estadisticas_control_ninos")
        )
        self.assertEqual(resp_estadisticas.status_code, 200)

        # Vistas bloqueadas
        for url in (
            reverse("cuadre_caja:historial"),
            reverse("cuadre_caja:index"),
            reverse("parque:calendario"),
            reverse("control_nino:lista_control_ninos"),
        ):
            self.assertEqual(self.client.get(url).status_code, 302, url)


class MovimientoFondoCuadreTests(TestCase):
    """Verifica la casilla Fondo en Movimientos de caja (solo monto y resta al cuadre)."""

    def setUp(self):
        self.usuario = _crear_usuario("fondo_cajera", rol="cuadre_caja")
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Depto Fondo", slug="depto-fondo"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja Fondo", numero=10
        )

    def test_fondo_en_movimientos_solo_pide_monto_y_resta_al_cuadre(self):
        self.client.force_login(self.usuario)
        url = reverse("cuadre_caja:cerrar_caja", args=[self.caja.id])

        resp_get = self.client.get(url)
        self.assertEqual(resp_get.status_code, 200)
        self.assertContains(resp_get, "Fondo")
        self.assertContains(resp_get, "plantilla-egreso-fondo")
        self.assertContains(resp_get, 'data-tipo="FONDO"')

        datos = _post_cierre(
            tasa="40.00",
            fondo_caja_bs="0.00",
            transacciones=[{"metodo_pago": "EFECTIVO_BS", "monto": "200.00"}],
            egresos=[
                {"tipo": "EGRESO", "monto": "30.00", "moneda": "BS"},
                {"tipo": "FONDO", "monto": "20.00", "moneda": "BS"},
            ],
        )
        resp_post = self.client.post(url, datos)
        self.assertEqual(resp_post.status_code, 302)

        cierre = CierreCaja.objects.get(caja=self.caja, turno="AM")
        self.assertEqual(cierre.total_bs, Decimal("200.00"))
        # 30.00 (EGRESO) + 20.00 (FONDO) = 50.00 que restan al cuadre
        self.assertEqual(cierre.total_vueltos_bs, Decimal("50.00"))
        self.assertEqual(cierre.total_equivalente_bs, Decimal("150.00"))

    def test_ajuste_de_cuadre_permite_agregar_fondo_y_resta_al_cuadre(self):
        supervisor = _crear_usuario("fondo_supervisor", rol="supervisor_cuadre_caja")
        cierre = CierreCaja.objects.create(
            caja=self.caja,
            fecha=timezone.localdate(),
            turno="PM",
            nombre_cajera="Ana Pérez",
            total_bs=Decimal("100.00"),
            usuario=supervisor,
        )
        CierreTransaccion.objects.create(
            cierre=cierre,
            metodo_pago="EFECTIVO_BS",
            monto=Decimal("100.00"),
        )
        self.client.force_login(supervisor)

        get_resp = self.client.get(reverse("cuadre_caja:cierre_ajustar", args=[cierre.id]))
        self.assertEqual(get_resp.status_code, 200)
        self.assertContains(get_resp, "btn-agregar-fondo")
        self.assertContains(get_resp, "FONDO")

        datos = _post_ajuste(cierre, "Agregar fondo en ajuste")
        datos.update(_management("egresos", 1, initial=0, max_num=1000))
        datos.update(
            {
                "egresos-0-tipo": "FONDO",
                "egresos-0-moneda": "BS",
                "egresos-0-monto": "35.00",
            }
        )
        post_resp = self.client.post(
            reverse("cuadre_caja:cierre_ajustar", args=[cierre.id]), datos
        )
        self.assertEqual(post_resp.status_code, 302)

        cierre.refresh_from_db()
        self.assertEqual(cierre.total_vueltos_bs, Decimal("35.00"))
        self.assertEqual(cierre.total_equivalente_bs, Decimal("65.00"))
        self.assertTrue(
            AjusteSupervisora.objects.filter(
                cierre=cierre, tipo=TipoAjusteChoices.AGREGAR, detalle__icontains="Fondo"
            ).exists()
        )


class RevisionBancoTests(TestCase):
    """Verifica que Revisión de banco incluya pago móvil, transferencias y egresos."""

    def setUp(self):
        self.admin = _crear_usuario("rev_admin", superuser=True)
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Depto Rev", slug="depto-rev"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja Rev", numero=11
        )
        self.cierre = CierreCaja.objects.create(
            caja=self.caja,
            fecha=timezone.localdate(),
            turno="AM",
            nombre_cajera="Ana Pérez",
            usuario=self.admin,
        )

    def test_revision_banco_devuelve_pago_movil_transferencias_y_egresos(self):
        pm = CierreTransaccion.objects.create(
            cierre=self.cierre,
            metodo_pago="PAGO_MOVIL",
            banco="Banesco",
            monto=Decimal("100.00"),
            ref="111",
        )
        transf = CierreTransaccion.objects.create(
            cierre=self.cierre,
            metodo_pago="TRANSFERENCIA",
            banco="Mercantil",
            monto=Decimal("250.00"),
            ref="222",
        )
        CierreTransaccion.objects.create(
            cierre=self.cierre,
            metodo_pago="EFECTIVO_BS",
            monto=Decimal("50.00"),
        )
        EgresoCierre.objects.create(
            cierre=self.cierre,
            tipo="EGRESO",
            banco="Banesco",
            moneda="BS",
            monto=Decimal("40.00"),
            referencia="333",
        )
        egreso = EgresoCierre.objects.get(cierre=self.cierre, referencia="333")

        self.client.force_login(self.admin)
        resp = self.client.get(
            reverse("cuadre_caja:revision_pago_movil", args=[self.cierre.id])
        )
        self.assertEqual(resp.status_code, 200)
        datos = resp.json()
        self.assertEqual(datos["cantidad"], 2)
        self.assertEqual(datos["total"], 350.0)
        self.assertEqual(
            [t["metodo_pago"] for t in datos["transacciones"]],
            ["PAGO_MOVIL", "TRANSFERENCIA"],
        )
        self.assertEqual(datos["cantidad_egresos"], 1)
        self.assertEqual(datos["total_egresos"], 40.0)
        self.assertEqual(datos["egresos"][0]["referencia"], "333")
        self.assertEqual(datos["egresos"][0]["confirmado_banco"], "")

        # También permite confirmar transferencias y vueltos de caja desde el modal.
        conf_pm = self.client.post(
            reverse("cuadre_caja:pago_movil_confirmar", args=[pm.id]),
            {"confirmado": "SI"},
        )
        conf_transf = self.client.post(
            reverse("cuadre_caja:pago_movil_confirmar", args=[transf.id]),
            {"confirmado": "NO"},
        )
        conf_egreso = self.client.post(
            reverse("cuadre_caja:egreso_cierre_confirmar", args=[egreso.id]),
            {"confirmado": "SI"},
        )
        self.assertEqual(conf_pm.status_code, 200)
        self.assertEqual(conf_transf.status_code, 200)
        self.assertEqual(conf_egreso.status_code, 200)
        transf.refresh_from_db()
        egreso.refresh_from_db()
        self.assertEqual(transf.confirmado_banco, "NO")
        self.assertEqual(egreso.confirmado_banco, "SI")

        # Mientras haya algún elemento en NO o pendiente, la fila no aparece en verde.
        hist_pendiente = self.client.get(reverse("cuadre_caja:historial"))
        self.assertEqual(hist_pendiente.status_code, 200)
        self.assertNotContains(hist_pendiente, '<tr class="table-success">')

        # Al confirmar todos en SI, la caja/turno se marca en verde en el historial.
        self.client.post(
            reverse("cuadre_caja:pago_movil_confirmar", args=[transf.id]),
            {"confirmado": "SI"},
        )
        hist_verde = self.client.get(reverse("cuadre_caja:historial"))
        self.assertEqual(hist_verde.status_code, 200)
        self.assertContains(hist_verde, '<tr class="table-success">')
        self.assertContains(hist_verde, "Banco revisado")


class NotasSelectPagoMovilTransferenciaTests(TestCase):
    """Verifica el select de notas (Sí, 01..04) en Pago Móvil y Transferencia."""

    def setUp(self):
        self.cajera = _crear_usuario("nota_cajera", rol="cuadre_caja")
        self.supervisor = _crear_usuario("nota_super", rol="supervisor_cuadre_caja")
        self.admin = _crear_usuario("nota_admin", rol="admin")
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Depto Notas", slug="depto-notas"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja Notas", numero=12
        )

    def test_cerrar_caja_renderiza_select_notas_y_guarda_opcion_e_ignora_vacias(self):
        url = reverse("cuadre_caja:cerrar_caja", args=[self.caja.id])

        # Cajera ve Confirmado y Confirmado por deshabilitados.
        self.client.force_login(self.cajera)
        resp_get_cajera = self.client.get(url)
        self.assertEqual(resp_get_cajera.status_code, 200)
        self.assertContains(resp_get_cajera, '<option value="NO" selected>No</option>')
        self.assertContains(resp_get_cajera, '<option value="" selected>No confirmado</option>')
        self.assertContains(resp_get_cajera, '<option value="Barbara">Barbara</option>')
        self.assertContains(resp_get_cajera, '<option value="Darling">Darling</option>')
        self.assertContains(resp_get_cajera, 'disabled')

        # Supervisora puede editar el nombre "confirmado por" pero no el estado
        # "Confirmado" del banco: ese queda en su valor por defecto (No) para
        # filas nuevas, sin derivarse automáticamente del nombre.
        self.client.force_login(self.supervisor)
        resp_get_sup = self.client.get(url)
        self.assertEqual(resp_get_sup.status_code, 200)
        self.assertTrue(resp_get_sup.context["confirmado_por_bloqueado"])
        self.assertContains(resp_get_sup, 'plantilla-confirmacion-banco')
        html_sup = resp_get_sup.content.decode()
        tag_conf_sup = re.search(
            r'<select[^>]*name="transacciones-\d+-confirmado_banco"[^>]*>', html_sup
        ).group(0)
        self.assertIn("disabled", tag_conf_sup)

        # La supervisora habilita la selección de «Confirmado por» con su clave.
        desbloqueo = self.client.post(
            reverse("cuadre_caja:desbloquear_confirmado_por", args=[self.caja.id]),
            {"clave": "clave123"},
        )
        self.assertEqual(desbloqueo.status_code, 200)
        self.assertTrue(desbloqueo.json()["ok"])
        resp_get_sup = self.client.get(url)
        self.assertFalse(resp_get_sup.context["confirmado_por_bloqueado"])

        datos = _post_cierre(
            transacciones=[
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Banesco",
                    "monto": "100.00",
                    "ref": "1234",
                    "notas": "ok pm",
                    "confirmado_por": "Maria",
                },
                {
                    "metodo_pago": "TRANSFERENCIA",
                    "banco": "Mercantil",
                    "monto": "50.00",
                    "ref": "5678",
                    "notas": "",
                    "confirmado_por": "",
                },
                {
                    "metodo_pago": "CASHEA",
                    "banco": "",
                    "monto": "25.00",
                    "ref": "9999",
                    "notas": "",
                    "confirmado_por": "Barbara",
                },
                {
                    "metodo_pago": "ZELLE",
                    "banco": "",
                    "monto": "40.00",
                    "ref": "8888",
                    "notas": "",
                    "confirmado_por": "Olimar",
                },
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "",
                    "monto": "",
                    "ref": "",
                    "notas": "",
                    "confirmado_por": "",
                },
            ]
        )
        resp_post = self.client.post(url, datos)
        self.assertEqual(resp_post.status_code, 302)

        cierre = CierreCaja.objects.get(caja=self.caja, turno="AM")
        self.assertEqual(cierre.transacciones.count(), 4)
        pm = cierre.transacciones.get(metodo_pago="PAGO_MOVIL")
        self.assertEqual(pm.notas, "ok pm")
        self.assertEqual(pm.confirmado_banco, "NO")
        self.assertEqual(pm.confirmado_por, "Maria")

        tr = cierre.transacciones.get(metodo_pago="TRANSFERENCIA")
        self.assertEqual(tr.confirmado_banco, "NO")
        self.assertEqual(tr.confirmado_por, "")

        ca = cierre.transacciones.get(metodo_pago="CASHEA")
        self.assertEqual(ca.confirmado_banco, "NO")
        self.assertEqual(ca.confirmado_por, "Barbara")

        ze = cierre.transacciones.get(metodo_pago="ZELLE")
        self.assertEqual(ze.confirmado_banco, "NO")
        self.assertEqual(ze.confirmado_por, "Olimar")

    def test_solo_admin_puede_cambiar_el_confirmado_del_banco(self):
        url = reverse("cuadre_caja:cerrar_caja", args=[self.caja.id])

        # Admin ve el select habilitado.
        self.client.force_login(self.admin)
        resp_admin = self.client.get(url)
        self.assertEqual(resp_admin.status_code, 200)
        tag_conf_admin = re.search(
            r'<select[^>]*name="transacciones-\d+-confirmado_banco"[^>]*>',
            resp_admin.content.decode(),
        ).group(0)
        self.assertNotIn("disabled", tag_conf_admin)

        datos = _post_cierre(
            transacciones=[
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Banesco",
                    "monto": "100.00",
                    "ref": "1234",
                    "notas": "",
                    "confirmado_banco": "SI",
                    "confirmado_por": "",
                },
                {
                    "metodo_pago": "TRANSFERENCIA",
                    "banco": "Mercantil",
                    "monto": "50.00",
                    "ref": "5678",
                    "notas": "",
                    "confirmado_banco": "NO",
                    "confirmado_por": "Maria",
                },
            ]
        )
        resp_post = self.client.post(url, datos)
        self.assertEqual(resp_post.status_code, 302)

        cierre = CierreCaja.objects.get(caja=self.caja, turno="AM")
        pm = cierre.transacciones.get(metodo_pago="PAGO_MOVIL")
        self.assertEqual(pm.confirmado_banco, "SI")
        self.assertEqual(pm.confirmado_por, "")

        tr = cierre.transacciones.get(metodo_pago="TRANSFERENCIA")
        self.assertEqual(tr.confirmado_banco, "NO")
        self.assertEqual(tr.confirmado_por, "Maria")

    def test_supervisor_sin_clave_no_cambia_el_confirmado_por(self):
        url = reverse("cuadre_caja:cerrar_caja", args=[self.caja.id])
        self.client.force_login(self.supervisor)

        datos = _post_cierre(
            transacciones=[
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Banesco",
                    "monto": "100.00",
                    "ref": "1234",
                    "notas": "",
                    "confirmado_por": "Maria",
                },
            ]
        )
        respuesta = self.client.post(url, datos)
        self.assertEqual(respuesta.status_code, 302)

        cierre = CierreCaja.objects.get(caja=self.caja, turno="AM")
        pm = cierre.transacciones.get(metodo_pago="PAGO_MOVIL")
        self.assertEqual(pm.confirmado_por, "")

    def test_supervisor_no_puede_desbloquear_con_clave_incorrecta(self):
        self.client.force_login(self.supervisor)
        url = reverse("cuadre_caja:desbloquear_confirmado_por", args=[self.caja.id])

        respuesta = self.client.post(url, {"clave": "incorrecta"})

        self.assertEqual(respuesta.status_code, 400)
        self.assertFalse(respuesta.json()["ok"])
        cuadre = self.client.get(
            reverse("cuadre_caja:cerrar_caja", args=[self.caja.id])
        )
        self.assertTrue(cuadre.context["confirmado_por_bloqueado"])

    def test_solo_cambia_el_confirmado_por_de_las_lineas_desbloqueadas(self):
        self.client.force_login(self.supervisor)
        sesion = abrir_o_obtener_sesion(
            caja=self.caja, fecha=timezone.localdate(), turno="AM",
            usuario=self.supervisor,
        )
        CierreTransaccion.objects.create(
            cierre=sesion, metodo_pago="PAGO_MOVIL", banco="Banesco",
            monto=Decimal("100.00"), ref="1234", confirmado_banco="NO",
            confirmado_por="Barbara",
        )
        CierreTransaccion.objects.create(
            cierre=sesion, metodo_pago="TRANSFERENCIA", banco="Mercantil",
            monto=Decimal("50.00"), ref="5678", confirmado_banco="NO",
            confirmado_por="Barbara",
        )
        self.client.post(
            reverse("cuadre_caja:desbloquear_confirmado_por", args=[self.caja.id]),
            {"clave": "clave123"},
        )

        datos = _post_cierre(
            transacciones=[
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Banesco",
                    "monto": "100.00",
                    "ref": "1234",
                    "confirmado_por": "Maria",
                    "confirmado_por_habilitado": "1",
                },
                {
                    "metodo_pago": "TRANSFERENCIA",
                    "banco": "Mercantil",
                    "monto": "50.00",
                    "ref": "5678",
                    "confirmado_por": "Olimar",
                    "confirmado_por_habilitado": "0",
                },
            ]
        )
        respuesta = self.client.post(
            reverse("cuadre_caja:cerrar_caja", args=[self.caja.id]), datos
        )
        self.assertEqual(respuesta.status_code, 302)

        cierre = CierreCaja.objects.get(caja=self.caja, turno="AM")
        self.assertEqual(
            cierre.transacciones.get(metodo_pago="PAGO_MOVIL").confirmado_por,
            "Maria",
        )
        self.assertEqual(
            cierre.transacciones.get(metodo_pago="TRANSFERENCIA").confirmado_por,
            "Barbara",
        )


class CajeraNoModificaConfirmacionesTests(TestCase):
    """Con el cuadre abierto la cajera no puede tocar las confirmaciones."""

    def setUp(self):
        self.cajera = _crear_usuario("cajera_confirmaciones", rol="cuadre_caja")
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Depto confirmaciones", slug="depto-confirmaciones"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento, nombre="Caja confirmaciones", numero=31
        )
        self.hoy = timezone.localdate()
        self.sesion = abrir_o_obtener_sesion(
            caja=self.caja, fecha=self.hoy, turno="AM", usuario=self.cajera
        )
        self.tx_confirmada = CierreTransaccion.objects.create(
            cierre=self.sesion,
            metodo_pago="PAGO_MOVIL",
            banco="Banesco",
            monto=Decimal("100.00"),
            ref="1234",
            confirmado_banco="SI",
            confirmado_por="Maria",
        )
        # Confirmación marcada desde la revisión de banco: SI pero sin nombre.
        self.tx_modal = CierreTransaccion.objects.create(
            cierre=self.sesion,
            metodo_pago="TRANSFERENCIA",
            banco="Mercantil",
            monto=Decimal("50.00"),
            ref="5678",
            confirmado_banco="SI",
            confirmado_por="",
        )
        self.egreso = EgresoCierre.objects.create(
            cierre=self.sesion,
            tipo="EGRESO",
            banco="Banesco",
            moneda="BS",
            monto=Decimal("40.00"),
            referencia="999",
            confirmado_banco="SI",
        )
        self.client.force_login(self.cajera)

    def _tx(self, ref):
        return CierreTransaccion.objects.get(cierre=self.sesion, ref=ref)

    def test_autosave_conserva_confirmaciones_y_no_permite_crear_nuevas(self):
        payload = {
            "nombre_cajera": "Cajera de prueba",
            "transacciones": [
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Banesco",
                    "monto": "100.00",
                    "ref": "1234",
                    "notas": "",
                    "confirmado_banco": "NO",
                    "confirmado_por": "",
                },
                {
                    "metodo_pago": "TRANSFERENCIA",
                    "banco": "Mercantil",
                    "monto": "50.00",
                    "ref": "5678",
                    "notas": "",
                    "confirmado_banco": "NO",
                    "confirmado_por": "",
                },
                # Intento de confirmar un método que no usa banco.
                {
                    "metodo_pago": "EFECTIVO_BS",
                    "banco": "",
                    "monto": "25.00",
                    "ref": "",
                    "notas": "",
                    "confirmado_banco": "SI",
                    "confirmado_por": "Barbara",
                },
                # Intento de confirmar una fila nueva.
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Venezuela",
                    "monto": "10.00",
                    "ref": "777",
                    "notas": "",
                    "confirmado_banco": "SI",
                    "confirmado_por": "Barbara",
                },
            ],
            "movimientos": [
                {
                    "tipo": "EGRESO",
                    "moneda": "BS",
                    "monto": "40.00",
                    "banco": "Banesco",
                    "referencia": "999",
                    "motivo": "Vuelto del turno",
                    "confirmado_por": "Barbara",
                }
            ],
            "novedades": [],
        }

        respuesta = self.client.post(
            reverse("cuadre_caja:sesion_guardar", args=[self.caja.id, "AM"]),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(respuesta.status_code, 200, respuesta.content)

        self.sesion.refresh_from_db()
        self.assertEqual(self.sesion.estado, EstadoSesionChoices.ABIERTA)

        confirmada = self._tx("1234")
        self.assertEqual(confirmada.confirmado_banco, "SI")
        self.assertEqual(confirmada.confirmado_por, "Maria")

        modal = self._tx("5678")
        self.assertEqual(modal.confirmado_banco, "SI")
        self.assertEqual(modal.confirmado_por, "")

        efectivo = self._tx("")
        self.assertEqual(efectivo.confirmado_banco, "")
        self.assertEqual(efectivo.confirmado_por, "")

        nueva = self._tx("777")
        self.assertEqual(nueva.confirmado_banco, "NO")
        self.assertEqual(nueva.confirmado_por, "")

        egreso = EgresoCierre.objects.get(cierre=self.sesion, referencia="999")
        self.assertEqual(egreso.confirmado_banco, "SI")
        # La cajera no puede cambiar el nombre del vuelto, pero sí su motivo.
        self.assertEqual(egreso.confirmado_por, "")
        self.assertEqual(egreso.motivo, "Vuelto del turno")

    def test_cierre_conserva_confirmaciones_y_descarta_las_enviadas(self):
        datos = _post_cierre(
            transacciones=[
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Banesco",
                    "monto": "100.00",
                    "ref": "1234",
                    "confirmado_banco": "SI",
                    "confirmado_por": "Barbara",
                },
                {
                    "metodo_pago": "TRANSFERENCIA",
                    "banco": "Mercantil",
                    "monto": "50.00",
                    "ref": "5678",
                    "confirmado_banco": "SI",
                    "confirmado_por": "Barbara",
                },
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Venezuela",
                    "monto": "10.00",
                    "ref": "777",
                    "confirmado_banco": "SI",
                    "confirmado_por": "Barbara",
                },
            ],
            egresos=[
                {
                    "tipo": "EGRESO",
                    "banco": "Banesco",
                    "moneda": "BS",
                    "monto": "40.00",
                    "referencia": "999",
                }
            ],
        )

        respuesta = self.client.post(
            reverse("cuadre_caja:cerrar_caja_turno", args=[self.caja.id, "AM"]),
            datos,
        )
        self.assertEqual(respuesta.status_code, 302, respuesta.content)

        self.sesion.refresh_from_db()
        self.assertEqual(self.sesion.estado, EstadoSesionChoices.CERRADA)

        confirmada = self._tx("1234")
        self.assertEqual(confirmada.confirmado_banco, "SI")
        self.assertEqual(confirmada.confirmado_por, "Maria")

        modal = self._tx("5678")
        self.assertEqual(modal.confirmado_banco, "SI")
        self.assertEqual(modal.confirmado_por, "")

        nueva = self._tx("777")
        self.assertEqual(nueva.confirmado_banco, "NO")
        self.assertEqual(nueva.confirmado_por, "")

        egreso = EgresoCierre.objects.get(cierre=self.sesion, referencia="999")
        self.assertEqual(egreso.confirmado_banco, "SI")

    def test_cierre_guarda_el_motivo_del_vuelto_y_conserva_el_nombre(self):
        datos = _post_cierre(
            transacciones=[{"metodo_pago": "EFECTIVO_BS", "monto": "100.00"}],
            egresos=[
                {
                    "tipo": "EGRESO",
                    "banco": "Banesco",
                    "moneda": "BS",
                    "monto": "40.00",
                    "referencia": "999",
                    "motivo": "Cambio de turno",
                    "confirmado_por": "Barbara",
                }
            ],
        )
        respuesta = self.client.post(
            reverse("cuadre_caja:cerrar_caja_turno", args=[self.caja.id, "AM"]),
            datos,
        )
        self.assertEqual(respuesta.status_code, 302, respuesta.content)

        egreso = EgresoCierre.objects.get(cierre=self.sesion, referencia="999")
        self.assertEqual(egreso.motivo, "Cambio de turno")
        self.assertEqual(egreso.confirmado_banco, "SI")
        # El nombre enviado por la cajera se descarta.
        self.assertEqual(egreso.confirmado_por, "")

    def test_cajera_no_puede_cambiar_el_cuadre(self):
        self.sesion.cuadre_si_no = "SI"
        self.sesion.save(update_fields=["cuadre_si_no"])

        respuesta = self.client.post(
            reverse("cuadre_caja:cierre_cuadre_actualizar", args=[self.sesion.id]),
            {"cuadre": "NO"},
        )
        self.assertEqual(respuesta.status_code, 302)

        self.sesion.refresh_from_db()
        self.assertEqual(self.sesion.cuadre_si_no, "SI")


class ConfirmadoBancoAutosaveTests(TestCase):
    """El autoguardado solo cambia "Confirmado" si el usuario es admin/soporte."""

    def setUp(self):
        self.departamento = Departamento.objects.create(
            sucursal=_sucursal_prueba(),
            nombre="Depto confirmado autosave", slug="depto-confirmado-autosave"
        )
        self.caja = Caja.objects.create(sucursal=_sucursal_prueba(),
            departamento=self.departamento,
            nombre="Caja confirmado autosave",
            numero=32,
        )
        self.hoy = timezone.localdate()

    def _payload(self, confirmado_banco):
        return {
            "nombre_cajera": "Cajera de prueba",
            "transacciones": [
                {
                    "metodo_pago": "PAGO_MOVIL",
                    "banco": "Banesco",
                    "monto": "100.00",
                    "ref": "1234",
                    "notas": "",
                    "confirmado_banco": confirmado_banco,
                    "confirmado_por": "Maria",
                    "confirmado_por_habilitado": True,
                }
            ],
            "movimientos": [],
            "novedades": [],
        }

    def _post(self, usuario, confirmado_banco):
        abrir_o_obtener_sesion(
            caja=self.caja, fecha=self.hoy, turno="AM", usuario=usuario
        )
        self.client.force_login(usuario)
        self.client.post(
            reverse("cuadre_caja:desbloquear_confirmado_por", args=[self.caja.id]),
            {"clave": "clave123"},
        )
        return self.client.post(
            reverse("cuadre_caja:sesion_guardar", args=[self.caja.id, "AM"]),
            data=json.dumps(self._payload(confirmado_banco)),
            content_type="application/json",
        )

    def test_admin_puede_cambiar_el_confirmado_desde_autosave(self):
        admin = _crear_usuario("autosave_admin", rol="admin")
        respuesta = self._post(admin, "SI")
        self.assertEqual(respuesta.status_code, 200, respuesta.content)

        transaccion = CierreTransaccion.objects.get(
            cierre__caja=self.caja, ref="1234"
        )
        self.assertEqual(transaccion.confirmado_banco, "SI")
        self.assertEqual(transaccion.confirmado_por, "Maria")

    def test_supervisor_conserva_el_confirmado_pero_edita_el_nombre(self):
        supervisor = _crear_usuario("autosave_super", rol="supervisor_cuadre_caja")
        sesion = abrir_o_obtener_sesion(
            caja=self.caja, fecha=self.hoy, turno="AM", usuario=supervisor
        )
        CierreTransaccion.objects.create(
            cierre=sesion,
            metodo_pago="PAGO_MOVIL",
            banco="Banesco",
            monto=Decimal("100.00"),
            ref="1234",
            confirmado_banco="SI",
            confirmado_por="Barbara",
        )

        respuesta = self._post(supervisor, "NO")
        self.assertEqual(respuesta.status_code, 200, respuesta.content)

        transaccion = CierreTransaccion.objects.get(
            cierre__caja=self.caja, ref="1234"
        )
        self.assertEqual(transaccion.confirmado_banco, "SI")
        self.assertEqual(transaccion.confirmado_por, "Maria")

    def test_supervisor_sin_clave_no_cambia_el_nombre_desde_autosave(self):
        supervisor = _crear_usuario(
            "autosave_super_bloqueado", rol="supervisor_cuadre_caja"
        )
        sesion = abrir_o_obtener_sesion(
            caja=self.caja, fecha=self.hoy, turno="AM", usuario=supervisor
        )
        CierreTransaccion.objects.create(
            cierre=sesion,
            metodo_pago="PAGO_MOVIL",
            banco="Banesco",
            monto=Decimal("100.00"),
            ref="1234",
            confirmado_banco="SI",
            confirmado_por="Barbara",
        )
        self.client.force_login(supervisor)

        respuesta = self.client.post(
            reverse("cuadre_caja:sesion_guardar", args=[self.caja.id, "AM"]),
            data=json.dumps(self._payload("NO")),
            content_type="application/json",
        )
        self.assertEqual(respuesta.status_code, 200, respuesta.content)

        transaccion = CierreTransaccion.objects.get(
            cierre__caja=self.caja, ref="1234"
        )
        self.assertEqual(transaccion.confirmado_banco, "SI")
        self.assertEqual(transaccion.confirmado_por, "Barbara")

    def test_supervisor_desbloqueado_conserva_las_lineas_sin_marca(self):
        supervisor = _crear_usuario(
            "autosave_super_linea", rol="supervisor_cuadre_caja"
        )
        sesion = abrir_o_obtener_sesion(
            caja=self.caja, fecha=self.hoy, turno="AM", usuario=supervisor
        )
        CierreTransaccion.objects.create(
            cierre=sesion,
            metodo_pago="PAGO_MOVIL",
            banco="Banesco",
            monto=Decimal("100.00"),
            ref="1234",
            confirmado_banco="SI",
            confirmado_por="Barbara",
        )
        self.client.force_login(supervisor)
        self.client.post(
            reverse("cuadre_caja:desbloquear_confirmado_por", args=[self.caja.id]),
            {"clave": "clave123"},
        )
        payload = self._payload("NO")
        payload["transacciones"][0]["confirmado_por_habilitado"] = False

        respuesta = self.client.post(
            reverse("cuadre_caja:sesion_guardar", args=[self.caja.id, "AM"]),
            data=json.dumps(payload),
            content_type="application/json",
        )
        self.assertEqual(respuesta.status_code, 200, respuesta.content)

        transaccion = CierreTransaccion.objects.get(
            cierre__caja=self.caja, ref="1234"
        )
        self.assertEqual(transaccion.confirmado_por, "Barbara")

    def test_supervisor_guarda_motivo_y_nombre_del_vuelto_en_autosave(self):
        supervisor = _crear_usuario(
            "autosave_super_vuelto", rol="supervisor_cuadre_caja"
        )
        sesion = abrir_o_obtener_sesion(
            caja=self.caja, fecha=self.hoy, turno="AM", usuario=supervisor
        )
        EgresoCierre.objects.create(
            cierre=sesion,
            tipo="EGRESO",
            banco="Banesco",
            moneda="BS",
            monto=Decimal("40.00"),
            referencia="999",
        )
        self.client.force_login(supervisor)
        self.client.post(
            reverse("cuadre_caja:desbloquear_confirmado_por", args=[self.caja.id]),
            {"clave": "clave123"},
        )

        respuesta = self.client.post(
            reverse("cuadre_caja:sesion_guardar", args=[self.caja.id, "AM"]),
            data=json.dumps(
                {
                    "nombre_cajera": "Cajera de prueba",
                    "transacciones": [],
                    "movimientos": [
                        {
                            "tipo": "EGRESO",
                            "moneda": "BS",
                            "monto": "40.00",
                            "banco": "Banesco",
                            "referencia": "999",
                            "motivo": "Pago al proveedor",
                            "confirmado_por": "Maria",
                            "confirmado_por_habilitado": True,
                        }
                    ],
                    "novedades": [],
                }
            ),
            content_type="application/json",
        )
        self.assertEqual(respuesta.status_code, 200, respuesta.content)

        egreso = EgresoCierre.objects.get(cierre=sesion, referencia="999")
        self.assertEqual(egreso.motivo, "Pago al proveedor")
        self.assertEqual(egreso.confirmado_por, "Maria")
