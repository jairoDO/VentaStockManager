from django.urls import path
from .views import (
    mostrar_todos_los_clientes,
    procesar_nuevo_cliente,
    ListaArticulosView,
    ClienteAutocomplete,
    extracto_cliente,
    clientes_nuevos,
    review_new_client,
)
from .views_movimientos import registrar_movimiento, crear_cuenta_cliente
from .views_duplicates import client_duplicates, client_duplicate_review, client_merge_undo
from .views_cartera import gestionar_cartera_clientes
from .views_rutas import gestionar_rutas_semanales

urlpatterns = [
    path('duplicados/', client_duplicates, name='cliente_duplicates'),
    path('duplicados/revisar/', client_duplicate_review, name='cliente_duplicate_review'),
    path('duplicados/fusiones/<int:operation_id>/deshacer/', client_merge_undo, name='cliente_merge_undo'),
    path('cartera/', gestionar_cartera_clientes, name='cliente_cartera'),
    path('rutas-semanales/', gestionar_rutas_semanales, name='cliente_rutas_semanales'),
    path('nuevos/', clientes_nuevos, name='cliente_clientes_nuevos'),
    path(
        'nuevos/<int:cliente_id>/review/',
        review_new_client,
        name='cliente_review_new_client',
    ),
    path('mostrar_todos_los_clientes/', mostrar_todos_los_clientes, name='clientes'),
    path('procesar_nuevo_cliente/', procesar_nuevo_cliente, name='procesar_cliente'),
    path('mis-articulos/', ListaArticulosView.as_view(), name='mis_articulos'),
    path('cliente-autocomplete/', ClienteAutocomplete.as_view(), name='cliente-autocomplete'),
    # Pantalla custom "extracto del cliente" — accesible desde el
    # ClienteAdmin (botón "Ver extracto") o directamente por URL.
    # Este urls.py cuelga de /clientes/ en el root URLconf, así que
    # la URL pública final es /clientes/<id>/extracto/.
    path('<int:cliente_id>/extracto/', extracto_cliente, name='cliente_extracto'),
    # Pantalla custom Alpine para registrar pagos/deudas. Reemplaza el
    # form de /admin/cliente/movimientocuenta/add/ que tenía bugs
    # visuales irresolubles con material-admin (inputs invisibles).
    path('<int:cliente_id>/movimiento/', registrar_movimiento, name='cliente_registrar_movimiento'),
    # Endpoint JSON para crear la CuentaCliente cuando no existe.
    # Disparado desde el modal de la pantalla "Cobrar y generar PDF".
    path('<int:cliente_id>/crear-cuenta/', crear_cuenta_cliente, name='cliente_crear_cuenta'),
]

# NOTA: la gestión de usuarios (/usuarios/...) vive en cliente/urls_usuarios.py
# y se monta en raíz desde VentaStockManager/urls.py. Va en módulo aparte
# porque conceptualmente NO es de clientes (es admin del sistema) y queremos
# que la URL pública sea /usuarios/, no /clientes/usuarios/.
