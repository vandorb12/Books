"""M6-005 review-reason audit gap: record the reason inside each review.

Owner review of the review-history checkpoint found that the typed confirmation
reason survived only as the checkpoint's mutable ``note`` and inside the review's
request-fingerprint hash. A recheck therefore overwrote the earlier words, and a
hash cannot be read back as text.

This migration is one nullable column and nothing else:

* no ``RunPython``, no default and no backfill: a review accepted before this
  column existed keeps NULL, which means *the reason was not recorded*;
* the earlier text is deliberately not reconstructed from the checkpoint note,
  the checkpoint's retained ``prior_review`` note or any stored hash — those
  facts describe the checkpoint today, not the review as it was accepted;
* the existing columns, snapshot shape and fingerprint semantics are untouched,
  so a review or a replay recorded before this migration behaves exactly as it
  did before.

New confirmations and rechecks store the exact already-validated reason beside
their own immutable snapshot (``core.statement_reconciliation_confirmation``),
and the model's immutability guard covers the new column.
"""

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0057_m6_005_reconciliation_review"),
    ]

    operations = [
        migrations.AddField(
            model_name="statementreconciliationreview",
            name="review_reason",
            field=models.TextField(
                blank=True,
                help_text=(
                    "The owner's confirmation words for this statement period, exactly "
                    "as this revision saved them. A recheck records its own words in "
                    "its own review. NULL means the reason was not recorded: reviews "
                    "accepted before this field existed keep NULL, and their words are "
                    "never inferred from the checkpoint note or a hash."
                ),
                null=True,
            ),
        ),
    ]
