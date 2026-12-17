"""
Capa de servicio del módulo cuadre_caja.

Centraliza la escritura de movimientos, egresos y ajustes de supervisora
garantizando que toda validación de estado ocurre DENTRO de una transacción
atómica y DESPUÉS de bloquear el registro correspondiente con select_for_update().

Reglas de diseño:
- Nunca lanzar Http404 ni retornar HttpResponse: eso es responsabilidad de la vista.
- Comunicar rechazos de negocio mediante las excepciones de dominio definidas aquí.
- Cada función es la única puerta de entrada para su operación; las vistas no
  deben llamar a .save() directamente sobre los modelos relevantes.
"""

from __future__ import annotations

from decimal import Decimal

from django.contrib.auth.models import User
from django.db import transaction
from django.utils import timezone

from .models import (
    AjusteSupervisora,
    Caja,
    CierreCaja,
    CierreTransaccion,
    EgresoCierre,
    EgresoGeneral,
    EstadoSesionChoices,
    METODOS_CONFIRMACION_BANCO,
    MONEDA_BS,
    MONEDA_POR_METODO,
    MONEDA_USD,
    MetodoPagoChoices,
    NovedadCierre,
    TipoAjusteChoices,
    TipoSalidaChoices,
)
from .permissions import (
    es_admin_o_soporte_estricto,
    es_supervisor_o_superior,
    tiene_facultades_admin,
)

# ──────────────────────────────────────────────────────────────────────────────
# Excepciones de dominio
# ──────────────────────────────────────────────────────────────────────────────


class CajaError(Exception):
    """Base de todas las excepciones de negocio del módulo de caja.

    Las vistas capturan esta jerarquía para devolver una respuesta controlada
    sin que el error llegue al usuario como un 500.
    """

    http_status: int = 400

    def __init__(self, mensaje: str, *, codigo: str = "ERROR_CAJA"):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.codigo = codigo


class SesionCerradaError(CajaError):
    """La sesión de caja ya fue cerrada y no admite nuevos movimientos."""

    http_status = 409

    def __init__(self, mensaje: str = "La sesión ya fue cerrada y no admite nuevos movimientos."):
        super().__init__(mensaje, codigo="SESION_CERRADA")


class CierreAprobadoError(CajaError):
    """El cierre tiene cuadre_si_no == 'SI' y no puede ser modificado por este rol."""

    http_status = 403

    def __init__(self, mensaje: str = "El cierre ya fue aprobado y no puede modificarse."):
        super().__init__(mensaje, codigo="CIERRE_APROBADO")


class OperacionNoPermitidaError(CajaError):
    """El usuario no tiene el rol necesario para esta operación."""

    http_status = 403

    def __init__(self, mensaje: str = "No tienes permiso para realizar esta operación."):
        super().__init__(mensaje, codigo="SIN_PERMISO")


class DatosInvalidosError(CajaError):
    """Los datos enviados no superan la validación de negocio."""

    http_status = 400

    def __init__(self, mensaje: str = "Los datos del movimiento son inválidos."):
        super().__init__(mensaje, codigo="DATOS_INVALIDOS")


# ??????????????????????????????????????????????????????????????????????????????
# Helpers internos
# ??????????????????????????????????????????????????????????????????????????????

MAX_DECIMAL_14 = Decimal("999999999999.99")


def _acotar(valor: Decimal) -> Decimal:
    if valor > MAX_DECIMAL_14:
        return MAX_DECIMAL_14
    if valor < -MAX_DECIMAL_14:
        return -MAX_DECIMAL_14
    return valor


def _es_admin_o_soporte(usuario: User) -> bool:
    """Admin, soporte y supervisores en «Todas las sucursales»."""
    return tiene_facultades_admin(usuario)


def _validar_sesion_abierta(cierre: CierreCaja) -> None:
    """Verifica que la sesión siga abierta.

    Debe llamarse dentro de un transaction.atomic() con el cierre ya bloqueado
    por select_for_update().
    """
    if not cierre.esta_abierta:
        raise SesionCerradaError(
            f"La sesión de {cierre.caja.nombre} ({cierre.get_turno_display()}) "
            f"del {cierre.fecha:%d/%m/%Y} ya fue cerrada."
        )


def _validar_cierre_ajustable(cierre: CierreCaja, usuario: User) -> None:
    """Verifica que el cierre pueda recibir ajustes de supervisora.

    Debe llamarse dentro de un transaction.atomic() con el cierre ya bloqueado
    por select_for_update().

    Lanza:
        CierreAprobadoError ? si cuadre_si_no == 'SI' y el usuario no es admin/soporte.
    """
    if cierre.cuadre_si_no == "SI" and not _es_admin_o_soporte(usuario):
        raise CierreAprobadoError(
            "El cierre ya fue aprobado (cuadre = S?). "
            "Solo admin o soporte pueden ajustarlo."
        )


def _redondear(valor) -> Decimal:
    from decimal import ROUND_HALF_UP
    if valor is None:
        return Decimal("0.00")
    return Decimal(valor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


# ──────────────────────────────────────────────────────────────────────────────
# Confirmaciones de banco: solo admin/soporte cambian el estado Sí/No
# ──────────────────────────────────────────────────────────────────────────────


def _clave_confirmacion_transaccion(metodo_pago, banco, monto, ref):
    """Identifica una transacción por su contenido para conservar su confirmación.

    La sesión abierta se guarda reemplazando todas las filas, así que no hay un
    identificador estable entre guardados. Se usa la misma clave que ya usaba la
    vista para reconocer la fila equivalente y no perder la confirmación que una
    supervisora haya registrado mientras el cuadre estaba abierto.
    """
    return (
        (metodo_pago or "").strip(),
        (banco or "").strip(),
        _redondear(monto or Decimal("0.00")),
        (ref or "").strip(),
    )


def _clave_confirmacion_egreso(tipo, banco, moneda, monto, referencia):
    return (
        (tipo or "").strip(),
        (banco or "").strip(),
        (moneda or MONEDA_BS).strip(),
        _redondear(monto or Decimal("0.00")),
        (referencia or "").strip(),
    )


def clave_confirmacion_transaccion(metodo_pago, banco, monto, ref):
    """Clave de contenido de una transacción (para desbloqueos por línea)."""
    return _clave_confirmacion_transaccion(metodo_pago, banco, monto, ref)


def clave_confirmacion_egreso(tipo, banco, moneda, monto, referencia):
    """Clave de contenido de un movimiento de caja."""
    return _clave_confirmacion_egreso(tipo, banco, moneda, monto, referencia)


def _confirmaciones_transacciones(cierre: CierreCaja) -> dict:
    """Confirmaciones actuales de las transacciones, por clave de contenido."""
    mapa = {}
    for transaccion in cierre.transacciones.all():
        if not (
            transaccion.confirmado_banco
            or (transaccion.confirmado_por or "").strip()
        ):
            continue
        clave = _clave_confirmacion_transaccion(
            transaccion.metodo_pago,
            transaccion.banco,
            transaccion.monto,
            transaccion.ref,
        )
        mapa.setdefault(
            clave,
            (
                transaccion.confirmado_banco or "",
                transaccion.confirmado_por or "",
            ),
        )
    return mapa


def _confirmaciones_egresos(cierre: CierreCaja) -> dict:
    """Confirmaciones actuales de los movimientos, por clave de contenido."""
    mapa = {}
    for egreso in cierre.egresos.all():
        if not (egreso.confirmado_banco or (egreso.confirmado_por or "").strip()):
            continue
        clave = _clave_confirmacion_egreso(
            egreso.tipo,
            egreso.banco,
            egreso.moneda,
            egreso.monto,
            egreso.referencia,
        )
        mapa.setdefault(
            clave,
            (egreso.confirmado_banco or "", egreso.confirmado_por or ""),
        )
    return mapa


def _confirmacion_por_defecto(metodo_pago: str) -> str:
    return "NO" if metodo_pago in METODOS_CONFIRMACION_BANCO else ""


def _confirmacion_preservada(metodo_pago, confirmado_banco, confirmado_por):
    """Normaliza una confirmación ya guardada para volver a aplicarla.

    El estado ``confirmado_banco`` y el nombre ``confirmado_por`` son
    independientes: ya no se deriva uno del otro. Si no había un valor válido
    se deja el estado por defecto del método (``NO`` para pagos verificados con
    el banco, vacío para el resto).
    """
    banco = (confirmado_banco or "").strip()
    if banco not in {"SI", "NO"}:
        banco = _confirmacion_por_defecto(metodo_pago)
    return banco, (confirmado_por or "").strip()[:100]


def _habilitado_por_fila(valor) -> bool:
    """Normaliza la marca de desbloqueo por línea que envía el formulario.

    Ausente se considera habilitada para no romper llamadas antiguas al
    servicio; solo ``0``/``false``/``no`` bloquean esa fila concreta.
    """
    return str(valor if valor is not None else "1").strip().lower() not in {
        "", "0", "false", "no", "off",
    }


# ??????????????????????????????????????????????????????????????????????????????
# Servicio: sesión de caja (CierreCaja en estado ABIERTA)
# ??????????????????????????????????????????????????????????????????????????????


def abrir_o_obtener_sesion(
    *,
    caja: Caja,
    fecha,
    turno: str,
    usuario: User | None = None,
    nombre_cajera: str = "",
    tasa: Decimal = Decimal("0.00"),
    fondo_caja_bs: Decimal = Decimal("0.00"),
    observaciones: str = "",
) -> CierreCaja:
    """Abre la sesión del turno o devuelve la existente.

    La sesión es un CierreCaja con estado ABIERTA. La caja se bloquea con
    select_for_update() para que dos peticiones simult?neas no creen sesiones
    duplicadas para el mismo turno.
    """
    with transaction.atomic():
        caja_bloqueada = Caja.objects.select_for_update().get(pk=caja.pk)
        cierre, _ = CierreCaja.objects.select_for_update().get_or_create(
            caja=caja_bloqueada,
            fecha=fecha,
            turno=turno,
            defaults={
                "estado": EstadoSesionChoices.ABIERTA,
                "usuario": usuario,
                "nombre_cajera": str(nombre_cajera or "")[:100],
                "tasa": _acotar(tasa or Decimal("0.00")),
                "fondo_caja_bs": _acotar(fondo_caja_bs or Decimal("0.00")),
                "observaciones": str(observaciones or ""),
            },
        )
        if cierre.esta_abierta and usuario is not None and cierre.usuario_id is None:
            cierre.usuario = usuario
            cierre.save(update_fields=["usuario"])
    return cierre


def registrar_movimiento_sesion(
    *,
    caja: Caja,
    fecha,
    turno: str,
    usuario: User,
    nombre_cajera: str = "",
    tasa: Decimal = Decimal("0.00"),
    fondo_caja_bs: Decimal = Decimal("0.00"),
    observaciones: str = "",
    novedades: list | None = None,
    movimientos: list | None = None,
    transacciones: list[dict] | None = None,
    revision_cliente: int | None = None,
    puede_editar_confirmado_por: bool | None = None,
) -> CierreCaja:
    """Guarda parcialmente el avance de una sesión abierta.

    Bloquea la caja y la sesión, valida que siga ABIERTA y reemplaza las
    transacciones, egresos y novedades cuando se env?an expl?citamente. Los
    valores ``None`` conservan lo que ya est? guardado.

    Raises:
        SesionCerradaError — la sesión ya está CERRADA.
        ConflictoRevisionError ? otro usuario guard? antes.
    """
    with transaction.atomic():
        caja_bloqueada = Caja.objects.select_for_update().get(pk=caja.pk)
        if puede_editar_confirmado_por is None:
            puede_editar_confirmado_por = es_supervisor_o_superior(usuario)
        cierre, creado = CierreCaja.objects.select_for_update().get_or_create(
            caja=caja_bloqueada,
            fecha=fecha,
            turno=turno,
            defaults={
                "estado": EstadoSesionChoices.ABIERTA,
                "usuario": usuario,
                "nombre_cajera": str(nombre_cajera or "")[:100],
                "tasa": _acotar(tasa or Decimal("0.00")),
                "fondo_caja_bs": _acotar(fondo_caja_bs or Decimal("0.00")),
                "observaciones": str(observaciones or ""),
            },
        )
        if not creado:
            _validar_sesion_abierta(cierre)
            if revision_cliente is not None and cierre.revision != revision_cliente:
                raise ConflictoRevisionError(cierre)

        cierre.usuario = usuario
        cierre.nombre_cajera = str(nombre_cajera or "")[:100]
        cierre.tasa = _acotar(tasa or Decimal("0.00"))
        cierre.fondo_caja_bs = _acotar(fondo_caja_bs or Decimal("0.00"))
        cierre.observaciones = str(observaciones or "")
        cierre.revision = (cierre.revision or 0) + 1
        cierre.save()

        if transacciones is not None:
            # El estado del banco solo lo cambian admin/soporte; el resto de
            # perfiles lo conserva. Las supervisoras editan el nombre
            # "confirmado por" línea por línea tras desbloquearla con su clave.
            _reemplazar_transacciones(
                cierre,
                transacciones,
                usuario,
                _confirmaciones_transacciones(cierre),
                conservar_confirmado_por=not puede_editar_confirmado_por,
                restaurar_confirmado_banco=not es_admin_o_soporte_estricto(usuario),
            )
        if movimientos is not None:
            # El estado del banco solo lo cambia la revisión de banco, así que
            # se conserva siempre. El nombre "confirmado por" del vuelto solo lo
            # editan las supervisoras; la cajera conserva el que ya estaba.
            _reemplazar_egresos(
                cierre,
                movimientos,
                usuario,
                _confirmaciones_egresos(cierre),
                conservar_confirmado_por=not puede_editar_confirmado_por,
            )
        if novedades is not None:
            _reemplazar_novedades(cierre, novedades, usuario)

        _recalcular_totales(cierre)
    return cierre


def _reemplazar_transacciones(
    cierre: CierreCaja,
    transacciones: list,
    usuario: User,
    confirmaciones_previas: dict | None = None,
    conservar_confirmado_por: bool = True,
    restaurar_confirmado_banco: bool = True,
) -> None:
    cierre.transacciones.all().delete()
    nuevas = []
    for item in transacciones:
        if not isinstance(item, dict):
            continue
        metodo = str(item.get("metodo_pago") or "").strip()[:20]
        monto_raw = item.get("monto")
        try:
            monto = _acotar(Decimal(str(monto_raw or "0")))
        except Exception:
            monto = Decimal("0.00")
        banco = str(item.get("banco") or "")[:100]
        ref = str(item.get("ref") or "")[:100]
        notas = str(item.get("notas") or "")[:255]
        if confirmaciones_previas is not None:
            # El estado "Confirmado" del banco solo lo editan admin/soporte; el
            # nombre "confirmado por" se conserva si el perfil no puede editarlo
            # o si esa línea concreta sigue bloqueada para una supervisora.
            clave = _clave_confirmacion_transaccion(metodo, banco, monto, ref)
            banco_previo, confirmado_por_previo = _confirmacion_preservada(
                metodo, *confirmaciones_previas.get(clave, ("", ""))
            )
            if restaurar_confirmado_banco:
                confirmado_banco = banco_previo
            else:
                confirmado_banco = _confirmacion_preservada(
                    metodo, item.get("confirmado_banco"), ""
                )[0]
            if conservar_confirmado_por or not _habilitado_por_fila(
                item.get("confirmado_por_habilitado", True)
            ):
                confirmado_por = confirmado_por_previo
            else:
                confirmado_por = str(item.get("confirmado_por") or "").strip()[:100]
        else:
            confirmado_por = str(item.get("confirmado_por") or "").strip()[:100]
            confirmado_banco = _confirmacion_preservada(
                metodo, item.get("confirmado_banco"), ""
            )[0]
        if not any([banco, ref.strip(), notas.strip(), monto > 0]):
            continue
        nuevas.append(
            CierreTransaccion(
                cierre=cierre,
                metodo_pago=metodo,
                banco=banco,
                monto=monto if monto > 0 else Decimal("0.00"),
                ref=ref,
                notas=notas,
                confirmado_banco=confirmado_banco,
                confirmado_por=confirmado_por,
                creado_por=usuario,
            )
        )
    if nuevas:
        CierreTransaccion.objects.bulk_create(nuevas, batch_size=500)


def _reemplazar_egresos(
    cierre: CierreCaja,
    movimientos: list,
    usuario: User,
    confirmaciones_previas: dict | None = None,
    conservar_confirmado_por: bool = True,
) -> None:
    cierre.egresos.all().delete()
    nuevos = []
    for item in movimientos:
        if not isinstance(item, dict):
            continue
        tipo = str(item.get("tipo") or TipoSalidaChoices.EGRESO)[:12]
        if tipo not in {valor for valor, _ in TipoSalidaChoices.choices}:
            tipo = TipoSalidaChoices.EGRESO
        moneda = str(item.get("moneda") or MONEDA_BS).upper()
        if moneda not in {MONEDA_BS, MONEDA_USD}:
            moneda = MONEDA_BS
        try:
            monto = _acotar(Decimal(str(item.get("monto") or "0")))
        except Exception:
            monto = Decimal("0.00")
        cedula = str(item.get("cedula") or "")[:20]
        telefono = str(item.get("telefono") or "")[:30]
        banco = str(item.get("banco") or "")[:100]
        referencia = str(item.get("referencia") or "")[:100]
        motivo = str(item.get("motivo") or "")[:200]
        confirmado_por = str(item.get("confirmado_por") or "").strip()[:100]
        if not any([monto > 0, cedula, telefono, banco, referencia, motivo]):
            continue
        confirmado_banco = ""
        if confirmaciones_previas is not None:
            clave = _clave_confirmacion_egreso(
                tipo, banco, moneda, monto, referencia
            )
            banco_previo, por_previo = confirmaciones_previas.get(
                clave, ("", "")
            )
            confirmado_banco = banco_previo
            if (
                conservar_confirmado_por
                or "confirmado_por" not in item
                or not _habilitado_por_fila(
                    item.get("confirmado_por_habilitado", True)
                )
            ):
                confirmado_por = por_previo
        nuevos.append(
            EgresoCierre(
                cierre=cierre,
                tipo=tipo,
                cedula=cedula,
                telefono=telefono,
                banco=banco,
                moneda=moneda,
                monto=monto if monto > 0 else Decimal("0.00"),
                referencia=referencia,
                motivo=motivo,
                confirmado_banco=confirmado_banco,
                confirmado_por=confirmado_por,
                creado_por=usuario,
            )
        )
    if nuevos:
        EgresoCierre.objects.bulk_create(nuevos, batch_size=500)


def _reemplazar_novedades(cierre: CierreCaja, novedades: list, usuario: User) -> None:
    cierre.novedades.all().delete()
    nuevas = []
    for item in novedades:
        if not isinstance(item, dict):
            continue
        metodo = str(item.get("metodo_pago") or "").strip()[:20]
        try:
            monto = _acotar(Decimal(str(item.get("monto") or "0")))
        except Exception:
            monto = Decimal("0.00")
        ref = str(item.get("ref") or "")[:100]
        if monto <= 0 and not ref.strip():
            continue
        nuevas.append(
            NovedadCierre(
                cierre=cierre,
                metodo_pago=metodo,
                banco=str(item.get("banco") or "")[:100],
                monto=monto if monto > 0 else Decimal("0.00"),
                ref=ref,
                notas=str(item.get("notas") or "")[:255],
                usuario=usuario,
            )
        )
    if nuevas:
        NovedadCierre.objects.bulk_create(nuevas, batch_size=500)


def cerrar_sesion_caja(
    *,
    cierre_id: int,
    usuario: User,
    cierre_form,
    egresos_formset,
    transacciones_formset,
    imagenes_formset,
    novedades_iniciales: list | None = None,
    puede_editar_confirmado_por: bool | None = None,
    transacciones_confirmado_por_habilitadas: set | None = None,
    egresos_confirmado_por_habilitadas: set | None = None,
) -> CierreCaja:
    """Cierra una sesión ABIERTA de forma atómica y guarda el snapshot final.

    Pasos dentro de transaction.atomic():
      1. Bloquea el CierreCaja por PK con select_for_update().
      2. Valida que siga ABIERTA.
      3. Copia los datos del formulario, reemplaza movimientos, transacciones,
         im?genes y novedades.
      4. Recalcula totales (incluye fondo_caja_bs) y marca CERRADA con
         cerrado_en / cerrado_por.

    Raises:
        SesionCerradaError — la sesión ya fue cerrada.
        DatosInvalidosError ? los formularios no son v?lidos.
    """
    if not (
        cierre_form.is_valid()
        and egresos_formset.is_valid()
        and transacciones_formset.is_valid()
        and imagenes_formset.is_valid()
    ):
        raise DatosInvalidosError("Los datos del cierre contienen errores.")

    with transaction.atomic():
        cierre = (
            CierreCaja.objects.select_for_update()
            .select_related("caja__departamento")
            .get(pk=cierre_id)
        )
        _validar_sesion_abierta(cierre)

        # La confirmación del banco solo la cambian admin/soporte. Al cerrar se
        # reemplazan todas las filas, así que se guarda la confirmación vigente
        # para restaurarla después. Las supervisoras pueden editar el nombre
        # "confirmado por" solo después de habilitarlo con su clave; la cajera
        # no puede tocar ninguna de las dos.
        es_admin = _es_admin_o_soporte(usuario)
        if puede_editar_confirmado_por is None:
            puede_editar_confirmado_por = es_supervisor_o_superior(usuario)
        preservar_confirmado_por = not puede_editar_confirmado_por
        restringir_por_linea = transacciones_confirmado_por_habilitadas is not None
        confirmaciones_tx = (
            _confirmaciones_transacciones(cierre)
            if (not es_admin) or preservar_confirmado_por or restringir_por_linea
            else {}
        )
        confirmaciones_egresos = _confirmaciones_egresos(cierre)

        cd = cierre_form.cleaned_data
        cierre.nombre_cajera = str(cd.get("nombre_cajera") or "")[:100]
        cierre.tasa = _acotar(cd.get("tasa") or Decimal("0.00"))
        cierre.fondo_caja_bs = _acotar(cd.get("fondo_caja_bs") or Decimal("0.00"))
        cierre.observaciones = str(cd.get("observaciones") or "")
        cierre.usuario = usuario
        cierre.cerrado_por = usuario
        cierre.cerrado_en = timezone.now()
        cierre.estado = EstadoSesionChoices.CERRADA
        cierre.revision = (cierre.revision or 0) + 1
        cierre.save()

        cierre.egresos.all().delete()
        egresos_formset.instance = cierre
        egresos_formset.save()
        for egreso in egresos_formset.new_objects:
            egreso.creado_por = usuario
        if egresos_formset.new_objects:
            EgresoCierre.objects.bulk_update(
                egresos_formset.new_objects, ["creado_por"]
            )

        # El estado del banco no se edita en este formulario: se conserva el que
        # ya estuviera registrado. El nombre "confirmado por" solo lo cambian
        # las supervisoras; la cajera conserva el anterior. "Motivo" sí se
        # guarda siempre desde el formulario.
        egresos_guardados = list(cierre.egresos.all())
        campos_restaurados = ["confirmado_banco"]
        if (
            not puede_editar_confirmado_por
            or egresos_confirmado_por_habilitadas is not None
        ):
            campos_restaurados.append("confirmado_por")
        for egreso in egresos_guardados:
            clave = _clave_confirmacion_egreso(
                egreso.tipo, egreso.banco, egreso.moneda, egreso.monto, egreso.referencia
            )
            banco_previo, por_previo = confirmaciones_egresos.get(clave, ("", ""))
            egreso.confirmado_banco = banco_previo
            if not puede_editar_confirmado_por:
                egreso.confirmado_por = por_previo
            elif (
                egresos_confirmado_por_habilitadas is not None
                and clave not in egresos_confirmado_por_habilitadas
            ):
                egreso.confirmado_por = por_previo
        if egresos_guardados:
            EgresoCierre.objects.bulk_update(
                egresos_guardados, campos_restaurados
            )

        cierre.transacciones.all().delete()
        transacciones_formset.instance = cierre
        guardadas = transacciones_formset.save(commit=False)
        nuevas = []
        for transaccion in guardadas:
            transaccion.cierre = cierre
            transaccion.creado_por = usuario
            if (not es_admin) or preservar_confirmado_por or restringir_por_linea:
                clave = _clave_confirmacion_transaccion(
                    transaccion.metodo_pago,
                    transaccion.banco,
                    transaccion.monto,
                    transaccion.ref,
                )
                banco_previo, por_previo = _confirmacion_preservada(
                    transaccion.metodo_pago,
                    *confirmaciones_tx.get(clave, ("", "")),
                )
                if not es_admin_o_soporte_estricto(usuario):
                    transaccion.confirmado_banco = banco_previo
                if preservar_confirmado_por or (
                    transacciones_confirmado_por_habilitadas is not None
                    and clave not in transacciones_confirmado_por_habilitadas
                ):
                    transaccion.confirmado_por = por_previo
            nuevas.append(transaccion)
        if nuevas:
            CierreTransaccion.objects.bulk_create(nuevas, batch_size=500)

        imagenes_formset.instance = cierre
        imagenes_formset.save()

        cierre.novedades.all().delete()
        if novedades_iniciales:
            NovedadCierre.objects.bulk_create(
                [
                    NovedadCierre(cierre=cierre, usuario=usuario, **novedad)
                    for novedad in novedades_iniciales
                ],
                batch_size=500,
            )

        _recalcular_totales(cierre)
    return cierre


class ConflictoRevisionError(CajaError):
    """Otro usuario guard? la sesión antes: el cliente debe sincronizarse."""

    http_status = 409

    def __init__(self, cierre: CierreCaja):
        super().__init__(
            "Otro usuario actualiz? la sesión. Sincroniza antes de guardar.",
            codigo="CONFLICTO_REVISION",
        )
        self.cierre = cierre


# ──────────────────────────────────────────────────────────────────────────────
# Servicio: EgresoGeneral (independiente, sin sesión de caja)
# ──────────────────────────────────────────────────────────────────────────────


def registrar_egreso_general(
    *,
    usuario: User,
    tipo: str,
    motivo: str,
    monto: Decimal,
    moneda: str = MONEDA_BS,
    cedula: str = "",
    telefono: str = "",
    banco: str = "",
    referencia: str = "",
    tasa_dia: Decimal | None = None,
    imagen=None,
    sucursal=None,
) -> EgresoGeneral:
    """Registra un EgresoGeneral (egreso, devolución o abono) de forma atómica.

    EgresoGeneral no pertenece a ningún cierre activo, por lo que no requiere
    bloquear una sesión. Se validan las reglas de negocio antes de persistir.

    Raises:
        DatosInvalidosError — si el tipo, moneda o monto no son válidos.
    """
    tipos_validos = {
        TipoSalidaChoices.EGRESO,
        TipoSalidaChoices.DEVOLUCION,
        TipoSalidaChoices.ABONO,
    }
    if tipo not in tipos_validos:
        raise DatosInvalidosError(f"Tipo de egreso inválido: '{tipo}'.")

    if moneda not in {MONEDA_BS, MONEDA_USD}:
        raise DatosInvalidosError(f"Moneda inválida: '{moneda}'.")

    monto = _redondear(monto)
    if monto <= 0:
        raise DatosInvalidosError("El monto debe ser mayor a cero.")

    motivo = (motivo or "").strip()
    if not motivo:
        raise DatosInvalidosError("El motivo del egreso es obligatorio.")

    with transaction.atomic():
        egreso = EgresoGeneral(
            tipo=tipo,
            motivo=motivo,
            monto=monto,
            moneda=moneda,
            cedula=(cedula or "").strip(),
            telefono=(telefono or "").strip(),
            banco=(banco or "").strip(),
            referencia=(referencia or "").strip(),
            tasa_dia=tasa_dia,
            usuario=usuario,
            sucursal=sucursal,
        )
        if imagen is not None:
            egreso.imagen = imagen
        egreso.save()

    return egreso


# ──────────────────────────────────────────────────────────────────────────────
# Servicio: Ajuste de supervisora sobre CierreCaja (sesión cerrada)
# ──────────────────────────────────────────────────────────────────────────────


def aplicar_ajuste_cierre(
    *,
    cierre_id: int,
    usuario: User,
    motivo: str,
    formset,
    egresos_formset=None,
) -> CierreCaja:
    """Aplica un ajuste de supervisora a una sesión abierta o cerrada.

    Pasos dentro de transaction.atomic():
      1. select_for_update() sobre el CierreCaja.
      2. Validación de estado: rechaza si el cierre está aprobado y el usuario no es admin/soporte.
      3. Guarda el formset de transacciones y, si se envía, el de movimientos (egresos/salidas).
      4. Registra las NovedadCierre por transacciones eliminadas.
      5. Recalcula total_bs y total_usd desde las transacciones vigentes.
      6. Crea un AjusteSupervisora (append-only) por cada operación realizada.
      7. Anota el ajuste en las observaciones del cierre.

    Args:
        cierre_id:       PK del CierreCaja a ajustar.
        usuario:         usuario que realiza el ajuste.
        motivo:          texto obligatorio que describe el motivo del ajuste.
        formset:         CierreTransaccionAjusteFormSet ya validado (.is_valid() == True).
        egresos_formset: EgresoCierreAjusteFormSet opcional ya validado.

    Returns:
        El CierreCaja actualizado.

    Raises:
        CierreAprobadoError       — cierre aprobado y el usuario no es admin/soporte.
        DatosInvalidosError       — motivo vacío o formset inválido.
        CierreCaja.DoesNotExist   — el cierre no existe.
    """
    motivo = (motivo or "").strip()
    if not motivo:
        raise DatosInvalidosError("El motivo del ajuste es obligatorio.")

    if not formset.is_valid():
        raise DatosInvalidosError("El formulario de ajuste contiene errores.")

    if egresos_formset is not None and not egresos_formset.is_valid():
        raise DatosInvalidosError("El formulario de movimientos contiene errores.")

    with transaction.atomic():
        # 1. Lock y recarga del cierre.
        cierre = (
            CierreCaja.objects.select_for_update()
            .select_related("caja__departamento")
            .get(pk=cierre_id)
        )

        # 2. Validación de estado (dentro del lock).
        _validar_cierre_ajustable(cierre, usuario)

        # 3. Identificar eliminadas antes de que los formsets las borren.
        eliminadas = [
            form.instance
            for form in formset.deleted_forms
            if form.instance and form.instance.pk
        ]
        egresos_eliminados = (
            [
                form.instance
                for form in egresos_formset.deleted_forms
                if form.instance and form.instance.pk
            ]
            if egresos_formset is not None
            else []
        )

        # 4. Guardar los formsets (CierreTransaccion y EgresoCierre).
        formset.save()
        nuevas = list(formset.new_objects)
        for transaccion in nuevas:
            transaccion.creado_por = usuario
        if nuevas:
            CierreTransaccion.objects.bulk_update(nuevas, ["creado_por"])

        if egresos_formset is not None:
            egresos_formset.save()
            nuevos_egresos = list(egresos_formset.new_objects)
            for egreso in nuevos_egresos:
                egreso.creado_por = usuario
            if nuevos_egresos:
                EgresoCierre.objects.bulk_update(nuevos_egresos, ["creado_por"])

        # 5. Registrar novedades de las transacciones eliminadas.
        _registrar_novedades(cierre, usuario, eliminadas)

        # 6. Recalcular totales desde las transacciones vigentes.
        _recalcular_totales(cierre)

        # 7. Crear registros de auditoría append-only.
        _crear_registros_auditoria(
            cierre,
            usuario,
            motivo,
            formset,
            eliminadas,
            egresos_formset=egresos_formset,
            egresos_eliminados=egresos_eliminados,
        )

        # 8. Anotar en observaciones (compatibilidad con la vista de detalle).
        _anotar_observaciones(
            cierre,
            usuario,
            motivo,
            formset,
            egresos_formset=egresos_formset,
        )

        # 9. Nueva revisión para que el polling detecte el ajuste.
        cierre.revision = (cierre.revision or 0) + 1
        cierre.save(update_fields=["revision"])

    return cierre


# ──────────────────────────────────────────────────────────────────────────────
# Servicio: marcar cuadre SI/NO
# ──────────────────────────────────────────────────────────────────────────────


def marcar_cuadre(
    *,
    cierre_id: int,
    valor: str,
    usuario: User,
    motivo: str = "",
) -> CierreCaja:
    """Marca el cuadre de un cierre como SI, NO o vacío, con auditoría.

    Solo admin/soporte pueden marcar 'SI'. Supervisores pueden marcar 'NO' o ''.
    La operación se bloquea con select_for_update() dentro de atomic().

    Raises:
        OperacionNoPermitidaError — el usuario no tiene permiso para el valor solicitado.
        DatosInvalidosError       — valor no es SI, NO ni ''.
    """
    valor = (valor or "").strip().upper()
    if valor not in {"SI", "NO", ""}:
        raise DatosInvalidosError(f"Valor de cuadre inválido: '{valor}'.")

    if valor == "SI" and not _es_admin_o_soporte(usuario):
        raise OperacionNoPermitidaError(
            "Solo admin o soporte pueden aprobar el cuadre como 'Sí'."
        )

    with transaction.atomic():
        cierre = CierreCaja.objects.select_for_update().get(pk=cierre_id)
        valor_anterior = cierre.cuadre_si_no
        cierre.cuadre_si_no = valor
        cierre.revision = (cierre.revision or 0) + 1
        cierre.save(update_fields=["cuadre_si_no", "revision"])

        # Auditoría del cambio de cuadre.
        motivo_txt = (motivo or "").strip() or "Sin motivo indicado"
        AjusteSupervisora.objects.create(
            cierre=cierre,
            usuario=usuario,
            tipo=TipoAjusteChoices.CUADRE,
            motivo=motivo_txt,
            detalle=(
                f"Cuadre cambiado de '{valor_anterior or 'Sin definir'}' "
                f"a '{valor or 'Sin definir'}'"
            ),
        )

    return cierre


# ──────────────────────────────────────────────────────────────────────────────
# Helpers privados del servicio de ajuste
# ──────────────────────────────────────────────────────────────────────────────


def _registrar_novedades(cierre: CierreCaja, usuario: User, eliminadas: list) -> None:
    """Guarda NovedadCierre por cada transacción eliminada con monto o referencia."""
    nuevas = []
    for t in eliminadas:
        monto = t.monto or Decimal("0.00")
        ref = (t.ref or "").strip()
        if monto <= 0 and not ref:
            continue
        nuevas.append(
            NovedadCierre(
                cierre=cierre,
                metodo_pago=t.metodo_pago,
                banco=t.banco,
                monto=monto,
                ref=t.ref,
                notas=t.notas,
                usuario=usuario,
            )
        )
    if nuevas:
        NovedadCierre.objects.bulk_create(nuevas, batch_size=500)


# --- CÁLCULO DE SUMAS Y RESTAS DEL CUADRE DE CAJA ---
# Suma las transacciones por moneda (Bs y USD) y agrega fondo_caja_bs al total_bs.
def _recalcular_totales(cierre: CierreCaja) -> None:
    """Recalcula total_bs y total_usd a partir de las transacciones vigentes.

    Debe llamarse dentro del mismo transaction.atomic() del ajuste para que
    el cierre bloqueado no pueda cambiar entre la lectura y la escritura.
    """
    total_bs = Decimal("0.00")
    total_usd = Decimal("0.00")
    for t in CierreTransaccion.objects.filter(cierre=cierre).only("metodo_pago", "monto"):
        monto = t.monto or Decimal("0.00")
        if MONEDA_POR_METODO.get(t.metodo_pago) == MONEDA_USD:
            total_usd += monto
        else:
            total_bs += monto
    cierre.total_bs = total_bs + (cierre.fondo_caja_bs or Decimal("0.00"))
    cierre.total_usd = total_usd
    cierre.save(update_fields=["total_bs", "total_usd"])


_CAMPOS_AUDITORIA_TRANSACCION = (
    "metodo_pago",
    "banco",
    "monto",
    "ref",
    "notas",
    "confirmado_banco",
    "confirmado_por",
)
_CAMPOS_AUDITORIA_EGRESO = (
    "tipo",
    "cedula",
    "telefono",
    "banco",
    "moneda",
    "monto",
    "referencia",
    "motivo",
    "confirmado_por",
    "imagen",
)


def _campos_cambiados_form(form, campos) -> list[str]:
    cambiados = []
    for nombre in campos:
        if nombre not in form.fields:
            continue
        if nombre == "imagen":
            if form.files.get(form.add_prefix("imagen")) or form.cleaned_data.get("imagen") is False:
                cambiados.append(nombre)
            continue
        if str(form.initial.get(nombre) or "").strip() != str(
            form.cleaned_data.get(nombre) or ""
        ).strip():
            cambiados.append(nombre)
    return cambiados


def _crear_registros_auditoria(
    cierre: CierreCaja,
    usuario: User,
    motivo: str,
    formset,
    eliminadas: list,
    *,
    egresos_formset=None,
    egresos_eliminados: list = (),
) -> None:
    """Crea un AjusteSupervisora (append-only) por cada operación del ajuste."""
    registros = []

    for obj in formset.new_objects:
        registros.append(
            AjusteSupervisora(
                cierre=cierre,
                usuario=usuario,
                tipo=TipoAjusteChoices.AGREGAR,
                motivo=motivo,
                detalle=(
                    f"Método: {obj.metodo_pago} | Banco: {obj.banco} | "
                    f"Monto: {obj.monto} | Ref: {obj.ref}"
                ),
            )
        )

    for form in formset.initial_forms:
        if form in formset.deleted_forms:
            continue
        campos_cambiados = _campos_cambiados_form(form, _CAMPOS_AUDITORIA_TRANSACCION)
        if campos_cambiados:
            registros.append(
                AjusteSupervisora(
                    cierre=cierre,
                    usuario=usuario,
                    tipo=TipoAjusteChoices.EDITAR,
                    motivo=motivo,
                    detalle=(
                        f"Transacción #{form.instance.pk} | "
                        f"Campos modificados: {', '.join(campos_cambiados)}"
                    ),
                )
            )

    for obj in eliminadas:
        registros.append(
            AjusteSupervisora(
                cierre=cierre,
                usuario=usuario,
                tipo=TipoAjusteChoices.ELIMINAR,
                motivo=motivo,
                detalle=(
                    f"Método: {obj.metodo_pago} | Banco: {obj.banco} | "
                    f"Monto: {obj.monto} | Ref: {obj.ref}"
                ),
            )
        )

    if egresos_formset is not None:
        for obj in egresos_formset.new_objects:
            registros.append(
                AjusteSupervisora(
                    cierre=cierre,
                    usuario=usuario,
                    tipo=TipoAjusteChoices.AGREGAR,
                    motivo=motivo,
                    detalle=(
                        f"Movimiento ({obj.get_tipo_display()}): {obj.moneda} {obj.monto} | "
                        f"Banco: {obj.banco} | Ref: {obj.referencia}"
                    ),
                )
            )

        for form in egresos_formset.initial_forms:
            if form in egresos_formset.deleted_forms:
                continue
            campos_cambiados = _campos_cambiados_form(form, _CAMPOS_AUDITORIA_EGRESO)
            if campos_cambiados:
                registros.append(
                    AjusteSupervisora(
                        cierre=cierre,
                        usuario=usuario,
                        tipo=TipoAjusteChoices.EDITAR,
                        motivo=motivo,
                        detalle=(
                            f"Movimiento #{form.instance.pk} ({form.instance.get_tipo_display()}) | "
                            f"Campos modificados: {', '.join(campos_cambiados)}"
                        ),
                    )
                )

        for obj in egresos_eliminados:
            registros.append(
                AjusteSupervisora(
                    cierre=cierre,
                    usuario=usuario,
                    tipo=TipoAjusteChoices.ELIMINAR,
                    motivo=motivo,
                    detalle=(
                        f"Movimiento ({obj.get_tipo_display()}): {obj.moneda} {obj.monto} | "
                        f"Banco: {obj.banco} | Ref: {obj.referencia}"
                    ),
                )
            )

    if registros:
        AjusteSupervisora.objects.bulk_create(registros)


def _anotar_observaciones(
    cierre: CierreCaja,
    usuario: User,
    motivo: str,
    formset,
    *,
    egresos_formset=None,
) -> None:
    """Añade una nota de texto a las observaciones del cierre (compatibilidad)."""
    agregadas = len(formset.new_objects)
    quitadas = len(formset.deleted_objects)
    editadas = sum(
        1
        for form in formset.initial_forms
        if form not in formset.deleted_forms
        and bool(_campos_cambiados_form(form, _CAMPOS_AUDITORIA_TRANSACCION))
    )
    mov_agregados = len(egresos_formset.new_objects) if egresos_formset is not None else 0
    mov_quitados = len(egresos_formset.deleted_objects) if egresos_formset is not None else 0
    mov_editados = (
        sum(
            1
            for form in egresos_formset.initial_forms
            if form not in egresos_formset.deleted_forms
            and bool(_campos_cambiados_form(form, _CAMPOS_AUDITORIA_EGRESO))
        )
        if egresos_formset is not None
        else 0
    )

    total_agregados = agregadas + mov_agregados
    total_editados = editadas + mov_editados
    total_quitados = quitadas + mov_quitados

    if not (total_agregados or total_editados or total_quitados):
        return

    ahora = timezone.localtime(timezone.now()).strftime("%d/%m/%Y %H:%M")
    usuario_nombre = usuario.get_full_name() or usuario.get_username()
    partes = []
    if total_agregados:
        partes.append(f"{total_agregados} agregado(s)")
    if total_editados:
        partes.append(f"{total_editados} editado(s)")
    if total_quitados:
        partes.append(f"{total_quitados} quitado(s)")

    nota = (
        f"[AJUSTE {ahora}] {usuario_nombre}: "
        + ", ".join(partes)
        + f" — Motivo: {motivo}."
    )
    observaciones = (cierre.observaciones or "").strip()
    cierre.observaciones = f"{observaciones}\n{nota}" if observaciones else nota
    cierre.save(update_fields=["observaciones"])
