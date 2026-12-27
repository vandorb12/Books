from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("core", "0033_ledger_chart_seed_and_posted_guards"),
    ]

    operations = [
        migrations.CreateModel(
            name="PostingRecord",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("event_key", models.CharField(max_length=120)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("status", models.CharField(
                    choices=[("posted", "Posted journal entry created"),
                             ("no_post", "Confirmed no business posting (no journal created)")],
                    max_length=8)),
                ("fact_snapshot", models.JSONField(default=dict)),
                ("evidence_refs", models.JSONField(blank=True, default=list)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("entry", models.OneToOneField(
                    blank=True, null=True, on_delete=models.deletion.PROTECT,
                    related_name="posting_record", to="core.journalentry")),
            ],
            options={"db_table": "ledger_posting_record", "ordering": ["event_key", "revision"]},
        ),
        migrations.AddConstraint(
            model_name="postingrecord",
            constraint=models.UniqueConstraint(
                fields=("event_key", "revision"), name="uniq_posting_event_revision"),
        ),
        # Hard database boundary for posting identity: the event/revision key,
        # status, canonical fact snapshot and linked entry cannot be edited or
        # deleted through any path. Evidence lineage may still grow (a plain
        # column update that leaves the protected columns unchanged is allowed).
        migrations.RunSQL(
            sql=(
                "CREATE TRIGGER ledger_posting_record_no_identity_update "
                "BEFORE UPDATE ON ledger_posting_record "
                "WHEN OLD.event_key IS NOT NEW.event_key "
                "  OR OLD.revision IS NOT NEW.revision "
                "  OR OLD.status IS NOT NEW.status "
                "  OR OLD.fact_snapshot IS NOT NEW.fact_snapshot "
                "  OR OLD.entry_id IS NOT NEW.entry_id "
                "BEGIN SELECT RAISE(ABORT, 'Posting record identity, status, snapshot or entry cannot be edited'); END;"
            ),
            reverse_sql="DROP TRIGGER IF EXISTS ledger_posting_record_no_identity_update;",
        ),
        migrations.RunSQL(
            sql=(
                "CREATE TRIGGER ledger_posting_record_no_delete "
                "BEFORE DELETE ON ledger_posting_record "
                "BEGIN SELECT RAISE(ABORT, 'Posting records cannot be deleted; post a linked revision instead'); END;"
            ),
            reverse_sql="DROP TRIGGER IF EXISTS ledger_posting_record_no_delete;",
        ),
    ]
