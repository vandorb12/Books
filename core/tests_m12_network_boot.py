"""M12-008 private listener preparation (root-side network_boot).

Synthetic disposable material only. Every profile, control state, runtime directory,
authority, leaf and listener in this file is written into a temporary directory and
removed with it; no `/run/books-network` or `/var/lib/books-ca` path is read, written
or claimed. Nothing here starts a service, binds a socket, opens a connection, runs
`ip` or serves a request: discovery is an injected `ip -j address` payload, and the
authority is a real issuer-created CA inside the temporary directory.

Contract: DEC-NET-001 (the proxy profile stays a no-op), DEC-NET-002 (the issuer is
installation-bound; a missing or changed authority fails closed rather than being
replaced), DEC-NET-003 (approved interface and subnet pairs; addresses update within
a pair; a new interface or subnet stays pending), DEC-NET-007 (first-boot single,
ambiguous and none outcomes; ambiguity stays closed until an operator selects;
automatic selection happens exactly once), DEC-NET-008 and DEC-NET-009 (elapsed
calendar expiry from last presence including shutdown, 7/14/30/60 days with 30 as
the default, no self-reapproval), DEC-NET-009 (a restore with neither marker nor
record is refused, never guessed) and DEC-NET-010 (authority material stays out of
the runtime and control material the listener publishes). A persisted record — even
with empty approvals after expiry — is never re-auto-selected by a reappearing
first-boot marker; a published pair is kept only when this authority issued it, its
names match the issuer coverage exactly and it is not near expiry, and unsafe
directories are refused and never unlinked through, even on reuse.

Other slices, deliberately not tested here: the console menu and commands with their
authentication, browser-side pending approval, encrypted CA export and mDNS
(M12-010).
"""
import hashlib
import json
import os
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
    sys.path.append(str(NATIVE))

import installation  # noqa: E402
import issuer  # noqa: E402
import network_boot  # noqa: E402
import network_selection as netsel  # noqa: E402

from core.tests_m12_001 import synthetic_profile  # noqa: E402

POSIX = os.name == "posix"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
INSTALLATION_ID = synthetic_profile()["installation_id"]
OTHER_INSTALLATION = hashlib.sha256(b"another synthetic installer").hexdigest()[:32]
V4 = "192.168.1.10"
MOVED_V4 = "192.168.1.11"
OTHER_SUBNET_V4 = "192.168.9.10"
V6 = "fd00::1234"
LAN_V4 = "10.0.0.5"
SUBNET = "192.168.1.0/24"
LAN_SUBNET = "10.0.0.0/24"
OTHER_SUBNET = "192.168.9.0/24"


def v4(address, prefixlen=24):
    return {"family": "inet", "local": address, "prefixlen": prefixlen, "scope": "global",
            "preferred_life_time": 86400, "valid_life_time": 86400}


def v6(address, prefixlen=64):
    return {"family": "inet6", "local": address, "prefixlen": prefixlen, "scope": "global",
            "preferred_life_time": 86400, "valid_life_time": 86400}


def iface(name, *addresses, operstate="up", flags=("UP",)):
    return {"ifname": name, "operstate": operstate, "flags": list(flags),
            "addr_info": [dict(entry) for entry in addresses]}


ETH0 = iface("eth0", v4(V4))
ETH0_MOVED = iface("eth0", v4(MOVED_V4))
ETH0_OTHER = iface("eth0", v4(OTHER_SUBNET_V4))
ETH0_DUAL = iface("eth0", v4(V4), v6(V6))
ETH1 = iface("eth1", v4(LAN_V4))
OFF = iface("eth0", v4(V4), operstate="down", flags=())


def runner_for(*interfaces):
    text = json.dumps(list(interfaces))

    def runner():
        return subprocess.CompletedProcess(list(netsel.IP_COMMAND), 0, text, "")
    return runner


def failing_runner():
    def runner():
        raise FileNotFoundError("ip")
    return runner


class Fixture(unittest.TestCase):
    """Disposable root-side fixtures: a root-only control directory, an
    operator-prepared 0o750 runtime directory, the dedicated CA directory and the
    installer-written profile file."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory()
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.control = self.mkdir(self.root / "control", 0o700)
        self.runtime = self.mkdir(self.root / "runtime", 0o750)
        self.ca = self.mkdir(self.root / "ca", 0o700)
        self.profile_path = self.write(self.root / "profile.json",
                                       json.dumps(self.profile(), indent=2), 0o600)

    def profile(self, **changes):
        profile = synthetic_profile()
        profile.update({"mode": "builtin", "proxy": "", "host": ""})
        profile.update(changes)
        return profile

    def mkdir(self, path, mode):
        path.mkdir()
        if POSIX:
            os.chmod(path, mode)
        return path

    def write(self, path, text, mode):
        path.write_text(text, encoding="utf-8")
        if POSIX:
            os.chmod(path, mode)
        return path

    def marker(self, installation_id=None):
        self.write(self.control / network_boot.FRESH_FILE,
                   installation_id or INSTALLATION_ID, 0o600)

    def prepared_profile(self, **changes):
        if changes:
            self.write(self.profile_path, json.dumps(self.profile(**changes), indent=2), 0o600)

    def prepare(self, *interfaces, now=NOW, runner=None, **profile_changes):
        self.prepared_profile(**profile_changes)
        return network_boot.prepare(self.profile_path, self.control, self.runtime, self.ca,
                                    runner=runner or runner_for(*interfaces), now=now)

    def select(self, names, *interfaces, now=NOW, runner=None):
        return network_boot.select_networks(self.profile_path, self.control, self.runtime,
                                            self.ca, names,
                                            runner=runner or runner_for(*interfaces), now=now)

    def boot(self, *interfaces, now=NOW):
        self.marker()
        result = self.prepare(*(interfaces or (ETH0,)), now=now)
        self.assertEqual(result["status"], "auto-selected", result["guidance"])
        return result

    def listener(self):
        path = self.runtime / installation.LISTENER_FILE
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def approvals(self):
        path = self.control / network_boot.APPROVALS_FILE
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def rewrite_approvals(self, **changes):
        record = dict(self.approvals(), **changes)
        self.write(self.control / network_boot.APPROVALS_FILE,
                   json.dumps(record, indent=2, sort_keys=True), 0o600)

    def leaf(self):
        path = self.runtime / installation.LEAF_CERT
        return path.read_bytes() if path.is_file() else None

    def mode(self, path):
        return stat.S_IMODE(Path(path).stat().st_mode)

    def fingerprint(self):
        return self.approvals()["ca_sha256"]

    def control_names(self):
        return sorted(entry.name for entry in self.control.iterdir())


class FirstBootSingle(Fixture):
    """DEC-NET-007: one eligible private interface configures automatically, once."""

    def test_auto_select_publishes_listener_leaf_and_record(self):
        self.marker()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "auto-selected")
        self.assertEqual(result["links"], [f"https://{V4}:443/"])
        self.assertEqual(self.listener(), {"installation_id": INSTALLATION_ID, "addresses": [V4]})
        self.assertIsNotNone(self.leaf())
        self.assertTrue((self.runtime / installation.LEAF_KEY).is_file())
        record = self.approvals()
        self.assertEqual([(item["interface"], item["subnet"]) for item in record["approvals"]],
                         [("eth0", SUBNET)])
        self.assertEqual(record["approvals"][0]["last_seen"], NOW.isoformat())
        self.assertEqual(record["absence_days"], 30)
        self.assertRegex(record["ca_sha256"], r"^[0-9a-f]{64}$")
        self.assertNotIn("selection", record)
        self.assertFalse((self.control / network_boot.FRESH_FILE).exists())
        self.assertEqual(self.control_names(), [network_boot.APPROVALS_FILE])

    def test_dual_stack_interface_groups_into_one_selection(self):
        self.marker()
        result = self.prepare(ETH0_DUAL)
        self.assertEqual(result["links"], [f"https://{V4}:443/", f"https://[{V6}]:443/"])
        self.assertEqual(self.listener()["addresses"], [V4, V6])

    def test_ipv6_switch_off_keeps_ipv6_out(self):
        self.marker()
        result = self.prepare(ETH0_DUAL, ipv6=False)
        self.assertEqual(result["links"], [f"https://{V4}:443/"])
        self.assertEqual(self.listener()["addresses"], [V4])
        self.assertEqual([item["subnet"] for item in self.approvals()["approvals"]], [SUBNET])

    def test_without_marker_and_without_record_first_boot_refuses(self):
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("never guessed", result["guidance"])
        self.assertIsNone(self.listener())

    def test_marker_and_record_together_are_reviewed(self):
        self.boot()
        self.marker()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("review the control state", result["guidance"])


class FirstBootAmbiguous(Fixture):
    """DEC-NET-007 and the ticket: several eligible interfaces stay closed until an
    authenticated operator selects; the selection is recorded once (DEC-NET-003)."""

    def test_ambiguous_stays_closed_and_names_candidates(self):
        self.marker()
        result = self.prepare(ETH0, ETH1)
        self.assertEqual(result["status"], "operator-required")
        self.assertEqual(result["candidates"], ["eth0", "eth1"])
        self.assertEqual(result["links"], [])
        self.assertIsNone(self.listener())
        self.assertIsNone(self.leaf())
        self.assertEqual(self.approvals()["selection"], "operator-required")
        self.assertEqual(self.approvals()["approvals"], [])
        self.assertTrue((self.control / network_boot.FRESH_FILE).is_file())

    def test_later_single_payload_does_not_auto_select_after_ambiguity(self):
        self.marker()
        self.prepare(ETH0, ETH1)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "operator-required")
        self.assertIsNone(self.listener())
        self.assertTrue((self.control / network_boot.FRESH_FILE).is_file())

    def test_operator_select_resolves_and_later_interfaces_stay_pending(self):
        self.marker()
        self.prepare(ETH0, ETH1)
        result = self.select(["eth0"], ETH0, ETH1)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.listener()["addresses"], [V4])
        self.assertFalse((self.control / network_boot.FRESH_FILE).exists())
        self.assertNotIn("selection", self.approvals())
        result = self.prepare(ETH0, ETH1)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["pending"], [{"interface": "eth1", "subnet": LAN_SUBNET}])
        self.assertEqual(self.listener()["addresses"], [V4])

    def test_select_refuses_an_ineligible_interface_and_closes(self):
        self.boot()
        result = self.select(["eth9"], ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("not eligible candidates", result["guidance"])
        self.assertIsNone(self.listener())

    def test_select_before_any_candidate_arrives_refuses(self):
        self.marker()
        self.prepare(ETH0, ETH1)
        result = self.select(["eth0"], OFF)
        self.assertEqual(result["status"], "closed")
        self.assertIsNone(self.listener())


class FirstBootEmpty(Fixture):
    """DEC-NET-007 and the ticket: no usable address waits, and a later invocation
    retries after delayed DHCP."""

    def test_no_address_waits_then_delayed_dhcp_selects(self):
        self.marker()
        result = self.prepare(OFF)
        self.assertEqual(result["status"], "waiting")
        self.assertIsNone(self.listener())
        self.assertIsNone(self.approvals())
        self.assertTrue((self.control / network_boot.FRESH_FILE).is_file())
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "auto-selected")
        self.assertEqual(self.listener()["addresses"], [V4])

    def test_discovery_failure_waits_without_guessing(self):
        self.marker()
        result = self.prepare(runner=failing_runner())
        self.assertEqual(result["status"], "waiting")
        self.assertIn("discovery", result["guidance"])
        self.assertTrue((self.control / network_boot.FRESH_FILE).is_file())


class ExistingInstallation(Fixture):
    """DEC-NET-003: an existing installation updates within approved pairs and never
    repeats automatic selection."""

    def setUp(self):
        super().setUp()
        self.boot()

    def test_address_change_within_pair_preserves_issuer_and_republishes(self):
        before = self.fingerprint()
        leaf_before = self.leaf()
        result = self.prepare(ETH0_MOVED)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.listener()["addresses"], [MOVED_V4])
        self.assertEqual(self.fingerprint(), before)
        self.assertNotEqual(self.leaf(), leaf_before)

    def test_unchanged_boot_skips_reissue(self):
        with patch.object(issuer, "issue_leaf", wraps=issuer.issue_leaf) as issued:
            result = self.prepare(ETH0)
        self.assertEqual(result["status"], "approved")
        issued.assert_not_called()

    def test_new_interface_stays_pending_and_unserved(self):
        result = self.prepare(ETH0, ETH1)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["candidates"], ["eth1"])
        self.assertEqual(result["pending"], [{"interface": "eth1", "subnet": LAN_SUBNET}])
        self.assertEqual(self.listener()["addresses"], [V4])

    def test_approved_network_disappearing_never_reselects_another(self):
        result = self.prepare(ETH1)
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(result["candidates"], ["eth1"])
        self.assertIsNone(self.listener())
        self.assertEqual([(item["interface"], item["subnet"]) for item in
                          self.approvals()["approvals"]], [("eth0", SUBNET)])

    def test_changed_subnet_stays_closed_then_the_old_pair_resumes(self):
        result = self.prepare(ETH0_OTHER)
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(result["pending"], [{"interface": "eth0", "subnet": OTHER_SUBNET}])
        self.assertIsNone(self.listener())
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.listener()["addresses"], [V4])

    def test_operator_approval_adds_a_pending_route(self):
        result = self.select(["eth1"], ETH0, ETH1)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(sorted(self.listener()["addresses"]), sorted([V4, LAN_V4]))
        self.assertEqual(result["pending"], [])

    def test_new_subnet_on_approved_interface_stays_pending(self):
        result = self.prepare(ETH0_DUAL)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(result["pending"], [{"interface": "eth0", "subnet": "fd00::/64"}])
        self.assertEqual(self.listener()["addresses"], [V4])

    def test_disabling_ipv6_drops_it_from_the_listener(self):
        result = self.select(["eth0"], ETH0_DUAL)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.listener()["addresses"], [V4, V6])
        result = self.prepare(ETH0_DUAL, ipv6=False)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.listener()["addresses"], [V4])


class IssuerBinding(Fixture):
    """DEC-NET-002 and DEC-NET-010: the authority is installation-bound, created once,
    and a missing or changed one fails closed rather than being replaced."""

    def test_missing_authority_fails_closed_on_a_later_boot(self):
        self.boot()
        (self.ca / issuer.CA_KEY).unlink()
        (self.ca / issuer.CA_CERT).unlink()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("certificate authority is missing", result["guidance"])
        self.assertIsNone(self.listener())
        self.assertRegex(self.fingerprint(), r"^[0-9a-f]{64}$")

    def test_half_a_pair_is_refused_not_repaired(self):
        self.boot()
        (self.ca / issuer.CA_KEY).unlink()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("broken", result["guidance"])
        self.assertIsNone(self.listener())

    def test_changed_fingerprint_refuses_without_replacing_the_record(self):
        self.boot()
        before = self.fingerprint()
        (self.ca / issuer.CA_KEY).unlink()
        (self.ca / issuer.CA_CERT).unlink()
        issuer.load_or_create_ca(self.ca, INSTALLATION_ID)  # a different authority appears
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("fingerprint no longer matches", result["guidance"])
        self.assertEqual(self.fingerprint(), before)
        self.assertIsNone(self.listener())

    def test_authority_bound_to_another_installation_is_refused(self):
        self.boot()
        (self.ca / issuer.CA_KEY).unlink()
        (self.ca / issuer.CA_CERT).unlink()
        issuer.load_or_create_ca(self.ca, OTHER_INSTALLATION)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("different installation", result["guidance"])
        self.assertIsNone(self.listener())

    def test_authority_material_never_lands_in_control_or_runtime(self):
        self.boot()
        for directory in (self.control, self.runtime):
            for entry in directory.iterdir():
                self.assertNotIn("ca.", entry.name.lower())
                self.assertNotIn("key", entry.name.lower().replace(installation.LEAF_KEY, ""))
        self.assertNotIn("PRIVATE KEY", (self.runtime / installation.LISTENER_FILE)
                         .read_text(encoding="utf-8"))

    def test_malformed_authority_material_fails_closed(self):
        self.boot()
        self.write(self.ca / issuer.CA_CERT, "not a certificate\n", 0o600)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIsNone(self.listener())

    def test_malformed_recorded_fingerprint_fails_closed(self):
        self.boot()
        self.rewrite_approvals(ca_sha256="not-a-fingerprint")
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("no valid certificate authority fingerprint", result["guidance"])
        self.assertIsNone(self.listener())


class Expiry(Fixture):
    """DEC-NET-008 and DEC-NET-009: elapsed calendar time since an approved network
    was last present counts toward the absence period, shutdown time included, and an
    expired approval never renews itself."""

    def test_absent_within_the_period_keeps_the_approval_and_its_last_seen(self):
        self.boot()
        result = self.prepare(OFF, now=NOW + timedelta(days=20))
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(self.approvals()["approvals"][0]["last_seen"], NOW.isoformat())
        self.assertEqual(self.approvals()["history"], [])

    def test_return_just_before_the_period_ends_resumes(self):
        self.boot()
        moment = NOW + timedelta(days=30) - timedelta(seconds=1)
        result = self.prepare(ETH0, now=moment)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.approvals()["approvals"][0]["last_seen"], moment.isoformat())
        self.assertEqual(self.listener()["addresses"], [V4])

    def test_return_at_the_period_end_requires_reapproval(self):
        self.boot()
        result = self.prepare(ETH0, now=NOW + timedelta(days=30))
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(self.approvals()["approvals"], [])
        self.assertEqual([(item["reason"], item["subnet"]) for item in
                          self.approvals()["history"]], [("expired", SUBNET)])
        self.assertEqual(result["expired"], [{"interface": "eth0", "subnet": SUBNET,
                                              "last_seen": NOW.isoformat()}])
        self.assertIsNone(self.listener())

    def test_return_after_the_period_requires_reapproval(self):
        self.boot()
        result = self.prepare(ETH0, now=NOW + timedelta(days=31))
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(self.approvals()["approvals"], [])

    def test_a_45_day_shutdown_expires_under_the_default_period(self):
        self.boot()
        result = self.prepare(ETH0, now=NOW + timedelta(days=45))
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(self.approvals()["approvals"], [])

    def test_10_day_absence_then_a_35_day_shutdown_expires(self):
        self.boot()
        result = self.prepare(OFF, now=NOW + timedelta(days=10))
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(len(self.approvals()["approvals"]), 1)
        result = self.prepare(ETH0, now=NOW + timedelta(days=45))
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(self.approvals()["approvals"], [])

    def test_a_quiet_but_connected_network_never_expires(self):
        self.boot()
        for days in (10, 20, 30, 40, 50):
            result = self.prepare(ETH0, now=NOW + timedelta(days=days))
            self.assertEqual(result["status"], "approved")
        self.assertEqual(self.approvals()["approvals"][0]["last_seen"],
                         (NOW + timedelta(days=50)).isoformat())

    def test_an_expired_sole_route_stays_closed_until_the_operator_reapproves(self):
        self.boot()
        expired = NOW + timedelta(days=31)
        self.prepare(ETH0, now=expired)
        result = self.prepare(ETH0, now=expired + timedelta(days=1))
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(result["candidates"], ["eth0"])
        self.assertIsNone(self.listener())
        moment = expired + timedelta(days=2)
        result = self.select(["eth0"], ETH0, now=moment)
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.listener()["addresses"], [V4])
        self.assertEqual(self.approvals()["approvals"][0]["last_seen"], moment.isoformat())
        self.assertEqual(len(self.approvals()["history"]), 1)

    def test_a_new_marker_after_expiry_never_reselects_by_itself(self):
        self.boot()
        self.prepare(ETH0, now=NOW + timedelta(days=31))
        self.assertEqual(self.approvals()["approvals"], [])
        self.marker()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "operator-required")
        self.assertIsNone(self.listener())
        self.assertEqual(self.approvals()["approvals"], [])
        self.assertTrue((self.control / network_boot.FRESH_FILE).is_file())

    def test_configured_seven_day_period_expires_sooner(self):
        self.boot()
        self.rewrite_approvals(absence_days=7)
        result = self.prepare(OFF, now=NOW + timedelta(days=8))
        self.assertEqual(result["status"], "await-approval")
        self.assertEqual(self.approvals()["approvals"], [])

    def test_an_absence_period_outside_the_offered_set_is_refused(self):
        self.boot()
        self.rewrite_approvals(absence_days=15)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("7, 14, 30 or 60", result["guidance"])


class LeafPairValidity(Fixture):
    """DEC-NET-002 and DEC-NET-003: a published pair is kept only when this
    authority issued it, its names match the issuer coverage exactly and it is not
    expiring within seven days on the actual clock; a hostname change or a foreign
    issuer reissues under the same authority."""

    def san(self, pem):
        from cryptography import x509
        leaf = x509.load_pem_x509_certificate(pem)
        names = leaf.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        return sorted([str(name) for name in names.get_values_for_type(x509.DNSName)]
                      + [str(address) for address in names.get_values_for_type(x509.IPAddress)])

    def issued_by_our_authority(self, pem):
        from cryptography import x509
        authority = x509.load_pem_x509_certificate((self.ca / issuer.CA_CERT).read_bytes())
        x509.load_pem_x509_certificate(pem).verify_directly_issued_by(authority)

    def test_hostname_change_reissues_under_the_same_authority(self):
        self.boot()
        before = self.leaf()
        fingerprint = self.fingerprint()
        result = self.prepare(ETH0, host="books.lan")
        self.assertEqual(result["status"], "approved")
        self.assertEqual(self.listener()["addresses"], [V4])
        self.assertNotEqual(self.leaf(), before)
        self.assertEqual(self.san(self.leaf()), sorted([V4, "books.lan"]))
        self.assertEqual(self.fingerprint(), fingerprint)

    def test_valid_unchanged_pair_is_kept_across_boots(self):
        self.boot()
        leaf = self.leaf()
        for _ in range(3):
            result = self.prepare(ETH0)
            self.assertEqual(result["status"], "approved")
        self.assertEqual(self.leaf(), leaf)

    def test_leaf_expiring_within_seven_days_is_reissued(self):
        with patch.object(issuer, "LEAF_DAYS", 5):
            self.boot()
        near_expiry = self.leaf()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "approved")
        self.assertNotEqual(self.leaf(), near_expiry)
        self.issued_by_our_authority(self.leaf())

    def test_leaf_from_another_authority_is_reissued(self):
        self.boot()
        foreign_ca = self.mkdir(self.root / "foreign-ca", 0o700)
        key, certificate, _ = issuer.load_or_create_ca(foreign_ca, INSTALLATION_ID)
        issuer.issue_leaf(foreign_ca, self.runtime, self.profile(), self.listener(),
                          key, certificate)
        foreign = self.leaf()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "approved")
        self.assertNotEqual(self.leaf(), foreign)
        self.issued_by_our_authority(self.leaf())


class RestoreAndControlHardening(Fixture):
    """DEC-NET-009: a restored installation with neither marker nor record is refused,
    never guessed, and malformed control state is reviewed rather than interpreted."""

    def test_restore_with_neither_marker_nor_record_refuses_and_invalidates(self):
        self.write(self.runtime / installation.LISTENER_FILE,
                   json.dumps({"installation_id": INSTALLATION_ID, "addresses": [V4]}), 0o640)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("never guessed", result["guidance"])
        self.assertIsNone(self.listener())

    def test_marker_for_another_installation_is_refused(self):
        self.marker(OTHER_INSTALLATION)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("different installation", result["guidance"])

    def test_record_for_another_installation_is_refused(self):
        record = {"installation_id": OTHER_INSTALLATION, "absence_days": 30,
                  "approvals": [{"interface": "eth0", "subnet": SUBNET,
                                 "last_seen": NOW.isoformat()}], "history": []}
        self.write(self.control / network_boot.APPROVALS_FILE,
                   json.dumps(record, indent=2, sort_keys=True), 0o600)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("different installation", result["guidance"])

    def test_unknown_field_in_the_record_is_refused(self):
        self.boot()
        self.rewrite_approvals(surprise=1)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("unknown fields", result["guidance"])

    def test_marker_without_any_eligible_address_stays_waiting(self):
        self.marker()
        result = self.prepare(OFF)
        self.assertEqual(result["status"], "waiting")
        self.assertIsNone(self.approvals())

    def test_runtime_error_paths_fail_closed(self):
        self.boot()
        with patch.object(installation, "load_tls_pair", side_effect=OSError("stat failed")):
            result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIsNone(self.listener())


class HardeningPosix(Fixture):
    """Root-only control material and a root-owned, group-readable runtime directory
    (M12-009 layout)."""

    @unittest.skipUnless(POSIX, "permission bits exist only on POSIX")
    def test_group_readable_control_record_is_refused(self):
        self.boot()
        os.chmod(self.control / network_boot.APPROVALS_FILE, 0o644)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("root-only", result["guidance"])
        self.assertIsNone(self.listener())

    @unittest.skipUnless(POSIX, "symlink refusal is checked on POSIX")
    def test_first_boot_marker_symlink_is_refused(self):
        self.marker()
        path = self.control / network_boot.FRESH_FILE
        path.unlink()
        os.symlink(str(self.root / "elsewhere"), str(path))
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("not a regular file", result["guidance"])

    @unittest.skipUnless(POSIX, "permission bits exist only on POSIX")
    def test_runtime_directory_without_group_read_is_refused(self):
        os.chmod(self.runtime, 0o700)
        self.marker()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("service group", result["guidance"])
        self.assertIsNone(self.listener())

    @unittest.skipUnless(POSIX, "permission bits exist only on POSIX")
    def test_group_writable_runtime_directory_is_refused(self):
        os.chmod(self.runtime, 0o775)
        self.marker()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("writable by group or other", result["guidance"])

    @unittest.skipUnless(POSIX, "permission bits exist only on POSIX")
    def test_unsafe_runtime_directory_is_refused_even_when_the_pair_is_reused(self):
        self.boot()
        os.chmod(self.runtime, 0o775)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("writable by group or other", result["guidance"])

    @unittest.skipUnless(POSIX, "permission bits exist only on POSIX")
    def test_group_readable_control_directory_is_refused(self):
        self.marker()
        os.chmod(self.control, 0o750)
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("root-only", result["guidance"])

    @unittest.skipUnless(POSIX, "ownership is checked on POSIX")
    def test_directories_owned_by_another_uid_are_refused_and_not_unlinked_through(self):
        self.boot()
        with patch.object(os, "geteuid", return_value=os.geteuid() + 1):
            result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("not owned", result["guidance"])
        self.assertIsNotNone(self.listener())

    @unittest.skipUnless(POSIX, "symlink refusal is checked on POSIX")
    def test_runtime_parent_symlink_cannot_publish_or_remove_listener(self):
        self.boot()
        alias = self.root / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        original = self.listener()
        result = network_boot.prepare(self.profile_path, self.control, alias / "runtime",
                                      self.ca, runner=runner_for(ETH0_MOVED), now=NOW)
        self.assertEqual(result["status"], "closed")
        self.assertEqual(self.listener(), original)

    @unittest.skipUnless(POSIX, "symlink refusal is checked on POSIX")
    def test_invalidate_never_unlinks_through_a_symlinked_runtime_directory(self):
        served = self.mkdir(self.root / "elsewhere", 0o750)
        self.write(served / installation.LISTENER_FILE,
                   json.dumps({"installation_id": INSTALLATION_ID, "addresses": [V4]}), 0o640)
        self.runtime.rmdir()
        os.symlink(str(served), str(self.runtime))
        self.marker()
        result = self.prepare(ETH0)
        self.assertEqual(result["status"], "closed")
        self.assertIn("runtime directory", result["guidance"])
        self.assertTrue((served / installation.LISTENER_FILE).is_file())

    @unittest.skipUnless(POSIX, "permission bits exist only on POSIX")
    def test_published_modes(self):
        self.boot()
        self.assertEqual(self.mode(self.control / network_boot.APPROVALS_FILE), 0o600)
        self.assertEqual(self.mode(self.runtime / installation.LISTENER_FILE), 0o640)
        self.assertEqual(self.mode(self.runtime / installation.LEAF_CERT), 0o640)
        self.assertEqual(self.mode(self.runtime / installation.LEAF_KEY), 0o640)


class ProxyAndStatusHygiene(Fixture):
    """DEC-NET-001: the existing proxy profile is untouched, and the status dict
    carries links, guidance and names only."""

    def test_proxy_profile_is_a_no_op(self):
        self.write(self.profile_path, json.dumps(synthetic_profile(), indent=2), 0o600)
        result = network_boot.prepare(self.profile_path, self.control, self.runtime, self.ca,
                                      runner=runner_for(ETH0), now=NOW)
        self.assertEqual(result["status"], "proxy")
        self.assertEqual(self.control_names(), [])
        self.assertEqual(list(self.runtime.iterdir()), [])
        self.assertEqual(list(self.ca.iterdir()), [])

    def test_status_shape_and_no_secrets(self):
        self.boot()
        result = self.prepare(ETH0, ETH1)
        self.assertEqual(set(result), {"status", "guidance", "links", "candidates",
                                       "pending", "expired"})
        dump = json.dumps(result)
        profile = synthetic_profile()
        self.assertNotIn(profile["pairing"], dump)
        self.assertNotIn(profile["bootstrap"], dump)
        self.assertNotIn("BEGIN", dump)
        self.assertNotIn("ca_sha256", dump)
