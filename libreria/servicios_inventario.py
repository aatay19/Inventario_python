from django.core.exceptions import ValidationError


DEPOSITO_FIELD_MAP = {
    'PRINCIPAL': 'cantidad',
    'SUCURSAL': 'cantidad_sucursal',
    'VENCIDOS': 'cantidad_vencido',
}


def _validar_depositos_traslado(movimiento):
    """Valida que el traslado tenga depósitos origen y destino válidos y distintos."""
    origen = movimiento.deposito_origen
    destino = movimiento.deposito_destino
    if origen not in DEPOSITO_FIELD_MAP or destino not in DEPOSITO_FIELD_MAP:
        raise ValidationError("Debe especificar un depósito de origen y destino válidos.")
    if origen == destino:
        raise ValidationError("El depósito de origen y destino no pueden ser el mismo.")
    return DEPOSITO_FIELD_MAP[origen], DEPOSITO_FIELD_MAP[destino]


def revertir_movimiento(movimiento):
    """Revierte el efecto en el stock del producto de un movimiento."""
    producto = movimiento.producto
    producto.refresh_from_db()
    tipo = movimiento.tipo_movimiento
    cantidad = movimiento.cantidad

    if tipo == 'ENTRADA':
        if producto.cantidad < cantidad:
            raise ValidationError(
                f"No se puede revertir la entrada de '{producto.nombre_producto}': "
                f"el stock actual ({producto.cantidad}) es menor a la cantidad a revertir ({cantidad})."
            )
        producto.cantidad -= cantidad
    elif tipo == 'SALIDA':
        producto.cantidad += cantidad
    elif tipo == 'TRASLADO':
        campo_origen, campo_destino = _validar_depositos_traslado(movimiento)
        stock_destino = getattr(producto, campo_destino)
        if stock_destino < cantidad:
            raise ValidationError(
                f"No se puede revertir el traslado de '{producto.nombre_producto}': "
                f"el stock actual en {movimiento.get_deposito_destino_display()} ({stock_destino}) "
                f"es menor a la cantidad a revertir ({cantidad})."
            )
        setattr(producto, campo_destino, stock_destino - cantidad)
        setattr(producto, campo_origen, getattr(producto, campo_origen) + cantidad)
    elif tipo == 'TRASLADO_VENCIDO':
        producto.cantidad += cantidad
        producto.cantidad_vencido -= cantidad
    elif tipo == 'CARGA_VENCIDO':
        producto.cantidad_vencido -= cantidad
    elif tipo == 'SALIDA_VENCIDO':
        producto.cantidad_vencido += cantidad

    producto.save()


def aplicar_movimiento(movimiento):
    """Aplica el efecto de un movimiento directamente sobre el stock del producto."""
    producto = movimiento.producto
    producto.refresh_from_db()
    tipo = movimiento.tipo_movimiento
    cantidad = movimiento.cantidad

    if tipo in ('SALIDA', 'TRASLADO_VENCIDO') and producto.cantidad < cantidad:
        raise ValidationError(
            f"Stock insuficiente para '{producto.nombre_producto}'. "
            f"Disponible: {producto.cantidad}, solicitado: {cantidad}."
        )

    if tipo == 'ENTRADA':
        producto.cantidad += cantidad
        producto.save(update_fields=['cantidad'])
    elif tipo == 'SALIDA':
        producto.cantidad -= cantidad
        producto.save(update_fields=['cantidad'])
    elif tipo == 'TRASLADO':
        campo_origen, campo_destino = _validar_depositos_traslado(movimiento)
        stock_origen = getattr(producto, campo_origen)
        if stock_origen < cantidad:
            raise ValidationError(
                f"Stock insuficiente en {movimiento.get_deposito_origen_display()} para "
                f"'{producto.nombre_producto}'. Disponible: {stock_origen}, solicitado: {cantidad}."
            )
        setattr(producto, campo_origen, stock_origen - cantidad)
        setattr(producto, campo_destino, getattr(producto, campo_destino) + cantidad)
        producto.save(update_fields=[campo_origen, campo_destino])
    elif tipo == 'TRASLADO_VENCIDO':
        producto.cantidad -= cantidad
        producto.cantidad_vencido += cantidad
        producto.save(update_fields=['cantidad', 'cantidad_vencido'])
    elif tipo == 'CARGA_VENCIDO':
        producto.cantidad_vencido += cantidad
        producto.save(update_fields=['cantidad_vencido'])
    elif tipo == 'SALIDA_VENCIDO':
        if producto.cantidad_vencido < cantidad:
            raise ValidationError(
                f"Stock vencido insuficiente para '{producto.nombre_producto}'. "
                f"Disponible: {producto.cantidad_vencido}, solicitado: {cantidad}."
            )
        producto.cantidad_vencido -= cantidad
        producto.save(update_fields=['cantidad_vencido'])
