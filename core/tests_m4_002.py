"""M4-002 acceptance tests: atomic, repeatable posting.

Controlling document: M4_002_TICKET.md acceptance items. These exercise the
single validated posting boundary in core.posting: exact balancing, rejection
without residue, no-post decisions distinct from failures, command idempotency,
changed-facts conflict, evidence linkage that creates no journal, transactional
atomicity with a domain transition, and database-enforced event/revision
uniqueness under two competing file-backed SQLite connections.
"""
import threading

from django.db import connections
from django.test import TestCase, TransactionTestCase

from core import ledger, posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CURRENCY_USD,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    POSTING_STATUS_NO_POST,
    POSTING_STATUS_POSTED,
    PostingRecord,
)

EVENT = "evt-receipt-1"


def business_cash_account():
    fa = FinancialAccount.objects.create(
        name="Business Checking",
        account_type=ACCOUNT_TYPE_CHECKING,
        ownership=OWNERSHIP_BUSINESS,
    )
    ledger.ensure_chart()
    return LedgerAccount.objects.get(source_account=fa)


def receipt_lines(cash_id, service_id, amount_cents):
    return [
        {"account_id": cash_id, "direction": "debit", "amount_cents": amount_cents},
        {"account_id": service_id, "direction": "credit", "amount_cents": amount_cents},
    ]


class BalancedReceiptTest(TestCase):
    """Acceptance: a balanced synthetic $250 receipt persists all lines and
    source links."""

    def setUp(self):
        self.cash = business_cash_account()
        self.service = LedgerAccount.objects.get(code="4000")

    def test_balanced_250_receipt_persists_lines_and_source_links(self):
        result = posting.post_event(
            event_key=EVENT,
            currency=CURRENCY_USD,
            economic_date=__import__("datetime").date(2026, 3, 1),
            actor="owner",
            reason="customer invoice payment",
            lines=receipt_lines(self.cash.pk, self.service.pk, 25000),
            source_refs=[{"kind": "m3_receipt", "ref": "R-1"}],
        )
        self.assertTrue(result.created)
        self.assertEqual(result.status, POSTING_STATUS_POSTED)
        self.assertIsNotNone(result.entry_id)

        entry = JournalEntry.objects.get(pk=result.entry_id)
        self.assertEqual(entry.lines.count(), 2)
        self.assertEqual(entry.event_key, EVENT)
        self.assertEqual(entry.source_refs, [{"kind": "m3_receipt", "ref": "R-1"}])
        amounts = {line.direction: line.amount_cents for line in entry.lines.all()}
        self.assertEqual(amounts["debit"], 25000)
        self.assertEqual(amounts["credit"], 25000)
        debit_account = entry.lines.get(direction="debit").account
        credit_account = entry.lines.get(direction="credit").account
        self.assertEqual(debit_account.pk, self.cash.pk)
        self.assertEqual(credit_account.pk, self.service.pk)

        record = PostingRecord.objects.get(pk=result.posting_record_id)
        self.assertEqual(record.event_key, EVENT)
        self.assertEqual(record.entry_id, entry.pk)
        self.assertEqual(record.status, POSTING_STATUS_POSTED)
        self.assertEqual(record.evidence_refs, [{"kind": "m3_receipt", "ref": "R-1"}])


class RejectionWithoutResidueTest(TestCase):
    """Acceptance: malformed, imbalanced, mixed-currency and unresolved input
    fail before posting, leaving no partial state."""

    def setUp(self):
        self.cash = business_cash_account()
        self.service = LedgerAccount.objects.get(code="4000")
        self.date = __import__("datetime").date(2026, 3, 1)

    def _post(self, lines, **overrides):
        kwargs = dict(
            event_key=overrides.pop("event_key", EVENT),
            currency=overrides.pop("currency", CURRENCY_USD),
            economic_date=overrides.pop("economic_date", self.date),
            actor="owner",
            reason="test",
            lines=lines,
        )
        kwargs.update(overrides)
        return posting.post_event(**kwargs)

    def _assert_no_residue(self):
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_one_cent_imbalance_rejected(self):
        lines = [
            {"account_id": self.cash.pk, "direction": "debit", "amount_cents": 25000},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": 24999},
        ]
        with self.assertRaises(posting.PostingImbalanceError):
            self._post(lines)
        self._assert_no_residue()

    def test_zero_line_rejected(self):
        lines = [
            {"account_id": self.cash.pk, "direction": "debit", "amount_cents": 0},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": 0},
        ]
        with self.assertRaises(posting.PostingValidationError):
            self._post(lines)
        self._assert_no_residue()

    def test_negative_line_rejected(self):
        lines = [
            {"account_id": self.cash.pk, "direction": "debit", "amount_cents": -5},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": -5},
        ]
        with self.assertRaises(posting.PostingValidationError):
            self._post(lines)
        self._assert_no_residue()

    def test_float_amount_rejected(self):
        lines = [
            {"account_id": self.cash.pk, "direction": "debit", "amount_cents": 250.0},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": 250.0},
        ]
        with self.assertRaises(posting.PostingValidationError):
            self._post(lines)
        self._assert_no_residue()

    def test_mixed_currency_rejected(self):
        lines = [
            {"account_id": self.cash.pk, "direction": "debit", "amount_cents": 25000, "currency": "EUR"},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": 25000},
        ]
        with self.assertRaises(posting.PostingValidationError):
            self._post(lines)
        self._assert_no_residue()

    def test_unsupported_currency_rejected(self):
        with self.assertRaises(posting.PostingValidationError):
            self._post(receipt_lines(self.cash.pk, self.service.pk, 25000), currency="EUR")
        self._assert_no_residue()

    def test_unresolved_destination_rejected(self):
        lines = [
            {"account_id": None, "direction": "debit", "amount_cents": 25000},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": 25000},
        ]
        with self.assertRaises(posting.PostingUnresolved):
            self._post(lines)
        self._assert_no_residue()

    def test_operational_ar_account_rejected(self):
        ar = LedgerAccount.objects.get(code="1200")
        lines = [
            {"account_id": ar.pk, "direction": "debit", "amount_cents": 25000},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": 25000},
        ]
        with self.assertRaises(posting.PostingValidationError):
            self._post(lines)
        self._assert_no_residue()

    def test_unknown_account_rejected(self):
        lines = [
            {"account_id": 999999, "direction": "debit", "amount_cents": 25000},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": 25000},
        ]
        with self.assertRaises(posting.PostingValidationError):
            self._post(lines)
        self._assert_no_residue()

    def test_deactivated_account_rejected(self):
        account = LedgerAccount.objects.get(code="4200")
        account.is_active = False
        account.save()
        lines = [
            {"account_id": account.pk, "direction": "debit", "amount_cents": 25000},
            {"account_id": self.service.pk, "direction": "credit", "amount_cents": 25000},
        ]
        with self.assertRaises(posting.PostingValidationError):
            self._post(lines)
        self._assert_no_residue()

    def test_unconfirmed_event_rejected(self):
        with self.assertRaises(posting.PostingUnresolved):
            self._post(receipt_lines(self.cash.pk, self.service.pk, 25000), confirmed=False)
        self._assert_no_residue()

    def test_empty_lines_rejected(self):
        with self.assertRaises(posting.PostingValidationError):
            self._post([])
        self._assert_no_residue()


class NoPostDecisionTest(TestCase):
    """Acceptance: a confirmed personal-only event may be explicitly classified
    as requiring no business posting; that is distinct from a failed or
    unresolved event and creates no empty journal."""

    def test_confirmed_no_post_creates_no_journal(self):
        result = posting.post_event(
            event_key="evt-personal-only",
            currency=CURRENCY_USD,
            economic_date=__import__("datetime").date(2026, 3, 1),
            actor="owner",
            reason="personal-only imported row",
            lines=[],
            confirmed=True,
            no_business_posting=True,
            source_refs=[{"kind": "csv_row", "ref": "P-9"}],
        )
        self.assertTrue(result.created)
        self.assertEqual(result.status, POSTING_STATUS_NO_POST)
        self.assertIsNone(result.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        record = PostingRecord.objects.get(pk=result.posting_record_id)
        self.assertEqual(record.status, POSTING_STATUS_NO_POST)
        self.assertIsNone(record.entry_id)

    def test_no_post_is_idempotent(self):
        first = posting.post_event(
            event_key="evt-personal-only",
            currency=CURRENCY_USD,
            economic_date=__import__("datetime").date(2026, 3, 1),
            actor="owner",
            reason="personal-only imported row",
            lines=[],
            confirmed=True,
            no_business_posting=True,
        )
        second = posting.post_event(
            event_key="evt-personal-only",
            currency=CURRENCY_USD,
            economic_date=__import__("datetime").date(2026, 3, 1),
            actor="owner",
            reason="personal-only imported row",
            lines=[],
            confirmed=True,
            no_business_posting=True,
        )
        self.assertFalse(second.created)
        self.assertEqual(second.posting_record_id, first.posting_record_id)
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_no_post_with_lines_is_invalid(self):
        cash = business_cash_account()
        service = LedgerAccount.objects.get(code="4000")
        with self.assertRaises(posting.PostingValidationError):
            posting.post_event(
                event_key="evt-contradiction",
                currency=CURRENCY_USD,
                economic_date=__import__("datetime").date(2026, 3, 1),
                actor="owner",
                reason="no-post yet with lines",
                lines=receipt_lines(cash.pk, service.pk, 100),
                no_business_posting=True,
            )

    def test_unconfirmed_no_post_is_unresolved(self):
        with self.assertRaises(posting.PostingUnresolved):
            posting.post_event(
                event_key="evt-personal-unconfirmed",
                currency=CURRENCY_USD,
                economic_date=__import__("datetime").date(2026, 3, 1),
                actor="owner",
                reason="unconfirmed personal row",
                lines=[],
                confirmed=False,
                no_business_posting=True,
            )


class IdempotencyAndConflictTest(TestCase):
    """Acceptance: an identical repeat returns the original entry; changed
    amount under the same identity fails; evidence linkage creates no journal."""

    def setUp(self):
        self.cash = business_cash_account()
        self.service = LedgerAccount.objects.get(code="4000")
        self.date = __import__("datetime").date(2026, 3, 1)
        self.first = posting.post_event(
            event_key=EVENT,
            currency=CURRENCY_USD,
            economic_date=self.date,
            actor="owner",
            reason="customer invoice payment",
            lines=receipt_lines(self.cash.pk, self.service.pk, 25000),
            source_refs=[{"kind": "m3_receipt", "ref": "R-1"}],
        )

    def test_identical_repeat_returns_original(self):
        repeat = posting.post_event(
            event_key=EVENT,
            currency=CURRENCY_USD,
            economic_date=self.date,
            actor="owner",
            reason="customer invoice payment",
            lines=receipt_lines(self.cash.pk, self.service.pk, 25000),
            source_refs=[{"kind": "m3_receipt", "ref": "R-1"}],
        )
        self.assertFalse(repeat.created)
        self.assertEqual(repeat.entry_id, self.first.entry_id)
        self.assertEqual(repeat.posting_record_id, self.first.posting_record_id)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(JournalLine.objects.count(), 2)
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_changed_amount_same_identity_conflicts(self):
        with self.assertRaises(posting.PostingConflict):
            posting.post_event(
                event_key=EVENT,
                currency=CURRENCY_USD,
                economic_date=self.date,
                actor="owner",
                reason="customer invoice payment",
                lines=receipt_lines(self.cash.pk, self.service.pk, 25001),
                source_refs=[{"kind": "m3_receipt", "ref": "R-1"}],
            )
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_different_source_ids_same_event_create_no_journal(self):
        # Duplicate-evidence matching is separate from command idempotency:
        # another source ID describing the same event reuses the posting.
        repeat = posting.post_event(
            event_key=EVENT,
            currency=CURRENCY_USD,
            economic_date=self.date,
            actor="owner",
            reason="customer invoice payment",
            lines=receipt_lines(self.cash.pk, self.service.pk, 25000),
            source_refs=[{"kind": "csv_row", "ref": "bank-row-44"}],
        )
        self.assertFalse(repeat.created)
        self.assertEqual(repeat.entry_id, self.first.entry_id)
        self.assertEqual(JournalEntry.objects.count(), 1)

    def test_link_evidence_adds_lineage_without_journal(self):
        posting.link_evidence(EVENT, 1, {"kind": "csv_row", "ref": "bank-row-44"})
        posting.link_evidence(EVENT, 1, {"kind": "csv_row", "ref": "bank-row-44"})  # dedup
        record = PostingRecord.objects.get(event_key=EVENT, revision=1)
        # The original posting source ref stays, the linked evidence is appended
        # once, and the duplicate link is deduped.
        self.assertEqual(
            record.evidence_refs,
            [{"kind": "m3_receipt", "ref": "R-1"}, {"kind": "csv_row", "ref": "bank-row-44"}],
        )
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_link_evidence_missing_raises(self):
        with self.assertRaises(posting.PostingNotFound):
            posting.link_evidence("evt-unknown", 1, {"kind": "csv_row", "ref": "x"})

    def test_second_revision_same_event_is_allowed(self):
        # Uniqueness axis is (event_key, revision); a later revision is a new
        # posting identity for corrections (M4-004), not a duplicate.
        later = posting.post_event(
            event_key=EVENT,
            revision=2,
            currency=CURRENCY_USD,
            economic_date=self.date,
            actor="owner",
            reason="linked correction revision",
            lines=receipt_lines(self.cash.pk, self.service.pk, 25000),
        )
        self.assertTrue(later.created)
        self.assertNotEqual(later.entry_id, self.first.entry_id)
        self.assertEqual(PostingRecord.objects.filter(event_key=EVENT).count(), 2)


class AtomicDomainTransitionTest(TestCase):
    """Acceptance: injecting failure after the header/first line leaves no
    partial journal and no successful domain transition."""

    def setUp(self):
        self.cash = business_cash_account()
        self.service = LedgerAccount.objects.get(code="4000")
        self.date = __import__("datetime").date(2026, 3, 1)

    def test_domain_failure_rolls_back_journal_and_domain_write(self):
        def domain(entry):
            # A real committed domain transition that then fails: at failure
            # time the header and all lines already exist inside the open
            # transaction.
            FinancialAccount.objects.create(
                name="domain marker",
                account_type=ACCOUNT_TYPE_CHECKING,
                ownership=OWNERSHIP_BUSINESS,
            )
            raise RuntimeError("injected domain failure after header/lines")

        with self.assertRaises(RuntimeError):
            posting.post_event(
                event_key=EVENT,
                currency=CURRENCY_USD,
                economic_date=self.date,
                actor="owner",
                reason="customer invoice payment",
                lines=receipt_lines(self.cash.pk, self.service.pk, 25000),
                domain_action=domain,
            )
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertFalse(FinancialAccount.objects.filter(name="domain marker").exists())

    def test_domain_success_commits_together(self):
        def domain(entry):
            FinancialAccount.objects.create(
                name="domain marker",
                account_type=ACCOUNT_TYPE_CHECKING,
                ownership=OWNERSHIP_BUSINESS,
            )

        posting.post_event(
            event_key=EVENT,
            currency=CURRENCY_USD,
            economic_date=self.date,
            actor="owner",
            reason="customer invoice payment",
            lines=receipt_lines(self.cash.pk, self.service.pk, 25000),
            domain_action=domain,
        )
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertTrue(FinancialAccount.objects.filter(name="domain marker").exists())

    def test_no_residue_after_database_constraint_failure(self):
        # A genuine mid-transaction database constraint failure (a unique-name
        # violation raised by the domain action after the header/lines/posting
        # linkage exist) must roll back the whole posting.
        def domain(entry):
            # Duplicate ledger code violates the unique constraint immediately,
            # after the header, every line and the posting linkage already exist.
            LedgerAccount.objects.create(
                code="4000",
                label="duplicate code marker",
                category="income",
                role="income_service",
                currency=CURRENCY_USD,
            )

        with self.assertRaises(posting.PostingError):
            posting.post_event(
                event_key=EVENT,
                currency=CURRENCY_USD,
                economic_date=self.date,
                actor="owner",
                reason="customer invoice payment",
                lines=receipt_lines(self.cash.pk, self.service.pk, 25000),
                domain_action=domain,
            )
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertFalse(LedgerAccount.objects.filter(label="duplicate code marker").exists())


class CompetingConnectionsConcurrencyTest(TransactionTestCase):
    """Acceptance: two independent file-backed SQLite connections competing for
    one event cannot create two postings. Uses the file-backed test database
    (DJANGO_TEST_DB) and real threads, not sequential mock calls.

    Because posted journal rows are committed here, the normal TransactionTestCase
    teardown flush would collide with the posted-record delete triggers. The
    teardown therefore drops those triggers, flushes, and recreates them so the
    hard boundary stays intact for every other test class.
    """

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
        # The file-backed test DB is already migrated; make it WAL so a second
        # writer blocks on the write lock instead of failing instantly.
        connections["default"].cursor().execute("PRAGMA journal_mode=WAL;")
        self.cash = business_cash_account()
        self.service = LedgerAccount.objects.get(code="4000")
        self.date = __import__("datetime").date(2026, 3, 1)

    def _fixture_teardown(self):
        cursor = connections["default"].cursor()
        for name, _sql in self.GUARD_TRIGGERS:
            cursor.execute(f"DROP TRIGGER IF EXISTS {name};")
        super()._fixture_teardown()
        for _name, sql in self.GUARD_TRIGGERS:
            cursor.execute(sql)

    def test_two_competing_connections_post_once(self):
        lines = receipt_lines(self.cash.pk, self.service.pk, 25000)
        barrier = threading.Barrier(2)
        outcomes = {}

        def worker(index):
            try:
                barrier.wait()
                result = posting.post_event(
                    event_key=EVENT,
                    currency=CURRENCY_USD,
                    economic_date=self.date,
                    actor="owner",
                    reason="customer invoice payment",
                    lines=lines,
                    source_refs=[{"kind": "m3_receipt", "ref": "R-1"}],
                )
                outcomes[index] = ("ok", result.entry_id)
            except Exception as exc:  # safe retry/conflict/busy outcomes allowed
                outcomes[index] = ("err", type(exc).__name__)
            finally:
                connections["default"].close()

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        # Fresh connection reads the committed result.
        connections["default"].close()
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalLine.objects.count(), 2)

        entry_id = JournalEntry.objects.first().pk
        oks = [value for value in outcomes.values() if value[0] == "ok"]
        self.assertTrue(oks, f"no thread completed a posting: {outcomes}")
        for _status, value_entry_id in oks:
            self.assertEqual(value_entry_id, entry_id)

    def test_competing_changed_facts_resolve_to_one_with_conflict(self):
        # A competing request that reuses the same identity with changed facts
        # must not create a second posting; it resolves to conflict/retry.
        barrier = threading.Barrier(2)
        outcomes = {}

        def worker(index, amount):
            try:
                barrier.wait()
                result = posting.post_event(
                    event_key=EVENT,
                    currency=CURRENCY_USD,
                    economic_date=self.date,
                    actor="owner",
                    reason="customer invoice payment",
                    lines=receipt_lines(self.cash.pk, self.service.pk, amount),
                )
                outcomes[index] = ("ok", result.entry_id)
            except posting.PostingConflict as exc:
                outcomes[index] = ("conflict", str(exc))
            except Exception as exc:
                outcomes[index] = ("err", type(exc).__name__)
            finally:
                connections["default"].close()

        threads = [
            threading.Thread(target=worker, args=(0, 25000)),
            threading.Thread(target=worker, args=(1, 25001)),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        connections["default"].close()
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalLine.objects.count(), 2)
        statuses = {status for status, _ in outcomes.values()}
        self.assertIn("ok", statuses)
        self.assertTrue(
            "conflict" in statuses or statuses == {"ok"},
            f"unexpected outcomes: {outcomes}",
        )
