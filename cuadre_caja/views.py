from collections import Counter, defaultdict
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
import json
import logging
import re

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import DataError, IntegrityError, OperationalError, transaction
from django.db.models import Count, Prefetch, Q, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.html import escape
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .forms import (
    BANCOS_CHOICES,
    CajaForm,
    CierreCajaForm,
    CierreHistorialFiltroForm,
    DepartamentoForm,
    EgresoGeneralForm,
    EgresoCierreForm,
    EgresoCierreFormSet,
    CierreTransaccionForm,
    CierreTransaccionFormSet,
    CierreTransaccionAjusteFormSet,
    ImagenCierreFormSet,
    ReporteFiltroForm,
)
from .models import (
    BorradorCierre,
    BorradorTransaccion,
    Caja,
    CierreCaja,
    Departamento,
    DetalleCierre,
    EgresoGeneral,
    MONEDA_BS,
    MONEDA_POR_METODO,
    MONEDA_USD,
    MetodoPagoChoices,
    EgresoCierre,
    CierreTransaccion,
    NovedadCierre,
    TipoSalidaChoices,
    TurnoChoices,
)
from .permissions import (
    cuadre_caja_required,
    es_supervisor_o_superior,
    supervisor_required,
)

# Tiempo durante el cual se considera activo un borrador de cuadre.
BORRADOR_VIGENCIA = timedelta(minutes=45)

# Tipos disponibles en la sección «Movimiento de caja» del cuadre.
# Crédito e insumos se registran como transacciones en Bs.
TIPOS_MOVIMIENTO = [
    (
        TipoSalidaChoices.EGRESO,
        "Vuelto de caja",
        "Dinero devuelto a clientes. Se descuenta del total en Bs de la caja.",
    ),
]

logger = logging.getLogger(__name__)

# Campos que envía cada fila del formset de transacciones. Se usan para
# reconocer y renumerar las filas del POST antes de validarlas.
CAMPOS_TRANSACCION = ("metodo_pago", "banco", "monto", "ref", "notas", "DELETE")
_RE_CLAVE_TRANSACCION = re.compile(
    r"^transacciones-([^-]+)-(" + "|".join(CAMPOS_TRANSACCION) + r")$"
)


def _normalizar_transacciones_post(post):
    """Renumera las filas del formset como 0..N-1 antes de validarlo.

    Un formulario puede enviar prefijos no numéricos (por ejemplo "TEMP", el
    marcador que usa el JavaScript al insertar filas) o índices que quedan por
    encima de ``TOTAL_FORMS``. Django ignora esas claves sin avisar, de modo que
    el cierre se guardaría incompleto y sin ningún error visible. Aquí se
    detectan todas las claves ``transacciones-<prefijo>-<campo>`` y se
    reescriben con índices consecutivos, conservando el orden en que llegaron.
    """
    grupos = {}
    orden = []
    for clave in post.keys():
        coincidencia = _RE_CLAVE_TRANSACCION.match(clave)
        if not coincidencia:
            continue
        prefijo, campo = coincidencia.groups()
        if prefijo not in grupos:
            grupos[prefijo] = {nombre: [] for nombre in CAMPOS_TRANSACCION}
            orden.append(prefijo)
        # getlist conserva los valores de prefijos repetidos (por ejemplo dos
        # filas insertadas por el navegador con el mismo marcador "TEMP").
        grupos[prefijo][campo].extend(post.getlist(clave))

    if not orden:
        return post

    normalizado = post.copy()
    for clave in list(normalizado.keys()):
        if _RE_CLAVE_TRANSACCION.match(clave):
            del normalizado[clave]

    filas = 0
    for prefijo in orden:
        datos = grupos[prefijo]
        cantidad = max((len(valores) for valores in datos.values()), default=0)
        for posicion in range(cantidad):
            for campo in CAMPOS_TRANSACCION:
                valores = datos[campo]
                valor = valores[posicion] if posicion < len(valores) else ""
                normalizado[f"transacciones-{filas}-{campo}"] = valor
            filas += 1

    normalizado["transacciones-TOTAL_FORMS"] = str(filas)
    normalizado["transacciones-INITIAL_FORMS"] = "0"
    normalizado["transacciones-MIN_NUM_FORMS"] = "0"
    normalizado["transacciones-MAX_NUM_FORMS"] = str(max(1000, filas))
    return normalizado


def _filas_formulario(form):
    """Agrupa los campos de monto por moneda (Bs / USD)."""
    filas_bs = []
    filas_usd = []

    for valor, etiqueta in MetodoPagoChoices.choices:
        fila = {
            "valor": valor,
            "etiqueta": etiqueta,
            "campo": form[f"monto_{valor}"],
        }
        if MONEDA_POR_METODO[valor] == MONEDA_USD:
            filas_usd.append(fila)
        else:
            filas_bs.append(fila)

    return filas_bs, filas_usd


def _rango_periodo(periodo, fecha):
    """Devuelve el rango de fechas (inicio, fin) para el periodo indicado."""
    from calendar import monthrange
    from datetime import timedelta

    if periodo == ReporteFiltroForm.PERIODO_SEMANA:
        inicio = fecha - timedelta(days=fecha.weekday())
        fin = inicio + timedelta(days=6)
    elif periodo == ReporteFiltroForm.PERIODO_MES:
        inicio = fecha.replace(day=1)
        fin = fecha.replace(day=monthrange(fecha.year, fecha.month)[1])
    elif periodo == ReporteFiltroForm.PERIODO_ANIO:
        inicio = fecha.replace(month=1, day=1)
        fin = fecha.replace(month=12, day=31)
    else:
        inicio = fecha
        fin = fecha
    return inicio, fin


def _montos_por_metodo(transacciones, detalles, moneda):
    """Montos por cada método de pago de una moneda, en el orden del formulario."""
    metodos = [
        (valor, etiqueta)
        for valor, etiqueta in MetodoPagoChoices.choices
        if MONEDA_POR_METODO.get(valor) == moneda
    ]
    montos = {valor: Decimal("0.00") for valor, _ in metodos}
    bancos = {valor: {} for valor, _ in metodos}

    transacciones_moneda = [
        transaccion
        for transaccion in transacciones
        if MONEDA_POR_METODO.get(transaccion.metodo_pago) == moneda
    ]

    if transacciones_moneda:
        for transaccion in transacciones_moneda:
            if transaccion.metodo_pago not in montos:
                continue
            if not transaccion.monto or transaccion.monto <= 0:
                continue
            montos[transaccion.metodo_pago] += transaccion.monto
            nombre_banco = (transaccion.banco or "").strip()
            if nombre_banco:
                bancos[transaccion.metodo_pago][nombre_banco] = (
                    bancos[transaccion.metodo_pago].get(nombre_banco, Decimal("0.00"))
                    + transaccion.monto
                )
    else:
        for detalle in detalles:
            if detalle.metodo_pago not in montos:
                continue
            monto = detalle.monto_bs if moneda == MONEDA_BS else detalle.monto_usd
            if monto and monto > 0:
                montos[detalle.metodo_pago] += monto

    filas = []
    for valor, etiqueta in metodos:
        filas.append(
            {
                "valor": valor,
                "metodo": etiqueta,
                "monto": montos[valor],
                "bancos": [
                    {"banco": nombre, "monto": monto}
                    for nombre, monto in sorted(
                        bancos[valor].items(), key=lambda item: item[1], reverse=True
                    )
                ],
            }
        )

    total = sum(montos.values(), Decimal("0.00"))
    return filas, total


def _resumen_cierres(cierres):
    """Agrupa los cierres por departamento, caja y turno, con subtotales."""
    cero = Decimal("0.00")
    departamentos = {}
    total_general = {
        "cantidad": 0,
        "total_bs": cero,
        "total_usd": cero,
        "total_equivalente_bs": cero,
        "total_equivalente_usd": cero,
    }
    resumen_turnos = {
        valor: {
            "turno": etiqueta,
            "cantidad": 0,
            "total_bs": cero,
            "total_usd": cero,
            "total_equivalente_bs": cero,
            "total_equivalente_usd": cero,
        }
        for valor, etiqueta in TurnoChoices.choices
    }

    for cierre in cierres:
        departamento = cierre.caja.departamento
        grupo_departamento = departamentos.setdefault(
            departamento.id,
            {
                "departamento": departamento,
                "cajas": {},
                "cantidad": 0,
                "total_bs": cero,
                "total_usd": cero,
                "total_equivalente_bs": cero,
                "total_equivalente_usd": cero,
            },
        )
        grupo_caja = grupo_departamento["cajas"].setdefault(
            cierre.caja_id,
            {
                "caja": cierre.caja,
                "turnos": {},
                "cantidad": 0,
                "total_bs": cero,
                "total_usd": cero,
                "total_equivalente_bs": cero,
                "total_equivalente_usd": cero,
            },
        )
        grupo_turno = grupo_caja["turnos"].setdefault(
            cierre.turno,
            {
                "turno": cierre.get_turno_display(),
                "cantidad": 0,
                "total_bs": cero,
                "total_usd": cero,
                "total_equivalente_bs": cero,
                "total_equivalente_usd": cero,
            },
        )

        valores = {
            "cantidad": 1,
            "total_bs": cierre.total_bs,
            "total_usd": cierre.total_usd,
            "total_equivalente_bs": cierre.total_equivalente_bs,
            "total_equivalente_usd": cierre.total_equivalente_usd,
        }
        for grupo in (
            grupo_turno,
            grupo_caja,
            grupo_departamento,
            total_general,
            resumen_turnos[cierre.turno],
        ):
            for campo, valor in valores.items():
                grupo[campo] += valor

    lista_departamentos = []
    for grupo_departamento in departamentos.values():
        grupo_departamento["lista_cajas"] = sorted(
            grupo_departamento["cajas"].values(), key=lambda item: item["caja"].numero
        )
        for grupo_caja in grupo_departamento["lista_cajas"]:
            grupo_caja["lista_turnos"] = [
                grupo_caja["turnos"][turno]
                for turno, _ in TurnoChoices.choices
                if turno in grupo_caja["turnos"]
            ]
        lista_departamentos.append(grupo_departamento)

    return lista_departamentos, total_general, list(resumen_turnos.values())


@cuadre_caja_required
def index(request):
    """Panel principal: muestra los departamentos disponibles."""
    hoy = timezone.localdate()
    departamentos = Departamento.objects.filter(activo=True).prefetch_related(
        Prefetch("cajas", queryset=Caja.objects.filter(activo=True))
    )
    conteo_cierres = Counter(
        CierreCaja.objects.filter(fecha=hoy).values_list(
            "caja__departamento_id", flat=True
        )
    )

    datos = []
    total_cajas = 0
    total_cierres_hoy = 0

    for departamento in departamentos:
        cajas = list(departamento.cajas.all())
        cierres_hoy = conteo_cierres.get(departamento.id, 0)
        datos.append(
            {
                "departamento": departamento,
                "total_cajas": len(cajas),
                "cierres_hoy": cierres_hoy,
            }
        )
        total_cajas += len(cajas)
        total_cierres_hoy += cierres_hoy

    return render(
        request,
        "cuadre_caja/index.html",
        {
            "departamentos": datos,
            "total_cajas": total_cajas,
            "cierres_hoy": total_cierres_hoy,
            "hoy": hoy,
        },
    )


@supervisor_required
def departamento_crear(request):
    """Registra un nuevo departamento."""
    if request.method == "POST":
        form = DepartamentoForm(request.POST)
        if form.is_valid():
            departamento = form.save()
            messages.success(
                request, f"Departamento “{departamento.nombre}” registrado."
            )
            return redirect("cuadre_caja:index")
    else:
        form = DepartamentoForm()

    return render(
        request,
        "cuadre_caja/departamento_form.html",
        {"form": form},
    )


@supervisor_required
def caja_crear(request, slug):
    """Registra una nueva caja dentro de un departamento."""
    departamento = get_object_or_404(Departamento, slug=slug, activo=True)

    if request.method == "POST":
        form = CajaForm(request.POST, departamento=departamento)
        if form.is_valid():
            caja = form.save(commit=False)
            caja.departamento = departamento
            caja.save()
            messages.success(
                request,
                f"Caja “{caja.nombre}” registrada en {departamento.nombre}.",
            )
            return redirect(
                "cuadre_caja:departamento_detalle", slug=departamento.slug
            )
    else:
        form = CajaForm(departamento=departamento)

    return render(
        request,
        "cuadre_caja/caja_form.html",
        {
            "form": form,
            "departamento": departamento,
        },
    )


# Máximo que admiten los campos Decimal(max_digits=14, decimal_places=2).
# Si un borrador recibe un valor mayor, se acota para no romper el guardado:
# MySQL en modo estricto rechazaría la fila y se perdería todo el borrador.
MAX_DECIMAL_14 = Decimal("999999999999.99")


def _decimal(valor, cuantia="0.01", limite=None):
    """Convierte un valor de formulario/JSON a Decimal de forma segura."""
    try:
        numero = Decimal(str(valor if valor not in (None, "") else "0")).quantize(
            Decimal(cuantia)
        )
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0.00")
    if not numero.is_finite():
        # json.loads acepta NaN e Infinity, que la base de datos rechaza.
        return Decimal("0.00")
    if limite is not None:
        if numero > limite:
            numero = limite
        elif numero < -limite:
            numero = -limite
    return numero


def _borrador_vigente(caja, fecha, turno):
    """Borrador activo para una caja, fecha y turno."""
    limite = timezone.now() - BORRADOR_VIGENCIA
    return (
        BorradorCierre.objects.select_related("usuario")
        .prefetch_related("transacciones")
        .filter(
            caja=caja,
            fecha=fecha,
            turno=turno,
            actualizado_en__gte=limite,
        )
        .first()
    )


def _limpiar_borradores_vencidos():
    """Elimina los borradores que superaron los 45 minutos de vigencia."""
    limite = timezone.now() - BORRADOR_VIGENCIA
    BorradorCierre.objects.filter(actualizado_en__lt=limite).delete()


def _reconstruir_borrador_desde_post(caja, hoy, turno, request, payload_post):
    """Vuelca el POST en el borrador para que un fallo no pierda ningún dato.

    Devuelve la revisión guardada o ``None`` si no se pudo actualizar. Nunca
    lanza una excepción: un problema al resguardar el borrador no debe tumbar la
    respuesta ni borrar lo que el usuario ya tenía escrito.
    """
    if not turno:
        return None

    nombre = str(payload_post.get("nombre_cajera") or "")[:100]
    tasa = _decimal(payload_post.get("tasa"), "0.01", limite=MAX_DECIMAL_14)
    fondo_caja_bs = _decimal(payload_post.get("fondo_caja_bs"), "0.01", limite=MAX_DECIMAL_14)
    observaciones = str(payload_post.get("observaciones") or "")

    def _volcar(borrador):
        borrador.usuario = request.user
        borrador.nombre_cajera = nombre
        borrador.tasa = tasa
        borrador.fondo_caja_bs = fondo_caja_bs
        borrador.observaciones = observaciones
        borrador.novedades = _novedades_desde_post(payload_post)
        if "egresos-TOTAL_FORMS" in payload_post:
            borrador.movimientos = _movimientos_desde_post(payload_post)
        borrador.actualizado_en = timezone.now()
        borrador.revision = (borrador.revision or 0) + 1
        borrador.save()

        try:
            total_forms = int(payload_post.get("transacciones-TOTAL_FORMS", "0") or 0)
        except (TypeError, ValueError):
            total_forms = 0

        nuevas = []
        orden = 0
        for i in range(max(total_forms, 0)):
            prefix = f"transacciones-{i}"
            # Se guarda también el método inválido o vacío (recortado al largo
            # del campo) para que la fila no desaparezca del borrador.
            metodo = str(payload_post.get(f"{prefix}-metodo_pago") or "").strip()[:20]
            banco = str(payload_post.get(f"{prefix}-banco") or "")[:100]
            monto = _decimal(
                payload_post.get(f"{prefix}-monto"), limite=MAX_DECIMAL_14
            )
            ref = str(payload_post.get(f"{prefix}-ref") or "")[:100]
            notas = str(payload_post.get(f"{prefix}-notas") or "")[:255]

            # Fila completamente vacía: no se guarda en el borrador.
            if not any([banco, monto > 0, ref, notas]):
                continue

            nuevas.append(
                BorradorTransaccion(
                    borrador=borrador,
                    metodo_pago=metodo,
                    banco=banco,
                    monto=monto if monto > 0 else Decimal("0.00"),
                    ref=ref,
                    notas=notas,
                    orden=orden,
                )
            )
            orden += 1

        # Solo se reemplaza cuando hay filas nuevas que escribir. Si el POST
        # llegó sin transacciones, se conserva el borrador anterior en lugar de
        # vaciarlo: es preferible un dato viejo a perderlo.
        if nuevas:
            borrador.transacciones.all().delete()
            BorradorTransaccion.objects.bulk_create(nuevas)
        return borrador.revision

    for intento in range(2):
        try:
            with transaction.atomic():
                borrador, _ = BorradorCierre.objects.select_for_update().get_or_create(
                    caja=caja,
                    fecha=hoy,
                    turno=turno,
                    defaults={"usuario": request.user},
                )
                return _volcar(borrador)
        except IntegrityError:
            # Otra petición pudo crear el borrador al mismo tiempo. Se
            # reintenta una vez para actualizarlo en lugar de descartar datos.
            if intento == 0:
                continue
            logger.exception("No se pudo actualizar el borrador del cierre")
            return None
        except Exception:
            logger.exception("No se pudo actualizar el borrador del cierre")
            return None
    return None


def _recortar(texto, limite=80):
    """Recorta un texto para mostrarlo dentro de una alerta."""
    texto = str(texto or "").strip()
    if len(texto) <= limite:
        return texto
    return texto[: limite - 1].rstrip() + "…"


def _valor_enviado(form, campo, limite=40):
    """Valor que escribió el usuario para un campo, ya escapado para HTML."""
    try:
        valor = form.data.get(form.add_prefix(campo))
    except Exception:
        valor = ""
    valor = _recortar(valor, limite)
    return escape(valor) if valor else ""


def _etiqueta_fila_transaccion(form, numero):
    """Nombre legible de la fila: método de pago y posición dentro de su tarjeta."""
    crudo = ""
    try:
        crudo = str(form.data.get(form.add_prefix("metodo_pago")) or "").strip()
    except Exception:
        pass
    etiquetas = dict(MetodoPagoChoices.choices)
    if crudo in etiquetas:
        base = etiquetas[crudo]
    elif crudo:
        base = f"Método «{escape(_recortar(crudo, 30))}»"
    else:
        base = "Fila sin método de pago"
    return f"{base}, fila {numero}"


def _fila_transaccion_tiene_datos(form, campos=("banco", "monto", "ref", "notas")):
    """True si la fila tiene algún dato escrito (aunque el método sea inválido)."""
    for campo in campos:
        try:
            valor = form.data.get(form.add_prefix(campo))
        except Exception:
            valor = ""
        if str(valor or "").strip():
            return True
    return False


def _proteger_notas_pago_movil(post):
    """Evita que un perfil sin permiso guarde notas de transacciones Pago Móvil.

    La validación del servidor es necesaria aunque la interfaz muestre el campo
    de solo lectura: si no, un POST manipulado podría escribir la nota.
    """
    try:
        total = int(post.get("transacciones-TOTAL_FORMS") or 0)
    except (TypeError, ValueError):
        return post
    if total <= 0:
        return post

    datos = post.copy()
    for indice in range(total):
        prefijo = f"transacciones-{indice}-"
        if datos.get(prefijo + "metodo_pago") == MetodoPagoChoices.PAGO_MOVIL:
            datos[prefijo + "notas"] = ""
    return datos


def _fila_egreso_tiene_datos(form):
    """True si la fila de movimiento tiene algo escrito, aunque el tipo sea inválido."""
    for campo in (
        "tipo", "moneda", "monto", "cedula", "telefono", "banco", "referencia"
    ):
        valor = form.data.get(form.add_prefix(campo), "")
        if str(valor or "").strip():
            return True
    return bool(form.files.get(form.add_prefix("imagen")))


# Campos del movimiento que se conservan en el borrador (la imagen no se puede
# serializar en JSON: el navegador no permite restaurar un archivo ya elegido).
CAMPOS_MOVIMIENTO_BORRADOR = (
    "tipo", "moneda", "cedula", "telefono", "banco", "monto", "referencia"
)
LONGITUDES_MOVIMIENTO_BORRADOR = {
    "tipo": 12,
    "moneda": 2,
    "cedula": 20,
    "telefono": 30,
    "banco": 100,
    "referencia": 100,
}


def _normalizar_movimientos(lista, limite=500):
    """Valida los movimientos guardados en un borrador.

    Se conservan las filas con monto o cualquier dato escrito. Tipo y moneda
    viajan ocultos en todas las filas, por eso solos no cuentan como dato.
    """
    resultado = []
    for item in lista or []:
        if not isinstance(item, dict):
            continue
        fila = {
            campo: str(item.get(campo) or "").strip()[:LONGITUDES_MOVIMIENTO_BORRADOR[campo]]
            for campo in LONGITUDES_MOVIMIENTO_BORRADOR
        }
        monto = _decimal(item.get("monto"), limite=MAX_DECIMAL_14)
        if monto < 0:
            monto = Decimal("0.00")
        fila["monto"] = f"{monto:.2f}" if monto else ""
        if not fila["moneda"]:
            fila["moneda"] = MONEDA_BS
        if not any(
            [monto > 0, fila["cedula"], fila["telefono"], fila["banco"], fila["referencia"]]
        ):
            continue
        resultado.append(fila)
        if len(resultado) >= limite:
            break
    return resultado


def _movimientos_desde_post(post):
    """Lee el formset de movimientos de un POST para resguardarlo en el borrador."""
    try:
        total = int(post.get("egresos-TOTAL_FORMS", "0") or 0)
    except (TypeError, ValueError):
        return []
    movimientos = []
    for indice in range(max(total, 0)):
        prefijo = f"egresos-{indice}"
        if post.get(f"{prefijo}-DELETE"):
            continue
        movimientos.append(
            {
                campo: post.get(f"{prefijo}-{campo}", "")
                for campo in CAMPOS_MOVIMIENTO_BORRADOR
            }
        )
    return _normalizar_movimientos(movimientos)


def _tarjetas_egreso(egresos_formset, datos_post=None, movimientos_iniciales=None):
    """Agrupa los formularios de movimientos por tipo (siempre en Bs).

    En GET se restauran primero los movimientos del borrador y luego se deja
    una fila vacía por tipo, como ocurre con los métodos de pago. En POST se
    reubican las filas enviadas sin perder ningún dato ni duplicar sus prefijos.
    Las filas con moneda distinta de Bs se apartan para que se corrijan.
    """
    if datos_post is None:
        indice = 0
        agrupados = {valor: [] for valor, _, _ in TIPOS_MOVIMIENTO}
        sobrantes = []
        for movimiento in movimientos_iniciales or []:
            if not isinstance(movimiento, dict):
                continue
            tipo = str(movimiento.get("tipo") or "")
            moneda = str(movimiento.get("moneda") or MONEDA_BS)
            form = EgresoCierreForm(
                initial={campo: movimiento.get(campo, "") for campo in CAMPOS_MOVIMIENTO_BORRADOR},
                prefix=f"egresos-{indice}",
            )
            if tipo in agrupados and moneda == MONEDA_BS:
                agrupados[tipo].append(form)
            else:
                sobrantes.append(form)
            indice += 1
        for valor, _, _ in TIPOS_MOVIMIENTO:
            agrupados[valor].append(
                EgresoCierreForm(
                    initial={"tipo": valor, "moneda": MONEDA_BS},
                    prefix=f"egresos-{indice}",
                )
            )
            indice += 1
        total_forms = indice
        initial_forms = 0
    else:
        agrupados = {valor: [] for valor, _, _ in TIPOS_MOVIMIENTO}
        sobrantes = []
        for form in egresos_formset.forms:
            tipo = datos_post.get(form.add_prefix("tipo"), "")
            moneda = datos_post.get(form.add_prefix("moneda"), "")
            if tipo in agrupados and moneda == MONEDA_BS:
                agrupados[tipo].append(form)
            elif _fila_egreso_tiene_datos(form):
                sobrantes.append(form)
        total_forms = egresos_formset.total_form_count()
        initial_forms = egresos_formset.initial_form_count()

    tarjetas = []
    for valor, etiqueta, descripcion in TIPOS_MOVIMIENTO:
        tarjetas.append(
            {
                "valor": valor,
                "etiqueta": etiqueta,
                "descripcion": descripcion,
                "moneda": MONEDA_BS,
                "forms": agrupados[valor],
                "corregir": False,
            }
        )
    if sobrantes:
        tarjetas.append(
            {
                "valor": "SIN_TIPO",
                "etiqueta": "Movimiento a corregir (debe ser en Bs)",
                "descripcion": "Corrige el tipo y la moneda para que el movimiento cuente en el total.",
                "moneda": MONEDA_BS,
                "forms": sobrantes,
                "corregir": True,
            }
        )

    return tarjetas, total_forms, initial_forms


def _detalle_error_campo(form, field):
    """Mensaje de error con el nombre del campo y el valor que lo provocó."""
    mensajes = "; ".join(escape(str(error)) for error in field.errors)
    etiqueta = escape(field.label or field.name)
    valor = _valor_enviado(form, field.name)
    if valor:
        return f"<strong>{etiqueta}</strong> «{valor}»: {mensajes}"
    return f"<strong>{etiqueta}:</strong> {mensajes}"


def _formatear_errores_cierre(
    form,
    egresos_formset,
    transacciones_formset,
    imagenes_formset,
    borrador_actualizado=True,
):
    """Genera un detalle específico en HTML de los errores para el usuario."""
    secciones = []

    # 1. Errores del formulario principal
    errores_form = []
    if form.non_field_errors():
        for err in form.non_field_errors():
            errores_form.append(escape(str(err)))
    for field in form:
        if field.errors:
            errores_form.append(_detalle_error_campo(form, field))
    if errores_form:
        items = "".join(f"<li>{e}</li>" for e in errores_form)
        secciones.append(
            "<div><h6 class='fw-bold mb-1 text-danger'>Datos generales:</h6>"
            f"<ul class='mb-2 ps-3 small'>{items}</ul></div>"
        )

    # 2. Errores de transacciones (numerando las filas como se ven en pantalla)
    errores_trans = []
    if transacciones_formset.non_form_errors():
        for err in transacciones_formset.non_form_errors():
            errores_trans.append(escape(str(err)))

    posicion_metodo = {}
    for f in transacciones_formset.forms:
        try:
            metodo_crudo = str(f.data.get(f.add_prefix("metodo_pago")) or "").strip()
        except Exception:
            metodo_crudo = ""
        posicion_metodo[metodo_crudo] = posicion_metodo.get(metodo_crudo, 0) + 1
        if not f.errors:
            continue

        sub_errs = [escape(str(e)) for e in f.non_field_errors()]
        for field in f:
            if field.errors:
                sub_errs.append(_detalle_error_campo(f, field))
        etiqueta = _etiqueta_fila_transaccion(f, posicion_metodo[metodo_crudo])
        errores_trans.append(f"<strong>{etiqueta}:</strong> {'; '.join(sub_errs)}")

    if errores_trans:
        visibles = errores_trans[:8]
        resto = len(errores_trans) - len(visibles)
        items = "".join(f"<li>{e}</li>" for e in visibles)
        if resto > 0:
            items += (
                f"<li class='text-muted'>… y {resto} fila(s) más con errores.</li>"
            )
        secciones.append(
            "<div><h6 class='fw-bold mb-1 text-danger'>Transacciones:</h6>"
            f"<ul class='mb-2 ps-3 small'>{items}</ul></div>"
        )

    # 3. Errores de salidas / egresos
    errores_egr = []
    if egresos_formset.non_form_errors():
        for err in egresos_formset.non_form_errors():
            errores_egr.append(escape(str(err)))

    salida = 0
    for f in egresos_formset.forms:
        if not f.errors:
            continue
        salida += 1
        sub_errs = [escape(str(e)) for e in f.non_field_errors()]
        for field in f:
            if field.errors:
                sub_errs.append(_detalle_error_campo(f, field))
        errores_egr.append(f"<strong>Salida {salida}:</strong> {'; '.join(sub_errs)}")

    if errores_egr:
        visibles = errores_egr[:6]
        resto = len(errores_egr) - len(visibles)
        items = "".join(f"<li>{e}</li>" for e in visibles)
        if resto > 0:
            items += f"<li class='text-muted'>… y {resto} salida(s) más con errores.</li>"
        secciones.append(
            "<div><h6 class='fw-bold mb-1 text-danger'>Salidas:</h6>"
            f"<ul class='mb-2 ps-3 small'>{items}</ul></div>"
        )

    # 4. Errores de imágenes
    errores_img = []
    if imagenes_formset.non_form_errors():
        for err in imagenes_formset.non_form_errors():
            errores_img.append(escape(str(err)))

    imagen = 0
    for f in imagenes_formset.forms:
        if not f.errors:
            continue
        imagen += 1
        sub_errs = [escape(str(e)) for e in f.non_field_errors()]
        for field in f:
            if field.errors:
                sub_errs.append(_detalle_error_campo(f, field))
        errores_img.append(f"<strong>Imagen {imagen}:</strong> {'; '.join(sub_errs)}")

    if errores_img:
        visibles = errores_img[:6]
        resto = len(errores_img) - len(visibles)
        items = "".join(f"<li>{e}</li>" for e in visibles)
        if resto > 0:
            items += f"<li class='text-muted'>… y {resto} imagen(es) más con errores.</li>"
        secciones.append(
            "<div><h6 class='fw-bold mb-1 text-danger'>Imágenes:</h6>"
            f"<ul class='mb-2 ps-3 small'>{items}</ul></div>"
        )

    if not secciones:
        return (
            "<div><strong>No se guardó el cierre:</strong> revisa que los datos "
            "y montos ingresados sean válidos.</div>"
            + _aviso_borrador_cierre(borrador_actualizado)
        )

    encabezado = (
        "<div class='alert alert-warning py-2 px-3 small mb-3'>"
        "<i class='bi bi-shield-exclamation me-1'></i> "
        "<strong>No se guardó el cierre:</strong> no se registró ningún cuadre "
        "ni se guardaron transacciones, salidas o imágenes a medias. Corrige lo "
        "siguiente y vuelve a intentar."
        "</div>"
    )
    return encabezado + "".join(secciones) + _aviso_borrador_cierre(
        borrador_actualizado
    )


def _aviso_borrador_cierre(borrador_actualizado):
    """Nota final que explica qué pasó con los datos que el usuario envió."""
    if borrador_actualizado:
        return (
            "<div class='alert alert-info py-2 px-3 small mt-3 mb-0'>"
            "<i class='bi bi-shield-check me-1'></i> "
            "<strong>Tus datos están a salvo:</strong> siguen escritos en el "
            "formulario y el borrador se actualizó con todo lo que enviaste. "
            "No se borró ninguna fila ni ningún dato."
            "</div>"
        )
    return (
        "<div class='alert alert-danger py-2 px-3 small mt-3 mb-0'>"
        "<i class='bi bi-exclamation-triangle me-1'></i> "
        "<strong>Tus datos siguen en el formulario.</strong> No se pudo "
        "actualizar el borrador, así que <strong>no recargues la página</strong>: "
        "corrige lo indicado y vuelve a guardar."
        "</div>"
    )


def _describir_error_sistema(exc):
    """Traduce una excepción de guardado a un mensaje claro para el usuario."""
    if isinstance(exc, IntegrityError):
        detalle = (
            "Ya existe un cierre para esta caja, fecha y turno. Puede que otra "
            "persona lo haya guardado al mismo tiempo."
        )
    elif isinstance(exc, DataError):
        detalle = (
            "Alguno de los datos no cabe en la base de datos (texto demasiado "
            "largo o monto fuera de rango)."
        )
    elif isinstance(exc, OperationalError):
        detalle = "No se pudo comunicar con la base de datos."
    else:
        detalle = "Ocurrió un error inesperado al guardar el cierre."
    tecnico = _recortar(f"{type(exc).__name__}: {exc}", 300)
    return detalle, tecnico


def _mensaje_error_sistema(exc, borrador_actualizado=True):
    """Alerta HTML para un fallo al guardar, indicando qué falló y el rollback."""
    detalle, tecnico = _describir_error_sistema(exc)
    return (
        "<div><strong>No se guardó el cierre:</strong> "
        f"{escape(detalle)}</div>"
        f"<div class='small text-muted mb-2 font-monospace'>{escape(tecnico)}</div>"
        "<div class='alert alert-warning py-2 px-3 small mb-2'>"
        "<i class='bi bi-arrow-counterclockwise me-1'></i> "
        "<strong>Se revirtió todo (rollback):</strong> no se creó el cierre ni "
        "quedaron transacciones, salidas o imágenes registradas a medias."
        "</div>"
        + _aviso_borrador_cierre(borrador_actualizado)
    )


def _resumen_borrador(borrador):
    """Datos del borrador listos para el template o el JSON del estado."""
    if not borrador:
        return None
    return {
        "turno": borrador.turno,
        "revision": borrador.revision,
        "usuario": borrador.usuario.get_username() if borrador.usuario else "",
        "actualizado": timezone.localtime(borrador.actualizado_en).strftime("%H:%M"),
        "transacciones": borrador.cantidad_transacciones,
        "total_bs": f"{borrador.total_bs:.2f}",
        "total_usd": f"{borrador.total_usd:.2f}",
        "total_equivalente_bs": f"{borrador.total_equivalente_bs:.2f}",
    }


def _rol_usuario(user):
    perfil = getattr(user, "perfilusuario", None) if user else None
    return getattr(perfil, "rol", "") or ""


def _ocultar_totales_para(user):
    """Solo el rol Cuadre de Caja (sin ser admin ni superuser) no ve totales."""
    return not getattr(user, "is_superuser", False) and _rol_usuario(user).lower() == "cuadre_caja"


def _serializar_transacciones(borrador):
    """Transacciones del borrador tal como las consume el formulario."""
    return [
        {
            "metodo_pago": t.metodo_pago,
            "banco": t.banco,
            "monto": f"{t.monto:.2f}",
            "ref": t.ref,
            "notas": t.notas,
        }
        for t in borrador.transacciones.all()
    ]


def _normalizar_novedades(lista, limite=500):
    """Valida y normaliza las transacciones eliminadas del cuadre.

    Solo se conservan las que tienen monto y/o referencia, tal como se
    muestran en la sección «Novedades».
    """
    metodos = {valor for valor, _ in MetodoPagoChoices.choices}
    resultado = []
    for item in lista or []:
        if not isinstance(item, dict):
            continue
        metodo = str(item.get("metodo_pago") or "").strip()[:20]
        if metodo not in metodos:
            continue
        monto = _decimal(item.get("monto"), limite=MAX_DECIMAL_14)
        ref = str(item.get("ref") or "").strip()[:100]
        if monto <= 0 and not ref:
            continue
        resultado.append(
            {
                "metodo_pago": metodo,
                "banco": str(item.get("banco") or "")[:100],
                "monto": f"{max(monto, Decimal('0.00')):.2f}",
                "ref": ref,
                "notas": str(item.get("notas") or "")[:255],
            }
        )
        if len(resultado) >= limite:
            break
    return resultado


def _novedades_desde_post(post):
    """Lee el JSON oculto con las transacciones eliminadas del formulario."""
    crudo = post.get("novedades_json") or "[]"
    try:
        lista = json.loads(crudo)
    except (json.JSONDecodeError, TypeError, UnicodeDecodeError):
        return []
    if not isinstance(lista, list):
        return []
    return _normalizar_novedades(lista)


def _datos_estado_borrador(borrador):
    """Estado completo del borrador para sincronizar formularios abiertos."""
    usuario = borrador.usuario
    return {
        "revision": borrador.revision,
        "usuario": usuario.get_username() if usuario else "",
        "usuario_id": usuario.id if usuario else None,
        "usuario_rol": _rol_usuario(usuario),
        "usuario_es_supervisor": (
            es_supervisor_o_superior(usuario) if usuario else False
        ),
        "actualizado": timezone.localtime(borrador.actualizado_en).strftime("%H:%M:%S"),
        "nombre_cajera": borrador.nombre_cajera,
        "tasa": f"{borrador.tasa:.2f}" if borrador.tasa else "",
        "fondo_caja_bs": f"{borrador.fondo_caja_bs:.2f}" if borrador.fondo_caja_bs else "",
        "observaciones": borrador.observaciones,
        "transacciones": _serializar_transacciones(borrador),
        "novedades": list(borrador.novedades or []),
        "movimientos": list(borrador.movimientos or []),
    }


@cuadre_caja_required
@never_cache
def departamento_detalle(request, slug):
    """Muestra las cajas de un departamento y sus cierres del día."""
    _limpiar_borradores_vencidos()
    departamento = get_object_or_404(Departamento, slug=slug, activo=True)
    hoy = timezone.localdate()
    cajas = list(departamento.cajas.filter(activo=True).order_by("numero"))

    cierres_por_caja = {}
    for cierre in CierreCaja.objects.filter(caja__in=cajas, fecha=hoy).prefetch_related(
        "egresos"
    ):
        cierres_por_caja.setdefault(cierre.caja_id, {})[cierre.turno] = cierre

    ultimos_cierres = {}
    for cierre in CierreCaja.objects.filter(caja__in=cajas).prefetch_related(
        "egresos"
    ).order_by("caja_id", "-fecha", "-fecha_registro"):
        ultimos_cierres.setdefault(cierre.caja_id, cierre)

    limite_borradores = timezone.now() - BORRADOR_VIGENCIA
    borradores_hoy = {
        (borrador.caja_id, borrador.turno): borrador
        for borrador in BorradorCierre.objects.filter(
            caja__in=cajas,
            fecha=hoy,
            actualizado_en__gte=limite_borradores,
        )
        .select_related("usuario")
        .prefetch_related("transacciones")
        if borrador.turno not in cierres_por_caja.get(borrador.caja_id, {})
    }

    datos = []
    for caja in cajas:
        cierres_hoy = cierres_por_caja.get(caja.id, {})
        total_bs = sum(
            (cierre.total_bs for cierre in cierres_hoy.values()),
            Decimal("0.00"),
        )
        total_usd = sum(
            (cierre.total_usd for cierre in cierres_hoy.values()),
            Decimal("0.00"),
        )
        total_equivalente_bs = sum(
            (cierre.total_equivalente_bs for cierre in cierres_hoy.values()),
            Decimal("0.00"),
        )
        datos.append(
            {
                "caja": caja,
                "cierres_hoy": cierres_hoy,
                "ultimo_cierre": ultimos_cierres.get(caja.id),
                "total_bs": total_bs,
                "total_usd": total_usd,
                "total_equivalente_bs": total_equivalente_bs,
                "borradores": {
                    turno: _resumen_borrador(
                        borradores_hoy.get((caja.id, turno))
                    )
                    for turno in (TurnoChoices.AM, TurnoChoices.PM)
                },
            }
        )

    return render(
        request,
        "cuadre_caja/departamento_detalle.html",
        {
            "departamento": departamento,
            "cajas": datos,
            "hoy": hoy,
            "total_cajas": len(datos),
            "cierres_hoy": sum(len(item["cierres_hoy"]) for item in datos),
            "ocultar_totales": _ocultar_totales_para(request.user),
        },
    )


@cuadre_caja_required
@never_cache
def departamento_estado(request, slug):
    """Estado en vivo de las cajas de un departamento (JSON para auto-refresh)."""
    departamento = get_object_or_404(Departamento, slug=slug, activo=True)
    hoy = timezone.localdate()
    cajas = list(departamento.cajas.filter(activo=True).order_by("numero"))
    es_supervisor = es_supervisor_o_superior(request.user)
    ocultar_totales = _ocultar_totales_para(request.user)

    cierres_por_caja = {}
    for cierre in CierreCaja.objects.filter(caja__in=cajas, fecha=hoy).prefetch_related(
        "egresos"
    ):
        cierres_por_caja.setdefault(cierre.caja_id, {})[cierre.turno] = cierre

    limite_borradores = timezone.now() - BORRADOR_VIGENCIA
    borradores_hoy = {
        (borrador.caja_id, borrador.turno): borrador
        for borrador in BorradorCierre.objects.filter(
            caja__in=cajas,
            fecha=hoy,
            actualizado_en__gte=limite_borradores,
        )
        .select_related("usuario")
        .prefetch_related("transacciones")
        if borrador.turno not in cierres_por_caja.get(borrador.caja_id, {})
    }

    datos = {}
    total_cierres = 0
    for caja in cajas:
        cierres_hoy = cierres_por_caja.get(caja.id, {})
        turnos = {}
        for turno in (TurnoChoices.AM, TurnoChoices.PM):
            cierre = cierres_hoy.get(turno)
            if cierre:
                turnos[turno] = {
                    "registrado": True,
                    "cajera": cierre.nombre_cajera,
                    "total_bs": "" if ocultar_totales else f"{cierre.total_bs:.2f}",
                    "total_usd": "" if ocultar_totales else f"{cierre.total_usd:.2f}",
                    "total_equivalente_bs": (
                        "" if ocultar_totales or not es_supervisor
                        else f"{cierre.total_equivalente_bs:.2f}"
                    ),
                }
            else:
                turnos[turno] = {"registrado": False}

        total_cierres += len(cierres_hoy)
        borradores_caja = {}
        for turno in (TurnoChoices.AM, TurnoChoices.PM):
            res_borrador = _resumen_borrador(borradores_hoy.get((caja.id, turno)))
            if res_borrador:
                if ocultar_totales:
                    res_borrador["total_bs"] = ""
                    res_borrador["total_usd"] = ""
                if not es_supervisor:
                    res_borrador["total_equivalente_bs"] = ""
            borradores_caja[turno] = res_borrador

        datos[str(caja.id)] = {
            "turnos": turnos,
            "total_bs": (
                f"{sum((c.total_bs for c in cierres_hoy.values()), Decimal('0.00')):.2f}"
                if es_supervisor and not ocultar_totales else ""
            ),
            "total_usd": (
                f"{sum((c.total_usd for c in cierres_hoy.values()), Decimal('0.00')):.2f}"
                if es_supervisor and not ocultar_totales else ""
            ),
            "total_equivalente_bs": (
                f"{sum((c.total_equivalente_bs for c in cierres_hoy.values()), Decimal('0.00')):.2f}"
                if es_supervisor and not ocultar_totales else ""
            ),
            "borradores": borradores_caja,
        }

    return JsonResponse({"cajas": datos, "cierres_hoy": total_cierres})


@cuadre_caja_required
def borrador_guardar(request, caja_id, turno):
    """Guarda (sin registrar el cierre) el avance de un cuadre en curso."""
    if request.method != "POST":
        return JsonResponse(
            {"ok": False, "error": "Método no permitido."}, status=405
        )

    _limpiar_borradores_vencidos()

    caja = get_object_or_404(
        Caja.objects.select_related("departamento"), pk=caja_id, activo=True
    )
    turnos_validos = {valor for valor, _ in TurnoChoices.choices}
    if turno not in turnos_validos:
        return JsonResponse(
            {"ok": False, "error": "El turno indicado no es válido."}, status=400
        )

    hoy = timezone.localdate()
    if CierreCaja.objects.filter(caja=caja, fecha=hoy, turno=turno).exists():
        return JsonResponse(
            {"ok": False, "error": "El turno ya fue registrado."}, status=409
        )

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {"ok": False, "error": "Datos inválidos."}, status=400
        )
    if not isinstance(payload, dict):
        return JsonResponse(
            {"ok": False, "error": "Datos inválidos."}, status=400
        )

    # ``None`` significa "el aviso no incluyó transacciones" (payload
    # incompleto): en ese caso no se toca lo que ya está en el borrador. Una
    # lista vacía sí es intencional y limpia las filas.
    transacciones = payload.get("transacciones")
    if transacciones is not None and not isinstance(transacciones, list):
        transacciones = None

    try:
        revision_cliente = int(payload.get("revision"))
    except (TypeError, ValueError):
        revision_cliente = None

    with transaction.atomic():
        borrador, creado = BorradorCierre.objects.select_for_update().get_or_create(
            caja=caja,
            fecha=hoy,
            turno=turno,
            defaults={"usuario": request.user},
        )

        # Control de concurrencia: si otro usuario guardó antes, se devuelve el
        # estado actual para que su formulario se sincronice sin sobrescribirlo.
        if (
            not creado
            and revision_cliente is not None
            and borrador.revision != revision_cliente
        ):
            actual = (
                BorradorCierre.objects.select_related("usuario")
                .prefetch_related("transacciones")
                .get(pk=borrador.pk)
            )
            return JsonResponse(
                {
                    "ok": False,
                    "conflicto": True,
                    "borrador": _datos_estado_borrador(actual),
                },
                status=409,
            )

        borrador.usuario = request.user
        borrador.nombre_cajera = str(payload.get("nombre_cajera") or "")[:100]
        borrador.tasa = _decimal(payload.get("tasa"), "0.01", limite=MAX_DECIMAL_14)
        borrador.fondo_caja_bs = _decimal(payload.get("fondo_caja_bs"), "0.01", limite=MAX_DECIMAL_14)
        borrador.observaciones = str(payload.get("observaciones") or "")
        novedades = payload.get("novedades")
        if isinstance(novedades, list):
            borrador.novedades = _normalizar_novedades(novedades)
        movimientos = payload.get("movimientos")
        if isinstance(movimientos, list):
            borrador.movimientos = _normalizar_movimientos(movimientos)
        borrador.revision = (borrador.revision or 0) + 1
        borrador.save()

        if transacciones is not None:
            borrador.transacciones.all().delete()
            nuevas = []
            for orden, item in enumerate(transacciones):
                if not isinstance(item, dict):
                    continue
                # Se guarda cualquier método (incluso vacío o desconocido) para no
                # perder la fila; el método inválido se corrige al restaurarla.
                metodo = str(item.get("metodo_pago") or "").strip()[:20]
                monto = _decimal(item.get("monto"), limite=MAX_DECIMAL_14)
                banco = str(item.get("banco") or "")[:100]
                ref = str(item.get("ref") or "")[:100]
                notas = str(item.get("notas") or "")[:255]
                # Se conserva cualquier fila con datos, incluso si todavía no
                # tiene monto: así el borrador nunca pierde lo escrito.
                if not any([banco, ref.strip(), notas.strip(), monto > 0]):
                    continue
                nuevas.append(
                    BorradorTransaccion(
                        borrador=borrador,
                        metodo_pago=metodo,
                        banco=banco,
                        monto=monto if monto > 0 else Decimal("0.00"),
                        ref=ref,
                        notas=notas,
                        orden=orden,
                    )
                )
            if nuevas:
                BorradorTransaccion.objects.bulk_create(nuevas)

    borrador = (
        BorradorCierre.objects.select_related("usuario")
        .prefetch_related("transacciones")
        .get(pk=borrador.pk)
    )
    return JsonResponse({"ok": True, "borrador": _resumen_borrador(borrador)})


@cuadre_caja_required
@never_cache
def borrador_estado(request, caja_id, turno):
    """Estado del borrador compartido para sincronizar formularios abiertos."""
    caja = get_object_or_404(Caja, pk=caja_id, activo=True)
    turnos_validos = {valor for valor, _ in TurnoChoices.choices}
    if turno not in turnos_validos:
        return JsonResponse(
            {"ok": False, "error": "El turno indicado no es válido."}, status=400
        )

    hoy = timezone.localdate()
    if CierreCaja.objects.filter(caja=caja, fecha=hoy, turno=turno).exists():
        return JsonResponse({"ok": True, "cerrado": True, "borrador": None})

    borrador = _borrador_vigente(caja, hoy, turno)
    return JsonResponse(
        {
            "ok": True,
            "cerrado": False,
            "borrador": _datos_estado_borrador(borrador) if borrador else None,
        }
    )


@cuadre_caja_required
def egresos(request):
    """Registra egresos, devoluciones o abonos independientes de los cuadres."""
    if request.method == "POST":
        form = EgresoGeneralForm(request.POST, request.FILES)
        if form.is_valid():
            egreso = form.save(commit=False)
            egreso.tipo = egreso.tipo or TipoSalidaChoices.EGRESO
            egreso.moneda = egreso.moneda or MONEDA_BS
            egreso.monto = egreso.monto or Decimal("0.00")
            egreso.usuario = request.user
            egreso.save()
            if egreso.es_abono:
                mensaje_extra = " Registro informativo: no se resta de ningún total."
            else:
                mensaje_extra = ""
            messages.success(
                request,
                f"{egreso.get_tipo_display()} registrado correctamente.{mensaje_extra}",
            )
            return redirect("cuadre_caja:egresos")
        messages.error(request, "Revisa los datos del egreso, devolución o abono.")
    else:
        form = EgresoGeneralForm()

    registros = EgresoGeneral.objects.select_related("usuario")
    totales = registros.aggregate(
        cantidad=Count("id"),
        total_bs=Sum("monto", filter=Q(moneda=MONEDA_BS)),
        total_usd=Sum("monto", filter=Q(moneda=MONEDA_USD)),
    )
    totales["total_bs"] = totales["total_bs"] or Decimal("0.00")
    totales["total_usd"] = totales["total_usd"] or Decimal("0.00")
    totales["total_equivalente_usd"] = sum(
        (registro.equivalente_usd or Decimal("0.00") for registro in registros),
        Decimal("0.00"),
    )

    paginator = Paginator(registros, 20)
    pagina = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "cuadre_caja/egresos.html",
        {
            "form": form,
            "egresos": pagina,
            "totales": totales,
            "total_registros": paginator.count,
            "puede_confirmar_banco": _es_admin_o_soporte(request.user),
        },
    )


@cuadre_caja_required
@require_POST
def egreso_confirmar_banco(request, egreso_id):
    """Marca un egreso independiente como confirmado o no por el banco."""
    if not _es_admin_o_soporte(request.user):
        return JsonResponse(
            {"ok": False, "error": "No tienes permiso para confirmar egresos."},
            status=403,
        )

    egreso = get_object_or_404(EgresoGeneral, pk=egreso_id)
    valor = (request.POST.get("confirmado") or "").strip().upper()
    if valor not in {"SI", "NO", ""}:
        return JsonResponse({"ok": False, "error": "Valor inválido."}, status=400)

    egreso.confirmado_banco = valor
    egreso.save(update_fields=["confirmado_banco"])
    return JsonResponse(
        {"ok": True, "id": egreso.id, "confirmado": egreso.confirmado_banco}
    )


@cuadre_caja_required
@never_cache
def cerrar_caja(request, caja_id, turno=None):
    """Registra el cierre diario de una caja (turno fijo AM/PM si se indica)."""
    caja = get_object_or_404(
        Caja.objects.select_related("departamento"), pk=caja_id, activo=True
    )

    turnos_validos = {valor for valor, _ in TurnoChoices.choices}
    if turno is not None and turno not in turnos_validos:
        messages.error(request, "El turno indicado no es válido.")
        return redirect("cuadre_caja:departamento_detalle", caja.departamento.slug)

    hoy = timezone.localdate()
    turnos_registrados = set(
        CierreCaja.objects.filter(caja=caja, fecha=hoy).values_list("turno", flat=True)
    )

    # Si el turno específico ya está registrado hoy, no se permite repetirlo.
    if turno and turno in turnos_registrados:
        messages.error(
            request,
            f"La caja “{caja.nombre}” ya tiene registrado el turno {turno} para hoy "
            f"({hoy:%d/%m/%Y}).",
        )
        return redirect("cuadre_caja:departamento_detalle", caja.departamento.slug)

    # Si ya existen ambos turnos (AM y PM) para esta caja hoy, no se permite registrar otro cuadre.
    if TurnoChoices.AM in turnos_registrados and TurnoChoices.PM in turnos_registrados:
        messages.error(
            request,
            f"La caja “{caja.nombre}” ya tiene los turnos AM y PM registrados para hoy "
            f"({hoy:%d/%m/%Y}). No se puede registrar otro cuadre.",
        )
        return redirect("cuadre_caja:departamento_detalle", caja.departamento.slug)

    borrador_revision = 0
    borrador_actualizado = True
    novedades_iniciales = []
    movimientos_iniciales = []

    if request.method == "POST":
        # Las filas del formset se renumeran antes de validar para que ninguna
        # transacción se pierda si el navegador envía prefijos inconsistentes.
        datos_post = _normalizar_transacciones_post(request.POST)
        if not es_supervisor_o_superior(request.user):
            datos_post = _proteger_notas_pago_movil(datos_post)
        novedades_iniciales = _novedades_desde_post(datos_post)
        form = CierreCajaForm(datos_post, caja=caja, turno=turno)
        egresos_formset = EgresoCierreFormSet(
            datos_post, request.FILES, prefix="egresos", instance=CierreCaja()
        )
        tarjetas_egreso, egresos_total_forms, egresos_initial_forms = (
            _tarjetas_egreso(egresos_formset, datos_post)
        )
        transacciones_formset = CierreTransaccionFormSet(
            datos_post, prefix="transacciones", instance=CierreCaja()
        )
        imagenes_formset = ImagenCierreFormSet(
            datos_post, request.FILES, prefix="imagenes", instance=CierreCaja()
        )

        valido_form = form.is_valid()
        valido_egresos = egresos_formset.is_valid()
        valido_trans = transacciones_formset.is_valid()
        valido_imagenes = imagenes_formset.is_valid()

        if valido_form and valido_egresos and valido_trans and valido_imagenes:
            try:
                with transaction.atomic():
                    cierre = form.save(commit=False)
                    cierre.caja = caja
                    cierre.fecha = form.fecha
                    cierre.usuario = request.user
                    cierre.save()

                    egresos_formset.instance = cierre
                    egresos_formset.save()

                    imagenes_formset.instance = cierre
                    imagenes_formset.save()

                    transacciones_guardadas = transacciones_formset.save(commit=False)
                    total_bs = Decimal("0.00")
                    total_usd = Decimal("0.00")
                    transacciones_a_crear = []
                    for t in transacciones_guardadas:
                        t.cierre = cierre
                        transacciones_a_crear.append(t)
                        if MONEDA_POR_METODO.get(t.metodo_pago) == MONEDA_USD:
                            total_usd += t.monto or Decimal("0.00")
                        else:
                            total_bs += t.monto or Decimal("0.00")

                    if transacciones_a_crear:
                        CierreTransaccion.objects.bulk_create(transacciones_a_crear, batch_size=500)

                    if novedades_iniciales:
                        NovedadCierre.objects.bulk_create(
                            [
                                NovedadCierre(
                                    cierre=cierre,
                                    usuario=request.user,
                                    **novedad,
                                )
                                for novedad in novedades_iniciales
                            ],
                            batch_size=500,
                        )

                    cierre.total_bs = total_bs + (cierre.fondo_caja_bs or Decimal("0.00"))
                    cierre.total_usd = total_usd
                    cierre.save(update_fields=["total_bs", "total_usd"])

                    # El cuadre ya quedó registrado con éxito: se descarta el borrador compartido.
                    BorradorCierre.objects.filter(
                        caja=caja, fecha=hoy, turno=cierre.turno
                    ).delete()

                messages.success(
                    request,
                    f"Cierre registrado exitosamente para {caja.nombre} "
                    f"({cierre.get_turno_display()}).",
                )
                return redirect(
                    "cuadre_caja:departamento_detalle", caja.departamento.slug
                )
            except Exception as e:
                # La transacción ya se revirtió por completo (rollback). El
                # borrador se actualiza con lo enviado para que nada se pierda.
                logger.exception(
                    "Falló el guardado del cierre de %s (%s %s)",
                    caja,
                    hoy,
                    turno,
                )
                revision = _reconstruir_borrador_desde_post(
                    caja, hoy, turno, request, datos_post
                )
                borrador_actualizado = revision is not None
                if revision is not None:
                    borrador_revision = revision
                messages.error(
                    request, _mensaje_error_sistema(e, borrador_actualizado)
                )
        else:
            # Error de validación: no se intentó escribir nada en la base de
            # datos. Se conserva cada valor enviado y se detalla qué falló.
            revision = _reconstruir_borrador_desde_post(
                caja, hoy, turno, request, datos_post
            )
            borrador_actualizado = revision is not None
            if revision is not None:
                borrador_revision = revision
            detalle_errores = _formatear_errores_cierre(
                form,
                egresos_formset,
                transacciones_formset,
                imagenes_formset,
                borrador_actualizado,
            )
            messages.error(request, detalle_errores)
    else:
        borrador = _borrador_vigente(caja, hoy, turno) if turno else None
        datos_iniciales = {}
        # Filas del borrador agrupadas por método (múltiples por método)
        metodo_filas = {}
        if borrador:
            borrador_revision = borrador.revision
            novedades_iniciales = _normalizar_novedades(borrador.novedades)
            movimientos_iniciales = _normalizar_movimientos(borrador.movimientos)
            datos_iniciales = {
                "nombre_cajera": borrador.nombre_cajera,
                "tasa": borrador.tasa or None,
                "fondo_caja_bs": borrador.fondo_caja_bs or None,
                "observaciones": borrador.observaciones,
            }
            for t in borrador.transacciones.all():
                metodo_filas.setdefault(t.metodo_pago, []).append({
                    "banco": t.banco,
                    "monto": t.monto,
                    "ref": t.ref,
                    "notas": t.notas,
                })
            if borrador.usuario_id and borrador.usuario_id != request.user.id:
                messages.warning(
                    request,
                    f"Hay un borrador en curso de "
                    f"{borrador.usuario.get_username()} para esta caja y turno. "
                    f"Se continuará ese borrador compartido.",
                )
            else:
                messages.info(
                    request,
                    "Se restauró el borrador en curso. Se conserva 45 minutos "
                    "sin actividad.",
                )

        form = CierreCajaForm(caja=caja, turno=turno, initial=datos_iniciales)
        egresos_formset = EgresoCierreFormSet(
            prefix="egresos", instance=CierreCaja()
        )
        tarjetas_egreso, egresos_total_forms, egresos_initial_forms = (
            _tarjetas_egreso(
                egresos_formset, movimientos_iniciales=movimientos_iniciales
            )
        )
        imagenes_formset = ImagenCierreFormSet(
            prefix="imagenes", instance=CierreCaja()
        )

        # Construir tarjetas con múltiples filas por método.
        # Se usa índice global para los prefijos (transacciones-0, -1, -2...)
        # de forma que el formset del POST los recoja todos sin conflictos.
        global_index = 0
        tarjetas_metodo = []
        for valor, etiqueta in MetodoPagoChoices.choices:
            # Al menos 1 fila vacía por método (aunque no haya borrador)
            filas_datos = metodo_filas.pop(valor, [{}])
            forms_fila = []
            for datos in filas_datos:
                forms_fila.append(
                    CierreTransaccionForm(
                        initial={
                            "metodo_pago": valor,
                            "banco": datos.get("banco", ""),
                            "monto": datos.get("monto", ""),
                            "ref": datos.get("ref", ""),
                            "notas": datos.get("notas", ""),
                        },
                        prefix=f"transacciones-{global_index}",
                    )
                )
                global_index += 1
            tarjetas_metodo.append({
                "valor": valor,
                "etiqueta": etiqueta,
                "moneda": MONEDA_POR_METODO.get(valor, MONEDA_BS),
                "forms": forms_fila,
                "corregir": False,
            })

        # Filas de un borrador con un método desconocido o vacío: no se
        # descartan, se muestran aparte para que el usuario corrija el método.
        filas_sin_metodo = [
            (metodo, datos)
            for metodo, filas_datos in metodo_filas.items()
            for datos in filas_datos
        ]
        if filas_sin_metodo:
            forms_fila = []
            for metodo, datos in filas_sin_metodo:
                forms_fila.append(
                    CierreTransaccionForm(
                        initial={
                            "metodo_pago": metodo,
                            "banco": datos.get("banco", ""),
                            "monto": datos.get("monto", ""),
                            "ref": datos.get("ref", ""),
                            "notas": datos.get("notas", ""),
                        },
                        prefix=f"transacciones-{global_index}",
                    )
                )
                global_index += 1
            tarjetas_metodo.append({
                "valor": "SIN_METODO",
                "etiqueta": "Sin método de pago (corrige)",
                "moneda": MONEDA_BS,
                "forms": forms_fila,
                "corregir": True,
            })

        transacciones_total_forms = global_index
        transacciones_initial_forms = 0

        # Formset vacío sólo para el management_form
        transacciones_formset = CierreTransaccionFormSet(
            prefix="transacciones",
            instance=CierreCaja(),
        )

    filas_bs, filas_usd = _filas_formulario(form)

    if request.method == "POST":
        # Reconstruir tarjetas agrupando los forms bound por método de pago.
        metodo_forms = {valor: [] for valor, _ in MetodoPagoChoices.choices}
        sobrantes = []
        for f in transacciones_formset.forms:
            metodo = datos_post.get(f"{f.prefix}-metodo_pago", "")
            if metodo in metodo_forms:
                metodo_forms[metodo].append(f)
            elif _fila_transaccion_tiene_datos(f):
                # Fila con datos pero con método inválido o vacío. Si no se
                # muestra, el usuario perdería de vista lo que escribió.
                sobrantes.append(f)

        tarjetas_metodo = [
            {
                "valor": valor,
                "etiqueta": etiqueta,
                "moneda": MONEDA_POR_METODO.get(valor, MONEDA_BS),
                "forms": metodo_forms.get(valor, []),
                "corregir": False,
            }
            for valor, etiqueta in MetodoPagoChoices.choices
        ]
        if sobrantes:
            tarjetas_metodo.append({
                "valor": "SIN_METODO",
                "etiqueta": "Sin método de pago (corrige)",
                "moneda": MONEDA_BS,
                "forms": sobrantes,
                "corregir": True,
            })
        transacciones_total_forms = transacciones_formset.total_form_count()
        transacciones_initial_forms = transacciones_formset.initial_form_count()

    rol = getattr(getattr(request.user, "perfilusuario", None), "rol", "") or ""
    puede_editar_notas_pago_movil = es_supervisor_o_superior(request.user)
    puede_eliminar_transacciones = request.user.is_superuser or rol.lower() in {
        "supervisor_cuadre_caja",
        "supervisor_caja",
        "supervisor",
        "soporte",
        "admin",
    }

    return render(
        request,
        "cuadre_caja/cerrar_caja.html",
        {
            "caja": caja,
            "form": form,
            "fecha": form.fecha,
            "turno_fijo": turno,
            "filas_bs": filas_bs,
            "filas_usd": filas_usd,
            "egresos_formset": egresos_formset,
            "tarjetas_egreso": tarjetas_egreso,
            "tipos_movimiento": TIPOS_MOVIMIENTO,
            "egresos_total_forms": egresos_total_forms,
            "egresos_initial_forms": egresos_initial_forms,
            "transacciones_formset": transacciones_formset,
            "tarjetas_metodo": tarjetas_metodo,
            "transacciones_total_forms": transacciones_total_forms,
            "transacciones_initial_forms": transacciones_initial_forms,
            "imagenes_formset": imagenes_formset,
            "MONEDA_BS": MONEDA_BS,
            "MONEDA_USD": MONEDA_USD,
            "bancos_choices": BANCOS_CHOICES,
            "puede_eliminar_transacciones": puede_eliminar_transacciones,
            "puede_editar_notas_pago_movil": puede_editar_notas_pago_movil,
            "novedades_iniciales": novedades_iniciales,
            "metodos_etiquetas": {
                valor: etiqueta for valor, etiqueta in MetodoPagoChoices.choices
            },
            "borrador_revision": borrador_revision,
        },
    )


def _obtener_cierre_completo(cierre_id):
    """Carga un cierre con todas sus relaciones para detalle y ajuste."""
    return get_object_or_404(
        CierreCaja.objects.select_related(
            "caja__departamento", "usuario"
        ).prefetch_related(
            "detalles",
            "transacciones",
            "egresos",
            "imagenes",
            "novedades__usuario",
        ),
        pk=cierre_id,
    )


def _agrupar_novedades(novedades):
    """Agrupa transacciones eliminadas por método de pago."""
    grupos = []
    for valor, etiqueta in MetodoPagoChoices.choices:
        items = [n for n in novedades if n.metodo_pago == valor]
        if items:
            grupos.append(
                {
                    "valor": valor,
                    "etiqueta": etiqueta,
                    "moneda": MONEDA_POR_METODO.get(valor, MONEDA_BS),
                    "items": items,
                    "total": sum((n.monto for n in items), Decimal("0.00")),
                }
            )
    return grupos


def _datos_cierre(cierre):
    """Reúne todos los datos asociados a un cierre ya registrado."""
    orden_metodos = {
        valor: indice for indice, (valor, _) in enumerate(MetodoPagoChoices.choices)
    }
    detalles = sorted(
        cierre.detalles.all(),
        key=lambda detalle: orden_metodos.get(detalle.metodo_pago, 99),
    )

    egresos = list(cierre.egresos.all())
    vueltos = [egreso for egreso in egresos if egreso.es_vuelto]
    adicionales = [egreso for egreso in egresos if egreso.es_ingreso_adicional]
    informativos = [
        egreso
        for egreso in egresos
        if not egreso.es_vuelto and not egreso.es_ingreso_adicional
    ]

    def total_egresos(grupo, moneda):
        return sum(
            (egreso.monto for egreso in grupo if egreso.moneda == moneda),
            Decimal("0.00"),
        )

    total_vueltos_bs = total_egresos(vueltos, MONEDA_BS)
    total_vueltos_usd = total_egresos(vueltos, MONEDA_USD)
    total_adicionales_bs = total_egresos(adicionales, MONEDA_BS)
    total_adicionales_usd = total_egresos(adicionales, MONEDA_USD)
    total_devoluciones_bs = total_egresos(informativos, MONEDA_BS)
    total_devoluciones_usd = total_egresos(informativos, MONEDA_USD)

    transacciones = list(cierre.transacciones.all())
    imagenes = list(cierre.imagenes.all())
    novedades = list(cierre.novedades.all())

    novedades_por_metodo = _agrupar_novedades(novedades)

    distribucion_bs, total_distribucion_bs = _montos_por_metodo(
        transacciones, detalles, MONEDA_BS
    )
    distribucion_usd, total_distribucion_usd = _montos_por_metodo(
        transacciones, detalles, MONEDA_USD
    )

    # Compatibilidad con cierres antiguos que solo tienen el total registrado.
    if total_distribucion_bs == 0 and cierre.total_bs:
        distribucion_bs.append(
            {
                "valor": "LEGADO_BS",
                "metodo": "Total registrado",
                "monto": cierre.total_bs,
                "bancos": [],
            }
        )
        total_distribucion_bs = cierre.total_bs
    if total_distribucion_usd == 0 and cierre.total_usd:
        distribucion_usd.append(
            {
                "valor": "LEGADO_USD",
                "metodo": "Total registrado",
                "monto": cierre.total_usd,
                "bancos": [],
            }
        )
        total_distribucion_usd = cierre.total_usd

    return {
        "cierre": cierre,
        "caja": cierre.caja,
        "detalles": detalles,
        "distribucion_bs": distribucion_bs,
        "distribucion_usd": distribucion_usd,
        "total_distribucion_bs": total_distribucion_bs,
        "total_distribucion_usd": total_distribucion_usd,
        "egresos": egresos,
        "vueltos": vueltos,
        "adicionales": adicionales,
        "informativos": informativos,
        "total_vueltos_bs": total_vueltos_bs,
        "total_vueltos_usd": total_vueltos_usd,
        "total_adicionales_bs": total_adicionales_bs,
        "total_adicionales_usd": total_adicionales_usd,
        "total_devoluciones_bs": total_devoluciones_bs,
        "total_devoluciones_usd": total_devoluciones_usd,
        "transacciones": transacciones,
        "imagenes": imagenes,
        "novedades": novedades,
        "novedades_por_metodo": novedades_por_metodo,
        "total_novedades": len(novedades),
    }


@cuadre_caja_required
@require_POST
def cierre_cuadre_actualizar(request, cierre_id):
    """Actualiza el cuadre Sí/No. Solo lo pueden modificar admin y soporte."""
    if not _es_admin_o_soporte(request.user):
        messages.error(request, "Solo soporte o administrador pueden modificar el cuadre.")
        return redirect("cuadre_caja:cierre_detalle", cierre_id=cierre_id)

    cierre = get_object_or_404(CierreCaja, pk=cierre_id)
    cuadre = (request.POST.get("cuadre") or "").upper()
    if cuadre not in {"SI", "NO"}:
        messages.error(request, "Selecciona una opción válida para el cuadre.")
        return redirect("cuadre_caja:cierre_detalle", cierre_id=cierre_id)

    cierre.cuadre_si_no = cuadre
    cierre.save(update_fields=["cuadre_si_no"])
    messages.success(request, "Cuadre actualizado correctamente.")
    return redirect("cuadre_caja:cierre_detalle", cierre_id=cierre_id)


@cuadre_caja_required
def cierre_detalle(request, cierre_id):
    """Comprobante de un cierre registrado."""
    cierre = _obtener_cierre_completo(cierre_id)
    contexto = _datos_cierre(cierre)
    contexto["puede_editar_cuadre"] = _es_admin_o_soporte(request.user)
    return render(request, "cuadre_caja/cierre_detalle.html", contexto)


def _errores_formset_ajuste(formset):
    """Devuelve errores legibles del formset, indicando la fila y el campo."""
    detalles = [str(error) for error in formset.non_form_errors()]

    for indice, form in enumerate(formset.forms):
        if not form.errors:
            continue
        if form.instance and form.instance.pk:
            etiqueta = f"Transacción #{form.instance.pk}"
        else:
            etiqueta = f"Nueva transacción {indice + 1}"
        partes = []
        for campo, errores in form.errors.items():
            field = form.fields.get(campo)
            nombre = field.label if field and field.label else campo
            mensajes = ", ".join(str(error) for error in errores)
            partes.append(f"{nombre}: {mensajes}")
        if partes:
            detalles.append(f"{etiqueta} → " + "; ".join(partes))

    return detalles


def _registrar_nota_ajuste(cierre, user, formset):
    """Anexa a las observaciones un resumen del ajuste realizado."""
    agregadas = len(formset.new_objects)
    quitadas = len(formset.deleted_objects)
    editadas = 0

    for form in formset.initial_forms:
        if form in formset.deleted_forms:
            continue
        hubo_cambio = False
        for nombre in (
            "metodo_pago",
            "banco",
            "monto",
            "ref",
            "notas",
            "confirmado_banco",
        ):
            if nombre not in form.fields:
                continue
            inicial = form.initial.get(nombre)
            actual = form.cleaned_data.get(nombre)
            if str(inicial or "").strip() != str(actual or "").strip():
                hubo_cambio = True
                break
        if hubo_cambio:
            editadas += 1

    if not (agregadas or editadas or quitadas):
        return

    ahora = timezone.localtime(timezone.now()).strftime("%d/%m/%Y %H:%M")
    usuario = user.get_full_name() or user.get_username()
    partes = []
    if agregadas:
        partes.append(f"{agregadas} agregada(s)")
    if editadas:
        partes.append(f"{editadas} editada(s)")
    if quitadas:
        partes.append(f"{quitadas} quitada(s)")

    nota = f"[AJUSTE {ahora}] {usuario}: " + ", ".join(partes) + "."
    observaciones = (cierre.observaciones or "").strip()
    cierre.observaciones = (
        f"{observaciones}\n{nota}" if observaciones else nota
    )
    cierre.save(update_fields=["observaciones"])


def _registrar_novedades_eliminadas(cierre, user, eliminadas):
    """Guarda como novedades las transacciones quitadas durante un ajuste."""
    nuevas = []
    for transaccion in eliminadas:
        monto = transaccion.monto or Decimal("0.00")
        ref = (transaccion.ref or "").strip()
        # Solo interesan las que tenían monto y/o referencia.
        if monto <= 0 and not ref:
            continue
        nuevas.append(
            NovedadCierre(
                cierre=cierre,
                metodo_pago=transaccion.metodo_pago,
                banco=transaccion.banco,
                monto=monto,
                ref=transaccion.ref,
                notas=transaccion.notas,
                usuario=user,
            )
        )
    if nuevas:
        NovedadCierre.objects.bulk_create(nuevas, batch_size=500)


def _recalcular_totales_cierre(cierre):
    """Recalcula los totales Bs/USD a partir de las transacciones vigentes."""
    total_bs = Decimal("0.00")
    total_usd = Decimal("0.00")
    transacciones = CierreTransaccion.objects.filter(cierre=cierre).only(
        "metodo_pago", "monto"
    )
    for transaccion in transacciones:
        monto = transaccion.monto or Decimal("0.00")
        if MONEDA_POR_METODO.get(transaccion.metodo_pago) == MONEDA_USD:
            total_usd += monto
        else:
            total_bs += monto
    cierre.total_bs = total_bs + (cierre.fondo_caja_bs or Decimal("0.00"))
    cierre.total_usd = total_usd
    cierre.save(update_fields=["total_bs", "total_usd"])


def _tarjetas_transacciones_ajuste(formset):
    """Agrupa los formularios del formset por método para mostrarlos como en el cuadre."""
    iniciales = formset.initial_form_count()
    existentes = list(formset.forms[:iniciales])
    extras = list(formset.forms[iniciales:])
    extras_ids = {id(form) for form in extras}

    por_metodo = {valor: [] for valor, _ in MetodoPagoChoices.choices}
    sobrantes = []
    extras_usados = set()

    def metodo_de(form):
        if form.is_bound:
            return (form.data.get(f"{form.prefix}-metodo_pago") or "").strip()
        return (form.initial.get("metodo_pago") or "").strip()

    # Todas las filas que se rendericen deben pertenecer al formset; si se
    # crean formularios sueltos con prefijos fuera de TOTAL_FORMS, Django los
    # ignora al hacer POST y parece que "no se guarda nada".
    for form in existentes + extras:
        metodo = metodo_de(form)
        if metodo in por_metodo:
            por_metodo[metodo].append(form)
            if id(form) in extras_ids:
                extras_usados.add(id(form))
        elif metodo or form.has_changed():
            sobrantes.append(form)

    # Cada método sin transacciones recibe una fila vacía real del formset.
    for valor, etiqueta in MetodoPagoChoices.choices:
        if por_metodo[valor]:
            continue
        extra = next((f for f in extras if id(f) not in extras_usados), None)
        if extra is not None:
            extra.initial["metodo_pago"] = valor
            por_metodo[valor].append(extra)
            extras_usados.add(id(extra))

    tarjetas = []
    for valor, etiqueta in MetodoPagoChoices.choices:
        tarjetas.append(
            {
                "valor": valor,
                "etiqueta": etiqueta,
                "moneda": MONEDA_POR_METODO.get(valor, MONEDA_BS),
                "forms": por_metodo[valor],
            }
        )

    if sobrantes:
        tarjetas.append(
            {
                "valor": "SIN_METODO",
                "etiqueta": "Sin método de pago (corrige)",
                "moneda": MONEDA_BS,
                "forms": sobrantes,
                "corregir": True,
            }
        )
    return tarjetas, formset.total_form_count()


@supervisor_required
@never_cache
def cierre_ajustar(request, cierre_id):
    """Ajusta las transacciones de un cierre: agregar, editar o quitar."""
    cierre = _obtener_cierre_completo(cierre_id)
    puede_confirmar = _es_admin_o_soporte(request.user)
    form_kwargs = {"puede_confirmar": puede_confirmar}
    errores_ajuste = []

    if request.method == "POST":
        formset = CierreTransaccionAjusteFormSet(
            request.POST,
            instance=cierre,
            prefix="transacciones",
            form_kwargs=form_kwargs,
        )
        if formset.is_valid():
            try:
                with transaction.atomic():
                    eliminadas = [
                        form.instance
                        for form in formset.deleted_forms
                        if form.instance and form.instance.pk
                    ]
                    formset.save()
                    _registrar_novedades_eliminadas(cierre, request.user, eliminadas)
                    _recalcular_totales_cierre(cierre)
                    _registrar_nota_ajuste(cierre, request.user, formset)
                messages.success(
                    request,
                    "Transacciones ajustadas correctamente. Los totales del cierre se recalcularon.",
                )
                return redirect("cuadre_caja:cierre_ajustar", cierre_id=cierre.id)
            except Exception as exc:
                logger.exception("Falló el ajuste del cierre %s", cierre_id)
                detalle = str(exc) or exc.__class__.__name__
                errores_ajuste = [f"Error al guardar: {detalle}"]
                messages.error(
                    request,
                    "No se pudo guardar el ajuste. Detalle: " + detalle,
                )
        else:
            errores_ajuste = _errores_formset_ajuste(formset)
            detalle = " | ".join(errores_ajuste) if errores_ajuste else "Errores desconocidos en el formulario."
            messages.error(
                request,
                "No se pudo guardar el ajuste. " + detalle,
            )
        # Se recarga para mostrar los datos vigentes junto a los errores.
        cierre = _obtener_cierre_completo(cierre_id)
    else:
        formset = CierreTransaccionAjusteFormSet(
            instance=cierre,
            prefix="transacciones",
            form_kwargs=form_kwargs,
        )

    tarjetas, transacciones_total_forms = _tarjetas_transacciones_ajuste(formset)
    contexto = _datos_cierre(cierre)
    contexto.update(
        {
            "formset": formset,
            "puede_confirmar": puede_confirmar,
            "tarjetas_metodo": tarjetas,
            "transacciones_total_forms": transacciones_total_forms,
            "transacciones_initial_forms": formset.initial_form_count(),
            "filas_bs": contexto["distribucion_bs"],
            "filas_usd": contexto["distribucion_usd"],
            "bancos_choices": BANCOS_CHOICES,
            "puede_eliminar_transacciones": True,
            "errores_ajuste": errores_ajuste,
        }
    )
    return render(request, "cuadre_caja/cierre_ajustar.html", contexto)


@supervisor_required
def historial(request):
    """Listado de cierres con filtros por departamento, turno, cajera y fecha."""
    form = CierreHistorialFiltroForm(request.GET or None)
    cierres = CierreCaja.objects.select_related(
        "caja__departamento", "usuario"
    ).prefetch_related("egresos").order_by("-fecha", "-fecha_registro")

    if form.is_valid():
        departamento = form.cleaned_data.get("departamento")
        turno = form.cleaned_data.get("turno")
        cajera = form.cleaned_data.get("cajera")
        desde = form.cleaned_data.get("desde")
        hasta = form.cleaned_data.get("hasta")

        if departamento:
            cierres = cierres.filter(caja__departamento=departamento)
        if turno:
            cierres = cierres.filter(turno=turno)
        if cajera:
            cierres = cierres.filter(nombre_cajera__icontains=cajera)
        if desde:
            cierres = cierres.filter(fecha__gte=desde)
        if hasta:
            cierres = cierres.filter(fecha__lte=hasta)

    totales = cierres.aggregate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
    )

    # El historial se organiza en "carpetas" por día: se pagina por fecha y,
    # al abrir una carpeta, se muestra el desglose completo de ese día.
    fechas = cierres.order_by("-fecha").values_list("fecha", flat=True).distinct()
    paginator = Paginator(fechas, 15)
    pagina = paginator.get_page(request.GET.get("page"))
    fechas_pagina = list(pagina.object_list)

    cierres_pagina = list(
        cierres.filter(fecha__in=fechas_pagina).order_by(
            "-fecha",
            "caja__departamento__orden",
            "caja__departamento__nombre",
            "caja__numero",
            "turno",
        )
    )

    cierres_por_fecha = {}
    for cierre in cierres_pagina:
        cierres_por_fecha.setdefault(cierre.fecha, []).append(cierre)

    pagos_movil_no_confirmados = set(
        CierreTransaccion.objects.filter(
            cierre_id__in=[cierre.id for cierre in cierres_pagina],
            metodo_pago=MetodoPagoChoices.PAGO_MOVIL,
            confirmado_banco="NO",
        ).values_list("cierre_id", flat=True)
    )

    dias = []
    for fecha in fechas_pagina:
        cierres_dia = cierres_por_fecha.get(fecha, [])
        departamentos = {}
        total_bs = Decimal("0.00")
        total_usd = Decimal("0.00")
        total_equivalente_bs = Decimal("0.00")
        total_equivalente_usd = Decimal("0.00")

        for cierre in cierres_dia:
            grupo = departamentos.setdefault(
                cierre.caja.departamento_id,
                {
                    "departamento": cierre.caja.departamento,
                    "cierres": [],
                    "cantidad": 0,
                    "total_bs": Decimal("0.00"),
                    "total_usd": Decimal("0.00"),
                    "total_equivalente_bs": Decimal("0.00"),
                    "total_equivalente_usd": Decimal("0.00"),
                },
            )
            grupo["cierres"].append(cierre)
            grupo["cantidad"] += 1
            grupo["total_bs"] += cierre.total_bs or Decimal("0.00")
            grupo["total_usd"] += cierre.total_usd or Decimal("0.00")
            grupo["total_equivalente_bs"] += cierre.total_equivalente_bs
            grupo["total_equivalente_usd"] += cierre.total_equivalente_usd

            total_bs += cierre.total_bs or Decimal("0.00")
            total_usd += cierre.total_usd or Decimal("0.00")
            total_equivalente_bs += cierre.total_equivalente_bs
            total_equivalente_usd += cierre.total_equivalente_usd

        dias.append(
            {
                "fecha": fecha,
                "cierres": cierres_dia,
                "cantidad": len(cierres_dia),
                "departamentos": list(departamentos.values()),
                "total_bs": total_bs,
                "total_usd": total_usd,
                "total_equivalente_bs": total_equivalente_bs,
                "total_equivalente_usd": total_equivalente_usd,
            }
        )

    return render(
        request,
        "cuadre_caja/historial.html",
        {
            "form": form,
            "dias": dias,
            "pagina": pagina,
            "totales": totales,
            "total_registros": cierres.count(),
            "total_dias": paginator.count,
            "pagos_movil_no_confirmados": pagos_movil_no_confirmados,
            "cierres_ajuste": cierres_pagina,
        },
    )


@cuadre_caja_required
def novedades(request):
    """Listado de novedades de todos los cierres, agrupadas por método."""
    form = CierreHistorialFiltroForm(request.GET or None)
    queryset = NovedadCierre.objects.select_related(
        "cierre__caja__departamento", "usuario"
    ).order_by("-creado_en", "-id")

    if form.is_valid():
        datos = form.cleaned_data
        if datos.get("departamento"):
            queryset = queryset.filter(
                cierre__caja__departamento=datos["departamento"]
            )
        if datos.get("turno"):
            queryset = queryset.filter(cierre__turno=datos["turno"])
        if datos.get("cajera"):
            queryset = queryset.filter(
                cierre__nombre_cajera__icontains=datos["cajera"]
            )
        if datos.get("desde"):
            queryset = queryset.filter(cierre__fecha__gte=datos["desde"])
        if datos.get("hasta"):
            queryset = queryset.filter(cierre__fecha__lte=datos["hasta"])

    paginador = Paginator(queryset, 30)
    pagina = paginador.get_page(request.GET.get("page"))
    return render(
        request,
        "cuadre_caja/novedades.html",
        {
            "form": form,
            "pagina": pagina,
            "grupos": _agrupar_novedades(list(pagina.object_list)),
            "total_novedades": paginador.count,
        },
    )


@supervisor_required
@require_POST
def cierre_eliminar(request, cierre_id):
    """Elimina un cierre de caja específico y sus datos relacionados."""
    cierre = get_object_or_404(
        CierreCaja.objects.select_related("caja__departamento"),
        pk=cierre_id,
    )
    descripcion = f"Cierre de {cierre.caja.nombre} ({cierre.get_turno_display()}) del {cierre.fecha.strftime('%d/%m/%Y')}"
    cierre.delete()
    messages.success(request, f"{descripcion} ha sido eliminado exitosamente.")

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url:
        return redirect(next_url)
    return redirect("cuadre_caja:historial")


@supervisor_required
def revision_pago_movil(request, cierre_id):
    """Devuelve solo las transacciones de pago móvil de un cierre."""
    cierre = get_object_or_404(
        CierreCaja.objects.select_related("caja__departamento"),
        pk=cierre_id,
    )
    transacciones = (
        cierre.transacciones.filter(metodo_pago=MetodoPagoChoices.PAGO_MOVIL)
        .order_by("id")
        .values("id", "banco", "monto", "ref", "notas", "confirmado_banco")
    )
    items = [
        {
            "id": t["id"],
            "banco": t["banco"] or "-",
            "monto": float(t["monto"] or 0),
            "ref": t["ref"] or "-",
            "notas": t["notas"] or "",
            "confirmado_banco": t["confirmado_banco"],
        }
        for t in transacciones
    ]

    return JsonResponse(
        {
            "cierre": {
                "id": cierre.id,
                "caja": cierre.caja.nombre,
                "fecha": cierre.fecha.strftime("%d/%m/%Y"),
                "turno": cierre.get_turno_display(),
                "cajera": cierre.nombre_cajera,
            },
            "transacciones": items,
            "cantidad": len(items),
            "total": round(sum(item["monto"] for item in items), 2),
            "puede_confirmar": _es_admin_o_soporte(request.user),
            "tiene_no": any(item["confirmado_banco"] == "NO" for item in items),
        }
    )


def _es_admin_o_soporte(user):
    """Solo administradores y soporte pueden confirmar pagos con el banco."""
    rol = getattr(getattr(user, "perfilusuario", None), "rol", "") or ""
    return bool(user.is_superuser) or rol.lower() in {"admin", "soporte"}


@supervisor_required
@require_POST
def pago_movil_confirmar(request, transaccion_id):
    """Marca una transacción de pago móvil como confirmada o no por el banco."""
    if not _es_admin_o_soporte(request.user):
        return JsonResponse(
            {"ok": False, "error": "No tienes permiso para confirmar pagos."},
            status=403,
        )

    transaccion = get_object_or_404(
        CierreTransaccion,
        pk=transaccion_id,
        metodo_pago=MetodoPagoChoices.PAGO_MOVIL,
    )
    valor = (request.POST.get("confirmado") or "").strip().upper()
    if valor not in {"SI", "NO"}:
        return JsonResponse({"ok": False, "error": "Valor inválido."}, status=400)

    transaccion.confirmado_banco = valor
    transaccion.save(update_fields=["confirmado_banco"])
    return JsonResponse(
        {"ok": True, "id": transaccion.id, "confirmado": valor}
    )


@supervisor_required
def reportes(request):
    """Reportes por turno, caja y departamento para día, semana, mes o año."""
    hoy = timezone.localdate()

    # Al abrir el reporte sin filtros, mostrar el último día con cierres
    # registrados para que el reporte no aparezca vacío.
    fecha_inicial = hoy
    if not request.GET:
        ultima_fecha = (
            CierreCaja.objects.order_by("-fecha")
            .values_list("fecha", flat=True)
            .first()
        )
        if ultima_fecha:
            fecha_inicial = ultima_fecha

    form = ReporteFiltroForm(
        request.GET or None,
        initial={"fecha": fecha_inicial, "periodo": ReporteFiltroForm.PERIODO_DIA},
    )

    periodo = ReporteFiltroForm.PERIODO_DIA
    fecha_referencia = fecha_inicial
    departamento = None
    caja = None
    turno = None

    if form.is_valid():
        periodo = form.cleaned_data.get("periodo") or ReporteFiltroForm.PERIODO_DIA
        fecha_referencia = form.cleaned_data.get("fecha") or hoy
        departamento = form.cleaned_data.get("departamento")
        caja = form.cleaned_data.get("caja")
        turno = form.cleaned_data.get("turno")

    fecha_inicio, fecha_fin = _rango_periodo(periodo, fecha_referencia)

    cierres = CierreCaja.objects.select_related(
        "caja__departamento"
    ).filter(fecha__gte=fecha_inicio, fecha__lte=fecha_fin)

    if departamento:
        cierres = cierres.filter(caja__departamento=departamento)
    if caja:
        cierres = cierres.filter(caja=caja)
    if turno:
        cierres = cierres.filter(turno=turno)

    cierres = list(
        cierres.prefetch_related("egresos").order_by(
            "caja__departamento__orden",
            "caja__departamento__nombre",
            "caja__numero",
            "fecha",
            "turno",
        )
    )

    grupos, total_general, resumen_turnos = _resumen_cierres(cierres)

    # El reporte se divide por departamentos existentes: se muestra un bloque
    # por cada departamento activo, aunque no tenga cierres en el periodo, más
    # los departamentos inactivos que sí tengan movimientos (para no ocultar
    # información histórica).
    cero = Decimal("0.00")
    grupos_por_departamento = {grupo["departamento"].id: grupo for grupo in grupos}
    # Si se filtra por caja, el reporte se limita al departamento de esa caja.
    departamento_filtrado = departamento
    if departamento_filtrado is None and caja is not None:
        departamento_filtrado = caja.departamento
    consulta_departamentos = Departamento.objects.filter(activo=True)
    if departamento_filtrado:
        consulta_departamentos = consulta_departamentos.filter(
            pk=departamento_filtrado.pk
        )

    secciones_departamento = []
    departamentos_vistos = set()
    for depto in consulta_departamentos.order_by("orden", "nombre"):
        grupo = grupos_por_departamento.get(depto.id)
        if grupo is None:
            grupo = {
                "departamento": depto,
                "lista_cajas": [],
                "cantidad": 0,
                "total_bs": cero,
                "total_usd": cero,
                "total_equivalente_bs": cero,
                "total_equivalente_usd": cero,
            }
        secciones_departamento.append(grupo)
        departamentos_vistos.add(depto.id)

    for grupo in grupos:
        if grupo["departamento"].id in departamentos_vistos:
            continue
        secciones_departamento.append(grupo)

    # Vueltos de caja registrados dentro de los cuadres filtrados.
    vueltos_cuadre = EgresoCierre.objects.filter(
        cierre__in=cierres, tipo=TipoSalidaChoices.EGRESO
    )
    totales_vueltos = vueltos_cuadre.aggregate(
        cantidad=Count("id"),
        total_bs=Sum("monto", filter=Q(moneda=MONEDA_BS)),
        total_usd=Sum("monto", filter=Q(moneda=MONEDA_USD)),
    )
    totales_vueltos["total_bs"] = totales_vueltos["total_bs"] or Decimal("0.00")
    totales_vueltos["total_usd"] = totales_vueltos["total_usd"] or Decimal("0.00")

    # En reportes solo se contabilizan los insumos como movimientos que suman.
    # Créditos y abonos siguen sumando en el cuadre, pero no en este reporte.
    movimientos_adicionales = EgresoCierre.objects.filter(
        cierre__in=cierres,
        tipo=TipoSalidaChoices.INSUMOS,
    ).select_related("cierre__caja")
    totales_adicionales = movimientos_adicionales.aggregate(
        cantidad=Count("id"),
        total_bs=Sum("monto", filter=Q(moneda=MONEDA_BS)),
        total_usd=Sum("monto", filter=Q(moneda=MONEDA_USD)),
    )
    totales_adicionales["total_bs"] = (
        totales_adicionales["total_bs"] or Decimal("0.00")
    )
    totales_adicionales["total_usd"] = (
        totales_adicionales["total_usd"] or Decimal("0.00")
    )

    desglose_adicionales = []
    for valor, etiqueta in ((TipoSalidaChoices.INSUMOS, "Insumos"),):
        filtro = movimientos_adicionales.filter(tipo=valor)
        totales_tipo = filtro.aggregate(
            cantidad=Count("id"),
            total_bs=Sum("monto", filter=Q(moneda=MONEDA_BS)),
            total_usd=Sum("monto", filter=Q(moneda=MONEDA_USD)),
        )
        desglose_adicionales.append(
            {
                "tipo": etiqueta,
                "cantidad": totales_tipo["cantidad"] or 0,
                "total_bs": totales_tipo["total_bs"] or Decimal("0.00"),
                "total_usd": totales_tipo["total_usd"] or Decimal("0.00"),
            }
        )

    adicionales_recientes = movimientos_adicionales.order_by(
        "-cierre__fecha", "-id"
    )[:10]

    # Egresos y devoluciones independientes (no pertenecen a ningún cuadre).
    inicio_dt = timezone.make_aware(datetime.combine(fecha_inicio, time.min))
    fin_dt = timezone.make_aware(
        datetime.combine(fecha_fin + timedelta(days=1), time.min)
    )
    independientes = EgresoGeneral.objects.filter(
        fecha_registro__gte=inicio_dt,
        fecha_registro__lt=fin_dt,
    ).select_related("usuario")
    totales_independientes = independientes.aggregate(
        cantidad=Count("id"),
        total_bs=Sum("monto", filter=Q(moneda=MONEDA_BS)),
        total_usd=Sum("monto", filter=Q(moneda=MONEDA_USD)),
    )
    totales_independientes["total_bs"] = (
        totales_independientes["total_bs"] or Decimal("0.00")
    )
    totales_independientes["total_usd"] = (
        totales_independientes["total_usd"] or Decimal("0.00")
    )

    # Abonos independientes (fuera de un cuadre): solo informativos, no suman ni restan.
    abonos_independientes = independientes.filter(tipo=TipoSalidaChoices.ABONO)
    totales_abonos = abonos_independientes.aggregate(
        cantidad=Count("id"),
        total_bs=Sum("monto", filter=Q(moneda=MONEDA_BS)),
        total_usd=Sum("monto", filter=Q(moneda=MONEDA_USD)),
    )
    totales_abonos["total_bs"] = totales_abonos["total_bs"] or Decimal("0.00")
    totales_abonos["total_usd"] = totales_abonos["total_usd"] or Decimal("0.00")

    egresos_independientes = independientes.order_by("-fecha_registro")[:10]

    # Conteo por método de pago y por banco de los cierres filtrados.
    cierres_ids = [cierre.id for cierre in cierres]
    transacciones = list(
        CierreTransaccion.objects.filter(cierre_id__in=cierres_ids)
    )
    detalles = list(
        DetalleCierre.objects.filter(cierre_id__in=cierres_ids)
    )

    conteo = Counter()
    total_bs_por_metodo = defaultdict(lambda: Decimal("0.00"))
    total_usd_por_metodo = defaultdict(lambda: Decimal("0.00"))
    transacciones_por_cierre = {}
    for transaccion in transacciones:
        transacciones_por_cierre.setdefault(
            transaccion.cierre_id, []
        ).append(transaccion)
    detalles_por_cierre = {}
    for detalle in detalles:
        detalles_por_cierre.setdefault(detalle.cierre_id, []).append(detalle)

    for cierre in cierres:
        registros = transacciones_por_cierre.get(cierre.id)
        usa_detalles = not registros
        if usa_detalles:
            registros = detalles_por_cierre.get(cierre.id, [])
        for registro in registros:
            conteo[registro.metodo_pago] += 1
            if usa_detalles:
                monto_bs = registro.monto_bs or Decimal("0.00")
                monto_usd = registro.monto_usd or Decimal("0.00")
                total_bs_por_metodo[registro.metodo_pago] += monto_bs
                total_usd_por_metodo[registro.metodo_pago] += monto_usd
                if cierre.tasa:
                    total_bs_por_metodo[registro.metodo_pago] += (
                        monto_usd * cierre.tasa
                    )
                    total_usd_por_metodo[registro.metodo_pago] += (
                        monto_bs / cierre.tasa
                    )
            else:
                monto = registro.monto or Decimal("0.00")
                if MONEDA_POR_METODO.get(registro.metodo_pago) == MONEDA_USD:
                    total_usd_por_metodo[registro.metodo_pago] += monto
                    if cierre.tasa:
                        total_bs_por_metodo[registro.metodo_pago] += (
                            monto * cierre.tasa
                        )
                else:
                    total_bs_por_metodo[registro.metodo_pago] += monto
                    if cierre.tasa:
                        total_usd_por_metodo[registro.metodo_pago] += (
                            monto / cierre.tasa
                        )

    conteo_metodos = [
        {
            "metodo": etiqueta,
            "cantidad": conteo[valor],
            "total_bs": total_bs_por_metodo[valor],
            "total_usd": total_usd_por_metodo[valor],
        }
        for valor, etiqueta in MetodoPagoChoices.choices
        if conteo.get(valor)
    ]

    etiquetas_banco = {
        valor.lower(): etiqueta for valor, etiqueta in BANCOS_CHOICES if valor
    }
    monto_por_banco = Counter()
    for transaccion in transacciones:
        banco = (transaccion.banco or "").strip()
        if not banco:
            continue
        nombre = etiquetas_banco.get(banco.lower(), banco)
        monto_por_banco[nombre] += transaccion.monto or Decimal("0.00")

    orden_bancos = [etiqueta for valor, etiqueta in BANCOS_CHOICES if valor]
    conteo_bancos = [
        {"banco": nombre, "monto": monto_por_banco[nombre]}
        for nombre in orden_bancos
        if monto_por_banco.get(nombre)
    ]
    for nombre in sorted(monto_por_banco):
        if nombre not in orden_bancos:
            conteo_bancos.append(
                {"banco": nombre, "monto": monto_por_banco[nombre]}
            )

    etiquetas_periodo = {
        ReporteFiltroForm.PERIODO_DIA: "Día",
        ReporteFiltroForm.PERIODO_SEMANA: "Semana",
        ReporteFiltroForm.PERIODO_MES: "Mensual",
        ReporteFiltroForm.PERIODO_ANIO: "Anual",
    }

    return render(
        request,
        "cuadre_caja/reportes.html",
        {
            "form": form,
            "periodo": periodo,
            "periodo_etiqueta": etiquetas_periodo.get(periodo, "Día"),
            "fecha_referencia": fecha_referencia,
            "fecha_inicio": fecha_inicio,
            "fecha_fin": fecha_fin,
            "departamento": departamento,
            "caja": caja,
            "turno": turno,
            "grupos": grupos,
            "secciones_departamento": secciones_departamento,
            "total_general": total_general,
            "resumen_turnos": resumen_turnos,
            "totales_vueltos": totales_vueltos,
            "totales_adicionales": totales_adicionales,
            "desglose_adicionales": desglose_adicionales,
            "adicionales_recientes": adicionales_recientes,
            "totales_independientes": totales_independientes,
            "totales_abonos": totales_abonos,
            "egresos_independientes": egresos_independientes,
            "total_cierres": len(cierres),
            "conteo_metodos": conteo_metodos,
            "conteo_bancos": conteo_bancos,
        },
    )


@supervisor_required
def dinero_cajas(request):
    """Dinero total en las cajas el día de hoy, en formato JSON.

    Suma los cierres ya registrados de hoy más los borradores que siguen
    activos (vigencia de 45 minutos). Se consulta desde el botón del reporte
    al hacer clic, de modo que los números estén siempre al día.
    """
    hoy = timezone.localdate()

    cierres = list(
        CierreCaja.objects.select_related("caja__departamento")
        .filter(fecha=hoy)
        .prefetch_related("egresos")
        .order_by(
            "caja__departamento__orden",
            "caja__departamento__nombre",
            "caja__numero",
            "turno",
        )
    )

    # Borradores activos de hoy. El borrador de un turno ya cerrado no suma:
    # el cierre lo reemplaza.
    turnos_cerrados = {(cierre.caja_id, cierre.turno) for cierre in cierres}
    limite_borradores = timezone.now() - BORRADOR_VIGENCIA
    borradores = [
        borrador
        for borrador in BorradorCierre.objects.select_related(
            "caja__departamento", "usuario"
        )
        .filter(
            fecha=hoy,
            actualizado_en__gte=limite_borradores,
            caja__activo=True,
        )
        .prefetch_related("transacciones")
        .order_by(
            "caja__departamento__orden",
            "caja__departamento__nombre",
            "caja__numero",
            "turno",
        )
        if (borrador.caja_id, borrador.turno) not in turnos_cerrados
    ]

    filas = []
    for cierre in cierres:
        filas.append(
            {
                "departamento": cierre.caja.departamento.nombre,
                "caja": cierre.caja.nombre,
                "turno": cierre.turno,
                "estado": "cerrada",
                "bs": float(cierre.total_bs),
                "usd": float(cierre.total_usd),
                "equiv": float(cierre.total_equivalente_bs),
            }
        )
    for borrador in borradores:
        filas.append(
            {
                "departamento": borrador.caja.departamento.nombre,
                "caja": borrador.caja.nombre,
                "turno": borrador.turno,
                "estado": "borrador",
                "bs": float(borrador.total_bs),
                "usd": float(borrador.total_usd),
                "equiv": float(borrador.total_equivalente_bs),
            }
        )

    cerradas_bs = sum((cierre.total_bs for cierre in cierres), Decimal("0.00"))
    cerradas_usd = sum((cierre.total_usd for cierre in cierres), Decimal("0.00"))
    cerradas_equiv = sum(
        (cierre.total_equivalente_bs for cierre in cierres), Decimal("0.00")
    )
    borradores_bs = sum(
        (borrador.total_bs for borrador in borradores), Decimal("0.00")
    )
    borradores_usd = sum(
        (borrador.total_usd for borrador in borradores), Decimal("0.00")
    )
    borradores_equiv = sum(
        (borrador.total_equivalente_bs for borrador in borradores), Decimal("0.00")
    )

    return JsonResponse(
        {
            "hoy": hoy.strftime("%d/%m/%Y"),
            "actualizado": timezone.localtime().strftime("%H:%M:%S"),
            "cerradas": {
                "cantidad": len(cierres),
                "bs": float(cerradas_bs),
                "usd": float(cerradas_usd),
                "equiv": float(cerradas_equiv),
            },
            "borradores": {
                "cantidad": len(borradores),
                "bs": float(borradores_bs),
                "usd": float(borradores_usd),
                "equiv": float(borradores_equiv),
            },
            "total_equiv": float(cerradas_equiv + borradores_equiv),
            "cajas": filas,
        }
    )


@supervisor_required
def reporte_dia(request, fecha_str):
    """Reporte de cierres por día."""
    try:
        fecha = datetime.strptime(fecha_str, "%Y-%m-%d").date()
    except ValueError:
        from django.shortcuts import redirect
        return redirect("cuadre_caja:historial")

    cierres = CierreCaja.objects.select_related(
        "caja__departamento", "usuario"
    ).filter(fecha=fecha).order_by("turno", "caja__numero")

    totales_turno = cierres.values("turno").annotate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
        cantidad=Count("id"),
    ).order_by("turno")

    # Totales generales
    totales_generales = cierres.aggregate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
    )

    # Conteo por turno
    conteo_turno = cierres.values("turno").annotate(
        count=Count("id")
    ).order_by("turno")

    return render(
        request,
        "cuadre_caja/reporte_dia.html",
        {
            "fecha": fecha,
            "cierres": cierres,
            "totales_turno": totales_turno,
            "totales_generales": totales_generales,
            "conteo_turno": conteo_turno,
        },
    )


@supervisor_required
def reporte_semanal(request):
    """Reporte semanal de cierres."""
    from datetime import timedelta
    hoy = timezone.localdate()
    # Lunes de la semana actual
    lunes = hoy - timedelta(days=hoy.weekday())
    domingo = lunes + timedelta(days=6)

    cierres = CierreCaja.objects.select_related(
        "caja__departamento", "usuario"
    ).filter(fecha__gte=lunes, fecha__lte=domingo).order_by("fecha", "turno")

    totales_turno = cierres.values("turno", "fecha").annotate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
        cantidad=Count("id"),
    ).order_by("fecha", "turno")

    totales_generales = cierres.aggregate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
    )

    conteo_turno = cierres.values("turno").annotate(
        count=Count("id")
    ).order_by("turno")

    return render(
        request,
        "cuadre_caja/reporte_semanal.html",
        {
            "lunes": lunes,
            "domingo": domingo,
            "cierres": cierres,
            "totales_turno": totales_turno,
            "totales_generales": totales_generales,
            "conteo_turno": conteo_turno,
        },
    )


@supervisor_required
def reporte_mensual(request):
    """Reporte mensual de cierres."""
    from calendar import monthrange
    hoy = timezone.localdate()
    primer_dia = hoy.replace(day=1)
    ultimo_dia_num = monthrange(hoy.year, hoy.month)[1]
    ultimo_dia = hoy.replace(day=ultimo_dia_num)

    cierres = CierreCaja.objects.select_related(
        "caja__departamento", "usuario"
    ).filter(fecha__gte=primer_dia, fecha__lte=ultimo_dia).order_by("fecha", "turno")

    totales_turno = cierres.values("turno", "fecha").annotate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
        cantidad=Count("id"),
    ).order_by("fecha", "turno")

    totales_generales = cierres.aggregate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
    )

    conteo_turno = cierres.values("turno").annotate(
        count=Count("id")
    ).order_by("turno")

    return render(
        request,
        "cuadre_caja/reporte_mensual.html",
        {
            "fecha_inicio": primer_dia,
            "fecha_fin": ultimo_dia,
            "cierres": cierres,
            "totales_turno": totales_turno,
            "totales_generales": totales_generales,
            "conteo_turno": conteo_turno,
        },
    )


@supervisor_required
def reporte_anual(request):
    """Annual report of closures."""
    hoy = timezone.localdate()
    primer_dia = hoy.replace(month=1, day=1)
    ultimo_dia = hoy.replace(month=12, day=31)

    cierres = CierreCaja.objects.select_related(
        "caja__departamento", "usuario"
    ).filter(fecha__gte=primer_dia, fecha__lte=ultimo_dia).order_by("fecha", "turno")

    totales_turno = cierres.values("turno", "fecha").annotate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
        cantidad=Count("id"),
    ).order_by("fecha", "turno")

    totales_generales = cierres.aggregate(
        total_bs=Sum("total_bs"),
        total_usd=Sum("total_usd"),
    )

    conteo_turno = cierres.values("turno").annotate(
        count=Count("id")
    ).order_by("turno")

    return render(
        request,
        "cuadre_caja/reporte_anual.html",
        {
            "fecha_inicio": primer_dia,
            "fecha_fin": ultimo_dia,
            "cierres": cierres,
            "totales_turno": totales_turno,
            "totales_generales": totales_generales,
            "conteo_turno": conteo_turno,
        },
    )