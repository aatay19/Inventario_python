from django import forms
from django.contrib.auth.models import User
from .models import Cliente, Proveedor, Inventario, HistorialProveedoresNotas, MovimientosInventario, PerfilUsuario
from django.db import transaction
import re
from django.forms import ModelChoiceField
from django.utils import timezone
from .servicios_inventario import aplicar_movimiento, revertir_movimiento

class ProductoModelChoiceField(ModelChoiceField):
    """
    Campo de selección de productos que muestra más detalles.
    """
    def label_from_instance(self, obj):
        # Formato: "Nombre (Stock: 10) - Precio: Bs 123.45"
        codigo = f"[{obj.codigo_producto}] " if obj.codigo_producto else ""
        return f"{codigo}{obj.nombre_producto} (Stock: {obj.cantidad}) - Costo: Bs {obj.costo_actual:,.2f}"

class ClienteForm(forms.ModelForm):
    class Meta:
        model = Cliente
        fields = '__all__'

class ProveedorForm(forms.ModelForm):
    class Meta:
        model = Proveedor
        exclude = ('nombre',)
        fields = ['razonsocial', 'rif', 'telefono', 'direccion', 'dias_descuentos']
        widgets = {
            'razonsocial': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Razón Social / Nombre de la Empresa'}),
            'rif': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'RIF'}),
            'telefono': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Número de teléfono'}),
            'direccion': forms.Textarea(attrs={'class': 'form-control', 'rows': 2, 'placeholder': 'Dirección de la empresa'}),
            'dias_descuentos': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Ej: Lunes, Miércoles y Viernes'}),
        }

class InventarioForm(forms.ModelForm):
    total_empaques = forms.CharField(
        required=False, 
        label="Total de Empaques",
        widget=forms.TextInput(attrs={'class': 'form-control', 'readonly': 'readonly'})
    )

    class Meta:    
        model = Inventario
        fields = '__all__'
        # Orden solicitado:
        # 1. CÓDIGO, 2. LECTURA (UI), 3. NOMBRE, 4. DESCRIPCIÓN, 5. CATEGORIA, 
        # 6. CANTIDAD UNITARIA, 7. UNIDAD DEL EMPAQUE, 8. CANTIDAD POR EMPAQUE, 
        # 9. TOTAL DE EMPAQUES, 10. COSTO ACTUAL, 11. COSTO ANTERIOR
        field_order = [
            'codigo_producto', 'nombre_producto', 'categoria', 
            'cantidad', 'cantidad_vencido', 'unidad_empaque', 'cantidad_por_empaque', 'total_empaques', 
            'costo_actual', 'costo_anterior', 'stock_minimo', 'stock_maximo', 'proveedores'
        ]
        widgets = {
            'codigo_producto': forms.TextInput(attrs={
                'class': 'form-control',
                'placeholder': 'Código interno (p. ej. ABC-123 o SKU 001)',
                'maxlength': '50',
            }),
            'nombre_producto': forms.TextInput(attrs={'class': 'form-control', 'placeholder': 'Nombre del producto'}),
            'categoria': forms.Select(attrs={'class': 'form-control'}),
            'cantidad': forms.NumberInput(attrs={'class': 'form-control', 'min': 0}),
            'unidad_empaque': forms.Select(attrs={'class': 'form-control'}),
            'cantidad_por_empaque': forms.NumberInput(attrs={'class': 'form-control', 'min': 1}),
            'costo_actual': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
            'costo_anterior': forms.NumberInput(attrs={'class': 'form-control', 'step': '0.01'}),
            'stock_minimo': forms.NumberInput(attrs={'class': 'form-control', 'min': 0}),
            'stock_maximo': forms.NumberInput(attrs={'class': 'form-control', 'min': 0}),
            'cantidad_vencido': forms.NumberInput(attrs={'class': 'form-control', 'min': 0}),
            'proveedores': forms.SelectMultiple(attrs={'class': 'form-select select2', 'multiple': 'multiple'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Calcular total_empaques si hay instancia
        if self.instance and self.instance.pk:
            self.fields['total_empaques'].initial = self.instance.total_empaques
        
        # El queryset debe ser completo por defecto para permitir cambios,
        # pero la navegación se facilitará en el frontend
        self.fields['proveedores'].queryset = Proveedor.objects.all().order_by('razonsocial')
        
        # Reordenar campos explícitamente para asegurar el orden en el template
        if self.Meta.field_order:
            self.fields = {k: self.fields[k] for k in self.Meta.field_order if k in self.fields}


    def clean_codigo_producto(self):
        codigo = self.cleaned_data.get('codigo_producto')
        if not codigo:
            raise forms.ValidationError("El código del producto es obligatorio.")
        
        codigo = codigo.strip().upper()
        
        # permitir letras, números, espacios y guiones
        if not re.match(r'^[A-Za-z0-9\s\-]+$', codigo):
            raise forms.ValidationError("El código sólo puede contener letras, números, espacios y guiones (-).")
        
        # comprobar unicidad ignorando el propio registro al editar
        qs = Inventario.objects.filter(codigo_producto__iexact=codigo)
        if self.instance and getattr(self.instance, "pk", None):
            qs = qs.exclude(pk=self.instance.pk)
        
        if qs.exists():
            raise forms.ValidationError("Este código ya está en uso por otro producto.")
            
        return codigo



# Form para uso independiente (p. ej. crear nota desde una vista fuera del inline)
class HistorialProveedoresNotasForm(forms.ModelForm):
    # campo de solo lectura para mostrar la fecha (no está ligado al modelo)
    fecha_registro_display = forms.DateTimeField(required=False, disabled=True, label='Fecha de Registro')
    
    producto = ProductoModelChoiceField(
        queryset=Inventario.objects.order_by('nombre_producto'),
        widget=forms.Select(attrs={'class': 'form-select select2'}),
        required=False,
        label="Producto (Opcional)"
    )

    unidades_por_empaque = forms.IntegerField(
        required=False,
        label="Unidades por Empaque",
        widget=forms.NumberInput(attrs={'class': 'form-control', 'min': '1', 'placeholder': 'Ej. 12'})
    )

    class Meta:
        model = HistorialProveedoresNotas
        # no incluir 'fecha_registro' porque es auto_now_add (no editable)
        fields = ('proveedores', 'producto', 'unidad_empaque', 'cantidad_empaques', 'total_unidades', 'detalle_nota',)

        widgets = {
            'proveedores': forms.Select(attrs={'class': 'form-select select2'}),
            'unidad_empaque': forms.Select(attrs={'class': 'form-select'}),
            'cantidad_empaques': forms.NumberInput(attrs={'class': 'form-control', 'min': '0'}),
            'total_unidades': forms.NumberInput(attrs={'class': 'form-control', 'readonly': 'readonly'}),
            'detalle_nota': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # rellenar el campo de visualización si la instancia ya existe
        if self.instance and getattr(self.instance, 'pk', None):
            self.fields['fecha_registro_display'].initial = getattr(self.instance, 'fecha_registro', None)
        
        # Reordenar campos para una mejor experiencia de usuario
        field_order = [
            'proveedores', 'producto', 'unidad_empaque', 
            'unidades_por_empaque', 'cantidad_empaques', 
            'total_unidades', 'detalle_nota', 'fecha_registro_display'
        ]
        self.fields = {k: self.fields[k] for k in field_order if k in self.fields}

    def clean(self):
        cleaned_data = super().clean()
        unidades_por_empaque = cleaned_data.get('unidades_por_empaque')
        cantidad_empaques = cleaned_data.get('cantidad_empaques')
        
        # Requerimiento: No se multiplica. Total unidades = cantidad empaques.
        if cantidad_empaques is not None:
             cleaned_data['total_unidades'] = cantidad_empaques
            
        return cleaned_data

class MovimientosInventarioForm(forms.ModelForm):
    # Sobrescribimos el campo 'producto' para usar nuestro campo personalizado
    producto = ProductoModelChoiceField(
        queryset=Inventario.objects.order_by('nombre_producto'),
        widget=forms.Select(attrs={'class': 'form-select select2'})
    )

    cantidad_empaques = forms.IntegerField(
        required=True,
        label="Cantidad",
        widget=forms.NumberInput(attrs={'class': 'form-control', 'min': '0', 'placeholder': 'Ej. 5'})
    )

    fecha_movimiento = forms.DateTimeField(
        label="Fecha y Hora",
        required=False,
        widget=forms.DateTimeInput(attrs={'class': 'form-control', 'readonly': 'readonly'})
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['proveedor'].required = False
        self.fields['cantidad'].widget = forms.HiddenInput()

        # Inicializar fecha visualmente con la hora actual
        if not self.instance.pk:
            self.fields['fecha_movimiento'].initial = timezone.localtime(timezone.now())
        
        if self.instance and self.instance.pk:
            self.fields['cantidad_empaques'].initial = self.instance.cantidad_empaques

        # Reordenar campos para una mejor experiencia de usuario
        field_order = [
            'producto', 'tipo_movimiento', 'unidad_empaque', 
            'cantidad_empaques', 'proveedor', 'fecha_movimiento', 'cantidad'
        ]
        self.fields = {k: self.fields[k] for k in field_order if k in self.fields}

    class Meta:
        model = MovimientosInventario
        fields = ['producto', 'tipo_movimiento', 'cantidad_empaques', 'unidad_empaque', 'cantidad', 'proveedor', 'fecha_movimiento']
        widgets = {
            'proveedor': forms.Select(attrs={'class': 'form-select select2'}),
            'unidad_empaque': forms.Select(attrs={'class': 'form-select'}),
            'tipo_movimiento': forms.Select(attrs={'class': 'form-select'}),
        }

    def clean(self):
        cleaned_data = super().clean()
        tipo_movimiento = cleaned_data.get("tipo_movimiento")
        producto = cleaned_data.get("producto")
        proveedor = cleaned_data.get("proveedor")
        cantidad_empaques = cleaned_data.get("cantidad_empaques")

        # 1 empaque = 1 unidad
        if cantidad_empaques is not None:
             cleaned_data['cantidad'] = cantidad_empaques
        
        cantidad = cleaned_data.get("cantidad")

        # Las entradas se registran desde su flujo propio.
        if tipo_movimiento == 'ENTRADA':
            if not self.instance.pk:
                self.add_error('tipo_movimiento', 'Las entradas se registran desde el flujo de Entrada.')
            elif self.instance.tipo_movimiento != 'ENTRADA':
                self.add_error('tipo_movimiento', 'No se puede convertir un movimiento en Entrada. Use el flujo de Entrada.')

        # Validación 1: Si es una SALIDA o TRASLADO_VENCIDO, verificar que haya stock suficiente.
        if tipo_movimiento in ['SALIDA', 'TRASLADO_VENCIDO'] and producto and cantidad is not None:
            disponible = producto.cantidad
            if self.instance.pk:
                anterior = MovimientosInventario.objects.get(pk=self.instance.pk)
                if anterior.producto_id == producto.id_producto:
                    if anterior.tipo_movimiento == 'ENTRADA':
                        disponible -= anterior.cantidad
                    elif anterior.tipo_movimiento in ('SALIDA', 'TRASLADO_VENCIDO'):
                        disponible += anterior.cantidad
            if cantidad > disponible:
                tipo_str = 'salida' if tipo_movimiento == 'SALIDA' else 'traslado'
                raise forms.ValidationError(
                    f"No se puede registrar la {tipo_str}. Stock insuficiente para '{producto.nombre_producto}'. "
                    f"Disponibles: {disponible}, se intentó mover: {cantidad}."
                )

        # Validación 2: Si es una ENTRADA, el proveedor es obligatorio.
        if tipo_movimiento == 'ENTRADA' and not proveedor:
            self.add_error('proveedor', 'Para un movimiento de entrada, es obligatorio seleccionar un proveedor.')

        return cleaned_data

    def save(self, commit=True):
        with transaction.atomic():
            movimiento = super().save(commit=False)

            if not self.instance.pk:
                if movimiento.tipo_movimiento == 'ENTRADA':
                    raise forms.ValidationError(
                        "Las entradas de inventario deben registrarse desde el flujo de Entrada."
                    )
                movimiento.save()
                aplicar_movimiento(movimiento)
                if movimiento.proveedor:
                    movimiento.producto.proveedores.add(movimiento.proveedor)
            else:
                anterior = MovimientosInventario.objects.get(pk=self.instance.pk)
                revertir_movimiento(anterior)
                movimiento.producto.refresh_from_db()

                movimiento.save()
                aplicar_movimiento(movimiento)

            return movimiento

class UserForm(forms.ModelForm):
    password = forms.CharField(widget=forms.PasswordInput(attrs={'class': 'form-control'}), required=False, label="Contraseña")
    class Meta:
        model = User
        fields = ['first_name', 'last_name', 'email', 'username']
        widgets = {
            'first_name': forms.TextInput(attrs={'class': 'form-control'}),
            'last_name': forms.TextInput(attrs={'class': 'form-control'}),
            'email': forms.EmailInput(attrs={'class': 'form-control'}),
            'username': forms.TextInput(attrs={'class': 'form-control'}),
        }
        labels = {
            'first_name': 'Nombre',
            'last_name': 'Apellido',
            'email': 'Correo Electrónico',
            'username': 'Nombre de Usuario',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.fields['password'].required = False
            self.fields['password'].help_text = "Dejar vacío para mantener la contraseña actual."
        else:
            self.fields['password'].required = True

    def save(self, commit=True):
        user = super().save(commit=False)
        password = self.cleaned_data.get('password')
        if password:
            user.set_password(password)
        if commit:
            user.save()
        return user

class PerfilUsuarioForm(forms.ModelForm):
    ROLES_CLAVE_CONFIRMACION_OBLIGATORIA = {'supervisor_caja', 'supervisor_cuadre_caja'}

    clave_confirmacion = forms.CharField(
        label='Clave de confirmación (Cuadre de Caja)',
        required=False,
        widget=forms.PasswordInput(
            attrs={
                'class': 'form-control',
                'autocomplete': 'new-password',
                'placeholder': 'Clave para confirmar en Cuadre de Caja',
            }
        ),
        help_text=(
            'Obligatoria si el rol es Supervisor de Caja o Supervisor Cuadre Caja. '
            'Déjala en blanco al editar si no deseas cambiarla.'
        ),
    )

    class Meta:
        model = PerfilUsuario
        fields = ['cedula', 'rol', 'sucursal', 'telefono', 'direccion']
        widgets = {
            'cedula': forms.TextInput(attrs={'class': 'form-control'}),
            'rol': forms.Select(attrs={'class': 'form-select'}),
            'sucursal': forms.Select(attrs={'class': 'form-select'}),
            'telefono': forms.TextInput(attrs={'class': 'form-control'}),
            'direccion': forms.Textarea(attrs={'class': 'form-control', 'rows': 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['sucursal'].required = False
        self.fields['sucursal'].empty_label = 'Todas las sucursales'
        self.fields['sucursal'].help_text = (
            'Admin, Soporte y Supervisores ven todas las sucursales. '
            'Un supervisor en «Todas las sucursales» trabaja con los mismos '
            'permisos que Admin y Soporte. Los demás roles solo verán la '
            'sucursal que tengan asignada y, sin sucursal, no verán datos.'
        )

    def clean(self):
        cleaned_data = super().clean()
        rol = (cleaned_data.get('rol') or '').strip().lower()
        clave = (cleaned_data.get('clave_confirmacion') or '').strip()
        ya_tiene_clave = bool(
            self.instance and self.instance.pk and self.instance.clave_confirmacion
        )
        if rol in self.ROLES_CLAVE_CONFIRMACION_OBLIGATORIA and not clave and not ya_tiene_clave:
            self.add_error(
                'clave_confirmacion',
                'Debe asignar una clave de confirmación para el rol Supervisor de Caja.',
            )
        return cleaned_data

    def save(self, commit=True):
        perfil = super().save(commit=False)
        clave = (self.cleaned_data.get('clave_confirmacion') or '').strip()
        if clave:
            perfil.set_clave_confirmacion(clave)
        if commit:
            perfil.save()
        return perfil

class ImportarArchivoForm(forms.Form):
    archivo = forms.FileField(label="Selecciona un archivo Excel (.xlsx) o CSV (.csv/txt)", widget=forms.FileInput(attrs={'class': 'form-control', 'accept': '.xlsx, .xls, .csv, .txt'}))