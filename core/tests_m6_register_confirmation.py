"""M6-002 (confirmation step): tests for the atomic register confirmation.

Everything is synthetic and account-scoped. Covered: two identical-looking rows
in a first file counting once each; an exact byte replay adding evidence only;
a same-date/same-cents overlap decided by the owner as a duplicate or as a
distinct new movement; a validated zero amount kept as a real movement; a stale
preview refused; a conflicting trusted id and a trusted id repeated inside one
file left in Needs Review; a new movement inside a formally locked range
refused while a strong existing link is still allowed; a cross-account movement
rejected as a manual candidate; an exact request replay returning the recorded
outcome while a changed payload is refused; an injected failure rolling the
whole unit back; a SQLite serialization refusal retried against the same plan;
an unexpected integrity failure never relabelled as a race; and a preview whose
row facts or account scope changed underneath it refused as stale. Nothing here
posts to the ledger.
"""

from __future__ import annotations

import hashlib
import uuid
from datetime import date
from unittest import mock

from django.db import IntegrityError, OperationalError
from django.test import TestCase

from core import statement_imports, statement_register, statement_register_confirmation
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    EvidenceLink,
    JournalEntry,
    MOVEMENT_SOURCE_ORIGINAL,
    MOVEMENT_SOURCE_OWNER_DUPLICATE,
    MOVEMENT_SOURCE_REIMPORT,
    MOVEMENT_SOURCE_TRUSTED_ID,
    OWNERSHIP_PERSONAL,
    PostingRecord,
    RECONCILIATION_LOCKED,
    FinancialAccount,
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

FILE_A = (b"date,description,amount\n"
          b"2026-11-02,Hardware,-120.00\n"
          b"2026-11-02,Hardware,-120.00\n")
FILE_B = b"date,description,amount\n2026-11-02,Hardware,-120.00\n"
FILE_ZERO = b"date,description,amount\n2026-11-05,Reversal,0.00\n"

TWIN = {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
        "description": "Hardware", "errors": []}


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
        actor="owner")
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


def _rows(statement_import):
    return list(statement_import.rows.order_by("ordinal"))


def _register(row, namespace=None, external_id=None, amount_cents=None,
              account=None):
    """Test-side stand-in for a movement a *different* confirmation already made."""
    movement = StatementMovement.objects.create(
        account=account or row.statement_import.profile.account,
        original_row=row,
        statement_date=row.statement_date,
        amount_cents=row.amount_cents if amount_cents is None else amount_cents,
        currency=row.currency or CURRENCY_USD,
        description=row.description or "",
        external_namespace=namespace, external_id=external_id,
        actor="owner")
    StatementMovementSource.objects.create(
        movement=movement, source_row=row, kind=MOVEMENT_SOURCE_ORIGINAL,
        actor="owner", reason="synthetic pre-existing registration")
    return movement


class ConfirmRegisterImportTests(TestCase):
    def setUp(self):
        self.checking = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership="business", currency=CURRENCY_USD, is_active=True)

    def _preview(self, statement_import, namespace=None):
        return statement_register.preview_register_import(
            statement_import.pk, trusted_namespace=namespace)

    def _confirm(self, preview, *, request_id=None, actor="owner",
                 expected_signature=None, resolutions=None, namespace=None):
        return statement_register_confirmation.confirm_register_import(
            preview.import_id, request_id=request_id or uuid.uuid4(),
            actor=actor,
            expected_signature=(preview.signature if expected_signature is None
                                else expected_signature),
            trusted_namespace=namespace, resolutions=resolutions)

    def assert_no_ledger_activity(self):
        self.assertEqual(JournalEntry.objects.count(), 0)
        self.assertEqual(PostingRecord.objects.count(), 0)
        self.assertEqual(EvidenceLink.objects.count(), 0)

    # --- a first file ---------------------------------------------------------
    def test_two_identical_looking_rows_each_count_once(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        preview = self._preview(first)
        staged_rows = [(r.pk, r.ordinal, r.raw_fields, r.statement_date,
                        r.amount_cents) for r in _rows(first)]
        result = self._confirm(preview)

        self.assertEqual(result.new_movement_count, 2)
        self.assertEqual(result.new_movement_total_cents, -24000)
        self.assertEqual(len(result.created_movement_ids()), 2)
        self.assertEqual(len(result.movements_created), 2)
        self.assertEqual(len(result.sources_added), 2)
        self.assertEqual(result.untouched, ())
        self.assertFalse(result.replayed)

        movements = list(StatementMovement.objects.filter(account=self.checking)
                         .order_by("id"))
        self.assertEqual([m.amount_cents for m in movements], [-12000, -12000])
        self.assertEqual([m.statement_date for m in movements],
                         [date(2026, 11, 2)] * 2)
        self.assertEqual([m.original_row.ordinal for m in movements], [1, 2])
        self.assertEqual(StatementMovementSource.objects.count(), 2)
        self.assertTrue(all(s.kind == MOVEMENT_SOURCE_ORIGINAL
                            for s in StatementMovementSource.objects.all()))
        # Both raw rows are kept exactly as staged, each bound to its own movement.
        self.assertEqual(first.rows.count(), 2)
        self.assertEqual([(r.pk, r.ordinal, r.raw_fields, r.statement_date,
                           r.amount_cents) for r in _rows(first)], staged_rows)
        self.assertEqual([r.raw_fields for r in _rows(first)],
                         [["2026-11-02", "Hardware", "-12000"]] * 2)
        self.assertEqual([r.statement_date for r in _rows(first)],
                         [date(2026, 11, 2)] * 2)
        self.assertEqual([r.amount_cents for r in _rows(first)], [-12000] * 2)
        self.assertEqual([r.movement.amount_cents for r in _rows(first)],
                         [-12000, -12000])
        self.assert_no_ledger_activity()

        receipt = StatementRegisterConfirmation.objects.get()
        self.assertEqual(receipt.actor, "owner")
        self.assertEqual(str(receipt.request_id), result.request_id)
        self.assertEqual(receipt.preview_signature, preview.signature)
        self.assertEqual(receipt.outcome["movement_count"], 2)
        self.assertEqual(receipt.outcome["movement_total_cents"], -24000)

    def test_an_exact_replay_adds_evidence_and_no_second_movement(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        movements = self._confirm(self._preview(first)).created_movement_ids()

        again = _stage(self.checking, SIGNED_MAPPING, "nov-copy.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        preview = self._preview(again)
        self.assertEqual([d.disposition for d in preview.decisions],
                         [statement_register.DISPOSITION_REPLAY] * 2)
        result = self._confirm(preview)

        self.assertEqual(result.movements_created, ())
        self.assertEqual(result.new_movement_count, 0)
        self.assertEqual(result.new_movement_total_cents, 0)
        self.assertEqual([s["kind"] for s in result.sources_added],
                         [MOVEMENT_SOURCE_REIMPORT] * 2)
        self.assertEqual(sorted(s["movement_id"] for s in result.sources_added),
                         sorted(movements))
        self.assertEqual(StatementMovement.objects.count(), 2)
        self.assertEqual(StatementMovementSource.objects.count(), 4)
        self.assertEqual(again.rows.count(), 2)
        self.assert_no_ledger_activity()

    def test_a_validated_zero_amount_becomes_a_real_movement(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "zero.csv", FILE_ZERO, [
            {"statement_date": date(2026, 11, 5), "amount_cents": 0,
             "description": "Reversal", "errors": []},
        ])
        result = self._confirm(self._preview(staged))

        self.assertEqual(result.new_movement_count, 1)
        self.assertEqual(result.new_movement_total_cents, 0)
        movement = StatementMovement.objects.get()
        self.assertEqual(movement.amount_cents, 0)
        self.assert_no_ledger_activity()

    # --- weak overlap: the owner decides --------------------------------------
    def test_an_overlap_left_unresolved_is_untouched_not_merged(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        movement_id = self._confirm(self._preview(first)).created_movement_ids()[0]

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv",
                       FILE_B.replace(b"Hardware", b"Hardware again"), [
                           dict(TWIN, description="Hardware again")])
        preview = self._preview(other)
        self.assertEqual(preview.decisions[0].disposition,
                         statement_register.DISPOSITION_OVERLAP)
        result = self._confirm(preview)

        self.assertEqual(result.movements_created, ())
        self.assertEqual(result.sources_added, ())
        self.assertEqual([u["reason_code"] for u in result.untouched],
                         ["weak_overlap_in_another_file"])
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(StatementMovement.objects.get(pk=movement_id)
                         .sources.count(), 1)

    def test_an_overlap_the_owner_links_to_one_listed_movement(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        movement_id = self._confirm(self._preview(first)).created_movement_ids()[0]

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv",
                       FILE_B.replace(b"Hardware", b"Hardware again"), [
                           dict(TWIN, description="Hardware again")])
        preview = self._preview(other)
        decision = preview.decisions[0]
        result = self._confirm(preview, resolutions={
            decision.decision_id: {
                "action": statement_register_confirmation.ACTION_LINK_DUPLICATE,
                "movement_id": movement_id,
                "reason": "same purchase, seen in both banks' exports",
            }})

        self.assertEqual(result.movements_created, ())
        self.assertEqual(result.new_movement_count, 0)
        self.assertEqual([s["kind"] for s in result.sources_added],
                         [MOVEMENT_SOURCE_OWNER_DUPLICATE])
        self.assertEqual(StatementMovement.objects.count(), 1)
        source = StatementMovementSource.objects.get(
            kind=MOVEMENT_SOURCE_OWNER_DUPLICATE)
        self.assertEqual(source.movement_id, movement_id)
        self.assertEqual(source.source_row_id, other.rows.get().pk)
        self.assertIn("both banks", source.reason)
        self.assert_no_ledger_activity()

    def test_an_overlap_the_owner_confirms_as_a_distinct_movement(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(self._preview(first))

        other = _stage(self.checking, SIGNED_MAPPING, "same-day.csv",
                       FILE_B.replace(b"Hardware", b"Second hardware"), [
                           dict(TWIN, description="Second hardware")])
        preview = self._preview(other)
        decision = preview.decisions[0]
        result = self._confirm(preview, resolutions={
            decision.decision_id: {
                "action": statement_register_confirmation.ACTION_NEW_MOVEMENT,
                "movement_id": None,
                "reason": "a second purchase the same afternoon",
            }})

        self.assertEqual(result.new_movement_count, 1)
        self.assertEqual(result.new_movement_total_cents, -12000)
        self.assertEqual(StatementMovement.objects.count(), 2)
        self.assertEqual([m.amount_cents for m in
                          StatementMovement.objects.order_by("id")],
                         [-12000, -12000])
        new_source = StatementMovementSource.objects.get(
            movement__original_row__statement_import=other)
        self.assertEqual(new_source.kind, MOVEMENT_SOURCE_ORIGINAL)
        self.assertIn("second purchase", new_source.reason)

    def test_a_resolution_naming_another_accounts_movement_is_rejected(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(self._preview(first))
        card_file = _stage(self.card, SIGNED_MAPPING, "card.csv", FILE_B, [dict(TWIN)])
        card_movement = _register(_rows(card_file)[0])

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv",
                       FILE_B.replace(b"Hardware", b"Hardware again"), [
                           dict(TWIN, description="Hardware again")])
        preview = self._preview(other)
        decision = preview.decisions[0]
        self.assertEqual(decision.candidate_movement_ids,
                         tuple(m.pk for m in
                               StatementMovement.objects.filter(account=self.checking)))

        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationResolutionError) as caught:
            self._confirm(preview, resolutions={
                decision.decision_id: {
                    "action": statement_register_confirmation.ACTION_LINK_DUPLICATE,
                    "movement_id": card_movement.pk,
                    "reason": "the card says so",
                }})
        self.assertIn("not one of the candidates", str(caught.exception))
        # Nothing was written, and the durable request receipt is not created
        # for a request that was rejected before the writes.
        self.assertEqual(StatementMovementSource.objects.count(), 2)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)
        self.assert_no_ledger_activity()

    def test_a_resolution_on_a_decision_that_takes_none_is_rejected(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        self._confirm(self._preview(first))
        again = _stage(self.checking, SIGNED_MAPPING, "copy.csv", FILE_B, [dict(TWIN)])
        preview = self._preview(again)
        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_REPLAY)

        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationResolutionError):
            self._confirm(preview, resolutions={
                decision.decision_id: {
                    "action": statement_register_confirmation.ACTION_NEW_MOVEMENT,
                    "movement_id": None, "reason": "insists on a new movement",
                }})
        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationResolutionError):
            self._confirm(preview, resolutions={
                "0" * 16: {
                    "action": statement_register_confirmation.ACTION_LINK_DUPLICATE,
                    "movement_id": 1, "reason": "not a decision of this preview",
                }})
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)

    # --- external ids ---------------------------------------------------------
    def test_a_trusted_id_with_conflicting_facts_stays_needs_review(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n", [
                            dict(TWIN, external_id="777")])
        movement = _register(_rows(staged)[0], namespace=NAMESPACE,
                             external_id="777", amount_cents=-12500)

        repeat = _stage(self.checking, SIGNED_MAPPING, "bank-2.csv",
                        b"date,description,amount,id\n2026-11-04,Hardware,-120.00,777\n", [
                            {"statement_date": date(2026, 11, 4),
                             "amount_cents": -12000, "description": "Hardware",
                             "external_id": "777", "errors": []},
                        ])
        preview = self._preview(repeat, NAMESPACE)
        self.assertEqual(preview.decisions[0].reason_code, "trusted_id_conflict")
        result = self._confirm(preview, namespace=NAMESPACE)

        self.assertEqual(result.movements_created, ())
        self.assertEqual(result.sources_added, ())
        self.assertEqual([u["reason_code"] for u in result.untouched],
                         ["trusted_id_conflict"])
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(movement.sources.count(), 1)

        decision = preview.decisions[0]
        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationResolutionError):
            self._confirm(preview, namespace=NAMESPACE, resolutions={
                decision.decision_id: {
                    "action": statement_register_confirmation.ACTION_LINK_DUPLICATE,
                    "movement_id": movement.pk, "reason": "just link it",
                }})
        self.assertEqual(StatementMovementSource.objects.count(), 1)

    def test_two_rows_sharing_one_trusted_id_are_neither_registered(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n"
                        b"2026-11-02,Hardware,-120.00,900\n"
                        b"2026-11-02,Hardware,-120.00,900\n", [
                            dict(TWIN, external_id="900"),
                            dict(TWIN, external_id="900"),
                        ])
        preview = self._preview(staged, NAMESPACE)
        self.assertEqual([d.disposition for d in preview.decisions],
                         [statement_register.DISPOSITION_REVIEW] * 2)
        self.assertEqual([d.reason_code for d in preview.decisions],
                         ["repeated_trusted_id_in_one_file"] * 2)
        self.assertFalse(any(d.creates_movement for d in preview.decisions))
        self.assertEqual(preview.proposed_new_movement_count, 0)

        result = self._confirm(preview, namespace=NAMESPACE)
        self.assertEqual(result.movements_created, ())
        self.assertEqual(result.new_movement_count, 0)
        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementMovementSource.objects.count(), 0)
        self.assertEqual([u["ordinal"] for u in result.untouched], [1, 2])

    def test_a_repeated_trusted_id_stays_review_even_when_it_names_a_movement(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,900\n", [
                            dict(TWIN, external_id="900")])
        movement = _register(_rows(staged)[0], namespace=NAMESPACE, external_id="900")

        repeat = _stage(self.checking, SIGNED_MAPPING, "bank-2.csv",
                        b"date,description,amount,id\n"
                        b"2026-11-02,Hardware,-120.00,900\n"
                        b"2026-11-02,Hardware,-120.00,900\n", [
                            dict(TWIN, external_id="900"),
                            dict(TWIN, external_id="900"),
                        ])
        preview = self._preview(repeat, NAMESPACE)
        self.assertEqual([d.reason_code for d in preview.decisions],
                         ["repeated_trusted_id_in_one_file"] * 2)
        self.assertEqual(preview.decisions[0].candidate_movement_ids, (movement.pk,))
        result = self._confirm(preview, namespace=NAMESPACE)
        self.assertEqual(result.movements_created, ())
        self.assertEqual(result.sources_added, ())
        self.assertEqual(movement.sources.count(), 1)

    def test_a_compatible_trusted_id_adds_a_source_not_a_movement(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n", [
                            dict(TWIN, external_id="777")])
        result = self._confirm(self._preview(staged, NAMESPACE), namespace=NAMESPACE)
        movement = StatementMovement.objects.get()
        self.assertEqual(movement.external_namespace, NAMESPACE)
        self.assertEqual(movement.external_id, "777")
        self.assertEqual(result.new_movement_count, 1)

        repeat = _stage(self.checking, SIGNED_MAPPING, "bank-2.csv",
                        b"date,description,amount,id\n"
                        b"2026-11-02,Hardware (again),-120.00,777\n", [
                            dict(TWIN, description="Hardware (again)",
                                 external_id="777")])
        preview = self._preview(repeat, NAMESPACE)
        self.assertEqual(preview.decisions[0].disposition,
                         statement_register.DISPOSITION_TRUSTED)
        second = self._confirm(preview, namespace=NAMESPACE)
        self.assertEqual(second.movements_created, ())
        self.assertEqual([s["kind"] for s in second.sources_added],
                         [MOVEMENT_SOURCE_TRUSTED_ID])
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(movement.sources.count(), 2)

    # --- formally locked ranges ----------------------------------------------
    def test_a_new_movement_inside_a_locked_statement_is_refused(self):
        StatementReconciliation.objects.create(
            account=self.checking, period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30), status=RECONCILIATION_LOCKED,
            reviewed_by="owner", locked_at=None, note="synthetic lock")
        inside = _stage(self.checking, SIGNED_MAPPING, "late.csv",
                        b"date,description,amount\n2026-11-15,Forgotten,500.00\n", [
                            {"statement_date": date(2026, 11, 15),
                             "amount_cents": 50000, "description": "Forgotten",
                             "errors": []},
                        ])
        preview = self._preview(inside)
        self.assertEqual(preview.decisions[0].disposition,
                         statement_register.DISPOSITION_LOCKED)
        result = self._confirm(preview)
        self.assertEqual(result.movements_created, ())
        self.assertEqual(result.new_movement_count, 0)
        self.assertEqual([u["reason_code"] for u in result.untouched],
                         ["locked_range"])
        self.assertEqual(StatementMovement.objects.count(), 0)

        decision = preview.decisions[0]
        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationResolutionError):
            self._confirm(preview, resolutions={
                decision.decision_id: {
                    "action": statement_register_confirmation.ACTION_NEW_MOVEMENT,
                    "movement_id": None, "reason": "the lock should not stop me",
                }})
        self.assertEqual(StatementMovement.objects.count(), 0)

    def test_a_locked_range_still_accepts_evidence_only_links(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        movement = _register(_rows(first)[0])
        StatementReconciliation.objects.create(
            account=self.checking, period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30), status=RECONCILIATION_LOCKED,
            reviewed_by="owner", locked_at=None, note="synthetic lock")

        again = _stage(self.checking, SIGNED_MAPPING, "nov-copy.csv", FILE_B,
                       [dict(TWIN)])
        preview = self._preview(again)
        self.assertEqual(preview.decisions[0].disposition,
                         statement_register.DISPOSITION_REPLAY)
        result = self._confirm(preview)
        self.assertEqual([s["kind"] for s in result.sources_added],
                         [MOVEMENT_SOURCE_REIMPORT])
        self.assertEqual(result.new_movement_count, 0)
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(movement.sources.count(), 2)

    # --- stale, replayed and malformed requests -------------------------------
    def test_a_signature_change_in_the_source_facts_invalidates_the_plan(self):
        """The signature binds the normalized row facts, the mapping hash and the
        account's type/ownership/currency, so a confirmation cannot bind to a plan
        whose source facts or scope changed underneath it."""
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        preview = self._preview(staged)
        again = self._preview(staged)
        self.assertEqual(again.signature, preview.signature)
        self.assertEqual([d.decision_id for d in again.decisions],
                         [d.decision_id for d in preview.decisions])

        row = _rows(staged)[0]
        row.description = "Hardware, actually a refund"
        row.save(update_fields=["description"])
        changed = self._preview(staged)
        self.assertNotEqual(changed.signature, preview.signature)

        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationStalePreview):
            self._confirm(preview)
        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 0)

        result = self._confirm(changed)
        self.assertEqual(result.new_movement_count, 1)
        movement = StatementMovement.objects.get()
        self.assertEqual(movement.description, "Hardware, actually a refund")
        self.assertEqual(movement.amount_cents, -12000)
        self.assertEqual(movement.statement_date, date(2026, 11, 2))
        self.assert_no_ledger_activity()

    def test_a_signature_change_in_the_account_scope_invalidates_the_plan(self):
        """Nothing about the file changed, but the account this register belongs to
        is no longer the account the owner reviewed, so the plan is stale."""
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        preview = self._preview(staged)

        self.checking.ownership = OWNERSHIP_PERSONAL
        self.checking.save(update_fields=["ownership"])
        self.assertNotEqual(self._preview(staged).signature, preview.signature)

        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationStalePreview):
            self._confirm(preview)
        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 0)

    def test_a_stale_preview_is_refused_and_writes_nothing(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        preview = self._preview(first)
        _register(_rows(first)[0])  # someone else registered this row meanwhile

        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationStalePreview):
            self._confirm(preview)
        self.assertEqual(StatementMovementSource.objects.count(), 1)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 0)

    def test_a_conflicting_duplicate_decision_after_a_competing_confirm_is_stale(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        movement_id = self._confirm(self._preview(first)).created_movement_ids()[0]

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv",
                       FILE_B.replace(b"Hardware", b"Hardware again"), [
                           dict(TWIN, description="Hardware again")])
        stale_preview = self._preview(other)
        decision = stale_preview.decisions[0]

        # A competing confirmation links this very row to the movement first.
        self._confirm(self._preview(other), resolutions={
            decision.decision_id: {
                "action": statement_register_confirmation.ACTION_LINK_DUPLICATE,
                "movement_id": movement_id,
                "reason": "decided first",
            }})

        # The second, incompatible decision cannot rewrite that row's disposition.
        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationStalePreview):
            self._confirm(stale_preview, resolutions={
                decision.decision_id: {
                    "action": statement_register_confirmation.ACTION_NEW_MOVEMENT,
                    "movement_id": None, "reason": "decided differently",
                }})
        self.assertEqual(StatementMovement.objects.count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 2)
        self.assertEqual(StatementMovementSource.objects.filter(
            kind=MOVEMENT_SOURCE_OWNER_DUPLICATE).count(), 1)

    def test_an_exact_replay_of_a_request_returns_the_recorded_outcome(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        preview = self._preview(first)
        request_id = uuid.uuid4()
        resolutions = {}
        first_result = self._confirm(preview, request_id=request_id,
                                     resolutions=resolutions)
        movement_ids = first_result.created_movement_ids()
        movements_before = StatementMovement.objects.count()
        sources_before = StatementMovementSource.objects.count()

        replay = self._confirm(preview, request_id=request_id, resolutions=resolutions)
        self.assertTrue(replay.replayed)
        self.assertEqual(replay.receipt_id, first_result.receipt_id)
        self.assertEqual(replay.created_movement_ids(), movement_ids)
        self.assertEqual(replay.movements_created, first_result.movements_created)
        self.assertEqual(replay.sources_added, first_result.sources_added)
        self.assertEqual(replay.counts, first_result.counts)
        self.assertEqual(replay.input_signature, first_result.input_signature)
        self.assertEqual(StatementMovement.objects.count(), movements_before)
        self.assertEqual(StatementMovementSource.objects.count(), sources_before)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)

    def test_the_same_request_id_with_a_changed_payload_is_refused(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        preview = self._preview(first)
        request_id = uuid.uuid4()
        recorded = self._confirm(preview, request_id=request_id)
        movements_before = StatementMovement.objects.count()

        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationReplayConflict):
            self._confirm(preview, request_id=request_id, actor="someone-else")
        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationReplayConflict):
            self._confirm(preview, request_id=request_id,
                          expected_signature="f" * 64)
        self.assertEqual(StatementMovement.objects.count(), movements_before)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)
        self.assertEqual(StatementRegisterConfirmation.objects.get().actor, "owner")
        self.assertEqual(StatementMovementSource.objects.count(), 1)

    def test_a_malformed_request_is_refused_before_anything_is_written(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [dict(TWIN)])
        preview = self._preview(first)

        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationRequestError):
            statement_register_confirmation.confirm_register_import(
                first.pk, request_id="not-a-uuid", actor="owner",
                expected_signature=preview.signature)
        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationRequestError):
            self._confirm(preview, actor="   ")
        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationRequestError):
            self._confirm(preview, expected_signature="nope")
        with self.assertRaises(
                statement_register_confirmation.RegisterConfirmationRequestError):
            self._confirm(preview, resolutions={"x": "link it"})
        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 0)

    # --- failure and race behaviour -------------------------------------------
    def test_a_failure_after_a_write_rolls_the_whole_unit_back(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        preview = self._preview(first)
        real_apply = statement_register_confirmation._apply_plan

        def injected(plan, rows_by_id, account, actor_name, namespace):
            decision = plan["actions"][0]["decision"]
            row = rows_by_id[decision.row_id]
            StatementMovement.objects.create(
                account=account, original_row=row,
                statement_date=row.statement_date, amount_cents=row.amount_cents,
                currency=CURRENCY_USD, description=row.description or "",
                actor=actor_name)
            self.assertEqual(StatementMovement.objects.count(), 1)
            raise RuntimeError("injected failure after the first movement")

        with mock.patch.object(statement_register_confirmation, "_apply_plan",
                              side_effect=injected):
            with self.assertRaises(RuntimeError):
                self._confirm(preview)

        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementMovementSource.objects.count(), 0)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 0)
        self.assertEqual(first.rows.count(), 2)
        self.assert_no_ledger_activity()

        # The same request can be applied cleanly afterwards: nothing was half-done.
        result = self._confirm(preview)
        self.assertEqual(result.new_movement_count, 2)
        self.assertEqual(StatementMovement.objects.count(), 2)

    def test_a_serialization_refusal_is_retried_against_the_same_plan(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        preview = self._preview(first)
        calls = {"n": 0}
        real_apply = statement_register_confirmation._apply_plan

        def flaky(plan, rows_by_id, account, actor_name, namespace):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OperationalError("database is locked")
            return real_apply(plan, rows_by_id, account, actor_name, namespace)

        with mock.patch.object(statement_register_confirmation, "_apply_plan",
                              side_effect=flaky):
            result = self._confirm(preview)

        self.assertEqual(calls["n"], 2)
        self.assertFalse(result.replayed)
        self.assertEqual(result.new_movement_count, 2)
        self.assertEqual(StatementMovement.objects.count(), 2)
        self.assertEqual(StatementMovementSource.objects.count(), 2)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)

    def test_an_expected_identity_collision_is_retried_with_the_same_decisions(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        preview = self._preview(first)
        calls = {"n": 0}
        real_apply = statement_register_confirmation._apply_plan

        def colliding(plan, rows_by_id, account, actor_name, namespace):
            calls["n"] += 1
            if calls["n"] == 1:
                raise IntegrityError(
                    "UNIQUE constraint failed: "
                    "ledger_statement_movement_source.source_row_id")
            return real_apply(plan, rows_by_id, account, actor_name, namespace)

        with mock.patch.object(statement_register_confirmation, "_apply_plan",
                              side_effect=colliding):
            result = self._confirm(preview)

        self.assertEqual(calls["n"], 2)
        self.assertEqual([e["ordinal"] for e in result.movements_created], [1, 2])
        self.assertEqual([e["amount_cents"] for e in result.movements_created],
                         [-12000, -12000])
        self.assertEqual(StatementMovement.objects.count(), 2)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 1)

    def test_an_unexpected_integrity_failure_is_not_relabelled_as_a_race(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        preview = self._preview(first)
        calls = {"n": 0}

        def broken(plan, rows_by_id, account, actor_name, namespace):
            calls["n"] += 1
            raise IntegrityError(
                "UNIQUE constraint failed: ledger_expense_capture.capture_token")

        with mock.patch.object(statement_register_confirmation, "_apply_plan",
                              side_effect=broken):
            with self.assertRaises(IntegrityError):
                self._confirm(preview)

        self.assertEqual(calls["n"], 1)  # never retried: this is not a race
        self.assertEqual(StatementMovement.objects.count(), 0)
        self.assertEqual(StatementRegisterConfirmation.objects.count(), 0)

    def test_a_confirmation_never_posts_or_classifies_anything(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A,
                       [dict(TWIN), dict(TWIN)])
        other = _stage(self.card, SIGNED_MAPPING, "card.csv", FILE_B, [dict(TWIN)])
        self._confirm(self._preview(first))
        self._confirm(self._preview(other))

        self.assert_no_ledger_activity()
        # Movements stay account-scoped: no cross-account sharing, no transfer,
        # no recount of any checkpoint.
        self.assertEqual(
            StatementMovement.objects.filter(account=self.checking).count(), 2)
        self.assertEqual(
            StatementMovement.objects.filter(account=self.card).count(), 1)
        self.assertEqual(StatementMovementSource.objects.count(), 3)
        self.assertEqual(StatementImport.objects.count(), 2)
        self.assertEqual(StatementImportRow.objects.count(), 3)
