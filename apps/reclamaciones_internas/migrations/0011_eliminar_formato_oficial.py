from django.db import migrations


def eliminar_tipo_contenido_formato(apps, schema_editor):
    ContentType = apps.get_model('contenttypes', 'ContentType')
    ContentType.objects.filter(
        app_label='reclamaciones_internas',
        model='formatoreclamacioninterna',
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('reclamaciones_internas', '0010_asegurar_estatus_iniciales'),
        ('usuarios', '0012_normalizar_permisos_admin'),
    ]

    operations = [
        migrations.DeleteModel(
            name='FormatoReclamacionInterna',
        ),
        migrations.RunPython(
            eliminar_tipo_contenido_formato,
            migrations.RunPython.noop,
        ),
    ]
