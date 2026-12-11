from django import forms
from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from django.urls import reverse

from .forms import MovimientosInventarioForm, PerfilUsuarioForm
from .models import Inventario, MovimientosInventario, Proveedor


class PerfilUsuarioFormSucursalTests(TestCase):
    """El formulario de usuario permite dejar «Todas las sucursales»."""

    def test_incluye_la_opcion_todas_las_sucursales(self):
        form = PerfilUsuarioForm()

        self.assertEqual(
            dict(form.fields["sucursal"].choices)[""],
            "Todas las sucursales",
        )

    def test_guarda_todas_las_sucursales_como_sin_sucursal(self):
        form = PerfilUsuarioForm(
            data={
                "cedula": "",
                "rol": "admin",
                "sucursal": "",
                "telefono": "",
                "direccion": "",
            }
        )

        self.assertTrue(form.is_valid(), form.errors)
        perfil = form.save(commit=False)
        self.assertIsNone(perfil.sucursal)

    def test_la_pagina_de_usuario_muestra_la_opcion(self):
        usuario = get_user_model().objects.create_user(
            username="soporte_formulario", password="clave123"
        )
        usuario.perfilusuario.rol = "soporte"
        usuario.perfilusuario.save()
        self.client.force_login(usuario)

        respuesta = self.client.get(reverse("usuarios.crear"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Todas las sucursales")



class UsuariosIndexSucursalTests(TestCase):
    """El listado de usuarios muestra la sucursal asignada."""

    def test_listado_muestra_la_sucursal_de_cada_usuario(self):
        from cuadre_caja.models import Sucursal

        sucursal = Sucursal.objects.create(nombre="Sede Centro")
        soporte = get_user_model().objects.create_user(
            username="soporte_index", password="clave123"
        )
        soporte.perfilusuario.rol = "soporte"
        soporte.perfilusuario.save()
        usuario = get_user_model().objects.create_user(
            username="usuario_sede", password="clave123"
        )
        usuario.perfilusuario.rol = "cuadre_caja"
        usuario.perfilusuario.sucursal = sucursal
        usuario.perfilusuario.save()
        self.client.force_login(soporte)

        respuesta = self.client.get(reverse("usuarios.index"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, "Sucursal")
        self.assertContains(respuesta, "Sede Centro")

    def test_listado_indica_cuando_el_usuario_ve_todas(self):
        soporte = get_user_model().objects.create_user(
            username="soporte_todas", password="clave123"
        )
        soporte.perfilusuario.rol = "soporte"
        soporte.perfilusuario.save()
        self.client.force_login(soporte)

        respuesta = self.client.get(reverse("usuarios.index"))

        self.assertEqual(respuesta.status_code, 200)
        self.assertContains(respuesta, ">Todas</span>")


class BaseInventarioTest(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username='tester', password='x')
        self.user.perfilusuario.rol = 'admin'
        self.user.perfilusuario.save()
        self.client = Client()
        self.client.force_login(self.user)
        self.proveedor = Proveedor.objects.create(
            razonsocial='Proveedor Test', rif='J-11111111-1',
            telefono='0000', direccion='N/A',
        )

    def crear_producto(self, cantidad=0, vencido=0):
        return Inventario.objects.create(
            codigo_producto='P1', nombre_producto='Producto 1',
            cantidad=cantidad, cantidad_vencido=vencido, costo_actual=1,
            stock_minimo=0, stock_maximo=100,
        )


class SalidaViewTest(BaseInventarioTest):
    def _post_salida(self, producto, cantidad):
        return self.client.post(reverse('movimientos.salida_procesar'), {
            'producto_id[]': [producto.id_producto],
            'unidad_empaque[]': ['UNIDAD'],
            'cant_empaques[]': [cantidad],
            'total_unidades[]': [cantidad],
            'cant_por_empaque[]': [1],
        })

    def test_salida_descuenta_stock(self):
        p = self.crear_producto(cantidad=10)
        resp = self._post_salida(p, 5)
        self.assertRedirects(resp, reverse('movimientos.historial_salidas'))
        p.refresh_from_db()
        self.assertEqual(p.cantidad, 5)

    def test_salida_insuficiente_no_cambia_stock(self):
        p = self.crear_producto(cantidad=3)
        resp = self._post_salida(p, 5)
        self.assertRedirects(resp, reverse('movimientos.salida'))
        p.refresh_from_db()
        self.assertEqual(p.cantidad, 3)


class EliminarMovimientoTest(BaseInventarioTest):
    def setUp(self):
        super().setUp()
        # El rol Administrador no puede eliminar; se usa Soporte para probar el borrado.
        self.user.perfilusuario.rol = 'soporte'
        self.user.perfilusuario.save()

    def test_eliminar_salida_repone_stock(self):
        p = self.crear_producto(cantidad=5)
        mov = MovimientosInventario.objects.create(
            producto=p, tipo_movimiento='SALIDA', cantidad=5,
        )
        self.client.post(reverse('movimientos.eliminar', args=[mov.id_movimiento]))
        p.refresh_from_db()
        self.assertEqual(p.cantidad, 10)


class AdminNoPuedeEliminarTest(BaseInventarioTest):
    def test_admin_no_puede_eliminar_movimiento(self):
        p = self.crear_producto(cantidad=5)
        mov = MovimientosInventario.objects.create(
            producto=p, tipo_movimiento='SALIDA', cantidad=5,
        )
        resp = self.client.post(reverse('movimientos.eliminar', args=[mov.id_movimiento]))
        self.assertRedirects(resp, reverse('movimientos.index'))
        self.assertTrue(MovimientosInventario.objects.filter(pk=mov.pk).exists())
        p.refresh_from_db()
        self.assertEqual(p.cantidad, 5)


class AjusteCantidadExactaTest(BaseInventarioTest):
    def test_actualiza_cantidad_exacta(self):
        p = self.crear_producto(cantidad=10)
        resp = self.client.post(reverse('inventario.ajuste_cantidad_exacta'), {
            'producto_id': p.id_producto,
            'cantidad': 25,
        })
        self.assertRedirects(resp, reverse('inventario.ajuste_cantidad_exacta'))
        p.refresh_from_db()
        self.assertEqual(p.cantidad, 25)

    def test_rechaza_cantidad_negativa(self):
        p = self.crear_producto(cantidad=10)
        resp = self.client.post(reverse('inventario.ajuste_cantidad_exacta'), {
            'producto_id': p.id_producto,
            'cantidad': -5,
        })
        self.assertRedirects(resp, reverse('inventario.ajuste_cantidad_exacta'))
        p.refresh_from_db()
        self.assertEqual(p.cantidad, 10)


class AjusteMasivoTest(BaseInventarioTest):
    def _crear_producto_extra(self, cantidad=5):
        return Inventario.objects.create(
            codigo_producto='P2', nombre_producto='Producto 2',
            cantidad=cantidad, cantidad_vencido=0, costo_actual=1,
            stock_minimo=0, stock_maximo=100,
        )

    def test_actualiza_varios_productos(self):
        p1 = self.crear_producto(cantidad=10)
        p2 = self._crear_producto_extra(cantidad=5)

        resp = self.client.post(reverse('inventario.ajuste_masivo'), {
            'producto_id[]': [p1.id_producto, p2.id_producto],
            'cantidad[]': ['25', '0'],
        })

        self.assertRedirects(resp, reverse('inventario.ajuste_masivo'))
        p1.refresh_from_db()
        p2.refresh_from_db()
        self.assertEqual(p1.cantidad, 25)
        self.assertEqual(p2.cantidad, 0)

    def test_rechaza_mas_de_100_productos(self):
        p = self.crear_producto(cantidad=10)

        resp = self.client.post(reverse('inventario.ajuste_masivo'), {
            'producto_id[]': [p.id_producto] * 101,
            'cantidad[]': ['1'] * 101,
        })

        self.assertRedirects(resp, reverse('inventario.ajuste_masivo'))
        p.refresh_from_db()
        self.assertEqual(p.cantidad, 10)

