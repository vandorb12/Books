"""M6-001 (first half): pure statement-CSV preview parser.

Standard library only; no application, database, or filesystem access.
``parse_statement_csv`` takes raw CSV bytes plus an explicit column
mapping and returns an immutable preview of the file with per-row
validation errors. Nothing is persisted.

Account balance-delta convention
--------------------------------
``amount_delta_cents`` is always the change of the account's own balance:

* checking (``is_card=False``): positive delta = funds held increased
  (asset balance up); negative delta = funds spent or withdrawn.
* card (``is_card=True``): the tracked balance is the amount owed, so
  positive delta = more owed (a charge); negative delta = amount owed
  reduced (a payment or refund).

Polarity is never inferred from the account type or from the input sign.
The mapping states explicitly which normalized direction the input sign
(signed mode) or the debit column (split mode) means.

Mapping contract
----------------
``mapping`` is a plain dict. Any unknown key, non-string column name, or
empty string raises ``StatementMappingError``:

* ``date``        (required)  header column with the transaction date.
* ``description`` (required)  header column with the description.
* ``date_format`` (required)  one of ``"%Y-%m-%d"``, ``"%m/%d/%Y"``,
  ``"%d/%m/%Y"``.
* ``delimiter``   (required)  the separator the file uses: comma,
  semicolon, or tab. It is never guessed from the file's contents.
* ``polarity``    (required)  which normalized direction the input means,
  following the balance convention above:

  - signed mode: ``"positive_is_increase"`` or ``"positive_is_decrease"``
    (a positive raw amount increases or decreases the account balance).
  - split mode: ``"debit_is_increase"`` or ``"debit_is_decrease"`` (a
    populated debit column increases or decreases the account balance;
    the credit column always means the opposite of the debit column).

* ``amount``                  signed mode: the single signed amount column.
* ``debit`` and ``credit``    split mode: two non-negative amount columns.
  Exactly one mode: ``amount`` or both ``debit``+``credit``; mixing modes
  or giving only one of debit/credit raises ``StatementMappingError``.
* ``external_id`` (optional)  header column with an external/stable row id.
* ``currency``    (optional)  header column that must contain "USD"
  (case-insensitive); without it every row is assumed USD.

File rules (V1)
---------------
* UTF-8 (a leading BOM is accepted); invalid UTF-8 is a file error.
* Delimiter is the mapping's required ``delimiter`` value. The parser
  never autodetects a delimiter from the raw header line.
* Size limit ``MAX_FILE_BYTES``; data-row limit ``MAX_DATA_ROWS``.
  Exceeding either is a file error; rows parsed before the row limit are
  kept in the preview.
* Strict CSV quoting; malformed quoting is a file error (rows parsed
  before it are kept). A NUL byte anywhere in the file is a file error
  and no rows are kept. Only an actual blank line is skipped: a record
  that contains the delimiter but no values is an invalid row. A file
  whose only content is the header row is a file error, because headers
  alone never mean statement coverage. Duplicate or empty header names
  are file errors; mapping columns missing from the header are file
  errors, and the mapped columns must be distinct.
* Dates must match the mapping format exactly (zero-padded round-trip).
* Amounts are fixed decimal with at most ``MAX_AMOUNT_DIGITS`` whole
  ASCII digits and at most 2 fraction digits, in integer cents. No
  floats, no scientific notation, no thousands separators, no non-ASCII
  digits. In signed mode an optional leading sign and an optional ``$``
  (sign before ``$``) are allowed; debit/credit values must be unsigned.
* In split mode exactly one of debit/credit must be populated per row;
  both or neither is a row error.
* File-level problems appear in ``file_errors``; per-row problems appear
  in each row's ``errors``. Totals cover valid rows only.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime

MAX_FILE_BYTES = 2_000_000
MAX_DATA_ROWS = 20_000
MAX_AMOUNT_DIGITS = 12
ALLOWED_DATE_FORMATS = ("%Y-%m-%d", "%m/%d/%Y", "%d/%m/%Y")
ALLOWED_DELIMITERS = (",", ";", "\t")
STATEMENT_CURRENCY = "USD"
SIGNED_POLARITIES = ("positive_is_increase", "positive_is_decrease")
SPLIT_POLARITIES = ("debit_is_increase", "debit_is_decrease")
_ALLOWED_MAPPING_KEYS = frozenset(
    ("date", "description", "date_format", "delimiter", "polarity",
     "amount", "debit", "credit", "external_id", "currency")
)


class StatementMappingError(ValueError):
    """The mapping itself is invalid (structure, amount mode, polarity,
    date format, or column names). This signals a configuration error,
    not a problem with the file's data; file/data problems are reported
    in the returned preview instead of raised."""


@dataclass(frozen=True)
class StatementRowPreview:
    """One parsed data row. ``ordinal`` is the 1-based logical index among
    data rows (an actual blank line is not a row; a delimiter-only record
    is an invalid row and does consume an ordinal);
    ``line_start``/``line_end`` are the physical
    1-based file lines the record spans (multi-line quoted fields span
    more than one line). Raw strings are preserved exactly as read; a
    derived field is ``None`` when it could not be validated. A row with
    a non-empty ``errors`` tuple is kept for display but excluded from
    totals."""

    ordinal: int
    line_start: int
    line_end: int
    raw_fields: tuple
    raw_date: str | None
    raw_amount: str | None
    normalized_date: date | None
    amount_delta_cents: int | None
    description: str | None
    external_id: str | None
    currency: str | None
    errors: tuple

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True)
class StatementParsePreview:
    """Immutable result of one parse. ``header`` is the stripped header
    tuple (empty if no header was read). Totals cover valid rows only:
    ``total_delta_cents`` is the net balance delta,
    ``total_increase_cents`` sums positive deltas, and
    ``total_decrease_cents`` sums the magnitudes of negative deltas."""

    file_errors: tuple
    header: tuple
    delimiter: str
    is_card: bool
    mode: str
    polarity: str
    date_format: str
    rows: tuple
    valid_row_count: int
    error_row_count: int
    total_delta_cents: int
    total_increase_cents: int
    total_decrease_cents: int

    @property
    def ok(self) -> bool:
        return not self.file_errors and self.error_row_count == 0


@dataclass(frozen=True)
class _MappingSpec:
    date_col: str
    description_col: str
    date_format: str
    delimiter: str
    polarity: str
    mode: str
    amount_col: str | None
    debit_col: str | None
    credit_col: str | None
    external_id_col: str | None
    currency_col: str | None


def _validate_mapping(mapping: dict) -> _MappingSpec:
    if not isinstance(mapping, dict):
        raise StatementMappingError("mapping must be a dict")
    unknown = sorted(set(mapping) - _ALLOWED_MAPPING_KEYS)
    if unknown:
        raise StatementMappingError(
            "unknown mapping key(s): " + ", ".join(unknown))
    for key in ("date", "description"):
        value = mapping.get(key)
        if not isinstance(value, str) or not value.strip():
            raise StatementMappingError(
                f"mapping key '{key}' is required and must be a "
                "non-empty column-name string")
    for key in ("amount", "debit", "credit", "external_id", "currency"):
        if key in mapping:
            value = mapping[key]
            if not isinstance(value, str) or not value.strip():
                raise StatementMappingError(
                    f"mapping key '{key}' must be a non-empty "
                    "column-name string")
    date_format = mapping.get("date_format")
    if date_format not in ALLOWED_DATE_FORMATS:
        raise StatementMappingError(
            "mapping key 'date_format' must be one of: "
            + ", ".join(ALLOWED_DATE_FORMATS))
    delimiter = mapping.get("delimiter")
    if delimiter not in ALLOWED_DELIMITERS:
        raise StatementMappingError(
            "mapping key 'delimiter' is required and must be one of: "
            "comma, semicolon, tab")
    has_amount = "amount" in mapping
    has_debit = "debit" in mapping
    has_credit = "credit" in mapping
    if has_amount and (has_debit or has_credit):
        raise StatementMappingError(
            "provide exactly one amount mode: 'amount' or 'debit' plus "
            "'credit'")
    if has_debit != has_credit:
        raise StatementMappingError(
            "split mode requires both 'debit' and 'credit' columns")
    if not has_amount and not has_debit:
        raise StatementMappingError(
            "mapping must provide an amount mode: 'amount' or 'debit' "
            "plus 'credit'")
    mode = "signed" if has_amount else "split"
    allowed_polarities = (
        SIGNED_POLARITIES if mode == "signed" else SPLIT_POLARITIES)
    polarity = mapping.get("polarity")
    if polarity not in allowed_polarities:
        raise StatementMappingError(
            f"mapping key 'polarity' must be one of: "
            + ", ".join(allowed_polarities) + f" for {mode} mode")
    mapped_columns = [mapping["date"].strip(), mapping["description"].strip()]
    for key in ("amount", "debit", "credit", "external_id", "currency"):
        if key in mapping:
            mapped_columns.append(mapping[key].strip())
    shared = sorted({name for name in mapped_columns
                     if mapped_columns.count(name) > 1})
    if shared:
        raise StatementMappingError(
            "mapping columns must be distinct: " + ", ".join(shared)
            + " is mapped by more than one mapping key")
    return _MappingSpec(
        date_col=mapping["date"].strip(),
        description_col=mapping["description"].strip(),
        date_format=date_format,
        delimiter=delimiter,
        polarity=polarity,
        mode=mode,
        amount_col=mapping.get("amount", "").strip() or None,
        debit_col=mapping.get("debit", "").strip() or None,
        credit_col=mapping.get("credit", "").strip() or None,
        external_id_col=mapping.get("external_id", "").strip() or None,
        currency_col=mapping.get("currency", "").strip() or None,
    )


_AMOUNT_RE = re.compile(
    r"[0-9]{1," + str(MAX_AMOUNT_DIGITS) + r"}(?:\.[0-9]{1,2})?")


def _parse_cents(raw: str, *, allow_sign: bool) -> int | None:
    """Parse a fixed-decimal amount into integer cents, or None if the
    raw value is not a valid V1 amount (ASCII digits only, an integer
    part of 1 to ``MAX_AMOUNT_DIGITS`` digits, at most 2 fraction
    digits, no separators or exponent notation). The digit bound is
    applied by the pattern before any ``int`` conversion, so a huge
    amount is rejected instead of converted. An optional leading sign
    (only when ``allow_sign``) and an optional ``$`` after the sign are
    tolerated."""
    s = raw.strip()
    if not s:
        return None
    sign = 1
    if s[0] in ("+", "-"):
        if not allow_sign:
            return None
        if s[0] == "-":
            sign = -1
        s = s[1:]
    if s.startswith("$"):
        s = s[1:]
    if _AMOUNT_RE.fullmatch(s) is None:
        return None
    whole, _, frac = s.partition(".")
    return sign * (int(whole) * 100 + int((frac + "00")[:2]))


def _parse_date(raw: str, fmt: str) -> date | None:
    """Parse a date strictly in the given format. The input must
    round-trip exactly (rejects non-zero-padded or extra-text values)."""
    s = raw.strip()
    try:
        parsed = datetime.strptime(s, fmt)
    except ValueError:
        return None
    if parsed.strftime(fmt) != s:
        return None
    return parsed.date()


def parse_statement_csv(
    content: bytes, mapping: dict, *, is_card: bool
) -> StatementParsePreview:
    """Parse statement CSV bytes into an immutable preview.

    ``content`` must be raw bytes; ``mapping`` follows the module
    docstring contract and invalid mappings raise
    ``StatementMappingError`` (a configuration error). ``is_card``
    declares the account type whose balance the deltas are relative to;
    it never changes sign arithmetic because polarity is explicit. File
    problems are returned in ``file_errors``; row problems are attached
    per row so a partially readable file still previews.
    """
    if not isinstance(content, bytes):
        raise TypeError("content must be bytes")
    if not isinstance(is_card, bool):
        raise StatementMappingError("is_card must be a bool")
    spec = _validate_mapping(mapping)

    file_errors: list[str] = []
    header: tuple = ()
    delimiter = spec.delimiter
    rows: list[StatementRowPreview] = []

    def _preview() -> StatementParsePreview:
        deltas = [r.amount_delta_cents for r in rows if r.ok]
        return StatementParsePreview(
            file_errors=tuple(file_errors),
            header=header,
            delimiter=delimiter,
            is_card=is_card,
            mode=spec.mode,
            polarity=spec.polarity,
            date_format=spec.date_format,
            rows=tuple(rows),
            valid_row_count=len(deltas),
            error_row_count=len(rows) - len(deltas),
            total_delta_cents=sum(deltas),
            total_increase_cents=sum(d for d in deltas if d > 0),
            total_decrease_cents=sum(-d for d in deltas if d < 0),
        )

    if len(content) > MAX_FILE_BYTES:
        file_errors.append(
            f"file too large: {len(content)} bytes "
            f"(limit {MAX_FILE_BYTES})")
        return _preview()

    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        file_errors.append(f"file is not valid UTF-8: {exc.reason}")
        return _preview()

    if not text.strip():
        file_errors.append("file is empty")
        return _preview()

    if "\x00" in text:
        file_errors.append("file contains a NUL byte")
        return _preview()

    reader = csv.reader(io.StringIO(text, newline=""), delimiter=delimiter,
                        strict=True)
    try:
        raw_header = next(reader)
    except StopIteration:
        file_errors.append("file has no header row")
        return _preview()
    except (csv.Error, ValueError) as exc:
        file_errors.append(f"malformed CSV in header: {exc}")
        return _preview()

    header = tuple(cell.strip() for cell in raw_header)
    if "" in header:
        file_errors.append("header contains an empty column name")
        return _preview()
    seen: set[str] = set()
    dupes: list[str] = []
    for cell in header:
        if cell in seen and cell not in dupes:
            dupes.append(cell)
        seen.add(cell)
    if dupes:
        file_errors.append(
            "header contains duplicate column name(s): " + ", ".join(dupes))
        return _preview()

    needed = [spec.date_col, spec.description_col]
    if spec.mode == "signed":
        needed.append(spec.amount_col)
    else:
        needed.extend((spec.debit_col, spec.credit_col))
    if spec.external_id_col:
        needed.append(spec.external_id_col)
    if spec.currency_col:
        needed.append(spec.currency_col)
    missing = [name for name in needed if name not in header]
    if missing:
        for name in missing:
            file_errors.append(f"mapping column '{name}' not found in header")
        return _preview()
    idx = {name: header.index(name) for name in needed}

    prev_end = reader.line_num
    ordinal = 0
    while True:
        try:
            record = next(reader)
        except StopIteration:
            break
        except (csv.Error, ValueError) as exc:
            file_errors.append(
                f"malformed CSV at line {reader.line_num}: {exc}")
            break
        line_start = prev_end + 1
        line_end = reader.line_num
        prev_end = line_end
        if not record or record == [""]:
            # Only an actual blank line is skipped. A record that carries
            # the delimiter but no values is an invalid data row.
            continue
        ordinal += 1
        if ordinal > MAX_DATA_ROWS:
            file_errors.append(
                f"too many data rows (limit {MAX_DATA_ROWS})")
            break
        rows.append(
            _parse_row(record, ordinal, line_start, line_end, header, idx,
                       spec))

    if ordinal == 0:
        file_errors.append(
            "file contains no data rows: a header row alone is not "
            "statement coverage")

    return _preview()


def _parse_row(
    record: list,
    ordinal: int,
    line_start: int,
    line_end: int,
    header: tuple,
    idx: dict,
    spec: _MappingSpec,
) -> StatementRowPreview:
    errors: list[str] = []

    def _raw(col: str) -> str | None:
        i = idx[col]
        return record[i] if i < len(record) else None

    if len(record) != len(header):
        errors.append(f"expected {len(header)} fields, got {len(record)}")
    elif all(field == "" for field in record):
        errors.append("row has no values (delimiter-only row)")

    raw_date = _raw(spec.date_col)
    normalized_date = None
    if raw_date is not None:
        normalized_date = _parse_date(raw_date, spec.date_format)
        if normalized_date is None:
            errors.append(
                f"invalid date '{raw_date.strip()}' "
                f"(format {spec.date_format})")

    description = _raw(spec.description_col)

    amount_delta_cents = None
    raw_amount = None
    if spec.mode == "signed":
        raw_amount = _raw(spec.amount_col)
        if raw_amount is not None:
            if not raw_amount.strip():
                errors.append("missing amount")
            else:
                cents = _parse_cents(raw_amount, allow_sign=True)
                if cents is None:
                    errors.append(
                        f"invalid signed amount '{raw_amount.strip()}' "
                        "(fixed decimal, at most 2 fraction digits)")
                else:
                    amount_delta_cents = (
                        cents if spec.polarity == "positive_is_increase"
                        else -cents)
    else:
        raw_debit = _raw(spec.debit_col)
        raw_credit = _raw(spec.credit_col)
        debit_pop = raw_debit is not None and raw_debit.strip() != ""
        credit_pop = raw_credit is not None and raw_credit.strip() != ""
        if debit_pop and credit_pop:
            errors.append("row has both debit and credit values")
        elif not debit_pop and not credit_pop:
            errors.append("missing amount: no debit or credit value")
        elif debit_pop:
            raw_amount = raw_debit
            cents = _parse_cents(raw_debit, allow_sign=False)
            if cents is None:
                errors.append(
                    f"invalid debit value '{raw_debit.strip()}' "
                    "(non-negative fixed decimal required)")
            else:
                amount_delta_cents = (
                    cents if spec.polarity == "debit_is_increase" else -cents)
        else:
            raw_amount = raw_credit
            cents = _parse_cents(raw_credit, allow_sign=False)
            if cents is None:
                errors.append(
                    f"invalid credit value '{raw_credit.strip()}' "
                    "(non-negative fixed decimal required)")
            else:
                amount_delta_cents = (
                    -cents if spec.polarity == "debit_is_increase" else cents)

    currency = STATEMENT_CURRENCY
    if spec.currency_col:
        raw_currency = _raw(spec.currency_col)
        if raw_currency is None or raw_currency.strip().upper() != STATEMENT_CURRENCY:
            currency = None
            errors.append(
                f"unsupported currency '{(raw_currency or '').strip()}' "
                "(USD only)")

    external_id = _raw(spec.external_id_col) if spec.external_id_col else None
    if external_id is not None and not external_id.strip():
        external_id = None

    return StatementRowPreview(
        ordinal=ordinal,
        line_start=line_start,
        line_end=line_end,
        raw_fields=tuple(record),
        raw_date=raw_date,
        raw_amount=raw_amount,
        normalized_date=normalized_date,
        amount_delta_cents=amount_delta_cents,
        description=description,
        external_id=external_id,
        currency=currency,
        errors=tuple(errors),
    )
