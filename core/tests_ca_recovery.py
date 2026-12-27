"""M12-009 certificate recovery package (DEC-NET-010): the offline encrypted
export, verification and restore primitives, exercised only against synthetic
certificate authorities and packages created inside temporary directories and
deleted afterwards. No real CA, book or host path is read or written.
"""
import hashlib
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import ca_recovery  # noqa: E402
import issuer  # noqa: E402

INSTALLATION = hashlib.sha256(b"synthetic-recovery-installation").hexdigest()[:32]
OTHER_INSTALLATION = hashlib.sha256(b"synthetic-recovery-other").hexdigest()[:32]
PASSPHRASE = "Synthetic-Recovery-77!"
POSIX_ONLY = unittest.skipUnless(os.name == "posix",
                                 "POSIX permission and symlink semantics")


class CaRecoveryTests(unittest.TestCase):
    def setUp(self):
        held = tempfile.TemporaryDirectory()
        self.addCleanup(held.cleanup)
        self.root = Path(held.name)
        self.ca_dir = self.root / "ca"
        _, certificate, created = issuer.load_or_create_ca(self.ca_dir, INSTALLATION)
        self.assertTrue(created)
        self.fingerprint = issuer.fingerprint(certificate)
        self.package = self.root / "ca-recovery.pkg"

    def export(self, **changes):
        arguments = {"ca_dir": self.ca_dir, "installation_id": INSTALLATION,
                     "destination": self.package, "passphrase": PASSPHRASE,
                     "expected_fingerprint": self.fingerprint}
        arguments.update(changes)
        return ca_recovery.export_ca(**arguments)

    def verify(self, package=None, **changes):
        arguments = {"package": package if package is not None else self.package,
                     "installation_id": INSTALLATION, "passphrase": PASSPHRASE,
                     "expected_fingerprint": self.fingerprint}
        arguments.update(changes)
        return ca_recovery.verify_ca(**arguments)

    def restore(self, **changes):
        arguments = {"package": self.package, "installation_id": INSTALLATION,
                     "passphrase": PASSPHRASE, "expected_fingerprint": self.fingerprint,
                     "destination": self.root / "restored"}
        arguments.update(changes)
        return ca_recovery.restore_ca(**arguments)

    def test_export_then_verify_round_trip(self):
        exported = self.export()
        self.assertEqual(exported, self.fingerprint)
        self.assertTrue(self.package.is_file())
        self.assertTrue(self.package.read_bytes().startswith(ca_recovery.PACKAGE_MAGIC))
        before = sorted(path.name for path in self.root.iterdir())
        self.assertEqual(self.verify(), self.fingerprint)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), before,
                         "verification must stay in memory")

    def test_export_refuses_missing_source_and_creates_nothing(self):
        with self.assertRaises(ca_recovery.RecoveryError):
            self.export(ca_dir=self.root / "never-created")
        self.assertFalse(self.package.exists())

    def test_export_refuses_wrong_known_fingerprint(self):
        with self.assertRaises(ca_recovery.RecoveryError):
            self.export(expected_fingerprint="f" * 64)
        self.assertFalse(self.package.exists())

    def test_export_refuses_authority_of_another_installation(self):
        other_dir = self.root / "other-ca"
        _, other_cert, _ = issuer.load_or_create_ca(other_dir, OTHER_INSTALLATION)
        with self.assertRaises(ca_recovery.RecoveryError):
            self.export(ca_dir=other_dir,
                        expected_fingerprint=issuer.fingerprint(other_cert))
        self.assertFalse(self.package.exists())

    def test_export_refuses_existing_destination(self):
        self.package.write_bytes(b"placeholder")
        with self.assertRaises(ca_recovery.RecoveryError):
            self.export()
        self.assertEqual(self.package.read_bytes(), b"placeholder")

    @POSIX_ONLY
    def test_export_refuses_symlink_destination(self):
        link = self.root / "link.pkg"
        os.symlink(str(self.root / "absent-target"), str(link))
        with self.assertRaises(ca_recovery.RecoveryError):
            self.export(destination=link)
        self.assertFalse((self.root / "absent-target").exists())

    def test_weak_passphrase_is_refused_everywhere(self):
        self.export()
        for weak in ("", "short1A"):
            with self.assertRaises(ca_recovery.RecoveryError):
                self.export(passphrase=weak)
            with self.assertRaises(ca_recovery.RecoveryError):
                self.verify(passphrase=weak)
            with self.assertRaises(ca_recovery.RecoveryError):
                self.restore(passphrase=weak)
        self.assertFalse((self.root / "restored").exists())

    def test_verify_wrong_passphrase(self):
        self.export()
        with self.assertRaises(ca_recovery.RecoveryError):
            self.verify(passphrase="Wrong-Passphrase-99!")

    def test_verify_corrupted_package(self):
        self.export()
        data = bytearray(self.package.read_bytes())
        spot = len(ca_recovery.PACKAGE_MAGIC) + ca_recovery.SALT_BYTES + 8
        data[spot] = ord("A") if data[spot] != ord("A") else ord("B")
        self.package.write_bytes(bytes(data))
        with self.assertRaises(ca_recovery.RecoveryError):
            self.verify()

    def test_verify_missing_package(self):
        with self.assertRaises(ca_recovery.RecoveryError):
            self.verify(package=self.root / "absent.pkg")

    def test_verify_wrong_version_prefix(self):
        self.export()
        data = self.package.read_bytes()
        length = len(ca_recovery.PACKAGE_MAGIC)
        self.package.write_bytes(b"books-ca-recovery-v2\x00" + data[length:])
        with self.assertRaises(ca_recovery.RecoveryError):
            self.verify()

    def test_verify_oversize_package(self):
        filler = (ca_recovery.PACKAGE_MAGIC + os.urandom(ca_recovery.SALT_BYTES)
                  + b"a" * ca_recovery.MAX_PACKAGE_BYTES)
        self.package.write_bytes(filler)
        with self.assertRaises(ca_recovery.RecoveryError):
            self.verify()

    def test_verify_foreign_fingerprint(self):
        self.export()
        with self.assertRaises(ca_recovery.RecoveryError):
            self.verify(expected_fingerprint="0" * 64)

    def test_verify_package_of_another_installation(self):
        other_dir = self.root / "other-ca"
        _, other_cert, _ = issuer.load_or_create_ca(other_dir, OTHER_INSTALLATION)
        other_package = self.root / "other.pkg"
        ca_recovery.export_ca(other_dir, OTHER_INSTALLATION, other_package, PASSPHRASE,
                              issuer.fingerprint(other_cert))
        with self.assertRaises(ca_recovery.RecoveryError):
            self.verify(package=other_package)

    def test_restore_into_new_directory_rebuilds_the_authority(self):
        self.export()
        restored = self.restore()
        self.assertEqual(restored, self.fingerprint)
        _, certificate = issuer._read_pair(self.root / "restored")
        self.assertEqual(issuer.fingerprint(certificate), self.fingerprint)

    @POSIX_ONLY
    def test_restore_uses_private_modes(self):
        self.export()
        self.restore()
        destination = self.root / "restored"
        self.assertEqual(destination.stat().st_mode & 0o077, 0)
        self.assertEqual(destination.stat().st_mode & 0o777, 0o700)
        for name in (issuer.CA_KEY, issuer.CA_CERT):
            self.assertEqual((destination / name).stat().st_mode & 0o777, 0o600)

    def test_restore_refuses_existing_directory(self):
        self.export()
        (self.root / "restored").mkdir()
        with self.assertRaises(ca_recovery.RecoveryError):
            self.restore()

    @POSIX_ONLY
    def test_restore_refuses_symlink_destination(self):
        self.export()
        link = self.root / "restored"
        os.symlink(str(self.root / "absent-dir"), str(link))
        with self.assertRaises(ca_recovery.RecoveryError):
            self.restore()
        self.assertFalse((self.root / "absent-dir").exists())

    def test_restore_wrong_passphrase_writes_nothing(self):
        self.export()
        with self.assertRaises(ca_recovery.RecoveryError):
            self.restore(passphrase="Wrong-Passphrase-99!")
        self.assertFalse((self.root / "restored").exists())


if __name__ == "__main__":
    unittest.main()
