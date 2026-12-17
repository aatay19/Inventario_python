from decimal import Decimal, ROUND_HALF_UP

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class Sucursal(models.Model):
    """Local físico de la empresa (tienda/sucursal)."""

    nombre = models.CharField(max_length=80, unique=True, verbose_name="Nombre")
    codigo = models.CharField(
        max_length=10,
        unique=True,
        blank=True,
        verbose_name="Código",
        help_text="Identificador corto y estable por sede (por ejemplo S01).",
    )
    direccion = models.CharField(
        max_length=200, blank=True, default="", verbose_name="Dirección"
    )
    orden = models.PositiveIntegerField(default=0, verbose_name="Orden")
    activo = models.BooleanField(default=True, verbose_name="Activa")

    class Meta:
        ordering = ["orden", "nombre"]
        verbose_name = "Sucursal"
        verbose_name_plural = "Sucursales"

    def __str__(self):
        return self.nombre

    @staticmethod
    def _codigo_libre() -> str:
        """Devuelve el primer código ``S01``, ``S02``… que no esté en uso."""
        usados = set(
            Sucursal.objects.exclude(codigo="").values_list("codigo", flat=True)
        )
        numero = 1
        while f"S{numero:02d}" in usados:
            numero += 1
        return f"S{numero:02d}"

    def save(self, *args, **kwargs):
        if not (self.codigo or "").strip():
            self.codigo = self._codigo_libre()
        self.codigo = self.codigo.strip().upper()
        super().save(*args, **kwargs)


class Departamento(models.Model):
    """Área de una sucursal que opera una o varias cajas.

    Cada sucursal tiene sus propios departamentos: dos sucursales pueden tener
    un departamento con el mismo nombre o identificador sin chocar.
    """

    sucursal = models.ForeignKey(
        Sucursal,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="departamentos",
        verbose_name="Sucursal",
    )
    nombre = models.CharField(max_length=60, verbose_name="Nombre")
    slug = models.SlugField(max_length=60, verbose_name="Identificador")
    orden = models.PositiveIntegerField(default=0, verbose_name="Orden")
    activo = models.BooleanField(default=True, verbose_name="Activo")

    class Meta:
        ordering = ["sucursal__orden", "orden", "nombre"]
        verbose_name = "Departamento"
        verbose_name_plural = "Departamentos"
        constraints = [
            models.UniqueConstraint(
                fields=["sucursal", "nombre"],
                name="unique_departamento_nombre_por_sucursal",
            ),
            models.UniqueConstraint(
                fields=["sucursal", "slug"],
                name="unique_departamento_slug_por_sucursal",
            ),
        ]

    def __str__(self):
        if self.sucursal_id:
            return f"{self.nombre} ({self.sucursal.nombre})"
        return self.nombre


class Caja(models.Model):
    """Caja registradora perteneciente a una sucursal y departamento."""

    sucursal = models.ForeignKey(
        Sucursal,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="cajas",
        verbose_name="Sucursal",
    )
    departamento = models.ForeignKey(
        Departamento,
        on_delete=models.CASCADE,
        related_name="cajas",
        verbose_name="Departamento",
    )
    nombre = models.CharField(max_length=60, verbose_name="Nombre")
    numero = models.PositiveIntegerField(verbose_name="Número")
    activo = models.BooleanField(default=True, verbose_name="Activa")

    class Meta:
        ordering = ["sucursal__orden", "departamento__orden", "numero"]
        verbose_name = "Caja"
        verbose_name_plural = "Cajas"
        constraints = [
            models.UniqueConstraint(
                fields=["sucursal", "departamento", "numero"],
                name="unique_caja_por_sucursal_departamento",
            )
        ]

    def __str__(self):
        if self.sucursal_id:
            return f"{self.sucursal.nombre} - {self.departamento.nombre} - {self.nombre}"
        return f"{self.departamento.nombre} - {self.nombre}"


class TurnoChoices(models.TextChoices):
    AM = "AM", "AM"
    PM = "PM", "PM"


class EstadoSesionChoices(models.TextChoices):
    """Ciclo de vida de una sesión de caja: abierta (en curso) o cerrada."""

    ABIERTA = "ABIERTA", "Abierta"
    CERRADA = "CERRADA", "Cerrada"


class MetodoPagoChoices(models.TextChoices):
    EFECTIVO_BS = "EFECTIVO_BS", "Efectivo Bs"
    EFECTIVO_USD = "EFECTIVO_USD", "Efectivo USD"
    CREDITO = "CREDITO", "Crédito"
    INSUMOS = "INSUMOS", "Insumos"
    PUNTO_VENTA = "PUNTO_VENTA", "Punto de Venta"
    PAGO_MOVIL = "PAGO_MOVIL", "Pago Móvil"
    ZELLE = "ZELLE", "Zelle"
    BIO_PAGO = "BIO_PAGO", "BioPago"
    TRANSFERENCIA = "TRANSFERENCIA", "Transferencia"
    CASHEA = "CASHEA", "Cashea"


MONEDA_BS = "BS"
MONEDA_USD = "USD"

# Moneda con la que opera cada método de pago.
MONEDA_POR_METODO = {
    MetodoPagoChoices.EFECTIVO_BS.value: MONEDA_BS,
    MetodoPagoChoices.EFECTIVO_USD.value: MONEDA_USD,
    MetodoPagoChoices.PUNTO_VENTA.value: MONEDA_BS,
    MetodoPagoChoices.PAGO_MOVIL.value: MONEDA_BS,
    MetodoPagoChoices.ZELLE.value: MONEDA_USD,
    MetodoPagoChoices.BIO_PAGO.value: MONEDA_BS,
    MetodoPagoChoices.TRANSFERENCIA.value: MONEDA_BS,
    MetodoPagoChoices.CASHEA.value: MONEDA_USD,
    MetodoPagoChoices.CREDITO.value: MONEDA_BS,
    MetodoPagoChoices.INSUMOS.value: MONEDA_BS,
}

# Métodos de pago cuyo cobro se verifica contra el banco. El estado
# "Confirmado" (Sí/No) solo lo cambia admin/soporte; una cajera nunca debe
# poder modificarlo mientras el cuadre esté abierto.
METODOS_CONFIRMACION_BANCO = frozenset(
    {
        MetodoPagoChoices.PAGO_MOVIL.value,
        MetodoPagoChoices.TRANSFERENCIA.value,
        MetodoPagoChoices.CASHEA.value,
        MetodoPagoChoices.ZELLE.value,
    }
)


class CierreCaja(models.Model):
    """Cierre diario de una caja, por turno y cajera."""

    caja = models.ForeignKey(
        Caja,
        on_delete=models.PROTECT,
        related_name="cierres",
        verbose_name="Caja",
    )
    fecha = models.DateField(default=timezone.localdate, verbose_name="Fecha")
    turno = models.CharField(
        max_length=2,
        choices=TurnoChoices.choices,
        verbose_name="Turno",
    )
    nombre_cajera = models.CharField(max_length=100, verbose_name="Nombre de la cajera")
    tasa = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Tasa del día (Bs/USD)",
    )
    fondo_caja_bs = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Fondo de caja (Bs)",
    )
    observaciones = models.TextField(blank=True, verbose_name="Observaciones")
    total_bs = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Total en Bs",
    )
    total_usd = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Total en USD",
    )
    usuario = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Registrado por",
    )
    fecha_registro = models.DateTimeField(auto_now_add=True, verbose_name="Fecha de registro")
    cuadre_si_no = models.CharField(
        max_length=2,
        choices=[("", "Sin definir"), ("SI", "Sí"), ("NO", "No")],
        blank=True,
        default="",
        verbose_name="Cuadre",
    )
    estado = models.CharField(
        max_length=10,
        choices=EstadoSesionChoices.choices,
        default=EstadoSesionChoices.CERRADA,
        verbose_name="Estado",
    )
    revision = models.PositiveIntegerField(default=0, verbose_name="Revisión")
    cerrado_en = models.DateTimeField(
        null=True,
        blank=True,
        verbose_name="Cerrado en",
    )
    cerrado_por = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="cierres_cerrados",
        verbose_name="Cerrado por",
    )

    @property
    def cuadre_aprobado(self):
        return self.cuadre_si_no == "SI"

    @property
    def esta_abierta(self):
        return self.estado == EstadoSesionChoices.ABIERTA

    @property
    def esta_cerrada(self):
        return self.estado == EstadoSesionChoices.CERRADA

    class Meta:
        ordering = ["-fecha", "-fecha_registro"]
        verbose_name = "Cierre de caja"
        verbose_name_plural = "Cierres de caja"
        constraints = [
            models.UniqueConstraint(
                fields=["caja", "fecha", "turno"],
                name="unique_cierre_por_caja_fecha_turno",
            )
        ]

    def __str__(self):
        return f"{self.caja} - {self.fecha:%d/%m/%Y} - {self.turno} - {self.nombre_cajera}"

    def _total_egresos_por_tipo(self, tipos):
        """Suma en Bs los egresos de los tipos indicados, convirtiendo USD."""
        total = Decimal("0.00")
        for egreso in self.egresos.all():
            if egreso.tipo not in tipos:
                continue
            monto = egreso.monto or Decimal("0.00")
            if egreso.moneda == MONEDA_BS:
                total += monto
            elif self.tasa:
                total += monto * self.tasa
        return _redondear(total)

    @property
    def total_vueltos_bs(self):
        """Vueltos de caja (EGRESO) que restan del total, expresados en Bs."""
        return self._total_egresos_por_tipo(TIPOS_QUE_RESTAN)

    @property
    def total_ingresos_adicionales_bs(self):
        """Ingresos adicionales históricos que suman al total, expresados en Bs.

        Créditos e insumos ya se registran como transacciones en Bs; este valor
        solo conserva los movimientos antiguos guardados como EgresoCierre.
        """
        return self._total_egresos_por_tipo(TIPOS_QUE_SUMAN)

    # --- CÁLCULO DE SUMAS Y RESTAS DEL CUADRE DE CAJA ---
    # 1. Suma de transacciones por moneda:
    #    - total_bs  = suma de transacciones en Bs + fondo_caja_bs
    #    - total_usd = suma de transacciones en USD (Efectivo USD, Zelle)
    # 2. Conversión bruta a Bs (si hay tasa):
    #    - bruto_bs = total_bs + (total_usd * tasa)
    # 3. Restas y ajustes finales en Bs:
    #    - total_equivalente_bs = bruto_bs - total_vueltos_bs + total_ingresos_adicionales_bs
    # 4. Equivalente en USD:
    #    - total_equivalente_usd = total_equivalente_bs / tasa
    @property
    def total_equivalente_bs(self):
        """Transacciones (con crédito e insumos) − vueltos de caja, en Bs."""
        if self.tasa:
            bruto = self.total_bs + (self.total_usd * self.tasa)
        else:
            bruto = self.total_bs
        return _redondear(
            bruto - self.total_vueltos_bs + self.total_ingresos_adicionales_bs
        )

    @property
    def total_equivalente_usd(self):
        if self.tasa:
            return _redondear(
                self.total_usd
                + (self.total_bs / self.tasa)
                - (self.total_vueltos_bs / self.tasa)
                + (self.total_ingresos_adicionales_bs / self.tasa)
            )
        return _redondear(self.total_usd)


def _redondear(valor):
    if valor is None:
        return Decimal("0.00")
    return Decimal(valor).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


class DetalleCierre(models.Model):
    """Monto realizado durante el día para cada método de pago."""

    cierre = models.ForeignKey(
        CierreCaja,
        on_delete=models.CASCADE,
        related_name="detalles",
        verbose_name="Cierre",
    )
    metodo_pago = models.CharField(
        max_length=20,
        choices=MetodoPagoChoices.choices,
        verbose_name="Método de pago",
    )
    monto_bs = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Monto en Bs",
    )
    monto_usd = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Monto en USD",
    )

    class Meta:
        ordering = ["id"]
        verbose_name = "Detalle de cierre"
        verbose_name_plural = "Detalles de cierre"
        constraints = [
            models.UniqueConstraint(
                fields=["cierre", "metodo_pago"],
                name="unique_metodo_por_cierre",
            )
        ]

    def __str__(self):
        return f"{self.get_metodo_pago_display()} - {self.cierre}"


class TipoSalidaChoices(models.TextChoices):
    EGRESO = "EGRESO", "Egreso"
    FONDO = "FONDO", "Fondo"
    DEVOLUCION = "DEVOLUCION", "Salida"
    CREDITO = "CREDITO", "Crédito"
    INSUMOS = "INSUMOS", "Insumos"
    ABONO = "ABONO", "Abono"


# Efecto de cada tipo de egreso del cuadre sobre el total equivalente.
# TIPOS_QUE_SUMAN solo se usa para cierres antiguos: los nuevos créditos e
# insumos entran por las transacciones en Bs.
TIPOS_QUE_RESTAN = frozenset({TipoSalidaChoices.EGRESO, TipoSalidaChoices.FONDO})
TIPOS_QUE_SUMAN = frozenset(
    {
        TipoSalidaChoices.CREDITO,
        TipoSalidaChoices.INSUMOS,
        TipoSalidaChoices.ABONO,
    }
)


class EgresoCierre(models.Model):
    """Movimiento registrado durante el día dentro de un cuadre de caja.

    Solo el vuelto de caja (Egreso) se registra aquí y resta del total en Bs.
    Crédito e Insumos son ahora métodos de transacción y Abono ya no se ofrece;
    ambos se conservan únicamente en registros históricos. La Salida es
    informativa y no afecta el total.
    """

    cierre = models.ForeignKey(
        CierreCaja,
        on_delete=models.CASCADE,
        related_name="egresos",
        verbose_name="Cierre",
    )
    tipo = models.CharField(
        max_length=12,
        choices=[
            (TipoSalidaChoices.EGRESO, "Vuelto de caja"),
            (TipoSalidaChoices.FONDO, "Fondo"),
            (TipoSalidaChoices.DEVOLUCION, "Salida"),
            (TipoSalidaChoices.CREDITO, "Crédito"),
            (TipoSalidaChoices.INSUMOS, "Insumos"),
            (TipoSalidaChoices.ABONO, "Abono"),
        ],
        default=TipoSalidaChoices.EGRESO,
        verbose_name="Tipo",
    )
    cedula = models.CharField(
        max_length=20,
        blank=True,
        default="",
        verbose_name="Cédula",
    )
    telefono = models.CharField(
        max_length=30,
        blank=True,
        default="",
        verbose_name="Teléfono",
    )
    banco = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Banco",
    )
    moneda = models.CharField(
        max_length=3,
        choices=[(MONEDA_BS, "Bolívares"), (MONEDA_USD, "Dólares")],
        default=MONEDA_BS,
        verbose_name="Moneda",
    )
    monto = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Monto",
    )
    referencia = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Referencia",
    )
    motivo = models.CharField(
        max_length=200,
        blank=True,
        default="",
        verbose_name="Motivo",
    )
    confirmado_banco = models.CharField(
        max_length=2,
        choices=[("SI", "Sí"), ("NO", "No")],
        blank=True,
        default="",
        verbose_name="Confirmado por el banco",
    )
    confirmado_por = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Confirmado por",
    )
    imagen = models.ImageField(
        upload_to="cuadre_caja/egresos/%Y/%m/",
        blank=True,
        null=True,
        verbose_name="Imagen",
    )
    creado_por = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="egresos_cierre_creados",
        verbose_name="Creado por",
    )
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name="Creado en")

    class Meta:
        ordering = ["id"]
        verbose_name = "Vuelto de caja o devolución"
        verbose_name_plural = "Vueltos de caja y devoluciones"

    def __str__(self):
        identificacion = self.cedula or self.get_tipo_display()
        return f"{identificacion} - {self.monto}"

    @property
    def es_vuelto(self):
        """Indica si el registro resta del total en Bs (solo vuelto de caja)."""
        return self.tipo in TIPOS_QUE_RESTAN

    @property
    def es_ingreso_adicional(self):
        """Indica si suma al total en Bs (Crédito, Insumos o Abono histórico)."""
        return self.tipo in TIPOS_QUE_SUMAN

    @property
    def monto_bs(self):
        return self.monto if self.moneda == MONEDA_BS else Decimal("0.00")

    @property
    def monto_usd(self):
        return self.monto if self.moneda == MONEDA_USD else Decimal("0.00")


class EgresoGeneral(models.Model):
    """Egreso, devolución o abono registrado fuera de un cuadre de caja.

    El abono tiene los mismos campos, pero al registrar fuera de un cuadre es
    solamente informativo: no se resta de ningún total, a diferencia del vuelto
    de caja. Dentro del cuadre, el abono sí suma al total.
    """

    tipo = models.CharField(
        max_length=12,
        choices=[
            (TipoSalidaChoices.EGRESO, "Egreso"),
            (TipoSalidaChoices.DEVOLUCION, "Devolución"),
            (TipoSalidaChoices.ABONO, "Abono"),
        ],
        default=TipoSalidaChoices.EGRESO,
        verbose_name="Tipo",
    )
    cedula = models.CharField(
        max_length=20,
        blank=True,
        default="",
        verbose_name="Cédula",
    )
    telefono = models.CharField(
        max_length=30,
        blank=True,
        default="",
        verbose_name="Teléfono",
    )
    banco = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Banco",
    )
    moneda = models.CharField(
        max_length=3,
        choices=[(MONEDA_BS, "Bolívares"), (MONEDA_USD, "Dólares")],
        default=MONEDA_BS,
        verbose_name="Moneda",
    )
    monto = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Monto",
    )
    tasa_dia = models.DecimalField(
        max_digits=12,
        decimal_places=2,
        null=True,
        blank=True,
        verbose_name="Tasa del Día (Bs/USD)",
    )
    referencia = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Referencia",
    )
    confirmado_banco = models.CharField(
        max_length=2,
        choices=[("SI", "Sí"), ("NO", "No")],
        blank=True,
        default="",
        verbose_name="Confirmado por el banco",
    )
    confirmado_por = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Confirmado por",
    )
    imagen = models.ImageField(
        upload_to="cuadre_caja/egresos_generales/%Y/%m/",
        blank=True,
        null=True,
        verbose_name="Imagen",
    )
    motivo = models.CharField(
        max_length=200,
        verbose_name="Motivo",
    )
    fecha_registro = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha de registro",
    )
    sucursal = models.ForeignKey(
        Sucursal,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="egresos_generales",
        verbose_name="Sucursal",
    )
    usuario = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="egresos_generales",
        verbose_name="Usuario",
    )

    class Meta:
        ordering = ["-fecha_registro", "-id"]
        verbose_name = "Egreso general"
        verbose_name_plural = "Egresos generales"

    def __str__(self):
        return f"{self.get_tipo_display()} - {self.motivo} - {self.monto}"

    @property
    def es_abono(self):
        """Indica si el registro es un abono (solamente informativo)."""
        return self.tipo == TipoSalidaChoices.ABONO

    @property
    def monto_bs(self):
        return self.monto if self.moneda == MONEDA_BS else Decimal("0.00")

    @property
    def monto_usd(self):
        return self.monto if self.moneda == MONEDA_USD else Decimal("0.00")

    @property
    def equivalente_usd(self):
        """Equivalente en dólares según la tasa del día (monto Bs entre tasa)."""
        if self.moneda == MONEDA_USD:
            return self.monto or Decimal("0.00")
        if self.monto and self.tasa_dia:
            return (self.monto / self.tasa_dia).quantize(Decimal("0.01"))
        return None


class ModificacionEgresoGeneral(models.Model):
    """Auditoría de cada modificación hecha a un egreso independiente.

    Guarda quién modificó el registro, cuándo, por qué y el detalle de los
    valores que cambiaron. Es append-only: nunca se edita ni se elimina desde
    la aplicación.
    """

    egreso = models.ForeignKey(
        EgresoGeneral,
        on_delete=models.CASCADE,
        related_name="modificaciones",
        verbose_name="Egreso",
    )
    usuario = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="modificaciones_egresos",
        verbose_name="Usuario",
    )
    motivo = models.CharField(
        max_length=300,
        verbose_name="Motivo de la modificación",
    )
    detalle = models.TextField(
        blank=True,
        default="",
        verbose_name="Detalle de los cambios",
    )
    fecha = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha de la modificación",
    )

    class Meta:
        ordering = ["-fecha", "-id"]
        verbose_name = "Modificación de egreso"
        verbose_name_plural = "Modificaciones de egresos"

    def __str__(self):
        return f"{self.egreso_id} - {self.motivo}"


class CierreTransaccion(models.Model):
    """Transacción individual dentro de un cierre por método de pago."""

    cierre = models.ForeignKey(
        CierreCaja,
        on_delete=models.CASCADE,
        related_name="transacciones",
        verbose_name="Cierre",
    )
    metodo_pago = models.CharField(
        max_length=20,
        choices=MetodoPagoChoices.choices,
        verbose_name="Método de pago",
    )
    banco = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="Banco o entidad",
    )
    monto = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Monto",
    )
    ref = models.CharField(
        max_length=100,
        blank=True,
        verbose_name="Referencia",
    )
    notas = models.TextField(
        blank=True, verbose_name="Notas adicionales"
    )
    confirmado_banco = models.CharField(
        max_length=2,
        choices=[("SI", "Sí"), ("NO", "No")],
        blank=True,
        default="",
        verbose_name="Confirmado por el banco",
    )
    confirmado_por = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Confirmado por",
    )
    creado_por = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transacciones_cierre_creadas",
        verbose_name="Creado por",
    )
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name="Creado en")

    class Meta:
        ordering = ["id"]
        verbose_name = "Transacción de cierre"
        verbose_name_plural = "Transacciones de cierre"

    def __str__(self):
        return f"{self.get_metodo_pago_display()} - {self.banco} - {self.monto}"

    @property
    def monto_bs(self):
        return self.monto if MONEDA_POR_METODO.get(self.metodo_pago) == MONEDA_BS else Decimal("0.00")

    @property
    def monto_usd(self):
        return self.monto if MONEDA_POR_METODO.get(self.metodo_pago) == MONEDA_USD else Decimal("0.00")


class NovedadCierre(models.Model):
    """Transacción eliminada del cuadre que se conserva como novedad.

    Solo se registran las transacciones que tenían monto y/o referencia, para
    dejar constancia de lo eliminado sin llenar el cierre de filas vacías.
    """

    cierre = models.ForeignKey(
        CierreCaja,
        on_delete=models.CASCADE,
        related_name="novedades",
        verbose_name="Cierre",
    )
    metodo_pago = models.CharField(
        max_length=20,
        choices=MetodoPagoChoices.choices,
        verbose_name="Método de pago",
    )
    banco = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Banco o entidad",
    )
    monto = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        default=0,
        verbose_name="Monto",
    )
    ref = models.CharField(
        max_length=100,
        blank=True,
        default="",
        verbose_name="Referencia",
    )
    notas = models.TextField(blank=True, default="", verbose_name="Notas")
    usuario = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="novedades_cierre",
        verbose_name="Usuario",
    )
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name="Eliminada en")

    class Meta:
        ordering = ["id"]
        verbose_name = "Novedad de cierre"
        verbose_name_plural = "Novedades de cierre"

    def __str__(self):
        return f"{self.get_metodo_pago_display()} - {self.banco} - {self.monto}"

    @property
    def monto_bs(self):
        if MONEDA_POR_METODO.get(self.metodo_pago) == MONEDA_BS:
            return self.monto
        return Decimal("0.00")

    @property
    def monto_usd(self):
        if MONEDA_POR_METODO.get(self.metodo_pago) == MONEDA_USD:
            return self.monto
        return Decimal("0.00")


class ImagenCierre(models.Model):
    """Imagen adjunta a un cierre (máximo 5 por cierre)."""

    cierre = models.ForeignKey(
        CierreCaja,
        on_delete=models.CASCADE,
        related_name="imagenes",
        verbose_name="Cierre",
    )
    titulo = models.CharField(max_length=150, verbose_name="Título")
    imagen = models.ImageField(
        upload_to="cuadre_caja/cierres/%Y/%m/",
        verbose_name="Imagen",
    )
    fecha_subida = models.DateTimeField(auto_now_add=True, verbose_name="Fecha de subida")

    class Meta:
        ordering = ["id"]
        verbose_name = "Imagen del cierre"
        verbose_name_plural = "Imágenes del cierre"

    def __str__(self):
        return self.titulo


class TipoAjusteChoices(models.TextChoices):
    AGREGAR = "AGREGAR", "Transacción agregada"
    EDITAR = "EDITAR", "Transacción editada"
    ELIMINAR = "ELIMINAR", "Transacción eliminada"
    CUADRE = "CUADRE", "Cuadre marcado (SI/NO)"


class AjusteSupervisora(models.Model):
    """Registro append-only de cada ajuste realizado por una supervisora.

    Nunca se edita ni elimina. Cada operación de ajuste crea una nueva fila.
    """

    cierre = models.ForeignKey(
        CierreCaja,
        on_delete=models.PROTECT,
        related_name="ajustes",
        verbose_name="Cierre",
    )
    usuario = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        related_name="ajustes_supervisora",
        verbose_name="Usuario que ajustó",
    )
    tipo = models.CharField(
        max_length=10,
        choices=TipoAjusteChoices.choices,
        verbose_name="Tipo de ajuste",
    )
    motivo = models.CharField(
        max_length=500,
        verbose_name="Motivo del ajuste",
        help_text="Requerido. Describe brevemente la razón del ajuste.",
    )
    detalle = models.TextField(
        blank=True,
        default="",
        verbose_name="Detalle técnico",
        help_text="Resumen de qué se agregó, editó o eliminó (auto-generado).",
    )
    creado_en = models.DateTimeField(
        auto_now_add=True,
        verbose_name="Fecha y hora del ajuste",
    )

    class Meta:
        ordering = ["-creado_en"]
        verbose_name = "Ajuste de supervisora"
        verbose_name_plural = "Ajustes de supervisora"
        # Nunca se debe poder editar este modelo desde admin ni vistas.
        default_permissions = ("view",)

    def __str__(self):
        usuario = self.usuario.get_full_name() if self.usuario else "Sistema"
        return f"[{self.get_tipo_display()}] {usuario} — {self.creado_en:%d/%m/%Y %H:%M}"

    def save(self, *args, **kwargs):
        """Bloquea cualquier edición posterior a la creación."""
        if self.pk:
            raise ValueError(
                "AjusteSupervisora es append-only: no se puede editar un registro existente."
            )
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        """Bloquea la eliminación."""
        raise ValueError(
            "AjusteSupervisora es append-only: no se puede eliminar un registro de auditoría."
        )