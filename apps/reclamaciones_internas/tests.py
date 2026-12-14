from io import BytesIO
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase
from django.test import override_settings
from django.urls import reverse
from openpyxl import load_workbook

from apps.reclamaciones.models import Defecto
from apps.usuarios.models import Rol
from .models import EstatusReclamacionInterna, Prioridad, ReclamacionInterna
from .views import (
    construir_graficas_reclamaciones_internas,
    crear_libro_excel_reclamaciones_internas,
)


class ExportarReclamacionesInternasExcelTests(SimpleTestCase):
    def crear_reclamacion(self, folio, estatus):
        return SimpleNamespace(
            id_folio=folio,
            emisor='Calidad',
            defecto=SimpleNamespace(descripcion='Falla de paso'),
            responsable=SimpleNamespace(nombre='Ana', username='ana'),
            area_responsable=SimpleNamespace(nombre='Calidad'),
            prioridad=SimpleNamespace(Prioridad='Alta'),
            estatus=SimpleNamespace(descripcion=estatus),
            fecha_emision=date(2026, 12, 1),
            fecha_compromiso=date(2026, 12, 5),
            fecha_cierre=None,
            ayuda_visual_pdf=SimpleNamespace(name='ayuda.pdf'),
            formato_8d=SimpleNamespace(name='formato.xlsx'),
            evidencia_firma_pdf=SimpleNamespace(name='firmado.pdf'),
        )

    def test_excel_includes_filtered_rows_and_all_report_charts(self):
        reclamaciones = [
            self.crear_reclamacion(2, 'En proceso'),
            self.crear_reclamacion(1, 'Cerrado'),
        ]
        graficas = construir_graficas_reclamaciones_internas(reclamaciones)

        with patch(
            'apps.reclamaciones_internas.views.calcular_dias_retraso',
            return_value=3,
        ):
            workbook = crear_libro_excel_reclamaciones_internas(
                reclamaciones,
                graficas,
            )
            output = BytesIO()
            workbook.save(output)

        exported = load_workbook(BytesIO(output.getvalue()))
        self.assertEqual(exported.sheetnames, ['Resumen', 'Reclamaciones', 'Datos gráficas'])
        self.assertEqual(len(exported['Resumen']._charts), 5)
        for chart in exported['Resumen']._charts:
            self.assertIsNone(chart.dLbls)
        self.assertEqual(exported['Reclamaciones']['A2'].value, 2)
        self.assertEqual(exported['Reclamaciones']['J2'].value, 3)
        self.assertEqual(exported['Datos gráficas']['A3'].value, 'En proceso')
        self.assertEqual(exported['Datos gráficas']['C3'].value, 'En proceso (1)')

    def test_excel_creates_charts_when_filters_return_no_rows(self):
        graficas = construir_graficas_reclamaciones_internas([])
        workbook = crear_libro_excel_reclamaciones_internas([], graficas)

        self.assertEqual(len(workbook['Resumen']._charts), 5)
        self.assertEqual(workbook['Datos gráficas']['A3'].value, 'Sin datos')


class CierreReclamacionesInternasTests(TestCase):
    def setUp(self):
        self.view_permission = Permission.objects.get(
            content_type__app_label='reclamaciones_internas',
            codename='view_reclamacioninterna',
        )
        self.close_permission = Permission.objects.get(
            content_type__app_label='reclamaciones_internas',
            codename='close_reclamacioninterna',
        )
        self.pending_status, _ = EstatusReclamacionInterna.objects.get_or_create(
            descripcion='Pendiente de validación',
        )
        self.in_process_status, _ = EstatusReclamacionInterna.objects.get_or_create(
            descripcion='En proceso',
        )
        self.closed_status, _ = EstatusReclamacionInterna.objects.get_or_create(
            descripcion='Cerrado',
        )
        self.user_model = get_user_model()
        self.creator = self.create_user('Emisor', 'emisor')

    def create_user(self, role_name, username, can_close=False):
        role, _ = Rol.objects.get_or_create(nombre=role_name)
        role.permissions.add(self.view_permission)
        if can_close:
            role.permissions.add(self.close_permission)
        return self.user_model.objects.create_user(
            username=username,
            email=f'{username}@example.com',
            password='test-password',
            nombre=username,
            rol=role,
        )

    def create_claim(self, creator=None, status=None):
        creator = creator or self.creator
        return ReclamacionInterna.objects.create(
            usuario_creador=creator,
            emisor=creator.nombre,
            fecha_emision=date.today(),
            estatus=status or self.pending_status,
            ayuda_visual_pdf='reclamaciones_internas/ayudas_visuales/prueba.pdf',
            formato_8d='reclamaciones_internas/formatos_8d/prueba.xlsx',
            evidencia_firma_pdf='reclamaciones_internas/firmas/prueba.pdf',
        )

    def login_as(self, user):
        self.client.force_login(
            user,
            backend='django.contrib.auth.backends.ModelBackend',
        )

    def test_roles_with_close_permission_can_close_pending_claims(self):
        for role_name, username in (
            ('QA AUTORIZADO', 'qa'),
            ('ADMINISTRADOR DE CALIDAD', 'admin'),
        ):
            with self.subTest(role=role_name):
                claim = self.create_claim()
                user = self.create_user(role_name, username, can_close=True)
                self.login_as(user)

                with patch(
                    'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
                    return_value=True,
                ):
                    detail_response = self.client.get(
                        reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                    )
                    response = self.client.post(
                        reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                        {'cerrar_reclamacion': '1'},
                    )

                claim.refresh_from_db()
                self.assertEqual(detail_response.status_code, 200)
                self.assertContains(detail_response, 'Cerrar reclamación')
                self.assertEqual(response.status_code, 302)
                self.assertEqual(
                    response['Location'].split('?', 1)[0],
                    reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                )
                self.assertEqual(claim.estatus_id, self.closed_status.id_estatus)
                self.assertEqual(claim.fecha_cierre, date.today())

    def test_legacy_role_name_without_permission_cannot_close_claim(self):
        claim = self.create_claim()
        user = self.create_user('ENCARGADO QA', 'qa_without_close_permission')
        self.login_as(user)

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            response = self.client.post(
                reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                {'cerrar_reclamacion': '1'},
            )

        claim.refresh_from_db()
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response['Location'].split('?', 1)[0],
            reverse('reclamacion_interna_detail', args=[claim.id_folio]),
        )
        self.assertEqual(claim.estatus_id, self.pending_status.id_estatus)
        self.assertIsNone(claim.fecha_cierre)

    def test_emitter_cannot_close_a_claim(self):
        claim = self.create_claim()
        self.login_as(self.creator)

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            detail_response = self.client.get(
                reverse('reclamacion_interna_detail', args=[claim.id_folio]),
            )
            self.client.post(
                reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                {'cerrar_reclamacion': '1'},
            )

        claim.refresh_from_db()
        self.assertNotContains(detail_response, 'Cerrar reclamación')
        self.assertEqual(claim.estatus_id, self.pending_status.id_estatus)
        self.assertIsNone(claim.fecha_cierre)

    def test_qa_cannot_close_claim_before_validation(self):
        claim = self.create_claim(status=self.closed_status)
        qa_user = self.create_user('ENCARGADO QA', 'qa_not_pending', can_close=True)
        self.login_as(qa_user)

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            self.client.post(
                reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                {'cerrar_reclamacion': '1'},
            )

        claim.refresh_from_db()
        self.assertEqual(claim.estatus_id, self.closed_status.id_estatus)
        self.assertIsNone(claim.fecha_cierre)

    def test_claim_cannot_close_without_the_signed_pdf(self):
        claim = self.create_claim()
        claim.evidencia_firma_pdf = ''
        claim.save(update_fields=['evidencia_firma_pdf'])
        qa_user = self.create_user('ENCARGADO QA', 'qa_missing_pdf', can_close=True)
        self.login_as(qa_user)

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            self.client.post(
                reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                {'cerrar_reclamacion': '1'},
            )

        claim.refresh_from_db()
        self.assertEqual(claim.estatus_id, self.pending_status.id_estatus)
        self.assertIsNone(claim.fecha_cierre)

    def test_qa_can_see_all_claims_including_other_emitters_and_statuses(self):
        pending_claim = self.create_claim()
        closed_claim = self.create_claim(status=self.closed_status)
        qa_user = self.create_user('ENCARGADO QA', 'qa_view', can_close=True)
        self.login_as(qa_user)

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            response = self.client.get(reverse('reclamaciones_por_cerrar'))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'#{pending_claim.id_folio}')
        self.assertContains(response, f'#{closed_claim.id_folio}')
        self.assertContains(response, 'aria-label="Ver alerta de calidad PDF"')
        self.assertContains(response, 'aria-label="Descargar formato 8D"')
        self.assertContains(response, 'aria-label="Ver PDF firmado"')
        self.assertContains(response, 'Cerrar')

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            filtered_response = self.client.get(
                reverse('reclamaciones_por_cerrar'),
                {'search': f'#{pending_claim.id_folio}'},
            )

        self.assertContains(filtered_response, f'#{pending_claim.id_folio}')
        self.assertNotContains(filtered_response, f'#{closed_claim.id_folio}')

        close_response = self.client.post(
            reverse('reclamacion_interna_detail', args=[pending_claim.id_folio]),
            {'cerrar_reclamacion': '1', 'cerrar_desde_lista': '1'},
        )
        self.assertRedirects(
            close_response,
            reverse('reclamaciones_por_cerrar'),
            fetch_redirect_response=False,
        )
        pending_claim.refresh_from_db()
        self.assertEqual(pending_claim.estatus_id, self.closed_status.id_estatus)
    def test_non_qa_or_admin_cannot_open_all_claims_view(self):
        self.login_as(self.creator)

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            response = self.client.get(reverse('reclamaciones_por_cerrar'))

        self.assertRedirects(
            response,
            reverse('reclamaciones_int'),
            fetch_redirect_response=False,
        )

    def test_detail_back_link_returns_to_validated_origin(self):
        claim = self.create_claim()
        return_url = f'{reverse("seguimiento_reclamaciones_internas")}?page=2'
        self.login_as(self.creator)

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            response = self.client.get(
                reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                {'next': return_url},
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f'href="{return_url}"')
        self.assertContains(response, f'name="next" value="{return_url}"')

    def test_detail_ignores_external_return_url(self):
        claim = self.create_claim()
        self.login_as(self.creator)

        with patch(
            'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
            return_value=True,
        ):
            response = self.client.get(
                reverse('reclamacion_interna_detail', args=[claim.id_folio]),
                {'next': 'https://example.com'},
            )

        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response,
            f'href="{reverse("seguimiento_reclamaciones_internas")}"',
        )
        self.assertNotContains(response, 'https://example.com')

    def test_creation_requires_help_pdf_and_initial_8d_excel(self):
        responsable = self.create_user('ENCARGADO QA', 'responsable')
        prioridad = Prioridad.objects.create(Prioridad='Alta', dias_resolucion=5)
        defecto = Defecto.objects.create(descripcion='Rayadura')
        self.login_as(self.creator)
        url = reverse('reclamaciones_internas_create')

        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            with patch('apps.reclamaciones_internas.views.tiene_permiso', return_value=True):
                response = self.client.post(url, {
                    'id_defecto': defecto.id_defecto,
                    'id_prioridad': prioridad.id_prioridad,
                    'id_responsable': responsable.id,
                    'fecha_emision': '2026-12-01',
                })
                self.assertEqual(response.status_code, 200)
                self.assertEqual(ReclamacionInterna.objects.count(), 0)

                with patch('apps.reclamaciones_internas.views.enviar_notificacion_nueva_reclamacion'):
                    response = self.client.post(url, {
                        'id_defecto': defecto.id_defecto,
                        'id_prioridad': prioridad.id_prioridad,
                        'id_responsable': responsable.id,
                        'fecha_emision': '2026-12-01',
                        'ayuda_visual_pdf': SimpleUploadedFile('ayuda.pdf', b'%PDF-1.4'),
                        'formato_8d': SimpleUploadedFile('formato.xlsx', b'excel'),
                    })

        self.assertRedirects(
            response,
            url,
            fetch_redirect_response=False,
        )
        reclamacion = ReclamacionInterna.objects.get()
        self.assertEqual(reclamacion.defecto_id, defecto.id_defecto)
        self.assertEqual(reclamacion.responsable_id, responsable.id)
        self.assertEqual(reclamacion.fecha_emision, date(2026, 12, 1))
        self.assertEqual(reclamacion.fecha_compromiso, date(2026, 12, 6))
        self.assertTrue(reclamacion.ayuda_visual_pdf.name.endswith('ayuda.pdf'))
        self.assertTrue(reclamacion.formato_8d.name.endswith('formato.xlsx'))

    def test_responsable_must_upload_the_final_excel_with_signed_pdf(self):
        responsable = self.create_user('ENCARGADO QA', 'responsable_8d')
        reclamacion = self.create_claim(status=self.in_process_status)
        reclamacion.responsable = responsable
        self.login_as(responsable)
        url = reverse('reclamacion_interna_detail', args=[reclamacion.id_folio])

        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            reclamacion.formato_8d.save(
                'inicial.xlsx',
                SimpleUploadedFile('inicial.xlsx', b'excel inicial'),
                save=False,
            )
            reclamacion.evidencia_firma_pdf.save(
                'anterior.pdf',
                SimpleUploadedFile('anterior.pdf', b'%PDF-anterior'),
                save=True,
            )
            archivo_8d_anterior = Path(reclamacion.formato_8d.path)
            pdf_firmado_anterior = Path(reclamacion.evidencia_firma_pdf.path)

            with patch('apps.reclamaciones_internas.views.tiene_permiso', return_value=True):
                with patch(
                    'apps.reclamaciones_internas.views.usuario_puede_ver_reclamaciones_internas',
                    return_value=True,
                ):
                    self.client.post(url, {
                        'evidencia_firma_pdf': SimpleUploadedFile('firmado.pdf', b'%PDF-1.4'),
                    })
                    reclamacion.refresh_from_db()
                    self.assertEqual(reclamacion.estatus_id, self.in_process_status.id_estatus)
                    self.assertTrue(reclamacion.evidencia_firma_pdf.name.endswith('anterior.pdf'))

                    self.client.post(url, {
                        'formato_8d': SimpleUploadedFile('actualizado.xlsx', b'excel'),
                    })
                    reclamacion.refresh_from_db()
                    self.assertEqual(reclamacion.estatus_id, self.in_process_status.id_estatus)
                    self.assertTrue(reclamacion.formato_8d.name.endswith('actualizado.xlsx'))
                    self.assertTrue(reclamacion.formato_8d_actualizado)
                    self.assertFalse(reclamacion.evidencia_firma_pdf.name)
                    self.assertFalse(archivo_8d_anterior.exists())
                    self.assertFalse(pdf_firmado_anterior.exists())

                    self.client.post(url, {
                        'evidencia_firma_pdf': SimpleUploadedFile('firmado.pdf', b'%PDF-1.4'),
                    })

            reclamacion.refresh_from_db()
            self.assertEqual(reclamacion.estatus_id, self.pending_status.id_estatus)
            self.assertTrue(reclamacion.formato_8d.name.endswith('actualizado.xlsx'))
            self.assertTrue(reclamacion.evidencia_firma_pdf.name.endswith('firmado.pdf'))
