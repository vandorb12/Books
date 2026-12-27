"""M4-004 D4: competing reviewed corrections must post once, not branch.

Controlling documents: M4_004_TICKET.md ("correction chains cannot branch
accidentally or reverse the same current revision twice"; the original receipt
stays), M0_ACCOUNTING_CONTRACT.md Corrections, M0_POSTING_RULES.md (an economic
event posts once), M0_TECHNICAL_PLAN.md (SQLite's ``select_for_update()`` is
ineffective, so durability is an explicit write transaction plus database
uniqueness, not a row lock).

Baseline defect, reproduced against the pre-D4 code before any fix was written:
each correction command read the target revision, that target's correction links,
the overlapping reconciled periods and the next revision *outside* its own write
transaction. Two reviewed commands previewed against the same target therefore
both saw an unlinked target; one committed its reversal and replacement, the
other resumed afterwards, allocated a *different* next revision, and posted a
second reversal and a second replacement of the same target. The
``(event_key, revision)`` uniqueness cannot catch that (the two commands claimed
different revisions) and ``reverses``/``replaces`` are plain foreign keys, so the
chain branched, the same target was reversed twice, and the money was
double-counted.

The competing-writer tests use two real threads with two real separate connections
to one SQLite file, with the rendezvous *at the old-target link validation*
itself: both writers must arrive there, each recording that it saw no reversal and
no replacement, before either may continue; the stale writer may only continue
after the competing command has committed, with the order proven by a shared
monotonic claim counter (`validation_seq`, `commit_seq`, `resumed_seq`) rather
than by wall-clock comparison. A
run where only one writer reached the validation fails instead of standing in for
a race, and nothing in the domain command is weakened to make the race
reproducible: the rendezvous only adds a wait at an existing call, and the test
removes it again.

Run boundary: Django's default test database is in-memory SQLite, which cannot use
WAL mode and cannot be shared as a file between separate connections. The
competing-writer tests therefore skip with an explicit reason in a plain
``manage.py test`` run; the isolated file-backed run (``DJANGO_TEST_DB`` pointing
at a scratch SQLite file) is the run that supplies the race proof, and a skipped
competing-writer test is never counted as evidence.
"""
import os
import threading
import time
from datetime import date

from django.db import connections
from django.test import TransactionTestCase

from core import ledger, ledger_corrections as corr, posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CURRENCY_USD,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PeriodImpact,
    POSTING_STATUS_NO_POST,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    StatementReconciliation,
)

EXPENSE = "5000"
DRAW = "3200"
CREDITS = "2100"
REVENUE = "4000"
MARCH = date(2026, 3, 1)


class DirectCorrectionRaceTests(TransactionTestCase):
    """Two reviewed corrections previewed against one target post once.

    These tests commit posted journal rows, so the normal TransactionTestCase
    teardown ``flush`` would collide with the posted-record immutability triggers.
    The teardown drops the ledger guards, flushes, and re-arms **exactly** the
    trigger definitions the migrations installed, read back from ``sqlite_master``
    rather than copied here, and asserts they were present before the drop and
    identical after the restore. This is test-only cleanup of the test database;
    the production boundary stays armed for every other test class in the run.
    """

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
        self.bank = FinancialAccount.objects.create(
            name="Business Checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.bank).code

    # Helpers ---------------------------------------------------------------
    def _net(self, code):
        debit = sum(
            line.amount_cents
            for line in JournalLine.objects.filter(account__code=code, direction="debit")
        )
        credit = sum(
            line.amount_cents
            for line in JournalLine.objects.filter(account__code=code, direction="credit")
        )
        return debit - credit

    def _lines(self, *pairs):
        return [
            {
                "account_id": LedgerAccount.objects.get(code=code).pk,
                "direction": direction,
                "amount_cents": amount,
            }
            for code, direction, amount in pairs
        ]

    def _post_expense(self, event_key):
        """The wrong posted expense: a $100.00 purchase, Dr Supplies / Cr bank."""
        return posting.post_event(
            event_key=event_key, revision=1, currency=CURRENCY_USD, economic_date=MARCH,
            actor="owner", reason="business purchase",
            lines=self._lines((EXPENSE, "debit", 10000), (self.bank_code, "credit", 10000)),
        )

    def _post_receipt(self, event_key):
        """Real bank history: a $400.00 client receipt, Dr bank / Cr Service Revenue."""
        return posting.post_event(
            event_key=event_key, revision=1, currency=CURRENCY_USD, economic_date=MARCH,
            actor="owner", reason="client payment",
            lines=self._lines((self.bank_code, "debit", 40000), (REVENUE, "credit", 40000)),
        )

    def _chain(self, event_key, target_entry_id):
        """What the chain against this target actually looks like now."""
        return {
            "reversals": list(
                JournalEntry.objects.filter(reverses_id=target_entry_id).order_by("id")
            ),
            "replacements": list(
                JournalEntry.objects.filter(
                    replaces_id=target_entry_id, entry_type="correction"
                ).order_by("id")
            ),
            "records": list(
                PostingRecord.objects.filter(event_key=event_key).order_by("revision")
            ),
        }

    def _require_wal_file_database(self, purpose):
        """Skip a test that needs two real writers on one database file.

        Django's default test database (no ``DJANGO_TEST_DB``) is in-memory SQLite:
        it cannot use WAL and cannot be shared as a file between separate
        connections, so a competing-writer test run there reports a shared-cache
        locking artifact instead of the durability mechanism this ticket is about.
        A skip is not evidence about concurrency.
        """
        if self.test_journal_mode != "wal" or not os.path.isfile(self.test_database):
            self.skipTest(
                f"{purpose} needs two real writers on one SQLite file; this run's test "
                f"database is {self.test_database!r} reporting journal_mode="
                f"{self.test_journal_mode!r}. Run with DJANGO_TEST_DB set to an isolated "
                "SQLite file to execute it. A skip is not evidence about concurrency."
            )

    def _race(self, command, left_kwargs, right_kwargs, *, winner="left"):
        """Run two correction commands in two threads, on two real, separate
        connections to the same database file, and prove they raced the same
        unlinked target.

        The collision is only claimed when the evidence says it happened:

        * each writer used its own connection object, created by and owned by its
          own thread, to one real database file (not an in-memory database);
        * both writers reached the old-target link validation — each recording that
          it saw no reversal and no replacement for the same target entry — before
          either was allowed to continue, which is the window the defect lived in;
        * the stale writer only continued after the competing command had returned
          from its committed command, proven by monotonic timestamps: both
          validations happened before the winner committed, and the stale writer
          resumed after that commit;
        * the journal mode those connections really report is recorded, so the
          concurrency claim rests on the observed mode, not on an assumption.

        The rendezvous is a two-party barrier with no fallback, and each writer's
        arrival is recorded in its own evidence row. If only one writer arrives the
        barrier breaks and this test fails instead of reporting a race it did not
        reproduce.
        """
        barrier = threading.Barrier(2, timeout=15)
        competing_committed = threading.Event()
        clock = time.monotonic
        lock = threading.Lock()
        seq = 0
        stale = "right" if winner == "left" else "left"
        evidence, outcomes, committed_seq, call_counts, arrived = {}, {}, {}, {}, set()
        original = corr._already_linked

        def claim_seq():
            """A shared, locked ordering counter: it proves what happened in which
            order without depending on a wall clock or a sleep."""
            nonlocal seq
            with lock:
                seq += 1
                return seq

        def rendezvous_already_linked(target_entry_id, using):
            label = threading.current_thread().name
            call_counts[label] = call_counts.get(label, 0) + 1
            if label in arrived:
                # A retry re-reads the chain that now stands. It is not part of the
                # schedule proof and must not touch the two-party barrier again.
                return original(target_entry_id, using)
            reversed_entry, replaced_entry = original(target_entry_id, using)
            conn = connections["default"]
            row = {
                "connection_id": id(conn),
                "thread_ident": threading.get_ident(),
                "own_thread_connection": conn._thread_ident == threading.get_ident(),
                "open_transaction": bool(conn.in_atomic_block),
                "database": str(conn.settings_dict["NAME"]),
                "journal_mode": conn.cursor().execute("PRAGMA journal_mode").fetchone()[0],
                "target_entry_id": target_entry_id,
                "saw_reversal": reversed_entry is not None,
                "saw_replacement": replaced_entry is not None,
                "validated_at": clock(),
                "validation_seq": claim_seq(),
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
                # The stale writer may only continue once the competing command has
                # committed, so what follows really races a committed chain.
                row["waited_for_competing_commit"] = competing_committed.wait(timeout=60)
                row["resumed_at"] = clock()
                row["resumed_seq"] = claim_seq()
            evidence[label] = row
            return reversed_entry, replaced_entry

        def run(label, kwargs):
            try:
                outcomes[label] = ("ok", command(**kwargs))
            except BaseException as exc:  # recorded for the assertions below
                outcomes[label] = ("refused", exc)
            finally:
                if label == winner:
                    # The command has returned: its write transaction is committed
                    # (or it rolled back and posted nothing, which the assertions
                    # below reject). Either way this is the commit point of the
                    # competing command, recorded after both validations.
                    committed_seq["winner"] = claim_seq()
                    competing_committed.set()
                connections["default"].close()

        corr._already_linked = rendezvous_already_linked
        try:
            threads = [
                threading.Thread(target=run, args=("left", left_kwargs), name="left"),
                threading.Thread(target=run, args=("right", right_kwargs), name="right"),
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=120)
        finally:
            corr._already_linked = original

        self.assertFalse(any(thread.is_alive() for thread in threads), "a writer hung")
        self.assertEqual(len(outcomes), 2)
        for label, row in evidence.items():
            row["validation_calls"] = call_counts.get(label, 0)
        # --- the race was really reproduced -----------------------------------
        self.assertEqual(
            len(evidence), 2,
            "both writers must reach the old-target link validation; a validation "
            "that only one writer reached proves nothing about concurrency",
        )
        rows = list(evidence.values())
        for label in ("left", "right"):
            self.assertEqual(
                evidence[label]["rendezvous"], "arrived",
                f"the validation rendezvous did not synchronize both writers "
                f"({evidence[label]['rendezvous']}); this test did not reproduce "
                f"competing writers: {rows}",
            )
            self.assertNotIsInstance(
                outcomes[label][1], threading.BrokenBarrierError,
                "the validation rendezvous failed instead of reproducing competing writers",
            )
        self.assertTrue(all(row["own_thread_connection"] for row in rows), rows)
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
        self.assertEqual(len(modes), 1, rows)
        self.assertEqual(modes, {"wal"}, f"observed journal mode: {modes}")
        self.assertEqual(
            len({row["target_entry_id"] for row in rows}), 1,
            f"both writers must have validated the same target entry: {rows}",
        )
        # Both writers passed the old-target / no-link validation while that target
        # still looked unlinked to them: this is the exact window the defect used.
        for label in ("left", "right"):
            row = evidence[label]
            self.assertFalse(row["saw_reversal"], f"{label} saw an existing reversal: {row}")
            self.assertFalse(row["saw_replacement"], f"{label} saw an existing replacement: {row}")
        # Strict commit ordering, proven by the shared counter and the barrier:
        # both writers finished the old-target validation before either was allowed
        # to continue, and the winner only reached its commit point after
        # continuing, so both validations preceded the competing commit. The stale
        # writer was then held until that commit had happened.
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
                evidence[label]["validation_seq"], commit_seq,
                f"{label} did not finish validating the target before the competing "
                f"command reached its commit point: {evidence[label]}",
            )
        self.assertGreater(
            evidence[stale]["resumed_seq"], commit_seq,
            "the stale writer continued before the competing command reached its "
            f"commit point: {evidence[stale]}",
        )
        # Bounded evidence line for the run log: what actually happened, read back
        # from the two writer connections.
        print(
            "[d4-race] command="
            f"{getattr(command, '__name__', command)} winner={winner} stale={stale} "
            f"database={database} journal_mode={modes.pop()} "
            f"open_transaction={ {k: r['open_transaction'] for k, r in evidence.items()} } "
            f"validation_calls={ {k: r['validation_calls'] for k, r in evidence.items()} } "
            f"outcomes={ {k: (v[0], getattr(v[1], 'created', None), getattr(v[1], 'revision', None)) for k, v in outcomes.items()} }"
        )
        return outcomes, evidence

    # 1. The write boundary itself -----------------------------------------
    def test_old_target_validation_happens_inside_the_command_write_transaction(self):
        """The defect stated directly: a command must not decide from a read
        snapshot it does not also write inside."""
        self._require_wal_file_database("the write-boundary evidence")
        self._post_expense("evt-boundary")
        kwargs = dict(
            event_key="evt-boundary", target_revision=1,
            replacement_lines=self._lines(
                (EXPENSE, "debit", 6000), (DRAW, "debit", 4000),
                (self.bank_code, "credit", 10000),
            ),
            actor="owner", reason="wrong expense", economic_date=MARCH,
        )
        outcomes, evidence = self._race(
            corr.reverse_and_replace, dict(kwargs), dict(kwargs)
        )
        for label in ("left", "right"):
            self.assertTrue(
                evidence[label]["open_transaction"],
                f"{label} decided its target, that target's correction links and the "
                f"revision it would allocate outside its own write transaction, so a "
                f"command committed in between is invisible to it: {evidence[label]}",
            )

    # Helpers for the accounting assertions ---------------------------------
    def _assert_single_chain(self, event_key, target_entry_id, *, reversals=1,
                             replacements=1, records=None, nets=None):
        """State the whole chain and the money it produced, then assert both.

        Every failure message carries the chain facts *and* the per-account nets,
        so a failure names the wrong money and the branched chain together instead
        of only one of them.
        """
        chain = self._chain(event_key, target_entry_id)
        observed_nets = {code: self._net(code) for code in (nets or {})}
        facts = (
            f"reversals={[(e.pk, e.entry_type, e.reverses_id) for e in chain['reversals']]} "
            f"replacements={[(e.pk, e.entry_type, e.replaces_id) for e in chain['replacements']]} "
            f"records={[(r.revision, r.status) for r in chain['records']]} "
            f"nets={observed_nets}"
        )
        self.assertEqual(
            len(chain["reversals"]), reversals,
            f"the chain against target {target_entry_id} must reverse it "
            f"{reversals} time(s), and the money must match: {facts}",
        )
        self.assertEqual(
            len(chain["replacements"]), replacements,
            f"target {target_entry_id} must be corrected {replacements} time(s), and "
            f"the money must match: {facts}",
        )
        if records is not None:
            self.assertEqual(
                len(chain["records"]), records,
                f"event {event_key} must carry {records} posting records, and the money "
                f"must match: {facts}",
            )
        for code, expected in (nets or {}).items():
            self.assertEqual(
                observed_nets[code], expected,
                f"account {code} nets {observed_nets[code]} instead of {expected}; the "
                f"chain behind it is: {facts}",
            )
        return chain

    def _assert_stale_writer(self, outcomes, evidence, stale, *, refused,
                             winner_result=None):
        """The losing command either refuses with a reviewed domain error, or
        reproduces the winner's result without creating anything new.

        Either way it must have re-read the chain the competing command committed:
        a stale command that posted on its first attempt, deciding from the snapshot
        it read before that commit, is the defect itself and not a handled race.
        """
        status, payload = outcomes[stale]
        if refused:
            self.assertEqual(status, "refused", f"the stale command posted anyway: {payload!r}")
            self.assertIsInstance(
                payload, (corr.LedgerCorrectionBlocked, corr.LedgerCorrectionConflict),
                f"the stale command failed with an unexpected error: {payload!r}",
            )
        else:
            self.assertEqual(status, "ok", f"the stale command failed: {payload!r}")
            self.assertFalse(payload.created, "the stale writer created a second correction")
            if winner_result is not None:
                self.assertEqual(payload.reversal_entry_id, winner_result.reversal_entry_id)
                self.assertEqual(payload.replacement_entry_id, winner_result.replacement_entry_id)
        self.assertGreaterEqual(
            evidence[stale]["validation_calls"], 2,
            f"the stale command reached its outcome ({status}) without re-reading the "
            f"chain the competing command committed, so its decision came from the "
            f"snapshot it took before that commit: {evidence[stale]}",
        )

    # 2. reverse_and_replace against one target ----------------------------
    def test_two_competing_reverse_and_replace_corrections_post_once(self):
        self._require_wal_file_database("the competing reverse-and-replace race")
        original = self._post_expense("evt-rar-race")
        lines = self._lines(
            (EXPENSE, "debit", 6000), (DRAW, "debit", 4000),
            (self.bank_code, "credit", 10000),
        )
        kwargs = dict(
            event_key="evt-rar-race", target_revision=1, replacement_lines=lines,
            actor="owner", reason="the purchase was $60.00 business, $40.00 personal",
            economic_date=MARCH,
        )
        outcomes, evidence = self._race(
            corr.reverse_and_replace, dict(kwargs), dict(kwargs)
        )
        # The accounting invariant: one reversal, one replacement, exact money.
        self._assert_single_chain(
            "evt-rar-race", original.entry_id, reversals=1, replacements=1, records=3,
            nets={EXPENSE: 6000, DRAW: 4000, self.bank_code: -10000},
        )
        # The original posted entry and its lines are preserved.
        self.assertTrue(JournalEntry.objects.filter(pk=original.entry_id).exists())
        self.assertEqual(JournalLine.objects.filter(entry_id=original.entry_id).count(), 2)
        self._assert_stale_writer(
            outcomes, evidence, "right", refused=False, winner_result=outcomes["left"][1],
        )
        self.assertEqual(
            PeriodImpact.objects.filter(event_key="evt-rar-race").count(), 1,
            "one correction records one period impact",
        )

    # 3. The stale command carries different facts --------------------------
    def test_stale_correction_with_changed_facts_refuses_without_a_second_reversal(self):
        self._require_wal_file_database("the changed-facts correction race")
        original = self._post_expense("evt-rar-changed")
        winner_kwargs = dict(
            event_key="evt-rar-changed", target_revision=1,
            replacement_lines=self._lines(
                (EXPENSE, "debit", 6000), (DRAW, "debit", 4000),
                (self.bank_code, "credit", 10000),
            ),
            actor="owner", reason="split the purchase", economic_date=MARCH,
        )
        stale_kwargs = dict(
            event_key="evt-rar-changed", target_revision=1,
            replacement_lines=self._lines(
                (EXPENSE, "debit", 7000), (DRAW, "debit", 3000),
                (self.bank_code, "credit", 10000),
            ),
            actor="owner", reason="a different split reviewed later", economic_date=MARCH,
        )
        outcomes, evidence = self._race(
            corr.reverse_and_replace, winner_kwargs, stale_kwargs, winner="left"
        )
        chain = self._assert_single_chain(
            "evt-rar-changed", original.entry_id, reversals=1, replacements=1, records=3,
            nets={EXPENSE: 6000, DRAW: 4000, self.bank_code: -10000},
        )
        self._assert_stale_writer(outcomes, evidence, "right", refused=True)
        self.assertEqual(
            [r.revision for r in chain["records"]], [1, 2, 3],
            "the refused command consumed a revision it never posted",
        )

    # 4. linked_adjustment against real bank receipt history ----------------
    def test_two_competing_linked_adjustments_post_once_against_real_receipt_history(self):
        self._require_wal_file_database("the competing linked-adjustment race")
        receipt = self._post_receipt("evt-adj-race")
        lines = self._lines((REVENUE, "debit", 10000), (CREDITS, "credit", 10000))
        kwargs = dict(
            event_key="evt-adj-race", target_revision=1, adjustment_lines=lines,
            actor="owner", reason="invoice reduced by $100.00 after the receipt",
            economic_date=date(2026, 3, 20),
        )
        outcomes, evidence = self._race(
            corr.linked_adjustment, dict(kwargs), dict(kwargs)
        )
        # Real bank history is never reversed, and the adjustment applies once.
        self._assert_single_chain(
            "evt-adj-race", receipt.entry_id, reversals=0, replacements=1, records=2,
            nets={REVENUE: -30000, CREDITS: -10000, self.bank_code: 40000},
        )
        self._assert_stale_writer(
            outcomes, evidence, "right", refused=False, winner_result=outcomes["left"][1],
        )

    # 5. reverse_to_no_post against one target ------------------------------
    def test_two_competing_no_post_decisions_reverse_the_target_once(self):
        self._require_wal_file_database("the competing no-post decision race")
        original = self._post_expense("evt-no-post-race")
        kwargs = dict(
            event_key="evt-no-post-race", target_revision=1, actor="owner",
            reason="re-verified: this purchase is not a business expense",
            economic_date=MARCH,
        )
        outcomes, evidence = self._race(
            corr.reverse_to_no_post, dict(kwargs), dict(kwargs)
        )
        # One reversal, and exactly one explicit no-post decision.
        chain = self._assert_single_chain(
            "evt-no-post-race", original.entry_id, reversals=1, replacements=0, records=3,
            nets={EXPENSE: 0, self.bank_code: 0},
        )
        no_post = [r for r in chain["records"] if r.status == POSTING_STATUS_NO_POST]
        self.assertEqual(
            len(no_post), 1,
            "the competing reviewed decision created a second no-post revision: "
            + repr([(r.revision, r.status) for r in chain["records"]]),
        )
        self._assert_stale_writer(
            outcomes, evidence, "right", refused=False, winner_result=outcomes["left"][1],
        )

    # 6. A late failure rolls the whole command back ------------------------
    def test_late_domain_failure_rolls_back_journal_period_impact_and_recheck(self):
        """Records, the PeriodImpact and the Needs Recheck mark are one boundary:
        a failure after the last posting leaves nothing behind, and an unexpected
        error is raised unchanged instead of being called a race."""
        reconciliation = StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 2, 1), period_end=date(2026, 3, 31),
            status=RECONCILIATION_RECONCILED, reviewed_by="owner",
        )
        original = self._post_expense("evt-late-fail")

        def explode(entry):
            raise RuntimeError("the linked domain change failed after the posting")

        with self.assertRaises(RuntimeError):
            corr.reverse_and_replace(
                "evt-late-fail", target_revision=1,
                replacement_lines=self._lines(
                    (EXPENSE, "debit", 6000), (DRAW, "debit", 4000),
                    (self.bank_code, "credit", 10000),
                ),
                actor="owner", reason="wrong expense", economic_date=MARCH,
                domain_action=explode,
            )
        self._assert_single_chain(
            "evt-late-fail", original.entry_id, reversals=0, replacements=0, records=1,
            nets={EXPENSE: 10000, DRAW: 0, self.bank_code: -10000},
        )
        self.assertEqual(
            PeriodImpact.objects.filter(event_key="evt-late-fail").count(), 0,
            "a rolled-back correction left a period impact behind",
        )
        reconciliation.refresh_from_db()
        self.assertEqual(
            reconciliation.status, RECONCILIATION_RECONCILED,
            "a rolled-back correction moved a reconciled period to Needs Recheck",
        )

    # 7. A locked period blocks both competitors ----------------------------
    def test_locked_period_blocks_competing_corrections_without_posting(self):
        """Domain-boundary proof (runs in every invocation): a formally locked
        range is refused before anything is posted, for both commands."""
        reconciliation = StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 2, 1), period_end=date(2026, 3, 31),
            status=RECONCILIATION_LOCKED, reviewed_by="owner",
        )
        original = self._post_expense("evt-locked")
        refusals = []
        for reason in ("first review", "a different review"):
            with self.assertRaises(corr.LedgerCorrectionBlocked) as caught:
                corr.reverse_and_replace(
                    "evt-locked", target_revision=1,
                    replacement_lines=self._lines(
                        (EXPENSE, "debit", 6000), (DRAW, "debit", 4000),
                        (self.bank_code, "credit", 10000),
                    ),
                    actor="owner", reason=reason, economic_date=MARCH,
                )
            refusals.append(str(caught.exception))
        self._assert_single_chain(
            "evt-locked", original.entry_id, reversals=0, replacements=0, records=1,
            nets={EXPENSE: 10000, DRAW: 0, self.bank_code: -10000},
        )
        self.assertEqual(PeriodImpact.objects.filter(event_key="evt-locked").count(), 0)
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_LOCKED)

    # 8. The chain that stands after the race is still correctable ---------
    def test_the_chain_that_stands_after_the_race_repeats_and_continues(self):
        self._require_wal_file_database("the post-race replay and continuation")
        original = self._post_expense("evt-rar-replay")
        kwargs = dict(
            event_key="evt-rar-replay", target_revision=1,
            replacement_lines=self._lines(
                (EXPENSE, "debit", 6000), (DRAW, "debit", 4000),
                (self.bank_code, "credit", 10000),
            ),
            actor="owner", reason="split the purchase", economic_date=MARCH,
        )
        outcomes, evidence = self._race(
            corr.reverse_and_replace, dict(kwargs), dict(kwargs)
        )
        winner = outcomes["left"][1]
        self._assert_single_chain(
            "evt-rar-replay", original.entry_id, reversals=1, replacements=1, records=3,
            nets={EXPENSE: 6000, DRAW: 4000, self.bank_code: -10000},
        )
        self._assert_stale_writer(
            outcomes, evidence, "right", refused=False, winner_result=winner,
        )
        # The same command, run again after the race is an idempotent repeat: it
        # reports the chain that stands instead of posting another correction.
        repeat = corr.reverse_and_replace(**kwargs)
        self.assertFalse(repeat.created, "the repeat posted a second correction")
        self.assertEqual(repeat.reversal_entry_id, winner.reversal_entry_id)
        self.assertEqual(repeat.replacement_entry_id, winner.replacement_entry_id)
        self._assert_single_chain(
            "evt-rar-replay", original.entry_id, reversals=1, replacements=1, records=3,
            nets={EXPENSE: 6000, DRAW: 4000, self.bank_code: -10000},
        )
        # A new reviewed correction acts on the current revision, not on the
        # already-reversed old one, so the chain continues instead of branching.
        follow_up = corr.reverse_and_replace(
            "evt-rar-replay", target_revision=winner.revision,
            replacement_lines=self._lines(
                (EXPENSE, "debit", 5000), (DRAW, "debit", 5000),
                (self.bank_code, "credit", 10000),
            ),
            actor="owner", reason="re-reviewed the split", economic_date=MARCH,
        )
        self.assertTrue(follow_up.created)
        self._assert_single_chain(
            "evt-rar-replay", original.entry_id, reversals=1, replacements=1, records=5,
            nets={EXPENSE: 5000, DRAW: 5000, self.bank_code: -10000},
        )
        self.assertEqual(
            PeriodImpact.objects.filter(event_key="evt-rar-replay").count(), 2,
            "two corrections must record two period impacts",
        )
