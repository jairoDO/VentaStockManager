"""
Pantalla custom Alpine para que el superusuario gestione usuarios
(crear vendedores, crear otros superusuarios, desactivar).

Por qué fuera del admin clásico:
  - El admin de auth.User es genérico y confuso: tiene 20+ campos,
    permisos granulares, grupos. El operador NO debería ver eso.
  - Acá: 3 campos (username, password, nombre completo) + un toggle
    "es superusuario" → User + Vendedor creados automáticamente con
    los flags correctos.
  - Reduce errores: el admin no puede "olvidarse" de marcar is_staff
    o de crear el Vendedor asociado.

Estructura:
  GET  /usuarios/                     → lista de usuarios + form de crear
  POST /usuarios/crear/                → crea User + Vendedor
  POST /usuarios/<id>/desactivar/      → soft-deactivate (is_active=False)
  POST /usuarios/<id>/cambiar-tipo/    → toggle superusuario/vendedor

Auth: requiere `is_superuser`. Vendedores NO ven esta pantalla
(rebote a /admin/ con mensaje).
"""
from __future__ import annotations

from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.views.decorators.http import require_http_methods, require_POST

from vendedor.models import Repartidor, UserContact, Vendedor, WAREHOUSE_USERNAME


def _solo_superuser(u) -> bool:
    """Predicado para user_passes_test."""
    return bool(u.is_authenticated and u.is_superuser)


def _usernames_reservados() -> set[str]:
    """Nombres de acceso con significado especial que no se pueden asignar."""
    return {WAREHOUSE_USERNAME, settings.ADMIN_USERNAME.strip().lower()}


class PersonalDetailsForm(forms.Form):
    first_name = forms.CharField(label='Nombre', max_length=150)
    last_name = forms.CharField(label='Apellido', max_length=150, required=False)
    email = forms.EmailField(label='Correo electrónico', max_length=254, required=False)

    def __init__(self, account, *args, managing=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account
        self.reserved_usernames = _usernames_reservados()
        self.protected_username = account.username.strip().lower() in self.reserved_usernames
        if managing and not self.protected_username:
            self.fields['username'] = forms.CharField(
                label='Usuario de acceso', max_length=150, required=False,
                widget=forms.TextInput(attrs={'required': True, 'autocomplete': 'off'}),
                help_text='Si lo cambiás, la persona deberá ingresar con el nuevo usuario y su contraseña actual.',
            )
            self.initial['username'] = account.username
            self.order_fields(['username'])
        self.seller = getattr(account, 'vendedor', None)
        self.driver = getattr(account, 'repartidor', None)
        first_name, last_name = account.first_name, account.last_name
        if not first_name and self.seller:
            first_name = self.seller.nombre
            if not last_name and self.seller.apellido not in ('Sin apellido', 'Vendedor'):
                last_name = self.seller.apellido
        elif not first_name and self.driver:
            first_name = self.driver.nombre
        self.initial.update(first_name=first_name, last_name=last_name, email=account.email)
        if self.seller:
            self.fields['seller_phone'] = self._phone_field(
                'Teléfono de ventas' if self.driver else 'Teléfono',
            )
            self.initial['seller_phone'] = self.seller.telefono
        if self.driver:
            self.fields['driver_phone'] = self._phone_field(
                'Teléfono de reparto' if self.seller else 'Teléfono',
            )
            self.initial['driver_phone'] = self.driver.telefono
        if not self.seller and not self.driver:
            self.fields['first_name'].required = bool(first_name)
            self.fields['phone'] = self._phone_field('Teléfono')
            self.initial['phone'] = account.personal_contact.phone if hasattr(account, 'personal_contact') else ''

    @staticmethod
    def _phone_field(label):
        return forms.CharField(
            label=label, required=False, max_length=50,
            widget=forms.TextInput(attrs={'type': 'tel', 'autocomplete': 'tel'}),
        )

    def clean_username(self):
        username = self.cleaned_data['username']
        if 'username' not in self.data or username == self.account.username:
            return self.account.username
        username = User.normalize_username(username)
        if not username:
            raise forms.ValidationError('Ingresá un usuario de acceso.')
        if username.lower() in self.reserved_usernames:
            raise forms.ValidationError('Este usuario está reservado para el sistema.')
        if User.objects.exclude(pk=self.account.pk).filter(username__iexact=username).exists():
            raise forms.ValidationError('Ese usuario de acceso ya existe. Elegí otro.')
        return User._meta.get_field('username').clean(username, self.account)

    def clean(self):
        data = super().clean()
        self.full_name = ' '.join(filter(None, (data.get('first_name'), data.get('last_name'))))
        if self.driver and len(self.full_name) > Repartidor._meta.get_field('nombre').max_length:
            self.add_error('last_name', 'El nombre y el apellido juntos pueden tener hasta 150 caracteres.')
        return data

    def save(self):
        data = self.cleaned_data
        changed = set(self.changed_data).intersection(self.data)
        account_fields = changed.intersection({'first_name', 'last_name', 'email', 'username'})
        if account_fields:
            for field in account_fields:
                setattr(self.account, field, data[field])
            self.account.save(update_fields=account_fields)

        name_changed = bool(account_fields.intersection({'first_name', 'last_name'}))
        if self.seller and name_changed:
            self.seller.nombre = data['first_name']
            self.seller.apellido = data['last_name'] or 'Sin apellido'
            self.seller.save(update_fields=['nombre', 'apellido'])
        if self.driver and name_changed:
            self.driver.nombre = self.full_name
            self.driver.save(update_fields=['nombre'])
        if 'seller_phone' in changed:
            self.seller.telefono = data['seller_phone'] or None
            self.seller.save(update_fields=['telefono'])
        if 'driver_phone' in changed:
            self.driver.telefono = data['driver_phone']
            self.driver.save(update_fields=['telefono'])
        if 'phone' in changed:
            UserContact.objects.update_or_create(user=self.account, defaults={'phone': data['phone']})


@login_required
@require_http_methods(['GET', 'POST'])
@transaction.atomic
def edit_profile(request, user_id=None):
    managing = user_id is not None
    if managing and not request.user.is_superuser:
        raise PermissionDenied
    accounts = User.objects.filter(Q(is_staff=True) | Q(repartidor__isnull=False))
    if request.method == 'POST':
        accounts = accounts.select_for_update(of=('self',))
    account = get_object_or_404(accounts, pk=user_id if managing else request.user.pk)
    if not managing and not account.is_staff and not account.repartidor.activo:
        raise PermissionDenied
    if managing:
        return_url = reverse('gestion_usuarios') + f'#user-{account.pk}'
    else:
        return_url = reverse('admin:index' if account.is_staff else 'reparto_panel')
    form = PersonalDetailsForm(account, request.POST if request.method == 'POST' else None, managing=managing)
    if request.method == 'POST' and form.is_valid():
        previous_username = account.username
        try:
            with transaction.atomic():
                form.save()
        except IntegrityError:
            if 'username' not in form.changed_data or not User.objects.filter(username=account.username).exists():
                raise
            form.add_error('username', 'Ese usuario de acceso ya existe. Elegí otro.')
        else:
            if previous_username != account.username:
                messages.success(request, f'Usuario de acceso actualizado de {previous_username} a {account.username}.')
            else:
                messages.success(request, f'Se guardaron los datos de {account.username}.')
            return redirect(return_url if managing else 'my_profile')
    return render(request, 'cliente/edit_profile.html', {
        'form': form, 'account': account, 'managing': managing, 'return_url': return_url,
    })


@user_passes_test(_solo_superuser, login_url='/admin/login/')
def lista_usuarios(request: HttpRequest) -> HttpResponse:
    """
    Lista usuarios administrativos y repartidores. Los repartidores no
    son staff porque solo deben entrar al panel móvil de entregas.
    """
    usuarios_qs = (
        User.objects
        .filter(Q(is_staff=True) | Q(repartidor__isnull=False))
        .distinct()
        .order_by('-is_superuser', 'username')  # superusers primero
        # Vendedor.usuario es OneToOneField → reverse usable con select_related.
        # El accessor en el User es `user.vendedor` (singular, no _set).
        .select_related('vendedor', 'repartidor', 'personal_contact')
    )
    usuarios = []
    for u in usuarios_qs:
        # OneToOne reverse: lanza DoesNotExist si no hay Vendedor asociado.
        # Cubrimos ambos casos: el de superuser sin Vendedor y el muy raro
        # de un staff que se creó por fuera de esta pantalla.
        try:
            vendedor_asociado = u.vendedor
        except Vendedor.DoesNotExist:
            vendedor_asociado = None
        try:
            repartidor_asociado = u.repartidor
        except Repartidor.DoesNotExist:
            repartidor_asociado = None
        usuarios.append({
            'id': u.id,
            'username': u.username,
            'first_name': u.first_name,
            'last_name': u.last_name,
            'email': u.email,
            'is_superuser': u.is_superuser,
            'is_active': u.is_active,
            'last_login': u.last_login,
            'date_joined': u.date_joined,
            'vendedor_nombre': (
                f'{vendedor_asociado.nombre} {vendedor_asociado.apellido}'
                if vendedor_asociado else ''
            ),
            'es_vendedor': vendedor_asociado is not None,
            'repartidor_nombre': str(repartidor_asociado) if repartidor_asociado else '',
            'es_repartidor': repartidor_asociado is not None,
            'telefono': (
                vendedor_asociado.telefono if vendedor_asociado
                else repartidor_asociado.telefono if repartidor_asociado
                else u.personal_contact.phone if hasattr(u, 'personal_contact')
                else ''
            ),
            'es_yo_mismo': u.id == request.user.id,
        })

    tipo_inicial = (request.GET.get('crear') or 'vendedor').lower()
    if tipo_inicial not in ('vendedor', 'repartidor', 'superuser'):
        tipo_inicial = 'vendedor'

    return render(request, 'cliente/gestion_usuarios.html', {
        'usuarios': usuarios,
        'tipo_inicial': tipo_inicial,
        'form_abierto': 'crear' in request.GET,
    })


@user_passes_test(_solo_superuser, login_url='/admin/login/')
@require_POST
def crear_usuario(request: HttpRequest) -> HttpResponse:
    """
    Crea un User nuevo con flags correctos según el tipo elegido:

    - tipo=vendedor: User(is_staff=True, is_superuser=False)
      + crea Vendedor asociado (para que aparezca como vendedor por
        default en venta nueva)

    - tipo=superuser: User(is_staff=True, is_superuser=True)
      + NO crea Vendedor (los admins no cargan ventas normalmente,
        pero si hace falta lo crean a mano después)

    - tipo=repartidor: User(is_staff=False, is_superuser=False)
      + crea Repartidor asociado. Solo puede entrar a /reparto/.

    Validaciones:
      - username único (Django lo enforce con UniqueConstraint)
      - password mínimo 8 chars
      - nombre obligatorio (para crear Vendedor con datos)
    """
    username = (request.POST.get('username') or '').strip()
    password = (request.POST.get('password') or '').strip()
    nombre = (request.POST.get('nombre') or '').strip()
    apellido = (request.POST.get('apellido') or '').strip()
    email = (request.POST.get('email') or '').strip()
    telefono = (request.POST.get('telefono') or '').strip()
    tipo = (request.POST.get('tipo') or 'vendedor').lower()

    if tipo not in ('vendedor', 'repartidor', 'superuser'):
        tipo = 'vendedor'

    # Validaciones simples.
    errors = []
    if not username:
        errors.append('El usuario es obligatorio.')
    if len(password) < 8:
        errors.append('La contraseña tiene que tener al menos 8 caracteres.')
    if not nombre:
        errors.append('El nombre es obligatorio.')
    if len(telefono) > 50:
        errors.append('El teléfono puede tener hasta 50 caracteres.')
    if username and User.objects.filter(username=username).exists():
        errors.append(f'Ya existe un usuario con el nombre "{username}".')
    if username and username.lower() in _usernames_reservados():
        errors.append('Este usuario está reservado para el sistema. Elegí otro.')

    if errors:
        for e in errors:
            messages.error(request, e)
        return HttpResponseRedirect(f'/usuarios/?crear={tipo}#crear')

    # Crear todo en una transacción: si falla la creación del Vendedor
    # asociado, no queda un User huérfano.
    with transaction.atomic():
        user = User.objects.create_user(
            username=username,
            password=password,
            first_name=nombre,
            last_name=apellido,
            email=email,
            is_staff=(tipo != 'repartidor'),
            is_superuser=(tipo == 'superuser'),
        )

        # Crear Vendedor asociado solo para vendedores. Los superusers
        # no lo necesitan (en general administran, no cargan ventas).
        if tipo == 'vendedor':
            Vendedor.objects.create(
                nombre=nombre,
                apellido=apellido or 'Vendedor',
                telefono=telefono or None,
                usuario=user,
            )
        elif tipo == 'repartidor':
            Repartidor.objects.create(
                usuario=user,
                nombre=' '.join(filter(None, (nombre, apellido))),
                telefono=telefono,
            )
        elif telefono:
            UserContact.objects.create(user=user, phone=telefono)

    tipo_legible = {
        'superuser': 'Administrador',
        'repartidor': 'Repartidor',
        'vendedor': 'Vendedor',
    }[tipo]
    messages.success(
        request,
        f'✓ {tipo_legible} "{username}" creado. '
        f'Ya puede entrar con el usuario y contraseña que le diste.',
    )
    return HttpResponseRedirect('/usuarios/')


@user_passes_test(_solo_superuser, login_url='/admin/login/')
@require_POST
def cambiar_tipo(request: HttpRequest, user_id: int) -> HttpResponse:
    """
    Toggle entre superuser y vendedor (cambia el flag is_superuser).
    NO permite que el admin se quite a sí mismo el superuser (anti
    self-lockout).
    """
    user = get_object_or_404(User, pk=user_id)

    if user.id == request.user.id:
        messages.error(
            request,
            'No podés cambiar tu propio tipo. Pedile a otro superusuario '
            'que lo haga si necesitás cambiar tu rol.',
        )
        return HttpResponseRedirect('/usuarios/')

    user.is_superuser = not user.is_superuser
    user.save(update_fields=['is_superuser'])

    nuevo_tipo = 'Superusuario' if user.is_superuser else 'Vendedor'
    messages.success(
        request,
        f'✓ "{user.username}" ahora es {nuevo_tipo}.',
    )
    return HttpResponseRedirect('/usuarios/')


@user_passes_test(_solo_superuser, login_url='/admin/login/')
@require_POST
@transaction.atomic
def agregar_perfil_vendedor(request: HttpRequest, user_id: int) -> HttpResponse:
    """Agrega capacidad de vendedor sin quitar el rol administrativo."""
    user = get_object_or_404(User.objects.select_for_update(), pk=user_id)
    if hasattr(user, 'vendedor'):
        messages.info(request, f'"{user.username}" ya tiene perfil de vendedor.')
        return HttpResponseRedirect('/usuarios/')

    nombre = (user.first_name or user.username).strip()
    apellido = (user.last_name or 'Vendedor').strip()
    contact = getattr(user, 'personal_contact', None)
    Vendedor.objects.create(
        usuario=user,
        nombre=nombre,
        apellido=apellido,
        telefono=contact.phone if contact else None,
    )
    if contact:
        contact.delete()
    messages.success(
        request,
        f'✓ "{user.username}" ahora también puede trabajar como vendedor. '
        'Conservó todos sus permisos de administrador.',
    )
    return HttpResponseRedirect('/usuarios/')


@user_passes_test(_solo_superuser, login_url='/admin/login/')
@require_POST
def desactivar_usuario(request: HttpRequest, user_id: int) -> HttpResponse:
    """
    Soft-deactivate: pone is_active=False. El user no puede loguearse
    pero su historial (ventas que cargó, etc.) se mantiene intacto.

    Anti self-lockout: no podés desactivarte a vos mismo.
    """
    user = get_object_or_404(User, pk=user_id)

    if user.id == request.user.id:
        messages.error(request, 'No podés desactivarte a vos mismo.')
        return HttpResponseRedirect('/usuarios/')

    user.is_active = not user.is_active
    user.save(update_fields=['is_active'])

    estado = 'activado' if user.is_active else 'desactivado'
    messages.success(request, f'✓ "{user.username}" {estado}.')
    return HttpResponseRedirect('/usuarios/')


@user_passes_test(_solo_superuser, login_url='/admin/login/')
@require_POST
def resetear_password(request: HttpRequest, user_id: int) -> HttpResponse:
    """
    Setear una contraseña nueva para un user (útil cuando se la olvida).
    El admin la pone manualmente y se la pasa al vendedor.
    """
    user = get_object_or_404(User, pk=user_id)
    nueva_password = (request.POST.get('nueva_password') or '').strip()

    if len(nueva_password) < 8:
        messages.error(request, 'La contraseña tiene que tener al menos 8 caracteres.')
        return HttpResponseRedirect('/usuarios/')

    user.set_password(nueva_password)
    user.save(update_fields=['password'])
    messages.success(
        request,
        f'✓ Contraseña de "{user.username}" actualizada. '
        'Pasale la nueva al usuario por canal seguro.',
    )
    return HttpResponseRedirect('/usuarios/')
