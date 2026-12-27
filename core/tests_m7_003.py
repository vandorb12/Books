"""M7-003 (slice A): close readiness, the owner month signoff, and derived
Needs Recheck — tested through the accepted M6/M7 services.

Controlling contracts: ``M7_003_TICKET.md`` (owner-only Mark month reviewed
with immutable successive decisions; readiness revalidated on submit; Needs
Recheck derived from relevant later corrections or backfill; the action
records the review without posting or formally locking), ``M7_ROADMAP.md``
§Resolve before the affected slice starts (the accepted month-end signoff:
unpaid invoices, unbilled work and missing optional receipts remain follow-up
items; a later correction or backfill that affects the reviewed month changes
its effective status while the prior signoff stays inspectable; reviewing
again appends a new signoff), ``M0_REPORTS.md`` §Common controls and close
behavior (the blocker/follow-up split), and ``M0_ACCOUNTING_CONTRACT.md``
§Corrections and closed periods.

The fixture is ``LedgerBookTestBase`` — the shared synthetic book with April
and May reconciled through the accepted M6 confirmation, the walkthrough
correction reconfirmed — plus a companion billing layer (a confirmed April
work week allocated to a finalized, submitted, unpaid invoice, and one
confirmed week left unbilled). The unpaid invoice and the unbilled week are
exactly the ticket's disclosure case: they must appear as follow-ups and must
never block the signoff.

Covered here:
* readiness classification: an unresolved register row, an unreviewed capture
  or a stored Needs-Recheck period are close blockers; the unpaid invoice,
  the unbilled week, and captures with no receipt file are disclosed
  follow-ups that leave the month signable; a personal register with no
  business activity in the window is disclosed, never a blocker;
* the signoff command: revalidates readiness at submit (a blocker present at
  submit refuses even when the preview was clean), refuses a stale preview
  digest, records reviewer/time/month/reason plus the exact readiness facts,
  and writes nothing outside the ``MonthReview`` row — no journal entry or
  line, no posting record, no PeriodImpact, no reconciliation change;
* idempotency and competing decisions: an exact retry of the same request
  returns the recorded review; a changed payload under the same request id is
  refused; a second request for a month already current against the same
  readiness facts is refused as a competing decision; two real threads racing
  one signoff leave exactly one revision standing and the loser refused;
* derived Needs Recheck: a later correction, a reconciliation flip, newly
  posted April activity, a newly imported undecided register row, or a later
  backfilled source flips the effective status while every prior signoff
  stays inspectable; a balance-only reanchor entry inside the month names
  its impact and flip, never "new activity";
* appending, never editing: reviewing again after the flip resolves appends
  revision 2; the recorded rows refuse edit and delete;
* the contracted as-of receivables aging read (M7-003 independent review): a
  later-dated application never reduces an earlier as-of balance — the same
  invoice is read at April, May and June — a partial payment and a
  credit-funded application arrive on their own recorded dates, a reversal
  counts only from the date it was recorded, retraction and void history are
  read from recorded timestamps, an invoice submitted after the as-of date is
  awaiting submission rather than aged, a legacy archive reviewed after it is a
  gap then, and any fact the record genuinely cannot date is disclosed in
  ``unsupported_history`` instead of given an invented date. On its own date the
  as-of read reproduces the accepted current Receivables projection exactly.

Boundary: no formal period lock (the lock policy remains OPEN, M4-PERIOD-001),
no tax certification, no notification delivery, and no institution-compatibility
claim. The operational report pages and the month-review page are exercised here
through their real URLs: every operational page is proven read-only and
login-gated, and the month page's confirm POST is proven to record the signoff
and refuse every blocked, stale, malformed or competing attempt without writing
anything else.
"""

from __future__ import annotations

import datetime
import os
import threading
import uuid
from decimal import Decimal
from unittest import mock

from django.contrib.auth.models import User
from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from core import finalize as core_finalize
from core import ledger
from core import ledger_cutover
from core import month_review as mr
from core import receivables as recv
from core import report_operations as ro
from core.corrections import create_replacement, record_retraction, void_invoice
from core.expenses import capture_expense, new_capture_token
from core.finalize import finalize_invoice, mark_submitted
from core.funds import apply_correction_credit
from core.invoices import add_allocation, create_draft
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    CorrectionCredit,
    OWNERSHIP_BUSINESS,
    PAYMENT_TERM_NET_15,
    WORK_WEEK_CONFIRMED,
    Business,
    Client,
    ClientPayment,
    EffectiveRate,
    ExpenseCapture,
    Engagement,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LegacyInvoice,
    MileageTrip,
    MonthReview,
    MonthReviewImmutableError,
    PeriodImpact,
    PostingRecord,
    ReimbursablePurchase,
    Service,
    StatementReconciliation,
    StatementReconciliationReview,
    StatementMovement,
    WorkWeek,
)
from core.payments import apply_payment, reverse_application
from core.receivables import (
    AGING_1_30,
    AGING_31_60,
    AGING_61_90,
    AGING_BUCKETS,
    AGING_CURRENT,
)
from core.report_coverage import (
    REASON_UNRESOLVED_REGISTER_ROWS,
    REASON_UNREVIEWED_EXPENSE_CAPTURES,
)
from core.report_ledger import profit_and_loss
from core.report_scope import build_report_request
from core.statement_coverage import GAP_KINDS
from core.statement_reconciliation import preview_statement_reconciliation
from core.statement_reconciliation_confirmation import confirm_statement_reconciliation
from core.statement_reconciliation_evidence import (
    capture_statement_evidence,
    evidence_identity,
)
from core.tests_clock import start_pinned_book_clock

from .tests_m6_reconciliation_confirmation import (
    SAMPLE_PDF,
    _protected_dirs,
    _stored_files,
)
from .tests_m7_001 import (
    APRIL_END,
    APRIL_START,
    ANCHOR,
    MAY_END,
    MAY_START,
    REVIEWER,
)
from .tests_m7_002 import (
    OPENING_BANK,
    OPENING_CARD,
    LedgerBookTestBase,
)

FEB_START = datetime.date(2026, 2, 1)
MARCH_START = datetime.date(2026, 3, 1)
JUNE_MID = datetime.date(2026, 6, 15)
REVIEW_REASON = "April work, receipts and statement coverage reviewed by the owner."


# ---------------------------------------------------------------------------
# The billing layer the signoff must disclose but never block on.
# ---------------------------------------------------------------------------


class SignedBookTestBase(LedgerBookTestBase):
    """The M7-002 ledger book plus the ticket's disclosure facts: one April
    work week billed on a submitted, unpaid invoice, and one confirmed week
    left unbilled. Invoicing posts nothing (cash basis), so the ledger facts
    are unchanged."""

    def setUp(self):
        super().setUp()
        Business.objects.get_or_create(
            name="Synthetic books",
            defaults={"default_payment_term": PAYMENT_TERM_NET_15})
        if not getattr(self, "provides_issue_clock", False):
            start_pinned_book_clock(self, issue=getattr(self, "issue_day", APRIL_ISSUE),
                                    submit=getattr(self, "submission", APRIL_SUBMIT))
        self.billing_client = Client.objects.create(name="Synthetic billing client")
        service = Service.objects.create(name="IT Support")
        self.engagement = Engagement.objects.create(
            client=self.billing_client, service=service,
            description="Synthetic retainer",
            expected_weekly_hours=Decimal("40"))
        EffectiveRate.objects.create(
            engagement=self.engagement,
            effective_from=datetime.date(2026, 1, 1), hourly_cents=10000)
        self.billed_week = self._confirmed_week(datetime.date(2026, 4, 6))
        draft = create_draft(self.billing_client)
        add_allocation(draft, self.billed_week)
        self.invoice = finalize_invoice(draft, datetime.date(2026, 4, 25))
        mark_submitted(self.invoice, "BILL-M7003")
        self.unbilled_week = self._confirmed_week(datetime.date(2026, 4, 13))

    def _confirmed_week(self, start):
        return WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=start,
            service_end_date=start + datetime.timedelta(days=4),
            baseline_hours=Decimal("40"), status=WORK_WEEK_CONFIRMED,
            confirmed_at=datetime.datetime(
                2026, 4, 12, 12, 0, tzinfo=datetime.timezone.utc))

    # --- lookups ---------------------------------------------------------------
    def april_period(self, account):
        # LedgerBookTestBase's ``periods`` map ends up naming each account's
        # May checkpoint; month-scoped tests must name April explicitly.
        return StatementReconciliation.objects.get(
            account=account, period_start=APRIL_START, period_end=APRIL_END)

    # --- signoff helpers -------------------------------------------------------
    def signoff(self, month=APRIL_START, *, reason=REVIEW_REASON,
                reviewer="synthetic owner", request_id=None):
        """Preview then confirm one month exactly the way the owner page will:
        the submit carries the digest the preview produced."""
        readiness = mr.month_close_readiness(month)
        return mr.mark_month_reviewed(
            month, reviewer=reviewer, reason=reason,
            expected_digest=readiness["readiness_digest"],
            request_id=request_id or uuid.uuid4())

    def ledger_counts(self):
        return {
            "entries": JournalEntry.objects.count(),
            "lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "impacts": PeriodImpact.objects.count(),
            "reconciliations": StatementReconciliation.objects.count(),
            "reviews": StatementReconciliationReview.objects.count(),
            "movements": StatementMovement.objects.count(),
            "captures": ExpenseCapture.objects.count(),
        }

    @staticmethod
    def kinds(items):
        return sorted(row["kind"] for row in items)


# ---------------------------------------------------------------------------
# Close readiness: blockers vs disclosed follow-ups.
# ---------------------------------------------------------------------------


class MonthReadinessTests(SignedBookTestBase):
    def test_unregistered_statement_row_blocks_close_and_invalidates_signoff(self):
        from .tests_m6_statement_match import _stage_row

        self.signoff()
        row = _stage_row(self.personal_bank, -2000, APRIL_START)
        readiness = mr.month_close_readiness(APRIL_START)
        self.assertFalse(readiness["ready"])
        self.assertTrue(any(row.pk in item.get("statement_row_ids", [])
                            for item in readiness["blockers"]))
        status = mr.month_review_status(APRIL_START)
        self.assertEqual(status["status"], mr.REVIEW_NEEDS_RECHECK)

    def test_unresolved_personal_register_row_blocks_month_review(self):
        movement = self.movement(self.personal_bank, -2000, on=APRIL_START)
        readiness = mr.month_close_readiness(APRIL_START)
        self.assertFalse(readiness["ready"])
        self.assertTrue(any(movement.pk in row.get("movement_ids", [])
                            for row in readiness["blockers"]))
        with self.assertRaises(mr.MonthReviewBlocked):
            mr.mark_month_reviewed(
                APRIL_START, reviewer="synthetic owner", reason=REVIEW_REASON,
                expected_digest=readiness["readiness_digest"], request_id=uuid.uuid4())

    def test_the_reconciled_months_are_ready_and_the_digest_is_sha256(self):
        for month in (APRIL_START, MAY_START):
            readiness = mr.month_close_readiness(month)
            self.assertTrue(readiness["ready"], readiness["blockers"])
            self.assertEqual(readiness["blockers"], [])
            self.assertEqual(readiness["coverage_status"], "complete")
            digest = readiness["readiness_digest"]
            self.assertEqual(len(digest), 64, digest)
            self.assertTrue(all(c in "0123456789abcdef" for c in digest))
        with self.assertRaises(mr.MonthReviewInputError):
            mr.month_close_readiness(datetime.date(2026, 4, 15))

    def test_an_unresolved_register_row_blocks_close_and_names_its_candidates(self):
        movement = self.movement(self.bank, -1500,
                                 on=datetime.date(2026, 4, 20),
                                 description="Synthetic unowned row")
        readiness = mr.month_close_readiness(APRIL_START)
        self.assertFalse(readiness["ready"])
        self.assertIn(REASON_UNRESOLVED_REGISTER_ROWS,
                      self.kinds(readiness["blockers"]))
        blocker = next(row for row in readiness["blockers"]
                       if row["kind"] == REASON_UNRESOLVED_REGISTER_ROWS)
        self.assertEqual(blocker["account_name"], self.bank.name)
        self.assertEqual(blocker["movement_ids"], [movement.pk])
        # The close rule names the unresolved candidate exposure, read-only.
        self.assertEqual(list(blocker["candidate_counts"]), [str(movement.pk)])
        # The classification is stable across repeats.
        self.assertEqual(mr.month_close_readiness(APRIL_START)["blockers"],
                         readiness["blockers"])

    def test_an_unreviewed_capture_blocks_close(self):
        capture_expense(new_capture_token(), datetime.date(2026, 4, 18), 4200,
                        vendor="Synthetic supplier",
                        business_purpose="Customer equipment",
                        funding_account=self.bank)
        readiness = mr.month_close_readiness(APRIL_START)
        self.assertFalse(readiness["ready"])
        self.assertIn(REASON_UNREVIEWED_EXPENSE_CAPTURES,
                      self.kinds(readiness["blockers"]))

    def test_a_stored_needs_recheck_period_blocks_close(self):
        self.move_to_recheck(self.april_period(self.bank))
        readiness = mr.month_close_readiness(APRIL_START)
        self.assertFalse(readiness["ready"])
        self.assertTrue(any(row["kind"] in GAP_KINDS
                            for row in readiness["blockers"]),
                        readiness["blockers"])

    def test_unpaid_invoices_unbilled_work_and_missing_receipts_disclose_never_block(self):
        readiness = mr.month_close_readiness(APRIL_START)
        self.assertTrue(readiness["ready"], readiness["blockers"])
        followups = {row["kind"]: row for row in readiness["followups"]}
        unpaid = followups[mr.FOLLOWUP_UNPAID_INVOICES]
        self.assertEqual(unpaid["count"], 1)
        self.assertEqual(unpaid["outstanding_cents"], 400000)
        self.assertEqual(unpaid["invoices"][0]["invoice_id"], self.invoice.pk)
        self.assertTrue(unpaid["invoices"][0]["is_overdue"])
        unbilled = followups[mr.FOLLOWUP_UNBILLED_WORK]
        self.assertEqual(unbilled["count"], 1)
        self.assertEqual(unbilled["work_week_ids"], [self.unbilled_week.pk])
        # The fixture's expense captures carry no receipt file: the checklist
        # names them without blocking.
        missing = followups[mr.FOLLOWUP_MISSING_OPTIONAL_RECEIPTS]
        self.assertIn(self.card_charge.pk, missing["expense_capture_ids"])
        # A disclosed follow-up never appears as a blocker, and the close
        # rule says so in its own words.
        self.assertNotIn(mr.FOLLOWUP_UNPAID_INVOICES,
                         self.kinds(readiness["blockers"]))
        self.assertIn("follow-up", readiness["claims"]["followup_meaning"])
        self.assertIn("not formally lock",
                      readiness["claims"]["review_is_not_a_lock"])

    def test_a_personal_register_without_business_activity_is_disclosed_not_blocked(self):
        # April: every register including the personal checking was
        # reconciled, so nothing is disclosed or blocked for it.
        april = mr.month_close_readiness(APRIL_START)
        self.assertTrue(april["ready"], april["blockers"])
        # March, before the verified anchor: the personal registers'
        # uncovered month is disclosed, and only accounts with business
        # activity in the window block the close.
        march = mr.month_close_readiness(MARCH_START)
        self.assertFalse(march["ready"])
        blocked = {row.get("account_name") for row in march["blockers"]}
        self.assertIn(self.bank.name, blocked)
        self.assertIn(self.card.name, blocked)
        self.assertNotIn(self.personal_bank.name, blocked)
        self.assertNotIn(self.personal_card.name, blocked)
        disclosed = {row["account_name"] for row in march["followups"]
                     if row["kind"] == mr.FOLLOWUP_PERSONAL_UNREVIEWED}
        self.assertIn(self.personal_bank.name, disclosed)


# ---------------------------------------------------------------------------
# The signoff command.
# ---------------------------------------------------------------------------


class MonthSignoffTests(SignedBookTestBase):
    def test_signoff_records_the_decision_and_writes_nothing_else(self):
        before = self.ledger_counts()
        result = self.signoff()
        review = result["review"]
        self.assertFalse(result["replayed"])
        self.assertEqual(review.revision, 1)
        self.assertEqual(review.month_start, APRIL_START)
        self.assertEqual(review.month_end, APRIL_END)
        self.assertEqual(review.reviewer, "synthetic owner")
        self.assertEqual(review.review_reason, REVIEW_REASON)
        self.assertEqual(review.readiness_snapshot["blockers"], [])
        self.assertEqual(review.readiness_snapshot["coverage_status"], "complete")
        self.assertEqual(
            [row["kind"] for row in review.followups_disclosed],
            [row["kind"] for row in result["readiness"]["followups"]])
        self.assertEqual(
            [row["invoices"][0]["invoice_id"]
             for row in review.followups_disclosed
             if row["kind"] == mr.FOLLOWUP_UNPAID_INVOICES][0],
            self.invoice.pk)
        self.assertEqual(self.ledger_counts(), before)
        self.assertEqual(MonthReview.objects.count(), 1)
        status = mr.month_review_status(APRIL_START)
        self.assertEqual(status["status"], mr.REVIEW_CURRENT)
        self.assertEqual(status["needs_recheck_reasons"], [])

    def test_a_blocker_present_at_submit_refuses_even_if_the_preview_was_clean(self):
        # The preview the owner saw was clean...
        digest = mr.month_close_readiness(APRIL_START)["readiness_digest"]
        # ...then a register row arrived before the submit.
        self.movement(self.bank, -1500, on=datetime.date(2026, 4, 20),
                      description="Late synthetic row")
        before = self.ledger_counts()
        with self.assertRaises(mr.MonthReviewBlocked):
            mr.mark_month_reviewed(
                APRIL_START, reviewer="synthetic owner", reason=REVIEW_REASON,
                expected_digest=digest, request_id=uuid.uuid4())
        self.assertEqual(MonthReview.objects.count(), 0)
        self.assertEqual(self.ledger_counts(), before)

    def test_a_stale_preview_is_refused_rather_than_trusted(self):
        digest = mr.month_close_readiness(APRIL_START)["readiness_digest"]
        # A new follow-up item (no blocker) changes the readiness facts.
        self._confirmed_week(datetime.date(2026, 4, 20))
        with self.assertRaises(mr.MonthReviewStale) as caught:
            mr.mark_month_reviewed(
                APRIL_START, reviewer="synthetic owner", reason=REVIEW_REASON,
                expected_digest=digest, request_id=uuid.uuid4())
        self.assertIn("changed", str(caught.exception))
        self.assertEqual(MonthReview.objects.count(), 0)

    def test_an_exact_retry_returns_the_recorded_review_without_a_second_signoff(self):
        request_id = uuid.uuid4()
        first = self.signoff(request_id=request_id)
        replay = self.signoff(request_id=request_id)
        self.assertTrue(replay["replayed"])
        self.assertEqual(MonthReview.objects.count(), 1)
        self.assertEqual(replay["review"].review_id, first["review"].review_id)
        self.assertEqual(replay["review"].revision, 1)

    def test_a_replay_with_changed_facts_is_refused_and_the_record_stands(self):
        request_id = uuid.uuid4()
        recorded = self.signoff(request_id=request_id)
        with self.assertRaises(mr.MonthReviewReplayConflict):
            mr.mark_month_reviewed(
                APRIL_START, reviewer="synthetic owner",
                reason="Different words under the same request.",
                expected_digest=recorded["review"].preview_digest,
                request_id=request_id)
        self.assertEqual(MonthReview.objects.count(), 1)
        standing = MonthReview.objects.get()
        self.assertEqual(standing.review_reason, REVIEW_REASON)

    def test_a_second_request_for_a_month_already_current_is_refused(self):
        self.signoff()
        with self.assertRaises(mr.MonthReviewConflict):
            self.signoff(reason="Same facts, a second competing decision.")
        self.assertEqual(MonthReview.objects.count(), 1)

    def test_malformed_requests_refuse_rather_than_guess(self):
        digest = mr.month_close_readiness(APRIL_START)["readiness_digest"]
        bad = [
            # not the first day of a month
            dict(month=datetime.date(2026, 4, 15), reviewer="o",
                 reason="r", expected_digest=digest, request_id=uuid.uuid4()),
            # a missing reviewer
            dict(month=APRIL_START, reviewer="  ", reason="r",
                 expected_digest=digest, request_id=uuid.uuid4()),
            # a missing confirmation reason
            dict(month=APRIL_START, reviewer="o", reason="",
                 expected_digest=digest, request_id=uuid.uuid4()),
            # a request id that cannot be recognised as the same request
            dict(month=APRIL_START, reviewer="o", reason="r",
                 expected_digest=digest, request_id="not-a-uuid"),
            # a digest that is not the readiness fingerprint
            dict(month=APRIL_START, reviewer="o", reason="r",
                 expected_digest="deadbeef", request_id=uuid.uuid4()),
        ]
        for kwargs in bad:
            month = kwargs.pop("month")
            with self.assertRaises(mr.MonthReviewInputError, msg=kwargs):
                mr.mark_month_reviewed(month, **kwargs)
        self.assertEqual(MonthReview.objects.count(), 0)

    def test_the_recorded_review_refuses_edit_and_delete(self):
        review = self.signoff()["review"]
        review.review_reason = "rewritten words"
        with self.assertRaises(MonthReviewImmutableError):
            review.save()
        stored = MonthReview.objects.get(pk=review.pk)
        self.assertEqual(stored.review_reason, REVIEW_REASON)

        with self.assertRaises(MonthReviewImmutableError):
            review.delete()
        self.assertEqual(MonthReview.objects.count(), 1)

        # The refused bulk delete breaks its own transaction, so it is run
        # inside a test-owned atomic block: the refusal rolls the whole
        # attempt back and the standing decision stays inspectable.
        with transaction.atomic():
            with self.assertRaises(MonthReviewImmutableError):
                MonthReview.objects.filter(pk=review.pk).delete()
        self.assertEqual(MonthReview.objects.count(), 1)


class MonthSignoffRaceTests(TransactionTestCase):
    """File-backed WAL concurrency at the signoff seam.

    Two real threads sign off the same reviewed month against the same
    readiness digest. Each is held at a barrier just after its readiness
    revalidation, so both write against the same pre-commit snapshot: exactly
    one revision may stand, and the loser is refused — never a second row for
    the month, never an overwrite. SQLite's ineffective ``select_for_update``
    is why this is proven with real commits (M0_TECHNICAL_PLAN.md), and the
    barrier wrapper is a test seam around the readiness read, not a production
    hook. The trigger-drop teardown is the accepted M6-005 race pattern.
    """

    def setUp(self):
        connections["default"].cursor().execute("PRAGMA journal_mode=WAL;")
        self.bank = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS, currency=CURRENCY_USD)
        ledger.ensure_chart()
        ledger_cutover.record_opening_position(
            account=self.bank, closing_balance_cents=OPENING_BANK,
            economic_date=ANCHOR,
            source_ref={"kind": "statement",
                        "ref": "synthetic-m7003-race-anchor"},
            reviewer=REVIEWER)
        self.evidence = capture_statement_evidence(
            self.bank.pk, SAMPLE_PDF, "April 2026 statement.pdf", "owner")
        ranges = [{"start": APRIL_START, "end": APRIL_END,
                   "evidence": evidence_identity(self.evidence)}]
        preview = preview_statement_reconciliation(
            self.bank.pk, period_start=APRIL_START, period_end=APRIL_END,
            statement_balance_cents=OPENING_BANK,
            statement_evidence=evidence_identity(self.evidence),
            coverage_ranges=ranges)
        self.assertTrue(preview.ready, preview.blockers)
        confirm_statement_reconciliation(
            self.bank.pk, period_start=APRIL_START, period_end=APRIL_END,
            statement_balance_cents=OPENING_BANK,
            evidence_ref=self.evidence.evidence_id, coverage_ranges=ranges,
            reviewer=REVIEWER,
            reason="Owner confirmed the synthetic statement.",
            expected_digest=preview.snapshot_digest)
        self._files_before = _stored_files()

    def tearDown(self):
        for location in _protected_dirs():
            for name in _stored_files() - self._files_before:
                path = os.path.join(location, name)
                if os.path.isfile(path):
                    os.remove(path)

    def _fixture_teardown(self):
        cursor = connections["default"].cursor()
        cursor.execute("SELECT name, sql FROM sqlite_master WHERE type = 'trigger'")
        triggers = [(name, sql) for name, sql in cursor.fetchall() if sql]
        for name, _sql in triggers:
            cursor.execute(f'DROP TRIGGER IF EXISTS "{name}";')
        try:
            super()._fixture_teardown()
        finally:
            restore = connections["default"].cursor()
            for _name, sql in triggers:
                restore.execute(sql)

    def test_competing_signoffs_append_exactly_one_revision(self):
        readiness = mr.month_close_readiness(APRIL_START)
        self.assertTrue(readiness["ready"], readiness["blockers"])
        digest = readiness["readiness_digest"]

        barrier = threading.Barrier(2)
        local = threading.local()
        real_readiness = mr.month_close_readiness

        def readiness_under_barrier(month_first, **kwargs):
            built = real_readiness(month_first, **kwargs)
            if not getattr(local, "passed", False):
                barrier.wait(timeout=30)  # both hold the same pre-commit view
                local.passed = True
            return built

        outcomes = {}

        def worker(index, request_id):
            try:
                result = mr.mark_month_reviewed(
                    APRIL_START, reviewer="synthetic owner",
                    reason=REVIEW_REASON, expected_digest=digest,
                    request_id=request_id)
                outcomes[index] = ("ok", str(result["review"].review_id))
            except mr.MonthReviewConflict as exc:
                outcomes[index] = ("refused", type(exc).__name__)
            except Exception as exc:
                outcomes[index] = ("err", f"{type(exc).__name__}: {exc}")
            finally:
                connections["default"].close()

        with mock.patch.object(mr, "month_close_readiness",
                               readiness_under_barrier):
            threads = [threading.Thread(target=worker, args=(i, uuid.uuid4()))
                       for i in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
        connections["default"].close()

        standing = list(MonthReview.objects.all())
        self.assertEqual(len(standing), 1, outcomes)
        self.assertEqual(standing[0].revision, 1)
        oks = [value for status, value in outcomes.values() if status == "ok"]
        self.assertEqual(len(oks), 1, outcomes)
        self.assertEqual(oks[0], str(standing[0].review_id))
        # The loser wrote against a month another commit had already claimed:
        # SQLite refused that write, and the refusal surfaces as a named
        # conflict — never success, never a second revision, never an
        # unexpected error, and never an overwrite of the standing decision.
        self.assertEqual([value for status, value in outcomes.values()
                          if status == "refused"],
                         ["MonthReviewConflict"], outcomes)
        self.assertEqual([value for status, value in outcomes.values()
                          if status == "err"], [], outcomes)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)


# ---------------------------------------------------------------------------
# Derived Needs Recheck.
# ---------------------------------------------------------------------------


class MonthNeedsRecheckTests(SignedBookTestBase):
    def setUp(self):
        super().setUp()
        self.signoff()

    def test_a_later_correction_that_touches_the_month_flips_it_and_names_the_event(self):
        before = MonthReview.objects.get()
        self.correct(self.card_charge, funding=self.card,
                     business_cents=20000, personal_cents=5000, on=JUNE_MID)
        status = mr.month_review_status(APRIL_START)
        self.assertEqual(status["status"], mr.REVIEW_NEEDS_RECHECK)
        kinds = self.kinds(status["needs_recheck_reasons"])
        self.assertIn(mr.IMPACT_CORRECTION, kinds)
        impact = next(row for row in status["needs_recheck_reasons"]
                      if row["kind"] == mr.IMPACT_CORRECTION)
        self.assertLessEqual(impact["date_from"], APRIL_END.isoformat())
        self.assertGreaterEqual(impact["date_to"], APRIL_START.isoformat())
        # The prior signoff stands inspectable, unchanged.
        after = MonthReview.objects.get()
        self.assertEqual(after.pk, before.pk)
        self.assertEqual(after.review_reason, before.review_reason)
        self.assertEqual(after.reviewed_at, before.reviewed_at)
        self.assertEqual(after.preview_digest, before.preview_digest)
        self.assertEqual(len(status["signoffs"]), 1)

    def test_a_reconciliation_flip_after_signoff_is_the_authority_reason(self):
        period = self.move_to_recheck(self.april_period(self.bank))
        status = mr.month_review_status(APRIL_START)
        self.assertEqual(status["status"], mr.REVIEW_NEEDS_RECHECK)
        self.assertEqual(self.kinds(status["needs_recheck_reasons"]),
                         [mr.IMPACT_RECONCILIATION_FLIP])
        reason = status["needs_recheck_reasons"][0]
        self.assertEqual(reason["reconciliation_id"], period.pk)
        self.assertTrue(reason["prior_review_retained"])

    def test_newly_recorded_business_activity_inside_the_month_flips_it(self):
        self.receipt(self.bank, 9000, received_on=datetime.date(2026, 4, 21))
        status = mr.month_review_status(APRIL_START)
        self.assertEqual(status["status"], mr.REVIEW_NEEDS_RECHECK)
        self.assertIn(mr.IMPACT_NEW_ACTIVITY,
                      self.kinds(status["needs_recheck_reasons"]))

    def test_a_balance_only_reanchor_inside_the_month_is_not_new_activity(self):
        # Re-anchoring the account to April 30 posts new balance-only
        # opening entries dated inside the reviewed month. Those are opening
        # lineage, reviewed through the cutover services: they name their
        # PeriodImpact and flip the affected period, and are never counted
        # as newly recorded business activity.
        ledger_cutover.reanchor(
            account=self.bank, new_anchor_date=APRIL_END,
            new_closing_balance_cents=OPENING_BANK, reviewer=REVIEWER,
            reason="Re-verified the opening against a later statement.",
            source_ref={"kind": "statement", "ref": "synthetic-m7003-reanchor"})
        status = mr.month_review_status(APRIL_START)
        self.assertEqual(status["status"], mr.REVIEW_NEEDS_RECHECK)
        kinds = self.kinds(status["needs_recheck_reasons"])
        self.assertNotIn(mr.IMPACT_NEW_ACTIVITY, kinds)
        self.assertIn(mr.IMPACT_CORRECTION, kinds)
        self.assertIn(mr.IMPACT_RECONCILIATION_FLIP, kinds)

    def test_a_newly_imported_undecided_register_row_flips_it_and_blocks_re_signoff(self):
        self.movement(self.bank, -1500, on=datetime.date(2026, 4, 20),
                      description="Imported after the review")
        status = mr.month_review_status(APRIL_START)
        self.assertEqual(status["status"], mr.REVIEW_NEEDS_RECHECK)
        self.assertEqual(self.kinds(status["needs_recheck_reasons"]),
                         [mr.IMPACT_NEW_REGISTER_ROW])
        # And the same row is a close blocker for the next review.
        with self.assertRaises(mr.MonthReviewBlocked):
            self.signoff()

    def test_a_backfilled_source_inside_the_month_flips_it(self):
        # A February month whose coverage was reconstructed through the
        # accepted M6 historical confirmation, reviewed, and then backfilled
        # through the accepted M4-005 batch service.
        for account, cents in ((self.bank, OPENING_BANK),
                               (self.card, OPENING_CARD),
                               (self.reserve, 0)):
            self.confirm_period(account, FEB_START, ANCHOR, close=cents,
                                historical_opening=cents)
        february = self.signoff(FEB_START, reason="February reviewed.")
        self.assertEqual(february["review"].month_start, FEB_START)
        payment = self.receipt(self.bank, 12000,
                               received_on=datetime.date(2026, 2, 15),
                               post=False)
        self.backfill(self.bank, payment)
        status = mr.month_review_status(FEB_START)
        self.assertEqual(status["status"], mr.REVIEW_NEEDS_RECHECK)
        kinds = self.kinds(status["needs_recheck_reasons"])
        self.assertIn(mr.IMPACT_BACKFILL_ITEM, kinds)
        self.assertIn(mr.IMPACT_NEW_ACTIVITY, kinds)
        self.assertEqual(len(status["signoffs"]), 1)

    def test_reviewing_again_after_the_flip_appends_the_next_revision(self):
        self.move_to_recheck(self.april_period(self.bank))
        flipped = mr.month_review_status(APRIL_START)
        self.assertEqual(flipped["status"], mr.REVIEW_NEEDS_RECHECK)
        # The flip blocks a new signoff until the period is reconfirmed.
        with self.assertRaises(mr.MonthReviewBlocked):
            self.signoff(reason="Too early.")
        self.reconfirm_period(self.bank, APRIL_START, APRIL_END,
                              close=OPENING_BANK)
        second = self.signoff(reason="Re-reviewed after reconfirming checking.")
        self.assertEqual(second["review"].revision, 2)
        status = mr.month_review_status(APRIL_START)
        self.assertEqual(status["status"], mr.REVIEW_CURRENT)
        self.assertEqual(status["needs_recheck_reasons"], [])
        self.assertEqual([row["revision"] for row in status["signoffs"]], [1, 2])
        # Both decisions stay inspectable, each with its own words.
        self.assertEqual(status["signoffs"][0]["review_reason"], REVIEW_REASON)
        self.assertEqual(status["signoffs"][1]["review_reason"],
                         "Re-reviewed after reconfirming checking.")

    def test_the_flip_is_month_scoped_and_unreviewed_months_stay_unreviewed(self):
        self.move_to_recheck(self.april_period(self.bank))
        april = mr.month_review_status(APRIL_START)
        may = mr.month_review_status(MAY_START)
        self.assertEqual(april["status"], mr.REVIEW_NEEDS_RECHECK)
        self.assertEqual(may["status"], mr.REVIEW_NOT_REVIEWED)


# ---------------------------------------------------------------------------
# The operational report pages and the month-review page, through their URLs.
# ---------------------------------------------------------------------------

OWNER_PASSWORD = "synthetic-owner-password"
APRIL_QUERY = "start=2026-04-01&end=2026-04-30"
APRIL_MAY_QUERY = "start=2026-04-01&end=2026-05-31"

OPERATIONAL_PAGES = [
    "/reports/clients/", "/reports/expenses/", "/reports/receivables-aging/",
    "/reports/reimbursements/", "/reports/close-exceptions/",
    "/reports/preparer-packet/", "/reports/months/",
]


class LoggedInBookTestBase(SignedBookTestBase):
    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user(username="synthetic-owner",
                                              password=OWNER_PASSWORD)
        self.client.force_login(self.owner)


class LaterIssueTests(LoggedInBookTestBase):
    issue_day = MAY_START
    submission = datetime.datetime(2026, 5, 2, 9)

    def test_clients_page_attributes_receipts_and_keeps_receivables_separate(self):
        response = self.client.get("/reports/clients/?" + APRIL_QUERY)
        report = response.context["report"]
        clients = {row["client"]: row for row in report["clients"]}
        # The fixture's April $250 receipt posts through its m3_receipt source
        # link, so it attributes to the receipt's client, not to a guess.
        self.assertEqual(clients[self.customer.name]["income_cents"], 25000)
        self.assertEqual(report["income_total_cents"], 25000)
        # This invoice was finalized after the April report date.
        billed = {row["client"]: row for row in report["billed_open"]}
        self.assertNotIn(self.billing_client.name, billed)
        self.assertTrue(report["receivables_disclosures"])
        self.assertNotEqual(report["income_total_cents"],
                            report["billed_open_total_cents"])

class OperationalPageTests(LoggedInBookTestBase):
    def test_client_detail_counts_a_line_once_with_multiple_receipt_references(self):
        from unittest.mock import patch
        from core import report_operations
        from core.report_scope import select_journal_lines

        request = build_report_request(start_date=APRIL_START, end_date=APRIL_END)
        lines = list(select_journal_lines(request).select_related("entry", "account"))
        income_line = next(line for line in lines if line.account.category == "income")
        income_line.entry.source_refs = [
            {"kind": "m3_receipt", "ref": str(self.payment.pk)},
            {"kind": "m3_receipt", "ref": str(self.payment.pk)},
        ]
        class SelectedLines:
            def select_related(self, *args):
                return lines

        with patch.object(report_operations, "select_journal_lines", return_value=SelectedLines()):
            report = report_operations.client_income_detail(request)
        self.assertEqual(report["income_total_cents"], 25000)
        self.assertEqual(report["clients"][0]["receipt_ids"], [self.payment.pk])

    def test_every_operational_page_requires_login(self):
        self.client.logout()
        for path in OPERATIONAL_PAGES + ["/reports/months/2026-04-01/"]:
            response = self.client.get(path)
            self.assertEqual(response.status_code, 302, path)
            self.assertIn("/accounts/login/", response["Location"], path)
        # A month signoff cannot be reached anonymously either.
        response = self.client.post("/reports/months/2026-04-01/",
                                    {"action": "confirm"})
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_every_operational_page_opens_over_the_shared_scope(self):
        for path in OPERATIONAL_PAGES:
            response = self.client.get(path + "?" + APRIL_MAY_QUERY)
            self.assertEqual(response.status_code, 200, path)
        response = self.client.get("/reports/months/2026-04-01/")
        self.assertEqual(response.status_code, 200)
        # A month link must name a real month start.
        self.assertEqual(self.client.get("/reports/months/2026-04/").status_code, 404)
        self.assertEqual(self.client.get("/reports/months/nonsense/").status_code, 404)

    def test_expenses_page_names_vendors_and_lists_pending_captures_without_amounts(self):
        pending, _created = capture_expense(
            new_capture_token(), datetime.date(2026, 4, 18), 4200,
            vendor="Synthetic pending shop",
            business_purpose="Customer equipment", funding_account=self.bank)
        response = self.client.get("/reports/expenses/?" + APRIL_QUERY)
        report = response.context["report"]
        categories = {row["code"]: row for row in report["categories"]}
        self.assertEqual(categories["5000"]["net_cents"], 31000)
        vendors = {row["vendor"]: row for row in categories["5000"]["vendors"]}
        self.assertEqual(vendors["Synthetic supplier"]["net_cents"], 31000)
        # The unreviewed capture is disclosed with its own amount but adds
        # nothing to the posted totals (rule 6).
        pending_rows = {row["capture_id"]: row for row in report["pending_captures"]}
        self.assertEqual(pending_rows[pending.pk]["amount_cents"], 4200)
        self.assertEqual(report["expense_total_cents"], 31000)

    def test_reimbursements_page_derives_recovery_without_marking(self):
        purchase = ReimbursablePurchase.objects.create(
            client=self.billing_client, purchase_date=datetime.date(2026, 4, 10),
            vendor="Synthetic hardware", description="Client router",
            amount_cents=5000)
        trip = MileageTrip.objects.create(
            client=self.billing_client, trip_date=datetime.date(2026, 4, 11),
            start_location="Office", destination="Client site",
            entered_miles=Decimal("12.5"))
        before = self.ledger_counts()
        response = self.client.get("/reports/reimbursements/?" + APRIL_QUERY)
        report = response.context["report"]
        rows = {row["purchase_id"]: row for row in report["purchases"]}
        self.assertFalse(rows[purchase.pk]["billed"])
        self.assertFalse(rows[purchase.pk]["has_receipt"])
        self.assertTrue(rows[purchase.pk]["recovery_state"])
        self.assertEqual(report["unbilled_purchase_count"], 1)
        self.assertEqual(report["unbilled_purchase_cents"], 5000)
        self.assertEqual(report["unbilled_trip_count"], 1)
        self.assertIn(purchase.pk,
                      {row["purchase_id"] for row in report["missing_receipt_checklist"]})
        # Reading the page wrote nothing.
        self.assertEqual(self.ledger_counts(), before)

    def test_close_exceptions_page_shows_the_signoff_classification_and_month_states(self):
        response = self.client.get("/reports/close-exceptions/?" + APRIL_MAY_QUERY)
        report = response.context["report"]
        self.assertTrue(report["ready"], report["blockers"])
        followups = {row["kind"] for row in report["followups"]}
        self.assertIn(mr.FOLLOWUP_UNPAID_INVOICES, followups)
        self.assertIn(mr.FOLLOWUP_UNBILLED_WORK, followups)
        months = {row["month_start"]: row for row in report["months"]}
        self.assertEqual(months["2026-04-01"]["status"], mr.REVIEW_NOT_REVIEWED)
        self.assertEqual(months["2026-05-01"]["status"], mr.REVIEW_NOT_REVIEWED)
        # After a signoff, the same page shows the month current — the page
        # and the signoff read one classification.
        self.signoff()
        after = self.client.get("/reports/close-exceptions/?" + APRIL_MAY_QUERY)
        months = {row["month_start"]: row for row in after.context["report"]["months"]}
        self.assertEqual(months["2026-04-01"]["status"], mr.REVIEW_CURRENT)
        self.assertEqual(months["2026-04-01"]["signoff_count"], 1)
        self.assertEqual(months["2026-05-01"]["status"], mr.REVIEW_NOT_REVIEWED)

    def test_preparer_packet_reuses_the_same_numbers_as_the_standalone_reads(self):
        window_request = build_report_request(start_date=APRIL_START, end_date=MAY_END)
        window_pnl = profit_and_loss(window_request)
        response = self.client.get("/reports/preparer-packet/?" + APRIL_MAY_QUERY)
        report = response.context["report"]
        self.assertEqual(report["result"]["income_total_cents"],
                         window_pnl["income_total_cents"])
        self.assertEqual(report["result"]["expense_total_cents"],
                         window_pnl["expense_total_cents"])
        self.assertEqual(report["result"]["net_income_cents"],
                         window_pnl["net_income_cents"])
        self.assertEqual([row["net_cents"] for row in report["income"]],
                         [row["net_cents"] for row in window_pnl["income"]])
        # Owner flows arrive by role: May holds the draw and the contribution.
        roles = {row["role"] for row in report["owner_flows"]}
        self.assertIn("equity_contribution", roles)
        self.assertIn("equity_draw", roles)
        # Every unresolved item carries the same classification the close
        # page shows.
        sources = {(row["source"], row["kind"]) for row in report["unresolved"]}
        self.assertIn(("followup", mr.FOLLOWUP_UNPAID_INVOICES), sources)
        self.assertEqual(report["blocking_count"], 0)


# ---------------------------------------------------------------------------
# The contracted as-of receivables aging read (M7-003 independent review).
#
# ``M0_ACCOUNTING_CONTRACT.md`` §Report contracts defines the aging view as an
# as-of reading, so these tests judge it against dated evidence: each
# application's recorded effective date, each receipt's recorded receipt date,
# each recorded reversal, and each invoice's recorded issue/submission/
# retraction/void timestamps. The billing layer is recorded on the accepted
# pinned clock (``core/tests_clock.py``) so the shared synthetic book has a
# real issue -> submission order instead of today's date.
# ---------------------------------------------------------------------------

APRIL_ISSUE = datetime.date(2026, 4, 1)
APRIL_SUBMIT = datetime.datetime(2026, 4, 2, 9, 0)
JUNE_END = datetime.date(2026, 6, 30)


def _aware_instant(year, month, day, hour=12) -> datetime.datetime:
    return datetime.datetime(year, month, day, hour, 0,
                             tzinfo=datetime.timezone.utc)


class DatedAgingBookTests(LoggedInBookTestBase):
    """The shared book with its billing layer recorded on a pinned April clock.

    The accepted seam pins ``core.finalize``'s issue/submission indirections
    only; the payment, application, retraction and void services still record
    their own dates, and everything recorded outside the pinned seam still
    carries the real "now", which is what makes the dated comparisons real.
    """

    # --- helpers ---------------------------------------------------------------
    def aging(self, start, end):
        response = self.client.get(
            "/reports/receivables-aging/?"
            f"start={start.isoformat()}&end={end.isoformat()}")
        self.assertEqual(response.status_code, 200)
        return response.context["report"]

    def bucket_rows(self, report):
        return {row["invoice_id"]: row
                for bucket in report["buckets"] for row in bucket["invoices"]}

    def row_at(self, report, invoice_id):
        rows = self.bucket_rows(report)
        self.assertIn(invoice_id, rows)
        return rows[invoice_id]

    def historical_rows(self, report):
        return {row["invoice_id"]: row for row in report["historical"]}

    def disclosure_kinds(self, report):
        return {row["kind"] for row in report["unsupported_history"]}

    def received_payment(self, cents, on, reference):
        return ClientPayment.objects.create(
            client=self.billing_client, request_id=f"req-{uuid.uuid4().hex[:12]}",
            amount_cents=cents, status=CLIENT_PAYMENT_RECEIVED, received_on=on,
            destination_account=self.bank, recorded_by="owner", reference=reference)

    def applied_payment(self, invoice, cents, received_on, effective_on,
                        reference):
        payment = self.received_payment(cents, received_on, reference)
        return payment, apply_payment(
            payment, [{"invoice": invoice, "amount_cents": cents,
                       "effective_date": effective_on}], actor="owner")[0]

    def submitted_invoice(self, week_start, due_date, reference):
        """A second invoice issued and submitted inside the pinned clock."""
        draft = create_draft(self.billing_client)
        add_allocation(draft, self._confirmed_week(week_start))
        invoice = finalize_invoice(draft, due_date)
        return mark_submitted(invoice, reference)

    def unsubmitted_invoice(self, week_start, due_date):
        draft = create_draft(self.billing_client)
        add_allocation(draft, self._confirmed_week(week_start))
        return finalize_invoice(draft, due_date)

    def check_april_disclosure(self, amount):
        may = datetime.date(2026, 5, 10)
        self.applied_payment(self.invoice, amount, may, may, "May receipt")
        for page in ("close-exceptions", "preparer-packet", "months/2026-04-01"):
            response = self.client.get(f"/reports/{page}/?start=2026-04-01&end=2026-04-30")
            self.assertContains(response, "$4000.00")
            self.assertContains(response, "as of 2026-04-30")
        review = self.signoff()["review"]
        row, = [f for f in review.followups_disclosed
                if f["kind"] == mr.FOLLOWUP_UNPAID_INVOICES]
        self.assertEqual(row["outstanding_cents"], 400000)
        self.assertEqual(row["invoices"][0]["balance_cents"], 400000)

    def test_later_partial_payment_preserves_april_close(self):
        self.check_april_disclosure(15000)

    def test_later_settlement_preserves_april_close(self):
        self.check_april_disclosure(400000)

    # --- the as-of money reading ----------------------------------------------
    def test_aging_at_april_may_june_follows_each_applications_effective_date(self):
        """A later payment never reduces an earlier as-of balance."""
        # Partial payment, applied through the accepted M3-002 service.
        self.applied_payment(self.invoice, 15000, datetime.date(2026, 5, 10),
                             datetime.date(2026, 5, 10), "synthetic-partial")
        # A credit-funded application: a correction-origin credit applied by
        # the accepted M3-003 service, not by an ordinary payment.
        funded = self.received_payment(4000, datetime.date(2026, 5, 15),
                                       "synthetic-credit-source")
        credit = CorrectionCredit.objects.create(payment=funded, amount_cents=4000,
                                                 remaining_cents=4000)
        apply_correction_credit(funded, self.invoice, 4000,
                                datetime.date(2026, 5, 15), actor="owner",
                                request_id="req-m7003-credit", source_credit=credit)
        # A June application: a fact of June, never a fact of April or May.
        self.applied_payment(self.invoice, 100000, datetime.date(2026, 6, 10),
                             datetime.date(2026, 6, 10), "synthetic-june-payment")

        before = self.ledger_counts()
        april = self.aging(APRIL_START, APRIL_END)
        row = self.row_at(april, self.invoice.pk)
        self.assertEqual(row["applied_cents"], 0)
        self.assertEqual(row["balance_cents"], 400000)
        self.assertEqual(row["payment_status"], "unpaid")
        self.assertEqual(row["aging_bucket"], AGING_1_30)  # due April 25: 5 days
        self.assertEqual(row["days_past_due"], 5)
        # The later applications are reported apart, never folded into April.
        self.assertEqual(row["applications_after_as_of_cents"], 119000)
        self.assertEqual(row["applications_after_as_of_count"], 3)
        self.assertEqual(april["outstanding_cents"], 400000)
        self.assertEqual(april["unsupported_history"], [])

        may = self.aging(APRIL_START, MAY_END)
        client_page = self.client.get(
            "/reports/clients/?start=2026-04-01&end=2026-05-31")
        self.assertEqual(client_page.status_code, 200)
        self.assertEqual(client_page.context["report"]["billed_open_total_cents"],
                         may["outstanding_cents"])
        row = self.row_at(may, self.invoice.pk)
        self.assertEqual(row["applied_cents"], 19000)  # May 10 partial + May 15 credit
        self.assertEqual(row["balance_cents"], 381000)
        self.assertEqual(row["payment_status"], "partially_paid")
        self.assertEqual(row["aging_bucket"], AGING_31_60)  # due April 25: 36 days
        self.assertEqual(row["days_past_due"], 36)
        self.assertEqual(row["applications_after_as_of_cents"], 100000)
        self.assertEqual(row["applications_after_as_of_count"], 1)
        self.assertEqual(may["outstanding_cents"], 381000)
        self.assertEqual(may["unsupported_history"], [])

        june = self.aging(MAY_START, JUNE_END)
        row = self.row_at(june, self.invoice.pk)
        self.assertEqual(row["applied_cents"], 119000)
        self.assertEqual(row["balance_cents"], 281000)
        self.assertEqual(row["payment_status"], "partially_paid")
        self.assertEqual(row["aging_bucket"], AGING_61_90)  # due April 25: 66 days
        self.assertEqual(row["days_past_due"], 66)
        self.assertEqual(row["applications_after_as_of_cents"], 0)
        self.assertEqual(june["outstanding_cents"], 281000)
        self.assertEqual(june["unsupported_history"], [])

        # Reading three as-of windows wrote nothing: no receipt, application,
        # journal entry or transition (read-model only).
        self.assertEqual(self.ledger_counts(), before)

    def test_a_reversal_counts_only_from_the_date_it_was_recorded(self):
        """A correction reaches from its own recorded date, not before it."""
        _payment, application = self.applied_payment(
            self.invoice, 20000, datetime.date(2026, 5, 20),
            datetime.date(2026, 5, 20), "synthetic-then-reversed")
        before = self.aging(APRIL_START, MAY_END)
        self.assertEqual(self.row_at(before, self.invoice.pk)["balance_cents"], 380000)

        before_ledger = self.ledger_counts()
        reverse_application(application, "Applied against the wrong invoice.",
                           actor="owner")
        self.assertEqual(self.ledger_counts(), before_ledger)  # operational-only

        after = self.aging(APRIL_START, MAY_END)
        # The reversal is a today fact: it does not reach back and rewrite May.
        row = self.row_at(after, self.invoice.pk)
        self.assertEqual(row["applied_cents"], 20000)
        self.assertEqual(row["balance_cents"], 380000)

        # Today, after the recorded reversal, the application counts as zero:
        # the current reading shows the corrected restated position.
        today = timezone.localdate()
        current = self.aging(APRIL_START, today)
        row = self.row_at(current, self.invoice.pk)
        self.assertEqual(row["applied_cents"], 0)
        self.assertEqual(row["balance_cents"], 400000)

    def test_undated_funding_is_disclosed_instead_of_placed_by_invention(self):
        """A receipt with no recorded receipt date is disclosed, not dated."""
        payment = ClientPayment.objects.create(
            client=self.billing_client, request_id=f"req-{uuid.uuid4().hex[:12]}",
            amount_cents=30000, status=CLIENT_PAYMENT_RECEIVED,
            destination_account=self.bank, recorded_by="owner",
            reference="synthetic-no-receipt-date")
        apply_payment(payment, [{"invoice": self.invoice, "amount_cents": 30000,
                                 "effective_date": datetime.date(2026, 5, 20)}],
                      actor="owner")

        may = self.aging(APRIL_START, MAY_END)
        row = self.row_at(may, self.invoice.pk)
        # The application names May 20, but the record holds no money-arrival
        # date for its receipt, so May 31 cannot be given this money.
        self.assertEqual(row["applied_cents"], 0)
        self.assertEqual(row["balance_cents"], 400000)
        self.assertIn(ro.UNDATED_RECEIPT_DATE, self.disclosure_kinds(may))
        self.assertIn(ro.FUNDING_RECORDED_LATER, self.disclosure_kinds(may))

        # At a date the recording itself has arrived, the money does count.
        today = timezone.localdate()
        current = self.aging(APRIL_START, today)
        self.assertEqual(self.row_at(current, self.invoice.pk)["applied_cents"], 30000)

    # --- the as-of lifecycle reading ------------------------------------------
    def test_a_june_retraction_does_not_erase_the_may_receivable(self):
        invoice = self.submitted_invoice(datetime.date(2026, 4, 20),
                                         datetime.date(2026, 5, 5), "BILL-M7003-JUNE")
        self.applied_payment(invoice, 100000, datetime.date(2026, 5, 20),
                             datetime.date(2026, 5, 20), "synthetic-may-payment")
        record_retraction(invoice, _aware_instant(2026, 6, 20))

        may = self.aging(APRIL_START, MAY_END)
        row = self.row_at(may, invoice.pk)
        # Still an open, partially paid receivable on May 31: the retraction is
        # a June fact and cannot remove it from May.
        self.assertEqual(row["applied_cents"], 100000)
        self.assertEqual(row["balance_cents"], 300000)
        self.assertEqual(row["aging_bucket"], AGING_1_30)  # due May 5: 26 days
        self.assertNotIn(invoice.pk, self.historical_rows(may))
        self.assertEqual(may["outstanding_cents"], 700000)  # 400000 + 300000

        june = self.aging(MAY_START, JUNE_END)
        self.assertNotIn(invoice.pk, self.bucket_rows(june))
        historical = self.historical_rows(june)
        self.assertEqual(historical[invoice.pk]["kind"], "Retracted (awaiting replacement)")
        self.assertEqual(historical[invoice.pk]["applied_cents"], 100000)
        # The retracted invoice leaves the outstanding total; the other one stays.
        self.assertEqual(june["outstanding_cents"], 400000)

    def test_an_invoice_submitted_after_the_as_of_date_is_awaiting_not_aged(self):
        invoice = self.unsubmitted_invoice(datetime.date(2026, 4, 27),
                                           datetime.date(2026, 4, 20))
        may = self.aging(APRIL_START, MAY_END)
        awaiting = {row["invoice_id"]: row for row in may["awaiting_submission"]}
        # Finalized but never submitted: Awaiting submission, never overdue,
        # even though its accepted due date has passed (DEC-M3-QUEUE-001).
        self.assertEqual(awaiting[invoice.pk]["aging_bucket"], AGING_CURRENT)
        self.assertEqual(awaiting[invoice.pk]["days_past_due"], 0)
        self.assertIsNone(awaiting[invoice.pk]["awaiting_reason"])
        self.assertNotIn(invoice.pk, self.bucket_rows(may))

        # Submitting it today (real clock) cannot make it a submitted invoice
        # of May: the May reading gains a dated disclosure, not a bucket row.
        with mock.patch.object(core_finalize, "_utc_now", return_value=timezone.now()):
            mark_submitted(invoice, "BILL-M7003-LATE")
        later_may = self.aging(APRIL_START, MAY_END)
        self.assertNotIn(invoice.pk, self.bucket_rows(later_may))
        awaiting = {row["invoice_id"]: row for row in later_may["awaiting_submission"]}
        self.assertIn(invoice.pk, awaiting)
        self.assertIn("submission was recorded", awaiting[invoice.pk]["awaiting_reason"])
        self.assertIn(ro.SUBMITTED_AFTER_AS_OF, self.disclosure_kinds(later_may))

        # At a date on or after the recorded submission it ages normally.
        today = timezone.localdate()
        current = self.aging(APRIL_START, today)
        row = self.row_at(current, invoice.pk)
        self.assertGreater(row["days_past_due"], 0)
        self.assertNotIn(invoice.pk,
                         {r["invoice_id"] for r in current["awaiting_submission"]})

    def test_a_void_with_no_recorded_date_is_disclosed_not_guessed(self):
        doomed = self.unsubmitted_invoice(datetime.date(2026, 4, 20),
                                          datetime.date(2026, 5, 5))
        void_invoice(doomed, "Finalized in error before submission.")

        may = self.aging(APRIL_START, MAY_END)
        # No action records a void date, so May 31 cannot be decided either way:
        # the invoice is excluded from every as-of total and disclosed instead.
        self.assertNotIn(doomed.pk, self.bucket_rows(may))
        self.assertNotIn(doomed.pk, self.historical_rows(may))
        self.assertNotIn(doomed.pk,
                         {row["invoice_id"] for row in may["awaiting_submission"]})
        disclosures = {row["kind"]: row for row in may["unsupported_history"]}
        self.assertIn(ro.UNDATED_VOID, disclosures)
        self.assertEqual(disclosures[ro.UNDATED_VOID]["invoice_id"], doomed.pk)
        self.assertEqual(doomed.number, disclosures[ro.UNDATED_VOID]["reference"])
        self.assertNotIn(doomed.pk,
                         {row["invoice_id"] for row in may["buckets"][0]["invoices"]})

        # At a date on or after the void was written down, it is history — the
        # accepted current Receivables behavior, unchanged.
        today = timezone.localdate()
        current = self.aging(APRIL_START, today)
        self.assertEqual(self.historical_rows(current)[doomed.pk]["kind"], "Void")
        self.assertNotIn(doomed.pk, self.bucket_rows(current))
        self.assertEqual(current["unsupported_history"], [])

    def test_a_replacement_recorded_later_is_history_only_from_its_own_date(self):
        original = self.submitted_invoice(datetime.date(2026, 4, 20),
                                          datetime.date(2026, 5, 5), "BILL-M7003-CHAIN")
        record_retraction(original, _aware_instant(2026, 6, 20))
        replacement = create_replacement(original, datetime.date(2026, 7, 5))

        # On May 31 the chain had not begun: the record's own dates still put
        # the original in active A/R, aged by its own due date.
        may = self.aging(APRIL_START, MAY_END)
        row = self.row_at(may, original.pk)
        self.assertEqual(row["balance_cents"], 400000)
        self.assertEqual(row["aging_bucket"], AGING_1_30)  # due May 5: 26 days
        self.assertNotIn(original.pk, self.historical_rows(may))

        # On June 30 the retraction has arrived but the replacement draft has
        # not been written yet, so the record shows a retraction with no
        # successor — never "Replaced" at a date before the successor existed.
        june = self.aging(MAY_START, JUNE_END)
        self.assertEqual(self.historical_rows(june)[original.pk]["kind"],
                         "Retracted (awaiting replacement)")
        self.assertNotIn(replacement.pk, self.historical_rows(june))
        self.assertNotIn(replacement.pk, self.bucket_rows(june))

        # Today, after the linking action, it is a replaced original, and the
        # unissued replacement draft stays informational history, never a
        # receivable.
        today = timezone.localdate()
        current = self.aging(APRIL_START, today)
        historical = self.historical_rows(current)
        self.assertEqual(historical[original.pk]["kind"], "Replaced (historical)")
        self.assertEqual(historical[replacement.pk]["kind"],
                         "Replacement draft in progress")
        self.assertNotIn(replacement.pk, self.bucket_rows(current))
        self.assertNotIn(original.pk, self.bucket_rows(current))
        self.assertNotIn(original.pk,
                         {row["invoice_id"] for row in current["awaiting_submission"]})

    # --- legacy archives and the accepted current view -------------------------
    def test_a_legacy_archive_reviewed_after_the_as_of_date_is_a_gap_then(self):
        archive = LegacyInvoice.objects.create(
            client=self.billing_client, original_id="L-M7003",
            original_total_cents=200000, known_balance_cents=200000,
            reviewed_at=timezone.now(), reviewer="owner",
            evidence_source="prior owner statement summary")
        settled = LegacyInvoice.objects.create(
            client=self.billing_client, original_id="L-M7003-SETTLED",
            externally_settled=True, reviewed_at=timezone.now(),
            evidence_source="prior owner statement summary")

        may = self.aging(APRIL_START, MAY_END)
        legacy = {row["legacy_id"]: row for row in may["legacy"]}
        # The review is a today fact, so on May 31 the archive was not yet a
        # reviewed baseline: a review-queue gap, disclosed and outside totals.
        self.assertEqual(legacy[archive.pk]["status"], "needs_review")
        self.assertIsNone(legacy[archive.pk]["remaining_cents"])
        self.assertTrue(legacy[archive.pk]["needs_reconstruction"])
        self.assertEqual(may["legacy_outstanding_cents"], 0)
        self.assertIn(ro.ARCHIVE_REVIEWED_AFTER_AS_OF, self.disclosure_kinds(may))
        # An externally settled archive is a reconstruction gap at any date,
        # never an ordinary paid/unpaid receivable (M3-005).
        self.assertTrue(legacy[settled.pk]["externally_settled"])
        self.assertTrue(legacy[settled.pk]["needs_reconstruction"])
        self.assertIsNone(legacy[settled.pk]["remaining_cents"])
        self.assertGreaterEqual(may["unbilled_count"], 1)

        today = timezone.localdate()
        current = self.aging(APRIL_START, today)
        legacy = {row["legacy_id"]: row for row in current["legacy"]}
        # Reviewed by that date, the same archive is an open reviewed balance.
        self.assertEqual(legacy[archive.pk]["status"], "open")
        self.assertEqual(legacy[archive.pk]["remaining_cents"], 200000)
        self.assertEqual(current["legacy_outstanding_cents"], 200000)
        self.assertEqual(current["unsupported_history"], [])

    def test_the_as_of_read_is_the_accepted_current_projection_on_its_own_date(self):
        """Today, the as-of read reproduces the accepted current projection."""
        self.applied_payment(self.invoice, 100000, timezone.localdate(),
                             timezone.localdate(), "synthetic-current-partial")
        voided = self.unsubmitted_invoice(datetime.date(2026, 4, 20),
                                          datetime.date(2026, 5, 5))
        void_invoice(voided, "Finalized in error before submission.")
        LegacyInvoice.objects.create(
            client=self.billing_client, original_id="L-M7003",
            externally_settled=True, reviewed_at=timezone.now(),
            evidence_source="prior owner statement summary")

        today = timezone.localdate()
        report = self.aging(APRIL_START, today)
        current = recv.build_receivables(today)
        attention = current["attention"]

        self.assertEqual(report["outstanding_cents"], attention["outstanding_cents"])
        self.assertEqual(report["open_count"], attention["open_count"])
        self.assertEqual(report["overdue_count"], attention["overdue_count"])
        self.assertEqual(report["awaiting_count"], attention["awaiting_count"])
        self.assertEqual(report["paid_count"], len(current["paid"]))
        self.assertEqual(report["legacy_outstanding_cents"],
                         attention["legacy_outstanding_cents"])
        self.assertEqual(self.historical_rows(report).keys(),
                         {row["invoice"].pk for row in current["historical"]})
        for bucket in AGING_BUCKETS:
            self.assertEqual(
                {row["invoice_id"] for row in
                 next(b for b in report["buckets"] if b["bucket"] == bucket)["invoices"]},
                {p["invoice"].pk for p in current["aging_groups"][bucket]},
                bucket)
        # Nothing in the book is undated when the as-of date is today.
        self.assertEqual(report["unsupported_history"], [])


class MonthReviewPageTests(LoggedInBookTestBase):
    def _page(self, month="2026-04-01"):
        response = self.client.get(f"/reports/months/{month}/")
        self.assertEqual(response.status_code, 200)
        return response

    def _post(self, digest, *, request_id=None, confirm="yes", reason=REVIEW_REASON,
              month="2026-04-01"):
        return self.client.post(f"/reports/months/{month}/", {
            "action": "confirm",
            "preview_digest": digest,
            "request_id": str(request_id or uuid.uuid4()),
            "reason": reason,
            "confirm": confirm,
        }, follow=True)

    def _messages(self, response):
        return [str(message) for message in response.context["messages"]]

    def test_index_lists_months_with_derived_states(self):
        response = self.client.get("/reports/months/?start=2026-04-01&end=2026-05-31")
        months = {row["month_start"]: row
                  for row in response.context["index"]["months"]}
        self.assertEqual(months["2026-04-01"]["status"], mr.REVIEW_NOT_REVIEWED)
        self.assertEqual(months["2026-04-01"]["signoff_count"], 0)

    def test_month_page_previews_readiness_and_the_open_confirmation(self):
        response = self._page()
        view = response.context["view"]
        self.assertTrue(view["ready"], view["blockers"])
        followups = {row["kind"] for row in view["followups"]}
        self.assertIn(mr.FOLLOWUP_UNPAID_INVOICES, followups)
        self.assertIn(mr.FOLLOWUP_UNBILLED_WORK, followups)
        self.assertEqual(view["review"]["status"], mr.REVIEW_NOT_REVIEWED)
        self.assertEqual(view["review"]["signoffs"], [])
        # The form carries the exact previewed digest and a fresh request id.
        self.assertContains(response, view["readiness_digest"])
        self.assertContains(response, str(response.context["signoff_request_id"]))

    def test_confirm_records_the_signoff_and_writes_nothing_else(self):
        view = self._page().context["view"]
        before = self.ledger_counts()
        response = self._post(view["readiness_digest"])
        self.assertEqual(response.status_code, 200)  # after the PRG follow
        self.assertEqual(MonthReview.objects.count(), 1)
        review = MonthReview.objects.get()
        self.assertEqual(review.reviewer, "synthetic-owner")
        self.assertEqual(review.review_reason, REVIEW_REASON)
        self.assertEqual(review.revision, 1)
        self.assertEqual(self.ledger_counts(), before)
        self.assertTrue(any("marked reviewed" in message
                            for message in self._messages(response)))
        # Afterwards the page shows the month current and offers no reconfirm.
        after = self._page()
        self.assertEqual(after.context["view"]["review"]["status"],
                         mr.REVIEW_CURRENT)
        self.assertNotIn(b'name="action" value="confirm"', after.content)

    def test_confirmation_without_the_explicit_checkbox_refuses(self):
        digest = self._page().context["view"]["readiness_digest"]
        response = self._post(digest, confirm="")
        self.assertEqual(MonthReview.objects.count(), 0)
        self.assertTrue(any("explicit confirmation" in message
                            for message in self._messages(response)))

    def test_confirmation_without_reason_words_refuses(self):
        digest = self._page().context["view"]["readiness_digest"]
        response = self._post(digest, reason="")
        self.assertEqual(MonthReview.objects.count(), 0)
        self.assertTrue(any("refused" in message or "required" in message
                            or "words" in message
                            for message in self._messages(response)))

    def test_a_stale_preview_is_refused_and_a_reload_is_pointed_to(self):
        digest = self._page().context["view"]["readiness_digest"]
        self._confirmed_week(datetime.date(2026, 4, 20))  # a new follow-up
        response = self._post(digest)
        self.assertEqual(MonthReview.objects.count(), 0)
        self.assertTrue(any("Reload" in message
                            for message in self._messages(response)))

    def test_a_blocker_that_arrived_after_the_preview_refuses_the_signoff(self):
        digest = self._page().context["view"]["readiness_digest"]
        self.movement(self.bank, -1500, on=datetime.date(2026, 4, 20),
                      description="Late synthetic row")
        before = self.ledger_counts()
        response = self._post(digest)
        self.assertEqual(MonthReview.objects.count(), 0)
        self.assertEqual(self.ledger_counts(), before)
        self.assertTrue(any("block" in message.lower()
                            for message in self._messages(response)))

    def test_an_exact_replay_records_one_signoff_and_returns_the_recorded_one(self):
        digest = self._page().context["view"]["readiness_digest"]
        request_id = uuid.uuid4()
        first = self._post(digest, request_id=request_id)
        again = self._post(digest, request_id=request_id)
        self.assertEqual(MonthReview.objects.count(), 1)
        self.assertTrue(any("already reviewed" in message
                            for message in self._messages(again)))
        self.assertEqual(MonthReview.objects.get().review_reason, REVIEW_REASON)
        del first

    def test_a_competing_second_request_is_refused_and_the_decision_stands(self):
        digest = self._page().context["view"]["readiness_digest"]
        self._post(digest)
        response = self._post(digest, reason="A second competing decision.")
        self.assertEqual(MonthReview.objects.count(), 1)
        standing = MonthReview.objects.get()
        self.assertEqual(standing.review_reason, REVIEW_REASON)
        self.assertTrue(any("competing" in message.lower() or "already" in message.lower()
                            for message in self._messages(response)))

    def test_a_damaged_request_identity_refuses_without_recording(self):
        digest = self._page().context["view"]["readiness_digest"]
        response = self._post(digest, request_id="not-a-uuid")
        self.assertEqual(MonthReview.objects.count(), 0)
        self.assertTrue(any("request identity" in message
                            for message in self._messages(response)))

    def test_the_needs_recheck_page_explains_the_derivation_and_reopens_the_form(self):
        self.signoff()
        self.move_to_recheck(self.april_period(self.bank))
        response = self._page()
        view = response.context["view"]
        self.assertEqual(view["review"]["status"], mr.REVIEW_NEEDS_RECHECK)
        self.assertEqual([row["kind"] for row in view["review"]["needs_recheck_reasons"]],
                         [mr.IMPACT_RECONCILIATION_FLIP])
        # The prior decision stays inspectable on the page...
        self.assertContains(response, "Revision 1")
        self.assertContains(response, REVIEW_REASON)
        # ...and a reverifying confirmation reopens, appending revision 2.
        self.reconfirm_period(self.bank, APRIL_START, APRIL_END, close=OPENING_BANK)
        fresh = self._page()
        response = self._post(fresh.context["view"]["readiness_digest"],
                              reason="Re-reviewed after reconfirming checking.")
        self.assertEqual(MonthReview.objects.count(), 2)
        self.assertEqual([row.revision for row in MonthReview.objects.order_by("revision")],
                         [1, 2])
        del fresh
