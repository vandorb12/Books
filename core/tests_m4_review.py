"""M4 history-protection remediation tests (synthetic data only).

Covers the write-boundary guards for posted journal lines, the authoritative
EvidenceLink evidence lineage with atomic concurrent appends, and the fresh /
existing migration paths for the evidence backfill.

Controlling documents: M0_POSTING_RULES.md invariant 5 (correct posted records
through an auditable action, never silent overwrite), M0_ACCOUNTING_CONTRACT.md,
M4_002_TICKET.md, M4_005_TICKET.md (migration paths).
"""
import datetime
import io
import threading

from django.core.exceptions import ValidationError
from django.core.management import call_command
from django.db import DatabaseError, connections
from django.test import TestCase, TransactionTestCase

from core import ledger, posting
from core.posting import PostingImbalanceError
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CURRENCY_USD,
    FinancialAccount,
    JOURNAL_ENTRY_NORMAL,
    JOURNAL_STATUS_POSTED,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    POSTING_STATUS_POSTED,
    PostedRecordImmutable,
    PostingRecord,
)

EVENT = "evt-history-protection-1"


def business_cash_account():
    fa = FinancialAccount.objects.create(
        name="History Protection Checking",
        account_type=ACCOUNT_TYPE_CHECKING,
        ownership=OWNERSHIP_BUSINESS,
    )
    ledger.ensure_chart()
    return LedgerAccount.objects.get(source_account=fa)


def service_account():
    return LedgerAccount.objects.get(code="4000")


def receipt_lines(cash_id, service_id, amount_cents):
    return [
        {"account_id": cash_id, "direction": "debit", "amount_cents": amount_cents},
        {"account_id": service_id, "direction": "credit", "amount_cents": amount_cents},
    ]


def post_receipt(cash, service, event_key=EVENT, amount_cents=25000):
    return posting.post_event(
        event_key=event_key,
        currency=CURRENCY_USD,
        economic_date=datetime.date(2026, 3, 1),
        actor="owner",
        reason="customer invoice payment",
        lines=receipt_lines(cash.pk, service.pk, amount_cents),
        source_refs=[{"kind": "m3_receipt", "ref": "R-1"}],
    )


class PostedEntryLineGuardTest(TestCase):
    """Posted journal entries must not accept new lines through any ORM path."""

    def setUp(self):
        self.cash = business_cash_account()
        self.service = service_account()
        self.result = post_receipt(self.cash, self.service)
        self.entry = JournalEntry.objects.get(pk=self.result.entry_id)

    def test_ordinary_insert_blocked_on_posted_entry(self):
        """Creating a new JournalLine on a posted entry via .create() is rejected."""
        with self.assertRaises(PostedRecordImmutable):
            JournalLine.objects.create(
                entry=self.entry,
                account=self.cash,
                direction="debit",
                amount_cents=100,
            )
        self.assertEqual(self.entry.lines.count(), 2)

    def test_editing_existing_line_blocked_on_posted_entry(self):
        """Editing an existing line on a posted entry is rejected."""
        line = self.entry.lines.first()
        line.amount_cents = 999
        with self.assertRaises(PostedRecordImmutable):
            line.save()

    def test_bulk_insert_blocked_on_posted_entry(self):
        """Bulk-creating lines on a posted entry is rejected."""
        with self.assertRaises(PostedRecordImmutable):
            JournalLine.objects.bulk_create(
                [
                    JournalLine(
                        entry=self.entry,
                        account=self.cash,
                        direction="debit",
                        amount_cents=100,
                    ),
                ]
            )
        self.assertEqual(self.entry.lines.count(), 2)

    def test_initial_post_event_supported(self):
        """The atomic post_event boundary can still create entry + lines."""
        self.assertEqual(self.result.status, POSTING_STATUS_POSTED)
        self.assertEqual(self.entry.lines.count(), 2)
        amounts = {
            line.direction: line.amount_cents for line in self.entry.lines.all()
        }
        self.assertEqual(amounts["debit"], 25000)
        self.assertEqual(amounts["credit"], 25000)


class SealBoundaryTest(TestCase):
    """The assembly/seal boundary: lines are open until the entry is sealed."""

    def setUp(self):
        self.cash = business_cash_account()
        self.service = service_account()

    def _unsealed_entry(self, event_key="seal-assembly-1"):
        return JournalEntry.objects.create(
            entry_type=JOURNAL_ENTRY_NORMAL,
            status=JOURNAL_STATUS_POSTED,
            economic_date=datetime.date(2026, 10, 24),
            actor="owner",
            reason="assembly window",
            currency=CURRENCY_USD,
            event_key=event_key,
            source_refs=[{"kind": "seal_boundary", "ref": "assembly"}],
        )

    def _raw_insert_line(self, entry, account, direction, amount):
        with connections["default"].cursor() as cursor:
            cursor.execute(
                "INSERT INTO ledger_journal_line "
                "(entry_id, account_id, direction, amount_cents, currency, memo, recorded_at) "
                "VALUES (%s, %s, %s, %s, %s, %s, datetime('now'))",
                [entry.pk, account.pk, direction, amount, CURRENCY_USD, "raw line"],
            )

    def test_post_event_seals_entry(self):
        result = post_receipt(self.cash, self.service, event_key="seal-posted-1")
        entry = JournalEntry.objects.get(pk=result.entry_id)
        self.assertIsNotNone(entry.sealed_at)
        self.assertEqual(entry.status, JOURNAL_STATUS_POSTED)

    def test_seal_triggers_installed(self):
        with connections["default"].cursor() as cursor:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' "
                "AND name IN (%s, %s)",
                [
                    "ledger_journal_line_no_insert_after_seal",
                    "ledger_journal_entry_no_update",
                ],
            )
            names = {row[0] for row in cursor.fetchall()}
        self.assertIn("ledger_journal_line_no_insert_after_seal", names)
        self.assertIn("ledger_journal_entry_no_update", names)

    def test_raw_line_insert_blocked_after_seal(self):
        result = post_receipt(self.cash, self.service, event_key="seal-raw-block-1")
        entry = JournalEntry.objects.get(pk=result.entry_id)
        with self.assertRaises(DatabaseError):
            self._raw_insert_line(entry, self.cash, "debit", 1)
        self.assertEqual(entry.lines.count(), 2)

    def test_raw_line_insert_allowed_during_assembly(self):
        entry = self._unsealed_entry()
        self.assertIsNone(entry.sealed_at)
        self._raw_insert_line(entry, self.cash, "debit", 300)
        self.assertEqual(entry.lines.count(), 1)

    def test_orm_line_insert_blocked_after_seal(self):
        result = post_receipt(self.cash, self.service, event_key="seal-orm-block-1")
        entry = JournalEntry.objects.get(pk=result.entry_id)
        with self.assertRaises(PostedRecordImmutable):
            JournalLine.objects.create(
                entry=entry,
                account=self.cash,
                direction="debit",
                amount_cents=1,
            )
        self.assertEqual(entry.lines.count(), 2)

    def test_unbalanced_post_event_does_not_persist(self):
        with self.assertRaises(PostingImbalanceError):
            posting.post_event(
                event_key="seal-unbalanced-1",
                currency=CURRENCY_USD,
                economic_date=datetime.date(2026, 10, 24),
                actor="owner",
                reason="unbalanced test",
                lines=[
                    {"account_id": self.cash.pk, "direction": "debit", "amount_cents": 1000},
                    {"account_id": self.service.pk, "direction": "credit", "amount_cents": 900},
                ],
                source_refs=[{"kind": "seal_boundary", "ref": "unbalanced"}],
            )
        self.assertFalse(JournalEntry.objects.filter(event_key="seal-unbalanced-1").exists())
        self.assertFalse(PostingRecord.objects.filter(event_key="seal-unbalanced-1").exists())


class EvidenceLineageTest(TestCase):
    """EvidenceLink is the authoritative evidence lineage; no lost writes."""

    def setUp(self):
        self.cash = business_cash_account()
        self.service = service_account()
        self.result = post_receipt(self.cash, self.service)
        self.record = PostingRecord.objects.get(pk=self.result.posting_record_id)

    def test_duplicate_evidence_append_is_idempotent(self):
        """Attaching the same (kind, ref) twice yields one link and one ref."""
        self.record.attach_evidence({"kind": "m3_receipt", "ref": "R-1"})
        self.record.attach_evidence({"kind": "m3_receipt", "ref": "R-1"})
        self.record.refresh_from_db()
        links = list(self.record.evidence_links.all())
        self.assertEqual(len(links), 1)
        self.assertEqual(len(self.record.evidence_refs), 1)
        self.assertEqual(
            self.record.evidence_refs,
            [{"kind": "m3_receipt", "ref": "R-1"}],
        )

    def test_distinct_evidence_appends_both_preserved(self):
        """Two different evidence refs are both present in evidence_refs."""
        self.record.attach_evidence({"kind": "m3_receipt", "ref": "R-1"})
        self.record.attach_evidence({"kind": "bank_statement", "ref": "BS-9"})
        self.record.refresh_from_db()
        links = list(self.record.evidence_links.order_by("created_at"))
        self.assertEqual(len(links), 2)
        refs = self.record.evidence_refs
        self.assertIn({"kind": "m3_receipt", "ref": "R-1"}, refs)
        self.assertIn({"kind": "bank_statement", "ref": "BS-9"}, refs)

    def test_evidence_preserves_extra_dict_fields_and_legacy_json(self):
        """Extra fields on a source-ref dict are preserved in EvidenceLink.data."""
        # Use a ref that does not already exist (post_receipt created R-1).
        source_ref = {
            "kind": "m3_receipt",
            "ref": "R-EXTRA",
            "extra": {"page": 3, "note": "legacy scan"},
        }
        self.record.attach_evidence(source_ref)
        link = self.record.evidence_links.get(kind="m3_receipt", ref="R-EXTRA")
        self.assertEqual(link.data["extra"], {"page": 3, "note": "legacy scan"})
        self.assertIn(source_ref, self.record.evidence_refs)

    def test_attach_evidence_requires_kind_and_ref(self):
        """Malformed source refs are rejected before any write."""
        with self.assertRaises(ValidationError):
            self.record.attach_evidence({"kind": "m3_receipt"})
        with self.assertRaises(ValidationError):
            self.record.attach_evidence({"ref": "R-1"})
        with self.assertRaises(ValidationError):
            self.record.attach_evidence({})
        self.assertEqual(self.record.evidence_links.count(), 0)


class EvidenceConcurrencyTest(TransactionTestCase):
    """Two concurrent connections attaching evidence both preserve their links."""

    GUARD_TRIGGERS = [
        ("ledger_journal_entry_no_update",
         "CREATE TRIGGER ledger_journal_entry_no_update BEFORE UPDATE ON ledger_journal_entry "
         "WHEN NOT (OLD.sealed_at IS NULL AND NEW.sealed_at IS NOT NULL "
         "AND NEW.id IS OLD.id AND NEW.entry_type IS OLD.entry_type "
         "AND NEW.status IS OLD.status AND NEW.economic_date IS OLD.economic_date "
         "AND NEW.recorded_at IS OLD.recorded_at AND NEW.actor IS OLD.actor "
         "AND NEW.reason IS OLD.reason AND NEW.currency IS OLD.currency "
         "AND NEW.event_key IS OLD.event_key AND NEW.source_refs IS OLD.source_refs "
         "AND NEW.reverses_id IS OLD.reverses_id AND NEW.replaces_id IS OLD.replaces_id) "
         "BEGIN SELECT RAISE(ABORT, 'Sealed journal entries cannot be edited'); END;"),
        ("ledger_journal_entry_no_delete",
         "CREATE TRIGGER ledger_journal_entry_no_delete BEFORE DELETE ON ledger_journal_entry "
         "BEGIN SELECT RAISE(ABORT, 'Posted journal entries cannot be deleted'); END;"),
        ("ledger_journal_line_no_insert_after_seal",
         "CREATE TRIGGER ledger_journal_line_no_insert_after_seal BEFORE INSERT ON ledger_journal_line "
         "WHEN (SELECT sealed_at FROM ledger_journal_entry WHERE id = NEW.entry_id) IS NOT NULL "
         "BEGIN SELECT RAISE(ABORT, 'Lines cannot be added to a sealed journal entry'); END;"),
        ("ledger_journal_line_no_update",
         "CREATE TRIGGER ledger_journal_line_no_update BEFORE UPDATE ON ledger_journal_line "
         "BEGIN SELECT RAISE(ABORT, 'Posted journal lines cannot be edited'); END;"),
        ("ledger_journal_line_no_delete",
         "CREATE TRIGGER ledger_journal_line_no_delete BEFORE DELETE ON ledger_journal_line "
         "BEGIN SELECT RAISE(ABORT, 'Posted journal lines cannot be deleted'); END;"),
        ("ledger_posting_record_no_identity_update",
         "CREATE TRIGGER ledger_posting_record_no_identity_update BEFORE UPDATE ON ledger_posting_record "
         "WHEN OLD.event_key IS NOT NEW.event_key OR OLD.revision IS NOT NEW.revision "
         "OR OLD.status IS NOT NEW.status OR OLD.fact_snapshot IS NOT NEW.fact_snapshot "
         "OR OLD.entry_id IS NOT NEW.entry_id "
         "BEGIN SELECT RAISE(ABORT, 'Posting record identity, status, snapshot or entry cannot be edited'); END;"),
        ("ledger_posting_record_no_delete",
         "CREATE TRIGGER ledger_posting_record_no_delete BEFORE DELETE ON ledger_posting_record "
         "BEGIN SELECT RAISE(ABORT, 'Posting records cannot be deleted; post a linked revision instead'); END;"),
    ]

    def setUp(self):
        cursor = connections["default"].cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA busy_timeout=10000;")
        self.cash = business_cash_account()
        self.service = service_account()
        self.result = post_receipt(self.cash, self.service)
        self.record_pk = self.result.posting_record_id

    def _fixture_teardown(self):
        cursor = connections["default"].cursor()
        for name, _sql in self.GUARD_TRIGGERS:
            cursor.execute(f"DROP TRIGGER IF EXISTS {name};")
        super()._fixture_teardown()
        for _name, sql in self.GUARD_TRIGGERS:
            cursor.execute(sql)

    def test_two_connections_evidence_merge_preserves_both(self):
        """Two threads attaching different refs to the same posting keep both."""
        import time

        outcomes = {}

        def worker(index, ref, delay=0.0):
            try:
                if delay:
                    time.sleep(delay)
                conn = connections["default"]
                conn.cursor().execute("PRAGMA busy_timeout=10000;")
                record = PostingRecord.objects.get(pk=self.record_pk)
                record.attach_evidence({"kind": "m3_receipt", "ref": ref})
                outcomes[index] = ("ok", ref)
            except Exception as exc:
                outcomes[index] = ("err", type(exc).__name__, str(exc))
            finally:
                connections["default"].close()

        threads = [
            threading.Thread(target=worker, args=(0, "R-1", 0.0)),
            threading.Thread(target=worker, args=(1, "R-2", 0.01)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        connections["default"].close()
        statuses = {value[0] for value in outcomes.values()}
        self.assertEqual(
            statuses,
            {"ok"},
            f"unexpected worker outcomes: {outcomes}",
        )
        record = PostingRecord.objects.get(pk=self.record_pk)
        ref_keys = {tuple(sorted(r.items())) for r in record.evidence_refs}
        self.assertIn(
            (("kind", "m3_receipt"), ("ref", "R-1")), ref_keys
        )
        self.assertIn(
            (("kind", "m3_receipt"), ("ref", "R-2")), ref_keys
        )
        self.assertEqual(len(record.evidence_links.all()), 2)


class MigrationPathTest(TestCase):
    """Fresh and existing migration paths for the evidence backfill."""

    def test_fresh_migration_path_applies_cleanly(self):
        """A clean migration run applies 0037 and EvidenceLink has a data field."""
        from django.db import connection

        with connection.cursor() as cursor:
            cursor.execute("PRAGMA table_info(core_evidencelink)")
            columns = {row[1] for row in cursor.fetchall()}
        self.assertIn("data", columns)
        self.result = post_receipt(business_cash_account(), service_account())
        record = PostingRecord.objects.get(pk=self.result.posting_record_id)
        record.attach_evidence(
            {"kind": "m3_receipt", "ref": "R-FRESH", "meta": {"batch": 1}}
        )
        link = record.evidence_links.get(kind="m3_receipt", ref="R-FRESH")
        self.assertEqual(
            link.data,
            {"kind": "m3_receipt", "ref": "R-FRESH", "meta": {"batch": 1}},
        )

    def test_existing_migration_path_backfill_preserves_legacy_json(self):
        """The backfill converts legacy evidence_refs JSON into EvidenceLink rows."""
        import importlib

        from django.apps import apps

        migration = importlib.import_module(
            "core.migrations.0037_evidencelink_data_and_backfill"
        )
        backfill_evidence_links = migration.backfill_evidence_links

        self.result = post_receipt(business_cash_account(), service_account())
        record = PostingRecord.objects.get(pk=self.result.posting_record_id)
        legacy_refs = [
            {"kind": "m3_receipt", "ref": "R-LEGACY", "source": "bill.com"},
            {"kind": "bank_statement", "ref": "BS-LEGACY", "source": "ofx"},
        ]
        record.evidence_refs = legacy_refs
        record.save(update_fields=["evidence_refs", "updated_at"])
        self.assertEqual(record.evidence_links.count(), 0)

        backfill_evidence_links(apps, None)

        record.refresh_from_db()
        links = list(record.evidence_links.order_by("created_at"))
        self.assertEqual(len(links), 2)
        self.assertEqual(
            links[0].data,
            {"kind": "m3_receipt", "ref": "R-LEGACY", "source": "bill.com"},
        )
        self.assertEqual(
            links[1].data,
            {"kind": "bank_statement", "ref": "BS-LEGACY", "source": "ofx"},
        )
        self.assertEqual(len(record.evidence_refs), 2)

    def test_makemigrations_detects_no_model_changes(self):
        """The migration state matches the models (no drift)."""
        out = io.StringIO()
        err = io.StringIO()
        call_command(
            "makemigrations",
            "core",
            "--check",
            "--dry-run",
            stdout=out,
            stderr=err,
        )
        output = out.getvalue() + err.getvalue()
        self.assertIn("No changes detected", output)
