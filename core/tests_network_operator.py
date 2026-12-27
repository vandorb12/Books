"""Shared operator and browser rules. No actual socket or privileged action."""
import contextlib
from datetime import timedelta
import io
import json
from unittest.mock import Mock, patch

from core.tests_m12_network_boot import (Fixture, NOW, ETH0, ETH1, V4, SUBNET, LAN_SUBNET,
                                         runner_for)
import books_admin
import network_operator as ops


class OperatorTests(Fixture):
    def setUp(self):
        super().setUp()
        self.boot()
        self.paths = dict(control=self.control, runtime=self.runtime, profile_path=self.profile_path,
                          runner=runner_for(ETH0, ETH1), now=NOW)
        self.origin = dict(local=V4, peer="192.168.1.15")
        self.pair = dict(interface="eth1", subnet=LAN_SUBNET)

    def call(self, action="status", web=False, **fields):
        request = {**(self.origin if web else {}), **fields, "action": action}
        return ops.decide(request, web=web, **self.paths)

    def change(self, action, **kwargs):
        return self.call(action, revision=self.call()["revision"], **kwargs)

    def test_personal_web_can_only_act_on_one_current_pending_route(self):
        view = self.call(web=True)
        self.assertTrue(view["web"])
        self.assertEqual(view["pending"], [self.pair])
        for fields in (dict(local="10.0.0.5"), dict(peer="10.0.0.7"), dict(peer="127.0.0.1"),
                       dict(ignore="extra")):
            with self.assertRaises(ValueError):
                self.call(web=True, **fields)
        for key in ("web", "policy", "HTTP", "review-restore", "revoke"):
            with self.assertRaises(ValueError):
                self.call(key, web=True)
        self.call("approve", web=True, revision=view["revision"], **self.pair)
        with self.assertRaisesRegex(ValueError, "changed"):
            self.call("deny", revision=view["revision"], **self.pair)
        self.assertIn(self.pair, self.call()["approved"])

    def test_operator_revocation_wins_over_web_form_even_after_regrant(self):
        revision = self.call(web=True)["revision"]
        self.change("web", value="off")
        with self.assertRaisesRegex(ValueError, "disabled"):
            self.call("approve", web=True, revision=revision, **self.pair)
        self.change("web", value="on")
        with self.assertRaisesRegex(ValueError, "changed"):
            self.call("approve", web=True, revision=revision, **self.pair)
        self.change("policy", value="managed")
        self.assertEqual(self.call(web=True), {"policy": "managed", "web": False})
        self.change("web", value="on")
        self.assertTrue(self.call(web=True)["web"])

    def test_denied_routes_are_hidden_until_explicit_reconsideration(self):
        self.change("deny", web=True, **self.pair)
        self.assertFalse(self.call()["pending"])
        self.assertEqual(self.prepare(ETH0, ETH1)["pending"], [])
        self.change("reconsider", **self.pair)
        self.change("approve", **self.pair)
        self.change("revoke", **self.pair)
        self.assertEqual(self.call()["denied"], [self.pair])
        self.assertEqual(self.call()["history"][-1]["reason"], "revoked")

    def test_expiry_and_lost_route_recovery(self):
        self.change("absence", value="7")
        with self.assertRaises(ValueError):
            self.change("absence", value="90")
        self.paths.update(runner=runner_for(ETH1), now=NOW + timedelta(days=6))
        self.assertIn("expires", self.call()["missing"][0])
        self.paths.update(now=NOW + timedelta(days=7))
        self.assertFalse(self.call()["approved"])
        with self.assertRaises(ValueError):
            self.call(web=True)
        self.change("approve", **self.pair)
        self.assertEqual(self.call()["approved"], [self.pair])
        self.assertEqual(self.call()["history"][0]["reason"], "expired")

    def test_restored_routes_require_console_reapproval(self):
        self.change("review-restore", value="ISOLATED")
        self.assertFalse(self.call()["web"])
        self.assertFalse(self.call()["approved"])
        self.assertEqual(self.prepare(ETH0)["status"], "await-approval")
        self.change("approve", interface="eth0", subnet=SUBNET)
        self.assertEqual(self.prepare(ETH0)["status"], "approved")

    def test_rewind_cannot_resume_previously_revoked_vpn_after_isolation_review(self):
        # A whole-guest rewind can lose the later revocation. The manual requires
        # isolation, then review-restore before any interface is reconnected.
        self.change("approve", **self.pair)
        record = self.control / ops.boot.APPROVALS_FILE
        earlier = record.read_bytes()
        self.change("revoke", **self.pair)
        self.assertEqual(self.prepare(ETH0, ETH1)["pending"], [])
        self.assertEqual(self.call()["denied"], [self.pair])
        record.write_bytes(earlier)
        self.paths.update(now=NOW + timedelta(days=2))
        self.assertIn(self.pair, self.call()["approved"])
        self.change("review-restore", value="ISOLATED")
        self.assertEqual(self.prepare(ETH0, ETH1, now=self.paths["now"])["status"], "await-approval")
        self.change("approve", interface="eth0", subnet=SUBNET)
        self.prepare(ETH0, ETH1, now=self.paths["now"])
        self.assertEqual(self.listener()["addresses"], [V4])
        self.assertEqual(self.call()["pending"], [self.pair])
        self.assertFalse(self.call()["web"])

    def test_menu_and_command_share_state(self):
        decide = lambda request: ops.decide(request, **self.paths)
        with contextlib.redirect_stdout(io.StringIO()):
            books_admin.network_command(["deny", "eth1", LAN_SUBNET], decide=decide)
            self.assertEqual(self.call()["denied"], [self.pair])
            books_admin.network_command([], decide=decide, prompt=Mock(side_effect=["2", "y", ""]))
            self.assertEqual(self.call()["pending"], [self.pair])

    @patch.object(books_admin.subprocess, "run")
    def test_revoke_stops_active_listener_before_commit(self, run):
        events = []
        def systemctl(argv, **kwargs):
            events.append(argv[1])
            return Mock(stdout="active")
        run.side_effect = systemctl
        def decide(request):
            events.append(request["action"])
            return ops.decide(request, **self.paths)
        with contextlib.redirect_stdout(io.StringIO()):
            books_admin.network_command(["revoke", "eth0", SUBNET], decide=decide)
        self.assertEqual(events, ["status", "show", "stop", "revoke", "--no-block"])
        self.assertFalse(self.call()["approved"])

    def test_socket_limits_input(self):
        for data in (b"{}", b"x"*3000 + b"\n", b"[]\n", b'{"action":"web"}\n'):
            writer = io.BytesIO()
            ops.handle_socket(io.BytesIO(data), writer)
            self.assertIn("error", json.loads(writer.getvalue()))
