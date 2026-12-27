"""M12-009 round B live private address refresh: service_boot.refresh, the refresh
units and their packaging.

Synthetic disposable fixtures only. Every profile, control directory, runtime directory
and CA directory here is created in a temporary directory and removed with it; no
`/etc/books`, `/run/books-network`, `/var/lib/books-network` or `/var/lib/books-ca` path
is read or written. No system service is started or restarted, no socket is bound, no
network is contacted and no `ip` or `systemctl` command runs: discovery is the injected
`ip -j address` payload reused from core.tests_m12_network_boot, the clock is the
injected `now`, and the bus call is the injected systemctl runner, which also proves
the reload is arranged only after the preparation lock was released. The maintenance
hold is a synthetic record in a temporary state directory.

Contract: DEC-NET-001 (a proxy installation is passed through unchanged), DEC-NET-002
(the refresh preserves this installation's certificate authority across address
renewal), DEC-NET-003 (addresses update automatically within an approved pair; a new
interface stays pending and never restarts anything; a removed route leaves the
listener), DEC-NET-007 (an existing installation never repeats automatic selection;
absent initial setup is a no-op), DEC-NET-008 (a quiet but connected network persists
its last-seen stamp; an expired approval fails closed and stays closed until operator
reapproval); M12_TICKETS.md §Balanced network changes (a changed lease on an approved
interface and subnet, a replacement network with no remaining approved route, pending
networks stay closed, existing approved routes stay usable) and §Approval expiration
(a quiet but connected network, return after expiry). Maintenance: a recorded hold
defers the reload. The gateway warning and the durable change audit are later work.
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tarfile
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))

import build  # noqa: E402  (imported, never its template entry point)
import installation  # noqa: E402
import maintenance  # noqa: E402
import service_boot  # noqa: E402

from core.tests_m12_001 import legacy_profile, synthetic_profile  # noqa: E402
from core.tests_m12_network_boot import (  # noqa: E402
    ETH0, ETH0_DUAL, ETH0_MOVED, ETH1, INSTALLATION_ID, LAN_SUBNET, MOVED_V4, NOW, OFF, SUBNET,
    V4, V6, failing_runner, iface, runner_for, v4, v6)

POSIX = os.name == "posix"
MOVED_V6 = "fd00::5678"
ETH0_DUAL_MOVED = iface("eth0", v4(MOVED_V4), v6(MOVED_V6))
SYSTEMCTL_CALL = ["systemctl", "--no-block", "try-restart", "books.service"]


class RefreshTests(unittest.TestCase):
    """Disposable root-side fixtures: a root-only control directory, an absent runtime
    directory (the refresh creates or validates it), the dedicated CA directory and the
    installer-written built-in profile."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-refresh-")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.control = self.mkdir(self.root / "control", 0o700)
        self.runtime = self.root / "runtime"  # deliberately absent: preparation creates it
        self.ca = self.mkdir(self.root / "ca", 0o700)
        self.state = self.mkdir(self.root / "state", 0o700)  # synthetic book storage for holds
        self.profile_path = self.write(self.root / "profile.json",
                                       json.dumps(self.profile(), indent=2), 0o600)
        self.group = os.getgid() if POSIX else -1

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

    def marker(self):
        self.write(self.control / "fresh", INSTALLATION_ID, 0o600)

    def boot(self, runner=None, now=NOW):
        """Initial setup: the service-side preparation this refresh then maintains."""
        self.marker()
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = service_boot.boot("prepare", (), profile_path=self.profile_path,
                                     control_dir=self.control, runtime_dir=self.runtime,
                                     ca_dir=self.ca, group=self.group,
                                     runner=runner or runner_for(ETH0), now=now, lock_timeout=5.0)
        self.assertEqual(code, 0, out.getvalue())

    def refresh(self, runner, now=NOW, hold_reader=None, lock_timeout=5.0):
        """One timer tick. The injected systemctl runner records the exact argv and proves
        the reload is arranged only after the preparation lock was released."""
        calls = []

        def systemctl(argv):
            held = maintenance.FileLock.acquire(self.control / service_boot.LOCK_FILE,
                                                "exclusive", timeout=1.0)
            self.assertIsNotNone(held, "the reload was arranged while the preparation lock was held")
            held.release()
            calls.append(list(argv))
            return subprocess.CompletedProcess(list(argv), 0, "", "")

        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = service_boot.refresh(profile_path=self.profile_path, control_dir=self.control,
                                        runtime_dir=self.runtime, ca_dir=self.ca, group=self.group,
                                        runner=runner, now=now, lock_timeout=lock_timeout,
                                        systemctl=systemctl, hold_reader=hold_reader)
        return code, out.getvalue(), calls

    def listener(self):
        path = self.runtime / installation.LISTENER_FILE
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def approvals(self):
        path = self.control / "approvals.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None

    def pair_bytes(self):
        return [(self.runtime / name).read_bytes() if (self.runtime / name).is_file() else None
                for name in (installation.LEAF_CERT, installation.LEAF_KEY)]

    # --- 1. a proxy installation and an unprepared installation are no-ops ----------------

    def test_a_proxy_refresh_is_a_clean_noop(self):
        self.write(self.profile_path, json.dumps(legacy_profile(), indent=2), 0o600)
        code, text, calls = self.refresh(runner_for(ETH0))
        self.assertEqual(code, 0, text)
        self.assertIn("proxy", text)
        self.assertEqual(calls, [], "a proxy refresh arranged a reload")
        self.assertEqual(list(self.control.iterdir()), [])
        self.assertFalse(self.runtime.exists(), "a proxy refresh created a runtime directory")

    def test_absent_initial_setup_refreshes_nothing_and_creates_nothing(self):
        code, text, calls = self.refresh(runner_for(ETH0))
        self.assertEqual(code, 0, text)
        self.assertIn("no recorded network approvals", text)
        self.assertEqual(calls, [], "an unprepared installation was reloaded")
        self.assertEqual(list(self.control.iterdir()), [], "the refresh wrote into the control directory")
        self.assertFalse(self.runtime.exists(), "the refresh created a runtime directory")

    # --- 2. a quiet but connected network persists its stamps without any reload -----------

    def test_a_quiet_network_persists_last_seen_stamps_without_reloading(self):
        self.boot()
        listener_before = self.listener()
        pair_before = self.pair_bytes()
        for days in (10, 20):
            code, text, calls = self.refresh(runner_for(ETH0), now=NOW + timedelta(days=days))
            self.assertEqual(code, 0, text)
            self.assertIn("network refresh: approved", text)
            self.assertEqual(calls, [], "an unchanged input restarted the service")
            self.assertEqual(self.approvals()["approvals"][0]["last_seen"],
                             (NOW + timedelta(days=days)).isoformat())
            self.assertEqual(self.listener(), listener_before)
            self.assertEqual(self.pair_bytes(), pair_before)
        dump = json.dumps(self.approvals())
        profile = synthetic_profile()
        for secret in (profile["pairing"], profile["bootstrap"], "PRIVATE KEY"):
            self.assertNotIn(secret, dump)

    # --- 3. dual-stack renewal within the approved pairs: one reload, same authority -------

    def test_dual_stack_renewal_within_approved_pairs_arranges_one_reload(self):
        self.boot(runner=runner_for(ETH0_DUAL))
        self.assertEqual(self.listener()["addresses"], [V4, V6])
        authority = self.approvals()["ca_sha256"]
        pair_before = self.pair_bytes()
        code, text, calls = self.refresh(runner_for(ETH0_DUAL_MOVED))
        self.assertEqual(code, 0, text)
        self.assertIn("network refresh: approved", text)
        self.assertEqual(self.listener()["addresses"], [MOVED_V4, MOVED_V6],
                         "the renewed dual-stack addresses were not republished")
        self.assertEqual(calls, [SYSTEMCTL_CALL], "the changed listener did not arrange exactly one reload")
        self.assertEqual(self.approvals()["ca_sha256"], authority, "the refresh replaced the authority")
        self.assertNotEqual(self.pair_bytes(), pair_before, "the leaf did not follow the new addresses")

    def test_a_removed_route_leaves_the_listener_and_reloads(self):
        self.boot(runner=runner_for(ETH0_DUAL))
        code, text, calls = self.refresh(runner_for(ETH0_MOVED))
        self.assertEqual(code, 0, text)
        self.assertEqual(self.listener()["addresses"], [MOVED_V4],
                         "the removed IPv6 route stayed in the listener")
        self.assertEqual(calls, [SYSTEMCTL_CALL])
        pairs = {(item["interface"], item["subnet"]): item["last_seen"]
                 for item in self.approvals()["approvals"]}
        self.assertEqual(sorted(pairs), sorted([("eth0", SUBNET), ("eth0", "fd00::/64")]),
                         "the absent-but-unexpired approval was dropped")
        self.assertEqual(pairs[("eth0", "fd00::/64")], NOW.isoformat(),
                         "an absent approval's last-seen stamp advanced without the route")

    # --- 4. an unrelated interface stays pending and never reloads --------------------------

    def test_an_unrelated_interface_stays_pending_without_reloading(self):
        self.boot()
        code, text, calls = self.refresh(runner_for(ETH0, ETH1))
        self.assertEqual(code, 0, text)
        self.assertIn("eth1 " + LAN_SUBNET, text)
        self.assertEqual(calls, [], "a pending route restarted the service")
        self.assertEqual(self.listener()["addresses"], [V4], "the pending route reached the listener")
        self.assertEqual([(item["interface"], item["subnet"]) for item in self.approvals()["approvals"]],
                         [("eth0", SUBNET)], "the pending route self-approved")

    # --- 5. the last route lost: fail closed, reload, and resume on return ------------------

    def test_the_last_route_lost_fails_closed_and_the_return_resumes(self):
        self.boot()
        code, text, calls = self.refresh(runner_for(OFF), now=NOW + timedelta(days=1))
        self.assertEqual(code, 0, text)
        self.assertIn("await-approval", text)
        self.assertIsNone(self.listener(), "the lost last route left a published listener")
        self.assertEqual(calls, [SYSTEMCTL_CALL],
                         "the running service was not arranged to rerun preparation")
        self.assertEqual([(item["interface"], item["subnet"]) for item in self.approvals()["approvals"]],
                         [("eth0", SUBNET)], "the unexpired approval was dropped while absent")
        code, text, calls = self.refresh(runner_for(ETH0), now=NOW + timedelta(days=5))
        self.assertEqual(code, 0, text)
        self.assertIn("network refresh: approved", text)
        self.assertEqual(self.listener()["addresses"], [V4], "the return did not republish the listener")
        self.assertEqual(calls, [SYSTEMCTL_CALL], "the return was not arranged for the service retry")

    # --- 6. approval expiry: closed until operator reapproval, no churn ----------------------

    def test_an_expired_approval_fails_closed_until_the_operator_reapproves(self):
        self.boot()
        expired = NOW + timedelta(days=31)
        code, text, calls = self.refresh(runner_for(ETH0), now=expired)
        self.assertEqual(code, 0, text)
        self.assertIn("expired approvals: eth0 " + SUBNET, text)
        self.assertEqual(self.approvals()["approvals"], [])
        self.assertEqual([item["reason"] for item in self.approvals()["history"]], ["expired"])
        self.assertIsNone(self.listener(), "an expired approval left a published listener")
        self.assertEqual(calls, [SYSTEMCTL_CALL])
        code, text, calls = self.refresh(runner_for(ETH0), now=expired + timedelta(days=1))
        self.assertEqual(code, 0, text)
        self.assertIn("await-approval", text)
        self.assertEqual(calls, [], "an unchanged closed state restarted the service again")
        self.assertIsNone(self.listener())
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = service_boot.boot("select", ["eth0"], profile_path=self.profile_path,
                                     control_dir=self.control, runtime_dir=self.runtime,
                                     ca_dir=self.ca, group=self.group, runner=runner_for(ETH0),
                                     now=expired + timedelta(days=2), lock_timeout=5.0)
        self.assertEqual(code, 0, out.getvalue())
        self.assertEqual(self.listener()["addresses"], [V4], "the reapproval did not restore service")

    # --- 7. transient errors and maintenance never churn a serving book ---------------------

    def test_a_transient_discovery_failure_never_restarts_the_service(self):
        self.boot()
        code, text, calls = self.refresh(failing_runner())
        self.assertEqual(code, 0, text)
        self.assertIn("network refresh: waiting", text)
        self.assertEqual(calls, [], "a transient discovery error restarted a serving book")

    def test_a_recorded_maintenance_hold_defers_the_reload(self):
        self.boot()
        maintenance.write_hold("frozen", "operator", "synthetic maintenance", "operator",
                               source=self.state)
        code, text, calls = self.refresh(runner_for(ETH0_MOVED),
                                         hold_reader=lambda: maintenance.read_hold(self.state))
        self.assertEqual(code, 0, text)
        self.assertIn("reload deferred", text)
        self.assertEqual(calls, [], "a frozen book was restarted")
        self.assertEqual(self.listener()["addresses"], [MOVED_V4],
                         "the refreshed material did not wait ready for the next start")

        code, text, calls = self.refresh(runner_for(ETH0_MOVED), hold_reader=lambda: None)
        self.assertEqual(calls, [SYSTEMCTL_CALL], "deferred restart was forgotten after thaw")
        self.assertEqual(self.refresh(runner_for(ETH0_MOVED), hold_reader=lambda: None)[2], [])

    # --- 8. the same lock serializes a refresh against a preparation -------------------------

    def test_the_operator_lock_serializes_a_concurrent_refresh(self):
        self.boot()
        held = maintenance.FileLock.acquire(self.control / service_boot.LOCK_FILE, "exclusive")
        self.assertIsNotNone(held, "the boot lock could not be opened")
        try:
            code, text, calls = self.refresh(runner_for(ETH0), lock_timeout=0.2)
            self.assertEqual(code, 1, text)
            self.assertIn("already holds the lock", text)
            self.assertEqual(calls, [])
        finally:
            held.release()
        code, text, calls = self.refresh(runner_for(ETH0))
        self.assertEqual(code, 0, text)
        self.assertEqual(calls, [], "the serialized refresh restarted on unchanged input")

    # --- 9. the fixed bus command and the command line ---------------------------------------

    def test_the_reload_command_is_fixed_and_shell_free(self):
        source = (NATIVE / "service_boot.py").read_text(encoding="utf-8")
        self.assertIn('SYSTEMCTL = ("systemctl", "--no-block", "try-restart", "books.service")',
                      source, "service_boot.py does not name the fixed reload command")
        self.assertIn("subprocess.run(list(argv)", source, "the reload is not a fixed subprocess call")
        self.assertNotIn("shell=True", source, "the refresh runs a command through a shell")
        self.assertNotIn("os.system", source, "the refresh builds a shell command")
        self.assertNotIn("os.environ", source, "service_boot.py reads an environment override")
        self.assertIn("service_boot.py refresh", service_boot.USAGE)
        self.assertEqual(service_boot.main([]), 1)
        self.assertEqual(service_boot.main(["select"]), 1)

    # --- 10. the units and the native kit -----------------------------------------------------

    def test_the_refresh_units_are_a_root_oneshot_on_a_fixed_schedule(self):
        unit = (NATIVE / "books-network-refresh.service").read_text(encoding="utf-8")
        self.assertIn("Type=oneshot", unit)
        self.assertIn("ExecStart=/usr/bin/python3.12 -I -B -S /opt/books/service_boot.py refresh",
                      unit, "the refresh unit has no fixed-path root ExecStart")
        self.assertIn("ConditionPathExists=/var/lib/books-network/approvals.json", unit,
                      "the refresh unit runs before initial setup records approvals")
        self.assertIn("ReadWritePaths=/var/lib/books-network /run/books-network", unit)
        self.assertNotIn("User=", unit, "the refresh unit must run as root")
        self.assertNotIn("/bin/sh", unit, "the refresh unit runs through a shell")
        timer = (NATIVE / "books-network-refresh.timer").read_text(encoding="utf-8")
        self.assertIn("OnUnitInactiveSec=1min", timer)
        self.assertIn("WantedBy=timers.target", timer)

    def test_the_native_kit_packages_the_refresh_units(self):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-refresh-pack-")
        self.addCleanup(holder.cleanup)
        vendor = Path(holder.name) / "vendor"
        vendor.mkdir()
        stream = io.BytesIO()
        with tarfile.open(mode="w:gz", fileobj=stream) as tar:
            build.app(tar, vendor, build.TARGETS["ubuntu-26.04"])
        with tarfile.open(fileobj=io.BytesIO(stream.getvalue())) as tar:
            members = {member.name: member for member in tar}
            for unit in ("books-network-refresh.service", "books-network-refresh.timer"):
                member = members["etc/systemd/system/" + unit]
                self.assertFalse(member.issym(), unit + " must travel as a unit file")
                data = tar.extractfile(member).read()
                self.assertIn(b"service_boot.py refresh" if unit.endswith(".service")
                              else b"OnUnitInactiveSec=1min", data)
                self.assertNotIn(b"python3.12", data, "the 26.04 kit kept the 3.12 line in " + unit)
        rendered = build.unit_bytes("books-network-refresh.service", build.TARGETS["ubuntu-26.04"])
        self.assertIn(b"ExecStart=/usr/bin/python3.14 -I -B -S /opt/books/service_boot.py refresh",
                      rendered, "the 26.04 unit did not render the refresh line")
        retained = build.unit_bytes("books-network-refresh.service", build.TARGETS["ubuntu-24.04"])
        self.assertIn(b"ExecStart=/usr/bin/python3.12 -I -B -S /opt/books/service_boot.py refresh",
                      retained)


if __name__ == "__main__":
    unittest.main()
