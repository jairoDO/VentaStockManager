from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.core import signing
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_http_methods

from cliente.duplicates import (
    ClientMergeError, duplicate_groups, group_signature, merge_clients, merge_preview,
    merge_undo_problem, undo_client_merge,
)
from cliente.models import ClientDuplicateDismissal, ClientMergeOperation, Cliente


CANDIDATE_SALT = 'client-duplicate-candidate'
PREVIEW_SALT = 'client-merge-preview'
MAX_SELECTION = 50


def _is_superuser(user):
    return user.is_authenticated and user.is_superuser


def _read_selection(request, token, salt):
    payload = signing.loads(token, salt=salt, max_age=30 * 60)
    ids = payload['ids']
    if payload['operator'] != request.user.pk or not 2 <= len(ids) <= MAX_SELECTION:
        raise signing.BadSignature()
    return payload


@user_passes_test(_is_superuser, login_url='/admin/login/')
@require_http_methods(['GET'])
def client_duplicates(request):
    include_possible = request.GET.get('confidence') == 'all'
    clients = Cliente.objects.prefetch_related('direcciones').order_by('pk')
    dismissed = set(ClientDuplicateDismissal.objects.values_list('signature', flat=True))
    candidates = [
        group for group in duplicate_groups(clients, include_possible=include_possible)
        if group['signature'] not in dismissed
    ]
    page = Paginator(candidates, 25).get_page(request.GET.get('page'))
    for group in page.object_list:
        if len(group['ids']) <= MAX_SELECTION:
            group['token'] = signing.dumps(
                {'ids': group['ids'], 'operator': request.user.pk}, salt=CANDIDATE_SALT,
            )
    recent_merges = ClientMergeOperation.objects.select_related(
        'target', 'created_by', 'undone_by',
    ).defer('journal', 'result_fingerprint').order_by('-created_at', '-pk')
    return render(request, 'cliente/duplicates.html', {
        'page': page,
        'include_possible': include_possible,
        'history_page': Paginator(recent_merges, 10).get_page(request.GET.get('history_page')),
    })


@user_passes_test(_is_superuser, login_url='/admin/login/')
@require_http_methods(['GET', 'POST'])
def client_duplicate_review(request):
    try:
        if request.method == 'GET':
            selection = _read_selection(request, request.GET.get('candidate', ''), CANDIDATE_SALT)
        else:
            selection = _read_selection(request, request.POST.get('preview', ''), PREVIEW_SALT)
    except signing.BadSignature:
        messages.error(request, 'La selección venció. Volvé a abrir el grupo desde la bandeja.')
        return redirect('cliente_duplicates')

    ids = selection['ids']
    clients = list(Cliente.objects.filter(pk__in=ids).select_related(
        'vendedor_asignado__usuario',
    ).prefetch_related('direcciones'))
    if len(clients) != len(ids):
        messages.warning(request, 'El grupo cambió. Volvé a revisarlo desde la bandeja.')
        return redirect('cliente_duplicates')

    if request.method == 'GET':
        target_value = request.GET.get('target', '')
        options = {str(pk): pk for pk in ids}
        if target_value and target_value not in options:
            messages.error(request, 'Elegí una ficha de este grupo.')
            return redirect('cliente_duplicates')
        target_id = options.get(target_value, max(ids))
    else:
        target_id = selection.get('target_id', max(ids))

    error = None
    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'dismiss':
            ClientDuplicateDismissal.objects.get_or_create(
                signature=group_signature(ids), defaults={'dismissed_by': request.user},
            )
            messages.success(request, 'Se descartó esta sugerencia de duplicados.')
            return redirect('cliente_duplicates')
        if action == 'merge' and request.POST.get('confirmed') == 'yes':
            try:
                target = merge_clients(
                    ids, actor=request.user, expected_fingerprint=selection['fingerprint'],
                    target_id=target_id,
                    reviewed_order_matches=request.POST.get('reviewed_order_matches') == 'yes',
                )
            except ClientMergeError as exception:
                error = str(exception)
            else:
                messages.success(
                    request, f'La fusión se completó en la ficha #{target.pk}. Podés deshacerla desde el historial.',
                )
                return redirect('cliente_duplicates')
        else:
            error = 'Confirmá que estas fichas corresponden al mismo cliente.'

    preview = merge_preview(clients, target_id=target_id)
    token = signing.dumps(
        {'ids': ids, 'operator': request.user.pk, 'target_id': target_id, 'fingerprint': preview['fingerprint']},
        salt=PREVIEW_SALT,
    )
    return render(request, 'cliente/duplicate_review.html', {
        'preview': preview,
        'preview_token': token,
        'candidate_token': signing.dumps({'ids': ids, 'operator': request.user.pk}, salt=CANDIDATE_SALT),
        'merge_error': error,
    }, status=409 if error else 200)


@user_passes_test(_is_superuser, login_url='/admin/login/')
@require_http_methods(['GET', 'POST'])
def client_merge_undo(request, operation_id):
    operation = get_object_or_404(ClientMergeOperation, pk=operation_id)
    error = None
    if request.method == 'POST':
        if request.POST.get('confirmed') != 'yes':
            error = 'Confirmá que querés volver a separar las fichas.'
        else:
            try:
                undo_client_merge(operation.pk, actor=request.user)
            except ClientMergeError as exception:
                error = str(exception)
            else:
                messages.success(request, 'Fusión deshecha. Las fichas volvieron a estar activas por separado.')
                return redirect('cliente_duplicates')
        operation.refresh_from_db()
    return render(request, 'cliente/merge_undo.html', {
        'operation': operation,
        'undo_error': error,
        'undo_problem': merge_undo_problem(operation),
    }, status=409 if error else 200)
