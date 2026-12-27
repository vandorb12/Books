"""Private synthetic network history for M12-009, DEC-NET-003."""
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import Mock

from deploy.native import network_events as events


class NetworkHistoryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.approved = [{"interface": "lan", "subnet": "10.1.2.0/24"}]
        self.status = {"status": "approved", "links": ["https://10.1.2.5:443/"],
                       "guidance": "unrelated detail"}

    def record(self, signals, action="refresh"):
        return events.record(self.directory, "fixture", self.status, self.approved,
                             signals=signals, actor="operator", action=action)

    def rows(self):
        db = sqlite3.connect(self.directory / "events.sqlite3")
        try:
            return db.execute("SELECT actor,action,snapshot,warnings FROM event ORDER BY id").fetchall()
        finally:
            db.close()

    def test_advisory_changes_do_not_grant_access_or_copy_unrelated_fields(self):
        routes = Mock(return_value=[{"dev": "lan", "gateway": "10.1.2.1"},
                                    {"dev": "vpn", "gateway": "10.0.0.1"}])
        first = events.observe({"lan"}, routes=routes, server=lambda name: "10.1.2.2", ipv6=False)
        routes.assert_called_once_with("-4")
        self.assertEqual(first, {"lan/gateway-4": ["10.1.2.1"], "lan/dhcp": ["10.1.2.2"]})
        self.assertEqual(self.record(first, "prepare"), [])
        self.assertEqual(self.record(first), [])
        unknown = events.observe({"lan"}, routes=Mock(side_effect=OSError),
                                 server=Mock(side_effect=OSError))
        self.assertEqual(self.record(unknown), [])
        self.assertEqual(len(self.rows()), 1)
        changed = {"lan/gateway-4": ["10.1.2.10"], "lan/dhcp": ["10.1.2.12"]}
        self.assertEqual(self.record(changed), ["lan/dhcp", "lan/gateway-4"])
        self.assertEqual(self.record(changed), [])
        self.assertEqual(len(self.rows()), 2)
        self.assertNotIn("unrelated detail", str(self.rows()))
        self.assertEqual(json.loads(self.rows()[1][2])["approved"], [["lan", "10.1.2.0/24"]])

    def test_route_changes_and_decisions_remain_distinct(self):
        self.record({})
        self.status["pending"] = [{"interface": "vpn", "subnet": "10.1.2.0/24"}]
        self.record({})
        self.status["links"] = ["https://10.1.2.6:443/"]
        self.record({})
        self.record({}, "select")
        self.assertEqual(len(self.rows()), 4)
        self.assertEqual(self.rows()[-1][:2], ("operator", "select"))
        with self.assertRaises(ValueError):
            events.record(self.directory, "other", self.status, self.approved, signals={},
                          actor="operator", action="select")
