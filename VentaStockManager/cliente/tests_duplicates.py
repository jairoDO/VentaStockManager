from datetime import date, timedelta
from decimal import Decimal
from urllib.parse import urlencode
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from articulo.models import Articulo
from cliente.duplicates import duplicate_groups, merge_clients, merge_preview
from cliente.models import (
    Cliente, ClientMergeOperation, CuentaCliente, DireccionCliente, MovimientoCuenta, PrecioCliente,
)
from vendedor.models import Vendedor
from venta.models import ArticuloVenta, Pedido, Venta
from wa_campania.models import Campania, EnvioWhatsapp


class ClientDuplicateTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = get_user_model().objects.create_superuser('merge-admin', password='test-password')
        cls.seller = Vendedor.objects.create(usuario=cls.admin, nombre='Ana', apellido='Pérez')
        cls.older = Cliente.objects.create(
            nombre='Ana', apellido='Gómez', telefono='(351) 555-0123',
            direccion='Av. Norte 100', vendedor_asignado=cls.seller,
        )
        cls.newer = Cliente.objects.create(
            nombre='Ana', apellido='Gomez', telefono='+54 9 351 5550123',
            direccion='Calle Sur 234', vendedor_asignado=cls.seller,
        )

    def setUp(self):
        self.client.force_login(self.admin)

    def open_preview(self):
        candidates = self.client.get(reverse('cliente_duplicates'))
        self.assertContains(candidates, 'Nombre y teléfono / WhatsApp')
        group = candidates.context['page'].object_list[0]
        url = reverse('cliente_duplicate_review')
        preview = self.client.get(f'{url}?{urlencode({"candidate": group["token"]})}')
        self.assertContains(preview, f'Fusionar en #{self.newer.pk}')
        return url, preview.context['preview_token']

    def test_merges_to_latest_id_and_preserves_cash_sales_payments_and_stock(self):
        today = date.today()
        item = Articulo.objects.create(nombre='Prueba', stock=20, vencimiento=today)
        old_address = DireccionCliente.objects.create(
            cliente=self.older, direccion_texto=self.older.direccion, es_principal=True,
        )
        old_sale = Venta.objects.create(
            cliente=self.older, vendedor=self.seller, fecha_compra=today, fecha_entrega=today,
        )
        new_sale = Venta.objects.create(
            cliente=self.newer, vendedor=self.seller, fecha_compra=today, fecha_entrega=today,
        )
        ArticuloVenta.objects.create(venta=old_sale, articulo=item, cantidad=2, precio='25')
        ArticuloVenta.objects.create(venta=new_sale, articulo=item, cantidad=1, precio='30')
        Pedido.objects.filter(venta=new_sale).update(pagado=True)
        old_order = old_sale.pedido
        old_account = CuentaCliente.objects.create(cliente=self.older)
        new_account = CuentaCliente.objects.create(cliente=self.newer)
        payment = MovimientoCuenta.objects.create(
            cuenta=old_account, tipo=MovimientoCuenta.TIPO_PAGO, monto=Decimal('15'),
            venta=old_sale, descripcion='Cobro anterior',
        )
        MovimientoCuenta.objects.create(
            cuenta=new_account, tipo=MovimientoCuenta.TIPO_AJUSTE, monto=Decimal('-25'),
        )
        old_price = PrecioCliente.objects.create(
            cliente=self.older, articulo=item, precio_unitario=Decimal('22'),
        )
        PrecioCliente.objects.create(cliente=self.newer, articulo=item, precio_unitario=Decimal('24'))
        item.refresh_from_db()
        stock_before = item.stock
        cash_url = reverse('caja_del_dia')
        cash_fields = (
            'total_vendido', 'total_a_cuenta', 'total_pagos', 'efectivo_esperado',
            'count_ventas', 'count_pagos',
        )
        before = self.client.get(cash_url)
        self.assertEqual(before.context['total_vendido'], Decimal('80'))
        self.assertEqual(before.context['total_pagos'], Decimal('15'))
        self.assertEqual(before.context['efectivo_esperado'], Decimal('45'))
        url, preview = self.open_preview()
        merged = self.client.post(url, {'preview': preview, 'action': 'merge', 'confirmed': 'yes'})
        self.assertRedirects(merged, reverse('cliente_duplicates'))
        after = self.client.get(cash_url)

        self.assertEqual([before.context[k] for k in cash_fields], [after.context[k] for k in cash_fields])
        after_labels = [r['cliente'] for r in after.context['ventas'] + after.context['pagos']]
        self.assertEqual(after_labels, [str(self.newer)] * 3)
        self.assertEqual(Venta.objects.filter(cliente=self.newer).count(), 2)
        self.assertTrue(Pedido.objects.filter(pk=old_order.pk, venta=old_sale, direccion_entrega=old_address).exists())
        order_url = reverse('admin:venta_pedido_change', args=[old_order.pk])
        pdf_url = reverse('generar_pdf_pedido', args=[old_order.pk])
        merged_statement = self.client.get(reverse('cliente_extracto', args=[self.newer.pk]))
        self.assertContains(merged_statement, order_url)
        self.assertContains(merged_statement, pdf_url)
        payment.refresh_from_db()
        self.assertEqual(payment.cuenta_id, new_account.pk)
        self.assertEqual(payment.venta_id, old_sale.pk)
        self.assertEqual(new_account.saldo, Decimal('-10'))
        self.assertEqual(old_account.saldo, Decimal('0'))
        self.assertEqual(self.newer.direcciones.get(es_principal=True).direccion_texto, self.newer.direccion)
        item.refresh_from_db()
        self.assertEqual(item.stock, stock_before)
        self.assertTrue(PrecioCliente.objects.filter(pk=old_price.pk, cliente=self.older).exists())
        self.assertEqual(self.newer.precios_pactados.get().precio_unitario, Decimal('24'))
        archive = Cliente.all_objects.get(pk=self.older.pk)
        self.assertEqual(archive.merged_into_id, self.newer.pk)
        self.assertEqual(archive.merged_by_id, self.admin.pk)
        self.assertEqual(archive.merge_details['retained_conflicts'], {'precios pactados': 1})
        self.assertEqual(archive.merge_details['movement_ids'], [payment.pk])
        self.assertEqual(archive.merge_details['moved']['venta.venta'], [old_sale.pk])
        self.assertFalse(Cliente.objects.filter(pk=self.older.pk).exists())
        self.assertRedirects(
            self.client.get(reverse('cliente_extracto', args=(self.older.pk,))),
            reverse('cliente_extracto', args=(self.newer.pk,)),
        )
        operation = ClientMergeOperation.objects.get()
        undo_url = reverse('cliente_merge_undo', args=[operation.pk])
        self.assertRedirects(self.client.post(undo_url, {'confirmed': 'yes'}), reverse('cliente_duplicates'))
        restored = self.client.get(cash_url)
        old_statement = self.client.get(reverse('cliente_extracto', args=[self.older.pk]))
        new_statement = self.client.get(reverse('cliente_extracto', args=[self.newer.pk]))
        self.assertContains(old_statement, order_url)
        self.assertContains(old_statement, pdf_url)
        self.assertNotContains(new_statement, pdf_url)
        self.assertEqual([before.context[k] for k in cash_fields], [restored.context[k] for k in cash_fields])
        self.assertEqual(before.context['ventas'], restored.context['ventas'])
        self.assertEqual(before.context['pagos'], restored.context['pagos'])
        self.assertFalse(self.newer.direcciones.exists())
        self.assertEqual(self.older.direcciones.get(es_principal=True).pk, old_address.pk)

    def test_stale_or_unconfirmed_preview_leaves_records_intact(self):
        url, preview = self.open_preview()
        self.assertEqual(self.client.post(url, {'preview': preview, 'action': 'merge'}).status_code, 409)
        Cliente.objects.filter(pk=self.older.pk).update(direccion='Otra calle 22')
        response = self.client.post(url, {'preview': preview, 'action': 'merge', 'confirmed': 'yes'})
        self.assertContains(response, 'Los datos cambiaron', status_code=409)
        self.assertEqual(Cliente.objects.count(), 2)

    def test_matching_orders_require_review_and_keep_both_orders_and_cobros(self):
        today = date.today()
        item = Articulo.objects.create(nombre='Chocolates', stock=20, vencimiento=today)
        older_sale = Venta.objects.create(
            cliente=self.older, vendedor=self.seller, fecha_compra=today, fecha_entrega=today,
        )
        newer_sale = Venta.objects.create(
            cliente=self.newer, vendedor=self.seller, fecha_compra=today, fecha_entrega=today,
            descuento_porcentaje=Decimal('50'),
        )
        ArticuloVenta.objects.create(venta=older_sale, articulo=item, cantidad=2, precio='30')
        for _ in range(2):
            ArticuloVenta.objects.create(venta=newer_sale, articulo=item, cantidad=1, precio='60')
        old_order = older_sale.pedido
        new_order = newer_sale.pedido
        Pedido.objects.filter(pk=new_order.pk).update(estado=Pedido.ENTREGADO, pagado=True)
        account = CuentaCliente.objects.create(cliente=self.newer)
        payment = MovimientoCuenta.objects.create(
            cuenta=account, venta=newer_sale, pedido_origen=new_order,
            tipo=MovimientoCuenta.TIPO_PAGO, monto=Decimal('60'),
        )
        url, token = self.open_preview()
        data = {'preview': token, 'action': 'merge', 'confirmed': 'yes'}
        blocked = self.client.post(url, data)
        self.assertContains(blocked, 'Posibles pedidos duplicados', status_code=409)
        self.assertContains(blocked, 'confirmá que son compras distintas', status_code=409)
        self.assertContains(blocked, reverse('admin:venta_pedido_change', args=[old_order.pk]), status_code=409)
        self.assertContains(blocked, reverse('generar_pdf_pedido', args=[new_order.pk]), status_code=409)
        self.assertContains(blocked, '2 × Chocolates', status_code=409)
        compared = blocked.context['preview']['matching_orders'][0]
        self.assertEqual(
            [(row['order_id'], row['state'], row['total'], row['payment']) for row in compared],
            [(old_order.pk, Pedido.PENDIENTE, Decimal('60'), None),
             (new_order.pk, Pedido.ENTREGADO, Decimal('60'), Decimal('60'))],
        )
        self.assertEqual(Cliente.objects.count(), 2)
        self.assertFalse(ClientMergeOperation.objects.exists())

        data['reviewed_order_matches'] = 'yes'
        Pedido.objects.filter(pk=old_order.pk).update(estado=Pedido.ASIGNADO)
        stale = self.client.post(url, data)
        self.assertContains(stale, 'Los datos cambiaron', status_code=409)
        self.assertEqual(Cliente.objects.count(), 2)
        data['preview'] = stale.context['preview_token']
        self.assertRedirects(self.client.post(url, data), reverse('cliente_duplicates'))
        self.assertEqual(
            set(Pedido.objects.filter(venta__cliente=self.newer).values_list('pk', flat=True)),
            {old_order.pk, new_order.pk},
        )
        self.assertTrue(MovimientoCuenta.objects.filter(pk=payment.pk, monto=Decimal('60')).exists())

    def test_order_review_ignores_same_amount_alone_and_matches_within_one_client(self):
        today = date.today()
        first_item = Articulo.objects.create(nombre='Alfajores', stock=20, vencimiento=today)
        second_item = Articulo.objects.create(nombre='Caramelos', stock=20, vencimiento=today)
        for customer, purchase_date, product in (
            (self.older, today, first_item),
            (self.older, today, first_item),
            (self.newer, today, second_item),
            (self.newer, today - timedelta(days=1), first_item),
        ):
            sale = Venta.objects.create(
                cliente=customer, vendedor=self.seller, fecha_compra=purchase_date, fecha_entrega=today,
            )
            ArticuloVenta.objects.create(venta=sale, articulo=product, cantidad=2, precio='30')
        self.assertEqual(merge_preview([self.older, self.newer])['matching_orders'], [])

    def test_can_keep_older_client_and_undo_the_entire_merge(self):
        today = date.today()
        old_address = DireccionCliente.objects.create(
            cliente=self.older, direccion_texto=self.older.direccion, es_principal=True,
        )
        new_address = DireccionCliente.objects.create(
            cliente=self.newer, direccion_texto=self.newer.direccion, es_principal=True,
        )
        Venta.objects.create(
            cliente=self.older, vendedor=self.seller, fecha_compra=today, fecha_entrega=today,
        )
        sales_to_move = [
            Venta.objects.create(
                cliente=self.newer, vendedor=self.seller, fecha_compra=today, fecha_entrega=today,
            )
            for _ in range(2)
        ]
        legacy_order = sales_to_move[1].pedido
        Pedido.objects.filter(pk=legacy_order.pk).update(direccion_entrega=None, direccion_entrega_texto='')
        newer_account = CuentaCliente.objects.create(cliente=self.newer)
        payment = MovimientoCuenta.objects.create(
            cuenta=newer_account, tipo=MovimientoCuenta.TIPO_PAGO,
            monto=Decimal('20'), venta=sales_to_move[0],
        )
        candidates = self.client.get(reverse('cliente_duplicates'))
        candidate = candidates.context['page'].object_list[0]['token']
        path = reverse('cliente_duplicate_review')
        selected = self.client.get(f'{path}?{urlencode({"candidate": candidate, "target": self.older.pk})}')
        self.assertContains(selected, '1 venta actualmente en esta ficha')
        self.assertContains(selected, '2 ventas actualmente en esta ficha')
        self.assertContains(selected, f'Después de fusionar: 3 ventas en la ficha #{self.older.pk}')
        self.assertContains(selected, '3 pedidos con comprobante PDF')
        self.assertContains(selected, f'Pasa a borrador · #{self.newer.pk}')
        self.assertContains(selected, f'Fusionar en #{self.older.pk}')
        self.assertRedirects(self.client.post(path, {
            'preview': selected.context['preview_token'], 'action': 'merge', 'confirmed': 'yes',
        }), reverse('cliente_duplicates'))
        operation = ClientMergeOperation.objects.get()
        self.assertEqual(operation.target_id, self.older.pk)
        self.assertEqual(operation.client_ids, [self.older.pk, self.newer.pk])
        self.assertEqual(Venta.objects.filter(cliente=self.older).count(), 3)
        self.assertEqual(Cliente.objects.count(), 1)
        legacy_order.refresh_from_db()
        self.assertEqual(legacy_order.direccion_entrega_texto, self.newer.direccion)

        undo_url = reverse('cliente_merge_undo', args=[operation.pk])
        self.assertContains(self.client.get(undo_url), 'Confirmar y deshacer')
        self.assertEqual(Cliente.objects.count(), 1)
        self.assertContains(self.client.post(undo_url), 'Confirmá que querés volver', status_code=409)
        self.assertRedirects(self.client.post(undo_url, {'confirmed': 'yes'}), reverse('cliente_duplicates'))
        self.assertEqual(Cliente.objects.count(), 2)
        self.assertEqual(Venta.objects.filter(cliente=self.older).count(), 1)
        self.assertEqual(Venta.objects.filter(cliente=self.newer).count(), 2)
        legacy_order.refresh_from_db()
        self.assertEqual(legacy_order.direccion_entrega_texto, '')
        newer_account.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(newer_account.cliente_id, self.newer.pk)
        self.assertEqual(payment.cuenta_id, newer_account.pk)
        self.assertEqual(payment.venta_id, sales_to_move[0].pk)
        self.assertEqual(self.older.direcciones.get(es_principal=True).pk, old_address.pk)
        self.assertEqual(self.newer.direcciones.get(es_principal=True).pk, new_address.pk)
        operation.refresh_from_db()
        self.assertIsNotNone(operation.undone_at)
        self.assertEqual(operation.undone_by_id, self.admin.pk)
        self.assertContains(self.client.post(undo_url, {'confirmed': 'yes'}), 'ya fue deshecha', status_code=409)

    def test_undo_is_blocked_if_a_new_sale_or_payment_was_added(self):
        path, preview = self.open_preview()
        self.assertRedirects(self.client.post(path, {
            'preview': preview, 'action': 'merge', 'confirmed': 'yes',
        }), reverse('cliente_duplicates'))
        today = date.today()
        sale = Venta.objects.create(
            cliente=self.newer, vendedor=self.seller, fecha_compra=today, fecha_entrega=today,
        )
        account = CuentaCliente.objects.create(cliente=self.newer)
        payment = MovimientoCuenta.objects.create(
            cuenta=account, tipo=MovimientoCuenta.TIPO_PAGO, monto=Decimal('40'), venta=sale,
        )
        operation = ClientMergeOperation.objects.get()
        undo_url = reverse('cliente_merge_undo', args=[operation.pk])
        self.assertNotContains(self.client.get(undo_url), 'Confirmar y deshacer')
        response = self.client.post(undo_url, {'confirmed': 'yes'})
        self.assertContains(response, 'Desde la fusión hubo cambios', status_code=409)
        self.assertTrue(MovimientoCuenta.objects.filter(pk=payment.pk, cuenta=account).exists())
        self.assertEqual(Cliente.objects.count(), 1)
        operation.refresh_from_db()
        self.assertIsNone(operation.undone_at)

    def test_failure_after_transfer_rolls_back_sale_and_movement(self):
        today = date.today()
        sale = Venta.objects.create(
            cliente=self.older, vendedor=self.seller, fecha_compra=today, fecha_entrega=today,
        )
        account = CuentaCliente.objects.create(cliente=self.older)
        CuentaCliente.objects.create(cliente=self.newer)
        payment = MovimientoCuenta.objects.create(
            cuenta=account, tipo=MovimientoCuenta.TIPO_PAGO, monto=Decimal('15'), venta=sale,
        )
        preview = merge_preview([self.older, self.newer])
        with patch('cliente.duplicates._transfer_addresses', side_effect=RuntimeError('test')):
            with self.assertRaises(RuntimeError):
                merge_clients(
                    [self.older.pk, self.newer.pk], actor=self.admin,
                    expected_fingerprint=preview['fingerprint'],
                )
        sale.refresh_from_db()
        payment.refresh_from_db()
        self.assertEqual(sale.cliente_id, self.older.pk)
        self.assertEqual(payment.cuenta_id, account.pk)
        self.assertEqual(Cliente.objects.count(), 2)

    def test_pending_campaign_prevents_merge(self):
        campaign = Campania.objects.create(nombre='Prueba', mensaje='Hola')
        EnvioWhatsapp.objects.create(campania=campaign, cliente=self.older)
        candidates = self.client.get(reverse('cliente_duplicates'))
        token = candidates.context['page'].object_list[0]['token']
        url = reverse('cliente_duplicate_review')
        preview = self.client.get(f'{url}?{urlencode({"candidate": token})}')
        self.assertContains(preview, 'Hay envíos de WhatsApp pendientes')
        response = self.client.post(url, {
            'preview': preview.context['preview_token'], 'action': 'merge', 'confirmed': 'yes',
        })
        self.assertContains(response, 'Esperá a que terminen', status_code=409)
        self.assertEqual(Cliente.objects.count(), 2)

    def test_dismissed_candidate_is_hidden_without_changing_clients(self):
        url, preview = self.open_preview()
        self.assertRedirects(
            self.client.post(url, {'preview': preview, 'action': 'dismiss'}),
            reverse('cliente_duplicates'),
        )
        self.assertContains(self.client.get(reverse('cliente_duplicates')), 'No quedan coincidencias')
        self.assertEqual(Cliente.objects.count(), 2)

    def test_does_not_join_groups_by_inconsistent_shared_fields(self):
        different = Cliente.objects.create(nombre='Otro', apellido='Cliente', telefono='3515550123')
        queryset = Cliente.objects.prefetch_related('direcciones')
        groups = list(duplicate_groups(queryset, include_possible=True))
        self.assertEqual([group['ids'] for group in groups if group['strong']], [(self.older.pk, self.newer.pk)])
        self.assertTrue(any(different.pk in group['ids'] and not group['strong'] for group in groups))

    def test_duplicate_admin_requires_superuser(self):
        staff = get_user_model().objects.create_user('regular-staff', password='test-password', is_staff=True)
        self.client.force_login(staff)
        self.assertEqual(self.client.get(reverse('cliente_duplicates')).status_code, 302)
        self.assertEqual(self.client.post(reverse('cliente_duplicate_review')).status_code, 302)
