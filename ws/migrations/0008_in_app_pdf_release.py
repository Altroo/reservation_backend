from django.db import migrations


def record_release(apps, schema_editor):
    entries = apps.get_model("ws", "ChangelogEntry").objects.using(
        schema_editor.connection.alias
    )
    entry, _ = entries.get_or_create(
        date="2026-12-18",
        defaults={
            "version": "3.16.9",
            "title_fr": "Aperçu et impression des rapports Hilton",
            "title_en": "Hilton report preview and printing",
            "changes_fr": (
                "Consultez les rapports Hilton dans la fenêtre active, depuis le navigateur ou "
                "l’application installée.\n"
                "Imprimez le rapport depuis l’aperçu ou enregistrez-le en PDF depuis la fenêtre "
                "d’impression."
            ),
            "changes_en": (
                "View Hilton reports in the current window in the browser and the installed "
                "app.\n"
                "Print the report from the preview or save it as a PDF from the print dialog."
            ),
            "is_published": False,
        },
    )
    if entry.version != "3.16.9":
        raise ValueError("Another changelog entry already exists for this release date")


class Migration(migrations.Migration):
    dependencies = [("ws", "0007_internal_model_fallback")]
    operations = [migrations.RunPython(record_release, migrations.RunPython.noop)]
