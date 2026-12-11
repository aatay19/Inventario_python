from django.contrib.auth.decorators import user_passes_test

from .models import Sucursal

ROLES_CUADRE = {'admin', 'soporte', 'supervisor', 'supervisor_caja', 'supervisor_cuadre_caja', 'cuadre_caja', 'parque_cuadre'}
ROLES_SUPERVISOR = {'admin', 'soporte', 'supervisor', 'supervisor_caja', 'supervisor_cuadre_caja'}
ROLES_HISTORIAL_SOLO = {'historial_abonos'}
# Roles que pueden elegir y operar cualquier sede. Los supervisores con sede
# asignada trabajan en una sede a la vez y pueden cambiarse desde el selector.
ROLES_ACCESO_TODAS_SUCURSALES = {
    'admin',
    'soporte',
    'supervisor',
    'supervisor_caja',
    'supervisor_cuadre_caja',
}
# Roles de supervisión que, al quedar en «Todas las sucursales» (sin sede
# asignada), trabajan con las mismas facultades que admin/soporte.
ROLES_SUPERVISOR_TODAS = {
    'supervisor',
    'supervisor_caja',
    'supervisor_cuadre_caja',
}
# Roles que ven todas las sucursales al mismo tiempo (vista agregada).
ROLES_TODAS_SUCURSALES = {'admin', 'soporte'}


def _tiene_perfil(user, roles):
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    perfil = getattr(user, 'perfilusuario', None)
    return bool(perfil) and getattr(perfil, 'rol', None) in roles


def _supervisor_en_todas(user):
    """Supervisor sin sede asignada: equivale a «Todas las sucursales»."""
    perfil = getattr(user, 'perfilusuario', None)
    return (
        bool(perfil)
        and getattr(perfil, 'rol', None) in ROLES_SUPERVISOR_TODAS
        and getattr(perfil, 'sucursal_id', None) is None
    )


def ver_todas_sucursales(user):
    """Admin, soporte, supervisores en «Todas» y superusuario ven todo."""
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return _tiene_perfil(user, ROLES_TODAS_SUCURSALES) or _supervisor_en_todas(
        user
    )


def es_admin_o_soporte_estricto(user):
    """Solo admin, soporte y superusuario (excluye supervisores en todas las sucursales)."""
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    perfil = getattr(user, 'perfilusuario', None)
    rol = (getattr(perfil, 'rol', '') or '').lower()
    return rol in {'admin', 'soporte'}


def tiene_facultades_admin(user):
    """Admin, soporte y supervisores en «Todas las sucursales».

    Estos últimos solo obtienen las facultades exclusivas (aprobar cuadre,
    confirmar banco, editar egresos de otros) cuando su perfil no tiene una
    sede asignada, es decir, cuando trabajan en modo «Todas las sucursales».
    """
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    perfil = getattr(user, 'perfilusuario', None)
    rol = getattr(perfil, 'rol', '') or ''
    if rol in {'admin', 'soporte'}:
        return True
    return _supervisor_en_todas(user)


def puede_acceder_todas_sucursales(user):
    """Admin, soporte, supervisores y superusuario pueden elegir cualquier sede."""
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    return _tiene_perfil(user, ROLES_ACCESO_TODAS_SUCURSALES)


def puede_ver_totales_generales_historial(user):
    """Los supervisores no ven los totales generales del historial."""
    if not user.is_authenticated:
        return False
    if user.is_superuser:
        return True
    perfil = getattr(user, 'perfilusuario', None)
    return getattr(perfil, 'rol', None) not in ROLES_SUPERVISOR_TODAS


def puede_revisar_banco_historial(user):
    """Solo admin, soporte y superusuario ven el botón de revisión de banco.

    Los supervisores no lo ven, ni siquiera cuando trabajan en modo
    «Todas las sucursales».
    """
    return _tiene_perfil(user, {'admin', 'soporte'})


def requiere_clave_confirmado_por(user):
    """Solo las supervisoras necesitan clave para elegir «Confirmado por».

    Admin, soporte y superusuario conservan la selección habilitada. Aplica a
    todos los roles de supervisión, incluso cuando trabajan en «Todas las
    sucursales».
    """
    if not user.is_authenticated or user.is_superuser:
        return False
    return _tiene_perfil(user, ROLES_SUPERVISOR_TODAS)


def sucursal_activa(user):
    """Sede elegida en el selector (aplica a admin, soporte y supervisores)."""
    if not puede_acceder_todas_sucursales(user):
        return None
    return getattr(user, 'sucursal_activa', None)


def sucursal_de_usuario(user):
    """Sucursal con la que opera el usuario.

    Prioriza la sede elegida en el selector y, si no hay, la asignada en su
    perfil (None para admin/soporte/supervisores sin selección).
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
