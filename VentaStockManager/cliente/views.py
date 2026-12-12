from datetime import timedelta

from dateutil.relativedelta import relativedelta
from auditlog.models import LogEntry
from django.contrib.auth.decorators import user_passes_test

from django.shortcuts import render, get_object_or_404, redirect
from cliente.models import Cliente, MovimientoCuenta, PrecioCliente, latest_sale_seller_username
from django.http import HttpResponse
from django.contrib.auth.models import User
from django.contrib.admin.views.decorators import staff_member_required
from django.views.generic import ListView
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.http import require_POST
from articulo.models import Articulo
from dal import autocomplete
from django.db import models



#Cliente/cliente/ Create your views here.
def filtrar_por_mayor_de_edad(request):
    clientes_mayores = Cliente.objects.filter(edad__gte=18) 
    return HttpResponse(f"Clientes mayores de edad: {''.join(['<p>' + str(cliente) + '</p>' for cliente in clientes_mayores])}")

# Create your views here.
def filtrar_por_menor_de_edad(request):# Create your views here.
    clientes_menores = Cliente.objects.filter(edad__lte=18) 
    return render(request, 'clientes.html', {'clientes': clientes_menores})

def filtrar_por_de_18 (request):# Create your views here.
    clientes_de_18 = Cliente.objects.filter(edad=18) 
    return render(request, 'clientes.html', {'clientes': clientes_de_18})
    
def mostrar_todos_los_clientes(request):
    clientes = Cliente.objects.all()
    return render(request, 'clientes.html', {'clientes': clientes})


def procesar_nuevo_cliente(request):
    # process
    if request.method == 'POST':
        # saco los datos del formulario
        nombre = request.POST.get('nombre')
        apellido = request.POST.get('apellido')
        contrasena = request.POST.get('contrasena')
        cuil = request.POST.get('cuil')
        telefono = request.POST.get('telefono')
        edad = request.POST.get('edad')
        genero = request.POST.get('genero') 
        email = request.POST.get('email')
        # creo el usuario     
        perfil = User(email=email, password=contrasena, username=email)
        perfil.save()
        new_cliente = Cliente(
            nombre=nombre,
            apellido=apellido,
            cuil=cuil,
            telefono=telefono,
            sexo=genero,
            perfil=perfil,
            edad=edad
        )
        try:
            new_cliente.save()
        except ValidationError as e:
            return HttpResponse('error en validadtion de dato.')

    else:
        return render(request, 'formulario_cliente.html')
    
class ClienteAutocomplete(autocomplete.Select2QuerySetView):
    def get_queryset(self):
        if not self.request.user.is_authenticated:
            return Cliente.objects.none()
        if self.q:
            clientes = Cliente.objects.filter(
                models.Q(nombre__icontains=self.q)|
                models.Q(codigo_interno__icontains=self.q) |
                models.Q(apellido__icontains=self.q))
        else:   
            clientes = Cliente.objects.all()
        return clientes
        
# # En tus vistas
# if request.user.has_perm('cliente.puede_acceder_lista_articulos'):
#     # Realiza alguna acción si el usuario tiene el permiso

class ListaArticulosView(ListView):
    model = Articulo
    template_name = 'lista_articulos.html'


@staff_member_required
def extracto_cliente(request, cliente_id):
    """
    Pantalla "extracto del cliente": cronología completa de un cliente
    en un solo lugar — ventas, movimientos de cuenta corriente,
    precios pactados, saldo actual.

    Pensada para responder rápido "¿qué pasó con fulano?" sin saltar
    entre 4 admins distintos. Acceso solo para staff.
    """
    # Lazy import para no romper si venta no está cargada (ej. tests
    # que solo tocan la app cliente).
    from venta.models import Venta

    cliente = get_object_or_404(
        Cliente.all_objects.select_related('cuenta'),
        pk=cliente_id,
    )
    if cliente.merged_into_id:
        url = reverse('cliente_extracto', args=(cliente.merged_into_id,))
        query = request.GET.urlencode()
        return redirect(f'{url}?{query}' if query else url)

    try:
        dias = int(request.GET.get('dias') or '365')
    except ValueError:
        dias = 365

    if dias > 0:
        desde = timezone.now() - timedelta(days=dias)
        desde_date = desde.date()
    else:
        # `?dias=0` = traer todo. Igual lo limitamos a 5 años para
        # no hacer queries pesadas si alguien hace `?dias=99999`.
        desde = timezone.now() - timedelta(days=5 * 365)
        desde_date = desde.date()

    ventas = list(
        Venta.objects
        .filter(cliente=cliente, fecha_compra__gte=desde_date)
        .select_related('pedido', 'vendedor')
        .order_by('-fecha_compra')[:100]
    )

    movimientos = []
    cuenta = getattr(cliente, 'cuenta', None)
    if cuenta:
        movimientos = list(
            cuenta.movimientos
            .filter(created_at__gte=desde)
            .select_related('venta', 'creado_por')
            .order_by('-created_at')[:200]
        )

    # El histórico de cambios de precio pactado vive en auditlog;
    # acá mostramos el estado ACTUAL (precios vigentes con este
    # cliente), que es lo operativamente útil.
    precios_pactados = list(
        PrecioCliente.objects
        .filter(cliente=cliente)
        .select_related('articulo')
        .order_by('-updated_at')[:50]
    )

    contexto = {
        'cliente': cliente,
        'saldo': cliente.saldo,
        'ventas': ventas,
        'movimientos': movimientos,
        'precios_pactados': precios_pactados,
        'dias': dias,
        'opciones_dias': [
            (30, 'Últimos 30 días'),
            (90, 'Últimos 90 días'),
            (365, 'Último año'),
            (0, 'Todo (hasta 5 años)'),
        ],
    }
    return render(request, 'cliente/extracto.html', contexto)

 

@user_passes_test(lambda user: user.is_superuser, login_url='/admin/login/')
def clientes_nuevos(request):
    """Show and export clients created during the configurable recent period."""
    from configuracion.models import get_config
    from django.core.paginator import Paginator

    config = get_config()
    meses = max(config.clientes_nuevos_meses, 1)
    ahora = timezone.now()
    desde = ahora - relativedelta(months=meses)

    altas = (
        LogEntry.objects.get_for_model(Cliente)
        .filter(action=LogEntry.Action.CREATE, timestamp__gte=desde)
        .select_related('actor', 'actor__vendedor')
        .order_by('-timestamp')
    )
    alta_por_cliente = {}
    for entrada in altas:
        alta_por_cliente.setdefault(str(entrada.object_pk), entrada)

    clientes = (
        Cliente.objects
        .filter(
            pk__in=list(alta_por_cliente.keys()),
            new_client_reviewed=False,
        )
        .select_related('creado_por', 'creado_por__vendedor')
        .annotate(latest_sale_seller=latest_sale_seller_username('pk'))
    )
    cliente_por_id = {str(cliente.pk): cliente for cliente in clientes}
    filas = [
        {
            'cliente': cliente_por_id[object_pk],
            'creado_en': entrada.timestamp,
            'creator_name': cliente_por_id[object_pk].creator_display_name(entrada.actor),
        }
        for object_pk, entrada in alta_por_cliente.items()
        if object_pk in cliente_por_id
    ]

    page_obj = Paginator(filas, 50).get_page(request.GET.get('page'))
    exportar = request.GET.get('export')
    if exportar in ('page', 'all'):
        filas_exportar = page_obj.object_list if exportar == 'page' else filas
        tarjetas = []

        def escapar_vcard(valor):
            return (
                str(valor or '')
                .replace('\\', '\\\\')
                .replace('\r\n', '\\n')
                .replace('\r', '\\n')
                .replace('\n', '\\n')
                .replace(',', '\\,')
                .replace(';', '\\;')
            )

        def normalizar_numero(valor):
            valor = str(valor or '').strip()
            numero = ''.join(caracter for caracter in valor if caracter.isdigit())
            if not numero or numero in ('0', '00000000'):
                return ''
            return ('+' if valor.startswith('+') else '') + numero

        for fila in filas_exportar:
            cliente = fila['cliente']
            nombre = escapar_vcard(f'{cliente.nombre} {cliente.apellido}'.strip())
            numeros = []
            for valor in (cliente.telefono, cliente.whatsapp_number):
                numero = normalizar_numero(valor)
                if numero and numero not in numeros:
                    numeros.append(numero)
            if not numeros:
                continue

            tarjeta = [
                'BEGIN:VCARD',
                'VERSION:3.0',
                f'FN:{nombre}',
                f'N:{escapar_vcard(cliente.apellido)};{escapar_vcard(cliente.nombre)};;;',
            ]
            tarjeta.extend(f'TEL;TYPE=CELL:{numero}' for numero in numeros)
            tarjeta.append('END:VCARD')
            tarjetas.append('\r\n'.join(tarjeta))

        response = HttpResponse(
            '\r\n'.join(tarjetas) + ('\r\n' if tarjetas else ''),
            content_type='text/vcard; charset=utf-8',
        )
        response['Content-Disposition'] = 'attachment; filename="clientes_nuevos.vcf"'
        return response

    return render(request, 'admin/cliente/clientes_nuevos.html', {
        'filas': page_obj.object_list,
        'meses': meses,
        'desde': desde,
        'hasta': ahora,
        'page_obj': page_obj,
        'paginator': page_obj.paginator,
    })


@user_passes_test(lambda user: user.is_superuser, login_url='/admin/login/')
@require_POST
def review_new_client(request, cliente_id):
    """Mark a new-client onboarding record as reviewed and remove it from the inbox."""
    client = get_object_or_404(Cliente, pk=cliente_id)
    Cliente.objects.filter(pk=client.pk, new_client_reviewed=False).update(
        new_client_reviewed=True,
        new_client_reviewed_at=timezone.now(),
        new_client_reviewed_by=request.user,
    )

    target = reverse('cliente_clientes_nuevos')
    page = request.POST.get('page')
    if page and page.isdigit():
        target = f'{target}?page={page}'
    return redirect(target)
