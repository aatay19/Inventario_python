from django.urls import path

from . import views

app_name = "cuadre_caja"

urlpatterns = [
    path("", views.index, name="index"),
    path(
        "seleccionar-sucursal/",
        views.seleccionar_sucursal,
        name="seleccionar_sucursal",
    ),
    path(
        "sucursales/codigos/",
        views.ajustar_codigos_sucursales,
        name="ajustar_codigos_sucursales",
    ),
    path(
        "departamentos/nuevo/",
        views.departamento_crear,
        name="departamento_crear",
    ),
    path(
        "departamento/<int:sucursal_id>/<slug:slug>/",
        views.departamento_detalle,
        name="departamento_detalle",
    ),
    path(
        "departamento/<int:sucursal_id>/<slug:slug>/cajas/nueva/",
        views.caja_crear,
        name="caja_crear",
    ),
    path("caja/<int:caja_id>/cerrar/", views.cerrar_caja, name="cerrar_caja"),
    path(
        "caja/<int:caja_id>/cerrar/<str:turno>/",
        views.cerrar_caja,
        name="cerrar_caja_turno",
    ),
    path(
        "caja/<int:caja_id>/confirmado-por/desbloquear/",
        views.desbloquear_confirmado_por,
        name="desbloquear_confirmado_por",
    ),
    path(
        "caja/<int:caja_id>/borrador/<str:turno>/",
        views.sesion_guardar,
        name="sesion_guardar",
    ),
    path(
        "caja/<int:caja_id>/borrador/<str:turno>/estado/",
        views.sesion_estado,
        name="sesion_estado",
    ),
    path(
        "departamento/<int:sucursal_id>/<slug:slug>/estado/",
        views.departamento_estado,
        name="departamento_estado",
    ),
    path("egresos/", views.egresos, name="egresos"),
    path(
        "egreso/<int:egreso_id>/editar/",
        views.egreso_editar,
        name="egreso_editar",
    ),
    path(
        "egreso/<int:egreso_id>/confirmar-banco/",
        views.egreso_confirmar_banco,
        name="egreso_confirmar_banco",
    ),
    path("cierre/<int:cierre_id>/", views.cierre_detalle, name="cierre_detalle"),
    path(
        "cierre/<int:cierre_id>/cuadre/",
        views.cierre_cuadre_actualizar,
        name="cierre_cuadre_actualizar",
    ),
    path(
        "cierre/<int:cierre_id>/ajustar/",
        views.cierre_ajustar,
        name="cierre_ajustar",
    ),
    path(
        "cierre/<int:cierre_id>/eliminar/",
        views.cierre_eliminar,
        name="cierre_eliminar",
    ),
    path(
        "cierre/<int:cierre_id>/pago-movil/",
        views.revision_pago_movil,
        name="revision_pago_movil",
    ),
    path(
        "pago-movil/<int:transaccion_id>/confirmar/",
        views.pago_movil_confirmar,
        name="pago_movil_confirmar",
    ),
    path(
        "egreso-cierre/<int:egreso_id>/confirmar/",
        views.egreso_cierre_confirmar,
        name="egreso_cierre_confirmar",
    ),
    path("historial/", views.historial, name="historial"),
    path("novedades/", views.novedades, name="novedades"),
    path("reportes/", views.reportes, name="reportes"),
    path(
        "reportes/dinero-cajas/",
        views.dinero_cajas,
        name="dinero_cajas",
    ),
    path("reporte/dia/<str:fecha_str>/", views.reporte_dia, name="reporte_dia"),
    path("reporte/semanal/", views.reporte_semanal, name="reporte_semanal"),
    path("reporte/mensual/", views.reporte_mensual, name="reporte_mensual"),
    path("reporte/anual/", views.reporte_anual, name="reporte_anual"),
]
