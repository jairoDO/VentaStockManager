from datetime import date, timedelta

from django.contrib.auth.models import User
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from cliente.models import AlertaClienteInactivo, Cliente
from cliente.tasks_inactividad import procesar_clientes_inactivos
from vendedor.models import Vendedor
from venta.models import Venta


class ClientReviewWorkflowTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.superuser = User.objects.create_superuser(
            username='reviewer',
            email='reviewer@example.com',
            password='test-password',
        )
        cls.seller_user = User.objects.create_user(
            username='maria',
            password='test-password',
        )
        cls.seller = Vendedor.objects.create(
            usuario=cls.seller_user,
            nombre='María',
            apellido='Pérez',
        )
        cls.client_record = Cliente.objects.create(
            nombre='Almacén',
            apellido='Central',
            telefono='3515550101',
            whatsapp_number='5493515550101',
            creado_por=cls.seller_user,
        )

    def setUp(self):
        self.client.force_login(self.superuser)

    def test_new_clients_page_shows_seller_and_review_help(self):
        response = self.client.get(reverse('cliente_clientes_nuevos'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.seller.display_name())
        self.assertContains(response, '¿Qué significa “Revisado”?')
        self.assertContains(response, '✓ Revisado')

    def test_reviewing_new_client_removes_it_from_pending_view(self):
        response = self.client.post(
            reverse('cliente_review_new_client', args=(self.client_record.pk,)),
        )

        self.assertRedirects(response, reverse('cliente_clientes_nuevos'))
        self.client_record.refresh_from_db()
        self.assertTrue(self.client_record.new_client_reviewed)
        self.assertEqual(self.client_record.new_client_reviewed_by, self.superuser)
        self.assertIsNotNone(self.client_record.new_client_reviewed_at)

        page = self.client.get(reverse('cliente_clientes_nuevos'))
        self.assertNotContains(page, 'Almacén Central')
        export = self.client.get(reverse('cliente_clientes_nuevos'), {'export': 'all'})
        self.assertNotContains(export, '3515550101')

    def test_inactive_clients_page_shows_seller_and_review_action(self):
        alert = AlertaClienteInactivo.objects.create(
            cliente=self.client_record,
            ultima_compra=date(2026, 10, 1),
            dias_inactivo=45,
        )

        response = self.client.get(
            reverse('admin:cliente_alertaclienteinactivo_changelist')
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.seller.display_name())
        self.assertContains(response, '¿Qué significa “Revisado”?')
        self.assertContains(
            response,
            reverse('admin:cliente_alertaclienteinactivo_review', args=(alert.pk,)),
        )

    def test_reviewing_inactive_client_removes_it_from_default_inbox(self):
        alert = AlertaClienteInactivo.objects.create(
            cliente=self.client_record,
            ultima_compra=date(2026, 10, 1),
            dias_inactivo=45,
        )

        response = self.client.post(
            reverse('admin:cliente_alertaclienteinactivo_review', args=(alert.pk,)),
        )

        inbox_url = reverse('admin:cliente_alertaclienteinactivo_changelist')
        self.assertRedirects(response, inbox_url)
        alert.refresh_from_db()
        self.assertTrue(alert.revisada)
        self.assertEqual(alert.revisada_por, self.superuser)
        self.assertIsNotNone(alert.revisada_at)

        page = self.client.get(inbox_url)
        self.assertNotContains(page, self.client_record.nombre_completo())
        reviewed = self.client.get(inbox_url, {'revisada__exact': '1'})
        self.assertContains(reviewed, self.client_record.nombre_completo())

    def test_inactivity_task_waits_for_a_new_purchase_after_review(self):
        last_purchase = timezone.now().date() - timedelta(days=75)
        for purchase_date in (last_purchase, last_purchase + timedelta(days=15)):
            Venta.objects.create(
                cliente=self.client_record,
                vendedor=self.seller,
                fecha_compra=purchase_date,
                fecha_entrega=purchase_date,
            )
            self.assertEqual(procesar_clientes_inactivos()['alertas_creadas'], 1)
            alert = AlertaClienteInactivo.objects.get(
                cliente=self.client_record, revisada=False,
            )
            self.client.post(reverse('admin:cliente_alertaclienteinactivo_review', args=(alert.pk,)))
            self.assertEqual(procesar_clientes_inactivos()['alertas_creadas'], 0)

    def test_review_actions_require_post(self):
        alert = AlertaClienteInactivo.objects.create(cliente=self.client_record)
        for url in (
            reverse('cliente_review_new_client', args=(self.client_record.pk,)),
            reverse('admin:cliente_alertaclienteinactivo_review', args=(alert.pk,)),
        ):
            self.assertEqual(self.client.get(url).status_code, 405)
