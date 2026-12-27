"""M6-002 (remediation): conflicting interpretations of one exact statement file.

Two required behaviours are tested end to end, through the real routes:

1. A row action this page does not offer is refused in the page itself, before
   the confirmation service is asked to write anything, and never falls through
   to a default disposition such as "new movement".
2. The same preserved bytes staged for one account under two different effective
   mappings are never silently registered twice. One explicit, signed "Use this
   mapping for these exact bytes" action records one append-only
   ``StatementInterpretationDecision`` — the selected immutable mapping version,
   the import it was chosen from, the exact preview signature reviewed, the
   actual actor, the owner's reason and the time — and it creates no movement, no
   provenance link, no receipt and no posting. Afterwards the chosen reading
   resolves normally, the rejected reading's rows stay visible in Needs Review, a
   second different choice is refused, bytes whose registered facts came from
   another reading (or from more than one) cannot be reinterpreted by a new
   choice, a reading that could not parse the file neither conflicts nor can be
   chosen, another account's mapping never contaminates or can be selected, a
   choice bound to a superseded preview is refused as stale, and the recorded
   decision cannot be edited or deleted.

Everything is synthetic and account-scoped. Money is exact integer cents.
"""

from __future__ import annotations

from django.contrib.auth.models import User
from django.db import DatabaseError, transaction
from django.test import TestCase
from django.urls import reverse

from core import statement_register
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    EvidenceLink,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    MOVEMENT_SOURCE_OWNER_DUPLICATE,
    PostingRecord,
    StatementInterpretationDecision,
    StatementMovement,
    StatementMovementSource,
    StatementRegisterConfirmation,
)
from core.tests_m6_register_views import (
    FILE_B,
    SIGNED_MAPPING,
    TWIN,
    _decisions,
    _register,
    _stage,
)

#: The same bytes read the other way round: an equally valid mapping of the same
#: columns, disagreeing about which direction the amount moves this account.
INVERTED_MAPPING = {**SIGNED_MAPPING, "polarity": "positive_is_decrease"}

# The two readings of one file, as staged rows.
SIGNED_ROW = dict(TWIN)
INVERTED_ROW = dict(TWIN, amount_cents=12000,
                    description="Hardware (read as funds received)")


class ConflictingInterpretationTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="alex", password="pw-12345678")
        self.checking = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.client.force_login(self.user)

    # --- helpers ---------------------------------------------------------------

    def _pair(self):
        """One exact file, staged twice on one account under two mappings."""
        signed = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B,
                        [dict(SIGNED_ROW)])
        inverted = _stage(self.checking, INVERTED_MAPPING, "nov-alt.csv", FILE_B,
                          [dict(INVERTED_ROW)])
        return signed, inverted

    def _token(self, pk):
        response = self.client.get(reverse("statement_register_review", args=[pk]))
        self.assertEqual(response.status_code, 200)
        return response, response.context["preview_token"]

    def _select(self, statement_import, *, token, reason, profile_id=None,
                follow=True):
        data = {
            "action": "select_interpretation",
            "preview_token": token,
            "chosen_profile": str(profile_id if profile_id is not None
                                  else statement_import.profile_id),
            "interpretation_reason": reason,
            "namespace": "",
        }
        return self.client.post(
            reverse("statement_register_review", args=[statement_import.pk]),
            data, follow=follow)

    def _confirm(self, pk, *, token, follow=True):
        return self.client.post(
            reverse("statement_register_review", args=[pk]),
            {"action": "confirm", "preview_token": token, "namespace": ""},
            follow=follow)

    def assert_nothing_registered(self):
        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementMovementSource.objects.count(), 0)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 0)

    def assert_no_ledger_activity(self):
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(JournalLine.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.count(), 0)

    # --- 1. an unsupported row action is refused in the page -------------------

    def test_a_row_action_this_page_does_not_offer_never_becomes_a_new_movement(self):
        """The reproduced bug: an unrecognized row action fell through to a default.

        The row here is a real weak-overlap row that *does* accept a resolution,
        the token is the exact one this page issued, and a reason is supplied — so
        the only wrong thing about the submission is the action name. It must be
        refused in the page, before the confirmation service is asked to write.
        """
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B,
                       [dict(SIGNED_ROW)])
        self._confirm(first.pk, token=self._token(first.pk)[1])
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv",
                       FILE_B.replace(b"Hardware", b"Hardware again"),
                       [dict(SIGNED_ROW, description="Hardware again")])
        overlap = _decisions(other)[0]
        self.assertEqual(overlap.disposition, statement_register.DISPOSITION_OVERLAP)

        page, token = self._token(other.pk)
        response = self.client.post(
            reverse("statement_register_review", args=[other.pk]),
            {"action": "confirm", "preview_token": token, "namespace": "",
             f"action_{overlap.decision_id}": "delete_row",
             f"reason_{overlap.decision_id}": "just drop this row"}, follow=True)

        self.assertContains(response, "was submitted with the action")
        self.assertContains(response, "delete_row")
        self.assertContains(response, "which this page does not offer")
        self.assertContains(response, "Nothing was registered.")
        # Nothing new was written: the earlier confirmation is all there is.
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)
        self.assertEqual(StatementMovement.objects.get().amount_cents, -12000)
        self.assertIsNone(getattr(other.rows.get(), "movement", None))
        # The reviewed plan and its signed context are preserved, not rewritten.
        self.assertEqual(response.context["preview_token"], token)
        self.assertEqual([d.decision_id for d in response.context["preview"].decisions],
                         [overlap.decision_id])
        self.assert_no_ledger_activity()

    # --- 2. one explicit choice settles one conflict ---------------------------

    def test_two_effective_readings_of_one_file_are_settled_by_one_explicit_choice(self):
        signed, inverted = self._pair()

        before = _decisions(inverted)[0]
        self.assertEqual(before.disposition, statement_register.DISPOSITION_REVIEW)
        self.assertEqual(before.reason_code, "same_bytes_different_mapping")

        page, token = self._token(signed.pk)
        reviewed_signature = page.context["preview"].signature
        self.assertContains(page, "How these exact bytes are read on Business checking")
        self.assertContains(page, "Use this mapping for these exact bytes")
        self.assertContains(page, "Active interpretation")

        response = self._select(signed, token=token, follow=True, reason=(
            "my bank's amount column is funds leaving the account, so this reading "
            "is the one that matches the payment I actually made"))

        self.assertContains(response, "are read under mapping")
        self.assertContains(response, "Settled for")
        self.assertContains(response, "No movement, provenance link or ledger "
                                      "posting was created")
        decision = StatementInterpretationDecision.objects.get()
        self.assertEqual(decision.account_id, self.checking.pk)
        self.assertEqual(decision.profile_id, signed.profile_id)
        self.assertEqual(decision.mapping_hash, signed.profile.mapping_hash)
        self.assertEqual(decision.statement_import_id, signed.pk)
        self.assertEqual(decision.file_sha256, signed.file_sha256)
        self.assertEqual(decision.byte_length, signed.byte_length)
        self.assertEqual(decision.actor, "alex")
        self.assertIn("funds leaving the account", decision.reason)
        self.assertEqual(decision.preview_signature, reviewed_signature)
        self.assertNotEqual(decision.preview_signature,
                            statement_register.preview_register_import(signed.pk).signature)

        # The choice itself registered nothing.
        self.assert_nothing_registered()
        self.assert_no_ledger_activity()

        # Re-preview: the chosen reading is usable again, on its own evidence.
        chosen = _decisions(signed)[0]
        self.assertEqual(chosen.disposition, statement_register.DISPOSITION_NEW)
        self.assertNotEqual(chosen.reason_code, "same_bytes_different_mapping")

        # The rejected reading stays visible, held, and registers nothing.
        held = _decisions(inverted)[0]
        self.assertEqual(held.disposition, statement_register.DISPOSITION_REVIEW)
        self.assertEqual(held.reason_code, "interpretation_not_selected")
        self.assertEqual(held.creates_movement, False)
        self.assertIn(f"decision {decision.pk}", held.reason)
        self.assertIsNone(getattr(inverted.rows.get(), "movement", None))
        self.assertIsNone(getattr(inverted.rows.get(), "movement_source", None))

        held_page = self.client.get(
            reverse("statement_register_review", args=[inverted.pk]))
        self.assertContains(held_page, "Held rejected reading")
        self.assertContains(held_page, "Settled:")
        self.assertContains(held_page, "append-only")
        self.assertNotContains(held_page, "Use this mapping for these exact bytes")

        chosen_page = self.client.get(
            reverse("statement_register_review", args=[signed.pk]))
        self.assertContains(chosen_page, "Selected reading")
        self.assertNotContains(chosen_page, "Use this mapping for these exact bytes")

    def test_the_choice_is_refused_without_a_reason(self):
        signed, _ = self._pair()
        _, token = self._token(signed.pk)
        response = self._select(signed, token=token, reason="   ", follow=True)
        self.assertContains(response, "needs your reason in your own words")
        self.assertContains(response, "Nothing was recorded.")
        self.assertEqual(StatementInterpretationDecision.objects.count(), 0)
        self.assert_nothing_registered()
        self.assert_no_ledger_activity()

    def test_the_rejected_mapping_cannot_be_chosen_once_one_is_settled(self):
        signed, inverted = self._pair()
        self._select(signed, token=self._token(signed.pk)[1],
                     reason="this is the reading my bank actually means")
        self.assertEqual(StatementInterpretationDecision.objects.count(), 1)

        _, token = self._token(inverted.pk)
        response = self._select(inverted, token=token, follow=True,
                                reason="I would rather read it the other way")

        self.assertContains(response, "already stand under mapping")
        self.assertContains(response, "is refused")
        self.assertContains(response, "correction, not a second choice")
        self.assertContains(response, "Nothing was recorded.")
        decision = StatementInterpretationDecision.objects.get()
        self.assertEqual(decision.profile_id, signed.profile_id)
        self.assertEqual(_decisions(inverted)[0].reason_code,
                         "interpretation_not_selected")
        self.assert_nothing_registered()
        self.assert_no_ledger_activity()

    def test_a_second_choice_for_the_same_bytes_is_refused_even_on_the_same_page(self):
        signed, _ = self._pair()
        self._select(signed, token=self._token(signed.pk)[1],
                     reason="the bank means funds leaving")
        response = self._select(signed, token=self._token(signed.pk)[1],
                                reason="the same choice asked again")
        # Repeating the settled identity is not a second write: the recorded
        # decision is reported, and nothing new appears.
        self.assertContains(response, "already settled once")
        self.assertEqual(StatementInterpretationDecision.objects.count(), 1)
        self.assert_nothing_registered()

    # --- 3. registered bytes cannot be reinterpreted ---------------------------

    def test_bytes_registered_under_one_reading_can_only_be_settled_to_that_reading(self):
        signed = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B,
                        [dict(SIGNED_ROW)])
        self._confirm(signed.pk, token=self._token(signed.pk)[1])
        movement = StatementMovement.objects.get()
        self.assertEqual(movement.amount_cents, -12000)

        inverted = _stage(self.checking, INVERTED_MAPPING, "nov-alt.csv", FILE_B,
                          [dict(INVERTED_ROW)])
        self.assertEqual(_decisions(inverted)[0].reason_code,
                         "same_bytes_different_mapping")

        _, token = self._token(inverted.pk)
        refused = self._select(inverted, token=token, follow=True,
                               reason="read it as money received instead")
        self.assertContains(refused,
                            "already holds facts registered from these exact bytes "
                            "under another mapping")
        self.assertContains(refused, "correction path")
        self.assertContains(refused, "Nothing was recorded.")
        self.assertEqual(StatementInterpretationDecision.objects.count(), 0)

        # The reading those registered facts came from can be settled.
        settled = self._select(signed, token=self._token(signed.pk)[1], follow=True,
                               reason="the register already holds this reading")
        self.assertContains(settled, "are read under mapping")
        decision = StatementInterpretationDecision.objects.get()
        self.assertEqual(decision.profile_id, signed.profile_id)
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovement.objects.get().pk, movement.pk)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(_decisions(inverted)[0].reason_code,
                         "interpretation_not_selected")
        self.assert_no_ledger_activity()

    def test_bytes_whose_facts_came_from_two_readings_are_not_settled_by_a_choice(self):
        """Ambiguous legacy data: two mappings' evidence already stands on one file."""
        signed = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B,
                        [dict(SIGNED_ROW)])
        self._confirm(signed.pk, token=self._token(signed.pk)[1])
        movement = StatementMovement.objects.get()

        inverted = _stage(self.checking, INVERTED_MAPPING, "nov-alt.csv", FILE_B,
                          [dict(INVERTED_ROW)])
        # Legacy data, staged here directly: a provenance link made from the other
        # reading's row before anyone noticed the two mappings disagreed.
        StatementMovementSource.objects.create(
            movement=movement, source_row=inverted.rows.get(),
            kind=MOVEMENT_SOURCE_OWNER_DUPLICATE, actor="alex",
            reason="synthetic legacy link made from the other mapping's row")

        for target in (signed, inverted):
            _, token = self._token(target.pk)
            response = self._select(target, token=token, follow=True,
                                    reason="settle it my way")
            self.assertContains(response, "registered on this account under more "
                                          "than one mapping")
            self.assertContains(response, "Needs Review for the correction path")
            self.assertContains(response, "Nothing was recorded.")

        self.assertEqual(StatementInterpretationDecision.objects.count(), 0)
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 2)
        self.assertIsNone(getattr(inverted.rows.get(), "movement", None))
        self.assert_no_ledger_activity()

    # --- 4. invalid readings neither contaminate nor can be chosen -------------

    def test_a_reading_that_could_not_parse_the_file_neither_conflicts_nor_can_be_chosen(self):
        signed = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B,
                        [dict(SIGNED_ROW)])
        broken = _stage(
            self.checking, INVERTED_MAPPING, "nov-broken.csv", FILE_B,
            [{"statement_date": None, "amount_cents": -12000,
              "description": "Hardware",
              "errors": ["column 'debit' is not in this file's header"]}],
            file_errors=["the declared delimiter ';' does not appear in this file"])

        # A failed staging is recorded history, not a competing interpretation:
        # the valid import is not pushed into Needs Review by it.
        self.assertEqual(_decisions(signed)[0].disposition,
                         statement_register.DISPOSITION_NEW)
        page = self.client.get(reverse("statement_register_review", args=[signed.pk]))
        self.assertNotContains(page, "Use this mapping for these exact bytes")

        inverted = _stage(self.checking, INVERTED_MAPPING, "nov-alt.csv", FILE_B,
                          [dict(INVERTED_ROW)])
        _, token = self._token(broken.pk)
        refused = self._select(broken, token=token, follow=True,
                               reason="use the mapping that failed to read it")
        self.assertContains(refused, "could not read this file")
        self.assertContains(refused, "cannot be chosen to settle a conflict")
        self.assertContains(refused, "Nothing was recorded.")
        self.assertEqual(StatementInterpretationDecision.objects.count(), 0)

        # The real conflict between the two effective readings is still settleable.
        settled = self._select(signed, token=self._token(signed.pk)[1], follow=True,
                               reason="the signed reading matches my bank")
        self.assertContains(settled, "are read under mapping")
        decision = StatementInterpretationDecision.objects.get()
        self.assertEqual(decision.profile_id, signed.profile_id)
        self.assertEqual(_decisions(signed)[0].disposition,
                         statement_register.DISPOSITION_NEW)
        self.assertEqual(_decisions(inverted)[0].reason_code,
                         "interpretation_not_selected")
        self.assertEqual(_decisions(broken)[0].disposition,
                         statement_register.DISPOSITION_INVALID)
        self.assert_nothing_registered()
        self.assert_no_ledger_activity()

    def test_another_accounts_mapping_neither_conflicts_nor_can_be_selected(self):
        signed = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B,
                        [dict(SIGNED_ROW)])
        on_card = _stage(self.card, INVERTED_MAPPING, "card.csv", FILE_B,
                         [dict(INVERTED_ROW)])

        # Same bytes, different account: mappings are never shared, so there is
        # no conflict here to settle and no choice offered.
        self.assertEqual(_decisions(signed)[0].disposition,
                         statement_register.DISPOSITION_NEW)
        page, token = self._token(signed.pk)
        self.assertNotContains(page, "Use this mapping for these exact bytes")

        forged = self._select(signed, token=token, follow=True,
                              reason="use the card account's mapping",
                              profile_id=on_card.profile_id)
        self.assertContains(forged, "not the mapping this page reviews")
        self.assertContains(forged, "Nothing was recorded.")
        self.assertEqual(StatementInterpretationDecision.objects.count(), 0)
        self.assert_nothing_registered()
        self.assert_no_ledger_activity()

    # --- 5. the choice is bound to the plan the owner reviewed -----------------

    def test_a_choice_bound_to_a_superseded_preview_is_refused_as_stale(self):
        signed, inverted = self._pair()
        _, token = self._token(inverted.pk)

        # While this page was open, the other reading's row was registered.
        _register(signed.rows.get())

        response = self._select(inverted, token=token, follow=True,
                                reason="read it as money received")
        self.assertContains(response, "no longer previews as the plan this choice "
                                      "was asked to settle")
        self.assertContains(response, "The fresh preview is shown below.")
        self.assertEqual(StatementInterpretationDecision.objects.count(), 0)
        # The competing registration is what stands; the refusal wrote nothing.
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assert_no_ledger_activity()

    # --- 6. the recorded decision is append-only -------------------------------

    def test_a_recorded_mapping_decision_cannot_be_edited_or_deleted(self):
        signed, _ = self._pair()
        self._select(signed, token=self._token(signed.pk)[1],
                     reason="the signed reading matches my bank")
        decision = StatementInterpretationDecision.objects.get()

        with self.assertRaises(DatabaseError) as changed:
            with transaction.atomic():
                StatementInterpretationDecision.objects.filter(
                    pk=decision.pk).update(reason="rewritten after the fact")
        self.assertIn("immutable", str(changed.exception))

        with self.assertRaises(DatabaseError) as removed:
            with transaction.atomic():
                StatementInterpretationDecision.objects.filter(
                    pk=decision.pk).delete()
        self.assertIn("cannot be deleted", str(removed.exception))

        still = StatementInterpretationDecision.objects.get(pk=decision.pk)
        self.assertEqual(still.reason, "the signed reading matches my bank")
        self.assertEqual(still.profile_id, signed.profile_id)
        self.assert_nothing_registered()
