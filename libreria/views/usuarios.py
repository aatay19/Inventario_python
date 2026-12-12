from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth.decorators import login_required, user_passes_test
from django.views.decorators.http import require_POST
from django.db.models import Q
from django.contrib import messages
from django.core.paginator import Paginator
from .auth import eliminar_permitido, es_soporte_gestion
from ..models import PerfilUsuario
from ..forms import UserForm, PerfilUsuarioForm
from cuadre_caja.forms import SucursalForm
from cuadre_caja.models import Sucursal

@login_required
@user_passes_test(es_soporte_gestion, login_url='index')
def usuarios_index(request):
    q = request.GET.get('q', '').strip()
    page_size = 10
    qs = PerfilUsuario.objects.select_related('user', 'sucursal').all()
    if q:
        qs = qs.filter(
            Q(user__first_name__icontains=q) |
            Q(user__last_name__icontains=q) |
            Q(user__username__icontains=q) |
            Q(direccion__icontains=q) |
            Q(telefono__icontains=q) |
            Q(sucursal__nombre__icontains=q)
        )
    paginator = Paginator(qs.order_by('user__first_name'), page_size)
    page_number = request.GET.get('page')
    page_obj = paginator.get_page(page_number)
    return render(request, 'usuarios/index.html', {'page_obj': page_obj, 'q': q})

@login_required
@user_passes_test(es_soporte_gestion, login_url='index')
def usuarios_crear(request):
    if request.method == 'POST':
        user_form = UserForm(request.POST)
        perfil_form = PerfilUsuarioForm(request.POST)
        if user_form.is_valid() and perfil_form.is_valid():
            user = user_form.save()
            perfil = user.perfilusuario
            perfil_form = PerfilUsuarioForm(request.POST, instance=perfil)
            if perfil_form.is_valid():
                perfil_form.save()
                messages.success(request, 'Usuario creado exitosamente.')
                return redirect('usuarios.index')
    else:
        user_form = UserForm()
        perfil_form = PerfilUsuarioForm()
    return render(request, 'usuarios/crear.html', {'user_form': user_form, 'perfil_form': perfil_form})

@login_required
@user_passes_test(es_soporte_gestion, login_url='index')
def usuarios_editar(request, id):
    perfil = get_object_or_404(PerfilUsuario, id=id)
    user = perfil.user
    if request.method == 'POST':
        user_form = UserForm(request.POST, instance=user)
        perfil_form = PerfilUsuarioForm(request.POST, instance=perfil)
        if user_form.is_valid() and perfil_form.is_valid():
            user_form.save()
            perfil_form.save()
            messages.success(request, 'Usuario actualizado exitosamente.')
            return redirect('usuarios.index')
    else:
        user_form = UserForm(instance=user)
        perfil_form = PerfilUsuarioForm(instance=perfil)
    return render(request, 'usuarios/editar.html', {'user_form': user_form, 'perfil_form': perfil_form})

@login_required
@user_passes_test(es_soporte_gestion, login_url='index')
@eliminar_permitido('usuarios.index')
def usuarios_eliminar(request, id):
    perfil = get_object_or_404(PerfilUsuario, id=id)
    perfil.user.delete()
    messages.success(request, 'Usuario eliminado exitosamente.')
    return redirect('usuarios.index')


@login_required
@user_passes_test(es_soporte_gestion, login_url='index')
@require_POST
def usuarios_toggle_activo(request, id):
    """Habilita o deshabilita el acceso de un usuario sin borrar su historial."""
    perfil = get_object_or_404(PerfilUsuario.objects.select_related('user'), id=id)
    target_user = perfil.user
    if target_user.pk == request.user.pk:
        messages.error(request, 'No puedes deshabilitar tu propio usuario.')
        return redirect('usuarios.index')

    target_user.is_active = not target_user.is_active
    target_user.save(update_fields=['is_active'])
    estado_txt = 'habilitado' if target_user.is_active else 'deshabilitado'
    messages.success(request, f'Usuario "{target_user.username}" {estado_txt} correctamente.')
    return redirect(request.POST.get('next') or 'usuarios.index')


@login_required
@user_passes_test(es_soporte_gestion, login_url='index')
def sucursales_index(request):
    """Listado y registro de sucursales (solo Soporte)."""
    if request.method == 'POST':
        form = SucursalForm(request.POST)
        if form.is_valid():
            sucursal = form.save()
            messages.success(
                request, f'Sucursal “{sucursal.nombre}” registrada.'
            )
            return redirect('usuarios.sucursales')
    else:
        form = SucursalForm()

    sucursales = Sucursal.objects.all().order_by('orden', 'nombre')
    return render(
        request,
        'usuarios/sucursales.html',
        {'form': form, 'sucursales': sucursales},
    )


@login_required
@user_passes_test(es_soporte_gestion, login_url='index')
def sucursal_editar(request, id):
    """Edita una sucursal existente (solo Soporte)."""
    sucursal = get_object_or_404(Sucursal, id=id)
    if request.method == 'POST':
        form = SucursalForm(request.POST, instance=sucursal)
        if form.is_valid():
            form.save()
            messages.success(request, 'Sucursal actualizada correctamente.')
            return redirect('usuarios.sucursales')
    else:
        form = SucursalForm(instance=sucursal)
    return render(
        request,
        'usuarios/sucursal_form.html',
        {'form': form, 'sucursal': sucursal},
    )
