from django.contrib import admin

from .models import (
    AjusteSupervisora,
    Caja,
    CierreCaja,
    Departamento,
    DetalleCierre,
    EgresoGeneral,
    EgresoCierre,
    ImagenCierre,
)


class CajaInline(admin.TabularInline):
    model = Caja
    extra = 0


@admin.register(Departamento)
class DepartamentoAdmin(admin.ModelAdmin):
    list_display = ("nombre", "slug", "orden", "activo")
    list_editable = ("orden", "activo")
    prepopulated_fields = {"slug": ("nombre",)}
    inlines = [CajaInline]


@admin.register(Caja)
class CajaAdmin(admin.ModelAdmin):
    list_display = ("departamento", "numero", "nombre", "activo")
    list_filter = ("departamento", "activo")
    ordering = ("departamento__orden", "numero")


class DetalleCierreInline(admin.TabularInline):
    model = DetalleCierre
    extra = 0
    readonly_fields = ("metodo_pago", "monto_bs", "monto_usd")


class EgresoCierreInline(admin.TabularInline):
    model = EgresoCierre
    extra = 0
    fields = ("tipo", "cedula", "telefono", "banco", "moneda", "monto", "referencia", "imagen")
    readonly_fields = ("tipo", "cedula", "telefono", "banco", "moneda", "monto", "referencia", "imagen")


class ImagenCierreInline(admin.TabularInline):
    model = ImagenCierre
    extra = 0
    fields = ("titulo", "imagen")


class AjusteSupervisoraInline(admin.TabularInline):
    model = AjusteSupervisora
    extra = 0
    readonly_fields = ("usuario", "tipo", "motivo", "detalle", "creado_en")
    can_delete = False

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(CierreCaja)
class CierreCajaAdmin(admin.ModelAdmin):
    list_display = (
        "fecha",
        "turno",
        "caja",
        "nombre_cajera",
        "total_bs",
        "total_usd",
        "cuadre_si_no",
        "usuario",
        "fecha_registro",
    )
    list_filter = ("fecha", "turno", "caja__departamento", "cuadre_si_no")
    search_fields = ("nombre_cajera",)
    date_hierarchy = "fecha"
    inlines = [DetalleCierreInline, EgresoCierreInline, ImagenCierreInline, AjusteSupervisoraInline]
    readonly_fields = ("total_bs", "total_usd", "usuario", "fecha_registro")


@admin.register(EgresoGeneral)
class EgresoGeneralAdmin(admin.ModelAdmin):
    list_display = (
        "fecha_registro",
        "tipo",
        "motivo",
        "cedula",
        "banco",
        "moneda",
        "monto",
        "usuario",
    )
    list_filter = ("tipo", "moneda", "banco", "fecha_registro")
    search_fields = ("motivo", "cedula", "telefono", "referencia")
    date_hierarchy = "fecha_registro"
    readonly_fields = ("fecha_registro", "usuario")


@admin.register(AjusteSupervisora)
class AjusteSupervisoraAdmin(admin.ModelAdmin):
    list_display = ("creado_en", "cierre", "usuario", "tipo", "motivo")
    list_filter = ("tipo", "creado_en", "usuario")
    search_fields = ("motivo", "detalle", "usuario__username")
    date_hierarchy = "creado_en"
    readonly_fields = ("cierre", "usuario", "tipo", "motivo", "detalle", "creado_en")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
