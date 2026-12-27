"""Encrypted certificate-authority recovery package for the operator (M12-009).

DEC-NET-010 (LOCKED): the CA's private key never travels in an ordinary Books
backup; this module is the separate encrypted operator export, verification and
restore primitive for the installation's certificate authority. It is an offline
library primitive only — no CLI, no service, and it never touches an active CA:
it refuses a missing source instead of creating one, refuses a foreign or
mismatched authority instead of replacing one, and never overwrites anything.
The host console entry point is books_admin.py.

The package is a fixed version prefix, a fresh 16-byte Argon2id salt and a
Fernet-authenticated ciphertext of the CA pair, keyed per the cryptography
library's password recipe: urlsafe-base64(Argon2id(salt, length=32,
iterations=3, memory_cost=65536, lanes=4)(passphrase)). Verification runs
in memory only, and the required known public fingerprint — the SHA-256 of the
public root's DER that issuer.fingerprint reports (DEC-NET-002) — must match
exactly. An export is a new 0600 file inside an existing operator directory; a
restore creates a new 0700 directory holding 0600 files, and the restored pair
is re-validated with the issuer's own helpers. No failure path discloses key
material or package contents.

Standard library plus the pinned `cryptography`, imported inside the functions
so the launcher still loads on a host without it (issuer.py's convention).
"""
import base64
import json
import os
import re
from pathlib import Path

import issuer

PACKAGE_MAGIC = b"books-ca-recovery-v1\x00"
SALT_BYTES = 16
MAX_PACKAGE_BYTES = 65536
MIN_PASSPHRASE_CHARS = 12
HEX64 = re.compile(r"[0-9a-f]{64}")


class RecoveryError(Exception):
    """Recovery stopped: nothing was created, replaced, overwritten or disclosed."""


def _check_passphrase(passphrase):
    if not isinstance(passphrase, str) or not passphrase:
        raise RecoveryError("A passphrase is required and was not given")
    if len(passphrase) < MIN_PASSPHRASE_CHARS:
        raise RecoveryError("The passphrase is too short to protect a recovery package")


def _check_installation_id(installation_id):
    if not issuer.HEX32.fullmatch(str(installation_id or "")):
        raise RecoveryError("The installation id is not the recorded 32-hex value")


def _check_expected_fingerprint(expected_fingerprint):
    value = str(expected_fingerprint or "").strip().lower()
    if not HEX64.fullmatch(value):
        raise RecoveryError("The known public fingerprint must be the recorded 64-hex value")
    return value


def _derive_key(passphrase, salt):
    from cryptography.hazmat.primitives.kdf.argon2 import Argon2id
    kdf = Argon2id(salt=salt, length=32, iterations=3, memory_cost=65536, lanes=4)
    return base64.urlsafe_b64encode(kdf.derive(passphrase.encode("utf-8")))


def _check_binding(certificate, installation_id):
    stored = issuer.CA_OWNER_RE.search(certificate.subject.rfc4514_string())
    if stored is None or stored.group(1) != installation_id:
        raise RecoveryError("The authority is not bound to this installation id; "
                            "nothing was exported, verified or restored")


def _write_new(path, payload, what):
    """Create exactly one new 0600 file; a symlink or existing name is refused."""
    path = Path(path)
    if any(parent.is_symlink() for parent in (path, *path.parents)):
        raise RecoveryError("A linked destination is not allowed")
    try:
        issuer._private_write(path, payload)
    except OSError as problem:
        raise RecoveryError("Cannot create a new " + what + ". Check the directory and choose an unused name.") from problem


def _read_package(package):
    """Return (salt, token) after the size and version-prefix guards, before any key
    material is derived; a missing, oversized or foreign-format package is refused."""
    path = Path(package)
    if any(p.is_symlink() for p in (path, *path.parents)) or not path.is_file():
        raise RecoveryError("The recovery package is missing or is not a regular file")
    if path.stat().st_size > MAX_PACKAGE_BYTES:
        raise RecoveryError("The recovery package is oversized and was not read further")
    with path.open('rb') as stream:
        data = stream.read(MAX_PACKAGE_BYTES + 1)
    if len(data) > MAX_PACKAGE_BYTES:
        raise RecoveryError('Recovery package is oversized')
    if not data.startswith(PACKAGE_MAGIC):
        raise RecoveryError("This is not a Books CA recovery package of the known version")
    if len(data) <= len(PACKAGE_MAGIC) + SALT_BYTES:
        raise RecoveryError("The recovery package is truncated")
    head = len(PACKAGE_MAGIC)
    token = data[head + SALT_BYTES:]
    try:
        if base64.urlsafe_b64encode(base64.b64decode(token, altchars=b"-_", validate=True)) != token:
            raise ValueError
    except ValueError:
        raise RecoveryError("Malformed recovery package") from None
    return data[head:head + SALT_BYTES], token


def _open_package(salt, token, passphrase, installation_id):
    """Decrypt in memory and validate the pair, the CA flag and the installation
    binding; returns (certificate, fingerprint, record)."""
    from cryptography import x509
    from cryptography.fernet import Fernet, InvalidToken
    from cryptography.hazmat.primitives.serialization import (
        Encoding, PublicFormat, load_pem_private_key)
    from cryptography.x509 import load_pem_x509_certificate
    if len(token) > MAX_PACKAGE_BYTES:
        raise RecoveryError("The recovery package is oversized")
    try:
        payload = Fernet(_derive_key(passphrase, salt)).decrypt(token)
    except InvalidToken:
        raise RecoveryError("The package did not open: wrong passphrase, corruption, or it "
                            "is not this installation's package")
    try:
        record = json.loads(payload.decode("utf-8"))
        fields = (record["installation_id"], record["ca_key"], record["ca_cert"],
                  record["ca_sha256"])
        if not all(isinstance(field, str) and field for field in fields):
            raise ValueError
    except (ValueError, KeyError, TypeError):
        raise RecoveryError("The package contents are corrupt")
    if record["installation_id"] != installation_id:
        raise RecoveryError("The package belongs to a different installation; nothing was "
                            "exported, verified or restored")
    try:
        private_key = load_pem_private_key(record["ca_key"].encode("utf-8"), None)
        certificate = load_pem_x509_certificate(record["ca_cert"].encode("utf-8"))

        def public(key):
            return key.public_bytes(Encoding.DER, PublicFormat.SubjectPublicKeyInfo)

        if public(private_key.public_key()) != public(certificate.public_key()):
            raise issuer.IssuerError("the key and certificate do not form one pair")
        if not certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
            raise issuer.IssuerError("the certificate is not a certificate authority")
    except Exception:
        raise RecoveryError("The package contents are corrupt")
    _check_binding(certificate, installation_id)
    actual = issuer.fingerprint(certificate)
    if record["ca_sha256"] != actual:
        raise RecoveryError("The package contents are corrupt")
    return certificate, actual, record


def export_ca(ca_dir, installation_id, destination, passphrase, expected_fingerprint):
    """Write the installation's CA as a new encrypted recovery file and return its
    public fingerprint. The source pair is read through the issuer's own checks;
    a missing, half, foreign or fingerprint-mismatched authority is refused, and
    an existing or symlinked destination is never touched."""
    from cryptography.hazmat.primitives import serialization
    _check_passphrase(passphrase)
    expected = _check_expected_fingerprint(expected_fingerprint)
    _check_installation_id(installation_id)
    destination = Path(destination)
    if destination.parent.is_symlink() or not destination.parent.is_dir():
        raise RecoveryError("The export directory must be an existing directory, not a "
                            "symlink; nothing was written")
    if any(p.is_symlink() for p in (Path(ca_dir), *Path(ca_dir).parents)):
        raise RecoveryError("Refusing a linked authority directory")
    try:
        private_key, certificate = issuer._read_pair(ca_dir)
    except (issuer.IssuerError, ValueError, OSError) as problem:
        raise RecoveryError("The certificate authority source was refused: "
                            + str(problem)[:120])
    if private_key is None:
        raise RecoveryError("No certificate authority exists at the source; recovery never "
                            "creates one")
    _check_binding(certificate, installation_id)
    actual = issuer.fingerprint(certificate)
    if actual != expected:
        raise RecoveryError("The source authority does not match the known public "
                            "fingerprint; nothing was exported")
    payload = json.dumps({"installation_id": installation_id,
                          "ca_key": private_key.private_bytes(
                              serialization.Encoding.PEM,
                              serialization.PrivateFormat.PKCS8,
                              serialization.NoEncryption()).decode("utf-8"),
                          "ca_cert": certificate.public_bytes(
                              serialization.Encoding.PEM).decode("utf-8"),
                          "ca_sha256": actual}).encode("utf-8")
    if len(payload) > MAX_PACKAGE_BYTES:
        raise RecoveryError("The authority is unexpectedly oversized; nothing was exported")
    from cryptography.fernet import Fernet
    salt = os.urandom(SALT_BYTES)
    package = PACKAGE_MAGIC + salt + Fernet(_derive_key(passphrase, salt)).encrypt(payload)
    if len(package) > MAX_PACKAGE_BYTES:
        raise RecoveryError("Encrypted package exceeds the supported size")
    _write_new(destination, package, "recovery package")
    return actual


def verify_ca(package, installation_id, passphrase, expected_fingerprint):
    """Open and validate a recovery package in memory only — nothing is written —
    and return its public fingerprint after comparing it to the known one."""
    _check_passphrase(passphrase)
    expected = _check_expected_fingerprint(expected_fingerprint)
    _check_installation_id(installation_id)
    salt, token = _read_package(package)
    _, actual, _ = _open_package(salt, token, passphrase, installation_id)
    if actual != expected:
        raise RecoveryError("The package's authority does not match the known public "
                            "fingerprint")
    return actual


def restore_ca(package, installation_id, passphrase, expected_fingerprint, destination):
    """Validate the package in memory first, then write the authority into a NEW
    0700 directory as 0600 files and re-check the pair with the issuer's own
    loader. An existing, symlinked or missing-parent destination is refused
    before the package is opened; nothing is ever overwritten."""
    _check_passphrase(passphrase)
    expected = _check_expected_fingerprint(expected_fingerprint)
    _check_installation_id(installation_id)
    destination = Path(destination)
    if destination.is_symlink() or any(parent.is_symlink() for parent in destination.parents):
        raise RecoveryError("The restore destination passes through a symlink and is refused")
    if destination.exists():
        raise RecoveryError("The restore destination already exists; restore only into a new "
                            "directory, never over an authority")
    if not destination.parent.is_dir():
        raise RecoveryError("The restore destination's parent directory must exist first")
    salt, token = _read_package(package)
    _, actual, record = _open_package(salt, token, passphrase, installation_id)
    if actual != expected:
        raise RecoveryError("The package's authority does not match the known public "
                            "fingerprint; nothing was restored")
    try:
        destination.mkdir(mode=0o700)
    except OSError as problem:
        raise RecoveryError("The restore directory could not be created: " + str(problem)[:120])
    if os.name == "posix":
        os.chmod(destination, 0o700)
    try:
        _write_new(destination / issuer.CA_KEY, record["ca_key"].encode("utf-8"),
                   "restored certificate authority key")
        _write_new(destination / issuer.CA_CERT, record["ca_cert"].encode("utf-8"),
                   "restored certificate authority certificate")
    except RecoveryError:
        for name in (issuer.CA_KEY, issuer.CA_CERT):
            try:
                (destination / name).unlink()
            except OSError:
                pass
        destination.rmdir()
        raise
    try:
        issuer._read_pair(destination)
    except (issuer.IssuerError, ValueError, OSError) as problem:
        raise RecoveryError("The restored authority did not validate: " + str(problem)[:120])
    return actual
