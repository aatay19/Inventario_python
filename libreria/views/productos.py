import openpyxl
import csv
import io
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required, user_passes_test
from django.db import transaction
from django.db.models import Q, F, Sum
from django.contrib import messages
from django.core.paginator import Paginator
from django.utils import timezone
from django.http import HttpResponse, JsonResponse
from datetime import timedelta, datetime
from fpdf import FPDF
from .auth import eliminar_permitido, es_pleno_acceso
from ..models import Inventario, Proveedor
from ..forms import InventarioForm, ImportarArchivoForm

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_index(request):
    qs = Inventario.objects.all()
    q = request.GET.get('q', '').strip()
    categoria = request.GET.get('categoria', '').strip()
    proveedor_id = request.GET.get('proveedor_id', '').strip()
    order = request.GET.get('order', 'name_asc')
    low = request.GET.get('low', '').strip()
    page_size = 10

    if q:
        qs = qs.filter(
            Q(nombre_producto__icontains=q) |
            Q(codigo_producto__icontains=q)
        )

    if categoria:
        qs = qs.filter(categoria=categoria)
        
    if proveedor_id:
        qs = qs.filter(proveedores__id=proveedor_id)

    if low and low.lower() in ('1', 'true', 'on'):
        qs = qs.filter(cantidad__lte=F('stock_minimo'))

    hace_6_dias = timezone.now() - timedelta(days=6)
    qs = qs.annotate(
        rotacion_6d=Sum(
            'movimientosinventario__cantidad',
            filter=Q(movimientosinventario__tipo_movimiento='SALIDA') & 
                   Q(movimientosinventario__fecha_movimiento__gte=hace_6_dias)
        ),
        total_entradas_hist=Sum(
            'movimientosinventario__cantidad',
            filter=Q(movimientosinventario__tipo_movimiento='ENTRADA')
        ),
        total_salidas_hist=Sum(
            'movimientosinventario__cantidad',
            filter=Q(movimientosinventario__tipo_movimiento='SALIDA')
        )
    )

    if order == 'name_desc':
        qs = qs.order_by('-nombre_producto')
    elif order == 'cantidad_desc':
        qs = qs.order_by('-cantidad')
    elif order == 'cantidad_asc':
        qs = qs.order_by('cantidad')
    elif order == 'rotacion_desc':
        qs = qs.order_by('-rotacion_6d', '-nombre_producto')
    elif order == 'rotacion_asc':
        qs = qs.order_by('rotacion_6d', 'nombre_producto')
    elif order == 'entradas_desc':
        qs = qs.order_by('-total_entradas_hist', '-nombre_producto')
    elif order == 'entradas_asc':
        qs = qs.order_by('total_entradas_hist', 'nombre_producto')
    elif order == 'salidas_desc':
        qs = qs.order_by('-total_salidas_hist', '-nombre_producto')
    elif order == 'salidas_asc':
        qs = qs.order_by('total_salidas_hist', 'nombre_producto')
    else:
        qs = qs.order_by('nombre_producto')

    low_stock_count = qs.filter(cantidad__lte=F('stock_minimo')).count()
    paginator = Paginator(qs, page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)

    proveedor_obj = None
    if proveedor_id:
        proveedor_obj = Proveedor.objects.filter(id=proveedor_id).first()

    context = {
        'page_obj': page_obj,
        'q': q,
        'categoria': categoria,
        'order': order,
        'low_stock_count': low_stock_count,
        'low': low,
        'proveedor_id': proveedor_id,
        'proveedor_obj': proveedor_obj,
    }
    return render(request, 'inventario/index.html', context)

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_crear(request):
    formulario_inventario = InventarioForm(request.POST or None)
    if formulario_inventario.is_valid():
        formulario_inventario.save()
        messages.success(request, 'Producto registrado exitosamente.')
        return redirect('/inventario')
    return render(request, 'inventario/crear.html',{'formulario_inventario': formulario_inventario})

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_editar(request, id_producto):
    producto = Inventario.objects.get(id_producto=id_producto)
    formulario_inventario = InventarioForm(request.POST or None, instance=producto)
    if formulario_inventario.is_valid() and request.POST:
        formulario_inventario.save()
        messages.success(request, 'Producto actualizado exitosamente.')
        return redirect('/inventario')
    return render(request, 'inventario/editar.html',{'formulario_inventario': formulario_inventario})

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_ver(request, id_producto):
    producto = get_object_or_404(Inventario, id_producto=id_producto)
    formulario_inventario = InventarioForm(instance=producto)
    for field in formulario_inventario.fields.values():
        field.disabled = True
    return render(request, 'inventario/ver.html', {'formulario_inventario': formulario_inventario, 'solo_lectura': True})


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
@eliminar_permitido('inventario.index')
def inventario_eliminar(request, id_producto):
    producto = Inventario.objects.get(id_producto=id_producto)
    producto.delete()
    messages.success(request, 'Producto eliminado exitosamente.')
    return redirect('/inventario')

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_importar(request):
    if request.method == 'POST':
        form = ImportarArchivoForm(request.POST, request.FILES)
        if form.is_valid():
            archivo = request.FILES['archivo']
            nombre_archivo = archivo.name.lower()
            registros_creados = 0
            errores = []

            try:
                datos = []
                if nombre_archivo.endswith('.xlsx'):
                    wb = openpyxl.load_workbook(archivo)
                    ws = wb.active
                    for row in ws.iter_rows(min_row=2, values_only=True):
                        if row[0]:
                            datos.append(row)
                elif nombre_archivo.endswith('.csv') or nombre_archivo.endswith('.txt'):
                    archivo_data = archivo.read().decode('utf-8')
                    io_string = io.StringIO(archivo_data)
                    reader = csv.reader(io_string, delimiter=',')
                    next(reader, None)
                    for row in reader:
                        if row:
                            datos.append(row)

                for i, fila in enumerate(datos):
                    try:
                        cat_input = str(fila[3]).upper().strip() if len(fila) > 3 else 'OTRO'
                        categoria_valida = 'OTRO'
                        for choice in Inventario._meta.get_field('categoria').choices:
                            if choice[0] == cat_input or choice[1].upper() == cat_input:
                                categoria_valida = choice[0]
                                break
                        
                        obj, created = Inventario.objects.update_or_create(
                            codigo_producto=fila[0],
                            defaults={
                                'nombre_producto': fila[1] if len(fila) > 1 else 'Sin Nombre',
                                'descripcion': fila[2] if len(fila) > 2 else '',
                                'categoria': categoria_valida,
                                'cantidad': int(fila[4]) if len(fila) > 4 and fila[4] else 0,
                                'costo_actual': float(fila[5]) if len(fila) > 5 and fila[5] else 0.0,
                                'stock_minimo': int(fila[6]) if len(fila) > 6 and fila[6] else 5,
                                'stock_maximo': int(fila[7]) if len(fila) > 7 and fila[7] else 100,
                                'unidad_empaque': 'UNIDAD',
                                'cantidad_por_empaque': 1
                            }
                        )

                        if len(fila) > 8 and fila[8]:
                            valor_proveedor = str(fila[8]).strip()
                            proveedor = Proveedor.objects.filter(
                                Q(nombre__icontains=valor_proveedor) | Q(rif__icontains=valor_proveedor)
                            ).first()
                            if proveedor:
                                obj.proveedores.add(proveedor)
                        registros_creados += 1
                    except Exception as e:
                        errores.append(f"Fila {i+2} ({fila[0] if fila else '?'}): {str(e)}")

                messages.success(request, f'Se importaron {registros_creados} productos.')
                if errores:
                    messages.warning(request, f'Errores: {len(errores)}. {errores[0]}')
                return redirect('inventario.index')
            except Exception as e:
                messages.error(request, f'Error general: {str(e)}')
    else:
        form = ImportarArchivoForm()
    return render(request, 'inventario/importar.html', {'form': form})

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def exportar_inventario_excel(request):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Inventario"
    headers = ["Código", "Producto", "Categoría", "Cantidad", "Unidad Empaque"]
    ws.append(headers)
    productos = Inventario.objects.all()
    for p in productos:
        ws.append([
            p.codigo_producto,
            p.nombre_producto,
            p.get_categoria_display(),
            p.cantidad,
            p.get_unidad_empaque_display()
        ])
    response = HttpResponse(content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')
    response['Content-Disposition'] = 'attachment; filename="inventario_reporte.xlsx"'
    wb.save(response)
    return response

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def exportar_inventario_pdf(request):
    productos = Inventario.objects.all().order_by('nombre_producto')
    total_items = productos.count()
    fecha_emision = timezone.now().strftime('%d/%m/%Y %H:%M')
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Helvetica", "B", 16)
    pdf.cell(0, 10, "Reporte de Inventario General", ln=True, align="C")
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 10, f"Fecha de Emision: {fecha_emision}", ln=True, align="C")
    pdf.ln(5)
    pdf.set_font("Helvetica", "B", 11)
    pdf.cell(0, 10, f"Resumen General:", ln=True)
    pdf.set_font("Helvetica", "", 10)
    pdf.cell(0, 7, f"Total de Productos: {total_items}", ln=True)
    pdf.ln(5)
    pdf.set_font("Helvetica", "B", 9)
    pdf.set_fill_color(240, 240, 240)
    pdf.cell(30, 10, "Codigo", 1, 0, "C", True)
    pdf.cell(90, 10, "Producto", 1, 0, "C", True)
    pdf.cell(40, 10, "Categoria", 1, 0, "C", True)
    pdf.cell(30, 10, "Stock", 1, 1, "C", True)
    pdf.set_font("Helvetica", "", 8)
    for p in productos:
        nombre = p.nombre_producto[:45]
        categoria = p.get_categoria_display()[:20]
        pdf.cell(30, 8, str(p.codigo_producto), 1, 0, "L")
        pdf.cell(90, 8, nombre, 1, 0, "L")
        pdf.cell(40, 8, categoria, 1, 0, "L")
        pdf.cell(30, 8, str(p.cantidad), 1, 1, "C")
    pdf_out = pdf.output(dest='S')
    if isinstance(pdf_out, str):
        pdf_out = pdf_out.encode('latin-1')
    else:
        pdf_out = bytes(pdf_out)
    response = HttpResponse(pdf_out, content_type='application/pdf')
    response['Content-Disposition'] = 'attachment; filename="inventario_reporte.pdf"'
    return response
@login_required
def buscar_productos_ajax(request):
    from django.http import JsonResponse
    q = request.GET.get('q', '').strip()
    if q:
        qs = Inventario.objects.filter(
            Q(nombre_producto__icontains=q) | Q(codigo_producto__icontains=q)
        )
    else:
        qs = Inventario.objects.all()
    
    # Devolvemos todos los resultados que coincidan
    productos = qs.order_by('nombre_producto')
    
    results = [
        {
            'id': p.id_producto,
            'text': f"{p.codigo_producto or 'S/C'} - {p.nombre_producto} (Stock: {p.cantidad})"
        } for p in productos
    ]
    return JsonResponse({'results': results})

def _filtrar_deposito(request, campo_stock, page_size=10):
    """Filtra, ordena y pagina los productos con existencia en un depósito específico."""
    qs = Inventario.objects.filter(**{f'{campo_stock}__gt': 0})
    q = request.GET.get('q', '').strip()
    categoria = request.GET.get('categoria', '').strip()
    order = request.GET.get('order', 'name_asc')

    if q:
        qs = qs.filter(
            Q(nombre_producto__icontains=q) |
            Q(codigo_producto__icontains=q)
        )

    if categoria:
        qs = qs.filter(categoria=categoria)

    if order == 'name_desc':
        qs = qs.order_by('-nombre_producto')
    elif order == 'cantidad_desc':
        qs = qs.order_by(f'-{campo_stock}')
    elif order == 'cantidad_asc':
        qs = qs.order_by(campo_stock)
    else:
        qs = qs.order_by('nombre_producto')

    paginator = Paginator(qs, page_size)
    page_obj = paginator.get_page(request.GET.get('page'))
    return page_obj, q, categoria, order


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_deposito_sucursal(request):
    page_obj, q, categoria, order = _filtrar_deposito(request, 'cantidad_sucursal')
    context = {
        'page_obj': page_obj,
        'q': q,
        'categoria': categoria,
        'order': order,
        'titulo': 'Depósito Sucursal',
    }
    return render(request, 'inventario/deposito_sucursal.html', context)


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_deposito_vencido(request):
    page_obj, q, categoria, order = _filtrar_deposito(request, 'cantidad_vencido')

    # Si vienen de un traslado/carga reciente, pasar la operación para el modal de PDF
    pdf_mov = request.session.pop('ultimo_vencido_pdf_mov', None)
    pdf_tipo = request.session.pop('ultimo_vencido_pdf_tipo', None)

    context = {
        'page_obj': page_obj,
        'q': q,
        'categoria': categoria,
        'order': order,
        'titulo': 'Depósito de Productos Vencidos',
        'pdf_mov': pdf_mov,
        'pdf_tipo': pdf_tipo,
    }
    return render(request, 'inventario/deposito_vencido.html', context)

@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_ajuste_existencia(request):
    return render(request, 'inventario/ajuste_existencia/index.html')


def inventario_ajuste_cantidad_exacta(request):
    if request.method == 'POST':
        producto = Inventario.objects.filter(pk=request.POST.get('producto_id')).first()
        if not producto:
            messages.error(request, 'Seleccione un producto válido.')
            return redirect('inventario.ajuste_cantidad_exacta')

        try:
            nueva_cantidad = int(request.POST.get('cantidad', ''))
        except (TypeError, ValueError):
            messages.error(request, 'Ingrese una cantidad entera válida.')
            return redirect('inventario.ajuste_cantidad_exacta')

        if nueva_cantidad < 0:
            messages.error(request, 'La cantidad no puede ser negativa.')
            return redirect('inventario.ajuste_cantidad_exacta')

        with transaction.atomic():
            producto = Inventario.objects.select_for_update().get(pk=producto.pk)
            producto.cantidad = nueva_cantidad
            producto.save(update_fields=['cantidad'])

        messages.success(
            request,
            f'Cantidad de «{producto.nombre_producto}» actualizada a {nueva_cantidad}.',
        )
        return redirect('inventario.ajuste_cantidad_exacta')

    return render(request, 'inventario/ajuste_existencia/cantidad_exacta.html')


MAX_PRODUCTOS_AJUSTE_MASIVO = 100


@login_required
@user_passes_test(es_pleno_acceso, login_url='index')
def inventario_ajuste_masivo(request):
    if request.method == 'POST':
        ids = request.POST.getlist('producto_id[]')
        cantidades = request.POST.getlist('cantidad[]')

        if not ids:
            messages.error(request, 'Agrega al menos un producto para ajustar.')
            return redirect('inventario.ajuste_masivo')

        if len(ids) > MAX_PRODUCTOS_AJUSTE_MASIVO:
            messages.error(
                request,
                f'Puedes ajustar como máximo {MAX_PRODUCTOS_AJUSTE_MASIVO} productos a la vez.',
            )
            return redirect('inventario.ajuste_masivo')

        if len(ids) != len(cantidades):
            messages.error(request, 'Los datos enviados no son válidos.')
            return redirect('inventario.ajuste_masivo')

        ajustes = {}
        for producto_id, cantidad in zip(ids, cantidades):
            try:
                producto_id = int(producto_id)
                cantidad = int(cantidad)
            except (TypeError, ValueError):
                messages.error(request, 'Todos los productos deben tener una cantidad entera válida.')
                return redirect('inventario.ajuste_masivo')

            if cantidad < 0:
                messages.error(request, 'Las cantidades no pueden ser negativas.')
                return redirect('inventario.ajuste_masivo')

            if producto_id in ajustes:
                messages.error(request, 'No se puede repetir el mismo producto en un ajuste masivo.')
                return redirect('inventario.ajuste_masivo')

            ajustes[producto_id] = cantidad

        productos = Inventario.objects.filter(pk__in=ajustes.keys())
        if productos.count() != len(ajustes):
            messages.error(request, 'Uno o más productos seleccionados no existen.')
            return redirect('inventario.ajuste_masivo')

        with transaction.atomic():
            for producto in Inventario.objects.select_for_update().filter(pk__in=ajustes.keys()):
                producto.cantidad = ajustes[producto.pk]
                producto.save(update_fields=['cantidad'])

        messages.success(
            request,
            f'Se actualizó la existencia de {len(ajustes)} producto(s) correctamente.',
        )
        return redirect('inventario.ajuste_masivo')

    return render(request, 'inventario/ajuste_existencia/masivo.html', {
        'max_productos': MAX_PRODUCTOS_AJUSTE_MASIVO,
    })


@login_required
def api_buscar_producto_stock(request):
    q = request.GET.get('q', '').strip()
    if not q or len(q) < 2:
        return JsonResponse({'success': True, 'productos': []})
    
    productos = Inventario.objects.filter(
        Q(nombre_producto__icontains=q) |
        Q(codigo_producto__icontains=q)
    )[:10]
    
    data = []
    for p in productos:
        data.append({
            'id': p.id_producto,
            'codigo': p.codigo_producto,
            'nombre': p.nombre_producto,
            'stock': p.cantidad,
            'vencido': p.cantidad_vencido,
            'total_empaques': p.total_empaques,
            'unidad': p.get_unidad_empaque_display()
        })
        
    return JsonResponse({'success': True, 'productos': data})
