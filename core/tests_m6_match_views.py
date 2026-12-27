"""M6-003 (UI half): the guided movement match/pairing page.

Covered here: the real route (login-protected, CSRF-protected, linked from the
account register); GET and both preview submits are read-only and show the
movement's identity, exact cents, source-row lineage, candidate states and
supported pairings with both original statement dates; the confirm submits
succeed end to end for one existing-event match and one paired transfer
(card settlement posting asset/liability lines only, both sides claimed);
the exact same token confirmed twice replays the recorded outcome; stale,
forged, foreign-movement, wrong-action, wrong-actor and blank-reason
confirmations are refused with nothing written; a blocked choice and a
business-account-to-personal-card pairing are never offered or applied. The
supported pairing list is paged in a fixed order, so when more candidates are
supported than one page shows every one of them is reachable and previewable
from its own page, the page the owner chose survives a preview or a refused
confirmation, and that page stays plain display state that never enters a
signed confirmation token. A candidate set too large to judge in one pass is
paged just as correctly: it reads only the window the page shows, still reaches
every candidate exactly once, and claims no total it did not actually count.

Synthetic fixtures only, reused from ``core.tests_m6_statement_match``; the
services themselves are tested in the service slices, not re-tested here.
"""
from __future__ import annotations

import re
from datetime import date, timedelta

from django.contrib.auth.models import User
from django.core import signing
from django.urls import reverse

from core.models import (
    EvidenceLink,
    JournalLine,
    MOVEMENT_RESOLUTION_EXISTING,
    MOVEMENT_RESOLUTION_TRANSFER,
    PostingRecord,
    RESOLUTION_SIDE_IN,
    RESOLUTION_SIDE_OUT,
    StatementMovementResolution,
)
from core.statement_match_views import (
    PAIRING_CANDIDATES_PER_PAGE,
    PAIRING_CANDIDATES_SCAN_CAP,
    PREVIEW_SIGNER_SALT,
)
from core.tests_m6_statement_match import STATEMENT_DATE, MatchTestBase

SETTLEMENT_DATE = "2026-11-04"
IN_STATEMENT_DATE = date(2026, 11, 3)


class MatchViewTestBase(MatchTestBase):
    """The accepted synthetic book, plus a signed-in owner and the real client."""

    def setUp(self):
        super().setUp()
        self.owner = User.objects.create_user("synthetic-owner", password="synthetic")
        self.client.force_login(self.owner)

    # --- request helpers ------------------------------------------------------
    def url(self, movement):
        return reverse("statement_match", args=[movement.pk])

    def page(self, movement, data=None):
        if data is None:
            return self.client.get(self.url(movement))
        return self.client.post(self.url(movement), data)

    def body(self, response):
        return response.content.decode("utf-8")

    def preview_existing(self, movement, candidate):
        return self.page(movement, {
            "action": "preview_existing",
            "candidate_kind": candidate.kind,
            "candidate_source": str(candidate.source_id),
        })

    def preview_transfer(self, movement, other, settlement=SETTLEMENT_DATE):
        data = {"action": "preview_transfer", "pair_with": str(other.pk)}
        if settlement is not None:
            data["settlement_date"] = settlement
        return self.page(movement, data)

    def token_of(self, response):
        found = re.search(r'name="token" value="([^"]+)"', self.body(response))
        assert found, "the previewed page must carry one signed confirmation token"
        return found.group(1)

    def confirm(self, movement, token, *, action="confirm_existing",
                reason="This statement row is the event I already recorded."):
        return self.page(movement, {"action": action, "token": token,
                                    "reason": reason})

    def resolution_count(self):
        return StatementMovementResolution.objects.count()


# ---------------------------------------------------------------------------
# The route itself: who may reach it, and what a plain visit does
# ---------------------------------------------------------------------------

class MatchViewAccessTests(MatchViewTestBase):
    def test_anonymous_get_and_post_are_redirected_to_login(self):
        movement = self.movement(self.bank, 15000)
        self.client.logout()
        response = self.client.get(self.url(movement))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/"))
        response = self.client.post(self.url(movement), {
            "action": "preview_existing", "candidate_kind": "client_payment",
            "candidate_source": "1"})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/"))
        self.assertEqual(self.resolution_count(), 0)

    def test_post_without_csrf_is_refused(self):
        movement = self.movement(self.bank, 15000)
        strict = self.client_class(enforce_csrf_checks=True)
        response = strict.post(self.url(movement), {
            "action": "preview_existing", "candidate_kind": "client_payment",
            "candidate_source": "1"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.resolution_count(), 0)

    def test_get_is_read_only_and_shows_identity_lineage_and_candidates(self):
        movement = self.movement(self.bank, 15000, description="Consulting deposit")
        payment = self.receipt(self.bank, 15000)
        before = self.ledger_counts()
        response = self.page(movement)
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        # identity: account with its balance direction, exact cents, description
        self.assertIn("Business checking", body)
        self.assertIn("$150.00 (15000 cents, USD)", body)
        self.assertIn("funds held", body)
        self.assertIn("Consulting deposit", body)
        # source-row lineage links back to the import and file
        self.assertIn("original row", body)
        self.assertIn(f"row {movement.original_row_id}", body)
        self.assertIn("synthetic.csv", body)
        # the recorded client payment is listed as a ready candidate
        self.assertIn("Client payment", body)
        self.assertIn(f"source id {payment.pk}", body)
        self.assertIn('class="badge">ready<', body)
        self.assertIn("Preview this match", body)
        # read-only: nothing was written
        self.assertEqual(self.resolution_count(), 0)
        self.assertEqual(EvidenceLink.objects.filter(kind="csv_row").count(), 0)
        self.assertEqual(self.ledger_counts(), before)

    def test_register_page_links_every_movement_to_the_match_page(self):
        movement = self.movement(self.bank, 15000)
        response = self.client.get(
            reverse("account_register", args=[self.bank.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertIn(f"/statements/movements/{movement.pk}/match/",
                      self.body(response))


# ---------------------------------------------------------------------------
# The existing-event flow: preview -> confirm -> replay, and every refusal
# ---------------------------------------------------------------------------

class ExistingMatchFlowTests(MatchViewTestBase):
    def setUp(self):
        super().setUp()
        self.mv = self.movement(self.bank, 15000)
        self.payment = self.receipt(self.bank, 15000)
        self.candidate = self.candidate_for(
            self.mv, self.payment.pk, source_kind="client_payment")

    def test_preview_is_read_only_and_binds_the_shown_facts(self):
        before = self.ledger_counts()
        response = self.preview_existing(self.mv, self.candidate)
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("Reviewed preview", body)
        self.assertIn("Match movement", body)
        self.assertIn(self.candidate.event_key, body)
        self.assertIn("Client payment", body)
        self.assertIn("$150.00", body)
        self.assertIn("Review digest", body)
        self.token_of(response)  # exactly one signed token was issued
        self.assertEqual(self.resolution_count(), 0)
        self.assertEqual(self.ledger_counts(), before)

    def test_confirm_links_statement_rows_and_writes_no_new_ledger_rows(self):
        before = self.ledger_counts()
        token = self.token_of(self.preview_existing(self.mv, self.candidate))
        response = self.confirm(self.mv, token)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Match confirmed", self.body(response))
        claim = StatementMovementResolution.objects.get(movement=self.mv)
        self.assertEqual(claim.kind, MOVEMENT_RESOLUTION_EXISTING)
        self.assertEqual(claim.side, "single")
        self.assertEqual(claim.actor, "synthetic-owner")
        # the statement-row evidence this confirmation appended (the receipt's
        # own posting evidence is a different kind and stays untouched)
        links = EvidenceLink.objects.filter(posting_record=claim.posting,
                                            kind="csv_row")
        self.assertEqual(
            sorted(int(link.ref) for link in links),
            [self.mv.original_row_id])
        # the invariant: an evidence-only confirmation touched no ledger row
        after = self.ledger_counts()
        for key in ("entries", "lines", "postings", "period", "captures",
                    "corrections", "refunds", "movements", "sources"):
            self.assertEqual(after[key], before[key], key)

    def test_every_accepted_occurrence_of_the_movement_is_attached(self):
        duplicate = self.occurrence(self.mv)
        token = self.token_of(self.preview_existing(self.mv, self.candidate))
        response = self.confirm(self.mv, token)
        self.assertIn("Match confirmed", self.body(response))
        claim = StatementMovementResolution.objects.get(movement=self.mv)
        refs = sorted(int(link.ref) for link in
                      EvidenceLink.objects.filter(posting_record=claim.posting,
                                                  kind="csv_row"))
        self.assertEqual(refs, sorted([self.mv.original_row_id, duplicate.pk]))

    def test_exact_replay_returns_the_recorded_claim_and_applies_nothing_again(self):
        before_links = None
        token = self.token_of(self.preview_existing(self.mv, self.candidate))
        self.confirm(self.mv, token)
        claim = StatementMovementResolution.objects.get(movement=self.mv)
        before_links = EvidenceLink.objects.filter(
            posting_record_id=claim.posting_id).count()
        response = self.confirm(self.mv, token)  # same token, same reason
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("Match already recorded", body)
        self.assertIn("replayed", body)
        self.assertEqual(self.resolution_count(), 1)
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=claim.posting_id).count(), before_links)

    def test_blank_reason_is_refused_and_the_reviewed_preview_is_kept(self):
        token = self.token_of(self.preview_existing(self.mv, self.candidate))
        response = self.confirm(self.mv, token, reason="   ")
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("needs a reason", body)
        self.assertIn("Reviewed preview", body)  # the same facts, unchanged
        self.assertIn(self.candidate.event_key, body)
        self.assertEqual(self.resolution_count(), 0)

    def test_a_choice_that_is_not_a_supported_candidate_is_refused(self):
        response = self.page(self.mv, {
            "action": "preview_existing", "candidate_kind": "client_payment",
            "candidate_source": str(self.payment.pk + 10_000)})
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("No match preview was shown", body)
        self.assertNotIn('name="token"', body)  # a refusal issues no confirmation token
        self.assertEqual(self.resolution_count(), 0)

    def test_a_preview_made_stale_by_new_facts_is_refused_and_relisted(self):
        token = self.token_of(self.preview_existing(self.mv, self.candidate))
        self.receipt(self.bank, 15000)  # a new agreeing event changes the preview
        response = self.confirm(self.mv, token)
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("Nothing was confirmed", body)
        self.assertIn("no longer previews", body)
        self.assertNotIn('name="token"', body)
        self.assertEqual(self.resolution_count(), 0)

    def test_a_token_signed_with_another_pages_salt_is_refused(self):
        forged = signing.dumps(
            {"v": 1, "action": "confirm_existing", "movement_id": self.mv.pk,
             "actor": "synthetic-owner", "request_uuid": "0" * 32,
             "digest": "0" * 64, "kind": MOVEMENT_RESOLUTION_EXISTING,
             "source_id": self.payment.pk, "source_kind": "client_payment"},
            salt="core.statement_register_views.m6-002")
        response = self.confirm(self.mv, forged)
        self.assertIn("not signed by this match page", self.body(response))
        self.assertEqual(self.resolution_count(), 0)

    def test_a_token_issued_for_another_movement_is_refused(self):
        other = self.movement(self.bank, 9000, description="Other deposit")
        other_payment = self.receipt(self.bank, 9000)
        other_candidate = self.candidate_for(
            other, other_payment.pk, source_kind="client_payment")
        foreign_token = self.token_of(self.preview_existing(other, other_candidate))
        response = self.confirm(self.mv, foreign_token)
        self.assertIn("different movement", self.body(response))
        self.assertEqual(
            StatementMovementResolution.objects.filter(movement=self.mv).count(), 0)

    def test_a_token_issued_for_the_other_action_is_refused(self):
        token = self.token_of(self.preview_existing(self.mv, self.candidate))
        response = self.confirm(self.mv, token, action="confirm_transfer")
        self.assertIn("different action", self.body(response))
        self.assertEqual(self.resolution_count(), 0)

    def test_a_token_issued_for_another_actor_is_refused(self):
        token = self.token_of(self.preview_existing(self.mv, self.candidate))
        intruder = User.objects.create_user("intruder", password="synthetic")
        self.client.force_login(intruder)
        response = self.confirm(self.mv, token)
        self.assertIn("different actor", self.body(response))
        self.assertEqual(self.resolution_count(), 0)

    def test_a_resolved_movement_shows_its_claim_and_offers_no_action(self):
        self.confirm(self.mv,
                     self.token_of(self.preview_existing(self.mv, self.candidate)))
        response = self.page(self.mv)
        body = self.body(response)
        self.assertIn("Already resolved", body)
        self.assertIn(str(self.candidate.event_key), body)
        self.assertNotIn("Preview this match", body)
        self.assertNotIn("Preview this pairing", body)


# ---------------------------------------------------------------------------
# The paired-transfer flow: listing, preview, confirm, replay, refusals
# ---------------------------------------------------------------------------

class TransferFlowTests(MatchViewTestBase):
    def setUp(self):
        super().setUp()
        # A business card payment: money leaves checking and lowers what the
        # card owes — the two register sides of one settlement.
        self.out = self.movement(self.bank, -4000, description="Card payment")
        self.inn = self.movement(self.card, -4000, on=IN_STATEMENT_DATE,
                                 description="Payment received")

    def event_key(self):
        lo, hi = sorted([self.out.pk, self.inn.pk])
        return f"evt-transfer-{lo}-{hi}"

    def test_supported_pairing_is_listed_with_its_mapping(self):
        response = self.page(self.out)
        body = self.body(response)
        self.assertIn("Preview this pairing", body)
        self.assertIn("Card settlement", body)
        self.assertIn(f'name="pair_with" value="{self.inn.pk}"', body)
        self.assertIn("enters its account", body)  # the card payment side

    def test_business_money_to_a_personal_card_is_never_offered(self):
        personal = self.movement(self.personal_card, -4000, on=IN_STATEMENT_DATE,
                                 description="Personal card payment")
        body = self.body(self.page(personal))
        self.assertNotIn("Preview this pairing", body)
        self.assertIn("No other registered movement currently pairs", body)

    def test_settlement_date_is_asked_and_never_taken_from_a_statement_date(self):
        response = self.preview_transfer(self.out, self.inn, settlement=None)
        body = self.body(response)
        self.assertIn("needs the settlement date you reviewed", body)
        self.assertNotIn('name="token"', body)
        self.assertEqual(self.resolution_count(), 0)

    def test_pairing_preview_preserves_both_statement_dates_and_writes_nothing(self):
        before = self.ledger_counts()
        response = self.preview_transfer(self.out, self.inn)
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("Reviewed preview", body)
        self.assertIn(f"Pair movement {self.out.pk}", body)
        # both original statement dates stay visible beside the named settlement
        self.assertIn(str(STATEMENT_DATE), body)
        self.assertIn(str(IN_STATEMENT_DATE), body)
        self.assertIn(SETTLEMENT_DATE, body)
        self.assertIn("both original statement dates", body)
        self.assertIn("2026-11-04", body)
        self.assertIn("4000 cents", body)
        self.assertIn("(card settlement)", body)  # the settlement lines are spelled out
        self.token_of(response)
        self.assertEqual(self.resolution_count(), 0)
        self.assertEqual(self.ledger_counts(), before)

    def test_confirm_pairs_posts_one_settlement_and_claims_both_sides(self):
        before = self.ledger_counts()
        token = self.token_of(self.preview_transfer(self.out, self.inn))
        response = self.confirm(self.out, token, action="confirm_transfer",
                                reason="The checking row and the card row are one payment.")
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("Pairing confirmed", body)
        claims = list(StatementMovementResolution.objects.filter(
            movement__in=[self.out, self.inn]).order_by("side"))
        self.assertEqual([claim.kind for claim in claims],
                         [MOVEMENT_RESOLUTION_TRANSFER] * 2)
        self.assertEqual([claim.side for claim in claims],
                         [RESOLUTION_SIDE_IN, RESOLUTION_SIDE_OUT])
        posting = PostingRecord.objects.get(event_key=self.event_key(), revision=1)
        lines = list(JournalLine.objects.filter(entry_id=posting.entry_id))
        self.assertEqual(len(lines), 2)
        # rule 3: an asset/liability settlement never touches income or expense
        for line in lines:
            self.assertFalse(line.account.code.startswith(("4", "5")),
                             line.account.code)
        # both register sides' statement rows are linked as evidence
        self.assertEqual(EvidenceLink.objects.filter(
            posting_record_id=posting.id, kind="csv_row").count(), 2)
        after = self.ledger_counts()
        self.assertEqual(after["movements"], before["movements"])
        self.assertEqual(after["sources"], before["sources"])
        self.assertEqual(after["payments"], before["payments"])
        self.assertEqual(after["captures"], before["captures"])

    def test_transfer_replay_returns_the_recorded_settlement(self):
        token = self.token_of(self.preview_transfer(self.out, self.inn))
        self.confirm(self.out, token, action="confirm_transfer",
                     reason="The checking row and the card row are one payment.")
        before = self.ledger_counts()
        response = self.confirm(self.out, token, action="confirm_transfer",
                                reason="The checking row and the card row are one payment.")
        body = self.body(response)
        self.assertIn("Pairing already recorded", body)
        self.assertIn("replayed", body)
        self.assertEqual(self.resolution_count(), 2)
        self.assertEqual(self.ledger_counts(), before)

    def test_a_transfer_token_cannot_confirm_an_existing_match(self):
        token = self.token_of(self.preview_transfer(self.out, self.inn))
        response = self.confirm(self.out, token, action="confirm_existing")
        self.assertIn("different action", self.body(response))
        self.assertEqual(self.resolution_count(), 0)

    def test_a_transfer_confirmation_with_a_blank_reason_is_refused(self):
        token = self.token_of(self.preview_transfer(self.out, self.inn))
        response = self.confirm(self.out, token, action="confirm_transfer",
                                reason="")
        body = self.body(response)
        self.assertIn("needs a reason", body)
        self.assertIn("Reviewed preview", body)
        self.assertEqual(self.resolution_count(), 0)


# ---------------------------------------------------------------------------
# Pairing candidates beyond the first page: every one reachable, in a fixed
# order, with the chosen page surviving a preview or a refused confirmation
# ---------------------------------------------------------------------------

#: More supported pairings than one page shows.
CANDIDATE_COUNT = PAIRING_CANDIDATES_PER_PAGE + 5
#: More equal-amount candidates than one pairing scan is asked to judge in a
#: single pass (see PAIRING_CANDIDATES_SCAN_CAP in the view).
PROBE_CANDIDATE_COUNT = PAIRING_CANDIDATES_SCAN_CAP + 5


def pair_ids(body):
    """The candidate movements the rendered page actually offers, in order."""
    return [int(pk) for pk in re.findall(r'name="pair_with" value="(\d+)"', body)]


class PairingPaginationTests(MatchViewTestBase):
    """One movement whose supported pairings do not fit on a single page."""

    page_size = PAIRING_CANDIDATES_PER_PAGE

    def setUp(self):
        super().setUp()
        self.out = self.movement(self.bank, -4000, description="Card payment")
        # Every candidate lowers what the business card owes, so the transfer
        # service projects each one as the entering side of a card settlement.
        # Their statement dates run opposite to the order they were created in,
        # so the listing order has to come from the page, not from insertion.
        self.candidates = [
            self.movement(self.card, -4000,
                          on=date(2026, 10, 26) - timedelta(days=index),
                          description=f"Card credit {index + 1}")
            for index in range(CANDIDATE_COUNT)]
        self.ordered = sorted(self.candidates,
                              key=lambda movement: (movement.statement_date, movement.pk))
        # Neither of these is a supported pairing, on this page or any other:
        # business money reaching a personal card is refused, and a movement
        # that raises what a card owes is spending, never a sending side.
        self.blocked = self.movement(self.personal_card, -4000,
                                     description="Personal card payment")
        self.charge = self.movement(self.personal_card, 4000,
                                    description="Personal card charge")

    # --- helpers ---------------------------------------------------------------
    def pair_ids(self, body):
        return pair_ids(body)

    def get_page(self, number):
        return self.client.get(self.url(self.out) + f"?page={number}")

    def second_page_ids(self):
        return [movement.pk for movement in self.ordered[self.page_size:]]

    def preview_from_second_page(self, candidate):
        return self.page(self.out, {
            "action": "preview_transfer", "pair_with": str(candidate.pk),
            "settlement_date": SETTLEMENT_DATE, "pair_page": "2"})

    def confirm_from_second_page(self, token, *, reason):
        return self.page(self.out, {"action": "confirm_transfer", "token": token,
                                    "reason": reason, "pair_page": "2"})

    # --- the listing itself ----------------------------------------------------
    def test_the_first_page_lists_its_own_candidates_and_links_to_the_rest(self):
        before = self.ledger_counts()
        body = self.body(self.page(self.out))
        self.assertEqual(self.pair_ids(body),
                         [movement.pk for movement in self.ordered[:self.page_size]])
        self.assertIn("Next pairings", body)
        self.assertIn('href="?page=2"', body)
        self.assertNotIn("Previous pairings", body)
        self.assertIn(f"Page 1 of 2 · {CANDIDATE_COUNT} supported pairings", body)
        # a candidate that belongs to the next page is not offered on this one
        self.assertNotIn(f'name="pair_with" value="{self.second_page_ids()[0]}"', body)
        self.assertEqual(self.resolution_count(), 0)
        self.assertEqual(self.ledger_counts(), before)

    def test_the_next_page_lists_the_candidates_the_first_page_omits(self):
        body = self.body(self.get_page(2))
        self.assertEqual(self.pair_ids(body), self.second_page_ids())
        self.assertIn("Previous pairings", body)
        self.assertIn('href="?page=1"', body)
        self.assertNotIn("Next pairings", body)
        self.assertIn(f"Page 2 of 2 · {CANDIDATE_COUNT} supported pairings", body)
        self.assertEqual(self.resolution_count(), 0)

    def test_every_supported_candidate_is_reachable_and_listed_exactly_once(self):
        seen = []
        page = 1
        while page <= 10:  # bounded walk: the links must end on their own
            body = self.body(self.get_page(page))
            seen.extend(self.pair_ids(body))
            if f'href="?page={page + 1}"' not in body:
                break
            page += 1
        self.assertEqual(sorted(seen), sorted(movement.pk for movement in self.candidates))
        self.assertEqual(len(seen), len(set(seen)))
        # paging changes nothing about what is offered: an unsupported pairing is
        # absent from every page, exactly as it was absent from the first one.
        self.assertNotIn(self.blocked.pk, seen)
        self.assertNotIn(self.charge.pk, seen)

    def test_an_unusable_page_number_falls_back_to_the_first_page(self):
        first_page = [movement.pk for movement in self.ordered[:self.page_size]]
        for raw in ("", "0", "-3", "not-a-page"):
            self.assertEqual(self.pair_ids(self.body(self.get_page(raw))), first_page, raw)

    def test_a_page_past_the_end_shows_the_last_page_that_has_pairings(self):
        body = self.body(self.get_page(9))
        self.assertIn("no longer holds pairings", body)
        self.assertIn(f"Page 2 of 2 · {CANDIDATE_COUNT} supported pairings", body)
        self.assertEqual(self.pair_ids(body), self.second_page_ids())
        self.assertEqual(self.resolution_count(), 0)

    # --- pairing a candidate that only a later page shows ----------------------
    def test_a_candidate_only_the_second_page_lists_can_be_previewed_there(self):
        pick = self.ordered[self.page_size + 1]
        before = self.ledger_counts()
        response = self.preview_from_second_page(pick)
        self.assertEqual(response.status_code, 200)
        body = self.body(response)
        self.assertIn("Reviewed preview", body)
        self.assertIn(f"Pair movement {self.out.pk}", body)
        self.assertIn(SETTLEMENT_DATE, body)
        self.assertIn(str(pick.statement_date), body)  # its own statement date stays shown
        self.token_of(response)
        # the listing under the preview is still the second page, not the first
        self.assertIn(f'name="pair_with" value="{pick.pk}"', body)
        self.assertNotIn(f'name="pair_with" value="{self.ordered[0].pk}"', body)
        self.assertIn("Page 2 of 2", body)
        # the page travels with the confirm form as plain display state
        self.assertIn('name="pair_page" value="2"', body)
        self.assertEqual(self.resolution_count(), 0)
        self.assertEqual(self.ledger_counts(), before)

    def test_a_refused_confirmation_keeps_the_preview_and_the_second_page(self):
        pick = self.ordered[self.page_size]
        token = self.token_of(self.preview_from_second_page(pick))
        body = self.body(self.confirm_from_second_page(token, reason="   "))
        self.assertIn("needs a reason", body)
        self.assertIn("Reviewed preview", body)
        self.assertIn(f'name="pair_with" value="{pick.pk}"', body)
        self.assertNotIn(f'name="pair_with" value="{self.ordered[0].pk}"', body)
        self.assertEqual(self.resolution_count(), 0)

    def test_a_candidate_only_reachable_on_the_second_page_pairs_end_to_end(self):
        pick = self.ordered[self.page_size]
        token = self.token_of(self.preview_from_second_page(pick))
        body = self.body(self.confirm_from_second_page(
            token, reason="The checking row and this card row are one payment."))
        self.assertIn("Pairing confirmed", body)
        claims = list(StatementMovementResolution.objects.filter(
            movement__in=[self.out, pick]).order_by("side"))
        self.assertEqual([claim.kind for claim in claims],
                         [MOVEMENT_RESOLUTION_TRANSFER] * 2)
        self.assertEqual([claim.side for claim in claims],
                         [RESOLUTION_SIDE_IN, RESOLUTION_SIDE_OUT])
        lo, hi = sorted([self.out.pk, pick.pk])
        posting = PostingRecord.objects.get(event_key=f"evt-transfer-{lo}-{hi}", revision=1)
        lines = list(JournalLine.objects.filter(entry_id=posting.entry_id))
        self.assertEqual(len(lines), 2)
        for line in lines:  # rule 3: a settlement never touches income or expense
            self.assertFalse(line.account.code.startswith(("4", "5")), line.account.code)
        self.assertEqual(self.resolution_count(), 2)
        # the movement now has its one claim, so pairing offers nothing further
        self.assertIn("Already resolved", body)
        self.assertNotIn("Preview this pairing", body)

    def test_the_pairing_page_never_enters_the_signed_confirmation_token(self):
        pick = self.ordered[self.page_size]
        token = self.token_of(self.preview_from_second_page(pick))
        payload = signing.loads(token, salt=PREVIEW_SIGNER_SALT)
        self.assertNotIn("pair_page", payload)
        self.assertNotIn("page", payload)
        self.assertEqual(payload["action"], "confirm_transfer")
        self.assertEqual(payload["movement_id"], self.out.pk)
        self.assertEqual(sorted([payload["first_movement_id"], payload["second_movement_id"]]),
                         sorted([self.out.pk, pick.pk]))
        # a submitted page number changes what is displayed, never what is posted
        body = self.body(self.page(self.out, {
            "action": "confirm_transfer", "token": token,
            "reason": "The checking row and this card row are one payment.",
            "pair_page": "999"}))
        self.assertIn("Pairing confirmed", body)
        self.assertEqual(self.resolution_count(), 2)


# ---------------------------------------------------------------------------
# A register holding more equal-amount movements than one pairing scan is asked
# to judge: the page still walks every candidate, but it reads only as far as
# the page it shows and claims no total it did not count
# ---------------------------------------------------------------------------


class PairingProbeTests(MatchViewTestBase):
    """More matching movements than PAIRING_CANDIDATES_SCAN_CAP, so the listing
    has to page by probing rather than by counting every candidate."""

    page_size = PAIRING_CANDIDATES_PER_PAGE
    last_page = (PROBE_CANDIDATE_COUNT + PAIRING_CANDIDATES_PER_PAGE - 1) \
        // PAIRING_CANDIDATES_PER_PAGE

    def setUp(self):
        super().setUp()
        self.out = self.movement(self.bank, -4000, description="Card payment")
        self.candidates = [
            self.movement(self.card, -4000,
                          on=date(2026, 10, 26) - timedelta(days=index),
                          description=f"Card credit {index + 1}")
            for index in range(PROBE_CANDIDATE_COUNT)]
        self.ordered = sorted(self.candidates,
                              key=lambda movement: (movement.statement_date, movement.pk))

    def get_page(self, number):
        return self.client.get(self.url(self.out) + f"?page={number}")

    def test_the_first_page_of_a_large_candidate_set_reads_only_its_own_window(self):
        before = self.ledger_counts()
        body = self.body(self.get_page(1))
        self.assertEqual(pair_ids(body),
                         [movement.pk for movement in self.ordered[:self.page_size]])
        # the page knows a further page exists; it does not claim a total it did
        # not count, because it stopped as soon as its own window was filled
        self.assertIn("with more on the next page", body)
        self.assertNotIn(f"{PROBE_CANDIDATE_COUNT} supported pairings", body)
        self.assertNotIn("Page 1 of", body)
        self.assertIn("Next pairings", body)
        self.assertEqual(self.resolution_count(), 0)
        self.assertEqual(self.ledger_counts(), before)

    def test_a_later_page_of_a_large_candidate_set_reads_only_its_own_window(self):
        body = self.body(self.get_page(2))
        self.assertEqual(pair_ids(body),
                         [movement.pk for movement in
                          self.ordered[self.page_size:self.page_size * 2]])
        self.assertIn("Previous pairings", body)
        self.assertIn("Next pairings", body)
        self.assertIn("with more on the next page", body)
        self.assertEqual(self.resolution_count(), 0)

    def test_every_candidate_of_a_large_set_is_reachable_and_listed_once(self):
        seen = []
        page = 1
        while page <= self.last_page:
            body = self.body(self.get_page(page))
            seen.extend(pair_ids(body))
            if f'href="?page={page + 1}"' not in body:
                break
            page += 1
        self.assertEqual(sorted(seen), sorted(movement.pk for movement in self.candidates))
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(page, self.last_page)

    def test_a_page_past_a_large_candidate_set_ends_on_the_page_that_has_pairings(self):
        body = self.body(self.get_page(self.last_page + 4))
        self.assertIn("no longer holds pairings", body)
        # an exact total appears only once the scan really reached the end
        self.assertIn(f"Page {self.last_page} of {self.last_page}"
                      f" · {PROBE_CANDIDATE_COUNT} supported pairings", body)
        self.assertEqual(pair_ids(body),
                         [movement.pk for movement in
                          self.ordered[self.page_size * (self.last_page - 1):]])
        self.assertNotIn("Next pairings", body)
        self.assertEqual(self.resolution_count(), 0)

    def test_a_candidate_only_the_last_page_of_a_large_set_can_be_previewed_there(self):
        pick = self.ordered[-1]
        before = self.ledger_counts()
        response = self.page(self.out, {
            "action": "preview_transfer", "pair_with": str(pick.pk),
            "settlement_date": SETTLEMENT_DATE, "pair_page": str(self.last_page)})
        body = self.body(response)
        self.assertIn("Reviewed preview", body)
        self.assertIn(SETTLEMENT_DATE, body)
        self.token_of(response)
        # the listing under the preview is still the last page, and its exact count
        self.assertIn(f'name="pair_with" value="{pick.pk}"', body)
        self.assertIn(f'name="pair_page" value="{self.last_page}"', body)
        self.assertIn(f"Page {self.last_page} of {self.last_page}", body)
        self.assertNotIn(f'name="pair_with" value="{self.ordered[0].pk}"', body)
        self.assertEqual(self.resolution_count(), 0)
        self.assertEqual(self.ledger_counts(), before)
