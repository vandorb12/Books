"""C2a remediation: source identity and replayed reviewed splits.

Review findings closed here (data/orchestration/m4-refocus/
review_c2a_boundary.py):

F1 — a durable request_id replay that restates the same receipt, target,
amount, date and source but a different reviewed split (service 2000 becomes
reimbursement 2000) must be refused, because the posting follows the exact
components; an exact replay still returns the original rows exactly once.

F2 — on a receipt whose components are owner-reviewed, funding_kind alone is
not a source: a credit- or advance-labelled application that names no source
is refused before any money moves, so an unnamed label can never spend the
reviewed liability pool. A named source with a contradictory kind is refused
too. On an unreviewed receipt funding_kind stays the accepted M3 operational
label (funds.funding_kind_for) and still posts nothing.

Invariants tested: refusal leaves no residue (no rows, no postings, no pool
draw, no consumed funds); direct draws stay capped by the direct pool and
never touch the credit pool; exact replay is durable.
"""
from datetime import date

from django.test import TestCase

from core import ledger, payments, receipt_review as rr
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    CLIENT_PAYMENT_RECEIVED,
    COMPONENT_REVIEWED,
    COMPONENT_UNREVIEWED,
    Client,
    ClientPayment,
    FinancialAccount,
    FUNDING_KIND_ADVANCE,
    FUNDING_KIND_CREDIT,
    FUNDING_KIND_DIRECT,
    INVOICE_STATUS_FINALIZED,
    Invoice,
    OWNERSHIP_BUSINESS,
    PaymentApplication,
    PostingRecord,
)

MARCH = date(2026, 3, 1)
APRIL = date(2026, 3, 2)


def _fa(name):
    return FinancialAccount.objects.create(
        name=name, account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS
    )


class ReplayReviewedSplitTests(TestCase):
    """F1: the replayed facts include the exact reviewed split."""

    def setUp(self):
        self.client = Client.objects.create(name="Replay Client")
        self.biz_bank = _fa("Replay Checking")
        ledger.ensure_chart()

    def _comps(self, service=0, reimbursement=0, credit=0, advance=0):
        return {
            "service_cents": service,
            "reimbursement_cents": reimbursement,
            "credit_cents": credit,
            "advance_cents": advance,
        }

    def _reviewed_receipt(self, amount_cents, comps, request_id):
        payment = ClientPayment.objects.create(
            client=self.client,
            request_id=request_id,
            amount_cents=amount_cents,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=MARCH,
            destination_account=self.biz_bank,
            recorded_by="owner",
        )
        plan = rr.prepare_receipt_review(payment, comps)
        rr.confirm_receipt_review(
            payment,
            comps,
            actor="owner",
            reason="reviewed receipt",
            expected_signature=plan.signature,
            reviewed_on=MARCH,
        )
        return payment

    def _invoice(self, total_cents):
        return Invoice.objects.create(
            client=self.client,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=total_cents,
        )

    def _row(self, invoice, cents, **extras):
        row = {"invoice": invoice, "amount_cents": cents, "effective_date": APRIL}
        row.update(extras)
        return row

    def test_changed_reviewed_split_replay_refuses_and_changes_nothing(self):
        payment = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-f1"
        )
        row = self._row(
            self._invoice(2000), 2000,
            source_receipt_credit=True, service_cents=2000, reimbursement_cents=0,
        )
        first = payments.apply_payment(payment, [row], request_id="apply-f1")
        original = first[0]
        self.assertEqual(original.component_review_status, COMPONENT_REVIEWED)
        self.assertEqual((original.service_cents, original.reimbursement_cents), (2000, 0))

        # Same money reviewed the other way is a different economic fact.
        with self.assertRaises(payments.PaymentServiceError) as ctx:
            payments.apply_payment(
                payment,
                [self._row(
                    row["invoice"], 2000,
                    source_receipt_credit=True, service_cents=0, reimbursement_cents=2000,
                )],
                request_id="apply-f1",
            )
        self.assertIn("reviewed split", str(ctx.exception))

        # Refusal leaves no residue: one original row, its original split,
        # receipt + application postings only.
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 1)
        original.refresh_from_db()
        self.assertEqual((original.service_cents, original.reimbursement_cents), (2000, 0))
        self.assertEqual(PostingRecord.objects.filter(entry__isnull=False).count(), 2)

        # Exact replay still returns the original row, exactly once.
        again = payments.apply_payment(payment, [dict(row)], request_id="apply-f1")
        self.assertEqual([a.pk for a in again], [original.pk])
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 1)
        self.assertEqual(PostingRecord.objects.filter(entry__isnull=False).count(), 2)

    def test_batch_replay_refuses_when_any_row_split_changed(self):
        payment = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-f1b"
        )
        rows = [
            self._row(
                self._invoice(2000), 2000,
                source_receipt_credit=True, service_cents=2000, reimbursement_cents=0,
            ),
            self._row(
                self._invoice(1000), 1000,
                service_cents=1000, reimbursement_cents=0,
            ),
        ]
        originals = payments.apply_payment(payment, rows, request_id="apply-f1b")
        self.assertEqual(len(originals), 2)

        changed = [dict(rows[0]), dict(rows[1], service_cents=0, reimbursement_cents=1000)]
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(payment, changed, request_id="apply-f1b")
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 2)

        again = payments.apply_payment(
            payment, [dict(r) for r in rows], request_id="apply-f1b"
        )
        self.assertEqual(sorted(a.pk for a in again), sorted(a.pk for a in originals))

    def test_replay_must_restate_a_stated_split(self):
        payment = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-f1c"
        )
        row = self._row(
            self._invoice(2000), 2000,
            source_receipt_credit=True, service_cents=1500, reimbursement_cents=500,
        )
        original = payments.apply_payment(payment, [row], request_id="apply-f1c")[0]

        # Same amount, different split: refused.
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment,
                [dict(row, service_cents=2000, reimbursement_cents=0)],
                request_id="apply-f1c",
            )
        # Dropping the stated split entirely is also a changed replay: an
        # unreviewed restatement cannot reuse the identity of a reviewed one.
        stripped = {k: v for k, v in row.items() if k not in ("service_cents", "reimbursement_cents")}
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(payment, [stripped], request_id="apply-f1c")

        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 1)
        again = payments.apply_payment(payment, [dict(row)], request_id="apply-f1c")
        self.assertEqual([a.pk for a in again], [original.pk])
        self.assertEqual(
            (original.service_cents, original.reimbursement_cents), (1500, 500)
        )

    def test_zero_component_split_replays_only_exactly(self):
        # A stated zero is a fact, distinct from "never stated".
        payment = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-f1d"
        )
        row = self._row(
            self._invoice(2000), 2000,
            source_receipt_credit=True, service_cents=0, reimbursement_cents=2000,
        )
        original = payments.apply_payment(payment, [row], request_id="apply-f1d")[0]
        self.assertEqual(original.component_review_status, COMPONENT_REVIEWED)
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment,
                [self._row(row["invoice"], 2000, source_receipt_credit=True)],
                request_id="apply-f1d",
            )
        again = payments.apply_payment(payment, [dict(row)], request_id="apply-f1d")
        self.assertEqual([a.pk for a in again], [original.pk])
        self.assertEqual(
            PaymentApplication.objects.filter(payment=payment).count(), 1
        )


class SourceIdentityRequiredTests(TestCase):
    """F2: on a reviewed receipt the funding kind must match a named source."""

    def setUp(self):
        self.client = Client.objects.create(name="Source Client")
        self.biz_bank = _fa("Source Checking")
        ledger.ensure_chart()

    def _comps(self, service=0, reimbursement=0, credit=0, advance=0):
        return {
            "service_cents": service,
            "reimbursement_cents": reimbursement,
            "credit_cents": credit,
            "advance_cents": advance,
        }

    def _reviewed_receipt(self, amount_cents, comps, request_id):
        payment = ClientPayment.objects.create(
            client=self.client,
            request_id=request_id,
            amount_cents=amount_cents,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=MARCH,
            destination_account=self.biz_bank,
            recorded_by="owner",
        )
        plan = rr.prepare_receipt_review(payment, comps)
        rr.confirm_receipt_review(
            payment,
            comps,
            actor="owner",
            reason="reviewed receipt",
            expected_signature=plan.signature,
            reviewed_on=MARCH,
        )
        return payment

    def _invoice(self, total_cents):
        return Invoice.objects.create(
            client=self.client,
            status=INVOICE_STATUS_FINALIZED,
            frozen_total_cents=total_cents,
        )

    def _row(self, cents, **extras):
        row = {
            "invoice": self._invoice(cents),
            "amount_cents": cents,
            "effective_date": APRIL,
        }
        row.update(extras)
        return row

    def test_credit_kind_without_named_source_refuses_on_reviewed_receipt(self):
        payment = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-f2"
        )
        with self.assertRaises(payments.PaymentServiceError) as ctx:
            payments.apply_payment(
                payment,
                [self._row(
                    2000,
                    funding_kind=FUNDING_KIND_CREDIT,
                    service_cents=2000,
                    reimbursement_cents=0,
                )],
                request_id="apply-f2",
            )
        self.assertIn("name its source", str(ctx.exception))
        # Nothing moved: no row, no posting, no consumption, pool intact.
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 1)  # only the receipt
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(
            payments.reviewed_pool_headroom_cents(payment, FUNDING_KIND_CREDIT), 2000
        )

    def test_advance_kind_without_named_source_refuses_on_reviewed_receipt(self):
        payment = self._reviewed_receipt(
            12000, self._comps(service=9000, advance=3000), "req-f2b"
        )
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(
                payment,
                [self._row(3000, funding_kind=FUNDING_KIND_ADVANCE)],
                request_id="apply-f2b",
            )
        self.assertEqual(PaymentApplication.objects.filter(payment=payment).count(), 0)
        payment.refresh_from_db()
        self.assertEqual(payment.consumed_cents, 0)
        self.assertEqual(
            payments.reviewed_pool_headroom_cents(payment, FUNDING_KIND_ADVANCE), 3000
        )

    def test_named_source_with_contradictory_kind_refuses(self):
        credit_receipt = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-f2c"
        )
        advance_receipt = self._reviewed_receipt(
            12000, self._comps(service=11000, advance=1000), "req-f2d"
        )
        attempts = [
            (credit_receipt, self._row(2000, source_receipt_credit=True, funding_kind=FUNDING_KIND_ADVANCE)),
            (credit_receipt, self._row(2000, source_receipt_credit=True, funding_kind=FUNDING_KIND_DIRECT)),
            (advance_receipt, self._row(1000, source_receipt_advance=True, funding_kind=FUNDING_KIND_CREDIT)),
            (advance_receipt, self._row(1000, source_receipt_advance=True, funding_kind=FUNDING_KIND_DIRECT)),
        ]
        for index, (payment, row) in enumerate(attempts):
            with self.assertRaises(payments.PaymentServiceError):
                payments.apply_payment(payment, [row], request_id=f"apply-f2c-{index}")
        self.assertEqual(PaymentApplication.objects.count(), 0)
        for payment in (credit_receipt, advance_receipt):
            payment.refresh_from_db()
            self.assertEqual(payment.consumed_cents, 0)

    def test_direct_without_source_cannot_spend_reviewed_credit_pool(self):
        payment = self._reviewed_receipt(
            12000, self._comps(service=10000, credit=2000), "req-f2d"
        )
        # Drawing the full direct pool succeeds and leaves the credit pool intact.
        direct = payments.apply_payment(
            payment, [self._row(10000)], request_id="apply-direct-full"
        )[0]
        self.assertEqual(direct.funding_kind, FUNDING_KIND_DIRECT)
        self.assertEqual(
            payments.reviewed_pool_headroom_cents(payment, FUNDING_KIND_CREDIT), 2000
        )
        self.assertEqual(
            payments.reviewed_pool_headroom_cents(payment, FUNDING_KIND_DIRECT), 0
        )
        # The untouched credit pool is still fully drawable by its own source.
        credit = payments.apply_payment(
            payment,
            [self._row(
                2000,
                source_receipt_credit=True,
                service_cents=2000,
                reimbursement_cents=0,
            )],
            request_id="apply-credit-after",
        )[0]
        self.assertEqual(credit.funding_kind, FUNDING_KIND_CREDIT)
        # With the direct pool spent, even $1 more direct is refused.
        with self.assertRaises(payments.PaymentServiceError):
            payments.apply_payment(payment, [self._row(1)], request_id="apply-direct-empty")

    def test_unreviewed_receipt_keeps_accepted_m3_operational_kind(self):
        # Before any component review, funding_kind stays the M3 operational
        # label (funding_kind_for may supply it) and posts no ledger movement.
        payment = ClientPayment.objects.create(
            client=self.client,
            request_id="req-legacy",
            amount_cents=5000,
            status=CLIENT_PAYMENT_RECEIVED,
            received_on=MARCH,
            destination_account=self.biz_bank,
            recorded_by="owner",
        )
        for kind in (FUNDING_KIND_ADVANCE, FUNDING_KIND_CREDIT):
            application = payments.apply_payment(
                payment, [self._row(2500, funding_kind=kind)], request_id=f"apply-legacy-{kind}"
            )[0]
            self.assertEqual(application.funding_kind, kind)
            self.assertEqual(application.component_review_status, COMPONENT_UNREVIEWED)
        self.assertEqual(PostingRecord.objects.count(), 0)
