"""M4-005 extended review U1/U2/U4: preview provenance and exact preview effects.

Controlling documents: ``data/orchestration/m3-review/nov24-opening-preview-review-dispatch.txt``
(findings U1, U2, U4), M4_005_TICKET.md (the preview shows the exact effect and
records nothing; only the confirmation posts), M0_CUTOVER_CONTRACT.md (a verified
statement closing balance, its date, reviewer and source; explicit linked reversal
and new opening entries), M0_POSTING_RULES.md (an economic event posts once; a
balance is never income), M0_TECHNICAL_PLAN.md (exact integer cents), and
M0_ACCEPTANCE.md (a refusal leaves no partial state).

What is proven here is the accounting invariant behind the preview, not the page:

* U1 — a preview identity is a server signature bound to the actor and to every
  fact that determines what the confirmation would post (account ownership, type,
  currency, ledger link, the current checkpoint, and the fingerprint of the
  read-only domain plan). A forged, edited, truncated, foreign or stale token is
  refused, and the domain command re-checks the same identity inside its own
  serialized write transaction, so a refusal leaves nothing partial.
* U2 — the preview's effect list *is* the domain plan the command enforces: the
  exact reversal of the checkpoint being replaced, what stands in its place, every
  bridge removal or relocation and every superseded carry-end move, each with its
  own date, amounts and evidence link. A verified positive balance becoming a
  verified zero balance promises real mirrored reversal lines, never "no journal
  entry", and the promised lines match the entries actually posted.
* U4 — an opening recorded before the canonical ``opening_checkpoint`` evidence
  reference existed resolves through the same current-checkpoint read, so the
  guided page offers the explicit reanchor instead of a duplicate first-revision
  entry.

The preview and every read path write nothing, including on a book whose chart has
not been set up yet. Synthetic data only.
"""

import datetime
import re

from django.contrib.auth.models import User
from django.core import signing
from django.test import Client, TestCase
from django.urls import reverse

from core import cutover_views
from core import ledger, ledger_cutover as cv, posting
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    EvidenceLink,
    FinancialAccount,
    JournalEntry,
    JournalLine,
    LedgerAccount,
    OWNERSHIP_BUSINESS,
    OWNERSHIP_PERSONAL,
    PeriodImpact,
    PostingRecord,
)

OPENING_EQUITY = cv.OPENING_EQUITY_CODE  # "3000"
REVENUE = "4000"  # core.ledger charted revenue code
PASSWORD = "preview-provenance-pass"

AUG_2026 = datetime.date(2026, 8, 31)
JAN_2026 = datetime.date(2026, 1, 1)
FEB_2026 = datetime.date(2026, 2, 15)
MAR_2026 = datetime.date(2026, 3, 1)
APR_2026 = datetime.date(2026, 4, 1)
JUN_2026 = datetime.date(2026, 6, 1)
OCT_2026 = datetime.date(2026, 10, 1)
DEC_2026 = datetime.date(2026, 12, 31)


def _iso(day):
    return day.isoformat()


class PreviewFixture(TestCase):
    """Shared scaffolding for the preview-provenance suites. Carries no assertions."""

    seed_chart = True

    def setUp(self):
        self.owner = User.objects.create_user(username="owner", password=PASSWORD)
        self.client.login(username="owner", password=PASSWORD)
        self.bank = FinancialAccount.objects.create(
            name="Preview Checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership=OWNERSHIP_BUSINESS,
        )
        self.card = FinancialAccount.objects.create(
            name="Preview Card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_BUSINESS,
        )
        self.personal = FinancialAccount.objects.create(
            name="Preview Personal Card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership=OWNERSHIP_PERSONAL,
        )
        if self.seed_chart:
            ledger.ensure_chart()
        # A deliberately unseeded book has no ledger rows yet (review U5): the
        # reads report what exists, so the code lookups stay optional here.
        self.bank_code = (
            LedgerAccount.objects.filter(source_account=self.bank).first()
        )
        self.bank_code = self.bank_code.code if self.bank_code else None
        card_row = LedgerAccount.objects.filter(source_account=self.card).first()
        self.card_code = card_row.code if card_row else None

    # --- form and page helpers ------------------------------------------------
    def _data(self, account, on, balance, ref, reason=""):
        data = {
            "account": account.pk,
            "closing_date": on,
            "closing_balance": balance,
            "source_ref": ref,
        }
        if reason:
            data["reason"] = reason
        return data

    def _preview(self, data):
        """Run the preview stage and return (page html, its signed token)."""
        response = self.client.post(reverse("opening_checkpoint"), data)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        match = re.search(r'name="preview_signature" value="([^"]+)"', html)
        self.assertIsNotNone(match, "a preview that offers confirmation must be signed")
        return html, match.group(1)

    def _confirm(self, data, signature, client=None):
        payload = dict(data, preview_signature=signature)
        return (client or self.client).post(
            reverse("opening_checkpoint_confirm"), payload, follow=True
        )

    def _messages(self, response):
        return " ".join(str(message) for message in response.context["messages"])

    def _effect_items(self, html):
        """The rendered effect list, one string per effect, in order."""
        start = html.index('<ol class="effects">')
        end = html.index("</ol>", start)
        return re.findall(r"<li>(.*?)</li>", html[start:end], re.S)

    # --- domain helpers --------------------------------------------------------
    def _open(self, balance, on, account=None):
        return cv.record_opening_position(
            account=account or self.bank, closing_balance_cents=balance,
            economic_date=on, source_ref={"kind": "statement", "ref": f"stmt-{_iso(on)}"},
            reviewer="owner",
        )

    def _backfill(self, on, cents=20000, key="recv-200", anchor=AUG_2026):
        bank = LedgerAccount.objects.get(source_account=self.bank)
        return cv.record_backfill_batch(
            account=self.bank, anchor_date=anchor, batch_key=f"bf-{_iso(on)}",
            items=[{
                "event_key": key, "economic_date": on,
                "reason": "reviewed earlier receipt",
                "source_ref": {"kind": "invoice", "ref": f"inv-{key}"},
                "lines": [
                    {"account_id": bank.pk, "direction": "debit", "amount_cents": cents},
                    {"account_id": LedgerAccount.objects.get(code=REVENUE).pk,
                     "direction": "credit", "amount_cents": cents},
                ],
            }],
            reviewer="owner",
        )

    def _plan(self, on, cents, ref, reason="reverified statement", account=None):
        """The read-only domain plan for these facts (the preview's own source)."""
        return cv.opening_plan(
            account=account or self.bank, new_anchor_date=on,
            new_closing_balance_cents=cents, reviewer="owner", reason=reason,
            source_ref={"kind": "statement", "ref": ref},
        )

    def _reanchor(self, on, cents, ref, reason="reverified statement", **kwargs):
        return cv.reanchor(
            account=kwargs.pop("account", self.bank), new_anchor_date=on,
            new_closing_balance_cents=cents, reviewer="owner", reason=reason,
            source_ref={"kind": "statement", "ref": ref}, **kwargs,
        )

    # --- reads -----------------------------------------------------------------
    def _counts(self):
        return {
            "ledger_accounts": LedgerAccount.objects.count(),
            "linked_ledgers": LedgerAccount.objects.filter(source_account__isnull=False).count(),
            "entries": JournalEntry.objects.count(),
            "lines": JournalLine.objects.count(),
            "postings": PostingRecord.objects.count(),
            "evidence_links": EvidenceLink.objects.count(),
            "period_impacts": PeriodImpact.objects.count(),
        }

    def _expected(self, *rows):
        """An expected line set in the same sorted order the plan reports."""
        return tuple(sorted(rows))

    def _plan_lines(self, lines):
        """Plan line facts as (chart code, direction, cents), comparable to entries."""
        return tuple(sorted(
            (LedgerAccount.objects.get(pk=line["account_id"]).code,
             line["direction"], line["amount_cents"])
            for line in lines
        ))

    def _entry_lines(self, entry):
        return tuple(sorted(
            (line.account.code, line.direction, line.amount_cents)
            for line in entry.lines.all()
        ))

    def _cum(self, code, on, liability=False):
        lines = [
            line
            for entry in JournalEntry.objects.filter(
                lines__account__code=code, economic_date__lte=on
            ).prefetch_related("lines").order_by("economic_date", "id")
            for line in entry.lines.all()
            if line.account.code == code
        ]
        debit = sum(l.amount_cents for l in lines if l.direction == "debit")
        credit = sum(l.amount_cents for l in lines if l.direction == "credit")
        return (credit - debit) if liability else (debit - credit)

    def _opening_entries(self):
        return list(JournalEntry.objects.filter(entry_type="opening").order_by("id"))


class PreviewWritesNothingTest(PreviewFixture):
    """U1/U5 boundary: neither preview stage, and no refused confirmation, touches
    the ledger — including on a book whose chart rows do not exist yet."""

    seed_chart = False

    # 1. GET, preview POST and a refused confirmation all leave a fresh book untouched
    def test_preview_and_refused_confirmation_write_nothing_on_an_unseeded_book(self):
        before = self._counts()
        self.assertEqual(before["linked_ledgers"], 0)  # no ledger account for a tracked account

        self.assertEqual(self.client.get(reverse("opening_checkpoint")).status_code, 200)
        response = self.client.post(
            reverse("opening_checkpoint"),
            self._data(self.bank, "2026-08-31", "1000.00", "stmt-fresh"),
        )
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        match = re.search(r'name="preview_signature" value="([^"]+)"', html)
        self.assertIsNotNone(match)

        # A confirmation whose token was edited is refused before any write path.
        tampered = match.group(1)[:-6] + "aaaaaa"
        response = self._confirm(
            self._data(self.bank, "2026-08-31", "1000.00", "stmt-fresh"), tampered
        )
        self.assertIn("no longer current", self._messages(response))

        self.assertEqual(self._counts(), before)
        self.assertEqual(
            LedgerAccount.objects.filter(
                source_account__in=[self.bank, self.card, self.personal]
            ).count(),
            0,  # the preview and the refused confirm linked nothing
        )
        self.assertFalse(PostingRecord.objects.exists())
        self.assertFalse(JournalEntry.objects.exists())


class PreviewEffectTest(PreviewFixture):
    """U2: the effect list the page shows is the domain plan, and the promised
    lines are the lines that are actually posted."""

    # 2. A verified positive balance becoming a verified zero promises real reversals
    def test_a_verified_balance_becoming_zero_promises_the_reversal_it_posts(self):
        self._open(100000, AUG_2026)
        promised_reversal = self._expected(
            (self.bank_code, "credit", 100000), (OPENING_EQUITY, "debit", 100000)
        )

        payload = self._plan(DEC_2026, 0, "stmt-dec-2026")["payload"]
        self.assertEqual(payload["opening"]["branch"], "reverse-to-no-post")
        self.assertEqual(payload["opening"]["reversal_date"], _iso(DEC_2026))
        self.assertEqual(self._plan_lines(payload["opening"]["reversal_lines"]), promised_reversal)
        self.assertEqual(payload["opening"]["replacement_lines"], [])

        data = self._data(self.bank, "2026-12-31", "0.00", "stmt-dec-2026",
                          reason="the statement shows the account closed at zero")
        html, signature = self._preview(data)
        items = self._effect_items(html)
        self.assertEqual(len(items), 2)
        # The reversal is shown as journal lines, never as "no journal entry".
        self.assertIn("explicitly reversed", items[0])
        self.assertIn("<table>", items[0])
        self.assertNotIn("No journal entry", items[0])
        self.assertIn(_iso(DEC_2026), items[0])
        self.assertIn("No journal entry", items[1])
        self.assertIn(_iso(DEC_2026), items[1])

        response = self._confirm(data, signature)
        self.assertIn("Recorded the reviewed", self._messages(response))

        reversal = JournalEntry.objects.get(entry_type="reversal")
        self.assertEqual(reversal.economic_date, DEC_2026)
        self.assertEqual(self._entry_lines(reversal), promised_reversal)
        # The zero balance is a reviewed no-post decision: no second journal entry.
        self.assertEqual(len(self._opening_entries()), 1)
        state = cv.current_checkpoint_state(self.bank)
        self.assertEqual(state["closing_balance_cents"], 0)
        self.assertEqual(state["closing_date"], DEC_2026)
        self.assertFalse(state["has_journal"])
        # The superseded balance stays live until the date that replaces it.
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 0)

    # 3. A bridge that is no longer needed is shown reversed at its own date
    def test_preview_shows_the_exact_bridge_removal_the_reanchor_posts(self):
        self._open(100000, AUG_2026)
        self._backfill(FEB_2026)

        payload = self._plan(JAN_2026, 80000, "stmt-jan-2026")["payload"]
        self.assertEqual(len(payload["bridges"]), 1)
        bridge = payload["bridges"][0]
        self.assertEqual(bridge["action"], "remove")
        self.assertEqual(bridge["economic_date"], _iso(AUG_2026))
        self.assertEqual(bridge["link"]["ref"], "recv-200")
        self.assertEqual(
            self._plan_lines(bridge["removal_lines"]),
            self._expected(
                (self.bank_code, "debit", 20000), (OPENING_EQUITY, "credit", 20000)
            ),
        )
        self.assertNotIn("replacement_lines", bridge)

        data = self._data(self.bank, "2026-01-01", "800.00", "stmt-jan-2026",
                          reason="an earlier statement was verified in full")
        html, signature = self._preview(data)
        items = self._effect_items(html)
        self.assertEqual(len(items), 3)
        self.assertIn(_iso(AUG_2026), items[2])
        self.assertIn("recv-200", items[2])  # the historical event it offsets is named
        self.assertIn("$200.00", items[2])

        response = self._confirm(data, signature)
        self.assertIn("Recorded the reviewed", self._messages(response))

        removal = JournalEntry.objects.get(
            entry_type="reversal", reason="bridge removed by reanchor"
        )
        self.assertEqual(removal.economic_date, AUG_2026)
        self.assertEqual(
            self._entry_lines(removal),
            self._expected((self.bank_code, "debit", 20000), (OPENING_EQUITY, "credit", 20000)),
        )
        # Jan 800.00 plus the Feb 200.00 receipt *is* the verified Aug 1000.00.
        self.assertEqual(self._cum(self.bank_code, JAN_2026), 80000)
        self.assertEqual(self._cum(self.bank_code, FEB_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(REVENUE, DEC_2026), -20000)  # income exactly once

    # 4. A bridge dated after the new checkpoint moves: removal and re-post, both shown
    def test_preview_shows_the_exact_bridge_relocation_at_the_new_checkpoint_date(self):
        self._open(100000, AUG_2026)
        self._backfill(FEB_2026)

        payload = self._plan(APR_2026, 100000, "stmt-apr-2026")["payload"]
        bridge = payload["bridges"][0]
        self.assertEqual(bridge["action"], "relocate")
        self.assertEqual(bridge["economic_date"], _iso(AUG_2026))
        self.assertEqual(
            self._plan_lines(bridge["removal_lines"]),
            self._expected(
                (self.bank_code, "debit", 20000), (OPENING_EQUITY, "credit", 20000)
            ),
        )
        self.assertEqual(bridge["replacement_date"], _iso(APR_2026))
        self.assertEqual(
            self._plan_lines(bridge["replacement_lines"]),
            self._expected((self.bank_code, "credit", 20000), (OPENING_EQUITY, "debit", 20000)),
        )

        data = self._data(self.bank, "2026-04-01", "1000.00", "stmt-apr-2026",
                          reason="a later statement restates the same balance")
        html, signature = self._preview(data)
        items = self._effect_items(html)
        # reversal, new opening, bridge removal at its own date, bridge re-post.
        self.assertEqual(len(items), 4)
        self.assertIn(_iso(AUG_2026), items[2])
        self.assertIn(_iso(APR_2026), items[3])
        self.assertIn("recv-200", items[2])
        self.assertIn("recv-200", items[3])

        response = self._confirm(data, signature)
        self.assertIn("Recorded the reviewed", self._messages(response))

        bridges = list(JournalEntry.objects.filter(entry_type="bridge").order_by("economic_date"))
        # The relocated bridge stands at the new checkpoint; the original bridge entry
        # is preserved as history at its own date, offset by its relocation reversal.
        self.assertEqual([entry.economic_date for entry in bridges], [APR_2026, AUG_2026])
        relocated = bridges[0]
        self.assertEqual(
            self._entry_lines(relocated),
            self._expected((self.bank_code, "credit", 20000), (OPENING_EQUITY, "debit", 20000)),
        )
        self.assertEqual(relocated.source_refs[0]["relocated_from"], _iso(AUG_2026))
        removal = JournalEntry.objects.get(entry_type="reversal",
                                           reason="bridge relocated by reanchor")
        self.assertEqual(removal.economic_date, AUG_2026)
        self.assertEqual(
            self._entry_lines(removal),
            self._expected((self.bank_code, "debit", 20000), (OPENING_EQUITY, "credit", 20000)),
        )
        # The verified balance stands exactly as verified on every checkpoint date.
        self.assertEqual(self._cum(self.bank_code, FEB_2026), 20000)
        self.assertEqual(self._cum(self.bank_code, APR_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(REVENUE, DEC_2026), -20000)

    # 5. A superseded carry moved twice is still moved exactly once, at the right date
    def test_preview_moves_a_deep_carry_end_to_the_date_it_must_now_end_on(self):
        self._open(100000, AUG_2026)
        self._reanchor(DEC_2026, 120000, "stmt-dec-2026")   # carry ends at Dec 31
        self._reanchor(OCT_2026, 110000, "stmt-oct-2026")   # carry end moved to Oct 1

        payload = self._plan(JUN_2026, 105000, "stmt-jun-2026")["payload"]
        self.assertEqual(payload["opening"]["branch"], "reverse-and-replace")
        self.assertEqual(payload["opening"]["reversal_date"], _iso(OCT_2026))
        self.assertEqual(
            self._plan_lines(payload["opening"]["replacement_lines"]),
            self._expected((self.bank_code, "debit", 105000), (OPENING_EQUITY, "credit", 105000)),
        )
        self.assertEqual(len(payload["carry_ends"]), 1)  # one active carry end, at any depth
        carry = payload["carry_ends"][0]
        self.assertEqual(carry["reversal_date"], _iso(OCT_2026))
        self.assertEqual(carry["replacement_date"], _iso(AUG_2026))
        self.assertEqual(
            self._plan_lines(carry["removal_lines"]),
            self._expected((self.bank_code, "debit", 100000), (OPENING_EQUITY, "credit", 100000)),
        )
        self.assertEqual(
            self._plan_lines(carry["replacement_lines"]),
            self._expected((self.bank_code, "credit", 100000), (OPENING_EQUITY, "debit", 100000)),
        )

        data = self._data(self.bank, "2026-06-01", "1050.00", "stmt-jun-2026",
                          reason="the earliest statement was re-read")
        html, signature = self._preview(data)
        items = self._effect_items(html)
        self.assertEqual(len(items), 4)
        self.assertIn(_iso(OCT_2026), items[2])
        self.assertIn(_iso(AUG_2026), items[3])
        self.assertIn("$1000.00", items[2])

        response = self._confirm(data, signature)
        self.assertIn("Recorded the reviewed", self._messages(response))

        # Nothing is verified before the new checkpoint, and every date from it on
        # reports the one verified balance that stands for it.
        self.assertEqual(self._cum(self.bank_code, MAR_2026), 0)
        for on in (JUN_2026, AUG_2026, OCT_2026, DEC_2026):
            self.assertEqual(self._cum(self.bank_code, on), 105000, f"cumulative at {on}")
        state = cv.current_checkpoint_state(self.bank)
        self.assertEqual((state["closing_date"], state["closing_balance_cents"]),
                         (JUN_2026, 105000))


class PreviewProvenanceTest(PreviewFixture):
    """U1: the confirmation is bound to a server signature over the facts that
    determine the posting, and the domain command re-checks it at the write boundary."""

    # 6. Forged, edited, truncated and foreign tokens are all refused with no writes
    def test_a_forged_edited_or_foreign_preview_token_records_nothing(self):
        self._open(100000, AUG_2026)
        data = self._data(self.bank, "2026-12-31", "1200.00", "stmt-dec-2026",
                          reason="a later statement was re-read")
        html, signature = self._preview(data)
        before = self._counts()

        forgeries = {
            "truncated token": signature[:-6],
            "edited token": signature[:-1] + ("a" if signature[-1] != "a" else "b"),
            "unsigned token": "not-a-signed-preview",
            "token signed under another purpose": signing.dumps(
                {"account_id": self.bank.pk, "closing_balance_cents": 120000}
            ),
            "correctly signed but for invented facts": signing.dumps(
                {"version": 2, "mode": "reanchor", "actor": "someone-else",
                 "account_id": self.bank.pk, "closing_balance_cents": 999999999},
                salt=cutover_views.PREVIEW_SIGNER_SALT,
            ),
        }
        for label, forged in forgeries.items():
            response = self._confirm(data, forged)
            self.assertIn("no longer current", self._messages(response), label)
            self.assertEqual(self._counts(), before, label)
            self.assertEqual(cv.current_checkpoint_state(self.bank)["closing_balance_cents"], 100000)

        # A token produced for a different account does not confirm this one either.
        other_html, other_signature = self._preview(
            self._data(self.card, "2026-12-31", "1200.00", "stmt-card-dec",
                       reason="the card statement was re-read")
        )
        self.assertIn("Preview Card", other_html)
        response = self._confirm(data, other_signature)
        self.assertIn("no longer current", self._messages(response))
        self.assertEqual(self._counts(), before)
        self.assertFalse(JournalEntry.objects.filter(entry_type="reversal").exists())

    # 7. Changing what the account *is* invalidates a preview the details still match
    def test_changed_account_currency_type_or_ownership_invalidates_the_confirmation(self):
        self._open(100000, AUG_2026)
        data = self._data(self.bank, "2026-12-31", "1200.00", "stmt-dec-2026",
                          reason="a later statement was re-read")

        cases = (
            ("currency", lambda: self._set(self.bank, currency="EUR"),
             ("no longer current", "Nothing was recorded")),
            ("account type", lambda: self._set(self.bank, account_type=ACCOUNT_TYPE_CREDIT_CARD),
             ("no longer current", "Nothing was recorded")),
            # A business account that is now personal has no reanchor command at all,
            # which is reported as the blocking fact rather than as a stale preview.
            ("ownership", lambda: self._set(self.bank, ownership=OWNERSHIP_PERSONAL),
             ("already has a different verified checkpoint", "the existing checkpoint is unchanged")),
        )
        for label, mutate, fragments in cases:
            html, signature = self._preview(data)
            self.assertIn("Confirm and record this checkpoint", html)
            before = self._counts()
            mutate()
            try:
                response = self._confirm(data, signature)
                message = self._messages(response)
                for fragment in fragments:
                    self.assertIn(fragment, message)
                self.assertEqual(self._counts(), before, label)
                self.assertEqual(
                    PostingRecord.objects.filter(event_key=f"opening::{self.bank.pk}").count(), 1
                )
            finally:
                self._set(self.bank, currency="USD",
                          account_type=ACCOUNT_TYPE_CHECKING, ownership=OWNERSHIP_BUSINESS)

    def _set(self, account, **values):
        for name, value in values.items():
            setattr(account, name, value)
        account.save()

    # 8. A bridge recorded after the preview changes the effect the confirmation promises
    def test_a_bridge_recorded_after_the_preview_refuses_at_both_boundaries(self):
        self._open(100000, AUG_2026)
        data = self._data(self.bank, "2026-01-01", "800.00", "stmt-jan-2026",
                          reason="an earlier statement was verified in full")
        _, signature = self._preview(data)
        stale_fingerprint = self._plan(JAN_2026, 80000, "stmt-jan-2026")["fingerprint"]

        self._backfill(FEB_2026)  # a new reviewed bridge now stands at Aug 31
        before = self._counts()
        response = self._confirm(data, signature)
        self.assertIn("no longer current", self._messages(response))
        self.assertEqual(self._counts(), before)

        # The same staleness is refused by the domain command itself, inside its own
        # write transaction: the plan it rebuilds no longer matches the previewed one.
        with self.assertRaises(cv.CutoverConflict) as caught:
            self._reanchor(
                JAN_2026, 80000, "stmt-jan-2026",
                reason="an earlier statement was verified in full",
                expected_revision=1, expected_plan_fingerprint=stale_fingerprint,
            )
        self.assertIn("no longer matches", str(caught.exception))
        self.assertIn("Nothing was posted", str(caught.exception))
        self.assertEqual(self._counts(), before)
        self.assertEqual(cv.current_checkpoint_state(self.bank)["revision"], 1)
        self.assertFalse(JournalEntry.objects.filter(entry_type="reversal").exists())

    # 9. A checkpoint that moved on makes the previewed revision stale
    def test_an_intervening_reanchor_makes_the_previewed_checkpoint_stale(self):
        self._open(100000, AUG_2026)
        data = self._data(self.bank, "2026-12-31", "1200.00", "stmt-dec-2026",
                          reason="a later statement was re-read")
        _, signature = self._preview(data)
        before = self._counts()

        # Another reviewed change is recorded through the domain command.
        self._reanchor(DEC_2026, 130000, "stmt-other-dec-2026", reason="corrected by phone review")
        self.assertEqual(cv.current_checkpoint_state(self.bank)["revision"], 3)
        after_other = self._counts()
        self.assertGreater(after_other["entries"], before["entries"])

        response = self._confirm(data, signature)
        self.assertIn("no longer current", self._messages(response))
        self.assertEqual(self._counts(), after_other)

        # And the domain boundary refuses the previewed revision on its own.
        with self.assertRaises(cv.CutoverConflict) as caught:
            self._reanchor(DEC_2026, 120000, "stmt-dec-2026",
                           reason="a later statement was re-read", expected_revision=1)
        self.assertIn("is now revision 3", str(caught.exception))
        self.assertIn("Nothing was posted", str(caught.exception))
        self.assertEqual(self._counts(), after_other)

    # 10. Confirming the same reviewed checkpoint again posts nothing a second time
    def test_an_identical_confirmation_is_idempotent_at_both_levels(self):
        self._open(100000, AUG_2026)
        data = self._data(self.bank, "2026-12-31", "1200.00", "stmt-dec-2026",
                          reason="a later statement was re-read")
        _, signature = self._preview(data)
        response = self._confirm(data, signature)
        self.assertIn("Recorded the reviewed", self._messages(response))
        first = self._counts()
        # One reviewed replacement posts its linked reversal and its new opening as
        # revisions 2 and 3 of the same opening event.
        self.assertEqual(cv.current_checkpoint_state(self.bank)["revision"], 3)

        # The same previewed facts confirmed a second time record nothing new.
        response = self._confirm(data, signature)
        self.assertIn("already has exactly this verified checkpoint", self._messages(response))
        self.assertEqual(self._counts(), first)
        self.assertEqual(cv.current_checkpoint_state(self.bank)["revision"], 3)

        result = self._reanchor(DEC_2026, 120000, "stmt-dec-2026",
                                reason="a later statement was re-read")
        self.assertFalse(result.created)
        self.assertEqual(self._counts(), first)

    # 11. Both stages need a signed-in owner, a POST and a CSRF token
    def test_both_stages_require_login_and_the_confirm_stage_requires_a_posted_form(self):
        data = self._data(self.bank, "2026-12-31", "1200.00", "stmt-dec-2026",
                          reason="a later statement was re-read")
        before = self._counts()

        self.client.logout()
        for name in ("opening_checkpoint", "opening_checkpoint_confirm"):
            self.assertIn(reverse("login"), self.client.get(reverse(name)).url)
            self.assertIn(reverse("login"), self.client.post(reverse(name), data).url)

        self.client.login(username="owner", password=PASSWORD)
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.owner)
        response = csrf_client.post(reverse("opening_checkpoint_confirm"), dict(data, preview_signature="x"))
        self.assertEqual(response.status_code, 403)
        self.assertEqual(self.client.get(reverse("opening_checkpoint_confirm")).status_code, 405)

        self.assertEqual(self._counts(), before)
        self.assertFalse(PostingRecord.objects.exists())


class LegacyOpeningTest(PreviewFixture):
    """U4: an opening recorded before the ``opening_checkpoint`` evidence reference
    existed is the account's current checkpoint, so the page offers the reanchor."""

    def _post_legacy_opening(self, cents=100000, on=AUG_2026):
        """An opening entry posted without the canonical checkpoint reference."""
        bank = LedgerAccount.objects.get(source_account=self.bank)
        equity = LedgerAccount.objects.get(code=OPENING_EQUITY)
        return posting.post_event(
            event_key=f"opening::{self.bank.pk}", revision=1, currency="USD",
            economic_date=on, actor="owner", reason="earlier cutover import",
            lines=[
                {"account_id": bank.pk, "direction": "debit", "amount_cents": cents},
                {"account_id": equity.pk, "direction": "credit", "amount_cents": cents},
            ],
            source_refs=[{"kind": "statement", "ref": "stmt-legacy-import"}],
            entry_type="opening",
        )

    # 12. The legacy opening resolves as the current checkpoint, not as no checkpoint
    def test_a_legacy_opening_is_offered_the_reanchor_instead_of_a_second_opening(self):
        posted = self._post_legacy_opening()
        state = cv.current_checkpoint_state(self.bank)
        self.assertIsNotNone(state)
        self.assertTrue(state["is_checkpoint"])
        self.assertEqual(state["revision"], 1)
        self.assertEqual(state["entry_id"], posted.entry_id)
        self.assertEqual(state["closing_balance_cents"], 100000)
        self.assertEqual(state["closing_date"], AUG_2026)

        html = self.client.get(reverse("opening_checkpoint")).content.decode()
        self.assertIn("Preview Checking", html)
        # The legacy opening is listed as a current checkpoint with its own entry,
        # not as an account with no checkpoint at all.
        self.assertIn("$1000.00", html)
        self.assertIn(f"#{posted.entry_id}", html)

        data = self._data(self.bank, "2026-12-31", "1200.00", "stmt-dec-2026",
                          reason="the imported opening is re-verified from the statement")
        preview_html, signature = self._preview(data)
        items = self._effect_items(preview_html)  # a reanchor plan, not a first opening
        self.assertEqual(len(items), 2)
        self.assertIn("explicitly reversed", items[0])
        self.assertIn(f"#{posted.entry_id}", preview_html)

        response = self._confirm(data, signature)
        self.assertIn("Recorded the reviewed", self._messages(response))

        # One opening lineage, advanced past the legacy revision: never a second
        # revision-1 entry. The reversal and the new opening are revisions 2 and 3.
        records = PostingRecord.objects.filter(event_key=f"opening::{self.bank.pk}")
        self.assertEqual([record.revision for record in records.order_by("revision")], [1, 2, 3])
        self.assertEqual(JournalEntry.objects.filter(entry_type="reversal").count(), 1)
        reversal = JournalEntry.objects.get(entry_type="reversal")
        self.assertEqual(reversal.economic_date, DEC_2026)
        self.assertEqual(
            self._entry_lines(reversal),
            self._expected((self.bank_code, "credit", 100000), (OPENING_EQUITY, "debit", 100000)),
        )
        self.assertEqual(self._cum(self.bank_code, AUG_2026), 100000)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 120000)
        state = cv.current_checkpoint_state(self.bank)
        self.assertEqual((state["revision"], state["closing_balance_cents"]), (3, 120000))

    # 13. A legacy opening replaced by a reviewed zero balance stays a checkpoint
    def test_a_legacy_opening_replaced_by_a_verified_zero_stays_a_checkpoint(self):
        posted = self._post_legacy_opening()
        # Replace it through the auditable path: reversal plus an explicit no-post
        # revision, with the original entry preserved as history.
        self._reanchor(DEC_2026, 0, "stmt-zero", reason="the account was closed")
        self.assertEqual(JournalEntry.objects.get(pk=posted.entry_id).entry_type, "opening")
        state = cv.current_checkpoint_state(self.bank)
        self.assertIsNotNone(state)
        self.assertTrue(state["is_checkpoint"])
        self.assertEqual(state["closing_balance_cents"], 0)
        self.assertEqual(state["closing_date"], DEC_2026)
        self.assertFalse(state["has_journal"])

        html = self.client.get(reverse("opening_checkpoint")).content.decode()
        self.assertIn("Preview Checking", html)
        self.assertIn("$0.00", html)

        # The next review of the same zero balance is a further no-post decision:
        # nothing to reverse, nothing to invent, and no second opening entry.
        data = self._data(self.bank, "2026-12-31", "0.00", "stmt-zero-again",
                          reason="re-read the closing statement")
        preview_html, signature = self._preview(data)
        items = self._effect_items(preview_html)
        self.assertEqual(len(items), 1)
        self.assertIn("No journal entry", items[0])
        response = self._confirm(data, signature)
        self.assertIn("Recorded the reviewed", self._messages(response))
        self.assertEqual(cv.current_checkpoint_state(self.bank)["closing_balance_cents"], 0)
        self.assertEqual(JournalEntry.objects.filter(entry_type="opening").count(), 1)
        self.assertEqual(self._cum(self.bank_code, DEC_2026), 0)
