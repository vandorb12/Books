from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0039_receipt_component_review"),
    ]

    operations = [
        migrations.AddField(
            model_name="refundintent",
            name="source_receipt_credit",
            field=models.BooleanField(
                default=False,
                help_text=(
                    "This refund returns the receipt's own owner-reviewed "
                    "client-credit component (M4-003 C2a). Distinct from a "
                    "correction-origin credit; provenance decides the posting."
                ),
            ),
        ),
    ]
