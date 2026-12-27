"""M4-005 D1 remediation: one reviewed checkpoint revision per competing pair.

Controlling documents: M4_005_TICKET.md (a reviewed reanchor replaces a verified
checkpoint through explicit reversal/replacement), M0_CUTOVER_CONTRACT.md (the
checkpoint is the latest completed statement closing date and balance per tracked
account, with reviewer and source recorded), M0_POSTING_RULES.md (an economic event
posts once), M0_TECHNICAL_PLAN.md (SQLite's ``select_for_update()`` is ineffective,
so durability comes from explicit write transactions plus database uniqueness
constraints, not from a row lock).

What these tests prove is the accounting invariant, not a timing accident: two
reviewed confirmations previewed against the same checkpoint can never both post a
positive opening position. ``core.ledger_cutover.reanchor`` reads the current
checkpoint *inside* its write transaction, refuses a confirmation previewed against
a revision that no longer stands with ``CutoverConflict``, keeps an identical repeat
idempotent, and reports a database-level serialization failure as a reviewed
conflict instead of a raw database error.

The competing-writer tests use real threads with real separate database connections
against the same real database file. The deterministic pair uses a rendezvous
*inside* the command, after it has read the current checkpoint inside its own write
transaction and before it posts the revision it computed, so both transactions
genuinely hold a read snapshot that predates the other's commit. ``_race`` records
and asserts that this actually happened (own-thread connections, open transactions,
one shared database file, the journal mode those connections really report, and the
same next revision computed twice); a rendezvous only one writer reached fails the
test rather than standing in for a race. Nothing in the domain command is weakened
to make the race reproducible: the rendezvous only adds a wait at an existing call,
and the test removes it again.

Run boundary: Django's default test database is in-memory SQLite, which cannot use
WAL mode and cannot be shared as a file between separate connections. The three
competing-writer tests therefore skip with an explicit reason in a plain
``manage.py test`` run, while the eight domain-boundary tests (a stale confirmation
refused at the domain boundary and on every branch, an identical repeat idempotent,
the guided caller's revision, a locked period, backfill history untouched) run in
every invocation. The isolated file-backed run (``DJANGO_TEST_DB`` pointing at a
scratch SQLite file) is the run that supplies the race proof; a skipped race test is
never counted as evidence. Known baseline limitation, recorded here rather than
changed because it is outside this ticket and outside its file boundary:
``core.tests_m4_002.CompetingConnectionsConcurrencyTest`` predates this module and has
no file/WAL guard of its own, so its two competing-connection tests fail against an
in-memory test database while passing in the file-backed run.
"""
import os
import threading
from datetime import date

from django.db import IntegrityError, OperationalError, connections
from django.test import TransactionTestCase

from core import cutover_views as cvw
from core import ledger, ledger_cutover as cv, posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    PostingRecord,
    RECONCILIATION_LOCKED,
    StatementReconciliation,
)

AUG_2026 = date(2026, 8, 31)
SEP_2026 = date(2026, 9, 30)
OCT_2026 = date(2026, 10, 31)
REVENUE = "4000"


class CompetingCheckpointTests(TransactionTestCase):
    """Real competing writers, and stale confirmations, on one opening checkpoint.

    Two kinds of proof live here and they are kept apart honestly. The domain-boundary
    tests (a stale confirmation refused, an identical repeat idempotent, a locked
    period still blocking, backfill history untouched) run in every invocation,
    including a plain ``manage.py test`` with Django's in-memory test database. The
    three competing-writer tests need a real SQLite file in WAL mode; when the run has
    no file-backed database they skip with an explicit reason, and a skipped
    competing-writer test proves nothing about concurrency. The checkpoint record names
    which run supplied the race proof.

    These tests commit posted journal rows, so the normal TransactionTestCase
    teardown ``flush`` would collide with the posted-record immutability triggers —
    and a failed flush silently leaves one test's rows visible to the next, which is
    how a leaked checkpoint revision can masquerade as a domain result. The teardown
    therefore drops the ledger guards, flushes, and re-arms **exactly** the trigger
    definitions the migrations installed, read back from ``sqlite_master`` rather than
    copied here, so the restored guards can never be an outdated copy. The guards are
    asserted present before the drop and identical after the restore: this is test-only
    cleanup of the test database, and the production boundary stays armed for every
    other test class in the run.
    """

    GUARDED_TABLES = ("ledger_journal_entry", "ledger_journal_line", "ledger_posting_record")
    # The guards the current migrations arm (0033, 0034, 0038). If one of these is
    # missing from the test database, that is a failure: the teardown must restore the
    # real boundary, not a weaker one.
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
        # Test-only setup, mirroring core.tests_m4_002.CompetingConnectionsConcurrencyTest:
        # ask the *test* database for WAL so a second writer waits on the write lock
        # instead of failing instantly. Nothing here changes settings, apps.py, or the
        # real database; an in-memory test database simply reports a mode that is not
        # "wal", which _require_wal_file_database turns into an explicit skip.
        cursor = connections["default"].cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        self.test_database = str(connections["default"].settings_dict["NAME"])
        self.test_journal_mode = cursor.fetchone()[0]
        self.bank = FinancialAccount.objects.create(
            name="Business Checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        ledger.ensure_chart()
        self.bank_ledger = LedgerAccount.objects.get(source_account=self.bank)
        self.opening_key = f"opening::{self.bank.pk}"
        # A verified zero business balance: the current checkpoint is revision 1
        # and it carries no journal, so a positive reanchor is the branch that
        # allocates the next revision.
        cv.record_opening_position(
            account=self.bank, closing_balance_cents=0, economic_date=AUG_2026,
            source_ref={"kind": "statement", "ref": "stmt-aug-2026"}, reviewer="owner",
        )

    # Helpers ---------------------------------------------------------------
    def _counts(self):
        return (
            PostingRecord.objects.count(),
            JournalEntry.objects.count(),
            JournalLine.objects.count(),
        )

    def _net(self, ledger_account_id):
        debit = sum(
            line.amount_cents
            for line in JournalLine.objects.filter(account_id=ledger_account_id, direction="debit")
        )
        credit = sum(
            line.amount_cents
            for line in JournalLine.objects.filter(account_id=ledger_account_id, direction="credit")
        )
        return debit - credit

    def _opening_rows(self):
        return list(
            PostingRecord.objects.filter(event_key=self.opening_key).order_by("revision")
        )

    def _anchor(self):
        """The single opening checkpoint the coverage view reports for this account.

        Asserting that there is exactly one anchor keeps a leaked, missing or
        invented checkpoint from silently satisfying a later assertion: each test
        states which checkpoint it expects to be the only one standing.
        """
        anchors = cv.current_opening_anchors()
        self.assertEqual(
            len(anchors), 1,
            "expected exactly one opening checkpoint, found "
            + repr([(a["revision"], a["closing_balance_cents"]) for a in anchors]),
        )
        return anchors[0]

    def _reanchor(self, cents, on, ref, reason, *, expected_revision=None):
        return cv.reanchor(
            account=self.bank, new_anchor_date=on, new_closing_balance_cents=cents,
            reviewer="owner", reason=reason,
            source_ref={"kind": "statement", "ref": ref},
            expected_revision=expected_revision,
        )

    def _require_wal_file_database(self, purpose):
        """Skip a test that needs two real writers on one database file.

        Django's default test database (no ``DJANGO_TEST_DB``) is in-memory SQLite: it
        cannot use WAL and cannot be shared as a file between separate connections, so
        a competing-writer test run there reports a shared-cache locking artifact
        instead of the durability mechanism this ticket is about. The skip states which
        run is needed to execute the test; a skipped competing-writer test is never
        counted as race proof, and the domain-boundary tests in this class do not skip.
        """
        if self.test_journal_mode != "wal" or not os.path.isfile(self.test_database):
            self.skipTest(
                f"{purpose} needs two real writers on one SQLite file; this run's test "
                f"database is {self.test_database!r} reporting journal_mode="
                f"{self.test_journal_mode!r}. Run with DJANGO_TEST_DB set to an isolated "
                "SQLite file to execute it. A skip is not evidence about concurrency."
            )

    def _race(self, left, right):
        """Run two reanchor commands in two threads on two real, separate
        connections to the same database file, and prove they overlapped.

        The collision is only claimed when the evidence says it happened:

        * each writer used its own connection object, created by and owned by its
          own thread, to the same real database file (not an in-memory database);
        * both writers reached the rendezvous *after* reading the current checkpoint
          inside their own open write transaction and *before* posting the revision
          they computed, each with autocommit off;
        * both writers computed the same next revision, which is the double-post
          this ticket must prevent;
        * the journal mode actually reported by those connections is recorded, so
          the concurrency claim rests on the observed mode, not on an assumption.

        The rendezvous is a two-party barrier with no fallback, and each writer's
        arrival is recorded in its own evidence row. If only one writer arrives the
        barrier breaks, that writer's row is recorded as ``broken``, and this test
        fails instead of reporting a race it did not reproduce.
        """
        barrier = threading.Barrier(2, timeout=15)
        evidence = {}
        outcomes = {}
        original = cv._next_revision
        main_connection = connections["default"]
        main_ident = threading.get_ident()

        def rendezvous_next_revision(event_key, using):
            value = original(event_key, using)
            conn = connections["default"]
            row = {
                "connection_id": id(conn),
                "thread_ident": threading.get_ident(),
                "own_thread_connection": conn._thread_ident == threading.get_ident(),
                "open_transaction": not conn.get_autocommit() and conn.in_atomic_block,
                "database": str(conn.settings_dict["NAME"]),
                "journal_mode": conn.cursor().execute("PRAGMA journal_mode").fetchone()[0],
                "event_key": event_key,
                "next_revision": value,
            }
            try:
                barrier.wait()  # no fallback: both writers must arrive
                row["rendezvous"] = "arrived"
            except threading.BrokenBarrierError:
                row["rendezvous"] = "broken"
            evidence[threading.current_thread().name] = row
            return value

        def run(label, kwargs):
            try:
                outcomes[label] = ("posted", cv.reanchor(**kwargs))
            except BaseException as exc:  # recorded for the assertions below
                outcomes[label] = ("refused", exc)
            finally:
                connections["default"].close()

        cv._next_revision = rendezvous_next_revision
        threads = [
            threading.Thread(target=run, args=("left", left), name="reanchor-left"),
            threading.Thread(target=run, args=("right", right), name="reanchor-right"),
        ]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=90)
        finally:
            cv._next_revision = original

        self.assertFalse(any(thread.is_alive() for thread in threads), "a writer hung")
        self.assertEqual(len(outcomes), 2)
        # --- the race was really reproduced -----------------------------------
        self.assertEqual(
            len(evidence), 2,
            "both writers must reach the snapshot rendezvous inside their own write "
            "transaction; a rendezvous that only one writer reached proves nothing",
        )
        rows = list(evidence.values())
        self.assertTrue(all(row["own_thread_connection"] for row in rows), rows)
        self.assertTrue(all(row["open_transaction"] for row in rows), rows)
        self.assertEqual(len({row["connection_id"] for row in rows}), 2, rows)
        self.assertNotIn(id(main_connection), {row["connection_id"] for row in rows}, rows)
        self.assertNotIn(main_ident, {row["thread_ident"] for row in rows}, rows)
        databases = {row["database"] for row in rows}
        self.assertEqual(len(databases), 1, rows)
        database = databases.pop()
        self.assertNotEqual(database, ":memory:", "an in-memory database cannot be shared")
        self.assertTrue(os.path.isfile(database), f"{database} is not a real database file")
        modes = {row["journal_mode"] for row in rows}
        self.assertEqual(len(modes), 1, rows)
        self.assertEqual(modes, {"wal"}, f"observed journal mode: {modes}")
        self.assertEqual(len({row["event_key"] for row in rows}), 1, rows)
        self.assertEqual(
            len({row["next_revision"] for row in rows}), 1,
            f"both writers must compute the same next revision: {rows}",
        )
        for row in rows:
            self.assertEqual(
                row["rendezvous"], "arrived",
                f"the snapshot rendezvous did not synchronize both writers "
                f"({row['rendezvous']}); this test did not reproduce competing writers: {rows}",
            )
        for _, exc in outcomes.values():
            self.assertNotIsInstance(
                exc, threading.BrokenBarrierError,
                "the snapshot rendezvous failed instead of reproducing competing writers",
            )
        return outcomes

    # 1. Changed facts, one previewed checkpoint ---------------------------
    def test_two_competing_confirmations_of_one_previewed_checkpoint_post_once(self):
        self._require_wal_file_database("the competing changed-facts race")
        left = dict(
            account=self.bank, new_anchor_date=SEP_2026, new_closing_balance_cents=80000,
            reviewer="owner", reason="statement re-read",
            source_ref={"kind": "statement", "ref": "stmt-sep-2026"}, expected_revision=1,
        )
        right = dict(
            account=self.bank, new_anchor_date=SEP_2026, new_closing_balance_cents=90000,
            reviewer="owner", reason="a competing statement re-read",
            source_ref={"kind": "statement", "ref": "stmt-sep-2026-competitor"},
            expected_revision=1,
        )
        outcomes = self._race(left, right)
        posted = [value for kind, value in outcomes.values() if kind == "posted"]
        refused = [value for kind, value in outcomes.values() if kind == "refused"]
        self.assertEqual(len(posted), 1, "exactly one writer may post")
        self.assertEqual(len(refused), 1, "the competing writer must be refused")
        # The refusal is a reviewed domain outcome, never a raw database error.
        self.assertIsInstance(refused[0], (cv.CutoverError, posting.PostingError))
        self.assertNotIsInstance(refused[0], (OperationalError, IntegrityError))

        winner = posted[0]
        self.assertTrue(winner.created)
        self.assertEqual(winner.revision, 2)
        # The opening lineage holds exactly the zero checkpoint and one new one.
        self.assertEqual([r.revision for r in self._opening_rows()], [1, 2])
        # Exactly one opening journal entry exists: no doubled opening position.
        self.assertEqual(JournalEntry.objects.filter(entry_type="opening").count(), 1)
        self.assertEqual(self._net(self.bank_ledger.pk), winner.closing_balance_cents)
        anchor = self._anchor()
        self.assertEqual(anchor["revision"], 2)
        self.assertEqual(anchor["closing_balance_cents"], winner.closing_balance_cents)
        self.assertEqual(anchor["economic_date"], SEP_2026)
        # Nothing else was invented: the ledger stays balanced.
        diagnostic = cv.trial_balance()
        self.assertTrue(diagnostic["balanced"])

    # 2. Identical facts under real competition ----------------------------
    def test_competing_identical_confirmations_record_the_checkpoint_once(self):
        self._require_wal_file_database("the competing identical-facts race")
        left = dict(
            account=self.bank, new_anchor_date=SEP_2026, new_closing_balance_cents=80000,
            reviewer="owner", reason="statement re-read",
            source_ref={"kind": "statement", "ref": "stmt-sep-2026"}, expected_revision=1,
        )
        right = dict(left, reason="the same confirmation submitted twice")
        outcomes = self._race(left, right)
        posted = [value for kind, value in outcomes.values() if kind == "posted"]
        refused = [value for kind, value in outcomes.values() if kind == "refused"]
        # At most one writer created the revision; the other either reports the
        # checkpoint that already stands or is refused.
        self.assertLessEqual(sum(1 for result in posted if result.created), 1)
        for exc in refused:
            self.assertIsInstance(exc, (cv.CutoverError, posting.PostingError))
            self.assertNotIsInstance(exc, (OperationalError, IntegrityError))
        self.assertEqual([r.revision for r in self._opening_rows()], [1, 2])
        self.assertEqual(JournalEntry.objects.filter(entry_type="opening").count(), 1)
        self.assertEqual(self._net(self.bank_ledger.pk), 80000)
        self.assertEqual(self._anchor()["revision"], 2)

    # 3. Unbound callers still cannot double one revision ------------------
    def test_the_event_revision_constraint_backstops_an_unbound_writer(self):
        # Without an expected revision the stale-check is unavailable, which is why
        # the guided UI always supplies one (see the guided UI suite). The durable
        # guard is still the (event_key, revision) uniqueness plus SQLite's refusal
        # of a write whose read snapshot is stale: two racing writers computed the
        # same next revision, so only one could post it.
        self._require_wal_file_database("the unbound-writer revision-constraint race")
        left = dict(
            account=self.bank, new_anchor_date=SEP_2026, new_closing_balance_cents=80000,
            reviewer="owner", reason="statement re-read",
            source_ref={"kind": "statement", "ref": "stmt-sep-2026"},
        )
        right = dict(
            left, new_closing_balance_cents=90000,
            reason="competing re-read", source_ref={"kind": "statement", "ref": "stmt-sep-b"},
        )
        outcomes = self._race(left, right)
        posted = [value for kind, value in outcomes.values() if kind == "posted"]
        refused = [value for kind, value in outcomes.values() if kind == "refused"]
        self.assertEqual(len(posted), 1)
        self.assertEqual(len(refused), 1)
        self.assertIsInstance(refused[0], (cv.CutoverError, posting.PostingError))
        self.assertNotIsInstance(refused[0], (OperationalError, IntegrityError))
        self.assertEqual([r.revision for r in self._opening_rows()], [1, 2])
        self.assertEqual(JournalEntry.objects.filter(entry_type="opening").count(), 1)
        self.assertEqual(self._net(self.bank_ledger.pk), posted[0].closing_balance_cents)

    # 4. A stale confirmation is refused at the domain boundary ------------
    def test_a_confirmation_previewed_against_an_older_checkpoint_is_refused(self):
        first = self._reanchor(80000, SEP_2026, "stmt-sep-2026", "statement re-read", expected_revision=1)
        self.assertTrue(first.created)
        self.assertEqual(first.revision, 2)
        before = self._counts()

        with self.assertRaises(cv.CutoverConflict) as caught:
            self._reanchor(
                95000, OCT_2026, "stmt-oct-2026", "stale confirmation", expected_revision=1
            )
        message = str(caught.exception)
        self.assertIn("revision 2", message)
        self.assertIn("revision 1", message)
        self.assertIn("Nothing was posted", message)
        self.assertEqual(self._counts(), before)
        self.assertEqual([r.revision for r in self._opening_rows()], [1, 2])
        self.assertEqual(self._net(self.bank_ledger.pk), 80000)
        anchor = self._anchor()
        self.assertEqual(anchor["revision"], 2)
        self.assertEqual(anchor["closing_balance_cents"], 80000)

    # 5. The guided caller carries the previewed revision into the domain --
    def test_the_guided_command_passes_the_previewed_revision_to_the_domain(self):
        self._reanchor(80000, SEP_2026, "stmt-sep-2026", "statement re-read", expected_revision=1)
        before = self._counts()
        facts = {
            "account": self.bank, "closing_date": OCT_2026, "closing_balance_cents": 95000,
            "source_ref": "stmt-oct-2026", "reason": "preview produced at revision 1",
        }
        with self.assertRaises(cv.CutoverConflict):
            cvw._execute(
                mode="reanchor", account=self.bank, facts=facts, actor="owner",
                expected_revision=1,
            )
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._anchor()["revision"], 2)
        # The same command, previewed against the revision that now stands, works.
        fresh = cvw._execute(
            mode="reanchor", account=self.bank, facts=facts, actor="owner",
            expected_revision=2,
        )
        self.assertTrue(fresh.created)
        # A nonzero correction retains both halves of the audited change: the
        # reversal of the superseded opening (revision 3) and the replacement
        # checkpoint (revision 4). The command reports the revision that now stands
        # as the verified checkpoint, which is the replacement, not the reversal.
        self.assertEqual(fresh.revision, 4)
        chain = self._opening_rows()
        self.assertEqual([r.revision for r in chain], [1, 2, 3, 4])
        self.assertEqual(
            [r.entry.entry_type if r.entry is not None else None for r in chain],
            [None, "opening", "reversal", "correction"],
        )
        self.assertEqual(self._net(self.bank_ledger.pk), 95000)
        self.assertEqual(self._anchor()["revision"], 4)
        self.assertEqual(self._anchor()["closing_balance_cents"], 95000)

    # 6. An identical repeat stays idempotent after the revision moved -----
    def test_an_identical_repeat_of_the_checkpoint_that_stands_posts_nothing(self):
        self._reanchor(80000, SEP_2026, "stmt-sep-2026", "statement re-read", expected_revision=1)
        before = self._counts()
        again = self._reanchor(
            80000, SEP_2026, "stmt-sep-2026", "submitted twice", expected_revision=1
        )
        self.assertFalse(again.created)
        self.assertEqual(again.revision, 2)
        self.assertEqual(self._counts(), before)
        self.assertEqual([r.revision for r in self._opening_rows()], [1, 2])
        self.assertEqual(self._net(self.bank_ledger.pk), 80000)

    # 7. Every reanchor branch refuses a stale confirmation ----------------
    def test_a_stale_confirmation_is_refused_on_every_reanchor_branch(self):
        # zero -> positive produced revision 2 (a posted opening).
        self._reanchor(80000, SEP_2026, "stmt-sep-2026", "statement re-read", expected_revision=1)
        for label, cents, ref in (
            ("positive -> zero", 0, "stmt-oct-zero"),
            ("positive -> positive", 60000, "stmt-oct-balance"),
        ):
            before = self._counts()
            with self.assertRaises(cv.CutoverConflict):
                self._reanchor(cents, OCT_2026, ref, f"stale {label}", expected_revision=1)
            self.assertEqual(self._counts(), before, label)
            self.assertEqual(self._net(self.bank_ledger.pk), 80000, label)

        # positive -> zero retains both halves of the audited change: the reversal
        # of the superseded opening (revision 3) and the verified zero no-post
        # decision (revision 4). The checkpoint that stands is the decision.
        zero = self._reanchor(0, OCT_2026, "stmt-oct-zero", "verified zero balance", expected_revision=2)
        self.assertTrue(zero.created)
        self.assertFalse(zero.has_journal)
        self.assertEqual(zero.revision, 4)
        chain = self._opening_rows()
        self.assertEqual([r.revision for r in chain], [1, 2, 3, 4])
        self.assertEqual(
            [r.entry.entry_type if r.entry is not None else None for r in chain],
            [None, "opening", "reversal", None],
        )
        self.assertEqual(self._net(self.bank_ledger.pk), 0)
        before = self._counts()
        with self.assertRaises(cv.CutoverConflict):
            self._reanchor(0, date(2026, 11, 30), "stmt-nov-zero", "stale zero -> zero", expected_revision=2)
        self.assertEqual(self._counts(), before)
        self.assertEqual([r.revision for r in self._opening_rows()], [1, 2, 3, 4])
        self.assertEqual(self._anchor()["revision"], 4)
        # The same zero re-verification, previewed against the checkpoint that
        # actually stands, is accepted on this branch too: the refusal above was
        # staleness, not the branch. It adds one further no-post revision and no
        # journal line, and the reversed opening stays reversed.
        current = self._reanchor(0, date(2026, 11, 30), "stmt-nov-zero", "zero re-verified", expected_revision=4)
        self.assertTrue(current.created)
        self.assertFalse(current.has_journal)
        self.assertEqual(current.revision, 5)
        self.assertEqual(self._net(self.bank_ledger.pk), 0)
        self.assertEqual(self._anchor()["revision"], 5)
        self.assertEqual(JournalEntry.objects.filter(entry_type="reversal").count(), 1)

    # 8. A refused stale confirmation leaves backfill history untouched ----
    def test_a_refused_stale_confirmation_leaves_bridge_and_history_unchanged(self):
        cv.record_backfill_batch(
            account=self.bank, anchor_date=AUG_2026, batch_key="bf-2026",
            items=[{
                "event_key": "recv-200",
                "economic_date": date(2026, 2, 15),
                "reason": "reviewed earlier receipt",
                "source_ref": {"kind": "invoice", "ref": "inv-200"},
                "lines": [
                    {"account_id": self.bank_ledger.pk, "direction": "debit", "amount_cents": 20000},
                    {"account_id": LedgerAccount.objects.get(code=REVENUE).pk, "direction": "credit", "amount_cents": 20000},
                ],
            }],
            reviewer="owner",
        )
        self._reanchor(80000, SEP_2026, "stmt-sep-2026", "statement re-read", expected_revision=1)
        before = self._counts()
        bridge = JournalEntry.objects.get(entry_type="bridge")
        with self.assertRaises(cv.CutoverConflict):
            self._reanchor(
                0, date(2026, 12, 31), "stmt-dec-2026", "stale zero reanchor", expected_revision=1
            )
        self.assertEqual(self._counts(), before)
        self.assertFalse(
            JournalEntry.objects.filter(reverses_id=bridge.pk, entry_type="reversal").exists()
        )
        self.assertFalse(JournalEntry.objects.filter(entry_type="reversal").exists())
        self.assertEqual(self._net(self.bank_ledger.pk), 80000)
        self.assertEqual(self._anchor()["revision"], 2)

    # 9. An unusable expected revision is refused before anything is read --
    def test_an_unusable_expected_revision_is_refused(self):
        before = self._counts()
        for bad in (0, -1, "2", True, 1.0):
            with self.assertRaises(cv.CutoverError):
                self._reanchor(80000, SEP_2026, "stmt-sep-2026", "bad revision", expected_revision=bad)
        self.assertEqual(self._counts(), before)
        self.assertEqual([r.revision for r in self._opening_rows()], [1])

    # 10. A locked period still blocks a current confirmation --------------
    def test_a_locked_period_still_blocks_a_currently_previewed_confirmation(self):
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 9, 1), period_end=SEP_2026,
            status=RECONCILIATION_LOCKED, reviewed_by="owner",
        )
        before = self._counts()
        with self.assertRaises(cv.CutoverBlocked):
            self._reanchor(80000, SEP_2026, "stmt-sep-2026", "locked period", expected_revision=1)
        self.assertEqual(self._counts(), before)
        self.assertEqual([r.revision for r in self._opening_rows()], [1])

    # 11. A stale confirmation against a locked period is refused too ------
    def test_a_stale_confirmation_is_refused_even_when_a_period_is_locked(self):
        self._reanchor(80000, SEP_2026, "stmt-sep-2026", "statement re-read", expected_revision=1)
        StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 10, 1), period_end=OCT_2026,
            status=RECONCILIATION_LOCKED, reviewed_by="owner",
        )
        before = self._counts()
        with self.assertRaises(cv.CutoverConflict):
            self._reanchor(95000, OCT_2026, "stmt-oct-2026", "stale confirmation", expected_revision=1)
        self.assertEqual(self._counts(), before)
        self.assertEqual(self._anchor()["revision"], 2)
