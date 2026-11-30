from decimal import Decimal, ROUND_HALF_UP

from django.contrib.auth.models import User
from django.db import models
from django.utils import timezone


class Departamento(models.Model):
    """Área de la empresa que opera una o varias cajas."""

    nombre = models.CharField(max_length=60, unique=True, verbose_name="Nombre")
    slug = models.SlugField(max_length=60, unique=True, verbose_name="Identificador")
    orden = models.PositiveIntegerField(default=0, verbose_name="Orden")
    activo = models.BooleanField(default=True, verbose_name="Activo")

    class Meta:
        ordering = ["orden", "nombre"]
        verbose_name = "Departamento"
        verbose_name_plural = "Departamentos"

    def __str__(self):
        return self.nombre


class Caja(models.Model):
    """Caja registradora perteneciente a un departamento."""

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
        ordering = ["departamento__orden", "numero"]
        verbose_name = "Caja"
        verbose_name_plural = "Cajas"
        constraints = [
            models.UniqueConstraint(
                fields=["departamento", "numero"],
                name="unique_caja_por_departamento",
            )
        ]

    def __str__(self):
        return f"{self.departamento.nombre} - {self.nombre}"


class TurnoChoices(models.TextChoices):
    AM = "AM", "AM"
    PM = "PM", "PM"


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

    @property
    def cuadre_aprobado(self):
        return self.cuadre_si_no == "SI"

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
    DEVOLUCION = "DEVOLUCION", "Salida"
    CREDITO = "CREDITO", "Crédito"
    INSUMOS = "INSUMOS", "Insumos"
    ABONO = "ABONO", "Abono"


# Efecto de cada tipo de egreso del cuadre sobre el total equivalente.
# TIPOS_QUE_SUMAN solo se usa para cierres antiguos: los nuevos créditos e
# insumos entran por las transacciones en Bs.
TIPOS_QUE_RESTAN = frozenset({TipoSalidaChoices.EGRESO})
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
    imagen = models.ImageField(
        upload_to="cuadre_caja/egresos/%Y/%m/",
        blank=True,
        null=True,
        verbose_name="Imagen",
    )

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


class BorradorCierre(models.Model):
    """Cuadre en curso, compartido entre usuarios mientras no se guarda.

    Permite que el resumen del departamento muestre las transacciones que se
    están cargando, aunque el cierre todavía no se haya registrado.
    """

    caja = models.ForeignKey(
        Caja,
        on_delete=models.CASCADE,
        related_name="borradores",
        verbose_name="Caja",
    )
    fecha = models.DateField(verbose_name="Fecha")
    turno = models.CharField(
        max_length=2,
        choices=TurnoChoices.choices,
        verbose_name="Turno",
    )
    usuario = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="borradores_cuadre",
        verbose_name="Último usuario",
    )
    nombre_cajera = models.CharField(
        max_length=100, blank=True, default="", verbose_name="Nombre de la cajera"
    )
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
    observaciones = models.TextField(blank=True, default="", verbose_name="Observaciones")
    novedades = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Novedades (transacciones eliminadas)",
    )
    movimientos = models.JSONField(
        default=list,
        blank=True,
        verbose_name="Movimientos de caja del borrador",
    )
    creado_en = models.DateTimeField(auto_now_add=True, verbose_name="Creado en")
    actualizado_en = models.DateTimeField(auto_now=True, verbose_name="Actualizado en")
    revision = models.PositiveIntegerField(default=0, verbose_name="Revisión")

    class Meta:
        ordering = ["-actualizado_en"]
        verbose_name = "Borrador de cierre"
        verbose_name_plural = "Borradores de cierre"
        constraints = [
            models.UniqueConstraint(
                fields=["caja", "fecha", "turno"],
                name="unique_borrador_por_caja_fecha_turno",
            )
        ]

    def __str__(self):
        return f"Borrador {self.caja} - {self.fecha:%d/%m/%Y} - {self.turno}"

    @property
    def total_bs(self):
        return _redondear(
            sum(
                (t.monto_bs for t in self.transacciones.all()),
                Decimal("0.00"),
            )
            + (self.fondo_caja_bs or Decimal("0.00"))
        )

    @property
    def total_usd(self):
        return _redondear(
            sum(
                (t.monto_usd for t in self.transacciones.all()),
                Decimal("0.00"),
            )
        )

    @property
    def total_equivalente_bs(self):
        if self.tasa:
            return _redondear(self.total_bs + (self.total_usd * self.tasa))
        return _redondear(self.total_bs)

    @property
    def cantidad_transacciones(self):
        return len(self.transacciones.all())


class BorradorTransaccion(models.Model):
    """Transacción cargada en un borrador de cierre (sin guardar)."""

    borrador = models.ForeignKey(
        BorradorCierre,
        on_delete=models.CASCADE,
        related_name="transacciones",
        verbose_name="Borrador",
    )
    metodo_pago = models.CharField(
        max_length=20,
        choices=MetodoPagoChoices.choices,
        blank=True,
        default="",
        verbose_name="Método de pago",
    )
    banco = models.CharField(
        max_length=100, blank=True, default="", verbose_name="Banco o entidad"
    )
    monto = models.DecimalField(
        max_digits=14, decimal_places=2, default=0, verbose_name="Monto"
    )
    ref = models.CharField(
        max_length=100, blank=True, default="", verbose_name="Referencia"
    )
    notas = models.CharField(
        max_length=255, blank=True, default="", verbose_name="Notas"
    )
    orden = models.PositiveIntegerField(default=0, verbose_name="Orden")

    class Meta:
        ordering = ["orden", "id"]
        verbose_name = "Transacción de borrador"
        verbose_name_plural = "Transacciones de borrador"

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