"""M10-004B acceptance tests — invoice correction service dates.

Controlling documents: M10_004_TICKET.md "Correction dates",
DEC-WORK-CORRECTION-006 (LOCKED 2026-12-15), M10_003_TICKET.md section B,
PERMISSIONS.md (Submission), AGENTS.md rule 5. Synthetic data and isolated
storage only; no owner book.

What is verified here (invoice week command storage only):

* a real signed hour change with no service date no longer manufactures the
  week's Monday: an undated invoice correction stores a null service_date;
* a supplied day is validated, must fall inside the week's stored span, and is
  bound into the command digest so it cannot be swapped onto an already
  recorded correction;
* an undated command keeps the existing canonical digest shape, so a receipt
  recorded before DEC-WORK-CORRECTION-006 still replays byte-for-byte;
* replay, changed-date conflict, and rollback of an invalid day leave the week
  exactly as it was;
* ordinary work entry still requires a day, at both the service layer and the
  ordinary command.

No UI, no rate change, no ledger posting, no re-dating of existing rows.
"""

import datetime as dt
import uuid
from decimal import Decimal

from django.core.exceptions import ValidationError

from .models import (
    WORK_WEEK_CONFIRMED, WORK_WEEK_NEEDS_CONFIRMATION, WorkWeek,
)
from .tests_week_invoice_identity import MONDAY, InvoiceWeekChangeTestBase
from .week_changes import (
    OP_INVOICE_CORRECTION, SOURCE_INVOICE_REVISION, WeekSubmissionReuse,
    execute_invoice_week_change, execute_week_change, payload_digest,
)
from .workweeks import WorkWeekServiceError, add_adjustment

FRIDAY = MONDAY + dt.timedelta(days=4)
WEDNESDAY = MONDAY + dt.timedelta(days=2)
SATURDAY = MONDAY + dt.timedelta(days=5)  # outside the Monday–Friday span

# A separate, unbilled Monday–Friday week for the ordinary-entry tests, so it
# never collides with the invoice-held fixture week's unique (engagement, start).
OPEN_MONDAY = dt.date(2025, 1, 6)
OPEN_WEDNESDAY = OPEN_MONDAY + dt.timedelta(days=2)
OPEN_FRIDAY = OPEN_MONDAY + dt.timedelta(days=4)


class InvoiceCorrectionDateTests(InvoiceWeekChangeTestBase):
    """One issued 40-hour invoice holding one confirmed Monday–Friday week."""

    # --- helpers --------------------------------------------------------------

    def _command(self, revision, *, service_date, expected_revision=1,
                 hours_delta=Decimal("-2")):
        """Run the invoice week command with an explicit service_date."""
        return execute_invoice_week_change(
            week_id=self.week.pk, expected_revision=expected_revision,
            invoice_revision=revision, hours_delta=hours_delta,
            reason=revision.reason, staged_by=revision.actor,
            user=self.owner, source=SOURCE_INVOICE_REVISION,
            service_date=service_date)

    def _expected_digest(self, revision, *, service_date_iso,
                         expected_revision=1, hours_delta="-2.00"):
        """The canonical digest this command must record for a given day."""
        canonical = {
            "invoice": int(revision.invoice_id),
            "invoice_revision": int(revision.pk),
            "hours_delta": hours_delta,
            "reason": revision.reason,
            "staged_by": revision.actor,
            "require_unpaid": True,
        }
        if service_date_iso is not None:
            canonical["service_date"] = service_date_iso
        return payload_digest(
            self.week.pk, expected_revision, OP_INVOICE_CORRECTION, canonical)

    # --- undated and dated --------------------------------------------------

    def test_undated_correction_stores_no_day_and_no_fabricated_monday(self):
        revision = self.stage(hours=38)
        result = self._command(revision, service_date=None)

        adjustment = result.adjustments[0]
        self.assertIsNone(adjustment.service_date)
        self.assertEqual(adjustment.category, "invoice-work-correction")
        self.assertEqual(adjustment.hours, Decimal("-2"))

        self.week.refresh_from_db()
        self.assertEqual((self.week.effective_hours, self.week.revision,
                          self.week.status),
                         (Decimal("38"), 2, WORK_WEEK_CONFIRMED))
        self.assertEqual(self.receipts()[0].operation, OP_INVOICE_CORRECTION)

    def test_dated_correction_stores_the_real_service_day(self):
        revision = self.stage(hours=38)
        result = self._command(revision, service_date=WEDNESDAY)

        self.assertEqual(result.adjustments[0].service_date, WEDNESDAY)
        self.week.refresh_from_db()
        self.assertEqual((self.week.effective_hours, self.week.revision),
                         (Decimal("38"), 2))

    def test_the_whole_span_is_addressable_including_friday(self):
        revision = self.stage(hours=38)
        result = self._command(revision, service_date=FRIDAY)
        self.assertEqual(result.adjustments[0].service_date, FRIDAY)

    # --- digest binding -----------------------------------------------------

    def test_undated_keeps_the_existing_digest_and_a_day_changes_it(self):
        revision = self.stage(hours=38)
        result = self._command(revision, service_date=None)

        # The undated digest is the pre-DEC-WORK-CORRECTION-006 shape: no
        # service_date key, so an older receipt still replays.
        self.assertEqual(
            result.receipt.payload_digest,
            self._expected_digest(revision, service_date_iso=None))
        # A supplied day is bound into the digest, producing a distinct one.
        self.assertNotEqual(
            result.receipt.payload_digest,
            self._expected_digest(revision, service_date_iso=WEDNESDAY.isoformat()))

    def test_dated_digest_carries_the_iso_day(self):
        revision = self.stage(hours=38)
        result = self._command(revision, service_date=WEDNESDAY)
        self.assertEqual(
            result.receipt.payload_digest,
            self._expected_digest(revision, service_date_iso=WEDNESDAY.isoformat()))

    # --- replay -------------------------------------------------------------

    def test_undated_replay_returns_the_original_outcome(self):
        revision = self.stage(hours=38)
        args = dict(
            week_id=self.week.pk, expected_revision=1, invoice_revision=revision,
            hours_delta=Decimal("-2"), reason=revision.reason,
            staged_by=revision.actor, user=self.owner,
            source=SOURCE_INVOICE_REVISION, service_date=None)
        first = execute_invoice_week_change(**args)
        second = execute_invoice_week_change(**args)

        self.assertFalse(first.replayed)
        self.assertTrue(second.replayed)
        self.assertEqual(second.receipt.pk, first.receipt.pk)
        self.assertIsNone(first.adjustments[0].service_date)
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(WorkWeek.objects.get(pk=self.week.pk).revision, 2)

    def test_dated_replay_returns_the_original_outcome(self):
        revision = self.stage(hours=38)
        args = dict(
            week_id=self.week.pk, expected_revision=1, invoice_revision=revision,
            hours_delta=Decimal("-2"), reason=revision.reason,
            staged_by=revision.actor, user=self.owner,
            source=SOURCE_INVOICE_REVISION, service_date=WEDNESDAY)
        first = execute_invoice_week_change(**args)
        second = execute_invoice_week_change(**args)

        self.assertTrue(second.replayed)
        self.assertEqual(second.receipt.pk, first.receipt.pk)
        self.assertEqual(first.adjustments[0].service_date, WEDNESDAY)

    # --- changed-date conflict ----------------------------------------------

    def test_adding_a_day_to_an_applied_undated_correction_is_refused(self):
        revision = self.stage(hours=38)
        base = dict(
            week_id=self.week.pk, expected_revision=1, invoice_revision=revision,
            hours_delta=Decimal("-2"), reason=revision.reason,
            staged_by=revision.actor, user=self.owner,
            source=SOURCE_INVOICE_REVISION)
        execute_invoice_week_change(**base, service_date=None)

        with self.assertRaises(WeekSubmissionReuse):
            execute_invoice_week_change(**base, service_date=WEDNESDAY)

        self.week.refresh_from_db()
        self.assertEqual((self.week.revision, self.week.effective_hours),
                         (2, Decimal("38")))
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertIsNone(self.week.adjustments.get().service_date)

    def test_removing_the_day_from_an_applied_dated_correction_is_refused(self):
        revision = self.stage(hours=38)
        base = dict(
            week_id=self.week.pk, expected_revision=1, invoice_revision=revision,
            hours_delta=Decimal("-2"), reason=revision.reason,
            staged_by=revision.actor, user=self.owner,
            source=SOURCE_INVOICE_REVISION)
        execute_invoice_week_change(**base, service_date=WEDNESDAY)

        with self.assertRaises(WeekSubmissionReuse):
            execute_invoice_week_change(**base, service_date=None)

        self.week.refresh_from_db()
        self.assertEqual(self.week.adjustments.count(), 1)
        self.assertEqual(self.week.adjustments.get().service_date, WEDNESDAY)

    # --- invalid day rolls back ---------------------------------------------

    def test_a_day_outside_the_stored_span_rolls_back_everything(self):
        revision = self.stage(hours=38)
        with self.assertRaises(WorkWeekServiceError) as caught:
            self._command(revision, service_date=SATURDAY)
        self.assertIn("outside the week", str(caught.exception))
        # No partial edit: the claim, the correction-start event and the
        # adjustment all rolled back.
        self.assert_week_untouched()

    def test_a_malformed_day_is_refused_before_any_week_write(self):
        revision = self.stage(hours=38)
        with self.assertRaises(ValidationError):
            self._command(revision, service_date="not-a-date")
        self.assert_week_untouched()


class OrdinaryEntryStillNeedsADayTests(InvoiceWeekChangeTestBase):
    """Undated is an invoice-correction privilege, not an ordinary-entry one."""

    def _open_week(self):
        return WorkWeek.objects.create(
            engagement=self.engagement,
            service_start_date=OPEN_MONDAY,
            service_end_date=OPEN_FRIDAY,
            baseline_hours=Decimal("40"),
            status=WORK_WEEK_NEEDS_CONFIRMATION,
        )

    def test_service_layer_refuses_an_undated_ordinary_adjustment(self):
        week = self._open_week()
        with self.assertRaises(WorkWeekServiceError) as caught:
            add_adjustment(week, None, "Sick / Personal", Decimal("-2"))
        self.assertIn("service date", str(caught.exception))
        self.assertEqual(week.adjustments.count(), 0)

        # A real day inside the week still works.
        adjustment = add_adjustment(
            week, OPEN_WEDNESDAY, "Sick / Personal", Decimal("-2"))
        self.assertEqual(adjustment.service_date, OPEN_WEDNESDAY)

    def test_undated_is_allowed_only_through_the_internal_reason_path(self):
        week = self._open_week()
        with self.assertRaises(WorkWeekServiceError):
            add_adjustment(
                week, None, "invoice-work-correction", Decimal("-2"))

        # The internal invoice-correction path supplies the recorded reason.
        adjustment = add_adjustment(
            week, None, "invoice-work-correction", Decimal("-2"),
            "Client cancelled two hours",
            invoice_correction_reason="Client cancelled two hours")
        self.assertIsNone(adjustment.service_date)

    def test_ordinary_command_still_requires_a_service_date(self):
        with self.assertRaises(ValidationError) as caught:
            execute_week_change(
                week_id=self.week.pk, expected_revision=self.week.revision,
                user=self.owner, submission_id=uuid.uuid4(),
                operation="add_adjustment",
                payload={"category": "Sick / Personal", "hours": "-2"})
        self.assertIn("service_date", str(caught.exception))
        self.assert_week_untouched()
