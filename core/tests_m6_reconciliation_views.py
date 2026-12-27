"""M6-005 UI slice A: tests for the account statement-reconciliation screens.

Covers: the page requires a signed-in owner and lists only this account's stored
evidence metadata and reviewed periods, each with its stable id; the verified
checkpoint anchor is reported without assuming a balance; the upload POST
preserves one PDF for the account named in the address through the accepted
capture service and reconciles nothing, leaving no ledger, reconciliation,
review, import or movement row; the original download returns the preserved
bytes as an attachment through the accepted reader and one account can never
read another account's statement; the preview POST is read-only and shows the
exact arithmetic (opening + every signed movement = computed closing) against
the typed signed statement balance, including a positive opening reconciling to
a negative closing; reviewed coverage counts only when a named protected PDF is
selected, so an unticked preview reports the gap it actually sees; a confirm
submit is refused before anything is read or written; and the signed preview
token binds the actor, account, request id, typed facts and preview digest a
later confirmation will be checked against.

Synthetic accounts, statements and PDFs only, on the isolated test database and
the isolated ``DJANGO_DATA_DIR`` document storage inherited from the environment.
"""

from __future__ import annotations

import uuid
from datetime import date

from django.contrib.auth.models import User
from django.core import signing
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase

from core import ledger_cutover
from core.statement_reconciliation import (
    BLOCKER_COVERAGE_GAP,
    BLOCKER_MOVEMENT_UNRESOLVED,
)
from core.models import (
    RECONCILIATION_NEEDS_RECHECK,
    StatementReconciliation,
    StatementReconciliationEvidence,
)
from core.statement_reconciliation_views import ACTION_CONFIRM, PREVIEW_SIGNER_SALT
from core.statement_reconciliation_evidence import capture_statement_evidence
from .tests_m6_statement_match import MatchTestBase, _stage_row

ANCHOR = date(2026, 3, 31)
START = date(2026, 4, 1)
END = date(2026, 4, 30)
PDF_A = b"%PDF-1.7 synthetic M6-005 April statement\n%%EOF\n"
PDF_B = b"%PDF-1.7 synthetic M6-005 card statement\n%%EOF\n"


class ReconcilePageTestBase(MatchTestBase):
    """One verified opening checkpoint on 2026-03-31; April is the forward period."""

    def setUp(self):
        super().setUp()
        ledger_cutover.record_opening_position(
            account=self.bank, closing_balance_cents=100000, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-march-anchor"},
            reviewer="synthetic owner")
        self.user = User.objects.create_user("synthetic-owner",
                                             password="synthetic-only")
        self.client.force_login(self.user)

    def page(self, account=None):
        return self.client.get(
            f"/accounts/financial/{(account or self.bank).pk}/reconcile/")

    def preview(self, *, close="1200.00", coverage=True, evidence=None, **extra):
        data = {"action": "preview", "period_start": START.isoformat(),
                "period_end": END.isoformat(), "statement_balance": close}
        if evidence is not None:
            data["evidence"] = evidence.pk
            if coverage:
                data["full_statement_coverage"] = "on"
        data.update(extra)
        return self.client.post(
            f"/accounts/financial/{self.bank.pk}/reconcile/", data)


class PageReadsOnlyTests(ReconcilePageTestBase):
    def test_the_page_requires_a_signed_in_owner(self):
        self.client.logout()
        response = self.page()
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_the_page_reports_the_verified_anchor_without_inventing_anything(self):
        before = (StatementReconciliationEvidence.objects.count(),
                  StatementReconciliation.objects.count(), self.ledger_counts())
        checkpoint = self.page().context["checkpoint"]
        self.assertTrue(checkpoint["verified"])
        self.assertEqual(checkpoint["closing_balance"], "1000.00")
        self.assertEqual(checkpoint["closing_date"], ANCHOR)
        self.assertEqual(checkpoint["next_start"], START)
        self.assertEqual(StatementReconciliationEvidence.objects.count(), before[0])
        self.assertEqual(StatementReconciliation.objects.count(), before[1])
        self.assertEqual(self.ledger_counts(), before[2])

    def test_an_account_without_an_opening_lineage_is_given_no_assumed_balance(self):
        self.assertIsNone(self.page(self.card).context["checkpoint"])

    def test_reviewed_periods_appear_with_their_stable_ids_and_only_their_own(self):
        period = StatementReconciliation.objects.create(
            account=self.bank, period_start=date(2026, 2, 1), period_end=ANCHOR,
            status=RECONCILIATION_NEEDS_RECHECK)
        StatementReconciliation.objects.create(
            account=self.card, period_start=START, period_end=END)
        rows = self.page().context["period_rows"]
        self.assertEqual([row["reconciliation_id"] for row in rows], [period.pk])
        self.assertEqual(rows[0]["status_label"], "Needs Recheck (prior review retained)")


class EvidenceTests(ReconcilePageTestBase):
    def upload(self, account=None, content=PDF_A, name="april.pdf"):
        return self.client.post(
            f"/accounts/financial/{(account or self.bank).pk}/reconcile/",
            {"action": "upload", "request_id": str(uuid.uuid4()),
             "file": SimpleUploadedFile(name, content,
                                        content_type="application/pdf")})

    def test_an_upload_preserves_one_pdf_and_reconciles_and_posts_nothing(self):
        before = (StatementReconciliation.objects.count(),
                  StatementReconciliationEvidence.objects.count(), self.ledger_counts())
        response = self.upload()
        self.assertRedirects(response, f"/accounts/financial/{self.bank.pk}/reconcile/")
        evidence = StatementReconciliationEvidence.objects.get()
        self.assertEqual(evidence.account_id, self.bank.pk)
        self.assertEqual(evidence.original_filename, "april.pdf")
        self.assertEqual(evidence.byte_length, len(PDF_A))
        self.assertEqual(evidence.actor, "synthetic-owner")
        self.assertEqual(StatementReconciliation.objects.count(), before[0])
        self.assertEqual(StatementReconciliationEvidence.objects.count(), before[1] + 1)
        self.assertEqual(self.ledger_counts(), before[2])

    def test_a_non_pdf_is_refused_and_nothing_is_stored(self):
        response = self.upload(content=b"date,description,amount\n2026-04-01,x,1.00\n")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 0)

    def test_one_account_can_never_list_or_open_another_accounts_statement(self):
        mine = capture_statement_evidence(self.bank.pk, PDF_A, "april.pdf",
                                          "synthetic-owner")
        theirs = capture_statement_evidence(self.card.pk, PDF_B, "card.pdf",
                                            "synthetic-owner")
        rows = self.page().context["evidence_rows"]
        self.assertEqual([row["evidence_id"] for row in rows], [str(mine.evidence_id)])
        foreign = self.client.get(
            f"/accounts/financial/{self.bank.pk}/reconcile/statement/"
            f"{theirs.evidence_id}/")
        self.assertEqual(foreign.status_code, 404)
        response = self.client.get(
            f"/accounts/financial/{self.bank.pk}/reconcile/statement/"
            f"{mine.evidence_id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), PDF_A)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("april.pdf", response["Content-Disposition"])


class PreviewTests(ReconcilePageTestBase):
    def setUp(self):
        super().setUp()
        self.evidence = capture_statement_evidence(
            self.bank.pk, PDF_A, "april.pdf", "synthetic-owner")

    def test_the_preview_shows_the_exact_equation_and_writes_nothing(self):
        first = self.movement(self.bank, 25000, on=START,
                              description="Client deposit")
        self.movement(self.bank, -5000, on=date(2026, 4, 10),
                      description="Supplier payment")
        before = (StatementReconciliation.objects.count(),
                  StatementReconciliationEvidence.objects.count(), self.ledger_counts())
        response = self.preview(evidence=self.evidence)
        equation = response.context["equation"]
        self.assertEqual((equation["opening"], equation["movements"],
                          equation["computed"], equation["statement"],
                          equation["variance"]),
                         ("1000.00", "+200.00", "1200.00", "1200.00", "+0.00"))
        preview = response.context["preview"]
        self.assertTrue(preview["arithmetic_match"])
        self.assertTrue(preview["coverage_complete"])
        # Neither movement carries an owner resolution yet, so the page reports
        # the blocker instead of quietly treating the balance as closable.
        self.assertIn(BLOCKER_MOVEMENT_UNRESOLVED,
                      [row["code"] for row in preview["blockers"]])
        self.assertFalse(preview["ready"])
        self.assertTrue(all(row["counted"] for row in preview["movements"]))
        self.assertEqual(
            {row["resolution_display"] for row in response.context["movements"]},
            {"Needs Review"})
        self.assertEqual(len(response.context["movements"]), 2)
        row = first.original_row
        self.assertIn(f"row {row.pk} of import {row.statement_import_id} (original)",
                      response.context["movements"][0]["source_lineage"])
        self.assertEqual(StatementReconciliation.objects.count(), before[0])
        self.assertEqual(StatementReconciliationEvidence.objects.count(), before[1])
        self.assertEqual(self.ledger_counts(), before[2])

    def test_a_mismatch_is_reported_and_the_typed_balance_is_never_adjusted(self):
        self.movement(self.bank, 25000, on=START)
        response = self.preview(close="1300.00", evidence=self.evidence)
        equation = response.context["equation"]
        self.assertEqual((equation["computed"], equation["variance"]),
                         ("1250.00", "-50.00"))
        self.assertFalse(response.context["preview"]["arithmetic_match"])
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    def test_a_positive_opening_reconciles_to_a_signed_negative_closing(self):
        self.movement(self.bank, -110000, on=START, description="Overdraft transfer out")
        equation = self.preview(close="-100.00",
                                evidence=self.evidence).context["equation"]
        self.assertEqual((equation["opening"], equation["movements"],
                          equation["computed"], equation["statement"]),
                         ("1000.00", "-1100.00", "-100.00", "-100.00"))

    def test_coverage_counts_only_against_the_named_pdf_the_owner_selected(self):
        unticked = self.preview(evidence=self.evidence, coverage=False)
        self.assertEqual(unticked.context["coverage_ranges"], [])
        self.assertFalse(unticked.context["preview"]["coverage_complete"])
        self.assertIn(BLOCKER_COVERAGE_GAP,
                      [row["code"] for row in unticked.context["preview"]["blockers"]])
        ticked = self.preview(evidence=self.evidence)
        ranges = ticked.context["coverage_ranges"]
        self.assertEqual(len(ranges), 1)
        self.assertEqual(ranges[0]["evidence"]["ref"], str(self.evidence.evidence_id))
        self.assertTrue(ranges[0]["counts_as_coverage"])
        self.assertTrue(ticked.context["preview"]["coverage_complete"])

    def test_a_staged_row_that_is_not_registered_stays_visible_and_uncounted(self):
        _stage_row(self.bank, 7700, date(2026, 4, 12), "Synthetic undecided row")
        response = self.preview(close="1000.00", evidence=self.evidence)
        rows = response.context["unregistered_rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["amount_display"], "+77.00")
        self.assertEqual(response.context["equation"]["movements"], "+0.00")

    def test_a_period_that_reaches_the_verified_anchor_is_refused_without_writing(self):
        response = self.preview(evidence=self.evidence, close="1000.00",
                                period_start=date(2026, 3, 20).isoformat())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["reconcile_form"].non_field_errors())
        self.assertNotIn("preview", response.context)
        self.assertEqual(StatementReconciliation.objects.count(), 0)


class ConfirmationValidationTests(ReconcilePageTestBase):
    def setUp(self):
        super().setUp()
        self.evidence = capture_statement_evidence(
            self.bank.pk, PDF_A, "april.pdf", "synthetic-owner")

    def test_a_confirm_submit_is_refused_before_anything_is_read_or_written(self):
        before = self.ledger_counts()
        token = self.preview(evidence=self.evidence).context["token"]
        response = self.client.post(
            f"/accounts/financial/{self.bank.pk}/reconcile/",
            {"action": ACTION_CONFIRM, "token": token}, follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("preview", response.context)
        self.assertTrue(any("Confirmation needs a reason" in str(message)
                            for message in response.context["messages"]))
        self.assertEqual(StatementReconciliation.objects.count(), 0)
        self.assertEqual(StatementReconciliationEvidence.objects.count(), 1)
        self.assertEqual(self.ledger_counts(), before)


class SignedPreviewTests(ReconcilePageTestBase):
    def setUp(self):
        super().setUp()
        self.evidence = capture_statement_evidence(
            self.bank.pk, PDF_A, "april.pdf", "synthetic-owner")

    def test_the_signed_preview_binds_the_facts_a_later_confirmation_will_check(self):
        self.movement(self.bank, 25000, on=START)
        response = self.preview(close="1250.00", evidence=self.evidence)
        payload = signing.loads(response.context["token"], salt=PREVIEW_SIGNER_SALT)
        self.assertEqual(payload["action"], ACTION_CONFIRM)
        self.assertEqual(payload["account_id"], self.bank.pk)
        self.assertEqual(payload["actor"], "synthetic-owner")
        self.assertEqual(payload["period_start"], START.isoformat())
        self.assertEqual(payload["period_end"], END.isoformat())
        self.assertEqual(payload["statement_balance_cents"], 125000)
        self.assertEqual(payload["evidence_ref"], str(self.evidence.evidence_id))
        self.assertEqual(payload["coverage_ranges"],
                         [{"start": START.isoformat(), "end": END.isoformat(),
                           "kind": "statement-pdf",
                           "ref": str(self.evidence.evidence_id),
                           "label": self.evidence.original_filename}])
        self.assertEqual(payload["preview_digest"],
                         response.context["preview"]["snapshot_digest"])
        self.assertIsNone(payload["historical_opening_cents"])
        self.assertIsNone(payload["recheck_of"])
        uuid.UUID(payload["request_uuid"])
        self.assertNotIn("storage_key", str(payload))
        self.assertNotIn("MEDIA", str(payload))
