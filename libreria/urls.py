from django.urls import path
from . import views
  
urlpatterns = [

    path('accounts/login/', views.HubLoginView.as_view(), name='login'),
    path('logout/', views.custom_logout, name='logout'),
    path('hub/', views.hub, name='hub'),
    path('', views.index, name='index'),
    
    #proveedores urls
    path('proveedores/', views.proveedores_index, name='proveedores.index'),
    path('proveedores/crear', views.proveedores_crear, name='proveedores.crear'),
    path('proveedores/editar<int:id>', views.proveedores_editar, name='proveedores.editar'),
    path('proveedores/eliminar<int:id>', views.proveedores_eliminar, name='proveedores.eliminar'),
    path('proveedores/editar/<int:id>', views.proveedores_editar, name='proveedores.editar'),
    path('proveedores/importar', views.proveedores_importar, name='proveedores.importar'),
    
    # Pedidos / Compras urls
    path('compras/', views.compras_seleccionar_proveedor, name='compras.index'),
    path('compras/nuevo/<int:proveedor_id>', views.compras_form_pedido, name='compras.nuevo'),
    path('compras/confirmar/', views.compras_confirmar, name='compras.confirmar'),
    path('compras/procesar/', views.compras_procesar, name='compras.procesar'),
    path('compras/exportar/pdf', views.exportar_pedido_pdf, name='compras.exportar_pdf'),
    path('compras/pedido/pdf/<int:pedido_id>', views.exportar_pedido_unico_pdf, name='compras.pedido_pdf'),
    path('compras/pedido/editar/<int:pedido_id>', views.compras_editar_pedido, name='compras.editar'),
    path('compras/eliminar_pedido/', views.compras_eliminar_pedido, name='compras.eliminar_pedido'),
    path('compras/historial/eliminar_todo/', views.compras_eliminar_todo_historial, name='compras.eliminar_todo_historial'),
    path('compras/buscar_otros/<int:proveedor_id>/', views.buscar_productos_no_asociados, name='compras.buscar_otros'),
    path('compras/crear_producto_ajax/<int:proveedor_id>/', views.compras_crear_producto_ajax, name='compras.crear_producto_ajax'),

    # HistorialProveedoresNotas urls
    path('HistorialProveedoresNotas/', views.historial_proveedores_notas_index, name='HistorialProveedoresNotas.index'),
    path('HistorialProveedoresNotas/crear', views.historial_proveedores_notas_crear, name='HistorialProveedoresNotas.crear'),
    path('HistorialProveedoresNotas/editar<int:id_historialproveedor>', views.historial_proveedores_notas_editar, name='HistorialProveedoresNotas.editar'),
    path('HistorialProveedoresNotas/eliminar<int:id_historialproveedor>', views.historial_proveedores_notas_eliminar, name='HistorialProveedoresNotas.eliminar'),
    


    # inventarios urls
    path('api/productos/stock_search', views.api_buscar_producto_stock, name='api.productos.stock_search'),
    path('inventario/', views.inventario_index, name='inventario.index'),
    path('inventario/crear', views.inventario_crear, name='inventario.crear'),
    path('inventario/editar<int:id_producto>', views.inventario_editar, name='inventario.editar'),
    path('inventario/ver<int:id_producto>', views.inventario_ver, name='inventario.ver'),
    path('inventario/eliminar<int:id_producto>', views.inventario_eliminar, name='inventario.eliminar'),
    path('inventario/editar<int:id_producto>', views.inventario_editar, name='inventario.editar'),
    path('inventario/exportar/excel', views.exportar_inventario_excel, name='inventario.exportar_excel'),
    path('inventario/exportar/pdf', views.exportar_inventario_pdf, name='inventario.exportar_pdf'),
    path('inventario/importar', views.inventario_importar, name='inventario.importar'),
    path('inventario/deposito-sucursal', views.inventario_deposito_sucursal, name='inventario.deposito_sucursal'),
    path('inventario/deposito-vencido', views.inventario_deposito_vencido, name='inventario.deposito_vencido'),
    path('inventario/ajuste-existencia', views.inventario_ajuste_existencia, name='inventario.ajuste_existencia'),
    path('inventario/ajuste-existencia/cantidad-exacta', views.inventario_ajuste_cantidad_exacta, name='inventario.ajuste_cantidad_exacta'),
    path('inventario/ajuste-existencia/masivo', views.inventario_ajuste_masivo, name='inventario.ajuste_masivo'),

    # MovimientosInventario urls
    path('movimientos/', views.movimientos_inventario_index, name='movimientos.index'),
    path('movimientos/crear', views.movimientos_inventario_crear, name='movimientos.crear'),
    path('movimientos/editar<int:id_movimiento>', views.movimientos_inventario_editar, name='movimientos.editar'),
    path('movimientos/eliminar<int:id_movimiento>', views.movimientos_inventario_eliminar, name='movimientos.eliminar'),
    path('movimientos/salida', views.movimientos_salida_form, name='movimientos.salida'),
    path('movimientos/salida/confirmar', views.movimientos_salida_confirmar, name='movimientos.salida_confirmar'),
    path('movimientos/salida/procesar', views.movimientos_salida_procesar, name='movimientos.salida_procesar'),
    path('movimientos/pedidos-salida', views.movimientos_pedidos_salida_index, name='movimientos.pedidos_salida'),
    path('movimientos/pedidos-salida/revisar/<int:pedido_id>', views.movimientos_revisar_pedido_salida, name='movimientos.revisar_pedido_salida'),
    path('movimientos/entrada', views.movimientos_entrada_form, name='movimientos.entrada'),
    path('movimientos/entrada/confirmar', views.movimientos_entrada_confirmar, name='movimientos.entrada_confirmar'),
    path('movimientos/entrada/procesar', views.movimientos_entrada_procesar, name='movimientos.entrada_procesar'),
    path('movimientos/traslado', views.movimientos_traslado_form, name='movimientos.traslado'),
    path('movimientos/traslado/confirmar', views.movimientos_traslado_confirmar, name='movimientos.traslado_confirmar'),
    path('movimientos/traslado/procesar', views.movimientos_traslado_procesar, name='movimientos.traslado_procesar'),
    path('movimientos/traslado-vencido', views.movimientos_traslado_vencido_form, name='movimientos.traslado_vencido'),
    path('movimientos/traslado-vencido/confirmar', views.movimientos_traslado_vencido_confirmar, name='movimientos.traslado_vencido_confirmar'),
    path('movimientos/traslado-vencido/procesar', views.movimientos_traslado_vencido_procesar, name='movimientos.traslado_vencido_procesar'),
    path('movimientos/carga-vencido', views.movimientos_carga_vencido_form, name='movimientos.carga_vencido'),
    path('movimientos/carga-vencido/confirmar', views.movimientos_carga_vencido_confirmar, name='movimientos.carga_vencido_confirmar'),
    path('movimientos/carga-vencido/procesar', views.movimientos_carga_vencido_procesar, name='movimientos.carga_vencido_procesar'),
    path('movimientos/historial/vencidos/producto/<int:producto_id>/', views.movimientos_historial_vencidos_producto, name='movimientos.historial_vencidos_producto'),
    path('movimientos/historial/vencidos', views.movimientos_historial_vencidos, name='movimientos.historial_vencidos'),
    path('movimientos/historial/pedidos', views.movimientos_historial_pedidos, name='movimientos.historial_pedidos'),
    path('movimientos/historial/salidas', views.movimientos_historial_salidas, name='movimientos.historial_salidas'),
    path('movimientos/historial/entradas', views.movimientos_historial_entradas, name='movimientos.historial_entradas'),
    path('api/movimientos/mayor', views.api_mayor_movimiento, name='api.movimientos.mayor'),
    path('movimientos/exportar/excel', views.exportar_movimientos_excel, name='movimientos.exportar_excel'),
    path('movimientos/historial/exportar/pdf', views.exportar_movimiento_pdf, name='movimientos.exportar_movimiento_pdf'),
    path('movimientos/operacion/eliminar', views.movimientos_operacion_eliminar, name='movimientos.operacion_eliminar'),
    path('movimientos/operacion/editar/<int:id_movimiento>', views.movimientos_operacion_editar, name='movimientos.operacion_editar'),
    path('movimientos/vencidos/exportar/pdf', views.exportar_vencido_pdf, name='movimientos.exportar_vencido_pdf'),
    path('movimientos/salida-vencido', views.movimientos_salida_vencido_form, name='movimientos.salida_vencido'),
    path('movimientos/salida-vencido/confirmar', views.movimientos_salida_vencido_confirmar, name='movimientos.salida_vencido_confirmar'),
    path('movimientos/salida-vencido/procesar', views.movimientos_salida_vencido_procesar, name='movimientos.salida_vencido_procesar'),

    #usuarios urls
    path('usuarios/', views.usuarios_index, name='usuarios.index'),
    path('usuarios/crear', views.usuarios_crear, name='usuarios.crear'),
    path('usuarios/editar<int:id>', views.usuarios_editar, name='usuarios.editar'),
    path('usuarios/eliminar<int:id>', views.usuarios_eliminar, name='usuarios.eliminar'),
    path('usuarios/editar/<int:id>', views.usuarios_editar, name='usuarios.editar'),
    path('usuarios/estado/<int:id>', views.usuarios_toggle_activo, name='usuarios.toggle_activo'),
    path('usuarios/sucursales', views.sucursales_index, name='usuarios.sucursales'),
    path('usuarios/sucursales/<int:id>/editar', views.sucursal_editar, name='usuarios.sucursal_editar'),

    # Backup
    path('configuracion/backup', views.realizar_copia_seguridad, name='backup'),
    path('inventario/buscar_ajax/', views.buscar_productos_ajax, name='inventario.buscar_ajax'),
]