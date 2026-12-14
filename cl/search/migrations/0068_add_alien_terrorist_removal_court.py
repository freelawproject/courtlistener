from django.db import migrations


def add_court(apps, schema_editor):
    """Add the court and its Washington courthouse to existing databases."""
    Court = apps.get_model("search", "Court")
    Courthouse = apps.get_model("search", "Courthouse")
    court, _ = Court.objects.using(schema_editor.connection.alias).get_or_create(
        pk="atrc",
        defaults={
            "jurisdiction": "FS",
            "short_name": "Alien Terrorist Removal Court",
            "full_name": "Alien Terrorist Removal Court of the United States",
            "in_use": True,
            "url": "https://www.atrc.uscourts.gov/",
            "position": 113.7,
        },
    )
    Courthouse.objects.using(schema_editor.connection.alias).get_or_create(
        court=court,
        defaults={
            "address1": "333 Constitution Avenue NW",
            "city": "Washington",
            "state": "DC",
            "zip_code": "20001",
        },
    )


class Migration(migrations.Migration):
    dependencies = [("search", "0067_add_california_models")]

    operations = [migrations.RunPython(add_court, migrations.RunPython.noop)]
