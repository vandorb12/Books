"""M4 C0: execution-boundary source freshness for both guided checkpoint commands.

Controlling documents: M4_EXECUTION_PLAN.md (C0 package), M4_005_TICKET.md and
M4_002_TICKET.md invariants (a previewed confirmation posts exactly what was
reviewed, or refuses with nothing recorded), M0_POSTING_RULES.md (an economic
event posts once), M0_ACCEPTANCE.md (a refusal leaves no partial state),
M0_CUTOVER_CONTRACT.md (the reviewed checkpoint facts and their source).

The defect promoted here (data/orchestration/m4-refocus/review_preview_boundary.py
and c0-boundary.log at 6f52f8a): on a fresh unseeded book a business opening was
previewed; the account row then changed business->personal after the view's
signature/payload comparison and immediately before the domain call. The command
trusted the cached account object and recorded a different no-post checkpoint
plus chart rows instead of refusing. The fix is the shared domain seam
``core.ledger_cutover._require_previewed_source``: both guided commands re-read
the account row and its ledger link fresh inside their own write transaction,
before any chart row or posting exists, and refuse with ``CutoverConflict`` when
the previewed identity (ownership, account type, currency, ledger link id/code/
role) no longer matches. The guided confirmation carries the identity from the
server-signed preview payload, never a re-read of the account at confirm time.

Proven here at the domain boundary — not only through a stale-before-confirm
page test:

* initial opening and reanchor each refuse a post-preview account change with
  zero chart, entry, posting, evidence and period-impact residue (fresh unseeded
  book and checkpointed book);
* every effect-determining fact is covered: ownership, account type, currency,
  ledger link identity, and a deleted account row (typed refusal, no unhandled
  error);
* the refusal is typed ``CutoverConflict``/``CutoverNotFound`` and the guided
  page reports it as "Nothing was recorded";
* an exact repeat of the reviewed checkpoint stays an idempotent no-op;
* direct service callers that pass no previewed identity keep accepted behavior
  (personal no-post decision; personal reanchor stays CutoverBlocked).

Database contention after the fresh read is a guided refusal on both commands
(C0-F1): after rollback each translates only the recognised SQLite conditions
from ``core.db_conflicts`` — a stale-snapshot SQLITE_BUSY/"database is locked"
and the (event_key, revision) collision — into ``CutoverConflict`` with a
fresh-preview instruction, an identical committed repeat answers idempotently
(``created=False``), and every unrelated operational or integrity failure
propagates unchanged, never relabelled as a race.
"""

import datetime

from unittest.mock import patch

from django.db import IntegrityError, OperationalError

from core import cutover_views
from core import ledger_cutover as cv
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_SAVINGS,
    FinancialAccount,
    JournalEntry,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PostingRecord,
)
from core.tests_m4_005_ui_preview import PreviewFixture

AUG_2026 = datetime.date(2026, 8, 31)
OCT_2026 = datetime.date(2026, 10, 1)


class BoundaryFixture(PreviewFixture):
    """Preview scaffolding plus the signed-preview identity the domain must enforce."""

    def _previewed_identity(self, data):
        """(identity, token) from one real guided preview of these facts."""
        _html, token = self._preview(data)
        payload = cutover_views._submitted_preview(token)
        self.assertIsNotNone(payload, "the fixture preview must be signed")
        return cutover_views._previewed_source_identity(payload), token

    def _assert_zero_residue(self, before):
        self.assertEqual(self._counts(), before, "a refused command must leave no ledger residue")


class InitialOpeningBoundaryTest(BoundaryFixture):
    """The promoted defect case and its fact-by-fact generalization, initial opening."""

    seed_chart = False

    # 1. The exact reproduction: a business->personal flip after the view's payload
    #    comparison and immediately before the domain call is refused, zero residue.
    def test_promoted_case_post_view_ownership_flip_refuses_first_opening(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-statement")
        _html, token = self._preview(data)
        before = self._counts()
        self.assertEqual(before["linked_ledgers"], 0)  # fresh book: no ledger link yet
        original = cv.record_opening_position

        def flip_after_view_check(**kwargs):
            # The row changes after the view has already compared the signed
            # payload: exactly the window the cached ORM object used to hide.
            FinancialAccount.objects.filter(pk=self.bank.pk).update(
                ownership=OWNERSHIP_PERSONAL
            )
            return original(**kwargs)

        with patch.object(cv, "record_opening_position", side_effect=flip_after_view_check):
            response = self._confirm(data, token)
        messages = self._messages(response)
        self.assertIn("Nothing was recorded", messages)
        self.assertIn("changed after the preview", messages)
        self._assert_zero_residue(before)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertEqual(JournalEntry.objects.count(), 0)

    # 2. Domain boundary: every effect-determining fact is checked against the
    #    signed preview identity, with a deliberately stale cached account object.
    def test_domain_guard_refuses_each_changed_source_fact(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-facts")
        identity, _token = self._previewed_identity(data)

        def attempt():
            # self.bank is the cached (stale) object: its attributes still say
            # business/checking/USD. The guard must read the row, not the cache.
            return cv.record_opening_position(
                account=self.bank,
                closing_balance_cents=100000,
                economic_date=AUG_2026,
                source_ref={"kind": "statement", "ref": "boundary-facts"},
                reviewer="owner",
                expected_source_identity=identity,
            )

        before = self._counts()
        mutations = [
            ("ownership", {"ownership": OWNERSHIP_PERSONAL}, {"ownership": OWNERSHIP_BUSINESS}),
            ("account type", {"account_type": ACCOUNT_TYPE_SAVINGS}, {"account_type": ACCOUNT_TYPE_CHECKING}),
            ("currency", {"currency": "EUR"}, {"currency": "USD"}),
        ]
        for label, mutate, restore in mutations:
            FinancialAccount.objects.filter(pk=self.bank.pk).update(**mutate)
            with self.subTest(fact=label):
                with self.assertRaises(cv.CutoverConflict) as caught:
                    attempt()
                self.assertIn("changed after the preview", str(caught.exception))
                self._assert_zero_residue(before)
            FinancialAccount.objects.filter(pk=self.bank.pk).update(**restore)

        # Ledger link identity: the preview saw no linked ledger account.
        link = LedgerAccount.objects.create(
            code="TEST-LINK-9999", label="Test link", category="asset", role="other",
            source_account=self.bank,
        )
        try:
            with_link = self._counts()  # baseline includes the deliberate link row
            with self.assertRaises(cv.CutoverConflict) as caught:
                attempt()
            self.assertIn("changed after the preview", str(caught.exception))
            self._assert_zero_residue(with_link)
        finally:
            link.delete()

    # 3. A deleted account row is a typed refusal, not an unhandled error.
    def test_deleted_account_refuses_typed_with_zero_residue(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-deleted")
        identity, _token = self._previewed_identity(data)
        before = self._counts()
        pk = self.bank.pk
        FinancialAccount.objects.filter(pk=pk).delete()
        with self.assertRaises(cv.CutoverNotFound) as caught:
            cv.record_opening_position(
                account=self.bank,
                closing_balance_cents=100000,
                economic_date=AUG_2026,
                source_ref={"kind": "statement", "ref": "boundary-deleted"},
                reviewer="owner",
                expected_source_identity=identity,
            )
        self.assertIn("no longer exists", str(caught.exception))
        self._assert_zero_residue(before)

    # 4. Exact duplicate retry stays accepted: identical reviewed facts confirm
    #    once, and an identical guided replay posts nothing again.
    def test_exact_repeat_of_reviewed_opening_stays_idempotent(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-repeat")
        _html, token = self._preview(data)
        response = self._confirm(data, token)
        self.assertIn("Recorded the reviewed", self._messages(response))
        after_first = self._counts()
        self.assertGreater(after_first["postings"], 0)

        _html2, token2 = self._preview(data)
        response2 = self._confirm(data, token2)
        self.assertIn("already has exactly this verified checkpoint", self._messages(response2))
        self.assertEqual(self._counts(), after_first)


class ReanchorBoundaryTest(BoundaryFixture):
    """The same guard on the reanchor command, on a book with a posted checkpoint."""

    seed_chart = True

    def _checkpoint_bank(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-base")
        _html, token = self._preview(data)
        response = self._confirm(data, token)
        self.assertIn("Recorded the reviewed", self._messages(response))

    # 5. Domain boundary: ownership flips to personal after the reanchor preview;
    #    the command refuses before charting, resolving the ledger account, or
    #    posting, and the standing checkpoint is untouched.
    def test_reanchor_refuses_post_preview_ownership_change_checkpoint_intact(self):
        self._checkpoint_bank()
        data = self._data(self.bank, "2026-10-01", "1200.00", "boundary-reanchor", reason="reverified statement")
        identity, _token = self._previewed_identity(data)
        before = self._counts()
        FinancialAccount.objects.filter(pk=self.bank.pk).update(ownership=OWNERSHIP_PERSONAL)
        with self.assertRaises(cv.CutoverConflict) as caught:
            cv.reanchor(
                account=self.bank,  # cached object still claims business ownership
                new_anchor_date=OCT_2026,
                new_closing_balance_cents=120000,
                reviewer="owner",
                reason="reverified statement",
                source_ref={"kind": "statement", "ref": "boundary-reanchor"},
                expected_revision=1,
                expected_source_identity=identity,
            )
        self.assertIn("changed after the preview", str(caught.exception))
        self._assert_zero_residue(before)
        state = cv.current_checkpoint_state(self.bank)
        self.assertEqual(state["revision"], 1)
        self.assertEqual(state["closing_balance_cents"], 100000)

    # 6. Guided path: the flip lands after the view's payload comparison and
    #    before the domain call; the page reports the typed refusal, the
    #    checkpoint and every count stand unchanged, and no plan fingerprint is
    #    needed for this refusal (the identity guard runs first).
    def test_guided_reanchor_post_comparison_flip_refuses(self):
        self._checkpoint_bank()
        data = self._data(self.bank, "2026-10-01", "1200.00", "boundary-guided", reason="reverified statement")
        _html, token = self._preview(data)
        before = self._counts()
        original = cv.reanchor

        def flip_after_view_check(**kwargs):
            FinancialAccount.objects.filter(pk=self.bank.pk).update(
                ownership=OWNERSHIP_PERSONAL
            )
            return original(**kwargs)

        with patch.object(cv, "reanchor", side_effect=flip_after_view_check):
            response = self._confirm(data, token)
        messages = self._messages(response)
        self.assertIn("Nothing was recorded", messages)
        self.assertIn("changed after the preview", messages)
        self._assert_zero_residue(before)
        state = cv.current_checkpoint_state(self.bank)
        self.assertEqual(state["revision"], 1)


class BusyPathTranslationTest(BoundaryFixture):
    """C0-F1: contention after the fresh source read is a typed guided refusal,
    never an unhandled error — and only genuine contention is translated."""

    seed_chart = False

    # 7. The Codex fault injection: SQLite "database is locked" raised at
    #    ledger.ensure_chart after the source guard passes. The page reports the
    #    refusal and nothing is recorded.
    def test_busy_after_source_check_is_guided_refusal_via_page(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-busy")
        _html, token = self._preview(data)
        before = self._counts()
        with patch.object(cv.ledger, "ensure_chart",
                          side_effect=OperationalError("database is locked")):
            response = self._confirm(data, token)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Nothing was recorded", self._messages(response))
        self.assertIn("preview again", self._messages(response))
        self._assert_zero_residue(before)

    # 8. Same injection at the domain boundary: typed CutoverConflict, zero residue.
    def test_busy_at_domain_boundary_refuses_typed_with_zero_residue(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-busy-domain")
        identity, _token = self._previewed_identity(data)
        before = self._counts()
        with patch.object(cv.ledger, "ensure_chart",
                          side_effect=OperationalError("database is locked")):
            with self.assertRaises(cv.CutoverConflict) as caught:
                cv.record_opening_position(
                    account=self.bank,
                    closing_balance_cents=100000,
                    economic_date=AUG_2026,
                    source_ref={"kind": "statement", "ref": "boundary-busy-domain"},
                    reviewer="owner",
                    expected_source_identity=identity,
                )
        self.assertIn("preview again", str(caught.exception))
        self._assert_zero_residue(before)

    # 9. A revision collision whose committed checkpoint is exactly these reviewed
    #    facts answers idempotently, not as a conflict.
    def test_collision_with_identical_committed_checkpoint_replays_idempotently(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-collision")
        _html, token = self._preview(data)
        response = self._confirm(data, token)
        self.assertIn("Recorded the reviewed", self._messages(response))
        committed = self._counts()
        identity, _token2 = self._previewed_identity(data)
        collision = IntegrityError(
            "UNIQUE constraint failed: ledger_posting_record.event_key, ledger_posting_record.revision"
        )
        with patch.object(cv.posting, "post_event", side_effect=collision):
            result = cv.record_opening_position(
                account=self.bank,
                closing_balance_cents=100000,
                economic_date=AUG_2026,
                source_ref={"kind": "statement", "ref": "boundary-collision"},
                reviewer="owner",
                expected_source_identity=identity,
            )
        self.assertFalse(result.created)  # the checkpoint that stands is the answer
        self._assert_zero_residue(committed)

    # 10-11. Unrelated database failures are never dressed up as a race.
    def test_unrelated_operational_error_propagates_unchanged(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-unrelated-op")
        identity, _token = self._previewed_identity(data)
        before = self._counts()
        with patch.object(cv.ledger, "ensure_chart",
                          side_effect=OperationalError("no such table: bogus_table")):
            with self.assertRaises(OperationalError):
                cv.record_opening_position(
                    account=self.bank,
                    closing_balance_cents=100000,
                    economic_date=AUG_2026,
                    source_ref={"kind": "statement", "ref": "boundary-unrelated-op"},
                    reviewer="owner",
                    expected_source_identity=identity,
                )
        self._assert_zero_residue(before)

    def test_unrelated_integrity_error_propagates_unchanged(self):
        data = self._data(self.bank, "2026-08-31", "1000.00", "boundary-unrelated-int")
        identity, _token = self._previewed_identity(data)
        before = self._counts()
        with patch.object(cv.ledger, "ensure_chart",
                          side_effect=IntegrityError("UNIQUE constraint failed: some_other_table.column")):
            with self.assertRaises(IntegrityError):
                cv.record_opening_position(
                    account=self.bank,
                    closing_balance_cents=100000,
                    economic_date=AUG_2026,
                    source_ref={"kind": "statement", "ref": "boundary-unrelated-int"},
                    reviewer="owner",
                    expected_source_identity=identity,
                )
        self._assert_zero_residue(before)


class DirectCallerCompatibilityTest(BoundaryFixture):
    """Existing no-preview service callers keep the accepted behavior."""

    seed_chart = True

    def test_personal_no_post_decision_still_records_without_identity(self):
        before = self._counts()
        cv.record_opening_position(
            account=self.personal,
            closing_balance_cents=50000,
            economic_date=AUG_2026,
            source_ref={"kind": "statement", "ref": "direct-personal"},
            reviewer="owner",
        )
        counts = self._counts()
        self.assertEqual(counts["entries"], before["entries"])  # no business entry
        self.assertEqual(counts["linked_ledgers"], before["linked_ledgers"])
        state = cv.current_checkpoint_state(self.personal)
        self.assertIsNotNone(state)  # the register checkpoint itself stands
        self.assertEqual(state["closing_balance_cents"], 50000)

    def test_personal_reanchor_without_identity_stays_blocked(self):
        with self.assertRaises(cv.CutoverBlocked):
            cv.reanchor(
                account=self.personal,
                new_anchor_date=OCT_2026,
                new_closing_balance_cents=10000,
                reviewer="owner",
                reason="attempt",
                source_ref={"kind": "statement", "ref": "direct-blocked"},
            )
