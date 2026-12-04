import openpyxl
from datetime import datetime, timedelta
from django.http import HttpResponse
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db.models import Q, Sum, Max, Min, Count, OuterRef, Subquery, Case, When, Value, IntegerField, F
from django.contrib import messages
from django.core.paginator import Paginator
from django.utils import timezone
from django.db import transaction
from django import forms
from .auth import (
    eliminar_permitido,
    es_almacenista_o_superior,
    es_aprobador_salida,
    es_inventario_acceso,
    es_pleno_acceso,
)
from ..models import (
    DetallePedidoSalida,
    HistorialProveedoresNotas,
    Inventario,
    MovimientosInventario,
    PedidoCompra,
    PedidoSalida,
    Proveedor,
)
from ..forms import MovimientosInventarioForm, HistorialProveedoresNotasForm
from ..servicios_inventario import revertir_movimiento, aplicar_movimiento

@login_required
@user_passes_test(es_inventario_acceso, login_url='index')
def movimientos_inventario_index(request):
    q = request.GET.get('q', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    order = request.GET.get('order', 'desc')
    page_size = 10
    qs = MovimientosInventario.objects.select_related('producto', 'proveedor')

    if q:
        qs = qs.filter(
            Q(producto__nombre_producto__icontains=q) |
            Q(proveedor__razonsocial__icontains=q) |
            Q(proveedor__rif__icontains=q)
        )

    if date_from:
        try:
            fecha_inicio = datetime.strptime(date_from, '%Y-%m-%d')
            qs = qs.filter(fecha_movimiento__gte=fecha_inicio)
        except ValueError:
            pass
    if date_to:
        try:
            fecha_fin = datetime.strptime(date_to, '%Y-%m-%d')
            fecha_fin = fecha_fin.replace(hour=23, minute=59, second=59)
            qs = qs.filter(fecha_movimiento__lte=fecha_fin)
        except ValueError:
            pass

    resumen_filtro = None
    if q:
        resumen_por_producto = qs.values('producto__nombre_producto', 'producto__unidad_empaque') \
                                 .annotate(
                                     entradas=Sum('cantidad_empaques', default=0.0, filter=Q(tipo_movimiento='ENTRADA')),
                                     salidas=Sum('cantidad_empaques', default=0.0, filter=Q(tipo_movimiento='SALIDA'))
                                 ).order_by('producto__nombre_producto')
        
        entradas_str_parts = []
        salidas_str_parts = []
        total_entradas_general = 0.0
        total_salidas_general = 0.0

        for item in resumen_por_producto:
            unidad = item.get('producto__unidad_empaque') or 'Empaque'
            if item['entradas'] and item['entradas'] > 0:
                val = f"{item['entradas']:.2f}".rstrip('0').rstrip('.')
                entradas_str_parts.append(f"{val} {unidad} ({item['producto__nombre_producto']})")
                total_entradas_general += item['entradas']
            if item['salidas'] and item['salidas'] > 0:
                val = f"{item['salidas']:.2f}".rstrip('0').rstrip('.')
                salidas_str_parts.append(f"{val} {unidad} ({item['producto__nombre_producto']})")
                total_salidas_general += item['salidas']

        ids_productos = qs.values_list('producto_id', flat=True).distinct()
        productos_stock = Inventario.objects.filter(id_producto__in=ids_productos).values('nombre_producto', 'cantidad', 'cantidad_por_empaque', 'unidad_empaque').order_by('nombre_producto')
        
        stock_desglose = []
        total_stock_general = 0.0
        for p in productos_stock:
            factor = p.get('cantidad_por_empaque') or 1
            cant = p['cantidad'] / factor
            val = f"{cant:.2f}".rstrip('0').rstrip('.')
            unidad = p.get('unidad_empaque') or 'Empaque'
            stock_desglose.append(f"{val} {unidad} ({p['nombre_producto']})")
            total_stock_general += cant

        total_entradas_str = f"{total_entradas_general:.2f}".rstrip('0').rstrip('.') or '0'
        total_salidas_str = f"{total_salidas_general:.2f}".rstrip('0').rstrip('.') or '0'
        total_stock_str = f"{total_stock_general:.2f}".rstrip('0').rstrip('.') or '0'

        resumen_filtro = {
            'entradas_desglose': entradas_str_parts,
            'salidas_desglose': salidas_str_parts,
            'stock_desglose': stock_desglose,
            'total_entradas_general': total_entradas_str,
            'total_salidas_general': total_salidas_str,
            'stock_actual': total_stock_str
        }

    if q:
        if order == 'asc':
            qs = qs.order_by('producto__nombre_producto', 'fecha_movimiento')
        else:
            qs = qs.order_by('producto__nombre_producto', '-fecha_movimiento')
    else:
        if order == 'asc':
            qs = qs.order_by('fecha_movimiento')
        else:
            qs = qs.order_by('-fecha_movimiento')

    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    context = {
        'page_obj': page_obj, 'q': q, 'order': order,
        'resumen_filtro': resumen_filtro,
        'date_from': date_from,
        'date_to': date_to,
    }
    return render(request, 'movimientos/index.html', context)

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_inventario_crear(request):
    formulario = MovimientosInventarioForm(request.POST or None)
    if formulario.is_valid():
        formulario.save()
        messages.success(request, 'Movimiento registrado y stock actualizado correctamente.')
        return redirect('movimientos.index')
    return render(request, 'movimientos/crear.html', {'formulario': formulario})

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_inventario_editar(request, id_movimiento):
    movimiento = get_object_or_404(MovimientosInventario, id_movimiento=id_movimiento)
    if request.method == 'POST':
        formulario = MovimientosInventarioForm(request.POST, instance=movimiento)
        if formulario.is_valid():
            try:
                formulario.save()
                messages.success(request, 'El movimiento se ha actualizado y el stock ha sido ajustado correctamente.')
                return redirect('movimientos.index')
            except forms.ValidationError as e:
                formulario.add_error(None, e)
    else:
        formulario = MovimientosInventarioForm(instance=movimiento)
    return render(request, 'movimientos/editar.html', {'formulario': formulario, 'movimiento': movimiento})

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
@eliminar_permitido('movimientos.index')
def movimientos_inventario_eliminar(request, id_movimiento):
    movimiento = MovimientosInventario.objects.select_related('producto').get(id_movimiento=id_movimiento)
    if request.method == 'POST':
        try:
            with transaction.atomic():
                revertir_movimiento(movimiento)
                movimiento.delete()
            messages.success(request, 'Movimiento eliminado exitosamente.')
        except forms.ValidationError as e:
            messages.error(request, str(e))
        return redirect('movimientos.index')
    return render(request, 'movimientos/eliminar.html', {'movimiento': movimiento})

@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def movimientos_salida_form(request):
    from ..models import UnidadEmpaqueChoices
    qs = Inventario.objects.all().order_by('nombre_producto')
    unidades_choices = UnidadEmpaqueChoices.choices
    unidades_html = "".join([f'<option value="{v}">{l}</option>' for v, l in unidades_choices])
    hace_6_dias = timezone.now() - timedelta(days=6)
    rotacion_map = {
        item['producto_id']: item['total']
        for item in MovimientosInventario.objects.filter(
            tipo_movimiento='SALIDA',
            fecha_movimiento__gte=hace_6_dias
        ).values('producto_id').annotate(total=Sum('cantidad'))
    }
    productos_json = []
    for p in qs:
        productos_json.append({
            'id': p.id_producto,
            'nombre': str(p.nombre_producto or ""),
            'codigo': str(p.codigo_producto or ""),
            'stock': p.cantidad,
            'rotacion': rotacion_map.get(p.id_producto, 0),
            'unidades_html': unidades_html,
            'id_unidad_default': p.unidad_empaque,
            'cant_por_empaque': p.cantidad_por_empaque,
            'total_empaques': p.total_empaques
        })
    return render(request, 'movimientos/form_salida.html', {
        'productos_json': productos_json,
        'unidades_choices': unidades_choices,
    })

@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def movimientos_salida_confirmar(request):
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        cants_por_empaque = request.POST.getlist('cant_por_empaque[]')
        items_resumen = []
        for i in range(len(producto_ids)):
            cant = int(totales[i])
            if cant > 0:
                producto = Inventario.objects.get(id_producto=producto_ids[i])
                items_resumen.append({
                    'producto': producto,
                    'unidad': unidades_empaque[i],
                    'cant_por_empaque': cants_por_empaque[i] if cants_por_empaque and i < len(cants_por_empaque) else producto.cantidad_por_empaque,
                    'cant_empaques': cants_empaques[i],
                    'total': cant,
                })
        if not items_resumen:
            messages.warning(request, "Debe seleccionar al menos un producto con cantidad mayor a cero.")
            return redirect('movimientos.salida')
        proveedores = Proveedor.objects.all().order_by('razonsocial')
        return render(request, 'movimientos/confirmar_salida.html', {
            'items': items_resumen,
            'proveedores': proveedores
        })
    return redirect('movimientos.index')

@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def movimientos_salida_procesar(request):
    """Carga un pedido de salida en estado PENDIENTE para su posterior revisión y aprobación."""
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        cants_por_empaque = request.POST.getlist('cant_por_empaque[]')
        proveedor_id = request.POST.get('proveedor_id')
        observaciones = request.POST.get('observaciones', '').strip()

        proveedor = Proveedor.objects.filter(id=proveedor_id).first() if proveedor_id else None
        ahora = timezone.now()
        items_a_guardar = []

        try:
            for i in range(len(producto_ids)):
                producto = Inventario.objects.get(id_producto=producto_ids[i])
                cant_salida = int(totales[i])
                if cant_salida > 0:
                    if producto.cantidad < cant_salida:
                        raise forms.ValidationError(
                            f"Stock insuficiente para {producto.nombre_producto}. Disponible: {producto.cantidad}"
                        )
                    factor = (
                        int(cants_por_empaque[i])
                        if cants_por_empaque and i < len(cants_por_empaque) and int(cants_por_empaque[i]) > 0
                        else (producto.cantidad_por_empaque or 1)
                    )
                    items_a_guardar.append({
                        'producto': producto,
                        'cantidad': cant_salida,
                        'unidad_empaque': unidades_empaque[i],
                        'cantidad_empaques': float(cants_empaques[i]) if cants_empaques[i] else 0.0,
                        'cantidad_por_empaque': factor,
                    })

            if not items_a_guardar:
                messages.warning(request, "Debe seleccionar al menos un producto con cantidad mayor a cero.")
                return redirect('movimientos.salida')

            with transaction.atomic():
                codigo = f"SAL-{ahora.strftime('%Y%m%d%H%M%S')}"
                pedido = PedidoSalida.objects.create(
                    codigo_pedido=codigo,
                    solicitante=request.user,
                    proveedor=proveedor,
                    fecha_creacion=ahora,
                    estado='PENDIENTE',
                    observaciones=observaciones,
                )
                for item in items_a_guardar:
                    DetallePedidoSalida.objects.create(
                        pedido=pedido,
                        producto=item['producto'],
                        cantidad=item['cantidad'],
                        unidad_empaque=item['unidad_empaque'],
                        cantidad_empaques=item['cantidad_empaques'],
                        cantidad_por_empaque=item['cantidad_por_empaque'],
                    )

            messages.success(
                request,
                f'Pedido de salida {pedido.codigo_pedido} cargado con {len(items_a_guardar)} producto(s). '
                'Pendiente de chequeo y aprobación por Supervisor, Administrador o Soporte.'
            )
            return redirect('movimientos.pedidos_salida')
        except forms.ValidationError as e:
            messages.error(request, str(e))
            return redirect('movimientos.salida')
        except Exception as e:
            messages.error(request, f'Error al cargar el pedido de salida: {str(e)}')
            return redirect('movimientos.salida')
    return redirect('movimientos.index')


@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def movimientos_pedidos_salida_index(request):
    """Lista los pedidos de salida cargados (pendientes, completados y cancelados)."""
    estado = request.GET.get('estado', '').strip()
    q = request.GET.get('q', '').strip()

    qs = PedidoSalida.objects.select_related('solicitante', 'revisor', 'proveedor').prefetch_related('detalles')
    if estado in ('PENDIENTE', 'COMPLETADO', 'CANCELADO'):
        qs = qs.filter(estado=estado)
    if q:
        qs = qs.filter(
            Q(codigo_pedido__icontains=q) |
            Q(solicitante__username__icontains=q) |
            Q(proveedor__razonsocial__icontains=q)
        )

    paginator = Paginator(qs, 15)
    page_obj = paginator.get_page(request.GET.get('page'))
    pendientes_count = PedidoSalida.objects.filter(estado='PENDIENTE').count()

    return render(request, 'movimientos/pedidos_salida.html', {
        'page_obj': page_obj,
        'estado': estado,
        'q': q,
        'pendientes_count': pendientes_count,
        'puede_aprobar': es_aprobador_salida(request.user),
    })


@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def movimientos_revisar_pedido_salida(request, pedido_id):
    """Permite a supervisor/admin/soporte chequear, corregir y aprobar un pedido de salida."""
    from ..models import UnidadEmpaqueChoices

    pedido = get_object_or_404(
        PedidoSalida.objects.select_related('solicitante', 'revisor', 'proveedor'),
        pk=pedido_id,
    )
    puede_aprobar = es_aprobador_salida(request.user)
    solo_lectura = (pedido.estado != 'PENDIENTE') or (not puede_aprobar)

    if request.method == 'POST':
        if not puede_aprobar:
            messages.error(request, "No tiene permisos para aprobar o modificar pedidos de salida.")
            return redirect('movimientos.pedidos_salida')

        accion = request.POST.get('accion', '').strip()
        observaciones = request.POST.get('observaciones', '').strip()
        proveedor_id = request.POST.get('proveedor_id')
        proveedor = Proveedor.objects.filter(id=proveedor_id).first() if proveedor_id else None
        ahora = timezone.now()

        try:
            with transaction.atomic():
                pedido_lock = PedidoSalida.objects.select_for_update().get(pk=pedido.pk)
                if pedido_lock.estado != 'PENDIENTE':
                    messages.warning(request, f"El pedido {pedido_lock.codigo_pedido} ya fue procesado.")
                    return redirect('movimientos.pedidos_salida')

                if accion == 'cancelar':
                    pedido_lock.estado = 'CANCELADO'
                    pedido_lock.revisor = request.user
                    pedido_lock.fecha_revision = ahora
                    pedido_lock.observaciones = observaciones
                    pedido_lock.save()
                    messages.info(request, f"Pedido de salida {pedido_lock.codigo_pedido} cancelado.")
                    return redirect('movimientos.pedidos_salida')

                if accion not in ('aprobar', 'corregir'):
                    messages.error(request, "Acción no válida.")
                    return redirect('movimientos.revisar_pedido_salida', pedido_id=pedido.pk)

                detalle_ids = request.POST.getlist('detalle_id[]')
                cantidades = request.POST.getlist('cantidad[]')
                unidades_empaque = request.POST.getlist('unidad_empaque[]')
                cants_por_empaque = request.POST.getlist('cant_por_empaque[]')

                nuevo_prod_ids = request.POST.getlist('nuevo_producto_id[]')
                nuevo_cantidades = request.POST.getlist('nuevo_cantidad[]')
                nuevo_unidades = request.POST.getlist('nuevo_unidad_empaque[]')
                nuevo_factores = request.POST.getlist('nuevo_cant_por_empaque[]')

                detalles_validos = []

                for i in range(len(detalle_ids)):
                    detalle = DetallePedidoSalida.objects.select_related('producto').get(
                        pk=detalle_ids[i], pedido=pedido_lock
                    )
                    cant_aprobada = int(cantidades[i]) if i < len(cantidades) and cantidades[i] else 0
                    if cant_aprobada <= 0:
                        detalle.delete()
                        continue

                    factor = (
                        int(cants_por_empaque[i])
                        if i < len(cants_por_empaque) and cants_por_empaque[i] and int(cants_por_empaque[i]) > 0
                        else (detalle.cantidad_por_empaque or 1)
                    )
                    unidad = unidades_empaque[i] if i < len(unidades_empaque) else detalle.unidad_empaque
                    cant_empaques = round(cant_aprobada / factor, 2) if factor > 0 else 0.0

                    producto = Inventario.objects.select_for_update().get(pk=detalle.producto_id)
                    if producto.cantidad < cant_aprobada:
                        raise forms.ValidationError(
                            f"Stock insuficiente para {producto.nombre_producto}. Disponible: {producto.cantidad}"
                        )

                    detalle.cantidad = cant_aprobada
                    detalle.unidad_empaque = unidad
                    detalle.cantidad_por_empaque = factor
                    detalle.cantidad_empaques = cant_empaques
                    detalle.save()
                    detalles_validos.append((detalle, producto))

                for i in range(len(nuevo_prod_ids)):
                    cant_nueva = int(nuevo_cantidades[i]) if i < len(nuevo_cantidades) and nuevo_cantidades[i] else 0
                    if cant_nueva <= 0:
                        continue
                    producto = Inventario.objects.select_for_update().get(pk=nuevo_prod_ids[i])
                    if producto.cantidad < cant_nueva:
                        raise forms.ValidationError(
                            f"Stock insuficiente para {producto.nombre_producto}. Disponible: {producto.cantidad}"
                        )
                    factor = (
                        int(nuevo_factores[i])
                        if i < len(nuevo_factores) and nuevo_factores[i] and int(nuevo_factores[i]) > 0
                        else (producto.cantidad_por_empaque or 1)
                    )
                    unidad = nuevo_unidades[i] if i < len(nuevo_unidades) else producto.unidad_empaque
                    cant_empaques = round(cant_nueva / factor, 2) if factor > 0 else 0.0
                    detalle = DetallePedidoSalida.objects.create(
                        pedido=pedido_lock,
                        producto=producto,
                        cantidad=cant_nueva,
                        unidad_empaque=unidad,
                        cantidad_por_empaque=factor,
                        cantidad_empaques=cant_empaques,
                    )
                    detalles_validos.append((detalle, producto))

                if not detalles_validos:
                    raise forms.ValidationError(
                        "El pedido debe tener al menos un producto con cantidad mayor a cero."
                    )

                pedido_lock.proveedor = proveedor
                pedido_lock.observaciones = observaciones

                if accion == 'corregir':
                    pedido_lock.save()
                    messages.success(
                        request,
                        f"Correcciones guardadas en el pedido {pedido_lock.codigo_pedido}. "
                        "El pedido sigue pendiente de aprobación."
                    )
                    return redirect('movimientos.revisar_pedido_salida', pedido_id=pedido.pk)

                salidas_creadas = 0
                primer_movimiento_id = None
                for detalle, producto in detalles_validos:
                    movimiento = MovimientosInventario.objects.create(
                        producto=producto,
                        tipo_movimiento='SALIDA',
                        cantidad=detalle.cantidad,
                        unidad_empaque=detalle.unidad_empaque,
                        cantidad_empaques=detalle.cantidad_empaques,
                        proveedor=proveedor,
                        fecha_movimiento=ahora,
                    )
                    aplicar_movimiento(movimiento)
                    if primer_movimiento_id is None:
                        primer_movimiento_id = movimiento.id_movimiento
                    salidas_creadas += 1

                pedido_lock.estado = 'COMPLETADO'
                pedido_lock.revisor = request.user
                pedido_lock.fecha_revision = ahora
                pedido_lock.save()

            razon_social = proveedor.razonsocial if proveedor else "Sin especificar"
            messages.success(
                request,
                f"Pedido {pedido.codigo_pedido} aprobado: se procesaron {salidas_creadas} salida(s) en inventario."
            )
            request.session['ultimo_pdf_params'] = {
                'mov': primer_movimiento_id,
                'fecha': ahora.strftime('%Y-%m-%d %H:%M:%S.%f'),
                'prov': razon_social,
                'tipo': 'SALIDA',
            }
            return redirect('movimientos.historial_salidas')
        except forms.ValidationError as e:
            messages.error(request, str(e))
            return redirect('movimientos.revisar_pedido_salida', pedido_id=pedido.pk)
        except Exception as e:
            messages.error(request, f"Error al procesar el pedido de salida: {str(e)}")
            return redirect('movimientos.revisar_pedido_salida', pedido_id=pedido.pk)

    detalles = pedido.detalles.select_related('producto').all()
    proveedores = Proveedor.objects.all().order_by('razonsocial')
    productos_json = []
    if not solo_lectura:
        productos_json = [
            {
                'id': p.id_producto,
                'nombre': str(p.nombre_producto or ''),
                'codigo': str(p.codigo_producto or ''),
                'stock': p.cantidad,
                'id_unidad_default': p.unidad_empaque,
                'cant_por_empaque': p.cantidad_por_empaque or 1,
            }
            for p in Inventario.objects.all().order_by('nombre_producto')
        ]
    return render(request, 'movimientos/revisar_pedido_salida.html', {
        'pedido': pedido,
        'detalles': detalles,
        'proveedores': proveedores,
        'unidades_choices': UnidadEmpaqueChoices.choices,
        'solo_lectura': solo_lectura,
        'puede_aprobar': puede_aprobar,
        'productos_json': productos_json,
    })

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_traslado_vencido_form(request):
    """
    Formulario de Traslado a Vencidos.
    Permite seleccionar productos con stock disponible en inventario principal para trasladar a vencidos.
    """
    from ..models import UnidadEmpaqueChoices
    qs = Inventario.objects.all().order_by('nombre_producto')
    unidades_choices = UnidadEmpaqueChoices.choices
    
    productos_json = []
    for p in qs:
        productos_json.append({
            'id': p.id_producto,
            'nombre': str(p.nombre_producto or ""),
            'codigo': str(p.codigo_producto or ""),
            'stock': p.cantidad,
            'id_unidad_default': p.unidad_empaque,
            'cant_por_empaque': p.cantidad_por_empaque or 1,
            'total_empaques': round(p.total_empaques, 2),
        })
    return render(request, 'movimientos/form_traslado_vencido.html', {
        'productos_json': productos_json,
        'unidades_choices': unidades_choices,
    })

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_traslado_vencido_confirmar(request):
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        cants_por_empaque = request.POST.getlist('cant_por_empaque[]')
        items_resumen = []
        for i in range(len(producto_ids)):
            cant = int(totales[i])
            if cant > 0:
                producto = Inventario.objects.get(id_producto=producto_ids[i])
                items_resumen.append({
                    'producto': producto,
                    'unidad': unidades_empaque[i],
                    'cant_por_empaque': cants_por_empaque[i] if cants_por_empaque and i < len(cants_por_empaque) else producto.cantidad_por_empaque,
                    'cant_empaques': cants_empaques[i],
                    'total': cant,
                })
        if not items_resumen:
            messages.warning(request, "Debe seleccionar al menos un producto con cantidad mayor a cero.")
            return redirect('movimientos.traslado_vencido')
        return render(request, 'movimientos/confirmar_traslado_vencido.html', {
            'items': items_resumen,
        })
    return redirect('movimientos.index')

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_traslado_vencido_procesar(request):
    """
    Procesa el traslado a vencidos.
    """
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        
        ahora = timezone.now()
        traslados_creados = 0
        primer_movimiento_id = None
        try:
            with transaction.atomic():
                for i in range(len(producto_ids)):
                    producto = Inventario.objects.get(id_producto=producto_ids[i])
                    cant_traslado = int(totales[i])
                    if cant_traslado > 0:
                        if producto.cantidad < cant_traslado:
                            raise forms.ValidationError(f"Stock insuficiente para {producto.nombre_producto}. Disponible: {producto.cantidad}")
                        
                        movimiento = MovimientosInventario.objects.create(
                            producto=producto,
                            tipo_movimiento='TRASLADO_VENCIDO',
                            cantidad=cant_traslado,
                            unidad_empaque=unidades_empaque[i],
                            cantidad_empaques=float(cants_empaques[i]) if cants_empaques[i] else 0.0,
                            fecha_movimiento=ahora
                        )
                        if primer_movimiento_id is None:
                            primer_movimiento_id = movimiento.id_movimiento
                        producto.cantidad -= cant_traslado
                        producto.cantidad_vencido += cant_traslado
                        producto.save(update_fields=['cantidad', 'cantidad_vencido'])

                        traslados_creados += 1
            messages.success(request, f'Se trasladaron exitosamente {traslados_creados} productos al deposito de vencidos.')
            request.session['ultimo_vencido_pdf_mov'] = primer_movimiento_id
            request.session['ultimo_vencido_pdf_tipo'] = 'TRASLADO_VENCIDO'
            return redirect('inventario.deposito_vencido')
        except forms.ValidationError as e:
            messages.error(request, str(e))
            return redirect('movimientos.traslado_vencido')
        except Exception as e:
            messages.error(request, f'Error al procesar el traslado: {str(e)}')
            return redirect('movimientos.traslado_vencido')
    return redirect('movimientos.index')


DEPOSITOS_VALIDOS = dict(MovimientosInventario.DEPOSITO_CHOICES)


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_traslado_form(request):
    """Formulario de traslado de productos entre depósitos (Principal, Sucursal, Vencidos)."""
    from ..models import UnidadEmpaqueChoices
    qs = Inventario.objects.all().order_by('nombre_producto')
    unidades_choices = UnidadEmpaqueChoices.choices

    productos_json = [
        {
            'id': p.id_producto,
            'nombre': str(p.nombre_producto or ''),
            'codigo': str(p.codigo_producto or ''),
            'stocks': {
                'PRINCIPAL': p.cantidad,
                'SUCURSAL': p.cantidad_sucursal,
                'VENCIDOS': p.cantidad_vencido,
            },
            'id_unidad_default': p.unidad_empaque,
            'cant_por_empaque': p.cantidad_por_empaque or 1,
        }
        for p in qs
    ]
    return render(request, 'movimientos/form_traslado.html', {
        'productos_json': productos_json,
        'unidades_choices': unidades_choices,
        'depositos_choices': MovimientosInventario.DEPOSITO_CHOICES,
    })


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_traslado_confirmar(request):
    if request.method != 'POST':
        return redirect('movimientos.index')

    deposito_origen = request.POST.get('deposito_origen', '').strip()
    deposito_destino = request.POST.get('deposito_destino', '').strip()

    if deposito_origen not in DEPOSITOS_VALIDOS or deposito_destino not in DEPOSITOS_VALIDOS:
        messages.error(request, "Debe seleccionar depósitos de origen y destino válidos.")
        return redirect('movimientos.traslado')
    if deposito_origen == deposito_destino:
        messages.error(request, "El depósito de origen y el de destino no pueden ser el mismo.")
        return redirect('movimientos.traslado')

    producto_ids = request.POST.getlist('producto_id[]')
    unidades_empaque = request.POST.getlist('unidad_empaque[]')
    cants_empaques = request.POST.getlist('cant_empaques[]')
    totales = request.POST.getlist('total_unidades[]')
    cants_por_empaque = request.POST.getlist('cant_por_empaque[]')

    items_resumen = []
    for i in range(len(producto_ids)):
        cant = int(totales[i])
        if cant > 0:
            producto = Inventario.objects.get(id_producto=producto_ids[i])
            items_resumen.append({
                'producto': producto,
                'unidad': unidades_empaque[i],
                'cant_por_empaque': cants_por_empaque[i] if cants_por_empaque and i < len(cants_por_empaque) else producto.cantidad_por_empaque,
                'cant_empaques': cants_empaques[i],
                'total': cant,
            })

    if not items_resumen:
        messages.warning(request, "Debe seleccionar al menos un producto con cantidad mayor a cero.")
        return redirect('movimientos.traslado')

    return render(request, 'movimientos/confirmar_traslado.html', {
        'items': items_resumen,
        'deposito_origen': deposito_origen,
        'deposito_destino': deposito_destino,
        'deposito_origen_label': DEPOSITOS_VALIDOS[deposito_origen],
        'deposito_destino_label': DEPOSITOS_VALIDOS[deposito_destino],
    })


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_traslado_procesar(request):
    """Procesa el traslado de productos entre depósitos."""
    if request.method != 'POST':
        return redirect('movimientos.index')

    deposito_origen = request.POST.get('deposito_origen', '').strip()
    deposito_destino = request.POST.get('deposito_destino', '').strip()
    producto_ids = request.POST.getlist('producto_id[]')
    unidades_empaque = request.POST.getlist('unidad_empaque[]')
    cants_empaques = request.POST.getlist('cant_empaques[]')
    totales = request.POST.getlist('total_unidades[]')

    ahora = timezone.now()
    traslados_creados = 0
    try:
        with transaction.atomic():
            for i in range(len(producto_ids)):
                cant_traslado = int(totales[i])
                if cant_traslado <= 0:
                    continue
                producto = Inventario.objects.select_for_update().get(id_producto=producto_ids[i])
                movimiento = MovimientosInventario.objects.create(
                    producto=producto,
                    tipo_movimiento='TRASLADO',
                    deposito_origen=deposito_origen,
                    deposito_destino=deposito_destino,
                    cantidad=cant_traslado,
                    unidad_empaque=unidades_empaque[i],
                    cantidad_empaques=float(cants_empaques[i]) if cants_empaques[i] else 0.0,
                    fecha_movimiento=ahora,
                )
                aplicar_movimiento(movimiento)
                traslados_creados += 1

        messages.success(
            request,
            f'Se trasladaron exitosamente {traslados_creados} productos de '
            f'{DEPOSITOS_VALIDOS.get(deposito_origen, deposito_origen)} a '
            f'{DEPOSITOS_VALIDOS.get(deposito_destino, deposito_destino)}.'
        )
        return redirect('movimientos.index')
    except Exception as e:
        messages.error(request, f'Error al procesar el traslado: {str(e)}')
        return redirect('movimientos.traslado')

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_carga_vencido_form(request):
    from ..models import UnidadEmpaqueChoices
    qs = Inventario.objects.all().order_by('nombre_producto')
    unidades_choices = UnidadEmpaqueChoices.choices
    unidades_html = "".join([f'<option value="{v}">{l}</option>' for v, l in unidades_choices])
    
    productos_json = []
    for p in qs:
        productos_json.append({
            'id': p.id_producto,
            'nombre': str(p.nombre_producto or ""),
            'codigo': str(p.codigo_producto or ""),
            'stock_vencido': p.cantidad_vencido,
            'unidades_html': unidades_html,
            'id_unidad_default': p.unidad_empaque,
            'cant_por_empaque': p.cantidad_por_empaque,
        })
    return render(request, 'movimientos/form_carga_vencido.html', {
        'productos_json': productos_json,
        'unidades_choices': unidades_choices,
    })

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_carga_vencido_confirmar(request):
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        cants_por_empaque = request.POST.getlist('cant_por_empaque[]')
        items_resumen = []
        for i in range(len(producto_ids)):
            cant = int(totales[i])
            if cant > 0:
                producto = Inventario.objects.get(id_producto=producto_ids[i])
                items_resumen.append({
                    'producto': producto,
                    'unidad': unidades_empaque[i],
                    'cant_por_empaque': cants_por_empaque[i] if cants_por_empaque and i < len(cants_por_empaque) else producto.cantidad_por_empaque,
                    'cant_empaques': cants_empaques[i],
                    'total': cant,
                })
        if not items_resumen:
            messages.warning(request, "Debe seleccionar al menos un producto con cantidad mayor a cero.")
            return redirect('movimientos.carga_vencido')
        return render(request, 'movimientos/confirmar_carga_vencido.html', {
            'items': items_resumen,
        })
    return redirect('movimientos.index')

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_carga_vencido_procesar(request):
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        
        # Intentar obtener o crear el proveedor ficticio
        proveedor_ficticio, _ = Proveedor.objects.get_or_create(
            rif='J-00000000-0',
            defaults={
                'razonsocial': 'PISO DE VENTA (CARGA DIRECTA)',
                'direccion': 'N/A',
                'telefono': '0000'
            }
        )

        ahora = timezone.now()
        cargas_creadas = 0
        primer_movimiento_id = None
        try:
            with transaction.atomic():
                for i in range(len(producto_ids)):
                    producto = Inventario.objects.get(id_producto=producto_ids[i])
                    cant_carga = int(totales[i])
                    if cant_carga > 0:
                        movimiento = MovimientosInventario.objects.create(
                            producto=producto,
                            tipo_movimiento='CARGA_VENCIDO',
                            cantidad=cant_carga,
                            unidad_empaque=unidades_empaque[i],
                            cantidad_empaques=float(cants_empaques[i]) if cants_empaques[i] else 0.0,
                            fecha_movimiento=ahora,
                            proveedor=proveedor_ficticio
                        )
                        if primer_movimiento_id is None:
                            primer_movimiento_id = movimiento.id_movimiento
                        # SOLO suma al vencido, NO descuenta del principal
                        producto.cantidad_vencido += cant_carga
                        producto.save()
                        cargas_creadas += 1
            messages.success(request, f'Se cargaron exitosamente {cargas_creadas} productos directamente al deposito de vencidos.')
            request.session['ultimo_vencido_pdf_mov'] = primer_movimiento_id
            request.session['ultimo_vencido_pdf_tipo'] = 'CARGA_VENCIDO'
            return redirect('inventario.deposito_vencido')
        except Exception as e:
            messages.error(request, f'Error al procesar la carga: {str(e)}')
            return redirect('movimientos.carga_vencido')
    return redirect('movimientos.index')

@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def movimientos_entrada_form(request):
    from ..models import UnidadEmpaqueChoices
    unidades_choices = UnidadEmpaqueChoices.choices
    unidades_html = "".join([f'<option value="{v}">{l}</option>' for v, l in unidades_choices])
    hace_6_dias = timezone.now() - timedelta(days=6)
    rotacion_map = {
        item['producto_id']: item['total']
        for item in MovimientosInventario.objects.filter(
            tipo_movimiento='SALIDA',
            fecha_movimiento__gte=hace_6_dias
        ).values('producto_id').annotate(total=Sum('cantidad'))
    }
    qs = Inventario.objects.all().order_by('nombre_producto')
    productos_json = []
    for p in qs:
        productos_json.append({
            'id': p.id_producto,
            'nombre': str(p.nombre_producto or ""),
            'codigo': str(p.codigo_producto or ""),
            'stock': p.cantidad,
            'rotacion': rotacion_map.get(p.id_producto, 0),
            'unidades_html': unidades_html,
            'id_unidad_default': p.unidad_empaque,
            'cant_por_empaque': p.cantidad_por_empaque,
            'total_empaques': p.total_empaques
        })
    proveedores = Proveedor.objects.all().order_by('razonsocial')
    return render(request, 'movimientos/form_entrada.html', {
        'productos_json': productos_json,
        'unidades_choices': unidades_choices,
        'proveedores': proveedores,
    })

@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def movimientos_entrada_confirmar(request):
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        cants_por_empaque = request.POST.getlist('cant_por_empaque[]')
        proveedor_id = request.POST.get('proveedor_id')
        items_resumen = []
        for i in range(len(producto_ids)):
            cant = int(totales[i])
            if cant > 0:
                producto = Inventario.objects.get(id_producto=producto_ids[i])
                items_resumen.append({
                    'producto': producto,
                    'unidad': unidades_empaque[i],
                    'cant_por_empaque': cants_por_empaque[i] if cants_por_empaque and i < len(cants_por_empaque) else producto.cantidad_por_empaque,
                    'cant_empaques': cants_empaques[i],
                    'total': cant,
                })
        if not items_resumen:
            messages.warning(request, "Debe seleccionar al menos un producto con cantidad mayor a cero.")
            return redirect('movimientos.entrada')
        pedido_id_vincular = request.POST.get('pedido_id_vincular')
        proveedor = None
        if proveedor_id:
            proveedor = get_object_or_404(Proveedor, id=proveedor_id)
        return render(request, 'movimientos/confirmar_entrada.html', {
            'items': items_resumen,
            'proveedor': proveedor,
            'pedido_id_vincular': pedido_id_vincular
        })
    return redirect('movimientos.index')

@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def movimientos_entrada_procesar(request):
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        proveedor_id = request.POST.get('proveedor_id')
        if not proveedor_id:
            messages.error(request, 'Debe seleccionar un proveedor para el ingreso.')
            return redirect('movimientos.entrada')
        proveedor = Proveedor.objects.get(id=proveedor_id)
        ahora = timezone.now()
        entradas_creadas = 0
        primer_movimiento_id = None
        try:
            with transaction.atomic():
                for i in range(len(producto_ids)):
                    producto = Inventario.objects.get(id_producto=producto_ids[i])
                    cant_entrada = int(totales[i])
                    if cant_entrada > 0:
                        movimiento = MovimientosInventario.objects.create(
                            producto=producto,
                            tipo_movimiento='ENTRADA',
                            cantidad=cant_entrada,
                            unidad_empaque=unidades_empaque[i],
                            cantidad_empaques=float(cants_empaques[i]) if cants_empaques[i] else 0.0,
                            proveedor=proveedor,
                            fecha_movimiento=ahora
                        )
                        if primer_movimiento_id is None:
                            primer_movimiento_id = movimiento.id_movimiento
                        producto.cantidad += cant_entrada
                        producto.proveedores.add(proveedor)
                        producto.save()
                        entradas_creadas += 1
            messages.success(request, f'Se registraron exitosamente {entradas_creadas} ingresos de stock de {proveedor.razonsocial}.')
            request.session['ultimo_pdf_params'] = {
                'mov': primer_movimiento_id,
                'fecha': ahora.strftime('%Y-%m-%d %H:%M:%S.%f'),
                'prov': proveedor.razonsocial,
                'tipo': 'ENTRADA'
            }
            pedido_id_input = request.POST.get('pedido_id_vincular')
            if pedido_id_input:
                try:
                    pedido_real = PedidoCompra.objects.get(id_pedido=pedido_id_input)
                    pedido_real.estado = 'COMPLETADO'
                    pedido_real.save()
                    messages.info(request, f"El pedido {pedido_real.codigo_pedido} ha sido marcado como COMPLETADO.")
                except PedidoCompra.DoesNotExist:
                    pass
            return redirect('movimientos.historial_entradas')
        except Exception as e:
            messages.error(request, f'Error al procesar las entradas: {str(e)}')
            return redirect('movimientos.entrada')
    return redirect('movimientos.index')

@login_required
def movimientos_historial_vencidos_producto(request, producto_id):
    from django.core.paginator import Paginator
    from django.shortcuts import get_object_or_404
    producto = get_object_or_404(Inventario, id_producto=producto_id)
    movimientos_list = MovimientosInventario.objects.filter(
        producto=producto,
        tipo_movimiento__in=['TRASLADO_VENCIDO', 'CARGA_VENCIDO']
    ).order_by('-fecha_movimiento')
    
    paginator = Paginator(movimientos_list, 15)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    
    return render(request, 'movimientos/historial_vencidos_producto.html', {
        'producto': producto,
        'page_obj': page_obj,
    })

@login_required
@user_passes_test(es_inventario_acceso, login_url='index')
def movimientos_historial_salidas(request):
    return _historial_agrupado(request, 'SALIDA', 'Historial de Salidas')

@login_required
@user_passes_test(es_inventario_acceso, login_url='index')
def movimientos_historial_entradas(request):
    return _historial_agrupado(request, 'ENTRADA', 'Historial de Entradas')

@login_required
@user_passes_test(es_inventario_acceso, login_url='index')
def movimientos_historial_vencidos(request):
    """Historial de traslados, cargas directas y salidas del depósito de vencidos."""
    q = request.GET.get('q', '').strip()
    tipo_filtro = request.GET.get('tipo', '').strip()  # '' | 'TRASLADO_VENCIDO' | 'CARGA_VENCIDO' | 'SALIDA_VENCIDO'

    tipos_validos = ['TRASLADO_VENCIDO', 'CARGA_VENCIDO', 'SALIDA_VENCIDO']
    if tipo_filtro in tipos_validos:
        qs = MovimientosInventario.objects.filter(tipo_movimiento=tipo_filtro).select_related('producto', 'proveedor')
    else:
        qs = MovimientosInventario.objects.filter(tipo_movimiento__in=tipos_validos).select_related('producto', 'proveedor')

    if q:
        qs = qs.filter(Q(producto__nombre_producto__icontains=q) | Q(producto__codigo_producto__icontains=q))

    grupos = qs.values('fecha_movimiento', 'tipo_movimiento', 'proveedor_id').annotate(
        total_items=Count('id_movimiento'),
        total_unidades=Sum('cantidad'),
    ).order_by('-fecha_movimiento')

    paginator = Paginator(grupos, 10)
    page_number = request.GET.get('page')
    grupos_page = paginator.get_page(page_number)

    historial_final = []
    for grupo in grupos_page:
        movs = qs.filter(
            fecha_movimiento=grupo['fecha_movimiento'],
            tipo_movimiento=grupo['tipo_movimiento'],
            proveedor_id=grupo['proveedor_id'],
        ).order_by('id_movimiento')

        if movs.exists():
            primero = movs.first()
            historial_final.append({
                'info': {
                    'id': primero.id_movimiento,
                    'fecha_movimiento': primero.fecha_movimiento,
                    'tipo_movimiento': grupo['tipo_movimiento'],
                    'total_items': grupo['total_items'],
                    'total_unidades': grupo['total_unidades'],
                    'proveedor_nombre': primero.proveedor.razonsocial if primero.proveedor else None,
                },
                'detalles': movs
            })

    return render(request, 'movimientos/historial_vencidos.html', {
        'page_obj': grupos_page,
        'historial_list': historial_final,
        'tipo_filtro': tipo_filtro,
        'q': q,
        'titulo': 'Historial de Vencidos',
    })

def _historial_agrupado(request, tipo, titulo):
    q = request.GET.get('q', '').strip()
    prov_id = request.GET.get('prov', '').strip()
    
    if isinstance(tipo, list):
        qs = MovimientosInventario.objects.filter(tipo_movimiento__in=tipo).select_related('producto', 'proveedor')
    else:
        qs = MovimientosInventario.objects.filter(tipo_movimiento=tipo).select_related('producto', 'proveedor')
    
    if q:
        qs = qs.filter(Q(producto__nombre_producto__icontains=q) | Q(proveedor__razonsocial__icontains=q))
    
    if prov_id:
        qs = qs.filter(proveedor_id=prov_id)

    grupos = qs.values('fecha_movimiento', 'proveedor_id').annotate(
        total_items=Count('id_movimiento'),
        total_unidades=Sum('cantidad'),
    ).order_by('-fecha_movimiento')
    
    paginator = Paginator(grupos, 10)
    page_number = request.GET.get('page')
    grupos_page = paginator.get_page(page_number)
    
    historial_final = []
    for grupo in grupos_page:
        movs = qs.filter(
            fecha_movimiento=grupo['fecha_movimiento'],
            proveedor_id=grupo['proveedor_id'],
        ).order_by('id_movimiento')
            
        if movs.exists():
            primero = movs.first()
            info_operacion = {
                'id': primero.id_movimiento,
                'fecha_movimiento': primero.fecha_movimiento,
                'proveedor__razonsocial': primero.proveedor.razonsocial if primero.proveedor else "S/P",
                'proveedor__rif': primero.proveedor.rif if primero.proveedor else "-",
                'total_items': grupo['total_items'],
                'total_unidades': grupo['total_unidades']
            }
            historial_final.append({
                'info': info_operacion,
                'detalles': movs
            })

    proveedores_list = Proveedor.objects.all().order_by('razonsocial')
    ultimo_pdf_params = request.session.pop('ultimo_pdf_params', None)
    
    return render(request, 'movimientos/historial_masivo.html', {
        'page_obj': grupos_page,
        'historial_list': historial_final,
        'proveedores_list': proveedores_list,
        'prov_id': prov_id,
        'tipo': tipo,
        'titulo': titulo,
        'q': q,
        'modal_pdf_params': ultimo_pdf_params
    })

@login_required
@user_passes_test(es_inventario_acceso, login_url='index')
def historial_proveedores_notas_index(request):
    base_qs = MovimientosInventario.objects.all()
    q = request.GET.get('q', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    order = request.GET.get('order', 'desc')
    if q:
        base_qs = base_qs.filter(
            Q(producto__nombre_producto__icontains=q) |
            Q(proveedor__razonsocial__icontains=q) |
            Q(tipo_movimiento__icontains=q)
        )
    if date_from:
        try:
            fecha_inicio = datetime.strptime(date_from, '%Y-%m-%d')
            base_qs = base_qs.filter(fecha_movimiento__gte=fecha_inicio)
        except ValueError:
            pass
    if date_to:
        try:
            fecha_fin = datetime.strptime(date_to, '%Y-%m-%d')
            fecha_fin = fecha_fin.replace(hour=23, minute=59, second=59)
            base_qs = base_qs.filter(fecha_movimiento__lte=fecha_fin)
        except ValueError:
            pass
    qs = base_qs.values(
        'proveedor__razonsocial',
        'proveedor__nombre',
        'producto__nombre_producto',
        'tipo_movimiento'
    ).annotate(
        total_unidades=Sum('cantidad'),
        total_empaques=Sum('cantidad_empaques'),
        ultima_fecha=Max('fecha_movimiento')
    )
    if order == 'asc':
        qs = qs.order_by('ultima_fecha')
    else:
        qs = qs.order_by('-ultima_fecha')
    page_size = 10
    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    context = {
        'page_obj': page_obj,
        'q': q,
        'date_from': date_from,
        'date_to': date_to,
        'order': order,
    }
    return render(request, 'HistorialProveedoresNotas/index.html', context)

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def historial_proveedores_notas_crear(request):
    formulario_nota = HistorialProveedoresNotasForm(request.POST or None)
    if formulario_nota.is_valid():
        formulario_nota.save()
        messages.success(request, 'Nota registrada exitosamente.')
        return redirect('HistorialProveedoresNotas.index')
    return render(request, 'HistorialProveedoresNotas/crear.html', {'formulario_nota': formulario_nota})

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def historial_proveedores_notas_editar(request,id_historialproveedor):
    nota = HistorialProveedoresNotas.objects.get(id_historialproveedor=id_historialproveedor)
    formulario_nota = HistorialProveedoresNotasForm(request.POST or None, instance=nota)
    if formulario_nota.is_valid() and request.POST:
        formulario_nota.save()
        messages.success(request, 'Nota actualizada exitosamente.')
        return redirect('HistorialProveedoresNotas.index')
    return render(request, 'HistorialProveedoresNotas/editar.html', {
        'formulario_nota': formulario_nota,
    })

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
@eliminar_permitido('HistorialProveedoresNotas.index')
def historial_proveedores_notas_eliminar(request,id_historialproveedor):
    nota = HistorialProveedoresNotas.objects.get(id_historialproveedor=id_historialproveedor)
    nota.delete()
    messages.success(request, 'Nota eliminada exitosamente.')
    return redirect('HistorialProveedoresNotas.index')

@login_required
@user_passes_test(es_inventario_acceso, login_url='index')
def exportar_movimiento_pdf(request):
    fecha_str = request.GET.get('fecha')
    prov_nombre = request.GET.get('prov')
    tipo = request.GET.get('tipo', 'ENTRADA')
    mov_id = request.GET.get('mov')
    
    try:
        from fpdf import FPDF
        if mov_id:
            base = MovimientosInventario.objects.get(id_movimiento=mov_id)
            tipo = base.tipo_movimiento
            qs = MovimientosInventario.objects.filter(
                fecha_movimiento=base.fecha_movimiento,
                tipo_movimiento=base.tipo_movimiento,
                proveedor_id=base.proveedor_id,
            ).select_related('producto', 'proveedor')
        else:
            filtros = {
                'fecha_movimiento': fecha_str,
                'tipo_movimiento': tipo,
            }
            if prov_nombre:
                filtros['proveedor__razonsocial'] = prov_nombre
            qs = MovimientosInventario.objects.filter(**filtros).select_related('producto', 'proveedor')
        
        if not qs.exists():
            messages.error(request, "No se encontró la operación especificada.")
            return redirect('movimientos.index')
            
        pdf = FPDF()
        pdf.add_page()
        pdf.set_font("Helvetica", "B", 16)
        
        titulo_doc = "COMPROBANTE ENTRADA" if tipo == 'ENTRADA' else "Comprobante de Salida"
        pdf.cell(0, 10, titulo_doc, ln=True, align="C")
        pdf.set_font("Helvetica", "", 10)
        pdf.cell(0, 10, f"Fecha: {timezone.localtime(qs[0].fecha_movimiento).strftime('%d/%m/%Y %H:%M:%S')}", ln=True, align="C")
        pdf.ln(5)
        
        pdf.set_font("Helvetica", "B", 12)
        pdf.cell(0, 10, "Datos del Proveedor / Destinatario:", ln=True)
        pdf.set_font("Helvetica", "", 11)
        proveedor = qs[0].proveedor
        nombre_prov = proveedor.razonsocial if proveedor else "Sin proveedor asignado"
        rif_prov = proveedor.rif if proveedor else "N/A"
        pdf.cell(0, 7, f"Nombre/Razon Social: {nombre_prov}", ln=True)
        pdf.cell(0, 7, f"RIF: {rif_prov}", ln=True)
        pdf.ln(5)
        
        pdf.set_font("Helvetica", "B", 9)
        pdf.set_fill_color(240, 240, 240)
        pdf.cell(90, 10, "Producto", 1, 0, "C", True)
        pdf.cell(25, 10, "Total Unid.", 1, 0, "C", True)
        pdf.cell(25, 10, "Unidad", 1, 0, "C", True)
        pdf.cell(25, 10, "U. x Empaque", 1, 0, "C", True)
        pdf.cell(25, 10, "Cant. Empaque", 1, 1, "C", True)
        
        pdf.set_font("Helvetica", "", 8)
        for item in qs:
            pdf.cell(90, 8, item.producto.nombre_producto[:45], 1, 0, "L")
            pdf.cell(25, 8, str(item.cantidad), 1, 0, "C")
            pdf.cell(25, 8, str(item.unidad_empaque), 1, 0, "C")
            pdf.cell(25, 8, str(item.producto.cantidad_por_empaque), 1, 0, "C")
            pdf.cell(25, 8, str(item.cantidad_empaques), 1, 1, "C")
        
        pdf.ln(10)
        pdf.set_font("Helvetica", "I", 9)
        pdf.cell(0, 10, "Documento generado automaticamente por el sistema de inventario.", ln=True, align="R")
        
        from django.http import HttpResponse
        pdf_out = pdf.output(dest='S')
        if isinstance(pdf_out, str):
            pdf_out = pdf_out.encode('latin-1')
        else:
            pdf_out = bytes(pdf_out)
        response = HttpResponse(pdf_out, content_type='application/pdf')
        filename = f"comprobante_{tipo.lower()}_{qs[0].fecha_movimiento.strftime('%Y%m%d_%H%M%S')}.pdf"
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response
        
    except Exception as e:
        messages.error(request, f"Error al generar el PDF: {str(e)}")
        return redirect('movimientos.index')

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
@eliminar_permitido('movimientos.index')
def movimientos_operacion_eliminar(request):
    if request.method == 'POST':
        mov_id = request.POST.get('mov_id')

        try:
            with transaction.atomic():
                base = MovimientosInventario.objects.get(id_movimiento=mov_id)
                movs = MovimientosInventario.objects.filter(
                    fecha_movimiento=base.fecha_movimiento,
                    tipo_movimiento=base.tipo_movimiento,
                    proveedor_id=base.proveedor_id,
                ).select_related('producto')

                count = 0
                for mov in movs:
                    revertir_movimiento(mov)
                    count += 1
                
                movs.delete()
                
            tipo_txt = 'Entrada' if base.tipo_movimiento == 'ENTRADA' else 'Operación'
            messages.success(request, f'{tipo_txt} eliminada exitosamente ({count} registros revertidos).')
            
        except Exception as e:
            messages.error(request, f'Error al eliminar la operación: {str(e)}')
            
        return redirect(request.META.get('HTTP_REFERER', 'movimientos.index'))
    return redirect('movimientos.index')

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_operacion_editar(request, id_movimiento):
    base = get_object_or_404(MovimientosInventario, id_movimiento=id_movimiento)
    movimientos = MovimientosInventario.objects.filter(
        fecha_movimiento=base.fecha_movimiento,
        tipo_movimiento=base.tipo_movimiento,
        proveedor_id=base.proveedor_id,
    ).select_related('producto', 'proveedor')
    if not movimientos.exists():
        messages.error(request, "Registro no encontrado.")
        return redirect('movimientos.index')

    tipo = base.tipo_movimiento

    perfil = getattr(request.user, 'perfilusuario', None)
    rol_admin = bool(perfil and perfil.rol.lower() == 'admin')

    if request.method == 'POST':
        # El Administrador puede editar cantidades, pero no eliminar filas.
        if rol_admin:
            for mov in movimientos:
                if request.POST.get(f'cantidad_{mov.id_movimiento}') == '0':
                    messages.error(
                        request,
                        'El rol Administrador no puede eliminar movimientos.',
                    )
                    return redirect(
                        'movimientos.operacion_editar',
                        id_movimiento=base.id_movimiento,
                    )

        try:
            with transaction.atomic():
                cambios = 0
                eliminados = 0
                for mov in movimientos:
                    nueva_cantidad = request.POST.get(f'cantidad_{mov.id_movimiento}')
                    nueva_unidad = request.POST.get(f'unidad_{mov.id_movimiento}')
                    nueva_cant_por_empaque = request.POST.get(f'cant_por_empaque_{mov.id_movimiento}')

                    if not (nueva_cantidad and str(nueva_cantidad).isdigit()):
                        continue
                    nueva_cantidad = int(nueva_cantidad)

                    if nueva_cantidad == 0:
                        revertir_movimiento(mov)
                        mov.delete()
                        eliminados += 1
                        continue

                    nueva_cant_empaques = nueva_cantidad
                    if nueva_cant_por_empaque and str(nueva_cant_por_empaque).isdigit() and int(nueva_cant_por_empaque) > 0:
                        nueva_cant_por_empaque_int = int(nueva_cant_por_empaque)
                        nueva_cant_empaques = round(nueva_cantidad / float(nueva_cant_por_empaque_int), 2)

                    if nueva_cantidad == mov.cantidad and nueva_unidad == mov.unidad_empaque and nueva_cant_empaques == mov.cantidad_empaques:
                        continue

                    revertir_movimiento(mov)
                    mov.producto.refresh_from_db()

                    mov.cantidad = nueva_cantidad
                    mov.cantidad_empaques = nueva_cant_empaques
                    mov.unidad_empaque = nueva_unidad
                    mov.save()

                    aplicar_movimiento(mov)
                    cambios += 1
                            
                nuevos_prods_ids = request.POST.getlist('nuevo_producto_id[]')
                nuevas_cantidades = request.POST.getlist('nueva_cantidad_prod[]')
                nuevas_unidades = request.POST.getlist('nueva_unidad_prod[]')
                nuevas_cants_por_empaque = request.POST.getlist('nueva_cant_por_empaque_prod[]')
                nuevos_agregados = 0
                for i in range(len(nuevos_prods_ids)):
                    nuevo_prod_id = nuevos_prods_ids[i]
                    nueva_cant_prod = nuevas_cantidades[i] if i < len(nuevas_cantidades) else ''
                    nueva_unidad_prod = nuevas_unidades[i] if i < len(nuevas_unidades) else ''
                    nueva_cant_por_empaque_prod = nuevas_cants_por_empaque[i] if i < len(nuevas_cants_por_empaque) else ''
                    if nuevo_prod_id and nueva_cant_prod and str(nueva_cant_prod).isdigit():
                        nueva_cant_prod = int(nueva_cant_prod)
                        nueva_cant_empaques_prod = nueva_cant_prod
                        if nueva_cant_por_empaque_prod and str(nueva_cant_por_empaque_prod).isdigit() and int(nueva_cant_por_empaque_prod) > 0:
                            nueva_cant_empaques_prod = round(nueva_cant_prod / float(nueva_cant_por_empaque_prod), 2)
                            
                        if nueva_cant_prod > 0:
                            if tipo == 'ENTRADA':
                                raise Exception("Las entradas deben registrarse desde el flujo de Entrada.")
                            prod_nuevo = Inventario.objects.get(id_producto=nuevo_prod_id)
                            info = movimientos.first()
                            nuevo_mov = MovimientosInventario.objects.create(
                                producto=prod_nuevo,
                                tipo_movimiento=tipo,
                                cantidad=nueva_cant_prod,
                                unidad_empaque=nueva_unidad_prod,
                                cantidad_empaques=nueva_cant_empaques_prod,
                                proveedor=info.proveedor,
                                fecha_movimiento=info.fecha_movimiento
                            )
                            aplicar_movimiento(nuevo_mov)
                            nuevos_agregados += 1
                tipo_txt = "Entrada" if tipo == "ENTRADA" else "Operación"
                msg = f"{tipo_txt} actualizada correctamente. {cambios} modificados."
                if eliminados > 0: msg += f" {eliminados} eliminados."
                if nuevos_agregados > 0: msg += f" {nuevos_agregados} agregados."
                messages.success(request, msg)
                return redirect('movimientos.historial_entradas' if tipo == 'ENTRADA' else 'movimientos.historial_salidas')
        except Exception as e:
            tipo_txt = "la entrada" if tipo == "ENTRADA" else "la operación"
            messages.error(request, f"Error al actualizar {tipo_txt}: {str(e)}")

    from ..models import UnidadEmpaqueChoices
    info = movimientos.first()
    # Mostramos todos los productos para que siempre se pueda agregar un extra
    productos_disponibles = Inventario.objects.all().order_by('nombre_producto')
    productos_en_operacion = movimientos.values_list('producto_id', flat=True)
    productos_disponibles = productos_disponibles.exclude(id_producto__in=productos_en_operacion)

    return render(request, 'movimientos/operacion_editar.html', {
        'movimientos': movimientos,
        'operacion_id': base.id_movimiento,
        'tipo': tipo,
        'info': info,
        'unidades_choices': UnidadEmpaqueChoices.choices,
        'productos_disponibles': productos_disponibles
    })


@login_required
@user_passes_test(es_almacenista_o_superior, login_url='index')
def exportar_vencido_pdf(request):
    """Genera PDF para traslado a vencidos o carga directa a vencidos."""
    mov_id = request.GET.get('mov')
    tipo = request.GET.get('tipo', 'TRASLADO_VENCIDO')

    try:
        from fpdf import FPDF
        from django.http import HttpResponse

        if mov_id:
            base = MovimientosInventario.objects.get(id_movimiento=mov_id)
            qs = MovimientosInventario.objects.filter(
                fecha_movimiento=base.fecha_movimiento,
                tipo_movimiento=base.tipo_movimiento,
                proveedor_id=base.proveedor_id,
            ).select_related('producto', 'proveedor').order_by('id_movimiento')
            tipo = base.tipo_movimiento
        else:
            fecha_str = request.GET.get('fecha')
            qs = MovimientosInventario.objects.filter(
                fecha_movimiento=fecha_str,
                tipo_movimiento=tipo,
            ).select_related('producto', 'proveedor').order_by('id_movimiento')

        if not qs.exists():
            messages.error(request, 'No se encontro la operación especificada para generar el PDF.')
            return redirect('inventario.deposito_vencido')

        ahora = timezone.localtime(qs[0].fecha_movimiento)

        if tipo == 'TRASLADO_VENCIDO':
            titulo_doc = 'COMPROBANTE DE TRASLADO A VENCIDOS'
            subtitulo = 'Traslado desde inventario principal al deposito de vencidos'
        elif tipo == 'SALIDA_VENCIDO':
            titulo_doc = 'COMPROBANTE DE SALIDA DE VENCIDOS'
            subtitulo = 'Salida de productos del deposito de vencidos'
        else:
            titulo_doc = 'COMPROBANTE DE CARGA DIRECTA A VENCIDOS'
            subtitulo = 'Carga directa de productos al deposito de vencidos'

        pdf = FPDF()
        pdf.add_page()

        # Encabezado
        pdf.set_font('Helvetica', 'B', 13)
        pdf.cell(0, 10, titulo_doc, ln=True, align='C')
        pdf.set_font('Helvetica', '', 8)
        pdf.cell(0, 5, subtitulo, ln=True, align='C')
        mov_id_param = request.GET.get('mov')
        pdf.cell(0, 5, f'Fecha: {ahora.strftime("%d/%m/%Y %H:%M:%S")}', ln=True, align='C')
        if mov_id_param:
            pdf.cell(0, 5, f'Operación: #{mov_id_param}', ln=True, align='C')
        if qs[0].proveedor:
            pdf.cell(0, 5, f'Proveedor: {qs[0].proveedor.razonsocial} (RIF: {qs[0].proveedor.rif})', ln=True, align='C')
        pdf.ln(6)

        # Separador
        pdf.set_draw_color(200, 200, 200)
        pdf.line(10, pdf.get_y(), 200, pdf.get_y())
        pdf.ln(5)

        # Tabla header
        pdf.set_font('Helvetica', 'B', 7)
        pdf.set_fill_color(50, 50, 50)
        pdf.set_text_color(255, 255, 255)
        pdf.cell(35, 8, 'Codigo', 1, 0, 'C', True)
        pdf.cell(65, 8, 'Producto', 1, 0, 'C', True)
        pdf.cell(25, 8, 'Cant. Unidades', 1, 0, 'C', True)
        pdf.cell(25, 8, 'U. x Empaque', 1, 0, 'C', True)
        pdf.cell(40, 8, 'Total Empaques', 1, 1, 'C', True)

        pdf.set_font('Helvetica', '', 7)
        pdf.set_text_color(0, 0, 0)
        fill = False
        total_unidades = 0
        for mov in qs:
            pdf.set_fill_color(245, 245, 245) if fill else pdf.set_fill_color(255, 255, 255)
            nombre = (mov.producto.nombre_producto or '')[:38]
            codigo = (mov.producto.codigo_producto or '')
            cant_por_emp = mov.producto.cantidad_por_empaque or 1
            empaques = round(mov.cantidad / cant_por_emp, 2)
            pdf.cell(35, 7, str(codigo), 1, 0, 'L', fill)
            pdf.cell(65, 7, nombre, 1, 0, 'L', fill)
            pdf.cell(25, 7, str(mov.cantidad), 1, 0, 'C', fill)
            pdf.cell(25, 7, str(cant_por_emp), 1, 0, 'C', fill)
            pdf.cell(40, 7, str(empaques), 1, 1, 'C', fill)
            total_unidades += mov.cantidad
            fill = not fill

        # Totales
        pdf.ln(4)
        pdf.set_font('Helvetica', 'B', 8)
        pdf.cell(0, 7, f'Total de productos registrados: {qs.count()}', ln=True)
        pdf.cell(0, 7, f'Total de unidades afectadas: {total_unidades}', ln=True)

        pdf.ln(8)
        pdf.set_font('Helvetica', 'I', 7)
        pdf.cell(0, 5, 'Documento generado automaticamente por el sistema de inventario.', ln=True, align='R')

        pdf_out = pdf.output(dest='S')
        if isinstance(pdf_out, str):
            pdf_out = pdf_out.encode('latin-1')
        else:
            pdf_out = bytes(pdf_out)

        response = HttpResponse(pdf_out, content_type='application/pdf')
        if tipo == 'TRASLADO_VENCIDO':
            tipo_str = 'traslado_vencido'
        elif tipo == 'SALIDA_VENCIDO':
            tipo_str = 'salida_vencido'
        else:
            tipo_str = 'carga_vencido'
        filename = f'comprobante_{tipo_str}_{ahora.strftime("%Y%m%d_%H%M%S")}.pdf'
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        return response

    except Exception as e:
        messages.error(request, f'Error al generar el PDF: {str(e)}')
        return redirect('inventario.deposito_vencido')


# ─────────────────────────────────────────────────────────────────────────────
# SALIDA DE VENCIDOS (descuenta del depósito de vencidos)
# ─────────────────────────────────────────────────────────────────────────────

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_salida_vencido_form(request):
    """Formulario para registrar la salida de productos del depósito de vencidos."""
    from ..models import UnidadEmpaqueChoices
    # Solo productos que tienen cantidad vencida > 0
    qs = Inventario.objects.filter(cantidad_vencido__gt=0).order_by('nombre_producto')
    proveedores = Proveedor.objects.all().order_by('razonsocial')
    unidades_choices = UnidadEmpaqueChoices.choices
    unidades_html = "".join([f'<option value="{v}">{l}</option>' for v, l in unidades_choices])

    productos_json = []
    for p in qs:
        productos_json.append({
            'id': p.id_producto,
            'nombre': str(p.nombre_producto or ""),
            'codigo': str(p.codigo_producto or ""),
            'stock_vencido': p.cantidad_vencido,
            'unidades_html': unidades_html,
            'id_unidad_default': p.unidad_empaque,
            'cant_por_empaque': p.cantidad_por_empaque,
        })
    return render(request, 'movimientos/form_salida_vencido.html', {
        'productos_json': productos_json,
        'proveedores': proveedores,
        'unidades_choices': unidades_choices,
    })


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_salida_vencido_confirmar(request):
    """Muestra un resumen antes de confirmar la salida de vencidos."""
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        cants_por_empaque = request.POST.getlist('cant_por_empaque[]')
        proveedor_id = request.POST.get('proveedor_id')

        items_resumen = []
        for i in range(len(producto_ids)):
            cant = int(totales[i])
            if cant > 0:
                producto = Inventario.objects.get(id_producto=producto_ids[i])
                items_resumen.append({
                    'producto': producto,
                    'unidad': unidades_empaque[i],
                    'cant_por_empaque': cants_por_empaque[i] if cants_por_empaque and i < len(cants_por_empaque) else producto.cantidad_por_empaque,
                    'cant_empaques': cants_empaques[i],
                    'total': cant,
                })

        if not items_resumen:
            messages.warning(request, "Debe seleccionar al menos un producto con cantidad mayor a cero.")
            return redirect('movimientos.salida_vencido')

        proveedor = None
        if proveedor_id:
            proveedor = get_object_or_404(Proveedor, id=proveedor_id)

        return render(request, 'movimientos/confirmar_salida_vencido.html', {
            'items': items_resumen,
            'proveedor': proveedor,
        })
    return redirect('movimientos.index')


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def movimientos_salida_vencido_procesar(request):
    """Procesa la salida de productos del depósito de vencidos."""
    if request.method == 'POST':
        producto_ids = request.POST.getlist('producto_id[]')
        unidades_empaque = request.POST.getlist('unidad_empaque[]')
        cants_empaques = request.POST.getlist('cant_empaques[]')
        totales = request.POST.getlist('total_unidades[]')
        proveedor_id = request.POST.get('proveedor_id')

        proveedor = None
        if proveedor_id:
            try:
                proveedor = Proveedor.objects.get(id=proveedor_id)
            except Proveedor.DoesNotExist:
                pass

        ahora = timezone.now()
        salidas_creadas = 0
        primer_movimiento_id = None
        try:
            with transaction.atomic():
                for i in range(len(producto_ids)):
                    producto = Inventario.objects.get(id_producto=producto_ids[i])
                    cant_salida = int(totales[i])
                    if cant_salida > 0:
                        if producto.cantidad_vencido < cant_salida:
                            raise forms.ValidationError(
                                f"Stock vencido insuficiente para {producto.nombre_producto}. "
                                f"Disponible en vencido: {producto.cantidad_vencido}"
                            )
                        movimiento = MovimientosInventario.objects.create(
                            producto=producto,
                            tipo_movimiento='SALIDA_VENCIDO',
                            cantidad=cant_salida,
                            unidad_empaque=unidades_empaque[i],
                            cantidad_empaques=float(cants_empaques[i]) if cants_empaques[i] else 0.0,
                            proveedor=proveedor,
                            fecha_movimiento=ahora
                        )
                        if primer_movimiento_id is None:
                            primer_movimiento_id = movimiento.id_movimiento
                        # Solo descuenta del depósito de vencidos
                        producto.cantidad_vencido -= cant_salida
                        producto.save()
                        salidas_creadas += 1

            if proveedor:
                msg = f'Se registraron {salidas_creadas} salidas del depósito de vencidos con descargo a {proveedor.razonsocial}.'
            else:
                msg = f'Se registraron {salidas_creadas} salidas del depósito de vencidos.'

            messages.success(request, msg)
            return redirect('inventario.deposito_vencido')

        except forms.ValidationError as e:
            messages.error(request, str(e))
            return redirect('movimientos.salida_vencido')
        except Exception as e:
            messages.error(request, f'Error al procesar las salidas de vencidos: {str(e)}')
            return redirect('movimientos.salida_vencido')
    return redirect('movimientos.index')


@login_required
@user_passes_test(es_inventario_acceso, login_url='index')
def exportar_movimientos_excel(request):
    """Exporta a Excel los movimientos de inventario (todos, filtrados o una transacción individual)."""
    mov_id = request.GET.get('mov', '').strip()
    q = request.GET.get('q', '').strip()
    date_from = request.GET.get('date_from', '').strip()
    date_to = request.GET.get('date_to', '').strip()
    order = request.GET.get('order', 'desc')
    tipo = request.GET.get('tipo', '').strip()
    prov_id = request.GET.get('prov', '').strip()

    if mov_id:
        base = get_object_or_404(MovimientosInventario, id_movimiento=mov_id)
        qs = MovimientosInventario.objects.filter(
            fecha_movimiento=base.fecha_movimiento,
            tipo_movimiento=base.tipo_movimiento,
            proveedor_id=base.proveedor_id,
        ).select_related('producto', 'proveedor').order_by('id_movimiento')
        sufijo = f"_{base.tipo_movimiento.lower()}_{base.id_movimiento}"
    else:
        qs = MovimientosInventario.objects.select_related('producto', 'proveedor')

        if tipo == 'VENCIDOS':
            qs = qs.filter(tipo_movimiento__in=['TRASLADO_VENCIDO', 'CARGA_VENCIDO', 'SALIDA_VENCIDO'])
        elif tipo:
            qs = qs.filter(tipo_movimiento=tipo)

        if prov_id:
            qs = qs.filter(proveedor_id=prov_id)

        if q:
            qs = qs.filter(
                Q(producto__nombre_producto__icontains=q) |
                Q(producto__codigo_producto__icontains=q) |
                Q(proveedor__razonsocial__icontains=q) |
                Q(proveedor__rif__icontains=q)
            )

        if date_from:
            try:
                qs = qs.filter(fecha_movimiento__gte=datetime.strptime(date_from, '%Y-%m-%d'))
            except ValueError:
                pass
        if date_to:
            try:
                fecha_fin = datetime.strptime(date_to, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
                qs = qs.filter(fecha_movimiento__lte=fecha_fin)
            except ValueError:
                pass

        qs = qs.order_by('fecha_movimiento' if order == 'asc' else '-fecha_movimiento')
        sufijo = f"_{tipo.lower()}" if tipo else ""

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Movimientos"

    headers = [
        "ID",
        "Código Producto",
        "Producto",
        "Tipo de Movimiento",
        "Depósito Origen",
        "Depósito Destino",
        "Unid. x Empaque",
        "Cant. Empaques",
        "Tipo Empaque",
        "Total Unidades",
        "Proveedor",
        "Fecha",
    ]
    ws.append(headers)

    for mov in qs:
        unid_por_emp = mov.producto.cantidad_por_empaque or 1
        if mov.cantidad_empaques and mov.cantidad_empaques > 0:
            unid_por_emp = round(mov.cantidad / mov.cantidad_empaques, 2)

        fecha_local = timezone.localtime(mov.fecha_movimiento) if timezone.is_aware(mov.fecha_movimiento) else mov.fecha_movimiento
        ws.append([
            mov.id_movimiento,
            mov.producto.codigo_producto,
            mov.producto.nombre_producto,
            mov.get_tipo_movimiento_display(),
            mov.get_deposito_origen_display() or "-",
            mov.get_deposito_destino_display() or "-",
            unid_por_emp,
            mov.cantidad_empaques or 0,
            mov.get_unidad_empaque_display() if mov.unidad_empaque else "-",
            mov.cantidad,
            mov.proveedor.razonsocial if mov.proveedor else "Sin especificar",
            fecha_local.strftime('%d/%m/%Y %H:%M:%S'),
        ])

    response = HttpResponse(
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    )
    response['Content-Disposition'] = f'attachment; filename="movimientos_inventario{sufijo}.xlsx"'
    wb.save(response)
    return response
