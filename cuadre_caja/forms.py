from decimal import Decimal

from django import forms
from django.utils import timezone
from django.utils.text import slugify

from .models import (
    Caja,
    CierreCaja,
    Departamento,
    EgresoGeneral,
    EgresoCierre,
    ImagenCierre,
    METODOS_CONFIRMACION_BANCO,
    MONEDA_BS,
    MONEDA_POR_METODO,
    MONEDA_USD,
    MetodoPagoChoices,
    Sucursal,
    TipoSalidaChoices,
    TurnoChoices,
    CierreTransaccion,
)


BANCOS_CHOICES = [
    ("", "Banco"),
    ("Banesco", "Banesco"),
    ("Mercantil", "Mercantil"),
    ("Venezuela", "Venezuela"),
    ("BNC", "BNC"),
    ("Tesoro", "Tesoro"),
]

# Métodos de pago realmente válidos. Se usa para distinguir un método heredado
# (que solo se muestra para no perder la fila) de uno que se puede guardar.
METODOS_PAGO_VALIDOS = {valor for valor, _ in MetodoPagoChoices.choices}


def _conservar_banco_heredado(field, valor):
    """Agrega a las opciones el banco recibido si no está en la lista.

    ``banco`` se guarda como texto libre en la base de datos y los cierres o
    borradores antiguos pueden tener entidades que ya no figuran en
    ``BANCOS_CHOICES``. Sin agregar la opción, el ``<select>`` no puede mostrar
    ese valor: al recuperar un borrador se perdería el banco y, si el valor se
    reenvía, el formulario quedaría inválido y no dejaría guardar el cierre.
    """
    valor = (valor or "").strip()[:100]
    if not valor:
        return
    if any(valor == opcion for opcion, _ in field.choices):
        return
    field.choices = [*field.choices, (valor, valor)]


class SucursalChoiceField(forms.ModelChoiceField):
    """Muestra el identificador corto junto al nombre de la sucursal."""

    def label_from_instance(self, obj):
        return f"{obj.codigo} · {obj.nombre}"


class DepartamentoChoiceField(forms.ModelChoiceField):
    """Muestra el departamento junto a su sucursal para evitar ambigüedad."""

    def label_from_instance(self, obj):
        if obj.sucursal_id:
            return f"{obj.nombre} — {obj.sucursal.codigo} {obj.sucursal.nombre}"
        return obj.nombre


class CajaChoiceField(forms.ModelChoiceField):
    """Muestra la caja con su sucursal y departamento."""

    def label_from_instance(self, obj):
        return (
            f"{obj.nombre} — {obj.departamento.nombre} "
            f"({obj.sucursal.codigo} {obj.sucursal.nombre})"
        )


class DepartamentoForm(forms.ModelForm):
    """Registro y edición de un departamento dentro de una sucursal."""

    slug = forms.SlugField(
        label="Identificador",
        required=False,
        max_length=60,
        help_text="Si lo dejas vacío se genera desde el nombre.",
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "supermercado",
            }
        ),
    )

    class Meta:
        model = Departamento
        fields = ["sucursal", "nombre", "slug", "orden", "activo"]
        widgets = {
            "sucursal": forms.Select(attrs={"class": "form-select"}),
            "nombre": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Nombre del departamento",
                }
            ),
            "orden": forms.NumberInput(
                attrs={
                    "class": "form-control",
                    "min": "0",
                    "placeholder": "0",
                }
            ),
            "activo": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def __init__(self, *args, sucursales=None, sucursal_fija=None, **kwargs):
        super().__init__(*args, **kwargs)
        sucursales_qs = (
            sucursales
            if sucursales is not None
            else Sucursal.objects.filter(activo=True)
        )
        self.fields["sucursal"].queryset = sucursales_qs
        if sucursal_fija:
            self.fields["sucursal"].queryset = Sucursal.objects.filter(
                pk=sucursal_fija.pk
            )
            self.fields["sucursal"].initial = sucursal_fija
            self.fields["sucursal"].disabled = True
        elif not self.is_bound and sucursales_qs.count() == 1:
            self.fields["sucursal"].initial = sucursales_qs.first()

    def clean_slug(self):
        slug = (self.cleaned_data.get("slug") or "").strip()
        if not slug:
            slug = slugify(self.cleaned_data.get("nombre", ""))
        if not slug:
            raise forms.ValidationError("Indica un identificador para el departamento.")

        sucursal = self.cleaned_data.get("sucursal")
        existentes = Departamento.objects.filter(sucursal=sucursal, slug=slug)
        if self.instance.pk:
            existentes = existentes.exclude(pk=self.instance.pk)
        if existentes.exists():
            raise forms.ValidationError(
                "Ya existe un departamento con ese identificador en esta sucursal."
            )
        return slug

    def clean(self):
        cleaned = super().clean()
        sucursal = cleaned.get("sucursal")
        nombre = (cleaned.get("nombre") or "").strip()
        if sucursal and nombre:
            existentes = Departamento.objects.filter(
                sucursal=sucursal, nombre__iexact=nombre
            )
            if self.instance.pk:
                existentes = existentes.exclude(pk=self.instance.pk)
            if existentes.exists():
                self.add_error(
                    "nombre",
                    "Ya existe un departamento con ese nombre en esta sucursal.",
                )
        return cleaned


class CajaForm(forms.ModelForm):
    """Registro de una caja dentro de un departamento."""

    class Meta:
        model = Caja
        fields = ["nombre", "numero", "activo"]
        widgets = {
            "nombre": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Nombre de la caja",
                }
            ),
            "numero": forms.NumberInput(
                attrs={
                    "class": "form-control",
                    "min": "1",
                    "placeholder": "1",
                }
            ),
            "activo": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }

    def __init__(self, *args, departamento=None, **kwargs):
        self.departamento = departamento
        super().__init__(*args, **kwargs)
        if departamento and not self.instance.pk and not self.initial.get("numero"):
            ultimo = (
                Caja.objects.filter(departamento=departamento)
                .order_by("-numero")
                .values_list("numero", flat=True)
                .first()
            )
            self.initial["numero"] = (ultimo or 0) + 1

    def clean_numero(self):
        numero = self.cleaned_data.get("numero")
        sucursal = (
            self.departamento.sucursal
            if self.departamento
            else self.instance.sucursal
        )
        if self.departamento and numero and sucursal:
            existentes = Caja.objects.filter(
                sucursal=sucursal,
                departamento=self.departamento,
                numero=numero,
            )
            if self.instance.pk:
                existentes = existentes.exclude(pk=self.instance.pk)
            if existentes.exists():
                raise forms.ValidationError(
                    "Ya existe una caja con ese número en esta sucursal y departamento."
                )
        return numero


class SucursalForm(forms.ModelForm):
    """Registro y edición de una sucursal."""

    class Meta:
        model = Sucursal
        fields = ["codigo", "nombre", "direccion", "orden", "activo"]
        widgets = {
            "codigo": forms.TextInput(
                attrs={
                    "class": "form-control text-uppercase",
                    "placeholder": "S01",
                    "maxlength": "10",
                }
            ),
            "nombre": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Nombre de la sucursal",
                }
            ),
            "direccion": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Dirección (opcional)",
                }
            ),
            "orden": forms.NumberInput(
                attrs={"class": "form-control", "min": "0", "placeholder": "0"}
            ),
            "activo": forms.CheckboxInput(attrs={"class": "form-check-input"}),
        }
        error_messages = {
            "codigo": {
                "unique": "Ya existe una sede con ese código.",
            },
            "nombre": {
                "unique": "Ya existe una sede con ese nombre.",
            },
        }

    def clean_codigo(self):
        codigo = "".join((self.cleaned_data.get("codigo") or "").split()).upper()
        if not codigo:
            raise forms.ValidationError("El código de la sede no puede quedar vacío.")
        return codigo


class CierreCajaForm(forms.ModelForm):
    """Registro del cierre diario: datos generales y montos por método."""

    class Meta:
        model = CierreCaja
        fields = ["turno", "nombre_cajera", "tasa", "fondo_caja_bs", "observaciones"]
        widgets = {
            "turno": forms.Select(attrs={"class": "form-select"}),
            "nombre_cajera": forms.TextInput(
                attrs={
                    "class": "form-control",
                    "placeholder": "Nombre y apellido de la cajera",
                }
            ),
            "tasa": forms.NumberInput(
                attrs={
                    "class": "form-control",
                    "step": "0.01",
                    "min": "0",
                    "placeholder": "0.00",
                }
            ),
            "fondo_caja_bs": forms.NumberInput(
                attrs={
                    "class": "form-control",
                    "step": "0.01",
                    "min": "0",
                    "placeholder": "0.00",
                }
            ),
            "observaciones": forms.Textarea(
                attrs={
                    "class": "form-control",
                    "rows": 3,
                    "placeholder": "Novedades, faltantes, observaciones...",
                }
            ),
        }
        labels = {
            "turno": "Turno",
            "nombre_cajera": "Nombre de la cajera",
            "tasa": "Tasa del día (Bs por USD)",
            "fondo_caja_bs": "Fondo de caja (Bs)",
            "observaciones": "Observaciones",
        }

    def __init__(self, *args, caja=None, turno=None, **kwargs):
        self.caja = caja
        self.turno_fijo = turno if turno in dict(TurnoChoices.choices) else None
        super().__init__(*args, **kwargs)

        # La fecha no se elige: se toma del servidor al momento de registrar.
        self.fecha = self.instance.fecha if self.instance.pk else timezone.localdate()

        if self.turno_fijo:
            # El turno viene fijado desde el botón AM/PM del departamento.
            self.fields["turno"].widget = forms.HiddenInput()
            self.fields["turno"].initial = self.turno_fijo
        elif not self.is_bound:
            # Inicializar turno
            self.fields["turno"].initial = (
                TurnoChoices.AM if timezone.localtime().hour < 12 else TurnoChoices.PM
            )

        self.fields["fondo_caja_bs"].required = False
        self.fields["fondo_caja_bs"].initial = self.fields["fondo_caja_bs"].initial or 0

        for valor, etiqueta in MetodoPagoChoices.choices:
            moneda = MONEDA_POR_METODO[valor]
            simbolo = "USD" if moneda == MONEDA_USD else "Bs"
            self.fields[f"monto_{valor}"] = forms.DecimalField(
                label=f"{etiqueta} ({simbolo})",
                required=False,
                # Solo se muestran; el total real se calcula con las
                # transacciones. Se deja holgado para que un total grande no
                # invalide el cierre por un límite de dígitos.
                max_digits=20,
                decimal_places=2,
                min_value=0,
                initial=0,
                widget=forms.NumberInput(
                    attrs={
                        "class": "form-control form-control-sm text-end monto-cierre",
                        "step": "0.01",
                        "min": "0",
                        "placeholder": "0.00",
                        "data-moneda": moneda.lower(),
                        "data-metodo": valor,
                        "readonly": True,
                    }
                ),
            )

    def clean_tasa(self):
        tasa = self.cleaned_data.get("tasa")
        if tasa is not None and tasa < 0:
            raise forms.ValidationError("La tasa no puede ser negativa.")
        return tasa

    def clean_fondo_caja_bs(self):
        fondo = self.cleaned_data.get("fondo_caja_bs")
        if fondo in (None, ""):
            return 0
        if fondo < 0:
            raise forms.ValidationError("El fondo de caja no puede ser negativo.")
        return fondo

    def clean(self):
        cleaned_data = super().clean()
        fecha = self.fecha
        turno = cleaned_data.get("turno")

        # Si el turno fue fijado por el botón AM/PM, ese es el turno del cierre.
        if self.turno_fijo:
            turno = self.turno_fijo
            cleaned_data["turno"] = turno

        if self.caja and fecha and turno:
            existentes = CierreCaja.objects.filter(
                caja=self.caja,
                fecha=fecha,
                turno=turno,
            )
            if self.instance.pk:
                existentes = existentes.exclude(pk=self.instance.pk)
            if existentes.exists():
                raise forms.ValidationError(
                    f"Ya existe un cierre para {self.caja.nombre} el "
                    f"{fecha:%d/%m/%Y} en el turno {turno}."
                )

        return cleaned_data

    def montos_por_metodo(self):
        """Devuelve {metodo: {'bs': Decimal, 'usd': Decimal}} según su moneda."""
        montos = {}
        for valor, _ in MetodoPagoChoices.choices:
            monto = self.cleaned_data.get(f"monto_{valor}") or Decimal("0.00")
            if MONEDA_POR_METODO[valor] == MONEDA_USD:
                montos[valor] = {"bs": Decimal("0.00"), "usd": monto}
            else:
                montos[valor] = {"bs": monto, "usd": Decimal("0.00")}
        return montos


class EgresoCierreForm(forms.ModelForm):
    """Fila de movimiento dentro del cierre: solo vuelto de caja."""

    tipo = forms.ChoiceField(
        label="Tipo",
        required=False,
        choices=[
            ("", "Tipo"),
            (TipoSalidaChoices.EGRESO, "Vuelto de caja"),
            (TipoSalidaChoices.FONDO, "Fondo"),
        ],
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )
    cedula = forms.CharField(
        label="Cédula",
        required=False,
        max_length=20,
        widget=forms.TextInput(
            attrs={
                "class": "form-control form-control-sm",
                "placeholder": "V-12345678",
            }
        ),
    )
    telefono = forms.CharField(
        label="Teléfono",
        required=False,
        max_length=30,
        widget=forms.TextInput(
            attrs={
                "class": "form-control form-control-sm",
                "placeholder": "0414-1234567",
            }
        ),
    )
    banco = forms.ChoiceField(
        label="Banco",
        required=False,
        choices=BANCOS_CHOICES,
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )
    moneda = forms.ChoiceField(
        label="Moneda",
        required=False,
        choices=[
            ("", "Moneda"),
            (MONEDA_BS, "Bolívares (Bs)"),
            (MONEDA_USD, "Dólares (USD)"),
        ],
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )
    monto = forms.DecimalField(
        label="Monto",
        required=False,
        max_digits=14,
        decimal_places=2,
        min_value=0,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control form-control-sm text-end",
                "step": "0.01",
                "min": "0",
                "placeholder": "0.00",
            }
        ),
    )
    referencia = forms.CharField(
        label="Referencia",
        required=False,
        max_length=100,
        widget=forms.TextInput(
            attrs={
                "class": "form-control form-control-sm",
                "placeholder": "Nro. de referencia",
                "inputmode": "numeric",
                "pattern": "[0-9]*",
                "oninput": "this.value = this.value.replace(/\\D/g, '')",
            }
        ),
    )
    motivo = forms.CharField(
        label="Motivo",
        required=False,
        max_length=200,
        widget=forms.TextInput(
            attrs={
                "class": "form-control form-control-sm",
                "placeholder": "Motivo del vuelto",
            }
        ),
    )
    imagen = forms.ImageField(
        label="Imagen",
        required=False,
        widget=forms.ClearableFileInput(
            attrs={"class": "form-control form-control-sm", "accept": "image/*"}
        ),
    )

    class Meta:
        model = EgresoCierre
        fields = [
            "tipo",
            "cedula",
            "telefono",
            "banco",
            "moneda",
            "monto",
            "referencia",
            "motivo",
            "confirmado_por",
            "imagen",
        ]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        banco = (
            self.data.get(self.add_prefix("banco"))
            if self.is_bound
            else (self.initial.get("banco") or getattr(self.instance, "banco", ""))
        )
        _conservar_banco_heredado(self.fields["banco"], banco)

        # "Confirmado por" usa la lista de supervisoras. Se conserva cualquier
        # nombre heredado que ya no esté en la lista para no perderlo.
        sup_actual = (
            self.data.get(self.add_prefix("confirmado_por"))
            if self.is_bound
            else (
                self.initial.get("confirmado_por")
                or getattr(self.instance, "confirmado_por", "")
            )
        )
        sup_actual = (sup_actual or "").strip()
        choices_sup = list(SUPERVISORA_CONFIRMACION_CHOICES)
        if sup_actual and sup_actual not in dict(choices_sup):
            choices_sup.append((sup_actual, sup_actual))
        self.fields["confirmado_por"] = forms.ChoiceField(
            label="Confirmado por",
            required=False,
            choices=choices_sup,
            initial="",
            widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
        )
        if not self.is_bound:
            self.initial["confirmado_por"] = sup_actual

    def has_changed(self):
        """Ignora las filas vacías: tipo y moneda viajan ocultos en todas ellas."""
        if not self.is_bound:
            return False
        if self.files.get(self.add_prefix("imagen")):
            return True
        if any(
            (self.data.get(self.add_prefix(campo)) or "").strip()
            for campo in (
                "cedula",
                "telefono",
                "banco",
                "monto",
                "referencia",
                "motivo",
            )
        ):
            return True
        # Solo cuentan tipo/moneda si son distintos de los valores por defecto
        # (así se conservan las filas marcadas para corregir).
        tipo = (self.data.get(self.add_prefix("tipo")) or "").strip()
        moneda = (self.data.get(self.add_prefix("moneda")) or "").strip()
        if tipo and tipo not in dict(self.fields["tipo"].choices):
            return True
        return bool(moneda and moneda != MONEDA_BS)

    def clean_monto(self):
        # Un movimiento parcial puede no traer monto. La columna no acepta NULL,
        # así que se guarda el mismo valor por defecto del modelo (0).
        monto = self.cleaned_data.get("monto")
        return monto if monto is not None else Decimal("0")

    def clean(self):
        # Los movimientos pueden quedar vacíos o a medias: solo se exige que
        # los valores escritos sean válidos (por ejemplo, la referencia numérica).
        return super().clean()

    def clean_referencia(self):
        ref = (self.cleaned_data.get("referencia") or "").strip()
        if ref and not ref.isdigit():
            raise forms.ValidationError("La referencia solo puede contener números.")
        return ref


EgresoCierreFormSet = forms.inlineformset_factory(
    CierreCaja,
    EgresoCierre,
    form=EgresoCierreForm,
    extra=1,
    max_num=1000,
    can_delete=True,
    min_num=0,
    validate_min=False,
)


class EgresoCierreAjusteForm(EgresoCierreForm):
    """Fila editable de movimiento (egreso o salida) en el ajuste de cierre."""

    TIPOS_AJUSTE_CHOICES = [
        (TipoSalidaChoices.EGRESO, "Vuelto de caja (Egreso)"),
        (TipoSalidaChoices.FONDO, "Fondo"),
        (TipoSalidaChoices.DEVOLUCION, "Salida"),
    ]
    TIPOS_LABELS = dict(EgresoCierre._meta.get_field("tipo").choices)

    tipo = forms.ChoiceField(
        label="Tipo",
        required=True,
        choices=TIPOS_AJUSTE_CHOICES,
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )
    moneda = forms.ChoiceField(
        label="Moneda",
        required=True,
        choices=[
            (MONEDA_BS, "Bs"),
            (MONEDA_USD, "USD"),
        ],
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        tipo_actual = (
            self.data.get(self.add_prefix("tipo"))
            if self.is_bound
            else (self.initial.get("tipo") or getattr(self.instance, "tipo", ""))
        )
        choices = list(self.TIPOS_AJUSTE_CHOICES)
        if tipo_actual and tipo_actual not in dict(choices):
            choices.append(
                (tipo_actual, self.TIPOS_LABELS.get(tipo_actual, tipo_actual))
            )
        self.fields["tipo"].choices = choices

    def has_changed(self):
        if self.instance and self.instance.pk:
            return super(EgresoCierreForm, self).has_changed()
        return super().has_changed()


EgresoCierreAjusteFormSet = forms.inlineformset_factory(
    CierreCaja,
    EgresoCierre,
    form=EgresoCierreAjusteForm,
    extra=0,
    max_num=1000,
    can_delete=True,
    min_num=0,
    validate_min=False,
)


class EgresoGeneralForm(forms.ModelForm):
    """Registro independiente de un egreso, devolución o abono, con motivo.

    El abono comparte los mismos campos, pero es solamente informativo:
    no se resta de ningún total.
    """

    tipo = forms.ChoiceField(
        label="Tipo",
        required=False,
        choices=[
            ("", "Tipo"),
            (TipoSalidaChoices.EGRESO, "Egreso"),
            (TipoSalidaChoices.DEVOLUCION, "Devolución"),
            (TipoSalidaChoices.ABONO, "Abono"),
        ],
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    cedula = forms.CharField(
        label="Cédula",
        required=False,
        max_length=20,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "V-12345678",
            }
        ),
    )
    telefono = forms.CharField(
        label="Teléfono",
        required=False,
        max_length=30,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "0414-1234567",
            }
        ),
    )
    banco = forms.ChoiceField(
        label="Banco",
        required=False,
        choices=BANCOS_CHOICES,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    moneda = forms.ChoiceField(
        label="Moneda",
        required=False,
        choices=[
            ("", "Moneda"),
            (MONEDA_BS, "Bolívares (Bs)"),
            (MONEDA_USD, "Dólares (USD)"),
        ],
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    monto = forms.DecimalField(
        label="Monto",
        required=False,
        max_digits=14,
        decimal_places=2,
        min_value=0,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control text-end",
                "step": "0.01",
                "min": "0",
                "placeholder": "0.00",
            }
        ),
    )
    tasa_dia = forms.DecimalField(
        label="Tasa del día (Bs/USD)",
        required=False,
        max_digits=12,
        decimal_places=2,
        min_value=0,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control text-end",
                "step": "0.01",
                "min": "0",
                "placeholder": "Tasa del día",
            }
        ),
    )
    referencia = forms.CharField(
        label="Referencia",
        required=False,
        max_length=100,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Nro. de referencia",
                "inputmode": "numeric",
                "pattern": "[0-9]*",
                "oninput": "this.value = this.value.replace(/\\D/g, '')",
            }
        ),
    )
    imagen = forms.ImageField(
        label="Imagen",
        required=False,
        widget=forms.ClearableFileInput(
            attrs={"class": "form-control", "accept": "image/*"}
        ),
    )
    motivo = forms.CharField(
        label="Motivo",
        required=False,
        max_length=200,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Motivo del egreso, devolución o abono",
            }
        ),
    )
    sucursal = SucursalChoiceField(
        label="Sucursal",
        queryset=Sucursal.objects.none(),
        required=False,
        empty_label="Selecciona una sucursal",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    class Meta:
        model = EgresoGeneral
        fields = [
            "sucursal",
            "tipo",
            "cedula",
            "telefono",
            "banco",
            "moneda",
            "monto",
            "tasa_dia",
            "referencia",
            "imagen",
            "motivo",
        ]

    def __init__(self, *args, sucursales=None, sucursal_fija=None, **kwargs):
        super().__init__(*args, **kwargs)
        banco = (
            self.data.get(self.add_prefix("banco"))
            if self.is_bound
            else self.initial.get("banco")
        )
        _conservar_banco_heredado(self.fields["banco"], banco)

        sucursales_qs = (
            sucursales
            if sucursales is not None
            else Sucursal.objects.filter(activo=True)
        )
        self.fields["sucursal"].queryset = sucursales_qs
        if sucursal_fija:
            self.fields["sucursal"].queryset = Sucursal.objects.filter(
                pk=sucursal_fija.pk
            )
            self.fields["sucursal"].initial = sucursal_fija
            self.fields["sucursal"].disabled = True
        elif not self.is_bound and sucursales_qs.count() == 1:
            self.fields["sucursal"].initial = sucursales_qs.first()

    def clean_monto(self):
        monto = self.cleaned_data.get("monto")
        if monto is not None and monto <= 0:
            raise forms.ValidationError("El monto debe ser mayor a cero.")
        return monto

    def clean_referencia(self):
        ref = (self.cleaned_data.get("referencia") or "").strip()
        if ref and not ref.isdigit():
            raise forms.ValidationError("La referencia solo puede contener números.")
        return ref


class EgresoGeneralEditarForm(EgresoGeneralForm):
    """Edición de un egreso independiente con motivo de modificación."""

    motivo_modificacion = forms.CharField(
        label="Motivo de la modificación",
        max_length=300,
        required=True,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Explica por qué se modifica este registro",
                "autofocus": True,
            }
        ),
        help_text="Queda registrado en el historial de modificaciones del egreso.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # En la edición no se permite dejar en blanco datos esenciales.
        for campo in ("sucursal", "tipo", "moneda", "monto", "motivo"):
            self.fields[campo].required = True

    def clean_motivo_modificacion(self):
        motivo = (self.cleaned_data.get("motivo_modificacion") or "").strip()
        if not motivo:
            raise forms.ValidationError("Indica el motivo de la modificación.")
        return motivo


CONFIRMADO_TRANSACCION_CHOICES = [
    ("NO", "No"),
    ("SI", "Sí"),
]
SUPERVISORA_CONFIRMACION_CHOICES = [
    ("", "No confirmado"),
    ("Barbara", "Barbara"),
    ("Maria", "Maria"),
    ("Olimar", "Olimar"),
    ("Roscarlis", "Roscarlis"),
    ("Darling", "Darling"),
]
NOTAS_BANCO_CHOICES = SUPERVISORA_CONFIRMACION_CHOICES
# Se conserva el nombre histórico para las vistas y pruebas existentes.
METODOS_NOTA_BANCO = METODOS_CONFIRMACION_BANCO


class CierreTransaccionForm(forms.ModelForm):
    """Fila de transacción (banco, monto, referencia y notas) dentro del cierre."""

    # Campos que indican que la fila realmente tiene datos capturados por el
    # usuario. El método de pago se descarta porque cada tarjeta lo envía en
    # un campo oculto, aunque la fila esté vacía.
    CAMPOS_DATOS = ("banco", "monto", "ref", "notas")

    metodo_pago = forms.ChoiceField(
        label="Método de pago",
        required=False,
        choices=[("", "Método")] + list(MetodoPagoChoices.choices),
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )
    banco = forms.ChoiceField(
        label="Banco o entidad",
        required=False,
        choices=BANCOS_CHOICES,
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )
    monto = forms.DecimalField(
        label="Monto",
        required=False,
        max_digits=14,
        decimal_places=2,
        min_value=0,
        widget=forms.NumberInput(
            attrs={
                "class": "form-control form-control-sm text-end",
                "step": "0.01",
                "min": "0",
                "placeholder": "0.00",
            }
        ),
    )
    ref = forms.CharField(
        label="Referencia",
        required=False,
        max_length=100,
        widget=forms.TextInput(
            attrs={
                "class": "form-control form-control-sm",
                "placeholder": "Número de referencia",
                "inputmode": "numeric",
                "pattern": "[0-9]*",
                "oninput": "this.value = this.value.replace(/\\D/g, '')",
            }
        ),
    )
    notas = forms.CharField(
        label="Notas",
        required=False,
        widget=forms.TextInput(
            attrs={
                "class": "form-control form-control-sm",
                "placeholder": "Notas adicionales",
            }
        ),
    )

    class Meta:
        model = CierreTransaccion
        fields = [
            "metodo_pago",
            "banco",
            "monto",
            "ref",
            "notas",
            "confirmado_banco",
            "confirmado_por",
        ]

    def __init__(
        self,
        *args,
        puede_editar_notas_banco=True,
        puede_confirmar_banco=False,
        **kwargs,
    ):
        super().__init__(*args, **kwargs)
        # Un borrador puede traer un banco que ya no está en BANCOS_CHOICES.
        # Se agrega como opción para no perderlo ni invalidar el cierre.
        banco = (
            self.data.get(self.add_prefix("banco"))
            if self.is_bound
            else (self.initial.get("banco") or getattr(self.instance, "banco", ""))
        )
        _conservar_banco_heredado(self.fields["banco"], banco)

        # Igual con un método de pago desconocido: se agrega para que el
        # ``<select>`` pueda mostrarlo y el usuario lo corrija, en lugar de
        # perder la fila que no pasó la validación.
        metodo = (
            self.data.get(self.add_prefix("metodo_pago"))
            if self.is_bound
            else (self.initial.get("metodo_pago") or getattr(self.instance, "metodo_pago", ""))
        )
        metodo = (metodo or "").strip()
        if metodo and metodo not in METODOS_PAGO_VALIDOS:
            self.fields["metodo_pago"].choices = [
                *self.fields["metodo_pago"].choices,
                (metodo, metodo),
            ]

        if not isinstance(self, CierreTransaccionAjusteForm):
            if metodo in METODOS_NOTA_BANCO:
                sup_actual = (
                    self.data.get(self.add_prefix("confirmado_por"))
                    if self.is_bound
                    else (
                        self.initial.get("confirmado_por")
                        or getattr(self.instance, "confirmado_por", "")
                    )
                )
                sup_actual = (sup_actual or "").strip()
                choices_sup = list(SUPERVISORA_CONFIRMACION_CHOICES)
                if sup_actual and sup_actual not in dict(choices_sup):
                    choices_sup.append((sup_actual, sup_actual))
                self.fields["confirmado_por"] = forms.ChoiceField(
                    label="Confirmado por",
                    required=False,
                    disabled=not puede_editar_notas_banco,
                    choices=choices_sup,
                    initial="",
                    widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
                )
                if not self.is_bound:
                    self.initial["confirmado_por"] = sup_actual

                # "Confirmado" (Sí/No) solo lo define admin/soporte. Para el
                # resto de perfiles se muestra de solo lectura con el valor ya
                # guardado y nunca se deriva del nombre de la supervisora.
                conf_actual = (
                    self.data.get(self.add_prefix("confirmado_banco"))
                    if self.is_bound and puede_confirmar_banco
                    else (
                        self.initial.get("confirmado_banco")
                        or getattr(self.instance, "confirmado_banco", "")
                    )
                )
                conf_actual = (conf_actual or "").strip()
                if conf_actual not in {"SI", "NO"}:
                    conf_actual = "NO"
                self.fields["confirmado_banco"] = forms.ChoiceField(
                    label="Confirmado",
                    required=False,
                    disabled=not puede_confirmar_banco,
                    choices=CONFIRMADO_TRANSACCION_CHOICES,
                    initial=conf_actual,
                    widget=forms.Select(
                        attrs={
                            "class": "form-select form-select-sm"
                            + ("" if puede_confirmar_banco else " bg-light")
                        }
                    ),
                )
                if not self.is_bound:
                    self.initial["confirmado_banco"] = conf_actual
            else:
                self.fields.pop("confirmado_banco", None)
                self.fields.pop("confirmado_por", None)

    def _metodo_actual(self):
        if self.is_bound:
            return (self.data.get(self.add_prefix("metodo_pago")) or "").strip()
        return (self.initial.get("metodo_pago") or getattr(self.instance, "metodo_pago", "") or "").strip()

    def _notas_significativas(self, metodo, notas):
        return (notas or "").strip()

    def clean_metodo_pago(self):
        metodo = (self.cleaned_data.get("metodo_pago") or "").strip()
        if metodo and metodo not in METODOS_PAGO_VALIDOS:
            # Se muestra tal cual para poder conservarlo, pero no se permite
            # guardar un cierre con un método de pago inexistente.
            raise forms.ValidationError(
                "Selecciona un método de pago de la lista."
            )
        return metodo

    def has_changed(self):
        """Ignora las filas completamente vacías del formset.

        El método de pago siempre llega (va en un campo oculto por tarjeta),
        así que no cuenta como dato capturado: una fila sin banco, monto,
        referencia ni notas se considera vacía y no se guarda.
        """
        if not self.is_bound:
            return False
        metodo = self._metodo_actual()
        for campo in self.CAMPOS_DATOS:
            valor = (self.data.get(self.add_prefix(campo)) or "").strip()
            if campo == "notas":
                valor = self._notas_significativas(metodo, valor)
            if valor:
                return True
        return False

    def clean(self):
        cleaned_data = super().clean()
        metodo = cleaned_data.get("metodo_pago")
        banco = (cleaned_data.get("banco") or "").strip()
        monto = cleaned_data.get("monto")
        ref = (cleaned_data.get("ref") or "").strip()
        notas = self._notas_significativas(metodo, cleaned_data.get("notas"))

        # Fila vacía: no se valida ni se guarda.
        if not any([banco, monto, ref, notas]):
            return cleaned_data

        if not metodo and not self.has_error("metodo_pago"):
            self.add_error("metodo_pago", "Selecciona un método de pago.")
        if monto is None or monto <= 0:
            self.add_error("monto", "El monto debe ser mayor a cero.")

        if not isinstance(self, CierreTransaccionAjusteForm) and metodo in METODOS_NOTA_BANCO:
            confirmado = (cleaned_data.get("confirmado_banco") or "").strip()
            if confirmado not in {"SI", "NO"}:
                cleaned_data["confirmado_banco"] = "NO"

        return cleaned_data

    def save(self, commit=True):
        instance = super().save(commit=False)
        if commit:
            instance.save()
        return instance

    def clean_ref(self):
        ref = (self.cleaned_data.get("ref") or "").strip()
        if ref and not ref.isdigit():
            raise forms.ValidationError("La referencia solo puede contener números.")
        return ref


CierreTransaccionFormSet = forms.inlineformset_factory(
    CierreCaja,
    CierreTransaccion,
    form=CierreTransaccionForm,
    extra=1,
    max_num=5000,
    can_delete=False,
    min_num=0,
    validate_min=False,
)


class CierreTransaccionAjusteForm(CierreTransaccionForm):
    """Transacción editable desde el ajuste de un cierre ya registrado."""

    confirmado_banco = forms.ChoiceField(
        label="Confirmado por el banco",
        required=False,
        choices=[("", "Sin revisar"), ("SI", "Sí"), ("NO", "No")],
        widget=forms.Select(attrs={"class": "form-select form-select-sm"}),
    )

    class Meta(CierreTransaccionForm.Meta):
        fields = [
            "metodo_pago",
            "banco",
            "monto",
            "ref",
            "notas",
            "confirmado_banco",
        ]

    def __init__(self, *args, puede_confirmar=False, **kwargs):
        super().__init__(*args, **kwargs)
        # La confirmación del banco sigue siendo competencia exclusiva de
        # admin/soporte, también desde el ajuste.
        if not puede_confirmar:
            self.fields.pop("confirmado_banco", None)

    def has_changed(self):
        # Las filas existentes se guardan siempre para no perder cambios en
        # campos que la validación original no considera (confirmación banco).
        if self.instance and self.instance.pk:
            return True
        if super().has_changed():
            return True
        if not self.is_bound:
            return False
        if "confirmado_banco" not in self.fields:
            return False
        return bool((self.data.get(self.add_prefix("confirmado_banco")) or "").strip())

    def clean(self):
        # Las filas ya guardadas pueden venir incompletas del cierre original
        # (monto 0, banco/ref/notas vacíos). Se omite la validación estricta de
        # CierreTransaccionForm para poder editar un solo campo sin que el
        # formulario exija monto > 0 y descarte todo el ajuste.
        cleaned_data = super(CierreTransaccionForm, self).clean()
        if self.instance and self.instance.pk:
            return cleaned_data

        metodo = cleaned_data.get("metodo_pago")
        banco = (cleaned_data.get("banco") or "").strip()
        ref = (cleaned_data.get("ref") or "").strip()
        notas = self._notas_significativas(metodo, cleaned_data.get("notas"))
        monto = cleaned_data.get("monto")
        confirmado = cleaned_data.get("confirmado_banco")
        if not any([banco, ref, notas, monto, confirmado]):
            return cleaned_data
        if not cleaned_data.get("metodo_pago") and not self.has_error("metodo_pago"):
            self.add_error("metodo_pago", "Selecciona un método de pago.")
        if monto is None or monto <= 0:
            self.add_error("monto", "El monto debe ser mayor a cero.")
        return cleaned_data


CierreTransaccionAjusteFormSet = forms.inlineformset_factory(
    CierreCaja,
    CierreTransaccion,
    form=CierreTransaccionAjusteForm,
    extra=len(MetodoPagoChoices.choices),
    max_num=5000,
    can_delete=True,
    min_num=0,
    validate_min=False,
)


class ImagenCierreForm(forms.ModelForm):
    """Imagen adjunta a un cierre, con un título descriptivo."""

    titulo = forms.CharField(
        label="Título",
        required=False,
        max_length=150,
        widget=forms.TextInput(
            attrs={
                "class": "form-control form-control-sm",
                "placeholder": "Título de la imagen",
            }
        ),
    )
    imagen = forms.ImageField(
        label="Imagen",
        required=False,
        widget=forms.ClearableFileInput(
            attrs={"class": "form-control form-control-sm", "accept": "image/*"}
        ),
    )

    class Meta:
        model = ImagenCierre
        fields = ["titulo", "imagen"]

    def has_changed(self):
        """Ignora las filas completamente vacías del formset."""
        if not self.is_bound:
            return False
        titulo = (self.data.get(self.add_prefix("titulo")) or "").strip()
        imagen = self.files.get(self.add_prefix("imagen"))
        return bool(titulo or imagen)

    def clean(self):
        cleaned_data = super().clean()
        titulo = (cleaned_data.get("titulo") or "").strip()
        imagen = cleaned_data.get("imagen")

        if not titulo and not imagen:
            return cleaned_data

        if not titulo:
            self.add_error("titulo", "Indica un título para la imagen.")
        if not imagen:
            self.add_error("imagen", "Selecciona una imagen.")

        return cleaned_data


ImagenCierreFormSet = forms.inlineformset_factory(
    CierreCaja,
    ImagenCierre,
    form=ImagenCierreForm,
    extra=1,
    max_num=5,
    validate_max=True,
    can_delete=True,
    min_num=0,
    validate_min=False,
)


class CierreHistorialFiltroForm(forms.Form):
    sucursal = SucursalChoiceField(
        label="Sucursal",
        queryset=Sucursal.objects.none(),
        required=False,
        empty_label="Todas las sucursales",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    departamento = DepartamentoChoiceField(
        label="Departamento",
        queryset=Departamento.objects.none(),
        required=False,
        empty_label="Todos los departamentos",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    turno = forms.ChoiceField(
        label="Turno",
        required=False,
        choices=[("", "Todos los turnos")] + list(TurnoChoices.choices),
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    cajera = forms.CharField(
        label="Cajera",
        required=False,
        widget=forms.TextInput(
            attrs={"class": "form-control", "placeholder": "Nombre de la cajera"}
        ),
    )
    desde = forms.DateField(
        label="Desde",
        required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
    )
    hasta = forms.DateField(
        label="Hasta",
        required=False,
        widget=forms.DateInput(attrs={"class": "form-control", "type": "date"}),
    )

    def __init__(self, *args, sucursales=None, **kwargs):
        super().__init__(*args, **kwargs)
        sucursales_qs = (
            sucursales
            if sucursales is not None
            else Sucursal.objects.filter(activo=True)
        )
        self.fields["sucursal"].queryset = sucursales_qs
        if sucursales_qs.count() == 1:
            self.fields["sucursal"].initial = sucursales_qs.first()
        self.fields["departamento"].queryset = Departamento.objects.filter(
            activo=True, sucursal__in=sucursales_qs
        ).select_related("sucursal")


class EgresoFiltroForm(forms.Form):
    """Filtros del listado de egresos independientes."""

    sucursal = SucursalChoiceField(
        label="Sucursal",
        queryset=Sucursal.objects.none(),
        required=False,
        empty_label="Todas las sucursales",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    tipo = forms.ChoiceField(
        label="Tipo",
        required=False,
        choices=[("", "Todos los tipos")] + list(TipoSalidaChoices.choices),
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, sucursales=None, **kwargs):
        super().__init__(*args, **kwargs)
        sucursales_qs = (
            sucursales
            if sucursales is not None
            else Sucursal.objects.filter(activo=True)
        )
        self.fields["sucursal"].queryset = sucursales_qs
        if sucursales_qs.count() == 1:
            self.fields["sucursal"].initial = sucursales_qs.first()


class ReporteFiltroForm(forms.Form):
    """Filtros del reporte: periodo, fecha de referencia, departamento, caja y turno."""

    PERIODO_DIA = "DIA"
    PERIODO_SEMANA = "SEMANA"
    PERIODO_MES = "MES"
    PERIODO_ANIO = "ANIO"

    PERIODO_CHOICES = [
        (PERIODO_DIA, "Día"),
        (PERIODO_SEMANA, "Semana"),
        (PERIODO_MES, "Mensual"),
        (PERIODO_ANIO, "Anual"),
    ]

    periodo = forms.ChoiceField(
        label="Periodo",
        choices=PERIODO_CHOICES,
        initial=PERIODO_DIA,
        required=False,
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    fecha = forms.DateField(
        label="Fecha de referencia",
        required=False,
        input_formats=["%Y-%m-%d"],
        widget=forms.DateInput(
            format="%Y-%m-%d",
            attrs={"class": "form-control", "type": "date"},
        ),
    )
    departamento = DepartamentoChoiceField(
        label="Departamento",
        queryset=Departamento.objects.none(),
        required=False,
        empty_label="Todos los departamentos",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    sucursal = SucursalChoiceField(
        label="Sucursal",
        queryset=Sucursal.objects.none(),
        required=False,
        empty_label="Todas las sucursales",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    caja = CajaChoiceField(
        label="Caja",
        queryset=Caja.objects.none(),
        required=False,
        empty_label="Todas las cajas",
        widget=forms.Select(attrs={"class": "form-select"}),
    )
    turno = forms.ChoiceField(
        label="Turno",
        required=False,
        choices=[("", "Todos los turnos")] + list(TurnoChoices.choices),
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, sucursales=None, **kwargs):
        super().__init__(*args, **kwargs)
        sucursales_qs = (
            sucursales
            if sucursales is not None
            else Sucursal.objects.filter(activo=True)
        )
        self.fields["sucursal"].queryset = sucursales_qs
        if sucursales_qs.count() == 1:
            self.fields["sucursal"].initial = sucursales_qs.first()
        self.fields["departamento"].queryset = Departamento.objects.filter(
            activo=True, sucursal__in=sucursales_qs
        ).select_related("sucursal")
        self.fields["caja"].queryset = (
            Caja.objects.filter(activo=True, sucursal__in=sucursales_qs)
            .select_related("departamento", "sucursal")
            .order_by("sucursal__orden", "departamento__orden", "numero")
        )



class AjusteMotivoForm(forms.Form):
    """Formulario de motivo obligatorio para cualquier ajuste de supervisora."""

    motivo = forms.CharField(
        label="Motivo del ajuste",
        max_length=500,
        required=True,
        widget=forms.TextInput(
            attrs={
                "class": "form-control",
                "placeholder": "Describe brevemente el motivo del ajuste (obligatorio)",
                "autofocus": True,
            }
        ),
        error_messages={"required": "El motivo del ajuste es obligatorio."},
    )