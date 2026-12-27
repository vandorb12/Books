"""M12-008 service startup wiring: service_boot.py and books.service.

Synthetic disposable fixtures only. Every profile, control directory, runtime
directory and CA directory here is created in a temporary directory and removed
with it; no `/etc/books`, `/run/books-network`, `/var/lib/books-network` or
`/var/lib/books-ca` path is read or written. No system service is started, no
socket is bound, no network is contacted and no `ip` command runs: discovery is
the injected `ip -j address` payload reused from core.tests_m12_network_boot,
and the service group for the synthetic runtime directory is injectable.

Contract: DEC-NET-001 (usable links reported at boot; a proxy installation is
passed through unchanged), DEC-NET-002 (the public root's SHA-256 beside a
plain trust instruction in the report; no pairing code, bootstrap value or key
material is ever printed), DEC-NET-003 (an operator selection approves only
the named eligible interfaces), DEC-NET-007 (an ambiguous first boot stays
closed until an operator selects; no address keeps waiting and the next start
retries — the unit's RestartSec=10s, never a reinstall), DEC-NET-010 (a
missing control directory fails closed rather than guessing);
M12_TICKETS.md §Guided trust and §First-boot selection. Packaging: build.py
packages the two boot modules in the native kit selection, names iproute2,
and the fresh-install guard protects the pre-existing CA and control paths.
The console notice is exercised only through injected writers and mocked
device access against temporary paths; no real console device is opened.
"""
import contextlib
import inspect
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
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
from core.tests_m12_network_boot import (ETH0, ETH0_DUAL, ETH1, INSTALLATION_ID, LAN_V4, NOW, V4,  # noqa: E402
                                          V6, runner_for)
from core.tests_ubuntu26 import control_texts  # noqa: E402

POSIX = os.name == "posix"
HEX64 = re.compile(r"public root SHA-256: ([0-9a-f]{64})")
GOOD_LINK = "https://192.168.1.10:443/"


class ServiceBootTests(unittest.TestCase):
    """Disposable root-side fixtures: a root-only control directory, an absent
    runtime directory (the boot creates it), the dedicated CA directory and the
    installer-written built-in profile."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-service-boot-")
        self.addCleanup(holder.cleanup)
        self.root = Path(holder.name)
        self.control = self.mkdir(self.root / "control", 0o700)
        self.runtime = self.root / "runtime"  # deliberately absent: boot creates or validates it
        self.ca = self.mkdir(self.root / "ca", 0o700)
        self.profile_path = self.write(self.root / "profile.json",
                                       json.dumps(self.profile(), indent=2), 0o600)
        self.group = os.getgid() if POSIX else -1  # the injected service group for synthetic paths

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

    def boot(self, command="prepare", interfaces=(), *, runner=None, now=NOW,
             control=None, runtime=None, lock_timeout=5.0, console_writer=None):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = service_boot.boot(command, interfaces,
                                     profile_path=self.profile_path,
                                     control_dir=self.control if control is None else control,
                                     runtime_dir=self.runtime if runtime is None else runtime,
                                     ca_dir=self.ca, group=self.group,
                                     runner=runner, now=now, lock_timeout=lock_timeout,
                                     console_writer=console_writer)
        return code, out.getvalue()

    def listener_addresses(self):
        listener, refusal = installation.load_listener(self.runtime, INSTALLATION_ID, True)
        self.assertEqual(refusal, "")
        return listener["addresses"]

    # --- 1. the proxy installation is passed through unchanged -------------------------

    def test_a_proxy_profile_is_a_clean_noop_and_creates_nothing(self):
        self.write(self.profile_path, json.dumps(legacy_profile(), indent=2), 0o600)
        code, text = self.boot()
        self.assertEqual(code, 0, text)
        self.assertIn("proxy", text)
        self.assertFalse(self.runtime.exists(), "a proxy boot prepared a built-in runtime directory")
        self.assertEqual([path.name for path in self.control.iterdir()], [],
                         "a proxy boot wrote into the control directory")

    # --- 2. the built-in boot creates the runtime directory and serves links -----------

    def test_the_builtin_boot_creates_the_runtime_directory_and_publishes_the_listener(self):
        self.marker()
        code, text = self.boot(runner=runner_for(ETH0))
        self.assertEqual(code, 0, text)
        self.assertIn("network status: auto-selected", text)
        self.assertIn("usable link: https://" + V4, text)
        self.search_root_fingerprint(text)
        self.assertEqual(self.listener_addresses(), [V4])
        pair, refusal = installation.load_tls_pair(self.runtime)
        self.assertIsNotNone(pair, refusal)
        if POSIX:
            info = os.stat(self.runtime)
            self.assertEqual(info.st_mode & 0o777, 0o750, "the created runtime directory is not 0o750")
            self.assertEqual(info.st_gid, self.group, "the runtime directory is not for the service group")
            self.assertEqual(info.st_uid, os.geteuid(), "the runtime directory is not owner-owned")
            listener_info = os.stat(self.runtime / installation.LISTENER_FILE)
            self.assertEqual(listener_info.st_gid, self.group, "the listener is not group-readable")
        self.assertFalse((self.control / "fresh").exists(), "the first-boot marker survived selection")
        self.assertTrue((self.control / "approvals.json").is_file())
        self.assertTrue((self.ca / "ca.pem").is_file() and (self.ca / "ca.key").is_file())

    def test_the_report_names_links_and_the_public_root_but_no_secrets(self):
        self.marker()
        code, text = self.boot(runner=runner_for(ETH0))
        self.assertEqual(code, 0, text)
        match = HEX64.search(text)
        self.assertIsNotNone(match, "the report printed no public root fingerprint")
        self.assertEqual(len(match.group(1)), 64)
        self.assertIn("Compare this fingerprint", text, "the plain trust instruction is missing")
        profile = json.loads(self.profile_path.read_text(encoding="utf-8"))
        for secret in ("PRIVATE KEY", "BEGIN", str(profile["pairing"])):
            self.assertNotIn(secret, text, "the report carried secret material: " + secret)

    @unittest.skipUnless(POSIX, "Linux group database")
    def test_lookup_by_service_group_name(self):
        import grp
        name = grp.getgrgid(os.getgid()).gr_name
        service_boot._prepare_runtime(self.runtime, name)
        self.assertEqual(self.runtime.stat().st_gid, os.getgid())
        with self.assertRaisesRegex(service_boot.ServiceBootError, "wrong service group"):
            service_boot._prepare_runtime(self.runtime, os.getgid() + 1)

    def test_an_existing_runtime_directory_is_validated_and_kept(self):
        self.mkdir(self.runtime, 0o750)
        self.marker()
        code, text = self.boot(runner=runner_for(ETH0))
        self.assertEqual(code, 0, text)
        if POSIX:
            self.assertEqual(os.stat(self.runtime).st_mode & 0o777, 0o750)
        self.assertEqual(self.listener_addresses(), [V4])

    def test_a_group_writable_runtime_directory_is_refused(self):
        if not POSIX:
            self.skipTest("group-writable directory modes are a POSIX property")
        self.mkdir(self.runtime, 0o777)
        self.marker()
        code, text = self.boot(runner=runner_for(ETH0))
        self.assertEqual(code, 1, text)
        self.assertIn("refused", text)

    def test_a_runtime_path_through_a_symlink_is_refused(self):
        real = self.mkdir(self.root / "elsewhere", 0o750)
        try:
            self.runtime.symlink_to(real, target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("directory symlinks are not creatable for this test user")
        self.marker()
        code, text = self.boot(runner=runner_for(ETH0))
        self.assertEqual(code, 1, text)
        self.assertIn("refused", text)

    # --- 3. closed control state fails startup -------------------------------------------

    def test_a_missing_control_directory_refuses_and_creates_nothing(self):
        self.marker()
        missing = self.root / "no-control"
        code, text = self.boot(control=missing)
        self.assertEqual(code, 1, text)
        self.assertIn("control directory", text)
        self.assertFalse(missing.exists(), "the boot invented the control directory")
        self.assertFalse(self.runtime.exists(), "the boot created a runtime directory behind a refusal")

    # --- 4. delayed DHCP: waiting exits non-zero, the next start selects ----------------

    def test_no_address_waits_and_the_next_start_selects_the_leased_interface(self):
        self.marker()
        code, text = self.boot(runner=runner_for())
        self.assertEqual(code, 1, text)
        self.assertIn("network status: waiting", text)
        self.assertFalse((self.runtime / installation.LISTENER_FILE).exists(),
                         "a waiting boot published a listener")
        self.assertFalse((self.control / "approvals.json").exists(),
                         "a waiting boot recorded a selection")
        code, text = self.boot(runner=runner_for(ETH0))
        self.assertEqual(code, 0, text)
        self.assertIn("network status: auto-selected", text)
        self.assertEqual(self.listener_addresses(), [V4])

    # --- 5. ambiguous first boot: closed until the operator selects ----------------------

    def test_an_ambiguous_first_boot_stays_closed_until_the_operator_selects(self):
        self.marker()
        code, text = self.boot(runner=runner_for(ETH0, ETH1))
        self.assertEqual(code, 1, text)
        self.assertIn("network status: operator-required", text)
        self.assertIn("candidate interfaces: eth0, eth1", text)
        self.assertFalse((self.runtime / installation.LISTENER_FILE).exists(),
                         "an ambiguous boot published a listener")
        record = json.loads((self.control / "approvals.json").read_text(encoding="utf-8"))
        self.assertEqual(record["selection"], "operator-required")
        code, text = self.boot("select", ["eth1"], runner=runner_for(ETH0, ETH1))
        self.assertEqual(code, 0, text)
        self.assertIn("network status: approved", text)
        self.assertIn("usable link: https://" + LAN_V4, text)
        self.search_root_fingerprint(text)
        self.assertEqual(self.listener_addresses(), [LAN_V4],
                         "the selection approved more than the named interface")

    def test_a_selection_naming_an_unknown_interface_fails_closed(self):
        self.marker()
        code, text = self.boot("select", ["eth9"], runner=runner_for(ETH0, ETH1))
        self.assertEqual(code, 1, text)
        self.assertIn("not eligible candidates: eth9", text)
        self.assertFalse((self.runtime / installation.LISTENER_FILE).exists())

    # --- 6. the operator lock serializes preparations -------------------------------------

    def test_the_operator_lock_serializes_a_concurrent_preparation(self):
        self.marker()
        held = maintenance.FileLock.acquire(self.control / service_boot.LOCK_FILE, "exclusive")
        self.assertIsNotNone(held, "the boot lock could not be opened")
        try:
            code, text = self.boot(runner=runner_for(ETH0), lock_timeout=0.2)
            self.assertEqual(code, 1, text)
            self.assertIn("already holds the lock", text)
        finally:
            held.release()
        code, text = self.boot(runner=runner_for(ETH0))
        self.assertEqual(code, 0, text)
        self.assertEqual(self.listener_addresses(), [V4])

    # --- 7. the command line: root-only, usage, fixed paths -------------------------------

    def search_root_fingerprint(self, text):
        match = HEX64.search(text)
        self.assertIsNotNone(match, "the report printed no public root fingerprint: " + text)

    def test_the_command_line_refuses_usage_and_nonroot_and_names_only_fixed_paths(self):
        source = (NATIVE / "service_boot.py").read_text(encoding="utf-8")
        for fixed in ('PROFILE = "/etc/books/installation.json"', 'CONTROL_DIR = "/var/lib/books-network"',
                      'RUNTIME_DIR = "/run/books-network"', 'CA_DIR = "/var/lib/books-ca"'):
            self.assertIn(fixed, source, "service_boot.py does not hardcode " + fixed)
        self.assertNotIn("os.environ", source, "service_boot.py reads an environment override")
        refused = subprocess.run([sys.executable, str(NATIVE / "service_boot.py")],
                                 capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        combined = refused.stdout + refused.stderr
        if POSIX and os.geteuid() != 0:
            self.assertIn("only as root", combined)
        else:
            self.assertIn("usage:", combined)
        select_without_interface = subprocess.run(
            [sys.executable, str(NATIVE / "service_boot.py"), "select"],
            capture_output=True, text=True, timeout=120, cwd=str(ROOT))
        self.assertEqual(select_without_interface.returncode, 1)
        self.assertIn("usage:" if not (POSIX and os.geteuid() != 0) else "only as root",
                      select_without_interface.stdout + select_without_interface.stderr)

    # --- 8. the unit and the native kit ---------------------------------------------------

    def test_the_unit_wires_the_root_preparation_and_the_privilege_floor(self):
        unit = (NATIVE / "books.service").read_text(encoding="utf-8")
        self.assertIn("ExecStartPre=+/usr/bin/python3.12 -I -B -S /opt/books/service_boot.py prepare",
                      unit, "books.service has no fixed-path root ExecStartPre")
        self.assertIn("ExecStart=/usr/bin/python3.12 -I -B -S /opt/books/server.py start", unit)
        self.assertIn("RestartSec=10s", unit, "the delayed-DHCP restart interval changed")
        self.assertIn("User=books", unit)
        self.assertIn("AmbientCapabilities=CAP_NET_BIND_SERVICE", unit)
        self.assertIn("CapabilityBoundingSet=CAP_NET_BIND_SERVICE", unit)
        self.assertIn("NoNewPrivileges=yes", unit)
        self.assertNotIn("/bin/sh", unit, "the startup wiring runs through a shell")

    def test_the_native_kit_packages_the_boot_modules_and_guards_the_paths(self):
        source = (NATIVE / "build.py").read_text(encoding="utf-8")
        self.assertIn("network_boot.py", build.LAUNCHER)
        self.assertIn("service_boot.py", build.LAUNCHER)
        for name in ("network_boot.py", "service_boot.py"):
            self.assertIn('"' + name + '"', source, "build.py does not package " + name)
        for target in ("ubuntu-24.04", "ubuntu-26.04"):
            texts = control_texts(build.TARGETS[target])
            self.assertIn("iproute2", texts["control"], "the " + target + " kit does not name iproute2")
            self.assertIn("/var/lib/books-ca /var/lib/books-network", texts["preinst"],
                          "the fresh-install guard does not protect the CA and control paths")
        rendered = build.unit_bytes("books.service", build.TARGETS["ubuntu-26.04"])
        self.assertIn(b"ExecStartPre=+/usr/bin/python3.14 -I -B -S /opt/books/service_boot.py prepare",
                      rendered, "the 26.04 unit did not render the preparation line")
        self.assertNotIn(b"python3.12", rendered)
        retained = build.unit_bytes("books.service", build.TARGETS["ubuntu-24.04"])
        self.assertIn(b"ExecStartPre=+/usr/bin/python3.12 -I -B -S /opt/books/service_boot.py prepare",
                      retained)

    # --- 9. the sanitized console notice (M12-008) ---------------------------------------

    def test_a_dual_stack_preparation_notices_the_console_once_with_canonical_fields(self):
        self.marker()
        notices = []
        code, text = self.boot(runner=runner_for(ETH0_DUAL), console_writer=notices.append)
        self.assertEqual(code, 0, text)
        self.assertEqual(len(notices), 1, "the preparation wrote more than one console notice")
        lines = notices[0]
        self.assertEqual(lines[0], service_boot.CONSOLE_LABEL)
        self.assertNotIn("ready", "\n".join(lines), "the console notice claimed server readiness")
        match = re.fullmatch(r"public root SHA-256: ([0-9a-f]{64})", lines[1])
        self.assertIsNotNone(match, "the console notice lacked a valid root fingerprint: " + repr(lines))
        self.assertIn("usable link: https://" + V4 + ":443/", lines)
        self.assertIn("usable link: https://[" + V6 + "]:443/", lines)
        joined = "\n".join(lines)
        self.assertNotIn("Compare this fingerprint", joined, "the trust guidance reached the console")
        self.assertNotIn("network status:", joined, "a status field reached the console")
        self.assertIn("network status: auto-selected", text, "the journal report changed")
        self.assertIn("usable link: https://[" + V6 + "]:443/", text, "the journal lost the IPv6 link")
        self.search_root_fingerprint(text)
        self.assertIn("Compare this fingerprint", text, "the journal lost the trust instruction")

    def test_malicious_status_fields_never_reach_console_lines(self):
        status = {"status": "auto-selected", "guidance": "raw guidance", "candidates": ["eth0"],
                  "links": [GOOD_LINK]}
        expected = (service_boot.CONSOLE_LABEL, "public root SHA-256: " + "a" * 64,
                    "usable link: " + GOOD_LINK)
        for bad in ("https://8.8.8.8:443/", "https://books.example/", "http://192.168.1.10:443/",
                    "https://192.168.1.10:8443/", "https://operator@192.168.1.10:443/",
                    "https://192.168.1.10:443/../escape", "https://192.168.1.10:443/?next=/x",
                    "https://192.168.1.10:443/#frag", "https://[fd00::1234/", "javascript:alert(1)",
                    "https://127.0.0.1/", "https://[fd00::1%eth0]/", "https://[fe80::1]/",
                    "https://[::]/", "https://169.254.1.1/", "https://192.0.2.1/",
                    "https://192.168.1.10:443/\nSPAM", "", 42, None):
            lines = service_boot._console_lines(dict(status, links=[GOOD_LINK, bad]), "a" * 64)
            self.assertEqual(lines, expected, "the console accepted a bad link: " + repr(bad))
        for bad_fingerprint in ("", "not-a-fingerprint", "A" * 64, "a" * 64 + "\nSPAM", None, 42):
            self.assertEqual(service_boot._console_lines(status, bad_fingerprint), (),
                             "the console accepted a bad fingerprint: " + repr(bad_fingerprint))
        for kind in ("waiting", "closed", "operator-required", "await-approval", "proxy"):
            self.assertEqual(service_boot._console_lines(dict(status, status=kind), "a" * 64), (),
                             "the console spoke for status: " + kind)
        self.assertEqual(service_boot._console_lines(dict(status, links=[]), "a" * 64), (),
                         "the console spoke without a usable link")

    def test_console_links_are_canonicalized_before_writing(self):
        lines = service_boot._console_lines({"status": "approved",
                                             "links": ["https://192.168.1.10",
                                                       "https://[FD00:0::1234]:443/"]}, "a" * 64)
        self.assertEqual(lines[2:], ("usable link: https://192.168.1.10:443/",
                                     "usable link: https://[fd00::1234]:443/"))

    def test_an_absent_or_non_device_console_path_stays_silent(self):
        self.assertFalse(service_boot._console_notice(("notice",), device=str(self.root / "no-console")))
        lookalike = self.write(self.root / "console-lookalike", "", 0o600)
        self.assertFalse(service_boot._console_notice(("notice",), device=str(lookalike)))
        self.assertEqual(lookalike.read_text(encoding="utf-8"), "", "a non-device console path was written")

    def test_the_console_writer_opens_the_device_and_writes_only_the_notice(self):
        captured = self.write(self.root / "captured-console", "", 0o600)
        opened = []
        original_open = service_boot._open_console_device
        original_is = service_boot._is_console_device
        def fake_open(device):
            opened.append(device)
            return os.open(str(captured), os.O_WRONLY)
        service_boot._open_console_device = fake_open
        service_boot._is_console_device = lambda fd: True
        try:
            self.assertTrue(service_boot._console_notice(("books network prepared",)))
        finally:
            service_boot._open_console_device = original_open
            service_boot._is_console_device = original_is
        self.assertEqual(opened, [service_boot.CONSOLE_DEVICE])
        self.assertEqual(captured.read_text(encoding="utf-8"), "books network prepared\n")

    def test_proxy_and_unserved_preparations_never_write_the_console(self):
        notices = []
        self.write(self.profile_path, json.dumps(legacy_profile(), indent=2), 0o600)
        code, text = self.boot(console_writer=notices.append)
        self.assertEqual(code, 0, text)
        self.assertEqual(notices, [], "a proxy boot wrote to the console")
        self.write(self.profile_path, json.dumps(self.profile(), indent=2), 0o600)
        self.marker()
        code, text = self.boot(runner=runner_for(), console_writer=notices.append)
        self.assertEqual(code, 1, text)
        self.assertIn("waiting", text)
        code, text = self.boot(runner=runner_for(ETH0, ETH1), console_writer=notices.append)
        self.assertEqual(code, 1, text)
        self.assertIn("operator-required", text)
        code, text = self.boot("select", ["eth1"], runner=runner_for(ETH0, ETH1),
                               console_writer=notices.append)
        self.assertEqual(code, 0, text)
        self.assertEqual(notices, [], "a waiting, ambiguous or select boot wrote to the console")

    def test_a_failing_console_writer_never_changes_the_boot_result(self):
        self.marker()
        def failing(lines):
            raise OSError(5, "Input/output error")
        code, text = self.boot(runner=runner_for(ETH0), console_writer=failing)
        self.assertEqual(code, 0, text)
        self.assertIn("network status: auto-selected", text)

    @unittest.skipIf(POSIX and os.geteuid() != 0, "main refuses nonroot operator runs")
    def test_main_opts_into_the_console_writer_and_boot_defaults_to_silence(self):
        seen = []
        original = service_boot.boot
        def fake(command, interfaces=(), **kwargs):
            seen.append(kwargs.get("console_writer"))
            return 0
        service_boot.boot = fake
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(service_boot.main(["prepare"]), 0)
        finally:
            service_boot.boot = original
        self.assertIs(seen[0], service_boot._console_notice)
        self.assertIsNone(inspect.signature(service_boot.boot).parameters["console_writer"].default)


if __name__ == "__main__":
    unittest.main()
