"""M6-005 (checkpoint 2a): protected original statement evidence capture.

Two entry points, no UI, no reconciliation write, no ledger:

``capture_statement_evidence(account_id, content, filename, actor,
request_id=None)``
    Validate the account, the PDF bounds and the display filename, then store
    one immutable ``StatementReconciliationEvidence`` row and the exact original
    bytes in private document storage under a dedicated ``DATA_DIR`` prefix
    (never media). A retried capture with the same ``request_id`` replays the
    original row instead of storing a second copy; the same bytes captured for
    a different account are separate evidence, and the same bytes captured for
    the same account under a fresh request are refused as a duplicate.

``open_original(evidence)``
    Return a binary file handle on the preserved bytes, after validating the
    recorded storage key and its containment inside the protected directory.

``evidence_identity(evidence)``
    The ``{kind, ref, label}`` dict the reconciliation preview and the later
    confirmation bind coverage and review to, matching the evidence identity
    ``core.statement_reconciliation`` already validates.

Why this exists
---------------
A statement period is only *covered* when a protected statement backs it. A
valid zero-activity month has no data rows to import — an empty or rowless CSV
import is expressly not coverage — so the month's reviewed evidence is its
statement file itself. This slice preserves that file; binding it to a
confirmed review snapshot is checkpoint 2's job.

Capture and storage rules
-------------------------
* Content must be raw bytes starting with the ``%PDF-`` magic, non-empty and
  within ``MAX_EVIDENCE_BYTES``. Only PDF statement originals are accepted in
  this slice; a non-PDF or oversized upload is refused before anything is
  stored.
* Storage keys are generated here (request id hex plus a UUID hex and a fixed
  ``.pdf`` suffix) and written with an exclusive create: preserved bytes are
  never overwritten, and a failed write leaves no partial file. The recorded
  key is never derived from the uploaded filename.
* The row and the file are one unit: a failure inside the transaction leaves
  no evidence row visible and deletes only the file this attempt created.
* Nothing here confirms a reconciliation, registers a source row or posts
  anything to the ledger.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db import IntegrityError, OperationalError, transaction

from . import db_conflicts
from .models import (
    CURRENCY_USD,
    FinancialAccount,
    StatementReconciliationEvidence,
)
from .statement_imports import SUPPORTED_BALANCE_TYPES

# Private document-storage prefix under settings.DATA_DIR. Deliberately not
# MEDIA_ROOT: preserved statement evidence is served only through the app
# after owner authentication, never as public media.
STORAGE_DIR_NAME = "statement-reconciliation-evidence"
STORAGE_FILE_SUFFIX = ".pdf"
PDF_MAGIC = b"%PDF-"
MAX_EVIDENCE_BYTES = int(getattr(
    settings, "STATEMENT_EVIDENCE_MAX_BYTES", 20 * 1024 * 1024))
MAX_FILENAME_LENGTH = 255
EVIDENCE_KIND = "statement-pdf"
# Generated storage keys are flat: one name, no directories, no separators.
_SAFE_KEY_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")


class StatementEvidenceError(Exception):
    """Base for every evidence-capture service refusal."""


class StatementEvidenceAccountError(StatementEvidenceError):
    """The account is missing, inactive, not USD, or has no supported
    balance direction."""


class StatementEvidenceUploadError(StatementEvidenceError):
    """The upload itself is unusable: empty, oversized, not a PDF, or with an
    unsafe display filename."""


class StatementEvidenceConflict(StatementEvidenceError):
    """The same request id already belongs to different evidence, the same
    file is already preserved for this account, or the database was busy and
    the capture must be retried."""


class StatementEvidenceStorageError(StatementEvidenceError):
    """The preserved file could not be written, found, or safely opened."""


def capture_statement_evidence(account_id, content, filename, actor,
                               request_id=None):
    """Preserve one statement PDF for one account and return its evidence row.

    The same request id captured twice replays the original row. A different
    request id over the same bytes for the same account is refused as a
    duplicate; the same bytes for a different account are that account's own
    evidence.
    """
    request_id = _resolve_request_id(request_id)
    account = _resolve_account(account_id)
    content = _validate_content(content)
    safe_name = _safe_filename(filename)
    actor = _validate_actor(actor)
    digest = hashlib.sha256(content).hexdigest()

    existing = StatementReconciliationEvidence.objects.filter(
        request_id=request_id).first()
    if existing is not None:
        return _replayed(existing, account, digest, len(content), safe_name,
                         actor)

    storage = _storage()
    storage_key = _new_storage_key(request_id)

    created_key = None
    try:
        with transaction.atomic():
            # Re-read the account's live state inside the write transaction:
            # an account deactivated, re-typed, re-currencied or re-owned
            # after validation cannot receive this evidence.
            fresh = _resolve_account(account.pk)
            if (fresh.account_type != account.account_type
                    or fresh.currency != account.currency
                    or fresh.ownership != account.ownership):
                raise StatementEvidenceAccountError(
                    f"account '{fresh.name}' changed during this capture: "
                    "capture again against the account as it now stands")
            evidence = StatementReconciliationEvidence.objects.create(
                request_id=request_id,
                account=fresh,
                storage_key=storage_key,
                original_filename=safe_name,
                file_sha256=digest,
                byte_length=len(content),
                actor=actor,
            )
            _write_evidence_bytes(storage, storage_key, content)
            created_key = storage_key
            if os.path.getsize(storage.path(storage_key)) != len(content):
                raise StatementEvidenceStorageError(
                    "the stored evidence bytes do not match the captured "
                    "byte length")
    except IntegrityError as exc:
        _remove_staged_file(storage, created_key)
        existing = StatementReconciliationEvidence.objects.filter(
            request_id=request_id).first()
        if existing is not None:
            # A concurrent capture of the same request won the race.
            return _replayed(existing, account, digest, len(content),
                             safe_name, actor)
        raise StatementEvidenceConflict(
            f"account '{account.name}' already preserves this exact statement "
            "file: evidence for one account is never captured twice"
        ) from exc
    except OperationalError as exc:
        _remove_staged_file(storage, created_key)
        if db_conflicts.is_serialization_conflict(exc):
            raise StatementEvidenceConflict(
                "the database was busy while capturing this statement "
                "evidence; capture again with the same request") from exc
        raise
    except Exception:
        _remove_staged_file(storage, created_key)
        raise

    return evidence


def open_original(evidence):
    """Open the preserved original bytes of one evidence row for reading."""
    storage = _storage()
    key = evidence.storage_key
    if not isinstance(key, str) or not _SAFE_KEY_RE.fullmatch(key) \
            or ".." in key or "\\" in key or key.startswith("/") \
            or re.match(r"^[A-Za-z]:", key):
        raise StatementEvidenceStorageError(
            f"storage key {key!r} is not a safe protected-storage key")
    try:
        path = storage.path(key)
    except Exception as exc:  # SuspiciousFileOperation and friends
        raise StatementEvidenceStorageError(
            f"storage key {key!r} is refused by protected storage: {exc}") from exc
    location = os.path.realpath(storage.location)
    real_path = os.path.realpath(path)
    if os.path.islink(path) or os.path.dirname(real_path) != location:
        raise StatementEvidenceStorageError(
            "the recorded evidence path leaves protected evidence storage "
            "or is not a plain file directly inside it")
    if not os.path.isfile(path):
        raise StatementEvidenceStorageError(
            f"the preserved statement file for evidence "
            f"{evidence.evidence_id} is missing from protected storage")
    return storage.open(key, "rb")


def evidence_identity(evidence):
    """The ``{kind, ref, label}`` identity a preview or confirmation cites.

    ``ref`` is the evidence row's stable UUID: the exact protected file the
    review is bound to. The shape is the one ``core.statement_reconciliation``
    validates for coverage and statement evidence.
    """
    return {
        "kind": EVIDENCE_KIND,
        "ref": str(evidence.evidence_id),
        "label": evidence.original_filename,
    }


# --- internals ---------------------------------------------------------------


def _resolve_request_id(request_id) -> uuid.UUID:
    if request_id is None:
        return uuid.uuid4()
    if isinstance(request_id, uuid.UUID):
        return request_id
    try:
        return uuid.UUID(str(request_id))
    except (ValueError, TypeError) as exc:
        raise StatementEvidenceUploadError(
            f"request id {request_id!r} is not a UUID: a capture request "
            "needs one idempotency id") from exc


def _resolve_account(account_id):
    try:
        account = FinancialAccount.objects.filter(pk=account_id).first()
    except (ValueError, TypeError) as exc:
        raise StatementEvidenceAccountError(
            f"invalid account id {account_id!r}: {exc}")
    if account is None:
        raise StatementEvidenceAccountError(
            f"no tracked account with id {account_id!r}: preserve statement "
            "evidence against a declared account")
    if not account.is_active:
        raise StatementEvidenceAccountError(
            f"account '{account.name}' is not active: reactivate it or "
            "preserve evidence against an active account")
    if account.currency != CURRENCY_USD:
        raise StatementEvidenceAccountError(
            f"account '{account.name}' is {account.currency}: V1 statements "
            "are USD only")
    if account.account_type not in SUPPORTED_BALANCE_TYPES:
        raise StatementEvidenceAccountError(
            f"account '{account.name}' has type '{account.account_type}', "
            "which has no defined balance direction; use a checking, savings, "
            "or credit-card account")
    return account


def _validate_content(content) -> bytes:
    if isinstance(content, bytearray):
        content = bytes(content)
    if not isinstance(content, bytes):
        raise StatementEvidenceUploadError(
            "statement evidence content must be raw bytes")
    if len(content) == 0:
        raise StatementEvidenceUploadError(
            "a statement file must contain at least one byte: an empty "
            "upload is never coverage")
    if len(content) > MAX_EVIDENCE_BYTES:
        raise StatementEvidenceUploadError(
            f"file too large: {len(content)} bytes (limit "
            f"{MAX_EVIDENCE_BYTES})")
    if not content.startswith(PDF_MAGIC):
        raise StatementEvidenceUploadError(
            "statement evidence must be a PDF file: the bytes must start "
            "with the %PDF- signature. This slice preserves PDF statement "
            "originals only")
    return content


def _safe_filename(filename) -> str:
    if not isinstance(filename, str):
        raise StatementEvidenceUploadError("filename must be a string")
    name = filename.replace("\\", "/").split("/")[-1].strip()
    if not name or name in (".", "..") or ".." in name:
        raise StatementEvidenceUploadError(
            f"unsafe display filename {filename!r}: keep the file's own name")
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise StatementEvidenceUploadError(
            f"unsafe display filename {filename!r}: control characters are "
            "not allowed")
    if len(name) > MAX_FILENAME_LENGTH:
        raise StatementEvidenceUploadError(
            f"filename is too long ({len(name)} characters, max "
            f"{MAX_FILENAME_LENGTH})")
    if not name.lower().endswith(STORAGE_FILE_SUFFIX):
        raise StatementEvidenceUploadError(
            f"statement evidence filename {name!r} must end in "
            f"{STORAGE_FILE_SUFFIX}: this slice preserves PDF statement "
            "originals only")
    return name


def _validate_actor(actor) -> str:
    if not isinstance(actor, str) or not actor.strip():
        raise StatementEvidenceUploadError(
            "record who preserved this statement evidence: the authenticated "
            "username")
    actor = actor.strip()
    if len(actor) > 150:
        raise StatementEvidenceUploadError("actor is too long (max 150 characters)")
    return actor


def _storage() -> FileSystemStorage:
    return FileSystemStorage(
        location=os.path.join(str(settings.DATA_DIR), STORAGE_DIR_NAME))


def _new_storage_key(request_id: uuid.UUID) -> str:
    return f"{request_id.hex}-{uuid.uuid4().hex}{STORAGE_FILE_SUFFIX}"


def _write_evidence_bytes(storage, storage_key: str, content: bytes) -> None:
    """Write the exact bytes under the generated flat safe key with an
    exclusive create: preserved evidence bytes are never overwritten, and a
    failed write removes only the partial file this attempt created."""
    if not _SAFE_KEY_RE.fullmatch(storage_key):
        raise StatementEvidenceStorageError(
            f"generated storage key {storage_key!r} is not a flat safe key")
    path = storage.path(storage_key)  # protected-storage containment check
    os.makedirs(os.path.dirname(path), exist_ok=True)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL
                     | getattr(os, "O_BINARY", 0))
    except FileExistsError as exc:
        raise StatementEvidenceStorageError(
            f"storage key {storage_key} is already occupied; refusing to "
            "overwrite preserved statement bytes") from exc
    except OSError as exc:
        raise StatementEvidenceStorageError(
            f"the statement evidence file could not be created: {exc}") from exc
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
        raise StatementEvidenceStorageError(
            f"the statement evidence file write failed: {exc}") from exc


def _remove_staged_file(storage, storage_key) -> None:
    """Delete only the file this attempt wrote; never touch other evidence."""
    if storage_key is None:
        return
    try:
        if storage.exists(storage_key):
            storage.delete(storage_key)
    except Exception:
        # A leftover staged file is reported by the coverage checks, and it
        # is never referenced by any evidence row because the transaction was
        # rolled back.
        pass


def _replayed(existing, account, digest, size, safe_name, actor):
    """Return the original evidence for an exact replay, or refuse a request
    id that has already been used for something else."""
    if existing.account_id != account.pk \
            or existing.file_sha256 != digest \
            or existing.byte_length != size \
            or existing.original_filename != safe_name \
            or existing.actor != actor:
        raise StatementEvidenceConflict(
            f"request {existing.request_id} already belongs to a different "
            "statement capture: capture again with a fresh request id")
    return existing
