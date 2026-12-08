from django.contrib.auth.decorators import user_passes_test

from .models import Sucursal

ROLES_CUADRE = {'admin', 'soporte', 'supervisor', 'supervisor_caja', 'supervisor_cuadre_caja', 'cuadre_caja', 'parque_cuadre'}
ROLES_SUPERVISOR = {'admin', 'soporte', 'supervisor', 'supervisor_caja', 'supervisor_cuadre_caja'}
ROLES_HISTORIAL_SOLO = {'historial_abonos'}
ROLES_TODAS_SUCURSALES = {'admin', 'soporte'}


def _tiene_perfil(user, roles):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    perfil = getattr(user, 'perfilusuario', None)
    return bool(perfil) and getattr(perfil, 'rol', None) in roles


def ver_todas_sucursales(user):
    """Admin, soporte y superusuario ven todas las sucursales."""
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return _tiene_perfil(user, ROLES_TODAS_SUCURSALES)


def sucursal_activa(user):
    """Sede elegida en el selector (solo aplica a admin/soporte)."""
    if not ver_todas_sucursales(user):
        return None
    return getattr(user, 'sucursal_activa', None)


def sucursal_de_usuario(user):
    """Sucursal con la que opera el usuario.

    Prioriza la sede elegida en el selector y, si no hay, la asignada en su
    perfil (None para admin/soporte sin selección).
    """
    if not user.is_authenticated:
        return None
    activa = sucursal_activa(user)
    if activa:
        return activa
    perfil = getattr(user, 'perfilusuario', None)
    return getattr(perfil, 'sucursal', None) if perfil else None


def sucursales_visibles(user):
    """Sucursales que el usuario puede consultar."""
    activa = sucursal_activa(user)
    if activa:
        return Sucursal.objects.filter(pk=activa.pk)
    if ver_todas_sucursales(user):
        return Sucursal.objects.filter(activo=True)
    sucursal = sucursal_de_usuario(user)
    if not sucursal:
        return Sucursal.objects.none()
    return Sucursal.objects.filter(pk=sucursal.pk)


def filtrar_por_sucursal(qs, user, campo='caja__sucursal'):
    """Restringe un queryset a la sucursal con la que opera el usuario."""
    activa = sucursal_activa(user)
    if activa:
        return qs.filter(**{campo: activa})
    if ver_todas_sucursales(user):
        return qs
    sucursal = sucursal_de_usuario(user)
    if not sucursal:
        return qs.none()
    return qs.filter(**{campo: sucursal})


def puede_operar_caja(user, caja):
    """Valida que el usuario pueda operar la caja indicada."""
    activa = sucursal_activa(user)
    if activa:
        return caja.sucursal_id == activa.pk
    if ver_todas_sucursales(user):
        return True
    sucursal = sucursal_de_usuario(user)
    return bool(sucursal and caja.sucursal_id == sucursal.pk)


def es_cuadre_caja(user):
    """Usuario cuyo rol es exactamente cuadre_caja (sin ser admin/supervisor)."""
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return False
    perfil = getattr(user, 'perfilusuario', None)
    return bool(perfil) and getattr(perfil, 'rol', None) in {'cuadre_caja', 'supervisor_caja', 'supervisor_cuadre_caja'}


def puede_gestionar_cuadre(user):
    """Acceso a vistas de Cuadre de Caja (incluye rol cuadre_caja)."""
    return _tiene_perfil(user, ROLES_CUADRE)


def es_supervisor_o_superior(user):
    """Acceso restringido a Supervisor de Caja y roles superiores."""
    return _tiene_perfil(user, ROLES_SUPERVISOR)


def puede_ver_historial(user):
    """Acceso al historial del cuadre (supervisores o rol de solo historial)."""
    return es_supervisor_o_superior(user) or _tiene_perfil(user, ROLES_HISTORIAL_SOLO)


def puede_ver_cierre_detalle(user):
    """Acceso al comprobante de cierre (gestores de cuadre o rol de solo historial)."""
    return puede_gestionar_cuadre(user) or _tiene_perfil(user, ROLES_HISTORIAL_SOLO)


cuadre_caja_required = user_passes_test(
    puede_gestionar_cuadre, login_url='index'
)

supervisor_required = user_passes_test(
    es_supervisor_o_superior, login_url='index'
)

historial_required = user_passes_test(
    puede_ver_historial, login_url='hub'
)

cierre_detalle_required = user_passes_test(
    puede_ver_cierre_detalle, login_url='hub'
)
