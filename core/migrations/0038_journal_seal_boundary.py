from django.db import migrations, models


# Assembly/seal boundary for posted journal entries.
#
# An entry is "being assembled" while sealed_at is NULL: its lines may still be
# created by the atomic post_event write service. Sealing stamps sealed_at (the
# single permitted entry update) and, together with the triggers below, makes
# the entry and its lines immutable for every path (ORM, QuerySet.update(),
# bulk_create, raw SQL, admin, cascading source deletion).
#
# The seal dimension decouples "lines may be attached" from "status is posted":
# status stays 'posted' from creation (existing status-based code keeps working)
# while sealed_at controls the line-attachment boundary.

ENTRY_UPDATE_TRIGGER = (
    "CREATE TRIGGER ledger_journal_entry_no_update BEFORE UPDATE ON ledger_journal_entry "
    "WHEN NOT (OLD.sealed_at IS NULL AND NEW.sealed_at IS NOT NULL "
    "AND NEW.id IS OLD.id AND NEW.entry_type IS OLD.entry_type "
    "AND NEW.status IS OLD.status AND NEW.economic_date IS OLD.economic_date "
    "AND NEW.recorded_at IS OLD.recorded_at AND NEW.actor IS OLD.actor "
    "AND NEW.reason IS OLD.reason AND NEW.currency IS OLD.currency "
    "AND NEW.event_key IS OLD.event_key AND NEW.source_refs IS OLD.source_refs "
    "AND NEW.reverses_id IS OLD.reverses_id AND NEW.replaces_id IS OLD.replaces_id) "
    "BEGIN SELECT RAISE(ABORT, 'Sealed journal entries cannot be edited'); END;"
)

# The pre-seal trigger (from migration 0033) blocked every entry update, which
# also blocked the historical backfill below. It is dropped here and replaced by
# the seal-aware trigger.
LEGACY_ENTRY_UPDATE_TRIGGER = (
    "CREATE TRIGGER ledger_journal_entry_no_update BEFORE UPDATE ON ledger_journal_entry "
    "BEGIN SELECT RAISE(ABORT, 'Posted journal entries cannot be edited'); END;"
)

LINE_INSERT_AFTER_SEAL_TRIGGER = (
    "CREATE TRIGGER ledger_journal_line_no_insert_after_seal BEFORE INSERT ON ledger_journal_line "
    "WHEN (SELECT sealed_at FROM ledger_journal_entry WHERE id = NEW.entry_id) IS NOT NULL "
    "BEGIN SELECT RAISE(ABORT, 'Lines cannot be added to a sealed journal entry'); END;"
)


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0037_evidencelink_data_and_backfill"),
    ]

    operations = [
        migrations.AddField(
            model_name="journalentry",
            name="sealed_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        # Drop the legacy blanket entry-update guard so the backfill below can
        # write sealed_at on already-posted rows.
        migrations.RunSQL(
            sql="DROP TRIGGER IF EXISTS ledger_journal_entry_no_update;",
            reverse_sql=LEGACY_ENTRY_UPDATE_TRIGGER,
        ),
        # Backfill: every entry that predates the seal boundary is already fully
        # assembled, so mark it sealed. recorded_at is used as the seal time when
        # present. Runs while no entry-update trigger is active.
        migrations.RunSQL(
            sql=(
                "UPDATE ledger_journal_entry "
                "SET sealed_at = COALESCE(recorded_at, datetime('now')) "
                "WHERE sealed_at IS NULL;"
            ),
            reverse_sql="UPDATE ledger_journal_entry SET sealed_at = NULL WHERE sealed_at IS NOT NULL;",
        ),
        # Re-arm the entry-update guard, now seal-aware: only the null->sealed
        # transition (with every other column unchanged) is allowed.
        migrations.RunSQL(
            sql=ENTRY_UPDATE_TRIGGER,
            reverse_sql="DROP TRIGGER IF EXISTS ledger_journal_entry_no_update;",
        ),
        # New line-attachment boundary: reject line inserts onto a sealed entry.
        migrations.RunSQL(
            sql=LINE_INSERT_AFTER_SEAL_TRIGGER,
            reverse_sql="DROP TRIGGER IF EXISTS ledger_journal_line_no_insert_after_seal;",
        ),
    ]
