"""M12-008 built-in HTTPS launcher path: the profile mode switch, the root-prepared
listener and TLS pair, the direct gunicorn binds, the boot console report of usable
HTTPS links, and the WSGI boundary that trusts no forwarded header.

Synthetic disposable material only. Profiles, listeners, leaves and live-address
payloads are written or injected into temporary state and removed afterwards;
BOOKS_NETWORK_DIR points at one of them, so no /run path is read, written or claimed.
Nothing here starts gunicorn, binds a socket, opens a connection, runs `ip` or serves a
request: the serving check stops at the exact command line the launcher would hand
gunicorn, live address discovery is injected as a recorded payload, and the launcher
subprocess is only run to show it loads a built-in profile, initializes a synthetic book
or stops with recovery guidance. The TLS pair is a throwaway self-signed fixture, not a
Books issuer or leaf, and no built-in HTTPS installation is in service because of
anything in this file. Preparing /run/books-network, running the installation's issuer
and the installer's network choice are the next slice; the address-selection layer is
core.tests_m12_008.

Contract: DEC-NET-001 (built-in HTTPS by default, usable IPv4 and IPv6 HTTPS links at
the console with bracketed IPv6 literals, the existing single-host proxy profile stays
valid, the IPv6 switch), DEC-NET-003 (a private interface that is not approved is
reported as pending and never bound), DEC-NET-005 and DEC-NET-006 (Personal is the
default policy, Managed is offered), DEC-NET-012 (never fall back to HTTP on a TLS
failure), M12_TICKETS.md 008 (print usable HTTPS links at boot, handle delayed DHCP
without requiring reinstall, never print pairing secrets, switching proxy modes
preserves the book) and §Proposed implementation safeguards (approved private addresses
only, public-facing interfaces closed, host checks updated with the listener). M12-009
(issuer, names, certificate coverage) and M12-010 (switching and pending networks) are
other slices.
"""
import contextlib
import hashlib
import io
import json
import os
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
import maintenance  # noqa: E402
import network_selection as netsel  # noqa: E402
import server  # noqa: E402  (importing the launcher starts nothing)

from core.tests_m12_001 import legacy_profile, synthetic_profile  # noqa: E402
from django.test import RequestFactory, override_settings  # noqa: E402

INSTALLATION_ID = synthetic_profile()["installation_id"]
V4 = "192.168.1.10"
V6 = "fd00::1234"
PAIRING = synthetic_profile()["pairing"]


def builtin_profile(**changes):
    """A built-in HTTPS profile in the shape the installer will write: an explicit mode,
    no proxy, and the same pairing and installation keys a proxy profile carries."""
    profile = synthetic_profile()
    profile.update({"mode": "builtin", "proxy": ""})
    profile.update(changes)
    return profile


def live_addr(family, local, prefixlen, **extra):
    entry = {"family": family, "local": local, "prefixlen": prefixlen}
    entry.update(extra)
    return entry


def live_iface(name, operstate="UP", addresses=()):
    return {"ifname": name, "link_index": 2, "mtu": 1500, "operstate": operstate,
            "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"], "addr_info": list(addresses)}


def dual_stack_interfaces():
    """The synthetic live state the launcher's discovery is injected with by default:
    loopback plus one dual-stack private interface carrying both approved addresses."""
    return [
        live_iface("lo", "UNKNOWN", [live_addr("inet", "127.0.0.1", 8, scope="host")]),
        live_iface("eth0", "UP", [live_addr("inet", V4, 24, scope="global"),
                                  live_addr("inet6", "fe80::1234", 64, scope="link"),
                                  live_addr("inet6", V6, 64, scope="global")]),
    ]


def write_tls_pair(directory, common="Books synthetic test leaf"):
    """Write one disposable self-signed certificate and key pair into `directory`.

    This is test material for the pair check only: never a Books issuer, never a Books
    leaf, and never reused by anything that serves."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        raise unittest.SkipTest("this host has no cryptography to build a synthetic TLS pair")
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common)])
    now = datetime.now(timezone.utc)  # aware for the _utc setters, naive for the legacy ones
    end = now + timedelta(days=1)
    builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
               .public_key(key.public_key()).serial_number(x509.random_serial_number()))
    if hasattr(builder, "not_valid_before_utc"):
        builder = builder.not_valid_before_utc(now).not_valid_after_utc(end)
    else:
        builder = (builder.not_valid_before(now.replace(tzinfo=None))
                   .not_valid_after(end.replace(tzinfo=None)))
    certificate = builder.sign(key, hashes.SHA256())
    directory.mkdir(parents=True, exist_ok=True)
    (directory / installation.LEAF_CERT).write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM))
    (directory / installation.LEAF_KEY).write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption()))
    return directory


class ScratchTests(unittest.TestCase):
    """One temporary directory per test: profiles, listeners, leaves and holds live there
    and are removed with it."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-008-runtime-")
        self.addCleanup(holder.cleanup)
        self.scratch = Path(holder.name)
        self.network = self.scratch / "network"

    def write_json(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def write_listener(self, record=None, directory=None):
        directory = directory or self.network
        if record is None:
            record = {"installation_id": INSTALLATION_ID, "addresses": [V4, V6]}
        return self.write_json(Path(directory) / installation.LISTENER_FILE, record)


class ProfileModeTests(ScratchTests):
    """DEC-NET-001 keeps every existing proxy profile valid; DEC-NET-005 and DEC-NET-006
    give the built-in profile its policy and its IPv6 switch."""

    def load(self, profile):
        return installation.load_profile(
            self.write_json(self.scratch / "installation.json", profile))

    def test_builtin_mode_defaults(self):
        profile = self.load(builtin_profile())
        self.assertEqual(profile["mode"], "builtin")
        self.assertIs(profile["ipv6"], True)
        self.assertEqual(profile["policy"], "personal")
        self.assertEqual(profile["proxy"], "")
        self.assertEqual(profile["host"], synthetic_profile()["host"])

    def test_builtin_switch_and_policy_are_honored(self):
        profile = self.load(builtin_profile(ipv6=False, policy="managed"))
        self.assertIs(profile["ipv6"], False)
        self.assertEqual(profile["policy"], "managed")

    def test_builtin_settings_must_be_typed(self):
        for changes in ({"ipv6": "true"}, {"ipv6": 1}, {"ipv6": None}, {"policy": "owner"},
                        {"mode": "https"}, {"mode": "Built-in"}):
            with self.subTest(**changes):
                with self.assertRaises(installation.InstallationError):
                    self.load(builtin_profile(**changes))

    def test_builtin_profile_naming_a_proxy_is_refused(self):
        with self.assertRaises(installation.InstallationError) as caught:
            self.load(builtin_profile(proxy="10.0.0.3"))
        self.assertIn("no proxy", str(caught.exception))

    def test_builtin_hostname_is_optional_but_still_checked(self):
        self.assertEqual(self.load(builtin_profile(host=""))["host"], "")
        self.assertEqual(self.load(builtin_profile(host="books.local"))["host"], "books.local")
        for bad in ("Books Local", "books.local.", "-books", "books local"):
            with self.subTest(host=bad):
                with self.assertRaises(installation.InstallationError):
                    self.load(builtin_profile(host=bad))

    def test_legacy_proxy_profile_still_loads_unchanged(self):
        profile = self.load(legacy_profile())
        self.assertEqual(profile["mode"], "proxy")
        self.assertIs(profile["ipv6"], True)
        self.assertEqual(profile["policy"], "personal")
        self.assertEqual(profile["host"], "books.internal.example")
        self.assertEqual(profile["proxy"], "10.0.0.3")
        self.assertEqual(profile["pairing"], PAIRING)
        # The migration and recovery keys survive unchanged.
        profile = self.load(synthetic_profile())
        self.assertEqual(profile["installation_id"], INSTALLATION_ID)
        self.assertEqual(profile["bootstrap"], synthetic_profile()["bootstrap"])
        self.assertEqual(profile["release"], synthetic_profile()["release"])

    def test_legacy_host_and_proxy_validation_is_still_enforced(self):
        for changes in ({"host": ""}, {"host": "not a host!"}, {"host": "books.local."},
                        {"proxy": ""}, {"proxy": "10.0.0.256"}, {"proxy": "fd00::1"},
                        {"proxy": "books.internal.example"}, {"proxy": "0.0.0.0"},
                        {"proxy": "224.0.0.1"}, {"proxy": None}):
            with self.subTest(**changes):
                with self.assertRaises(installation.InstallationError):
                    self.load(legacy_profile(**changes))

    def test_pairing_and_bootstrap_are_still_validated(self):
        for changes in ({"pairing": "not-a-digest"}, {"installation_id": "zz"},
                        {"bootstrap": "xyz"}, {"release": "bad release!"}):
            with self.subTest(**changes):
                with self.assertRaises(installation.InstallationError):
                    self.load(builtin_profile(**changes))


class ListenerTests(ScratchTests):
    """The root-prepared /run/books-network/listener.json the launcher consumes: bound to
    this installation, strict private unbracketed literals only."""

    def read(self, record, installation_id=INSTALLATION_ID, ipv6_enabled=True):
        self.write_listener(record, self.network)
        return installation.load_listener(self.network, installation_id, ipv6_enabled)

    def test_approved_addresses_are_accepted_in_canonical_order(self):
        record, refusal = self.read({"installation_id": INSTALLATION_ID,
                                     "addresses": [V6, V4, V4, "FD00:0000:0000:0000:0000:0000:0000:1234"]})
        self.assertEqual(refusal, "")
        self.assertEqual(record, {"installation_id": INSTALLATION_ID, "addresses": [V4, V6]})

    def test_ipv4_only_and_ipv6_only_lists_are_accepted(self):
        record, _ = self.read({"installation_id": INSTALLATION_ID, "addresses": [V4]})
        self.assertEqual(record["addresses"], [V4])
        record, _ = self.read({"installation_id": INSTALLATION_ID, "addresses": ["fd00::5"]})
        self.assertEqual(record["addresses"], ["fd00::5"])

    def test_switching_ipv6_off_refuses_an_ipv6_address(self):
        record, refusal = self.read({"installation_id": INSTALLATION_ID, "addresses": [V4, V6]},
                                    ipv6_enabled=False)
        self.assertIsNone(record)
        self.assertIn("IPv6 switch is off", refusal)
        record, _ = self.read({"installation_id": INSTALLATION_ID, "addresses": [V4]},
                              ipv6_enabled=False)
        self.assertEqual(record["addresses"], [V4])

    def test_a_foreign_or_missing_installation_id_is_refused(self):
        other = hashlib.sha256(b"someone-elses-installation").hexdigest()[:32]
        record, refusal = self.read({"installation_id": other, "addresses": [V4]})
        self.assertIsNone(record)
        self.assertIn("different installation", refusal)
        for record_in in ({"addresses": [V4]}, {"installation_id": "", "addresses": [V4]},
                          {"installation_id": "short", "addresses": [V4]}):
            with self.subTest(record=record_in):
                record, refusal = self.read(record_in)
                self.assertIsNone(record)
                self.assertIn("installation id", refusal)
        record, refusal = self.read({"installation_id": INSTALLATION_ID, "addresses": [V4]},
                                    installation_id="")
        self.assertIsNone(record)
        self.assertIn("no installation id", refusal)

    def test_only_strict_private_literals_are_accepted(self):
        for bad in ("[fd00::1234]", "[::1]", "192.168.1.10/24", "3232235777", "0x7f000001",
                    "192.168.1.10 ", "", "books.local", "8.8.8.8", "172.32.0.1", "169.254.9.9",
                    "127.0.0.1", "::1", "fe80::1", "2001:db8::5", "ff02::1", "0.0.0.0",
                    "224.0.0.1", "::ffff:192.168.1.1", "fd00::1234%eth0", "fd00::1234%25eth0",
                    "192.168.1.10%eth0", 192, None, ["192.168.1.10"]):
            with self.subTest(address=bad):
                record, refusal = self.read({"installation_id": INSTALLATION_ID, "addresses": [bad]})
                self.assertIsNone(record)
                self.assertIn("strict private", refusal)

    def test_an_empty_or_malformed_listener_is_refused(self):
        for record_in in ({"installation_id": INSTALLATION_ID, "addresses": []},
                          {"installation_id": INSTALLATION_ID, "addresses": "192.168.1.10"},
                          {"installation_id": INSTALLATION_ID},
                          {"installation_id": INSTALLATION_ID, "addresses": [V4], "port": 8080},
                          {"installation_id": INSTALLATION_ID, "addresses": [V4], "leaf": "x"},
                          [{"installation_id": INSTALLATION_ID, "addresses": [V4]}]):
            with self.subTest(record=record_in):
                record, refusal = self.read(record_in)
                self.assertIsNone(record)
                self.assertTrue(refusal)

    def test_an_unreadable_listener_closes_service_rather_than_serving_anything(self):
        self.network.mkdir(parents=True)
        record, refusal = installation.load_listener(self.network, INSTALLATION_ID, True)
        self.assertIsNone(record)
        self.assertIn("stays closed", refusal)
        self.write_listener(directory=self.network)
        (self.network / installation.LISTENER_FILE).write_text("not json {", encoding="utf-8")
        record, refusal = installation.load_listener(self.network, INSTALLATION_ID, True)
        self.assertIsNone(record)
        self.assertIn("cannot be read", refusal)

    @unittest.skipUnless(os.name == "posix", "a symlinked listener is a POSIX fixture")
    def test_a_symlinked_listener_is_refused(self):
        self.network.mkdir(parents=True)
        elsewhere = self.write_json(self.scratch / "elsewhere.json",
                                    {"installation_id": INSTALLATION_ID, "addresses": [V4]})
        os.symlink(str(elsewhere), str(self.network / installation.LISTENER_FILE))
        record, refusal = installation.load_listener(self.network, INSTALLATION_ID, True)
        self.assertIsNone(record)
        self.assertIn("symlink", refusal)


class TLSTests(ScratchTests):
    """The fixed leaf.pem and leaf.key beside the listener. A missing or unusable pair
    closes service: DEC-NET-012 allows no HTTP fallback."""

    def test_a_usable_pair_is_reported(self):
        write_tls_pair(self.network)
        pair, refusal = installation.load_tls_pair(self.network)
        self.assertEqual(refusal, "")
        self.assertEqual(pair, {"cert": str(self.network / installation.LEAF_CERT),
                                "key": str(self.network / installation.LEAF_KEY)})

    def test_a_missing_half_of_the_pair_refuses_http_fallback(self):
        write_tls_pair(self.network)
        (self.network / installation.LEAF_KEY).unlink()
        pair, refusal = installation.load_tls_pair(self.network)
        self.assertIsNone(pair)
        self.assertIn(installation.LEAF_KEY, refusal)
        self.assertIn("falling back to HTTP", refusal)
        write_tls_pair(self.network)
        (self.network / installation.LEAF_CERT).write_bytes(b"not a certificate\n")
        pair, refusal = installation.load_tls_pair(self.network)
        self.assertIsNone(pair)
        self.assertIn("TLS pair", refusal)

    def test_a_mismatched_certificate_and_key_are_refused(self):
        write_tls_pair(self.scratch / "first", "first synthetic leaf")
        write_tls_pair(self.network, "second synthetic leaf")
        (self.network / installation.LEAF_CERT).write_bytes(
            (self.scratch / "first" / installation.LEAF_CERT).read_bytes())
        pair, refusal = installation.load_tls_pair(self.network)
        self.assertIsNone(pair)
        self.assertIn("TLS pair", refusal)

    @unittest.skipUnless(os.name == "posix", "group and other permission bits are POSIX")
    def test_a_leaf_readable_by_other_is_refused(self):
        write_tls_pair(self.network)
        os.chmod(self.network / installation.LEAF_KEY, 0o644)
        pair, refusal = installation.load_tls_pair(self.network)
        self.assertIsNone(pair)
        self.assertIn("readable by other", refusal)

    @unittest.skipUnless(os.name == "posix", "a symlinked leaf is a POSIX fixture")
    def test_a_symlinked_leaf_is_refused(self):
        write_tls_pair(self.network)
        key = self.network / installation.LEAF_KEY
        elsewhere = self.scratch / "elsewhere.key"
        elsewhere.write_bytes(key.read_bytes())
        key.unlink()
        os.symlink(str(elsewhere), str(key))
        pair, refusal = installation.load_tls_pair(self.network)
        self.assertIsNone(pair)
        self.assertIn("symlink", refusal)


class BuiltinBindTests(unittest.TestCase):
    """The direct listener binds: port 443 for each approved address only, and an
    explicit empty forwarded-header trust in the command line — gunicorn's default
    trusts loopback, so built-in HTTPS states that it trusts none."""

    def tls(self):
        return {"cert": "/run/books-network/leaf.pem", "key": "/run/books-network/leaf.key"}

    def argv(self):
        return server.builtin_argv([server.bind_literal(V4), server.bind_literal(V6)],
                                   self.tls(), "config.native_wsgi:application")

    def test_literals_bracket_ipv6_and_fix_the_port(self):
        self.assertEqual(server.address_literal(V4), V4)
        self.assertEqual(server.address_literal(V6), "[fd00::1234]")
        self.assertEqual(server.bind_literal(V4), "192.168.1.10:443")
        self.assertEqual(server.bind_literal(V6), "[fd00::1234]:443")

    def test_one_explicit_bind_per_approved_address(self):
        binds = [item for item in self.argv() if item.startswith("--bind=")]
        self.assertEqual(binds, ["--bind=192.168.1.10:443", "--bind=[fd00::1234]:443"])
        self.assertEqual(self.argv()[-1], "config.native_wsgi:application")
        self.assertIn("--certfile=/run/books-network/leaf.pem", self.argv())
        self.assertIn("--keyfile=/run/books-network/leaf.key", self.argv())
        self.assertIn("--no-control-socket", self.argv())

    def test_no_forwarded_header_trust_and_no_other_bind(self):
        argv = self.argv()
        self.assertIn("--forwarded-allow-ips=", argv,
                      "the built-in command line must state its empty forwarded trust "
                      "instead of leaving gunicorn's loopback default in place")
        joined = " ".join(argv).lower()
        for forbidden in ("forwarded-allow-ips=127", "forwarded-allow-ips=*",
                          "forwarded-allow-ips=0", "proxy", "8080", "0.0.0.0", "http://"):
            self.assertNotIn(forbidden, joined, argv)
        self.assertTrue(all(item.endswith(":443")
                            for item in argv if item.startswith("--bind=")))

    def test_no_approved_address_means_no_serving(self):
        with self.assertRaises(SystemExit):
            server.builtin_argv([], self.tls(), "config.native_wsgi:application")


class ServeDecisionTests(ScratchTests):
    """What the real launcher does at _serve with a built-in profile: validate first, then
    hand gunicorn the TLS binds, with no HTTP path in any branch. The writer lock is M12-002's
    own subject; it is pre-held here so the synthetic directory can still be removed. Live
    address discovery is injected per test (an `ip -j address` payload for a dual-stack guest
    by default), so the boot report is deterministic on any host."""

    def facts(self, hold=maintenance.OPEN):
        facts = installation.blocked("synthetic stand-in for a recognized book")
        facts["maintenance"] = hold
        facts["reasons"] = []
        return facts

    def serve(self, profile, network, hold=maintenance.OPEN, live=None):
        calls = []
        loaded = installation.load_profile(
            self.write_json(self.scratch / "installation.json", profile))
        out, err = io.StringIO(), io.StringIO()
        interfaces = dual_stack_interfaces() if live is None else live
        with patch.object(server, "WRITER", object()), patch.object(server, "NETWORK", network), \
                patch.object(server, "_gunicorn_builtin", lambda *args: calls.append(args)), \
                patch.object(netsel, "discover", lambda runner=None: netsel.parse_address_output(
                    json.dumps(interfaces))), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                server._serve(self.facts(hold), loaded)
            except SystemExit as exit_:
                return exit_.code, out.getvalue(), err.getvalue(), calls
        return 0, out.getvalue(), err.getvalue(), calls

    def test_a_missing_listener_closes_service(self):
        code, _, err, calls = self.serve(builtin_profile(), self.scratch / "nothing")
        self.assertEqual(code, 1)
        self.assertIn("listener", err)
        self.assertEqual(calls, [], "the launcher served without an approved listener")

    def test_a_missing_leaf_closes_service_even_while_frozen(self):
        self.write_listener()
        for hold in (maintenance.OPEN, maintenance.FROZEN):
            with self.subTest(hold=hold):
                code, _, err, calls = self.serve(builtin_profile(), self.network, hold)
                self.assertEqual(code, 1)
                self.assertIn(installation.LEAF_CERT, err)
                self.assertIn("falling back to HTTP", err)
                self.assertEqual(calls, [], "the launcher served without a usable TLS pair")
        write_tls_pair(self.network)
        (self.network / installation.LEAF_KEY).unlink()
        code, _, err, calls = self.serve(builtin_profile(), self.network, maintenance.FROZEN)
        self.assertEqual(code, 1)
        self.assertIn(installation.LEAF_KEY, err)
        self.assertIn("falling back to HTTP", err)
        self.assertEqual(calls, [])

    def test_a_frozen_book_is_served_over_the_same_tls_binds(self):
        write_tls_pair(self.network)
        self.write_listener()
        code, out, err, calls = self.serve(builtin_profile(), self.network, maintenance.FROZEN)
        self.assertEqual((code, err), (0, ""), out + err)
        self.assertEqual(len(calls), 1)
        binds, tls, application = calls[0]
        self.assertEqual(binds, ["192.168.1.10:443", "[fd00::1234]:443"])
        self.assertEqual(tls["cert"], str(self.network / installation.LEAF_CERT))
        self.assertEqual(application, "maintenance:maintenance_app")
        self.assertIn("built-in HTTPS", out)
        self.assertIn("frozen", out)

    def test_an_open_book_uses_the_direct_application_entry_point(self):
        write_tls_pair(self.network)
        self.write_listener()
        code, out, err, calls = self.serve(builtin_profile(), self.network)
        self.assertEqual((code, err), (0, ""), out + err)
        binds, tls, application = calls[0]
        self.assertEqual(binds, ["192.168.1.10:443", "[fd00::1234]:443"])
        self.assertEqual(application, "config.native_wsgi:application")
        self.assertNotIn("forwarded", json.dumps(calls).lower())

    def test_the_ipv6_switch_decides_the_bind_before_serving(self):
        write_tls_pair(self.network)
        self.write_listener()
        code, _, err, calls = self.serve(builtin_profile(ipv6=False), self.network)
        self.assertEqual(code, 1)
        self.assertIn("IPv6 switch is off", err)
        self.assertEqual(calls, [])

    def test_an_invalid_maintenance_record_still_closes_service(self):
        write_tls_pair(self.network)
        self.write_listener()
        code, _, err, calls = self.serve(builtin_profile(), self.network, "invalid")
        self.assertEqual(code, 1)
        self.assertIn("maintenance record is invalid", err)
        self.assertEqual(calls, [])

    def test_the_boot_report_prints_the_usable_links_before_serving(self):
        write_tls_pair(self.network)
        self.write_listener()
        code, out, err, calls = self.serve(builtin_profile(), self.network)
        self.assertEqual((code, err), (0, ""), out + err)
        lines = out.splitlines()
        self.assertEqual(lines[:2], ["HTTPS access: https://192.168.1.10:443/",
                                     "HTTPS access: https://[fd00::1234]:443/"])
        # M12-013 added one plain policy line between the links and the report.
        self.assertIn("TLS policy: TLS 1.3 minimum", lines[2])
        report = json.loads(lines[3])
        self.assertEqual(report["serving"], "built-in HTTPS")
        self.assertEqual(report["binds"], ["192.168.1.10:443", "[fd00::1234]:443"])
        self.assertEqual(report["links"], ["https://192.168.1.10:443/", "https://[fd00::1234]:443/"])
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["pending"], [])
        self.assertEqual(report["note"], "")

    def test_a_delayed_lease_is_reported_without_reinstall_or_a_second_path(self):
        write_tls_pair(self.network)
        self.write_listener()
        # Boot while DHCP has not landed yet: the approved addresses are not present.
        down = [live_iface("eth0", "DOWN", [])]
        code, out, err, calls = self.serve(builtin_profile(), self.network, live=down)
        self.assertEqual((code, err), (0, ""), out + err)
        report = json.loads(out.splitlines()[-1])
        self.assertEqual(report["links"], [])
        self.assertEqual(report["missing"], [V4, V6])
        self.assertIn("DHCP", report["note"])
        self.assertIn("No usable private address", out)
        self.assertEqual(len(calls), 1)  # the same approved binds, retried on the next start
        # The lease lands later: the next boot reports the usable link, no reinstall.
        code, out, err, calls = self.serve(
            builtin_profile(), self.network,
            live=[live_iface("eth0", "UP", [live_addr("inet", V4, 24, scope="global")])])
        self.assertEqual((code, err), (0, ""), out + err)
        report = json.loads(out.splitlines()[-1])
        self.assertEqual(report["links"], ["https://192.168.1.10:443/"])
        self.assertEqual(report["missing"], [V6])

    def test_an_unapproved_private_interface_is_reported_pending_and_never_bound(self):
        write_tls_pair(self.network)
        self.write_listener()
        live = dual_stack_interfaces() + [
            live_iface("wlan1", "UP", [live_addr("inet", "10.0.0.5", 24, scope="global")])]
        code, out, err, calls = self.serve(builtin_profile(), self.network, live=live)
        self.assertEqual((code, err), (0, ""), out + err)
        report = json.loads(out.splitlines()[-1])
        self.assertEqual(report["links"], ["https://192.168.1.10:443/", "https://[fd00::1234]:443/"])
        self.assertEqual(report["pending"], [{"interface": "wlan1", "subnet": "10.0.0.0/24"}])
        binds, _tls, _application = calls[0]
        self.assertEqual(binds, ["192.168.1.10:443", "[fd00::1234]:443"],
                         "a pending interface is never bound")

    def test_the_serving_report_never_prints_pairing_or_bootstrap_values(self):
        profile = builtin_profile()
        write_tls_pair(self.network)
        self.write_listener()
        code, out, err, _calls = self.serve(profile, self.network)
        self.assertEqual(code, 0, out + err)
        blob = (out + err).lower()
        for secret in (profile["pairing"], profile["bootstrap"], "secret", "token", "passphrase"):
            self.assertNotIn(secret, blob)


class BootNetworkReportTests(ScratchTests):
    """The launcher's boot report primitives, checked directly against injected live
    payloads. Discovery is injected, so nothing here runs `ip` or reads a host
    interface; the report writes no state and binds nothing."""

    def report(self, interfaces=None, *, approved=(V4, V6), ipv6=True, runner=None):
        listener = {"installation_id": INSTALLATION_ID, "addresses": list(approved)}
        if runner is None:
            payload = json.dumps(interfaces if interfaces is not None
                                 else dual_stack_interfaces())
            runner = lambda: subprocess.CompletedProcess(  # noqa: E731 - injected discovery
                netsel.IP_COMMAND, 0, payload, "")
        profile = installation.load_profile(self.write_json(
            self.scratch / "installation.json", builtin_profile(ipv6=ipv6)))
        return server._network_report(profile, listener, runner=runner)

    def test_dual_stack_approved_addresses_report_ipv4_first(self):
        report = self.report()
        self.assertEqual(report["links"], ["https://192.168.1.10:443/", "https://[fd00::1234]:443/"])
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["pending"], [])
        self.assertEqual(report["note"], "")

    def test_ipv4_only_and_ipv6_only_guests(self):
        report = self.report([live_iface("eth0", "UP", [live_addr("inet", V4, 24)])])
        self.assertEqual(report["links"], ["https://192.168.1.10:443/"])
        self.assertEqual(report["missing"], [V6])
        report = self.report([live_iface("eth0", "UP", [live_addr("inet6", V6, 64)])],
                             approved=(V6,))
        self.assertEqual(report["links"], ["https://[fd00::1234]:443/"])
        self.assertEqual(report["missing"], [])

    def test_a_delayed_lease_names_the_missing_addresses_with_guidance(self):
        report = self.report([live_iface("eth0", "DOWN", [])])
        self.assertEqual(report["links"], [])
        self.assertEqual(report["missing"], [V4, V6])
        self.assertIn("DHCP", report["note"])
        # The lease lands later on the same approved listener: usable, no reinstall.
        report = self.report([live_iface("eth0", "UP", [live_addr("inet", V4, 24)])])
        self.assertEqual(report["links"], ["https://192.168.1.10:443/"])

    def test_loopback_and_link_local_never_become_links(self):
        report = self.report([
            live_iface("lo", "UNKNOWN", [live_addr("inet", "127.0.0.1", 8, scope="host")]),
            live_iface("eth0", "UP", [live_addr("inet6", "fe80::9", 64, scope="link"),
                                      live_addr("inet", V4, 24)]),
        ], approved=(V4,))
        self.assertEqual(report["links"], ["https://192.168.1.10:443/"])

    def test_an_unapproved_private_interface_is_pending_not_usable(self):
        live = [live_iface("wlan1", "UP", [live_addr("inet", "10.0.0.5", 24)])]
        report = self.report(live, approved=(V4,))
        self.assertEqual(report["links"], [])
        self.assertEqual(report["pending"], [{"interface": "wlan1", "subnet": "10.0.0.0/24"}])
        blob = json.dumps(report)
        self.assertNotIn("10.0.0.5", blob, "a pending route is named by pair, not advertised")

    def test_the_ipv6_switch_excludes_ipv6_from_the_report(self):
        report = self.report(ipv6=False)
        self.assertEqual(report["links"], ["https://192.168.1.10:443/"])
        self.assertEqual(report["missing"], [V6])

    def test_discovery_failure_says_so_rather_than_inventing_a_report(self):
        def missing():
            raise FileNotFoundError("ip")
        report = self.report(runner=missing)
        self.assertEqual(report["links"], ["https://192.168.1.10:443/", "https://[fd00::1234]:443/"])
        self.assertEqual(report["missing"], [])
        self.assertEqual(report["pending"], [])
        self.assertIn("discovery is unavailable", report["note"])

    def test_the_report_carries_no_secret_shaped_value(self):
        blob = json.dumps(self.report()).lower()
        for word in ("key", "secret", "token", "passphrase", "fingerprint", "pairing",
                     "bootstrap"):
            self.assertNotIn(word, blob)


class ProxyPathTests(ScratchTests):
    """The retained reverse-proxy path is unchanged: port 8080, the trusted proxy's
    forwarded header, and the same maintenance page while frozen."""

    def serve(self, profile, hold=maintenance.OPEN):
        calls = []
        loaded = installation.load_profile(
            self.write_json(self.scratch / "installation.json", profile))
        facts = installation.blocked("synthetic stand-in")
        facts["maintenance"] = hold
        facts["reasons"] = []
        out, err = io.StringIO(), io.StringIO()
        with patch.object(server, "WRITER", object()), \
                patch.object(server, "_gunicorn", lambda *args: calls.append(args)), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                server._serve(facts, loaded)
            except SystemExit as exit_:
                return exit_.code, out.getvalue(), calls
        return 0, out.getvalue(), calls

    def test_a_remote_proxy_still_binds_all_interfaces_on_8080(self):
        code, _, calls = self.serve(legacy_profile())
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("0.0.0.0", "config.native_wsgi:application", "10.0.0.3")])

    def test_a_loopback_proxy_still_binds_loopback_only(self):
        code, _, calls = self.serve(legacy_profile(proxy="127.0.0.1"))
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("127.0.0.1", "config.native_wsgi:application", "127.0.0.1")])

    def test_a_frozen_proxy_book_still_serves_only_the_maintenance_page(self):
        code, out, calls = self.serve(legacy_profile(), maintenance.FROZEN)
        self.assertEqual(code, 0)
        self.assertEqual(calls, [("0.0.0.0", "maintenance:maintenance_app")])
        self.assertIn("maintenance page only", out)


class ConfigureTests(ScratchTests):
    """The environment the launcher hands Django in each mode."""

    def configured(self, profile, hosts=None):
        profile = installation.load_profile(
            self.write_json(self.scratch / "installation.json", profile))
        ambient = {name: "ambient" for name in
                   ("DJANGO_ALLOWED_HOSTS", "BOOKS_PROXY_IP", "BOOKS_SERVE_MODE",
                    "DJANGO_SECRET_KEY", "DJANGO_SETTINGS_MODULE")}
        seen = {}
        with patch.dict(os.environ, ambient), patch.object(os, "umask", lambda mask: None):
            server.configure(profile, "synthetic-key", hosts)
            for name in ("DJANGO_SETTINGS_MODULE", "DJANGO_ALLOWED_HOSTS", "BOOKS_PROXY_IP",
                         "BOOKS_SERVE_MODE", "DJANGO_DEBUG"):
                seen[name] = os.environ.get(name)
        return seen

    def test_builtin_mode_names_its_mode_and_its_approved_hosts(self):
        profile = installation.load_profile(
            self.write_json(self.scratch / "installation.json", builtin_profile()))
        listener = {"installation_id": INSTALLATION_ID, "addresses": [V4, V6]}
        seen = self.configured(builtin_profile(), hosts=server._hosts(profile, listener))
        self.assertEqual(seen["DJANGO_SETTINGS_MODULE"], "config.native_settings")
        self.assertEqual(seen["DJANGO_ALLOWED_HOSTS"], f"books.internal.example,{V4},[fd00::1234]")
        self.assertEqual(seen["BOOKS_SERVE_MODE"], "builtin")
        self.assertIsNone(seen["BOOKS_PROXY_IP"],
                         "a built-in installation must not name a trusted proxy, even one "
                         "left in the ambient environment")
        self.assertEqual(seen["DJANGO_DEBUG"], "0")

    def test_proxy_mode_names_the_trusted_proxy_and_its_mode(self):
        seen = self.configured(legacy_profile())
        self.assertEqual(seen["BOOKS_PROXY_IP"], "10.0.0.3")
        self.assertEqual(seen["DJANGO_ALLOWED_HOSTS"], "books.internal.example")
        self.assertEqual(seen["BOOKS_SERVE_MODE"], "proxy",
                         "the mode always comes from the validated profile, so a proxy "
                         "installation cannot inherit a built-in claim from the environment")

    def test_hosts_bracket_ipv6_for_django_and_keep_the_hostname_first(self):
        profile = installation.load_profile(
            self.write_json(self.scratch / "installation.json", builtin_profile(host="")))
        listener = {"installation_id": INSTALLATION_ID, "addresses": [V4, V6]}
        self.assertEqual(server._hosts(profile, listener), [V4, "[fd00::1234]"])
        profile["host"] = "books.local"
        self.assertEqual(server._hosts(profile, listener), ["books.local", V4, "[fd00::1234]"])


class BuiltinCommandHostsTests(ScratchTests):
    """`scan_reminders`, `changepassword` and `check` run Django without serving, so
    they must still carry a valid host list in built-in mode: the approved listener
    addresses when prepared, the profile hostname as fallback, and a refusal naming
    the listener when a host-name-less built-in installation has neither."""

    def load(self, profile):
        return installation.load_profile(
            self.write_json(self.scratch / "installation.json", profile))

    def hosts(self, profile):
        with patch.object(server, "NETWORK", self.network):
            return server._builtin_hosts(self.load(profile))

    def test_a_proxy_installation_keeps_its_profile_host(self):
        self.assertIsNone(self.hosts(legacy_profile()))
        self.assertIsNone(self.hosts(synthetic_profile()))

    def test_a_prepared_listener_gives_the_approved_addresses(self):
        self.write_listener()
        self.assertEqual(self.hosts(builtin_profile(host="")), [V4, "[fd00::1234]"])
        self.assertEqual(self.hosts(builtin_profile()),
                         ["books.internal.example", V4, "[fd00::1234]"])

    def test_the_hostname_carries_commands_when_no_listener_is_prepared(self):
        self.assertEqual(self.hosts(builtin_profile()), ["books.internal.example"])
        self.assertEqual(self.hosts(builtin_profile(ipv6=False)), ["books.internal.example"])

    def test_a_host_name_less_installation_without_a_listener_refuses(self):
        with self.assertRaises(installation.InstallationError) as caught:
            self.hosts(builtin_profile(host=""))
        self.assertIn("network listener", caught.exception.args[0])


class WSGIBoundaryTests(ScratchTests):
    """Built-in HTTPS admits on the maintenance gate alone and reads nothing the client
    claims about a proxy; the proxy boundary keeps rejecting untrusted requests."""

    def environ(self, remote="10.0.0.4", scheme="https", scheme_wsgi="https", host=V4):
        return {"REQUEST_METHOD": "GET", "PATH_INFO": "/", "QUERY_STRING": "",
                "SERVER_NAME": host, "SERVER_PORT": "443", "SERVER_PROTOCOL": "HTTP/1.1",
                "HTTP_HOST": host, "REMOTE_ADDR": remote, "HTTP_X_FORWARDED_PROTO": scheme,
                "wsgi.input": io.BytesIO(b""), "wsgi.errors": io.StringIO(),
                "wsgi.url_scheme": scheme_wsgi}

    def answer(self, environ, environment):
        from config import native_wsgi
        statuses = []

        def start_response(status, headers, exc_info=None):
            statuses.append(status)

        with patch.dict(os.environ, environment):
            body = native_wsgi.application(environ, start_response)
        if hasattr(body, "close"):
            body.close()
        return statuses, b"".join(body)

    def state(self):
        directory = self.scratch / "state"
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def test_builtin_mode_never_403s_on_client_headers_but_the_hold_still_wins(self):
        state = self.state()
        ok, result = maintenance.freeze(reason="synthetic freeze", source=state)
        self.assertTrue(ok, result)
        for remote, scheme in (("10.0.0.4", "https"), (V4, "http"), ("8.8.8.8", "https")):
            with self.subTest(remote=remote, scheme=scheme):
                statuses, body = self.answer(self.environ(remote, scheme),
                                             {"BOOKS_SERVE_MODE": "builtin",
                                              "BOOKS_STATE_DIR": str(state)})
                self.assertEqual(statuses, ["503 Service Unavailable"], body)
                self.assertIn(b"maintenance", body)

    def test_builtin_mode_admits_through_the_maintenance_gate(self):
        from config import native_wsgi
        admitted = []
        with patch.dict(os.environ, {"BOOKS_SERVE_MODE": "builtin",
                                     "BOOKS_STATE_DIR": str(self.state())}), \
                patch.object(native_wsgi.maintenance, "guarded",
                             lambda environ, start_response, books: admitted.append(environ)):
            native_wsgi.application(self.environ(), lambda *args: None)
        self.assertEqual(len(admitted), 1)
        self.assertEqual(admitted[0]["REMOTE_ADDR"], "10.0.0.4",
                         "built-in HTTPS must not gate on a client address")

    def test_proxy_mode_still_rejects_an_untrusted_proxy(self):
        for remote, scheme in (("10.0.0.4", "https"), ("10.0.0.3", "http")):
            with self.subTest(remote=remote, scheme=scheme):
                statuses, body = self.answer(self.environ(remote, scheme),
                                             {"BOOKS_PROXY_IP": "10.0.0.3",
                                              "BOOKS_STATE_DIR": str(self.state())})
                self.assertEqual(statuses, ["403 Forbidden"], body)

    def test_native_settings_refuses_to_trust_a_forwarded_header_in_builtin_mode(self):
        """With no trusted proxy header, every Secure cookie and every redirect follows the
        real TLS scheme, so a spoofed X-Forwarded-Proto cannot secure anything."""
        base = dict(os.environ, PYTHONPATH=str(ROOT), DJANGO_DEBUG="0",
                    DJANGO_SECRET_KEY="synthetic-native-settings-check-key",
                    BOOKS_PAIRING_HASH=PAIRING)
        base.pop("DJANGO_TEST_DB", None)
        script = ("import config.native_settings as s; "
                  "print(repr(s.SECURE_PROXY_SSL_HEADER), s.SESSION_COOKIE_NAME)")
        for mode, expected in (("builtin", "None"), ("proxy", "('HTTP_X_FORWARDED_PROTO', 'https')")):
            with self.subTest(mode=mode):
                result = subprocess.run([sys.executable, "-c", script], cwd=str(ROOT),
                                        env=dict(base, BOOKS_SERVE_MODE=mode),
                                        capture_output=True, text=True, timeout=120)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout)
                self.assertIn("__Host-books", result.stdout)

    def test_a_claimed_forwarded_header_does_not_make_a_request_secure(self):
        with override_settings(SECURE_PROXY_SSL_HEADER=None):
            self.assertFalse(RequestFactory().get("/", HTTP_X_FORWARDED_PROTO="https").is_secure())
        with override_settings(SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https")):
            self.assertTrue(RequestFactory().get("/", HTTP_X_FORWARDED_PROTO="https").is_secure())

    def test_django_checks_an_ipv6_host_literal_against_the_approved_address(self):
        from django.core.exceptions import DisallowedHost
        factory = RequestFactory()
        with override_settings(ALLOWED_HOSTS=[V4, "[fd00::1234]", "books.local"]):
            for host in (f"[{V6}]:443", f"[{V6}]", V4, "192.168.1.10:443", "books.local"):
                with self.subTest(host=host):
                    self.assertEqual(factory.get("/", HTTP_HOST=host).get_host(), host)
            for host in ("10.9.9.9", "fd00::9999", "[fd00::9999]", "192.168.9.9"):
                with self.subTest(host=host):
                    with self.assertRaises(DisallowedHost):
                        factory.get("/", HTTP_HOST=host).get_host()


class LauncherProfileTests(ScratchTests):
    """The real launcher reads a built-in profile, and a broken one stops before any book
    work. No listener, leaf, service or book is touched."""

    def run_launcher(self, profile, arguments=("preflight",), network=None):
        (self.scratch / "state").mkdir(parents=True, exist_ok=True)
        profile_path = self.write_json(self.scratch / "installation.json", profile)
        environment = dict(os.environ, PYTHONPATH=str(ROOT),
                           BOOKS_STATE_DIR=str(self.scratch / "state"),
                           BOOKS_PROFILE=str(profile_path),
                           BOOKS_INSTALL_RECORD=str(self.scratch / "record" / "installation.json"),
                           BOOKS_NETWORK_DIR=str(network or self.network))
        for name in ("DJANGO_TEST_DB", "DJANGO_SECRET_KEY"):
            environment.pop(name, None)
        return subprocess.run([sys.executable, str(NATIVE / "server.py"), *arguments],
                              cwd=str(ROOT), env=environment, capture_output=True, text=True,
                              timeout=180)

    def test_preflight_accepts_a_builtin_profile_and_reports_the_blank_installation(self):
        result = self.run_launcher(builtin_profile())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["storage"], "blank")
        self.assertTrue(report["may_initialize"])
        self.assertFalse(self.network.exists(),
                         "the launcher must only consume the root-prepared listener and leaf")

    def test_a_builtin_profile_with_an_untyped_switch_stops_before_book_work(self):
        result = self.run_launcher(builtin_profile(ipv6="true"))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("installation profile", result.stdout + result.stderr)
        self.assertEqual(list((self.scratch / "state").iterdir()), [])
        self.assertFalse((self.scratch / "record").exists())
        self.assertFalse(self.network.exists())


class ModeSwitchTests(ScratchTests):
    """M12_TICKETS.md 008: "Confirm that switching proxy modes preserves the book."
    One synthetic book is initialized through the real launcher under a proxy profile;
    the profile is then re-written with only the serving mode changed. The book's own
    bytes, the installation record outside storage and the recognition through the real
    launcher are checked unchanged. No listener or leaf is prepared, so the built-in
    path must close with its recovery guidance while the book itself stays intact."""

    def run_launcher(self, arguments, profile):
        self.write_json(self.scratch / "installation.json", profile)
        environment = dict(os.environ, PYTHONPATH=str(ROOT),
                           BOOKS_STATE_DIR=str(self.scratch / "state"),
                           BOOKS_PROFILE=str(self.scratch / "installation.json"),
                           BOOKS_INSTALL_RECORD=str(self.scratch / "record" / "installation.json"),
                           BOOKS_NETWORK_DIR=str(self.network))
        for name in ("DJANGO_TEST_DB", "DJANGO_SECRET_KEY"):
            environment.pop(name, None)
        return subprocess.run([sys.executable, str(NATIVE / "server.py"), *arguments],
                              cwd=str(ROOT), env=environment, capture_output=True, text=True,
                              timeout=600)

    def book_snapshot(self):
        """Content hashes of the book's own files. The transient SQLite -wal/-shm
        sidecars a read-only open can leave (installation.COMPANION_FILES) and the
        maintenance lock and hold files (installation.MAINTENANCE_FILES) are known
        companions, never book records; they are excluded exactly as M12-001's
        book_files() excludes them."""
        return {str(path.relative_to(self.scratch / "state")): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in sorted((self.scratch / "state").rglob("*"))
                if path.is_file() and not path.is_symlink()
                and path.name not in installation.COMPANION_FILES | installation.MAINTENANCE_FILES}

    def test_a_book_initialized_under_proxy_mode_survives_the_switch(self):
        created = self.run_launcher(("new",), synthetic_profile())
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        record = json.loads((self.scratch / "record" / "installation.json").read_text(encoding="utf-8"))
        before = self.book_snapshot()
        self.assertTrue((self.scratch / "state" / "db.sqlite3").is_file())

        switched = self.run_launcher(("preflight",), builtin_profile())
        self.assertEqual(switched.returncode, 0, switched.stdout + switched.stderr)
        report = json.loads(switched.stdout)
        self.assertEqual(report["storage"], "book")
        self.assertEqual(report["ledger"], "match")
        self.assertEqual(report["identity"], record["book_identity"])
        self.assertTrue(report["may_start"])
        self.assertEqual(report["reasons"], [])
        self.assertEqual(self.book_snapshot(), before, "switching serving mode must not touch the book")

        reverse = self.run_launcher(("preflight",), synthetic_profile())
        self.assertEqual(reverse.returncode, 0, reverse.stdout + reverse.stderr)
        self.assertEqual(json.loads(reverse.stdout)["storage"], "book")
        self.assertEqual(self.book_snapshot(), before)

    def test_the_builtin_path_without_a_prepared_listener_closes_without_touching_the_book(self):
        created = self.run_launcher(("new",), synthetic_profile())
        self.assertEqual(created.returncode, 0, created.stdout + created.stderr)
        before = self.book_snapshot()

        started = self.run_launcher(("start",), builtin_profile())
        self.assertEqual(started.returncode, 1)
        self.assertIn("network listener", started.stdout + started.stderr)
        self.assertFalse(self.network.exists(), "the launcher only consumes what root prepared")
        self.assertEqual(self.book_snapshot(), before)
        self.assertFalse((self.scratch / "state" / maintenance.STATE_FILE).exists(),
                         "a closed built-in start records no maintenance hold on the book")

        after = self.run_launcher(("preflight",), builtin_profile())
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)
        self.assertEqual(json.loads(after.stdout)["storage"], "book")


if __name__ == "__main__":
    unittest.main()
