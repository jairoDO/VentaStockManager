"""
Pantalla custom de Venta (reemplaza la inline del admin).

La pantalla del admin con TabularInline + autocomplete-light estaba
acumulando deuda: extra=12 filas vacías por defecto, lógica de stock
buggy en edits, JS de precio frágil pisado por select2, sin cálculos
en vivo, sin descuentos. En vez de seguir parcheándola, hicimos una
pantalla aparte en Alpine + Tailwind (CDN, sin build step) que habla
con el backend por JSON. El admin se queda solo con list/filtros y
PDF — esa parte ya funciona y no vale la pena reescribirla.

Las vistas API devuelven Decimals como string. Es a propósito: si
los serializamos como float perdemos precisión en cálculos
financieros (0.1 + 0.2 = 0.30000000000000004). Alpine los maneja
como string y para multiplicar/sumar los pasamos a Number en el
template; eso introduce error de punto flotante en el render pero
el cálculo CANÓNICO sigue siendo el del backend al guardar.
"""

from __future__ import annotations

import hashlib
import json
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from functools import wraps
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.cache import cache
from django.db import transaction
from django.db.models import Prefetch, Q
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, render
from django.views.decorators.http import require_GET, require_POST

from articulo.models import Articulo
from cliente.duplicates import matching_existing_clients
from cliente.models import (
    Cliente,
    CuentaCliente,
    DireccionCliente,
    HorarioAtencionCliente,
    MovimientoCuenta,
    PrecioCliente,
)
from vendedor.models import Vendedor, WAREHOUSE_USERNAME
from venta.models import AlertaStock, ArticuloVenta, Pedido, Venta


ZONA_HORARIA_OPERATIVA = ZoneInfo('America/Argentina/Cordoba')


def _fecha_hoy_operativa():
    """Fecha comercial actual, independiente de que el servidor use UTC."""
    return datetime.now(ZONA_HORARIA_OPERATIVA).date()


def _hora_desde_payload(valor, *, campo, errores, obligatoria=False):
    """Normaliza un input HTML time y agrega un error entendible si falla."""
    texto = str(valor or '').strip()
    if not texto:
        if obligatoria:
            errores.append(f'{campo}: completá el horario.')
        return None
    try:
        return time.fromisoformat(texto)
    except (TypeError, ValueError):
        errores.append(f'{campo}: el horario no es válido.')
        return None


def _horario_desde_payload(payload, errores):
    campos_horario = {
        'horario_confirmado', 'horario_desde', 'horario_hasta',
        'horario_2_desde', 'horario_2_hasta',
    }
    if not campos_horario.intersection(payload):
        errores.append(
            'Este formulario quedó desactualizado. Recargá la página para '
            'ver y confirmar el horario de atención.'
        )
        return {
            'desde_1': None,
            'hasta_1': None,
            'desde_2': None,
            'hasta_2': None,
        }

    if not bool(payload.get('horario_confirmado')):
        errores.append('Confirmá el horario de atención para poder guardar la venta.')

    desde_1 = _hora_desde_payload(
        payload.get('horario_desde'), campo='Horario desde', errores=errores,
        obligatoria=True,
    )
    hasta_1 = _hora_desde_payload(
        payload.get('horario_hasta'), campo='Horario hasta', errores=errores,
        obligatoria=True,
    )
    desde_2 = _hora_desde_payload(
        payload.get('horario_2_desde'), campo='Segundo horario desde', errores=errores,
    )
    hasta_2 = _hora_desde_payload(
        payload.get('horario_2_hasta'), campo='Segundo horario hasta', errores=errores,
    )

    if desde_1 and hasta_1 and desde_1 >= hasta_1:
        errores.append('El cierre del primer horario debe ser posterior a la apertura.')
    if bool(desde_2) != bool(hasta_2):
        errores.append('Completá ambos campos del segundo horario o dejalos vacíos.')
    if desde_2 and hasta_2:
        if desde_2 >= hasta_2:
            errores.append('El cierre del segundo horario debe ser posterior a la apertura.')
        elif hasta_1 and desde_2 < hasta_1:
            errores.append('El segundo horario no puede superponerse con el primero.')

    return {
        'desde_1': desde_1,
        'hasta_1': hasta_1,
        'desde_2': desde_2,
        'hasta_2': hasta_2,
    }


def api_login_required(view_func):
    """Devuelve JSON 401 en APIs en vez de redirigir fetch a una página HTML."""
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse(
                {
                    'ok': False,
                    'codigo': 'sesion_vencida',
                    'error': (
                        'Tu sesión venció. Volvé a iniciar sesión y luego '
                        'reintentá; la dirección escrita sigue en pantalla.'
                    ),
                },
                status=401,
            )
        return view_func(request, *args, **kwargs)

    return wrapped


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _vendedor_for_user(user):
    """
    Devuelve el id del Vendedor asociado al User logueado, o None.

    El admin original hacía `get_or_create` y eso terminaba creando
    vendedores fantasmas (uno por cada admin que abría la pantalla,
    aunque nunca cargara una venta). Acá solo leemos: si el user no
    tiene Vendedor, el form muestra el select abierto y el operador
    elige uno manualmente. Crear Vendedores es una acción explícita.
    """
    if not user or not user.is_authenticated:
        return None
    vendedor = Vendedor.objects.filter(usuario=user).only('id').first()
    return vendedor.id if vendedor else None


def _puede_facturar_cualquier_cliente(user):
    """Permiso operativo especial del usuario del mostrador/galpón."""
    if not user or not user.is_authenticated:
        return False
    return (user.username or '').strip().lower() == WAREHOUSE_USERNAME


def _clientes_de_la_cartera(user, queryset=None):
    """Limita la búsqueda de Nueva venta a la cartera del usuario actual."""
    queryset = queryset if queryset is not None else Cliente.objects.all()
    if _puede_facturar_cualquier_cliente(user):
        return queryset
    vendedor_id = _vendedor_for_user(user)
    if not vendedor_id:
        return queryset.none()
    return queryset.filter(vendedor_asignado_id=vendedor_id)


def _direccion_to_dict(direccion: DireccionCliente | None) -> dict | None:
    if not direccion:
        return None
    return {
        'id': direccion.id,
        'etiqueta': direccion.etiqueta,
        'direccion_texto': direccion.direccion_texto,
        'localidad': direccion.localidad,
        'provincia': direccion.provincia,
        'referencia': direccion.referencia,
        'latitud': str(direccion.latitud) if direccion.latitud is not None else '',
        'longitud': str(direccion.longitud) if direccion.longitud is not None else '',
        'precision_metros': direccion.precision_metros,
        'fuente': direccion.fuente,
        'confirmada': direccion.confirmada,
        'es_principal': direccion.es_principal,
        'tiene_coordenadas': direccion.tiene_coordenadas,
    }


def _direccion_principal(cliente: Cliente) -> DireccionCliente | None:
    precargadas = getattr(cliente, '_direcciones_ordenadas', None)
    if precargadas is not None:
        return precargadas[0] if precargadas else None
    return cliente.direcciones.order_by('-es_principal', '-actualizada_en').first()


def _consultar_nominatim(direccion: str, localidad: str, provincia: str) -> list[dict]:
    """Busca una dirección argentina mediante una consulta explícita."""
    partes = [direccion, localidad, provincia, 'Argentina']
    consulta = ', '.join(parte for parte in partes if parte)
    params = urlencode({
        'q': consulta,
        'format': 'jsonv2',
        'addressdetails': 1,
        'limit': 5,
        'countrycodes': 'ar',
        'accept-language': 'es',
    })
    request = Request(
        f'{settings.NOMINATIM_BASE_URL}/search?{params}',
        headers={
            'Accept': 'application/json',
            'User-Agent': settings.NOMINATIM_USER_AGENT,
        },
    )
    with urlopen(request, timeout=8) as response:
        datos = json.loads(response.read().decode('utf-8'))
    if not isinstance(datos, list):
        return []

    resultados = []
    for item in datos[:5]:
        try:
            latitud = Decimal(str(item['lat']))
            longitud = Decimal(str(item['lon']))
        except (InvalidOperation, KeyError, TypeError, ValueError):
            continue
        if not (Decimal('-90') <= latitud <= Decimal('90')):
            continue
        if not (Decimal('-180') <= longitud <= Decimal('180')):
            continue
        address = item.get('address') or {}
        calle = (
            address.get('road')
            or address.get('pedestrian')
            or address.get('residential')
            or address.get('neighbourhood')
            or ''
        )
        numero = address.get('house_number') or ''
        direccion_normalizada = ' '.join(
            parte for parte in (calle, numero) if parte
        ) or direccion
        resultados.append({
            'display_name': item.get('display_name') or consulta,
            'direccion_texto': direccion_normalizada,
            'localidad': (
                address.get('city')
                or address.get('town')
                or address.get('village')
                or address.get('municipality')
                or address.get('county')
                or localidad
            ),
            'provincia': address.get('state') or provincia,
            'latitud': str(latitud),
            'longitud': str(longitud),
        })
    return resultados


def _decimal_or_400(raw, *, field, errores, allow_negative=False):
    """
    Parsea un input a Decimal, agregando el error a `errores` si falla.

    Devolvemos None ante error para que el caller decida si abortar o
    seguir validando otros campos (preferimos mostrarle TODOS los
    errores al operador de una, no uno a uno).
    """
    if raw is None or raw == '':
        return Decimal('0')
    try:
        valor = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        errores.append(f'{field}: valor inválido ({raw!r})')
        return None
    if not allow_negative and valor < 0:
        errores.append(f'{field}: no puede ser negativo')
        return None
    return valor


def _precio_sugerido(articulo: Articulo, cantidad: int) -> Decimal:
    """
    Precio "de lista" según cantidad (minorista vs mayorista).
    NO considera precio pactado por cliente — eso lo resuelve
    `_articulo_to_dict` recibiendo un PrecioCliente como parámetro.

    Si la cantidad iguala o supera el umbral, aplica mayorista. Si
    alguno de los dos precios está en None (puede pasar con datos
    viejos), fallback al otro.
    """
    umbral = articulo.cantidad_por_mayor or 0
    mayorista = articulo.precio_mayorista
    minorista = articulo.precio_minorista
    if cantidad >= umbral and umbral > 0 and mayorista is not None:
        return mayorista
    if minorista is not None:
        return minorista
    return mayorista or Decimal('0')


def _total_venta(venta: Venta) -> Decimal:
    """
    Calcula el total final de una Venta respetando descuentos.
    Wrapper sobre `venta.utils.total_venta` para mantener el nombre
    histórico que ya usaban los callers de este módulo.
    """
    from venta.utils import total_venta as _calc
    return _calc(venta)


def _articulo_to_dict(
    articulo: Articulo,
    cantidad: int,
    pactado: PrecioCliente | None = None,
    precio_lista: dict | None = None,
) -> dict:
    """
    Serializa un Articulo para el JSON del autocomplete.

    Tres precios coexisten en la respuesta (todos como string para no
    perder decimales en el round-trip a JS):

      - `precio_sugerido`: lo que se carga en el input al elegir. Es
        SIEMPRE el precio normal (minorista/mayorista según cantidad).
        Pactado y lista NO auto-cargan — son badges clickeables.

      - `precio_pactado` + `tiene_precio_pactado`: si hay PrecioCliente
        para este par (cliente, artículo). El operador puede hacer
        click en el badge para pisar el sugerido.

      - `precio_lista` + `lista_nombre`: si el artículo está en alguna
        ListaPrecios del cliente. Es el precio EFECTIVO ya con el
        ajuste de la lista aplicado. Mismo patrón: badge clickeable.

    Si coinciden pactado + lista, el front los muestra ambos (badges
    distintos) y el operador elige cuál aplicar.
    """
    precio_default = _precio_sugerido(articulo, cantidad)
    precio_sugerido = precio_default
    tiene_pactado = pactado is not None
    precio_pactado_val = str(pactado.precio_unitario) if pactado is not None else ''

    # Info del precio de lista (si existe). precio_lista viene
    # pre-calculado desde el caller con el ajuste aplicado.
    precio_lista_val = ''
    lista_nombre_val = ''
    if precio_lista:
        precio_lista_val = str(precio_lista.get('precio', ''))
        lista_nombre_val = precio_lista.get('lista_nombre', '')

    return {
        'id': articulo.id,
        'codigo': articulo.codigo or '',
        'codigo_interno': articulo.codigo_interno or '',
        'marca': articulo.marca or '',
        'nombre': articulo.nombre or '',
        'precio_minorista': str(articulo.precio_minorista or 0),
        'precio_mayorista': str(articulo.precio_mayorista or 0),
        # Mantenemos `umbral` como alias semántico en el JSON aunque
        # el campo del modelo es `cantidad_por_mayor`. Es el contrato
        # que pide el front; cambiarlo en el modelo es harina de otro
        # costal.
        'umbral': articulo.cantidad_por_mayor or 0,
        'stock': articulo.stock,
        'precio_sugerido': str(precio_sugerido),
        # Pactado: badge clickeable, NO auto-carga.
        'tiene_precio_pactado': tiene_pactado,
        'precio_pactado': precio_pactado_val,
        # Lista de precios del cliente: badge clickeable, NO auto-carga.
        'tiene_precio_lista': bool(precio_lista),
        'precio_lista': precio_lista_val,
        'lista_nombre': lista_nombre_val,
        # Legacy: el front viejo usaba esto para "lista $X" — ahora
        # coincide con precio_sugerido. Mantengo el nombre por compat.
        'precio_default_sin_acuerdo': str(precio_default),
    }


# ---------------------------------------------------------------------------
# Vistas API
# ---------------------------------------------------------------------------

@login_required
@require_GET
def api_articulos_buscar(request):
    """
    Búsqueda de artículos por nombre/código/marca para el autocomplete.

    Antes filtrábamos `stock > 0` para evitar "vender lo que no hay",
    pero eso ocultaba artículos nuevos (que arrancan con stock=0 al
    crearse desde la grilla) y la mayoría del dump (que se cargó con
    stock=0). El sistema de AlertaStock ya cubre el caso: si una venta
    descuenta stock y queda en negativo, se registra una alerta para
    que el admin reponga. Entonces es mejor MOSTRAR todos los artículos
    en la búsqueda y dejar que el operador decida — el front pone un
    badge "sin stock" para que sea visible.

    Param opcional `cliente_id`: si viene, para cada artículo
    consultamos si hay un PrecioCliente y, en caso afirmativo, el
    `precio_sugerido` que devolvemos es el pactado (en vez del
    minorista/mayorista). El front muestra un badge "precio pactado"
    sobre esos resultados para que el operador se entere.
    """
    q = (request.GET.get('q') or '').strip()
    if len(q) < 2:
        return JsonResponse({'results': []})

    try:
        cantidad = int(request.GET.get('cantidad') or '1')
    except ValueError:
        cantidad = 1
    if cantidad < 1:
        cantidad = 1

    try:
        cliente_id = int(request.GET.get('cliente_id') or '0')
    except ValueError:
        cliente_id = 0

    qs = (
        Articulo.objects
        .filter(
            Q(nombre__icontains=q)
            | Q(codigo__icontains=q)
            | Q(codigo_interno__icontains=q)
            | Q(marca__icontains=q)
        )
        # Orden: primero los que SÍ tienen stock (stock > 0), después
        # los que no. Dentro de cada grupo, por código.
        .order_by('-stock', 'codigo')[:20]
    )
    articulos = list(qs)

    # Si tenemos cliente, traemos en un solo query todos los pactados
    # que apliquen a los artículos del result set (evita N+1 cuando el
    # cliente tiene muchos precios acordados).
    pactados_map: dict[int, PrecioCliente] = {}
    if cliente_id and articulos:
        pactados_qs = PrecioCliente.objects.filter(
            cliente_id=cliente_id,
            articulo_id__in=[a.id for a in articulos],
        )
        pactados_map = {p.articulo_id: p for p in pactados_qs}

    # Además del pactado, buscamos si el cliente tiene listas de
    # precios y si alguno de los artículos del result set está en
    # esas listas. Si lo está, calculamos el precio efectivo (con el
    # ajuste de la lista) y lo serializamos como un badge clickeable
    # paralelo al pactado.
    #
    # Decisión: si el cliente tiene MÚLTIPLES listas, usamos la más
    # reciente (`updated_at` desc). Razón: lo más probable es que la
    # última editada sea la "vigente". Si en el futuro queremos elegir
    # entre varias, el back ya tiene la info — solo cambia la UI.
    lista_info_map: dict[int, dict] = {}
    if cliente_id and articulos:
        try:
            from articulo.models import ListaPrecios, ListaPreciosItem
            from articulo.precios import precio_efectivo, cargar_precios_pactados

            lista_actual = (
                ListaPrecios.objects
                .filter(cliente_id=cliente_id)
                .order_by('-updated_at')
                .first()
            )
            if lista_actual:
                articulo_ids = [a.id for a in articulos]
                items_en_lista = ListaPreciosItem.objects.filter(
                    lista=lista_actual,
                    articulo_id__in=articulo_ids,
                ).values_list('articulo_id', flat=True)
                articulos_en_lista_ids = set(items_en_lista)
                if articulos_en_lista_ids:
                    # Calculamos el precio efectivo de cada artículo
                    # que está en la lista — aplicando el ajuste de
                    # la lista (descuento o aumento). Reusamos el
                    # helper canónico `precio_efectivo` (mismo que el
                    # PDF y la pantalla de listas).
                    cliente_obj = Cliente.objects.get(pk=cliente_id)
                    articulos_en_lista = [
                        a for a in articulos if a.id in articulos_en_lista_ids
                    ]
                    pact_map_para_lista = cargar_precios_pactados(
                        cliente_obj, articulos_en_lista,
                    )
                    for a in articulos_en_lista:
                        p = precio_efectivo(
                            a,
                            cliente_obj,
                            descuento_lista=lista_actual.descuento_porcentaje,
                            precios_pactados_map=pact_map_para_lista,
                            tipo_ajuste=lista_actual.tipo_ajuste,
                        )
                        lista_info_map[a.id] = {
                            'precio': p,
                            'lista_nombre': lista_actual.nombre,
                        }
        except Exception:
            # Defensivo: si articulo no está instalado o algo falla en
            # la integración, no rompemos el autocomplete — solo
            # perdemos el badge de lista para esta búsqueda.
            import logging
            logging.getLogger(__name__).exception(
                'Cargar precio de lista para autocomplete falló'
            )

    return JsonResponse({
        'results': [
            _articulo_to_dict(
                a,
                cantidad,
                pactados_map.get(a.id),
                lista_info_map.get(a.id),
            )
            for a in articulos
        ],
    })


@login_required
@require_POST
def api_cliente_crear(request):
    """
    Crea un Cliente mínimo desde la pantalla de venta nueva.

    Pensado para el caso "el cliente llegó a comprar y no estaba
    cargado". El operador abre el modal "+ Nuevo cliente", carga los
    datos básicos, y el cliente queda disponible en la búsqueda Y
    pre-seleccionado en el form de venta.

    Campos requeridos:
      - nombre: obligatorio.
      - apellido: opcional (default "").

    Campos opcionales:
      - telefono, direccion: ayudan para la cuenta corriente y WhatsApp.

    Devuelve el cliente en el mismo formato que `api_clientes_buscar`
    (id, nombre, direccion, telefono, saldo) para que el front lo
    pueda seleccionar directamente.

    NO crea CuentaCliente — eso queda para la pantalla "Registrar
    pago" si llega a hacer falta (sigue el patrón explícito que ya
    teníamos).
    """
    try:
        payload = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

    nombre = (payload.get('nombre') or '').strip()
    apellido = (payload.get('apellido') or '').strip()
    telefono = (payload.get('telefono') or '').strip()
    direccion = (payload.get('direccion') or '').strip()

    if not nombre:
        return JsonResponse(
            {'ok': False, 'error': 'El nombre es obligatorio.'}, status=400,
        )

    vendedor_id = _vendedor_for_user(request.user)
    if not vendedor_id:
        return JsonResponse(
            {
                'ok': False,
                'error': (
                    'Tu usuario no tiene un perfil de vendedor asociado. '
                    'El administrador debe configurarlo antes de crear clientes.'
                ),
            },
            status=400,
        )

    if payload.get('confirmar_cliente_distinto') is not True:
        matches = matching_existing_clients(
            nombre, apellido, telefono, direccion,
            queryset=_clientes_de_la_cartera(request.user),
        )
        if matches:
            return JsonResponse({
                'ok': False,
                'duplicados': [
                    {
                        'id': match.pk,
                        'nombre': match.nombre_completo(),
                        'direccion': match.direccion or '',
                        'telefono': match.telefono or '',
                        'saldo': str(match.saldo),
                        'direccion_principal': _direccion_to_dict(_direccion_principal(match)),
                        'motivos': reasons,
                    }
                    for match, reasons in matches[:5]
                ],
            }, status=409)

    cliente = Cliente(
        nombre=nombre,
        apellido=apellido or '',
        telefono=telefono or '',
        direccion=direccion or '',
        creado_por=request.user,
        vendedor_asignado_id=vendedor_id,
        asignacion_vendedor_confirmada=True,
    )
    cliente.save()

    direccion_obj = None
    if direccion:
        direccion_obj = DireccionCliente.objects.create(
            cliente=cliente,
            etiqueta='Principal',
            direccion_texto=direccion,
            fuente=DireccionCliente.FUENTE_MANUAL,
            confirmada=False,
            es_principal=True,
        )

    return JsonResponse({
        'ok': True,
        'cliente': {
            'id': cliente.id,
            'nombre': cliente.nombre_completo(),
            'direccion': cliente.direccion or '',
            'telefono': cliente.telefono or '',
            'saldo': '0',
            'direccion_principal': _direccion_to_dict(direccion_obj),
        },
    })


@login_required
@require_GET
def api_clientes_buscar(request):
    """
    Búsqueda de clientes por nombre/apellido/dirección.

    Incluimos `saldo` en la respuesta para que el front no tenga que
    hacer un segundo fetch — la pantalla nueva muestra el saldo en
    cuanto el operador hace click en un resultado.
    """
    q = (request.GET.get('q') or '').strip()
    if len(q) < 2:
        return JsonResponse({'results': []})

    coincidencia = (
        Q(nombre__icontains=q)
        | Q(apellido__icontains=q)
        | Q(direccion__icontains=q)
    )
    base_qs = Cliente.objects.select_related(
        'cuenta', 'vendedor_asignado__usuario',
    ).prefetch_related(Prefetch(
        'direcciones',
        queryset=DireccionCliente.objects.order_by('-es_principal', '-actualizada_en'),
        to_attr='_direcciones_ordenadas',
    ))
    qs = (
        _clientes_de_la_cartera(request.user, base_qs)
        .filter(coincidencia)
        .order_by('nombre', 'apellido')[:20]
    )
    clientes = list(qs)
    buscando_fuera_cartera = False
    acceso_todos_los_clientes = _puede_facturar_cualquier_cliente(request.user)

    # Segunda oportunidad: si no hubo coincidencias en la cartera propia,
    # ofrecemos clientes fuera de la cartera. La reasignación nunca ocurre
    # al seleccionarlos: requiere pulsar explícitamente "Asignarme".
    if not clientes and not acceso_todos_los_clientes:
        buscando_fuera_cartera = True
        vendedor_id = _vendedor_for_user(request.user)
        clientes = list(
            base_qs
            .exclude(vendedor_asignado_id=vendedor_id)
            .filter(coincidencia)
            .order_by('nombre', 'apellido')[:20]
        )

    results = []
    for c in clientes:
        direccion_principal = _direccion_principal(c)
        results.append({
            'id': c.id,
            'nombre': c.nombre_completo(),
            'direccion': c.direccion or '',
            'telefono': c.telefono or '',
            'whatsapp_number': c.whatsapp_number or '',
            'saldo': str(c.saldo),
            'direccion_principal': _direccion_to_dict(direccion_principal),
            'requiere_asignacion': buscando_fuera_cartera,
            'vendedor_actual': (
                c.vendedor_asignado.display_name()
                if c.vendedor_asignado_id else ''
            ),
        })
    return JsonResponse({
        'results': results,
        'buscando_fuera_cartera': buscando_fuera_cartera,
        'acceso_todos_los_clientes': acceso_todos_los_clientes,
    })


@login_required
@require_POST
def api_cliente_asignarme(request, cliente_id):
    """Asigna o reasigna explícitamente un cliente al vendedor logueado."""
    vendedor_id = _vendedor_for_user(request.user)
    if not vendedor_id:
        return JsonResponse({
            'ok': False,
            'error': 'Tu usuario no tiene un perfil de vendedor asociado.',
        }, status=400)

    with transaction.atomic():
        cliente = Cliente.objects.select_for_update().filter(pk=cliente_id).first()
        if not cliente:
            return JsonResponse({'ok': False, 'error': 'Cliente inexistente.'}, status=404)
        vendedor_anterior = cliente.vendedor_asignado
        vendedor_anterior_nombre = (
            vendedor_anterior.display_name() if vendedor_anterior else ''
        )
        cliente.vendedor_asignado_id = vendedor_id
        cliente.vendedor_sugerido = None
        cliente.asignacion_vendedor_confirmada = True
        cliente.save(update_fields=[
            'vendedor_asignado', 'vendedor_sugerido',
            'asignacion_vendedor_confirmada',
        ])

    return JsonResponse({
        'ok': True,
        'cliente_id': cliente.id,
        'vendedor_anterior': vendedor_anterior_nombre,
    })


def _listas_activas_de_cliente(cliente, max_resultados: int = 3) -> list[dict]:
    """
    Devuelve hasta `max_resultados` listas de precios del cliente que
    sean "aplicables" a una venta. Criterio:
      - Tienen al menos 1 item (sino no es realmente una lista).
      - Tienen un `descuento_porcentaje > 0` (sino no aporta nada
        al flujo de venta — el operador no necesita aplicar 0%).
      - Ordenadas por updated_at desc (las más nuevas arriba).

    El front muestra estas listas como botones en un banner; el
    operador decide cuál aplicar (no automático).
    """
    from articulo.models import ListaPrecios
    from django.db.models import Count

    qs = (
        ListaPrecios.objects
        .filter(cliente=cliente, descuento_porcentaje__gt=0)
        .annotate(_n_items=Count('items'))
        .filter(_n_items__gt=0)
        .order_by('-updated_at')[:max_resultados]
    )
    return [
        {
            'id': l.id,
            'nombre': l.nombre,
            'descuento_porcentaje': str(l.descuento_porcentaje),
            'descuento_motivo': l.descuento_motivo,
            'n_items': l._n_items,
        }
        for l in qs
    ]


@login_required
@require_GET
def api_cliente_saldo(request, cliente_id):
    """
    Devuelve el saldo actual del cliente + sus listas vigentes con
    descuento.

    Útil cuando el front quiere refrescar el saldo sin re-buscar (por
    ejemplo después de guardar una venta, o si en edición querés ver
    el saldo "antes" de ese pago). El endpoint de búsqueda ya devuelve
    saldo, pero este permite consultarlo por ID directo sin filtrar.

    `listas_activas` permite que el front muestre un banner ofreciendo
    aplicar el descuento de alguna lista a la venta actual (decisión
    explícita del operador, no automática).
    """
    cliente = get_object_or_404(
        Cliente.objects.select_related('cuenta').prefetch_related(Prefetch(
            'direcciones',
            queryset=DireccionCliente.objects.order_by('-es_principal', '-actualizada_en'),
            to_attr='_direcciones_ordenadas',
        )),
        pk=cliente_id,
    )
    return JsonResponse({
        'cliente_id': cliente.id,
        'nombre': cliente.nombre_completo(),
        'saldo': str(cliente.saldo),
        # `whatsapp_number` se incluye para que el front pueda decidir
        # si bloquear el "Guardar venta" hasta que se complete el campo.
        # Política nueva: ninguna venta debería poder crearse contra un
        # cliente que no tenga WhatsApp cargado.
        'whatsapp_number': cliente.whatsapp_number or '',
        'telefono': cliente.telefono or '',
        'listas_activas': _listas_activas_de_cliente(cliente),
        'direccion_principal': _direccion_to_dict(_direccion_principal(cliente)),
        'direcciones': [
            _direccion_to_dict(direccion)
            for direccion in cliente._direcciones_ordenadas
        ],
    })


@login_required
@require_GET
def api_cliente_horario(request, cliente_id):
    """Devuelve las franjas guardadas para el día de la entrega elegida."""
    cliente = get_object_or_404(Cliente, pk=cliente_id)
    fecha_raw = (request.GET.get('fecha') or '').strip()
    try:
        fecha_entrega = date.fromisoformat(fecha_raw)
    except (TypeError, ValueError):
        return JsonResponse(
            {'ok': False, 'error': 'Elegí una fecha de entrega válida.'},
            status=400,
        )

    dia_semana = fecha_entrega.weekday()
    horario = HorarioAtencionCliente.objects.filter(
        cliente=cliente,
        dia_semana=dia_semana,
    ).first()
    return JsonResponse({
        'ok': True,
        'configurado': horario is not None,
        'dia_semana': dia_semana,
        'dia_label': dict(HorarioAtencionCliente.DIAS_SEMANA)[dia_semana],
        'desde_1': horario.desde_1.strftime('%H:%M') if horario else '',
        'hasta_1': horario.hasta_1.strftime('%H:%M') if horario else '',
        'desde_2': horario.desde_2.strftime('%H:%M') if horario and horario.desde_2 else '',
        'hasta_2': horario.hasta_2.strftime('%H:%M') if horario and horario.hasta_2 else '',
    })


@api_login_required
@require_GET
def api_direccion_geocodificar(request):
    """Convierte una dirección escrita en opciones ubicables en el mapa."""
    direccion = (request.GET.get('direccion') or '').strip()
    localidad = (request.GET.get('localidad') or '').strip()
    provincia = (request.GET.get('provincia') or '').strip()
    if len(direccion) < 5:
        return JsonResponse(
            {'ok': False, 'error': 'Escribí una dirección más completa.'},
            status=400,
        )

    clave_texto = '|'.join((direccion, localidad, provincia)).casefold()
    clave_cache = 'geocodificacion:' + hashlib.sha256(
        clave_texto.encode('utf-8')
    ).hexdigest()
    resultados = cache.get(clave_cache)
    if resultados is None:
        try:
            resultados = _consultar_nominatim(direccion, localidad, provincia)
        except (HTTPError, URLError, TimeoutError, json.JSONDecodeError):
            return JsonResponse(
                {
                    'ok': False,
                    'error': (
                        'El servicio de mapas no respondió. '
                        'Intentá nuevamente o marcá el punto manualmente.'
                    ),
                },
                status=502,
            )
        # Evita repetir búsquedas idénticas y reduce el uso del servicio
        # público. No es autocompletado: solo consulta al pulsar el botón.
        cache.set(clave_cache, resultados, timeout=60 * 60 * 24 * 30)

    # Una misma calle y altura puede existir en varias localidades de la
    # provincia. Priorizamos la coincidencia exacta, pero conservamos el
    # resto para que el operador pueda elegir otra opción en pantalla.
    if localidad:
        localidad_normalizada = localidad.casefold()
        resultados = sorted(
            resultados,
            key=lambda resultado: (
                (resultado.get('localidad') or '').casefold()
                != localidad_normalizada
            ),
        )

    return JsonResponse({'ok': True, 'resultados': resultados})


@api_login_required
@require_POST
def api_cliente_direccion_guardar(request, cliente_id):
    """Crea o actualiza una dirección confirmada desde la venta."""
    try:
        payload = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

    cliente = get_object_or_404(Cliente, pk=cliente_id)
    direccion_id = payload.get('id')
    direccion_texto = (payload.get('direccion_texto') or '').strip()
    localidad = (payload.get('localidad') or '').strip()
    provincia = (payload.get('provincia') or '').strip()
    referencia = (payload.get('referencia') or '').strip()
    etiqueta = (payload.get('etiqueta') or 'Principal').strip()
    fuente = payload.get('fuente') or DireccionCliente.FUENTE_MANUAL
    if fuente not in dict(DireccionCliente.FUENTE_CHOICES):
        fuente = DireccionCliente.FUENTE_MANUAL

    if not direccion_texto:
        return JsonResponse(
            {'ok': False, 'error': 'La dirección es obligatoria.'},
            status=400,
        )

    def decimal_coordenada(nombre, minimo, maximo):
        raw = payload.get(nombre)
        if raw in (None, ''):
            return None
        try:
            valor = Decimal(str(raw))
        except (InvalidOperation, TypeError, ValueError):
            raise ValueError(f'{nombre}: coordenada inválida')
        if valor < minimo or valor > maximo:
            raise ValueError(f'{nombre}: fuera de rango')
        return valor

    try:
        latitud = decimal_coordenada('latitud', Decimal('-90'), Decimal('90'))
        longitud = decimal_coordenada('longitud', Decimal('-180'), Decimal('180'))
        precision_raw = payload.get('precision_metros')
        precision = int(round(float(precision_raw))) if precision_raw not in (None, '') else None
        if precision is not None and precision < 0:
            raise ValueError('precision_metros: debe ser positiva')
    except (ValueError, TypeError) as exc:
        return JsonResponse({'ok': False, 'error': str(exc)}, status=400)

    if (latitud is None) != (longitud is None):
        return JsonResponse(
            {'ok': False, 'error': 'Latitud y longitud deben cargarse juntas.'},
            status=400,
        )
    if latitud is None:
        return JsonResponse(
            {
                'ok': False,
                'error': (
                    'Ubicá la dirección en el mapa antes de confirmarla. '
                    'Podés buscarla, usar tu ubicación o marcar el punto.'
                ),
            },
            status=400,
        )

    pedidos_actualizados = 0
    with transaction.atomic():
        if direccion_id:
            direccion = get_object_or_404(
                DireccionCliente.objects.select_for_update(),
                pk=direccion_id,
                cliente=cliente,
            )
        else:
            direccion = DireccionCliente(cliente=cliente)
        DireccionCliente.objects.filter(
            cliente=cliente,
            es_principal=True,
        ).exclude(pk=direccion.pk).update(es_principal=False)
        direccion.etiqueta = etiqueta
        direccion.direccion_texto = direccion_texto
        direccion.localidad = localidad
        direccion.provincia = provincia
        direccion.referencia = referencia
        direccion.latitud = latitud
        direccion.longitud = longitud
        direccion.precision_metros = precision
        direccion.fuente = fuente
        direccion.es_principal = True
        direccion.confirmar(usuario=request.user)
        direccion.save()

        # Compatibilidad con el resto de la aplicación mientras migra a
        # DireccionCliente: el texto principal sigue disponible acá.
        cliente.direccion = direccion_texto
        cliente.save(update_fields=['direccion'])

        # Los pedidos abiertos importados desde producción pueden haber
        # quedado con la dirección legacy sin confirmar. Actualizamos solo
        # esos snapshots pendientes; nunca pisamos una dirección ya
        # confirmada ni un reparto finalizado/listo para retirar.
        pedidos_actualizados = (
            Pedido.objects
            .filter(
                venta__cliente=cliente,
                direccion_confirmada=False,
            )
            .exclude(estado__in=[Pedido.ENTREGADO, Pedido.LISTO_PARA_RETIRAR])
            .update(
                direccion_entrega=direccion,
                direccion_entrega_texto=direccion.direccion_texto,
                localidad_entrega=direccion.localidad,
                provincia_entrega=direccion.provincia,
                referencia_entrega=direccion.referencia,
                latitud_entrega=direccion.latitud,
                longitud_entrega=direccion.longitud,
                direccion_confirmada=True,
            )
        )

    return JsonResponse({
        'ok': True,
        'direccion': _direccion_to_dict(direccion),
        'pedidos_actualizados': pedidos_actualizados,
    })


@login_required
@require_POST
def api_cliente_actualizar_whatsapp(request, cliente_id):
    """
    Carga o actualiza el `whatsapp_number` de un cliente desde la
    pantalla de venta. Usado cuando el operador selecciona un cliente
    sin WhatsApp y completa el campo inline para poder seguir cargando
    la venta.

    Recibe JSON {whatsapp_number: '54911...'}. Acepta cualquier string
    no vacío (la validación más fuerte vive en `Cliente.save()` que
    auto-normaliza vía `normalizar_telefono_ar`). Devuelve el cliente
    actualizado con `whatsapp_number` final.
    """
    try:
        payload = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'JSON inválido'}, status=400)

    raw = (payload.get('whatsapp_number') or '').strip()
    if not raw:
        return JsonResponse(
            {'ok': False, 'error': 'El WhatsApp es obligatorio.'}, status=400,
        )

    cliente = get_object_or_404(Cliente, pk=cliente_id)
    # Si el caller pasó algo que parece teléfono raw, intentamos
    # normalizarlo a formato WA argentino. Si ya viene normalizado
    # (10+ dígitos), lo dejamos tal cual.
    from cliente.phone_utils import normalizar_telefono_ar
    normalizado = normalizar_telefono_ar(raw) or raw
    cliente.whatsapp_number = normalizado
    # Si el cliente no tenía telefono cargado, también lo guardamos
    # como referencia para futuras búsquedas (telefono libre vs WA
    # canónico). No pisa un telefono ya cargado.
    if not (cliente.telefono or '').strip():
        cliente.telefono = raw
    cliente.save(update_fields=['whatsapp_number', 'telefono'])
    return JsonResponse({
        'ok': True,
        'cliente_id': cliente.id,
        'whatsapp_number': cliente.whatsapp_number,
    })


@login_required
@require_POST
def api_venta_guardar(request):
    """
    Crea o actualiza una Venta y sus ArticuloVenta.

    Reglas que esta vista garantiza (y que la pantalla del admin NO
    garantizaba):
      - Atomicidad: si una línea explota, no queda media venta cargada.
      - Stock coherente en EDITS: si cambia la cantidad de una línea
        existente, primero devolvemos el stock viejo y después
        descontamos el nuevo. Eso es un bug del save() del modelo,
        que descuenta sin importar si es create o update.
      - precio_decimal queda llenado siempre con el Decimal validado,
        no parseando el CharField después.
    """
    try:
        payload = json.loads(request.body or b'{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'errores': ['JSON inválido']}, status=400)

    errores: list[str] = []

    venta_id = payload.get('id')
    cliente_id = payload.get('cliente_id')
    direccion_id = payload.get('direccion_id')
    vendedor_id = payload.get('vendedor_id') or _vendedor_for_user(request.user)
    fecha_entrega = payload.get('fecha_entrega')
    items = payload.get('items') or []
    horario_entrega = _horario_desde_payload(payload, errores)

    descuento_pct = _decimal_or_400(
        payload.get('descuento_porcentaje'),
        field='descuento_porcentaje',
        errores=errores,
    )
    if descuento_pct is not None and (descuento_pct < 0 or descuento_pct > 100):
        errores.append('descuento_porcentaje: debe estar entre 0 y 100')
        descuento_pct = None

    descuento_motivo = (payload.get('descuento_motivo') or '').strip()

    # Cuenta corriente. Campos opcionales:
    #   - aplicar_saldo: bool. Si True, descontamos `saldo_a_aplicar`
    #     del total de la venta (creando un MovimientoCuenta negativo).
    #   - saldo_a_aplicar: Decimal. Cuánto saldo a favor consumir.
    #     Tiene que ser <= saldo_actual del cliente.
    #   - monto_pagado: Decimal. Lo que el cliente entregó en efectivo.
    #     Si es menor al total efectivo (total - saldo aplicado), la
    #     diferencia queda como `venta_a_cuenta` (deuda). Si es mayor,
    #     el excedente queda como `excedente_venta` (saldo a favor).
    aplicar_saldo = bool(payload.get('aplicar_saldo'))
    saldo_a_aplicar = _decimal_or_400(
        payload.get('saldo_a_aplicar'),
        field='saldo_a_aplicar',
        errores=errores,
    )
    # Si el cliente tiene deuda anterior y el operador tildó "cobrar
    # también la deuda anterior", el exceso del monto_pagado sobre el
    # total_venta se registra como TIPO_PAGO (cancela deuda anterior) en
    # lugar de TIPO_EXCEDENTE (saldo a favor del cliente). Semánticamente
    # más correcto y mejor para el reporte de cuenta corriente.
    cobrar_deuda_anterior = bool(payload.get('cobrar_deuda_anterior'))
    monto_pagado = _decimal_or_400(
        payload.get('monto_pagado'),
        field='monto_pagado',
        errores=errores,
    )

    if not cliente_id:
        errores.append('cliente_id es requerido')
    if not vendedor_id:
        errores.append('vendedor_id es requerido (y el usuario no tiene Vendedor asociado)')
    if not fecha_entrega:
        errores.append(
            'La fecha de entrega es obligatoria. Completala antes de guardar la venta.'
        )
    if not items:
        errores.append('La venta debe tener al menos un ítem')

    fecha_entrega_validada = None
    if fecha_entrega:
        try:
            fecha_entrega_validada = date.fromisoformat(str(fecha_entrega))
        except (TypeError, ValueError):
            errores.append('La fecha de entrega no es válida.')

    # Validamos cliente/vendedor existen ANTES de entrar a la
    # transacción, para devolver el 400 más informativo posible.
    cliente = None
    direccion = None
    vendedor = None
    if cliente_id:
        cliente = Cliente.objects.filter(pk=cliente_id).first()
        if not cliente:
            errores.append(f'cliente_id={cliente_id} no existe')
        elif not venta_id:
            vendedor_actual_id = _vendedor_for_user(request.user)
            if (
                not _puede_facturar_cualquier_cliente(request.user)
                and (
                    not vendedor_actual_id
                    or cliente.vendedor_asignado_id != vendedor_actual_id
                )
            ):
                errores.append('El cliente no pertenece a tu cartera de vendedor.')
            if not (cliente.whatsapp_number or '').strip():
                errores.append(
                    f'El cliente {cliente.nombre_completo()} no tiene WhatsApp cargado. '
                    f'Completá el campo antes de guardar la venta.'
                )
        if cliente:
            if direccion_id:
                direccion = DireccionCliente.objects.filter(
                    pk=direccion_id,
                    cliente=cliente,
                ).first()
                if not direccion:
                    errores.append(
                        'La dirección seleccionada no pertenece al cliente.'
                    )
            else:
                direccion = cliente.direcciones.filter(
                    es_principal=True,
                ).first()
            if (
                not direccion
                or not direccion.confirmada
                or not direccion.tiene_coordenadas
            ):
                errores.append(
                    'Confirmá la dirección para poder guardar la venta.'
                )
    if vendedor_id:
        vendedor = Vendedor.objects.filter(pk=vendedor_id).first()
        if not vendedor:
            errores.append(f'vendedor_id={vendedor_id} no existe')

    # Primer paso: validar la estructura de cada item. No tocamos
    # stock todavía — solo armamos un plan limpio. Si algo falla acá
    # devolvemos 400 sin haber escrito nada en la DB.
    items_plan = []
    for idx, item in enumerate(items):
        if item.get('_delete'):
            iid = item.get('id')
            if not iid:
                errores.append(f'item[{idx}]: _delete requiere id')
                continue
            items_plan.append({'_delete': True, 'id': iid})
            continue

        articulo_id = item.get('articulo_id')
        cantidad_raw = item.get('cantidad')
        precio_raw = item.get('precio')
        descuento_item_raw = item.get('descuento_porcentaje', 0)

        if not articulo_id:
            errores.append(f'item[{idx}]: articulo_id es requerido')
            continue
        try:
            cantidad = int(cantidad_raw)
        except (TypeError, ValueError):
            errores.append(f'item[{idx}]: cantidad inválida ({cantidad_raw!r})')
            continue
        if cantidad <= 0:
            errores.append(f'item[{idx}]: cantidad debe ser > 0')
            continue
        precio = _decimal_or_400(precio_raw, field=f'item[{idx}].precio', errores=errores)
        if precio is None:
            continue
        descuento_item = _decimal_or_400(
            descuento_item_raw, field=f'item[{idx}].descuento_porcentaje', errores=errores,
        )
        if descuento_item is None:
            continue
        if descuento_item < 0 or descuento_item > 100:
            errores.append(f'item[{idx}].descuento_porcentaje: debe estar entre 0 y 100')
            continue

        items_plan.append({
            '_delete': False,
            'id': item.get('id'),
            'articulo_id': articulo_id,
            'cantidad': cantidad,
            'precio': precio,
            'descuento_porcentaje': descuento_item,
        })

    if errores:
        return JsonResponse({'ok': False, 'errores': errores}, status=400)

    # A partir de acá ya validamos la forma. Toda la mutación pasa
    # adentro de una transacción para que stock y filas queden
    # consistentes incluso si algo explota en el medio.
    try:
        with transaction.atomic():
            cliente = Cliente.objects.select_for_update().filter(pk=cliente.pk).first()
            if cliente is None:
                return JsonResponse({
                    'ok': False,
                    'errores': ['La ficha del cliente fue fusionada. Volvé a buscar al cliente.'],
                }, status=409)
            if venta_id:
                venta = (
                    Venta.objects
                    .select_for_update()
                    .get(pk=venta_id)
                )
                cliente_anterior_id = venta.cliente_id
                venta.cliente = cliente
                venta.vendedor = vendedor
                # La fecha de compra es automática. En una edición se
                # conserva la fecha original en lugar de recalcularla.
                venta.fecha_entrega = fecha_entrega_validada
                venta.descuento_porcentaje = descuento_pct or Decimal('0')
                venta.descuento_motivo = descuento_motivo
                venta.save()
            else:
                venta = Venta.objects.create(
                    cliente=cliente,
                    vendedor=vendedor,
                    fecha_compra=_fecha_hoy_operativa(),
                    fecha_entrega=fecha_entrega_validada,
                    descuento_porcentaje=descuento_pct or Decimal('0'),
                    descuento_motivo=descuento_motivo,
                )
                cliente_anterior_id = cliente.id

            pedido = venta.pedido
            horario_cliente, _ = HorarioAtencionCliente.objects.update_or_create(
                cliente=cliente,
                dia_semana=fecha_entrega_validada.weekday(),
                defaults={
                    'desde_1': horario_entrega['desde_1'],
                    'hasta_1': horario_entrega['hasta_1'],
                    'desde_2': horario_entrega['desde_2'],
                    'hasta_2': horario_entrega['hasta_2'],
                },
            )
            pedido.aplicar_horario(horario_cliente)
            pedido.save(update_fields=[
                'horario_atencion',
                'horario_entrega_desde', 'horario_entrega_hasta',
                'horario_entrega_2_desde', 'horario_entrega_2_hasta',
            ])
            if direccion:
                pedido.aplicar_direccion(direccion)
                pedido.save(update_fields=[
                    'direccion_entrega', 'direccion_entrega_texto',
                    'localidad_entrega', 'provincia_entrega',
                    'referencia_entrega', 'latitud_entrega',
                    'longitud_entrega', 'direccion_confirmada',
                ])
            elif cliente_anterior_id != cliente.id:
                # Al cambiar el cliente en un edit no dejamos pegada la
                # dirección del cliente anterior.
                pedido.direccion_entrega = None
                pedido.direccion_entrega_texto = cliente.direccion or ''
                pedido.localidad_entrega = ''
                pedido.provincia_entrega = ''
                pedido.referencia_entrega = ''
                pedido.latitud_entrega = None
                pedido.longitud_entrega = None
                pedido.direccion_confirmada = False
                pedido.save(update_fields=[
                    'direccion_entrega', 'direccion_entrega_texto',
                    'localidad_entrega', 'provincia_entrega',
                    'referencia_entrega', 'latitud_entrega',
                    'longitud_entrega', 'direccion_confirmada',
                ])

            # Index de items existentes para resolver updates/deletes
            # con un solo query, en vez de uno por línea.
            existentes = {
                av.id: av
                for av in ArticuloVenta.objects.select_for_update().filter(venta=venta)
            }

            # Avisos sobre stock que NO frenan la venta. La filosofía
            # acá es: el stock del sistema vs la realidad puede estar
            # desfasado (mercadería que llegó sin cargarse, robos no
            # registrados, ventas previas no descontadas, etc.). En un
            # kiosco vale más permitir cargar la venta real y avisar
            # del desfasaje que bloquear la operación.
            #
            # El save() del modelo clampea el stock a 0 si bajaría a
            # negativo. La venta se guarda completa. Además, cada
            # warning genera un `AlertaStock` persistente para que
            # la administración pueda investigar después en una
            # bandeja de entrada propia (`/admin/venta/alertastock/`).
            warnings_list: list[str] = []
            # Diferimos la creación de AlertaStock hasta tener el
            # `venta.pk`. Si es create, el venta ya tiene PK; si es
            # edit también. Pero algunos chequeos de stock se hacen
            # ANTES de crear el ArticuloVenta nuevo, así que vamos
            # acumulando la info y creamos al final del loop.
            alertas_pendientes: list[dict] = []

            def _aviso_stock(articulo, faltante: int, cantidad_pedida: int):
                stock_actual = articulo.stock or 0
                warnings_list.append(
                    f'Stock insuficiente para "{articulo.nombre}": '
                    f'disponible {stock_actual}, faltaban {faltante}. '
                    f'La venta se guardó igual y el stock quedó en 0. '
                    f'Revisá la mercadería real.'
                )
                alertas_pendientes.append({
                    'articulo': articulo,
                    'cantidad_pedida': cantidad_pedida,
                    'stock_disponible_al_momento': stock_actual,
                    'cantidad_faltante': faltante,
                })

            for plan in items_plan:
                if plan['_delete']:
                    av = existentes.get(plan['id'])
                    if not av:
                        # El cliente nos pidió borrar algo que no es
                        # de esta venta. No fallamos — lo ignoramos.
                        # (Podría ser una doble-submit.)
                        continue
                    # El signal `pre_delete` de ArticuloVenta (en
                    # venta/signals.py) devuelve el stock automáticamente.
                    # NO toques stock acá: el signal lo hace.
                    av.delete()
                    continue

                articulo = Articulo.objects.select_for_update().get(pk=plan['articulo_id'])

                if plan['id'] and plan['id'] in existentes:
                    # Update de línea existente. El save() del modelo
                    # ajusta stock con el delta entre cantidad nueva y
                    # vieja (incluido cambio de artículo). Acá solo
                    # AVISAMOS si no alcanza — no bloqueamos.
                    av = existentes[plan['id']]
                    if av.articulo_id != articulo.id:
                        # Cambio de artículo: vamos a descontar la
                        # cantidad entera del nuevo artículo.
                        if (articulo.stock or 0) < plan['cantidad']:
                            _aviso_stock(
                                articulo,
                                plan['cantidad'] - (articulo.stock or 0),
                                plan['cantidad'],
                            )
                    else:
                        # Mismo artículo: solo importa el delta.
                        delta = plan['cantidad'] - av.cantidad
                        if delta > 0 and (articulo.stock or 0) < delta:
                            _aviso_stock(
                                articulo,
                                delta - (articulo.stock or 0),
                                delta,
                            )

                    av.articulo = articulo
                    av.cantidad = plan['cantidad']
                    av.precio = str(plan['precio'])
                    av.precio_decimal = plan['precio']
                    av.descuento_porcentaje = plan['descuento_porcentaje']
                    # `save()` sin update_fields para que el override
                    # del modelo corra y ajuste stock con el delta.
                    av.save()
                else:
                    # Línea nueva. El save() del modelo descuenta
                    # stock. Avisamos si no alcanza, no bloqueamos.
                    if (articulo.stock or 0) < plan['cantidad']:
                        _aviso_stock(
                            articulo,
                            plan['cantidad'] - (articulo.stock or 0),
                            plan['cantidad'],
                        )
                    ArticuloVenta.objects.create(
                        venta=venta,
                        articulo=articulo,
                        cantidad=plan['cantidad'],
                        precio=str(plan['precio']),
                        precio_decimal=plan['precio'],
                        descuento_porcentaje=plan['descuento_porcentaje'],
                    )

                # Upsert PrecioCliente. Cada vez que el operador
                # confirma una línea con un precio distinto al
                # sugerido_default (minorista/mayorista), interpretamos
                # que cerró un acuerdo de precio con este cliente y lo
                # persistimos para próximas ventas.
                #
                # Lo hacemos para creates Y updates (si el operador
                # cambia el precio en un edit, también cuenta como
                # "ratificación" del acuerdo). Para el caso de borrado
                # de línea no tocamos nada — borrar una línea no
                # significa olvidar el acuerdo.
                precio_default = _precio_sugerido(articulo, plan['cantidad'])
                if plan['precio'] != precio_default and cliente is not None:
                    PrecioCliente.objects.update_or_create(
                        cliente=cliente,
                        articulo=articulo,
                        defaults={
                            'precio_unitario': plan['precio'],
                            'venta_origen': venta,
                            'creado_por': request.user if request.user.is_authenticated else None,
                        },
                    )

            # Cuenta corriente. Calculamos el total real de la venta
            # leyendo las líneas que acabamos de persistir, así no
            # confiamos en lo que mandó el front (puede haber dropeado
            # algún item o cambiado precios). El total = sum(cant *
            # precio * (1 - desc_linea)) * (1 - desc_global).
            #
            # Solo creamos movimientos en CREATES por ahora. En edits
            # los movimientos viejos (de la venta original) se preservan
            # — escalar a "rehacer movimientos en edits" requiere más
            # cuidado (¿cómo se reconcilia con pagos posteriores?). Si
            # el operador necesita ajustar, lo hace desde el admin de
            # MovimientoCuenta a mano.
            es_create = not venta_id
            if es_create:
                total_venta = _total_venta(venta)

                # Aplicación de saldo a favor. Validamos contra el saldo
                # REAL del cliente al momento del guardado para evitar
                # double-spend si dos ventas se guardan en paralelo.
                #
                # `get_or_create` en lugar de `get`: hay clientes que NO
                # tienen CuentaCliente todavía (importados desde sistemas
                # legacy que no tenían cuenta corriente, o creados a mano
                # sin pasar por el flujo que la auto-crea). Antes esto
                # rompía con `CuentaCliente matching query does not exist`.
                # La cuenta arranca con saldo 0 (no hay movimientos),
                # entonces es seguro autogenerarla acá.
                cuenta, _ = (
                    CuentaCliente.objects
                    .select_for_update()
                    .get_or_create(cliente=cliente)
                )
                saldo_actual = cuenta.saldo

                aplicado = Decimal('0')
                if aplicar_saldo and saldo_a_aplicar and saldo_a_aplicar > 0:
                    if saldo_a_aplicar > saldo_actual:
                        raise ValueError(
                            f'Saldo insuficiente: el cliente tiene {saldo_actual} '
                            f'pero se intenta aplicar {saldo_a_aplicar}'
                        )
                    aplicado = saldo_a_aplicar
                    MovimientoCuenta.objects.create(
                        cuenta=cuenta,
                        tipo=MovimientoCuenta.TIPO_APLICACION_SALDO,
                        monto=-aplicado,
                        venta=venta,
                        descripcion=f'Aplicado a venta #{venta.id}',
                        creado_por=request.user if request.user.is_authenticated else None,
                    )

                # Total efectivo de la venta (después de aplicar saldo).
                # Si el operador no envió monto_pagado, asumimos "pagó
                # al contado" (caso default histórico).
                total_a_cobrar = total_venta - aplicado
                if monto_pagado is None:
                    monto_pagado = total_a_cobrar

                # Estrategia: SIEMPRE separamos la venta del pago en dos
                # movimientos. Saldo final = igual que antes, pero ahora
                # cada cosa queda trazable y el pedido sabe cuánto se
                # cobró (pedido.monto_pagado + FK pedido_origen del PAGO).
                # Antes se condensaba todo en un único movimiento neto,
                # lo que dejaba al pedido sin pago asociado y al operador
                # sin ver cuánto había cobrado de la venta.

                # 1) La venta entra como debt por el total efectivo.
                if total_a_cobrar > 0:
                    MovimientoCuenta.objects.create(
                        cuenta=cuenta,
                        tipo=MovimientoCuenta.TIPO_VENTA_A_CUENTA,
                        monto=-total_a_cobrar,
                        venta=venta,
                        descripcion=f'Venta #{venta.id}',
                        creado_por=request.user if request.user.is_authenticated else None,
                    )

                # 2) Lo cobrado para ESTA venta (capped al total) va como
                #    PAGO asociado al pedido. Esto es lo que va a aparecer
                #    como pedido.monto_pagado y como `movimiento_pago` del
                #    pedido.
                monto_para_pedido = (
                    min(monto_pagado, total_a_cobrar)
                    if total_a_cobrar > 0 else Decimal('0')
                )
                if monto_para_pedido > 0:
                    MovimientoCuenta.objects.create(
                        cuenta=cuenta,
                        tipo=MovimientoCuenta.TIPO_PAGO,
                        monto=monto_para_pedido,
                        venta=venta,
                        pedido_origen=venta.pedido,
                        descripcion=f'Pago al cargar venta #{venta.id}',
                        creado_por=request.user if request.user.is_authenticated else None,
                    )
                    venta.pedido.monto_pagado = monto_para_pedido
                    venta.pedido.save(update_fields=['monto_pagado'])

                # 3) Sobrante: si pagó MÁS que el total de la venta.
                sobrante = monto_pagado - total_a_cobrar
                if sobrante > 0:
                    deuda_anterior_abs = (
                        abs(saldo_actual) if saldo_actual < 0 else Decimal('0')
                    )
                    if cobrar_deuda_anterior and deuda_anterior_abs > 0:
                        # El operador tildó "cobrar deuda anterior" + el
                        # cliente tenía deuda → aplicar el sobrante a la
                        # deuda vieja como PAGO genérico (no asociado al
                        # pedido, porque es de OTRAS ventas).
                        pago_a_deuda = min(sobrante, deuda_anterior_abs)
                        MovimientoCuenta.objects.create(
                            cuenta=cuenta,
                            tipo=MovimientoCuenta.TIPO_PAGO,
                            monto=pago_a_deuda,
                            venta=venta,
                            descripcion=(
                                f'Venta #{venta.id}: pago de deuda anterior '
                                f'(cliente debía {deuda_anterior_abs})'
                            ),
                            creado_por=request.user if request.user.is_authenticated else None,
                        )
                        excedente = sobrante - pago_a_deuda
                        if excedente > 0:
                            MovimientoCuenta.objects.create(
                                cuenta=cuenta,
                                tipo=MovimientoCuenta.TIPO_EXCEDENTE,
                                monto=excedente,
                                venta=venta,
                                descripcion=(
                                    f'Venta #{venta.id}: sobrante después de '
                                    f'cancelar deuda anterior'
                                ),
                                creado_por=request.user if request.user.is_authenticated else None,
                            )
                    else:
                        # Sin deuda anterior o sin flag: sobrante como
                        # saldo a favor del cliente.
                        MovimientoCuenta.objects.create(
                            cuenta=cuenta,
                            tipo=MovimientoCuenta.TIPO_EXCEDENTE,
                            monto=sobrante,
                            venta=venta,
                            descripcion=(
                                f'Venta #{venta.id}: cliente pagó de más'
                            ),
                            creado_por=request.user if request.user.is_authenticated else None,
                        )

                # Marcar pedido pagado si quedó saldado al contado
                # (monto_pagado cubrió el total).
                if monto_pagado >= total_a_cobrar:
                    venta.pedido.pagado = True
                    venta.pedido.save(update_fields=['pagado'])

            # Persistir las alertas de stock acumuladas durante el
            # procesamiento. Lo hacemos al final porque ahora `venta`
            # ya tiene PK (incluso en create). bulk_create es chico
            # porque típicamente las alertas son 1 o 2 por venta.
            if alertas_pendientes:
                AlertaStock.objects.bulk_create([
                    AlertaStock(
                        venta=venta,
                        articulo=p['articulo'],
                        cantidad_pedida=p['cantidad_pedida'],
                        stock_disponible_al_momento=p['stock_disponible_al_momento'],
                        cantidad_faltante=p['cantidad_faltante'],
                        creado_por=request.user if request.user.is_authenticated else None,
                    )
                    for p in alertas_pendientes
                ])

            venta_pk = venta.pk
    except ValueError as e:
        return JsonResponse({'ok': False, 'errores': [str(e)]}, status=400)
    except Exception as e:
        # Defensivo: si algo no previsto explota, devolvemos 500 con
        # el mensaje. El middleware de auditoría ya logueó el intento.
        return JsonResponse({'ok': False, 'errores': [f'Error inesperado: {e}']}, status=500)

    response = {'ok': True, 'venta_id': venta_pk}
    # Warnings opcionales (ej. stock insuficiente). La venta se guardó
    # pero el operador tiene que saber que algo no cuadró. `locals()`
    # nos protege del caso donde la rama de validación nunca llegó a
    # crear la lista (ej. payload vacío o redirect temprano).
    warnings_list = locals().get('warnings_list') or []
    if warnings_list:
        response['warnings'] = warnings_list
    return JsonResponse(response)


# ---------------------------------------------------------------------------
# Vistas de página
# ---------------------------------------------------------------------------

def _vendedores_para_contexto():
    """
    Lista plana de vendedores para el <select>.

    Antes intentamos pasar el queryset crudo y el template hacía
    `{{ v.usuario.username }}` — eso disparaba un query por cada
    vendedor (N+1). Con `.values()` reducimos a un solo SELECT y el
    template solo lee dicts.
    """
    return list(
        Vendedor.objects.all()
        .order_by('nombre', 'apellido')
        .values('id', 'nombre', 'apellido', 'usuario__username')
    )


@login_required
def venta_nueva(request):
    """Pantalla de crear venta. Render-only — la lógica vive en Alpine."""
    contexto = {
        'modo': 'crear',
        'venta_id': None,
        'vendedores': _vendedores_para_contexto(),
        'vendedor_default_id': _vendedor_for_user(request.user),
        'venta_inicial': None,
    }
    return render(request, 'venta/venta_nueva.html', contexto)


@login_required
def venta_editar(request, id):
    """
    Pantalla de editar venta.

    Pasamos un `venta_inicial` JSON-serializable que Alpine consume en
    init() para poblar el form. Lo serializamos en el server (no via
    AJAX) para que el operador no vea un flash vacío al cargar.
    """
    venta = get_object_or_404(
        Venta.objects.select_related('cliente', 'vendedor', 'pedido'),
        pk=id,
    )
    items = []
    for av in venta.ventas.select_related('articulo').all():
        # `precio_decimal` puede ser None si la línea es muy vieja y el
        # backfill no la alcanzó por alguna razón rara — fallback al
        # parser legacy.
        if av.precio_decimal is not None:
            precio_str = str(av.precio_decimal)
        else:
            from venta.utils import parse_precio
            precio_str = str(parse_precio(av.precio))
        # Si la marca es vacía o "Generico" (default), no la mostramos
        # en el label — quedaba feo el ' — Pan dulce' con guión vacío.
        marca = (av.articulo.marca or '').strip()
        if marca and marca.lower() != 'generico':
            label = f'{marca} — {av.articulo.nombre}'
        else:
            label = av.articulo.nombre
        items.append({
            'id': av.id,
            'articulo_id': av.articulo_id,
            'articulo_label': label,
            'cantidad': av.cantidad,
            'precio': precio_str,
            'descuento_porcentaje': str(getattr(av, 'descuento_porcentaje', 0) or 0),
            'stock_disponible': av.articulo.stock,
        })

    venta_inicial = {
        'id': venta.id,
        'cliente_id': venta.cliente_id,
        'cliente_label': venta.cliente.nombre_completo() if venta.cliente else '',
        'vendedor_id': venta.vendedor_id,
        'fecha_entrega': str(venta.fecha_entrega),
        'horario_entrega': {
            'dia_label': dict(HorarioAtencionCliente.DIAS_SEMANA)[venta.fecha_entrega.weekday()],
            'desde_1': venta.pedido.horario_entrega_desde.strftime('%H:%M') if venta.pedido.horario_entrega_desde else '',
            'hasta_1': venta.pedido.horario_entrega_hasta.strftime('%H:%M') if venta.pedido.horario_entrega_hasta else '',
            'desde_2': venta.pedido.horario_entrega_2_desde.strftime('%H:%M') if venta.pedido.horario_entrega_2_desde else '',
            'hasta_2': venta.pedido.horario_entrega_2_hasta.strftime('%H:%M') if venta.pedido.horario_entrega_2_hasta else '',
        },
        'descuento_porcentaje': str(getattr(venta, 'descuento_porcentaje', 0) or 0),
        'descuento_motivo': getattr(venta, 'descuento_motivo', '') or '',
        'items': items,
    }

    contexto = {
        'modo': 'editar',
        'venta_id': venta.id,
        'vendedores': _vendedores_para_contexto(),
        'vendedor_default_id': venta.vendedor_id,
        'venta_inicial': venta_inicial,
    }
    return render(request, 'venta/venta_nueva.html', contexto)
