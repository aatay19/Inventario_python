from .models import Sucursal
from .permissions import puede_acceder_todas_sucursales

SESION_SUCURSAL = "cuadre_sucursal_id"


class SucursalActivaMiddleware:
    """Carga la sede elegida en el selector para admin/soporte/supervisores.

    Los usuarios normales quedan atados a la sucursal de su perfil, así que la
    sesión solo se respeta para quienes pueden ver todas las sucursales.
    """

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            sucursal_id = request.session.get(SESION_SUCURSAL)
            if sucursal_id and puede_acceder_todas_sucursales(user):
                sucursal = Sucursal.objects.filter(
                    pk=sucursal_id, activo=True
                ).first()
                if sucursal:
                    user.sucursal_activa = sucursal
                else:
                    request.session.pop(SESION_SUCURSAL, None)

        return self.get_response(request)
