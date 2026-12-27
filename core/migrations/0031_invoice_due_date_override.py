from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0030_retractionrepairaudit"),
    ]

    operations = [
        migrations.AddField(
            model_name="invoice",
            name="due_date_override",
            field=models.BooleanField(default=False),
        ),
    ]
