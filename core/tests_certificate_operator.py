"""DEC-NET-010 operator integration on a disposable installation."""
import contextlib
import io
import os
from unittest.mock import Mock

from core.tests_m12_network_boot import Fixture, ETH0
import books_admin
import ca_recovery
import issuer


class CertificateOperatorTests(Fixture):
    def setUp(self):
        super().setUp()
        self.boot()
        self.pin = self.approvals()["ca_sha256"]
        self.secret = "Synthetic recovery 4318 for testing only!"
        self.stopped = Mock()
        self.log = io.StringIO()
        self.old = self.root / "archived"

    def run_ca(self, command, name="lab", **kwargs):
        settings = dict(profile_path=self.profile_path, control=self.control, ca=self.ca,
                        runtime=self.runtime, secret=lambda _: self.secret, stopped=self.stopped,
                        prompt=lambda text: "REPLACE ROOT" if "REPLACE ROOT" in text else self.pin)
        with contextlib.redirect_stdout(self.log):
            return books_admin.certificate(command, name, **{**settings, **kwargs})

    def test_loss_and_restore_preserve_the_root_and_force_new_leaf(self):
        self.assertEqual(self.run_ca("ca-export"), self.pin)
        self.ca.rename(self.old)
        self.assertEqual(self.run_ca("ca-check"), self.pin)
        with self.assertRaises(ca_recovery.RecoveryError):
            self.run_ca("ca-restore", secret=lambda _: self.secret + "wrong")
        self.assertFalse(self.ca.exists())
        self.assertEqual(self.run_ca("ca-restore"), self.pin)
        self.assertIsNone(self.listener())
        self.assertEqual(self.prepare(ETH0)["status"], "approved")
        self.assertEqual((self.ca / issuer.CA_CERT).read_bytes(),
                         (self.old / issuer.CA_CERT).read_bytes())
        self.assertNotIn(self.secret, self.log.getvalue())

    def test_explicit_replacement_needs_no_package_and_preserves_approvals(self):
        before = self.approvals()["approvals"]
        self.ca.rename(self.old)
        with self.assertRaises(ValueError):
            self.run_ca("ca-replace", None, prompt=lambda _: self.pin)
        self.assertFalse(self.ca.exists())
        pin = self.run_ca("ca-replace", None, secret=Mock(side_effect=AssertionError))
        self.assertNotEqual(pin, self.pin)
        self.assertEqual(self.approvals()["ca_sha256"], pin)
        self.assertEqual(self.approvals()["approvals"], before)
        self.assertEqual(self.prepare(ETH0)["status"], "approved")
        self.assertIn("every device", self.log.getvalue())

    def test_refuse_existing_authority_wrong_pin_and_live_service(self):
        with self.assertRaisesRegex(ValueError, "overwrite"):
            self.run_ca("ca-replace", None)
        self.ca.rename(self.old)
        with self.assertRaisesRegex(ValueError, "fingerprint differs"):
            self.run_ca("ca-restore", prompt=lambda _: "0" * 64)
        with self.assertRaisesRegex(ValueError, "running"):
            self.run_ca("ca-restore", stopped=Mock(side_effect=ValueError("running")))
        with self.assertRaisesRegex(ValueError, "package name"):
            self.run_ca("ca-export", "../../out")
        self.assertFalse(self.ca.exists())
        self.assertEqual(self.approvals()["ca_sha256"], self.pin)

    def test_package_destination_cannot_be_linked_out_of_private_storage(self):
        link = self.control / "lab.books-ca"
        outside = self.root / "not-a-package"
        outside.write_text("preserve")
        try:
            os.symlink(outside, link)
        except OSError:
            self.skipTest("This host cannot create symlinks")
        with self.assertRaises((ValueError, OSError, ca_recovery.RecoveryError)):
            self.run_ca("ca-export")
        self.assertEqual(outside.read_text(), "preserve")
