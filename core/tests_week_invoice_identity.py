"""M10-003 B acceptance tests — invoice-originated week changes.

Controlling documents: M10_003_TICKET.md section B, M10_TICKETS.md 003,
M2_006_TICKET.md C1/C3, M3_004_TICKET.md integration design 1, PERMISSIONS.md,
AGENTS.md rule 5. Synthetic data and isolated storage only; no owner book.

What is verified here:

* an invoice correction that really changes hours advances the billed week's
  revision exactly once, inside the invoice's own transaction, and writes one
  append-only receipt linking the correction-start event, the signed adjustment
  and the reconfirmation event;
* the invoice seam is unchanged: pending state, signature check, active
  allocation, payment/unpaid guard, rate segments, PDF versions, source-change
  evidence and full rollback on a document failure;
* identity: the account that applied the correction is recorded separately from
  the actor who staged it, a seam with no signed-in account keeps its real
  recorded actor instead of inventing one, and no credential, session value or
  browser name reaches an invoice page, an invoice document or the export code;
* a description-only revision invents no hours and bumps no revision; a stale
  week, a duplicate attempt and a changed attempt write nothing;
* an ordinary week form opened before the correction is refused after it.

No new role, no new invoice policy, no altered source dates, no ledger posting.
"""

import datetime as dt
import re
import uuid
from decimal import Decimal
from pathlib import Path
from unittest import mock

from django.contrib.auth.models import User
from django.core.exceptions import ValidationError
from django.test import TestCase
from django.urls import reverse

from . import payments
from .corrections import CorrectionServiceError, apply_work_correction
from .finalize import FinalizeServiceError, finalize_invoice, mark_submitted
from .invoice_revisions import (
    RevisionForm, confirm_funded_revision, confirm_revision, invoice_signature,
    stage_revision,
)
from .invoices import add_allocation, create_draft
from .models import (
    EVENT_CONFIRM, EVENT_CORRECTION_START, FinancialAccount, InvoiceRevision,
    InvoiceSourceChange, LegacyCoverage, WeekChangeReceipt,
    WeekChangeReceiptImmutableError, WorkAdjustment, WorkWeek, WorkWeekEvent,
    WORK_WEEK_CONFIRMED,
)
from .tests_m2_001 import OWNER_PASSWORD, _make_owner
from .tests_m2_006 import _make_base, _make_confirmed_week
from .tests_workweek_navigation import _meta_from_html
from .week_changes import (
    INVOICE_WORK_CATEGORY, OP_INVOICE_CORRECTION, SOURCE_FUNDED_CORRECTION,
    SOURCE_INVOICE_REVISION, WeekAuthorizationError, WeekChangeConflict,
    WeekSubmissionReuse, execute_invoice_week_change, invoice_submission_id,
)
from .week_identity import (
    BROWSER_LABEL_COOKIE, LOGIN_CONTEXT_NOT_RECORDED, audit_reference,
)

MONDAY = dt.date(2026, 3, 2)
DUE = dt.date(2026, 3, 17)
RECEIVED_ON = dt.date(2026, 3, 20)


def _sign_in(client, *, label="Work laptop", username="owner",
             password=OWNER_PASSWORD):
    data = {"username": username, "password": password, "browser_label": label}
    if label:
        data["remember_label"] = "on"
    return client.post(reverse("login"), data)


def _short(reference):
    return reference.replace("-", "")[:8]


class InvoiceWeekChangeTestBase(TestCase):
    """One issued 40-hour invoice holding one confirmed week, signed-in owner."""

    def setUp(self):
        self.business, self.customer, self.service, self.engagement, self.rate = _make_base()
        self.owner = _make_owner()
        _sign_in(self.client)
        self.login_reference = self.client.session.get("login_reference", "")
        self.account = FinancialAccount.objects.create(
            name="Business Checking", account_type="bank", ownership="business")
        self.invoice, self.week = self._issued_week()

    # --- fixtures and page helpers --------------------------------------------

    def _issued_week(self, *, monday=MONDAY, hours=Decimal("40")):
        week = _make_confirmed_week(self.engagement, monday, hours=hours)
        draft = create_draft(self.customer)
        add_allocation(draft, week)
        return finalize_invoice(draft, DUE), week

    def stage(self, invoice=None, *, hours=None, description=None,
              reason="Client cancelled two hours of on-site work"):
        """Stage a reviewed correction through the real review form."""
        invoice = invoice or self.invoice
        invoice.refresh_from_db()
        form = RevisionForm(invoice)
        data = {name: (form[name].value() or "") for name in form.fields}
        for key in list(data):
            if key.startswith("correction_day_") and hours is not None:
                data[key] = "undated"
            elif key.startswith("hours_") and hours is not None:
                data[key] = str(hours)
            elif key.startswith("description_") and description is not None:
                data[key] = description
        data.update(unsent_confirmed="on", reason=reason)
        response = self.client.post(
            reverse("invoice_revision_edit", args=[invoice.pk]), data)
        self.assertEqual(response.status_code, 302)
        return InvoiceRevision.objects.get(invoice=invoice, status="pending")

    def apply(self, revision):
        return self.client.post(
            reverse("invoice_revision_review", args=[revision.pk]),
            {"action": "confirm"}, follow=True)

    def receipts(self, week=None):
        return list(WeekChangeReceipt.objects.filter(
            work_week=week or self.week).order_by("id"))

    def week_page(self):
        return self.client.get(reverse("workweek_detail", args=[self.week.pk])).content.decode()

    def invoice_page(self, invoice=None):
        return self.client.get(reverse("invoice_detail",
                                       args=[(invoice or self.invoice).pk])).content.decode()

    def assert_week_untouched(self, *, revision=1, hours=Decimal("40"),
                              status=WORK_WEEK_CONFIRMED, receipts=0):
        self.week.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual((self.week.revision, self.week.effective_hours,
                          self.week.status), (revision, hours, status))
        self.assertEqual(len(self.receipts()), receipts)
        self.assertEqual(WorkAdjustment.objects.filter(
            work_week=self.week).count(), 0)
        self.assertEqual(WorkWeekEvent.objects.filter(work_week=self.week).count(), 0)
        self.assertEqual(self.invoice.frozen_total_cents, 400000)


# --- the ordinary invoice correction -------------------------------------------

class OrdinaryInvoiceWeekChangeTests(InvoiceWeekChangeTestBase):
    def test_correction_advances_the_week_revision_exactly_once(self):
        revision = self.stage(hours=38)
        self.assertEqual(self.week.revision, 1)
        response = self.apply(revision)
        self.assertEqual(response.status_code, 200)
        self.week.refresh_from_db()
        self.invoice.refresh_from_db()

        self.assertEqual((self.week.effective_hours, self.week.revision,
                          self.week.status), (Decimal("38"), 2, WORK_WEEK_CONFIRMED))
        self.assertEqual(self.week.baseline_hours, Decimal("40"))  # original intact
        self.assertEqual(self.invoice.frozen_total_cents, 380000)

        receipts = self.receipts()
        self.assertEqual(len(receipts), 1)
        receipt = receipts[0]
        self.assertEqual(receipt.operation, OP_INVOICE_CORRECTION)
        self.assertEqual(receipt.source, SOURCE_INVOICE_REVISION)
        self.assertEqual(receipt.submission_id,
                         invoice_submission_id(revision.pk, self.week.pk))
        self.assertEqual((receipt.old_revision, receipt.new_revision), (1, 2))
        self.assertEqual((receipt.old_effective_hours, receipt.new_effective_hours),
                         (Decimal("40"), Decimal("38")))
        self.assertEqual((receipt.old_status, receipt.new_status),
                         (WORK_WEEK_CONFIRMED, WORK_WEEK_CONFIRMED))
        self.assertEqual(receipt.reason, revision.reason)
        self.assertEqual(len(receipt.payload_digest), 64)
        self.assertTrue(re.match(r"^[0-9a-f]{64}$", receipt.payload_digest))

        # One signed adjustment and both events are linked to that one receipt.
        adjustment = WorkAdjustment.objects.get(work_week=self.week)
        self.assertEqual(adjustment.category, INVOICE_WORK_CATEGORY)
        self.assertEqual(adjustment.hours, Decimal("-2"))
        events = list(WorkWeekEvent.objects.filter(work_week=self.week))
        self.assertEqual([e.action for e in events],
                         [EVENT_CORRECTION_START, EVENT_CONFIRM])
        self.assertEqual(receipt.adjustment_ids, [adjustment.pk])
        self.assertEqual(receipt.event_ids, [e.pk for e in events])
        self.assertEqual(receipt.actor_username, "owner")
        self.assertEqual(receipt.actor_user_id, self.owner.pk)
        self.assertEqual(receipt.staged_by, "owner")

    def test_the_receipt_records_this_sign_ins_context_and_shows_it_readably(self):
        revision = self.stage(hours=38)
        self.apply(revision)
        receipt = self.receipts()[0]
        self.assertEqual(receipt.login_reference, str(uuid.UUID(self.login_reference)))
        self.assertEqual(receipt.browser_label, "Work laptop")

        page = self.week_page()
        self.assertIn("invoice correction", page)
        self.assertIn(f"Work laptop · invoice correction · login {_short(self.login_reference)}", page)
        # Only the abbreviated reference is displayed, never the full value.
        self.assertNotIn(self.login_reference, page)

    def test_a_second_correction_chains_the_revision_and_keeps_both_receipts(self):
        self.apply(self.stage(hours=38))
        second = self.stage(hours=39)
        self.apply(second)
        self.week.refresh_from_db()
        self.invoice.refresh_from_db()
        receipts = self.receipts()
        self.assertEqual(self.week.revision, 3)
        self.assertEqual(self.week.effective_hours, Decimal("39"))
        self.assertEqual([(r.old_revision, r.new_revision) for r in receipts],
                         [(1, 2), (2, 3)])
        self.assertEqual([r.hours for r in WorkAdjustment.objects.filter(work_week=self.week)],
                         [Decimal("-2"), Decimal("1")])
        self.assertEqual(self.invoice.pdf_versions.count(), 3)
        self.assertEqual(self.invoice.frozen_total_cents, 390000)

    def test_the_receipt_is_append_only_after_an_invoice_correction(self):
        self.apply(self.stage(hours=38))
        receipt = self.receipts()[0]
        receipt.actor_username = "Rewritten history"
        with self.assertRaises(WeekChangeReceiptImmutableError):
            receipt.save()
        receipt.refresh_from_db()
        self.assertEqual(receipt.actor_username, "owner")
        with self.assertRaises(WeekChangeReceiptImmutableError):
            receipt.delete()
        self.assertEqual(len(self.receipts()), 1)

    def test_unrelated_amounts_and_lines_are_unchanged(self):
        """A work-hours correction rewrites only that line's rate segments."""
        revision = self.stage(hours=38)
        before_segments = [
            (s.rate_id, s.hourly_cents, s.allocated_hours, s.line_cents)
            for s in self.invoice.allocations.first().segments.filter(is_current=True)]
        self.apply(revision)
        self.invoice.refresh_from_db()
        allocation = self.invoice.allocations.first()
        after_segments = [
            (s.rate_id, s.hourly_cents, s.allocated_hours, s.line_cents)
            for s in allocation.segments.filter(is_current=True)]
        self.assertEqual([s[0] for s in after_segments], [s[0] for s in before_segments])
        self.assertEqual([s[1] for s in after_segments], [s[1] for s in before_segments])
        self.assertEqual([s[2] for s in after_segments], [Decimal("38")])
        self.assertEqual([s[3] for s in after_segments], [380000])
        self.assertEqual(self.invoice.frozen_reimbursements_cents, 0)
        self.assertEqual(self.invoice.frozen_service_cents, 380000)
        self.assertEqual(InvoiceSourceChange.objects.filter(revision=revision).count(), 1)


# --- description-only revisions and prohibited states ---------------------------

class DescriptionOnlyAndProhibitedStateTests(InvoiceWeekChangeTestBase):
    def test_description_only_revision_invents_no_hours(self):
        revision = self.stage(description="Network support, corrected wording")
        self.apply(revision)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.document_snapshot["service_lines"][0]["description"],
                         "Network support, corrected wording")
        # No hours, no adjustment, no receipt, no revision bump.
        self.assert_week_untouched(revision=1, hours=Decimal("40"))
        self.assertEqual(InvoiceSourceChange.objects.filter(
            revision=revision, kind="work").count(), 1)

    def test_an_ordinary_edit_cannot_route_an_invoice_held_week(self):
        """The ordinary command still refuses a held week: an allocated week's
        hours change only through the invoice's own correction seam."""
        from .week_changes import WorkWeekServiceError, execute_week_change

        with self.assertRaises(WorkWeekServiceError) as caught:
            execute_week_change(
                week_id=self.week.pk, expected_revision=self.week.revision,
                user=self.owner, submission_id=uuid.uuid4(),
                operation="add_adjustment",
                payload={"service_date": MONDAY, "category": "Sick / Personal",
                         "hours": "-2", "note": "wrong seam"})
        self.assertIn("invoice", str(caught.exception))
        self.assert_week_untouched()
        self.assertEqual(len(self.receipts()), 0)

    def test_a_paid_invoice_cannot_use_the_ordinary_revision_seam(self):
        """Active exposure blocks the unpaid revision path before any week write."""
        revision = self.stage(hours=38)
        payment = payments.record_payment(self.customer, 10000,
                                          request_id="req-m10-003-payment")
        payments.confirm_payment(payment, RECEIVED_ON, self.account, actor="owner")
        payments.apply_payment(payment, [{"invoice": self.invoice,
                                          "amount_cents": 10000,
                                          "effective_date": RECEIVED_ON}],
                               actor="owner")
        with self.assertRaises(CorrectionServiceError) as caught:
            confirm_revision(revision, user=self.owner)
        self.assertIn("payments", str(caught.exception))
        revision.refresh_from_db()
        self.assertEqual(revision.status, "pending")
        self.assert_week_untouched()

    def test_a_reviewed_legacy_covered_week_is_not_an_invoice_correction_target(self):
        """Reviewed legacy coverage keeps its existing block on the week edit."""
        LegacyCoverage.objects.create(week=self.week, is_reviewed=True)
        revision = self.stage(hours=38)
        with self.assertRaises(Exception) as caught:
            confirm_revision(revision, user=self.owner)
        self.assertIn("legacy", str(caught.exception))
        self.assert_week_untouched()


# --- rollback and staleness -----------------------------------------------------

class RollbackAndStalenessTests(InvoiceWeekChangeTestBase):
    def test_a_document_failure_rolls_back_the_week_change_completely(self):
        revision = self.stage(hours=38)
        from core import invoice_revisions
        with mock.patch.object(invoice_revisions, "freeze_snapshot",
                               side_effect=FinalizeServiceError("storage unavailable")):
            with self.assertRaises(FinalizeServiceError):
                confirm_revision(revision, user=self.owner)
        self.assert_week_untouched()
        revision.refresh_from_db()
        self.assertEqual(revision.status, "pending")
        self.assertEqual(self.invoice.pdf_versions.count(), 1)

        # The same pending correction can be retried once the failure is cleared.
        confirm_revision(revision, user=self.owner)
        self.week.refresh_from_db()
        self.assertEqual((self.week.revision, self.week.effective_hours),
                         (2, Decimal("38")))
        self.assertEqual(len(self.receipts()), 1)

    def test_a_stale_week_is_refused_and_nothing_is_half_applied(self):
        """A competing committed write moved the week after it was read."""
        revision = self.stage(hours=38)
        # Stand in for another writer that already committed its own claim.
        WorkWeek.objects.filter(pk=self.week.pk).update(revision=2)
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 2)

        with self.assertRaises(WeekChangeConflict) as caught:
            execute_invoice_week_change(
                week_id=self.week.pk, expected_revision=1,
                invoice_revision=revision, hours_delta=Decimal("-2"),
                reason=revision.reason, staged_by=revision.actor,
                user=self.owner, source=SOURCE_INVOICE_REVISION)
        self.assertIn("revision", str(caught.exception))
        self.assert_week_untouched(revision=2)
        revision.refresh_from_db()
        self.assertEqual(revision.status, "pending")

    def test_a_conflict_at_the_invoice_seam_is_recoverable_and_rolls_back(self):
        """The guided review page gets a readable conflict, not a half-applied book."""
        revision = self.stage(hours=38)
        from .week_changes import execute_invoice_week_change as real_command
        def conflict(**kwargs):
            # The claim itself is refused by the database, exactly as a competing
            # committed write refuses it. Nothing the command does survives.
            raise WeekChangeConflict("the database refused the stale write")
        with mock.patch("core.week_changes.execute_invoice_week_change",
                        side_effect=conflict):
            with self.assertRaises(CorrectionServiceError) as caught:
                confirm_revision(revision, user=self.owner)
        self.assertIn("changed", str(caught.exception))
        self.assert_week_untouched()
        revision.refresh_from_db()
        self.assertEqual(revision.status, "pending")
        # The real command still works once the owner reviews the current facts.
        real_command(
            week_id=self.week.pk, expected_revision=self.week.revision,
            invoice_revision=revision, hours_delta=Decimal("-2"),
            reason=revision.reason, staged_by=revision.actor, user=self.owner,
            source=SOURCE_INVOICE_REVISION)
        self.assertEqual(len(self.receipts()), 1)

    def test_a_stale_invoice_review_is_refused_before_any_week_write(self):
        """The invoice's own signature check still guards the seam."""
        first = self.stage(hours=38)
        confirm_revision(first, user=self.owner)
        stale = InvoiceRevision.objects.create(
            invoice=self.invoice, base_signature="0" * 64,
            before_snapshot=first.before_snapshot,
            proposed_snapshot=first.proposed_snapshot,
            reason="stale review", actor="owner", unsent_confirmed=True)
        with self.assertRaises(CorrectionServiceError) as caught:
            confirm_revision(stale, user=self.owner)
        self.assertIn("changed", str(caught.exception))
        self.week.refresh_from_db()
        self.assertEqual(len(self.receipts()), 1)  # only the applied correction
        self.assertEqual((self.week.revision, self.week.effective_hours),
                         (2, Decimal("38")))

    def test_an_invalid_submission_shape_never_reaches_the_week(self):
        revision = self.stage(hours=38)
        for kwargs, phrase in (
                ({"expected_revision": 0}, "revision"),
                ({"hours_delta": "not-hours"}, "decimal"),
                ({"staged_by": ""}, "actor"),
                ({"reason": ""}, "reason"),
                ({"source": "somewhere-else"}, "seam"),
                ({"hours_delta": "0"}, "real hour change"),
        ):
            bad = {"week_id": self.week.pk, "expected_revision": 1,
                   "invoice_revision": revision, "hours_delta": Decimal("-2"),
                   "reason": revision.reason, "staged_by": revision.actor,
                   "user": self.owner, "source": SOURCE_INVOICE_REVISION}
            bad.update(kwargs)
            with self.assertRaises(ValidationError) as caught:
                execute_invoice_week_change(**bad)
            self.assertIn(phrase, str(caught.exception).lower())
        self.assert_week_untouched()

    def test_an_unauthenticated_actor_cannot_apply_an_invoice_week_change(self):
        from django.contrib.auth.models import AnonymousUser
        revision = self.stage(hours=38)
        with self.assertRaises(WeekAuthorizationError):
            execute_invoice_week_change(
                week_id=self.week.pk, expected_revision=1,
                invoice_revision=revision, hours_delta=Decimal("-2"),
                reason=revision.reason, staged_by=revision.actor,
                user=AnonymousUser(), source=SOURCE_INVOICE_REVISION)
        self.assert_week_untouched()


# --- replay and duplicate attempts ----------------------------------------------

class ReplayAndDuplicateAttemptTests(InvoiceWeekChangeTestBase):
    def test_the_exact_same_command_writes_once(self):
        revision = self.stage(hours=38)
        args = dict(
            week_id=self.week.pk, expected_revision=1, invoice_revision=revision,
            hours_delta=Decimal("-2"), reason=revision.reason,
            staged_by=revision.actor, user=self.owner,
            source=SOURCE_INVOICE_REVISION)
        first = execute_invoice_week_change(**args)
        # The domain steps already moved the week to revision 2; a replay of the
        # same submission must return the recorded outcome, not claim revision 3.
        second = execute_invoice_week_change(**args)
        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(second.receipt.pk, first.receipt.pk)
        self.week.refresh_from_db()
        self.assertEqual((self.week.revision, self.week.effective_hours),
                         (2, Decimal("38")))
        self.assertEqual(len(self.receipts()), 1)
        self.assertEqual(WorkAdjustment.objects.filter(work_week=self.week).count(), 1)
        self.assertEqual(WorkWeekEvent.objects.filter(work_week=self.week).count(), 2)

    def test_a_second_confirm_attempt_writes_nothing(self):
        revision = self.stage(hours=38)
        confirm_revision(revision, user=self.owner)
        with self.assertRaises(CorrectionServiceError):
            confirm_revision(revision, user=self.owner)
        self.assertEqual(len(self.receipts()), 1)
        self.week.refresh_from_db()
        self.assertEqual(self.week.revision, 2)

    def test_changed_content_under_the_same_submission_is_refused(self):
        revision = self.stage(hours=38)
        args = dict(
            week_id=self.week.pk, expected_revision=1, invoice_revision=revision,
            hours_delta=Decimal("-2"), reason=revision.reason,
            staged_by=revision.actor, user=self.owner,
            source=SOURCE_INVOICE_REVISION)
        execute_invoice_week_change(**args)
        changed = dict(args, hours_delta=Decimal("-3"))
        with self.assertRaises(WeekSubmissionReuse):
            execute_invoice_week_change(**changed)
        self.week.refresh_from_db()
        self.assertEqual((self.week.revision, self.week.effective_hours),
                         (2, Decimal("38")))
        self.assertEqual(len(self.receipts()), 1)

    def test_a_different_staging_actor_is_not_the_same_command(self):
        revision = self.stage(hours=38)
        args = dict(
            week_id=self.week.pk, expected_revision=1, invoice_revision=revision,
            hours_delta=Decimal("-2"), reason=revision.reason,
            staged_by=revision.actor, user=self.owner,
            source=SOURCE_INVOICE_REVISION)
        execute_invoice_week_change(**args)
        with self.assertRaises(WeekSubmissionReuse):
            execute_invoice_week_change(**dict(args, staged_by="someone-else"))
        self.assertEqual(len(self.receipts()), 1)


# --- identity at the seam -------------------------------------------------------

class InvoiceIdentityTests(InvoiceWeekChangeTestBase):
    def test_the_applying_account_is_recorded_separately_from_the_stager(self):
        """`staged_by` keeps who staged the correction; the actor id is who applied it."""
        other = User.objects.create_user(
            username="reviewed-by", password=OWNER_PASSWORD)
        revision = self.stage(hours=38)  # staged by "owner" through the review form
        confirm_revision(revision, user=other, login_reference=str(uuid.uuid4()),
                         browser_label="Home desktop")
        receipt = self.receipts()[0]
        self.assertEqual(receipt.staged_by, "owner")
        self.assertEqual(receipt.actor_username, "reviewed-by")
        self.assertEqual(receipt.actor_user_id, other.pk)
        self.assertEqual(receipt.browser_label, "Home desktop")
        # The audit events keep the actor the invoice seam recorded.
        self.assertEqual({e.actor for e in WorkWeekEvent.objects.filter(work_week=self.week)},
                         {"owner"})

    def test_a_seam_with_no_account_keeps_its_real_recorded_actor(self):
        """No signed-in account: the receipt records the seam's own actor text."""
        apply_work_correction(self.invoice, Decimal("38"),
                              "Paper journal transfer corrected the hours",
                              actor="2024 paper journal")
        receipt = self.receipts()[0]
        self.assertIsNone(receipt.actor_user_id)
        self.assertEqual(receipt.actor_username, "2024 paper journal")
        self.assertEqual(receipt.staged_by, "2024 paper journal")
        self.assertEqual(receipt.source, SOURCE_INVOICE_REVISION)
        self.assertEqual(receipt.login_reference, "")
        self.assertEqual(receipt.browser_label, "")
        self.week.refresh_from_db()
        self.assertEqual((self.week.revision, self.week.effective_hours),
                         (2, Decimal("38")))

    def test_no_account_and_no_actor_text_is_refused(self):
        """An empty actor id with an empty actor name is not stored evidence."""
        revision = self.stage(hours=38)
        with self.assertRaises(ValidationError):
            execute_invoice_week_change(
                week_id=self.week.pk, expected_revision=1,
                invoice_revision=revision, hours_delta=Decimal("-2"),
                reason=revision.reason, staged_by=" ", user=None,
                source=SOURCE_INVOICE_REVISION)
        self.assert_week_untouched()

    def test_legacy_text_actor_is_never_matched_to_a_similar_account(self):
        """A text actor that happens to name a real account is still text."""
        User.objects.create_user(username="paper ledger",
                                 password=OWNER_PASSWORD)
        apply_work_correction(self.invoice, Decimal("38"), "corrected",
                              actor="paper ledger")
        receipt = self.receipts()[0]
        self.assertIsNone(receipt.actor_user_id)
        self.assertEqual(receipt.actor_username, "paper ledger")
        self.assertEqual(receipt.staged_by, "paper ledger")

    def test_history_names_the_seam_even_without_a_login_context(self):
        apply_work_correction(self.invoice, Decimal("38"), "corrected",
                              actor="2024 paper journal")
        receipt = self.receipts()[0]
        self.assertEqual(audit_reference(receipt),
                         "invoice correction · " + LOGIN_CONTEXT_NOT_RECORDED)
        self.assertIn("invoice correction", self.week_page())

    def test_an_existing_signed_in_session_without_context_still_records_the_actor(self):
        """A session predating login context contributes nothing invented."""
        self.client.logout()
        self.client.force_login(self.owner)
        revision = self.stage(hours=38)
        self.apply(revision)
        receipt = self.receipts()[0]
        self.assertEqual(receipt.actor_user_id, self.owner.pk)
        self.assertEqual(receipt.actor_username, "owner")
        self.assertEqual(receipt.staged_by, "owner")
        self.assertEqual(receipt.login_reference, "")
        self.assertEqual(receipt.browser_label, "")
        self.assertIn(LOGIN_CONTEXT_NOT_RECORDED, self.week_page())


# --- the funded-correction seam --------------------------------------------------

class FundedCorrectionWeekChangeTests(InvoiceWeekChangeTestBase):
    def _proposed(self, hours):
        from .invoice_documents import build_snapshot
        from .invoice_revisions import recalculate
        proposed = build_snapshot(self.invoice)
        for line in proposed["service_lines"]:
            for segment in line["segments"]:
                segment["hours"] = str(hours)
        recalculate(proposed)
        return proposed

    def _stage_funded(self, hours):
        return stage_revision(self.invoice, self._proposed(hours),
                              "Funded correction: two hours were not billable",
                              "funded reviewer", True)

    def test_the_funded_seam_is_named_on_the_receipt_and_keeps_its_stager(self):
        revision = self._stage_funded(38)
        confirm_funded_revision(revision, user=self.owner,
                                login_reference=str(uuid.uuid4()),
                                browser_label="Work laptop")
        receipt = self.receipts()[0]
        self.assertEqual(receipt.source, SOURCE_FUNDED_CORRECTION)
        self.assertEqual(receipt.staged_by, "funded reviewer")
        self.assertEqual(receipt.actor_username, "owner")
        self.assertEqual(receipt.actor_user_id, self.owner.pk)
        self.week.refresh_from_db()
        self.assertEqual((self.week.revision, self.week.effective_hours),
                         (2, Decimal("38")))
        self.assertIn("funded invoice correction", self.week_page())

    def test_a_submitted_invoice_cannot_be_reissued_through_the_funded_seam(self):
        """Reissue restrictions are unchanged: an issued invoice uses a replacement.

        The revision row is written directly here, the way the funded seam's own
        `_finalize_same_number` writes it, so the guard under test is the funded
        confirm seam rather than the staging form."""
        from .invoice_documents import build_snapshot
        mark_submitted(self.invoice, "BILL-M10-003")
        revision = InvoiceRevision.objects.create(
            invoice=self.invoice,
            base_signature=invoice_signature(self.invoice),
            before_snapshot=build_snapshot(self.invoice),
            proposed_snapshot=self._proposed(38),
            reason="Funded correction: two hours were not billable",
            actor="funded reviewer", unsent_confirmed=True)
        with self.assertRaises(CorrectionServiceError) as caught:
            confirm_funded_revision(revision, user=self.owner)
        self.assertIn("replacement", str(caught.exception))
        self.assert_week_untouched()

    def test_the_funded_seam_still_rechecks_the_invoice_signature(self):
        revision = self._stage_funded(38)
        InvoiceRevision.objects.filter(pk=revision.pk).update(
            base_signature=invoice_signature(self.invoice) + "0")
        with self.assertRaises(CorrectionServiceError):
            confirm_funded_revision(revision, user=self.owner)
        self.assert_week_untouched()


# --- old week forms and leakage ---------------------------------------------------

class StaleWeekFormAndLeakageTests(InvoiceWeekChangeTestBase):
    def test_a_week_form_opened_before_the_correction_is_refused_after_it(self):
        """The owner had the week page open at revision 1; the invoice moved it to 2.

        The credentials come from a page rendered while this week was still
        unbilled, exactly like a tab left open from before the invoice ran."""
        unbilled = _make_confirmed_week(self.engagement, dt.date(2026, 2, 23))
        html = self.client.get(reverse("workweek_detail",
                                       args=[unbilled.pk])).content.decode()
        stale = _meta_from_html(html, "Change confirmed hours")
        self.assertEqual(unbilled.revision, 1)

        draft = create_draft(self.customer)
        add_allocation(draft, unbilled)
        invoice = finalize_invoice(draft, DUE)
        self.apply(self.stage(invoice, hours=38))

        unbilled.refresh_from_db()
        self.assertEqual((unbilled.revision, unbilled.effective_hours),
                         (2, Decimal("38")))

        response = self.client.post(
            reverse("workweek_correct", args=[unbilled.pk]),
            dict(stale, reason="opened this page before the invoice correction"))
        self.assertEqual(response.status_code, 409)
        unbilled.refresh_from_db()
        self.assertEqual((unbilled.revision, unbilled.effective_hours),
                         (2, Decimal("38")))
        self.assertEqual(
            WeekChangeReceipt.objects.filter(work_week=unbilled).count(), 1)
        self.assertIn("changed", response.content.decode())

    def test_no_login_reference_or_browser_name_reaches_an_invoice_page_or_document(self):
        revision = self.stage(hours=38)
        self.apply(revision)
        self.invoice.refresh_from_db()
        from .finalize import _render_invoice_html
        surfaces = {
            "invoice page": self.invoice_page(),
            "review page": self.client.get(reverse("invoice_revision_review",
                                                   args=[revision.pk])).content.decode(),
            "invoice document": _render_invoice_html(self.invoice),
            "correction log": self.invoice.correction_reason,
            "source change": str(InvoiceSourceChange.objects.first().before)
            + str(InvoiceSourceChange.objects.first().after),
            "snapshot": str(self.invoice.document_snapshot),
        }
        for label, text in surfaces.items():
            self.assertNotIn(self.login_reference, text, label)
            self.assertNotIn(_short(self.login_reference), text, label)
            self.assertNotIn("Work laptop", text, label)

    def test_export_and_invoice_document_code_never_read_the_audit_context(self):
        """Static guard: the export and document layers never touch receipt identity."""
        root = Path(__file__).resolve().parent
        for name in ("export_archive.py", "export_evidence.py", "export_adapters.py",
                     "export_views.py", "invoice_documents.py", "invoice_history.py",
                     "finalize.py", "invoices.py"):
            source = (root / name).read_text(encoding="utf-8")
            for token in ("WeekChangeReceipt", "login_reference", "browser_label",
                          "staged_by"):
                self.assertNotIn(token, source, f"{name} mentions {token}")

    def test_the_device_label_cookie_is_never_a_write_credential(self):
        """A week change never reads the remembered label, even when it is present."""
        revision = self.stage(hours=38)
        self.client.cookies[BROWSER_LABEL_COOKIE] = "Office%20laptop"
        self.apply(revision)
        receipt = self.receipts()[0]
        # The label recorded is the one this sign-in chose, not the cookie's value.
        self.assertEqual(receipt.browser_label, "Work laptop")


# --- helpers ---------------------------------------------------------------------

class InvoiceSubmissionIdTests(TestCase):
    def test_the_submission_id_is_stable_for_one_correction_and_week(self):
        first = invoice_submission_id(7, 11)
        self.assertEqual(first, invoice_submission_id(7, 11))
        self.assertNotEqual(first, invoice_submission_id(7, 12))
        self.assertNotEqual(first, invoice_submission_id(8, 11))
        self.assertEqual(first.version, 5)
        self.assertEqual(str(uuid.UUID(str(first))), str(first))

    def test_a_missing_identity_is_refused(self):
        for bad in (None, 0, -1, "not-an-id", ""):
            with self.assertRaises(ValidationError):
                invoice_submission_id(bad, 11)
        with self.assertRaises(ValidationError):
            invoice_submission_id(7, 0)
