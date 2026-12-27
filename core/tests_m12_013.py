"""M12-013 post-quantum readiness and the built-in listener's TLS policy.

Synthetic disposable material only. Every certificate, key, profile and listener in this
file is written into a temporary directory and removed with it. The TLS handshakes are
completed entirely in memory (`ssl.MemoryBIO`), so nothing here binds a socket, opens a
connection, starts gunicorn, runs `ip`, enrolls a device on a real host or serves a
request; the launcher subprocess is run only to show its `tls-readiness` command reports
or creates nothing. No post-quantum key agreement is claimed to be in service anywhere:
both test hosts here (Windows and Ubuntu 24.04) run OpenSSL 3.0.13, which knows no
post-quantum TLS group, so the hybrid case is checked by what the policy *refuses to
assert* rather than by a negotiated connection.

The gunicorn mechanism the policy rides on is checked against the vendored gunicorn inside
the published payload, as source text rather than by running it: that a configuration module
contributes only the attributes named after gunicorn's own settings, that it is applied
before any command-line setting, that the `ssl_context` hook takes exactly the two arguments
gunicorn validates, that no command-line flag can replace that hook, and that gunicorn wraps
the accepted socket with whatever the hook returns. A checkout carrying no published payload
skips those checks.

Contract: DEC-NET-014 (the owner's decision of 2026-12-19: a TLS 1.3 minimum on the
built-in listener, hybrid post-quantum key agreement where the host offers it, classical
certificates until the owner's browsers verify a post-quantum certificate, and both
supported release candidates kept with the OpenSSL gap recorded), DEC-NET-001 (built-in
HTTPS, and an external proxy installation keeps its own TLS policy), DEC-NET-012 (never
fall back to HTTP on a TLS failure), and M12_TICKETS.md §Proposed implementation
safeguards. The guidance reviewed — NSA CNSA 2.0 (which targets national-security systems)
and NIST FIPS 203/204/205 with NIST IR 8547 (which recommends hybrid key agreement) — is
reviewed context, not a compliance mandate: Books makes no CNSA 2.0 compliance or product
certification claim, and the group choice is a Books interoperability decision.

Other slices, deliberately not tested here: the guided trust wizard, encrypted CA export
and deliberate CA replacement (DEC-NET-010), hostname and mDNS selection (DEC-NET-013),
approval persistence and expiry (DEC-NET-008/009, M12-010), and any claim from a booted
IPv4-only, IPv6-only or dual-stack guest.
"""
import contextlib
import inspect
import io
import json
import os
import ssl
import subprocess
import sys
import tarfile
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
import maintenance  # noqa: E402
import network_selection as netsel  # noqa: E402
import server  # noqa: E402  (importing the launcher starts nothing)
import tls_policy  # noqa: E402

from core.tests_m12_001 import synthetic_profile  # noqa: E402

POSIX = os.name == "posix"
V4 = "192.168.1.10"
V6 = "fd00::1234"
PAIRING = synthetic_profile()["pairing"]
BOOTSTRAP = synthetic_profile()["bootstrap"]


def builtin_profile(**changes):
    """The built-in HTTPS profile in the shape the installer writes."""
    profile = synthetic_profile()
    profile.update({"mode": "builtin", "proxy": "", "host": "books.internal.example"})
    profile.update(changes)
    return profile


def write_synthetic_pair(directory):
    """One throwaway certificate and key pair, for a TLS handshake in memory only.

    Never a Books authority, never a Books leaf, and never used by anything that serves.
    The modes are set explicitly so the pair also satisfies `installation.load_tls_pair`
    on a POSIX filesystem."""
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
    except ImportError:
        raise unittest.SkipTest("this host has no cryptography to build a synthetic TLS pair")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Books synthetic TLS policy probe")])
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(name).issuer_name(name)
               .public_key(key.public_key()).serial_number(x509.random_serial_number())
               .add_extension(x509.ExtendedKeyUsage([x509.OID_SERVER_AUTH]), critical=False)
               .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True))
    if hasattr(builder, "not_valid_before_utc"):
        builder = (builder.not_valid_before_utc(now - timedelta(minutes=5))
                   .not_valid_after_utc(now + timedelta(days=1)))
    else:
        builder = (builder.not_valid_before(now.replace(tzinfo=None))
                   .not_valid_after(now.replace(tzinfo=None) + timedelta(days=1)))
    certificate = builder.sign(key, hashes.SHA256())
    directory.mkdir(parents=True, exist_ok=True)
    (directory / installation.LEAF_CERT).write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM))
    (directory / installation.LEAF_KEY).write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    if POSIX:
        os.chmod(directory / installation.LEAF_CERT, 0o640)
        os.chmod(directory / installation.LEAF_KEY, 0o600)
    return directory


def gunicorn_factory(directory):
    """The context factory gunicorn hands the `ssl_context` hook (its own
    `gunicorn/sock.py` builds it the same way from the configured pair)."""
    def default_ssl_context_factory():
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(str(directory / installation.LEAF_CERT),
                                str(directory / installation.LEAF_KEY))
        return context
    return default_ssl_context_factory


def negotiate(client_context, served_context, server_name=None):
    """Complete one TLS handshake entirely in memory: two MemoryBIO pipes and no socket,
    no port and no listening. Returns the negotiated protocol version, or raises the
    `ssl.SSLError` one side refused with."""
    client_in, client_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    server_in, server_out = ssl.MemoryBIO(), ssl.MemoryBIO()
    client = client_context.wrap_bio(client_in, client_out, server_side=False,
                                     server_hostname=server_name)
    served = served_context.wrap_bio(server_in, server_out, server_side=True)
    client_done = served_done = False
    for _ in range(40):
        if not client_done:
            try:
                client.do_handshake()
                client_done = True
            except ssl.SSLError as problem:
                if problem.args[0] not in (ssl.SSL_ERROR_WANT_READ, ssl.SSL_ERROR_WANT_WRITE):
                    raise
        if not served_done:
            try:
                served.do_handshake()
                served_done = True
            except ssl.SSLError as problem:
                if problem.args[0] not in (ssl.SSL_ERROR_WANT_READ, ssl.SSL_ERROR_WANT_WRITE):
                    raise
        client_in.write(server_out.read())
        server_in.write(client_out.read())
        if client_done and served_done:
            return client.version()
    raise AssertionError("the synthetic TLS handshake did not complete")


def client_context(**changes):
    """A synthetic client: it does not verify the throwaway certificate, because these
    tests are about protocol floor and key-agreement groups, not certificate trust."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    for name, value in changes.items():
        setattr(context, name, value)
    return context


class ScratchTests(unittest.TestCase):
    """One temporary directory per test."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-013-")
        self.addCleanup(holder.cleanup)
        self.scratch = Path(holder.name)
        self.network = self.scratch / "network"
        self.authority = self.scratch / "ca"

    def write_json(self, path, value):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value), encoding="utf-8")
        return path

    def write_profile(self, profile=None, name="installation.json"):
        return self.write_json(self.scratch / name, profile or builtin_profile())

    def write_listener(self, addresses=(V4, V6), directory=None):
        directory = directory or self.network
        return self.write_json(Path(directory) / installation.LISTENER_FILE,
                               {"installation_id": synthetic_profile()["installation_id"],
                                "addresses": list(addresses)})

    def served_context(self):
        """The context gunicorn would serve with: built the way gunicorn builds it, then
        passed through the Books hook."""
        return tls_policy.ssl_context(object(), gunicorn_factory(write_synthetic_pair(self.network)))


class ProtocolFloorTests(ScratchTests):
    """DEC-NET-014 and CNSA 2.0: the built-in listener speaks TLS 1.3 or nothing. The
    handshakes are in memory, so this is the protocol invariant, not a UI path."""

    def test_the_policy_raises_the_floor_to_tls_1_3(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        report = tls_policy.apply(context)
        self.assertEqual(context.minimum_version, tls_policy.MINIMUM_VERSION)
        self.assertEqual(report["minimum_version"], "TLS 1.3")

    def test_the_floor_holds_on_the_context_gunicorn_actually_builds(self):
        self.assertEqual(self.served_context().minimum_version, tls_policy.MINIMUM_VERSION)

    def test_a_tls_1_2_only_device_is_refused(self):
        served = self.served_context()
        with self.assertRaises(ssl.SSLError) as caught:
            negotiate(client_context(maximum_version=ssl.TLSVersion.TLSv1_2), served)
        self.assertIn("unsupported protocol", str(caught.exception).lower())

    def test_a_tls_1_3_device_connects(self):
        self.assertEqual(negotiate(client_context(), self.served_context()), "TLSv1.3")

    def test_the_floor_is_raised_even_when_a_caller_came_in_lower(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        tls_policy.apply(context)
        self.assertEqual(context.minimum_version, tls_policy.MINIMUM_VERSION)

    def test_the_policy_never_lowers_another_contexts_floor(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_3
        tls_policy.apply(context)
        self.assertGreaterEqual(context.minimum_version, tls_policy.MINIMUM_VERSION)

    def test_a_classical_only_device_still_connects_after_the_policy(self):
        """The point of keeping the host's classical groups: an older phone or tablet that
        offers only X25519 is not locked out by a post-quantum preference."""
        client = client_context()
        client.set_ecdh_curve(tls_policy.CLASSICAL_GROUP)
        self.assertEqual(negotiate(client, self.served_context()), "TLSv1.3")


class HostMeasurementTests(unittest.TestCase):
    """What the policy may say about the host it is running on, and what it may not.
    An interpreter without a trustworthy group preference API reports the hybrid group
    as unverified (null) or names the documented gap; it never guesses from
    `set_ecdh_curve`, which is not a group discovery API."""

    def test_the_host_is_measured_rather_than_assumed(self):
        report = tls_policy.policy()
        self.assertEqual(report["hybrid_group_available"], tls_policy.hybrid_available())
        self.assertEqual(report["host_tls_stack"], ssl.OPENSSL_VERSION)
        self.assertIs(report["hybrid_group_pinned"],
                      bool(tls_policy.group_preference_api())
                      and report["hybrid_group_available"] is True)

    def test_a_host_without_a_group_preference_api_is_never_given_a_narrowed_group_list(self):
        """`set_ecdh_curve` takes one group name and replaces the whole list, and its
        failure says nothing trustworthy about what the stack offers. Books uses it
        nowhere, so an interpreter without `set_groups` pins nothing."""
        if tls_policy.group_preference_api():
            self.assertEqual(tls_policy.group_preference_api(), "set_groups")
            return
        report = tls_policy.policy()
        self.assertEqual(report["group_api"], "none")
        self.assertIs(report["hybrid_group_pinned"], False)
        self.assertIn("classical", report["post_quantum_key_agreement"])

    def test_an_openssl_3_5_host_without_a_preference_api_is_reported_unverified(self):
        """The measured Ubuntu 26.04 guest (Python 3.14, OpenSSL 3.5.5) negotiates the
        hybrid group by default, yet offers no group preference API. The honest report
        is null with the host defaults, not a probe's false negative and not a
        version-only positive claim."""
        with patch.object(tls_policy, "group_preference_api", lambda: ""), \
                patch.object(ssl, "OPENSSL_VERSION_INFO", (3, 5, 5, 0)):
            self.assertIsNone(tls_policy.hybrid_available())
            report = tls_policy.policy()
        self.assertIsNone(report["hybrid_group_available"])
        self.assertIs(report["hybrid_group_pinned"], False)
        self.assertIn("unverified", report["post_quantum_key_agreement"])
        self.assertIn("leaves it untouched", report["post_quantum_key_agreement"])

    def test_a_legacy_openssl_without_a_preference_api_reports_the_documented_gap(self):
        """The one claim a version may carry is the documented negative: OpenSSL before
        3.5 ships no standard built-in post-quantum TLS group (Ubuntu 24.04's 3.0.13)."""
        with patch.object(tls_policy, "group_preference_api", lambda: ""), \
                patch.object(ssl, "OPENSSL_VERSION_INFO", (3, 0, 13, 0)):
            self.assertIs(tls_policy.hybrid_available(), False)
            report = tls_policy.policy()
        self.assertIs(report["hybrid_group_available"], False)
        self.assertIn("unavailable on this host's TLS stack",
                      report["post_quantum_key_agreement"])
        self.assertIn("OpenSSL 3.5", report["post_quantum_key_agreement"])

    def test_the_module_never_probes_or_pins_groups_with_set_ecdh_curve(self):
        for function in (tls_policy.hybrid_available, tls_policy.policy, tls_policy.apply):
            self.assertNotIn(".set_ecdh_curve(", inspect.getsource(function),
                             "set_ecdh_curve is not a group discovery API")

    def test_the_policy_states_the_gap_instead_of_inventing_a_capability(self):
        report = tls_policy.policy()
        available = report["hybrid_group_available"]
        if available is None:
            self.assertIn("unverified", report["post_quantum_key_agreement"])
            self.assertIn("classical-only", report["post_quantum_key_agreement"])
        elif available is False:
            self.assertIn("unavailable on this host's TLS stack",
                          report["post_quantum_key_agreement"])
            self.assertIn("OpenSSL 3.5", report["post_quantum_key_agreement"])
        else:
            self.assertIn("X25519+ML-KEM-768", report["post_quantum_key_agreement"])
        self.assertIn("no connection, negotiated group or device trust is claimed",
                      report["not_claimed"])

    def test_a_host_that_refuses_the_group_preference_still_gets_the_floor(self):
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        with patch.object(tls_policy, "group_preference_api", lambda: "set_groups"), \
                patch.object(tls_policy, "hybrid_available", lambda: True):
            def refuse(groups):
                raise ssl.SSLError("synthetic refusal of the hybrid group list")
            context.set_groups = refuse
            report = tls_policy.apply(context)
        self.assertEqual(context.minimum_version, tls_policy.MINIMUM_VERSION)
        self.assertIs(report["hybrid_group_pinned"], False)

    def test_a_host_that_cannot_enforce_the_floor_raises_instead_of_serving_weaker(self):
        """A synthetic host whose TLS stack cannot carry the floor: the policy raises rather
        than serving under a weaker protocol, and ServingDecisionTests shows the launcher
        closing service on that refusal."""
        class Refusing(ssl.SSLContext):
            @property
            def minimum_version(self):
                return ssl.TLSVersion.TLSv1_2

            @minimum_version.setter
            def minimum_version(self, value):
                raise ValueError("synthetic host that cannot carry the TLS 1.3 minimum")

        with self.assertRaises(tls_policy.TLSPolicyError) as caught:
            tls_policy.apply(Refusing(ssl.PROTOCOL_TLS_SERVER))
        self.assertIn("cannot enforce the TLS 1.3 minimum", str(caught.exception))


class GunicornConfigurationFileTests(ScratchTests):
    """`tls_policy` is also the configuration file the built-in command line names, so the
    only thing it may change in gunicorn is the TLS context."""

    def test_the_builtin_command_line_names_this_releases_policy_file(self):
        argv = server.builtin_argv(["192.168.1.10:443"],
                                   {"cert": "/run/books-network/leaf.pem",
                                    "key": "/run/books-network/leaf.key"},
                                   "config.native_wsgi:application")
        self.assertIn("--config=python:tls_policy", argv)
        self.assertEqual(argv[-1], "config.native_wsgi:application")

    def test_the_policy_file_reaches_only_the_builtin_path(self):
        """A proxy installation keeps its own TLS policy (DEC-NET-001): the launcher hands
        the policy file to gunicorn in exactly one place, the built-in command line."""
        launcher = (NATIVE / "server.py").read_text(encoding="utf-8")
        self.assertEqual(launcher.count("--config="), 1)
        self.assertEqual(launcher.count("--certfile="), 1)
        self.assertIn('"--config=python:" + tls_policy.CONFIG_MODULE', launcher)

    def test_the_module_defines_only_the_hook_it_intends(self):
        """gunicorn applies any configuration-file attribute named after one of its own
        settings. This file defines `ssl_context` and nothing else it could accidentally
        set."""
        defined = set(vars(tls_policy))
        for setting in ("bind", "workers", "timeout", "certfile", "keyfile", "ca_certs",
                        "cert_reqs", "ciphers", "ssl_version", "forwarded_allow_ips",
                        "secure_scheme_headers", "raw_env", "pythonpath", "wsgi_app",
                        "preload_app", "umask", "user", "group", "pidfile", "loglevel"):
            self.assertNotIn(setting, defined, "the policy file would have set " + setting)
        self.assertIn(tls_policy.GUNICORN_HOOK, defined)

    def test_the_hook_has_the_signature_gunicorn_calls_and_returns_a_context(self):
        signature = inspect.signature(tls_policy.ssl_context)
        self.assertEqual(list(signature.parameters), ["conf", "default_ssl_context_factory"])

    def test_the_hook_returns_the_context_gunicorn_serves_with(self):
        factory = gunicorn_factory(write_synthetic_pair(self.network))
        context = tls_policy.ssl_context(object(), factory)
        self.assertIsInstance(context, ssl.SSLContext)
        self.assertEqual(context.minimum_version, tls_policy.MINIMUM_VERSION)
        self.assertEqual(negotiate(client_context(), context), "TLSv1.3")


class ReadinessTests(ScratchTests):
    """`server.py tls-readiness` reports readiness. It is not a claim of service, of
    negotiated post-quantum key agreement, or of device trust."""

    def test_the_report_names_the_measured_host_stack_and_floor(self):
        report = tls_policy.readiness()
        self.assertEqual(report["host_tls_stack"], ssl.OPENSSL_VERSION)
        self.assertEqual(report["minimum_version"], "TLS 1.3")
        self.assertIn("built-in HTTPS listener only", report["applies_to"])

    def test_the_report_states_which_certificates_the_issuer_issues_today(self):
        report = tls_policy.readiness()
        self.assertEqual(report["certificates"]["post_quantum_certificates"], "not issued")
        self.assertIn("RSA-3072", report["certificates"]["root"])
        self.assertIn("P-384", report["certificates"]["leaf"])

    def test_the_reported_certificate_algorithms_match_the_issued_ones(self):
        """The readiness text and the real issuer are checked against each other, so a
        change to either one is visible instead of drifting."""
        profile_path = self.write_profile()
        self.write_listener()
        with patch.dict(os.environ, {"BOOKS_PROFILE": str(profile_path)}):
            issuer.issue_network(self.authority, self.network)
        from cryptography import x509
        from cryptography.hazmat.primitives.asymmetric import ec, rsa
        root = x509.load_pem_x509_certificate((self.authority / issuer.CA_CERT).read_bytes())
        leaf = x509.load_pem_x509_certificate((self.network / installation.LEAF_CERT).read_bytes())
        self.assertIsInstance(root.public_key(), rsa.RSAPublicKey)
        self.assertEqual(root.public_key().key_size, 3072)
        self.assertIsInstance(leaf.public_key(), ec.EllipticCurvePublicKey)
        self.assertEqual(leaf.public_key().curve.name, "secp384r1")
        self.assertIn("SHA384", root.signature_algorithm_oid._name.upper())
        self.assertIn("SHA384", leaf.signature_algorithm_oid._name.upper())
        report = tls_policy.readiness()["certificates"]
        self.assertEqual(report["root"], "RSA-" + str(root.public_key().key_size)
                         + " signed with SHA-384")
        self.assertEqual(report["leaf"], "EC P-384 signed with SHA-384")

    def test_the_gate_that_has_to_pass_before_a_post_quantum_certificate_is_installed(self):
        gate = tls_policy.readiness()["post_quantum_certificate_gate"]
        self.assertIn("classical certificates", gate["decision"])
        self.assertIn("ML-DSA", gate["browser_trust"])
        self.assertIn("Firefox", gate["browser_trust"])
        self.assertIn("before changing", gate["browser_trust"])
        self.assertIn("OpenSSL 3.5", gate["host_stack"])
        self.assertIn("hybrid", gate["key_agreement_now"])
        self.assertEqual(gate["measured_on_this_host"], ssl.OPENSSL_VERSION)

    def test_the_report_writes_nothing_and_reads_no_book(self):
        environment = {"BOOKS_STATE_DIR": str(self.scratch / "state"),
                       "BOOKS_PROFILE": str(self.scratch / "installation.json"),
                       "BOOKS_CA_DIR": str(self.authority),
                       "BOOKS_NETWORK_DIR": str(self.network),
                       "BOOKS_INSTALL_RECORD": str(self.scratch / "record")}
        self.assertEqual(list(self.scratch.iterdir()), [])
        with patch.dict(os.environ, environment):
            tls_policy.readiness()
        self.assertEqual(list(self.scratch.iterdir()), [],
                         "readiness writes nothing, anywhere")

    def test_the_report_carries_no_private_material(self):
        printed = json.dumps(tls_policy.readiness(), sort_keys=True)
        for secret in ("PRIVATE KEY", "-----BEGIN", PAIRING, BOOTSTRAP):
            self.assertNotIn(secret, printed)

    def test_the_report_never_claims_a_served_or_quantum_verified_connection(self):
        printed = json.dumps(tls_policy.readiness(), sort_keys=True).lower()
        for claim in ("negotiated hybrid", "verified on the owner", "trusted by",
                      "post-quantum connection", "in service"):
            self.assertNotIn(claim, printed)


class LauncherCommandTests(ScratchTests):
    """The real launcher's `tls-readiness` command on a blank installation."""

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

    def test_tls_readiness_reports_on_an_installation_with_no_book(self):
        result = self.run_launcher(("tls-readiness",))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout.splitlines()[0])
        self.assertEqual(report["minimum_version"], "TLS 1.3")
        self.assertIn("TLS floor: TLS 1.3 minimum", result.stdout)
        self.assertIn("Certificates issued today", result.stdout)
        self.assertEqual(list((self.scratch / "state").iterdir()), [])
        self.assertFalse((self.scratch / "record").exists())
        self.assertFalse(self.authority.exists(), "readiness creates no certificate material")
        self.assertFalse(self.network.exists())

    def test_tls_readiness_needs_no_listener_and_prints_no_private_material(self):
        result = self.run_launcher(("tls-readiness",))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        for secret in ("PRIVATE KEY", PAIRING, BOOTSTRAP):
            self.assertNotIn(secret, result.stdout + result.stderr)

    def test_tls_readiness_works_for_a_proxy_installation_too(self):
        """The command reports the host, which is useful information in either mode; it
        still states that the floor applies to the built-in listener only."""
        result = self.run_launcher(("tls-readiness",), synthetic_profile())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("built-in HTTPS listener only", result.stdout)

    def test_an_unknown_tls_command_creates_nothing(self):
        result = self.run_launcher(("tls-policy-readiness",))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertFalse(self.authority.exists())
        self.assertFalse(self.network.exists())


class ServingDecisionTests(ScratchTests):
    """What the launcher prints and hands gunicorn before serving, with the serving call
    itself replaced so nothing binds. Live address discovery is injected as a recorded
    payload, exactly as in the M12-008 runtime checks."""

    def facts(self, hold=maintenance.OPEN):
        facts = installation.blocked("synthetic stand-in for a recognized book")
        facts["maintenance"] = hold
        facts["reasons"] = []
        return facts

    def serve(self, profile=None, hold=maintenance.OPEN, policy_error=None):
        calls = []
        loaded = installation.load_profile(
            self.write_profile(profile or builtin_profile()))
        write_synthetic_pair(self.network)
        self.write_listener()
        out, err = io.StringIO(), io.StringIO()
        interfaces = [{"ifname": "eth0", "link_index": 2, "mtu": 1500, "operstate": "UP",
                       "flags": ["BROADCAST", "MULTICAST", "UP", "LOWER_UP"],
                       "addr_info": [{"family": "inet", "local": V4, "prefixlen": 24,
                                      "scope": "global"}]}]
        guards = [patch.object(server, "WRITER", object()),
                  patch.object(server, "NETWORK", self.network),
                  patch.object(server, "_gunicorn_builtin", lambda *args: calls.append(args)),
                  patch.object(netsel, "discover", lambda runner=None: netsel.parse_address_output(
                      json.dumps(interfaces)))]
        if policy_error is not None:
            guards.append(patch.object(tls_policy, "verify_host_can_enforce",
                                       side_effect=policy_error))
        with contextlib.ExitStack() as stack:
            for guard in guards:
                stack.enter_context(guard)
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                try:
                    server._serve(self.facts(hold), loaded)
                except SystemExit as exit_:
                    return exit_.code, out.getvalue(), err.getvalue(), calls
        return 0, out.getvalue(), err.getvalue(), calls

    def test_the_boot_report_states_the_tls_policy_before_serving(self):
        code, out, err, calls = self.serve()
        self.assertEqual((code, err), (0, ""), out + err)
        self.assertEqual(len(calls), 1)
        self.assertIn("TLS policy: TLS 1.3 minimum", out)
        report = json.loads([line for line in out.splitlines() if line.startswith("{")][-1])
        self.assertEqual(report["tls"]["minimum_version"], "TLS 1.3")
        self.assertIn("no connection, negotiated group or device trust is claimed",
                      report["tls"]["not_claimed"])

    def test_a_frozen_book_is_reported_under_the_same_policy_and_binds(self):
        code, out, err, calls = self.serve(hold=maintenance.FROZEN)
        self.assertEqual((code, err), (0, ""), out + err)
        binds, tls, application = calls[0]
        self.assertEqual(binds, [V4 + ":443", "[fd00::1234]:443"])
        self.assertEqual(application, "maintenance:maintenance_app")
        report = json.loads([line for line in out.splitlines() if line.startswith("{")][-1])
        self.assertEqual(report["tls"]["minimum_version"], "TLS 1.3")

    def test_a_host_that_cannot_enforce_the_floor_closes_service(self):
        """DEC-NET-012 and DEC-NET-014 together: no weaker floor, and no HTTP fallback."""
        code, out, err, calls = self.serve(
            policy_error=tls_policy.TLSPolicyError("this host's TLS stack cannot enforce "
                                                   "the TLS 1.3 minimum: synthetic"))
        self.assertEqual(code, 1)
        self.assertIn("weaker protocol floor", err)
        self.assertEqual(calls, [], "the launcher served under an unenforceable floor")
        self.assertNotIn("TLS policy:", out)


class PackagingTests(unittest.TestCase):
    """The policy file is part of the release: a packaged tree without it would serve
    without the Books floor, and a prior release must not appear to have carried it."""

    def test_the_release_packaging_carries_the_policy_module(self):
        for path in (NATIVE / "build.py", ROOT / "deploy" / "container" / "stage.py"):
            self.assertIn("tls_policy.py", path.read_text(encoding="utf-8"), str(path))

    def test_the_launcher_imports_it_before_django(self):
        launcher = (NATIVE / "server.py").read_text(encoding="utf-8")
        self.assertIn("import tls_policy  # noqa: E402  (stdlib only; safe before Django)",
                      launcher)

    def test_the_policy_module_needs_no_third_party_package(self):
        source = (NATIVE / "tls_policy.py").read_text(encoding="utf-8")
        self.assertEqual([line for line in source.splitlines()
                          if line.startswith("import ") or line.startswith("from ")],
                         ["import ssl"])

    def test_the_shipped_launcher_carries_the_tls_readiness_command(self):
        launcher = (NATIVE / "server.py").read_text(encoding="utf-8")
        self.assertIn('mode == "tls-readiness"', launcher)


class VendoredGunicornContractTests(unittest.TestCase):
    """The mechanism Books depends on is gunicorn's own, so it is checked against the
    gunicorn this release actually ships (the vendored copy inside the published payload)
    rather than against a remembered version. Nothing here imports gunicorn, starts a
    worker or binds anything: the payload's vendored source is read as text, and the only
    callable exercised is Books' own hook. A checkout without a published payload skips."""

    PAYLOAD = Path(os.environ.get("BOOKS_PAYLOAD")
                   or ROOT / "dist" / "native" / "Books-Ubuntu.payload")

    def vendored(self, name):
        if not self.PAYLOAD.is_file():
            self.skipTest("no published payload in this checkout to read " + name + " from")
        with tarfile.open(self.PAYLOAD) as payload:
            return payload.extractfile("opt/books/vendor/gunicorn/" + name).read().decode("utf-8")

    def test_the_shipped_gunicorn_reads_only_named_settings_from_a_configuration_module(self):
        """`--config=python:tls_policy` imports the module and applies only the attributes
        named after gunicorn's own settings. Everything else Books defines in the file —
        `policy`, `apply`, `readiness`, the group names — is ignored, which is why one file
        can be both the policy and the configuration."""
        source = self.vendored("app/base.py")
        self.assertIn('if location.startswith("python:"):', source)
        self.assertIn("cfg = self.get_config_from_module_name(module_name)", source)
        self.assertIn("if k not in self.cfg.settings:", source)

    def test_the_shipped_gunicorn_applies_the_policy_file_before_any_command_line_setting(self):
        """The configuration file is applied first and the command line last, so Books'
        policy file can never override the launcher's own `--bind` addresses, the pinned
        certificate paths or the application module."""
        source = self.vendored("app/base.py")
        applied = source.index("self.load_config_from_file(args.config)")
        binds = source.index("# Lastly, update the configuration with any command line settings.")
        self.assertLess(applied, binds)

    def test_the_hook_has_the_arity_the_shipped_gunicorn_validates(self):
        """`ssl_context` is validated by `validate_callable(2)` and gunicorn counts arity
        from the positional parameters. A hook with a different signature would stop the
        built-in service at configuration time, so this is checked against the shipped
        validator rather than assumed."""
        config_source = self.vendored("config.py")
        start = config_source.index("class NewSSLContext(Setting):")
        hook = config_source[start:config_source.index("class ", start + 10)]
        arity = int(hook.split("validator = validate_callable(", 1)[1].split(")", 1)[0])
        util_source = self.vendored("util.py")
        self.assertIn("for param in sig.parameters.values():", util_source)
        self.assertIn("if param.kind in positionals:", util_source)
        parameters = inspect.signature(tls_policy.ssl_context).parameters
        positionals = [parameter for parameter in parameters.values()
                       if parameter.kind in (inspect.Parameter.POSITIONAL_ONLY,
                                             inspect.Parameter.POSITIONAL_OR_KEYWORD)]
        self.assertEqual(len(positionals), arity)
        self.assertEqual(list(parameters), ["conf", "default_ssl_context_factory"])

    def test_no_command_line_or_environment_setting_can_replace_the_policy_hook(self):
        """A gunicorn setting only gets a command-line flag when it declares `cli`, and the
        `ssl_context` server hook declares none. `--ssl-context` is not a gunicorn option,
        so neither the built-in command line nor `GUNICORN_CMD_ARGS` can drop the Books
        floor off the built-in listener."""
        config_source = self.vendored("config.py")
        self.assertNotIn('"--ssl-context"', config_source)
        start = config_source.index("class NewSSLContext(Setting):")
        hook = config_source[start:config_source.index("class ", start + 10)]
        self.assertNotIn("cli =", hook)
        self.assertIn("if not self.cli:", config_source)

    def test_the_shipped_gunicorn_serves_with_the_context_the_hook_returns(self):
        """gunicorn builds the context from the root-prepared leaf and key and then hands it
        to the hook: whatever the hook returns is what wraps the accepted socket, which is
        how the Books floor reaches a real connection without Books touching the socket."""
        source = self.vendored("sock.py")
        self.assertIn("context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH, "
                      "cafile=conf.ca_certs)", source)
        self.assertIn("context.load_cert_chain(certfile=conf.certfile, keyfile=conf.keyfile)", source)
        self.assertIn("return conf.ssl_context(conf, default_ssl_context_factory)", source)
        self.assertIn("return ssl_context(conf).wrap_socket(sock,", source)


class GuidanceRecordTests(unittest.TestCase):
    """The owner's decision and the reviewed guidance are recorded, with the limits the
    owner chose: both supported release candidates stay, with the OpenSSL gap named. These
    are repository-record checks: a staged guest checkout carries the application only, so
    the case skips there instead of guessing at a document it does not have."""

    def document(self, name):
        path = ROOT / name
        if not path.is_file():
            self.skipTest("this checkout does not carry " + name)
        return path.read_text(encoding="utf-8")

    def test_the_decision_is_recorded_as_locked(self):
        decisions = self.document("DECISIONS.md")
        self.assertIn("### DEC-NET-014 · LOCKED ·", decisions)
        for fact in ("TLS 1.3", "X25519MLKEM768", "Firefox", "hybrid",
                     "Ubuntu 24.04 and 26.04", "no CNSA 2.0 compliance"):
            self.assertIn(fact, decisions)

    def test_native_scope_retains_compatibility_evidence_and_release_pair_gap(self):
        tickets = self.document("M12_TICKETS.md")
        self.assertIn("013 · Post-quantum TLS readiness", tickets)
        self.assertIn("sole native support target is Ubuntu 26.04 LTS", tickets)
        self.assertIn("Ubuntu 24.04 as compatibility evidence only", tickets)
        self.assertIn("Establish supported release pairs", tickets)
        self.assertIn("OpenSSL 3.5", tickets)
        self.assertIn("OpenSSL 3.0", tickets)

    def test_the_operator_guidance_says_what_the_policy_does_and_does_not_claim(self):
        install = self.document("NATIVE_INSTALL.md")
        self.assertIn("tls-readiness", install)
        self.assertIn("TLS 1.3", install)
        self.assertIn("X25519MLKEM768", install)
        self.assertIn("tls_policy.py", install)
