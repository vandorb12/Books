"""M6-004 (forward classification): give the classification path its own claim kind.

The forward-classification command records a *new* economic event and then claims the
register movement against the posting it just made. Until now that claim was written
under the same kind name the existing-event match uses (``existing``), so the recorded
claim could not say which of the two decisions produced it, and a command that answers
a reused request id could only guess.

This migration adds the ``classified`` kind and the check constraint that binds it to
the ``single`` side, the same way ``existing`` is bound. It is data-safe: no row is
rewritten, no column is repurposed, and every previously recorded ``existing`` or
``transfer`` claim still satisfies the constraints it is under. ``transfer`` keeps its
own sides for the paired-transfer command.
"""

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0051_m6_003_movement_resolution"),
    ]

    operations = [
        migrations.AlterField(
            model_name="statementmovementresolution",
            name="kind",
            field=models.CharField(
                choices=[
                    ("existing", "Existing recorded event"),
                    ("classified", "New classified expense event"),
                    ("transfer", "Paired transfer settlement (later M6-003 slice)"),
                ],
                help_text=(
                    "What kind of resolution this is. M6-003's existing-event "
                    "confirmation writes 'existing'; M6-004's new-expense confirmation "
                    "writes 'classified'; 'transfer' belongs to the paired-transfer "
                    "command."
                ),
                max_length=16,
            ),
        ),
        migrations.AlterField(
            model_name="statementmovementresolution",
            name="side",
            field=models.CharField(
                choices=[
                    ("single", "One register side (existing match or new classified event)"),
                    ("out", "Outgoing register side (paired transfer)"),
                    ("in", "Incoming register side (paired transfer)"),
                ],
                help_text=(
                    "Which settlement side of this event this movement claims. An "
                    "existing match or a new classified expense claims the whole "
                    "movement ('single'); a paired transfer claims one register side."
                ),
                max_length=8,
            ),
        ),
        migrations.AddConstraint(
            model_name="statementmovementresolution",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind", "classified"), ("side", "single")),
                    models.Q(("kind", "classified"), _negated=True),
                    _connector="OR",
                ),
                name="movement_resolution_classified_side_single",
            ),
        ),
    ]
