"""M6-002 (UI half): authenticated register-review route tests.

Everything is synthetic and account-scoped, and every case goes through the
real routes rather than calling the services directly. Covered: anonymous and
CSRF-less requests refused on both register routes; the review GET and the
read-only re-read submit write nothing at all; the confirm submit is refused
before the service is asked to write when the token is forged, incomplete,
expired in shape, signed for another page, issued for another import or
account, issued for another owner, or submitted with a namespace that was not
the namespace the reviewed plan was signed under; an authentic weak-overlap row
decided through the page as a duplicate (provenance only, no second movement) or
as a distinct purchase (exactly one new movement); a candidate that belongs to
another account never offered and a forged candidate id refused; a resolution
without a reason refused while the reviewed plan and its signed context are
preserved; a confirmation bound to a plan that no longer matches refused as
stale with a fresh preview shown instead; an exact replay returning the recorded
outcome while a changed payload under the same request id is refused; a
reviewed id namespace applied only with the reliability acknowledgment and
recorded on the receipt; an incompatible trusted id and a row inside a formally
locked range kept in Needs Review with the row left unregistered; the account
register page separating movements from unregistered rows and paging instead of
hiding rows; and zero journal entry, journal line, posting record, or evidence
link anywhere in the flow.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date
from unittest import mock

from django.contrib.auth.models import User
from django.core import signing
from django.test import TestCase
from django.urls import reverse

from core import statement_imports, statement_register, statement_register_views
from core import statement_register_confirmation as confirm_service
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    EvidenceLink,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    MOVEMENT_SOURCE_OWNER_DUPLICATE,
    MOVEMENT_SOURCE_TRUSTED_ID,
    PostingRecord,
    RECONCILIATION_LOCKED,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
    StatementMovement,
    StatementMovementSource,
    StatementReconciliation,
    StatementRegisterConfirmation,
)

SIGNED_MAPPING = {
    "date": "date", "description": "description", "amount": "amount",
    "date_format": "%Y-%m-%d", "delimiter": ",",
    "polarity": "positive_is_increase",
}
NAMESPACE = "synthetic-inst-1"

TWIN = {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
        "description": "Hardware", "errors": []}
FILE_B = b"date,description,amount\n2026-11-02,Hardware,-120.00\n"
AGAIN_B = (b"date,description,amount\n2026-11-02,Hardware again,-120.00\n")


def _stage(account, mapping, filename, content, rows, file_errors=None):
    """Record one staged import and its previewed rows exactly as M6-001 would."""
    mapping_hash = statement_imports.mapping_fingerprint(mapping)
    profile, _ = StatementImportProfile.objects.get_or_create(
        account=account, mapping_hash=mapping_hash, defaults={"mapping": mapping})
    statement_import = StatementImport.objects.create(
        request_id=uuid.uuid4(), profile=profile,
        storage_key=f"synthetic-{uuid.uuid4().hex}.csv",
        original_filename=filename,
        file_sha256=hashlib.sha256(content).hexdigest(),
        byte_length=len(content),
        header=["date", "description", "amount"],
        file_errors=list(file_errors or []),
        actor="alex")
    for ordinal, facts in enumerate(rows, start=1):
        StatementImportRow.objects.create(
            statement_import=statement_import, ordinal=ordinal,
            line_start=ordinal + 1, line_end=ordinal + 1,
            raw_fields=[str(facts.get("statement_date") or ""),
                        facts.get("description") or "",
                        "" if facts.get("amount_cents") is None
                        else str(facts["amount_cents"])],
            **facts)
    return statement_import


def _register(row, namespace=None, external_id=None, account=None):
    """Test-side stand-in for a movement a *different* confirmation already made."""
    movement = StatementMovement.objects.create(
        account=account or row.statement_import.profile.account,
        original_row=row,
        statement_date=row.statement_date,
        amount_cents=row.amount_cents,
        currency=row.currency or CURRENCY_USD,
        description=row.description or "",
        external_namespace=namespace, external_id=external_id,
        actor="alex")
    StatementMovementSource.objects.create(
        movement=movement, source_row=row, kind="original",
        actor="alex", reason="synthetic pre-existing registration")
    return movement


def _decisions(statement_import, namespace=None):
    return list(statement_register.preview_register_import(
        statement_import.pk, trusted_namespace=namespace).decisions)


class RegisterReviewRouteTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alex", password="pw-12345678")
        self.other = User.objects.create_user(username="someone-else",
                                              password="pw-12345678")
        self.checking = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.client.force_login(self.user)

    # --- helpers ---------------------------------------------------------------

    def _review(self, pk, *, namespace=None, ack=False, page=None):
        params = {}
        if namespace is not None:
            params["namespace"] = namespace
        if ack:
            params["namespace_ack"] = "1"
        if page is not None:
            params["page"] = page
        response = self.client.get(
            reverse("statement_register_review", args=[pk]), params)
        self.assertEqual(response.status_code, 200)
        return response

    def _token(self, pk, **kwargs):
        return self._review(pk, **kwargs).context["preview_token"]

    def _confirm(self, pk, *, token, decisions=None, namespace=None, ack=None,
                 follow=True, action="confirm"):
        data = {"action": action, "preview_token": token}
        if namespace is not None:
            data["namespace"] = namespace
        if ack is not None:
            data["namespace_ack"] = "1" if ack else ""
        for decision_id, choice in (decisions or {}).items():
            data[f"action_{decision_id}"] = choice.get("action", "")
            if choice.get("movement") is not None:
                data[f"movement_{decision_id}"] = str(choice["movement"])
            if choice.get("reason") is not None:
                data[f"reason_{decision_id}"] = choice["reason"]
        return self.client.post(
            reverse("statement_register_review", args=[pk]), data, follow=follow)

    def assert_nothing_registered(self):
        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementMovementSource.objects.count(), 0)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 0)

    def assert_no_ledger_activity(self):
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.count(), 0)

    # --- protected routes ------------------------------------------------------

    def test_anonymous_refused_on_every_register_route(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self.client.logout()
        for url in (reverse("statement_register_review", args=[staged.pk]),
                    reverse("account_register", args=[self.checking.pk])):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302)
            self.assertTrue(response["Location"].startswith("/accounts/login/"))
        response = self.client.post(
            reverse("statement_register_review", args=[staged.pk]),
            {"action": "confirm", "preview_token": "anything"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/"))
        self.assert_nothing_registered()

    def test_post_without_csrf_is_refused(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        token = self._token(staged.pk)
        strict = self.client_class(enforce_csrf_checks=True)
        response = strict.post(
            reverse("statement_register_review", args=[staged.pk]),
            {"action": "confirm", "preview_token": token})
        self.assertEqual(response.status_code, 403)
        self.assert_nothing_registered()

    # --- reading writes nothing ------------------------------------------------

    def test_the_review_get_and_the_read_only_submit_write_nothing(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        response = self._review(staged.pk)
        self.assertContains(response, "Register review: nov.csv")
        self.assertContains(response, "New movement")
        self.assertContains(response, "Confirming this preview would create")
        self.assertContains(response, "$-120.00")
        self.assertContains(response, "Business checking")
        self.assert_nothing_registered()

        again = self.client.post(
            reverse("statement_register_review", args=[staged.pk]),
            {"action": "review"})
        self.assertEqual(again.status_code, 200)
        self.assert_nothing_registered()
        self.assertEqual(StatementImport.objects.count(), 1)
        self.assertEqual(StatementImportRow.objects.count(), 1)
        self.assert_no_ledger_activity()

    def test_an_unrelated_signed_token_is_refused_before_any_write(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        cases = {
            "": "No reviewed preview was attached to this action",
            "not-a-token-at-all": "not a preview this app signed",
            signing.dumps({"v": 1, "import_id": staged.pk,
                           "account_id": self.checking.pk, "actor": "alex",
                           "request_uuid": str(uuid.uuid4()), "namespace": None,
                           "signature": "0" * 64}, salt="some-other-page"):
                "not a preview this app signed",
            signing.dumps({"v": 1, "import_id": staged.pk},
                          salt=statement_register_views.PREVIEW_SIGNER_SALT):
                "incomplete or was not issued",
        }
        for forged, refusal in cases.items():
            response = self._confirm(staged.pk, token=forged, follow=True)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, refusal)
            self.assert_nothing_registered()

    def test_a_token_issued_for_another_import_or_account_is_refused(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        second = _stage(self.card, SIGNED_MAPPING, "card.csv", FILE_B, [dict(TWIN)])
        response = self._confirm(second.pk, token=self._token(first.pk), follow=True)
        self.assertContains(response, "belongs to a different statement import")
        self.assert_nothing_registered()
        self.assertEqual(StatementMovement.objects.count(), 0)

    def test_a_token_issued_for_another_owner_is_refused(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        token = self._token(staged.pk)
        self.client.force_login(self.other)
        response = self._confirm(staged.pk, token=token, follow=True)
        self.assertContains(response, "issued for a different signed-in owner")
        self.assert_nothing_registered()

    def test_an_action_this_page_never_offers_is_refused(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        response = self._confirm(staged.pk, token=self._token(staged.pk),
                                 action="apply_everything", follow=True)
        self.assertContains(response, "Nothing was registered.")
        self.assert_nothing_registered()

    # --- authentic ambiguity, decided through the page ---------------------------

    def test_an_overlap_linked_to_a_listed_candidate_through_the_page(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(first.pk, token=self._token(first.pk))
        movement_id = StatementMovement.objects.get().pk
        self.assertEqual(StatementMovementSource.objects.count(), 1)

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv", AGAIN_B,
                       [dict(TWIN, description="Hardware again")])
        response = self._review(other.pk)
        decision = _decisions(other)[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_OVERLAP)
        self.assertContains(response, "Needs Review: possible duplicate")
        self.assertContains(response, f"#{movement_id}")
        self.assertContains(response, "nov.csv")
        self.assertContains(response, "Confirming this preview would create")

        response = self._confirm(other.pk, token=response.context["preview_token"],
                                 decisions={decision.decision_id: {
                                     "action": "link_duplicate",
                                     "movement": movement_id,
                                     "reason": "the same purchase, in both banks' exports"}},
                                 follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "1 provenance link(s) added")
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 2)
        source = StatementMovementSource.objects.get(
            kind=MOVEMENT_SOURCE_OWNER_DUPLICATE)
        self.assertEqual(source.movement_id, movement_id)
        self.assertEqual(source.source_row.statement_import_id, other.pk)
        self.assertIn("both banks", source.reason)
        self.assertEqual(StatementMovement.objects.get(pk=movement_id).sources.count(), 2)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 2)
        self.assert_no_ledger_activity()

    def test_an_overlap_confirmed_as_a_distinct_purchase_through_the_page(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(first.pk, token=self._token(first.pk))

        other = _stage(self.checking, SIGNED_MAPPING, "same-day.csv",
                       FILE_B.replace(b"Hardware", b"Second hardware"),
                       [dict(TWIN, description="Second hardware")])
        decision = _decisions(other)[0]
        response = self._confirm(other.pk, token=self._token(other.pk), decisions={
            decision.decision_id: {"action": "confirm_distinct",
                                   "reason": "a second purchase the same afternoon"}},
                                 follow=True)
        self.assertContains(response, "1 new movement(s)")
        self.assertEqual(StatementMovement.objects.count(), 2)
        self.assertEqual([m.amount_cents for m in
                          StatementMovement.objects.order_by("id")], [-12000, -12000])
        new_source = StatementMovementSource.objects.get(
            movement__original_row__statement_import=other)
        self.assertEqual(new_source.kind, "original")
        self.assertIn("second purchase", new_source.reason)
        self.assert_no_ledger_activity()

    def test_an_overlap_left_pending_stays_unregistered_and_stays_visible(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(first.pk, token=self._token(first.pk))

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv", AGAIN_B,
                       [dict(TWIN, description="Hardware again")])
        decision = _decisions(other)[0]
        response = self._confirm(other.pk, token=self._token(other.pk), decisions={
            decision.decision_id: {"action": "leave_pending"}}, follow=True)
        self.assertContains(response, "1 row(s) left untouched")
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        row = other.rows.get()
        self.assertIsNone(getattr(row, "movement", None))
        self.assertIsNone(getattr(row, "movement_source", None))

        page = self.client.get(reverse("account_register", args=[self.checking.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "1 staged row(s) for this account are not registered yet")
        self.assertContains(page, "other-bank.csv")
        self.assertContains(page, reverse("statement_register_review", args=[other.pk]))
        self.assert_no_ledger_activity()

    # --- candidates that are not candidates --------------------------------------

    def test_another_accounts_movement_is_never_offered_and_a_forged_choice_is_refused(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(first.pk, token=self._token(first.pk))
        card_file = _stage(self.card, SIGNED_MAPPING, "card.csv", FILE_B, [dict(TWIN)])
        card_movement = _register(card_file.rows.get(), account=self.card)

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv", AGAIN_B,
                       [dict(TWIN, description="Hardware again")])
        decision = _decisions(other)[0]
        self.assertEqual(decision.candidate_movement_ids,
                         tuple(m.pk for m in
                               StatementMovement.objects.filter(account=self.checking)))
        self.assertNotIn(card_movement.pk, decision.candidate_movement_ids)

        page = self._review(other.pk)
        self.assertNotIn(f'value="{card_movement.pk}"',
                         _option_values(page.content.decode("utf-8")))

        response = self._confirm(other.pk, token=page.context["preview_token"],
                                 decisions={decision.decision_id: {
                                     "action": "link_duplicate",
                                     "movement": card_movement.pk,
                                     "reason": "link it to the card movement"}},
                                 follow=True)
        self.assertContains(response, "not one of the candidates")
        self.assertContains(response, "Nothing was registered.")
        self.assertEqual(StatementMovement.objects.count(), 2)
        self.assertEqual(StatementMovementSource.objects.count(), 2)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)
        self.assert_no_ledger_activity()

    def test_a_duplicate_decision_without_a_reason_is_refused_and_the_plan_preserved(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(first.pk, token=self._token(first.pk))
        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv", AGAIN_B,
                       [dict(TWIN, description="Hardware again")])
        decision = _decisions(other)[0]
        token = self._token(other.pk)
        response = self._confirm(other.pk, token=token, decisions={
            decision.decision_id: {"action": "link_duplicate",
                                   "movement": StatementMovement.objects.get().pk,
                                   "reason": ""}}, follow=True)
        self.assertContains(response, "must state the owner")
        # The reviewed plan and its signed context survive a refusal that wrote
        # nothing, so the owner can add the reason and confirm the same plan.
        self.assertEqual(response.context["preview_token"], token)
        self.assertEqual(response.context["rows"][0]["decision_id"],
                         decision.decision_id)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)

    def test_a_resolution_on_a_row_that_accepts_none_is_refused(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        decision = _decisions(staged)[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_NEW)
        response = self._confirm(staged.pk, token=self._token(staged.pk), decisions={
            decision.decision_id: {"action": "link_duplicate", "movement": 999,
                                   "reason": "not a real decision"}}, follow=True)
        self.assertContains(response, "accepts no resolution here")
        self.assert_nothing_registered()

    # --- the reviewed plan must be the plan that is confirmed --------------------

    def test_a_confirmation_bound_to_a_superseded_plan_is_refused_as_stale(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv", AGAIN_B,
                       [dict(TWIN, description="Hardware again")])
        # Reviewed before the first file was registered: at that moment the
        # overlap row looked like its own new movement.
        stale_token = self._token(other.pk)

        self._confirm(first.pk, token=self._token(first.pk))
        self.assertEqual(StatementMovement.objects.count(), 1)

        response = self._confirm(other.pk, token=stale_token, follow=True)
        self.assertContains(response, "no longer previews as the plan")
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)
        self.assertIsNone(getattr(other.rows.get(), "movement", None))

        fresh = self._review(other.pk)
        self.assertContains(fresh, "Needs Review: possible duplicate")
        self.assertNotEqual(fresh.context["preview_token"], stale_token)
        self.assert_no_ledger_activity()

    def test_an_exact_replay_returns_the_recorded_outcome_without_a_second_write(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        token = self._token(staged.pk)
        self._confirm(staged.pk, token=token)
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)

        # The same submitted form, with the same signed context, is one
        # confirmation recorded twice in the browser and applied once.
        response = self._confirm(staged.pk, token=token, follow=True)
        self.assertContains(response, "already recorded once")
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)
        self.assert_no_ledger_activity()

    def test_the_same_request_id_with_a_changed_payload_is_refused(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(first.pk, token=self._token(first.pk))
        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv", AGAIN_B,
                       [dict(TWIN, description="Hardware again")])
        decision = _decisions(other)[0]
        token = self._token(other.pk)
        movement_id = StatementMovement.objects.get().pk
        self._confirm(other.pk, token=token, decisions={decision.decision_id: {
            "action": "link_duplicate", "movement": movement_id,
            "reason": "same purchase"}})
        self.assertEqual(StatementMovementSource.objects.count(), 2)

        response = self._confirm(other.pk, token=token, decisions={decision.decision_id: {
            "action": "confirm_distinct", "reason": "now I say it was separate"}},
                                 follow=True)
        self.assertContains(response, "already confirmed with a different payload")
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 2)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 2)

    # --- the optional id namespace -----------------------------------------------

    def test_an_id_namespace_without_the_acknowledgment_is_not_applied(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n",
                        [dict(TWIN, external_id="777")])
        page = self._review(staged.pk, namespace=NAMESPACE)
        self.assertContains(page, "External ids stay untrusted until you acknowledge")
        self.assertContains(page, "untrusted")
        self.assertFalse(page.context["trusted"])
        self.assert_nothing_registered()

        # Confirming under a namespace requires this submission to carry the
        # acknowledgment the reviewed plan was signed with.
        acknowledged_token = self._token(staged.pk, namespace=NAMESPACE, ack=True)
        response = self._confirm(staged.pk, token=acknowledged_token,
                                 namespace=NAMESPACE, ack=False, follow=True)
        self.assertContains(response, "reliability acknowledgment")
        self.assert_nothing_registered()

        # A namespace typed after an untrusted reading cannot be smuggled into
        # that reading's confirmation either.
        untrusted_token = self._token(staged.pk, namespace=NAMESPACE)
        response = self._confirm(staged.pk, token=untrusted_token,
                                 namespace=NAMESPACE, ack=True, follow=True)
        self.assertContains(response, "does not match the namespace the previewed plan")
        self.assert_nothing_registered()

    def test_a_reviewed_namespace_is_saved_with_the_plan_and_recorded_on_the_receipt(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n",
                        [dict(TWIN, external_id="777")])
        page = self._review(staged.pk, namespace=NAMESPACE, ack=True)
        self.assertTrue(page.context["trusted"])
        self.assertContains(page, NAMESPACE)
        response = self._confirm(staged.pk, token=page.context["preview_token"],
                                 namespace=NAMESPACE, ack=True, follow=True)
        self.assertContains(response, "1 new movement(s)")
        movement = StatementMovement.objects.get()
        self.assertEqual(movement.external_namespace, NAMESPACE)
        self.assertEqual(movement.external_id, "777")
        receipt = StatementRegisterConfirmation.objects.get()
        self.assertEqual(receipt.trusted_namespace, NAMESPACE)
        self.assertEqual(receipt.actor, "alex")

        # The saved choice carries forward: the same id in a later file adds a
        # source to that movement instead of a second one.
        repeat = _stage(self.checking, SIGNED_MAPPING, "bank-2.csv",
                        b"date,description,amount,id\n"
                        b"2026-11-02,Hardware (again),-120.00,777\n",
                        [dict(TWIN, description="Hardware (again)", external_id="777")])
        again = self._review(repeat.pk, namespace=NAMESPACE, ack=True)
        self.assertEqual(_decisions(repeat, NAMESPACE)[0].disposition,
                         statement_register.DISPOSITION_TRUSTED)
        self._confirm(repeat.pk, token=again.context["preview_token"],
                      namespace=NAMESPACE, ack=True)
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(movement.sources.count(), 2)
        self.assertEqual([source.kind for source in movement.sources.all()],
                         ["original", MOVEMENT_SOURCE_TRUSTED_ID])
        self.assert_no_ledger_activity()

    def test_a_conflicting_trusted_id_stays_in_needs_review_through_the_page(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n",
                        [dict(TWIN, external_id="777")])
        movement = _register(staged.rows.get(), namespace=NAMESPACE, external_id="777",
                             account=self.checking)
        StatementMovement.objects.filter(pk=movement.pk).update(amount_cents=-12500)

        repeat = _stage(self.checking, SIGNED_MAPPING, "bank-2.csv",
                        b"date,description,amount,id\n2026-11-04,Hardware,-120.00,777\n",
                        [{"statement_date": date(2026, 11, 4), "amount_cents": -12000,
                          "description": "Hardware", "external_id": "777",
                          "errors": []}])
        page = self._review(repeat.pk, namespace=NAMESPACE, ack=True)
        self.assertContains(page, "Needs Review: conflicting evidence")
        self.assertContains(page, "trusted_id_conflict")
        self.assertContains(page, "1 row(s) stay in Needs Review")

        self._confirm(repeat.pk, token=page.context["preview_token"],
                      namespace=NAMESPACE, ack=True)
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertIsNone(getattr(repeat.rows.get(), "movement", None))
        self.assert_no_ledger_activity()

    def test_a_row_inside_a_locked_statement_is_surfaced_and_never_registered(self):
        StatementReconciliation.objects.create(
            account=self.checking, period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30), status=RECONCILIATION_LOCKED,
            reviewed_by="alex", locked_at=None, note="synthetic lock")
        staged = _stage(self.checking, SIGNED_MAPPING, "late.csv",
                        b"date,description,amount\n2026-11-15,Forgotten,500.00\n",
                        [{"statement_date": date(2026, 11, 15), "amount_cents": 50000,
                          "description": "Forgotten", "errors": []}])
        page = self._review(staged.pk)
        self.assertContains(page, "Refused: locked range")
        self.assertContains(page, "locked_range")
        self.assertContains(page, "1 row(s) stay in Needs Review")
        self.assertNotIn("It is registered as its own movement",
                         page.content.decode("utf-8"))

        self._confirm(staged.pk, token=page.context["preview_token"])
        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementMovementSource.objects.count(), 0)
        # The refusal is still recorded: the receipt says which rows were left
        # untouched and why, so the resolution state is auditable.
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)
        receipt = StatementRegisterConfirmation.objects.get()
        self.assertEqual([entry["reason_code"] for entry in
                          receipt.outcome["untouched"]], ["locked_range"])
        self.assertIsNone(getattr(staged.rows.get(), "movement", None))

    # --- the account register page ----------------------------------------------

    def test_the_account_register_page_separates_movements_from_pending_rows(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(first.pk, token=self._token(first.pk))
        pending = _stage(self.checking, SIGNED_MAPPING, "unresolved.csv",
                         b"date,description,amount\n2026-13-99,Broken,\n",
                         [{"statement_date": None, "amount_cents": None,
                           "description": "Broken", "errors": ["bad date"]}])
        card_file = _stage(self.card, SIGNED_MAPPING, "card.csv", FILE_B, [dict(TWIN)])
        card_movement = _register(card_file.rows.get(), account=self.card)

        response = self.client.get(reverse("account_register", args=[self.checking.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Business checking")
        self.assertContains(response, "$-120.00")
        self.assertContains(response, "nov.csv")
        # Movements and unresolved rows are shown apart, so pending ambiguity
        # cannot quietly satisfy anything.
        self.assertContains(response, "Movements in the register")
        self.assertContains(response, "1 staged row(s) for this account are not registered yet")
        self.assertContains(response, "unresolved.csv")
        self.assertNotIn(f"#{card_movement.pk}", response.content.decode("utf-8"))
        self.assertEqual(response.context["movement_count"], 1)
        self.assertEqual(response.context["pending_total"], 1)
        self.assertEqual(response.context["movement_total"], "-120.00")
        self.assertContains(response, "Rows still in Needs Review")
        self.assertIsNone(getattr(pending.rows.get(), "movement", None))
        self.assert_no_ledger_activity()

    def test_pages_show_the_rest_instead_of_hiding_rows(self):
        rows = [{"statement_date": date(2026, 11, day),
                 "amount_cents": 1000 + day,
                 "description": f"Item {day}", "errors": []}
                for day in range(1, 31)]
        staged = _stage(
            self.checking, SIGNED_MAPPING, "month.csv",
            b"date,description,amount\n" + b"".join(
                f"2026-11-{day:02d},Item {day},{(1000 + day) / 100:.2f}\n".encode()
                for day in range(1, 31)),
            rows)

        first_page = self._review(staged.pk)
        self.assertEqual(first_page.context["total_decisions"], 30)
        self.assertEqual(len(first_page.context["rows"]),
                         statement_register_views.DECISIONS_PER_PAGE)
        self.assertContains(first_page, "Page 1 of 2")
        self.assertContains(first_page, "Every row of this file is decided by one Confirm")

        second_page = self._review(staged.pk, page=2)
        self.assertEqual(len(second_page.context["rows"]),
                         30 - statement_register_views.DECISIONS_PER_PAGE)
        self.assertContains(second_page, "Page 2 of 2")

        # Confirming the reviewed plan applies the whole file, not just the page.
        self._confirm(staged.pk, token=self._token(staged.pk))
        self.assertEqual(StatementMovement.objects.count(), 30)
        self.assertEqual(StatementMovementSource.objects.count(), 30)
        self.assertEqual(sum(movement.amount_cents for movement in
                             StatementMovement.objects.filter(account=self.checking)),
                         sum(1000 + day for day in range(1, 31)))
        self.assertEqual(StatementMovement.objects.filter(
            account=self.card).count(), 0)

        with mock.patch.object(statement_register_views, "MOVEMENTS_PER_PAGE", 12):
            register_page = self.client.get(
                reverse("account_register", args=[self.checking.pk]))
            self.assertEqual(len(register_page.context["movements"]), 12)
            self.assertContains(register_page, "Page 1 of 3")
            self.assertContains(register_page, "30")
            later = self.client.get(
                reverse("account_register", args=[self.checking.pk]) + "?page=3")
            self.assertEqual(len(later.context["movements"]), 6)
        self.assert_no_ledger_activity()


def _option_values(html):
    """Every ``value="…"`` a select offered on the rendered page."""
    found = set()
    for chunk in html.split('<option value="')[1:]:
        found.add(chunk.split('"', 1)[0])
    return found
