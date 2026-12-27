"""M6-001 (second half): statement-import staging service.

Three entry points, no UI, no register, no expense, no ledger posting:

``preview_import(account_id, mapping, content, filename, actor)``
    Validate the account, the upload bounds and the display filename, parse
    the bytes with ``core.statement_csv``, and return
    ``(StatementParsePreview, signed_token)``. Nothing is written: no import
    row, no profile row, no file.

``confirm_import(account_id, mapping, content, filename, actor, token)``
    Re-validate and re-parse, reject a stale, expired or altered token or
    account, then record one ``StatementImport`` with its previewed
    ``StatementImportRow`` rows and preserve the original bytes in protected
    document storage. The token carries the request id, so a retried
    confirmation replays the original import instead of creating a second
    one; a fresh preview of the same bytes is a fresh request and stages a
    new upload.

``open_original(statement_import)``
    Return a binary file handle on the preserved bytes, after validating the
    recorded storage key and its containment inside the protected directory.

Staging and idempotency rules
-----------------------------
* The token is a Django signed payload (``TOKEN_SALT``, max age
  ``TOKEN_MAX_AGE_SECONDS``) binding: the request id, the exact file SHA-256
  and byte length, the account id/type/currency/ownership facts, the
  canonical mapping hash, the safe display filename, and the actor. The
  preview and the confirmation both parse with the canonical mapping the
  fingerprint was computed over; column names are stripped and the declared
  delimiter (comma, semicolon, or tab) is preserved exactly.
* Storage keys are generated here (UUID hex plus a fixed ``.csv`` suffix)
  and written with an exclusive create: preserved bytes are never
  overwritten and a failed write leaves no partial file. The recorded path
  is never derived from the uploaded filename; the filename is only ever
  kept as a safe display name.
* The import row, its previewed rows, and the stored file are one unit: a
  failure inside the transaction leaves no import visible and deletes only
  the file this attempt created.
* A file with parse errors is recorded with those errors preserved so a
  rejected file stays explained; an empty or oversized upload is rejected
  before anything is stored and is never treated as complete.
* Preview facts are stored as facts only. Registering a row as a
  bookkeeping source, judging duplicates or transfers, and posting anything
  is M6-002+ work.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import uuid

from django.conf import settings
from django.core import signing
from django.core.files.storage import FileSystemStorage
from django.db import IntegrityError, OperationalError, transaction

from . import db_conflicts, statement_csv
from .models import (
    ACCOUNT_TYPE_CHECKING,
    ACCOUNT_TYPE_CREDIT_CARD,
    ACCOUNT_TYPE_SAVINGS,
    CURRENCY_USD,
    FinancialAccount,
    StatementImport,
    StatementImportProfile,
    StatementImportRow,
)

# Balance types the parser's convention is defined for: checking/savings
# track funds held (is_card=False), a card tracks the amount owed
# (is_card=True). Any other account type has no defined balance direction
# and is refused rather than guessed at.
SUPPORTED_BALANCE_TYPES = (
    ACCOUNT_TYPE_CHECKING, ACCOUNT_TYPE_SAVINGS, ACCOUNT_TYPE_CREDIT_CARD,
)

# Upload bound the application enforces on its own, independent of whatever
# limit a hosting provider or web server may (or may not) apply. It is never
# larger than what the parser will accept.
MAX_UPLOAD_BYTES = int(getattr(
    settings, "STATEMENT_IMPORT_MAX_UPLOAD_BYTES", statement_csv.MAX_FILE_BYTES))

TOKEN_SALT = "core.statement_imports.m6-001"
TOKEN_MAX_AGE_SECONDS = int(getattr(
    settings, "STATEMENT_IMPORT_TOKEN_MAX_AGE_SECONDS", 900))
STORAGE_DIR_NAME = "statement-imports"
STORAGE_FILE_SUFFIX = ".csv"
MAX_FILENAME_LENGTH = 255
# Generated storage keys are flat: one name, no directories, no separators.
_SAFE_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class StatementImportError(Exception):
    """Base for every staging-service refusal."""


class StatementAccountError(StatementImportError):
    """The account is missing, inactive, not USD, or has no supported
    balance type."""


class StatementUploadError(StatementImportError):
    """The upload itself is unusable: empty, oversized, or with an unsafe
    display filename."""


class StatementTokenError(StatementImportError):
    """The preview token is expired, altered, or does not match the facts
    it is being confirmed against."""


class StatementImportConflict(StatementImportError):
    """The same request id already belongs to a different import, or the
    database was busy and the confirmation must be retried."""


class StatementStorageError(StatementImportError):
    """The preserved file could not be written, found, or safely opened."""


def mapping_fingerprint(mapping: dict) -> str:
    """SHA-256 hex digest of the canonical (stripped values, sorted keys,
    compact) mapping JSON: how the same mapping resolves to one profile."""
    return hashlib.sha256(
        _canonical_json(_canonical_mapping(mapping)).encode("utf-8")).hexdigest()


def preview_import(account_id, mapping, content, filename, actor):
    """Parse one statement upload and return ``(preview, signed_token)``.

    Read-only: no database row and no file is written, whatever happens
    afterwards. The returned token is what ``confirm_import`` accepts.
    """
    account = _resolve_account(account_id)
    content = _validate_content(content)
    safe_name = _safe_filename(filename)
    actor = _validate_actor(actor)
    canonical = _canonical_mapping(mapping)
    mapping_hash = hashlib.sha256(
        _canonical_json(canonical).encode("utf-8")).hexdigest()

    # Parse with the same validated effective mapping the fingerprint was
    # computed over, so what was previewed is exactly what was hashed.
    preview = statement_csv.parse_statement_csv(
        content, canonical, is_card=account.account_type == ACCOUNT_TYPE_CREDIT_CARD)

    payload = {
        "v": 1,
        "rid": str(uuid.uuid4()),
        "sha": hashlib.sha256(content).hexdigest(),
        "size": len(content),
        "acct": account.pk,
        "type": account.account_type,
        "cur": account.currency,
        "own": account.ownership,
        "map": mapping_hash,
        "name": safe_name,
        "actor": actor,
    }
    return preview, signing.dumps(payload, salt=TOKEN_SALT)


def confirm_import(account_id, mapping, content, filename, actor, token):
    """Confirm a previewed upload and return its ``StatementImport``.

    The same token confirmed twice replays the original import. A different
    token over the same bytes is a new upload and a new import.
    """
    payload = _unsign(token)
    request_id = _request_id_of(payload)

    # Re-derive every bound fact from the confirmation's own inputs, so a
    # token cannot be replayed against other content, mapping, account,
    # filename, or actor.
    account = _resolve_account(account_id)
    content = _validate_content(content)
    safe_name = _safe_filename(filename)
    actor = _validate_actor(actor)
    canonical = _canonical_mapping(mapping)
    mapping_hash = hashlib.sha256(
        _canonical_json(canonical).encode("utf-8")).hexdigest()
    digest = hashlib.sha256(content).hexdigest()
    preview = statement_csv.parse_statement_csv(
        content, canonical, is_card=account.account_type == ACCOUNT_TYPE_CREDIT_CARD)

    _check_binding(payload, account, mapping_hash, digest, len(content),
                   safe_name, actor)

    existing = _existing_import(request_id)
    if existing is not None:
        return _replayed(existing, account, mapping_hash, digest, len(content),
                         safe_name, actor)

    storage = _storage()
    storage_key = _new_storage_key(request_id)

    created_key = None
    try:
        with transaction.atomic():
            # Re-read the account's live state inside the write transaction:
            # an account deactivated, re-typed, re-currencied, or re-owned
            # after the preview cannot receive this confirmation.
            fresh = _resolve_account(account.pk)
            if (fresh.account_type != payload.get("type")
                    or fresh.currency != payload.get("cur")
                    or fresh.ownership != payload.get("own")):
                raise StatementAccountError(
                    f"account '{fresh.name}' changed after this preview: "
                    "preview again against the account as it now stands")
            profile = _get_or_create_profile(account, canonical, mapping_hash)
            statement_import = StatementImport.objects.create(
                request_id=request_id,
                profile=profile,
                storage_key=storage_key,
                original_filename=safe_name,
                file_sha256=digest,
                byte_length=len(content),
                header=list(preview.header),
                file_errors=list(preview.file_errors),
                actor=actor,
            )
            _write_statement_bytes(storage, storage_key, content)
            created_key = storage_key
            if os.path.getsize(storage.path(storage_key)) != len(content):
                raise StatementStorageError(
                    "the stored statement bytes do not match the confirmed "
                    "byte length")
            _store_rows(statement_import, preview)
    except IntegrityError:
        _remove_staged_file(storage, created_key)
        existing = _existing_import(request_id)
        if existing is not None:
            # A concurrent confirmation of the same request won the race.
            return _replayed(existing, account, mapping_hash, digest,
                             len(content), safe_name, actor)
        raise
    except OperationalError as exc:
        _remove_staged_file(storage, created_key)
        if db_conflicts.is_serialization_conflict(exc):
            raise StatementImportConflict(
                "the database was busy while confirming this statement "
                "import; confirm again with the same preview") from exc
        raise
    except Exception:
        _remove_staged_file(storage, created_key)
        raise

    return statement_import


def open_original(statement_import):
    """Open the preserved original bytes of one import for reading."""
    storage = _storage()
    key = statement_import.storage_key
    if not isinstance(key, str) or not _SAFE_KEY_RE.fullmatch(key) \
            or ".." in key or "\\" in key or key.startswith("/") \
            or re.match(r"^[A-Za-z]:", key):
        raise StatementStorageError(
            f"storage key {key!r} is not a safe protected-storage key")
    try:
        path = storage.path(key)
    except Exception as exc:  # SuspiciousFileOperation and friends
        raise StatementStorageError(
            f"storage key {key!r} is refused by protected storage: {exc}") from exc
    location = os.path.realpath(storage.location)
    real_path = os.path.realpath(path)
    if os.path.islink(path) or os.path.dirname(real_path) != location:
        raise StatementStorageError(
            "the recorded statement path leaves protected statement storage "
            "or is not a plain file directly inside it")
    if not os.path.isfile(path):
        raise StatementStorageError(
            f"the preserved statement file for import "
            f"{statement_import.request_id} is missing from protected storage")
    return storage.open(key, "rb")


# --- internals ---------------------------------------------------------------


def _storage() -> FileSystemStorage:
    return FileSystemStorage(
        location=os.path.join(str(settings.DATA_DIR), STORAGE_DIR_NAME))


def _new_storage_key(request_id: uuid.UUID) -> str:
    return f"{request_id.hex}-{uuid.uuid4().hex}{STORAGE_FILE_SUFFIX}"


def _resolve_account(account_id):
    try:
        account = FinancialAccount.objects.filter(pk=account_id).first()
    except (ValueError, TypeError) as exc:
        raise StatementAccountError(f"invalid account id {account_id!r}: {exc}")
    if account is None:
        raise StatementAccountError(
            f"no tracked account with id {account_id!r}: import against a "
            "declared account")
    if not account.is_active:
        raise StatementAccountError(
            f"account '{account.name}' is not active: reactivate it or "
            "import against an active account")
    if account.currency != CURRENCY_USD:
        raise StatementAccountError(
            f"account '{account.name}' is {account.currency}: V1 statements "
            "are USD only")
    if account.account_type not in SUPPORTED_BALANCE_TYPES:
        raise StatementAccountError(
            f"account '{account.name}' has type '{account.account_type}', "
            "which has no defined balance direction; use a checking, savings, "
            "or credit-card account")
    return account


def _validate_content(content) -> bytes:
    if isinstance(content, bytearray):
        content = bytes(content)
    if not isinstance(content, bytes):
        raise StatementUploadError("statement content must be raw bytes")
    cap = min(MAX_UPLOAD_BYTES, statement_csv.MAX_FILE_BYTES)
    if len(content) == 0:
        raise StatementUploadError(
            "a statement file must contain at least one byte: an empty "
            "upload is never treated as coverage")
    if len(content) > cap:
        raise StatementUploadError(
            f"file too large: {len(content)} bytes (limit {cap})")
    return content


def _safe_filename(filename) -> str:
    if not isinstance(filename, str):
        raise StatementUploadError("filename must be a string")
    name = filename.replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", "..") or ".." in name:
        raise StatementUploadError(
            f"unsafe display filename {filename!r}: keep the file's own name")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise StatementUploadError(
            f"unsafe display filename {filename!r}: control characters are "
            "not allowed")
    if len(name) > MAX_FILENAME_LENGTH:
        raise StatementUploadError(
            f"filename is too long ({len(name)} characters, max "
            f"{MAX_FILENAME_LENGTH})")
    return name


def _validate_actor(actor) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise StatementUploadError(
            "record who requested this import: the authenticated username")
    actor = actor.strip()
    if len(actor) > 150:
        raise StatementUploadError("actor is too long (max 150 characters)")
    return actor


def _canonical_mapping(mapping) -> dict:
    """The validated effective mapping: column names stripped exactly as the
    parser uses them, and the delimiter kept exactly as declared. A tab is a
    valid delimiter; stripping it would lose it and could make the mapping
    share a fingerprint with one that has no delimiter at all, so the
    delimiter value is preserved verbatim and must already be allowed."""
    if not isinstance(mapping, dict):
        raise statement_csv.StatementMappingError("mapping must be a dict")
    canonical = {}
    for key, value in mapping.items():
        if not isinstance(key, str) or not key.strip():
            raise statement_csv.StatementMappingError(
                "mapping keys must be non-empty strings")
        if not isinstance(value, str):
            raise statement_csv.StatementMappingError(
                f"mapping key '{key}' must be a string")
        if key.strip() == "delimiter":
            if value not in statement_csv.ALLOWED_DELIMITERS:
                raise statement_csv.StatementMappingError(
                    "mapping key 'delimiter' must be exactly one of: "
                    "comma, semicolon, tab")
            canonical["delimiter"] = value
            continue
        stripped = value.strip()
        if stripped:
            canonical[key.strip()] = stripped
    return canonical


def _canonical_json(canonical: dict) -> str:
    return json.dumps(canonical, sort_keys=True, separators=(",", ":"))


def _unsign(token):
    if not isinstance(token, str) or not token.strip():
        raise StatementTokenError("a preview token is required to confirm")
    try:
        payload = signing.loads(token, salt=TOKEN_SALT,
                                max_age=TOKEN_MAX_AGE_SECONDS)
    except signing.SignatureExpired as exc:
        raise StatementTokenError(
            "this preview has expired: preview the file again and confirm "
            "the fresh preview") from exc
    except (signing.BadSignature, ValueError, TypeError) as exc:
        raise StatementTokenError(
            f"the preview token is not one this service issued: {exc}") from exc
    if not isinstance(payload, dict) or payload.get("v") != 1:
        raise StatementTokenError("the preview token has an unexpected shape")
    return payload


def _request_id_of(payload) -> uuid.UUID:
    try:
        return uuid.UUID(str(payload["rid"]))
    except (KeyError, ValueError) as exc:
        raise StatementTokenError(
            "the preview token carries no usable request id") from exc


def _check_binding(payload, account, mapping_hash, digest, size, safe_name,
                   actor) -> None:
    """Reject a token whose bound facts no longer match what is confirmed."""
    if payload.get("sha") != digest or payload.get("size") != size:
        raise StatementTokenError(
            "the confirmed file is not the file that was previewed: the "
            "preview binds its exact SHA-256 and byte length")
    if payload.get("map") != mapping_hash:
        raise StatementTokenError(
            "the confirmed column mapping is not the mapping that was "
            "previewed")
    if payload.get("name") != safe_name:
        raise StatementTokenError(
            "the confirmed filename is not the filename that was previewed")
    if payload.get("actor") != actor:
        raise StatementTokenError(
            "this preview was issued for a different actor")
    if payload.get("acct") != account.pk \
            or payload.get("type") != account.account_type \
            or payload.get("cur") != account.currency \
            or payload.get("own") != account.ownership:
        raise StatementTokenError(
            "the confirmed account (id, type, currency, or ownership) is "
            "not the account that was previewed")


def _existing_import(request_id):
    return StatementImport.objects.filter(request_id=request_id).first()


def _replayed(existing, account, mapping_hash, digest, size, safe_name, actor):
    """Return the original import for an exact replay, or refuse a request
    id that has already been used for something else."""
    profile = existing.profile
    if profile.mapping_hash != mapping_hash \
            or profile.account_id != account.pk \
            or existing.file_sha256 != digest \
            or existing.byte_length != size \
            or existing.original_filename != safe_name \
            or existing.actor != actor:
        raise StatementImportConflict(
            f"request {existing.request_id} already belongs to a different "
            "statement import: preview again to import it as a new upload")
    return existing


def _get_or_create_profile(account, canonical: dict, mapping_hash: str):
    existing = StatementImportProfile.objects.filter(
        account=account, mapping_hash=mapping_hash).first()
    if existing is not None:
        return existing
    try:
        with transaction.atomic():
            return StatementImportProfile.objects.create(
                account=account, mapping=canonical, mapping_hash=mapping_hash)
    except IntegrityError:
        # A concurrent confirmation created the same mapping version first.
        found = StatementImportProfile.objects.filter(
            account=account, mapping_hash=mapping_hash).first()
        if found is None:
            raise
        return found


def _store_rows(statement_import, preview):
    """Record every previewed row, valid or not, with the parser's facts."""
    return StatementImportRow.objects.bulk_create([
        StatementImportRow(
            statement_import=statement_import,
            ordinal=row.ordinal,
            line_start=row.line_start,
            line_end=row.line_end,
            raw_fields=list(row.raw_fields),
            statement_date=row.normalized_date,
            amount_cents=row.amount_delta_cents,
            description=row.description,
            external_id=row.external_id,
            currency=row.currency,
            errors=list(row.errors),
        )
        for row in preview.rows
    ])


def _write_statement_bytes(storage, storage_key: str, content: bytes) -> None:
    """Write the exact bytes under the generated flat safe key with an
    exclusive create: preserved bytes are never overwritten, and a failed
    write removes only the partial file this attempt created."""
    if not _SAFE_KEY_RE.fullmatch(storage_key):
        raise StatementStorageError(
            f"generated storage key {storage_key!r} is not a flat safe key")
    path = storage.path(storage_key)  # protected-storage containment check
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_BINARY", 0))
    except FileExistsError as exc:
        raise StatementStorageError(
            f"storage key {storage_key} is already occupied; refusing to "
            "overwrite preserved statement bytes") from exc
    except OSError as exc:
        raise StatementStorageError(
            f"the statement file could not be created: {exc}") from exc
    # The exclusive create guarantees this attempt owns the file from here.
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except OSError as exc:
        try:
            os.remove(path)
        except OSError:
            pass
        raise StatementStorageError(
            f"the statement file write failed: {exc}") from exc


def _remove_staged_file(storage, storage_key) -> None:
    """Delete only the file this attempt wrote; never touch other uploads."""
    if storage_key is None:
        return
    try:
        if storage.exists(storage_key):
            storage.delete(storage_key)
    except Exception:
        # A leftover staged file is reported by the coverage checks, and it
        # is never referenced by any import row because the transaction was
        # rolled back.
        pass
