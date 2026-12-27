"""M12-009 installation certificate authority and leaf issuance.

Synthetic disposable material only. Every authority, leaf, profile, listener and book in
this file is written into a temporary directory and removed with it; `BOOKS_CA_DIR` and
`BOOKS_NETWORK_DIR` point at those directories, so no `/var/lib/books-ca` or
`/run/books-network` path is read, written or claimed. Nothing here starts gunicorn, binds
a socket, opens a connection, runs `ip`, enrolls a device on a real host or serves a
request. The launcher subprocess is run only to show its `issue-network` and
`network-root` commands report, refuse or write the synthetic fixture they are given.

Contract: DEC-NET-001 (a distinct private issuer per installation serves built-in HTTPS),
DEC-NET-002 (the owner is walked through trusting the public root, comparing its SHA-256
fingerprint with the console), DEC-NET-003 (an address change preserves the issuer rather
than replacing it), DEC-NET-010 (TLS private keys stay out of book storage and out of an
ordinary Books backup), DEC-NET-011 (a dedicated directory by default), DEC-NET-013 (the
chosen hostname is covered by the certificate and the host checks while approved IP access
is retained), and M12_TICKETS.md §Proposed implementation safeguards (a distinct private
issuer per installation, its public root fingerprint verified through the trusted console
before enrolling a device, signing keys kept out of the web application and the generic
installer, certificates never issued from arbitrary Host headers).

Other slices, deliberately not tested here: the browser-side guided trust wizard,
encrypted CA export and deliberate CA replacement, mDNS advertisement, approval
expiration, and switching pending networks (M12-010).
"""
import hashlib
import json
import os
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import installation  # noqa: E402
import issuer  # noqa: E402
import server  # noqa: E402  (importing the launcher starts nothing)

from core.tests_m12_001 import synthetic_profile  # noqa: E402

POSIX = os.name == "posix"
INSTALLATION_ID = synthetic_profile()["installation_id"]
OTHER_INSTALLATION = hashlib.sha256(b"another synthetic installer").hexdigest()[:32]
V4 = "192.168.1.10"
V6 = "fd00::1234"
PAIRING = synthetic_profile()["pairing"]
BOOTSTRAP = synthetic_profile()["bootstrap"]


def builtin_profile(**changes):
    """The built-in HTTPS profile in the shape the installer writes: explicit mode, no
    proxy, and the same pairing and installation keys a proxy profile carries."""
    profile = synthetic_profile()
    profile.update({"mode": "builtin", "proxy": "", "host": "books.internal.example"})
    profile.update(changes)
    return profile


def validity(builder, start, end):
    """Set a certificate's validity window with whichever spelling this host's
    cryptography offers: the `_utc` setters, or the legacy naive ones."""
    if hasattr(builder, "not_valid_before_utc"):
        return builder.not_valid_before_utc(start).not_valid_after_utc(end)
    return (builder.not_valid_before(start.replace(tzinfo=None))
            .not_valid_after(end.replace(tzinfo=None)))


def mode_of(path):
    return stat.S_IMODE(path.stat().st_mode)


class ScratchTests(unittest.TestCase):
    """One temporary directory per test: the authority, leaf, profile and listener live
    there and are removed with it."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-009-")
        self.addCleanup(holder.cleanup)
        self.scratch = Path(holder.name)
        self.authority = self.scratch / "ca"
        self.network = self.scratch / "network"

    def write_json(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def write_profile(self, profile=None, name="installation.json"):
        return self.write_json(self.scratch / name, profile or builtin_profile())

    def write_listener(self, addresses=(V4, V6), installation_id=INSTALLATION_ID, directory=None):
        directory = directory or self.network
        return self.write_json(Path(directory) / installation.LISTENER_FILE,
                               {"installation_id": installation_id, "addresses": list(addresses)})

    def issue(self, profile=None, addresses=(V4, V6), authority=None, network=None):
        """Issue through the real profile and listener path, with both directories
        pointed at this test's scratch material."""
        profile_path = self.write_profile(profile)
        self.write_listener(addresses, directory=network or self.network)
        with patch.dict(os.environ, {"BOOKS_PROFILE": str(profile_path)}):
            return issuer.issue_network(authority or self.authority, network or self.network)

    def leaf(self, network=None):
        from cryptography import x509
        return x509.load_pem_x509_certificate(
            (Path(network or self.network) / installation.LEAF_CERT).read_bytes())

    def authority_certificate(self, authority=None):
        from cryptography import x509
        return x509.load_pem_x509_certificate(
            (Path(authority or self.authority) / issuer.CA_CERT).read_bytes())

    def covered_names(self, network=None):
        from cryptography import x509
        return sorted(str(item.value) for item in
                      self.leaf(network).extensions.get_extension_for_class(
                          x509.SubjectAlternativeName).value)


class AuthorityTests(ScratchTests):
    """DEC-NET-002 and DEC-NET-010: one authority per installation, created once, never
    quietly replaced, and never renewed past its own expiry without a decision."""

    def test_the_authority_is_created_once_and_keeps_its_fingerprint(self):
        first = self.issue()
        self.assertIs(first["created"], True)
        self.assertTrue((self.authority / issuer.CA_KEY).is_file())
        self.assertTrue((self.authority / issuer.CA_CERT).is_file())
        second = self.issue()
        self.assertIs(second["created"], False)
        self.assertEqual(second["ca_sha256"], first["ca_sha256"])

    def test_renewing_the_leaf_changes_only_the_leaf(self):
        """DEC-NET-003: an address change renews the leaf under the same authority, so
        already-enrolled device trust survives it."""
        first = self.issue()
        authority_bytes = (self.authority / issuer.CA_CERT).read_bytes()
        key_bytes = (self.authority / issuer.CA_KEY).read_bytes()
        moved = self.issue(addresses=["192.168.1.40"])
        self.assertEqual(moved["ca_sha256"], first["ca_sha256"])
        self.assertNotEqual(moved["leaf_sha256"], first["leaf_sha256"])
        self.assertEqual((self.authority / issuer.CA_CERT).read_bytes(), authority_bytes,
                         "renewing a leaf must not touch the authority certificate")
        self.assertEqual((self.authority / issuer.CA_KEY).read_bytes(), key_bytes,
                         "renewing a leaf must not touch the authority private key")
        self.assertFalse((self.network / "ca.key").exists(),
                         "the authority private key never travels to the network directory")

    def test_the_authority_is_bound_to_one_installation(self):
        self.issue()
        before = {path.name: path.read_bytes() for path in sorted(self.authority.iterdir())}
        with self.assertRaises(issuer.IssuerError) as caught:
            self.issue(builtin_profile(installation_id=OTHER_INSTALLATION))
        self.assertIn("different installation", str(caught.exception))
        self.assertEqual({path.name: path.read_bytes() for path in sorted(self.authority.iterdir())},
                         before, "a foreign installation must never replace the authority")

    def test_an_authority_naming_no_installation_is_refused_not_adopted(self):
        """A stored authority this installation cannot recognize stays refused rather
        than being treated as its own."""
        self.issue()
        certificate = self.authority_certificate()
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        key, stored = rsa.generate_private_key(public_exponent=65537, key_size=2048), certificate
        unsigned = (x509.CertificateBuilder()
                    .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,
                                                                issuer.ROOT_NAME)]))
                    .issuer_name(stored.subject).public_key(key.public_key())
                    .serial_number(x509.random_serial_number())
                    .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True))
        now = datetime.now(timezone.utc)
        unsigned = validity(unsigned, now - timedelta(minutes=5), now + timedelta(days=30))
        directory = self.scratch / "unbound"
        directory.mkdir(mode=0o700)
        (directory / issuer.CA_KEY).write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        (directory / issuer.CA_CERT).write_bytes(unsigned.sign(key, hashes.SHA384())
                                                 .public_bytes(serialization.Encoding.PEM))
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.load_or_create_ca(directory, INSTALLATION_ID)
        self.assertIn("names no installation id", str(caught.exception))

    def test_an_expired_authority_is_refused_rather_than_renewed(self):
        """Re-enrolling every device is an operator decision, so an expired authority is
        named, not silently replaced."""
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, issuer.ROOT_NAME),
                          x509.NameAttribute(NameOID.ORGANIZATIONAL_UNIT_NAME,
                                            "installation=" + INSTALLATION_ID)])
        past = datetime.now(timezone.utc) - timedelta(days=1)
        certificate = validity((x509.CertificateBuilder().subject_name(name).issuer_name(name)
                                .public_key(key.public_key())
                                .serial_number(x509.random_serial_number())
                                .add_extension(x509.BasicConstraints(ca=True, path_length=0),
                                               critical=True)),
                               past - timedelta(days=30), past).sign(key, hashes.SHA384())
        directory = self.scratch / "expired"
        directory.mkdir(mode=0o700)
        (directory / issuer.CA_KEY).write_bytes(key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        (directory / issuer.CA_CERT).write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.load_or_create_ca(directory, INSTALLATION_ID)
        self.assertIn("expired", str(caught.exception))
        self.assertEqual(x509.load_pem_x509_certificate(
            (directory / issuer.CA_CERT).read_bytes()).serial_number, certificate.serial_number,
                         "the expired authority must stay exactly as it was")

    def test_half_an_authority_pair_is_a_refusal_not_a_repair(self):
        self.issue()
        half = self.scratch / "half"
        half.mkdir(mode=0o700)
        shutil.copyfile(self.authority / issuer.CA_KEY, half / issuer.CA_KEY)
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.load_or_create_ca(half, INSTALLATION_ID)
        self.assertIn("broken", str(caught.exception))
        self.assertFalse((half / issuer.CA_CERT).exists(), "no missing half is invented")

    def test_an_authority_key_that_does_not_match_its_certificate_is_refused(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        self.issue()
        stranger = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        (self.authority / issuer.CA_KEY).write_bytes(stranger.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption()))
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.load_or_create_ca(self.authority, INSTALLATION_ID)
        self.assertIn("do not form one pair", str(caught.exception))

    def test_a_garbage_authority_key_is_a_refusal(self):
        self.issue()
        (self.authority / issuer.CA_KEY).write_bytes(b"not a key at all")
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.load_or_create_ca(self.authority, INSTALLATION_ID)
        self.assertIn("cannot be read", str(caught.exception))

    @unittest.skipUnless(POSIX, "a symlinked authority is a POSIX permission case")
    def test_a_symlinked_authority_directory_is_refused(self):
        real = self.scratch / "real-ca"
        link = self.scratch / "linked-ca"
        os.symlink(str(real), str(link))
        with self.assertRaises(issuer.IssuerError) as caught:
            self.issue(authority=link)
        self.assertIn("symlink", str(caught.exception))
        self.assertFalse(link.exists() and real.exists(), "nothing is created through the symlink")

    @unittest.skipUnless(POSIX, "group and other access bits only exist on POSIX")
    def test_the_authority_material_is_private(self):
        self.issue()
        self.assertEqual(mode_of(self.authority) & 0o077, 0,
                         "the dedicated authority directory is owner-only (DEC-NET-011)")
        self.assertEqual(mode_of(self.authority / issuer.CA_KEY) & 0o077, 0)
        self.assertEqual(mode_of(self.authority / issuer.CA_CERT) & 0o077, 0)

    @unittest.skipUnless(POSIX, "group and other access bits only exist on POSIX")
    def test_a_world_readable_authority_is_refused_rather_than_used(self):
        self.issue()
        os.chmod(self.authority / issuer.CA_KEY, 0o644)
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.load_or_create_ca(self.authority, INSTALLATION_ID)
        self.assertIn("not private", str(caught.exception))

    def test_an_external_proxy_installation_has_no_books_authority(self):
        """DEC-NET-001: an installation behind its own proxy keeps its own TLS policy."""
        profile = synthetic_profile()  # proxy mode, as every installed proxy book has it
        with self.assertRaises(issuer.IssuerError) as caught:
            self.issue(profile)
        self.assertIn("built-in HTTPS installation", str(caught.exception))
        self.assertFalse(self.authority.exists(), "no authority is created for a proxy installation")

    def test_a_profile_without_an_installation_id_issues_nothing(self):
        profile = builtin_profile(installation_id="")
        with self.assertRaises(issuer.IssuerError) as caught:
            self.issue(profile)
        self.assertIn("no installation id", str(caught.exception))
        self.assertFalse(self.authority.exists())

    def test_no_prepared_listener_means_no_authority_and_no_leaf(self):
        """Issuance follows the approved networks; it never invents them."""
        profile_path = self.write_profile()
        with patch.dict(os.environ, {"BOOKS_PROFILE": str(profile_path)}):
            with self.assertRaises(issuer.IssuerError) as caught:
                issuer.issue_network(self.authority, self.network)
        self.assertIn("network listener", str(caught.exception))
        self.assertFalse(self.authority.exists())
        self.assertFalse(self.network.exists())

    def test_a_listener_for_another_installation_issues_nothing(self):
        profile_path = self.write_profile()
        self.write_listener(installation_id=OTHER_INSTALLATION)
        with patch.dict(os.environ, {"BOOKS_PROFILE": str(profile_path)}):
            with self.assertRaises(issuer.IssuerError) as caught:
                issuer.issue_network(self.authority, self.network)
        self.assertIn("different installation", str(caught.exception))
        self.assertFalse(self.authority.exists())


class LeafCoverageTests(ScratchTests):
    """The leaf covers exactly the approved names: the listener's addresses plus the
    optional hostname, never a Host header and never a discovered address."""

    def test_the_leaf_covers_the_approved_addresses_and_the_hostname(self):
        report = self.issue()
        self.assertEqual(report["covered"], ["books.internal.example", V4, V6])
        self.assertEqual(self.covered_names(), sorted([V4, V6, "books.internal.example"]))

    def test_coverage_without_a_hostname_is_the_approved_addresses_only(self):
        """DEC-NET-013 keeps IP access usable: a name is an addition, never a
        replacement."""
        report = self.issue(builtin_profile(host=""))
        self.assertEqual(report["covered"], [V4, V6])
        self.assertEqual(self.covered_names(), sorted([V4, V6]))

    def test_coverage_matches_the_launcher_host_list_exactly(self):
        """Listener configuration, host checks and certificate coverage change together
        (M12_TICKETS.md §Proposed implementation safeguards). The two spellings differ by
        design: Django matches an IPv6 Host literal against a bracketed entry, while a
        certificate carries an IP address, not bracketed text."""
        profile = installation.load_profile(self.write_profile())
        listener, refusal = installation.load_listener(self.write_listener().parent,
                                                       INSTALLATION_ID, True)
        self.assertEqual(refusal, "")
        self.issue()
        hosts = sorted(name.strip("[]") for name in server._hosts(profile, listener))
        self.assertEqual(hosts, self.covered_names())

    def test_coverage_never_names_an_unapproved_address(self):
        """A live address the operator has not approved is never covered, and neither is
        anything a request could claim."""
        report = self.issue(addresses=[V4])
        self.assertEqual(report["covered"], ["books.internal.example", V4])
        for claim in ("10.9.9.9", "fd00::9999", "books.example", "127.0.0.1", "169.254.1.1",
                      "2001:db8::1"):
            self.assertNotIn(claim, report["covered"])
        self.assertNotIn("10.9.9.9", self.covered_names())

    def test_ipv6_off_stops_ipv6_coverage(self):
        """The IPv6 switch omits IPv6 certificate coverage (M12_TICKETS.md 008)."""
        report = self.issue(builtin_profile(ipv6=False), addresses=[V4])
        self.assertEqual(report["covered"], ["books.internal.example", V4])
        self.assertNotIn(V6, self.covered_names())
        with self.assertRaises(issuer.IssuerError) as caught:
            self.issue(builtin_profile(ipv6=False), addresses=[V4, V6])
        self.assertIn("IPv6", str(caught.exception))

    def test_the_leaf_is_a_server_leaf_chained_to_the_authority(self):
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import padding
        self.issue()
        authority, leaf = self.authority_certificate(), self.leaf()
        authority.public_key().verify(leaf.signature, leaf.tbs_certificate_bytes,
                                      padding.PKCS1v15(), leaf.signature_hash_algorithm)
        self.assertEqual(leaf.issuer, authority.subject)
        self.assertFalse(leaf.extensions.get_extension_for_class(x509.BasicConstraints).value.ca)
        usage = leaf.extensions.get_extension_for_class(x509.KeyUsage).value
        self.assertTrue(usage.digital_signature and usage.key_encipherment)
        self.assertFalse(usage.key_cert_sign)
        self.assertEqual(leaf.extensions.get_extension_for_class(
            x509.ExtendedKeyUsage).value, x509.ExtendedKeyUsage([x509.OID_SERVER_AUTH]))
        self.assertLess(leaf.not_valid_after_utc,
                        authority.not_valid_after_utc, "a leaf never outlives its authority")

    @unittest.skipUnless(POSIX, "directory access bits only exist on POSIX")
    def test_an_operator_prepared_network_directory_keeps_its_own_mode(self):
        """The issuer prepares a directory it creates and never loosens one the operator
        prepared more strictly; only the files it wrote are given their modes."""
        self.network.mkdir(mode=0o700)
        os.chmod(self.network, 0o700)
        self.issue()
        self.assertEqual(mode_of(self.network), 0o700)
        self.assertEqual(mode_of(self.network / installation.LEAF_KEY) & 0o004, 0)
        self.assertEqual(mode_of(self.network / installation.LEAF_CERT) & 0o004, 0)

    def test_the_issued_pair_is_what_the_serving_check_accepts(self):
        """The issued leaf and key load through the same check `start` uses. Nothing is
        served here: only the pair check runs."""
        self.issue()
        pair, refusal = installation.load_tls_pair(self.network)
        self.assertEqual(refusal, "")
        self.assertEqual(pair["cert"], str(self.network / installation.LEAF_CERT))
        self.assertEqual(pair["key"], str(self.network / installation.LEAF_KEY))

    @unittest.skipUnless(POSIX, "the group and other access bits only exist on POSIX")
    def test_the_issued_pair_reaches_the_service_account_without_other_access(self):
        """`installation.load_tls_pair` closes service rather than serve a leaf readable
        by other, while the `books` service account must be able to read the pair this
        root-run command writes (User=books in deploy/native/books.service)."""
        self.issue()
        for name in (installation.LEAF_CERT, installation.LEAF_KEY):
            mode = mode_of(self.network / name)
            self.assertEqual(mode & 0o004, 0, name + " must not be readable by other")
            self.assertTrue(mode & 0o040, name + " must stay readable by the service group")
            self.assertTrue(mode & 0o200, name + " must stay writable by the installing owner")
        self.assertEqual(mode_of(self.network) & 0o007, 0,
                         "the network directory carries no other access")

    def test_the_two_directories_hold_only_their_own_material(self):
        """DEC-NET-010 and §Proposed implementation safeguards: the signing authority
        stays in its own dedicated directory, and only the serving leaf sits beside the
        listener where the service reads it."""
        self.issue()
        self.assertEqual({path.name for path in self.network.iterdir()},
                         {installation.LISTENER_FILE, installation.LEAF_CERT, installation.LEAF_KEY})
        self.assertIn(b"PRIVATE KEY", (self.network / installation.LEAF_KEY).read_bytes(),
                      "the serving leaf key is real material, kept outside book storage")
        self.assertNotIn(b"PRIVATE KEY", (self.network / installation.LEAF_CERT).read_bytes())
        for name in (issuer.CA_KEY, issuer.CA_CERT):
            self.assertFalse((self.network / name).exists())
        for name in (installation.LEAF_CERT, installation.LEAF_KEY, installation.LISTENER_FILE):
            self.assertFalse((self.authority / name).exists())

    def test_the_report_carries_no_private_material(self):
        report = self.issue()
        text = json.dumps(report, sort_keys=True)
        for secret in ("PRIVATE KEY", "-----BEGIN"):
            self.assertNotIn(secret, text)
        self.assertEqual(sorted(report), ["ca_not_after", "ca_sha256", "covered", "created",
                                          "leaf_not_after", "leaf_sha256"])


class IssuerHardeningTests(ScratchTests):
    """M12-009 issuer hardening: a root-run issuer must leave the leaf pair reachable by
    the service group it was prepared for, must stage and validate a pair before it
    replaces the serving pair, and must fail closed instead of following a symlink,
    truncating a hard-linked target, or writing through an unsafe directory."""

    def issued_authority(self):
        self.issue()
        return issuer.load_or_create_ca(self.authority, INSTALLATION_ID)

    def network_names(self, directory):
        return {path.name for path in directory.iterdir()}

    @unittest.skipUnless(POSIX, "a dangling authority symlink is a POSIX permission case")
    def test_a_dangling_authority_symlink_is_refused_before_anything_is_written(self):
        """exists() cannot see a dangling link, so creation must refuse it and create
        nothing: no target, no certificate, no half a pair."""
        self.authority.mkdir(mode=0o700)
        ghost = self.scratch / "ghost-ca-target"
        os.symlink(str(ghost), str(self.authority / issuer.CA_KEY))
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.load_or_create_ca(self.authority, INSTALLATION_ID)
        self.assertIn("symlink", str(caught.exception))
        self.assertFalse(ghost.exists(), "the dangling link target was never created")
        self.assertFalse((self.authority / issuer.CA_CERT).exists(),
                         "nothing was written beside the trap")

    @unittest.skipUnless(POSIX, "a symlinked network directory is a POSIX permission case")
    def test_a_symlinked_network_directory_is_refused(self):
        key, certificate, _ = self.issued_authority()
        real = self.scratch / "real-network"
        real.mkdir(mode=0o750)
        link = self.scratch / "link-network"
        os.symlink(str(real), str(link))
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.issue_leaf(self.authority, link, builtin_profile(),
                              {"addresses": [V4]}, key, certificate)
        self.assertIn("symlink", str(caught.exception))
        self.assertEqual(self.network_names(real), set(), "nothing is written through the link")

    @unittest.skipUnless(POSIX, "a symlinked network parent is a POSIX permission case")
    def test_a_symlinked_network_directory_parent_is_refused(self):
        key, certificate, _ = self.issued_authority()
        real_parent = self.scratch / "net-parent"
        target = real_parent / "network"
        target.mkdir(parents=True, mode=0o750)
        os.symlink(str(real_parent), str(self.scratch / "net-link"))
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.issue_leaf(self.authority, self.scratch / "net-link" / "network",
                              builtin_profile(), {"addresses": [V4]}, key, certificate)
        self.assertIn("symlink", str(caught.exception))
        self.assertEqual(self.network_names(target), set())

    @unittest.skipUnless(POSIX, "a dangling leaf symlink is a POSIX permission case")
    def test_a_dangling_leaf_symlink_is_refused_and_never_followed(self):
        """Renewing over a planted dangling link refuses, creates no target, and leaves
        the old serving certificate exactly where it was."""
        self.issue()
        cert_before = (self.network / installation.LEAF_CERT).read_bytes()
        ghost = self.scratch / "ghost-leaf-target"
        os.unlink(self.network / installation.LEAF_KEY)
        os.symlink(str(ghost), str(self.network / installation.LEAF_KEY))
        with self.assertRaises(issuer.IssuerError) as caught:
            self.issue()
        self.assertIn("symlink", str(caught.exception))
        self.assertFalse(ghost.exists(), "the dangling link target was never created")
        self.assertEqual((self.network / installation.LEAF_CERT).read_bytes(), cert_before,
                         "a refused issue must not disturb the old pair")
        self.assertEqual(self.network_names(self.network),
                         {installation.LISTENER_FILE, installation.LEAF_CERT,
                          installation.LEAF_KEY}, "no staged material survives the refusal")

    @unittest.skipUnless(POSIX, "a leaf symlink to a real file is a POSIX permission case")
    def test_a_leaf_symlink_to_a_real_file_is_refused_and_not_written_through(self):
        self.issue()
        victim = self.scratch / "someone-elses-file"
        victim.write_bytes(b"someone else's key material")
        os.unlink(self.network / installation.LEAF_KEY)
        os.symlink(str(victim), str(self.network / installation.LEAF_KEY))
        with self.assertRaises(issuer.IssuerError) as caught:
            self.issue()
        self.assertIn("symlink", str(caught.exception))
        self.assertEqual(victim.read_bytes(), b"someone else's key material",
                         "the issuer never writes through a planted symlink")

    @unittest.skipUnless(POSIX, "a hard link is a POSIX permission case")
    def test_a_hard_linked_leaf_is_refused_rather_than_truncated(self):
        self.issue()
        key_before = (self.network / installation.LEAF_KEY).read_bytes()
        shadow = self.scratch / "shadow-of-the-leaf-key"
        os.link(str(self.network / installation.LEAF_KEY), str(shadow))
        with self.assertRaises(issuer.IssuerError) as caught:
            self.issue()
        self.assertIn("hard link", str(caught.exception))
        self.assertEqual(shadow.read_bytes(), key_before,
                         "the shared contents must stay exactly as they were")
        self.assertEqual((self.network / installation.LEAF_KEY).read_bytes(), key_before)

    @unittest.skipUnless(POSIX, "directory access bits only exist on POSIX")
    def test_a_group_or_world_writable_network_directory_is_refused(self):
        """A directory another account could write into could swap the leaf the service
        serves; the issuer refuses it and never chmods the operator's own mode."""
        for mode in (0o770, 0o775, 0o777):
            directory = self.scratch / ("unsafe-network-%o" % mode)
            directory.mkdir(mode=mode)
            os.chmod(directory, mode)
            with self.assertRaises(issuer.IssuerError) as caught:
                self.issue(network=directory)
            self.assertIn("writable by group or other", str(caught.exception),
                          "mode %o" % mode)
            self.assertEqual(self.network_names(directory), {installation.LISTENER_FILE},
                             "no leaf is issued into an unsafe directory (mode %o)" % mode)
            self.assertEqual(mode_of(directory), mode, "the unsafe mode is left for the operator to fix")

    def test_a_pair_that_fails_validation_replaces_nothing_and_leaves_no_temp_material(self):
        """The staged pair is validated before the serving pair is replaced; a bad issue
        is a refusal, not a half replacement."""
        self.issue()
        cert_before = (self.network / installation.LEAF_CERT).read_bytes()
        key_before = (self.network / installation.LEAF_KEY).read_bytes()

        class BrokenSSL:
            """A stand-in for the ssl module the issuer looks up, so the staged pair
            fails its load check without any real TLS material being wrong."""
            SSLError = ssl.SSLError
            PROTOCOL_TLS_SERVER = ssl.PROTOCOL_TLS_SERVER

            class SSLContext:
                def __init__(self, protocol):
                    pass

                def load_cert_chain(self, certfile, keyfile=None):
                    raise ssl.SSLError("synthetic staged mismatch")

        with patch.object(issuer, "ssl", BrokenSSL):
            with self.assertRaises(issuer.IssuerError) as caught:
                self.issue(addresses=["192.168.1.40"])
        self.assertIn("do not load as one pair", str(caught.exception))
        self.assertEqual((self.network / installation.LEAF_CERT).read_bytes(), cert_before)
        self.assertEqual((self.network / installation.LEAF_KEY).read_bytes(), key_before)
        self.assertEqual(self.network_names(self.network),
                         {installation.LISTENER_FILE, installation.LEAF_CERT,
                          installation.LEAF_KEY},
                         "no staged temporary material survives a failed issue")

    def test_key_publish_failure_restores_previous_certificate(self):
        self.issue()
        files = [self.network / name for name in (installation.LEAF_CERT, installation.LEAF_KEY)]
        original = [path.read_bytes() for path in files]
        replace = os.replace

        def fail_on_key(source, target):
            if Path(target) == files[1]:
                raise PermissionError("synthetic publication failure")
            replace(source, target)

        with patch.object(os, "replace", fail_on_key), self.assertRaises(issuer.IssuerError):
            self.issue()
        self.assertEqual(original, [path.read_bytes() for path in files])
        self.assertEqual(self.network_names(self.network),
                         {installation.LISTENER_FILE, installation.LEAF_CERT, installation.LEAF_KEY})

    @unittest.skipUnless(POSIX, "POSIX group ownership")
    def test_group_handoff_failure_cannot_publish_a_leaf(self):
        self.issue()
        key = self.network / installation.LEAF_KEY
        old = key.read_bytes()
        with patch.object(os, "fchown", side_effect=PermissionError("synthetic")), self.assertRaises(
                issuer.IssuerError):
            self.issue()
        self.assertEqual(old, key.read_bytes())

    @unittest.skipUnless(POSIX, "group inheritance is a POSIX permission case")
    def test_the_issued_pair_carries_the_network_directory_group_not_the_issuers_own(self):
        """The root-run command writes root:root by default; the published leaf must
        instead carry the operator-prepared directory's group (os.fchown), so the
        `books` service group can read it, while the directory mode stays the
        operator's and the CA keeps its own group and stays private."""
        directory = self.network
        directory.mkdir(mode=0o750)
        os.chmod(directory, 0o750)
        wanted = directory.stat().st_gid
        try:
            import grp
            for group in grp.getgrall():
                if group.gr_gid != wanted and group.gr_gid in os.getgroups():
                    os.chown(directory, -1, group.gr_gid)  # a group the issuer's own account is not required to be in
                    wanted = directory.stat().st_gid
                    break
        except (ImportError, OSError):
            pass  # no second group this account may use: the inheritance check still stands
        self.issue()
        for name in (installation.LEAF_CERT, installation.LEAF_KEY):
            published = directory / name
            self.assertEqual(published.stat().st_gid, wanted,
                             name + " must carry the network directory's group")
            self.assertEqual(mode_of(published), 0o640)
        self.assertEqual(mode_of(directory), 0o750, "the operator-prepared mode is not loosened")
        self.assertEqual((self.authority / issuer.CA_KEY).stat().st_gid,
                         self.authority.stat().st_gid, "the CA keeps its own group")
        self.assertEqual(mode_of(self.authority / issuer.CA_KEY), 0o600,
                         "group inheritance never reaches the CA")


class PublicRootTests(ScratchTests):
    """DEC-NET-002: the public root and its fingerprint are what the trusted console
    prints for the guided trust step."""

    def test_the_public_root_matches_the_issued_authority(self):
        issued = self.issue()
        report = issuer.network_root(self.authority)
        self.assertEqual(report["ca_sha256"], issued["ca_sha256"])
        self.assertIs(report["ca_valid"], True)
        from cryptography import x509
        printed = x509.load_pem_x509_certificate(report["ca_pem"].encode("ascii"))
        self.assertEqual(printed, self.authority_certificate())
        self.assertNotIn("PRIVATE KEY", report["ca_pem"])

    def test_the_fingerprint_is_the_sha_256_of_the_public_root(self):
        from cryptography.hazmat.primitives.serialization import Encoding
        self.issue()
        digest = hashlib.sha256(self.authority_certificate().public_bytes(Encoding.DER)).hexdigest()
        self.assertEqual(issuer.network_root(self.authority)["ca_sha256"], digest)
        self.assertEqual(issuer.fingerprint(self.authority_certificate()), digest)

    def test_the_public_root_command_creates_nothing(self):
        with self.assertRaises(issuer.IssuerError) as caught:
            issuer.network_root(self.scratch / "no-ca-yet")
        self.assertIn("no certificate authority yet", str(caught.exception))
        self.assertFalse((self.scratch / "no-ca-yet").exists())


class LauncherCommandTests(ScratchTests):
    """The real launcher's operator commands. They open no book, bind nothing and write
    only the synthetic authority and network directories."""

    def environment(self):
        (self.scratch / "state").mkdir(parents=True, exist_ok=True)
        return dict(os.environ, PYTHONPATH=str(ROOT),
                    BOOKS_STATE_DIR=str(self.scratch / "state"),
                    BOOKS_PROFILE=str(self.scratch / "installation.json"),
                    BOOKS_INSTALL_RECORD=str(self.scratch / "record" / "installation.json"),
                    BOOKS_NETWORK_DIR=str(self.network),
                    BOOKS_CA_DIR=str(self.authority))

    def run_launcher(self, arguments, profile=None):
        self.write_profile(profile)
        environment = self.environment()
        for name in ("DJANGO_TEST_DB", "DJANGO_SECRET_KEY"):
            environment.pop(name, None)
        return subprocess.run([sys.executable, str(NATIVE / "server.py"), *arguments],
                              cwd=str(ROOT), env=environment, capture_output=True, text=True,
                              timeout=300)

    def test_issue_network_reports_the_public_fingerprint_and_the_coverage(self):
        self.write_listener()
        result = self.run_launcher(("issue-network",))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        lines = result.stdout.splitlines()
        report = json.loads(lines[0])
        self.assertIs(report["created"], True)
        self.assertEqual(report["covered"], ["books.internal.example", V4, V6])
        self.assertIn("Public root fingerprint: " + report["ca_sha256"], result.stdout)
        self.assertIn("Certificate covers: " + ", ".join(report["covered"]), result.stdout)
        self.assertTrue((self.authority / issuer.CA_KEY).is_file())
        self.assertTrue((self.network / installation.LEAF_CERT).is_file())
        self.assertFalse((self.scratch / "record").exists(),
                         "issuing a network certificate opens no book")
        self.assertEqual(list((self.scratch / "state").iterdir()), [])

    def test_the_console_prints_no_private_or_pairing_material(self):
        """DEC-NET-002 and M12_TICKETS.md 008: the console may name the public root, its
        fingerprint and the addresses it covers, never a key, pairing code or bootstrap
        authorization."""
        self.write_listener()
        printed = ""
        for arguments in (("issue-network",), ("network-root",)):
            result = self.run_launcher(arguments)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            printed += result.stdout + result.stderr
        for secret in ("PRIVATE KEY", PAIRING, BOOTSTRAP):
            self.assertNotIn(secret, printed)
        self.assertIn("Public root fingerprint", printed)

    def test_issue_network_then_network_root_agree_on_the_fingerprint(self):
        self.write_listener()
        issued = json.loads(self.run_launcher(("issue-network",)).stdout.splitlines()[0])
        root = self.run_launcher(("network-root",))
        self.assertEqual(root.returncode, 0, root.stdout + root.stderr)
        self.assertIn("-----BEGIN CERTIFICATE-----", root.stdout)
        self.assertIn("Public root fingerprint: " + issued["ca_sha256"], root.stdout)
        self.assertNotIn("PRIVATE KEY", root.stdout)

    def test_network_root_refuses_before_any_authority_exists_and_writes_nothing(self):
        result = self.run_launcher(("network-root",))
        self.assertEqual(result.returncode, 1)
        self.assertIn("no certificate authority yet", result.stdout + result.stderr)
        self.assertFalse(self.authority.exists())
        self.assertFalse(self.network.exists())

    def test_issue_network_refuses_without_a_prepared_listener(self):
        result = self.run_launcher(("issue-network",))
        self.assertEqual(result.returncode, 1)
        self.assertIn("network listener", result.stdout + result.stderr)
        self.assertFalse(self.authority.exists(), "issuance never invents an approved network")

    def test_issue_network_refuses_an_external_proxy_installation(self):
        self.write_listener()
        result = self.run_launcher(("issue-network",), synthetic_profile())
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("built-in HTTPS installation", result.stdout + result.stderr)
        self.assertFalse(self.authority.exists())

    def test_a_second_run_keeps_the_same_authority_after_an_address_change(self):
        """DEC-NET-003 through the real launcher: the fingerprint the owner already
        compared on every device stays valid."""
        self.write_listener()
        first = json.loads(self.run_launcher(("issue-network",)).stdout.splitlines()[0])
        self.write_listener(addresses=["192.168.1.40", V6])
        moved = json.loads(self.run_launcher(("issue-network",)).stdout.splitlines()[0])
        self.assertIs(moved["created"], False)
        self.assertEqual(moved["ca_sha256"], first["ca_sha256"])
        self.assertEqual(moved["covered"], ["books.internal.example", "192.168.1.40", V6])
        self.assertNotEqual(moved["leaf_sha256"], first["leaf_sha256"])

    def test_an_unrecognized_network_command_creates_no_authority(self):
        """A mistyped network command cannot create certificate material: the launcher
        stops with its installation guidance and then refuses the command."""
        self.write_listener()
        result = self.run_launcher(("issue-certificates",))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(self.authority.exists())
        self.assertFalse((self.network / installation.LEAF_CERT).exists())
        self.assertFalse((self.scratch / "record").exists())


class BackupExclusionTests(ScratchTests):
    """DEC-NET-010 acceptance for this slice: an ordinary Books recovery copy contains no
    TLS private key, because the authority and leaf live outside book storage."""

    def run_launcher(self, arguments, profile=None):
        self.write_profile(profile)
        environment = dict(os.environ, PYTHONPATH=str(ROOT),
                           BOOKS_STATE_DIR=str(self.scratch / "state"),
                           BOOKS_PROFILE=str(self.scratch / "installation.json"),
                           BOOKS_INSTALL_RECORD=str(self.scratch / "record" / "installation.json"),
                           BOOKS_NETWORK_DIR=str(self.network),
                           BOOKS_CA_DIR=str(self.authority))
        for name in ("DJANGO_TEST_DB", "DJANGO_SECRET_KEY"):
            environment.pop(name, None)
        return subprocess.run([sys.executable, str(NATIVE / "server.py"), *arguments],
                              cwd=str(ROOT), env=environment, capture_output=True, text=True,
                              timeout=600)

    def destination(self, name):
        """`backup` writes into a new directory whose parent the operator prepares
        (recovery.create_copy), outside book storage."""
        (self.scratch / "off-host").mkdir(mode=0o700, exist_ok=True)
        return self.scratch / "off-host" / name

    def test_a_recovery_copy_of_an_https_installation_carries_no_tls_private_key(self):
        self.write_listener()
        created = self.run_launcher(("new",))
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        issued = self.run_launcher(("issue-network",))
        self.assertEqual(issued.returncode, 0, issued.stdout + issued.stderr)
        frozen = self.run_launcher(("freeze",))
        self.assertEqual(frozen.returncode, 0, frozen.stdout + frozen.stderr)
        destination = self.destination("recovery-copy")
        copied = self.run_launcher(("backup", str(destination)))
        self.assertEqual(copied.returncode, 0, copied.stdout + copied.stderr)

        members = {path.relative_to(destination).as_posix(): path
                   for path in sorted(Path(destination).rglob("*")) if path.is_file()}
        self.assertTrue(members, "the recovery copy must carry the book")
        for name, path in members.items():
            self.assertNotIn("ca.key", name)
            self.assertNotIn("ca.pem", name)
            self.assertNotIn(installation.LEAF_KEY, name)
            self.assertNotIn(installation.LEAF_CERT, name)
            self.assertNotIn("books-ca", name)
            self.assertNotIn(b"PRIVATE KEY", path.read_bytes())
        # The authority and the leaf are real, outside book storage, and outside the copy.
        self.assertTrue((self.authority / issuer.CA_KEY).is_file())
        self.assertTrue((self.network / installation.LEAF_KEY).is_file())
        self.assertFalse(any(str(self.authority) in str(path) for path in members.values()))
        self.assertFalse(any(str(self.network) in str(path) for path in members.values()))
        self.assertTrue((self.scratch / "state").is_dir())
        for path in sorted((self.scratch / "state").rglob("*")):
            if path.is_file():
                self.assertNotIn(installation.LEAF_KEY, path.name)
                self.assertNotIn(issuer.CA_KEY, path.name)

    def test_the_application_signing_key_still_travels_in_the_copy(self):
        """DEC-NET-010 preserves the existing Books application signing key required for
        book identity: excluding TLS material must not exclude the book's own key."""
        self.write_listener()
        self.assertEqual(self.run_launcher(("new",)).returncode, 0)
        self.assertEqual(self.run_launcher(("issue-network",)).returncode, 0)
        self.assertEqual(self.run_launcher(("freeze",)).returncode, 0)
        destination = self.destination("second-copy")
        self.assertEqual(self.run_launcher(("backup", str(destination))).returncode, 0)
        names = {path.name for path in Path(destination).rglob("*") if path.is_file()}
        self.assertIn(installation.KEY_FILE, names)
        self.assertNotIn(issuer.CA_KEY, names)
