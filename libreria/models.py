from django.db import models
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import User
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

class Cliente(models.Model):
    id= models.AutoField(primary_key=True)
    nombre = models.CharField(max_length=100, verbose_name="Nombre y Apellido")
    email = models.EmailField(unique=True, verbose_name="Email")
    telefono = models.CharField(max_length=15, verbose_name="Numero de telefono")
    cedula = models.IntegerField( verbose_name="Cedula",unique=True)
    direccion = models.TextField()

    def __str__(self):
        fila= "id: " + str(self.id) + " - " + self.nombre + " - " + self.email + " - " + self.telefono + " - " + self.cedula + " - " + self.direccion
        return fila


class Proveedor(models.Model):
    id= models.AutoField(primary_key=True)
    nombre = models.CharField(max_length=100, verbose_name="Nombre del Proveedor", null=True, blank=True)
    telefono = models.CharField(max_length=15, verbose_name="Numero de telefono")
    razonsocial = models.CharField(max_length=150, verbose_name="Razon Social")
    rif = models.CharField(max_length=20, verbose_name="RIF", unique=True)
    direccion = models.TextField()
    dias_descuentos = models.CharField(
        max_length=150,
        blank=True,
        verbose_name="Días de Descuentos",
        help_text="Ej: Lunes, Miércoles y Viernes"
    )

    def __str__(self):
        fila= "id: " + str(self.id) + " - " + self.razonsocial + " - " + self.rif + " - " + self.telefono
        return fila
    
class CategoriaChoices(models.TextChoices):
    ELECTRONICA = 'ELECTRONICA', 'electrónica'
    ROPA = 'ROPA', 'Ropa'
    ALIMENTACION = 'ALIMENTACION', 'Alimentación'
    HOGAR = 'HOGAR', 'Hogar'
    OTRO = 'OTRO', 'Otro'
    BEBIDAS = 'BEBIDAS', 'Bebidas'

class UnidadEmpaqueChoices(models.TextChoices):
    UNIDAD = 'UNIDAD', 'Unidad'
    PAQUETE = 'PAQUETE', 'Paquete'
    CAJA = 'CAJA', 'Caja'
    BULTO = 'BULTO', 'Bulto'
    
class HistorialProveedoresNotas(models.Model):
    """Notas históricas, acuerdos y condiciones comerciales con el proveedor."""
    id_historialproveedor = models.AutoField(primary_key=True)
    proveedores = models.ForeignKey(Proveedor, on_delete=models.CASCADE, verbose_name=("Proveedor"))
    fecha_registro = models.DateTimeField(auto_now_add=True, verbose_name=("Fecha de Registro"))
    
    # Nuevos campos para registro de stock/empaques
    producto = models.ForeignKey('Inventario', on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Producto (Opcional)")
    unidad_empaque = models.CharField(max_length=20, choices=UnidadEmpaqueChoices.choices, blank=True, null=True, verbose_name="Tipo de Empaque")
    cantidad_empaques = models.FloatField(default=0.0, blank=True, null=True, verbose_name="Cantidad de Empaques")
    total_unidades = models.IntegerField(default=0, blank=True, null=True, verbose_name="Total Unidades (Calc.)")
    
    detalle_nota = models.TextField(verbose_name=("Detalle de Nota"))

    def __str__(self):
        # mostrar proveedor + fecha + inicio de la nota
        proveedor_identificador = self.proveedores.razonsocial if self.proveedores else "Sin proveedor"
        resumen = (self.detalle_nota[:60] + '...') if self.detalle_nota and len(self.detalle_nota) > 60 else (self.detalle_nota or '')
        return f"{proveedor_identificador} — {self.fecha_registro:%Y-%m-%d} — {resumen}"

    class Meta:
        verbose_name = ("Nota de Proveedor")
        verbose_name_plural = ("Historial de Notas de Proveedores")
        ordering = ['-fecha_registro']        

class Inventario(models.Model):
    id_producto = models.AutoField(primary_key=True)
    codigo_producto = models.CharField(
        max_length=20,
        unique=True,
        verbose_name="Código del Producto",
        help_text="Código interno único (p. ej. SKU)."
    )
    nombre_producto = models.CharField(max_length=100, verbose_name="Nombre del Producto")
    categoria = models.CharField(
        max_length=20,
        choices=CategoriaChoices.choices,
        default=CategoriaChoices.OTRO,
        verbose_name="Categoria del Producto"
    )
    cantidad = models.IntegerField(verbose_name="Cantidad Unitaria")
    unidad_empaque = models.CharField(
        max_length=20,
        choices=UnidadEmpaqueChoices.choices,
        default=UnidadEmpaqueChoices.UNIDAD,
        verbose_name="Unidad del Empaque"
    )
    cantidad_por_empaque = models.IntegerField(default=1, verbose_name="Cantidad por Empaque")
    costo_actual = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Costo Actual")
    costo_anterior = models.DecimalField(max_digits=10, decimal_places=2, verbose_name="Costo Anterior", null=True, blank=True)
    stock_minimo = models.IntegerField(verbose_name="Stock Minimo")
    stock_maximo = models.IntegerField(verbose_name="Stock Maximo")
    cantidad_sucursal = models.IntegerField(default=0, verbose_name="Cantidad en Sucursal")
    cantidad_vencido = models.IntegerField(default=0, verbose_name="Cantidad Vencida")
    proveedores = models.ManyToManyField(Proveedor, blank=True, verbose_name="Proveedores")

    @property
    def total_empaques(self):
        # Requerimiento: Resultado de la división de cantidad / cant x empaque
        if self.cantidad_por_empaque and self.cantidad_por_empaque > 0:
            return self.cantidad / self.cantidad_por_empaque
        return 0

    def __str__(self):
        fila= "id: " + str(self.id_producto) + " - " + str(self.codigo_producto) + " - " + self.nombre_producto + " - " + str(self.cantidad) + " - " + str(self.costo_actual) + " - " + str(self.stock_minimo) + " - " + str(self.stock_maximo)
        return fila   
    
class MovimientosInventario(models.Model):
    DEPOSITO_CHOICES = [
        ('PRINCIPAL', 'Principal'),
        ('SUCURSAL', 'Sucursal'),
        ('VENCIDOS', 'Vencidos'),
    ]

    TIPO_MOVIMIENTO_CHOICES = [
        ('ENTRADA', 'Entrada'),
        ('SALIDA', 'Salida'),
        ('TRASLADO', 'Traslado entre Depósitos'),
        ('TRASLADO_VENCIDO', 'Traslado a Vencido'),
        ('CARGA_VENCIDO', 'Carga Directa a Vencido'),
        ('SALIDA_VENCIDO', 'Salida de Vencido'),
    ]

    id_movimiento = models.AutoField(primary_key=True)
    producto = models.ForeignKey(Inventario, on_delete=models.CASCADE, verbose_name="Producto")
    tipo_movimiento = models.CharField(max_length=20, choices=TIPO_MOVIMIENTO_CHOICES, verbose_name="Tipo de Movimiento")
    deposito_origen = models.CharField(
        max_length=20,
        choices=DEPOSITO_CHOICES,
        null=True,
        blank=True,
        verbose_name="Depósito Origen",
    )
    deposito_destino = models.CharField(
        max_length=20,
        choices=DEPOSITO_CHOICES,
        null=True,
        blank=True,
        verbose_name="Depósito Destino",
    )
    cantidad = models.IntegerField(verbose_name="Cantidad")
    unidad_empaque = models.CharField(
        max_length=20,
        choices=UnidadEmpaqueChoices.choices,
        verbose_name="Tipo de Empaque",
        blank=True, 
        null=True
    )
    cantidad_empaques = models.FloatField(verbose_name="Cantidad de Empaques", default=0.0, blank=True, null=True, help_text="Cantidad de bultos, cajas o paquetes.")
    fecha_movimiento = models.DateTimeField(default=timezone.now, verbose_name="Fecha de Movimiento")
    proveedor = models.ForeignKey(Proveedor, on_delete=models.SET_NULL, null=True, blank=True, verbose_name="Proveedor")

    def __str__(self):
        return f"{self.tipo_movimiento} - {self.producto.nombre_producto} - {self.cantidad} unidades el {self.fecha_movimiento:%Y-%m-%d}"

class PerfilUsuario(models.Model):
    ROL_CHOICES = [
        ('admin', 'Administrador'),
        ('supervisor_inventario', 'Supervisor de Inventario'),
        ('supervisor_caja', 'Supervisor de Caja'),
        ('inventario', 'Inventario'),
        ('soporte', 'Soporte'),
        ('parque', 'Parque'),
        ('almacenista', 'Almacenista'),
        ('control_nino', 'Control Niño'),
        ('cuadre_caja', 'Cuadre de Caja'),
        ('supervisor_cuadre_caja', 'Supervisor Cuadre Caja'),
        ('parque_cuadre', 'Parque y Cuadre de Caja'),
        ('historial_abonos', 'Historial Cuadre y Abonos Fiesta'),
        ('abonos_estadisticas_nino', 'Abonos Fiesta y Estadísticas Control Niño'),
    ]
 
    user = models.OneToOneField(User, on_delete=models.CASCADE, verbose_name="Usuario")
    cedula = models.CharField(max_length=20, unique=True, null=True, blank=True, verbose_name="Cédula")
    rol = models.CharField(max_length=30, choices=ROL_CHOICES, default='inventario', verbose_name="Rol")
    sucursal = models.ForeignKey(
        'cuadre_caja.Sucursal',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='perfiles',
        verbose_name="Sucursal",
        help_text="Déjala vacía solo para administradores o soporte (ven todas).",
    )
    telefono = models.CharField(max_length=20, blank=True, verbose_name="Teléfono")
    direccion = models.TextField(blank=True, verbose_name="Dirección")
    clave_confirmacion = models.CharField(
        max_length=128,
        blank=True,
        default='',
        verbose_name="Clave de confirmación (Cuadre de Caja)",
    )

    def set_clave_confirmacion(self, raw_clave):
        """Guarda la clave de confirmación encriptada (o la limpia si viene vacía)."""
        if raw_clave:
            self.clave_confirmacion = make_password(raw_clave)
        else:
            self.clave_confirmacion = ''

    def check_clave_confirmacion(self, raw_clave):
        """Valida la clave de confirmación contra el hash almacenado."""
        if not self.clave_confirmacion or not raw_clave:
            return False
        return check_password(raw_clave, self.clave_confirmacion)

    def __str__(self):
        return f"Perfil de {self.user.username}"

    class Meta:
        verbose_name = "Perfil de Usuario"
        verbose_name_plural = "Perfiles de Usuarios"

@receiver(post_save, sender=User)
def crear_perfil_usuario(sender, instance, created, **kwargs):
    if created:
        PerfilUsuario.objects.create(user=instance)

@receiver(post_save, sender=User)
def guardar_perfil_usuario(sender, instance, **kwargs):
    if not hasattr(instance, 'perfilusuario'):
        PerfilUsuario.objects.create(user=instance)
    else:
        instance.perfilusuario.save()

class PedidoCompra(models.Model):
    ESTADO_CHOICES = [
        ('PENDIENTE', 'Pendiente'),
        ('COMPLETADO', 'Completado'),
        ('CANCELADO', 'Cancelado'),
    ]
    id_pedido = models.AutoField(primary_key=True)
    proveedor = models.ForeignKey(Proveedor, on_delete=models.CASCADE, verbose_name="Proveedor")
    fecha_pedido = models.DateTimeField(default=timezone.now, verbose_name="Fecha de Pedido")
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default='PENDIENTE', verbose_name="Estado")
    codigo_pedido = models.CharField(max_length=50, unique=True, verbose_name="Código de Pedido")

    def __str__(self):
        return f"Pedido {self.codigo_pedido} - {self.proveedor.razonsocial}"

    class Meta:
        verbose_name = "Pedido de Compra"
        verbose_name_plural = "Pedidos de Comppras"
        ordering = ['-fecha_pedido']

class DetallePedidoCompra(models.Model):
    id_detalle = models.AutoField(primary_key=True)
    pedido = models.ForeignKey(PedidoCompra, on_delete=models.CASCADE, related_name='detalles')
    producto = models.ForeignKey(Inventario, on_delete=models.CASCADE, verbose_name="Producto")
    cantidad = models.IntegerField(verbose_name="Cantidad Solicitada")
    unidad_empaque = models.CharField(max_length=20, choices=UnidadEmpaqueChoices.choices, verbose_name="Tipo de Empaque")
    cantidad_empaques = models.FloatField(verbose_name="Cantidad de Empaques")
    cantidad_por_empaque = models.IntegerField(verbose_name="Cantidad por Empaque", default=1)
    
    def __str__(self):
        return f"{self.cantidad} {self.unidad_empaque} de {self.producto.nombre_producto}"


class PedidoSalida(models.Model):
    ESTADO_CHOICES = [
        ('PENDIENTE', 'Pendiente por Revisión'),
        ('COMPLETADO', 'Completado'),
        ('CANCELADO', 'Cancelado'),
    ]
    id_pedido_salida = models.AutoField(primary_key=True)
    codigo_pedido = models.CharField(max_length=50, unique=True, verbose_name="Código de Pedido de Salida")
    solicitante = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pedidos_salida_solicitados',
        verbose_name="Solicitante",
    )
    revisor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pedidos_salida_revisados',
        verbose_name="Revisado por",
    )
    proveedor = models.ForeignKey(
        Proveedor,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        verbose_name="Proveedor / Destinatario",
    )
    fecha_creacion = models.DateTimeField(default=timezone.now, verbose_name="Fecha de Creación")
    fecha_revision = models.DateTimeField(null=True, blank=True, verbose_name="Fecha de Revisión")
    estado = models.CharField(max_length=20, choices=ESTADO_CHOICES, default='PENDIENTE', verbose_name="Estado")
    observaciones = models.TextField(blank=True, verbose_name="Observaciones")

    def __str__(self):
        return f"Pedido Salida {self.codigo_pedido} ({self.get_estado_display()})"

    class Meta:
        verbose_name = "Pedido de Salida"
        verbose_name_plural = "Pedidos de Salida"
        ordering = ['-fecha_creacion']


class DetallePedidoSalida(models.Model):
    id_detalle = models.AutoField(primary_key=True)
    pedido = models.ForeignKey(PedidoSalida, on_delete=models.CASCADE, related_name='detalles')
    producto = models.ForeignKey(Inventario, on_delete=models.CASCADE, verbose_name="Producto")
    cantidad = models.IntegerField(verbose_name="Cantidad")
    unidad_empaque = models.CharField(max_length=20, choices=UnidadEmpaqueChoices.choices, verbose_name="Tipo de Empaque")
    cantidad_empaques = models.FloatField(verbose_name="Cantidad de Empaques")
    cantidad_por_empaque = models.IntegerField(verbose_name="Cantidad por Empaque", default=1)

    def __str__(self):
        return f"{self.cantidad} {self.unidad_empaque} de {self.producto.nombre_producto}"