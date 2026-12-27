"""Independent archive checks for the CLI-only lab initializer."""
import gzip
import hashlib
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest

from scripts import prepare_lab_lxc as lab


class LabArchiveTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.kit = Path(scratch.name)
        self.out = self.kit / "private"
        self.payload = self.kit / lab.PAYLOAD
        with tarfile.open(self.payload, "w:gz") as tar:
            member = tarfile.TarInfo("etc/guest")
            member.size = 5
            tar.addfile(member, io.BytesIO(b"guest"))
        self.manifest = self.kit / "manifest.json"
        self.manifest.write_text(json.dumps({
            "release": "m12.001-dev", "target": {"os": "26.04", "formats": ["deb", "lxc"]},
            "artifacts": [{"name": lab.PAYLOAD,
                           "sha256": hashlib.sha256(self.payload.read_bytes()).hexdigest()}],
        }), encoding="utf-8")

    def test_lab_preserves_guest_and_binds_one_private_claim(self):
        lab.prepare(self.kit, self.out)
        code = (self.out / "pairing-code.txt").read_text().strip()
        self.assertRegex(code, "^[0-9a-f]{40}$")
        raw = gzip.decompress((self.out / lab.TEMPLATE).read_bytes())
        self.assertNotIn(code.encode(), raw)
        self.assertTrue(raw.endswith(gzip.decompress(self.payload.read_bytes())))
        with tarfile.open(self.out / lab.TEMPLATE) as tar:
            self.assertEqual(tar.extractfile("etc/guest").read(), b"guest")
            profile = json.load(tar.extractfile("etc/books/installation.json"))
            self.assertEqual(profile["pairing"], hashlib.sha256(code.encode()).hexdigest())
            self.assertEqual(profile["mode"], "builtin")
            fresh = tar.getmember("var/lib/books-network/fresh")
            self.assertEqual(fresh.mode, 0o600)
            self.assertEqual(tar.extractfile(fresh).read().decode(), profile["installation_id"])
            unit = tar.extractfile("etc/systemd/system/books-init.service.d/lab.conf").read()
            self.assertIn(b"ConditionPathExists=!/var/lib/books-init/installation.json", unit)
            self.assertIn(b"server.py new --lab-data", unit)
        with self.assertRaises(FileExistsError):
            lab.prepare(self.kit, self.out)
        other = self.kit / "second"
        lab.prepare(self.kit, other)
        self.assertNotEqual((other / "pairing-code.txt").read_text().strip(), code)

    def test_wrong_version_and_damaged_archive_never_create_output(self):
        original = self.manifest.read_text()
        self.manifest.write_text(original.replace("26.04", "24.04"))
        with self.assertRaisesRegex(ValueError, "26.04"):
            lab.prepare(self.kit, self.out)
        self.manifest.write_text(original)
        self.payload.write_bytes(b"wrong")
        with self.assertRaisesRegex(ValueError, "checksum"):
            lab.prepare(self.kit, self.out)
        self.assertFalse(self.out.exists())
