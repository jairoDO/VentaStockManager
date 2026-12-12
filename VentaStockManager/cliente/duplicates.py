import hashlib
import json
import re
import unicodedata
from collections import defaultdict
from decimal import Decimal

from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.db.models import Count, Prefetch, Q, Sum
from django.utils import timezone

from articulo.models import DifusionListaPreciosEnvio, ListaPrecios, SolicitudListaCliente
from cliente.models import (
    AlertaClienteInactivo,
    ClientMergeOperation,
    Cliente,
    CuentaCliente,
    DireccionCliente,
    HorarioAtencionCliente,
    MovimientoCuenta,
    PrecioCliente,
    RecordatorioSaldoEnviado,
    RutaSemanalCliente,
)
from cliente.phone_utils import normalizar_telefono_ar
from venta.models import ArticuloVenta, Pedido, PedidoEstadoHistorial, Venta
from venta.utils import total_venta
from wa_campania.models import EnvioWhatsapp


NAME_AND_CONTACT = 'Nombre y teléfono / WhatsApp'
NAME_AND_ADDRESS = 'Nombre y dirección'
NAME = 'Nombre'
CONTACT = 'Teléfono / WhatsApp'
ADDRESS = 'Dirección'
PLACEHOLDERS = {'', 'direccion', 'sin direccion', 'sin datos', 'no codigo', 'sin nombre', 's n'}


class ClientMergeError(Exception):
    pass


def normalize_text(value):
    text = unicodedata.normalize('NFKD', (value or '').casefold())
    return ' '.join(re.findall(r'[^\W_]+', ''.join(
        char for char in text if not unicodedata.combining(char)
    )))


def normalize_contact(value):
    raw = (value or '').strip()
    if not re.fullmatch(r'[+0-9\s().-]+', raw):
        return ''
    number = normalizar_telefono_ar(raw[2:] if raw.startswith('00') else raw)
    if not number or len(number) > 15 or len(set(re.sub(r'^549?', '', number))) < 2:
        return ''
    return re.sub(r'^549(?=\d{10}$)', '54', number)


def normalize_address(value):
    address = normalize_text(value)
    return address if any(c.isdigit() for c in address) and any(c.isalpha() for c in address) else ''


def group_signature(client_ids):
    return hashlib.sha256(','.join(map(str, sorted(client_ids))).encode()).hexdigest()


def _client_signals(client):
    name = normalize_text(client.nombre_completo())
    if name in PLACEHOLDERS:
        name = ''
    contacts = {normalize_contact(client.telefono), normalize_contact(client.whatsapp_number)} - {''}
    addresses = {normalize_address(client.direccion)}
    for location in client.direcciones.all():
        address = normalize_address(location.direccion_texto)
        if address:
            if location.localidad:
                address = f'{address} {normalize_text(location.localidad)}'
            addresses.add(address)
    return name, contacts, addresses - {''}


def duplicate_groups(clients, *, include_possible=False):
    """Group by shared evidence, never by transitive links between unrelated signals."""
    clients_by_id = {}
    strong_buckets = defaultdict(set)
    possible_buckets = defaultdict(set)
    for client in clients:
        clients_by_id[client.pk] = client
        name, contacts, addresses = _client_signals(client)
        if name:
            possible_buckets[(NAME, name)].add(client.pk)
        for contact in contacts:
            possible_buckets[(CONTACT, contact)].add(client.pk)
            if name:
                strong_buckets[(NAME_AND_CONTACT, name, contact)].add(client.pk)
        for address in addresses:
            possible_buckets[(ADDRESS, address)].add(client.pk)
            if name:
                strong_buckets[(NAME_AND_ADDRESS, name, address)].add(client.pk)

    by_group = {}
    for key, ids in strong_buckets.items():
        if len(ids) >= 2:
            by_group.setdefault(tuple(sorted(ids)), set()).add(key[0])
    strong_groups = [set(ids) for ids in by_group]
    if include_possible:
        for key, ids in possible_buckets.items():
            if len(ids) >= 2 and not any(ids < group for group in strong_groups):
                by_group.setdefault(tuple(sorted(ids)), set()).add(key[0])

    for ids, reasons in sorted(by_group.items(), key=lambda row: (-max(row[0]), row[0])):
        yield {
            'ids': ids,
            'signature': group_signature(ids),
            'clients': [clients_by_id[pk] for pk in reversed(ids)],
            'reasons': sorted(reasons),
            'strong': bool({NAME_AND_CONTACT, NAME_AND_ADDRESS} & reasons),
        }


def matching_existing_clients(name, surname, phone, address, *, queryset=None):
    """Return likely matches visible to the operator before adding a new client."""
    clients = (Cliente.objects.all() if queryset is None else queryset).prefetch_related('direcciones')
    name_key = normalize_text(f'{name} {surname}')
    phone_key = normalize_contact(phone)
    address_key = normalize_address(address)
    matches = []
    for client in clients.order_by('-pk'):
        existing_name, contacts, addresses = _client_signals(client)
        reasons = []
        if name_key and name_key == existing_name:
            reasons.append(NAME)
        if phone_key and phone_key in contacts:
            reasons.append(CONTACT)
        if address_key and address_key in addresses:
            reasons.append(ADDRESS)
        if reasons:
            matches.append((client, reasons))
    return sorted(matches, key=lambda match: -len(match[1]))


SIMPLE_TRANSFERS = (
    Venta, AlertaClienteInactivo, RecordatorioSaldoEnviado, ListaPrecios,
    DifusionListaPreciosEnvio, SolicitudListaCliente,
)
UNIQUE_TRANSFERS = (
    (PrecioCliente, 'articulo_id', 'precios pactados'),
    (HorarioAtencionCliente, 'dia_semana', 'horarios'),
    (RutaSemanalCliente, None, 'rutas semanales'),
    (EnvioWhatsapp, 'campania_id', 'envíos de una misma campaña'),
)
DIRECT_MODELS = (CuentaCliente, DireccionCliente, *SIMPLE_TRANSFERS, *(model for model, _, _ in UNIQUE_TRANSFERS))
TRACKED_MODELS = (
    Cliente, *DIRECT_MODELS, MovimientoCuenta, Pedido, ArticuloVenta, PedidoEstadoHistorial,
)
UNDO_CONFLICT = (
    'Desde la fusión hubo cambios en estas fichas, sus ventas, cobros o datos relacionados. '
    'Se requiere revisar el historial antes de deshacerla.'
)


def _merge_state(ids, *, lock=False):
    queries = {
        Cliente: Cliente.all_objects.filter(Q(pk__in=ids) | Q(merged_into_id__in=ids)),
        **{model: model.objects.filter(cliente_id__in=ids) for model in DIRECT_MODELS},
        MovimientoCuenta: MovimientoCuenta.objects.filter(cuenta__cliente_id__in=ids),
        Pedido: Pedido.objects.filter(venta__cliente_id__in=ids),
        ArticuloVenta: ArticuloVenta.objects.filter(venta__cliente_id__in=ids),
        PedidoEstadoHistorial: PedidoEstadoHistorial.objects.filter(pedido__venta__cliente_id__in=ids),
    }
    state = {}
    for model in TRACKED_MODELS:
        queryset = queries[model].order_by('pk')
        if lock:
            queryset = queryset.select_for_update(of=('self',))
        key = model._meta.pk.attname
        state[model._meta.label_lower] = {row[key]: row for row in queryset.values()}
    return state


def _fingerprint(state):
    return hashlib.sha256(json.dumps(state, default=str, sort_keys=True).encode()).hexdigest()


def _build_undo_journal(before, after):
    updates = {}
    created_addresses = []
    address_table = DireccionCliente._meta.label_lower
    for model, former_rows in before.items():
        current_rows = after[model]
        created = current_rows.keys() - former_rows.keys()
        if former_rows.keys() - current_rows.keys() or (created and model != address_table):
            raise ClientMergeError('No se pudo guardar una reversión segura de la fusión.')
        if created:
            created_addresses.extend(sorted(created))
        for pk, former in former_rows.items():
            differences = {
                field: value for field, value in former.items() if current_rows[pk][field] != value
            }
            if differences:
                updates.setdefault(model, []).append({'pk': pk, 'fields': differences})
    return json.loads(json.dumps({
        'updates': updates, 'created_addresses': created_addresses,
    }, default=str))


def merge_undo_problem(operation, *, locked_state=None):
    if operation.undone_at:
        return 'Esta fusión ya fue deshecha.'
    if not operation.target_id:
        return 'La ficha que recibió la fusión ya no existe.'
    state = locked_state if locked_state is not None else _merge_state(operation.client_ids)
    if _fingerprint(state) != operation.result_fingerprint:
        return UNDO_CONFLICT
    return ''


@transaction.atomic
def undo_client_merge(operation_id, *, actor):
    if not actor.is_superuser:
        raise PermissionDenied
    operation = ClientMergeOperation.objects.select_for_update().get(pk=operation_id)
    state = _merge_state(operation.client_ids, lock=True)
    if problem := merge_undo_problem(operation, locked_state=state):
        raise ClientMergeError(problem)

    journal = operation.journal
    generated_addresses = journal['created_addresses']
    if Pedido.objects.filter(direccion_entrega_id__in=generated_addresses).exists():
        raise ClientMergeError(UNDO_CONFLICT)
    DireccionCliente.objects.filter(pk__in=generated_addresses).delete()
    address_updates = journal['updates'].get(DireccionCliente._meta.label_lower, [])
    # Clear the unique primary flag on addresses that are about to move back.
    DireccionCliente.objects.filter(pk__in=[row['pk'] for row in address_updates]).update(
        es_principal=False,
    )
    for model in (*TRACKED_MODELS[1:], Cliente):
        for row in journal['updates'].get(model._meta.label_lower, []):
            fields = row['fields']
            if model is DireccionCliente and 'es_principal' not in fields:
                fields = {**fields, 'es_principal': state[model._meta.label_lower][row['pk']]['es_principal']}
            model._base_manager.filter(pk=row['pk']).update(**fields)
    operation.undone_at = timezone.now()
    operation.undone_by = actor
    operation.save(update_fields=('undone_at', 'undone_by'))
    return operation


def _queue_has_pending(ids):
    return any(model.objects.filter(
        cliente_id__in=ids,
        status__in=(model.STATUS_PENDIENTE, model.STATUS_ENVIANDO),
    ).exists() for model in (EnvioWhatsapp, DifusionListaPreciosEnvio))


def _unique_conflicts(ids):
    conflicts = []
    for model, key, label in UNIQUE_TRANSFERS:
        rows = model.objects.filter(cliente_id__in=ids).order_by()
        if key:
            total = sum(group['total'] - 1 for group in rows.values(key).annotate(
                total=Count('pk'),
            ).filter(total__gt=1))
        else:
            total = max(0, rows.count() - 1)
        if total:
            conflicts.append({'label': label, 'count': total})
    return conflicts


def _price_conflicts(ids, target_id):
    prices = defaultdict(list)
    rows = PrecioCliente.objects.filter(cliente_id__in=ids).select_related('articulo').order_by(
        'articulo_id', '-cliente_id',
    )
    for row in rows:
        prices[row.articulo_id].append({
            'client_id': row.cliente_id,
            'product': row.articulo.nombre,
            'price': str(row.precio_unitario),
        })
    return [
        sorted(entries, key=lambda entry: entry['client_id'] != target_id)
        for entries in prices.values()
        if len({entry['price'] for entry in entries}) > 1
    ]


def _matching_orders(client_ids):
    """Group orders with the same date, quantities and final total across different clients."""
    sales = Venta.objects.filter(cliente_id__in=client_ids, pedido__isnull=False)
    common_dates = (
        sales.order_by().values('fecha_compra')
        .annotate(clients=Count('cliente_id', distinct=True))
        .filter(clients__gt=1).values('fecha_compra')
    )
    sales = (
        sales.filter(fecha_compra__in=common_dates)
        .select_related('pedido', 'cliente', 'vendedor__usuario')
        .prefetch_related(Prefetch('ventas', queryset=ArticuloVenta.objects.select_related('articulo')))
        .annotate(ledger_payment=Sum(
            'movimientos_cuenta__monto',
            filter=Q(movimientos_cuenta__tipo=MovimientoCuenta.TIPO_PAGO),
        ))
        .order_by('-fecha_compra', 'cliente_id', 'pk')
    )
    matches = defaultdict(list)
    for sale in sales:
        products = {}
        for line in sale.ventas.all():
            product = products.setdefault(line.articulo_id, {'name': line.articulo.nombre, 'quantity': 0})
            product['quantity'] += line.cantidad
        if not products:
            continue
        items = sorted(products.items())
        total = total_venta(sale)
        key = (sale.fecha_compra, tuple((pk, item['quantity']) for pk, item in items), total)
        order = sale.pedido
        payment = sale.ledger_payment if sale.ledger_payment is not None else order.monto_pagado
        matches[key].append({
            'order_id': order.pk,
            'client_id': sale.cliente_id,
            'seller': sale.vendedor.display_name(),
            'purchase_date': sale.fecha_compra,
            'delivery_date': sale.fecha_entrega,
            'address': order.direccion_entrega_texto or sale.cliente.direccion,
            'state': order.estado,
            'paid': order.pagado,
            'payment': payment,
            'delivery_payment': order.forma_pago_entrega_texto,
            'total': total,
            'items': [item for _, item in items],
        })
    return [
        orders for orders in matches.values()
        if len({order['client_id'] for order in orders}) > 1
    ]


def merge_preview(clients, *, target_id=None):
    """Calculate the proposal from live data without writing anything."""
    ordered = sorted(clients, key=lambda client: client.pk, reverse=True)
    ids = [client.pk for client in ordered]
    if target_id is None:
        target_id = ordered[0].pk
    if target_id not in ids:
        raise ClientMergeError('Elegí una de las fichas de este grupo para conservar.')
    target = next(client for client in ordered if client.pk == target_id)
    sales_by_client = (
        Venta.objects.filter(cliente_id__in=ids).order_by().values('cliente_id')
        .annotate(sales=Count('pk'), orders=Count('pedido'))
    )
    sale_totals = {row['cliente_id']: row for row in sales_by_client}
    account_totals = {
        row['cuenta__cliente_id']: row
        for row in MovimientoCuenta.objects.filter(cuenta__cliente_id__in=ids)
        .order_by().values('cuenta__cliente_id').annotate(total=Count('pk'), balance=Sum('monto'))
    }
    rows = [
        {
            'client': client,
            'sales': sale_totals.get(client.pk, {}).get('sales', 0),
            'orders': sale_totals.get(client.pk, {}).get('orders', 0),
            'movements': account_totals.get(client.pk, {}).get('total', 0),
            'balance': account_totals.get(client.pk, {}).get('balance', Decimal('0')),
        }
        for client in ordered
    ]
    conflicts = _unique_conflicts(ids)
    price_conflicts = _price_conflicts(ids, target_id)
    matching_orders = _matching_orders(ids)
    pending_messages = _queue_has_pending(ids)
    fingerprint_data = [
        [(r['client'].pk, r['client'].nombre, r['client'].apellido, r['client'].telefono,
          r['client'].whatsapp_number, r['client'].direccion, r['client'].vendedor_asignado_id,
          r['sales'], r['orders'], r['movements'], str(r['balance'])) for r in rows],
        target_id, conflicts, price_conflicts, matching_orders, pending_messages,
    ]
    return {
        'target': target,
        'source_ids': [pk for pk in ids if pk != target_id],
        'rows': rows,
        'sales': sum(r['sales'] for r in rows),
        'orders': sum(r['orders'] for r in rows),
        'movements': sum(r['movements'] for r in rows),
        'balance': sum((r['balance'] for r in rows), Decimal('0')),
        'conflicts': conflicts,
        'price_conflicts': price_conflicts,
        'matching_orders': matching_orders,
        'pending_messages': pending_messages,
        'fingerprint': hashlib.sha256(json.dumps(fingerprint_data, default=str).encode()).hexdigest(),
    }


def _fill_target_details(target, sources):
    updates = {}
    for field in ('telefono', 'whatsapp_number', 'direccion', 'codigo_interno',
                  'formato_preferido_lista_precios', 'vendedor_asignado_id'):
        current = getattr(target, field)
        is_contact = field in ('telefono', 'whatsapp_number')
        if _has_merge_value(current, is_contact):
            continue
        for source in sources:
            value = getattr(source, field)
            if _has_merge_value(value, is_contact):
                updates[field] = value
                break
    if 'vendedor_asignado_id' in updates:
        updates['asignacion_vendedor_confirmada'] = False
        updates['vendedor_sugerido_id'] = None
    if 'whatsapp_number' in updates:
        updates['puede_recibir_whatsapp'] = False
    if updates:
        Cliente.objects.filter(pk=target.pk).update(**updates)
        for field, value in updates.items():
            setattr(target, field, value)


def _has_merge_value(value, is_contact):
    if is_contact:
        return bool(normalize_contact(value))
    return normalize_text(str(value or '')) not in PLACEHOLDERS


def _ensure_target_primary_address(target):
    legacy_address = (target.direccion or '').strip()
    if normalize_text(legacy_address) in PLACEHOLDERS or target.direcciones.filter(es_principal=True).exists():
        return
    address = target.direcciones.filter(direccion_texto__iexact=legacy_address).first()
    if address:
        DireccionCliente.objects.filter(pk=address.pk).update(es_principal=True)
    else:
        DireccionCliente.objects.create(
            cliente=target, direccion_texto=legacy_address, es_principal=True,
            fuente=DireccionCliente.FUENTE_LEGACY,
        )


def _transfer_unique(source, target, model, key):
    rows = model.objects.filter(cliente=source).order_by()
    target_rows = model.objects.filter(cliente=target).order_by()
    if key:
        transferable = rows.exclude(**{f'{key}__in': target_rows.values(key)})
    elif target_rows.exists():
        return rows.count()
    else:
        transferable = rows
    total = rows.count()
    return total - transferable.update(cliente=target)


def _transfer_addresses(source, target):
    addresses = DireccionCliente.objects.filter(cliente=source)
    if target.direcciones.filter(es_principal=True).exists():
        addresses.filter(es_principal=True).update(es_principal=False)
    addresses.update(cliente=target)
    original_address = (source.direccion or '').strip()
    if normalize_text(original_address) not in PLACEHOLDERS and not target.direcciones.filter(
        direccion_texto__iexact=original_address,
    ).exists():
        DireccionCliente.objects.create(
            cliente=target, etiqueta=f'Ficha #{source.pk}', direccion_texto=original_address,
            fuente=DireccionCliente.FUENTE_LEGACY,
            es_principal=not target.direcciones.filter(es_principal=True).exists()
            and normalize_text(target.direccion) in PLACEHOLDERS,
        )


@transaction.atomic
def merge_clients(ids, *, actor, expected_fingerprint, target_id=None, reviewed_order_matches=False):
    """Move records to the chosen client and save the changes needed to undo the merge."""
    if not actor.is_superuser:
        raise PermissionDenied
    clients = list(Cliente.objects.filter(pk__in=ids).select_for_update().order_by('pk'))
    if len(clients) != len(ids) or len(clients) < 2:
        raise ClientMergeError('Las fichas cambiaron o ya se fusionaron. Volvé a la bandeja.')
    accounts = {
        account.cliente_id: account for account in
        CuentaCliente.objects.filter(cliente_id__in=ids).order_by('pk').select_for_update()
    }
    before = _merge_state(ids, lock=True)
    preview = merge_preview(clients, target_id=target_id)
    if preview['fingerprint'] != expected_fingerprint:
        raise ClientMergeError('Los datos cambiaron. Revisá la vista previa actualizada.')
    if preview['pending_messages']:
        raise ClientMergeError('Esperá a que terminen los envíos de WhatsApp pendientes.')
    if preview['matching_orders'] and not reviewed_order_matches:
        raise ClientMergeError('Revisá los pedidos que coinciden y confirmá que son compras distintas.')

    target = preview['target']
    sources = [client for client in reversed(clients) if client.pk != target.pk]
    _fill_target_details(target, sources)
    _ensure_target_primary_address(target)
    target_account = accounts.get(target.pk)
    now = timezone.now()
    for source in sources:
        # Older PDFs fall back to the current client address without a saved delivery address.
        if normalize_text(source.direccion) not in PLACEHOLDERS:
            Pedido.objects.filter(venta__cliente=source, direccion_entrega_texto='').update(
                direccion_entrega_texto=source.direccion,
            )
        source_account = accounts.get(source.pk)
        movement_ids = []
        if source_account:
            movement_ids = list(source_account.movimientos.order_by('pk').values_list('pk', flat=True))
        if source_account and not target_account:
            target_account = source_account
            CuentaCliente.objects.filter(pk=target_account.pk).update(cliente=target)
        elif source_account:
            MovimientoCuenta.objects.filter(pk__in=movement_ids).update(cuenta=target_account)

        moved = {}
        for model in SIMPLE_TRANSFERS:
            rows = model.objects.filter(cliente=source)
            keys = list(rows.order_by('pk').values_list('pk', flat=True))
            if keys:
                rows.update(cliente=target)
                moved[model._meta.label_lower] = keys
        retained = {
            label: count for model, key, label in UNIQUE_TRANSFERS
            if (count := _transfer_unique(source, target, model, key))
        }
        _transfer_addresses(source, target)
        Cliente.all_objects.filter(merged_into=source).update(merged_into=target)
        Cliente.objects.filter(pk=source.pk).update(
            merged_into=target, merged_by=actor, merged_at=now,
            merge_details={
                'target_at_merge': target.pk,
                'source_account': source_account.pk if source_account else None,
                'target_account': target_account.pk if target_account else None,
                'movement_ids': movement_ids, 'moved': moved,
                'retained_conflicts': retained,
            },
        )

    pending_alerts = AlertaClienteInactivo.objects.filter(cliente=target, revisada=False)
    latest_purchase = Venta.objects.filter(cliente=target).order_by('-fecha_compra').values_list(
        'fecha_compra', flat=True,
    ).first()
    latest_alert = pending_alerts.filter(ultima_compra=latest_purchase).order_by(
        '-created_at', '-pk',
    ).first()
    if latest_alert:
        pending_alerts = pending_alerts.exclude(pk=latest_alert.pk)
    pending_alerts.update(revisada=True, revisada_at=now, revisada_por=actor)
    after = _merge_state(ids)
    ClientMergeOperation.objects.create(
        target=target, client_ids=[target.pk, *(source.pk for source in sources)],
        journal=_build_undo_journal(before, after), result_fingerprint=_fingerprint(after),
        created_by=actor,
    )
    return target
