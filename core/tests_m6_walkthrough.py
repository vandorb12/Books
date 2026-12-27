"""M6-006: the integrated four-profile walkthrough through authenticated routes.

One repeatable synthetic walkthrough of the actual authenticated app routes,
using the ticket's shared acceptance example (M6_006_TICKET.md §Shared
acceptance example): four separate registers, a verified March 31 starting
point, and a synthetic April statement per account.

| Register                  | Beginning | April movements                              | Expected close |
| ------------------------- | --------: | -------------------------------------------- | -------------: |
| Business checking         |   $1,000  | +$250 reviewed receipt; −$300 card settlement|         $950   |
| Business card amount owed |     $200  | +$300 purchase; −$300 settlement; −$50 refund|         $150   |
| Personal checking         |     $500  | −$20 and −$20 distinct equal-looking purchases|        $460   |
| Personal card amount owed |     $100  | +$100 charge, allocated $60 business / $40 personal |   $200   |

This module drives every stage through the owner's real pages — staging and
import confirmation, register review and confirmation, match, classification,
reconciliation, coverage, backfill, expense review/refund/correction — with
signed preview tokens, and asserts the ticket's closing balances, sole journal
effects, correction ancestry, blockers and coverage at each step. The scenario
runs as one ordered walkthrough test; refusal and security cases are their own
tests on the same fixture shape.

Slice 1 laid the verified March 31 openings through the guided cutover pages,
staged and confirmed the four April statements plus the exact reimport and the
two small overlapping files through the import and register routes, and proved
the register facts.

Slice 2 built the existing events through the owner's pages — a booked
workweek and submitted invoice, the $250 deposit recorded, confirmed, applied
and ledger-reviewed through the M3/M4 routes, the $300 manual card purchase
captured and reviewed and the $50 vendor refund recorded through the M5
expense routes — then resolved all four business statement rows through the
match page: the deposit matches the applied payment, the purchase and refund
match their recorded expense events, and the two settlement rows pair as one
transfer. Sole journal effect per event, rule-3 transfer direction, the
ticket's business closes and the debit-credit balance were asserted.

Slice 3 classified the $100 personal-card charge as mixed $60/$40 through the
classification page (Owner Contribution side per rule 4), classified the two
personal purchases as personal no-post decisions, proved the held ambiguous
copy blocks reconciliation as an unregistered ambiguous source until the owner
confirms it as a duplicate of the 11 April purchase, reconciled all four
registers' April periods through the reconcile pages at the ticket's closes
($950 / $150 owed / $460 / $200 owed), and read the coverage page to show
reviewed April beside the retained pre-anchor gap.

Slice 4 (current) finishes the scenario and its refusal cases: the $200 March
receipt is recorded through the payment pages and backfilled through the
guided batch (posted once at its original date, bridge keeping the verified
$1,000 checkpoint standing); a late correction reclassifies the mixed charge
to $70/$30 through the correction page as a linked reversal-and-replacement
pair, marks the personal-card reconciliation Needs Recheck with its prior
review retained and visible in the review history, and is reconfirmed through
the same reconcile page bound to that checkpoint; the P&L moves from $310 to
$320 net expenses with April receipts $250 and all revenue $450. Separate
security tests prove protected originals require the signed-in owner,
consequential POSTs are CSRF-gated, forged and stale confirmation tokens are
refused with nothing written, and a wrong statement close is a preview
blocker whose confirmation is refused.
"""

from __future__ import annotations

import os
import re
import uuid
from datetime import date, datetime, timezone
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Q, Sum
from django.test import TestCase
from django.urls import reverse

from core import ledger, ledger_cutover, statement_register
from core.expenses import new_capture_token
from core.finalize import finalize_invoice, mark_submitted
from core.invoices import add_allocation, create_draft
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CLIENT_PAYMENT_RECEIVED,
    CURRENCY_USD,
    Business,
    Client,
    ClientPayment,
    EffectiveRate,
    Engagement,
    ExpenseCapture,
    ExpenseRefund,
    FinancialAccount,
    HistoricalBackfillBatch,
    HistoricalBatchItem,
    JOURNAL_DIRECTION_CREDIT,
    JOURNAL_DIRECTION_DEBIT,
    JournalEntry,
    JournalLine,
    LEDGER_CATEGORY_LIABILITY,
    LedgerAccount,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PaymentApplication,
    PeriodImpact,
    PostingRecord,
    RECONCILIATION_LOCKED,
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    ReceiptComponentReview,
    Service,
    StatementImport,
    StatementMovement,
    StatementMovementResolution,
    StatementMovementSource,
    StatementReconciliation,
    StatementReconciliationEvidence,
    StatementReconciliationReview,
    WorkWeek,
    WORK_WEEK_CONFIRMED,
)
from core.receivables import PAYMENT_STATUS_PARTIAL, invoice_projection

ANCHOR = date(2026, 3, 31)

# The ticket's four registers, with their verified March 31 closings in cents.
OPENINGS = [
    ("bank", "Business checking", ACCOUNT_TYPE_CHECKING, OWNERSHIP_BUSINESS, 100000),
    ("card", "Business card", ACCOUNT_TYPE_CREDIT_CARD, OWNERSHIP_BUSINESS, 20000),
    ("personal_bank", "Personal checking", ACCOUNT_TYPE_CHECKING, OWNERSHIP_PERSONAL, 50000),
    ("personal_card", "Personal card", ACCOUNT_TYPE_CREDIT_CARD, OWNERSHIP_PERSONAL, 10000),
]

CSV_HEADER = "date,description,amount\n"
BANK_APRIL = CSV_HEADER + (
    "2026-04-05,Client deposit - ACME,250.00\n"
    "2026-04-20,Payment to business card,-300.00\n")
CARD_APRIL = CSV_HEADER + (
    "2026-04-08,Office equipment purchase,300.00\n"
    "2026-04-20,Payment from checking,-300.00\n"
    "2026-04-25,Vendor refund for equipment,-50.00\n")
PERSONAL_BANK_APRIL = CSV_HEADER + (
    "2026-04-11,Hardware store,-20.00\n"
    "2026-04-14,Hardware store,-20.00\n")
PERSONAL_CARD_APRIL = CSV_HEADER + (
    "2026-04-18,Mixed supplier charge,100.00\n")
# The exact reimport of the first checking file, and the two small overlapping
# files: one business row the owner explicitly links as a duplicate, and one
# ambiguous copy of a personal purchase held until the owner decides.
BANK_REIMPORT = BANK_APRIL
BANK_OVERLAP = CSV_HEADER + "2026-04-20,Payment to business card,-300.00\n"
PERSONAL_COPY = CSV_HEADER + "2026-04-11,Hardware store,-20.00\n"

# One synthetic protected statement PDF per account (the reconciliation
# evidence), and the April period every register is reconciled over.
APRIL_PDF = b"%PDF-1.7 synthetic M6-006 April statement\n%%EOF\n"
PERIOD_START = date(2026, 4, 1)
PERIOD_END = date(2026, 4, 30)

# Expected April movement totals per register, from the ticket's table.
APRIL_TOTALS = {"bank": -5000, "card": -5000, "personal_bank": -4000,
                "personal_card": 10000}

IMPORT_FORM = {
    "profile": "", "date_column": "date", "description_column": "description",
    "date_format": "%Y-%m-%d", "delimiter": "comma", "amount_mode": "signed",
    "amount_column": "amount", "debit_column": "", "credit_column": "",
    "polarity": "positive_is_increase", "external_id_column": "",
    "currency_column": "",
}


def _data_files() -> set:
    """Every file currently under the isolated document/data directory."""
    found = set()
    for _root, _dirs, names in os.walk(str(settings.DATA_DIR)):
        for name in names:
            found.add(os.path.join(_root, name))
    return found


class WalkthroughTestBase(TestCase):
    """The signed-in owner, the four registers, and the route-level helpers.

    Every write below travels the same authenticated form flow the owner uses:
    a read-only preview submit that issues a signed token, then an explicit
    confirm carrying it. Service-level reads are used only to pick up decision
    ids and candidate identities for the owner's explicit overlap choices.
    """

    def setUp(self):
        self.owner = User.objects.create_user("walkthrough-owner",
                                              password="synthetic-pw-12345")
        self.client.force_login(self.owner)
        ledger.ensure_chart()
        for attr, name, kind, ownership, _balance in OPENINGS:
            setattr(self, attr, FinancialAccount.objects.create(
                name=name, account_type=kind, ownership=ownership,
                currency=CURRENCY_USD, is_active=True))
        self.category = LedgerAccount.objects.get(code="5000")
        self._files_before = _data_files()

    def tearDown(self):
        # Remove only the protected documents this walkthrough stored.
        for path in _data_files() - self._files_before:
            if os.path.isfile(path) and not path.endswith(".sqlite3"):
                os.remove(path)

    # --- helpers: the owner's own pages --------------------------------------

    def _dollars(self, cents):
        return f"{cents // 100}.{cents % 100:02d}"

    def open_checkpoint(self, account, cents, ref):
        """Record one verified opening through the guided cutover pages."""
        data = {"account": account.pk, "closing_date": ANCHOR.isoformat(),
                "closing_balance": self._dollars(cents), "source_ref": ref}
        response = self.client.post(reverse("opening_checkpoint"), data)
        self.assertEqual(response.status_code, 200)
        found = re.search(r'name="preview_signature" value="([^"]+)"',
                          response.content.decode())
        self.assertIsNotNone(found, "the opening preview must carry its identity")
        response = self.client.post(
            reverse("opening_checkpoint_confirm"),
            dict(data, preview_signature=found.group(1)), follow=True)
        self.assertEqual(response.status_code, 200)

    def stage_import(self, account, filename, content):
        """Stage one CSV through the import page and confirm it explicitly."""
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

    def register_import(self, statement_import, decisions=None):
        """Confirm one staged import through the register review page.

        ``decisions`` maps a decision id to the owner's explicit resolution
        (``{"action": "link_duplicate", "movement": <id>}`` or
        ``{"action": "new_movement"}``); rows the owner leaves out stay exactly
        as the preview proposed them — registered when proposed-safe, held
        otherwise.
        """
        response = self.client.get(
            reverse("statement_register_review", args=[statement_import.pk]))
        self.assertEqual(response.status_code, 200)
        data = {"action": "confirm",
                "preview_token": response.context["preview_token"]}
        for decision_id, choice in (decisions or {}).items():
            data[f"action_{decision_id}"] = choice["action"]
            if choice.get("movement") is not None:
                data[f"movement_{decision_id}"] = str(choice["movement"])
            data[f"reason_{decision_id}"] = ("Synthetic walkthrough: the owner "
                                             "read both statement rows.")
        response = self.client.post(
            reverse("statement_register_review", args=[statement_import.pk]),
            data, follow=True)
        self.assertEqual(response.status_code, 200)
        return response

    def decisions_for(self, statement_import):
        """The same read-only proposals the review page shows the owner."""
        return statement_register.preview_register_import(
            statement_import.pk).decisions

    # --- helpers: the owner's match, expense and receipt pages ----------------

    def _signed(self, response, field):
        found = re.search(rf'name="{field}" value="([^"]+)"',
                          response.content.decode())
        self.assertIsNotNone(
            found, f"a confirmable preview must carry its signed {field}")
        return found.group(1)

    def match_existing(self, movement, kind, source_id, reason):
        """Preview and confirm an existing-event match through the match page."""
        url = reverse("statement_match", args=[movement.pk])
        response = self.client.post(url, {
            "action": "preview_existing", "candidate_kind": kind,
            "candidate_source": str(source_id)})
        self.assertEqual(response.status_code, 200)
        return self.client.post(url, {
            "action": "confirm_existing",
            "token": self._signed(response, "token"), "reason": reason})

    def pair_transfer(self, movement, other, settlement, reason):
        """Preview and confirm one paired transfer through the match page."""
        url = reverse("statement_match", args=[movement.pk])
        response = self.client.post(url, {
            "action": "preview_transfer", "pair_with": str(other.pk),
            "settlement_date": settlement.isoformat()})
        self.assertEqual(response.status_code, 200)
        return self.client.post(url, {
            "action": "confirm_transfer",
            "token": self._signed(response, "token"), "reason": reason})

    def capture_expense(self, on, dollars, vendor, purpose):
        """Record one manual expense through the capture page."""
        response = self.client.post(reverse("expense_capture_create"), {
            "capture_token": new_capture_token(),
            "capture_date": on.isoformat(), "vendor": vendor,
            "description": "", "amount": dollars, "business_purpose": purpose,
            "category": "", "payment_source": "", "funding_account": ""})
        self.assertEqual(response.status_code, 302)
        return ExpenseCapture.objects.order_by("-id").first()

    def review_capture(self, capture, account, *, classification="business",
                       business="0.00", personal="0.00"):
        """Preview and confirm one expense review through the review page."""
        url = reverse("expense_review", args=[capture.pk])
        facts = {"action": "preview", "classification": classification,
                 "funding_account": str(account.pk),
                 "expense_ledger": str(self.category.pk),
                 "business_amount": business}
        if classification == "mixed":
            facts["personal_amount"] = personal
        response = self.client.post(url, facts)
        self.assertEqual(response.status_code, 200)
        digest = self._signed(response, "preview_digest")
        return self.client.post(
            url, dict(facts, action="confirm", preview_digest=digest),
            follow=True)

    def refund_capture(self, capture, account, on, dollars, reason):
        """Preview and confirm one vendor refund through the refund page."""
        url = reverse("expense_refund", args=[capture.pk])
        facts = {"action": "preview", "destination_account": str(account.pk),
                 "received_on": on.isoformat(), "refund_amount": dollars,
                 "reason": reason}
        response = self.client.post(url, facts)
        self.assertEqual(response.status_code, 200)
        digest = self._signed(response, "preview_digest")
        request_id = self._signed(response, "request_id")
        return self.client.post(
            url, dict(facts, action="confirm", preview_digest=digest,
                      request_id=request_id), follow=True)

    def classify_movement(self, movement, classification, *, business="",
                          personal="", ledger="", purpose=""):
        """Preview and confirm one register-row classification by page."""
        url = reverse("statement_classify", args=[movement.pk])
        facts = {"action": "preview", "classification": classification,
                 "business_amount": business, "personal_amount": personal,
                 "expense_ledger": str(ledger) if ledger else "",
                 "capture_date": movement.statement_date.isoformat(),
                 "vendor": "Synthetic walkthrough supplier",
                 "description": "", "business_purpose": purpose}
        response = self.client.post(url, facts)
        self.assertEqual(response.status_code, 200)
        return self.client.post(url, {
            "action": "confirm", "token": self._signed(response, "token"),
            "reason": "Synthetic walkthrough: I classified this register "
                      "row against the statement."}, follow=True)

    def upload_statement_pdf(self, account, pdf_name):
        """Upload one protected statement PDF through the reconcile page."""
        url = reverse("account_reconcile", args=[account.pk])
        response = self.client.post(url, {
            "action": "upload", "request_id": str(uuid.uuid4()),
            "file": SimpleUploadedFile(pdf_name, APRIL_PDF,
                                       content_type="application/pdf")})
        self.assertRedirects(response, url)
        return StatementReconciliationEvidence.objects.filter(
            account=account).order_by("-id").first()

    def reconcile_preview(self, account, close_cents, evidence, recheck_of=None):
        """The read-only preview submit for one account's April period."""
        data = {"action": "preview", "period_start": PERIOD_START.isoformat(),
                "period_end": PERIOD_END.isoformat(),
                "statement_balance": self._dollars(close_cents),
                "evidence": evidence.pk, "full_statement_coverage": "on"}
        if recheck_of is not None:
            data["recheck_of"] = str(recheck_of)
        response = self.client.post(
            reverse("account_reconcile", args=[account.pk]), data)
        self.assertEqual(response.status_code, 200)
        return response

    def reconcile_confirm(self, account, preview_response, reason):
        """Confirm the previewed period with the owner's typed reason."""
        response = self.client.post(
            reverse("account_reconcile", args=[account.pk]), {
                "action": "confirm", "token": preview_response.context["token"],
                "reason": reason}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(any("refused" in str(message).lower()
                             for message in response.context["messages"]))
        return response

    def build_applied_receipt(self):
        """A booked March workweek, a submitted invoice and the $250 April
        deposit recorded, confirmed, applied and ledger-reviewed by page."""
        Business.objects.get_or_create(name="Walkthrough Synthetic Co")
        self.customer = Client.objects.create(name="ACME Synthetic Corp")
        engagement = Engagement.objects.create(
            client=self.customer,
            service=Service.objects.create(name="IT support"),
            description="Synthetic retainer",
            expected_weekly_hours=Decimal("40"))
        EffectiveRate.objects.create(engagement=engagement,
                                     effective_from=date(2026, 1, 1),
                                     hourly_cents=10000)
        week = WorkWeek.objects.create(
            engagement=engagement, service_start_date=date(2026, 3, 2),
            service_end_date=date(2026, 3, 6), baseline_hours=Decimal("40"),
            status=WORK_WEEK_CONFIRMED,
            confirmed_at=datetime(2026, 3, 7, 12, 0, tzinfo=timezone.utc))
        draft = create_draft(self.customer)
        add_allocation(draft, week)
        self.invoice = finalize_invoice(draft, date(2026, 3, 21))
        mark_submitted(self.invoice, "BILL-WALKTHROUGH")

        response = self.client.post(reverse("payment_record"), {
            "client": self.customer.pk, "amount": "250.00",
            "notice_date": "2026-04-05", "reference": "walkthrough-deposit"})
        self.assertEqual(response.status_code, 302)
        self.payment = ClientPayment.objects.order_by("-id").first()

        response = self.client.post(
            reverse("payment_confirm", args=[self.payment.pk]),
            {"received_on": "2026-04-05",
             "destination_account": str(self.bank.pk)})
        self.assertEqual(response.status_code, 302)
        self.payment.refresh_from_db()
        self.assertEqual(self.payment.status, CLIENT_PAYMENT_RECEIVED)

        response = self.client.post(
            reverse("payment_apply", args=[self.payment.pk]),
            {"effective_date": "2026-04-05",
             f"apply_{self.invoice.pk}": "250.00"})
        self.assertEqual(response.status_code, 302)

        data = {"service": "250.00", "reimbursement": "0", "credit": "0",
                "advance": "0",
                "reason": "Synthetic walkthrough: the April deposit for "
                          "billed work."}
        response = self.client.post(
            reverse("receipt_review", args=[self.payment.pk]), data)
        self.assertEqual(response.status_code, 200)
        response = self.client.post(
            reverse("receipt_review_confirm", args=[self.payment.pk]),
            dict(data, preview_signature=self._signed(response,
                                                      "preview_signature")),
            follow=True)
        self.assertEqual(response.status_code, 200)

    # --- helpers: assertions --------------------------------------------------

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

    def after_postings(self, before, events=1):
        """Counts after exactly ``events`` new balanced two-line postings."""
        return (before[0] + events, before[1] + events, before[2] + 2 * events)

    def ledger_net(self, account):
        """Signed business-ledger balance of the account's own chart link:
        debit minus credit for an asset, credit minus debit (amount owed) for
        a card liability. Personal accounts have no link at all."""
        link = LedgerAccount.objects.filter(code=f"FA-{account.pk}").first()
        if link is None:
            return None
        totals = JournalLine.objects.filter(account=link).aggregate(
            debit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_DEBIT)),
            credit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))
        net = (totals["debit"] or 0) - (totals["credit"] or 0)
        return -net if link.category == LEDGER_CATEGORY_LIABILITY else net

    def assert_no_ledger_activity(self):
        self.assertEqual(JournalEntry.objects.count(), self.ledger_entries)
        self.assertEqual(PostingRecord.objects.count(), self.ledger_postings)
        self.assertEqual(JournalLine.objects.count(), self.ledger_lines)

    # --- slice 1 fixture steps --------------------------------------------------

    def open_all_checkpoints(self):
        """The verified March 31 starting point, one guided page per account."""
        for attr, _name, _kind, _ownership, balance in OPENINGS:
            account = getattr(self, attr)
            self.open_checkpoint(account, balance, f"synthetic-march-{attr}")
            state = ledger_cutover.current_checkpoint_state(account)
            self.assertEqual((state["closing_date"],
                              state["closing_balance_cents"]),
                             (ANCHOR, balance))
        # Only the two business registers touch the business ledger.
        self.ledger_entries = JournalEntry.objects.count()
        self.ledger_postings = PostingRecord.objects.count()
        self.ledger_lines = JournalLine.objects.count()
        self.assertEqual(self.ledger_entries, 2)
        self.assertEqual(self.ledger_lines, 4)

    def stage_all_statements(self):
        """The four April statements, the exact reimport, and the two overlaps."""
        self.imports = {
            "bank": self.stage_import(self.bank, "april-checking.csv", BANK_APRIL),
            "card": self.stage_import(self.card, "april-card.csv", CARD_APRIL),
            "personal_bank": self.stage_import(self.personal_bank,
                                               "april-personal-checking.csv",
                                               PERSONAL_BANK_APRIL),
            "personal_card": self.stage_import(self.personal_card,
                                               "april-personal-card.csv",
                                               PERSONAL_CARD_APRIL),
            "bank_reimport": self.stage_import(self.bank, "april-checking.csv",
                                               BANK_REIMPORT),
            "bank_overlap": self.stage_import(self.bank, "april-extra.csv",
                                              BANK_OVERLAP),
            "personal_copy": self.stage_import(self.personal_bank,
                                               "april-extra.csv", PERSONAL_COPY),
        }
        self.assertEqual(StatementImport.objects.count(), 7)

    def register_all_statements(self):
        """Register every April statement; resolve the two overlap files."""
        for key in ("bank", "card", "personal_bank", "personal_card"):
            self.register_import(self.imports[key])

        # The exact reimport: every row is a byte replay, so confirming it
        # adds provenance to the movements this account already holds.
        reimport = self.imports["bank_reimport"]
        dispositions = [d.disposition for d in self.decisions_for(reimport)]
        self.assertEqual(dispositions, ["byte_replay", "byte_replay"])
        self.register_import(reimport)

        # The small business overlap: the owner explicitly names the existing
        # settlement movement as the duplicate.
        overlap = self.imports["bank_overlap"]
        decision = self.decisions_for(overlap)[0]
        self.assertEqual(decision.disposition, "overlap_review")
        self.assertEqual(len(decision.candidate_movement_ids), 1)
        self.register_import(overlap, {
            decision.decision_id: {"action": "link_duplicate",
                                   "movement": decision.candidate_movement_ids[0]}})

        # The ambiguous personal copy: held. The walkthrough owner has not yet
        # said which earlier purchase (if either) it duplicates, so nothing
        # registers for it and it stays visible as an unregistered staged row.
        copy = self.imports["personal_copy"]
        decision = self.decisions_for(copy)[0]
        self.assertEqual(decision.disposition, "overlap_review")
        self.register_import(copy)


class WalkthroughScenarioTest(WalkthroughTestBase):
    """The ordered walkthrough, extended one accepted stage per checkpoint."""

    def test_the_walkthrough_runs_in_order(self):
        self.open_all_checkpoints()
        self.stage_all_statements()
        self.register_all_statements()

        # One movement per April statement row, and nothing from the reimport,
        # the linked duplicate, or the held copy.
        counts = {key: len(self.movements(getattr(self, key)))
                  for key in ("bank", "card", "personal_bank", "personal_card")}
        self.assertEqual(counts, {"bank": 2, "card": 3, "personal_bank": 2,
                                  "personal_card": 1})

        # April movement totals match the ticket's expected closes exactly.
        for key, expected in APRIL_TOTALS.items():
            total = sum(m.amount_cents for m in self.movements(getattr(self, key)))
            self.assertEqual(total, expected, key)

        # The reimport added provenance, not a movement: the bank movements
        # carry two source links each, from both statement files. (The 04-20
        # settlement carries a third, from the linked duplicate below.)
        settlement = next(m for m in self.movements(self.bank)
                          if m.statement_date == date(2026, 4, 20))
        for movement in self.movements(self.bank):
            sources = StatementMovementSource.objects.filter(movement=movement)
            expected = 3 if movement == settlement else 2
            self.assertEqual(sources.count(), expected)
            self.assertEqual(
                {s.source_row.statement_import_id for s in sources},
                {self.imports["bank"].pk, self.imports["bank_reimport"].pk,
                 self.imports["bank_overlap"].pk} if movement == settlement else
                {self.imports["bank"].pk, self.imports["bank_reimport"].pk})

        # The linked duplicate resolved into provenance on the existing
        # settlement movement — never a second movement.
        self.assertEqual(StatementMovementSource.objects.filter(
            movement=settlement).count(), 3)
        self.assertEqual(StatementMovement.objects.filter(
            account=self.bank).count(), 2)

        # The held copy registered nothing and stays visible on the account
        # register page as an unregistered staged row.
        self.assertEqual(StatementMovement.objects.filter(
            account=self.personal_bank).count(), 2)
        response = self.client.get(reverse("account_register",
                                           args=[self.personal_bank.pk]))
        self.assertEqual(response.status_code, 200)
        body = response.content.decode()
        self.assertIn("april-extra.csv", body)
        self.assertIn("unregistered", body.lower())

        # The card register records changes in the amount owed, in the card's
        # own direction: purchase up, settlement and refund down.
        card_rows = {m.statement_date: m.amount_cents
                     for m in self.movements(self.card)}
        self.assertEqual(card_rows, {date(2026, 4, 8): 30000,
                                     date(2026, 4, 20): -30000,
                                     date(2026, 4, 25): -5000})

        # Registering rows never posts: only the two business openings stand.
        self.assert_no_ledger_activity()

        # --- existing events, applied and reviewed through the owner's pages --
        before_events = self.counts()
        self.build_applied_receipt()
        # Recording and applying the payment posts nothing (cash basis); the
        # reviewed receipt is the deposit's sole ledger effect.
        self.assertEqual(self.counts(), self.after_postings(before_events))
        projection = invoice_projection(self.invoice, date(2026, 4, 30))
        self.assertEqual(projection["payment_status"], PAYMENT_STATUS_PARTIAL)
        self.assertEqual(projection["balance_cents"], 375000)
        self.assertEqual(PaymentApplication.objects.filter(
            payment=self.payment, amount_cents=25000).count(), 1)

        # The April statement deposit matches that applied payment: the match
        # claims the row, it never reposts the money.
        deposit = self.movement_on(self.bank, date(2026, 4, 5))
        after_receipt = self.counts()
        response = self.match_existing(
            deposit, "client_payment", self.payment.pk,
            "Synthetic walkthrough: the statement deposit is the payment I "
            "applied to the submitted invoice.")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StatementMovementResolution.objects.get(
            movement=deposit).kind, MOVEMENT_RESOLUTION_EXISTING)
        self.assertEqual(self.counts(), after_receipt)

        # The $300 card purchase is a manual expense: captured and reviewed
        # through the expense pages before the statement row is matched to it.
        self.purchase_capture = self.capture_expense(
            date(2026, 4, 8), "300.00", "Synthetic Office Depot",
            "Customer equipment")
        response = self.review_capture(self.purchase_capture, self.card,
                                       business="300.00")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.counts(), self.after_postings(after_receipt))
        after_purchase = self.counts()

        purchase = self.movement_on(self.card, date(2026, 4, 8))
        response = self.match_existing(
            purchase, "expense_charge", self.purchase_capture.pk,
            "Synthetic walkthrough: the card statement row is the purchase I "
            "recorded and reviewed.")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StatementMovementResolution.objects.get(
            movement=purchase).kind, MOVEMENT_RESOLUTION_EXISTING)
        self.assertEqual(self.counts(), after_purchase)

        # The vendor's $50 credit is recorded through the guided refund page,
        # then the card statement row is matched to that refund event.
        response = self.refund_capture(
            self.purchase_capture, self.card, date(2026, 4, 25), "50.00",
            "Synthetic walkthrough: the vendor credited the returned "
            "equipment back onto the card.")
        self.assertEqual(response.status_code, 200)
        self.expense_refund = ExpenseRefund.objects.order_by("-id").first()
        self.assertEqual(self.counts(), self.after_postings(after_purchase))
        after_refund = self.counts()

        refund_row = self.movement_on(self.card, date(2026, 4, 25))
        response = self.match_existing(
            refund_row, "vendor_refund", self.expense_refund.pk,
            "Synthetic walkthrough: the card credit row is the vendor refund "
            "I recorded.")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StatementMovementResolution.objects.get(
            movement=refund_row).kind, MOVEMENT_RESOLUTION_EXISTING)
        self.assertEqual(self.counts(), after_refund)

        # The two settlement rows — money leaving checking and the card owing
        # less — are one paired transfer through the match page.
        bank_settlement = self.movement_on(self.bank, date(2026, 4, 20))
        card_settlement = self.movement_on(self.card, date(2026, 4, 20))
        response = self.pair_transfer(
            bank_settlement, card_settlement, date(2026, 4, 20),
            "Synthetic walkthrough: the checking withdrawal and the card "
            "receipt are one settlement.")
        self.assertEqual(response.status_code, 200)
        for row in (bank_settlement, card_settlement):
            self.assertEqual(StatementMovementResolution.objects.get(
                movement=row).kind, MOVEMENT_RESOLUTION_TRANSFER)
        self.assertEqual(self.counts(), self.after_postings(after_refund))

        # Sole journal effect per economic event: openings (2 posted), the
        # reviewed receipt, the reviewed purchase, the vendor refund and the
        # settlement — one entry and one posting record each, and the transfer
        # event resolves to exactly one posting.
        self.assertEqual(self.counts(), (6, 8, 12))
        lo, hi = sorted([bank_settlement.pk, card_settlement.pk])
        transfer_postings = PostingRecord.objects.filter(
            event_key=f"evt-transfer-{lo}-{hi}")
        self.assertEqual(transfer_postings.count(), 1)
        transfer_lines = sorted(
            (line.account.code, line.direction, line.amount_cents)
            for line in transfer_postings.first().entry.lines.all())
        self.assertEqual(transfer_lines, [
            (f"FA-{self.bank.pk}", JOURNAL_DIRECTION_CREDIT, 30000),
            (f"FA-{self.card.pk}", JOURNAL_DIRECTION_DEBIT, 30000)])

        # The settlement is an asset move only (rule 3): the revenue line in
        # the book is the reviewed receipt, and the only expense lines are the
        # purchase and its refund.
        self.assertEqual(JournalLine.objects.filter(
            account__code="4000", direction=JOURNAL_DIRECTION_CREDIT,
            amount_cents=25000).count(), 1)
        self.assertEqual(JournalLine.objects.filter(
            account__code="5000").aggregate(
                debit=Sum("amount_cents",
                          filter=Q(direction=JOURNAL_DIRECTION_DEBIT)),
                credit=Sum("amount_cents",
                           filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))["debit"],
            30000)
        self.assertEqual(JournalLine.objects.filter(
            account__code="5000", direction=JOURNAL_DIRECTION_CREDIT,
            amount_cents=5000).count(), 1)

        # The business registers now carry exactly the ticket's closes.
        self.assertEqual(self.ledger_net(self.bank), 95000)   # 1,000 + 250 - 300
        self.assertEqual(self.ledger_net(self.card), 15000)   # 200 + 300 - 300 - 50
        # Personal registers stay outside the business ledger entirely.
        self.assertIsNone(self.ledger_net(self.personal_bank))
        self.assertIsNone(self.ledger_net(self.personal_card))

        # Every debit in the book still equals every credit.
        totals = JournalLine.objects.aggregate(
            debit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_DEBIT)),
            credit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))
        self.assertEqual(totals["debit"], totals["credit"])

        # --- classifying the remaining register rows by page ------------------
        after_events = self.counts()

        # The $100 personal-card charge is mixed: $60 business, $40 personal.
        # The business part on personal funding posts expense plus Owner
        # Contribution (rule 4); the card itself stays out of the business book.
        charge = self.movement_on(self.personal_card, date(2026, 4, 18))
        response = self.classify_movement(
            charge, "mixed", business="60.00", personal="40.00",
            ledger=self.category.pk, purpose="Shared supplier work")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(StatementMovementResolution.objects.filter(
            movement=charge).exists())
        self.assertEqual(self.counts(), self.after_postings(after_events))
        self.assertEqual(JournalLine.objects.filter(
            account__code="3100", direction=JOURNAL_DIRECTION_CREDIT,
            amount_cents=6000).count(), 1)

        # The two personal purchases classify as personal: each records an
        # explicit no-post decision and adds no journal entry or line.
        before_personal = self.counts()
        for day in (date(2026, 4, 11), date(2026, 4, 14)):
            row = self.movement_on(self.personal_bank, day)
            response = self.classify_movement(row, "personal", personal="20.00")
            self.assertEqual(response.status_code, 200)
            self.assertTrue(StatementMovementResolution.objects.filter(
                movement=row).exists())
        after_personal = self.counts()
        self.assertEqual(after_personal[0], before_personal[0])
        self.assertEqual(after_personal[2], before_personal[2])

        # Business P&L before the late correction: $250 receipts less $310
        # net expenses ($300 purchase − $50 refund + $60 mixed business part).
        expense_debits = JournalLine.objects.filter(
            account__category="expense",
            direction=JOURNAL_DIRECTION_DEBIT).aggregate(
            total=Sum("amount_cents"))["total"]
        expense_credits = JournalLine.objects.filter(
            account__category="expense",
            direction=JOURNAL_DIRECTION_CREDIT).aggregate(
            total=Sum("amount_cents"))["total"]
        revenue_credits = JournalLine.objects.filter(
            account__category="income",
            direction=JOURNAL_DIRECTION_CREDIT).aggregate(
            total=Sum("amount_cents"))["total"]
        self.assertEqual((revenue_credits, expense_debits - expense_credits),
                         (25000, 31000))

        # --- the held copy blocks reconciliation until the owner decides ----
        REASON = ("Synthetic walkthrough: the April statement matches every "
                  "recorded movement.")
        self.evidence = {
            key: self.upload_statement_pdf(
                getattr(self, key), f"april-{key}.pdf")
            for key, _n, _k, _o, _b in OPENINGS}

        held_preview = self.reconcile_preview(self.personal_bank, 46000,
                                              self.evidence["personal_bank"])
        self.assertFalse(held_preview.context["preview"]["ready"])
        self.assertIn("unregistered_statement_rows",
                      [blocker["code"] for blocker in
                       held_preview.context["preview"]["blockers"]])

        # The owner now confirms the held copy as a duplicate of the 11 April
        # purchase. It adds a corroborating occurrence to that movement — it
        # never becomes a third purchase.
        copy = self.imports["personal_copy"]
        decision = self.decisions_for(copy)[0]
        self.assertEqual(decision.disposition, "overlap_review")
        self.register_import(copy, {
            decision.decision_id: {"action": "link_duplicate",
                                   "movement": decision.candidate_movement_ids[0]}})
        self.assertEqual(StatementMovement.objects.filter(
            account=self.personal_bank).count(), 2)

        # A wrong statement close is caught before it can be confirmed: the
        # preview reports the mismatch as a blocker, and a confirmation built
        # on that preview is refused with nothing written.
        mismatch = self.reconcile_preview(self.personal_bank, 45000,
                                          self.evidence["personal_bank"])
        self.assertFalse(mismatch.context["preview"]["ready"])
        self.assertIn("balance_mismatch",
                      [blocker["code"] for blocker in
                       mismatch.context["preview"]["blockers"]])
        response = self.client.post(
            reverse("account_reconcile", args=[self.personal_bank.pk]),
            {"action": "confirm", "token": mismatch.context["token"],
             "reason": REASON}, follow=True)
        self.assertTrue(any("Confirmation refused" in str(message)
                            for message in response.context["messages"]),
                        response.context["messages"])
        self.assertEqual(StatementReconciliation.objects.count(), 0)

        # --- reconciling every register's April by page ------------------------
        for key, close in (("bank", 95000), ("card", 15000),
                           ("personal_bank", 46000), ("personal_card", 20000)):
            account = getattr(self, key)
            response = self.reconcile_preview(account, close, self.evidence[key])
            self.assertTrue(response.context["preview"]["ready"],
                            response.context["preview"]["blockers"])
            self.reconcile_confirm(account, response, REASON)
        for key in ("bank", "card", "personal_bank", "personal_card"):
            row = StatementReconciliation.objects.get(
                account=getattr(self, key))
            self.assertEqual((row.period_start, row.period_end, row.status),
                             (PERIOD_START, PERIOD_END,
                              RECONCILIATION_RECONCILED))
        self.assertEqual(StatementReconciliationReview.objects.count(), 4)
        # Reconciling posts nothing: the ledger is exactly as the events left it.
        self.assertEqual(self.counts(), after_personal)

        # Private-data-safe rendering: the owner's pages name stable ids only.
        # No storage directory, stored file path or database location appears,
        # and the protected statement is reached through its evidence id.
        for url in (reverse("account_reconcile", args=[self.bank.pk]),
                    reverse("account_register", args=[self.card.pk]),
                    reverse("statement_import_detail",
                            args=[self.imports["bank"].pk])):
            body = self.client.get(url).content.decode()
            with self.subTest(url=url):
                self.assertNotIn(str(settings.DATA_DIR), body)
                self.assertNotIn(".sqlite3", body)
        self.assertIn(
            f"/reconcile/statement/{self.evidence['bank'].evidence_id}/",
            self.client.get(reverse("account_reconcile",
                                    args=[self.bank.pk])).content.decode())

        # The confirmed duplicate stayed an occurrence: the personal close used
        # exactly the two purchases, and the duplicate's evidence stays visible.
        personal_movements = self.movements(self.personal_bank)
        self.assertEqual(len(personal_movements), 2)
        self.assertEqual(sum(m.amount_cents for m in personal_movements), -4000)
        duplicated = next(m for m in personal_movements
                          if m.statement_date == date(2026, 4, 11))
        self.assertTrue(StatementMovementSource.objects.filter(
            movement=duplicated, kind="owner_duplicate").exists())
        body = self.client.get(reverse("account_register",
                                       args=[self.personal_bank.pk])
                               ).content.decode()
        # The duplicate's import and its decision receipt stay visible on the
        # register page beside the movement it corroborates.
        self.assertIn(f"/statements/{self.imports['personal_copy'].pk}/register/",
                      body)
        self.assertIn("Source rows", body)

        # --- coverage is its own fact: April reviewed is not full history ----
        response = self.client.get(
            reverse("account_coverage", args=[self.bank.pk]),
            {"range_start": date(2026, 1, 1).isoformat(),
             "range_end": PERIOD_END.isoformat()})
        self.assertEqual(response.status_code, 200)
        coverage = response.context["coverage"]
        self.assertTrue(any(
            gap["start"] <= date(2026, 3, 30).isoformat()
            and gap["end"] >= date(2026, 2, 1).isoformat()
            for gap in coverage["gaps"]), coverage["gaps"])
        self.assertTrue(any(
            entry["start"] == PERIOD_START.isoformat()
            and entry["end"] == PERIOD_END.isoformat()
            for entry in coverage["verified_ranges"]),
            coverage["verified_ranges"])

        # --- the $200 March receipt: recorded and backfilled through pages ---
        # Cash confirmed as received before the verified checkpoint sits in the
        # backfill queue; the guided batch posts it once at its original date
        # with an opening bridge that keeps the checkpoint standing.
        response = self.client.post(reverse("payment_record"), {
            "client": self.customer.pk, "amount": "200.00",
            "notice_date": "2026-03-15", "reference": "walkthrough-march-cash"})
        self.assertEqual(response.status_code, 302)
        self.march_payment = ClientPayment.objects.order_by("-id").first()
        response = self.client.post(
            reverse("payment_confirm", args=[self.march_payment.pk]),
            {"received_on": "2026-03-15",
             "destination_account": str(self.bank.pk)})
        self.assertEqual(response.status_code, 302)

        selection = {
            f"select-{self.march_payment.pk}": "on",
            f"service-{self.march_payment.pk}": "200.00",
            f"reimbursement-{self.march_payment.pk}": "0",
            f"credit-{self.march_payment.pk}": "0",
            f"advance-{self.march_payment.pk}": "0",
            "reason": "Synthetic walkthrough: cash confirmed before the "
                      "verified March statement."}
        response = self.client.post(
            reverse("historical_backfill", args=[self.bank.pk]), selection)
        self.assertEqual(response.status_code, 200)
        before_backfill = self.counts()
        response = self.client.post(
            reverse("historical_backfill_confirm", args=[self.bank.pk]),
            dict(selection, preview_signature=self._signed(
                response, "preview_signature")), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(any("refused" in str(message).lower()
                             for message in response.context["messages"]))

        batch = HistoricalBackfillBatch.objects.get()
        self.assertEqual((batch.account, batch.anchor_date,
                          batch.anchor_balance_cents),
                         (self.bank, ANCHOR, 100000))
        item = HistoricalBatchItem.objects.get(batch=batch)
        self.assertEqual((item.payment, item.economic_date),
                         (self.march_payment, date(2026, 3, 15)))
        self.assertIsNotNone(item.bridge_entry)
        self.assertEqual(ReceiptComponentReview.objects.filter(
            payment=self.march_payment, service_cents=20000).count(), 1)
        # The receipt posts once at its original date; the bridge keeps the
        # verified $1,000 March 31 close exactly where it was.
        self.assertEqual(self.counts(), self.after_postings(
            self.after_postings(before_backfill)))
        self.assertEqual(self.ledger_net(self.bank), 95000)
        bridge_lines = sorted(
            (line.account.code, line.direction, line.amount_cents)
            for line in JournalLine.objects.filter(
                entry=item.bridge_entry))
        self.assertEqual(bridge_lines, [
            ("3000", JOURNAL_DIRECTION_DEBIT, 20000),
            (f"FA-{self.bank.pk}", JOURNAL_DIRECTION_CREDIT, 20000)])
        # Reconciling was already done; the backfill did not disturb it.
        for key in ("bank", "card"):
            self.assertEqual(StatementReconciliation.objects.get(
                account=getattr(self, key)).status, RECONCILIATION_RECONCILED)

        # --- a late correction, guided through the correction page -----------
        # Reviewing the split as $70/$30 reverses and replaces the mixed
        # posting once, marks the personal-card reconciliation Needs Recheck
        # with the prior review retained, and records the period impact.
        self.mixed_capture = ExpenseCapture.objects.get(
            business_purpose="Shared supplier work")
        url = reverse("expense_correction", args=[self.mixed_capture.pk])
        facts = {"action": "preview", "classification": "mixed",
                 "funding_account": str(self.personal_card.pk),
                 "expense_ledger": str(self.category.pk),
                 "business_amount": "70.00", "personal_amount": "30.00",
                 "effective_date": "2026-05-02",
                 "reason": "Synthetic walkthrough: the supplier split was "
                           "60/40; the reviewed split is 70/30."}
        response = self.client.post(url, facts)
        self.assertEqual(response.status_code, 200)
        before_correction = self.counts()
        response = self.client.post(url, dict(
            facts, action="confirm",
            preview_digest=self._signed(response, "preview_digest"),
            request_id=self._signed(response, "request_id")), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(any("refused" in str(message).lower()
                             for message in response.context["messages"]))

        # The correction posts as a linked pair: a reversal entry mirroring the
        # original lines and a replacement entry with the reviewed split, each
        # with its own posting record under the same event key. The original
        # posting stands unchanged.
        original = self.mixed_capture.expense_review.posting_record
        reversal = PostingRecord.objects.get(
            event_key=original.event_key, revision=original.revision + 1)
        revision = PostingRecord.objects.get(
            event_key=original.event_key, revision=original.revision + 2)
        self.assertEqual(reversal.entry.reverses_id, original.entry_id)
        self.assertEqual(sorted(
            (line.account.code, line.direction, line.amount_cents)
            for line in reversal.entry.lines.all()),
            [("3100", JOURNAL_DIRECTION_DEBIT, 6000),
             ("5000", JOURNAL_DIRECTION_CREDIT, 6000)])
        self.assertEqual(sorted(
            (line.account.code, line.direction, line.amount_cents)
            for line in revision.entry.lines.all()),
            [("3100", JOURNAL_DIRECTION_CREDIT, 7000),
             ("5000", JOURNAL_DIRECTION_DEBIT, 7000)])
        self.assertEqual(self.counts(),
                         (before_correction[0] + 2, before_correction[1] + 2,
                          before_correction[2] + 4))

        impact = PeriodImpact.objects.get(event_key=original.event_key)
        self.assertEqual((impact.strategy, impact.date_from, impact.date_to),
                         ("reverse_and_replace", date(2026, 4, 18),
                          date(2026, 5, 2)))

        # The affected closed period flips to Needs Recheck with its prior
        # review retained; the other three reconciliations stand untouched.
        card_recon = StatementReconciliation.objects.get(
            account=self.personal_card)
        self.assertEqual(card_recon.status, RECONCILIATION_NEEDS_RECHECK)
        self.assertEqual(card_recon.prior_review["status"],
                         RECONCILIATION_RECONCILED)
        for key in ("bank", "card", "personal_bank"):
            self.assertEqual(StatementReconciliation.objects.get(
                account=getattr(self, key)).status, RECONCILIATION_RECONCILED)

        # The corrected split lands in the book: $70 business expense against
        # a $70 owner contribution, and the P&L moves from $310 to $320 net
        # expenses while April receipts stay $250 (the March backfill adds its
        # own $200 at its own date).
        self.assertEqual(JournalLine.objects.filter(
            account__code="3100").aggregate(
                credit=Sum("amount_cents",
                           filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))["credit"]
            - JournalLine.objects.filter(
                account__code="3100", direction=JOURNAL_DIRECTION_DEBIT).aggregate(
                debit=Sum("amount_cents"))["debit"], 7000)
        expense_net = JournalLine.objects.filter(
            account__category="expense").aggregate(
            debit=Sum("amount_cents",
                      filter=Q(direction=JOURNAL_DIRECTION_DEBIT)),
            credit=Sum("amount_cents",
                       filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))
        self.assertEqual(expense_net["debit"] - expense_net["credit"], 32000)
        april_revenue = JournalLine.objects.filter(
            account__category="income", direction=JOURNAL_DIRECTION_CREDIT,
            entry__economic_date__gte=PERIOD_START).aggregate(
            total=Sum("amount_cents"))["total"]
        all_revenue = JournalLine.objects.filter(
            account__category="income", direction=JOURNAL_DIRECTION_CREDIT).aggregate(
            total=Sum("amount_cents"))["total"]
        self.assertEqual((april_revenue, all_revenue), (25000, 45000))
        totals = JournalLine.objects.aggregate(
            debit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_DEBIT)),
            credit=Sum("amount_cents", filter=Q(direction=JOURNAL_DIRECTION_CREDIT)))
        self.assertEqual(totals["debit"], totals["credit"])

        # The Needs Recheck review history shows both reviews exactly as they
        # were: the retained April review and the fact that it now needs a look.
        history = self.client.get(reverse("account_reconcile_history",
                                          args=[self.personal_card.pk,
                                                card_recon.pk]))
        self.assertEqual(history.status_code, 200)
        self.assertIn(REASON, history.content.decode())

        # The owner reconfirms the same period through the same page, bound to
        # the Needs Recheck checkpoint: a new immutable review stands and the
        # close is proven again against the unchanged register.
        preview = self.reconcile_preview(self.personal_card, 20000,
                                         self.evidence["personal_card"],
                                         recheck_of=card_recon.pk)
        self.assertTrue(preview.context["preview"]["ready"],
                        preview.context["preview"]["blockers"])
        recheck = preview.context["preview"].get("recheck")
        self.assertIsNotNone(recheck, preview.context["preview"])
        # The recheck names the checkpoint's stored Needs Recheck status and
        # its period exactly. The period impact lists the journal accounts the
        # correction moved (expense and Owner Contribution); the card itself
        # is not journalized, so it names no FA- code for this register.
        self.assertEqual(recheck["prior_status"], "needs_recheck")
        self.assertEqual(recheck["period_start"], PERIOD_START.isoformat())
        self.assertEqual(recheck["period_end"], PERIOD_END.isoformat())
        self.assertEqual(recheck["impact_count"], 0)
        self.reconcile_confirm(self.personal_card, preview,
                               "Synthetic walkthrough: I rechecked April after "
                               "the corrected split; the register is unchanged.")
        card_recon.refresh_from_db()
        self.assertEqual(card_recon.status, RECONCILIATION_RECONCILED)
        self.assertEqual(StatementReconciliationReview.objects.filter(
            reconciliation=card_recon).count(), 2)
        # Reconfirming posts nothing: the book is exactly what the correction
        # left it.
        self.assertEqual(self.counts(),
                         self.after_postings(before_correction, events=2))


class WalkthroughSecurityTest(WalkthroughTestBase):
    """The refusal and security cases on the same walkthrough fixture shape.

    Protected bytes stay behind the signed-in owner, every consequential POST
    is CSRF-gated, and a confirmation is only ever as good as the exact
    preview it was issued for — forged, blank or stale confirmations are
    refused with nothing written.
    """

    def test_protected_originals_require_the_signed_in_owner(self):
        statement = self.stage_import(self.bank, "april-checking.csv",
                                      BANK_APRIL)
        evidence = self.upload_statement_pdf(self.bank, "april-checking.pdf")
        self.client.logout()
        for url in (reverse("statement_import_detail", args=[statement.pk]),
                    reverse("statement_import_download", args=[statement.pk]),
                    reverse("statement_reconciliation_evidence",
                            args=[self.bank.pk, evidence.evidence_id])):
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(response.status_code, 302)
                self.assertIn(reverse("login"), response.url)

    def test_consequential_posts_without_csrf_are_refused(self):
        client = self.client_class(enforce_csrf_checks=True)
        client.force_login(self.owner)
        response = client.post(reverse("opening_checkpoint_confirm"), {
            "account": self.bank.pk, "closing_date": ANCHOR.isoformat(),
            "closing_balance": "1000.00", "source_ref": "csrf-case"})
        self.assertEqual(response.status_code, 403)
        response = client.post(
            reverse("account_reconcile", args=[self.bank.pk]),
            {"action": "confirm", "token": "not-a-real-token",
             "reason": "Synthetic walkthrough: a post without CSRF."})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(StatementReconciliation.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)

    def test_a_forged_confirmation_token_is_refused_and_writes_nothing(self):
        response = self.client.post(
            reverse("account_reconcile", args=[self.bank.pk]),
            {"action": "confirm", "token": "forged-token",
             "reason": "Synthetic walkthrough: a token that was never issued."},
            follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(any("invalid or has expired" in str(message)
                            for message in response.context["messages"]),
                        response.context["messages"])
        self.assertEqual(StatementReconciliation.objects.count(), 0)
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)

    def test_a_formally_locked_period_blocks_the_guided_correction(self):
        # Build the minimal mixed-charge state on a personal card: verified
        # opening, the statement row classified mixed 60/40 (which posts the
        # business part through Owner Contribution), and an April period that
        # is formally locked.
        self.open_checkpoint(self.personal_card, 10000, "synthetic-march-card")
        statement = self.stage_import(self.personal_card,
                                      "april-personal-card.csv",
                                      PERSONAL_CARD_APRIL)
        self.register_import(statement)
        charge = self.movement_on(self.personal_card, date(2026, 4, 18))
        response = self.classify_movement(
            charge, "mixed", business="60.00", personal="40.00",
            ledger=self.category.pk, purpose="Locked split case")
        self.assertEqual(response.status_code, 200)
        capture = ExpenseCapture.objects.get(
            business_purpose="Locked split case")
        locked = StatementReconciliation.objects.create(
            account=self.personal_card, period_start=PERIOD_START,
            period_end=PERIOD_END, status=RECONCILIATION_LOCKED,
            reviewed_by=self.owner.username)

        # The guided correction over the mixed charge is refused while the
        # funding account's period is formally locked: the lock is named, and
        # nothing — no reversal, no replacement, no period impact — is written.
        url = reverse("expense_correction", args=[capture.pk])
        facts = {"action": "preview", "classification": "mixed",
                 "funding_account": str(self.personal_card.pk),
                 "expense_ledger": str(self.category.pk),
                 "business_amount": "70.00", "personal_amount": "30.00",
                 "effective_date": "2026-05-02",
                 "reason": "Synthetic walkthrough: correction against a "
                           "formally locked period."}
        before = (JournalEntry.objects.count(), PostingRecord.objects.count(),
                  JournalLine.objects.count(), PeriodImpact.objects.count())
        response = self.client.post(url, facts)
        self.assertEqual(response.status_code, 200)
        if "preview_digest" in response.content.decode():
            response = self.client.post(url, dict(
                facts, action="confirm",
                preview_digest=self._signed(response, "preview_digest"),
                request_id=self._signed(response, "request_id")), follow=True)
        self.assertEqual(response.status_code, 200)
        # The refusal is surfaced where the owner reads it: as the preview
        # error (the plan already refuses) or as the confirmation message.
        texts = [str(message) for message in response.context["messages"]]
        form = response.context.get("form")
        if form is not None:
            texts += [text for field_errors in form.errors.values()
                      for text in field_errors]
        self.assertTrue(any("formally locked" in text for text in texts), texts)
        self.assertEqual((JournalEntry.objects.count(),
                          PostingRecord.objects.count(),
                          JournalLine.objects.count(),
                          PeriodImpact.objects.count()), before)
        locked.refresh_from_db()
        self.assertEqual(locked.status, RECONCILIATION_LOCKED)

    def test_a_confirmation_is_refused_when_facts_changed_after_preview(self):
        # Resolve one register completely: the $100 personal-card charge
        # classified as personal is a full no-post resolution, and the period
        # previews ready at the $200 owed close.
        self.open_checkpoint(self.personal_card, 10000, "synthetic-march-card")
        statement = self.stage_import(self.personal_card,
                                      "april-personal-card.csv",
                                      PERSONAL_CARD_APRIL)
        self.register_import(statement)
        charge = self.movement_on(self.personal_card, date(2026, 4, 18))
        response = self.classify_movement(charge, "personal",
                                          personal="100.00")
        self.assertEqual(response.status_code, 200)
        evidence = self.upload_statement_pdf(self.personal_card,
                                             "april-personal-card.pdf")
        preview = self.reconcile_preview(self.personal_card, 20000, evidence)
        self.assertTrue(preview.context["preview"]["ready"],
                        preview.context["preview"]["blockers"])

        # After the preview, a new staged statement row changes the register's
        # facts. The old token no longer names the state it was issued against:
        # confirming with it is refused and nothing is reconciled.
        self.stage_import(self.personal_card, "april-extra.csv",
                          CSV_HEADER + "2026-04-21,New supplier charge,25.00\n")
        response = self.client.post(
            reverse("account_reconcile", args=[self.personal_card.pk]),
            {"action": "confirm", "token": preview.context["token"],
             "reason": "Synthetic walkthrough: a stale confirmation attempt."},
            follow=True)
        self.assertTrue(any("Confirmation refused" in str(message)
                            for message in response.context["messages"]),
                        response.context["messages"])
        self.assertEqual(StatementReconciliation.objects.count(), 0)
        self.assertEqual(StatementReconciliationReview.objects.count(), 0)
        # Only the no-post opening and the no-post classification decision
        # stand recorded; nothing business-posted was ever written here.
        self.assertEqual(PostingRecord.objects.count(), 2)
        self.assertEqual(PostingRecord.objects.filter(entry__isnull=True)
                         .count(), 2)
        self.assertEqual(JournalEntry.objects.count(), 0)
