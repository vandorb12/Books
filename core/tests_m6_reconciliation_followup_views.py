"""M6-005 owner-preview improvement: recheck-opening display and follow-up links.

This slice only changes how the reconciliation *preview* page presents facts the
accepted preview service already resolved, and adds a clearly separate follow-up
section. The tests prove that boundary with real synthetic previews and routes:

* a replaced-opening recheck shows both identities before the Confirm button —
  for a same-date root replacement the opening the stored review was taken
  against beside the one standing now (revision, closing date, amount, source);
  for an earlier-root bridge the current bridge identity is also named; and for
  a replaced-lineage (predecessor replacement) the predecessor review the stored
  review recorded beside the one this preview now resolves;
* the display is built from copies, so the preview's own snapshot dict and the
  signed preview digest the confirmation re-hashes are byte-for-byte unchanged;
* a preview POST still writes nothing (no reconciliation, review, ledger,
  movement or import row changes);
* the ordinary preview with no recheck carries no recheck-opening block;
* the copy never promises recovery for a later or unresolved opening change; and
* a separate, non-blocking follow-up section links the existing invoice
  (unpaid balances), unbilled-work, expense-capture and purchase screens for
  optional missing receipt evidence, reports no counts, asserts no status about
  them, decides no statement arithmetic, and stays behind authentication and
  CSRF like the rest of the page.

Synthetic accounts, statements and PDFs only, on the isolated test database and
the isolated ``DJANGO_DATA_DIR`` document storage inherited from the environment.
"""

from __future__ import annotations

import copy
import uuid
from datetime import date

from django.contrib.auth.models import User
from django.core import signing
from django.test import Client
from django.urls import reverse

from core import ledger_cutover
from core import statement_reconciliation_evidence as evidence_svc
from core.models import (
    RECONCILIATION_NEEDS_RECHECK,
    PeriodImpact,
    StatementReconciliation,
    StatementReconciliationReview,
)
from core.statement_reconciliation import preview_statement_reconciliation
from core.statement_reconciliation_confirmation import confirm_statement_reconciliation
from core.statement_reconciliation_views import (
    PREVIEW_SIGNER_SALT,
    _preview_context,
)
from .tests_m6_statement_match import MatchTestBase

ANCHOR = date(2026, 3, 31)
START = date(2026, 4, 1)
END = date(2026, 4, 30)
BRIDGE_START = date(2026, 3, 1)
BRIDGE_END = date(2026, 3, 31)
EARLIER = date(2026, 2, 28)
PDF_A = b"%PDF-1.7 synthetic M6-005 April statement\n%%EOF\n"
REVIEWER = "synthetic owner"
REASON = "Owner confirmed the synthetic statement against the protected PDF."

# Stable ASCII fragments the recheck-opening block and the follow-up section render.
SAVED_ROW = "the review was taken against"
CURRENT_ROW = "standing now"
CURRENT_RESOLVES = "this preview resolves to"
BRIDGE_NOTE = "carried back to the current verified checkpoint through reviewed period"
PREDECESSOR_TABLE = "Predecessor review"
NO_RECOVERY = "is not recovered here"
FOLLOWUP_HEADING = "Follow-up items to look at separately"
FOLLOWUP_NO_COUNTS = "reports no counts for them and asserts no status"

FOLLOWUP_ROUTES = ("receivables", "workweek_unbilled_list",
                   "expense_capture_list", "purchase_list")


class RecheckFollowupTestBase(MatchTestBase):
    """One verified opening (100000 cents on 2026-03-31), one protected PDF, and
    a signed-in synthetic owner. April is the first forward period."""

    def setUp(self):
        super().setUp()
        ledger_cutover.record_opening_position(
            account=self.bank, closing_balance_cents=100000, economic_date=ANCHOR,
            source_ref={"kind": "statement", "ref": "synthetic-march-anchor"},
            reviewer=REVIEWER)
        self.user = User.objects.create_user("synthetic-owner", password="synthetic-only")
        self.client.force_login(self.user)
        self.evidence = evidence_svc.capture_statement_evidence(
            self.bank.pk, PDF_A, "april.pdf", "synthetic-owner")

    # --- service fixtures (the accepted read/confirm paths) ---------------------
    def _coverage(self, start=START, end=END):
        return {"start": start, "end": end,
                "evidence": evidence_svc.evidence_identity(self.evidence)}

    def service_preview(self, *, start=START, end=END, close=100000,
                        recheck_of=None):
        return preview_statement_reconciliation(
            self.bank.pk, period_start=start, period_end=end,
            statement_balance_cents=close,
            statement_evidence=evidence_svc.evidence_identity(self.evidence),
            coverage_ranges=[self._coverage(start, end)],
            recheck_of=recheck_of)

    def confirm(self, preview, *, recheck_of=None):
        return confirm_statement_reconciliation(
            preview.account_id,
            period_start=preview.period_start, period_end=preview.period_end,
            statement_balance_cents=preview.statement_balance_cents,
            evidence_ref=self.evidence.evidence_id,
            coverage_ranges=[{"start": rng.start, "end": rng.end,
                              "evidence": dict(rng.evidence)}
                             for rng in preview.coverage_ranges],
            reviewer=REVIEWER, reason=REASON,
            expected_digest=preview.snapshot_digest,
            recheck_of=recheck_of, request_id=uuid.uuid4())

    def confirm_period(self, *, start=START, end=END, close=100000):
        preview = self.service_preview(start=start, end=end, close=close)
        self.assertTrue(preview.ready, preview.blockers)
        return self.confirm(preview)

    def reanchor_same_date(self, *, cents=90000, ref="corrected-march-anchor"):
        return ledger_cutover.reanchor(
            account=self.bank, new_anchor_date=ANCHOR,
            new_closing_balance_cents=cents, reviewer=REVIEWER,
            reason="March 2026 statement re-read at the same closing date",
            source_ref={"kind": "statement", "ref": ref})

    def reanchor_earlier(self, *, cents=100000, ref="earlier-feb-anchor", on=EARLIER):
        return ledger_cutover.reanchor(
            account=self.bank, new_anchor_date=on,
            new_closing_balance_cents=cents, reviewer=REVIEWER,
            reason="Synthetic earlier opening",
            source_ref={"kind": "statement", "ref": ref})

    def recheck_confirm(self, checkpoint, *, start=START, end=END, close=100000):
        preview = self.service_preview(start=start, end=end, close=close,
                                       recheck_of=checkpoint.pk)
        self.assertTrue(preview.ready, preview.blockers)
        return self.confirm(preview, recheck_of=checkpoint.pk)

    def move_to_needs_recheck(self, checkpoint, *, on_from, on_to):
        """Mimic ``core.ledger_corrections``: retain the prior review, move the
        checkpoint to Needs Recheck, record one overlapping period impact."""
        checkpoint.prior_review = {
            "reviewer": checkpoint.reviewed_by,
            "reviewed_at": checkpoint.reviewed_at.isoformat(),
            "note": checkpoint.note,
        }
        checkpoint.status = RECONCILIATION_NEEDS_RECHECK
        checkpoint.save(update_fields=["prior_review", "status", "updated_at"])
        PeriodImpact.objects.create(
            event_key="synthetic-correction", revision=1,
            strategy="reversal_and_replacement", actor=REVIEWER,
            reason="synthetic correction overlapping the bridge",
            account_codes=[f"FA-{self.bank.pk}"],
            date_from=on_from, date_to=on_to)
        return checkpoint

    # --- bookkeeping snapshots for the no-write guard ---------------------------
    def bookkeeping(self):
        return {
            "reconciliations": StatementReconciliation.objects.count(),
            "reviews": StatementReconciliationReview.objects.count(),
            "impacts": PeriodImpact.objects.count(),
        }

    # --- the reconcile route preview POST ---------------------------------------
    def post_preview(self, *, recheck_of=None, close="1000.00", start=START,
                     end=END, coverage=True):
        data = {"action": "preview", "period_start": start.isoformat(),
                "period_end": end.isoformat(), "statement_balance": close,
                "evidence": self.evidence.pk}
        if coverage:
            data["full_statement_coverage"] = "on"
        if recheck_of is not None:
            data["recheck_of"] = recheck_of
        return self.client.post(
            f"/accounts/financial/{self.bank.pk}/reconcile/", data)

    def body(self, response):
        return response.content.decode("utf-8")


# ---------------------------------------------------------------------------
# The recheck-opening block, proven through the real preview service and the
# view's own display copy: both identities show, the signed snapshot is unchanged.
# ---------------------------------------------------------------------------

class RecheckOpeningDisplayTests(RecheckFollowupTestBase):
    def _display_recheck(self, preview):
        before = copy.deepcopy(preview.as_dict())
        digest = preview.snapshot_digest
        context = _preview_context(preview, token="display-only")
        # Formatting is done on copies: the preview's own signed facts are intact.
        self.assertEqual(preview.snapshot_digest, digest)
        self.assertEqual(preview.as_dict(), before)
        return context["preview"]["recheck"]

    def test_same_date_replacement_shows_saved_and_current_opening(self):
        forward = self.confirm_period()
        self.reanchor_same_date()
        preview = self.service_preview(recheck_of=forward.reconciliation_id,
                                       close=90000)
        recheck = self._display_recheck(preview)
        saved, current = recheck["recorded_checkpoint"], recheck["current_checkpoint"]
        self.assertEqual((saved["closing_date"], saved["closing_display"],
                          saved["source_ref"]),
                         ("2026-03-31", "1000.00", "synthetic-march-anchor"))
        self.assertEqual((current["closing_date"], current["closing_display"],
                          current["source_ref"]),
                         ("2026-03-31", "900.00", "corrected-march-anchor"))
        self.assertNotEqual(saved["revision"], current["revision"])
        # A same-date replacement carries no bridge/lineage identities.
        self.assertNotIn("prior_review", recheck)
        self.assertNotIn("current_prior_review", recheck)

    def test_earlier_bridge_recheck_names_the_current_bridge_identity(self):
        forward = self.confirm_period()
        self.reanchor_earlier()
        bridge = self.confirm_period(start=BRIDGE_START, end=BRIDGE_END)
        preview = self.service_preview(recheck_of=forward.reconciliation_id)
        recheck = self._display_recheck(preview)
        saved, current = recheck["recorded_checkpoint"], recheck["current_checkpoint"]
        self.assertEqual((saved["closing_date"], saved["source_ref"]),
                         ("2026-03-31", "synthetic-march-anchor"))
        self.assertEqual((current["closing_date"], current["closing_display"],
                          current["source_ref"]),
                         ("2026-02-28", "1000.00", "earlier-feb-anchor"))
        bridge_identity = recheck["current_prior_review"]
        self.assertEqual(bridge_identity["reconciliation_id"],
                         bridge.reconciliation_id)
        self.assertEqual(bridge_identity["period_end"], "2026-03-31")
        self.assertEqual(bridge_identity["closing_display"], "1000.00")
        # The bridge is reconfirmed, not replaced: no saved lineage identity.
        self.assertNotIn("prior_review", recheck)

    def test_predecessor_replacement_shows_old_and_current_review_identities(self):
        self.reanchor_earlier()
        bridge = self.confirm_period(start=BRIDGE_START, end=BRIDGE_END)
        forward = self.confirm_period()  # bridged April, opens from the bridge
        self.move_to_needs_recheck(bridge.reconciliation,
                                   on_from=date(2026, 3, 10), on_to=date(2026, 3, 12))
        self.recheck_confirm(bridge.reconciliation,
                             start=BRIDGE_START, end=BRIDGE_END)
        preview = self.service_preview(recheck_of=forward.reconciliation_id)
        recheck = self._display_recheck(preview)
        saved, current = recheck["prior_review"], recheck["current_prior_review"]
        self.assertEqual(saved["reconciliation_id"], bridge.reconciliation_id)
        self.assertEqual(current["reconciliation_id"], bridge.reconciliation_id)
        self.assertEqual(saved["review_revision"], 1)
        self.assertEqual(current["review_revision"], 2)
        self.assertNotEqual(saved["review_id"], current["review_id"])
        self.assertEqual(saved["closing_display"], "1000.00")
        self.assertEqual(current["closing_display"], "1000.00")
        # A replaced-lineage recheck carries no opening-root identities.
        self.assertNotIn("recorded_checkpoint", recheck)
        self.assertNotIn("current_checkpoint", recheck)


# ---------------------------------------------------------------------------
# The same facts reach the owner through the real reconcile route, before the
# Confirm button, and a preview POST still changes nothing.
# ---------------------------------------------------------------------------

class RecheckOpeningRouteTests(RecheckFollowupTestBase):
    def test_same_date_recheck_preview_shows_both_openings_and_writes_nothing(self):
        forward = self.confirm_period()
        self.reanchor_same_date()
        before = self.bookkeeping()
        service_digest = self.service_preview(
            recheck_of=forward.reconciliation_id, close=90000).snapshot_digest

        response = self.post_preview(recheck_of=forward.reconciliation_id,
                                     close="900.00")
        self.assertEqual(response.status_code, 200)
        recheck = response.context["preview"]["recheck"]
        self.assertEqual(recheck["recorded_checkpoint"]["closing_display"], "1000.00")
        self.assertEqual(recheck["current_checkpoint"]["closing_display"], "900.00")
        content = self.body(response)
        self.assertIn(SAVED_ROW, content)
        self.assertIn(CURRENT_ROW, content)
        self.assertIn("synthetic-march-anchor", content)
        self.assertIn("corrected-march-anchor", content)
        self.assertIn(NO_RECOVERY, content)
        # The Confirm button is present, and the recheck block precedes it.
        self.assertIn("Confirm review", content)
        self.assertLess(content.index(SAVED_ROW), content.index("Confirm review"))
        # The signed digest the confirmation re-hashes is the service digest.
        payload = signing.loads(response.context["token"], salt=PREVIEW_SIGNER_SALT)
        self.assertEqual(payload["preview_digest"], service_digest)
        self.assertEqual(payload["recheck_of"], forward.reconciliation_id)
        # A preview writes nothing.
        self.assertEqual(self.bookkeeping(), before)

    def test_earlier_bridge_recheck_route_names_the_bridge(self):
        forward = self.confirm_period()
        self.reanchor_earlier()
        self.confirm_period(start=BRIDGE_START, end=BRIDGE_END)
        before = self.bookkeeping()
        response = self.post_preview(recheck_of=forward.reconciliation_id)
        recheck = response.context["preview"]["recheck"]
        self.assertEqual(recheck["current_checkpoint"]["closing_date"], "2026-02-28")
        self.assertEqual(recheck["current_prior_review"]["period_end"], "2026-03-31")
        content = self.body(response)
        self.assertIn(BRIDGE_NOTE, content)
        self.assertIn(NO_RECOVERY, content)
        self.assertEqual(self.bookkeeping(), before)

    def test_predecessor_replacement_route_shows_both_review_identities(self):
        self.reanchor_earlier()
        bridge = self.confirm_period(start=BRIDGE_START, end=BRIDGE_END)
        forward = self.confirm_period()
        self.move_to_needs_recheck(bridge.reconciliation,
                                   on_from=date(2026, 3, 10), on_to=date(2026, 3, 12))
        self.recheck_confirm(bridge.reconciliation,
                             start=BRIDGE_START, end=BRIDGE_END)
        before = self.bookkeeping()
        response = self.post_preview(recheck_of=forward.reconciliation_id)
        recheck = response.context["preview"]["recheck"]
        self.assertEqual(recheck["prior_review"]["review_revision"], 1)
        self.assertEqual(recheck["current_prior_review"]["review_revision"], 2)
        content = self.body(response)
        self.assertIn(PREDECESSOR_TABLE, content)
        self.assertIn(CURRENT_RESOLVES, content)
        self.assertIn(NO_RECOVERY, content)
        self.assertEqual(self.bookkeeping(), before)

    def test_ordinary_preview_carries_no_recheck_opening_block(self):
        before = self.bookkeeping()
        response = self.post_preview()  # no recheck_of
        self.assertIsNone(response.context["preview"]["recheck"])
        content = self.body(response)
        self.assertNotIn(SAVED_ROW, content)
        self.assertNotIn(PREDECESSOR_TABLE, content)
        self.assertNotIn(BRIDGE_NOTE, content)
        # The follow-up section is separate and still present.
        self.assertIn(FOLLOWUP_HEADING, content)
        self.assertEqual(self.bookkeeping(), before)


# ---------------------------------------------------------------------------
# The separate, non-blocking follow-up section: named-route links, no counts,
# no status, and it never gates the preview or the arithmetic.
# ---------------------------------------------------------------------------

class FollowupSectionTests(RecheckFollowupTestBase):
    def test_followup_links_appear_and_do_not_gate_a_blocked_preview(self):
        # Unticked coverage blocks readiness, yet the follow-up section still shows.
        response = self.post_preview(coverage=False)
        self.assertFalse(response.context["preview"]["ready"])
        content = self.body(response)
        self.assertNotIn("Confirm review", content)
        self.assertIn(FOLLOWUP_HEADING, content)
        for name in FOLLOWUP_ROUTES:
            self.assertIn(reverse(name), content)
        self.assertIn(FOLLOWUP_NO_COUNTS, content)

    def test_followup_links_point_at_the_existing_authenticated_screens(self):
        for name in FOLLOWUP_ROUTES:
            response = self.client.get(reverse(name))
            self.assertEqual(response.status_code, 200, name)

    def test_followup_asserts_no_counts_or_status(self):
        content = self.body(self.post_preview())
        # The disclaimer is present and the section is plain links, not a table
        # of asserted counts or a fabricated status badge.
        self.assertIn(FOLLOWUP_NO_COUNTS, content)
        section = content.split(FOLLOWUP_HEADING, 1)[1].split("</div>", 1)[0]
        self.assertNotIn("<table", section)
        self.assertNotIn("badge", section)


# ---------------------------------------------------------------------------
# Authentication and CSRF stay exactly as the rest of the page had them.
# ---------------------------------------------------------------------------

class AuthCsrfTests(RecheckFollowupTestBase):
    def test_the_reconcile_page_still_requires_a_signed_in_owner(self):
        self.client.logout()
        response = self.client.get(
            f"/accounts/financial/{self.bank.pk}/reconcile/")
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])

    def test_the_preview_post_is_refused_without_csrf(self):
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        response = csrf_client.post(
            f"/accounts/financial/{self.bank.pk}/reconcile/",
            {"action": "preview", "period_start": START.isoformat(),
             "period_end": END.isoformat(), "statement_balance": "1000.00",
             "evidence": self.evidence.pk, "full_statement_coverage": "on"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(StatementReconciliation.objects.count(), 0)

    def test_the_followup_links_are_get_links_not_forms(self):
        content = self.body(self.post_preview())
        section = content.split(FOLLOWUP_HEADING, 1)[1].split("</div>", 1)[0]
        self.assertNotIn("<form", section)
        for name in FOLLOWUP_ROUTES:
            self.assertIn(f'href="{reverse(name)}"', section)
