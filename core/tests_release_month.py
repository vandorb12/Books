"""M9 release rehearsal on a blank April book. See V1_REHEARSAL.md.

Uses authenticated Django form posts for the bookkeeping decisions. The
fixture provisions the chart, creates a synthetic legacy five-day week
and pins issuance and submission times. The companion Chrome test covers
fresh pairing, onboarding and current Monday-to-Sunday weeks. An exact
CSV reimport must preserve the original event, journal and PDF history
and remain exportable alongside rows that have only been staged.
"""

from __future__ import annotations

import csv
import io
import json
import os
import re
import uuid
import zipfile
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db.models import Q, Sum
from django.test import TestCase
from django.urls import reverse
from pypdf import PdfReader

from core import ledger, ledger_cutover, statement_register
from core.expenses import new_capture_token
from core.invoice_revisions import RevisionForm
from core.tests_clock import start_pinned_book_clock
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    Client,
    ClientPayment,
    Engagement,
    ExpenseCapture,
    FinancialAccount,
    Invoice,
    InvoiceWorkAllocation,
    InvoiceRevision,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JournalEntry,
    JournalLine,
    LEDGER_CATEGORY_LIABILITY,
    LedgerAccount,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    OWNERSHIP_BUSINESS,
    PaymentApplication,
    PostingRecord,
    RECONCILIATION_RECONCILED,
    StatementImport,
    StatementImportRow,
    StatementMovement,
    StatementMovementResolution,
    StatementMovementSource,
    StatementReconciliation,
    StatementReconciliationEvidence,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from core.receivables import PAYMENT_STATUS_PARTIAL, invoice_projection

OWNER_USERNAME = "rehearsal-owner"
OWNER_PASSWORD = "synthetic-rehearsal-2026-October"

ANCHOR = date(2026, 3, 31)
PERIOD_START = date(2026, 4, 1)
PERIOD_END = date(2026, 4, 30)

# The synthetic April, in cents. Openings: checking $1,000, card owed $500.
# April: $2,000 reviewed receipt in, $400 checking→card settlement, one $100
# mixed charge on the card ($60 business / $40 owner draw). Expected closes:
# checking $2,600, card owed $200 — the same numbers on both sides of the book.
BANK_OPEN, CARD_OPEN = 100000, 50000
BANK_CLOSE, CARD_CLOSE = 260000, 20000

CSV_HEADER = "date,description,amount\n"
BANK_APRIL = CSV_HEADER + (
    "2026-04-24,Client deposit - synthetic,2000.00\n"
    "2026-04-27,Payment to business card,-400.00\n")
CARD_APRIL = CSV_HEADER + (
    "2026-04-12,Mixed supplier charge,100.00\n"
    "2026-04-27,Payment from checking,-400.00\n")
BANK_REIMPORT = BANK_APRIL  # the exact byte replay: provenance, never a row
# A staged upload the owner never confirmed: its rows are previewed facts that
# no movement or claim was ever built from, so they must stay unlinked.
UNCONFIRMED_APRIL = CSV_HEADER + (
    "2026-04-29,Synthetic row left for review,-25.00\n"
    "2026-04-29,Synthetic second row left for review,25.00\n")

STATEMENT_PDF = b"%PDF-1.7 synthetic rehearsal April statement\n%%EOF\n"

IMPORT_FORM = {
    "profile": "", "date_column": "date", "description_column": "description",
    "date_format": "%Y-%m-%d", "delimiter": "comma", "amount_mode": "signed",
    "amount_column": "amount", "debit_column": "", "credit_column": "",
    "polarity": "positive_is_increase", "external_id_column": "",
    "currency_column": "",
}


def _hidden_fields(html: str, needle: str, names: str) -> dict:
    """One rendered form's hidden write credentials, read from the page markup
    (same pattern as core/tests_workweek_navigation._meta_from_html)."""
    forms = re.findall(r'<form\b[^>]*>(.*?)</form>', html, re.S)
    markup = next(f for f in forms if needle in f)
    return dict(re.findall(
        rf'name="({"|".join(names)})" value="([^"]+)"', markup))


def _signed(response, field: str) -> str:
    found = re.search(rf'name="{field}" value="([^"]+)"',
                      response.content.decode())
    assert found is not None, f"a confirmable preview must carry its {field}"
    return found.group(1)


def _response_bytes(response) -> bytes:
    """The full bytes of a streaming FileResponse or a normal response."""
    if getattr(response, "streaming", False):
        return b"".join(response.streaming_content)
    return response.content


class ReleaseMonthRehearsalTest(TestCase):
    """One ordered rehearsal; every stage asserts the accounting invariant,
    not merely the UI path."""

    def setUp(self):
        # Private disposable document storage for this rehearsal only.
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.enterContext(self.settings(DATA_DIR=Path(directory.name)))

        # Anonymous home redirects to the sign-in page (the checklist's Access
        # row), then the real create_owner command and a real login.
        response = self.client.get(reverse("home"))
        self.assertRedirects(response, reverse("login") + "?next=/")
        with patch.dict(os.environ, {"OWNER_PASSWORD": OWNER_PASSWORD}):
            call_command("create_owner", username=OWNER_USERNAME)
        self.assertTrue(self.client.login(username=OWNER_USERNAME,
                                          password=OWNER_PASSWORD))
        self.assertEqual(self.client.get(reverse("home")).status_code, 200)

        # Chart provisioning is a cutover service step (documented exception
        # to page-only driving; the pages post against it).
        ledger.ensure_chart()
        self.category = LedgerAccount.objects.get(code="5000")

        # Test-only controlled clock (core/tests_clock.py, the shared seam
        # existing fixtures use): the rehearsal pins the synthetic April so
        # issuance and submission evidence are chronologically inside the
        # month being reviewed and exported. Production code calls the real
        # clock; nothing here changes application behavior.
        start_pinned_book_clock(self, issue=date(2026, 4, 17),
                                submit=datetime(2026, 4, 17, 10, 0))

    # --- helpers: the owner's own pages (small excerpts from the M6
    # walkthrough's proven route flows) ------------------------------------------

    def dollars(self, cents: int) -> str:
        return f"{cents // 100}.{cents % 100:02d}"

    def open_checkpoint(self, account, cents, ref):
        data = {"account": account.pk, "closing_date": ANCHOR.isoformat(),
                "closing_balance": self.dollars(cents), "source_ref": ref}
        response = self.client.post(reverse("opening_checkpoint"), data)
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            reverse("opening_checkpoint_confirm"),
            dict(data, preview_signature=_signed(response, "preview_signature")),
            follow=True)
        self.assertEqual(response.status_code, 200)
        state = ledger_cutover.current_checkpoint_state(account)
        self.assertEqual((state["closing_date"], state["closing_balance_cents"]),
                         (ANCHOR, cents))

    def stage_import(self, account, filename, content):
        def upload():
            return SimpleUploadedFile(filename, content.encode(),
                                      content_type="text/csv")
        response = self.client.post(
            reverse("statement_import_stage"),
            dict(IMPORT_FORM, account=str(account.pk), action="preview",
                 file=upload()))
        self.assertEqual(response.status_code, 200)
        token = response.context["preview_token"]
        response = self.client.post(
            reverse("statement_import_stage"),
            dict(IMPORT_FORM, account=str(account.pk), action="confirm",
                 token=token, file=upload()), follow=True)
        self.assertEqual(response.status_code, 200)
        return StatementImport.objects.filter(profile__account=account,
                                              original_filename=filename).order_by(
            "-id").first()

    def register_import(self, statement_import):
        response = self.client.get(
            reverse("statement_register_review", args=[statement_import.pk]))
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            reverse("statement_register_review", args=[statement_import.pk]),
            {"action": "confirm",
             "preview_token": response.context["preview_token"]}, follow=True)
        self.assertEqual(response.status_code, 200)

    def match_existing(self, movement, kind, source_id, reason):
        url = reverse("statement_match", args=[movement.pk])
        response = self.client.post(url, {
            "action": "preview_existing", "candidate_kind": kind,
            "candidate_source": str(source_id)})
        self.assertEqual(response.status_code, 200)
        return self.client.post(url, {
            "action": "confirm_existing",
            "token": _signed(response, "token"), "reason": reason})

    def pair_transfer(self, movement, other, settlement, reason):
        url = reverse("statement_match", args=[movement.pk])
        response = self.client.post(url, {
            "action": "preview_transfer", "pair_with": str(other.pk),
            "settlement_date": settlement.isoformat()})
        self.assertEqual(response.status_code, 200)
        return self.client.post(url, {
            "action": "confirm_transfer",
            "token": _signed(response, "token"), "reason": reason})

    def movements(self, account):
        return list(StatementMovement.objects.filter(account=account)
                    .order_by("statement_date", "id"))

    def movement_on(self, account, on):
        rows = [m for m in self.movements(account) if m.statement_date == on]
        self.assertEqual(len(rows), 1, (account, on))
        return rows[0]

    def counts(self):
        return (JournalEntry.objects.count(), PostingRecord.objects.count(),
                JournalLine.objects.count())

    def ledger_net(self, account):
        """Signed business-ledger balance of the account's chart link: debit
        minus credit for an asset, the reverse for a card liability (excerpt
        from core/tests_m6_walkthrough.WalkthroughTestBase)."""
        link = LedgerAccount.objects.filter(code=f"FA-{account.pk}").first()
        self.assertIsNotNone(link)
        totals = JournalLine.objects.filter(account=link).aggregate(
            debit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_DEBIT)),
            credit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))
        net = (totals["debit"] or 0) - (totals["credit"] or 0)
        return -net if link.category == LEDGER_CATEGORY_LIABILITY else net

    def account_lines(self, account):
        """(debit total, credit total) posted on one account's ledger link."""
        link = LedgerAccount.objects.get(code=f"FA-{account.pk}")
        totals = JournalLine.objects.filter(account=link).aggregate(
            debit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_DEBIT)),
            credit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))
        return totals["debit"] or 0, totals["credit"] or 0

    # --- the rehearsal ------------------------------------------------------------

    def test_release_month(self):
        # === setup through the owner's pages ==================================
        response = self.client.post(reverse("business_settings"), {
            "name": "Rehearsal Synthetic IT", "currency": CURRENCY_USD,
            "default_payment_term": "net_15",
            "confirmation_weekday": "fri", "confirmation_time": "18:00:00",
            "followup_weekday": "mon", "followup_time": "09:00:00"},
            follow=True)
        self.assertContains(response, "Business settings saved.")
        self.client.post(reverse("client_create"),
                         {"name": "Synthetic Rehearsal Client"})
        self.customer = Client.objects.get(name="Synthetic Rehearsal Client")

        for name, kind in (("Rehearsal Checking", ACCOUNT_TYPE_CHECKING),
                           ("Rehearsal Card", ACCOUNT_TYPE_CREDIT_CARD)):
            response = self.client.post(reverse("account_create"), {
                "name": name, "account_type": kind,
                "ownership": OWNERSHIP_BUSINESS, "institution": "",
                "last4": ""}, follow=True)
            self.assertContains(response, f"Account \u201c{name}\u201d added.")
        self.bank = FinancialAccount.objects.get(name="Rehearsal Checking")
        self.card = FinancialAccount.objects.get(name="Rehearsal Card")

        # Verified openings through the guided cutover pages: two balanced
        # entries stand before any April activity.
        self.open_checkpoint(self.bank, BANK_OPEN, "synthetic-opening-checking")
        self.open_checkpoint(self.card, CARD_OPEN, "synthetic-opening-card")
        self.assertEqual(JournalEntry.objects.count(), 2)
        self.assertEqual(JournalLine.objects.count(), 4)
        self.assertEqual(self.ledger_net(self.bank), BANK_OPEN)
        self.assertEqual(self.ledger_net(self.card), CARD_OPEN)
        openings = self.counts()

        # === work week confirm through the week pages =========================
        # The engagement and its rate travel the engagement pages.
        self.client.post(reverse("engagement_create"), {
            "client": self.customer.pk, "service": "",
            "new_service_name": "IT support",
            "description": "Synthetic rehearsal retainer",
            "expected_weekly_hours": "40", "default_payment_term": "",
            "late_payment_wording": ""})
        self.engagement = Engagement.objects.get(client=self.customer)
        response = self.client.post(
            reverse("engagement_detail", args=[self.engagement.pk]), {
                "add_rate": "1", "effective_from": "2026-01-01",
                "hourly_rate": "100", "weekend_rate": ""}, follow=True)
        self.assertContains(response, "Rate")
        self.rate = self.engagement.rates.get()

        # Service-level fixture (documented): the pinned April week. Week
        # materialization is date-relative to the real today, so the frozen
        # rehearsal creates the synthetic week through the ORM and then
        # confirms it through the owner's confirm page.
        self.week = WorkWeek.objects.create(
            engagement=self.engagement, service_start_date=date(2026, 4, 6),
            service_end_date=date(2026, 4, 10), baseline_hours=Decimal("40"))
        meta = _hidden_fields(
            self.client.get(reverse("workweek_detail",
                                    args=[self.week.pk])).content.decode(),
            'id="confirm-hours"',
            ("submission_id", "expected_revision", "saved_hours", "form_proof"))
        self.assertIn("submission_id", meta)
        response = self.client.post(reverse("workweek_confirm",
                                            args=[self.week.pk]), meta,
                                    follow=True)
        self.assertContains(response, "confirmed")
        self.week.refresh_from_db()
        self.assertEqual(self.week.status, WORK_WEEK_CONFIRMED)
        self.assertEqual(self.week.effective_hours, Decimal("40"))
        # Confirming a week posts nothing.
        self.assertEqual(self.counts(), openings)

        # === issuance: draft -> add week -> finalize (real PDF) -> submit =====
        self.client.post(reverse("invoice_draft_create"),
                         {"client": self.customer.pk})
        self.invoice = Invoice.objects.get(status="draft")
        response = self.client.post(
            reverse("invoice_draft_add_week", args=[self.invoice.pk]),
            {"work_week": self.week.pk}, follow=True)
        self.assertContains(response, "added to draft")

        response = self.client.post(
            reverse("invoice_finalize_confirm", args=[self.invoice.pk]),
            {"due_date": "2026-05-02"}, follow=True)
        self.assertContains(response, "Invoice finalized as")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.frozen_total_cents, 400000)
        v1 = self.invoice.pdf_versions.get(version=1)
        v1_bytes = Path(v1.storage_path).read_bytes()
        self.assertTrue(v1_bytes.startswith(b"%PDF"))
        self.assertEqual(v1.snapshot["total_cents"], 400000)

        # Issuing an invoice posts nothing (cash basis, rule 1).
        self.assertEqual(self.counts(), openings)

        # === correction through the guided correction editor ===================
        # The correction lands before submission (the ordinary revision route
        # is the unsent-invoice path; a submitted invoice would take the
        # funded/retraction workflow instead — proven in core/tests_m2_006).
        allocation = InvoiceWorkAllocation.objects.get(invoice=self.invoice)
        form = RevisionForm(self.invoice)
        data = {name: (form[name].value() or "") for name in form.fields}
        data.update(unsent_confirmed="on",
                    reason="Synthetic rehearsal: two hours were entered wrong.")
        data[f"correction_day_{allocation.pk}"] = "2026-04-08"
        data[f"hours_{allocation.pk}_{self.rate.pk}"] = "38"
        response = self.client.post(
            reverse("invoice_revision_edit", args=[self.invoice.pk]), data,
            follow=True)
        self.assertContains(response, "Review invoice correction")
        revision = InvoiceRevision.objects.get(invoice=self.invoice,
                                               status="pending")
        response = self.client.post(
            reverse("invoice_revision_review", args=[revision.pk]),
            {"action": "confirm"}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.frozen_total_cents, 380000)
        self.week.refresh_from_db()
        self.assertEqual(self.week.effective_hours, Decimal("38"))
        self.assertEqual(self.week.adjustments.get().service_date,
                         date(2026, 4, 8))

        # Preserved PDF: v1 stands byte-stable beside the new current v2.
        v1.refresh_from_db()
        self.assertEqual(v1.snapshot["total_cents"], 400000)
        self.assertFalse(v1.is_current)
        v2 = self.invoice.pdf_versions.get(version=2)
        self.assertTrue(v2.is_current)
        self.assertEqual(v2.snapshot["total_cents"], 380000)
        self.assertEqual(Path(v1.storage_path).read_bytes(), v1_bytes)
        download = self.client.get(
            reverse("invoice_pdf_download", args=[self.invoice.pk]),
            {"version": "1"})
        self.assertEqual(download.status_code, 200)
        self.assertEqual(_response_bytes(download), v1_bytes)
        current = self.client.get(
            reverse("invoice_pdf_download", args=[self.invoice.pk]))
        current_bytes = _response_bytes(current)
        self.assertTrue(current_bytes.startswith(b"%PDF"))
        text = "\n".join(page.extract_text() for page in
                         PdfReader(io.BytesIO(current_bytes)).pages)
        self.assertIn(self.invoice.number, text)
        self.assertIn("$3800.00", text)

        response = self.client.post(
            reverse("invoice_mark_submitted", args=[self.invoice.pk]),
            {"submission_reference": "synthetic rehearsal submission"},
            follow=True)
        self.assertContains(response, "marked as submitted")
        self.invoice.refresh_from_db()
        self.assertEqual(self.invoice.status, "submitted")
        self.assertEqual(self.invoice.submitted_pdf_version, 2)
        self.assertEqual(self.counts(), openings)  # correction/submit post nothing

        # === payment: record, confirm, apply — posts nothing ===================
        response = self.client.post(reverse("payment_record"), {
            "client": self.customer.pk, "amount": "2000.00",
            "notice_date": "2026-04-24", "reference": "rehearsal-deposit"})
        self.assertEqual(response.status_code, 302)
        self.payment = ClientPayment.objects.order_by("-id").first()
        response = self.client.post(
            reverse("payment_confirm", args=[self.payment.pk]),
            {"received_on": "2026-04-24",
             "destination_account": str(self.bank.pk)})
        self.assertEqual(response.status_code, 302)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, CLIENT_PAYMENT_RECEIVED)
        response = self.client.post(
            reverse("payment_apply", args=[self.payment.pk]),
            {"effective_date": "2026-04-24",
             f"apply_{self.invoice.pk}": "2000.00"})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PaymentApplication.objects.filter(
            payment=self.payment, amount_cents=200000).count(), 1)
        # Recording and applying a payment posts nothing (rule 1).
        self.assertEqual(self.counts(), openings)

        projection = invoice_projection(self.invoice, PERIOD_END)
        self.assertEqual(projection["payment_status"], PAYMENT_STATUS_PARTIAL)
        self.assertEqual(projection["balance_cents"], 180000)

        # === receipt review: the deposit's sole ledger effect ==================
        review_data = {"service": "2000.00", "reimbursement": "0", "credit": "0",
                       "advance": "0",
                       "reason": "Synthetic rehearsal: the April deposit for "
                                 "billed work."}
        response = self.client.post(
            reverse("receipt_review", args=[self.payment.pk]), review_data)
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            reverse("receipt_review_confirm", args=[self.payment.pk]),
            dict(review_data,
                 preview_signature=_signed(response, "preview_signature")),
            follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.counts(), (openings[0] + 1, openings[1] + 1,
                                         openings[2] + 2))
        self.assertEqual(JournalLine.objects.filter(
            account__code="4000", direction=JOURNAL_DIRECTION_CREDIT,
            amount_cents=200000).count(), 1)

        # === expense split: $100 mixed $60/$40 on the business card ============
        response = self.client.post(reverse("expense_capture_create"), {
            "capture_token": new_capture_token(),
            "capture_date": "2026-04-12", "vendor": "Synthetic Rehearsal Supplier",
            "description": "", "amount": "100.00",
            "business_purpose": "Shared supplier work", "category": "",
            "payment_source": "", "funding_account": ""})
        self.assertEqual(response.status_code, 302)
        self.capture = ExpenseCapture.objects.order_by("-id").first()
        self.assertEqual(self.counts(), (openings[0] + 1, openings[1] + 1,
                                         openings[2] + 2))  # capture posts nothing

        url = reverse("expense_review", args=[self.capture.pk])
        facts = {"action": "preview", "classification": "mixed",
                 "funding_account": str(self.card.pk),
                 "expense_ledger": str(self.category.pk),
                 "business_amount": "60.00", "personal_amount": "40.00"}
        response = self.client.post(url, facts)
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            url, dict(facts, action="confirm",
                      preview_digest=_signed(response, "preview_digest")),
            follow=True)
        self.assertEqual(response.status_code, 200)
        # Rule 4: personal use of business funds — the personal part is a
        # reviewed Owner Draw, and the *full* charge credits the card.
        self.assertEqual(self.counts(), (openings[0] + 2, openings[1] + 2,
                                         openings[2] + 5))
        self.assertEqual(JournalLine.objects.filter(
            account__code="5000", direction=JOURNAL_DIRECTION_DEBIT,
            amount_cents=6000).count(), 1)
        self.assertEqual(JournalLine.objects.filter(
            account__code="3200", direction=JOURNAL_DIRECTION_DEBIT,
            amount_cents=4000).count(), 1)

        # === statement import: both registers ==================================
        self.bank_import = self.stage_import(self.bank, "rehearsal-april-checking.csv",
                                             BANK_APRIL)
        self.card_import = self.stage_import(self.card, "rehearsal-april-card.csv",
                                             CARD_APRIL)
        self.register_import(self.bank_import)
        self.register_import(self.card_import)
        self.assertEqual(len(self.movements(self.bank)), 2)
        self.assertEqual(len(self.movements(self.card)), 2)
        for account in (self.bank, self.card):
            for movement in self.movements(account):
                self.assertEqual(StatementMovementSource.objects.filter(
                    movement=movement).count(), 1)
        self.assertEqual(self.counts(), (openings[0] + 2, openings[1] + 2,
                                         openings[2] + 5))  # import posts nothing

        # === reimport: the same bytes again, provenance never another row ======
        # Rule 2 through the owner's own pages: the second upload of the
        # identical file is recognised as a byte replay, adds one provenance link
        # to each canonical movement, and never becomes a movement or a posting.
        self.bank_replay = self.stage_import(
            self.bank, "rehearsal-april-checking.csv", BANK_REIMPORT)
        self.assertEqual([decision.disposition for decision in
                          statement_register.preview_register_import(
                              self.bank_replay.pk).decisions],
                         ["byte_replay", "byte_replay"])
        self.register_import(self.bank_replay)
        self.assertEqual(len(self.movements(self.bank)), 2)  # no new movement
        for movement in self.movements(self.bank):
            self.assertEqual(StatementMovementSource.objects.filter(
                movement=movement).count(), 2)  # original + replay occurrence
        self.assertEqual(self.counts(), (openings[0] + 2, openings[1] + 2,
                                         openings[2] + 5))  # replay posts nothing

        # === match: the deposit and the purchase claim their events ============
        deposit = self.movement_on(self.bank, date(2026, 4, 24))
        response = self.match_existing(
            deposit, "client_payment", self.payment.pk,
            "Synthetic rehearsal: the statement deposit is the payment I "
            "applied to the submitted invoice.")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StatementMovementResolution.objects.get(
            movement=deposit).kind, MOVEMENT_RESOLUTION_EXISTING)

        purchase = self.movement_on(self.card, date(2026, 4, 12))
        response = self.match_existing(
            purchase, "expense_charge", self.capture.pk,
            "Synthetic rehearsal: the card statement row is the mixed purchase "
            "I captured and reviewed.")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StatementMovementResolution.objects.get(
            movement=purchase).kind, MOVEMENT_RESOLUTION_EXISTING)
        # Matching claims rows; it never reposts the money (rule 2).
        self.assertEqual(self.counts(), (openings[0] + 2, openings[1] + 2,
                                         openings[2] + 5))

        # === transfer: the two settlement rows are one asset move ==============
        bank_settlement = self.movement_on(self.bank, date(2026, 4, 27))
        card_settlement = self.movement_on(self.card, date(2026, 4, 27))
        response = self.pair_transfer(
            bank_settlement, card_settlement, date(2026, 4, 27),
            "Synthetic rehearsal: the checking withdrawal and the card receipt "
            "are one settlement.")
        self.assertEqual(response.status_code, 200)
        for row in (bank_settlement, card_settlement):
            self.assertEqual(StatementMovementResolution.objects.get(
                movement=row).kind, MOVEMENT_RESOLUTION_TRANSFER)
        self.assertEqual(self.counts(), (openings[0] + 3, openings[1] + 3,
                                         openings[2] + 7))
        lo, hi = sorted([bank_settlement.pk, card_settlement.pk])
        transfer_postings = PostingRecord.objects.filter(
            event_key=f"evt-transfer-{lo}-{hi}")
        self.assertEqual(transfer_postings.count(), 1)  # exactly one posting
        transfer_lines = sorted(
            (line.account.code, line.direction, line.amount_cents)
            for line in transfer_postings.first().entry.lines.all())
        self.assertEqual(transfer_lines, [
            (f"FA-{self.bank.pk}", JOURNAL_DIRECTION_CREDIT, 40000),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_DEBIT, 40000)])
        # Rule 3: the settlement touched no income or expense account.
        self.assertEqual(JournalLine.objects.filter(
            entry=transfer_postings.first().entry,
            account__category__in=("income", "expense")).count(), 0)

        # === reconcile: both April periods at the statement closes =============
        evidence = {}
        for account, label in ((self.bank, "checking"), (self.card, "card")):
            url = reverse("account_reconcile", args=[account.pk])
            response = self.client.post(url, {
                "action": "upload", "request_id": str(uuid.uuid4()),
                "file": SimpleUploadedFile(f"rehearsal-april-{label}.pdf",
                                           STATEMENT_PDF,
                                           content_type="application/pdf")})
            self.assertRedirects(response, url)
            evidence[account.pk] = StatementReconciliationEvidence.objects.filter(
                account=account).order_by("-id").first().pk

        for account, close in ((self.bank, BANK_CLOSE), (self.card, CARD_CLOSE)):
            response = self.client.post(
                reverse("account_reconcile", args=[account.pk]), {
                    "action": "preview",
                    "period_start": PERIOD_START.isoformat(),
                    "period_end": PERIOD_END.isoformat(),
                    "statement_balance": self.dollars(close),
                    "evidence": evidence[account.pk],
                    "full_statement_coverage": "on"})
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.context["preview"]["ready"],
                            response.context["preview"]["blockers"])
            response = self.client.post(
                reverse("account_reconcile", args=[account.pk]), {
                    "action": "confirm", "token": response.context["token"],
                    "reason": "Synthetic rehearsal: the April statement matches "
                              "every recorded movement."}, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertFalse(any("refused" in str(message).lower()
                                 for message in response.context["messages"]))
        for account in (self.bank, self.card):
            row = StatementReconciliation.objects.get(account=account)
            self.assertEqual((row.period_start, row.period_end, row.status),
                             (PERIOD_START, PERIOD_END,
                              RECONCILIATION_RECONCILED))
        # Reconciling posts nothing, and the ledger now carries the statement
        # closes exactly.
        self.assertEqual(self.counts(), (openings[0] + 3, openings[1] + 3,
                                         openings[2] + 7))
        self.assertEqual(self.ledger_net(self.bank), BANK_CLOSE)
        self.assertEqual(self.ledger_net(self.card), CARD_CLOSE)

        # === totals: the whole book balances, each event posted once ===========
        totals = JournalLine.objects.aggregate(
            debit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_DEBIT)),
            credit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))
        self.assertEqual(totals["debit"], totals["credit"])
        self.assertEqual(JournalEntry.objects.count(), 5)  # 2 openings + receipt
        # + expense split + transfer — nothing else ever posted
        self.assertEqual(self.account_lines(self.bank), (300000, 40000))
        self.assertEqual(self.account_lines(self.card), (40000, 60000))
        self.assertEqual(JournalLine.objects.filter(
            account__code="4000", direction=JOURNAL_DIRECTION_CREDIT).aggregate(
            total=Sum("amount_cents"))["total"], 200000)
        self.assertEqual(JournalLine.objects.filter(
            account__code="5000").aggregate(
            total=Sum("amount_cents"))["total"], 6000)
        self.assertEqual(JournalLine.objects.filter(
            account__code="3200").aggregate(
            total=Sum("amount_cents"))["total"], 4000)
        # No economic event posted twice: every posting record's event_key is
        # unique across the book.
        event_keys = list(PostingRecord.objects.values_list("event_key",
                                                            flat=True))
        self.assertTrue(all(k for k in event_keys))
        duplicates = {k for k in event_keys if event_keys.count(k) > 1}
        self.assertEqual(duplicates, set(),
                         "each economic event posted exactly once")

        # === month review: the owner marks April reviewed =======================
        month_url = reverse("month_review_page", args=[PERIOD_START.isoformat()])
        page = self.client.get(month_url)
        self.assertEqual(page.status_code, 200)
        self.assertTrue(page.context["view"]["ready"],
                        page.context["view"]["blockers"])
        signoff = _hidden_fields(page.content.decode(),
                                 'name="preview_digest"',
                                 ("preview_digest", "request_id"))
        response = self.client.post(month_url, dict(
            signoff, action="confirm", confirm="yes",
            reason="Synthetic rehearsal: April reviewed with the reconciled "
                   "registers and the disclosed receivable."), follow=True)
        self.assertContains(response, "marked reviewed")
        page = self.client.get(month_url)
        self.assertEqual(page.context["view"]["review"]["status"],
                         "reviewed_current")
        # The signoff recorded a decision, not a posting.
        self.assertEqual(self.counts(), (openings[0] + 3, openings[1] + 3,
                                         openings[2] + 7))

        # === export: preview, approve, download, verify =========================
        export_url = reverse("export_archive")
        page = self.client.get(export_url, {"start": PERIOD_START.isoformat(),
                                            "end": PERIOD_END.isoformat()})
        self.assertEqual(page.status_code, 200)
        fields = _hidden_fields(page.content.decode(), 'name="token"',
                                ("package", "start", "end", "as_of", "token"))
        response = self.client.post(reverse("export_archive_download"),
                                    dict(fields, acknowledge_omissions="1"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")
        payload = _response_bytes(response)
        with zipfile.ZipFile(io.BytesIO(payload)) as archive_file:
            names = archive_file.namelist()
            self.assertIsNone(archive_file.testzip())  # no corrupt member
            self.assertEqual(len(names), len(set(names)))  # each member once
            self.assertIn("manifest.json", names)
            manifest = json.loads(archive_file.read("manifest.json"))
            self.assertGreater(manifest["file_count"], 0)
            self.assertEqual(manifest["file_count"], len(manifest["files"]))
            indexed = {entry["path"] for entry in manifest["files"]}
            self.assertTrue(indexed.issubset(set(names)),
                            "the manifest indexes members the ZIP carries")

            # The journal travels balanced, in exact cents.
            self.assertIn("journal_lines.csv", names)
            lines = list(csv.DictReader(
                io.StringIO(archive_file.read("journal_lines.csv")
                            .decode("utf-8"))))
            debit = sum(int(row["amount_cents"]) for row in lines
                        if row["direction"] == "debit")
            credit = sum(int(row["amount_cents"]) for row in lines
                         if row["direction"] == "credit")
            self.assertEqual(debit, credit)
            self.assertGreater(debit, 0)

            # The preserved PDFs and the statement evidence are attached.
            self.assertTrue(any(name.endswith(f"{self.invoice.number}_v1.pdf")
                                for name in names), names)
            self.assertTrue(any(name.endswith(f"{self.invoice.number}_v2.pdf")
                                for name in names), names)
            exported_v1 = next(archive_file.read(name) for name in names
                               if name.endswith(f"{self.invoice.number}_v1.pdf"))
            self.assertEqual(exported_v1, v1_bytes)  # byte-identical preserved PDF
            self.assertTrue(any("rehearsal-april-checking.csv" in name
                                for name in names), names)
            self.assertTrue(any("rehearsal-april-card.pdf" in name
                                for name in names), names)

            # Rule 2 carried into the exported book: the replayed upload's rows
            # travel beside the original import's rows, every stored row exactly
            # once, and each replayed row names the one canonical movement it
            # repeats through its provenance link.
            import_rows = list(csv.DictReader(io.StringIO(
                archive_file.read("statement_import_rows.csv")
                .decode("utf-8"))))
            stored_rows = {str(row.pk) for row in StatementImportRow.objects.filter(
                statement_import__profile__account__in=(self.bank, self.card))}
            self.assertEqual({row["row_id"] for row in import_rows}, stored_rows,
                             "every stored import row travels exactly once")
            self.assertEqual(len(import_rows), 6)  # 2 + 2 confirmed, 2 replayed
            provenance = {str(source.source_row_id): str(source.movement_id)
                          for source in StatementMovementSource.objects.filter(
                              movement__account__in=(self.bank, self.card))}
            for row in import_rows:
                self.assertEqual(row["movement_id"],
                                 provenance.get(row["row_id"], ""),
                                 (row["row_id"], row["ordinal"]))
            self.assertEqual({row["movement_id"] for row in import_rows},
                             {str(movement.pk) for movement in
                              self.movements(self.bank) + self.movements(self.card)})
            replayed = [row for row in import_rows
                        if row["import_id"] == str(self.bank_replay.pk)]
            self.assertEqual(len(replayed), 2)
            self.assertEqual({row["movement_id"] for row in replayed},
                             {str(movement.pk) for movement in self.movements(self.bank)})
            # The claim columns restate the one claim the books recorded on each
            # movement: a canonical row and its replay carry the same claim id,
            # and the archive holds no second claim for the repeated occurrence.
            claims = list(csv.DictReader(io.StringIO(
                archive_file.read("register_movement_claims.csv").decode("utf-8"))))
            self.assertEqual(len(claims), 4)  # 2 matches + 2 transfer sides
            self.assertEqual({row["movement_id"]: row["claim_id"] for row in import_rows},
                             {claim["movement_id"]: claim["claim_id"] for claim in claims})
            self.assertEqual({row["claim_id"] for row in import_rows},
                             {str(claim.pk) for claim in
                              StatementMovementResolution.objects.all()})
            # Both uploads of the identical file are kept as their own evidence,
            # each hashing to the bytes the owner uploaded (rule 5).
            uploads = sorted(name for name in names
                             if name.startswith("source-evidence/")
                             and name.endswith("rehearsal-april-checking.csv"))
            self.assertEqual(len(uploads), 2, names)
            for name in uploads:
                self.assertEqual(archive_file.read(name), BANK_APRIL.encode())

        # Exporting read the books only.
        self.assertEqual(self.counts(), (openings[0] + 3, openings[1] + 3,
                                         openings[2] + 7))

    # --- rule 2, proven on its own blank book: register side and export side ---

    def test_reimport_proves_rule_two(self):
        """The exact reimport of a confirmed statement adds provenance, never a
        second movement or a second posting (M0_POSTING_RULES rule 2). This is
        the register-side proof on its own blank book; the same month now also
        travels through the export in ``test_release_month``, and
        ``test_export_carries_replayed_and_unlinked_rows`` holds the export
        regression the rehearsal finding asked for."""
        self.client.post(reverse("account_create"), {
            "name": "Rehearsal Checking", "account_type": ACCOUNT_TYPE_CHECKING,
            "ownership": OWNERSHIP_BUSINESS, "institution": "", "last4": ""})
        bank = FinancialAccount.objects.get(name="Rehearsal Checking")
        self.open_checkpoint(bank, BANK_OPEN, "synthetic-opening-checking")
        after_opening = self.counts()

        first = self.stage_import(bank, "rehearsal-april-checking.csv", BANK_APRIL)
        self.register_import(first)
        self.assertEqual(len(self.movements(bank)), 2)
        after_register = self.counts()
        self.assertEqual(after_register, after_opening)  # registering posts nothing

        replay = self.stage_import(bank, "rehearsal-april-checking.csv",
                                   BANK_REIMPORT)
        dispositions = [d.disposition for d in
                        statement_register.preview_register_import(
                            replay.pk).decisions]
        self.assertEqual(dispositions, ["byte_replay", "byte_replay"])
        self.register_import(replay)

        # The replay never became a movement: the register still holds two
        # canonical rows, each now carrying both source links.
        self.assertEqual(len(self.movements(bank)), 2)
        for movement in self.movements(bank):
            self.assertEqual(StatementMovementSource.objects.filter(
                movement=movement).count(), 2)
        self.assertEqual(self.counts(), after_register)  # nothing reposted

    def test_export_carries_replayed_and_unlinked_rows(self):
        """The export regression the rehearsal finding asked for, on its own
        blank book: a confirmed register, an exact byte replay of the same
        upload, and an upload left waiting for review.

        What the exported book must show (M0_POSTING_RULES rule 2, AGENTS.md
        rules 2, 5 and 6): every stored import row travels exactly once, the
        replayed rows name the canonical movements their provenance links were
        accepted against, a row nothing was ever confirmed against stays
        unlinked with no movement and no claim invented for it, both uploads of
        the identical file are kept as their own source evidence, and no amount
        is posted a second time."""
        self.client.post(reverse("account_create"), {
            "name": "Rehearsal Checking", "account_type": ACCOUNT_TYPE_CHECKING,
            "ownership": OWNERSHIP_BUSINESS, "institution": "", "last4": ""})
        bank = FinancialAccount.objects.get(name="Rehearsal Checking")
        self.open_checkpoint(bank, BANK_OPEN, "synthetic-opening-checking")
        openings = self.counts()
        self.assertEqual(openings[0], 1)  # the opening checkpoint is the only posting

        first = self.stage_import(bank, "rehearsal-april-checking.csv", BANK_APRIL)
        self.register_import(first)
        replay = self.stage_import(bank, "rehearsal-april-checking.csv", BANK_REIMPORT)
        self.register_import(replay)
        waiting = self.stage_import(bank, "rehearsal-waiting-checking.csv",
                                    UNCONFIRMED_APRIL)

        # Registering and replaying posted nothing and added no movement; the
        # waiting upload stored its rows without becoming anything.
        self.assertEqual(self.counts(), openings)
        self.assertEqual(StatementMovement.objects.filter(account=bank).count(), 2)
        provenance = {str(source.source_row_id): str(source.movement_id)
                      for source in StatementMovementSource.objects.filter(
                          movement__account=bank)}
        self.assertEqual(len(provenance), 4)  # 2 canonical rows + 2 replay rows

        export_url = reverse("export_archive")
        page = self.client.get(export_url, {"start": PERIOD_START.isoformat(),
                                            "end": PERIOD_END.isoformat()})
        self.assertEqual(page.status_code, 200)
        fields = _hidden_fields(page.content.decode(), 'name="token"',
                                ("package", "start", "end", "as_of", "token"))
        response = self.client.post(reverse("export_archive_download"),
                                    dict(fields, acknowledge_omissions="1"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/zip")

        with zipfile.ZipFile(io.BytesIO(_response_bytes(response))) as archive_file:
            names = archive_file.namelist()
            self.assertIsNone(archive_file.testzip())  # no corrupt member
            self.assertIn("statement_import_rows.csv", names)

            # Two uploads of one file stay two imports, each with its own rows.
            imports = {row["import_id"]: row for row in csv.DictReader(io.StringIO(
                archive_file.read("statement_imports.csv").decode("utf-8")))}
            self.assertEqual(len(imports), 3)  # confirmed, replayed, still waiting
            self.assertEqual({row["row_count"] for row in imports.values()}, {"2"})

            rows = list(csv.DictReader(io.StringIO(
                archive_file.read("statement_import_rows.csv").decode("utf-8"))))
            self.assertEqual(len(rows), 6)  # 2 confirmed + 2 replayed + 2 waiting
            self.assertEqual({row["row_id"] for row in rows},
                             {str(row.pk) for row in StatementImportRow.objects.filter(
                                 statement_import__profile__account=bank)},
                             "every stored import row travels exactly once")
            # A linked row names its recorded movement; an unlinked row names
            # nothing, because nothing was ever confirmed from it.
            for row in rows:
                self.assertEqual(row["movement_id"], provenance.get(row["row_id"], ""),
                                 (row["row_id"], row["description"]))
            self.assertEqual({row["movement_id"] for row in rows if row["movement_id"]},
                             {str(movement.pk) for movement in self.movements(bank)})
            waiting_rows = [row for row in rows
                            if row["import_id"] == str(waiting.pk)]
            self.assertEqual(len(waiting_rows), 2)
            for row in waiting_rows:
                for column in ("movement_id", "claim_id", "claim_event_key",
                               "claim_revision", "claim_posting_record_id"):
                    self.assertEqual(row[column], "", (row["row_id"], column))
                self.assertIn(row["amount_cents"], ("-2500", "2500"))
            # No claim was invented for a movement that has none yet.
            self.assertEqual(list(csv.DictReader(io.StringIO(
                archive_file.read("register_movement_claims.csv")
                .decode("utf-8")))), [])

            # The identical bytes are kept twice, as the two uploads they were.
            uploads = sorted(name for name in names
                             if name.startswith("source-evidence/")
                             and name.endswith("rehearsal-april-checking.csv"))
            self.assertEqual(len(uploads), 2, names)
            for name in uploads:
                self.assertEqual(archive_file.read(name), BANK_APRIL.encode())

            # The journal is the opening checkpoint alone: the replayed amounts
            # are the same bytes, never a second posting.
            lines = list(csv.DictReader(io.StringIO(
                archive_file.read("journal_lines.csv").decode("utf-8"))))
            self.assertEqual(len(lines), openings[2])
            self.assertEqual(sum(int(row["amount_cents"]) for row in lines
                                 if row["direction"] == "debit"),
                             sum(int(row["amount_cents"]) for row in lines
                                 if row["direction"] == "credit"))

        # Exporting read the books only, and each event still posted once.
        self.assertEqual(self.counts(), openings)
        event_keys = list(PostingRecord.objects.values_list("event_key", flat=True))
        self.assertEqual(len(event_keys), len(set(event_keys)))
