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
from django.db.models.deletion import ProtectedError
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.html import escape
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_POST

from .forms import (
    BANCOS_CHOICES,
    CONFIRMADO_TRANSACCION_CHOICES,
    METODOS_NOTA_BANCO,
    NOTAS_BANCO_CHOICES,
    SUPERVISORA_CONFIRMACION_CHOICES,
    AjusteMotivoForm,
    CajaForm,
    CierreCajaForm,
    CierreHistorialFiltroForm,
    DepartamentoForm,
    EgresoCierreAjusteFormSet,
    EgresoGeneralEditarForm,
    EgresoGeneralForm,
    EgresoFiltroForm,
    EgresoCierreForm,
    EgresoCierreFormSet,
    CierreTransaccionForm,
    CierreTransaccionFormSet,
    CierreTransaccionAjusteFormSet,
    ImagenCierreFormSet,
    ReporteFiltroForm,
)
from .services import (
    CajaError,
    CierreAprobadoError,
    ConflictoRevisionError,
    DatosInvalidosError,
    OperacionNoPermitidaError,
    SesionCerradaError,
    abrir_o_obtener_sesion,
    aplicar_ajuste_cierre,
    cerrar_sesion_caja,
    clave_confirmacion_egreso,
    clave_confirmacion_transaccion,
    marcar_cuadre,
    registrar_egreso_general,
    registrar_movimiento_sesion,
)
from .models import (
    AjusteSupervisora,
    Caja,
    CierreCaja,
    Departamento,
    DetalleCierre,
    EgresoGeneral,
    EstadoSesionChoices,
    MONEDA_BS,
    MONEDA_POR_METODO,
    MONEDA_USD,
    MetodoPagoChoices,
    EgresoCierre,
    CierreTransaccion,
    ModificacionEgresoGeneral,
    NovedadCierre,
    Sucursal,
    TipoAjusteChoices,
    TipoSalidaChoices,
    TurnoChoices,
)
from .permissions import (
    cierre_detalle_required,
    cuadre_caja_required,
    es_admin_o_soporte_estricto,
    es_supervisor_o_superior,
    filtrar_por_sucursal,
    historial_required,
    puede_acceder_todas_sucursales,
    puede_operar_caja,
    puede_revisar_banco_historial,
    puede_ver_totales_generales_historial,
    requiere_clave_confirmado_por,
    supervisor_required,
    sucursal_activa,
    sucursal_de_usuario,
    sucursales_visibles,
    tiene_facultades_admin,
    ver_todas_sucursales,
)
from .middleware import SESION_SUCURSAL

# Tipos disponibles en la sección «Movimiento de caja» del cuadre.
# Crédito e insumos se registran como transacciones en Bs.
TIPOS_MOVIMIENTO = [
    (
        TipoSalidaChoices.EGRESO,
        "Vuelto de caja",
        "Dinero devuelto a clientes. Se descuenta del total en Bs de la caja.",
    ),
    (
        TipoSalidaChoices.FONDO,
        "Fondo",
        "Fondo de caja. Solo monto numérico en Bs; se descuenta del total del cuadre.",
    ),
]

logger = logging.getLogger(__name__)

# Clave de sesión que habilita la selección de «Confirmado por» en el cuadre.
CLAVE_CONFIRMADO_POR_SESION = "cuadre_confirmado_por_desbloqueado"

# Campos que envía cada fila del formset de transacciones. Se usan para
# reconocer y renumerar las filas del POST antes de validarlas.
CAMPOS_TRANSACCION = (
    "metodo_pago",
    "banco",
    "monto",
    "ref",
    "notas",
    "confirmado_banco",
    "confirmado_por",
    "confirmado_por_habilitado",
    "DELETE",
)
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
    sucursales = sucursales_visibles(request.user)
    departamentos = (
        Departamento.objects.filter(activo=True, sucursal__in=sucursales)
        .select_related("sucursal")
        .prefetch_related(
            Prefetch(
                "cajas",
                queryset=Caja.objects.filter(activo=True, sucursal__in=sucursales),
            )
        )
        .order_by("sucursal__orden", "orden", "nombre")
    )
    conteo_cierres = Counter(
        CierreCaja.objects.filter(
            fecha=hoy,
            estado=EstadoSesionChoices.CERRADA,
            caja__sucursal__in=sucursales,
        ).values_list("caja__departamento_id", flat=True)
    )

    datos = []
    grupos_por_sucursal = {}
    total_cajas = 0
    total_cierres_hoy = 0

    for departamento in departamentos:
        cajas = list(departamento.cajas.all())
        cierres_hoy = conteo_cierres.get(departamento.id, 0)
        bloque = {
            "departamento": departamento,
            "total_cajas": len(cajas),
            "cierres_hoy": cierres_hoy,
        }
        datos.append(bloque)

        suc = departamento.sucursal
        suc_id = suc.id if suc else 0
        if suc_id not in grupos_por_sucursal:
            grupos_por_sucursal[suc_id] = {
                "sucursal": suc,
                "departamentos": [],
                "total_cajas": 0,
                "cierres_hoy": 0,
            }
        grupos_por_sucursal[suc_id]["departamentos"].append(bloque)
        grupos_por_sucursal[suc_id]["total_cajas"] += len(cajas)
        grupos_por_sucursal[suc_id]["cierres_hoy"] += cierres_hoy

        total_cajas += len(cajas)
        total_cierres_hoy += cierres_hoy

    mostrar_por_sucursal = ver_todas_sucursales(request.user) and not sucursal_activa(request.user)
    sin_sucursal = not ver_todas_sucursales(request.user) and not sucursal_de_usuario(
        request.user
    )

    return render(
        request,
        "cuadre_caja/index.html",
        {
            "departamentos": datos,
            "grupos_sucursales": list(grupos_por_sucursal.values()),
            "mostrar_por_sucursal": mostrar_por_sucursal,
            "total_cajas": total_cajas,
            "cierres_hoy": total_cierres_hoy,
            "hoy": hoy,
            "sin_sucursal": sin_sucursal,
        },
    )


@cuadre_caja_required
def seleccionar_sucursal(request):
    """Selector de sede (estilo hub) antes de entrar al menú del cuadre."""
    if not puede_acceder_todas_sucursales(request.user):
        # Los usuarios normales ya están atados a una sucursal.
        return redirect("cuadre_caja:index")

    sucursales = list(
        Sucursal.objects.filter(activo=True).annotate(total_cajas=Count("cajas"))
    )

    if request.method == "POST":
        accion = (request.POST.get("accion") or "seleccionar").strip()
        if accion == "todas":
            request.session.pop(SESION_SUCURSAL, None)
            return redirect("cuadre_caja:index")

        seleccionada = next(
            (
                sucursal
                for sucursal in sucursales
                if str(sucursal.id) == (request.POST.get("sucursal") or "")
            ),
            None,
        )
        if seleccionada is None:
            messages.error(request, "Selecciona una sede válida.")
        else:
            request.session[SESION_SUCURSAL] = seleccionada.id
            return redirect("cuadre_caja:index")

    return render(
        request,
        "cuadre_caja/seleccionar_sucursal.html",
        {
            "sucursales": sucursales,
            "sucursales_todas": Sucursal.objects.all().order_by("orden", "nombre"),
            "sucursal_actual": sucursal_activa(request.user),
            "ver_todas": ver_todas_sucursales(request.user),
            "puede_ajustar_codigos": es_admin_o_soporte_estricto(request.user),
        },
    )


@cuadre_caja_required
def ajustar_codigos_sucursales(request):
    """Ajusta el código corto de cada sede (admin, soporte y superusuario).

    El código es el identificador estable que acompaña al nombre en todo el
    sistema (``S01 · Principal``). Aquí se puede personalizar, por ejemplo a
    ``SEDE-01``.
    """
    if not es_admin_o_soporte_estricto(request.user):
        messages.error(
            request, "No tienes permiso para ajustar los códigos de las sedes."
        )
        return redirect("cuadre_caja:index")
    if request.method != "POST":
        return redirect("cuadre_caja:seleccionar_sucursal")

    sucursales = list(Sucursal.objects.all().order_by("orden", "nombre"))
    propuestas = []
    vistos = {}
    errores = []

    for sucursal in sucursales:
        crudo = request.POST.get(f"codigo_{sucursal.pk}")
        if crudo is None:
            continue
        codigo = "".join(str(crudo).split()).upper()
        if not codigo:
            errores.append(
                f"El código de la sede {sucursal.nombre} no puede quedar vacío."
            )
            continue
        if len(codigo) > 10:
            errores.append(
                f"El código de la sede {sucursal.nombre} supera los 10 caracteres."
            )
            continue
        clave = codigo.casefold()
        if clave in vistos:
            errores.append(f"El código «{codigo}» está repetido.")
            continue
        vistos[clave] = sucursal
        propuestas.append((sucursal, codigo))

    if not errores:
        for sucursal, codigo in propuestas:
            repetido = (
                Sucursal.objects.filter(codigo__iexact=codigo)
                .exclude(pk=sucursal.pk)
                .exists()
            )
            if repetido:
                errores.append(f"Ya existe una sede con el código «{codigo}».")

    if errores:
        for error in errores:
            messages.error(request, error)
        return redirect("cuadre_caja:seleccionar_sucursal")

    cambios = 0
    with transaction.atomic():
        for sucursal, codigo in propuestas:
            if sucursal.codigo != codigo:
                sucursal.codigo = codigo
                sucursal.save(update_fields=["codigo"])
                cambios += 1

    if cambios:
        messages.success(
            request,
            f"Se actualizaron {cambios} código{'s' if cambios != 1 else ''} "
            "de sede.",
        )
    else:
        messages.info(request, "No hubo cambios en los códigos de las sedes.")
    return redirect("cuadre_caja:seleccionar_sucursal")


@supervisor_required
def departamento_crear(request):
    """Registra un nuevo departamento en una sucursal."""
    todas = ver_todas_sucursales(request.user)
    sucursal_usuario = sucursal_de_usuario(request.user)
    if not todas and not sucursal_usuario:
        messages.error(
            request,
            "No tienes una sucursal asignada. Contacta al administrador.",
        )
        return redirect("cuadre_caja:index")

    sucursales = sucursales_visibles(request.user)
    sucursal_fija = None if todas else sucursal_usuario
    if request.method == "POST":
        form = DepartamentoForm(
            request.POST,
            sucursales=sucursales,
            sucursal_fija=sucursal_fija,
        )
        if form.is_valid():
            departamento = form.save()
            messages.success(
                request,
                f"Departamento “{departamento.nombre}” registrado en "
                f"{departamento.sucursal.nombre}.",
            )
            return redirect("cuadre_caja:index")
    else:
        form = DepartamentoForm(
            sucursales=sucursales,
            sucursal_fija=sucursal_fija,
            initial={"sucursal": sucursal_usuario} if sucursal_usuario else None,
        )

    return render(
        request,
        "cuadre_caja/departamento_form.html",
        {"form": form},
    )


@supervisor_required
def caja_crear(request, sucursal_id, slug):
    """Registra una nueva caja dentro de un departamento de una sucursal."""
    departamento = get_object_or_404(
        Departamento,
        sucursal_id=sucursal_id,
        slug=slug,
        activo=True,
        sucursal__in=sucursales_visibles(request.user),
    )
    sucursal = departamento.sucursal

    if request.method == "POST":
        form = CajaForm(request.POST, departamento=departamento)
        if form.is_valid():
            caja = form.save(commit=False)
            caja.departamento = departamento
            caja.sucursal = sucursal
            caja.save()
            messages.success(
                request,
                f"Caja “{caja.nombre}” registrada en {departamento.nombre} "
                f"({sucursal.nombre}).",
            )
            return redirect(
                "cuadre_caja:departamento_detalle",
                sucursal_id=sucursal.id,
                slug=departamento.slug,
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


def _transacciones_desde_post(post):
    """Lee las filas del formset de transacciones de un POST sin validarlas."""
    try:
        total_forms = int(post.get("transacciones-TOTAL_FORMS", "0") or 0)
    except (TypeError, ValueError):
        total_forms = 0

    filas = []
    for i in range(max(total_forms, 0)):
        prefix = f"transacciones-{i}"
        metodo = str(post.get(f"{prefix}-metodo_pago") or "").strip()[:20]
        banco = str(post.get(f"{prefix}-banco") or "")[:100]
        monto = _decimal(post.get(f"{prefix}-monto"), limite=MAX_DECIMAL_14)
        ref = str(post.get(f"{prefix}-ref") or "")[:100]
        notas = str(post.get(f"{prefix}-notas") or "")[:255]
        if not any([banco, monto > 0, ref, notas]):
            continue
        filas.append(
            {
                "metodo_pago": metodo,
                "banco": banco,
                "monto": monto if monto > 0 else Decimal("0.00"),
                "ref": ref,
                "notas": notas,
                "confirmado_banco": str(post.get(f"{prefix}-confirmado_banco") or ""),
                "confirmado_por": str(post.get(f"{prefix}-confirmado_por") or "")[:100],
                "confirmado_por_habilitado": post.get(
                    f"{prefix}-confirmado_por_habilitado"
                ),
            }
        )
    return filas


def _valor_habilitado_linea(valor) -> bool:
    """True solo cuando la fila trae la marca explícita de desbloqueo."""
    return str(valor if valor is not None else "0").strip().lower() not in {
        "", "0", "false", "no", "off",
    }


def _claves_confirmado_por_habilitadas(post):
    """Claves de las líneas cuyo «Confirmado por» se desbloqueó por línea.

    El POST de cierre reemplaza todas las filas, así que cada fila envía una
    marca ``confirmado_por_habilitado``. Solo las filas marcadas pueden cambiar
    el nombre; el resto conserva el valor guardado.
    """
    transacciones = set()
    egresos = set()

    try:
        total_transacciones = int(post.get("transacciones-TOTAL_FORMS", "0") or 0)
    except (TypeError, ValueError):
        total_transacciones = 0
    for indice in range(max(total_transacciones, 0)):
        prefijo = f"transacciones-{indice}"
        if post.get(f"{prefijo}-DELETE"):
            continue
        if not _valor_habilitado_linea(
            post.get(f"{prefijo}-confirmado_por_habilitado")
        ):
            continue
        transacciones.add(
            clave_confirmacion_transaccion(
                str(post.get(f"{prefijo}-metodo_pago") or "").strip()[:20],
                str(post.get(f"{prefijo}-banco") or "")[:100],
                _decimal(post.get(f"{prefijo}-monto"), limite=MAX_DECIMAL_14),
                str(post.get(f"{prefijo}-ref") or "")[:100],
            )
        )

    try:
        total_egresos = int(post.get("egresos-TOTAL_FORMS", "0") or 0)
    except (TypeError, ValueError):
        total_egresos = 0
    for indice in range(max(total_egresos, 0)):
        prefijo = f"egresos-{indice}"
        if post.get(f"{prefijo}-DELETE"):
            continue
        if not _valor_habilitado_linea(
            post.get(f"{prefijo}-confirmado_por_habilitado")
        ):
            continue
        tipo = str(post.get(f"{prefijo}-tipo") or TipoSalidaChoices.EGRESO)[:12]
        if tipo not in {valor for valor, _ in TipoSalidaChoices.choices}:
            tipo = TipoSalidaChoices.EGRESO
        moneda = str(post.get(f"{prefijo}-moneda") or MONEDA_BS).upper()
        if moneda not in {MONEDA_BS, MONEDA_USD}:
            moneda = MONEDA_BS
        egresos.add(
            clave_confirmacion_egreso(
                tipo,
                str(post.get(f"{prefijo}-banco") or "")[:100],
                moneda,
                _decimal(post.get(f"{prefijo}-monto"), limite=MAX_DECIMAL_14),
                str(post.get(f"{prefijo}-referencia") or "")[:100],
            )
        )

    return transacciones, egresos


def _guardar_sesion_desde_post(caja, hoy, turno, request, payload_post):
    """Vuelca el POST en la sesión abierta para que un fallo no pierda datos.

    Devuelve la revisi?n guardada o ``None`` si no se pudo actualizar. Nunca
    lanza una excepci?n: un problema al resguardar el avance no debe tumbar la
    respuesta ni borrar lo que el usuario ya ten?a escrito.
    """
    if not turno:
        return None
    try:
        cierre = registrar_movimiento_sesion(
            caja=caja,
            fecha=hoy,
            turno=turno,
            usuario=request.user,
            nombre_cajera=str(payload_post.get("nombre_cajera") or "")[:100],
            tasa=_decimal(
                payload_post.get("tasa"), "0.01", limite=MAX_DECIMAL_14
            ),
            fondo_caja_bs=_decimal(
                payload_post.get("fondo_caja_bs"), "0.01", limite=MAX_DECIMAL_14
            ),
            observaciones=str(payload_post.get("observaciones") or ""),
            novedades=(
                _novedades_desde_post(payload_post)
                if "novedades_json" in payload_post
                else None
            ),
            movimientos=(
                _movimientos_desde_post(payload_post)
                if "egresos-TOTAL_FORMS" in payload_post
                else None
            ),
            transacciones=(
                _transacciones_desde_post(payload_post)
                if "transacciones-TOTAL_FORMS" in payload_post
                else None
            ),
            puede_editar_confirmado_por=(
                es_supervisor_o_superior(request.user)
                and not (
                    requiere_clave_confirmado_por(request.user)
                    and not _confirmado_por_desbloqueado(request)
                )
            ),
        )
        return cierre.revision
    except SesionCerradaError:
        return None
    except Exception:
        logger.exception("No se pudo guardar el avance de la sesión de caja")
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
        "tipo",
        "moneda",
        "monto",
        "cedula",
        "telefono",
        "banco",
        "referencia",
        "motivo",
    ):
        valor = form.data.get(form.add_prefix(campo), "")
        if str(valor or "").strip():
            return True
    return bool(form.files.get(form.add_prefix("imagen")))


# Campos del movimiento que se conservan en el borrador (la imagen no se puede
# serializar en JSON: el navegador no permite restaurar un archivo ya elegido).
CAMPOS_MOVIMIENTO_BORRADOR = (
    "tipo", "moneda", "cedula", "telefono", "banco", "monto", "referencia",
    "motivo", "confirmado_por", "confirmado_por_habilitado",
)
LONGITUDES_MOVIMIENTO_BORRADOR = {
    "tipo": 12,
    "moneda": 2,
    "cedula": 20,
    "telefono": 30,
    "banco": 100,
    "referencia": 100,
    "motivo": 200,
    "confirmado_por": 100,
    "confirmado_por_habilitado": 5,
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
            [
                monto > 0,
                fila["cedula"],
                fila["telefono"],
                fila["banco"],
                fila["referencia"],
                fila["motivo"],
            ]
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
            + _aviso_sesion_actualizada(borrador_actualizado)
        )

    encabezado = (
        "<div class='alert alert-warning py-2 px-3 small mb-3'>"
        "<i class='bi bi-shield-exclamation me-1'></i> "
        "<strong>No se guardó el cierre:</strong> no se registró ningún cuadre "
        "ni se guardaron transacciones, salidas o imágenes a medias. Corrige lo "
        "siguiente y vuelve a intentar."
        "</div>"
    )
    return encabezado + "".join(secciones) + _aviso_sesion_actualizada(
        borrador_actualizado
    )


def _aviso_sesion_actualizada(sesion_actualizada):
    """Nota final que explica qué pasó con los datos que el usuario envió."""
    if sesion_actualizada:
        return (
            "<div class='alert alert-info py-2 px-3 small mt-3 mb-0'>"
            "<i class='bi bi-shield-check me-1'></i> "
            "<strong>Tus datos están a salvo:</strong> siguen escritos en el "
            "formulario y la sesión se actualizó con todo lo que enviaste. "
            "No se borró ninguna fila ni ningún dato."
            "</div>"
        )
    return (
        "<div class='alert alert-danger py-2 px-3 small mt-3 mb-0'>"
        "<i class='bi bi-exclamation-triangle me-1'></i> "
        "<strong>Tus datos siguen en el formulario.</strong> No se pudo "
        "actualizar la sesión, así que <strong>no recargues la página</strong>: "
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
        + _aviso_sesion_actualizada(borrador_actualizado)
    )


def _rol_usuario(user):
    perfil = getattr(user, "perfilusuario", None) if user else None
    return getattr(perfil, "rol", "") or ""


def _ocultar_totales_para(user):
    """Solo el rol Cuadre de Caja (sin ser admin ni superuser) no ve totales."""
    return not getattr(user, "is_superuser", False) and _rol_usuario(user).lower() == "cuadre_caja"


def _confirmado_por_desbloqueado(request):
    """True si la supervisora ya validó su clave en esta sesión."""
    if not requiere_clave_confirmado_por(request.user):
        return True
    return bool(request.session.get(CLAVE_CONFIRMADO_POR_SESION))


def _serializar_transacciones(cierre):
    """Transacciones de la sesión tal como las consume el formulario."""
    return [
        {
            "metodo_pago": t.metodo_pago,
            "banco": t.banco,
            "monto": f"{t.monto:.2f}",
            "ref": t.ref,
            "notas": t.notas,
            "confirmado_banco": t.confirmado_banco or "NO",
            "confirmado_por": t.confirmado_por or "",
        }
        for t in cierre.transacciones.all()
    ]


def _serializar_movimientos(cierre):
    """Egresos de la sesión tal como los consume el formulario."""
    return [
        {
            "tipo": e.tipo,
            "moneda": e.moneda,
            "cedula": e.cedula,
            "telefono": e.telefono,
            "banco": e.banco,
            "monto": f"{e.monto:.2f}",
            "referencia": e.referencia,
            "motivo": e.motivo,
            "confirmado_por": e.confirmado_por,
        }
        for e in cierre.egresos.all()
    ]


def _serializar_novedades(cierre):
    """Novedades de la sesión tal como las consume el formulario."""
    return [
        {
            "metodo_pago": n.metodo_pago,
            "banco": n.banco,
            "monto": f"{n.monto:.2f}",
            "ref": n.ref,
            "notas": n.notas,
        }
        for n in cierre.novedades.all()
    ]


def _resumen_sesion(cierre):
    """Datos de la sesión listos para el template o el JSON del estado."""
    if not cierre:
        return None
    momento = cierre.cerrado_en or cierre.fecha_registro
    return {
        "turno": cierre.turno,
        "estado": cierre.estado,
        "revision": cierre.revision,
        "usuario": cierre.usuario.get_username() if cierre.usuario else "",
        "actualizado": timezone.localtime(momento).strftime("%H:%M"),
        "transacciones": len(cierre.transacciones.all()),
        "total_bs": f"{cierre.total_bs:.2f}",
        "total_usd": f"{cierre.total_usd:.2f}",
        "total_equivalente_bs": f"{cierre.total_equivalente_bs:.2f}",
    }


def _ultimo_ajuste_info(cierre):
    ajuste = (
        cierre.ajustes.select_related("usuario")
        .order_by("-creado_en")
        .first()
    )
    if ajuste is None:
        return None
    usuario = ajuste.usuario
    return {
        "tipo": ajuste.get_tipo_display(),
        "motivo": ajuste.motivo,
        "usuario": (usuario.get_full_name() or usuario.username) if usuario else "Supervisora",
        "creado_en": timezone.localtime(ajuste.creado_en).strftime("%d/%m/%Y %H:%M"),
    }


def _datos_estado_sesion(cierre):
    """Estado completo de la sesión para sincronizar formularios abiertos."""
    usuario = cierre.usuario
    momento = cierre.cerrado_en or cierre.fecha_registro
    return {
        "estado": cierre.estado,
        "revision": cierre.revision,
        "ajustes": cierre.ajustes.count(),
        "usuario": usuario.get_username() if usuario else "",
        "usuario_id": usuario.id if usuario else None,
        "usuario_rol": _rol_usuario(usuario),
        "usuario_es_supervisor": (
            es_supervisor_o_superior(usuario) if usuario else False
        ),
        "actualizado": timezone.localtime(momento).strftime("%H:%M:%S"),
        "nombre_cajera": cierre.nombre_cajera,
        "tasa": f"{cierre.tasa:.2f}" if cierre.tasa else "",
        "fondo_caja_bs": f"{cierre.fondo_caja_bs:.2f}" if cierre.fondo_caja_bs else "",
        "observaciones": cierre.observaciones,
        "transacciones": _serializar_transacciones(cierre),
        "novedades": _serializar_novedades(cierre),
        "movimientos": _serializar_movimientos(cierre),
        "total_bs": f"{cierre.total_bs:.2f}",
        "total_usd": f"{cierre.total_usd:.2f}",
        "total_equivalente_bs": f"{cierre.total_equivalente_bs:.2f}",
        "cuadre_si_no": cierre.cuadre_si_no,
    }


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


@cuadre_caja_required
@never_cache
def departamento_detalle(request, sucursal_id, slug):
    """Muestra las cajas de un departamento y sus sesiones del día."""
    departamento = get_object_or_404(
        Departamento.objects.select_related("sucursal"),
        sucursal_id=sucursal_id,
        slug=slug,
        activo=True,
        sucursal__in=sucursales_visibles(request.user),
    )
    hoy = timezone.localdate()
    cajas = list(
        departamento.cajas.filter(activo=True)
        .select_related("sucursal")
        .order_by("numero")
    )

    sesiones_por_caja = {}
    for cierre in (
        CierreCaja.objects.filter(caja__in=cajas, fecha=hoy)
        .select_related("usuario")
        .prefetch_related("egresos", "transacciones", "novedades", "ajustes")
    ):
        sesiones_por_caja.setdefault(cierre.caja_id, {})[cierre.turno] = cierre

    ultimos_cierres = {}
    for cierre in (
        CierreCaja.objects.filter(caja__in=cajas, estado=EstadoSesionChoices.CERRADA)
        .prefetch_related("egresos")
        .order_by("caja_id", "-fecha", "-fecha_registro")
    ):
        ultimos_cierres.setdefault(cierre.caja_id, cierre)

    datos = []
    for caja in cajas:
        sesiones = sesiones_por_caja.get(caja.id, {})
        cerradas = {
            turno: cierre
            for turno, cierre in sesiones.items()
            if cierre.estado == EstadoSesionChoices.CERRADA
        }
        abiertas = {
            turno: cierre
            for turno, cierre in sesiones.items()
            if cierre.estado == EstadoSesionChoices.ABIERTA
        }
        # El total operativo de la caja incluye lo ya cerrado y lo que est?
        # en curso, para que el departamento refleje el dinero real.
        total_bs = sum(
            (cierre.total_bs for cierre in sesiones.values()),
            Decimal("0.00"),
        )
        total_usd = sum(
            (cierre.total_usd for cierre in sesiones.values()),
            Decimal("0.00"),
        )
        total_equivalente_bs = sum(
            (cierre.total_equivalente_bs for cierre in sesiones.values()),
            Decimal("0.00"),
        )
        datos.append(
            {
                "caja": caja,
                "cierres_hoy": cerradas,
                "sesiones_abiertas": abiertas,
                "ultimo_cierre": ultimos_cierres.get(caja.id),
                "total_bs": total_bs,
                "total_usd": total_usd,
                "total_equivalente_bs": total_equivalente_bs,
                "abiertas": {
                    turno: _resumen_sesion(abiertas.get(turno))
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
def departamento_estado(request, sucursal_id, slug):
    """Estado en vivo de las cajas de un departamento (JSON para auto-refresh)."""
    departamento = get_object_or_404(
        Departamento,
        sucursal_id=sucursal_id,
        slug=slug,
        activo=True,
        sucursal__in=sucursales_visibles(request.user),
    )
    hoy = timezone.localdate()
    cajas = list(
        departamento.cajas.filter(activo=True).order_by("numero")
    )
    es_supervisor = es_supervisor_o_superior(request.user)
    ocultar_totales = _ocultar_totales_para(request.user)

    sesiones_por_caja = {}
    for cierre in (
        CierreCaja.objects.filter(caja__in=cajas, fecha=hoy)
        .select_related("usuario")
        .prefetch_related("egresos", "transacciones", "novedades", "ajustes")
    ):
        sesiones_por_caja.setdefault(cierre.caja_id, {})[cierre.turno] = cierre

    datos = {}
    total_cierres = 0
    for caja in cajas:
        sesiones = sesiones_por_caja.get(caja.id, {})
        turnos = {}
        abiertas_caja = {}
        for turno in (TurnoChoices.AM, TurnoChoices.PM):
            cierre = sesiones.get(turno)
            if cierre is None:
                turnos[turno] = {"registrado": False, "estado": "PENDIENTE"}
                abiertas_caja[turno] = None
                continue
            if cierre.estado == EstadoSesionChoices.CERRADA:
                turnos[turno] = {
                    "registrado": True,
                    "estado": cierre.estado,
                    "cajera": cierre.nombre_cajera,
                    "total_bs": "" if ocultar_totales else f"{cierre.total_bs:.2f}",
                    "total_usd": "" if ocultar_totales else f"{cierre.total_usd:.2f}",
                    "total_equivalente_bs": (
                        "" if ocultar_totales or not es_supervisor
                        else f"{cierre.total_equivalente_bs:.2f}"
                    ),
                }
                abiertas_caja[turno] = None
                total_cierres += 1
            else:
                resumen = _resumen_sesion(cierre)
                if ocultar_totales:
                    resumen["total_bs"] = ""
                    resumen["total_usd"] = ""
                if not es_supervisor:
                    resumen["total_equivalente_bs"] = ""
                turnos[turno] = {
                    "registrado": False,
                    "estado": cierre.estado,
                    "abierta": True,
                    "cajera": cierre.nombre_cajera,
                    "total_bs": resumen["total_bs"],
                    "total_usd": resumen["total_usd"],
                    "total_equivalente_bs": resumen["total_equivalente_bs"],
                    "cierre_id": cierre.id,
                }
                abiertas_caja[turno] = resumen

        totales = {
            "total_bs": sum(
                (c.total_bs for c in sesiones.values()), Decimal("0.00")
            ),
            "total_usd": sum(
                (c.total_usd for c in sesiones.values()), Decimal("0.00")
            ),
            "total_equivalente_bs": sum(
                (c.total_equivalente_bs for c in sesiones.values()), Decimal("0.00")
            ),
        }
        datos[str(caja.id)] = {
            "turnos": turnos,
            "total_bs": (
                f"{totales['total_bs']:.2f}"
                if es_supervisor and not ocultar_totales else ""
            ),
            "total_usd": (
                f"{totales['total_usd']:.2f}"
                if es_supervisor and not ocultar_totales else ""
            ),
            "total_equivalente_bs": (
                f"{totales['total_equivalente_bs']:.2f}"
                if es_supervisor and not ocultar_totales else ""
            ),
            "abiertas": abiertas_caja,
        }

    return JsonResponse({"cajas": datos, "cierres_hoy": total_cierres})


@cuadre_caja_required
def sesion_guardar(request, caja_id, turno):
    """Guarda parcialmente el avance de una sesión de caja abierta."""
    if request.method != "POST":
        return JsonResponse(
            {"ok": False, "error": "M?todo no permitido."}, status=405
        )

    caja = get_object_or_404(
        Caja.objects.select_related("departamento", "sucursal"),
        pk=caja_id,
        activo=True,
    )
    if not puede_operar_caja(request.user, caja):
        return JsonResponse(
            {"ok": False, "error": "No tienes acceso a esta sucursal."},
            status=403,
        )
    turnos_validos = {valor for valor, _ in TurnoChoices.choices}
    if turno not in turnos_validos:
        return JsonResponse(
            {"ok": False, "error": "El turno indicado no es v?lido."}, status=400
        )

    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (json.JSONDecodeError, UnicodeDecodeError):
        return JsonResponse(
            {"ok": False, "error": "Datos inv?lidos."}, status=400
        )
    if not isinstance(payload, dict):
        return JsonResponse(
            {"ok": False, "error": "Datos inv?lidos."}, status=400
        )

    transacciones = payload.get("transacciones")
    if transacciones is not None and not isinstance(transacciones, list):
        transacciones = None

    try:
        revision_cliente = int(payload.get("revision"))
    except (TypeError, ValueError):
        revision_cliente = None

    novedades = payload.get("novedades")
    movimientos = payload.get("movimientos")

    try:
        cierre = registrar_movimiento_sesion(
            caja=caja,
            fecha=timezone.localdate(),
            turno=turno,
            usuario=request.user,
            nombre_cajera=str(payload.get("nombre_cajera") or "")[:100],
            tasa=_decimal(payload.get("tasa"), "0.01", limite=MAX_DECIMAL_14),
            fondo_caja_bs=_decimal(
                payload.get("fondo_caja_bs"), "0.01", limite=MAX_DECIMAL_14
            ),
            observaciones=str(payload.get("observaciones") or ""),
            novedades=_normalizar_novedades(novedades)
            if isinstance(novedades, list)
            else None,
            movimientos=_normalizar_movimientos(movimientos)
            if isinstance(movimientos, list)
            else None,
            transacciones=transacciones,
            revision_cliente=revision_cliente,
            puede_editar_confirmado_por=(
                es_supervisor_o_superior(request.user)
                and not (
                    requiere_clave_confirmado_por(request.user)
                    and not _confirmado_por_desbloqueado(request)
                )
            ),
        )
    except ConflictoRevisionError as exc:
        actual = (
            CierreCaja.objects.select_related("usuario")
            .prefetch_related("transacciones", "egresos", "novedades", "ajustes")
            .get(pk=exc.cierre.pk)
        )
        return JsonResponse(
            {
                "ok": False,
                "conflicto": True,
                "borrador": _datos_estado_sesion(actual),
                "sesion": _datos_estado_sesion(actual),
            },
            status=exc.http_status,
        )
    except CajaError as exc:
        respuesta = {
            "ok": False,
            "cerrado": isinstance(exc, SesionCerradaError),
            "codigo": exc.codigo,
            "error": exc.mensaje,
        }
        if isinstance(exc, SesionCerradaError):
            cierre = (
                CierreCaja.objects.select_related("usuario")
                .prefetch_related("ajustes__usuario")
                .filter(caja=caja, fecha=timezone.localdate(), turno=turno)
                .first()
            )
            if cierre is not None:
                respuesta.update(
                    {
                        "cierre_id": cierre.id,
                        "cuadre_si_no": cierre.cuadre_si_no,
                        "estado": cierre.estado,
                        "ultimo_ajuste": _ultimo_ajuste_info(cierre),
                    }
                )
        return JsonResponse(respuesta, status=exc.http_status)

    cierre = (
        CierreCaja.objects.select_related("usuario")
        .prefetch_related("transacciones", "egresos", "novedades", "ajustes")
        .get(pk=cierre.pk)
    )
    return JsonResponse(
        {
            "ok": True,
            "borrador": _resumen_sesion(cierre),
            "sesion": _resumen_sesion(cierre),
        }
    )


@cuadre_caja_required
@never_cache
def sesion_estado(request, caja_id, turno):
    """Estado de la sesión de caja para sincronizar formularios abiertos."""
    caja = get_object_or_404(Caja, pk=caja_id, activo=True)
    if not puede_operar_caja(request.user, caja):
        return JsonResponse(
            {"ok": False, "error": "No tienes acceso a esta sucursal."},
            status=403,
        )
    turnos_validos = {valor for valor, _ in TurnoChoices.choices}
    if turno not in turnos_validos:
        return JsonResponse(
            {"ok": False, "error": "El turno indicado no es v?lido."}, status=400
        )

    cierre = (
        CierreCaja.objects.select_related("usuario")
        .prefetch_related("transacciones", "egresos", "novedades", "ajustes__usuario")
        .filter(caja=caja, fecha=timezone.localdate(), turno=turno)
        .first()
    )
    if cierre is None:
        return JsonResponse(
            {
                "ok": True,
                "estado": "PENDIENTE",
                "cerrado": False,
                "revision": 0,
                "ajustes": 0,
                "cuadre_si_no": "",
                "ultimo_ajuste": None,
                "borrador": None,
                "sesion": None,
            }
        )

    abierta = cierre.esta_abierta
    return JsonResponse(
        {
            "ok": True,
            "estado": cierre.estado,
            "cerrado": not abierta,
            "cierre_id": cierre.id,
            "revision": cierre.revision,
            "ajustes": cierre.ajustes.count(),
            "cuadre_si_no": cierre.cuadre_si_no,
            "ultimo_ajuste": _ultimo_ajuste_info(cierre),
            "totales": {
                "total_bs": f"{cierre.total_bs:.2f}",
                "total_usd": f"{cierre.total_usd:.2f}",
                "total_equivalente_bs": f"{cierre.total_equivalente_bs:.2f}",
            },
            "borrador": _datos_estado_sesion(cierre) if abierta else None,
            "sesion": _datos_estado_sesion(cierre),
        }
    )


@cuadre_caja_required
def egresos(request):
    """Registra egresos, devoluciones o abonos independientes de los cuadres."""
    sucursales = sucursales_visibles(request.user)
    sucursal_usuario = sucursal_de_usuario(request.user)
    sucursal_fija = None if ver_todas_sucursales(request.user) else sucursal_usuario

    if request.method == "POST":
        form = EgresoGeneralForm(
            request.POST,
            request.FILES,
            sucursales=sucursales,
            sucursal_fija=sucursal_fija,
        )
        if form.is_valid():
            cd = form.cleaned_data
            sucursal_elegida = cd.get("sucursal") or sucursal_fija
            if not sucursal_elegida:
                form.add_error(
                    "sucursal", "Selecciona la sucursal del registro."
                )
            else:
                try:
                    egreso = registrar_egreso_general(
                        usuario=request.user,
                        tipo=cd.get("tipo") or TipoSalidaChoices.EGRESO,
                        motivo=cd.get("motivo") or "",
                        monto=cd.get("monto") or Decimal("0.00"),
                        moneda=cd.get("moneda") or MONEDA_BS,
                        cedula=cd.get("cedula") or "",
                        telefono=cd.get("telefono") or "",
                        banco=cd.get("banco") or "",
                        referencia=cd.get("referencia") or "",
                        tasa_dia=cd.get("tasa_dia"),
                        imagen=cd.get("imagen"),
                        sucursal=sucursal_elegida,
                    )
                    if egreso.es_abono:
                        mensaje_extra = " Registro informativo: no se resta de ningún total."
                    else:
                        mensaje_extra = ""
                    messages.success(
                        request,
                        f"{egreso.get_tipo_display()} registrado correctamente.{mensaje_extra}",
                    )
                    return redirect("cuadre_caja:egresos")
                except CajaError as exc:
                    messages.error(request, exc.mensaje)
        messages.error(request, "Revisa los datos del egreso, devolución o abono.")
    else:
        form = EgresoGeneralForm(
            sucursales=sucursales,
            sucursal_fija=sucursal_fija,
            initial={"sucursal": sucursal_usuario} if sucursal_usuario else None,
        )

    registros = filtrar_por_sucursal(
        EgresoGeneral.objects.select_related("usuario", "sucursal").prefetch_related(
            "modificaciones"
        ),
        request.user,
        campo="sucursal",
    )

    filtro = EgresoFiltroForm(request.GET or None, sucursales=sucursales)
    if filtro.is_valid():
        sucursal_filtro = filtro.cleaned_data.get("sucursal")
        tipo_filtro = filtro.cleaned_data.get("tipo")
        if sucursal_filtro:
            registros = registros.filter(sucursal=sucursal_filtro)
        if tipo_filtro:
            registros = registros.filter(tipo=tipo_filtro)

    registros = list(
        registros.order_by(
            "sucursal__orden",
            "sucursal__id",
            "-fecha_registro",
            "-id",
        )
    )

    totales = {
        "cantidad": len(registros),
        "total_bs": sum(
            (registro.monto for registro in registros if registro.moneda == MONEDA_BS),
            Decimal("0.00"),
        ),
        "total_usd": sum(
            (registro.monto for registro in registros if registro.moneda == MONEDA_USD),
            Decimal("0.00"),
        ),
        "total_equivalente_usd": sum(
            (registro.equivalente_usd or Decimal("0.00") for registro in registros),
            Decimal("0.00"),
        ),
    }

    resumen_sucursales = {}
    for registro in registros:
        sucursal = registro.sucursal
        clave = sucursal.id if sucursal else None
        item = resumen_sucursales.setdefault(
            clave,
            {
                "sucursal": sucursal,
                "cantidad": 0,
                "total_bs": Decimal("0.00"),
                "total_usd": Decimal("0.00"),
                "total_equivalente_usd": Decimal("0.00"),
            },
        )
        item["cantidad"] += 1
        if registro.moneda == MONEDA_BS:
            item["total_bs"] += registro.monto
        elif registro.moneda == MONEDA_USD:
            item["total_usd"] += registro.monto
        item["total_equivalente_usd"] += registro.equivalente_usd or Decimal("0.00")

    resumen_sucursales = sorted(
        resumen_sucursales.values(),
        key=lambda item: (
            item["sucursal"].orden if item["sucursal"] else 9999,
            item["sucursal"].id if item["sucursal"] else 0,
        ),
    )

    paginator = Paginator(registros, 10)
    pagina = paginator.get_page(request.GET.get("page"))

    return render(
        request,
        "cuadre_caja/egresos.html",
        {
            "form": form,
            "filtro_form": filtro,
            "egresos": pagina,
            "totales": totales,
            "resumen_sucursales": resumen_sucursales,
            "total_registros": paginator.count,
            "puede_confirmar_banco": _es_admin_o_soporte(request.user),
            "puede_editar_todos": _es_admin_o_soporte(request.user),
        },
    )


CAMPOS_AUDITORIA_EGRESO = (
    ("sucursal", "Sucursal"),
    ("tipo", "Tipo"),
    ("cedula", "Cédula"),
    ("telefono", "Teléfono"),
    ("banco", "Banco"),
    ("moneda", "Moneda"),
    ("monto", "Monto"),
    ("tasa_dia", "Tasa del día"),
    ("referencia", "Referencia"),
    ("motivo", "Motivo"),
    ("imagen", "Imagen"),
)


def _puede_editar_egreso(user, egreso):
    """Admin/soporte editan cualquiera; el resto solo sus propios registros."""
    if _es_admin_o_soporte(user):
        return True
    return bool(user.is_authenticated and egreso.usuario_id == user.id)


def _mostrar_valor_egreso(campo, valor):
    if campo == "imagen":
        return "Con imagen" if valor else "Sin imagen"
    if valor is None or valor == "":
        return "—"
    if campo == "sucursal":
        return str(valor)
    if campo == "tipo":
        return dict(TipoSalidaChoices.choices).get(valor, valor)
    if campo == "moneda":
        return "Bolívares" if valor == MONEDA_BS else "Dólares"
    if campo in {"monto", "tasa_dia"}:
        return f"{valor:.2f}"
    return str(valor)


def _detalle_cambios_egreso(valores_previos, egreso, campos_cambiados):
    """Resume en texto los campos que cambiaron para la auditoría."""
    etiquetas = dict(CAMPOS_AUDITORIA_EGRESO)
    lineas = []
    for campo in campos_cambiados:
        if campo not in etiquetas:
            continue
        lineas.append(
            f"{etiquetas[campo]}: "
            f"{_mostrar_valor_egreso(campo, valores_previos.get(campo))} → "
            f"{_mostrar_valor_egreso(campo, getattr(egreso, campo))}"
        )
    return "\n".join(lineas)


@cuadre_caja_required
def egreso_editar(request, egreso_id):
    """Edita un egreso independiente y registra el motivo de la modificación."""
    egreso = get_object_or_404(
        filtrar_por_sucursal(
            EgresoGeneral.objects.select_related("usuario", "sucursal"),
            request.user,
            campo="sucursal",
        ),
        pk=egreso_id,
    )

    if not _puede_editar_egreso(request.user, egreso):
        messages.error(request, "No tienes permiso para modificar este egreso.")
        return redirect("cuadre_caja:egresos")

    sucursales = sucursales_visibles(request.user)
    sucursal_fija = None if ver_todas_sucursales(request.user) else egreso.sucursal

    if request.method == "POST":
        anteriores = {
            campo: getattr(egreso, campo) for campo, _ in CAMPOS_AUDITORIA_EGRESO
        }
        form = EgresoGeneralEditarForm(
            request.POST,
            request.FILES,
            instance=egreso,
            sucursales=sucursales,
            sucursal_fija=sucursal_fija,
        )
        if form.is_valid():
            with transaction.atomic():
                egreso = form.save()
                ModificacionEgresoGeneral.objects.create(
                    egreso=egreso,
                    usuario=request.user,
                    motivo=form.cleaned_data["motivo_modificacion"],
                    detalle=_detalle_cambios_egreso(
                        anteriores, egreso, form.changed_data
                    ),
                )
            messages.success(request, "Egreso modificado correctamente.")
            return redirect("cuadre_caja:egresos")
        messages.error(request, "Revisa los datos de la modificación.")
    else:
        form = EgresoGeneralEditarForm(
            instance=egreso,
            sucursales=sucursales,
            sucursal_fija=sucursal_fija,
        )

    return render(
        request,
        "cuadre_caja/egreso_editar.html",
        {
            "form": form,
            "egreso": egreso,
            "modificaciones": egreso.modificaciones.select_related("usuario"),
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

    egreso = get_object_or_404(
        filtrar_por_sucursal(
            EgresoGeneral.objects.all(),
            request.user,
            campo="sucursal",
        ),
        pk=egreso_id,
    )
    valor = (request.POST.get("confirmado") or "").strip().upper()
    if valor not in {"SI", "NO", ""}:
        return JsonResponse({"ok": False, "error": "Valor inválido."}, status=400)

    egreso.confirmado_banco = valor
    egreso.save(update_fields=["confirmado_banco"])
    return JsonResponse(
        {"ok": True, "id": egreso.id, "confirmado": egreso.confirmado_banco}
    )


@supervisor_required
@require_POST
def desbloquear_confirmado_por(request, caja_id):
    """Valida la contraseña y habilita la selección de «Confirmado por»."""
    caja = get_object_or_404(
        Caja.objects.select_related("departamento", "sucursal"),
        pk=caja_id,
        activo=True,
    )
    if not puede_operar_caja(request.user, caja):
        return JsonResponse(
            {"ok": False, "error": "No tienes acceso a esta sucursal."},
            status=403,
        )
    clave = request.POST.get("clave") or ""
    if not clave.strip():
        return JsonResponse(
            {"ok": False, "error": "Ingresa tu clave de confirmación."}, status=400
        )
    perfil = getattr(request.user, "perfilusuario", None)
    if not perfil or not perfil.clave_confirmacion:
        return JsonResponse(
            {
                "ok": False,
                "error": "No tienes una clave de confirmación configurada. Solicita a Soporte configurarla en tu perfil.",
            },
            status=400,
        )
    if not perfil.check_clave_confirmacion(clave):
        return JsonResponse(
            {"ok": False, "error": "Clave de confirmación incorrecta."}, status=400
        )
    request.session[CLAVE_CONFIRMADO_POR_SESION] = True
    return JsonResponse({"ok": True})


@cuadre_caja_required
@never_cache
def cerrar_caja(request, caja_id, turno=None):
    """Abre, continúa y cierra la sesión diaria de una caja."""
    caja = get_object_or_404(
        Caja.objects.select_related("departamento", "sucursal"),
        pk=caja_id,
        activo=True,
    )
    if not puede_operar_caja(request.user, caja):
        messages.error(request, "No tienes acceso a esta sucursal.")
        return redirect("cuadre_caja:index")

    turnos_validos = {valor for valor, _ in TurnoChoices.choices}
    if turno is not None and turno not in turnos_validos:
        messages.error(request, "El turno indicado no es v?lido.")
        return redirect(
            "cuadre_caja:departamento_detalle",
            caja.departamento.sucursal_id,
            caja.departamento.slug,
        )

    hoy = timezone.localdate()
    sesion = None
    turno_efectivo = turno

    if turno:
        sesion = abrir_o_obtener_sesion(
            caja=caja, fecha=hoy, turno=turno, usuario=request.user
        )
    elif request.method == "POST":
        turno_post = (request.POST.get("turno") or "").strip()
        if turno_post in turnos_validos:
            turno_efectivo = turno_post
            sesion = abrir_o_obtener_sesion(
                caja=caja, fecha=hoy, turno=turno_post, usuario=request.user
            )

    if sesion is not None and sesion.esta_cerrada:
        messages.info(
            request,
            f"La sesión de {caja.nombre} ({sesion.get_turno_display()}) ya fue "
            f"cerrada. Se muestra su comprobante en modo lectura.",
        )
        return redirect("cuadre_caja:cierre_detalle", cierre_id=sesion.id)

    sesion_revision = sesion.revision if sesion else 0
    sesion_actualizada = True
    novedades_iniciales = []
    movimientos_iniciales = []

    puede_editar_confirmado_por = es_supervisor_o_superior(request.user)
    confirmado_por_requiere_clave = requiere_clave_confirmado_por(request.user)
    confirmado_por_bloqueado = (
        confirmado_por_requiere_clave
        and not _confirmado_por_desbloqueado(request)
    )

    if request.method == "POST":
        # Las filas del formset se renumeran antes de validar para que ninguna
        # transacción se pierda si el navegador env?a prefijos inconsistentes.
        datos_post = _normalizar_transacciones_post(request.POST)
        novedades_iniciales = _novedades_desde_post(datos_post)
        form = CierreCajaForm(
            datos_post, caja=caja, turno=turno, instance=sesion
        )
        egresos_formset = EgresoCierreFormSet(
            datos_post,
            request.FILES,
            prefix="egresos",
            instance=sesion or CierreCaja(),
        )
        tarjetas_egreso, egresos_total_forms, egresos_initial_forms = (
            _tarjetas_egreso(egresos_formset, datos_post)
        )
        transacciones_formset = CierreTransaccionFormSet(
            datos_post,
            prefix="transacciones",
            instance=sesion or CierreCaja(),
            form_kwargs={
                "puede_editar_notas_banco": es_supervisor_o_superior(request.user),
                "puede_confirmar_banco": es_admin_o_soporte_estricto(request.user),
            },
        )
        imagenes_formset = ImagenCierreFormSet(
            datos_post,
            request.FILES,
            prefix="imagenes",
            instance=sesion or CierreCaja(),
        )

        valido_form = form.is_valid()
        valido_egresos = egresos_formset.is_valid()
        valido_trans = transacciones_formset.is_valid()
        valido_imagenes = imagenes_formset.is_valid()

        if valido_form and valido_egresos and valido_trans and valido_imagenes:
            if sesion is None:
                turno_efectivo = turno or form.cleaned_data.get("turno")
                sesion = abrir_o_obtener_sesion(
                    caja=caja,
                    fecha=hoy,
                    turno=turno_efectivo,
                    usuario=request.user,
                )
                if sesion.esta_cerrada:
                    messages.error(request, "La sesión ya fue cerrada.")
                    return redirect(
                        "cuadre_caja:cierre_detalle", cierre_id=sesion.id
                    )
            try:
                transacciones_habilitadas = None
                egresos_habilitadas = None
                if puede_editar_confirmado_por and confirmado_por_requiere_clave:
                    if _confirmado_por_desbloqueado(request):
                        (
                            transacciones_habilitadas,
                            egresos_habilitadas,
                        ) = _claves_confirmado_por_habilitadas(datos_post)
                    else:
                        transacciones_habilitadas = set()
                        egresos_habilitadas = set()

                cierre = cerrar_sesion_caja(
                    cierre_id=sesion.id,
                    usuario=request.user,
                    cierre_form=form,
                    egresos_formset=egresos_formset,
                    transacciones_formset=transacciones_formset,
                    imagenes_formset=imagenes_formset,
                    novedades_iniciales=novedades_iniciales,
                    puede_editar_confirmado_por=(
                        puede_editar_confirmado_por
                        and not confirmado_por_bloqueado
                    ),
                    transacciones_confirmado_por_habilitadas=transacciones_habilitadas,
                    egresos_confirmado_por_habilitadas=egresos_habilitadas,
                )

                messages.success(
                    request,
                    f"Cierre registrado exitosamente para {caja.nombre} "
                    f"({cierre.get_turno_display()}).",
                )
                return redirect(
                    "cuadre_caja:cierre_detalle", cierre_id=cierre.id
                )
            except SesionCerradaError as e:
                messages.error(request, e.mensaje)
                return redirect(
                    "cuadre_caja:cierre_detalle", cierre_id=sesion.id
                )
            except Exception as e:
                # La transacción ya se revirtió por completo (rollback). El
                # avance se guarda en la sesión para que nada se pierda.
                logger.exception(
                    "Fall? el guardado del cierre de %s (%s %s)",
                    caja,
                    hoy,
                    turno_efectivo,
                )
                revision = _guardar_sesion_desde_post(
                    caja, hoy, turno_efectivo, request, datos_post
                )
                sesion_actualizada = revision is not None
                if revision is not None:
                    sesion_revision = revision
                messages.error(
                    request, _mensaje_error_sistema(e, sesion_actualizada)
                )
        else:
            # Error de validaci?n: se conserva cada valor enviado y se detalla
            # qu? fall?.
            revision = _guardar_sesion_desde_post(
                caja, hoy, turno_efectivo, request, datos_post
            )
            sesion_actualizada = revision is not None
            if revision is not None:
                sesion_revision = revision
            detalle_errores = _formatear_errores_cierre(
                form,
                egresos_formset,
                transacciones_formset,
                imagenes_formset,
                sesion_actualizada,
            )
            messages.error(request, detalle_errores)
    else:
        datos_iniciales = {}
        # Filas de la sesión agrupadas por método (múltiples por método)
        metodo_filas = {}
        if sesion:
            sesion_revision = sesion.revision
            novedades_iniciales = _serializar_novedades(sesion)
            movimientos_iniciales = _serializar_movimientos(sesion)
            datos_iniciales = {
                "nombre_cajera": sesion.nombre_cajera,
                "tasa": sesion.tasa or None,
                "fondo_caja_bs": sesion.fondo_caja_bs or None,
                "observaciones": sesion.observaciones,
            }
            for t in sesion.transacciones.all():
                metodo_filas.setdefault(t.metodo_pago, []).append({
                    "banco": t.banco,
                    "monto": t.monto,
                    "ref": t.ref,
                    "notas": t.notas,
                    "confirmado_banco": t.confirmado_banco,
                    "confirmado_por": t.confirmado_por,
                })
            if sesion.usuario_id and sesion.usuario_id != request.user.id:
                messages.warning(
                    request,
                    f"Hay una sesión en curso de "
                    f"{sesion.usuario.get_username()} para esta caja y turno. "
                    f"Se continuará esa sesión compartida.",
                )
            else:
                messages.info(
                    request,
                    "Se recuperó la sesión en curso. Los cambios se guardan "
                    "autom?ticamente mientras permanezca abierta.",
                )

        form = CierreCajaForm(
            caja=caja, turno=turno, initial=datos_iniciales, instance=sesion
        )
        egresos_formset = EgresoCierreFormSet(
            prefix="egresos", instance=sesion or CierreCaja()
        )
        tarjetas_egreso, egresos_total_forms, egresos_initial_forms = (
            _tarjetas_egreso(
                egresos_formset, movimientos_iniciales=movimientos_iniciales
            )
        )
        imagenes_formset = ImagenCierreFormSet(
            prefix="imagenes", instance=sesion or CierreCaja()
        )

        # Construir tarjetas con múltiples filas por método.
        # Se usa ?ndice global para los prefijos (transacciones-0, -1, -2...)
        # de forma que el formset del POST los recoja todos sin conflictos.
        global_index = 0
        tarjetas_metodo = []
        for valor, etiqueta in MetodoPagoChoices.choices:
            # Al menos 1 fila vac?a por método (aunque no haya sesión)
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
                            "confirmado_banco": datos.get("confirmado_banco", "NO"),
                            "confirmado_por": datos.get("confirmado_por", ""),
                        },
                        prefix=f"transacciones-{global_index}",
                        puede_editar_notas_banco=es_supervisor_o_superior(request.user),
                        puede_confirmar_banco=es_admin_o_soporte_estricto(request.user),
                    )
                )
                global_index += 1
            tarjetas_metodo.append({
                "valor": valor,
                "etiqueta": etiqueta,
                "moneda": MONEDA_POR_METODO.get(valor, MONEDA_BS),
                "forms": forms_fila,
                "corregir": False,
                "tiene_confirmacion": valor in METODOS_NOTA_BANCO,
            })

        # Filas con un método desconocido o vac?o: no se descartan, se muestran
        # aparte para que el usuario corrija el método.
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
                            "confirmado_banco": datos.get("confirmado_banco", "NO"),
                            "confirmado_por": datos.get("confirmado_por", ""),
                        },
                        prefix=f"transacciones-{global_index}",
                        puede_editar_notas_banco=es_supervisor_o_superior(request.user),
                        puede_confirmar_banco=es_admin_o_soporte_estricto(request.user),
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

        # Formset vac?o s?lo para el management_form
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
                # Fila con datos pero con método inv?lido o vac?o. Si no se
                # muestra, el usuario perder?a de vista lo que escribi?.
                sobrantes.append(f)

        tarjetas_metodo = [
            {
                "valor": valor,
                "etiqueta": etiqueta,
                "moneda": MONEDA_POR_METODO.get(valor, MONEDA_BS),
                "forms": metodo_forms.get(valor, []),
                "corregir": False,
                "tiene_confirmacion": valor in METODOS_NOTA_BANCO,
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
    puede_confirmar_banco = es_admin_o_soporte_estricto(request.user)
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
            "notas_banco_choices": NOTAS_BANCO_CHOICES,
            "confirmado_choices": CONFIRMADO_TRANSACCION_CHOICES,
            "supervisora_choices": SUPERVISORA_CONFIRMACION_CHOICES,
            "puede_eliminar_transacciones": puede_eliminar_transacciones,
            "puede_editar_notas_pago_movil": puede_editar_notas_pago_movil,
            "puede_confirmar_banco": puede_confirmar_banco,
            "puede_editar_confirmado_por": puede_editar_confirmado_por,
            "confirmado_por_bloqueado": confirmado_por_bloqueado,
            "confirmado_por_requiere_clave": confirmado_por_requiere_clave,
            "novedades_iniciales": novedades_iniciales,
            "metodos_etiquetas": {
                valor: etiqueta for valor, etiqueta in MetodoPagoChoices.choices
            },
            "sesion_revision": sesion_revision,
            "sesion_estado": sesion.estado if sesion else "",
            "sesion_id": sesion.id if sesion else None,
            "borrador_revision": sesion_revision,
        },
    )


def _obtener_cierre_completo(cierre_id, user=None):
    """Carga un cierre con todas sus relaciones para detalle y ajuste."""
    qs = CierreCaja.objects.select_related(
        "caja__sucursal", "caja__departamento", "usuario"
    ).prefetch_related(
        "detalles",
        "transacciones",
        "egresos",
        "imagenes",
        "novedades__usuario",
    )
    if user is not None:
        qs = filtrar_por_sucursal(qs, user)
    return get_object_or_404(qs, pk=cierre_id)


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
        messages.error(
            request,
            "Solo admin o soporte pueden modificar el cuadre de caja.",
        )
        return redirect("cuadre_caja:cierre_detalle", cierre_id=cierre_id)

    cuadre = (request.POST.get("cuadre") or "").upper()
    if cuadre not in {"SI", "NO"}:
        messages.error(request, "Selecciona una opción válida para el cuadre.")
        return redirect("cuadre_caja:cierre_detalle", cierre_id=cierre_id)

    try:
        marcar_cuadre(
            cierre_id=cierre_id,
            valor=cuadre,
            usuario=request.user,
            motivo=request.POST.get("motivo") or "Actualización de cuadre",
        )
        messages.success(request, "Cuadre actualizado correctamente.")
    except CierreCaja.DoesNotExist:
        get_object_or_404(CierreCaja, pk=cierre_id)
    except CajaError as exc:
        messages.error(request, exc.mensaje)
    return redirect("cuadre_caja:cierre_detalle", cierre_id=cierre_id)


@cierre_detalle_required
def cierre_detalle(request, cierre_id):
    """Comprobante de un cierre registrado."""
    cierre = _obtener_cierre_completo(cierre_id, request.user)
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


def _registrar_nota_ajuste(cierre, user, formset, motivo=""):
    """Crea un registro AjusteSupervisora (append-only) por cada operación del ajuste.

    También sigue anotando en las observaciones del cierre para mantener
    compatibilidad con la vista de detalle que ya muestra ese campo.
    """
    agregadas = len(formset.new_objects)
    quitadas = len(formset.deleted_objects)
    editadas_formas = []

    for form in formset.initial_forms:
        if form in formset.deleted_forms:
            continue
        hubo_cambio = False
        campos_cambiados = []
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
                campos_cambiados.append(nombre)
        if hubo_cambio:
            editadas_formas.append((form.instance, campos_cambiados))

    editadas = len(editadas_formas)

    if not (agregadas or editadas or quitadas):
        return

    ahora = timezone.localtime(timezone.now()).strftime("%d/%m/%Y %H:%M")
    usuario_nombre = user.get_full_name() or user.get_username()
    motivo_texto = (motivo or "").strip() or "Sin motivo indicado"

    # ── Registros append-only en AjusteSupervisora ──────────────────────────
    registros_audit = []

    for obj in formset.new_objects:
        registros_audit.append(
            AjusteSupervisora(
                cierre=cierre,
                usuario=user,
                tipo=TipoAjusteChoices.AGREGAR,
                motivo=motivo_texto,
                detalle=(
                    f"Método: {obj.metodo_pago} | Banco: {obj.banco} | "
                    f"Monto: {obj.monto} | Ref: {obj.ref}"
                ),
            )
        )

    for instancia, campos in editadas_formas:
        registros_audit.append(
            AjusteSupervisora(
                cierre=cierre,
                usuario=user,
                tipo=TipoAjusteChoices.EDITAR,
                motivo=motivo_texto,
                detalle=(
                    f"Transacción #{instancia.pk} | Campos modificados: {', '.join(campos)}"
                ),
            )
        )

    for obj in formset.deleted_objects:
        registros_audit.append(
            AjusteSupervisora(
                cierre=cierre,
                usuario=user,
                tipo=TipoAjusteChoices.ELIMINAR,
                motivo=motivo_texto,
                detalle=(
                    f"Método: {obj.metodo_pago} | Banco: {obj.banco} | "
                    f"Monto: {obj.monto} | Ref: {obj.ref}"
                ),
            )
        )

    if registros_audit:
        AjusteSupervisora.objects.bulk_create(registros_audit)

    # ── Nota en observaciones (compatibilidad) ───────────────────────────────
    partes = []
    if agregadas:
        partes.append(f"{agregadas} agregada(s)")
    if editadas:
        partes.append(f"{editadas} editada(s)")
    if quitadas:
        partes.append(f"{quitadas} quitada(s)")

    nota = (
        f"[AJUSTE {ahora}] {usuario_nombre}: " + ", ".join(partes)
        + f" — Motivo: {motivo_texto}."
    )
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
    """Ajusta las transacciones de un cierre: agregar, editar o quitar.

    Requiere un motivo escrito por el supervisor en cada ajuste. Los ajustes
    se registran en AjusteSupervisora (append-only) para trazabilidad completa.
    Los cierres con cuadre_si_no == 'SI' solo admiten ajustes de admin/soporte.
    """
    cierre = _obtener_cierre_completo(cierre_id, request.user)
    puede_confirmar = _es_admin_o_soporte(request.user)
    form_kwargs = {"puede_confirmar": puede_confirmar}
    errores_ajuste = []

    # Cierres aprobados: solo admin/soporte pueden seguir ajustando.
    cierre_aprobado = cierre.cuadre_si_no == "SI"
    if cierre_aprobado and not puede_confirmar:
        messages.error(
            request,
            "Este cierre ya fue aprobado (cuadre = Sí). Solo admin o soporte pueden ajustarlo.",
        )
        return redirect("cuadre_caja:cierre_detalle", cierre_id=cierre.id)

    if request.method == "POST":
        motivo_form = AjusteMotivoForm(request.POST)
        formset = CierreTransaccionAjusteFormSet(
            request.POST,
            instance=cierre,
            prefix="transacciones",
            form_kwargs=form_kwargs,
        )
        tiene_egresos_post = "egresos-TOTAL_FORMS" in request.POST
        egresos_formset = (
            EgresoCierreAjusteFormSet(
                request.POST,
                request.FILES,
                instance=cierre,
                prefix="egresos",
            )
            if tiene_egresos_post
            else None
        )
        motivo_valido = motivo_form.is_valid()
        egresos_valido = egresos_formset.is_valid() if egresos_formset is not None else True
        if formset.is_valid() and egresos_valido and motivo_valido:
            motivo = motivo_form.cleaned_data["motivo"]
            try:
                aplicar_ajuste_cierre(
                    cierre_id=cierre.id,
                    usuario=request.user,
                    motivo=motivo,
                    formset=formset,
                    egresos_formset=egresos_formset,
                )
                messages.success(
                    request,
                    "Ajuste guardado correctamente. Los totales del cierre se recalcularon.",
                )
                return redirect("cuadre_caja:cierre_ajustar", cierre_id=cierre.id)
            except CajaError as exc:
                errores_ajuste = [exc.mensaje]
                messages.error(request, exc.mensaje)
            except Exception as exc:
                logger.exception("Falló el ajuste del cierre %s", cierre_id)
                detalle = str(exc) or exc.__class__.__name__
                errores_ajuste = [f"Error al guardar: {detalle}"]
                messages.error(
                    request,
                    "No se pudo guardar el ajuste. Detalle: " + detalle,
                )
        else:
            if not motivo_valido:
                errores_ajuste = ["El motivo del ajuste es obligatorio."]
            else:
                errores_ajuste = _errores_formset_ajuste(formset)
                if egresos_formset is not None and not egresos_valido:
                    errores_ajuste.extend(_errores_formset_ajuste(egresos_formset))
            detalle = " | ".join(errores_ajuste) if errores_ajuste else "Errores desconocidos en el formulario."
            messages.error(
                request,
                "No se pudo guardar el ajuste. " + detalle,
            )
        # Se recarga para mostrar los datos vigentes junto a los errores.
        cierre = _obtener_cierre_completo(cierre_id, request.user)
        if egresos_formset is None:
            egresos_formset = EgresoCierreAjusteFormSet(
                instance=cierre,
                prefix="egresos",
            )
    else:
        motivo_form = AjusteMotivoForm()
        formset = CierreTransaccionAjusteFormSet(
            instance=cierre,
            prefix="transacciones",
            form_kwargs=form_kwargs,
        )
        egresos_formset = EgresoCierreAjusteFormSet(
            instance=cierre,
            prefix="egresos",
        )

    # Historial de ajustes de este cierre (append-only)
    ajustes_previos = AjusteSupervisora.objects.filter(cierre=cierre).select_related("usuario")

    tarjetas, transacciones_total_forms = _tarjetas_transacciones_ajuste(formset)
    contexto = _datos_cierre(cierre)
    contexto.update(
        {
            "formset": formset,
            "egresos_formset": egresos_formset,
            "motivo_form": motivo_form,
            "puede_confirmar": puede_confirmar,
            "cierre_aprobado": cierre_aprobado,
            "tarjetas_metodo": tarjetas,
            "transacciones_total_forms": transacciones_total_forms,
            "transacciones_initial_forms": formset.initial_form_count(),
            "egresos_total_forms": egresos_formset.total_form_count(),
            "egresos_initial_forms": egresos_formset.initial_form_count(),
            "filas_bs": contexto["distribucion_bs"],
            "filas_usd": contexto["distribucion_usd"],
            "bancos_choices": BANCOS_CHOICES,
            "egresos_tipos_choices": EgresoCierreAjusteFormSet.form.TIPOS_AJUSTE_CHOICES,
            "puede_eliminar_transacciones": True,
            "errores_ajuste": errores_ajuste,
            "ajustes_previos": ajustes_previos,
        }
    )
    return render(request, "cuadre_caja/cierre_ajustar.html", contexto)


@historial_required
def historial(request):
    """Listado de cierres con filtros por departamento, turno, cajera y fecha."""
    sucursales = sucursales_visibles(request.user)
    form = CierreHistorialFiltroForm(request.GET or None, sucursales=sucursales)
    cierres = filtrar_por_sucursal(
        CierreCaja.objects.select_related(
            "caja__sucursal", "caja__departamento", "usuario"
        )
        .filter(estado=EstadoSesionChoices.CERRADA)
        .prefetch_related("egresos"),
        request.user,
    ).order_by("-fecha", "-fecha_registro")

    if form.is_valid():
        sucursal = form.cleaned_data.get("sucursal")
        departamento = form.cleaned_data.get("departamento")
        turno = form.cleaned_data.get("turno")
        cajera = form.cleaned_data.get("cajera")
        desde = form.cleaned_data.get("desde")
        hasta = form.cleaned_data.get("hasta")

        if sucursal:
            cierres = cierres.filter(caja__sucursal=sucursal)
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
            "caja__sucursal__orden",
            "caja__sucursal__id",
            "caja__departamento__orden",
            "caja__departamento__nombre",
            "caja__numero",
            "turno",
        )
    )

    cierres_por_fecha = {}
    for cierre in cierres_pagina:
        cierres_por_fecha.setdefault(cierre.fecha, []).append(cierre)

    cierre_ids = [cierre.id for cierre in cierres_pagina]
    transacciones_banco = CierreTransaccion.objects.filter(
        cierre_id__in=cierre_ids,
        metodo_pago__in=[
            MetodoPagoChoices.PAGO_MOVIL,
            MetodoPagoChoices.TRANSFERENCIA,
        ],
    ).values_list("cierre_id", "confirmado_banco")
    egresos_banco = EgresoCierre.objects.filter(
        cierre_id__in=cierre_ids,
    ).values_list("cierre_id", "confirmado_banco")

    estado_banco_por_cierre = {}
    for cid, conf in list(transacciones_banco) + list(egresos_banco):
        info = estado_banco_por_cierre.setdefault(
            cid, {"total": 0, "no": False, "pendiente": False}
        )
        info["total"] += 1
        if conf == "NO":
            info["no"] = True
        elif conf != "SI":
            info["pendiente"] = True

    pagos_movil_no_confirmados = {
        cid for cid, info in estado_banco_por_cierre.items() if info["no"]
    }
    cierres_banco_confirmado = {
        cid
        for cid, info in estado_banco_por_cierre.items()
        if info["total"] > 0 and not info["no"] and not info["pendiente"]
    }

    dias = []
    for fecha in fechas_pagina:
        cierres_dia = cierres_por_fecha.get(fecha, [])
        sucursales_dia = {}
        total_bs = Decimal("0.00")
        total_usd = Decimal("0.00")
        total_equivalente_bs = Decimal("0.00")
        total_equivalente_usd = Decimal("0.00")

        for cierre in cierres_dia:
            sucursal = cierre.caja.sucursal
            grupo_sucursal = sucursales_dia.setdefault(
                sucursal.id,
                {
                    "sucursal": sucursal,
                    "departamentos": {},
                    "cantidad": 0,
                    "total_bs": Decimal("0.00"),
                    "total_usd": Decimal("0.00"),
                    "total_equivalente_bs": Decimal("0.00"),
                    "total_equivalente_usd": Decimal("0.00"),
                },
            )
            grupo = grupo_sucursal["departamentos"].setdefault(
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

            grupo_sucursal["cantidad"] += 1
            grupo_sucursal["total_bs"] += cierre.total_bs or Decimal("0.00")
            grupo_sucursal["total_usd"] += cierre.total_usd or Decimal("0.00")
            grupo_sucursal["total_equivalente_bs"] += cierre.total_equivalente_bs
            grupo_sucursal["total_equivalente_usd"] += cierre.total_equivalente_usd

            total_bs += cierre.total_bs or Decimal("0.00")
            total_usd += cierre.total_usd or Decimal("0.00")
            total_equivalente_bs += cierre.total_equivalente_bs
            total_equivalente_usd += cierre.total_equivalente_usd

        sucursales_del_dia = []
        for grupo_sucursal in sucursales_dia.values():
            grupo_sucursal["departamentos"] = list(
                grupo_sucursal["departamentos"].values()
            )
            sucursales_del_dia.append(grupo_sucursal)
        sucursales_del_dia.sort(
            key=lambda grupo: (grupo["sucursal"].orden, grupo["sucursal"].id)
        )

        dias.append(
            {
                "fecha": fecha,
                "cierres": cierres_dia,
                "cantidad": len(cierres_dia),
                "sucursales": sucursales_del_dia,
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
            "ocultar_totales_generales": not puede_ver_totales_generales_historial(
                request.user
            ),
            "puede_revisar_banco": puede_revisar_banco_historial(request.user),
            "pagos_movil_no_confirmados": pagos_movil_no_confirmados,
            "cierres_banco_confirmado": cierres_banco_confirmado,
            "cierres_ajuste": cierres_pagina,
        },
    )


def _filtrar_por_cierre(queryset, datos):
    """Aplica los filtros de CierreHistorialFiltroForm a modelos enlazados a CierreCaja."""
    if datos.get("sucursal"):
        queryset = queryset.filter(cierre__caja__sucursal=datos["sucursal"])
    if datos.get("departamento"):
        queryset = queryset.filter(cierre__caja__departamento=datos["departamento"])
    if datos.get("turno"):
        queryset = queryset.filter(cierre__turno=datos["turno"])
    if datos.get("cajera"):
        queryset = queryset.filter(cierre__nombre_cajera__icontains=datos["cajera"])
    if datos.get("desde"):
        queryset = queryset.filter(cierre__fecha__gte=datos["desde"])
    if datos.get("hasta"):
        queryset = queryset.filter(cierre__fecha__lte=datos["hasta"])
    return queryset


@cuadre_caja_required
def novedades(request):
    """Listado de novedades de todos los cierres, agrupadas por método,
    junto con el indicador y detalle de cajas ajustadas.
    """
    form = CierreHistorialFiltroForm(
        request.GET or None, sucursales=sucursales_visibles(request.user)
    )
    queryset = filtrar_por_sucursal(
        NovedadCierre.objects.select_related(
            "cierre__caja__sucursal", "cierre__caja__departamento", "usuario"
        )
        .annotate(cierre_total_ajustes=Count("cierre__ajustes", distinct=True))
        .order_by("-creado_en", "-id"),
        request.user,
        campo="cierre__caja__sucursal",
    )
    ajustes_qs = filtrar_por_sucursal(
        AjusteSupervisora.objects.select_related(
            "cierre__caja__sucursal", "cierre__caja__departamento", "usuario"
        ).order_by("-creado_en", "-id"),
        request.user,
        campo="cierre__caja__sucursal",
    )

    if form.is_valid():
        datos = form.cleaned_data
        queryset = _filtrar_por_cierre(queryset, datos)
        ajustes_qs = _filtrar_por_cierre(ajustes_qs, datos)

    paginador = Paginator(queryset, 30)
    pagina = paginador.get_page(request.GET.get("page"))
    ajustes_recientes = list(ajustes_qs[:50])
    return render(
        request,
        "cuadre_caja/novedades.html",
        {
            "form": form,
            "pagina": pagina,
            "grupos": _agrupar_novedades(list(pagina.object_list)),
            "total_novedades": paginador.count,
            "ajustes_recientes": ajustes_recientes,
            "total_ajustes": ajustes_qs.count(),
        },
    )


@supervisor_required
@require_POST
def cierre_eliminar(request, cierre_id):
    """Elimina un cierre de caja específico y sus datos relacionados.

    No se puede eliminar un cierre que ya fue aprobado (cuadre_si_no == 'SI').
    Solo admin/soporte pueden eliminar cierres en estado 'NO'.
    Un cierre con ajustes de auditoría registrados tampoco puede eliminarse
    para preservar la trazabilidad.
    """
    cierre = get_object_or_404(
        filtrar_por_sucursal(
            CierreCaja.objects.select_related("caja__departamento", "caja__sucursal"),
            request.user,
        ),
        pk=cierre_id,
    )
    descripcion = f"Cierre de {cierre.caja.nombre} ({cierre.get_turno_display()}) del {cierre.fecha.strftime('%d/%m/%Y')}"

    # Bloqueo 1: Cierres aprobados no se pueden eliminar (integridad del registro).
    if cierre.cuadre_si_no == "SI":
        messages.error(
            request,
            f"{descripcion} ya fue aprobado y no puede eliminarse. "
            "Contacta a soporte si hay un error.",
        )
        next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
        return redirect(next_url or "cuadre_caja:historial")

    # Bloqueo 2: Si tiene ajustes de auditoría, ya tiene trazabilidad; solo admin/soporte borran.
    tiene_ajustes = AjusteSupervisora.objects.filter(cierre=cierre).exists()
    if tiene_ajustes and not _es_admin_o_soporte(request.user):
        messages.error(
            request,
            f"{descripcion} tiene ajustes de auditoría registrados y no puede eliminarse "
            "por un supervisor. Solo admin o soporte pueden hacerlo.",
        )
        next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
        return redirect(next_url or "cuadre_caja:historial")

    try:
        cierre.delete()
    except ProtectedError:
        messages.error(
            request,
            f"{descripcion} tiene ajustes de auditoría protegidos y no puede "
            "eliminarse sin perder trazabilidad.",
        )
        next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
        return redirect(next_url or "cuadre_caja:historial")

    messages.success(request, f"{descripcion} ha sido eliminado exitosamente.")

    next_url = request.POST.get("next") or request.META.get("HTTP_REFERER")
    if next_url:
        return redirect(next_url)
    return redirect("cuadre_caja:historial")


@supervisor_required
def revision_pago_movil(request, cierre_id):
    """Devuelve pago móvil, transferencias y egresos de un cierre para revisión de banco."""
    cierre = get_object_or_404(
        filtrar_por_sucursal(
            CierreCaja.objects.select_related("caja__departamento", "caja__sucursal"),
            request.user,
        ),
        pk=cierre_id,
    )
    transacciones = (
        cierre.transacciones.filter(
            metodo_pago__in=[
                MetodoPagoChoices.PAGO_MOVIL,
                MetodoPagoChoices.TRANSFERENCIA,
            ]
        )
        .order_by("id")
        .values("id", "metodo_pago", "banco", "monto", "ref", "notas", "confirmado_banco")
    )
    etiquetas_metodo = dict(MetodoPagoChoices.choices)
    items = [
        {
            "id": t["id"],
            "metodo_pago": t["metodo_pago"],
            "metodo": etiquetas_metodo.get(t["metodo_pago"], t["metodo_pago"]),
            "banco": t["banco"] or "-",
            "monto": float(t["monto"] or 0),
            "ref": t["ref"] or "-",
            "notas": t["notas"] or "",
            "confirmado_banco": t["confirmado_banco"],
        }
        for t in transacciones
    ]
    egresos = [
        {
            "id": e.id,
            "tipo": e.get_tipo_display(),
            "cedula": e.cedula or "-",
            "telefono": e.telefono or "-",
            "banco": e.banco or "-",
            "moneda": e.moneda or "BS",
            "monto": float(e.monto or 0),
            "referencia": e.referencia or "-",
            "confirmado_banco": e.confirmado_banco,
        }
        for e in cierre.egresos.order_by("id")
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
            "egresos": egresos,
            "cantidad_egresos": len(egresos),
            "total_egresos": round(sum(item["monto"] for item in egresos), 2),
            "puede_confirmar": _es_admin_o_soporte(request.user),
            "tiene_no": (
                any(item["confirmado_banco"] == "NO" for item in items)
                or any(item["confirmado_banco"] == "NO" for item in egresos)
            ),
        }
    )


def _es_admin_o_soporte(user):
    """Admin, soporte y supervisores en «Todas las sucursales»."""
    return tiene_facultades_admin(user)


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
        filtrar_por_sucursal(
            CierreTransaccion.objects.all(),
            request.user,
            campo="cierre__caja__sucursal",
        ),
        pk=transaccion_id,
        metodo_pago__in=[
            MetodoPagoChoices.PAGO_MOVIL,
            MetodoPagoChoices.TRANSFERENCIA,
        ],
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
@require_POST
def egreso_cierre_confirmar(request, egreso_id):
    """Marca un vuelto/egreso de cierre como confirmado o no por el banco."""
    if not _es_admin_o_soporte(request.user):
        return JsonResponse(
            {"ok": False, "error": "No tienes permiso para confirmar pagos."},
            status=403,
        )

    egreso = get_object_or_404(
        filtrar_por_sucursal(
            EgresoCierre.objects.all(),
            request.user,
            campo="cierre__caja__sucursal",
        ),
        pk=egreso_id,
    )
    valor = (request.POST.get("confirmado") or "").strip().upper()
    if valor not in {"SI", "NO"}:
        return JsonResponse({"ok": False, "error": "Valor inválido."}, status=400)

    egreso.confirmado_banco = valor
    egreso.save(update_fields=["confirmado_banco"])
    return JsonResponse({"ok": True, "id": egreso.id, "confirmado": valor})


@supervisor_required
def reportes(request):
    """Reportes por turno, caja y departamento para día, semana, mes o año."""
    hoy = timezone.localdate()
    sucursales = sucursales_visibles(request.user)

    # Al abrir el reporte sin filtros, mostrar el último día con cierres
    # registrados para que el reporte no aparezca vacío.
    fecha_inicial = hoy
    if not request.GET:
        ultima_fecha = (
            filtrar_por_sucursal(
                CierreCaja.objects.filter(estado=EstadoSesionChoices.CERRADA),
                request.user,
            )
            .order_by("-fecha")
            .values_list("fecha", flat=True)
            .first()
        )
        if ultima_fecha:
            fecha_inicial = ultima_fecha

    form = ReporteFiltroForm(
        request.GET or None,
        sucursales=sucursales,
        initial={"fecha": fecha_inicial, "periodo": ReporteFiltroForm.PERIODO_DIA},
    )

    periodo = ReporteFiltroForm.PERIODO_DIA
    fecha_referencia = fecha_inicial
    departamento = None
    sucursal = None
    caja = None
    turno = None

    if form.is_valid():
        periodo = form.cleaned_data.get("periodo") or ReporteFiltroForm.PERIODO_DIA
        fecha_referencia = form.cleaned_data.get("fecha") or hoy
        departamento = form.cleaned_data.get("departamento")
        sucursal = form.cleaned_data.get("sucursal")
        caja = form.cleaned_data.get("caja")
        turno = form.cleaned_data.get("turno")

    fecha_inicio, fecha_fin = _rango_periodo(periodo, fecha_referencia)

    cierres = filtrar_por_sucursal(
        CierreCaja.objects.select_related(
            "caja__sucursal", "caja__departamento"
        ).filter(
            fecha__gte=fecha_inicio,
            fecha__lte=fecha_fin,
            estado=EstadoSesionChoices.CERRADA,
        ),
        request.user,
    )

    if sucursal:
        cierres = cierres.filter(caja__sucursal=sucursal)
    if departamento:
        cierres = cierres.filter(caja__departamento=departamento)
    if caja:
        cierres = cierres.filter(caja=caja)
    if turno:
        cierres = cierres.filter(turno=turno)

    cierres = list(
        cierres.prefetch_related("egresos").order_by(
            "caja__sucursal__orden",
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
    consulta_departamentos = Departamento.objects.filter(
        activo=True, sucursal__in=sucursales
    ).select_related("sucursal")
    if departamento_filtrado:
        consulta_departamentos = consulta_departamentos.filter(
            pk=departamento_filtrado.pk
        )

    secciones_departamento = []
    departamentos_vistos = set()
    for depto in consulta_departamentos.order_by(
        "sucursal__orden", "sucursal__id", "orden", "nombre"
    ):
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

    secciones_departamento.sort(
        key=lambda grupo: (
            grupo["departamento"].sucursal.orden,
            grupo["departamento"].sucursal_id,
            grupo["departamento"].orden,
            grupo["departamento"].nombre,
        )
    )

    # Agrupa los departamentos bajo su sucursal para conservar un orden exacto
    # (sede → departamento → caja → turno) en el reporte.
    secciones_sucursal = {}
    for grupo in secciones_departamento:
        sucursal_grupo = grupo["departamento"].sucursal
        seccion = secciones_sucursal.setdefault(
            sucursal_grupo.id,
            {
                "sucursal": sucursal_grupo,
                "departamentos": [],
                "cantidad": 0,
                "total_bs": cero,
                "total_usd": cero,
                "total_equivalente_bs": cero,
                "total_equivalente_usd": cero,
            },
        )
        seccion["departamentos"].append(grupo)
        seccion["cantidad"] += grupo["cantidad"]
        seccion["total_bs"] += grupo["total_bs"]
        seccion["total_usd"] += grupo["total_usd"]
        seccion["total_equivalente_bs"] += grupo["total_equivalente_bs"]
        seccion["total_equivalente_usd"] += grupo["total_equivalente_usd"]

    secciones_sucursal = sorted(
        secciones_sucursal.values(),
        key=lambda seccion: (seccion["sucursal"].orden, seccion["sucursal"].id),
    )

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

    adicionales_recientes = movimientos_adicionales.select_related(
        "cierre__caja__sucursal", "cierre__caja__departamento"
    ).order_by("-cierre__fecha", "-id")[:10]

    # Egresos y devoluciones independientes (no pertenecen a ningún cuadre).
    inicio_dt = timezone.make_aware(datetime.combine(fecha_inicio, time.min))
    fin_dt = timezone.make_aware(
        datetime.combine(fecha_fin + timedelta(days=1), time.min)
    )
    independientes = filtrar_por_sucursal(
        EgresoGeneral.objects.filter(
            fecha_registro__gte=inicio_dt,
            fecha_registro__lt=fin_dt,
        ).select_related("usuario", "sucursal"),
        request.user,
        campo="sucursal",
    )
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

    egresos_independientes = independientes.order_by("-fecha_registro", "-id")[:10]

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
            "sucursal": sucursal,
            "caja": caja,
            "turno": turno,
            "grupos": grupos,
            "secciones_departamento": secciones_departamento,
            "secciones_sucursal": secciones_sucursal,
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
            "ocultar_totales_generales": not puede_ver_totales_generales_historial(
                request.user
            ),
        },
    )


@supervisor_required
def dinero_cajas(request):
    """Dinero total en las cajas el d?a de hoy, en formato JSON.

    Incluye las sesiones cerradas y las que siguen abiertas (en curso), de
    modo que el bot?n del reporte siempre muestre el dinero real.
    """
    hoy = timezone.localdate()

    sesiones = list(
        filtrar_por_sucursal(
            CierreCaja.objects.select_related(
                "caja__sucursal", "caja__departamento"
            )
            .filter(fecha=hoy)
            .prefetch_related("egresos"),
            request.user,
        ).order_by(
            "caja__sucursal__orden",
            "caja__departamento__orden",
            "caja__departamento__nombre",
            "caja__numero",
            "turno",
        )
    )
    cierres = [s for s in sesiones if s.esta_cerrada]
    abiertas = [s for s in sesiones if s.esta_abierta]

    filas = [
        {
            "sucursal": cierre.caja.sucursal.nombre,
            "sucursal_codigo": cierre.caja.sucursal.codigo,
            "departamento": cierre.caja.departamento.nombre,
            "caja": cierre.caja.nombre,
            "turno": cierre.turno,
            "estado": "cerrada",
            "bs": float(cierre.total_bs),
            "usd": float(cierre.total_usd),
            "equiv": float(cierre.total_equivalente_bs),
        }
        for cierre in cierres
    ]
    filas.extend(
        {
            "sucursal": sesion.caja.sucursal.nombre,
            "sucursal_codigo": sesion.caja.sucursal.codigo,
            "departamento": sesion.caja.departamento.nombre,
            "caja": sesion.caja.nombre,
            "turno": sesion.turno,
            "estado": "en_curso",
            "bs": float(sesion.total_bs),
            "usd": float(sesion.total_usd),
            "equiv": float(sesion.total_equivalente_bs),
        }
        for sesion in abiertas
    )

    cerradas_bs = sum((cierre.total_bs for cierre in cierres), Decimal("0.00"))
    cerradas_usd = sum((cierre.total_usd for cierre in cierres), Decimal("0.00"))
    cerradas_equiv = sum(
        (cierre.total_equivalente_bs for cierre in cierres), Decimal("0.00")
    )
    abiertas_bs = sum((sesion.total_bs for sesion in abiertas), Decimal("0.00"))
    abiertas_usd = sum((sesion.total_usd for sesion in abiertas), Decimal("0.00"))
    abiertas_equiv = sum(
        (sesion.total_equivalente_bs for sesion in abiertas), Decimal("0.00")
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
            "abiertas": {
                "cantidad": len(abiertas),
                "bs": float(abiertas_bs),
                "usd": float(abiertas_usd),
                "equiv": float(abiertas_equiv),
            },
            # Alias de compatibilidad con la plantilla anterior.
            "borradores": {
                "cantidad": len(abiertas),
                "bs": float(abiertas_bs),
                "usd": float(abiertas_usd),
                "equiv": float(abiertas_equiv),
            },
            "total_equiv": float(cerradas_equiv + abiertas_equiv),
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

    cierres = filtrar_por_sucursal(
        CierreCaja.objects.select_related(
            "caja__sucursal", "caja__departamento", "usuario"
        ).filter(
            fecha=fecha, estado=EstadoSesionChoices.CERRADA
        ),
        request.user,
    ).order_by("turno", "caja__numero")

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

    cierres = filtrar_por_sucursal(
        CierreCaja.objects.select_related(
            "caja__sucursal", "caja__departamento", "usuario"
        ).filter(
            fecha__gte=lunes,
            fecha__lte=domingo,
            estado=EstadoSesionChoices.CERRADA,
        ),
        request.user,
    ).order_by("fecha", "turno")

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

    cierres = filtrar_por_sucursal(
        CierreCaja.objects.select_related(
            "caja__sucursal", "caja__departamento", "usuario"
        ).filter(
            fecha__gte=primer_dia,
            fecha__lte=ultimo_dia,
            estado=EstadoSesionChoices.CERRADA,
        ),
        request.user,
    ).order_by("fecha", "turno")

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

    cierres = filtrar_por_sucursal(
        CierreCaja.objects.select_related(
            "caja__sucursal", "caja__departamento", "usuario"
        ).filter(
            fecha__gte=primer_dia,
            fecha__lte=ultimo_dia,
            estado=EstadoSesionChoices.CERRADA,
        ),
        request.user,
    ).order_by("fecha", "turno")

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