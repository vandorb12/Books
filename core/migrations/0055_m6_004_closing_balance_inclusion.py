# M6-004 (DEC-M6-ANCHOR-001): the reviewed closing-balance decision recorded on the
# durable expense batch item. Additive only: existing rows keep reviewed_in_closing_balance
# False, which is exactly what they were — an item dated strictly before the anchor, where
# no closing-balance decision was needed.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0054_m6_historical_expense_correction"),
    ]

    operations = [
        migrations.AddField(
            model_name="historicalexpensebatchitem",
            name="reviewed_in_closing_balance",
            field=models.BooleanField(
                default=False,
                help_text="True only when the owner explicitly reviewed this item as "
                          "included in the verified statement closing balance of its "
                          "checkpoint date (DECISIONS.md DEC-M6-ANCHOR-001): a closing "
                          "balance covers the statement through its closing date, and such "
                          "an item posts at that date with its bridge at the same date. "
                          "Inclusion is recorded from the reviewed decision, never inferred "
                          "from the date alone.",
            ),
        ),
        migrations.AddField(
            model_name="historicalexpensebatchitem",
            name="closing_balance_acknowledgement",
            field=models.CharField(
                blank=True,
                max_length=64,
                help_text="The acknowledgement token the confirmation carried, bound to the "
                          "exact preview signature and checkpoint facts the owner reviewed. "
                          "Empty when the item is dated strictly before the closing date, "
                          "where no such decision was needed.",
            ),
        ),
    ]
