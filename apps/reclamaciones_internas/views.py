from django.shortcuts import render
import csv
import io
import logging
from collections import Counter
from datetime import date, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.core.mail import EmailMessage
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from apps.reclamaciones.models import Defecto, Reclamacion
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from functools import wraps
from openpyxl import Workbook
from openpyxl.chart import BarChart, DoughnutChart, Reference
from openpyxl.styles import Alignment, Font, PatternFill
from apps.areas.models import Area
from core.user_messages import mensaje_error_guardado
from apps.usuarios.permissions import tiene_permiso, usuarios_con_permiso
from .models import (
    Prioridad,
    EstatusReclamacionInterna,
    ReclamacionInterna,
    EvidenciaReclamacionInterna,
)

Usuario = get_user_model()
logger = logging.getLogger(__name__)


def requiere_permiso_submodulo(permiso):
    """Protege una operación con el permiso específico de su submódulo."""
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not tiene_permiso(request.user, permiso):
                messages.error(request, 'No tienes permisos para realizar esta acción.')
                return redirect('reclamaciones_int')
            return view(request, *args, **kwargs)

        return wrapped

    return decorator


@login_required
def areas(request):
    search_query = request.GET.get('search', '').strip()
    queryset = Area.objects.all()

    if search_query:
        queryset = queryset.filter(nombre__icontains=search_query)

    queryset = queryset.order_by('nombre')
    paginator = Paginator(queryset, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    edit_id = request.GET.get('edit_id')
    edit_item = Area.objects.filter(pk=edit_id).first() if edit_id else None

    return render(request, 'reclamaciones_internas/areas.html', {
        'items': page_obj.object_list,
        'page_obj': page_obj,
        'edit_item': edit_item,
        'search_query': search_query,
        'total_results': paginator.count,
    })


@login_required
@requiere_permiso_submodulo('areas.add_area')
def area_crear(request):
    if request.method != 'POST':
        return redirect('areas')

    nombre = request.POST.get('nombre', '').strip()

    if not nombre:
        messages.error(request, 'El nombre del área es obligatorio.')
        return redirect('areas')

    if Area.objects.filter(nombre__iexact=nombre).exists():
        messages.error(request, 'Esta área ya existe.')
        return redirect('areas')

    Area.objects.create(nombre=nombre)
    messages.success(request, 'Área creada correctamente.')
    return redirect('areas')


@login_required
@requiere_permiso_submodulo('areas.change_area')
def area_editar(request, item_id):
    area = get_object_or_404(Area, pk=item_id)

    if request.method == 'POST':
        nombre = request.POST.get('nombre', '').strip()

        if not nombre:
            messages.error(request, 'El nombre del área es obligatorio.')
            return redirect('areas')

        if Area.objects.filter(nombre__iexact=nombre).exclude(pk=item_id).exists():
            messages.error(request, 'Ya existe otra área con ese nombre.')
        else:
            area.nombre = nombre
            area.save()
            messages.success(request, 'Área actualizada correctamente.')

    return redirect('areas')


@login_required
@requiere_permiso_submodulo('areas.delete_area')
def area_eliminar(request, item_id):
    area = get_object_or_404(Area, pk=item_id)

    if request.method == 'POST':
        tiene_usuarios = Usuario.objects.filter(area=area).exists()
        tiene_reclamaciones_internas = ReclamacionInterna.objects.filter(
            area_responsable=area
        ).exists()
        tiene_reclamaciones = Reclamacion.objects.filter(
            areas_involucradas=area
        ).exists()

        if (
            tiene_usuarios
            or tiene_reclamaciones_internas
            or tiene_reclamaciones
        ):
            mensajes_relaciones = []

            if tiene_usuarios:
                mensajes_relaciones.append('usuarios')
            if tiene_reclamaciones_internas:
                mensajes_relaciones.append('reclamaciones internas')
            if tiene_reclamaciones:
                mensajes_relaciones.append('reclamaciones')

            messages.error(
                request,
                'No se puede eliminar el área porque está relacionada con '
                + ', '.join(mensajes_relaciones)
                + '. Conserva el área para mantener el historial.'
            )
        else:
            area.delete()
            messages.success(request, 'Área eliminada correctamente.')

    return redirect('areas')

def get_status(status_name):
    """
    Regresa el objeto EstatusReclamacionInterna por descripción.

    Los estatus válidos son:
        1 - Sin atender
        2 - En proceso
        3 - Pendiente de validación
        4 - Cerrado
    """
    status = EstatusReclamacionInterna.objects.filter(descripcion=status_name).first()
    if status:
        return status
    return EstatusReclamacionInterna.objects.order_by('id_estatus').first()

def get_status_id(status_name):
    status = get_status(status_name)
    return status.id_estatus if status else None

def get_cerrado_id():
    return get_status_id('Cerrado')

def calcular_dias_retraso(reclamacion):
    """
    Calcula días de retraso en vivo.

    - Sin fecha compromiso: 0
    - Cerrada: fecha_cierre - fecha_compromiso
    - Abierta: hoy - fecha_compromiso
    """
    if not reclamacion.fecha_compromiso:
        return 0

    cerrado_id = get_cerrado_id()

    if reclamacion.estatus_id == cerrado_id:
        if not reclamacion.fecha_cierre:
            return 0
        dias = (reclamacion.fecha_cierre - reclamacion.fecha_compromiso).days
    else:
        dias = (date.today() - reclamacion.fecha_compromiso).days

    return max(dias, 0)

def usuario_puede_ver_reclamaciones_internas(user):
    return tiene_permiso(
        user,
        'reclamaciones_internas.view_reclamacioninterna',
    )


def usuario_puede_modificar_reclamaciones_internas(user):
    return tiene_permiso(
        user,
        'reclamaciones_internas.change_reclamacioninterna',
    )


def usuario_puede_cerrar_reclamaciones_internas(user):
    return tiene_permiso(
        user,
        'reclamaciones_internas.close_reclamacioninterna',
    )


def url_regreso_reclamacion(request):
    candidato = request.POST.get('next') or request.GET.get('next')
    rutas_permitidas = {
        reverse('mis_reclamaciones_internas'),
        reverse('seguimiento_reclamaciones_internas'),
        reverse('reclamaciones_por_cerrar'),
        reverse('reportes_reclamaciones_internas'),
        reverse('reclamaciones_internas_create'),
    }

    if (
        candidato
        and url_has_allowed_host_and_scheme(
            candidato,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        )
        and urlsplit(candidato).path in rutas_permitidas
    ):
        return candidato

    if usuario_puede_cerrar_reclamaciones_internas(request.user):
        return reverse('reclamaciones_por_cerrar')
    return reverse('seguimiento_reclamaciones_internas')


def redirigir_a_detalle_reclamacion(item_id, return_url):
    url = reverse('reclamacion_interna_detail', args=[item_id])
    return redirect(f'{url}?{urlencode({"next": return_url})}')


def responsables_disponibles():
    return usuarios_con_permiso(
        Usuario.objects.filter(is_active=True).exclude(email=''),
        'reclamaciones_internas.view_reclamacioninterna',
    ).order_by('nombre', 'username')


def validar_archivo(archivo, etiqueta, extensiones, obligatorio=False):
    if not archivo:
        if obligatorio:
            raise ValidationError(f'Debes adjuntar {etiqueta}.')
        return

    if not archivo.name.lower().endswith(extensiones):
        raise ValidationError(f'{etiqueta} tiene una extensión no permitida.')

    if archivo.size > 10 * 1024 * 1024:
        raise ValidationError(f'{etiqueta} no puede superar los 10 MB.')


def borrar_archivo_anterior(archivo, folio):
    if not archivo or not archivo.name:
        return True

    try:
        archivo.storage.delete(archivo.name)
    except Exception:
        logger.exception(
            'No se pudo borrar un archivo reemplazado de la reclamación interna #%s.',
            folio,
        )
        return False
    return True


def requiere_operacion_reclamaciones_internas(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not usuario_puede_ver_reclamaciones_internas(request.user):
            messages.error(request, 'No tienes autorización para acceder a este módulo.')
            return redirect('home')
        if request.user.is_anonymous:
            messages.info(request, 'Tu rol solo permite consultar este mÃ³dulo.')
        return view(request, *args, **kwargs)

    return wrapped


def requiere_catalogo_reclamaciones_internas(view):
    @wraps(view)
    def wrapped(request, *args, **kwargs):
        if not usuario_puede_modificar_reclamaciones_internas(request.user):
            messages.error(request, 'Tu rol no permite administrar este catálogo.')
            return redirect('reclamaciones_int')
        return view(request, *args, **kwargs)

    return wrapped


def requiere_permiso_submodulo(permiso):
    """Protege un submódulo con el permiso de su propio modelo."""
    def decorator(view):
        @wraps(view)
        def wrapped(request, *args, **kwargs):
            if not tiene_permiso(request.user, permiso):
                messages.error(request, 'No tienes permisos para acceder a esta sección.')
                return redirect('reclamaciones_int')
            return view(request, *args, **kwargs)

        return wrapped

    return decorator

def enviar_notificacion_nueva_reclamacion(reclamacion):
    responsable = reclamacion.responsable
    if not responsable or not responsable.email:
        return False

    asunto = f'Nueva Reclamación Interna #{reclamacion.id_folio}'

    cuerpo = f"""
Hola,

Se te ha asignado una nueva reclamación interna.

Folio: {reclamacion.id_folio}
Responsable: {responsable.nombre or responsable.username}
Emisor: {reclamacion.emisor or 'N/A'}

Fecha de emisión: {reclamacion.fecha_emision}

Ingresa al sistema, descarga el formato 8D y completa el seguimiento.
"""

    correo = EmailMessage(subject=asunto, body=cuerpo, to=[responsable.email])
    return bool(correo.send(fail_silently=False))

def enviar_notificacion_rechazo(reclamacion, motivo=None):
    responsable = reclamacion.responsable
    if not responsable or not responsable.email:
        return False

    asunto = f'Reclamación interna #{reclamacion.id_folio} rechazada'

    cuerpo = f"""
Hola,

La reclamación interna #{reclamacion.id_folio}
fue RECHAZADA por el emisor.

Regresó al estatus "En proceso" para que el responsable
corrija el formato 8D y vuelva a cargar la documentación.

Folio: {reclamacion.id_folio}
Responsable: {responsable.nombre or responsable.username}
Emisor: {reclamacion.emisor or 'N/A'}

Motivo del rechazo:
{motivo or 'El emisor no especificó un motivo.'}

Por favor ingresa al sistema para actualizar el formato 8D y la documentación.
"""

    correo = EmailMessage(subject=asunto, body=cuerpo, to=[responsable.email])
    return bool(correo.send(fail_silently=False))

def crear_reclamacion_desde_formulario(request):
    defecto_id = request.POST.get('id_defecto')
    defecto = Defecto.objects.filter(pk=defecto_id).first()
    if not defecto:
        raise ValidationError('Selecciona un defecto válido.')

    prioridad_id = request.POST.get('id_prioridad') or None
    prioridad = None

    if prioridad_id:
        prioridad = Prioridad.objects.filter(id_prioridad=prioridad_id).first()
        if not prioridad:
            raise ValidationError('La prioridad seleccionada no existe.')

    responsable_id = request.POST.get('id_responsable')
    responsable = responsables_disponibles().filter(pk=responsable_id).first()
    if not responsable:
        raise ValidationError('Selecciona un responsable activo con acceso al módulo y correo registrado.')

    ayuda_visual_pdf = request.FILES.get('ayuda_visual_pdf')
    formato_8d = request.FILES.get('formato_8d')
    validar_archivo(ayuda_visual_pdf, 'la alerta de calidad en PDF', ('.pdf',), obligatorio=True)
    validar_archivo(formato_8d, 'el formato 8D en Excel', ('.xls', '.xlsx'), obligatorio=True)

    fecha_emision_input = request.POST.get('fecha_emision', '').strip()
    if fecha_emision_input:
        try:
            fecha_emision = datetime.strptime(fecha_emision_input, '%Y-%m-%d').date()
        except ValueError as error:
            raise ValidationError('Selecciona una fecha de emisión válida.') from error
    else:
        fecha_emision = date.today()
    fecha_compromiso = None

    if prioridad and prioridad.dias_resolucion is not None:
        fecha_compromiso = fecha_emision + timedelta(days=prioridad.dias_resolucion)

    estatus = get_status('Sin atender')

    if not estatus:
        raise ValueError('No existen estatus configurados.')

    reclamacion = ReclamacionInterna.objects.create(
        defecto=defecto,
        prioridad=prioridad,
        usuario_creador=request.user,
        emisor=request.user.nombre or request.user.username,
        responsable=responsable,
        area_responsable=responsable.area,
        fecha_emision=fecha_emision,
        fecha_compromiso=fecha_compromiso,
        estatus=estatus,
        dias_retraso=0,
        ayuda_visual_pdf=ayuda_visual_pdf,
        formato_8d=formato_8d,
    )

    return reclamacion

@login_required
def reclamaciones_internas(request):
    if not usuario_puede_ver_reclamaciones_internas(request.user):
        messages.error(request, 'No tienes autorización para acceder a este módulo.')
        return redirect('home')

    registros = ReclamacionInterna.objects.filter(
        usuario_creador=request.user
    ).select_related(
        'defecto',
        'prioridad',
        'area_responsable',
        'responsable',
        'estatus'
    ).order_by('-id_folio')[:20]

    return render(request, 'reclamaciones_internas/reclamaciones_internas.html', {
        'today': date.today(),
        'prioridades': Prioridad.objects.order_by('Prioridad'),
        'registros': registros,
        'puede_cerrar_reclamaciones': usuario_puede_cerrar_reclamaciones_internas(request.user),
    })

@login_required
@requiere_permiso_submodulo('reclamaciones_internas.add_reclamacioninterna')
def reclamaciones_internas_create(request):
    if not usuario_puede_ver_reclamaciones_internas(request.user):
        messages.error(request, 'No tienes autorización.')
        return redirect('home')

    if request.method == 'POST':
        try:
            reclamacion = crear_reclamacion_desde_formulario(request)
            try:
                notificacion_enviada = enviar_notificacion_nueva_reclamacion(reclamacion)
            except Exception:
                logger.exception('No se pudo notificar al responsable de la reclamación interna #%s.', reclamacion.id_folio)
                notificacion_enviada = False

            if notificacion_enviada:
                messages.success(request, 'Reclamación interna registrada y responsable notificado por correo.')
            else:
                messages.warning(request, 'La reclamación se registró, pero no se pudo enviar el correo al responsable.')
            return redirect('reclamaciones_internas_create')
        except Exception as error:
            messages.error(
                request,
                f'No se pudo registrar la reclamación interna: {mensaje_error_guardado(error)}'
            )

    search_query = request.GET.get('search', '').strip()

    queryset = ReclamacionInterna.objects.filter(
        usuario_creador=request.user
    ).select_related(
        'defecto',
        'prioridad',
        'area_responsable',
        'responsable',
        'estatus'
    )

    if search_query and search_query.isdigit():
        queryset = queryset.filter(id_folio__icontains=search_query)

    queryset = queryset.order_by('-id_folio')

    paginator = Paginator(queryset, 10)
    page_obj = paginator.get_page(request.GET.get('page'))

    retraso_map = {
        r.id_folio: calcular_dias_retraso(r)
        for r in page_obj.object_list
    }

    return render(request, 'reclamaciones_internas/generar_registro.html', {
        'today': date.today(),
        'defectos': Defecto.objects.order_by('descripcion'),
        'prioridades': Prioridad.objects.order_by('Prioridad'),
        'responsables': responsables_disponibles(),
        'items': page_obj.object_list,
        'page_obj': page_obj,
        'total_results': paginator.count,
        'search_query': search_query,
        'retraso_map': retraso_map,
    })
    
@login_required
@requiere_permiso_submodulo('reclamaciones_internas.change_reclamacioninterna')
def reclamacion_interna_editar(request, item_id):
    if not usuario_puede_modificar_reclamaciones_internas(request.user):
        messages.error(request, 'Tu rol no permite editar reclamaciones internas.')
        return redirect('reclamaciones_internas_create')

    reclamacion = get_object_or_404(
        ReclamacionInterna,
        id_folio=item_id,
        usuario_creador=request.user
    )

    if request.method != 'POST':
        return redirect('reclamaciones_internas_create')

    defecto_id = request.POST.get('id_defecto')
    prioridad_id = request.POST.get('id_prioridad') or None
    responsable_id = request.POST.get('id_responsable') or None

    defecto = Defecto.objects.filter(pk=defecto_id).first()
    if not defecto:
        messages.error(request, 'Selecciona un defecto válido.')
        return redirect('reclamaciones_internas_create')

    # Validar prioridad
    prioridad = None
    if prioridad_id:
        prioridad = Prioridad.objects.filter(
            id_prioridad=prioridad_id
        ).first()

        if not prioridad:
            messages.error(request, 'La prioridad seleccionada no existe.')
            return redirect('reclamaciones_internas_create')

    responsable = responsables_disponibles().filter(pk=responsable_id).first()
    if not responsable:
        messages.error(request, 'Selecciona un responsable activo con acceso al módulo y correo registrado.')
        return redirect('reclamaciones_internas_create')

    # Guardar cambios
    cambio_responsable = reclamacion.responsable_id != responsable.id
    reclamacion.defecto = defecto
    reclamacion.prioridad = prioridad
    reclamacion.responsable = responsable
    reclamacion.area_responsable = responsable.area

    # Recalcular fecha compromiso si cambia prioridad
    if prioridad and prioridad.dias_resolucion is not None:
        reclamacion.fecha_compromiso = (
            reclamacion.fecha_emision
            + timedelta(days=prioridad.dias_resolucion)
        )
    else:
        reclamacion.fecha_compromiso = None

    reclamacion.dias_retraso = calcular_dias_retraso(reclamacion)

    reclamacion.save()
    if cambio_responsable:
        try:
            if not enviar_notificacion_nueva_reclamacion(reclamacion):
                messages.warning(request, 'El responsable se actualizó, pero no se pudo enviar el correo de notificación.')
        except Exception:
            logger.exception('No se pudo notificar al nuevo responsable de la reclamación interna #%s.', reclamacion.id_folio)
            messages.warning(request, 'El responsable se actualizó, pero no se pudo enviar el correo de notificación.')

    messages.success(
        request,
        f'Reclamación interna #{reclamacion.id_folio} actualizada correctamente.'
    )

    return redirect('reclamaciones_internas_create')


@login_required
@requiere_permiso_submodulo('reclamaciones_internas.delete_reclamacioninterna')
def reclamacion_interna_eliminar(request, item_id):
    if not usuario_puede_modificar_reclamaciones_internas(request.user):
        messages.error(request, 'Tu rol no permite eliminar reclamaciones internas.')
        return redirect('reclamaciones_internas_create')

    reclamacion = get_object_or_404(
        ReclamacionInterna,
        id_folio=item_id,
        usuario_creador=request.user
    )

    if request.method != 'POST':
        return redirect('reclamaciones_internas_create')

    folio = reclamacion.id_folio

    try:
        reclamacion.delete()

        messages.success(
            request,
            f'Reclamación interna #{folio} eliminada correctamente.'
        )

    except Exception as error:
        messages.error(
            request,
            f'No se pudo eliminar la reclamación interna #{folio}: '
            f'{mensaje_error_guardado(error)}'
        )

    return redirect('reclamaciones_internas_create')

@login_required
def mis_reclamaciones_internas(request):
    cerrado_id = get_cerrado_id()

    asignacion = Q(responsable=request.user)
    if request.user.area_id:
        asignacion |= Q(
            responsable__isnull=True,
            area_responsable_id=request.user.area_id,
        )

    queryset = ReclamacionInterna.objects.filter(asignacion).exclude(
        estatus_id=cerrado_id
    ).select_related(
        'prioridad',
        'estatus',
        'usuario_creador',
        'responsable',
        'area_responsable',
    ).order_by('fecha_compromiso')

    paginator = Paginator(queryset, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    retraso_map = {
        r.id_folio: calcular_dias_retraso(r)
        for r in page_obj.object_list
    }

    return render(request, 'reclamaciones_internas/mis_reclamaciones_int.html', {
        'reclamaciones': page_obj.object_list,
        'page_obj': page_obj,
        'total_results': paginator.count,
        'today': date.today(),
        'cerrado_id': cerrado_id,
        'retraso_map': retraso_map
    })

@login_required
def seguimiento_reclamaciones_internas(request):
    if not usuario_puede_ver_reclamaciones_internas(request.user):
        messages.error(request, 'No tienes autorización para acceder a este módulo.')
        return redirect('home')

    cerrado_id = get_cerrado_id()
    search_query = request.GET.get('search', '').strip()

    asignacion = Q(responsable=request.user)
    if request.user.area_id:
        asignacion |= Q(
            responsable__isnull=True,
            area_responsable_id=request.user.area_id,
        )

    queryset = ReclamacionInterna.objects.filter(asignacion).exclude(
        estatus_id=cerrado_id
    ).select_related(
        'prioridad',
        'estatus',
        'usuario_creador',
        'responsable',
        'area_responsable',
    )

    if search_query.isdigit():
        queryset = queryset.filter(id_folio=int(search_query))

    queryset = queryset.order_by('fecha_compromiso')

    paginator = Paginator(queryset, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    retraso_map = {
        r.id_folio: calcular_dias_retraso(r)
        for r in page_obj.object_list
    }

    return render(request, 'reclamaciones_internas/seguimiento.html', {
        'reclamaciones': page_obj.object_list,
        'page_obj': page_obj,
        'total_results': paginator.count,
        'today': date.today(),
        'cerrado_id': cerrado_id,
        'retraso_map': retraso_map,
        'search_query': search_query
    })

@login_required
def reclamaciones_por_cerrar(request):
    if not usuario_puede_ver_reclamaciones_internas(request.user):
        messages.error(request, 'No tienes autorización para acceder a este módulo.')
        return redirect('home')

    if not usuario_puede_cerrar_reclamaciones_internas(request.user):
        messages.error(request, 'No tienes permiso para validar y cerrar reclamaciones internas.')
        return redirect('reclamaciones_int')

    search_query = request.GET.get('search', '').strip()
    reclamaciones = ReclamacionInterna.objects.select_related(
        'prioridad',
        'estatus',
        'area_responsable',
        'responsable',
        'usuario_creador'
    )

    if search_query:
        filtros = (
            Q(emisor__icontains=search_query)
            | Q(usuario_creador__nombre__icontains=search_query)
            | Q(usuario_creador__username__icontains=search_query)
            | Q(responsable__nombre__icontains=search_query)
            | Q(responsable__username__icontains=search_query)
            | Q(area_responsable__nombre__icontains=search_query)
            | Q(prioridad__Prioridad__icontains=search_query)
            | Q(estatus__descripcion__icontains=search_query)
        )
        folio_query = search_query.lstrip('#').strip()
        if folio_query.isdecimal():
            filtros |= Q(id_folio=int(folio_query))
        reclamaciones = reclamaciones.filter(filtros)

    reclamaciones = reclamaciones.order_by('-fecha_emision', '-id_folio')

    paginator = Paginator(reclamaciones, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    return render(request, 'reclamaciones_internas/por_cerrar.html', {
        'reclamaciones': page_obj.object_list,
        'page_obj': page_obj,
        'total_results': paginator.count,
        'today': date.today(),
        'search_query': search_query,
        'pendiente_validacion_id': get_status_id('Pendiente de validación'),
    })

@login_required
def reclamacion_interna_detail(request, item_id):
    if not usuario_puede_ver_reclamaciones_internas(request.user):
        messages.error(request, 'No tienes autorización para acceder a este módulo.')
        return redirect('home')

    return_url = url_regreso_reclamacion(request)
    reclamacion = get_object_or_404(
        ReclamacionInterna.objects.select_related(
            'defecto',
            'prioridad',
            'estatus',
            'area_responsable',
            'responsable__area',
            'usuario_creador__area',
        ).prefetch_related('evidencias'),
        pk=item_id
    )

    en_proceso_id = get_status_id('En proceso')
    pendiente_validacion_id = get_status_id('Pendiente de validación')
    cerrado_id = get_cerrado_id()
    es_responsable = request.user.id == reclamacion.responsable_id
    if not reclamacion.responsable_id and request.user.area_id:
        es_responsable = request.user.area_id == reclamacion.area_responsable_id

    if request.method == 'POST':
        if request.POST.get('cerrar_reclamacion'):
            if not usuario_puede_cerrar_reclamaciones_internas(request.user):
                messages.error(request, 'No tienes permiso para cerrar reclamaciones internas.')
                return redirigir_a_detalle_reclamacion(item_id, return_url)

            if reclamacion.estatus_id != pendiente_validacion_id:
                messages.error(request, 'Solo se pueden cerrar reclamaciones pendientes de validación.')
                return redirigir_a_detalle_reclamacion(item_id, return_url)

            if not reclamacion.formato_8d or not reclamacion.evidencia_firma_pdf:
                messages.error(request, 'La reclamación requiere el Excel 8D actualizado y el PDF firmado antes de cerrarse.')
                return redirigir_a_detalle_reclamacion(item_id, return_url)

            reclamacion.estatus_id = cerrado_id
            reclamacion.fecha_cierre = date.today()
            reclamacion.dias_retraso = calcular_dias_retraso(reclamacion)
            reclamacion.save()

            messages.success(request, 'Reclamación interna cerrada correctamente.')
            if request.POST.get('cerrar_desde_lista'):
                return redirect('reclamaciones_por_cerrar')
            return redirigir_a_detalle_reclamacion(item_id, return_url)

        if not usuario_puede_modificar_reclamaciones_internas(request.user):
            messages.error(request, 'No tienes permisos para modificar esta reclamación interna.')
            return redirigir_a_detalle_reclamacion(item_id, return_url)

        if request.POST.get('rechazar_reclamacion'):
            if (
                request.user.id != reclamacion.usuario_creador_id
                or reclamacion.estatus_id != pendiente_validacion_id
            ):
                messages.error(request, 'Solo el emisor puede rechazar una reclamación pendiente de validación.')
                return redirigir_a_detalle_reclamacion(item_id, return_url)

            motivo = request.POST.get('motivo_rechazo', '').strip() or None
            pdf_firmado_anterior = reclamacion.evidencia_firma_pdf
            reclamacion.evidencia_firma_pdf = None
            reclamacion.formato_8d_actualizado = False
            reclamacion.estatus_id = en_proceso_id
            reclamacion.dias_retraso = calcular_dias_retraso(reclamacion)
            reclamacion.save()
            if not borrar_archivo_anterior(pdf_firmado_anterior, reclamacion.id_folio):
                messages.warning(request, 'La reclamación regresó a En proceso, pero no se pudo eliminar el PDF firmado anterior.')

            try:
                notificacion_enviada = enviar_notificacion_rechazo(reclamacion, motivo)
            except Exception:
                logger.exception('No se pudo notificar el rechazo de la reclamación interna #%s.', reclamacion.id_folio)
                notificacion_enviada = False

            if notificacion_enviada:
                messages.warning(request, 'La reclamación fue rechazada, regresó a En proceso y el responsable fue notificado.')
            else:
                messages.warning(request, 'La reclamación regresó a En proceso, pero no se pudo notificar al responsable.')
            return redirigir_a_detalle_reclamacion(item_id, return_url)

        if es_responsable:
            excel_8d = request.FILES.get('formato_8d')
            pdf_firmado = request.FILES.get('evidencia_firma_pdf')

            try:
                validar_archivo(excel_8d, 'el formato 8D en Excel', ('.xls', '.xlsx'))
                validar_archivo(pdf_firmado, 'la evidencia PDF firmada', ('.pdf',))
            except ValidationError as error:
                messages.error(request, mensaje_error_guardado(error))
                return redirigir_a_detalle_reclamacion(item_id, return_url)

            if pdf_firmado and not excel_8d and not reclamacion.formato_8d_actualizado:
                messages.error(request, 'Primero carga el Excel 8D actualizado; después podrás adjuntar el PDF firmado.')
                return redirigir_a_detalle_reclamacion(item_id, return_url)

            if not excel_8d and not pdf_firmado:
                messages.error(request, 'Adjunta el Excel 8D actualizado o el PDF firmado antes de guardar.')
                return redirigir_a_detalle_reclamacion(item_id, return_url)

            archivo_8d_anterior = reclamacion.formato_8d
            pdf_firmado_anterior = reclamacion.evidencia_firma_pdf
            if excel_8d:
                reclamacion.formato_8d = excel_8d
                reclamacion.formato_8d_actualizado = True
                if not pdf_firmado:
                    reclamacion.evidencia_firma_pdf = None
            if pdf_firmado:
                reclamacion.evidencia_firma_pdf = pdf_firmado
            if not reclamacion.responsable_id:
                reclamacion.responsable = request.user
                reclamacion.area_responsable = request.user.area

            if excel_8d:
                reclamacion.estatus_id = en_proceso_id

            if pdf_firmado and reclamacion.formato_8d_actualizado:
                reclamacion.estatus_id = pendiente_validacion_id
            elif excel_8d:
                reclamacion.estatus_id = en_proceso_id

            reclamacion.dias_retraso = calcular_dias_retraso(reclamacion)
            reclamacion.save()

            limpieza_correcta = True
            if excel_8d and archivo_8d_anterior:
                limpieza_correcta = borrar_archivo_anterior(
                    archivo_8d_anterior,
                    reclamacion.id_folio,
                ) and limpieza_correcta
            if pdf_firmado_anterior and (pdf_firmado or excel_8d):
                limpieza_correcta = borrar_archivo_anterior(
                    pdf_firmado_anterior,
                    reclamacion.id_folio,
                ) and limpieza_correcta

            messages.success(request, 'Reclamación interna actualizada correctamente.')
            if not limpieza_correcta:
                messages.warning(request, 'Los documentos se actualizaron, pero no se pudo borrar algún archivo anterior.')
            return redirigir_a_detalle_reclamacion(item_id, return_url)

    dias_retraso = calcular_dias_retraso(reclamacion)

    return render(request, 'reclamaciones_internas/detalle.html', {
        'reclamacion': reclamacion,
        'today': date.today(),
        'cerrado_id': cerrado_id,
        'pendiente_validacion_id': pendiente_validacion_id,
        'dias_retraso': dias_retraso,
        'puede_cerrar_reclamaciones': usuario_puede_cerrar_reclamaciones_internas(request.user),
        'es_responsable': es_responsable,
        'return_url': return_url,
    })

@login_required
def prioridades(request):
    search_query = request.GET.get('search', '').strip()
    queryset = Prioridad.objects.all()

    if search_query:
        queryset = queryset.filter(Prioridad__icontains=search_query)

    queryset = queryset.order_by('Prioridad')

    paginator = Paginator(queryset, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    edit_id = request.GET.get('edit_id')
    edit_item = Prioridad.objects.filter(pk=edit_id).first() if edit_id else None

    return render(request, 'reclamaciones_internas/prioridades.html', {
        'items': page_obj.object_list,
        'page_obj': page_obj,
        'edit_item': edit_item,
        'search_query': search_query,
        'total_results': paginator.count
    })

@login_required
@requiere_permiso_submodulo('reclamaciones_internas.add_prioridad')
def prioridad_crear(request):
    if request.method != 'POST':
        return redirect('prioridades')

    nombre = request.POST.get('prioridad', '').strip()
    descripcion = request.POST.get('descripcion', '').strip() or None
    dias = request.POST.get('dias_resolucion', '0').strip()

    if not nombre:
        messages.error(request, 'El nombre de la prioridad es obligatorio.')
        return redirect('prioridades')

    if Prioridad.objects.filter(Prioridad__iexact=nombre).exists():
        messages.error(request, 'Esta prioridad ya existe.')
        return redirect('prioridades')

    Prioridad.objects.create(
        Prioridad=nombre,
        descripcion=descripcion,
        dias_resolucion=int(dias) if dias.isdigit() else 0
    )

    messages.success(request, 'Prioridad creada correctamente.')
    return redirect('prioridades')


@login_required
@requiere_permiso_submodulo('reclamaciones_internas.change_prioridad')
def prioridad_editar(request, item_id):
    prioridad = get_object_or_404(Prioridad, pk=item_id)

    if request.method == 'POST':
        nombre = request.POST.get('prioridad', '').strip()
        descripcion = request.POST.get('descripcion', '').strip() or None
        dias = request.POST.get('dias_resolucion', '0').strip()

        if not nombre:
            messages.error(request, 'El nombre de la prioridad es obligatorio.')
            return redirect('prioridades')

        if Prioridad.objects.filter(Prioridad__iexact=nombre).exclude(pk=item_id).exists():
            messages.error(request, 'Ya existe otra prioridad con ese nombre.')
            return redirect('prioridades')

        prioridad.Prioridad = nombre
        prioridad.descripcion = descripcion
        prioridad.dias_resolucion = int(dias) if dias.isdigit() else 0
        prioridad.save()

        messages.success(request, 'Prioridad actualizada correctamente.')

    return redirect('prioridades')

@login_required
@requiere_permiso_submodulo('reclamaciones_internas.delete_prioridad')
def prioridad_eliminar(request, item_id):
    prioridad = get_object_or_404(Prioridad, pk=item_id)

    if request.method == 'POST':
        if ReclamacionInterna.objects.filter(prioridad=prioridad).exists():
            messages.error(
                request,
                'No se puede eliminar la prioridad porque tiene reclamaciones internas relacionadas.'
            )
        else:
            prioridad.delete()
            messages.success(request, 'Prioridad eliminada correctamente.')

    return redirect('prioridades')

def _reportes_filtered_query(request):
    queryset = ReclamacionInterna.objects.select_related(
        'defecto',
        'prioridad',
        'area_responsable',
        'responsable',
        'estatus',
        'usuario_creador'
    )

    search = request.GET.get('search', '').strip()
    responsable_id = request.GET.get('responsable')
    area_id = request.GET.get('area')
    defecto_id = request.GET.get('defecto')
    prioridad_id = request.GET.get('prioridad')
    estatus_id = request.GET.get('estatus')
    fecha_desde = request.GET.get('fecha_desde')
    fecha_hasta = request.GET.get('fecha_hasta')

    if search.isdigit():
        queryset = queryset.filter(id_folio=int(search))

    if responsable_id:
        queryset = queryset.filter(responsable_id=responsable_id)

    if area_id:
        queryset = queryset.filter(area_responsable_id=area_id)

    if defecto_id:
        queryset = queryset.filter(defecto_id=defecto_id)

    if prioridad_id:
        queryset = queryset.filter(prioridad_id=prioridad_id)

    if estatus_id:
        queryset = queryset.filter(estatus_id=estatus_id)

    if fecha_desde:
        queryset = queryset.filter(fecha_emision__gte=fecha_desde)

    if fecha_hasta:
        queryset = queryset.filter(fecha_emision__lte=fecha_hasta)

    return queryset.order_by('-id_folio')


def construir_graficas_reclamaciones_internas(reclamaciones):
    estado_counter = Counter()
    prioridad_counter = Counter()
    responsable_counter = Counter()
    area_counter = Counter()
    defecto_counter = Counter()

    for reclamacion in reclamaciones:
        estado_counter[
            reclamacion.estatus.descripcion if reclamacion.estatus else 'Sin estatus'
        ] += 1
        prioridad_counter[
            reclamacion.prioridad.Prioridad if reclamacion.prioridad else 'Sin prioridad'
        ] += 1
        responsable_counter[
            (
                reclamacion.responsable.nombre or reclamacion.responsable.username
                if reclamacion.responsable
                else (
                    reclamacion.area_responsable.nombre
                    if reclamacion.area_responsable
                    else 'Sin responsable'
                )
            )
        ] += 1
        area_counter[
            reclamacion.area_responsable.nombre
            if reclamacion.area_responsable
            else 'Sin área'
        ] += 1
        defecto_counter[
            reclamacion.defecto.descripcion if reclamacion.defecto else 'Sin defecto'
        ] += 1

    return {
        'estatus': [
            {'nombre': nombre, 'total': total}
            for nombre, total in estado_counter.most_common()
        ],
        'prioridades': [
            {'nombre': nombre, 'total': total}
            for nombre, total in prioridad_counter.most_common()
        ],
        'responsables': [
            {'nombre': nombre, 'total': total}
            for nombre, total in responsable_counter.most_common(3)
        ],
        'areas': [
            {'nombre': nombre, 'total': total}
            for nombre, total in area_counter.most_common(3)
        ],
        'defectos': [
            {'nombre': nombre, 'total': total}
            for nombre, total in defecto_counter.most_common(3)
        ],
    }


def crear_libro_excel_reclamaciones_internas(reclamaciones, graficas):
    workbook = Workbook()
    resumen = workbook.active
    resumen.title = 'Resumen'
    resumen.sheet_view.showGridLines = False
    resumen.merge_cells('A1:N1')
    resumen['A1'] = 'Reporte de reclamaciones internas'
    resumen['A1'].font = Font(size=16, bold=True, color='FFFFFF')
    resumen['A1'].fill = PatternFill('solid', fgColor='17365D')
    resumen['A2'] = f'Generado: {datetime.now():%d/%m/%Y %H:%M}'

    registros = workbook.create_sheet('Reclamaciones')
    registros.sheet_view.showGridLines = False
    encabezados = [
        'Folio',
        'Emisor',
        'Defecto',
        'Responsable',
        'Prioridad',
        'Estatus',
        'Fecha Emisión',
        'Fecha Compromiso',
        'Fecha Cierre',
        'Días Retraso',
        'Alerta de calidad PDF',
        'Formato 8D Excel',
        'PDF firmado',
    ]
    registros.append(encabezados)

    for reclamacion in reclamaciones:
        responsable = (
            reclamacion.responsable.nombre or reclamacion.responsable.username
            if reclamacion.responsable
            else (
                reclamacion.area_responsable.nombre
                if reclamacion.area_responsable
                else ''
            )
        )
        registros.append([
            reclamacion.id_folio,
            reclamacion.emisor or '',
            reclamacion.defecto.descripcion if reclamacion.defecto else '',
            responsable,
            reclamacion.prioridad.Prioridad if reclamacion.prioridad else '',
            reclamacion.estatus.descripcion if reclamacion.estatus else '',
            reclamacion.fecha_emision,
            reclamacion.fecha_compromiso,
            reclamacion.fecha_cierre,
            calcular_dias_retraso(reclamacion),
            reclamacion.ayuda_visual_pdf.name if reclamacion.ayuda_visual_pdf else '',
            reclamacion.formato_8d.name if reclamacion.formato_8d else '',
            reclamacion.evidencia_firma_pdf.name if reclamacion.evidencia_firma_pdf else '',
        ])

    header_fill = PatternFill('solid', fgColor='17365D')
    for cell in registros[1]:
        cell.font = Font(bold=True, color='FFFFFF')
        cell.fill = header_fill
        cell.alignment = Alignment(horizontal='center')

    registros.freeze_panes = 'A2'
    registros.auto_filter.ref = registros.dimensions
    for column, width in {
        'A': 10, 'B': 22, 'C': 25, 'D': 28, 'E': 18, 'F': 24,
        'G': 17, 'H': 18, 'I': 17, 'J': 14, 'K': 38, 'L': 38, 'M': 38,
    }.items():
        registros.column_dimensions[column].width = width
    for row in registros.iter_rows(min_row=2, min_col=7, max_col=9):
        for cell in row:
            cell.number_format = 'dd/mm/yyyy'

    datos = workbook.create_sheet('Datos gráficas')
    datos.sheet_view.showGridLines = False
    fuentes = [
        ('Estatus', 'estatus', 1, 'doughnut', 'A4'),
        ('Prioridades', 'prioridades', 4, 'doughnut', 'H4'),
        ('Top responsables', 'responsables', 7, 'bar', 'A20'),
        ('Top áreas', 'areas', 10, 'bar', 'H20'),
        ('Top defectos', 'defectos', 13, 'bar', 'A36'),
    ]

    for titulo, clave, columna, tipo, posicion in fuentes:
        datos.cell(row=1, column=columna, value=titulo)
        datos.cell(row=2, column=columna, value='Categoría')
        datos.cell(row=2, column=columna + 1, value='Cantidad')
        datos.cell(row=2, column=columna + 2, value='Etiqueta de gráfica')
        filas = graficas[clave] or [{'nombre': 'Sin datos', 'total': 0}]
        for indice, item in enumerate(filas, start=3):
            datos.cell(row=indice, column=columna, value=item['nombre'])
            datos.cell(row=indice, column=columna + 1, value=item['total'])
            datos.cell(
                row=indice,
                column=columna + 2,
                value=f"{item['nombre']} ({item['total']})",
            )

        chart = DoughnutChart() if tipo == 'doughnut' else BarChart()
        chart.title = titulo
        chart.style = 10
        chart.height = 8
        chart.width = 13
        chart.add_data(
            Reference(datos, min_col=columna + 1, min_row=2, max_row=2 + len(filas)),
            titles_from_data=True,
        )
        chart.set_categories(
            Reference(datos, min_col=columna + 2, min_row=3, max_row=2 + len(filas))
        )
        if tipo == 'doughnut':
            chart.holeSize = 55
            chart.legend.position = 'b'
        else:
            chart.type = 'bar'
            chart.grouping = 'clustered'
            chart.legend = None
            chart.x_axis.title = 'Cantidad'
            chart.y_axis.title = 'Categoría'
        resumen.add_chart(chart, posicion)

    for cell in datos[1] + datos[2]:
        if cell.value:
            cell.font = Font(bold=True, color='FFFFFF')
            cell.fill = header_fill

    workbook.active = 0
    return workbook


@login_required
def reportes_reclamaciones_internas(request):
    if not tiene_permiso(request.user, 'reclamaciones_internas.view_reportes'):
        messages.error(request, 'No tienes permisos para consultar reportes.')
        return redirect('home')

    queryset = _reportes_filtered_query(request)

    paginator = Paginator(queryset, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    items_con_retraso = [
        (reclamacion, calcular_dias_retraso(reclamacion))
        for reclamacion in page_obj.object_list
    ]

    graficas = construir_graficas_reclamaciones_internas(queryset)

    return render(request, 'reclamaciones_internas/reportes.html', {
        'items': page_obj.object_list,
        'items_con_retraso': items_con_retraso,
        'page_obj': page_obj,
        'total_results': paginator.count,
        'graficas': graficas,
        'responsables': responsables_disponibles(),
        'areas': Area.objects.order_by('nombre'),
        'defectos': Defecto.objects.order_by('descripcion'),
        'prioridades': Prioridad.objects.order_by('Prioridad'),
        'estatus_list': EstatusReclamacionInterna.objects.order_by('id_estatus'),
        'selected_responsable': request.GET.get('responsable'),
        'selected_area': request.GET.get('area'),
        'selected_defecto': request.GET.get('defecto'),
        'selected_prioridad': request.GET.get('prioridad'),
        'selected_estatus': request.GET.get('estatus'),
        'fecha_desde': request.GET.get('fecha_desde', ''),
        'fecha_hasta': request.GET.get('fecha_hasta', ''),
        'search_query': request.GET.get('search', ''),
        'today': date.today()
    })


@login_required
def reportes_exportar_excel(request):
    if not tiene_permiso(request.user, 'reclamaciones_internas.view_reportes'):
        messages.error(request, 'No tienes permisos para consultar reportes.')
        return redirect('home')

    reclamaciones = list(_reportes_filtered_query(request))
    graficas = construir_graficas_reclamaciones_internas(reclamaciones)
    workbook = crear_libro_excel_reclamaciones_internas(reclamaciones, graficas)

    output = io.BytesIO()
    workbook.save(output)
    filename = f"reporte_reclamaciones_internas_{datetime.now():%Y%m%d_%H%M}.xlsx"
    response = HttpResponse(
        output.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@login_required
def reportes_exportar_csv(request):
    if not tiene_permiso(request.user, 'reclamaciones_internas.view_reportes'):
        messages.error(request, 'No tienes permisos para consultar reportes.')
        return redirect('home')

    reclamaciones = _reportes_filtered_query(request)

    response = HttpResponse(content_type='text/csv; charset=utf-8')
    filename = f"reporte_reclamaciones_internas_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"

    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    response.write('\ufeff')

    writer = csv.writer(response, delimiter=';')

    writer.writerow([
        'Folio',
        'Emisor',
        'Defecto',
        'Responsable',
        'Prioridad',
        'Estatus',
        'Fecha Emisión',
        'Fecha Compromiso',
        'Fecha Cierre',
        'Días Retraso',
        'Alerta de calidad PDF',
        'Formato 8D Excel',
        'PDF firmado'
    ])

    for r in reclamaciones:
        writer.writerow([
            r.id_folio,
            r.emisor or '',
            r.defecto.descripcion if r.defecto else '',
            (
                r.responsable.nombre or r.responsable.username
                if r.responsable
                else (r.area_responsable.nombre if r.area_responsable else '')
            ),
            r.prioridad.Prioridad if r.prioridad else '',
            r.estatus.descripcion if r.estatus else '',
            r.fecha_emision.strftime('%Y-%m-%d') if r.fecha_emision else '',
            r.fecha_compromiso.strftime('%Y-%m-%d') if r.fecha_compromiso else '',
            r.fecha_cierre.strftime('%Y-%m-%d') if r.fecha_cierre else '',
            calcular_dias_retraso(r),
            r.ayuda_visual_pdf.name if r.ayuda_visual_pdf else '',
            r.formato_8d.name if r.formato_8d else '',
            r.evidencia_firma_pdf.name if r.evidencia_firma_pdf else '',
        ])

    return response


@login_required
def estatus_reclamaciones_internas(request):
    search_query = request.GET.get('search', '').strip()
    queryset = EstatusReclamacionInterna.objects.all()

    if search_query:
        queryset = queryset.filter(descripcion__icontains=search_query)

    queryset = queryset.order_by('id_estatus')
    paginator = Paginator(queryset, 20)
    page_obj = paginator.get_page(request.GET.get('page'))

    edit_id = request.GET.get('edit_id')
    edit_item = EstatusReclamacionInterna.objects.filter(pk=edit_id).first() if edit_id else None

    return render(request, 'reclamaciones_internas/estatus.html', {
        'items': page_obj.object_list,
        'page_obj': page_obj,
        'edit_item': edit_item,
        'search_query': search_query,
        'total_results': paginator.count,
    })


@login_required
@requiere_permiso_submodulo('reclamaciones_internas.add_estatusreclamacioninterna')
def estatus_crear(request):
    if request.method != 'POST':
        return redirect('estatus_reclamaciones_internas')

    descripcion = request.POST.get('descripcion', '').strip()

    if not descripcion:
        messages.error(request, 'La descripción del estatus es obligatoria.')
        return redirect('estatus_reclamaciones_internas')

    if EstatusReclamacionInterna.objects.filter(descripcion__iexact=descripcion).exists():
        messages.error(request, 'Este estatus ya existe.')
        return redirect('estatus_reclamaciones_internas')

    EstatusReclamacionInterna.objects.create(descripcion=descripcion)

    messages.success(request, 'Estatus creado correctamente.')
    return redirect('estatus_reclamaciones_internas')


@login_required
@requiere_permiso_submodulo('reclamaciones_internas.change_estatusreclamacioninterna')
def estatus_editar(request, item_id):
    estatus = get_object_or_404(EstatusReclamacionInterna, id_estatus=item_id)

    if request.method == 'POST':
        descripcion = request.POST.get('descripcion', '').strip()

        if not descripcion:
            messages.error(request, 'La descripción del estatus es obligatoria.')
            return redirect('estatus_reclamaciones_internas')

        if EstatusReclamacionInterna.objects.filter(descripcion__iexact=descripcion).exclude(id_estatus=item_id).exists():
            messages.error(request, 'Ya existe otro estatus con esa descripción.')
            return redirect('estatus_reclamaciones_internas')

        estatus.descripcion = descripcion
        estatus.save()

        messages.success(request, 'Estatus actualizado correctamente.')

    return redirect('estatus_reclamaciones_internas')


@login_required
@requiere_permiso_submodulo('reclamaciones_internas.delete_estatusreclamacioninterna')
def estatus_eliminar(request, item_id):
    if request.method != 'POST':
        return redirect('estatus_reclamaciones_internas')

    estatus = get_object_or_404(EstatusReclamacionInterna, id_estatus=item_id)

    try:
        estatus.delete()
        messages.success(request, 'Estatus eliminado correctamente.')
    except ProtectedError:
        messages.error(request, 'No se puede eliminar este estatus porque está siendo utilizado por una reclamación.')

    return redirect('estatus_reclamaciones_internas')
