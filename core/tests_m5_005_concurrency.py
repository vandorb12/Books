"""M5-005: file-backed concurrency proofs for the M5 vendor-refund and
expense-correction commands.

Controlling documents: ``M5_005_TICKET.md`` (file-backed concurrency proofs:
two real competing writers on one SQLite file must record one economic event
once, not twice), ``M0_POSTING_RULES.md`` (an economic event posts once),
``M0_TECHNICAL_PLAN.md`` (SQLite's ``select_for_update()`` is ineffective, so
durability is an explicit write transaction plus database uniqueness), and the
accepted M4 D4 correction boundary that M5 builds on.

Two competing-writer races are proven here, each rendezvousing *at the read the
domain command decides from*:

* **Refund capacity race** — two confirmations of two *different* refund
  requests against one reviewed expense, both reaching the capacity aggregate
  inside the confirmation's own write transaction while it still shows zero
  recorded refunds. The losing writer must be refused by the capacity
  re-derived after the competing commit, never post a second refund.
* **Correction chain race** — two confirmations of two *different* correction
  requests against one posted target, both reaching the target-link validation
  while it still shows no reversal and no replacement (the exact window the
  M4-004 D4 defect lived in). The losing writer must be refused by the D4
  boundary; the chain must not branch and the target must not be reversed
  twice.

The rendezvous only adds a wait at an existing call and the test removes it
again; nothing in the domain command is weakened to make the race
reproducible. Ordering is proven by a shared monotonic claim counter, not a
wall clock. A run where only one writer reached the rendezvous fails instead
of standing in for a race.

Run boundary (same as ``tests_m4_004_correction_race.py``): Django's default
test database is in-memory SQLite, which cannot use WAL and cannot be shared
as a file between separate connections. These tests skip with an explicit
reason in a plain ``manage.py test`` run; the isolated file-backed run
(``DJANGO_TEST_DB`` pointing at a scratch SQLite file) is the run that
supplies the race proof, and a skipped competing-writer test is never counted
as evidence. Because these commands commit posted journal rows, the teardown
drops the ledger guards, flushes, and re-arms **exactly** the trigger
definitions read back from ``sqlite_master`` — test-only cleanup of the test
database; the production boundary stays armed for every other test class.
"""
import os
import threading
import time
import uuid
from datetime import date

from django.db import connections
from django.test import TransactionTestCase

from core import expense_refunds as refunds
from core import ledger
from core import ledger_corrections as corr
from core.expense_corrections import (
    ExpenseCorrectionError,
    confirm_expense_correction,
    prepare_expense_correction,
)
from core.expense_review import confirm_expense_review, prepare_expense_review
from core.expenses import capture_expense, new_capture_token
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ExpenseCorrection,
    ExpenseRefund,
    ExpenseReview,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PeriodImpact,
    PostingRecord,
)

EXPENSE = "5000"
DRAW = "3200"
CAPTURE_DATE = date(2026, 10, 12)
ACTION_DATE = date(2026, 11, 20)


class M5CompetingWriterTests(TransactionTestCase):
    """Two real threads, two real connections, one SQLite file, one economic event."""

    GUARDED_TABLES = ("ledger_journal_entry", "ledger_journal_line", "ledger_posting_record")
    # The guards the current migrations arm (0033, 0034, 0038). A missing guard is
    # a failure: the teardown must restore the real boundary, not a weaker one.
    EXPECTED_GUARD_TRIGGERS = (
        "ledger_journal_entry_no_update",
        "ledger_journal_entry_no_delete",
        "ledger_journal_line_no_update",
        "ledger_journal_line_no_delete",
        "ledger_journal_line_no_insert_after_seal",
        "ledger_posting_record_no_identity_update",
        "ledger_posting_record_no_delete",
    )

    def _guard_rows(self, cursor):
        placeholders = ", ".join(["%s"] * len(self.GUARDED_TABLES))
        cursor.execute(
            "SELECT name, sql FROM sqlite_master WHERE type = 'trigger' "
            f"AND tbl_name IN ({placeholders}) ORDER BY name",
            list(self.GUARDED_TABLES),
        )
        return cursor.fetchall()

    def _fixture_teardown(self):
        cursor = connections["default"].cursor()
        guards = self._guard_rows(cursor)
        names = {name for name, _sql in guards}
        self.assertTrue(guards, "no posted-record guards exist to restore")
        self.assertEqual(
            set(self.EXPECTED_GUARD_TRIGGERS) - names, set(),
            "the ledger immutability guards are missing from the test database",
        )
        for name, _sql in guards:
            cursor.execute(f"DROP TRIGGER IF EXISTS {name};")
        try:
            super()._fixture_teardown()
        finally:
            cursor = connections["default"].cursor()
            for _name, sql in guards:
                cursor.execute(sql)
            restored = self._guard_rows(cursor)
            self.assertEqual(
                {(name, sql) for name, sql in restored},
                {(name, sql) for name, sql in guards},
                "the posted-record guards were not re-armed exactly as the migrations armed them",
            )

    def setUp(self):
        # Test-only setup: ask the *test* database for WAL so a second writer
        # reports the real locking behaviour instead of an in-memory artifact.
        # Nothing here changes settings, apps.py, or the real database.
        cursor = connections["default"].cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        self.test_database = str(connections["default"].settings_dict["NAME"])
        self.test_journal_mode = cursor.fetchone()[0]
        self.card = FinancialAccount.objects.create(
            name="Synthetic business card", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        ledger.ensure_chart()
        self.category = LedgerAccount.objects.get(code=EXPENSE)
        self.card_code = LedgerAccount.objects.get(source_account=self.card).code

    # Environment and fixture helpers -----------------------------------------
    def _require_wal_file_database(self, purpose):
        """Skip a test that needs two real writers on one database file.

        Django's default test database (no ``DJANGO_TEST_DB``) is in-memory
        SQLite: it cannot use WAL and cannot be shared as a file between
        separate connections, so a competing-writer test run there reports a
        shared-cache locking artifact instead of the durability mechanism this
        ticket is about. A skip is not evidence about concurrency.
        """
        if self.test_journal_mode != "wal" or not os.path.isfile(self.test_database):
            self.skipTest(
                f"{purpose} needs two real writers on one SQLite file; this run's test "
                f"database is {self.test_database!r} reporting journal_mode="
                f"{self.test_journal_mode!r}. Run with DJANGO_TEST_DB set to an isolated "
                "SQLite file to execute it. A skip is not evidence about concurrency."
            )

    def _reviewed_capture(self, purpose_note):
        """A $100.00 wholly-business reviewed expense, posted once (revision 1)."""
        capture, _created = capture_expense(
            new_capture_token(), CAPTURE_DATE, 10000,
            vendor="Synthetic vendor", business_purpose=f"Race fixture {purpose_note}",
        )
        facts = dict(
            classification="business", funding_account_id=self.card.pk,
            expense_ledger_id=self.category.pk, business_cents=10000, personal_cents=0,
        )
        plan = prepare_expense_review(capture.pk, **facts)
        confirm_expense_review(capture.pk, **facts, actor="owner", expected_digest=plan.digest)
        return capture

    def _net(self, code):
        debit = sum(
            line.amount_cents for line in JournalLine.objects.filter(
                account__code=code, direction="debit")
        )
        credit = sum(
            line.amount_cents for line in JournalLine.objects.filter(
                account__code=code, direction="credit")
        )
        return debit - credit

    # Shared race machinery -----------------------------------------------------
    def _run_race(self, *, patch_target, patch_name, guarded, run_left, run_right,
                  winner="left"):
        """Start both writers, install the rendezvous at the guard read, join,
        restore the module, and hand the raw evidence to ``_assert_race``.

        ``guarded(*args, **kwargs)`` wraps the patched function: it records one
        evidence row per writer at the *first* read each writer makes (the
        window the defect would live in); every later read by the same writer
        (a conflict retry) passes through and is counted but not re-barriered.
        """
        stale = "right" if winner == "left" else "left"
        barrier = threading.Barrier(2, timeout=15)
        competing_committed = threading.Event()
        clock = time.monotonic
        lock = threading.Lock()
        seq = 0
        outcomes, evidence, committed_seq, call_counts, arrived = {}, {}, {}, {}, set()

        def claim_seq():
            nonlocal seq
            with lock:
                seq += 1
                return seq

        original = getattr(patch_target, patch_name)

        def wrapped(*args, **kwargs):
            label = threading.current_thread().name
            call_counts[label] = call_counts.get(label, 0) + 1
            result, guard_state = guarded(*args, **kwargs)
            if label not in arrived:
                conn = connections["default"]
                row = {
                    "label": label,
                    "connection_id": id(conn),
                    "thread_ident": threading.get_ident(),
                    "own_thread_connection": conn._thread_ident == threading.get_ident(),
                    "open_transaction": bool(conn.in_atomic_block),
                    "database": str(conn.settings_dict["NAME"]),
                    "journal_mode": conn.cursor().execute("PRAGMA journal_mode").fetchone()[0],
                    "guard_state": guard_state,
                    "read_seq": claim_seq(),
                }
                try:
                    barrier.wait()  # no fallback: both writers must arrive
                    row["rendezvous"] = "arrived"
                except threading.BrokenBarrierError:
                    row["rendezvous"] = "broken"
                arrived.add(label)
                if label == winner:
                    row["waited_for_competing_commit"] = False
                else:
                    # The stale writer may only continue once the competing
                    # command has committed, so what follows really races a
                    # committed record.
                    row["waited_for_competing_commit"] = competing_committed.wait(timeout=60)
                    row["resumed_at"] = clock()
                    row["resumed_seq"] = claim_seq()
                evidence[label] = row
            return result

        def run(label, body):
            try:
                outcomes[label] = ("ok", body())
            except BaseException as exc:  # recorded for the assertions below
                outcomes[label] = ("refused", exc)
            finally:
                if label == winner:
                    # The command has returned: its write transaction is
                    # committed (or it rolled back and posted nothing, which the
                    # accounting assertions below reject). Either way this is
                    # the commit point of the competing command.
                    committed_seq["winner"] = claim_seq()
                    competing_committed.set()
                connections["default"].close()

        setattr(patch_target, patch_name, wrapped)
        try:
            threads = [
                threading.Thread(target=run, args=("left", run_left), name="left"),
                threading.Thread(target=run, args=("right", run_right), name="right"),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120)
        finally:
            setattr(patch_target, patch_name, original)

        for label, row in evidence.items():
            row["read_calls"] = call_counts.get(label, 0)
        return outcomes, evidence, committed_seq, winner, stale

    def _assert_race(self, outcomes, evidence, committed_seq, winner, stale, subject):
        """Prove the collision really happened before asserting the outcome.

        The race is only claimed when the evidence says it happened: each
        writer used its own connection object, created by and owned by its own
        thread, to one real database file (not an in-memory database); both
        writers reached the guard read while the state still looked unguarded
        to them — the window the defect lived in; the stale writer only
        continued after the competing command had committed, proven by the
        shared monotonic counter (both guard reads preceded the commit, the
        stale writer resumed after it); and the journal mode those connections
        really report is recorded, so the concurrency claim rests on the
        observed mode, not on an assumption.
        """
        self.assertEqual(len(outcomes), 2)
        self.assertEqual(
            len(evidence), 2,
            "both writers must reach the guard read the command decides from; a "
            "read that only one writer reached proves nothing about concurrency",
        )
        rows = list(evidence.values())
        for label in ("left", "right"):
            self.assertEqual(
                evidence[label]["rendezvous"], "arrived",
                f"the rendezvous did not synchronize both writers "
                f"({evidence[label]['rendezvous']}); this test did not reproduce "
                f"competing writers: {rows}",
            )
            self.assertNotIsInstance(
                outcomes[label][1], threading.BrokenBarrierError,
                "the rendezvous failed instead of reproducing competing writers",
            )
            self.assertEqual(
                evidence[label]["guard_state"], "unguarded",
                f"{label} did not see the unguarded state at its first read: "
                f"{evidence[label]}",
            )
        for row in rows:
            self.assertTrue(row["own_thread_connection"], row)
            self.assertTrue(
                row["open_transaction"],
                f"a writer decided outside its own write transaction: {row}",
            )
        self.assertEqual(len({row["connection_id"] for row in rows}), 2, rows)
        main_connection = connections["default"]
        self.assertNotIn(id(main_connection), {row["connection_id"] for row in rows}, rows)
        self.assertNotIn(threading.get_ident(), {row["thread_ident"] for row in rows}, rows)
        databases = {row["database"] for row in rows}
        self.assertEqual(len(databases), 1, rows)
        database = databases.pop()
        self.assertNotEqual(database, ":memory:", "an in-memory database cannot be shared")
        self.assertTrue(os.path.isfile(database), f"{database} is not a real database file")
        modes = {row["journal_mode"] for row in rows}
        self.assertEqual(modes, {"wal"}, f"observed journal mode: {modes}")
        self.assertEqual(
            len({row["subject"] for row in rows}), 1,
            f"both writers must have raced the same subject: {rows}",
        )
        self.assertEqual(
            next(iter({row['subject'] for row in rows})), subject,
            f"the raced subject is not the intended one: {rows}",
        )
        self.assertEqual(
            outcomes[winner][0], "ok",
            f"the competing command that was allowed to finish first failed: "
            f"{outcomes[winner][1]!r}",
        )
        commit_seq = committed_seq["winner"]
        evidence[winner]["commit_seq"] = commit_seq
        self.assertTrue(
            evidence[stale]["waited_for_competing_commit"],
            f"the stale writer was not held until the competing command committed: "
            f"{evidence[stale]}",
        )
        for label in ("left", "right"):
            self.assertLess(
                evidence[label]["read_seq"], commit_seq,
                f"{label} did not finish its guard read before the competing command "
                f"reached its commit point: {evidence[label]}",
            )
        self.assertGreater(
            evidence[stale]["resumed_seq"], commit_seq,
            "the stale writer continued before the competing command reached its "
            f"commit point: {evidence[stale]}",
        )
        # Bounded evidence line for the run log: what actually happened.
        print(
            "[m5-005-race] "
            f"winner={winner} stale={stale} database={database} journal_mode={modes.pop()} "
            f"subject={subject} read_calls={ {k: r['read_calls'] for k, r in evidence.items()} } "
            f"outcomes={ {k: (v[0], type(v[1]).__name__ if v[0] == 'refused' else None) for k, v in outcomes.items()} }"
        )

    # 1. Competing full refunds against one reviewed expense -------------------
    def test_two_competing_full_refunds_on_one_expense_record_once(self):
        """Two refunds previewed against the same zero-refunded expense: the
        capacity aggregate re-derived inside each confirmation's own write
        transaction must let exactly one through."""
        self._require_wal_file_database("the competing refund-capacity race")
        capture = self._reviewed_capture("refund")
        left_request, right_request = uuid.uuid4(), uuid.uuid4()
        shared = dict(
            destination_account_id=self.card.pk, received_on=ACTION_DATE,
            amount_cents=10000, business_cents=10000, personal_cents=0,
        )
        left_facts = dict(shared, request_id=left_request, reason="Vendor credited the return (A)")
        right_facts = dict(shared, request_id=right_request, reason="Vendor credited the return (B)")
        # Both previews are prepared before either confirmation starts: both
        # owners legitimately see the full $100.00 as refundable.
        left_digest = refunds.prepare_expense_refund(capture.pk, **left_facts).digest
        right_digest = refunds.prepare_expense_refund(capture.pk, **right_facts).digest

        def guarded_build(capture_id, **kwargs):
            plan = refunds_prepare_original(capture_id, **kwargs)
            # What this writer's own transaction really sees at the capacity
            # read: refund rows already recorded against this capture.
            seen = ExpenseRefund.objects.filter(review__capture_id=capture_id).count()
            return plan, ("unguarded" if seen == 0 else "guarded")

        refunds_prepare_original = refunds._build_refund_plan

        def run_left():
            return refunds.confirm_expense_refund(
                capture.pk, actor="owner", expected_digest=left_digest, **left_facts)

        def run_right():
            return refunds.confirm_expense_refund(
                capture.pk, actor="owner", expected_digest=right_digest, **right_facts)

        outcomes, evidence, committed_seq, winner, stale = self._run_race(
            patch_target=refunds, patch_name="_build_refund_plan", guarded=guarded_build,
            run_left=run_left, run_right=run_right, winner="left",
        )
        for row in evidence.values():
            row["subject"] = capture.pk
        self._assert_race(outcomes, evidence, committed_seq, winner, stale, capture.pk)

        # --- the accounting invariant: one refund, one posting, exact money --
        recorded_rows = list(ExpenseRefund.objects.all())
        self.assertEqual(
            len(recorded_rows), 1,
            f"two competing refunds were recorded: "
            f"{[(str(r.request_id), r.amount_cents) for r in recorded_rows]}",
        )
        recorded = recorded_rows[0]
        self.assertEqual(str(recorded.request_id), str(outcomes["left"][1].request_id))
        self.assertEqual(recorded.amount_cents, 10000)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-expense-refund-{left_request}").count(), 1,
            "the winning refund must post exactly once",
        )
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-expense-refund-{right_request}").count(), 0,
            "the losing refund posted anyway",
        )
        # The money: the expense was refunded exactly once, in full.
        self.assertEqual(self._net(EXPENSE), 0, "the expense account nets wrong after one refund")
        self.assertEqual(self._net(self.card_code), 0, "the funding account nets wrong after one refund")
        self.assertEqual(
            JournalEntry.objects.filter(entry_type="normal").count(), 2,
            "expected exactly the review posting and one refund posting",
        )

        # --- the losing command refused against the committed record ---------
        status, payload = outcomes[stale]
        self.assertEqual(status, "refused", f"the losing refund posted anyway: {payload!r}")
        self.assertIsInstance(
            payload, refunds.ExpenseRefundError,
            f"the losing refund failed with an unexpected error: {payload!r}",
        )
        self.assertGreaterEqual(
            evidence[stale]["read_calls"], 2,
            f"the losing command reached its refusal without re-reading the capacity "
            f"after the competing commit: {evidence[stale]}",
        )

    # 2. Competing corrections against one posted target ------------------------
    def test_two_competing_corrections_on_one_target_chain_once(self):
        """Two corrections previewed against the same unlinked revision: the
        M4 D4 boundary must reverse the target once and stand one chain."""
        self._require_wal_file_database("the competing correction-chain race")
        capture = self._reviewed_capture("correction")
        target_entry = ExpenseReview.objects.get(capture=capture).posting_record.entry
        left_request, right_request = uuid.uuid4(), uuid.uuid4()
        left_facts = dict(
            request_id=left_request, classification="mixed",
            funding_account_id=self.card.pk, expense_ledger_id=self.category.pk,
            business_cents=6000, personal_cents=4000, effective_date=ACTION_DATE,
            reason="The vendor invoice shows 60/40",
        )
        right_facts = dict(
            request_id=right_request, classification="mixed",
            funding_account_id=self.card.pk, expense_ledger_id=self.category.pk,
            business_cents=7000, personal_cents=3000, effective_date=ACTION_DATE,
            reason="A different review claimed 70/30",
        )
        # Both previews are prepared before either confirmation starts: both
        # legitimately target revision 1 of the same stable event.
        left_digest = prepare_expense_correction(capture.pk, **left_facts).digest
        right_digest = prepare_expense_correction(capture.pk, **right_facts).digest

        already_linked_original = corr._already_linked

        def guarded_linked(entry_id, using):
            reversed_entry, replaced_entry = already_linked_original(entry_id, using)
            unguarded = reversed_entry is None and replaced_entry is None
            return (reversed_entry, replaced_entry), ("unguarded" if unguarded else "guarded")

        def run_left():
            return confirm_expense_correction(
                capture.pk, actor="owner", expected_digest=left_digest, **left_facts)

        def run_right():
            return confirm_expense_correction(
                capture.pk, actor="owner", expected_digest=right_digest, **right_facts)

        outcomes, evidence, committed_seq, winner, stale = self._run_race(
            patch_target=corr, patch_name="_already_linked", guarded=guarded_linked,
            run_left=run_left, run_right=run_right, winner="left",
        )
        for row in evidence.values():
            row["subject"] = target_entry.pk
        self._assert_race(outcomes, evidence, committed_seq, winner, stale, target_entry.pk)

        # --- the accounting invariant: one chain, one money trail -------------
        self.assertEqual(
            ExpenseCorrection.objects.count(), 1,
            f"two competing corrections were recorded: "
            f"{[(str(c.request_id), c.business_cents) for c in ExpenseCorrection.objects.all()]}",
        )
        correction = ExpenseCorrection.objects.get()
        self.assertEqual(str(correction.request_id), str(outcomes["left"][1].request_id))
        self.assertEqual(correction.business_cents, 6000)
        self.assertEqual(correction.target_posting.entry_id, target_entry.pk)
        reversals = list(JournalEntry.objects.filter(reverses_id=target_entry.pk))
        replacements = list(JournalEntry.objects.filter(
            replaces_id=target_entry.pk, entry_type="correction"))
        self.assertEqual(
            len(reversals), 1,
            f"the same revision was reversed {len(reversals)} times — the chain branched",
        )
        self.assertEqual(
            len(replacements), 1,
            f"the same revision was replaced {len(replacements)} times — the chain branched",
        )
        self.assertEqual(
            sorted(PostingRecord.objects.filter(
                event_key=capture.derived_event_key).values_list("revision", flat=True)),
            [1, 2, 3],
            "the event must stand at exactly original, reversal and replacement revisions",
        )
        self.assertEqual(
            PeriodImpact.objects.filter(event_key=capture.derived_event_key).count(), 1,
            "one correction records one period impact",
        )
        # The money: the winner's reviewed split stands, the loser's does not.
        self.assertEqual(self._net(EXPENSE), 6000)
        self.assertEqual(self._net(DRAW), 4000)
        self.assertEqual(self._net(self.card_code), -10000)
        # The original posted entry and its lines are preserved prior history.
        self.assertTrue(JournalEntry.objects.filter(pk=target_entry.pk).exists())
        self.assertEqual(JournalLine.objects.filter(entry_id=target_entry.pk).count(), 2)

        # --- the losing command refused against the committed chain -----------
        status, payload = outcomes[stale]
        self.assertEqual(status, "refused", f"the losing correction posted anyway: {payload!r}")
        self.assertIsInstance(
            payload, (ExpenseCorrectionError, corr.LedgerCorrectionError),
            f"the losing correction failed with an unexpected error: {payload!r}",
        )
        self.assertGreaterEqual(
            evidence[stale]["read_calls"], 2,
            f"the losing command reached its refusal without retrying against the "
            f"chain the competing command committed: {evidence[stale]}",
        )
