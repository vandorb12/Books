"""M6-002 (first half): tests for the read-only register-identity preview.

Everything is synthetic and account-scoped. Covered: a first file holding two
identical-looking purchases; an exact byte replay of both occurrences; the same
date/cents in another file as an overlap flag; cross-account reuse of an id; a
trusted id whose facts conflict; an id with no reviewed namespace; a formally
locked checkpoint; invalid rows and file-level errors; a zero-amount source;
the same bytes under two account-scoped mappings; already-reviewed rows; stable
decision ids; one trusted id repeated inside one file; a locked range that still
reports a strong existing link as evidence; two strong links that disagree; a
signature that binds the row facts, mapping hash and account scope; and that the
preview writes nothing and posts nothing.
"""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import FrozenInstanceError
from datetime import date

from django.core.exceptions import ValidationError
from django.test import TestCase

from core import statement_imports, statement_register
from core.models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    ACCOUNT_TYPE_OTHER,
    CURRENCY_USD,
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
)

SIGNED_MAPPING = {
    "date": "date", "description": "description", "amount": "amount",
    "date_format": "%Y-%m-%d", "delimiter": ",",
    "polarity": "positive_is_increase",
}
SPLIT_MAPPING = {
    "date": "date", "description": "description", "debit": "debit",
    "credit": "credit", "date_format": "%Y-%m-%d", "delimiter": ";",
    "polarity": "debit_is_increase",
}
NAMESPACE = "synthetic-inst-1"

FILE_A = (b"date,description,amount\n"
          b"2026-11-02,Hardware,-120.00\n"
          b"2026-11-02,Hardware,-120.00\n")
FILE_B = b"date,description,amount\n2026-11-02,Hardware,-120.00\n"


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


def _register(row, namespace=None, external_id=None, amount_cents=None):
    """Test-side stand-in for a later confirmed registration of one row."""
    account = row.statement_import.profile.account
    movement = StatementMovement.objects.create(
        account=account, original_row=row,
        statement_date=row.statement_date,
        amount_cents=row.amount_cents if amount_cents is None else amount_cents,
        currency=row.currency or CURRENCY_USD,
        description=row.description or "",
        external_namespace=namespace, external_id=external_id,
        actor="owner")
    StatementMovementSource.objects.create(
        movement=movement, source_row=row, kind=MOVEMENT_SOURCE_ORIGINAL,
        actor="owner", reason="synthetic original occurrence")
    return movement


class RegisterPreviewTests(TestCase):
    def setUp(self):
        self.checking = FinancialAccount.objects.create(
            name="Business checking", account_type=ACCOUNT_TYPE_CHECKING,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        self.card = FinancialAccount.objects.create(
            name="Business card", account_type=ACCOUNT_TYPE_CREDIT_CARD,
            ownership="business", currency=CURRENCY_USD, is_active=True)

    # --- first file ---------------------------------------------------------
    def test_two_identical_looking_rows_in_a_first_file_are_two_movements(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        preview = statement_register.preview_register_import(first.pk)

        self.assertEqual([d.disposition for d in preview.decisions],
                         [statement_register.DISPOSITION_NEW,
                          statement_register.DISPOSITION_NEW])
        self.assertEqual([d.reason_code for d in preview.decisions],
                         ["distinct_repeat_in_one_file"] * 2)
        self.assertTrue(all(d.creates_movement for d in preview.decisions))
        self.assertTrue(all(d.source_kind == MOVEMENT_SOURCE_ORIGINAL
                            for d in preview.decisions))
        self.assertTrue(all(d.candidate_movement_ids == () for d in preview.decisions))
        self.assertNotEqual(preview.decisions[0].decision_id,
                            preview.decisions[1].decision_id)
        self.assertIn("separate occurrences", preview.decisions[0].reason)
        self.assertEqual(preview.proposed_new_movement_count, 2)
        self.assertEqual(preview.proposed_new_movement_total_cents, -24000)
        self.assertEqual(preview.counts, {statement_register.DISPOSITION_NEW: 2})
        self.assertEqual(StatementMovement.objects.count(), 0)

    # --- exact byte replay --------------------------------------------------
    def test_exact_replay_matches_both_occurrences_of_the_same_file(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        movements = [_register(row) for row in _rows(first)]

        again = _stage(self.checking, SIGNED_MAPPING, "nov-copy.csv", FILE_A, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        preview = statement_register.preview_register_import(again.pk)

        self.assertEqual([d.disposition for d in preview.decisions],
                         [statement_register.DISPOSITION_REPLAY] * 2)
        self.assertEqual([d.candidate_movement_ids for d in preview.decisions],
                         [(movements[0].pk,), (movements[1].pk,)])
        self.assertEqual([d.reason_code for d in preview.decisions],
                         ["exact_file_replay"] * 2)
        self.assertTrue(all(d.source_kind == MOVEMENT_SOURCE_REIMPORT
                            for d in preview.decisions))
        self.assertFalse(any(d.creates_movement for d in preview.decisions))
        self.assertEqual(preview.proposed_new_movement_count, 0)
        self.assertEqual(preview.proposed_new_movement_total_cents, 0)

    def test_repreviewing_a_registered_file_reports_it_as_already_reviewed(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        movements = [_register(row) for row in _rows(first)]

        preview = statement_register.preview_register_import(first.pk)
        self.assertEqual([d.disposition for d in preview.decisions],
                         [statement_register.DISPOSITION_LINKED] * 2)
        self.assertEqual([d.candidate_movement_ids for d in preview.decisions],
                         [(movements[0].pk,), (movements[1].pk,)])
        self.assertEqual([d.reason_code for d in preview.decisions],
                         ["already_reviewed"] * 2)

    # --- weak overlap -------------------------------------------------------
    def test_same_date_and_cents_in_another_file_is_an_overlap_flag(self):
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        movement = _register(_rows(first)[0])

        other = _stage(self.checking, SIGNED_MAPPING, "other-bank.csv",
                       FILE_B.replace(b"Hardware", b"Hardware again"), [
                           {"statement_date": date(2026, 11, 2),
                            "amount_cents": -12000,
                            "description": "Hardware again", "errors": []},
                       ])
        preview = statement_register.preview_register_import(other.pk)

        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_OVERLAP)
        self.assertEqual(decision.reason_code, "weak_overlap_in_another_file")
        self.assertEqual(decision.candidate_movement_ids, (movement.pk,))
        self.assertFalse(decision.creates_movement)
        self.assertIsNone(decision.source_kind)
        self.assertIn("only the owner", decision.reason)

    # --- external ids -------------------------------------------------------
    def test_an_id_reused_across_accounts_is_never_trusted(self):
        card_file = _stage(self.card, SIGNED_MAPPING, "card.csv",
                           b"date,description,amount\n2026-11-02,Hardware,-120.00\n", [
                               {"statement_date": date(2026, 11, 2),
                                "amount_cents": -12000, "description": "Hardware",
                                "external_id": "777", "errors": []},
                           ])
        _register(_rows(card_file)[0], namespace=NAMESPACE, external_id="777")

        checking_file = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                               b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n", [
                                   {"statement_date": date(2026, 11, 2),
                                    "amount_cents": -12000, "description": "Hardware",
                                    "external_id": "777", "errors": []},
                               ])
        preview = statement_register.preview_register_import(
            checking_file.pk, trusted_namespace=NAMESPACE)

        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_NEW)
        self.assertEqual(decision.candidate_movement_ids, ())
        self.assertIn("never trusted across accounts", decision.reason)

    def test_a_trusted_id_with_incompatible_facts_stays_needs_review(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n", [
                            {"statement_date": date(2026, 11, 2),
                             "amount_cents": -12000, "description": "Hardware",
                             "external_id": "777", "errors": []},
                        ])
        row = _rows(staged)[0]
        movement = _register(row, namespace=NAMESPACE, external_id="777",
                             amount_cents=-12500)

        repeat = _stage(self.checking, SIGNED_MAPPING, "bank-2.csv",
                        b"date,description,amount,id\n2026-11-04,Hardware,-120.00,777\n", [
                            {"statement_date": date(2026, 11, 4),
                             "amount_cents": -12000, "description": "Hardware",
                             "external_id": "777", "errors": []},
                        ])
        preview = statement_register.preview_register_import(
            repeat.pk, trusted_namespace=NAMESPACE)

        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_REVIEW)
        self.assertEqual(decision.reason_code, "trusted_id_conflict")
        self.assertEqual(decision.candidate_movement_ids, (movement.pk,))
        self.assertFalse(decision.creates_movement)

    def test_a_matching_trusted_id_is_accepted_against_the_same_movement(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n", [
                            {"statement_date": date(2026, 11, 2),
                             "amount_cents": -12000, "description": "Hardware",
                             "external_id": "777", "errors": []},
                        ])
        movement = _register(_rows(staged)[0], namespace=NAMESPACE,
                             external_id="777")

        repeat = _stage(self.checking, SIGNED_MAPPING, "bank-2.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware (again),-120.00,777\n", [
                            {"statement_date": date(2026, 11, 2),
                             "amount_cents": -12000, "description": "Hardware (again)",
                             "external_id": "777", "errors": []},
                        ])
        preview = statement_register.preview_register_import(
            repeat.pk, trusted_namespace=NAMESPACE)

        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_TRUSTED)
        self.assertEqual(decision.candidate_movement_ids, (movement.pk,))
        self.assertEqual(decision.source_kind, MOVEMENT_SOURCE_TRUSTED_ID)
        self.assertFalse(decision.creates_movement)

    def test_one_trusted_id_on_two_rows_of_the_same_file_proposes_neither(self):
        """A stable id names one economic event. When it appears twice in one
        file it names no row: both rows stay in Needs Review even though their
        amounts match, and neither may be proposed as a new movement."""
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n"
                        b"2026-11-02,Hardware,-120.00,900\n"
                        b"2026-11-02,Hardware,-120.00,900\n", [
                            {"statement_date": date(2026, 11, 2),
                             "amount_cents": -12000, "description": "Hardware",
                             "external_id": "900", "errors": []},
                            {"statement_date": date(2026, 11, 2),
                             "amount_cents": -12000, "description": "Hardware",
                             "external_id": "900", "errors": []},
                        ])
        preview = statement_register.preview_register_import(
            staged.pk, trusted_namespace=NAMESPACE)

        self.assertEqual([d.disposition for d in preview.decisions],
                         [statement_register.DISPOSITION_REVIEW] * 2)
        self.assertEqual([d.reason_code for d in preview.decisions],
                         ["repeated_trusted_id_in_one_file"] * 2)
        self.assertFalse(any(d.creates_movement for d in preview.decisions))
        self.assertEqual(preview.proposed_new_movement_count, 0)
        self.assertIn("names one economic event", preview.decisions[0].reason)

        # Without the reviewed namespace the ids are untrusted, so the rows are
        # two ordinary distinct occurrences, exactly as before.
        untrusted = statement_register.preview_register_import(staged.pk)
        self.assertEqual([d.disposition for d in untrusted.decisions],
                         [statement_register.DISPOSITION_NEW] * 2)
        self.assertEqual(untrusted.proposed_new_movement_count, 2)

    def test_without_a_reviewed_namespace_an_id_is_never_trusted(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                        b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n", [
                            {"statement_date": date(2026, 11, 2),
                             "amount_cents": -12000, "description": "Hardware",
                             "external_id": "777", "errors": []},
                        ])
        _register(_rows(staged)[0], namespace=NAMESPACE, external_id="777",
                  amount_cents=-12500)

        repeat = _stage(self.checking, SIGNED_MAPPING, "bank-2.csv",
                        b"date,description,amount,id\n2026-11-04,Hardware,-120.00,777\n", [
                            {"statement_date": date(2026, 11, 4),
                             "amount_cents": -12000, "description": "Hardware",
                             "external_id": "777", "errors": []},
                        ])
        preview = statement_register.preview_register_import(repeat.pk)

        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_NEW)
        self.assertEqual(decision.candidate_movement_ids, ())
        self.assertIsNone(preview.trusted_namespace)
        self.assertIn("kept for reading only", decision.reason)

    def test_a_blank_namespace_is_refused_instead_of_silently_trusting_ids(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "bank.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        with self.assertRaises(statement_register.RegisterNamespaceError):
            statement_register.preview_register_import(staged.pk, trusted_namespace="   ")

    # --- locked ranges ------------------------------------------------------
    def test_a_formally_locked_checkpoint_refuses_a_new_movement(self):
        StatementReconciliation.objects.create(
            account=self.checking, period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30), status=RECONCILIATION_LOCKED,
            reviewed_by="owner", locked_at=None, note="synthetic lock")
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        movement = _register(_rows(first)[0])

        inside = _stage(self.checking, SIGNED_MAPPING, "late.csv",
                        b"date,description,amount\n2026-11-15,Forgotten entry,500.00\n", [
                            {"statement_date": date(2026, 11, 15),
                             "amount_cents": 50000, "description": "forgotten",
                             "errors": []},
                        ])
        overlapping = _stage(self.checking, SIGNED_MAPPING, "dup.csv",
                             b"date,description,amount\n2026-11-02,Hardware again,-120.00\n", [
                                 {"statement_date": date(2026, 11, 2),
                                  "amount_cents": -12000, "description": "Hardware again",
                                  "errors": []},
                             ])

        blocked = statement_register.preview_register_import(inside.pk)
        self.assertEqual(blocked.decisions[0].disposition,
                         statement_register.DISPOSITION_LOCKED)
        self.assertEqual(blocked.decisions[0].reason_code, "locked_range")
        self.assertFalse(blocked.decisions[0].creates_movement)
        self.assertEqual(blocked.proposed_new_movement_count, 0)
        self.assertIn("formally locked checkpoint", blocked.decisions[0].reason)

        surfaced = statement_register.preview_register_import(overlapping.pk)
        self.assertEqual(surfaced.decisions[0].disposition,
                         statement_register.DISPOSITION_LOCKED)
        self.assertEqual(surfaced.decisions[0].candidate_movement_ids, (movement.pk,))

        outside = _stage(self.checking, SIGNED_MAPPING, "dec.csv",
                         b"date,description,amount\n2026-12-02,Printer,80.00\n", [
                             {"statement_date": date(2026, 12, 2),
                              "amount_cents": -8000, "description": "Printer",
                              "errors": []},
                         ])
        allowed = statement_register.preview_register_import(outside.pk)
        self.assertEqual(allowed.decisions[0].disposition,
                         statement_register.DISPOSITION_NEW)

    def test_a_locked_range_still_reports_a_strong_existing_link_as_evidence(self):
        """What a formal lock refuses is a *new* movement. A link that only adds
        provenance to a movement this account already holds — the same bytes at
        the same record position, or a trusted id that already names it — is
        evidence, not a new movement, so the lock does not hide it."""
        first = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        movement = _register(_rows(first)[0])
        StatementReconciliation.objects.create(
            account=self.checking, period_start=date(2026, 11, 1),
            period_end=date(2026, 11, 30), status=RECONCILIATION_LOCKED,
            reviewed_by="owner", locked_at=None, note="synthetic lock")

        replay = _stage(self.checking, SIGNED_MAPPING, "nov-copy.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        replayed = statement_register.preview_register_import(replay.pk)
        self.assertEqual(replayed.decisions[0].disposition,
                         statement_register.DISPOSITION_REPLAY)
        self.assertEqual(replayed.decisions[0].candidate_movement_ids, (movement.pk,))
        self.assertEqual(replayed.decisions[0].source_kind, MOVEMENT_SOURCE_REIMPORT)
        self.assertFalse(replayed.decisions[0].creates_movement)

        # A row whose two strong links name different movements is a conflict,
        # not a guess.
        bank = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                      b"date,description,amount,id\n2026-11-02,Hardware,-120.00,777\n", [
                          {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
                           "description": "Hardware", "external_id": "777",
                           "errors": []},
                      ])
        StatementMovement.objects.filter(pk=movement.pk).update(
            external_namespace=NAMESPACE, external_id="777")
        trusted = statement_register.preview_register_import(
            bank.pk, trusted_namespace=NAMESPACE)
        self.assertEqual(trusted.decisions[0].disposition,
                         statement_register.DISPOSITION_TRUSTED)
        self.assertEqual(trusted.decisions[0].candidate_movement_ids, (movement.pk,))
        self.assertFalse(trusted.decisions[0].creates_movement)

    def test_a_row_whose_two_strong_links_disagree_is_reported_not_guessed(self):
        """The same record position replays one movement, while the trusted id on
        that row names a different one. The preview names both candidates and
        refuses to pick, instead of quietly choosing the stronger-looking link."""
        original = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        replayed_movement = _register(_rows(original)[0])

        other_file = _stage(self.checking, SIGNED_MAPPING, "bank.csv",
                            b"date,description,amount,id\n2026-11-09,Hardware,-125.00,777\n", [
                                {"statement_date": date(2026, 11, 9),
                                 "amount_cents": -12500, "description": "Hardware",
                                 "external_id": "777", "errors": []},
                            ])
        trusted_movement = _register(_rows(other_file)[0], namespace=NAMESPACE,
                                     external_id="777")

        conflict = _stage(self.checking, SIGNED_MAPPING, "nov-copy.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "external_id": "777", "errors": []},
        ])
        preview = statement_register.preview_register_import(
            conflict.pk, trusted_namespace=NAMESPACE)

        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_REVIEW)
        self.assertEqual(decision.reason_code, "replay_and_trusted_id_disagree")
        self.assertEqual(decision.candidate_movement_ids,
                         tuple(sorted({replayed_movement.pk, trusted_movement.pk})))
        self.assertFalse(decision.creates_movement)
        self.assertIn("the two strong links disagree", decision.reason)

    # --- invalid rows and files --------------------------------------------
    def test_unparsable_rows_and_file_errors_are_never_activity(self):
        broken_row = _stage(self.checking, SIGNED_MAPPING, "bad-row.csv",
                            b"date,description,amount\nnot-a-date,Hardware,-120.00\n"
                            b"2026-11-03,Coffee,4.50\n", [
                                {"statement_date": None, "amount_cents": -12000,
                                 "description": "Hardware",
                                 "errors": ["date 'not-a-date' does not match "
                                           "%Y-%m-%d"]},
                                {"statement_date": date(2026, 11, 3),
                                 "amount_cents": -450, "description": "Coffee",
                                 "errors": []},
                            ])
        preview = statement_register.preview_register_import(broken_row.pk)
        self.assertEqual([d.disposition for d in preview.decisions],
                         [statement_register.DISPOSITION_INVALID,
                          statement_register.DISPOSITION_NEW])
        self.assertEqual(preview.decisions[0].reason_code, "row_has_parser_errors")
        self.assertEqual(preview.decisions[0].row_errors,
                         ("date 'not-a-date' does not match %Y-%m-%d",))
        self.assertIn("does not match %Y-%m-%d", preview.decisions[0].reason)

        missing_amount = _stage(self.checking, SIGNED_MAPPING, "no-amount.csv",
                                b"date,description,amount\n2026-11-03,Coffee,\n", [
                                    {"statement_date": date(2026, 11, 3),
                                     "amount_cents": None, "description": "Coffee",
                                     "errors": []},
                                ])
        preview = statement_register.preview_register_import(missing_amount.pk)
        self.assertEqual(preview.decisions[0].reason_code, "row_not_parsed")
        self.assertEqual(preview.decisions[0].disposition,
                         statement_register.DISPOSITION_INVALID)

        broken_file = _stage(self.checking, SIGNED_MAPPING, "broken.csv",
                             b"date,description,amount\n2026-11-03,Coffee,4.50\n",
                             [{"statement_date": date(2026, 11, 3),
                               "amount_cents": -450, "description": "Coffee",
                               "errors": []}],
                             file_errors=["duplicate header name: 'amount'"])
        preview = statement_register.preview_register_import(broken_file.pk)
        self.assertEqual([d.reason_code for d in preview.decisions],
                         ["file_level_errors"])
        self.assertEqual(preview.proposed_new_movement_count, 0)

    # --- zero amounts -------------------------------------------------------
    def test_a_zero_amount_row_is_a_valid_no_balance_change_source(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "zero.csv",
                        b"date,description,amount\n2026-11-05,Reversal,0.00\n", [
                            {"statement_date": date(2026, 11, 5),
                             "amount_cents": 0, "description": "Reversal",
                             "errors": []},
                        ])
        preview = statement_register.preview_register_import(staged.pk)
        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_NEW)
        self.assertEqual(decision.amount_cents, 0)
        self.assertTrue(decision.creates_movement)
        self.assertIn("no-balance-change", decision.reason)
        self.assertEqual(preview.proposed_new_movement_total_cents, 0)

        # The accepted schema keeps a zero-amount source instead of refusing it.
        movement = StatementMovement(
            account=self.checking, original_row=_rows(staged)[0],
            statement_date=date(2026, 11, 5), amount_cents=0, currency=CURRENCY_USD,
            description="Reversal", actor="owner")
        movement.full_clean()
        movement.save()
        self.assertEqual(StatementMovement.objects.get(pk=movement.pk).amount_cents, 0)

    # --- same bytes, two interpretations ------------------------------------
    def test_the_same_bytes_under_a_different_mapping_require_explicit_review(self):
        signed = _stage(self.checking, SIGNED_MAPPING, "dup-mapping.csv",
                        b"date,description,amount\n2026-11-02,Hardware,-120.00\n", [
                            {"statement_date": date(2026, 11, 2),
                             "amount_cents": -12000, "description": "Hardware",
                             "errors": []},
                        ])
        movement = _register(_rows(signed)[0])

        split = _stage(self.checking, SPLIT_MAPPING, "dup-mapping-split.csv",
                       b"date;description;debit;credit\n2026-11-02;Hardware;120.00;\n", [
                           {"statement_date": date(2026, 11, 2),
                            "amount_cents": -12000, "description": "Hardware",
                            "errors": []},
                       ])
        # Deliberately identical recorded bytes: the interpretation differs, not
        # the file, which is exactly the case the ticket refuses to guess at.
        split.file_sha256 = signed.file_sha256
        split.byte_length = signed.byte_length
        split.save()

        preview = statement_register.preview_register_import(split.pk)
        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_REVIEW)
        self.assertEqual(decision.reason_code, "same_bytes_different_mapping")
        self.assertEqual(decision.candidate_movement_ids, (movement.pk,))
        self.assertNotEqual(preview.mapping_hash, signed.profile.mapping_hash)
        self.assertIn("explicit owner decision", decision.reason)

    # --- read-only, deterministic, unbound ----------------------------------
    def test_the_preview_writes_nothing_posts_nothing_and_repeats_exactly(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_A, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        before = {
            "imports": StatementImport.objects.count(),
            "profiles": StatementImportProfile.objects.count(),
            "rows": StatementImportRow.objects.count(),
            "movements": StatementMovement.objects.count(),
            "sources": StatementMovementSource.objects.count(),
            "journal": JournalEntry.objects.count(),
            "postings": PostingRecord.objects.count(),
        }
        first = statement_register.preview_register_import(staged.pk)
        second = statement_register.preview_register_import(staged.pk)

        after = {
            "imports": StatementImport.objects.count(),
            "profiles": StatementImportProfile.objects.count(),
            "rows": StatementImportRow.objects.count(),
            "movements": StatementMovement.objects.count(),
            "sources": StatementMovementSource.objects.count(),
            "journal": JournalEntry.objects.count(),
            "postings": PostingRecord.objects.count(),
        }
        self.assertEqual(before, after)
        self.assertEqual(after["movements"], 0)
        self.assertEqual(after["journal"], 0)
        self.assertEqual(after["postings"], 0)

        self.assertEqual(first.signature, second.signature)
        self.assertEqual([d.decision_id for d in first.decisions],
                         [d.decision_id for d in second.decisions])
        self.assertEqual(first.as_dict(), second.as_dict())
        self.assertEqual([d.ordinal for d in first.decisions], [1, 2])

        # A decision is immutable, and a registered row changes the plan a
        # later confirmation would have to bind to.
        with self.assertRaises(FrozenInstanceError):
            first.decisions[0].disposition = statement_register.DISPOSITION_LINKED
        _register(_rows(staged)[0])
        changed = statement_register.preview_register_import(staged.pk)
        self.assertNotEqual(changed.signature, first.signature)
        self.assertEqual(changed.decisions[0].disposition,
                         statement_register.DISPOSITION_LINKED)
        self.assertEqual(changed.decisions[1].disposition,
                         statement_register.DISPOSITION_NEW)

    def test_the_signature_binds_the_row_facts_mapping_and_account_scope(self):
        """Two previews with the same decision ids but different source facts, a
        different mapping version, or a different account scope must not share a
        signature: a confirmation can only bind to the plan the owner reviewed."""
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        before = statement_register.preview_register_import(staged.pk)
        self.assertEqual(before.mapping_hash,
                         statement_imports.mapping_fingerprint(SIGNED_MAPPING))
        self.assertEqual(before.signature,
                         statement_register.preview_register_import(staged.pk).signature)

        row = _rows(staged)[0]
        row.description = "Hardware, actually a refund"
        row.save(update_fields=["description"])
        self.assertNotEqual(statement_register.preview_register_import(
            staged.pk).signature, before.signature)
        row.description = "Hardware"
        row.save(update_fields=["description"])
        self.assertEqual(statement_register.preview_register_import(
            staged.pk).signature, before.signature)

        # The same bytes and rows, but the account is no longer the business
        # account the owner reviewed: the account scope is part of the plan.
        self.checking.ownership = OWNERSHIP_PERSONAL
        self.checking.save(update_fields=["ownership"])
        scoped = statement_register.preview_register_import(staged.pk)
        self.assertNotEqual(scoped.signature, before.signature)
        self.assertEqual(scoped.account_id, before.account_id)
        self.assertEqual(scoped.file_sha256, before.file_sha256)

    def test_a_missing_import_or_an_account_without_a_balance_direction_is_refused(self):
        with self.assertRaises(statement_register.RegisterImportMissing):
            statement_register.preview_register_import(999999)

        odd = FinancialAccount.objects.create(
            name="Odd account", account_type=ACCOUNT_TYPE_OTHER,
            ownership="business", currency=CURRENCY_USD, is_active=True)
        staged = _stage(odd, SIGNED_MAPPING, "odd.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        with self.assertRaises(statement_register.RegisterAccountError):
            statement_register.preview_register_import(staged.pk)
        self.assertEqual(StatementMovement.objects.count(), 0)

    def test_a_row_bound_to_two_movements_is_reported_not_resolved(self):
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        row = _rows(staged)[0]
        first = StatementMovement.objects.create(
            account=self.checking, original_row=row,
            statement_date=row.statement_date, amount_cents=row.amount_cents,
            currency=CURRENCY_USD, description="Hardware", actor="owner")
        other = _stage(self.checking, SIGNED_MAPPING, "other.csv",
                       FILE_B.replace(b"Hardware", b"Other"), [
                           {"statement_date": date(2026, 11, 2),
                            "amount_cents": -12000, "description": "Other",
                            "errors": []},
                       ])
        second = _register(_rows(other)[0])
        StatementMovementSource.objects.create(
            movement=second, source_row=row, kind=MOVEMENT_SOURCE_REIMPORT,
            actor="owner", reason="synthetic impossible binding")

        preview = statement_register.preview_register_import(staged.pk)
        decision = preview.decisions[0]
        self.assertEqual(decision.disposition, statement_register.DISPOSITION_REVIEW)
        self.assertEqual(decision.reason_code, "row_bound_to_multiple_movements")
        self.assertEqual(decision.candidate_movement_ids, (first.pk, second.pk))

    def test_validation_still_names_the_actors_it_needs(self):
        # The preview never creates anything, so the model guards are checked
        # directly: an accepted movement and an owner duplicate both need an actor.
        staged = _stage(self.checking, SIGNED_MAPPING, "nov.csv", FILE_B, [
            {"statement_date": date(2026, 11, 2), "amount_cents": -12000,
             "description": "Hardware", "errors": []},
        ])
        row = _rows(staged)[0]
        movement = StatementMovement.objects.create(
            account=self.checking, original_row=row,
            statement_date=row.statement_date, amount_cents=row.amount_cents,
            currency=CURRENCY_USD, description="Hardware", actor="owner")
        with self.assertRaises(ValidationError):
            StatementMovementSource(
                movement=movement, source_row=row,
                kind=MOVEMENT_SOURCE_ORIGINAL, actor="  ").full_clean()
        with self.assertRaises(ValidationError):
            StatementMovementSource(
                movement=movement, source_row=row,
                kind=MOVEMENT_SOURCE_OWNER_DUPLICATE, actor="owner", reason="").full_clean()
        with self.assertRaises(ValidationError):
            StatementMovement(
                account=self.checking, original_row=row,
                statement_date=row.statement_date, amount_cents=-1,
                external_namespace="ns", external_id=None, actor="owner").full_clean()
