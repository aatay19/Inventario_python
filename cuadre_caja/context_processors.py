def roles_cuadre_caja(request):
    """Expone banderas de rol para el menú de Cuadre de Caja."""
    puede_gestionar = False
    es_supervisor = False
    es_rol_cuadre_caja = False
    puede_ver_historial = False
    sucursal_actual = None
    ver_todas_sucursales = False
    puede_elegir_sucursal = False

    if request.user.is_authenticated:
        from .permissions import (
            puede_acceder_todas_sucursales,
            sucursal_de_usuario,
            ver_todas_sucursales as _ver_todas,
        )

        sucursal_actual = sucursal_de_usuario(request.user)
        ver_todas_sucursales = _ver_todas(request.user)
        puede_elegir_sucursal = puede_acceder_todas_sucursales(request.user)

        if request.user.is_superuser:
            puede_gestionar = True
            es_supervisor = True
            puede_ver_historial = True
        else:
            perfil = getattr(request.user, "perfilusuario", None)
            rol = getattr(perfil, "rol", None) if perfil else None
            if rol in {"admin", "soporte", "supervisor", "supervisor_caja", "supervisor_cuadre_caja", "cuadre_caja", "parque_cuadre"}:
                puede_gestionar = True
            if rol in {"admin", "soporte", "supervisor", "supervisor_caja", "supervisor_cuadre_caja"}:
                es_supervisor = True
                puede_ver_historial = True
            if rol in {"cuadre_caja", "supervisor_caja", "supervisor_cuadre_caja", "parque_cuadre"}:
                es_rol_cuadre_caja = True
            if rol == "historial_abonos":
                puede_ver_historial = True

    return {
        "cuadre_puede_gestionar": puede_gestionar,
        "cuadre_es_supervisor": es_supervisor,
        "cuadre_es_rol_cuadre_caja": es_rol_cuadre_caja,
        "cuadre_puede_ver_historial": puede_ver_historial,
        "cuadre_sucursal_actual": sucursal_actual,
        "cuadre_ver_todas_sucursales": ver_todas_sucursales,
        "cuadre_puede_elegir_sucursal": puede_elegir_sucursal,
    }
