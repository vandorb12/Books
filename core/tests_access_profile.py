"""M12-010 offline access-profile editor (deploy/native/access_profile.change).

Synthetic disposable material only. Every profile is written into a temporary
directory and removed with it; no real installation.json, book storage or runtime
path is read or written. Nothing here starts a service, binds a socket or restarts
anything: the live IPv4 probe is an injected callback and the restart, service
stop, locks and first-boot markers stay outside the module (Codex owns them).

Contract: DEC-NET-001 (the proxy profile stays valid, the owner may disable IPv6 on
the built-in listener, guest network configuration is left alone), DEC-NET-003 (an
address change stays inside the approved private network) and DEC-NET-009 (downtime
and recovery review, deliberately not attempted by this offline editor).

Other slices, deliberately not tested here: the console menu and its authentication,
the probe itself, the restart and the browser-side pending approval (M12-010 console).
"""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))

import installation  # noqa: E402
import access_profile  # noqa: E402
from access_profile import AccessProfileError  # noqa: E402
from core.tests_m12_001 import synthetic_profile  # noqa: E402

POSIX = os.name == "posix"
PROFILE_NAME = "installation.json"
CANDIDATE_NAME = PROFILE_NAME + ".tmp"
HOST = "books.internal.example"
PROXY = "10.0.0.3"


class ProfileEditorCase(unittest.TestCase):
    def setUp(self):
        self._temp = tempfile.TemporaryDirectory()
        self.addCleanup(self._temp.cleanup)
        self.directory = Path(self._temp.name)
        if POSIX:
            os.chmod(self.directory, 0o700)

    def write_profile(self, **changes):
        profile = synthetic_profile(**changes)
        path = self.directory / PROFILE_NAME
        path.write_text(json.dumps(profile), encoding="utf-8")
        if POSIX:
            os.chmod(path, 0o600)
        return path

    def builtin_profile(self, **changes):
        changes.setdefault("mode", "builtin")
        changes.setdefault("proxy", "")
        return self.write_profile(**changes)

    def raw(self):
        return json.loads((self.directory / PROFILE_NAME).read_text(encoding="utf-8"))

    def raw_bytes(self):
        return (self.directory / PROFILE_NAME).read_bytes()

    def assert_no_candidate(self):
        self.assertFalse((self.directory / CANDIDATE_NAME).exists())


class SwitchTests(ProfileEditorCase):
    def test_proxy_to_builtin(self):
        path = self.write_profile()
        result = access_profile.change(path, mode="builtin", host=HOST, ipv6=True)
        self.assertEqual(result["mode"], "builtin")
        self.assertEqual(result["proxy"], "")
        self.assertEqual(result["host"], HOST)
        self.assertTrue(result["ipv6"])
        self.assertEqual(result, installation.load_profile(path))
        self.assert_no_candidate()

    def test_builtin_to_proxy(self):
        path = self.builtin_profile(host=HOST)
        result = access_profile.change(path, mode="proxy", host=HOST, proxy=PROXY)
        self.assertEqual(result["mode"], "proxy")
        self.assertEqual(result["proxy"], PROXY)
        self.assertEqual(result["host"], HOST)
        self.assertEqual(result, installation.load_profile(path))
        self.assert_no_candidate()

    def test_host_change(self):
        path = self.write_profile()
        result = access_profile.change(path, mode="proxy", host="desk.internal.example",
                                       proxy=PROXY)
        self.assertEqual(result["host"], "desk.internal.example")
        self.assertEqual(self.raw()["host"], "desk.internal.example")

    def test_builtin_empty_host_allowed(self):
        path = self.builtin_profile(host="")
        result = access_profile.change(path, mode="builtin", host="", ipv6=True)
        self.assertEqual(result["host"], "")

    def test_ipv6_enable_builtin_needs_no_check(self):
        path = self.builtin_profile(host=HOST, ipv6=False)
        result = access_profile.change(path, mode="builtin", host=HOST, ipv6=True)
        self.assertTrue(result["ipv6"])

    def test_ipv6_disable_proxy_needs_no_check(self):
        path = self.write_profile()
        result = access_profile.change(path, mode="proxy", host=HOST, proxy=PROXY, ipv6=False)
        self.assertFalse(result["ipv6"])


class IdentityPreservationTests(ProfileEditorCase):
    def test_identity_and_secret_fields_survive(self):
        path = self.write_profile(policy="managed", audit_note="keep-me")
        expected = {key: self.raw()[key] for key in
                    ("installation_id", "bootstrap", "pairing", "release", "policy", "audit_note")}
        access_profile.change(path, mode="builtin", host=HOST, ipv6=True)
        after = self.raw()
        for key, value in expected.items():
            self.assertEqual(after[key], value)
        # The four edited fields changed; every other field is byte-identical.
        self.assertEqual(after["mode"], "builtin")
        self.assertEqual(after["proxy"], "")

    def test_unknown_secret_field_preserved(self):
        before = self.write_profile(future_secret="deadbeef")
        access_profile.change(before, mode="proxy", host=HOST, proxy=PROXY)
        self.assertEqual(self.raw()["future_secret"], "deadbeef")


class IPv6CheckTests(ProfileEditorCase):
    def test_disable_builtin_without_check_refused(self):
        path = self.builtin_profile(host=HOST)
        with self.assertRaises(ValueError):
            access_profile.change(path, mode="builtin", host=HOST, ipv6=False)
        self.assertTrue(installation.load_profile(path)["ipv6"])
        self.assert_no_candidate()

    def test_disable_builtin_failed_check_refused(self):
        path = self.builtin_profile(host=HOST)
        with self.assertRaises(ValueError):
            access_profile.change(path, mode="builtin", host=HOST, ipv6=False,
                                  check_ipv4=lambda: False)
        self.assertTrue(installation.load_profile(path)["ipv6"])
        self.assert_no_candidate()

    def test_disable_builtin_with_confirmed_ipv4(self):
        path = self.builtin_profile(host=HOST)
        result = access_profile.change(path, mode="builtin", host=HOST, ipv6=False,
                                       check_ipv4=lambda: True)
        self.assertFalse(result["ipv6"])
        self.assertFalse(installation.load_profile(path)["ipv6"])


class InvalidValueTests(ProfileEditorCase):
    def assert_refused(self, **kwargs):
        before = self.raw_bytes()
        with self.assertRaises(AccessProfileError):
            access_profile.change(self.directory / PROFILE_NAME, **kwargs)
        self.assertEqual(self.raw_bytes(), before)
        self.assert_no_candidate()

    def test_localhost(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host="localhost", proxy=PROXY)

    def test_host_is_ip(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host="192.168.1.10", proxy=PROXY)

    def test_empty_label(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host="books..internal", proxy=PROXY)

    def test_overlong_label(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host="a" * 64 + ".example", proxy=PROXY)

    def test_bad_character(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host="books_internal", proxy=PROXY)

    def test_not_dotted(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host="books", proxy=PROXY)

    def test_proxy_must_be_private(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host=HOST, proxy="8.8.8.8")

    def test_proxy_must_be_ipv4(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host=HOST, proxy="proxy.internal")

    def test_proxy_must_be_ipv4_not_v6(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host=HOST, proxy="fd00::1")

    def test_builtin_rejects_proxy(self):
        self.builtin_profile(host=HOST)
        self.assert_refused(mode="builtin", host=HOST, proxy=PROXY)

    def test_proxy_requires_host(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host="", proxy=PROXY)

    def test_ipv6_must_be_boolean(self):
        self.write_profile()
        self.assert_refused(mode="proxy", host=HOST, proxy=PROXY, ipv6=1)

    def test_unknown_mode(self):
        self.write_profile()
        self.assert_refused(mode="http", host=HOST, proxy=PROXY)

    def test_missing_identity_refused(self):
        self.write_profile(installation_id="", bootstrap="")
        self.assert_refused(mode="builtin", host=HOST, ipv6=True)


class FaultRollbackTests(ProfileEditorCase):
    def test_candidate_validation_failure_rolls_back(self):
        path = self.write_profile()
        before = self.raw_bytes()
        real = installation.load_profile

        def fake(candidate_path):
            if str(candidate_path).endswith(CANDIDATE_NAME):
                raise installation.InstallationError("synthetic invalid candidate")
            return real(candidate_path)

        with patch.object(installation, "load_profile", side_effect=fake):
            with self.assertRaises(AccessProfileError):
                access_profile.change(path, mode="builtin", host=HOST, ipv6=True)
        self.assertEqual(self.raw_bytes(), before)
        self.assert_no_candidate()

    def test_replace_failure_rolls_back(self):
        path = self.write_profile()
        before = self.raw_bytes()
        with patch("access_profile.os.replace", side_effect=OSError("synthetic write failure")):
            with self.assertRaises(AccessProfileError):
                access_profile.change(path, mode="builtin", host=HOST, ipv6=True)
        self.assertEqual(self.raw_bytes(), before)
        self.assert_no_candidate()


class PathSafetyTests(ProfileEditorCase):
    @unittest.skipUnless(POSIX, "symlink refusal is exercised on the POSIX deployment")
    def test_symlink_profile_refused(self):
        real = self.write_profile()
        link = self.directory / "installed.json"
        os.symlink(real, link)
        with self.assertRaises(AccessProfileError):
            access_profile.change(link, mode="builtin", host=HOST, ipv6=True)
        self.assert_no_candidate()

    @unittest.skipUnless(POSIX, "symlink refusal is exercised on the POSIX deployment")
    def test_ancestor_symlink_refused(self):
        real_dir = self.directory / "real"
        real_dir.mkdir(mode=0o700)
        profile = synthetic_profile()
        (real_dir / PROFILE_NAME).write_text(json.dumps(profile), encoding="utf-8")
        os.chmod(real_dir / PROFILE_NAME, 0o600)
        link_dir = self.directory / "link"
        os.symlink(real_dir, link_dir)
        with self.assertRaises(AccessProfileError):
            access_profile.change(link_dir / PROFILE_NAME, mode="builtin", host=HOST, ipv6=True)
        self.assert_no_candidate()

    @unittest.skipUnless(POSIX, "permission model is POSIX-only")
    def test_group_writable_profile_refused(self):
        path = self.write_profile()
        os.chmod(path, 0o664)
        with self.assertRaises(AccessProfileError):
            access_profile.change(path, mode="builtin", host=HOST, ipv6=True)
        self.assert_no_candidate()

    @unittest.skipUnless(POSIX, "permission model is POSIX-only")
    def test_writable_parent_refused(self):
        path = self.write_profile()
        os.chmod(self.directory, 0o777)
        with self.assertRaises(AccessProfileError):
            access_profile.change(path, mode="builtin", host=HOST, ipv6=True)
        self.assert_no_candidate()

    @unittest.skipUnless(POSIX, "owner model is POSIX-only")
    def test_foreign_owner_refused(self):
        path = self.write_profile()
        with patch("access_profile.os.geteuid", return_value=os.getuid() + 1):
            with self.assertRaises(AccessProfileError):
                access_profile.change(path, mode="builtin", host=HOST, ipv6=True)
        self.assert_no_candidate()


if __name__ == "__main__":
    unittest.main()
