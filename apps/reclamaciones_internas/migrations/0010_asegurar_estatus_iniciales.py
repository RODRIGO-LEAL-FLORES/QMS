from django.db import migrations


def asegurar_estatus(apps, schema_editor):
    Estatus = apps.get_model(
        'reclamaciones_internas',
        'EstatusReclamacionInterna',
    )

    estatus = [
        (1, 'Sin atender'),
        (2, 'En proceso'),
        (3, 'Pendiente de validación'),
        (4, 'Cerrado'),
    ]

    for estatus_id, descripcion in estatus:
        Estatus.objects.update_or_create(
            id_estatus=estatus_id,
            defaults={'descripcion': descripcion},
        )


class Migration(migrations.Migration):

    dependencies = [
        ('reclamaciones_internas', '0009_alter_reclamacioninterna_options'),
    ]

    operations = [
        migrations.RunPython(asegurar_estatus, migrations.RunPython.noop),
    ]
