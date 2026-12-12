from decimal import Decimal

from django import forms
from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import models
from django.db.models import Sum, Subquery, OuterRef, Value, Count
from django.db.models.functions import Coalesce
from django.http import HttpResponseNotAllowed, HttpResponseRedirect
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from cliente.models import (
    CarteraCliente, Cliente, CuentaCliente, DireccionCliente, MovimientoCuenta, PrecioCliente,
    AlertaClienteInactivo, HorarioAtencionCliente, RutaSemanalCliente,
    latest_sale_seller_username,
)
from cliente.admin_permissions import SuperuserOnlyAdminMixin, StaffFullAccessAdminMixin
from vendedor.models import Vendedor


class ReasignarClientesForm(forms.Form):
    vendedor = forms.ModelChoiceField(
        queryset=Vendedor.objects.none(),
        label='Nuevo vendedor responsable',
        empty_label='Elegir vendedor',
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['vendedor'].queryset = (
            Vendedor.objects.select_related('usuario').order_by('nombre', 'apellido')
        )


class _RegistrarMovimientoBase(forms.ModelForm):
    """
    Base común para los forms de "Registrar pago" y "Registrar deuda".

    UX: el operador piensa en "qué pasó con el cliente" (le pagó o le
    debe más), NO en "número positivo o negativo". Por eso son dos
    forms con labels distintos pero igual estructura. El SIGNO del
    monto lo resuelve el admin en save_model según qué form viste,
    no el operador.
    """

    class Meta:
        model = MovimientoCuenta
        fields = ('cuenta', 'monto', 'descripcion')
        widgets = {
            'monto': forms.NumberInput(attrs={
                'class': 'registrar-pago-input',
                'placeholder': 'Ej. 5000',
                'step': '0.01',
                'min': '0.01',
                'autofocus': 'autofocus',
            }),
            'descripcion': forms.Textarea(attrs={
                'class': 'registrar-pago-input',
                'rows': 2,
            }),
        }

    def clean_monto(self):
        """
        Forzar monto > 0. El operador siempre ingresa POSITIVO, sin
        importar si es pago o deuda. El signo lo aplica el admin
        después según el tipo de form.
        """
        monto = self.cleaned_data.get('monto')
        if monto is None or monto <= 0:
            raise ValidationError(
                'El monto tiene que ser mayor a 0.'
            )
        return monto


class RegistrarPagoForm(_RegistrarMovimientoBase):
    """Form para cargar un pago — cliente trajo plata."""

    class Meta(_RegistrarMovimientoBase.Meta):
        widgets = {
            **_RegistrarMovimientoBase.Meta.widgets,
            'descripcion': forms.Textarea(attrs={
                'class': 'registrar-pago-input',
                'rows': 2,
                'placeholder': 'Ej. Pago en efectivo del 22/05',
            }),
        }
        labels = {
            'cuenta': 'Cliente',
            'monto': 'Monto pagado',
            'descripcion': 'Nota (opcional)',
        }
        help_texts = {
            'cuenta': 'Cliente al que se le acredita el pago.',
            'monto': 'Cuánto pagó el cliente. Ingresá positivo (ej. 5000).',
            'descripcion': 'Ej. "Pago en efectivo del 22/05" o "Transferencia BBVA". Para referencia futura.',
        }


class RegistrarDeudaForm(_RegistrarMovimientoBase):
    """
    Form para cargar una DEUDA manual del cliente.

    Casos típicos:
    - Anular un pago previo que se cargó por error (deuda = monto del pago).
    - Cargar una deuda histórica que no entra como venta (consumo a fiar
      sin facturar, ajuste a favor del kiosko).

    El signo lo aplica MovimientoCuentaAdmin.save_model: monto positivo
    del form → -monto en la DB (resta del saldo del cliente = aumenta
    deuda).
    """

    class Meta(_RegistrarMovimientoBase.Meta):
        widgets = {
            **_RegistrarMovimientoBase.Meta.widgets,
            'descripcion': forms.Textarea(attrs={
                'class': 'registrar-pago-input',
                'rows': 2,
                'placeholder': 'Ej. Consumo a fiar del 22/05',
            }),
        }
        labels = {
            'cuenta': 'Cliente',
            'monto': 'Monto adeudado',
            'descripcion': 'Motivo (opcional)',
        }
        help_texts = {
            'cuenta': 'Cliente al que se le carga la deuda.',
            'monto': 'Cuánto debe el cliente. Ingresá positivo (ej. 5000) — el sistema lo registra como deuda.',
            'descripcion': 'Ej. "Consumo a fiar" o "Anulación pago erróneo del 21/05".',
        }


class WhatsappConfiguradoFilter(admin.SimpleListFilter):
    """
    Filtro para clientes según si tienen `whatsapp_number` cargado o no.

    Útil para limpiar la base: los clientes con `telefono` pero sin
    `whatsapp_number` no van a recibir difusiones, campañas, ni
    auto-respuestas del bot. El badge del header linkea acá con
    `?wa_configurado=falta` preseleccionado.
    """
    title = 'WhatsApp configurado'
    parameter_name = 'wa_configurado'

    def lookups(self, request, model_admin):
        return (
            ('falta', 'Sin WhatsApp (con teléfono cargado)'),
            ('si',    'Con WhatsApp'),
            ('no_aplica', 'Sin teléfono ni WhatsApp'),
        )

    def queryset(self, request, qs):
        v = self.value()
        if v == 'falta':
            # Clientes que tienen un teléfono real (no placeholder) pero
            # no se les normalizó/cargó el whatsapp_number — son los que
            # se pueden "rescatar" con un click.
            return qs.filter(whatsapp_number='').exclude(
                models.Q(telefono__isnull=True) |
                models.Q(telefono='') |
                models.Q(telefono='00000000')
            )
        if v == 'si':
            return qs.exclude(whatsapp_number='')
        if v == 'no_aplica':
            return qs.filter(whatsapp_number='').filter(
                models.Q(telefono__isnull=True) |
                models.Q(telefono='') |
                models.Q(telefono='00000000')
            )
        return qs


class DireccionClienteInline(admin.StackedInline):
    model = DireccionCliente
    extra = 0
    fields = (
        ('etiqueta', 'es_principal', 'confirmada'),
        'direccion_texto',
        ('localidad', 'provincia'),
        ('latitud', 'longitud', 'precision_metros'),
        'referencia',
        'fuente',
    )
    readonly_fields = ('fuente',)


class HorarioAtencionClienteInline(admin.TabularInline):
    model = HorarioAtencionCliente
    extra = 0
    fields = ('dia_semana', 'desde_1', 'hasta_1', 'desde_2', 'hasta_2')
    verbose_name = 'Horario para recibir pedidos'
    verbose_name_plural = 'Horarios para recibir pedidos (hasta dos franjas por día)'


class CarteraClienteAdmin(admin.ModelAdmin):
    """Hace visible la gestión de cartera como una aplicación del admin."""
    icon_name = 'group_add'

    def changelist_view(self, request, extra_context=None):
        from django.shortcuts import redirect
        return redirect('cliente_cartera')

    def has_module_permission(self, request):
        return request.user.is_authenticated and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_authenticated and request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class RutaSemanalClienteAdmin(admin.ModelAdmin):
    """Entrada del menú del admin hacia el planificador semanal."""
    icon_name = 'date_range'

    def changelist_view(self, request, extra_context=None):
        from django.shortcuts import redirect
        return redirect('cliente_rutas_semanales')

    def has_module_permission(self, request):
        return request.user.is_authenticated and request.user.is_superuser

    def has_view_permission(self, request, obj=None):
        return request.user.is_authenticated and request.user.is_superuser

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class ClienteAdmin(StaffFullAccessAdminMixin, admin.ModelAdmin):
    change_list_template = 'admin/cliente/cliente/change_list.html'
    icon_name = "account_circle"
    model = Cliente
    search_fields = ['nombre']
    # `saldo_actual` muestra el saldo coloreado. Verde = a favor del
    # cliente, rojo = el cliente debe. Lo agregamos para que Osvaldo
    # vea de un vistazo quién tiene cuenta corriente abierta.
    # `wa_estado` muestra si el cliente está habilitado para recibir
    # campañas y si tiene número cargado.
    list_display = (
        'nombre_completo',
        'codigo_interno',
        'vendedor_asignado',
        'sugerencia_vendedor',
        'telefono',
        'whatsapp_number',
        'wa_estado',
        'saldo_actual',
        'link_extracto',
    )
    list_filter = (
        'vendedor_asignado',
        'vendedor_sugerido',
        'asignacion_vendedor_confirmada',
        'puede_recibir_whatsapp',
        WhatsappConfiguradoFilter,
    )
    actions = [
        'accion_confirmar_vendedor_sugerido',
        'accion_descartar_vendedor_sugerido',
        'accion_reasignar_vendedor',
        'accion_habilitar_whatsapp',
        'accion_deshabilitar_whatsapp',
    ]
    inlines = (DireccionClienteInline, HorarioAtencionClienteInline)

    def change_view(self, request, object_id, form_url='', extra_context=None):
        if request.method == 'GET' and object_id.isdecimal() and self.has_view_permission(request):
            target_id = Cliente.all_objects.filter(pk=object_id).values_list(
                'merged_into_id', flat=True,
            ).first()
            if target_id:
                return HttpResponseRedirect(reverse('admin:cliente_cliente_change', args=(target_id,)))
        return super().change_view(request, object_id, form_url, extra_context)

    def get_queryset(self, request):
        """
        Annotate del saldo con UN solo query (Subquery + Coalesce) en
        lugar de pegarle 2 queries por cliente al renderizar
        `saldo_actual` (= 200 queries en una página de 100 clientes,
        que era lo que hacía que el primer hit tardara 50s).

        `Coalesce` mete 0 cuando el cliente no tiene movimientos
        todavía (Subquery devuelve NULL en ese caso).
        """
        subq_saldo = (
            MovimientoCuenta.objects
            .filter(cuenta__cliente=OuterRef('pk'))
            .values('cuenta__cliente')
            .annotate(s=Sum('monto'))
            .values('s')
        )
        return (
            super().get_queryset(request)
            .annotate(saldo_anotado=Coalesce(Subquery(subq_saldo), Value(Decimal('0'))))
        )

    def link_extracto(self, obj):
        """Link rápido a la pantalla de extracto del cliente."""
        # La URL real es /clientes/<id>/extracto/ (con `s`) porque
        # cliente.urls cuelga de `clientes/` en el root URLconf.
        return format_html(
            '<a href="/clientes/{}/extracto/" '
            'class="button" style="padding: 2px 8px; background: #2196f3; '
            'color: white; border-radius: 3px; text-decoration: none;">'
            '📊 Extracto</a>',
            obj.id,
        )
    link_extracto.short_description = 'Extracto'

    def get_readonly_fields(self, request, obj=None):
        if not request.user.is_superuser:
            return [
                'direccion',
                'creado_por',
                'vendedor_asignado',
                'vendedor_sugerido',
                'asignacion_vendedor_confirmada',
            ]
        return ['creado_por']

    def get_actions(self, request):
        actions = super().get_actions(request)
        if not request.user.is_superuser:
            actions.pop('accion_confirmar_vendedor_sugerido', None)
            actions.pop('accion_descartar_vendedor_sugerido', None)
            actions.pop('accion_reasignar_vendedor', None)
        return actions

    def save_model(self, request, obj, form, change):
        if not change and not obj.creado_por_id:
            obj.creado_por = request.user
            if not obj.vendedor_asignado_id:
                vendedor_creador = Vendedor.objects.filter(
                    usuario=request.user,
                ).first()
                if vendedor_creador:
                    obj.vendedor_sugerido = vendedor_creador
        if request.user.is_superuser and 'vendedor_asignado' in form.changed_data:
            obj.asignacion_vendedor_confirmada = bool(obj.vendedor_asignado_id)
            if obj.vendedor_asignado_id == obj.vendedor_sugerido_id:
                obj.vendedor_sugerido = None
        super().save_model(request, obj, form, change)

    def sugerencia_vendedor(self, obj):
        if obj.asignacion_vendedor_confirmada:
            return format_html('<span style="color:#2e7d32;">✓ Confirmada</span>')
        if obj.vendedor_sugerido_id:
            origen = (
                'creó el cliente'
                if obj.creado_por_id == obj.vendedor_sugerido.usuario_id
                else 'última venta'
            )
            return format_html(
                '<span style="color:#b45309;">Sugerido: {} ({})</span>',
                obj.vendedor_sugerido.display_name(), origen,
            )
        return format_html('<span style="color:#888;">Sin sugerencia</span>')

    sugerencia_vendedor.short_description = 'Asignación'

    @admin.action(description='Confirmar vendedor sugerido')
    def accion_confirmar_vendedor_sugerido(self, request, queryset):
        pendientes = queryset.filter(
            vendedor_sugerido__isnull=False,
            asignacion_vendedor_confirmada=False,
        )
        cantidad = pendientes.update(
            vendedor_asignado=models.F('vendedor_sugerido'),
            vendedor_sugerido=None,
            asignacion_vendedor_confirmada=True,
        )
        self.message_user(
            request,
            f'{cantidad} cliente(s) quedaron asignados al vendedor sugerido.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Descartar vendedor sugerido')
    def accion_descartar_vendedor_sugerido(self, request, queryset):
        cantidad = queryset.filter(
            asignacion_vendedor_confirmada=False,
        ).update(vendedor_sugerido=None)
        self.message_user(
            request,
            f'{cantidad} sugerencia(s) descartadas.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Reasignar clientes a otro vendedor')
    def accion_reasignar_vendedor(self, request, queryset):
        if not request.user.is_superuser:
            self.message_user(
                request,
                'Solo un administrador puede reasignar clientes.',
                level=messages.ERROR,
            )
            return None

        if request.POST.get('confirmar_reasignacion'):
            form = ReasignarClientesForm(request.POST)
            if form.is_valid():
                vendedor = form.cleaned_data['vendedor']
                cantidad = queryset.update(
                    vendedor_asignado=vendedor,
                    vendedor_sugerido=None,
                    asignacion_vendedor_confirmada=True,
                )
                self.message_user(
                    request,
                    f'{cantidad} cliente(s) reasignados a {vendedor.display_name()}.',
                    level=messages.SUCCESS,
                )
                return None
        else:
            form = ReasignarClientesForm()

        return TemplateResponse(
            request,
            'admin/cliente/cliente/reasignar_vendedor.html',
            {
                **self.admin_site.each_context(request),
                'title': 'Reasignar clientes',
                'clientes': queryset,
                'form': form,
                'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
                'opts': self.model._meta,
            },
        )

    def saldo_actual(self, obj):
        # Usamos el campo anotado por `get_queryset` en vez de
        # `obj.saldo` (que hace 2 queries por fila). En el change
        # view individual el annotate no aplica → fallback al
        # property `.saldo` que sí va a la DB pero solo una vez.
        #
        # Mostramos etiqueta explícita (debe / a favor / al día) al
        # lado del número — accesibilidad y claridad: no depender del
        # color rojo/verde para entender el signo (daltonismo, PDF
        # impreso en B&N, lectura rápida).
        saldo = getattr(obj, 'saldo_anotado', None)
        if saldo is None:
            saldo = obj.saldo
        if saldo == 0:
            return format_html(
                '<span style="color: #888;">$0,00 <em>(al día)</em></span>'
            )
        if saldo > 0:
            return format_html(
                '<span style="color: #2e7d32; font-weight: bold;">'
                '+${} <em style="font-weight: normal;">(a favor)</em></span>',
                f'{saldo:,.2f}',
            )
        return format_html(
            '<span style="color: #c62828; font-weight: bold;">'
            '-${} <em style="font-weight: normal;">(debe)</em></span>',
            f'{abs(saldo):,.2f}',
        )
    saldo_actual.short_description = 'Saldo'
    saldo_actual.admin_order_field = 'saldo_anotado'

    def wa_estado(self, obj):
        """Badge visual del estado de WhatsApp del cliente."""
        if not obj.puede_recibir_whatsapp:
            # Tiene número o no, está deshabilitado igual.
            return format_html(
                '<span style="color: #888; font-size: 11px;">⛔ Deshabilitado</span>'
            )
        if not obj.whatsapp_number:
            # Quiere recibir pero no tiene número cargado.
            return format_html(
                '<span style="color: #c62828; font-size: 11px;">⚠ Sin número</span>'
            )
        # Habilitado y con número: va a recibir campañas.
        return format_html(
            '<span style="color: #2e7d32; font-size: 11px; font-weight: bold;">✓ Habilitado</span>'
        )
    wa_estado.short_description = 'WhatsApp'
    wa_estado.admin_order_field = 'puede_recibir_whatsapp'

    @admin.action(description='Habilitar WhatsApp en clientes seleccionados')
    def accion_habilitar_whatsapp(self, request, queryset):
        n = queryset.update(puede_recibir_whatsapp=True)
        self.message_user(
            request,
            f'{n} clientes habilitados para recibir WhatsApp. '
            f'Ahora aparecerán en las audiencias de campañas.',
            level=messages.SUCCESS,
        )

    @admin.action(description='Deshabilitar WhatsApp en clientes seleccionados')
    def accion_deshabilitar_whatsapp(self, request, queryset):
        n = queryset.update(puede_recibir_whatsapp=False)
        self.message_user(
            request,
            f'{n} clientes deshabilitados. No recibirán más campañas hasta '
            f'que los vuelvan a habilitar.',
            level=messages.WARNING,
        )


class MovimientoCuentaInline(admin.TabularInline):
    """
    Listado de movimientos READ-ONLY dentro del admin de CuentaCliente.

    Antes este inline era editable: el operador podía cambiar el tipo,
    el monto, borrar movimientos enteros con un click. Eso es PELIGROSO
    porque los movimientos son la fuente de verdad del saldo —
    cualquier edit silencioso desbalancea la cuenta.

    Ahora el inline es 100% read-only y compacto. Para registrar un
    PAGO el operador clickea el botón "Registrar pago" que aparece
    arriba (definido como readonly_field en CuentaClienteAdmin), que
    lo lleva al form simplificado de /admin/cliente/movimientocuenta/add/.
    """
    model = MovimientoCuenta
    extra = 0
    max_num = 0  # No mostrar el botón "Agregar movimiento de cuenta adicional"
    can_delete = False  # No checkbox "Eliminar?" en cada fila
    fields = ('fecha_compacta', 'tipo_legible', 'monto_display', 'venta_link', 'descripcion')
    readonly_fields = fields  # Absolutamente todo read-only
    ordering = ('-created_at',)

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        # Necesario False para que NO aparezcan los dropdowns/inputs.
        # Solo el detail standalone admin (también read-only) permite
        # ver el detalle de un movimiento si hace falta.
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def fecha_compacta(self, obj):
        return obj.created_at.strftime('%d/%m/%y %H:%M')
    fecha_compacta.short_description = 'Fecha'

    def tipo_legible(self, obj):
        from django.utils.html import format_html
        icono = {
            'pago': '💰',
            'venta_a_cuenta': '🛒',
            'aplicacion_saldo': '⬇️',
            'excedente_venta': '⬆️',
            'ajuste': '⚙️',
        }.get(obj.tipo, '•')
        return format_html('{} {}', icono, obj.get_tipo_display())
    tipo_legible.short_description = 'Tipo'

    def monto_display(self, obj):
        from django.utils.html import format_html
        if obj.monto > 0:
            return format_html(
                '<span style="color:#2e7d32; font-weight:bold;">+${}</span>',
                f'{obj.monto:,.2f}',
            )
        if obj.monto < 0:
            return format_html(
                '<span style="color:#c62828; font-weight:bold;">-${}</span>',
                f'{abs(obj.monto):,.2f}',
            )
        return format_html('<span style="color:#888;">$0,00</span>')
    monto_display.short_description = 'Monto'

    def venta_link(self, obj):
        from django.utils.html import format_html
        if not obj.venta_id:
            return format_html('<span style="color:#888;">—</span>')
        return format_html(
            '<a href="/admin/venta/venta/{}/change/" style="color:#2563eb;">'
            'Venta #{}</a>',
            obj.venta_id, obj.venta_id,
        )
    venta_link.short_description = 'Venta'


class CuentaClienteAdmin(SuperuserOnlyAdminMixin, admin.ModelAdmin):
    """
    Admin de cuentas corrientes. Lista todas las cuentas con saldo
    actual, y al entrar muestra los movimientos como lista read-only.

    Para registrar un PAGO: click en el botón "💰 Registrar pago" que
    aparece arriba del detalle. Te lleva al form simplificado de
    /admin/cliente/movimientocuenta/add/ con la cuenta preseleccionada.
    """
    icon_name = "account_balance_wallet"
    list_display = ('cliente_nombre', 'saldo_display', 'created_at')
    search_fields = ('cliente__nombre',)
    # `acciones` es un readonly_field method que renderiza los botones
    # "Registrar pago" / "Registrar deuda" como links al add form.
    # Lo ponemos antes del inline para que sea lo PRIMERO que ve el
    # operador cuando entra a la cuenta del cliente.
    readonly_fields = ('cliente', 'created_at', 'saldo_display', 'acciones')
    inlines = [MovimientoCuentaInline]

    class Media:
        # CSS para arreglar el bug visual de los readonly fields donde
        # el label se solapa con el valor (floating label de material).
        # Mismo archivo que el form de pago — reusamos los selectores
        # genéricos por app/model.
        css = {
            'all': ('admin/cliente/movimiento_form.css',),
        }

    def acciones(self, obj):
        """
        Tres botones lado a lado. Apuntan a una pantalla CUSTOM Alpine
        fuera del admin (porque el admin material tiene bugs visuales
        irresolubles con readonly fields e inputs invisibles).

          - 💰 "Registrar pago" (verde): cliente trajo plata.
            URL: /clientes/<id>/movimiento/?modo=pago

          - 🧾 "Registrar deuda" (rojo): cliente debe más (consumo
            a fiar, anulación de pago erróneo, etc.).
            URL: /clientes/<id>/movimiento/?modo=deuda

          - 🎯 "Setear saldo" (indigo): el operador pone el saldo
            objetivo al que quiere dejar al cliente y el sistema
            calcula el ajuste automáticamente. Útil cuando se cobra
            todo a mano y no se quiere pensar en sumas/restas.
            URL: /clientes/<id>/movimiento/?modo=dejar_en

        En los modos pago/deuda el operador ingresa POSITIVO. En
        dejar_en ingresa el saldo objetivo (puede ser negativo si
        cliente sigue debiendo).
        """
        if not obj or not obj.pk:
            return '—'
        cliente_id = obj.cliente_id
        boton_style = (
            'display:inline-block; padding:8px 16px; margin-right:8px; '
            'color:white; border-radius:6px; text-decoration:none; '
            'font-weight:500; margin-bottom:4px;'
        )
        return format_html(
            '<a href="/clientes/{cid}/movimiento/?modo=pago" '
            'style="{style} background:#059669;">💰 Registrar pago</a>'
            '<a href="/clientes/{cid}/movimiento/?modo=deuda" '
            'style="{style} background:#dc2626;">🧾 Registrar deuda</a>'
            '<a href="/clientes/{cid}/movimiento/?modo=dejar_en" '
            'style="{style} background:#4f46e5;">🎯 Setear saldo</a>',
            cid=cliente_id, style=boton_style,
        )
    acciones.short_description = 'Registrar movimiento'

    def get_queryset(self, request):
        """
        Annotate del saldo con UN solo query agregado, igual que en
        ClienteAdmin. Sin esto el list_display llama a `obj.saldo`
        que es una property y dispara aggregate por fila.
        """
        return (
            super().get_queryset(request)
            .filter(cliente__merged_into__isnull=True)
            .select_related('cliente')
            .annotate(
                saldo_anotado=Coalesce(
                    Sum('movimientos__monto'),
                    Value(Decimal('0')),
                )
            )
        )

    def cliente_nombre(self, obj):
        return obj.cliente.nombre_completo()
    cliente_nombre.short_description = 'Cliente'
    cliente_nombre.admin_order_field = 'cliente__nombre'

    def saldo_display(self, obj):
        # Si la fila viene del list_display, tiene el annotate. En
        # change view individual usamos el property como fallback.
        # Mostramos etiqueta explícita (debe / a favor / al día) además
        # del color — el color solo no alcanza (daltonismo, PDF B&N).
        saldo = getattr(obj, 'saldo_anotado', None)
        if saldo is None:
            saldo = obj.saldo
        if saldo == 0:
            return format_html(
                '<span style="color: #888;">$0,00 <em>(al día)</em></span>'
            )
        if saldo > 0:
            return format_html(
                '<span style="color: #2e7d32; font-weight: bold;">'
                '+${} <em style="font-weight: normal;">(a favor)</em></span>',
                f'{saldo:,.2f}',
            )
        return format_html(
            '<span style="color: #c62828; font-weight: bold;">'
            '-${} <em style="font-weight: normal;">(debe)</em></span>',
            f'{abs(saldo):,.2f}',
        )
    saldo_display.short_description = 'Saldo'
    saldo_display.admin_order_field = 'saldo_anotado'


class _ClienteListFilter(admin.SimpleListFilter):
    """
    Filtro por cliente para el listado de movimientos. No usamos el
    autocomplete default del admin porque list_filter con FK directo
    a Cliente listaría los 1100+ clientes en un dropdown gigante,
    cosa que el browser arrastra mal. En su lugar:
      - Mostramos los TOP 30 clientes por cantidad de movimientos
      - El operador igual puede buscar por nombre en search_fields
    """
    title = 'Cliente'
    parameter_name = 'cliente'

    def lookups(self, request, model_admin):
        from django.db.models import Count
        # Top 30 clientes por actividad. Suficiente para el caso
        # típico ("ver movimientos de un cliente frecuente").
        qs = (
            Cliente.objects
            .annotate(n_movs=Count('cuenta__movimientos'))
            .filter(n_movs__gt=0)
            .order_by('-n_movs')[:30]
        )
        return [(c.id, f'{c.nombre_completo()} ({c.n_movs})') for c in qs]

    def queryset(self, request, queryset):
        if self.value():
            return queryset.filter(cuenta__cliente_id=self.value())
        return queryset


class MovimientoCuentaAdmin(SuperuserOnlyAdminMixin, admin.ModelAdmin):
    """
    Listado plano de movimientos — SOLO LECTURA desde el admin.

    Por qué solo lectura: los movimientos son la fuente de verdad del
    saldo. Si el operador edita o borra uno a mano, el saldo se
    desfasa y nadie se entera. Los movimientos los crea SIEMPRE el
    sistema cuando hay venta/pago/devolución. Para registrar un pago
    manual, andá a la pantalla de cuenta corriente del cliente
    (botón "Registrar pago" — próxima feature).

    Útil para auditoría: "¿qué movimientos hubo en este cliente
    entre marzo y abril?". Pero NO para edición.
    """
    icon_name = "swap_horiz"
    # Compacto: fecha corta (sin hora gigante), cliente, tipo legible,
    # monto con color, link a la venta origen. El operador escanea la
    # tabla rápido sin tener que hacer scroll horizontal.
    list_display = (
        'fecha_compacta',
        'cuenta_cliente',
        'tipo_legible',
        'monto_display',
        'venta_link',
    )
    list_filter = (_ClienteListFilter, 'tipo', 'created_at')
    search_fields = ('cuenta__cliente__nombre', 'cuenta__cliente__apellido', 'descripcion')
    readonly_fields = ('created_at', 'creado_por', 'cuenta', 'tipo', 'monto', 'venta', 'descripcion')
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    list_per_page = 30  # Más densidad: el listado es de revisión rápida

    # Permisos:
    #   - ADD permitido: el operador puede registrar pagos a mano
    #     desde acá (cliente paga en efectivo / transferencia / etc.
    #     sin estar asociado a una venta puntual).
    #   - CHANGE prohibido: una vez creado el movimiento, no se edita
    #     a mano. Si hay un error, se carga otro movimiento opuesto
    #     (TIPO_AJUSTE con signo contrario). Esto preserva el audit
    #     trail — auditlog registra creates pero un edit silencioso
    #     puede desbalancear el saldo y confundir.
    #   - DELETE prohibido: idem. Si querés "anular" un pago, cargá
    #     un AJUSTE negativo.
    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    # ---------- Add form simplificado ----------
    # DOS forms posibles según `?modo=` en GET:
    #   - modo=pago (default) → RegistrarPagoForm → tipo=PAGO, monto positivo (a favor del cliente)
    #   - modo=deuda → RegistrarDeudaForm → tipo=AJUSTE, monto negativo (cliente debe más)
    #
    # El operador piensa en "qué pasó", no en signos. Los labels y la
    # lógica de signo viven en el admin/form, no en la cabeza del
    # operador.
    form = RegistrarPagoForm  # default; get_form() lo cambia según ?modo
    fields = ('cuenta', 'monto', 'descripcion')  # solo en add
    raw_id_fields = ('cuenta',)

    class Media:
        # CSS específico que fuerza inputs visibles en este form. Sin
        # esto, material-admin renderiza los inputs con borde transparente
        # y floating labels → en el form de "Registrar pago" el operador
        # ve solo los labels ("Cuenta:", "Monto:") sin nada donde escribir.
        # El CSS arregla bordes, padding, focus state y oculta el floating
        # label que confunde.
        css = {
            'all': ('admin/cliente/movimiento_form.css',),
        }

    def get_form(self, request, obj=None, **kwargs):
        """
        Elegir entre RegistrarPagoForm o RegistrarDeudaForm según el
        query param `?modo=`:
          - modo=pago (default)  → RegistrarPagoForm  → signo positivo en save
          - modo=deuda           → RegistrarDeudaForm → signo NEGATIVO en save

        Los forms ya tienen sus labels y help_text fijos en su Meta.
        save_model() lee el tipo de form (form.__class__) para decidir el
        tipo de movimiento y el signo correcto.
        """
        modo = (request.GET.get('modo') or 'pago').lower()
        if modo == 'deuda':
            self.form = RegistrarDeudaForm
        else:
            self.form = RegistrarPagoForm
        return super().get_form(request, obj, **kwargs)

    def save_model(self, request, obj, form, change):
        """
        Setear tipo + signo del monto según el form usado:

          - RegistrarPagoForm  → tipo=PAGO,   monto SE QUEDA positivo
          - RegistrarDeudaForm → tipo=AJUSTE, monto se INVIERTE a negativo

        En el modelo, monto > 0 = a favor del cliente (paga deuda).
        monto < 0 = cliente debe más (deuda). El operador siempre tipea
        positivo desde el form; el signo lo aplicamos acá.
        """
        from cliente.models import MovimientoCuenta
        if not change:
            obj.creado_por = request.user
            if isinstance(form, RegistrarDeudaForm):
                obj.tipo = MovimientoCuenta.TIPO_AJUSTE
                # Invertir signo: el form pidió positivo, lo guardamos
                # negativo para que reste del saldo del cliente.
                if obj.monto > 0:
                    obj.monto = -obj.monto
            else:
                obj.tipo = MovimientoCuenta.TIPO_PAGO
                # Asegurar positivo (defensivo, el form ya valida).
                if obj.monto < 0:
                    obj.monto = abs(obj.monto)
        super().save_model(request, obj, form, change)

    def fecha_compacta(self, obj):
        """Solo fecha + hora corta (sin segundos ni timezone)."""
        return obj.created_at.strftime('%d/%m/%y %H:%M')
    fecha_compacta.short_description = 'Fecha'
    fecha_compacta.admin_order_field = 'created_at'

    def cuenta_cliente(self, obj):
        return obj.cuenta.cliente.nombre_completo()
    cuenta_cliente.short_description = 'Cliente'
    cuenta_cliente.admin_order_field = 'cuenta__cliente__nombre'

    def tipo_legible(self, obj):
        """`get_tipo_display()` con un ícono según el tipo."""
        label = obj.get_tipo_display()
        # Iconos suaves para distinguir de un vistazo qué tipo de
        # movimiento es. Mejor que solo el texto.
        icono = {
            'PAGO': '💰',
            'VENTA_A_CUENTA': '🛒',
            'APLICACION_SALDO': '⬇️',
            'EXCEDENTE': '⬆️',
            'AJUSTE': '⚙️',
        }.get(obj.tipo, '•')
        return format_html('{} {}', icono, label)
    tipo_legible.short_description = 'Tipo'
    tipo_legible.admin_order_field = 'tipo'

    def monto_display(self, obj):
        """Monto con color: verde si suma al cliente, rojo si resta."""
        if obj.monto > 0:
            return format_html(
                '<span style="color: #2e7d32; font-weight: bold;">+${}</span>',
                f'{obj.monto:,.2f}',
            )
        if obj.monto < 0:
            return format_html(
                '<span style="color: #c62828; font-weight: bold;">-${}</span>',
                f'{abs(obj.monto):,.2f}',
            )
        return format_html('<span style="color: #888;">$0,00</span>')
    monto_display.short_description = 'Monto'
    monto_display.admin_order_field = 'monto'

    def venta_link(self, obj):
        """
        Link directo a la venta origen del movimiento (si tiene una).
        Reemplaza el campo `venta` plano que solo mostraba el ID.
        Crítico para "ver qué venta generó este movimiento" sin tener
        que buscar a mano.
        """
        if not obj.venta_id:
            return format_html('<span style="color:#888;">—</span>')
        return format_html(
            '<a href="/admin/venta/venta/{}/change/" style="color:#2563eb;">'
            'Venta #{}</a>',
            obj.venta_id, obj.venta_id,
        )
    venta_link.short_description = 'Venta'
    venta_link.admin_order_field = 'venta'


class PrecioClienteAdmin(SuperuserOnlyAdminMixin, admin.ModelAdmin):
    """
    Lista plana de precios pactados. Útil para:
      - Ver todos los acuerdos vigentes
      - Borrar a mano cuando un cliente "deja de tener" precio especial
      - Cargar precios pactados desde acá si no surgen de una venta
        (caso: el operador acuerda precio por teléfono sin venta aún)
    """
    icon_name = "local_offer"
    list_display = (
        'cliente_nombre',
        'articulo_nombre',
        'precio_unitario',
        'venta_origen',
        'creado_por',
        'updated_at',
    )
    list_filter = ('updated_at',)
    search_fields = (
        'cliente__nombre',
        'cliente__apellido',
        'articulo__nombre',
        'articulo__codigo',
        'articulo__codigo_interno',
    )
    readonly_fields = ('created_at', 'updated_at', 'creado_por', 'venta_origen')
    raw_id_fields = ('cliente', 'articulo')
    autocomplete_fields = ('cliente',)
    ordering = ('-updated_at',)

    def get_queryset(self, request):
        return super().get_queryset(request).filter(cliente__merged_into__isnull=True)

    def cliente_nombre(self, obj):
        return obj.cliente.nombre_completo()
    cliente_nombre.short_description = 'Cliente'
    cliente_nombre.admin_order_field = 'cliente__nombre'

    def articulo_nombre(self, obj):
        return f'{obj.articulo.codigo_interno or ""} {obj.articulo.nombre}'.strip()
    articulo_nombre.short_description = 'Artículo'

    def save_model(self, request, obj, form, change):
        if not change and obj.creado_por is None:
            obj.creado_por = request.user
        super().save_model(request, obj, form, change)


# ---------------------------------------------------------------------------
# Alertas de clientes inactivos (solo superuser)
# ---------------------------------------------------------------------------
class InactiveReviewStatusFilter(admin.SimpleListFilter):
    title = 'estado'
    parameter_name = 'revisada__exact'

    def lookups(self, request, model_admin):
        return (('0', 'Pendientes'), ('1', 'Revisadas'), ('all', 'Todas'))

    def choices(self, changelist):
        selected = self.value() or '0'
        for value, label in self.lookup_choices:
            yield {
                'selected': selected == value,
                'query_string': changelist.get_query_string({self.parameter_name: value}),
                'display': label,
            }

    def queryset(self, request, queryset):
        if self.value() == 'all':
            return queryset
        return queryset.filter(revisada=self.value() == '1')


class AlertaClienteInactivoAdmin(SuperuserOnlyAdminMixin, admin.ModelAdmin):
    """
    Bandeja de "clientes que dejaron de comprar". Las genera la task
    diaria `cliente.tasks_inactividad`. El operador entra acá para ver
    quién se está "yendo" y recontactarlo. Se autoresuelven cuando el
    cliente vuelve a comprar (ver Venta.save), pero también se pueden
    marcar revisadas a mano desde acá.
    """
    icon_name = 'person_off'
    change_list_template = 'admin/cliente/alertaclienteinactivo/change_list.html'
    list_display = (
        'created_at',
        'cliente_link',
        'created_by_seller',
        'ultima_compra',
        'dias_inactivo',
        'revisada_badge',
        'review_button',
    )
    # Por default solo las pendientes (sin revisar) son las que importan.
    list_filter = (InactiveReviewStatusFilter, 'created_at')
    search_fields = ('cliente__nombre', 'cliente__apellido', 'cliente__telefono')
    readonly_fields = (
        'cliente', 'ultima_compra', 'dias_inactivo',
        'created_at', 'revisada_at', 'revisada_por',
    )
    fields = (
        'cliente',
        ('ultima_compra', 'dias_inactivo'),
        'created_at',
        'revisada',
        ('revisada_at', 'revisada_por'),
    )
    actions = ['accion_marcar_revisadas', 'accion_marcar_no_revisadas']
    date_hierarchy = 'created_at'
    list_select_related = ('cliente', 'cliente__creado_por', 'cliente__creado_por__vendedor')
    ordering = ('-created_at',)

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            latest_sale_seller=latest_sale_seller_username('cliente_id'),
        )

    def get_urls(self):
        custom_urls = [
            path(
                '<int:object_id>/review/',
                self.admin_site.admin_view(self.review_inactive_client),
                name='cliente_alertaclienteinactivo_review',
            ),
        ]
        return custom_urls + super().get_urls()

    def cliente_link(self, obj):
        return format_html(
            '<a href="/clientes/{}/extracto/" target="_blank">{}</a>',
            obj.cliente_id, obj.cliente.nombre_completo(),
        )
    cliente_link.short_description = 'Cliente'
    cliente_link.admin_order_field = 'cliente__nombre'

    def created_by_seller(self, obj):
        creator_name = obj.cliente.creator_display_name()
        if creator_name:
            return creator_name
        if obj.latest_sale_seller:
            return format_html(
                '<span class="latest-sale-seller" '
                'style="display:inline-block;background:#fff1cf;color:#734c00;'
                'border-radius:6px;padding:3px 7px;font-weight:600;">'
                '{} · Última venta</span>',
                obj.latest_sale_seller,
            )
        return 'Sin vendedor registrado'
    created_by_seller.short_description = 'Vendedor'
    created_by_seller.admin_order_field = 'cliente__creado_por__username'

    def revisada_badge(self, obj):
        if obj.revisada:
            return format_html(
                '<span style="color: #2e7d32; font-weight: bold;">✓ revisada</span>'
            )
        return format_html(
            '<span style="color: #c62828; font-weight: bold;">⚠ pendiente</span>'
        )
    revisada_badge.short_description = 'Estado'
    revisada_badge.admin_order_field = 'revisada'

    def review_button(self, obj):
        if obj.revisada:
            return '—'
        review_url = reverse(
            'admin:cliente_alertaclienteinactivo_review',
            args=(obj.pk,),
        )
        return format_html(
            '<button type="submit" form="inactive-client-review-form" '
            'formaction="{}" aria-label="Marcar a {} como revisado" '
            'style="border:0;border-radius:6px;background:#2e7d32;color:#fff;'
            'cursor:pointer;font-weight:600;min-height:36px;padding:8px 12px;">'
            '✓ Revisado</button>',
            review_url,
            obj.cliente.nombre_completo(),
        )
    review_button.short_description = 'Acción'

    def review_inactive_client(self, request, object_id):
        if not self.has_change_permission(request):
            raise PermissionDenied
        if request.method != 'POST':
            return HttpResponseNotAllowed(['POST'])

        alert = get_object_or_404(self.get_queryset(request), pk=object_id)
        AlertaClienteInactivo.objects.filter(pk=alert.pk, revisada=False).update(
            revisada=True,
            revisada_at=timezone.now(),
            revisada_por=request.user,
        )

        self.message_user(
            request,
            'El cliente inactivo fue marcado como revisado.',
            level=messages.SUCCESS,
        )
        changelist_url = reverse('admin:cliente_alertaclienteinactivo_changelist')
        filters = request.POST.get('filters', '')
        return HttpResponseRedirect(f'{changelist_url}?{filters}' if filters else changelist_url)

    def save_model(self, request, obj, form, change):
        # Firmar quién marcó/desmarcó `revisada`.
        if change:
            try:
                anterior = AlertaClienteInactivo.objects.get(pk=obj.pk)
            except AlertaClienteInactivo.DoesNotExist:
                anterior = None
            if anterior and anterior.revisada != obj.revisada:
                if obj.revisada:
                    obj.revisada_at = timezone.now()
                    obj.revisada_por = request.user
                else:
                    obj.revisada_at = None
                    obj.revisada_por = None
        super().save_model(request, obj, form, change)

    @admin.action(description='Marcar seleccionadas como revisadas')
    def accion_marcar_revisadas(self, request, queryset):
        n = queryset.filter(revisada=False).update(
            revisada=True,
            revisada_at=timezone.now(),
            revisada_por=request.user,
        )
        self.message_user(request, f'{n} alertas marcadas como revisadas.', level=messages.SUCCESS)

    @admin.action(description='Marcar seleccionadas como NO revisadas (reabrir)')
    def accion_marcar_no_revisadas(self, request, queryset):
        n = queryset.filter(revisada=True).update(
            revisada=False, revisada_at=None, revisada_por=None,
        )
        self.message_user(request, f'{n} alertas reabiertas.', level=messages.WARNING)
