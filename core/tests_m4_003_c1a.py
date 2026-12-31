"""M4-003 C1a: durable owner-explicit receipt-component review + posting service.

Controlling documents: M4_EXECUTION_PLAN.md C1a acceptance, M4_003_TICKET.md,
M3_M4_HANDOFF.md (funding provenance), M0_ACCOUNTING_CONTRACT.md posting
examples, M0_POSTING_RULES.md invariants 1-4, LOCKED M3-DEST-001, OPEN
M4-PAY-001 / M4-MILE-001.

These tests assert the actual account codes/roles and durable source IDs behind
each posting — not merely balanced totals — and test the review/posting
boundary itself: prepare never writes; confirm posts once, replays exactly,
refuses changed facts, never re-posts already-posted history, and rolls back
completely on a late failure. The service is the gate only: no routes or UI.
"""
import inspect
import threading
from datetime import date
from decimal import Decimal

from django.db import connections, IntegrityError, transaction
from django.test import TestCase, TransactionTestCase

from core import funds
from core import ledger, ledger_corrections as corrections
from core import ledger_cutover as cv
from core import ledger_mapping as lm
from core import posting
from core import receipt_review as rr
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CLIENT_PAYMENT_RECEIVED,
    CLIENT_PAYMENT_REVERSED,
    CURRENCY_USD,
    Client,
    ClientFundClassification,
    ClientPayment,
    FinancialAccount,
    FUND_PURPOSE_ACCIDENTAL_CREDIT,
    FUND_PURPOSE_OTHER_REVIEWED,
    FUND_PURPOSE_SERVICE_ADVANCE,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PeriodImpact,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    ReceiptComponentReview,
    ReceiptReviewImmutableError,
    StatementReconciliation,
)

MARCH = date(2026, 3, 1)
REVENUE = "4000"
CREDITS = "2100"
DRAW = "3200"
REIMBURSEMENTS = "4100"


def _fa(name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS):
    return FinancialAccount.objects.create(
        name=name, account_type=account_type, ownership=ownership
    )


class ReceiptReviewServiceTests(TestCase):
    def setUp(self):
        self.client = Client.objects.create(name="Acme")
        self.biz_bank = _fa("Business Checking")
        self.personal_bank = _fa("Personal Checking", ownership=OWNERSHIP_PERSONAL)
        ledger.ensure_chart()
        self.bank_code = LedgerAccount.objects.get(source_account=self.biz_bank).code

    # helpers ---------------------------------------------------------------
    def _receipt(self, amount_cents, destination=None, request_id="req-1", **overrides):
        fields = {
            "client": self.client,
            "request_id": request_id,
            "amount_cents": amount_cents,
            "status": CLIENT_PAYMENT_RECEIVED,
            "received_on": MARCH,
            "destination_account": destination if destination is not None else self.biz_bank,
            "recorded_by": "owner",
        }
        fields.update(overrides)
        return ClientPayment.objects.create(**fields)

    def _comps(self, service=0, reimbursement=0, credit=0, advance=0):
        return {
            "service_cents": service,
            "reimbursement_cents": reimbursement,
            "credit_cents": credit,
            "advance_cents": advance,
        }

    def _prepare(self, payment, comps):
        return rr.prepare_receipt_review(payment, comps)

    def _confirm(self, payment, comps, plan=None, **overrides):
        plan = plan if plan is not None else self._prepare(payment, comps)
        kwargs = {
            "actor": "owner",
            "reason": "reviewed receipt",
            "expected_signature": plan.signature,
            "reviewed_on": date(2026, 3, 2),
        }
        kwargs.update(overrides)
        return rr.confirm_receipt_review(payment, comps, **kwargs), plan

    def _code(self, account_id):
        return LedgerAccount.objects.get(pk=account_id).code

    def _lines(self, entry_id):
        return sorted(
            (self._code(l.account_id), l.direction, l.amount_cents)
            for l in JournalLine.objects.filter(entry_id=entry_id)
        )

    def _expect(self, entry_id, expected):
        self.assertEqual(self._lines(entry_id), sorted(expected))

    def _review(self, payment):
        return ReceiptComponentReview.objects.get(payment=payment)

    def _nothing_written(self):
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual(PeriodImpact.objects.count(), 0)

    def _legacy_receipt_posting(self, payment, *, event_key, revision=7, service_cents=None):
        """A pre-M4-003 original receipt posted under an arbitrary event key."""
        service_cents = payment.amount_cents if service_cents is None else service_cents
        lines = [
            {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
             "direction": "debit", "amount_cents": payment.amount_cents},
            {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
             "direction": "credit", "amount_cents": service_cents},
        ]
        if service_cents != payment.amount_cents:
            # Keep the historical entry balanced: the remainder was booked as
            # reimbursement income under the old flow.
            lines.append(
                {"account_id": LedgerAccount.objects.get(code=REIMBURSEMENTS).pk,
                 "direction": "credit", "amount_cents": payment.amount_cents - service_cents}
            )
        return posting.post_event(
            event_key=event_key, revision=revision, currency=CURRENCY_USD,
            economic_date=payment.received_on, actor="legacy", reason="legacy import",
            lines=lines,
            source_refs=[{"kind": "m3_receipt", "ref": str(payment.pk)}],
        )

    # --- Acceptance postings: exact accounts, not just totals ---------------

    def test_business_service_plus_credit_posts_once_with_durable_review(self):
        r = self._receipt(12000, request_id="req-120")
        out, _ = self._confirm(r, self._comps(service=10000, credit=2000))
        self.assertTrue(out.posting_created)
        self.assertFalse(out.replayed)
        self._expect(out.entry_id, [
            (self.bank_code, "debit", 12000),
            (REVENUE, "credit", 10000),
            (CREDITS, "credit", 2000),
        ])
        review = self._review(r)
        self.assertEqual(
            (review.service_cents, review.reimbursement_cents,
             review.credit_cents, review.advance_cents),
            (10000, 0, 2000, 0),
        )
        self.assertEqual(review.receipt_amount_cents, 12000)
        self.assertEqual(review.event_key, f"evt-receipt-{r.pk}")
        self.assertEqual(review.revision, 1)
        self.assertEqual(review.posting_record_id, out.posting_record_id)
        self.assertEqual(review.entry_id, out.entry_id)
        self.assertEqual(PostingRecord.objects.filter(event_key=out.event_key).count(), 1)
        # The confirmation genuinely completed the standing remainder purpose.
        self.assertEqual(
            ClientFundClassification.objects.get(payment=r).purpose,
            FUND_PURPOSE_ACCIDENTAL_CREDIT,
        )

    def test_reimbursement_income_is_its_own_role(self):
        r = self._receipt(15000, request_id="req-150")
        out, _ = self._confirm(r, self._comps(service=10000, reimbursement=5000))
        self._expect(out.entry_id, [
            (self.bank_code, "debit", 15000),
            (REVENUE, "credit", 10000),
            (REIMBURSEMENTS, "credit", 5000),
        ])
        self.assertEqual(self._review(r).reimbursement_cents, 5000)
        # A reimbursement remainder is not a funding-purpose classification.
        self.assertEqual(ClientFundClassification.objects.count(), 0)

    def test_advance_recognized_once_but_distinguished_from_service(self):
        r = self._receipt(10000, request_id="req-adv")
        out, _ = self._confirm(r, self._comps(advance=10000))
        self._expect(out.entry_id, [
            (self.bank_code, "debit", 10000),
            (REVENUE, "credit", 10000),
        ])
        review = self._review(r)
        # Both recognized as service revenue, durably kept separate.
        self.assertEqual((review.advance_cents, review.service_cents), (10000, 0))
        self.assertEqual(
            ClientFundClassification.objects.get(payment=r).purpose,
            FUND_PURPOSE_SERVICE_ADVANCE,
        )
        self.assertEqual(
            sum(l.amount_cents for l in JournalLine.objects.filter(
                account__code=REVENUE, direction="credit")), 10000,
        )

    def test_service_and_advance_in_one_receipt_stay_separate_components(self):
        r = self._receipt(15000, request_id="req-mix")
        out, _ = self._confirm(r, self._comps(service=10000, advance=5000))
        self._expect(out.entry_id, [
            (self.bank_code, "debit", 15000),
            (REVENUE, "credit", 15000),
        ])
        review = self._review(r)
        self.assertEqual((review.service_cents, review.advance_cents), (10000, 5000))

    def test_personal_destination_posts_owner_draw_never_business_cash(self):
        r = self._receipt(25000, self.personal_bank, request_id="req-personal")
        out, _ = self._confirm(r, self._comps(service=25000))
        self._expect(out.entry_id, [
            (DRAW, "debit", 25000),
            (REVENUE, "credit", 25000),
        ])
        # Personal activity never becomes a business cash asset.
        self.assertEqual(LedgerAccount.objects.filter(source_account=self.personal_bank).count(), 0)
        self.assertEqual(self._review(r).destination_account_id, self.personal_bank.pk)

    def test_exact_awkward_cent_split(self):
        r = self._receipt(12345, request_id="req-odd")
        out, _ = self._confirm(r, self._comps(service=7777, reimbursement=4568))
        self._expect(out.entry_id, [
            (self.bank_code, "debit", 12345),
            (REVENUE, "credit", 7777),
            (REIMBURSEMENTS, "credit", 4568),
        ])

    def test_event_key_is_derived_and_caller_cannot_supply_it(self):
        parameters = inspect.signature(rr.confirm_receipt_review).parameters
        self.assertNotIn("event_key", parameters)
        self.assertNotIn("revision", parameters)
        r = self._receipt(9000, request_id="req-key")
        out, _ = self._confirm(r, self._comps(service=9000))
        self.assertEqual(out.event_key, f"evt-receipt-{r.pk}")
        self.assertEqual(out.revision, 1)

    # --- prepare is read-only -------------------------------------------------

    def test_prepare_and_status_reads_write_nothing(self):
        r = self._receipt(12000, request_id="req-prepare")
        self._nothing_written()
        plan = self._prepare(r, self._comps(service=10000, credit=2000))
        self.assertTrue(plan.ok)
        self.assertEqual(
            sorted((row["code"], row["direction"], row["amount_cents"]) for row in plan.preview_lines),
            sorted([(self.bank_code, "debit", 12000), (REVENUE, "credit", 10000),
                    (CREDITS, "credit", 2000)]),
        )
        status = rr.receipt_review_status(r)
        self.assertFalse(status["reviewed"])
        self.assertFalse(status["posted"])
        self.assertIn(rr.MISSING_COMPONENTS, status["missing_facts"])
        self._nothing_written()

    # --- Missing facts stay Needs Review; nothing is inferred -----------------

    def test_blank_components_never_default_to_service(self):
        r = self._receipt(12000, request_id="req-blank")
        with self.assertRaises(rr.ReceiptReviewUnresolved) as cm:
            self._prepare(r, None)
        self.assertIn(rr.MISSING_COMPONENTS, cm.exception.missing_facts)
        with self.assertRaises(rr.ReceiptReviewUnresolved) as cm:
            self._prepare(r, {"service_cents": 12000})
        self.assertTrue(any(f.startswith(rr.MISSING_COMPONENT) for f in cm.exception.missing_facts))
        with self.assertRaises(rr.ReceiptReviewUnresolved):
            self._confirm(r, None)
        self._nothing_written()

    def test_component_total_mismatch_refused(self):
        r = self._receipt(12000, request_id="req-total")
        with self.assertRaises(rr.ReceiptReviewUnresolved) as cm:
            self._prepare(r, self._comps(service=10000, credit=1000))
        self.assertIn(rr.COMPONENT_TOTAL, cm.exception.missing_facts)
        self._nothing_written()

    def test_invalid_component_values_refused(self):
        r = self._receipt(12000, request_id="req-invalid")
        bad_values = [True, -100, 10.5, "100", Decimal("100.005"), None]
        for bad in bad_values:
            comps = self._comps(service=12000)
            comps["credit_cents"] = bad
            with self.assertRaises(rr.ReceiptReviewInvalid, msg=repr(bad)):
                self._prepare(r, comps)
        self._nothing_written()

    def test_mileage_component_has_a_dedicated_credit(self):
        payment = self._receipt(12000, request_id="req-mileage")
        parts = dict(self._comps(service=9000), mileage_cents=3000)
        result, _ = self._confirm(payment, parts)
        self._expect(result.entry_id, [(self.bank_code, "debit", 12000),
                     (REVENUE, "credit", 9000), ("4110", "credit", 3000)])
        self.assertEqual(self._review(payment).mileage_cents, 3000)

    def test_missing_destination_or_date_stays_needs_review(self):
        r1 = self._receipt(12000, request_id="req-dest", destination=None)
        r1.destination_account = None
        r1.save()
        with self.assertRaises(rr.ReceiptReviewUnresolved) as cm:
            self._prepare(r1, self._comps(service=12000))
        self.assertIn(rr.MISSING_DESTINATION, cm.exception.missing_facts)

        r2 = self._receipt(12000, request_id="req-date", received_on=None)
        with self.assertRaises(rr.ReceiptReviewUnresolved) as cm:
            self._prepare(r2, self._comps(service=12000))
        self.assertIn(rr.MISSING_DATE, cm.exception.missing_facts)
        self._nothing_written()

    def test_pending_payment_is_not_reviewed_as_received(self):
        r = self._receipt(12000, request_id="req-pending", status="pending")
        with self.assertRaises(rr.ReceiptReviewUnresolved) as cm:
            self._prepare(r, self._comps(service=12000))
        self.assertIn(rr.MISSING_PAYMENT, cm.exception.missing_facts)
        self._nothing_written()

    # --- Standing funding purpose is never silently overwritten ---------------

    def test_mixed_credit_and_advance_blocked_for_review(self):
        r = self._receipt(12000, request_id="req-credit-advance")
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=9000, credit=1000, advance=2000))
        self.assertIn(rr.MIXED_PURPOSES, cm.exception.missing_facts)
        self._nothing_written()

    def test_conflicting_standing_purpose_refused_not_overwritten(self):
        r = self._receipt(12000, request_id="req-purpose")
        funds.classify_funds(r, FUND_PURPOSE_ACCIDENTAL_CREDIT, reviewed_on=MARCH)
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=12000))
        self.assertIn(rr.CONFLICTING_PURPOSE, cm.exception.missing_facts)
        self.assertEqual(
            ClientFundClassification.objects.get(payment=r).purpose,
            FUND_PURPOSE_ACCIDENTAL_CREDIT,
        )
        self._nothing_written()

    def test_other_reviewed_purpose_has_no_accepted_mapping_yet(self):
        r = self._receipt(12000, request_id="req-other")
        funds.classify_funds(r, FUND_PURPOSE_OTHER_REVIEWED, reviewed_on=MARCH)
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=10000, credit=2000))
        self.assertIn(rr.UNMAPPED_PURPOSE, cm.exception.missing_facts)
        self._nothing_written()

    # --- Execution freshness: post-preview changes are refused -----------------

    def test_status_change_after_prepare_refused(self):
        r = self._receipt(12000, request_id="req-status")
        plan = self._prepare(r, self._comps(service=12000))
        ClientPayment.objects.filter(pk=r.pk).update(status=CLIENT_PAYMENT_REVERSED)
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=12000), plan=plan)
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        self._nothing_written()

    def test_destination_or_date_change_after_prepare_refused(self):
        r = self._receipt(12000, request_id="req-destmove")
        plan = self._prepare(r, self._comps(service=12000))
        ClientPayment.objects.filter(pk=r.pk).update(destination_account=self.personal_bank)
        with self.assertRaises(rr.ReceiptReviewConflict):
            self._confirm(r, self._comps(service=12000), plan=plan)
        self._nothing_written()

        r2 = self._receipt(12000, request_id="req-datmove")
        plan2 = self._prepare(r2, self._comps(service=12000))
        ClientPayment.objects.filter(pk=r2.pk).update(received_on=date(2026, 3, 5))
        with self.assertRaises(rr.ReceiptReviewConflict):
            self._confirm(r2, self._comps(service=12000), plan=plan2)
        self._nothing_written()

    def test_account_facts_change_after_prepare_refused(self):
        r = self._receipt(12000, request_id="req-acctmove")
        plan = self._prepare(r, self._comps(service=12000))
        FinancialAccount.objects.filter(pk=self.biz_bank.pk).update(
            ownership=OWNERSHIP_PERSONAL
        )
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(
                r, self._comps(service=12000), plan=plan,
                expected_source_identity=plan.source_identity["destination"],
            )
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        self._nothing_written()

    # --- Source evidence is part of the reviewed facts (C1a-F2) ----------------

    def test_reference_change_after_prepare_refused(self):
        # The preview signature binds the receipt's own source evidence. A
        # reference edited after the preview is a stale plan, never a silent
        # re-binding of the review to different evidence.
        r = self._receipt(12000, request_id="req-evid-ref", reference="stmt-2026-03-01")
        plan = self._prepare(r, self._comps(service=12000))
        self.assertEqual(plan.source_identity["evidence"]["reference"], "stmt-2026-03-01")
        ClientPayment.objects.filter(pk=r.pk).update(reference="stmt-2026-03-01-copy")
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=12000), plan=plan)
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        self._nothing_written()

    def test_evidence_note_change_after_prepare_refused(self):
        r = self._receipt(12000, request_id="req-evid-note", evidence_note="wire ref 77-171")
        plan = self._prepare(r, self._comps(service=12000))
        self.assertEqual(plan.source_identity["evidence"]["evidence_note"], "wire ref 77-171")
        ClientPayment.objects.filter(pk=r.pk).update(evidence_note="wire ref 77-172")
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=12000), plan=plan)
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        self._nothing_written()

    def test_durable_review_binds_the_evidence_the_owner_reviewed(self):
        # The accepted review stores the evidence it was previewed against, so
        # the durable record says which source evidence the posting stands on.
        r = self._receipt(
            12000, request_id="req-evid-durable",
            reference="stmt-03", evidence_note="matches statement line 14",
        )
        out, plan = self._confirm(r, self._comps(service=10000, credit=2000))
        review = self._review(r)
        self.assertEqual(review.source_identity["evidence"], plan.source_identity["evidence"])
        self.assertEqual(
            review.source_identity["evidence"],
            {"reference": "stmt-03", "evidence_note": "matches statement line 14"},
        )
        self.assertEqual(out.review_signature, review.review_signature)
        # A later evidence edit does not replay against the accepted review: the
        # durable review no longer matches the receipt, which only an explicit
        # linked correction can resolve.
        ClientPayment.objects.filter(pk=r.pk).update(reference="stmt-04")
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=10000, credit=2000), plan=plan)
        self.assertIn(rr.CHANGED_FACTS, cm.exception.missing_facts)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)

    # --- The chart link the command itself creates (C1a-F3) -------------------

    def test_first_post_to_an_unlinked_destination_replays_its_own_preview(self):
        # A business-owned real account created after the chart run has no ledger
        # link yet. The preview names the deterministic chart code the accepted
        # chart gives it, the confirmation creates exactly that link, and the same
        # exact command then replays instead of conflicting with its own effect.
        account = FinancialAccount.objects.create(
            name="New receipt destination",
            account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS,
        )
        self.assertFalse(LedgerAccount.objects.filter(source_account=account).exists())
        r = self._receipt(12000, destination=account, request_id="req-newacct")
        plan = self._prepare(r, self._comps(service=12000))
        self.assertEqual(plan.source_identity["destination"]["ledger_account"], None)
        self.assertEqual(
            plan.source_identity["destination_binding"]["link_code"], f"FA-{account.pk}"
        )
        self.assertEqual(
            plan.source_identity["destination_binding"]["link_mode"],
            rr.COMMAND_OWNED_LINK_MODE,
        )

        first, _ = self._confirm(
            r, self._comps(service=12000), plan=plan,
            expected_source_identity=plan.source_identity["destination"],
        )
        linked = LedgerAccount.objects.get(source_account=account)
        self.assertEqual(linked.code, f"FA-{account.pk}")

        second, _ = self._confirm(
            r, self._comps(service=12000), plan=plan,
            expected_source_identity=plan.source_identity["destination"],
        )
        self.assertTrue(second.replayed)
        self.assertFalse(second.posting_created)
        self.assertFalse(second.review_created)
        self.assertEqual(first.entry_id, second.entry_id)
        self.assertEqual(first.review_id, second.review_id)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PeriodImpact.objects.count(), 0)
        # The durable review binds the destination the owner previewed; the
        # journal line carries the link the posting actually realized, and the
        # durable record stores that realized identity for replay comparison.
        review = self._review(r)
        self.assertEqual(review.source_identity["destination"]["ledger_account"], None)
        self.assertEqual(
            review.source_identity["destination_binding"]["link_code"], linked.code
        )
        self.assertEqual(
            review.source_identity["destination_realized"],
            {
                "account_id": account.pk,
                "account_ownership": OWNERSHIP_BUSINESS,
                "account_type": ACCOUNT_TYPE_CHECKING,
                "account_currency": CURRENCY_USD,
                "ledger_account": {
                    "id": linked.pk, "code": linked.code, "role": linked.role,
                },
            },
        )
        self._expect(first.entry_id, [(linked.code, "debit", 12000), (REVENUE, "credit", 12000)])

    def test_unlinked_first_confirm_replays_without_guided_identity(self):
        # The same command-owned transition without the guided destination
        # identity: first confirm posts, the same exact plan replays, and a
        # fresh preview after the link exists also replays.
        account = FinancialAccount.objects.create(
            name="Unguided new destination",
            account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS,
        )
        r = self._receipt(12000, destination=account, request_id="req-newacct-unguided")
        comps = self._comps(service=12000)
        plan = self._prepare(r, comps)
        first, _ = self._confirm(r, comps, plan=plan)
        second, _ = self._confirm(r, comps, plan=plan)
        self.assertTrue(second.replayed)
        self.assertEqual(first.entry_id, second.entry_id)
        out3, _ = self._confirm(r, comps)
        self.assertTrue(out3.replayed)
        self.assertEqual(out3.review_id, first.review_id)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)

    def test_existing_link_role_change_after_prepare_refused(self):
        # C1a-F3 (independent reproducer): a link that already stood at preview
        # is bound by its full row identity. Moving its role behind the plan's
        # back - even under the same code - is a changed fact, refused before
        # any chart, review, journal, posting or period-impact write.
        r = self._receipt(12000, request_id="req-role-change")
        plan = self._prepare(r, self._comps(service=12000))
        LedgerAccount.objects.filter(source_account=self.biz_bank).update(role="expense")
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=12000), plan=plan)
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        self._nothing_written()

    def test_existing_link_role_change_after_posting_conflicts(self):
        # The same movement after the review stands: the durable review no
        # longer matches the live link, which only an explicit linked
        # correction can resolve.
        r = self._receipt(12000, request_id="req-role-posted")
        comps = self._comps(service=12000)
        out, plan = self._confirm(r, comps)
        LedgerAccount.objects.filter(source_account=self.biz_bank).update(role="expense")
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, comps, plan=plan)
        self.assertIn(rr.CHANGED_FACTS, cm.exception.missing_facts)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(out.entry_id, self._review(r).entry_id)

    def test_link_row_replacement_same_code_after_prepare_refused(self):
        # Not merely a role edit: replacing the linked row itself - delete and
        # recreate with the same code and role, a different row id - moves the
        # bound row identity and is refused with no residue.
        r = self._receipt(12000, request_id="req-link-replaced")
        plan = self._prepare(r, self._comps(service=12000))
        old = LedgerAccount.objects.get(source_account=self.biz_bank)
        old.delete()
        LedgerAccount.objects.create(
            code=old.code, label=old.label, category=old.category, role=old.role,
            currency=old.currency, posting_allowed=True, source_account=self.biz_bank,
        )
        new = LedgerAccount.objects.get(source_account=self.biz_bank)
        self.assertNotEqual(new.pk, old.pk)
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=12000), plan=plan)
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        self._nothing_written()

    def test_deterministic_code_link_with_wrong_role_after_prepare_refused(self):
        # The command-owned exception is realized only by the exact chart role.
        # A link wearing the deterministic code but a moved role is refused,
        # not accepted as "the command's own link".
        account = FinancialAccount.objects.create(
            name="Wrong-role destination",
            account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS,
        )
        r = self._receipt(12000, destination=account, request_id="req-wrong-role")
        plan = self._prepare(r, self._comps(service=12000))
        LedgerAccount.objects.create(
            code=f"FA-{account.pk}", label="Hijacked link", category="expense",
            role="expense", currency=CURRENCY_USD, posting_allowed=True,
            source_account=account,
        )
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=12000), plan=plan)
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        self._nothing_written()

    def test_initial_link_account_currency_change_after_posting_refused(self):
        # C1a-F3 (fifth independent reproducer): the durable review stores the
        # exact destination identity its own posting stood on. Changing the
        # account's currency behind the accepted review - link untouched,
        # components unchanged - no longer equals that realized identity, so
        # the original plan is refused; only an explicit linked correction can
        # follow.
        account = FinancialAccount.objects.create(
            name="First use changed later",
            account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS,
        )
        r = self._receipt(12000, destination=account, request_id="req-firstuse-currency")
        comps = self._comps(service=12000)
        out, plan = self._confirm(r, comps)
        FinancialAccount.objects.filter(pk=account.pk).update(currency="CAD")
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, comps, plan=plan)
        self.assertIn(rr.CHANGED_FACTS, cm.exception.missing_facts)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PeriodImpact.objects.count(), 0)
        self.assertEqual(out.entry_id, self._review(r).entry_id)

    def test_initial_link_role_change_after_posting_refused(self):
        # Distinct from the currency move: retyping the realized link itself
        # after the review stands breaks the recorded realized identity too.
        # The durable binding is the command-owned preview, so this must be
        # caught by the realized comparison, not by the previewed binding.
        account = FinancialAccount.objects.create(
            name="First use role moved",
            account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS,
        )
        r = self._receipt(12000, destination=account, request_id="req-firstuse-role")
        comps = self._comps(service=12000)
        out, plan = self._confirm(r, comps)
        linked = LedgerAccount.objects.get(source_account=account)
        LedgerAccount.objects.filter(pk=linked.pk).update(role="expense")
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, comps, plan=plan)
        self.assertIn(rr.CHANGED_FACTS, cm.exception.missing_facts)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(out.entry_id, self._review(r).entry_id)

    def test_initial_link_ownership_change_after_posting_refused(self):
        # The realized identity binds ownership as well: turning the account
        # personal behind the accepted review is a changed fact, refused with
        # no residue, never re-derived into a no-link decision.
        account = FinancialAccount.objects.create(
            name="First use turned personal",
            account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS,
        )
        r = self._receipt(12000, destination=account, request_id="req-firstuse-personal")
        comps = self._comps(service=12000)
        out, plan = self._confirm(r, comps)
        FinancialAccount.objects.filter(pk=account.pk).update(ownership=OWNERSHIP_PERSONAL)
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, comps, plan=plan)
        self.assertIn(rr.CHANGED_FACTS, cm.exception.missing_facts)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(out.entry_id, self._review(r).entry_id)

    def test_ledger_link_with_a_different_code_after_prepare_refused(self):
        # Not a blanket allowance for link changes: a destination that acquires a
        # link carrying a code other than the one the preview named is a changed
        # fact, refused with no residue.
        account = FinancialAccount.objects.create(
            name="Redirected destination",
            account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS,
        )
        r = self._receipt(12000, destination=account, request_id="req-linkmove")
        plan = self._prepare(r, self._comps(service=12000))
        LedgerAccount.objects.create(
            code="FA-9001", label="Foreign link", category="asset", role="asset_cash",
            currency=CURRENCY_USD, posting_allowed=True, source_account=account,
        )
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=12000), plan=plan)
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        self._nothing_written()

    def test_incomplete_expected_destination_identity_refused(self):
        # A guided caller cannot weaken the destination binding by sending a
        # partial identity: it is refused as malformed before any write.
        r = self._receipt(12000, request_id="req-partial-ident")
        plan = self._prepare(r, self._comps(service=12000))
        partial = {"account_id": r.destination_account_id}
        with self.assertRaises(rr.ReceiptReviewInvalid):
            self._confirm(
                r, self._comps(service=12000), plan=plan, expected_source_identity=partial
            )
        self._nothing_written()

    def test_confirm_requires_the_previewed_signature(self):
        r = self._receipt(12000, request_id="req-sig")
        # A well-formed signature that is not *this* receipt's preview is a
        # freshness conflict: the confirmation must be bound to the preview the
        # owner was actually shown.
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            rr.confirm_receipt_review(
                r, self._comps(service=12000), actor="owner", reason="x",
                expected_signature="0" * 64,
            )
        self.assertIn(rr.STALE_PLAN, cm.exception.missing_facts)
        with self.assertRaises(rr.ReceiptReviewInvalid):
            rr.confirm_receipt_review(
                r, self._comps(service=12000), actor="owner", reason="x",
                expected_signature="not-a-signature",
            )
        with self.assertRaises(rr.ReceiptReviewInvalid):
            rr.confirm_receipt_review(
                r, self._comps(service=12000), actor="", reason="x",
                expected_signature=self._prepare(r, self._comps(service=12000)).signature,
            )
        self._nothing_written()

    # --- Replay, changed facts, correction chains ------------------------------

    def test_exact_replay_returns_same_result_with_no_second_impact(self):
        r = self._receipt(12000, request_id="req-replay")
        comps = self._comps(service=10000, credit=2000)
        out1, plan = self._confirm(r, comps)
        out2, _ = self._confirm(r, comps, plan=plan)
        # A fresh preview after posting still recognizes the same reviewed plan.
        out3, _ = self._confirm(r, comps)
        for out in (out2, out3):
            self.assertTrue(out.replayed)
            self.assertFalse(out.posting_created)
            self.assertFalse(out.review_created)
            self.assertEqual(out.review_id, out1.review_id)
            self.assertEqual(out.posting_record_id, out1.posting_record_id)
            self.assertEqual(out.entry_id, out1.entry_id)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)

    def test_changed_reviewed_facts_after_posting_conflict(self):
        r = self._receipt(12000, request_id="req-changed")
        self._confirm(r, self._comps(service=10000, credit=2000))
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=12000))
        self.assertIn(rr.CHANGED_FACTS, cm.exception.missing_facts)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(ReceiptComponentReview.objects.count(), 1)

    def test_review_corrected_by_explicit_correction_supersedes_replay(self):
        r = self._receipt(12000, request_id="req-corrected")
        out, _ = self._confirm(r, self._comps(service=10000, credit=2000))
        corrections.reverse_and_replace(
            out.event_key,
            target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                 "direction": "debit", "amount_cents": 12000},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                 "direction": "credit", "amount_cents": 12000},
            ],
            actor="owner", reason="credit was actually service",
            economic_date=date(2026, 3, 3),
        )
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=10000, credit=2000))
        self.assertIn(rr.SUPERSEDED_REVIEW, cm.exception.missing_facts)
        # The original review and posting history are preserved, not edited.
        review = self._review(r)
        self.assertEqual(review.revision, 1)
        self.assertTrue(PostingRecord.objects.filter(
            event_key=out.event_key, revision=1).exists())

    def test_review_row_is_immutable(self):
        r = self._receipt(12000, request_id="req-immutable")
        self._confirm(r, self._comps(service=10000, credit=2000))
        review = self._review(r)
        review.service_cents = 12000
        with self.assertRaises(ReceiptReviewImmutableError):
            review.save()
        # The durability boundary is the database itself, not just the model.
        # Each refused write runs in its own savepoint so one IntegrityError
        # does not poison the test transaction before the next assertion.
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReceiptComponentReview.objects.filter(pk=review.pk).update(credit_cents=0)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                ReceiptComponentReview.objects.filter(pk=review.pk).delete()

    # --- Already-posted history is never re-posted or re-reviewed --------------

    def test_directly_posted_canonical_receipt_links_without_second_posting(self):
        r = self._receipt(12000, request_id="req-canonical")
        posted = lm.post_receipt(payment=r, service_cents=12000,
                                 actor="owner", reason="posted before review existed")
        out, _ = self._confirm(r, self._comps(service=12000))
        self.assertFalse(out.posting_created)
        self.assertTrue(out.review_created)
        self.assertEqual(out.entry_id, posted.entry_id)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)

    def test_corrected_canonical_chain_refuses_a_new_review_at_the_superseded_revision(self):
        # C1a-F1: the canonical chain is read as a chain. Once a linked reversal
        # and replacement stand over the original revision, the superseded first
        # revision is not this receipt's posted facts, so a new review is refused
        # before any chart, classification, review or period-impact write.
        r = self._receipt(12000, request_id="req-f1-corrected")
        posted = lm.post_receipt(payment=r, service_cents=12000,
                                 actor="owner", reason="posted before review existed")
        plan = self._prepare(r, self._comps(service=12000))
        corrections.reverse_and_replace(
            posted.event_key,
            target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                 "direction": "debit", "amount_cents": 12000},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                 "direction": "credit", "amount_cents": 10000},
                {"account_id": LedgerAccount.objects.get(code=CREDITS).pk,
                 "direction": "credit", "amount_cents": 2000},
            ],
            actor="owner", reason="correct reviewed split",
            economic_date=date(2026, 3, 3),
        )
        chain_before = (PostingRecord.objects.count(), JournalEntry.objects.count())
        self.assertEqual(chain_before, (3, 3))

        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=12000))
        self.assertIn(rr.CANONICAL_SUPERSEDED, cm.exception.missing_facts)
        # Even the preview the owner was shown before the correction cannot post:
        # the refusal is a gate, not a repost.
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._confirm(r, self._comps(service=12000), plan=plan)
        self.assertIn(rr.CANONICAL_SUPERSEDED, cm.exception.missing_facts)

        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual((PostingRecord.objects.count(), JournalEntry.objects.count()), chain_before)
        # The correction chain stands untouched, including the original revision.
        self.assertTrue(PostingRecord.objects.filter(
            event_key=posted.event_key, revision=1).exists())
        self.assertEqual(PostingRecord.objects.filter(event_key=posted.event_key).count(), 3)
        self._expect(posted.entry_id, [
            (self.bank_code, "debit", 12000),
            (REVENUE, "credit", 12000),
        ])

    def test_reversed_to_no_post_canonical_chain_refuses_a_new_review(self):
        # The same gate for correction path 3: the original entry is reversed and
        # the reviewed replacement is an explicit no-post decision.
        r = self._receipt(12000, request_id="req-f1-reversed")
        posted = lm.post_receipt(payment=r, service_cents=12000,
                                 actor="owner", reason="posted before review existed")
        corrections.reverse_to_no_post(
            posted.event_key, target_revision=1, actor="owner",
            reason="not business income after all", economic_date=date(2026, 3, 3),
        )
        chain_before = (PostingRecord.objects.count(), JournalEntry.objects.count())
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=12000))
        self.assertIn(rr.CANONICAL_SUPERSEDED, cm.exception.missing_facts)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual((PostingRecord.objects.count(), JournalEntry.objects.count()), chain_before)

    def test_canonical_no_post_decision_refuses_a_new_review(self):
        # A receipt whose canonical revision 1 is an explicit reviewed no-post
        # decision has no journal to attach a review to, and its superseded
        # components must not be posted as if they still stood.
        r = self._receipt(12000, request_id="req-f1-nopost")
        posting.post_event(
            event_key=lm.derived_receipt_event_key(r.pk), revision=1,
            currency=CURRENCY_USD, economic_date=r.received_on, actor="owner",
            reason="reviewed: not business income", lines=[], no_business_posting=True,
        )
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=12000))
        self.assertIn(rr.CANONICAL_NO_POST, cm.exception.missing_facts)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 0)

    def test_accepted_review_still_supersedes_through_the_correction_gate(self):
        # The canonical-history gate never re-litigates a receipt whose accepted
        # review already stands: a correction over it is still reported through
        # the accepted supersession gate, not the new one.
        r = self._receipt(12000, request_id="req-f1-reviewed")
        out, _ = self._confirm(r, self._comps(service=10000, credit=2000))
        corrections.reverse_and_replace(
            out.event_key, target_revision=1,
            replacement_lines=[
                {"account_id": LedgerAccount.objects.get(code=self.bank_code).pk,
                 "direction": "debit", "amount_cents": 12000},
                {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                 "direction": "credit", "amount_cents": 12000},
            ],
            actor="owner", reason="credit was actually service",
            economic_date=date(2026, 3, 3),
        )
        status = rr.receipt_review_status(r)
        self.assertTrue(status["reviewed"])
        self.assertNotIn(rr.CANONICAL_SUPERSEDED, status["blocked"])
        self.assertNotIn(rr.CANONICAL_NO_POST, status["blocked"])
        with self.assertRaises(rr.ReceiptReviewConflict) as cm:
            self._confirm(r, self._comps(service=10000, credit=2000))
        self.assertIn(rr.SUPERSEDED_REVIEW, cm.exception.missing_facts)
        self.assertNotIn(rr.CANONICAL_SUPERSEDED, cm.exception.missing_facts)

    def test_legacy_posted_receipt_never_reposted_or_re_reviewed(self):
        r = self._receipt(250000, request_id="req-legacy")
        self._legacy_receipt_posting(r, event_key="legacy-import-1")
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=250000))
        self.assertIn(rr.ALREADY_POSTED, cm.exception.missing_facts)
        with self.assertRaises(rr.ReceiptReviewBlocked):
            self._confirm(r, self._comps(service=250000))
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{r.pk}").count(), 0)

    def test_legacy_receipt_with_later_application_evidence_still_blocked(self):
        r = self._receipt(250000, request_id="req-legacy-link")
        legacy = self._legacy_receipt_posting(r, event_key="legacy-link")
        record = PostingRecord.objects.get(pk=legacy.posting_record_id)
        record.attach_evidence({"kind": "m3_application", "ref": "app-999"})
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=250000))
        self.assertIn(rr.ALREADY_POSTED, cm.exception.missing_facts)
        self.assertEqual(PostingRecord.objects.count(), 1)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)

    def test_legacy_receipt_with_different_facts_never_silently_replaced(self):
        r = self._receipt(250000, request_id="req-legacy-diff")
        self._legacy_receipt_posting(r, event_key="legacy-diff", service_cents=200000)
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=200000, reimbursement=50000))
        self.assertIn(rr.ALREADY_POSTED, cm.exception.missing_facts)
        self.assertEqual(PostingRecord.objects.count(), 1)

    # --- Pre-anchor history waits for the reviewed C3 backfill -----------------

    def test_pre_anchor_business_movement_refused_as_awaiting_c3(self):
        cv.record_opening_position(
            account=self.biz_bank, closing_balance_cents=50000,
            economic_date=date(2026, 6, 1),
            source_ref={"kind": "statement", "ref": "stmt-2026-06-01"}, reviewer="owner",
        )
        r = self._receipt(12000, request_id="req-preanchor")
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=12000))
        self.assertIn(rr.PRE_ANCHOR, cm.exception.missing_facts)
        with self.assertRaises(rr.ReceiptReviewBlocked):
            self._confirm(r, self._comps(service=12000))
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{r.pk}").count(), 0)
        self.assertEqual(ReceiptComponentReview.objects.count(), 0)

    def test_receipt_on_or_after_the_anchor_posts_normally(self):
        cv.record_opening_position(
            account=self.biz_bank, closing_balance_cents=50000,
            economic_date=MARCH,
            source_ref={"kind": "statement", "ref": "stmt-2026-03-01"}, reviewer="owner",
        )
        r = self._receipt(12000, request_id="req-anchored", received_on=date(2026, 3, 10))
        out, _ = self._confirm(r, self._comps(service=12000))
        self.assertTrue(out.posting_created)

    # --- Accepted period safety is reused, not reinvented ----------------------

    def _reconcile(self, status, start=date(2026, 2, 1), end=date(2026, 2, 28)):
        return StatementReconciliation.objects.create(
            account=self.biz_bank, period_start=start, period_end=end,
            status=status, reviewed_by="owner", note="prior close",
        )

    def test_locked_period_refuses_the_confirmation(self):
        self._reconcile(RECONCILIATION_LOCKED, start=MARCH, end=date(2026, 3, 31))
        r = self._receipt(12000, request_id="req-locked")
        with self.assertRaises(rr.ReceiptReviewBlocked) as cm:
            self._prepare(r, self._comps(service=12000))
        self.assertIn(rr.LOCKED_PERIOD, cm.exception.missing_facts)
        with self.assertRaises(rr.ReceiptReviewBlocked):
            self._confirm(r, self._comps(service=12000))
        reconciliation = StatementReconciliation.objects.get()
        self.assertEqual(reconciliation.status, RECONCILIATION_LOCKED)
        self._nothing_written()

    def test_reconciled_period_moves_to_needs_recheck_with_history(self):
        reconciliation = self._reconcile(RECONCILIATION_RECONCILED, start=MARCH, end=date(2026, 3, 31))
        r = self._receipt(12000, request_id="req-recheck")
        out, _ = self._confirm(r, self._comps(service=12000))
        reconciliation.refresh_from_db()
        self.assertEqual(reconciliation.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(reconciliation.prior_review["status"], RECONCILIATION_RECONCILED)
        self.assertEqual(reconciliation.prior_review["reviewed_by"], "owner")
        impact = PeriodImpact.objects.get(event_key=out.event_key, revision=1)
        self.assertEqual(impact.strategy, rr.RECEIPT_REVIEW_STRATEGY)
        self.assertEqual(impact.account_codes, sorted([self.bank_code, REVENUE]))
        # A replay does not mark or impact a second time.
        out2, _ = self._confirm(r, self._comps(service=12000))
        self.assertTrue(out2.replayed)
        self.assertEqual(PeriodImpact.objects.count(), 1)

    # --- Late failure rolls everything back ------------------------------------

    def test_late_failure_rolls_back_posting_classification_and_review(self):
        r = self._receipt(12000, request_id="req-rollback")
        plan = self._prepare(r, self._comps(service=10000, credit=2000))
        original = funds.classify_funds

        def explode(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("simulated late failure inside the write transaction")

        import core.receipt_review as module_under_test

        module_under_test.funds.classify_funds = explode
        try:
            with self.assertRaises(RuntimeError):
                rr.confirm_receipt_review(
                    r, self._comps(service=10000, credit=2000),
                    actor="owner", reason="reviewed receipt",
                    expected_signature=plan.signature,
                )
        finally:
            module_under_test.funds.classify_funds = original
        # Nothing survived: no posting, no journal, no classification, no review.
        self._nothing_written()
        self.assertEqual(ClientFundClassification.objects.count(), 0)

    def test_review_identity_collision_retry_posts_exactly_once(self):
        r = self._receipt(12000, request_id="req-collide")
        plan = self._prepare(r, self._comps(service=10000, credit=2000))
        real_create = ReceiptComponentReview.objects.create
        state = {"raised": False}

        def flaky_create(*args, **kwargs):
            if not state["raised"]:
                state["raised"] = True
                raise IntegrityError(
                    "UNIQUE constraint failed: ledger_receipt_component_review.payment_id"
                )
            return real_create(*args, **kwargs)

        class FlakyManager:
            def using(self, db):
                return self

            def filter(self, *args, **kwargs):
                return ReceiptComponentReview.objects.db_manager("default").filter(*args, **kwargs)

            def create(self, *args, **kwargs):
                return flaky_create(*args, **kwargs)

        class FlakyModel:
            objects = FlakyManager()

        original_model = rr.ReceiptComponentReview
        rr.ReceiptComponentReview = FlakyModel
        try:
            out = rr.confirm_receipt_review(
                r, self._comps(service=10000, credit=2000),
                actor="owner", reason="reviewed receipt",
                expected_signature=plan.signature,
            )
        finally:
            rr.ReceiptComponentReview = original_model
        self.assertTrue(out.review_created)
        self.assertEqual(PostingRecord.objects.filter(event_key=out.event_key).count(), 1)
        self.assertEqual(ReceiptComponentReview.objects.filter(payment=r).count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)


class ReceiptReviewRaceTests(TransactionTestCase):
    """Two confirmations of the same unposted receipt post exactly once.

    Like the accepted M4-004 D4 race tests: two writers, two real connections
    to one SQLite file, both previewed against the same unposted receipt. The
    committed result must show exactly one posting, one review and one journal.
    Because these rows commit, the teardown drops the immutability triggers
    before flushing and re-arms exactly what the migrations installed.
    """

    GUARDED_TABLES = (
        "ledger_journal_entry", "ledger_journal_line", "ledger_posting_record",
        "ledger_receipt_component_review",
    )
    EXPECTED_GUARD_TRIGGERS = (
        "ledger_journal_entry_no_update",
        "ledger_journal_entry_no_delete",
        "ledger_journal_line_no_update",
        "ledger_journal_line_no_delete",
        "ledger_journal_line_no_insert_after_seal",
        "ledger_posting_record_no_identity_update",
        "ledger_posting_record_no_delete",
        "ledger_receipt_component_review_no_update",
        "ledger_receipt_component_review_no_delete",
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
            "the posted-record guards are missing from the test database",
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
        cursor = connections["default"].cursor()
        cursor.execute("PRAGMA journal_mode=WAL;")
        self.test_database = str(connections["default"].settings_dict["NAME"])
        self.test_journal_mode = cursor.fetchone()[0]
        self.client = Client.objects.create(name="Acme")
        self.bank = _fa("Business Checking")
        ledger.ensure_chart()
        self.payment = ClientPayment.objects.create(
            client=self.client, request_id="req-race", amount_cents=12000,
            status=CLIENT_PAYMENT_RECEIVED, received_on=MARCH,
            destination_account=self.bank, recorded_by="owner",
        )

    def test_two_confirmations_of_the_same_review_post_once(self):
        if self.test_journal_mode != "wal" or not str(self.test_database).endswith(".sqlite3"):
            self.skipTest(
                "the concurrency claim needs two real writers on one SQLite file; run "
                "with DJANGO_TEST_DB set to an isolated SQLite file. A skip is not "
                "evidence about concurrency."
            )
        comps = {
            "service_cents": 10000, "reimbursement_cents": 0,
            "credit_cents": 2000, "advance_cents": 0,
        }
        plan = rr.prepare_receipt_review(self.payment, comps)
        barrier = threading.Barrier(2, timeout=15)
        outcomes = {}

        def run(label):
            try:
                barrier.wait()
                outcomes[label] = (
                    "ok",
                    rr.confirm_receipt_review(
                        self.payment, comps, actor="owner", reason="reviewed receipt",
                        expected_signature=plan.signature,
                    ),
                )
            except BaseException as exc:  # noqa: BLE001 - recorded, asserted below
                outcomes[label] = ("error", exc)
            finally:
                connections["default"].close()

        threads = [
            threading.Thread(target=run, name=name, args=(name,), daemon=True)
            for name in ("left", "right")
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=60)

        self.assertEqual(set(outcomes), {"left", "right"})
        errors = [exc for kind, exc in outcomes.values() if kind == "error"]
        for exc in errors:
            self.assertIsInstance(
                exc, (rr.ReceiptReviewConflict, IntegrityError),
                f"unexpected failure type under contention: {exc!r}",
            )
        successes = [exc for kind, exc in outcomes.values() if kind == "ok"]
        self.assertTrue(successes, "both confirmations failed; nothing posted")
        self.assertEqual(
            PostingRecord.objects.filter(event_key=f"evt-receipt-{self.payment.pk}").count(), 1
        )
        self.assertEqual(ReceiptComponentReview.objects.filter(payment=self.payment).count(), 1)
        self.assertEqual(JournalEntry.objects.count(), 1)
        self.assertEqual(PostingRecord.objects.count(), 1)
