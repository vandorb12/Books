"""M6-005 owner review-history slice: tests for the account reconciliation history page.

The history page lists every accepted ``StatementReconciliationReview`` of one
account's checkpoint, exactly as each saved it — reviewer and review time, revision,
the recorded statement bounds and arithmetic, the coverage and evidence identities,
the upstream checkpoint and prior-review facts, and any correction-impact facts a
recheck bound in — beside the protected statement file that review read. These tests
drive a *real* synthetic confirmation and a *real* recheck through the accepted
services, then read the history page back:

* both immutable snapshots stay visible after the recheck, each with its own
  reviewer, time and preview digest, and the recheck revision carries the recorded
  correction impacts while the first revision does not;
* each revision shows the confirmation reason it stored for itself, so two revisions
  of one checkpoint keep two distinct notes. A review accepted before the reason was
  stored with the review is shown as not recorded, and the page never borrows the
  checkpoint's current note, a retained prior-review note or a hash to fill that gap;
* the arithmetic shown is the arithmetic the review recorded: after the live register
  gains an in-period movement, the saved review still reads its original recorded
  total, proving the page never recalculates a stored review against current state;
* the page is account-scoped — a checkpoint of another account, or one that does not
  exist, is a 404, and each account reads only its own history;
* an anonymous visit redirects to login;
* a POST is refused (405) and writes nothing — no review, checkpoint or ledger row
  changes;
* the page never shows a private storage path or the storage key, links the protected
  statement file only through the account-scoped evidence download, and escapes stored
  text so it is never rendered as markup;
* a checkpoint with no accepted review shows no revision; and the reconciliation page
  links to each checkpoint's history.

Synthetic accounts, statements and PDFs only, on the isolated test database and the
isolated ``DJANGO_DATA_DIR`` document storage inherited from the environment. Nothing
here posts, corrects, rechecks or writes through the page.
"""

from __future__ import annotations

from datetime import date

from django.conf import settings
from django.contrib.auth.models import User
from django.urls import reverse

from core import statement_reconciliation_evidence as evidence_svc
from core.models import (
    RECONCILIATION_NEEDS_RECHECK,
    RECONCILIATION_RECONCILED,
    PeriodImpact,
    StatementReconciliation,
    StatementReconciliationReview,
)
from core.statement_reconciliation import preview_statement_reconciliation

from .tests_m6_reconciliation_confirmation import ConfirmTestBase, REASON, REVIEWER
from .tests_m6_statement_reconciliation import START, END


class HistoryPageTestBase(ConfirmTestBase):
    """One verified anchor and one protected PDF, a signed-in owner, and the real
    confirmation + recheck fixtures from the accepted confirmation slice."""

    def setUp(self):
        super().setUp()
        self.user = User.objects.create_user("synthetic-owner",
                                             password="synthetic-only")
        self.client.force_login(self.user)

    # --- the page ---------------------------------------------------------------
    def history(self, account, reconciliation):
        reconciliation_id = getattr(reconciliation, "pk", reconciliation)
        return self.client.get(
            f"/accounts/financial/{account.pk}/reconcile/{reconciliation_id}/history/")

    # --- a real confirmation, then a real recheck -------------------------------
    def move_to_needs_recheck(self, checkpoint, *, event_key="synthetic-correction",
                              revision=1):
        """Mimic a reviewed ledger correction: retain the prior review, move the
        checkpoint to Needs Recheck, record one overlapping ``PeriodImpact``."""
        checkpoint.prior_review = {
            "reviewer": checkpoint.reviewed_by,
            "reviewed_at": checkpoint.reviewed_at.isoformat(),
            "note": checkpoint.note,
        }
        checkpoint.status = RECONCILIATION_NEEDS_RECHECK
        checkpoint.save(update_fields=["prior_review", "status", "updated_at"])
        PeriodImpact.objects.create(
            event_key=event_key, revision=revision,
            strategy="reversal_and_replacement", actor="synthetic owner",
            reason="synthetic correction overlapping April 2026",
            account_codes=[f"FA-{self.bank.pk}", "5000"],
            date_from=date(2026, 4, 12), date_to=date(2026, 4, 14))
        return checkpoint

    def corrected_checkpoint(self):
        """A real first forward confirmation, then a correction moved it to Needs
        Recheck. Returns the first review and the moved checkpoint."""
        review = self.confirm(self.reviewed_preview())
        checkpoint = self.move_to_needs_recheck(review.reconciliation)
        return review, checkpoint

    def recheck_preview(self, checkpoint):
        return preview_statement_reconciliation(
            self.bank.pk, recheck_of=checkpoint.pk,
            period_start=START, period_end=END, statement_balance_cents=100000,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self.coverage()])

    def confirm_recheck(self, checkpoint):
        return self.confirm(self.recheck_preview(checkpoint), recheck_of=checkpoint.pk)


class RevisionHistoryTests(HistoryPageTestBase):
    def test_incomplete_saved_movements_do_not_invent_a_zero_total(self):
        from core.statement_reconciliation_views import _review_history_row

        review = self.confirm(self.reviewed_preview())
        review.snapshot = dict(review.snapshot)
        del review.snapshot["movements"]
        row = _review_history_row(review)
        self.assertFalse(row["movements_recorded"])
        self.assertIsNone(row["movement_total_display"])
        self.assertIsNone(row["computed_display"])
        self.assertIsNone(row["variance_display"])

    def test_history_lists_every_revision_and_keeps_both_immutable_snapshots(self):
        first, checkpoint = self.corrected_checkpoint()
        second = self.confirm_recheck(checkpoint)
        self.assertEqual((first.revision, second.revision), (1, 2))

        reviews_before = StatementReconciliationReview.objects.count()
        ledger_before = self.ledger_counts()
        response = self.history(self.bank, checkpoint)
        self.assertEqual(response.status_code, 200)
        rows = response.context["revision_rows"]

        # Both accepted revisions are listed, oldest first.
        self.assertEqual([row["revision"] for row in rows], [1, 2])
        # Each keeps its own reviewer, review time and preview digest.
        self.assertEqual(rows[0]["review_id"], str(first.review_id))
        self.assertEqual(rows[1]["review_id"], str(second.review_id))
        self.assertEqual(rows[0]["preview_digest"], first.preview_digest)
        self.assertEqual(rows[1]["preview_digest"], second.preview_digest)
        self.assertNotEqual(rows[0]["preview_digest"], rows[1]["preview_digest"])
        self.assertEqual(rows[0]["reviewer"], REVIEWER)
        self.assertEqual(rows[1]["reviewer"], REVIEWER)
        self.assertIsNotNone(rows[0]["reviewed_at"])
        self.assertIsNotNone(rows[1]["reviewed_at"])

        # The recheck revision carries the recorded correction-impact facts; the
        # first forward revision records none, and neither is rewritten.
        self.assertIsNone(rows[0]["recheck"])
        self.assertEqual(rows[1]["recheck"]["prior_review_revision"], 1)
        self.assertEqual(
            [(impact["event_key"], impact["revision"])
             for impact in rows[1]["recheck"]["period_impacts"]],
            [("synthetic-correction", 1)])

        # Reading history writes nothing and leaves the stored snapshots intact.
        self.assertEqual(StatementReconciliationReview.objects.count(), reviews_before)
        self.assertEqual(self.ledger_counts(), ledger_before)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.revision, second.revision), (1, 2))
        # Each stored snapshot is exactly what its review wrote, unchanged.
        self.assertNotIn("recheck", first.snapshot)
        self.assertEqual(second.snapshot["recheck"]["reconciliation_id"], checkpoint.pk)

    def test_history_shows_recorded_arithmetic_and_never_recalculates(self):
        review = self.confirm(self.reviewed_preview())
        checkpoint = review.reconciliation
        row = self.history(self.bank, checkpoint).context["revision_rows"][0]
        # The saved review's own recorded arithmetic (opening 1000.00, no movements).
        self.assertEqual(
            (row["opening_display"], row["movement_total_display"],
             row["computed_display"], row["statement_display"], row["variance_display"]),
            ("1000.00", "+0.00", "1000.00", "1000.00", "+0.00"))

        # The live register gains an in-period movement AFTER the review was saved.
        self.movement(self.bank, 50000, on=date(2026, 4, 15),
                      description="Later synthetic deposit")
        again = self.history(self.bank, checkpoint).context["revision_rows"][0]
        # The stored review still reads exactly as recorded, not a fresh total.
        self.assertEqual(again["movement_count"], 0)
        self.assertEqual(again["movement_total_display"], "+0.00")
        self.assertEqual(again["computed_display"], "1000.00")
        self.assertEqual(again["variance_display"], "+0.00")
        # And reading it never posts, moves money or reopens the checkpoint.
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

    def test_history_shows_recorded_prior_review_facts_for_a_bridged_period(self):
        first = self.confirm(self.reviewed_preview())          # April, first forward
        may_start, may_end = date(2026, 5, 1), date(2026, 5, 31)
        preview = preview_statement_reconciliation(
            self.bank.pk, period_start=may_start, period_end=may_end,
            statement_balance_cents=100000,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[{"start": may_start, "end": may_end,
                              "evidence": evidence_svc.evidence_identity(self.evidence)}])
        self.assertTrue(preview.ready, preview.blockers)
        self.assertIsNotNone(preview.prior_review)             # bridged from April
        second = self.confirm(preview)
        self.assertIsNotNone(second.snapshot.get("prior_review"))

        rows = self.history(self.bank, second.reconciliation).context["revision_rows"]
        prior = rows[0]["prior_review"]
        self.assertIsNotNone(prior)
        self.assertEqual(prior["reconciliation_id"], first.reconciliation_id)
        self.assertEqual(prior["review_id"], str(first.review_id))
        self.assertEqual(prior["review_revision"], first.revision)
        self.assertEqual(prior["closing_display"], "1000.00")
        # The opening this bridged review recorded is the prior period's closing.
        self.assertEqual(rows[0]["opening_display"], "1000.00")
        self.assertIn("reviewed period", rows[0]["opening_source"])


class ReviewReasonHistoryTests(HistoryPageTestBase):
    """Each revision shows the confirmation reason it stored for itself.

    A review accepted before the reason was stored with the review says so plainly:
    the page never borrows the checkpoint's current note, a retained prior-review
    note or a hash to fill the gap.
    """

    FIRST_REASON = "Owner confirmed April 2026 against the protected statement PDF."
    SECOND_REASON = ("Rechecked April 2026 after the synthetic correction: the "
                    "protected statement still matches every recorded movement.")

    def corrected_with_distinct_notes(self):
        """One real confirmation, a correction, then a real recheck with its own words."""
        first = self.confirm(self.reviewed_preview(), reason=self.FIRST_REASON)
        checkpoint = self.move_to_needs_recheck(first.reconciliation)
        second = self.confirm(self.recheck_preview(checkpoint),
                              recheck_of=checkpoint.pk, reason=self.SECOND_REASON)
        return first, checkpoint, second

    def test_history_shows_the_reason_each_revision_saved(self):
        first, checkpoint, second = self.corrected_with_distinct_notes()

        response = self.history(self.bank, checkpoint)
        rows = response.context["revision_rows"]
        self.assertEqual([row["review_reason_recorded"] for row in rows], [True, True])
        self.assertEqual([row["review_reason"] for row in rows],
                         [self.FIRST_REASON, self.SECOND_REASON])
        content = response.content.decode("utf-8")
        self.assertIn(self.FIRST_REASON, content)
        self.assertIn(self.SECOND_REASON, content)
        self.assertNotIn("reason not recorded", content)

        # The earlier words survive the recheck that replaced the checkpoint note.
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.note, self.SECOND_REASON)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.review_reason, self.FIRST_REASON)
        self.assertEqual(second.review_reason, self.SECOND_REASON)

    def test_history_reports_an_unrecorded_reason_as_unknown(self):
        review = self.confirm(self.reviewed_preview())
        checkpoint = review.reconciliation
        # The row exactly as migration 0058 leaves it: the column is NULL, and the
        # checkpoint note moved on to words this review never stored.
        StatementReconciliationReview.objects.filter(pk=review.pk).update(
            review_reason=None)
        StatementReconciliation.objects.filter(pk=checkpoint.pk).update(
            note="a later checkpoint note that this review never recorded")

        response = self.history(self.bank, checkpoint)
        row = response.context["revision_rows"][0]
        self.assertIsNone(row["review_reason"])
        self.assertFalse(row["review_reason_recorded"])
        content = response.content.decode("utf-8")
        self.assertIn("reason not recorded", content)
        self.assertIn("this review did not retain the reason text", content)
        # Nothing is inferred: the checkpoint's note is not shown as this review's reason.
        self.assertNotIn("a later checkpoint note", content)
        # Reading the page still changes nothing.
        review.refresh_from_db()
        self.assertIsNone(review.review_reason)
        self.assertEqual(StatementReconciliationReview.objects.count(), 1)

    def test_history_shows_a_saved_reason_beside_an_older_unknown_one(self):
        first, checkpoint, _ = self.corrected_with_distinct_notes()
        StatementReconciliationReview.objects.filter(pk=first.pk).update(
            review_reason=None)

        rows = self.history(self.bank, checkpoint).context["revision_rows"]
        self.assertEqual([row["review_reason_recorded"] for row in rows], [False, True])
        self.assertIsNone(rows[0]["review_reason"])
        self.assertEqual(rows[1]["review_reason"], self.SECOND_REASON)
        content = self.history(self.bank, checkpoint).content.decode("utf-8")
        self.assertIn("reason not recorded", content)
        self.assertIn(self.SECOND_REASON, content)

    def test_a_stored_reason_is_escaped_and_never_rendered_as_markup(self):
        hostile = "<script>alert(1)</script>"
        review = self.confirm(self.reviewed_preview(), reason=hostile)

        content = self.history(self.bank, review.reconciliation).content.decode("utf-8")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", content)
        self.assertNotIn("<script>alert(1)</script>", content)
        review.refresh_from_db()
        self.assertEqual(review.review_reason, hostile)

    def test_the_row_helper_reports_a_missing_reason_without_inventing_text(self):
        from core.statement_reconciliation_views import _review_history_row

        review = self.confirm(self.reviewed_preview())
        row = _review_history_row(review)
        self.assertEqual(row["review_reason"], REASON)
        self.assertTrue(row["review_reason_recorded"])

        StatementReconciliationReview.objects.filter(pk=review.pk).update(
            review_reason=None)
        review.refresh_from_db()
        row = _review_history_row(review)
        self.assertIsNone(row["review_reason"])
        self.assertFalse(row["review_reason_recorded"])


class AccountScopeTests(HistoryPageTestBase):
    def test_history_is_account_scoped_and_a_wrong_checkpoint_is_404(self):
        review = self.confirm(self.reviewed_preview())
        checkpoint = review.reconciliation
        foreign = StatementReconciliation.objects.create(
            account=self.card, period_start=START, period_end=END,
            status=RECONCILIATION_RECONCILED)

        # Another account's checkpoint is never reachable through this account's URL.
        self.assertEqual(self.history(self.bank, foreign).status_code, 404)
        # This account's checkpoint is not readable under another account's URL.
        self.assertEqual(self.history(self.card, checkpoint).status_code, 404)
        # A checkpoint that does not exist is a 404.
        self.assertEqual(self.history(self.bank, 999_999).status_code, 404)
        # Each account reads only its own checkpoint history.
        self.assertEqual(self.history(self.bank, checkpoint).status_code, 200)
        self.assertEqual(self.history(self.card, foreign).status_code, 200)

    def test_a_checkpoint_with_no_accepted_review_shows_no_revision(self):
        checkpoint = StatementReconciliation.objects.create(
            account=self.bank, period_start=START, period_end=END,
            status=RECONCILIATION_NEEDS_RECHECK)
        response = self.history(self.bank, checkpoint)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["revision_rows"], [])


class AuthenticationAndMethodTests(HistoryPageTestBase):
    def test_anonymous_visit_redirects_to_login(self):
        review = self.confirm(self.reviewed_preview())
        self.client.logout()
        response = self.history(self.bank, review.reconciliation)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_a_post_is_refused_and_writes_nothing(self):
        review = self.confirm(self.reviewed_preview())
        checkpoint = review.reconciliation
        reviews_before = StatementReconciliationReview.objects.count()
        ledger_before = self.ledger_counts()

        response = self.client.post(
            f"/accounts/financial/{self.bank.pk}/reconcile/{checkpoint.pk}/history/",
            {"reason": "attempt to change recorded history"})
        self.assertEqual(response.status_code, 405)
        self.assertEqual(StatementReconciliationReview.objects.count(), reviews_before)
        self.assertEqual(StatementReconciliation.objects.count(), 1)
        self.assertEqual(self.ledger_counts(), ledger_before)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.status, RECONCILIATION_RECONCILED)
        self.assertEqual(checkpoint.reviewed_by, REVIEWER)


class ProtectedContentTests(HistoryPageTestBase):
    def test_history_never_shows_a_storage_path_and_links_only_protected_download(self):
        review = self.confirm(self.reviewed_preview())
        evidence = review.evidence
        content = self.history(self.bank, review.reconciliation).content.decode("utf-8")

        # The private storage key and the data directory are never rendered.
        self.assertNotIn(evidence.storage_key, content)
        self.assertNotIn(str(settings.DATA_DIR), content)
        # The file is reachable only through the account-scoped protected download.
        download = reverse("statement_reconciliation_evidence",
                          args=[self.bank.pk, str(evidence.evidence_id)])
        self.assertIn(download, content)
        # Its stable id and safe display filename are shown.
        self.assertIn(str(evidence.evidence_id), content)
        self.assertIn(evidence.original_filename, content)

    def test_stored_text_is_escaped_and_never_rendered_as_markup(self):
        hostile = "<script>alert(1)</script>"
        review = self.confirm(self.reviewed_preview(), reviewer=hostile)
        content = self.history(self.bank, review.reconciliation).content.decode("utf-8")
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", content)
        self.assertNotIn("<script>alert(1)</script>", content)


class ReconciliationTableLinkTests(HistoryPageTestBase):
    def test_the_reconciliation_page_links_to_each_checkpoint_history(self):
        review = self.confirm(self.reviewed_preview())
        checkpoint = review.reconciliation
        content = self.client.get(
            f"/accounts/financial/{self.bank.pk}/reconcile/").content.decode("utf-8")
        history_url = reverse("account_reconcile_history",
                              args=[self.bank.pk, checkpoint.pk])
        self.assertIn(history_url, content)
