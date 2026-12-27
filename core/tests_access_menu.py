"""M12-009/010. Operator-only exceptions and discovery scope."""
import json
import os
from unittest import skipUnless
from unittest.mock import Mock, patch

from core.tests_m12_network_boot import (Fixture, ETH0_DUAL, ETH1, V4, V6,
                                         ETH0_MOVED, MOVED_V4)
import access_menu
import books_admin
import discovery
import installation
import network_boot


class AccessTests(Fixture):
    @skipUnless(os.name == "posix", "Protected HTTP configuration requires POSIX ownership and modes")
    def test_config_and_tui_require_explicit_acknowledgement_for_this_installation(self):
        path = self.profile_path
        flag = path.with_name(installation.HTTP_FILE)
        profile = installation.load_profile(path)
        def enabled():
            return installation.expert_http(path, profile, owner=path.stat().st_uid)
        self.assertFalse(enabled())
        self.assertFalse(access_menu.expert(path, profile, lambda _: "yes"))
        self.assertFalse(enabled())
        self.assertTrue(access_menu.expert(path, profile, lambda _: installation.HTTP_ACK))
        self.assertTrue(enabled())
        self.assertTrue(access_menu.expert(path, profile, lambda _: "y"))
        self.assertFalse(enabled())
        for contents in [{}, {"acknowledgement": "yes", "installation_id": profile["installation_id"]},
                         {"acknowledgement": installation.HTTP_ACK, "installation_id": "0"*32}]:
            flag.write_text(json.dumps(contents))
            with self.assertRaises(installation.InstallationError):
                enabled()
        flag.write_text(json.dumps(dict(installation_id=profile["installation_id"],
                                        acknowledgement=installation.HTTP_ACK)))
        self.assertTrue(enabled())
        with self.assertRaises(installation.InstallationError):
            installation.expert_http(path, dict(profile, mode="proxy"), owner=path.stat().st_uid)

    @patch.object(books_admin.os, "geteuid", return_value=0, create=True)
    def test_no_cli_setting(self, uid):
        with self.assertRaises(SystemExit):
            books_admin.main(["access", "http", "enable"])

    def test_optional_discovery_tracks_enabled_approved_addresses_only(self):
        self.marker()
        name = "books.local"
        def entries():
            return discovery.plan(self.profile_path, self.runtime, lambda iface: {"eth0": 5}[iface])
        self.prepare(ETH0_DUAL, host=name)
        self.assertEqual(entries(), ((5, 0, name, V4), (5, 1, name, V6)))
        self.prepare(ETH0_DUAL, ETH1, host=name, ipv6=False)
        self.assertEqual(entries(), ((5, 0, name, V4),))
        self.prepare(ETH0_MOVED, ETH1, host=name)
        self.assertEqual(entries(), ((5, 0, name, MOVED_V4),))
        group = Mock()
        group.Commit.side_effect = RuntimeError("name taken")
        before = self.listener()
        with self.assertRaises(RuntimeError):
            discovery.publish(group, entries())
        group.AddAddress.assert_called_once_with(5, 0, 16, name, MOVED_V4)
        self.assertEqual(self.listener(), before)
        self.prepare(ETH1, host=name)
        self.assertEqual(entries(), ())
        self.prepare(ETH0_DUAL, host="books.home.arpa")
        self.assertEqual(entries(), ())
        self.prepared_profile(mode="proxy", host=name, proxy="127.0.0.1")
        self.assertEqual(entries(), ())

    def test_discovery_write_failure_keeps_ip_access(self):
        self.marker()
        write = network_boot._atomic_write
        def refuse_discovery(path, *args, **kwargs):
            if path.name == "discovery.json":
                raise OSError("Unavailable")
            return write(path, *args, **kwargs)
        with patch.object(network_boot, "_atomic_write", side_effect=refuse_discovery):
            status = self.prepare(ETH0_DUAL, host="books.local")
        self.assertEqual(status["status"], "auto-selected")
        self.assertEqual(self.listener()["addresses"], [V4, V6])
        self.assertEqual(discovery.plan(self.profile_path, self.runtime), ())
