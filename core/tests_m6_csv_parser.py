"""Focused unittest cases for core.statement_csv (M6-001, first half).

All fixtures are synthetic bytes; no real statements or private data.
"""

import dataclasses
import datetime
import unittest

from core.statement_csv import (
    MAX_AMOUNT_DIGITS,
    MAX_DATA_ROWS,
    MAX_FILE_BYTES,
    StatementMappingError,
    StatementParsePreview,
    StatementRowPreview,
    parse_statement_csv,
)


def signed_map(**overrides):
    mapping = {
        "date": "Date",
        "description": "Description",
        "amount": "Amount",
        "date_format": "%Y-%m-%d",
        "delimiter": ",",
        "polarity": "positive_is_increase",
    }
    mapping.update(overrides)
    return mapping


def split_map(**overrides):
    mapping = {
        "date": "Date",
        "description": "Description",
        "debit": "Debit",
        "credit": "Credit",
        "date_format": "%Y-%m-%d",
        "delimiter": ",",
        "polarity": "debit_is_increase",
    }
    mapping.update(overrides)
    return mapping


class SignedModeTests(unittest.TestCase):
    def test_checking_signed_comma(self):
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,Client payment,1500.00\n"
            b"2026-11-02,Bank fee,-25.00\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertTrue(preview.ok)
        self.assertEqual(preview.file_errors, ())
        self.assertEqual(preview.header, ("Date", "Description", "Amount"))
        self.assertEqual(preview.delimiter, ",")
        self.assertEqual(preview.mode, "signed")
        self.assertEqual(len(preview.rows), 2)
        first, second = preview.rows
        self.assertEqual((first.ordinal, first.line_start, first.line_end),
                         (1, 2, 2))
        self.assertEqual(first.normalized_date, datetime.date(2026, 11, 1))
        self.assertEqual(first.amount_delta_cents, 150_000)
        self.assertEqual(first.raw_amount, "1500.00")
        self.assertEqual(first.description, "Client payment")
        self.assertEqual(first.currency, "USD")
        self.assertIsNone(first.external_id)
        self.assertEqual(second.amount_delta_cents, -2_500)
        self.assertEqual(second.raw_amount, "-25.00")
        self.assertEqual(preview.valid_row_count, 2)
        self.assertEqual(preview.error_row_count, 0)
        self.assertEqual(preview.total_delta_cents, 147_500)
        self.assertEqual(preview.total_increase_cents, 150_000)
        self.assertEqual(preview.total_decrease_cents, 2_500)

    def test_card_signed_reversed_polarity(self):
        # A card export that shows charges as negative amounts: positive
        # means the amount owed decreased (a payment), so a negative raw
        # charge must normalize to a positive owed-balance delta.
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,Hardware purchase,-120.50\n"
            b"2026-11-05,Card payment,200.00\n"
        )
        preview = parse_statement_csv(
            content,
            signed_map(polarity="positive_is_decrease"),
            is_card=True,
        )
        self.assertTrue(preview.ok)
        self.assertTrue(preview.is_card)
        self.assertEqual(preview.rows[0].amount_delta_cents, 12_050)
        self.assertEqual(preview.rows[1].amount_delta_cents, -20_000)
        self.assertEqual(preview.total_delta_cents, -7_950)

    def test_bom_and_dollar_prefix(self):
        content = (
            "\ufeffDate,Description,Amount\r\n"
            "2026-11-01,Invoice #7 paid,$950.00\r\n"
            "2026-11-02,Refund,-$15.00\r\n"
        ).encode("utf-8")
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertTrue(preview.ok)
        self.assertEqual(preview.rows[0].amount_delta_cents, 95_000)
        self.assertEqual(preview.rows[0].raw_amount, "$950.00")
        self.assertEqual(preview.rows[1].amount_delta_cents, -1_500)
        self.assertEqual(preview.rows[1].raw_amount, "-$15.00")

    def test_valid_amount_grammar(self):
        cases = [
            ("1.5", 150),
            ("10", 1_000),
            ("0.05", 5),
            ("+$7.50", 750),
            ("-$25.10", -2_510),
            ("0", 0),
            ("-0.00", 0),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                content = (
                    b"Date,Description,Amount\n"
                    b"2026-11-01,item," + raw.encode("ascii") + b"\n"
                )
                preview = parse_statement_csv(content, signed_map(),
                                              is_card=False)
                self.assertTrue(preview.ok)
                self.assertEqual(preview.rows[0].amount_delta_cents, expected)
                self.assertEqual(preview.rows[0].raw_amount, raw)

    def test_invalid_amount_grammar(self):
        invalid = ["1.234", "1e2", "12.", ".5", "--5", "1.2a", "abc", "1,234.56"]
        for raw in invalid:
            with self.subTest(raw=raw):
                content = (
                    "Date;Description;Amount\n"
                    "2026-11-01;item;" + raw + "\n"
                ).encode("utf-8")
                preview = parse_statement_csv(content,
                                              signed_map(delimiter=";"),
                                              is_card=False)
                self.assertFalse(preview.ok)
                row = preview.rows[0]
                self.assertEqual(row.amount_delta_cents, None)
                self.assertEqual(row.raw_amount, raw)
                self.assertTrue(row.errors)
                self.assertEqual(preview.valid_row_count, 0)
                self.assertEqual(preview.error_row_count, 1)
                self.assertEqual(preview.total_delta_cents, 0)

    def test_missing_amount_signed(self):
        content = b"Date,Description,Amount\n2026-11-01,item,\n"
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertIn("missing amount", preview.rows[0].errors)

    def test_header_only_file_is_not_statement_coverage(self):
        # Headers alone are never statement coverage: a file whose only
        # content is the header row has zero data rows and is not ok.
        content = b"Date,Description,Amount\n"
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertTrue(any("no data rows" in e for e in preview.file_errors))
        self.assertEqual(preview.rows, ())
        self.assertEqual(preview.valid_row_count, 0)
        self.assertEqual(preview.error_row_count, 0)
        self.assertEqual(preview.total_delta_cents, 0)

    def test_blank_lines_after_header_are_not_coverage(self):
        content = b"Date,Description,Amount\n\n\n"
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertTrue(any("no data rows" in e for e in preview.file_errors))
        self.assertEqual(preview.rows, ())


class SplitModeTests(unittest.TestCase):
    def test_checking_split_semicolon(self):
        # For a checking account a debit withdraws funds: the mapping says
        # debit decreases the balance, credit is the opposite.
        content = (
            b"Date;Description;Debit;Credit\n"
            b"2026-11-01;ATM withdrawal;40.00;\n"
            b"2026-11-02;Salary deposit;;3000.00\n"
        )
        preview = parse_statement_csv(
            content,
            split_map(polarity="debit_is_decrease", delimiter=";"),
            is_card=False,
        )
        self.assertTrue(preview.ok)
        self.assertEqual(preview.delimiter, ";")
        self.assertEqual(preview.mode, "split")
        self.assertEqual(preview.rows[0].amount_delta_cents, -4_000)
        self.assertEqual(preview.rows[0].raw_amount, "40.00")
        self.assertEqual(preview.rows[1].amount_delta_cents, 300_000)
        self.assertEqual(preview.rows[1].raw_amount, "3000.00")
        self.assertEqual(preview.total_delta_cents, 296_000)

    def test_card_split_tab(self):
        # For a card a debit is a charge: it increases the amount owed.
        content = (
            b"Date\tDescription\tDebit\tCredit\n"
            b"2026-11-01\tShop purchase\t99.99\t\n"
            b"2026-11-02\tPayment made\t\t50.00\n"
        )
        preview = parse_statement_csv(
            content,
            split_map(polarity="debit_is_increase", delimiter="\t"),
            is_card=True,
        )
        self.assertTrue(preview.ok)
        self.assertEqual(preview.delimiter, "\t")
        self.assertEqual(preview.rows[0].amount_delta_cents, 9_999)
        self.assertEqual(preview.rows[1].amount_delta_cents, -5_000)

    def test_split_contradiction_and_missing(self):
        content = (
            b"Date;Description;Debit;Credit\n"
            b"2026-11-01;both;10.00;20.00\n"
            b"2026-11-02;neither;;\n"
        )
        preview = parse_statement_csv(content, split_map(delimiter=";"),
                                      is_card=True)
        self.assertFalse(preview.ok)
        self.assertEqual(preview.error_row_count, 2)
        self.assertIn("row has both debit and credit values",
                      preview.rows[0].errors)
        self.assertIn("missing amount: no debit or credit value",
                      preview.rows[1].errors)
        self.assertIsNone(preview.rows[0].amount_delta_cents)
        self.assertEqual(
            preview.rows[1].raw_fields, ("2026-11-02", "neither", "", ""))

    def test_split_negative_value_rejected(self):
        content = (
            b"Date,Description,Debit,Credit\n"
            b"2026-11-01,negative debit,-5.00,\n"
        )
        preview = parse_statement_csv(content, split_map(), is_card=True)
        self.assertFalse(preview.ok)
        row = preview.rows[0]
        self.assertTrue(any("non-negative" in e for e in row.errors))
        self.assertIsNone(row.amount_delta_cents)


class FormatAndFileTests(unittest.TestCase):
    def test_three_date_formats(self):
        cases = [
            ("%Y-%m-%d", "2026-11-03"),
            ("%m/%d/%Y", "11/03/2026"),
            ("%d/%m/%Y", "03/11/2026"),
        ]
        for fmt, raw in cases:
            with self.subTest(fmt=fmt):
                content = (
                    "Date,Description,Amount\n"
                    + raw + ",item,1.00\n"
                ).encode("utf-8")
                preview = parse_statement_csv(
                    content, signed_map(date_format=fmt), is_card=False)
                self.assertTrue(preview.ok)
                self.assertEqual(
                    preview.rows[0].normalized_date,
                    datetime.date(2026, 11, 3))

    def test_date_format_strictness(self):
        # Wrong order, non-zero-padded, and impossible days must fail.
        cases = [
            ("%m/%d/%Y", "30/11/2026"),
            ("%Y-%m-%d", "2026-1-3"),
            ("%Y-%m-%d", "2026-13-01"),
            ("%d/%m/%Y", "11/30/2026"),
        ]
        for fmt, raw in cases:
            with self.subTest(fmt=fmt, raw=raw):
                content = (
                    "Date,Description,Amount\n"
                    + raw + ",item,1.00\n"
                ).encode("utf-8")
                preview = parse_statement_csv(
                    content, signed_map(date_format=fmt), is_card=False)
                self.assertFalse(preview.ok)
                self.assertIsNone(preview.rows[0].normalized_date)
                self.assertEqual(preview.rows[0].raw_date, raw)

    def test_duplicate_header_rejected(self):
        content = (
            b"Date,Description,Amount,Amount\n"
            b"2026-11-01,item,1.00,2.00\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertTrue(any("duplicate" in e for e in preview.file_errors))
        self.assertEqual(preview.rows, ())

    def test_empty_header_cell_rejected(self):
        content = b"Date,,Amount\n"
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertTrue(any("empty column name" in e
                            for e in preview.file_errors))

    def test_mapping_column_missing_from_header(self):
        content = b"Date,Notes,Amount\n2026-11-01,item,1.00\n"
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertIn(
            "mapping column 'Description' not found in header",
            preview.file_errors)
        self.assertEqual(preview.rows, ())

    def test_invalid_utf8(self):
        content = b"Date,Description,Amount\n2026-11-01,\xff\xfeitem,1.00\n"
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertTrue(any("UTF-8" in e for e in preview.file_errors))
        self.assertEqual(preview.rows, ())

    def test_empty_file(self):
        for content in (b"", b"   \n"):
            with self.subTest(content=content):
                preview = parse_statement_csv(content, signed_map(),
                                              is_card=False)
                self.assertFalse(preview.ok)
                self.assertEqual(preview.file_errors, ("file is empty",))

    def test_size_limit(self):
        content = b"Date,Description,Amount\n" + b"x" * MAX_FILE_BYTES
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertTrue(any("too large" in e for e in preview.file_errors))
        self.assertEqual(preview.rows, ())

    def test_row_limit(self):
        content = (
            b"Date,Description,Amount\n"
            + b"2026-11-01,item,1.00\n" * (MAX_DATA_ROWS + 1)
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertTrue(any("too many data rows" in e
                            for e in preview.file_errors))
        self.assertEqual(len(preview.rows), MAX_DATA_ROWS)
        self.assertEqual(preview.valid_row_count, MAX_DATA_ROWS)

    def test_wrong_field_count(self):
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,short\n"
            b"2026-11-02,item,1.00,extra\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertEqual(preview.error_row_count, 2)
        for row in preview.rows:
            self.assertTrue(any("fields" in e for e in row.errors))

    def test_malformed_quoting_is_file_error(self):
        content = b"Date,Description,Amount\n2026-11-01,\"open,10.00\n"
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)

    def test_multiline_quoted_field_line_span(self):
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,\"multi\nline note\",10.00\n"
            b"2026-11-02,plain,5.00\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertTrue(preview.ok)
        first, second = preview.rows
        self.assertEqual((first.ordinal, first.line_start, first.line_end),
                         (1, 2, 3))
        self.assertEqual(first.raw_fields[1], "multi\nline note")
        self.assertEqual((second.ordinal, second.line_start, second.line_end),
                         (2, 4, 4))

    def test_blank_lines_skipped_and_ordinal_counts_error_rows(self):
        content = (
            b"Date,Description,Amount\n"
            b"\n"
            b"2026-11-01,good,1.00\n"
            b"\n\n"
            b"bad-date,bad,2.00\n"
            b"2026-11-03,good again,3.00\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertEqual([r.ordinal for r in preview.rows], [1, 2, 3])
        self.assertEqual(preview.valid_row_count, 2)
        self.assertEqual(preview.error_row_count, 1)


class CurrencyAndExternalIdTests(unittest.TestCase):
    def test_currency_column_case_insensitive_usd(self):
        content = (
            b"Date,Description,Amount,Currency\n"
            b"2026-11-01,item,1.00,usd\n"
        )
        preview = parse_statement_csv(
            content, signed_map(currency="Currency"), is_card=False)
        self.assertTrue(preview.ok)
        self.assertEqual(preview.rows[0].currency, "USD")

    def test_currency_column_non_usd_rejected(self):
        content = (
            b"Date,Description,Amount,Currency\n"
            b"2026-11-01,item,1.00,EUR\n"
        )
        preview = parse_statement_csv(
            content, signed_map(currency="Currency"), is_card=False)
        self.assertFalse(preview.ok)
        self.assertIsNone(preview.rows[0].currency)
        self.assertTrue(any("USD only" in e for e in preview.rows[0].errors))

    def test_no_currency_column_assumes_usd(self):
        content = b"Date,Description,Amount\n2026-11-01,item,1.00\n"
        preview = parse_statement_csv(content, signed_map(), is_card=True)
        self.assertEqual(preview.rows[0].currency, "USD")

    def test_external_id_preserved_or_none(self):
        content = (
            b"Date,Description,Amount,ExtId\n"
            b"2026-11-01,item,1.00,txn-42\n"
            b"2026-11-02,item,2.00,\n"
        )
        preview = parse_statement_csv(
            content, signed_map(external_id="ExtId"), is_card=False)
        self.assertTrue(preview.ok)
        self.assertEqual(preview.rows[0].external_id, "txn-42")
        self.assertIsNone(preview.rows[1].external_id)


class MappingErrorTests(unittest.TestCase):
    def _expect_error(self, mapping, is_card=False):
        with self.assertRaises(StatementMappingError):
            parse_statement_csv(b"Date,Description,Amount\n", mapping,
                                is_card=is_card)

    def test_non_dict_mapping(self):
        self._expect_error(["Date"])

    def test_unknown_key(self):
        self._expect_error(signed_map(foo="Bar"))

    def test_missing_required_keys(self):
        mapping = signed_map()
        del mapping["date"]
        self._expect_error(mapping)
        mapping = signed_map()
        del mapping["polarity"]
        self._expect_error(mapping)

    def test_both_amount_modes(self):
        mapping = signed_map()
        mapping["debit"] = "Debit"
        mapping["credit"] = "Credit"
        self._expect_error(mapping)

    def test_only_one_split_column(self):
        mapping = split_map()
        del mapping["credit"]
        self._expect_error(mapping)

    def test_no_amount_mode(self):
        mapping = signed_map()
        del mapping["amount"]
        self._expect_error(mapping)

    def test_bad_date_format(self):
        self._expect_error(signed_map(date_format="%Y/%m/%d"))

    def test_missing_delimiter(self):
        # The delimiter is required: the parser never autodetects it.
        mapping = signed_map()
        del mapping["delimiter"]
        self._expect_error(mapping)

    def test_delimiter_must_be_comma_semicolon_or_tab(self):
        for bad in ("|", "", None, ",,", "\\t", "TAB", "  "):
            with self.subTest(delimiter=bad):
                self._expect_error(signed_map(delimiter=bad))

    def test_mapped_columns_must_be_distinct(self):
        self._expect_error(signed_map(amount="Date"))
        self._expect_error(signed_map(external_id="Description"))
        self._expect_error(signed_map(currency="Amount"))
        self._expect_error(split_map(debit="Credit"))
        self._expect_error(split_map(description="Debit"))

    def test_polarity_must_match_mode(self):
        self._expect_error(signed_map(polarity="debit_is_increase"))
        self._expect_error(split_map(polarity="positive_is_increase"))

    def test_non_string_column_name(self):
        self._expect_error(signed_map(date=3))

    def test_bad_is_card_type(self):
        with self.assertRaises(StatementMappingError):
            parse_statement_csv(b"Date,Description,Amount\n", signed_map(),
                                is_card="yes")

    def test_non_bytes_content(self):
        with self.assertRaises(TypeError):
            parse_statement_csv("Date,Description,Amount\n", signed_map(),
                                is_card=False)


class PreviewStructureTests(unittest.TestCase):
    def test_partial_errors_keep_rows_and_totals_valid_only(self):
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,good,10.00\n"
            b"oops,bad,20.00\n"
            b"2026-11-03,good too,-4.50\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertEqual(preview.file_errors, ())
        self.assertEqual(len(preview.rows), 3)
        self.assertEqual(preview.valid_row_count, 2)
        self.assertEqual(preview.error_row_count, 1)
        self.assertEqual(preview.total_delta_cents, 550)
        self.assertEqual(preview.total_increase_cents, 1_000)
        self.assertEqual(preview.total_decrease_cents, 450)
        self.assertEqual(preview.rows[1].normalized_date, None)
        # The amount itself is valid, so its delta is computed and the raw
        # values kept; the row is excluded from totals only because its
        # date is invalid.
        self.assertEqual(preview.rows[1].amount_delta_cents, 2_000)
        self.assertEqual(preview.rows[1].raw_date, "oops")
        self.assertEqual(preview.rows[1].raw_amount, "20.00")

    def test_preview_and_rows_are_immutable(self):
        content = b"Date,Description,Amount\n2026-11-01,item,1.00\n"
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertIsInstance(preview, StatementParsePreview)
        self.assertIsInstance(preview.rows, tuple)
        self.assertIsInstance(preview.file_errors, tuple)
        row = preview.rows[0]
        self.assertIsInstance(row, StatementRowPreview)
        self.assertIsInstance(row.raw_fields, tuple)
        self.assertIsInstance(row.errors, tuple)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            row.amount_delta_cents = 99
        with self.assertRaises(dataclasses.FrozenInstanceError):
            preview.total_delta_cents = 99


class ParserRegressionTests(unittest.TestCase):
    """Re-verification of the independently found M6-001 parser defects."""

    def test_delimiter_is_required_and_never_autodetected(self):
        # The same bytes parsed with the wrong declared delimiter are not
        # silently reparsed under a guessed one: the header is read as a
        # single column and the mapped columns are missing.
        content = b"Date,Description,Amount\n2026-11-01,item,10.00\n"
        preview = parse_statement_csv(content, signed_map(delimiter=";"),
                                      is_card=False)
        self.assertFalse(preview.ok)
        self.assertEqual(preview.delimiter, ";")
        self.assertEqual(preview.header, ("Date,Description,Amount",))
        self.assertEqual(preview.rows, ())
        self.assertIn("mapping column 'Date' not found in header",
                      preview.file_errors)

    def test_declared_tab_delimiter_is_used_verbatim(self):
        content = (
            b"Date\tDescription\tAmount\n"
            b"2026-11-01\titem\t10.00\n"
        )
        preview = parse_statement_csv(content, signed_map(delimiter="\t"),
                                      is_card=False)
        self.assertTrue(preview.ok)
        self.assertEqual(preview.delimiter, "\t")
        self.assertEqual(preview.header, ("Date", "Description", "Amount"))
        self.assertEqual(preview.rows[0].amount_delta_cents, 1_000)

    def test_nul_byte_is_a_file_error(self):
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,item,10.00\n"
            b"2026-11-02,bad\x00row,20.00\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertTrue(any("NUL" in e for e in preview.file_errors))
        self.assertEqual(preview.rows, ())
        self.assertEqual(preview.valid_row_count, 0)

    def test_delimiter_only_record_is_an_invalid_row(self):
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,good,10.00\n"
            b"\n"
            b",\n"
            b"2026-11-03,good too,30.00\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertEqual(preview.file_errors, ())
        # Only the actual blank line is skipped; the delimiter-only record
        # is a data row with its own ordinal and physical line span.
        self.assertEqual([r.ordinal for r in preview.rows], [1, 2, 3])
        self.assertEqual([(r.line_start, r.line_end) for r in preview.rows],
                         [(2, 2), (4, 4), (5, 5)])
        bad = preview.rows[1]
        self.assertEqual(bad.raw_fields, ("", ""))
        self.assertTrue(any("fields" in e for e in bad.errors))
        self.assertIsNone(bad.amount_delta_cents)
        self.assertEqual(preview.valid_row_count, 2)
        self.assertEqual(preview.error_row_count, 1)
        self.assertEqual(preview.total_delta_cents, 4_000)

    def test_full_width_row_without_values_is_invalid(self):
        content = (
            b"Date,Description,Amount\n"
            b",,\n"
            b"2026-11-02,item,20.00\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        bad = preview.rows[0]
        self.assertEqual((bad.ordinal, bad.line_start, bad.line_end), (1, 2, 2))
        self.assertEqual(bad.raw_fields, ("", "", ""))
        self.assertIn("row has no values (delimiter-only row)", bad.errors)
        self.assertEqual(preview.valid_row_count, 1)
        self.assertEqual(preview.error_row_count, 1)
        self.assertEqual(preview.total_delta_cents, 2_000)

    def test_amount_whole_digits_are_bounded_before_int_conversion(self):
        self.assertEqual(MAX_AMOUNT_DIGITS, 12)
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,item," + b"9" * MAX_AMOUNT_DIGITS + b".99\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertTrue(preview.ok)
        self.assertEqual(preview.rows[0].amount_delta_cents,
                         99_999_999_999_999)

        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,item," + b"9" * (MAX_AMOUNT_DIGITS + 1) + b"\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertIsNone(preview.rows[0].amount_delta_cents)
        self.assertEqual(preview.rows[0].raw_amount, "9" * 13)

    def test_5000_digit_amount_is_a_row_error(self):
        huge = "9" * 5000
        content = (
            b"Date,Description,Amount\n"
            b"2026-11-01,item," + huge.encode("ascii") + b"\n"
        )
        preview = parse_statement_csv(content, signed_map(), is_card=False)
        self.assertFalse(preview.ok)
        self.assertEqual(preview.file_errors, ())
        self.assertEqual(preview.valid_row_count, 0)
        self.assertEqual(preview.error_row_count, 1)
        row = preview.rows[0]
        self.assertIsNone(row.amount_delta_cents)
        self.assertEqual(row.raw_amount, huge)
        self.assertEqual(row.raw_fields, ("2026-11-01", "item", huge))
        self.assertTrue(any("invalid signed amount" in e for e in row.errors))
        self.assertEqual(preview.total_delta_cents, 0)

        content = (
            b"Date,Description,Debit,Credit\n"
            b"2026-11-01,item," + huge.encode("ascii") + b",\n"
        )
        preview = parse_statement_csv(content, split_map(), is_card=True)
        self.assertFalse(preview.ok)
        self.assertIsNone(preview.rows[0].amount_delta_cents)
        self.assertEqual(preview.rows[0].raw_amount, huge)
        self.assertTrue(any("invalid debit value" in e
                            for e in preview.rows[0].errors))

    def test_non_ascii_digits_are_not_amounts(self):
        for raw in ("\u0661\u0662\u0663", "\uff11\uff12\uff12"):
            with self.subTest(raw=raw):
                content = (
                    "Date,Description,Amount\n2026-11-01,item," + raw + "\n"
                ).encode("utf-8")
                preview = parse_statement_csv(content, signed_map(),
                                              is_card=False)
                self.assertFalse(preview.ok)
                self.assertIsNone(preview.rows[0].amount_delta_cents)
                self.assertEqual(preview.rows[0].raw_amount, raw)
                self.assertTrue(any("invalid signed amount" in e
                                    for e in preview.rows[0].errors))


if __name__ == "__main__":
    unittest.main()
