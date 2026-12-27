"""The installation's private certificate authority and leaf issuance (M12-009).

DEC-NET-001 and DEC-NET-002: built-in HTTPS is served by a distinct private issuer
unique to the installation, and the owner is walked through trusting its public root on
each device. DEC-NET-010: the CA's private key never lives in book storage and never
travels in an ordinary Books backup (the recovery copy carries book state plus the
profile and installation record, nothing from these directories). §Proposed
implementation safeguards: signing keys stay out of the web application and the generic
installer, certificates are never issued from arbitrary Host headers, and a changed
address must not silently replace the issuer.

This module runs only through the launcher's explicit operator commands. It reads the
installation profile and the root-prepared listener, and writes exactly two places:
the CA directory outside book storage (default `/var/lib/books-ca`, dedicated by
DEC-NET-011, owner-only), and the network directory's `leaf.pem` and `leaf.key` beside
the listener. On Linux the leaf pair is written owner read/write and group read at most,
because `installation.load_tls_pair` — the check `start` uses — closes service rather than
serve a leaf readable by other, and the pair must be readable by the `books` service
account that runs the launcher. The operator therefore prepares `/run/books-network`
root:books at 0o750; the issuer never loosens a mode it did not write, and it never loosens the CA either: the command runs as root, so a leaf left at the writing account's own group would be root:root and unreadable by the service, and each staged leaf file is given the network directory's group with os.fchown before it is published. The leaf covers
exactly the listener's approved addresses plus the optional profile hostname — never a
name observed in a request. Renewing a leaf under the same authority preserves its key,
so already-enrolled device trust survives an address change; a missing authority is
created once and a foreign one is refused rather than replaced.
The public root and its SHA-256 fingerprint are what the console prints for the guided
trust step (DEC-NET-002); the CA private key is never printed and never leaves the CA
directory. Encrypted CA export, verification, loss recovery and deliberate replacement
are the later DEC-NET-010 slice; the browser-side trust wizard is M12-009's console
slice.

Standard library plus the pinned `cryptography` already in the packaged vendor (through
pyHanko); imported inside the functions so the launcher can load and every other
command still run on a host without it.
"""
import hashlib
import ipaddress
import os
import re
import ssl
import stat
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import installation

CA_DIR = Path(os.environ.get("BOOKS_CA_DIR", "/var/lib/books-ca"))
NETWORK_DIR = Path(os.environ.get("BOOKS_NETWORK_DIR", "/run/books-network"))
CA_KEY = "ca.key"
CA_CERT = "ca.pem"
HEX32 = re.compile(r"[0-9a-f]{32}")
CA_OWNER_RE = re.compile(r"installation=([0-9a-f]{32})")

CA_YEARS = 5
LEAF_DAYS = 30
ROOT_NAME = "Books installation CA"


class IssuerError(Exception):
    """Issuance stopped instead of guessing or replacing something precious."""


def _private(path):
    """Group/other permission bits on POSIX; a directory or file reachable by group
    or other is refused outright (M0_TECHNICAL_PLAN §Authentication and private
    data). On platforms with no such model the dedicated directory is still where
    the material goes, and no permission claim is made."""
    if os.name != "posix":
        return True
    try:
        return not (Path(path).stat().st_mode & 0o077)
    except OSError:
        return False


def _read_pair(ca_dir):
    """Read the CA key and certificate, or (None, None) when neither exists yet.
    Half a pair, a symlink, a wrong-mode file or a pair that does not load is a
    refusal, never a repair."""
    ca_dir = Path(ca_dir)
    key, cert = ca_dir / CA_KEY, ca_dir / CA_CERT
    if not key.exists() and not cert.exists():
        return None, None
    for path in (key, cert):
        if path.is_symlink() or not path.is_file():
            raise IssuerError("The certificate authority pair is broken: " + path.name)
        if not _private(path):
            raise IssuerError("The certificate authority key or certificate is not private: "
                              + path.name)
    if not _private(ca_dir):
        raise IssuerError("The certificate authority directory is not private")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding
    from cryptography.x509 import load_pem_x509_certificate
    private_key = _load_key(key)
    certificate = load_pem_x509_certificate(cert.read_bytes())
    try:
        signature = private_key.sign(b"books-ca-self-check", padding.PKCS1v15(), hashes.SHA384())
        certificate.public_key().verify(signature, b"books-ca-self-check",
                                        padding.PKCS1v15(), hashes.SHA384())
    except Exception as problem:
        raise IssuerError("The certificate authority key and certificate do not form one pair: "
                          + str(problem)[:120])
    if not certificate.extensions.get_extension_for_class(x509.BasicConstraints).value.ca:
        raise IssuerError("The stored certificate is not a certificate authority")
    return private_key, certificate


def _load_key(path):
    from cryptography.hazmat.primitives.serialization import load_pem_private_key
    try:
        return load_pem_private_key(path.read_bytes(), None)
    except Exception as problem:
        raise IssuerError("The certificate authority key cannot be read: "
                          + str(problem)[:120]) from problem


def _write_all(fd, payload):
    written = 0
    while written < len(payload):
        count = os.write(fd, payload[written:])
        if not count:
            raise OSError('No write progress on certificate material')
        written += count


def _private_write(path, payload, directory_gid=None):
    """Create one file exclusively and never through a symlink: O_EXCL refuses to
    truncate or reuse anything that already exists, and on POSIX O_NOFOLLOW refuses a
    symlink final component, dangling included (M12-009 issuer hardening). The new
    file is private to the writing account at 0o600; when a group is given it is the
    network directory's own group, set with os.fchown before any content exists, so a
    root-run issuer hands the published leaf to the `books` service group without
    loosening a directory mode and without sharing the CA. Fail before publishing if the group change fails."""
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_BINARY', 0)
    if os.name == "posix":
        flags |= os.O_NOFOLLOW
    fd = os.open(str(path), flags, 0o600)
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600)
            if directory_gid is not None:
                os.fchown(fd, -1, directory_gid)
        _write_all(fd, payload)
    finally:
        os.close(fd)


def _check_final_target(path):
    """The final leaf path must be absent or a plain single-link regular file this
    command may replace with a rename. A symlink — dangling or pointing at a real
    file — is refused without following it, and a file whose contents are shared
    with another name is refused rather than truncated (M12-009 issuer hardening:
    fail closed on bad targets)."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return
    if stat.S_ISLNK(info.st_mode):
        raise IssuerError("The leaf path is a symlink and is not followed: " + path.name)
    if not stat.S_ISREG(info.st_mode):
        raise IssuerError("The leaf path is not a regular file: " + path.name)
    if os.name == "posix" and info.st_nlink > 1:
        raise IssuerError("The leaf path shares its contents through a hard link; "
                          "it is replaced, never truncated: " + path.name)


def _now():
    return datetime.now(timezone.utc)


def _aware(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def _valid_now(certificate):
    """True while the certificate's own stated validity window covers now, in UTC."""
    start = getattr(certificate, "not_valid_before_utc", None)
    finish = getattr(certificate, "not_valid_after_utc", None)
    if start is None or finish is None:
        start, finish = certificate.not_valid_before, certificate.not_valid_after
    return _aware(start) <= _now() < _aware(finish)


def fingerprint(certificate):
    """The SHA-256 fingerprint of the public root's DER, lowercase hex: the value the
    console reads aloud and the owner compares on each device (DEC-NET-002)."""
    from cryptography.hazmat.primitives.serialization import Encoding
    return hashlib.sha256(certificate.public_bytes(Encoding.DER)).hexdigest()


def _create_ca(ca_dir, installation_id):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    ca_dir = Path(ca_dir)
    if ca_dir.is_symlink() or any(parent.is_symlink() for parent in ca_dir.parents):
        raise IssuerError("The certificate authority directory passes through a symlink")
    ca_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        os.chmod(ca_dir, 0o700)
    for name in (CA_KEY, CA_CERT):
        # A dangling symlink is invisible to exists(), so the guard is the exclusive
        # creation below plus this refusal before a single byte is generated or written.
        if (ca_dir / name).is_symlink():
            raise IssuerError("The certificate authority directory already holds a symlink "
                              "where its " + name + " belongs; nothing was written")
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=3072)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, ROOT_NAME),
                      x509.NameAttribute(NameOID.ORGANIZATION_NAME, ROOT_NAME),
                      x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME,
                                        "installation=" + installation_id)])
    now = _now()
    builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
               .public_key(private_key.public_key())
               .serial_number(x509.random_serial_number())
               .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
               .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                            key_encipherment=False, data_encipherment=False,
                                            key_agreement=False, key_cert_sign=True,
                                            crl_sign=True, encipher_only=False,
                                            decipher_only=False), critical=True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(
                   private_key.public_key()), critical=False))
    certificate = _set_not_before(_set_not_after(builder, now + timedelta(days=365 * CA_YEARS)),
                                  now - timedelta(minutes=5))
    certificate = certificate.sign(private_key, hashes.SHA384())
    # The authority private key and its certificate are created exclusively (never
    # through a symlink, never truncating anything) and are owner-only: the public root
    # reaches devices through the console report, never by leaving a readable copy here.
    written = []
    try:
        _private_write(ca_dir / CA_KEY, private_key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        written.append(ca_dir / CA_KEY)
        _private_write(ca_dir / CA_CERT, certificate.public_bytes(
            serialization.Encoding.PEM))
    except OSError as problem:
        for path in written:
            try:
                path.unlink()
            except OSError:
                pass
        raise IssuerError("The certificate authority could not be created: "
                          + str(problem)[:120]) from problem
    return private_key, certificate, True


def _set_not_before(builder, value):
    return (builder.not_valid_before_utc(value) if hasattr(builder, "not_valid_before_utc")
            else builder.not_valid_before(value.replace(tzinfo=None)))


def _set_not_after(builder, value):
    return (builder.not_valid_after_utc(value) if hasattr(builder, "not_valid_after_utc")
            else builder.not_valid_after(value.replace(tzinfo=None)))


def load_or_create_ca(ca_dir, installation_id):
    """(private_key, certificate, created). The CA belongs to one installation id and
    is created exactly once; a stored CA bound to another installation, or one with no
    recorded installation binding at all, is refused rather than replaced, and an
    expired CA is refused rather than quietly renewed (DEC-NET-002: losing the issuer
    means every device must enroll again, so silence here would be destruction;
    deliberate replacement is the separate certificate-recovery slice)."""
    if not HEX32.fullmatch(str(installation_id or "")):
        raise IssuerError("The installation carries no installation id; the certificate "
                          "authority is bound to one")
    private_key, certificate = _read_pair(ca_dir)
    if private_key is None:
        return _create_ca(ca_dir, installation_id)
    stored = CA_OWNER_RE.search(certificate.subject.rfc4514_string())
    if stored is None:
        raise IssuerError("The stored certificate authority names no installation id, so it "
                          "cannot be recognized as this installation's; nothing was replaced")
    if stored.group(1) != installation_id:
        raise IssuerError("The stored certificate authority belongs to a different "
                          "installation; nothing was replaced")
    if not _valid_now(certificate):
        raise IssuerError("This installation's certificate authority has expired; re-enrolling "
                          "every device is a deliberate operator decision, not an automatic one")
    return private_key, certificate, False


def coverage(profile, listener):
    """The exact names the leaf will cover: the listener's approved addresses plus the
    optional profile hostname. Nothing else is ever covered — not a Host header, not a
    discovered address that the operator has not approved."""
    names = [profile["host"]] if profile.get("host") else []
    return names + list(listener["addresses"])


def issue_leaf(ca_dir, network_dir, profile, listener, private_key, certificate):
    """Issue (or renew) the built-in HTTPS leaf covering exactly the approved names.
    Renewing under the same CA preserves the CA, so device trust survives an address
    change (DEC-NET-003). The pair is staged privately beside the listener, validated as
    one pair, and only then published by rename at owner read/write, group read, in the
    network directory's own group, where the service reads it; the CA private key never
    comes here."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID
    names = coverage(profile, listener)
    san = []
    for name in names:
        try:
            san.append(x509.IPAddress(ipaddress.ip_address(name)))
        except ValueError:
            san.append(x509.DNSName(name))
    leaf_key = ec.generate_private_key(ec.SECP384R1())
    now = _now()
    subject = x509.Name([
        x509.NameAttribute(NameOID.COMMON_NAME, "Books " + profile["installation_id"]),
        x509.NameAttribute(NameOID.ORGANIZATION_NAME, ROOT_NAME)])
    builder = (x509.CertificateBuilder().subject_name(subject).issuer_name(certificate.subject)
               .public_key(leaf_key.public_key())
               .serial_number(x509.random_serial_number())
               .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
               .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                            key_encipherment=True, data_encipherment=False,
                                            key_agreement=False, key_cert_sign=False,
                                            crl_sign=False, encipher_only=False,
                                            decipher_only=False), critical=True)
               .add_extension(x509.ExtendedKeyUsage([x509.OID_SERVER_AUTH]), critical=False)
               .add_extension(x509.SubjectAlternativeName(san), critical=False)
               .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                   certificate.public_key()), critical=False))
    leaf = _set_not_after(_set_not_before(builder, now - timedelta(minutes=5)),
                          now + timedelta(days=LEAF_DAYS)).sign(private_key, hashes.SHA384())
    network_dir = Path(network_dir)
    if network_dir.is_symlink() or any(parent.is_symlink() for parent in network_dir.parents):
        raise IssuerError("The network directory passes through a symlink")
    prepared = network_dir.exists()  # an operator-prepared directory keeps its own mode
    network_dir.mkdir(mode=0o750, parents=True, exist_ok=True)
    directory_gid = None
    if os.name == "posix":
        if not prepared:
            os.chmod(network_dir, 0o750)
        directory_stat = os.stat(network_dir)  # the directory itself was refused if a symlink
        if directory_stat.st_mode & 0o022:
            raise IssuerError("The network directory is writable by group or other; the "
                              "operator must prepare it root:books at 0o750 (M12-009)")
        directory_gid = directory_stat.st_gid
    final_cert = network_dir / installation.LEAF_CERT
    final_key = network_dir / installation.LEAF_KEY
    _check_final_target(final_cert)
    _check_final_target(final_key)
    try:
        with tempfile.TemporaryDirectory(dir=network_dir, prefix=".leaf-") as stage:
            staged_cert = Path(stage) / installation.LEAF_CERT
            staged_key = Path(stage) / installation.LEAF_KEY
            _private_write(staged_cert, leaf.public_bytes(serialization.Encoding.PEM),
                           directory_gid)
            _private_write(staged_key, leaf_key.private_bytes(
                serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption()), directory_gid)
            try:
                ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER).load_cert_chain(
                    str(staged_cert), str(staged_key))
            except (ssl.SSLError, OSError, ValueError) as problem:
                raise IssuerError("The issued leaf and key do not load as one pair: "
                                  + str(problem)[:120]) from problem
            if os.name == "posix":
                staged_cert.chmod(0o640)
                staged_key.chmod(0o640)
            # Keep the previous public certificate for rollback until the key
            # rename succeeds. A crash between renames still fails closed at start.
            prior = Path(stage) / "previous.pem"
            if final_cert.exists():
                os.link(final_cert, prior)
            os.replace(staged_cert, final_cert)
            try:
                os.replace(staged_key, final_key)
            except OSError:
                if prior.exists():
                    os.replace(prior, final_cert)
                else:
                    final_cert.unlink()
                raise
    except OSError as problem:
        raise IssuerError("The network directory refused the issued pair: "
                          + str(problem)[:120]) from problem
    return {"leaf_not_after": leaf.not_valid_after_utc.isoformat()
            if hasattr(leaf, "not_valid_after_utc") else leaf.not_valid_after.isoformat(),
            "leaf_sha256": hashlib.sha256(leaf.public_bytes(
                serialization.Encoding.DER)).hexdigest()}


def _profile_and_listener(network_dir=None):
    """The profile and root-prepared listener this installation must serve, or a refusal.
    The network directory is injectable so the offline tests use a disposable fixture
    instead of `/run/books-network`."""
    try:
        profile = installation.load_profile(Path(os.environ.get("BOOKS_PROFILE",
                                                                "/etc/books/installation.json")))
    except installation.InstallationError as problem:
        raise IssuerError(str(problem)) from problem
    if profile["mode"] != "builtin":
        raise IssuerError("Only a built-in HTTPS installation has a Books certificate "
                          "authority; an external proxy installation keeps its own TLS policy")
    if not profile["installation_id"]:
        raise IssuerError("This installation profile carries no installation id")
    listener, refusal = installation.load_listener(Path(network_dir) if network_dir else NETWORK_DIR,
                                                   profile["installation_id"], profile["ipv6"])
    if listener is None:
        raise IssuerError(refusal)
    return profile, listener


def issue_network(ca_dir=None, network_dir=None):
    """The operator command behind `server.py issue-network`: create the installation's
    certificate authority once, issue or renew the leaf for exactly the approved names,
    and report the public fingerprint and coverage. The report carries no private
    material, and an address change never changes the reported `ca_sha256`."""
    ca_dir = Path(ca_dir) if ca_dir else CA_DIR
    profile, listener = _profile_and_listener(network_dir)
    private_key, certificate, created = load_or_create_ca(ca_dir, profile["installation_id"])
    leaf = issue_leaf(ca_dir, Path(network_dir) if network_dir else NETWORK_DIR,
                      profile, listener, private_key, certificate)
    return {"created": created, "ca_sha256": fingerprint(certificate),
            "ca_not_after": (certificate.not_valid_after_utc.isoformat()
                             if hasattr(certificate, "not_valid_after_utc")
                             else certificate.not_valid_after.isoformat()),
            "covered": coverage(profile, listener), **leaf}


def network_root(ca_dir=None):
    """The operator command behind `server.py network-root`: the public root PEM and
    its SHA-256 fingerprint for the guided trust step (DEC-NET-002). It creates
    nothing, issues nothing and prints no private material."""
    from cryptography.hazmat.primitives.serialization import Encoding
    ca_dir = Path(ca_dir) if ca_dir else CA_DIR
    private_key, certificate = _read_pair(ca_dir)
    if private_key is None:
        raise IssuerError("This installation has no certificate authority yet; run "
                          "issue-network after the network is approved")
    return {"ca_sha256": fingerprint(certificate),
            "ca_pem": certificate.public_bytes(Encoding.PEM).decode("ascii"),
            "ca_valid": _valid_now(certificate),
            "ca_not_after": (certificate.not_valid_after_utc.isoformat()
                             if hasattr(certificate, "not_valid_after_utc")
                             else certificate.not_valid_after.isoformat())}
