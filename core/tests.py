from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.usuarios.models import Rol


class SharedMenuTests(TestCase):
    def test_superuser_can_render_module_submenus(self):
        rol, _ = Rol.objects.get_or_create(nombre='ADMIN')
        user = get_user_model().objects.create_superuser(
            username='menu-admin',
            email='menu-admin@example.com',
            password='test-password',
            nombre='Menu Admin',
            rol=rol,
        )
        self.client.force_login(user)

        response = self.client.get(reverse('home'))

        self.assertEqual(response.status_code, 200)
        for module in (
            'Reclamaciones',
            'Reclamaciones internas',
            'Control de Scrap',
            'Liberaciones',
            'Tarjetas viajeras',
            'Usuarios y roles',
        ):
            self.assertContains(response, module)
        self.assertContains(response, 'Alta de reclamación')
        self.assertContains(response, 'Reportes')
        self.assertContains(response, 'Máquinas')

        active_module_response = self.client.get(reverse('reclamaciones_int'))
        self.assertEqual(active_module_response.status_code, 200)
        self.assertIn('data-menu-group open', active_module_response.content.decode())
