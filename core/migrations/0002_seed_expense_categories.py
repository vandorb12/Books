"""Seed the starter expense categories (M0_CHART_OF_ACCOUNTS.md, DEC-COA-001–021).

Idempotent: get_or_create on the unique name. Existing names are never
renamed or removed; categories are deactivated, not deleted.
"""

from django.db import migrations


def seed_categories(apps, schema_editor):
    ExpenseCategory = apps.get_model("core", "ExpenseCategory")
    for name in [
        "Supplies & Small Equipment",
        "Software & Online Services",
        "Professional Certifications & Dues",
        "Education & Training",
        "Travel",
        "Vehicle / Transportation",
        "Internet & Communications",
        "Home Office / Utilities",
        "Professional Services",
        "Insurance",
        "Banking & Payment Fees",
        "Office / Administrative",
        "Other / Needs Review",
    ]:
        ExpenseCategory.objects.get_or_create(name=name, defaults={"is_active": True})


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(seed_categories, migrations.RunPython.noop),
    ]
