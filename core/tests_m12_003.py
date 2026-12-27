"""M12-003 recovery copy: one verified full private copy of a frozen installation,
plus the isolated rehearsal rules that keep the copy from launching or sending.

Synthetic disposable books only: every book, installation record, profile,
document, copy and destination here is created in a temporary directory and
deleted afterwards. No real book, profile, settings file, service state, timer or
host path is read or written, nothing is installed or downloaded, and no external
destination outside the test's own temporary tree is touched. Cross-process
behavior is exercised with real launcher subprocesses and real spawned lock
holders, exactly as M12-002 does.

Contract: M12_TICKETS.md 003 ("Detect truncated archive, missing evidence, wrong
key and low disk space. Source hashes unchanged. Copy cannot send reminders or
serve real traffic"), UPGRADE_ROADMAP.md §Proposed operator flow step 3 and
§Persistent installation, M0_TECHNICAL_PLAN §Backup, restore, and update gate,
M0_RETENTION §Product behavior, PERMISSIONS.md §Authority by operation,
DEC-UPGRADE-001. No migration (M12-004) and no return-to-service comparison
(M12-005) exist here, and no supported release pair is claimed (M12_TICKETS.md
OPEN row).
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from collections import namedtuple
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import installation  # noqa: E402
import maintenance  # noqa: E402
import recovery  # noqa: E402

from core.tests_m12_001 import MANIFEST, InstallationFixture, book_files  # noqa: E402
from core.tests_m12_002 import WSGI_CHILD, PROXY_IP  # noqa: E402

SERVER = NATIVE / "server.py"
TIMEOUT = 180
USAGE = namedtuple("usage", "total used free")
DOCUMENTS = {
    Path("invoices") / "INV-1_v1_synthetic.pdf": b"%PDF-1.4 synthetic issued invoice\n",
    Path("receipts") / "synthetic-proof.pdf": b"%PDF-1.4 synthetic receipt proof\n",
    Path("statement-imports") / "synthetic-register.csv": b"date,amount\n2026-12-01,10.00\n",
}


def seed_documents(copied):
    """Three evidence rows in three different document roots, each with the bytes
    its row pins. Written straight into the synthetic book database."""
    state = copied["state"]
    digests = {}
    for relative, payload in DOCUMENTS.items():
        path = state / relative
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        path.write_bytes(payload)
        digests[relative] = hashlib.sha256(payload).hexdigest()
    now = "2026-12-18 09:00:00"
    connection = sqlite3.connect(str(state / "db.sqlite3"))
    try:
        client = connection.execute(
            "INSERT INTO core_client (created_at, updated_at, name, email, default_payment_term,"
            " late_payment_wording, is_active, contact_details, phone, postal_address)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (now, now, "Synthetic Client", "", "net30", "", 1, "", "", "")).lastrowid
        invoice = connection.execute(
            "INSERT INTO core_invoice (created_at, updated_at, status, client_id,"
            " omit_late_wording, payment_term_override, correction_reason, frozen_late_wording,"
            " frozen_terms, submission_reference, document_snapshot, retraction_evidence,"
            " retraction_reference, late_wording_override, due_date_override)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, now, "issued", client, 0, "", "", "", "", "", "{}", "", "", "", 0)).lastrowid
        relative = Path("invoices") / "INV-1_v1_synthetic.pdf"
        connection.execute(
            "INSERT INTO core_invoicepdf (version, sha256_hex, byte_length, storage_path,"
            " template_version, created_at, is_current, invoice_id, snapshot)"
            " VALUES (?,?,?,?,?,?,?,?,?)",
            (1, digests[relative], len(DOCUMENTS[relative]), str(state / relative), "v1", now,
             1, invoice, "{}"))
        capture = connection.execute(
            "INSERT INTO core_expensecapture (created_at, updated_at, capture_token,"
            " capture_date, vendor, description, amount_cents, currency, business_purpose,"
            " review_status) VALUES (?,?,?,?,?,?,?,?,?,?)",
            (now, now, "0" * 32, "2026-12-01", "Synthetic Vendor", "synthetic parts", 1000,
             "USD", "business only", "reviewed")).lastrowid
        relative = Path("receipts") / "synthetic-proof.pdf"
        connection.execute(
            "INSERT INTO core_expensereceiptfile (filename, content_type, byte_length,"
            " sha256_hex, storage_path, uploaded_at, is_current, capture_id)"
            " VALUES (?,?,?,?,?,?,?,?)",
            ("synthetic-proof.pdf", "application/pdf", len(DOCUMENTS[relative]),
             digests[relative], str(state / relative), now, 1, capture))
        account = connection.execute(
            "INSERT INTO core_financialaccount (created_at, updated_at, name, account_type,"
            " ownership, institution, last4, currency, is_active) VALUES (?,?,?,?,?,?,?,?,?)",
            (now, now, "Synthetic Register", "checking", "business", "Synthetic Bank", "1234",
             "USD", 1)).lastrowid
        profile = connection.execute(
            "INSERT INTO ledger_statement_import_profile (mapping, mapping_hash, created_at,"
            " account_id) VALUES (?,?,?,?)",
            ("{\"columns\": [\"date\", \"amount\"]}", hashlib.sha256(b"synthetic-mapping").hexdigest(),
             now, account)).lastrowid
        relative = Path("statement-imports") / "synthetic-register.csv"
        connection.execute(
            "INSERT INTO ledger_statement_import (request_id, storage_key, original_filename,"
            " file_sha256, byte_length, header, file_errors, actor, created_at, profile_id)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            ("1" * 32, relative.name, relative.name, digests[relative], len(DOCUMENTS[relative]),
             "{}", "[]", "synthetic-operator", now, profile))
        connection.commit()
    finally:
        connection.close()
    return digests


def query(copied, sql):
    connection = sqlite3.connect(str(Path(copied["state"]) / "db.sqlite3"))
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def copy_records(destination):
    """Content hashes of every regular file in a recovery copy, keyed by the
    manifest's member spelling."""
    return {path.relative_to(destination).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(destination).rglob("*")) if path.is_file() and not path.is_symlink()}


def book_records(state):
    """The book's own records. The maintenance lock anchors are zero-length
    admission anchors rather than book data, so they are checked separately."""
    return {name: digest for name, digest in book_files(state).items()
            if name not in maintenance.LOCK_FILES}


class RecoveryCopyTests(InstallationFixture):
    """The packaged `backup` command against a recognized synthetic book."""

    def prepare(self, name, seeded=True):
        copied = self.copy_book(self.book_a, name)
        if seeded:
            copied["documents"] = seed_documents(copied)
        return copied

    def destination(self, name="recovery-copy"):
        directory = Path(self.subtest("dest-" + name))
        (directory / "off-host").mkdir(mode=0o700)
        return directory / "off-host" / name

    def frozen(self, copied):
        result = self.run_launcher(copied, "freeze")
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    def backup(self, copied, destination=None):
        destination = destination or self.destination()
        result = self.run_launcher(copied, "backup", str(destination))
        return result, destination

    def verify(self, copied, destination):
        return self.run_launcher(copied, "verify-backup", str(destination))

    # --- the copy itself ---------------------------------------------------------------

    def test_book_identity_survives_without_the_separate_https_authority(self):
        copied = self.prepare("separate-authority")
        outside = copied["state"].parent
        canary = b"synthetic-https-private-material-not-for-book-backups"
        for directory, name in (("books-ca", "ca.key"), ("books-network", "leaf.key"),
                                ("books-network", "offline.books-ca")):
            folder = outside / directory
            folder.mkdir(exist_ok=True, mode=0o700)
            (folder / name).write_bytes(canary)
        self.frozen(copied)
        result, destination = self.backup(copied)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((destination / "books" / ".signing-key").read_bytes(),
                         (copied["state"] / ".signing-key").read_bytes())
        for path in destination.rglob("*"):
            if path.is_file():
                self.assertNotIn(canary, path.read_bytes(), path.name)
        self.assertEqual(self.verify(copied, destination).returncode, 0)

    def test_backup_copies_the_whole_installation_and_verifies_it(self):
        copied = self.prepare("full")
        self.frozen(copied)
        before = book_records(copied["state"])
        result, destination = self.backup(copied)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["verified"])
        self.assertEqual(report["release"], MANIFEST["release"])
        self.assertEqual(report["book_identity"], self.book_a["identity"])
        self.assertEqual(report["installation_id"], copied["profile"]["installation_id"])
        self.assertEqual(report["evidence_rows"], len(DOCUMENTS))
        self.assertEqual(report["rehearsal_hold"], maintenance.HELD)
        self.assertGreater(report["bytes"], 0)
        for member in ("books/db.sqlite3", "books/" + installation.KEY_FILE,
                       "books/" + installation.MARKER_FILE, "books/.maintenance",
                       "books/invoices/INV-1_v1_synthetic.pdf", "books/receipts/synthetic-proof.pdf",
                       "books/statement-imports/synthetic-register.csv",
                       "settings/installation.json", "init/installation.json",
                       "release.json", recovery.MANIFEST_FILE):
            self.assertTrue((destination / member).is_file(), "missing copy member: " + member)
        # The settings part travels separately from the book part, as on the host.
        self.assertEqual(json.loads((destination / "settings" / "installation.json")
                                    .read_text(encoding="utf-8")), copied["profile"])
        self.assertEqual(json.loads((destination / "init" / "installation.json")
                                    .read_text(encoding="utf-8"))["book_identity"],
                         self.book_a["identity"])
        self.assertEqual(json.loads((destination / "release.json").read_text(encoding="utf-8")),
                         MANIFEST)
        self.assertEqual(book_records(copied["state"]), before, "the copy changed the source book")

    def test_the_manifest_pins_every_member_and_every_database_evidence_row(self):
        copied = self.prepare("manifest")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        manifest = json.loads((destination / recovery.MANIFEST_FILE).read_text(encoding="utf-8"))
        listed = {entry["path"]: entry for entry in manifest["members"]}
        found = copy_records(destination)
        found.pop(recovery.MANIFEST_FILE)
        self.assertEqual(set(listed), set(found))
        for member, digest in found.items():
            self.assertEqual(listed[member]["sha256"], digest, "manifest hash is wrong: " + member)
            self.assertEqual(listed[member]["bytes"], (destination / member).stat().st_size)
        self.assertEqual(manifest["content_sha256"],
                         recovery._content_digest(manifest["members"]))
        evidence = {entry["member"]: entry for entry in manifest["evidence"]}
        self.assertEqual(len(evidence), len(DOCUMENTS))
        for relative, digest in copied["documents"].items():
            member = "books/" + relative.as_posix()
            self.assertIn(member, evidence, "no evidence entry for " + member)
            self.assertEqual(evidence[member]["sha256"], digest)
            self.assertEqual(evidence[member]["bytes"], len(DOCUMENTS[relative]))
        self.assertEqual(manifest["database_head"], MANIFEST["migration_head"])
        self.assertEqual(manifest["database_migrations"], len(MANIFEST["migrations"]))
        self.assertEqual(manifest["source_hold"]["status"], maintenance.FROZEN)
        # The manifest also pins the source state measure the migration job rechecks.
        measure = manifest["source_state"]
        self.assertEqual(measure["database_head"], MANIFEST["migration_head"])
        self.assertEqual(measure["database_applied"], manifest["database_applied"])
        self.assertEqual(len(measure["evidence"]), len(DOCUMENTS))
        self.assertEqual({entry["path"] for entry in measure["files"]
                         if entry["path"] not in recovery.DATABASE_SIDECARS},
                         {relative.as_posix() for relative in DOCUMENTS}
                         | {installation.KEY_FILE, installation.MARKER_FILE})
        self.assertRegex(measure["state_sha256"], r"^[0-9a-f]{64}$")

    def test_backup_refuses_a_book_that_is_not_under_a_hold(self):
        copied = self.prepare("open")
        destination = self.destination()
        result = self.run_launcher(copied, "backup", str(destination))
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("frozen", result.stdout + result.stderr)
        self.assertFalse(destination.exists(), "a refused copy created a destination")
        self.assertFalse((copied["state"] / maintenance.STATE_FILE).exists())

    def test_the_copy_refuses_a_book_the_maintenance_job_already_holds(self):
        # Both the launcher command and the reusable copy API require an operator
        # freeze (tightened by M12-004): the maintenance job's own hold is not a backup
        # source, so a job cannot copy its own state and become a fresh source. The job
        # consumes a copy taken from an operator freeze before it converts the hold.
        copied = self.prepare("job-hold")
        maintenance.write_hold(maintenance.HELD, "job", "migration job (M12-004)",
                               "maintenance-job", source=copied["state"])
        destination = self.destination()
        refused = self.run_launcher(copied, "backup", str(destination))
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("frozen", refused.stdout + refused.stderr)
        self.assertFalse(destination.exists(), "a refused copy created a destination")
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                 copied["ledger"], NATIVE / "release.json", destination)
        self.assertIn("operator freeze", str(caught.exception))
        self.assertIn("fresh backup source", str(caught.exception))
        self.assertFalse(destination.exists(), "a job-held book left a partial copy")
        self.assertEqual(maintenance.read_hold(copied["state"])["kind"], "job",
                         "the refused copy changed the source hold")

    def test_backup_refuses_a_destination_that_exists_or_sits_inside_the_book(self):
        copied = self.prepare("destination")
        self.frozen(copied)
        existing = self.destination("existing")
        existing.mkdir(mode=0o700)
        (existing / "keep.txt").write_text("do not overwrite", encoding="utf-8")
        refused = self.run_launcher(copied, "backup", str(existing))
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("new directory", refused.stdout + refused.stderr)
        self.assertEqual((existing / "keep.txt").read_text(encoding="utf-8"), "do not overwrite")
        inside = copied["state"] / "staging-inside"
        refused = self.run_launcher(copied, "backup", str(inside))
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("outside the book data directory", refused.stdout + refused.stderr)
        self.assertFalse(inside.exists())

    def test_low_space_is_refused_before_anything_is_written(self):
        copied = self.prepare("low-space")
        self.frozen(copied)
        destination = self.destination()
        tiny = USAGE(1 << 20, 1 << 20, 4096)  # measured at the destination's own volume
        with patch.object(recovery.shutil, "disk_usage", lambda path: tiny):
            with self.assertRaises(recovery.RecoveryError) as caught:
                recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                     copied["ledger"], NATIVE / "release.json", destination)
        self.assertIn("Insufficient space", str(caught.exception))
        self.assertFalse(destination.exists(), "a refused copy left a partial destination")
        # The measured need is the book's own bytes, links excluded.
        needed = recovery.required_space(copied["state"])
        measured = sum(path.stat().st_size for path in copied["state"].rglob("*")
                       if path.is_file() and not path.is_symlink())
        self.assertEqual(needed, measured)
        self.assertGreater(needed, sum(len(payload) for payload in DOCUMENTS.values()))

    def test_a_short_write_is_refused_and_the_partial_copy_is_removed(self):
        copied = self.prepare("short-write")
        self.frozen(copied)
        destination = self.destination()

        def half(read, write):
            payload = read.read()
            write.write(payload[: max(1, len(payload) // 2)])

        with patch.object(recovery.shutil, "copyfileobj", half):
            with self.assertRaises(recovery.RecoveryError) as caught:
                recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                     copied["ledger"], NATIVE / "release.json", destination)
        self.assertIn("truncated", str(caught.exception))
        self.assertFalse(destination.exists(), "a truncated copy was left behind")

    # --- missing, changed and unsafe evidence -------------------------------------------

    def test_missing_evidence_stops_the_copy(self):
        copied = self.prepare("missing-evidence")
        (copied["state"] / "receipts" / "synthetic-proof.pdf").unlink()
        self.frozen(copied)
        result, destination = self.backup(copied)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("not in its storage", result.stdout + result.stderr)
        self.assertIn("synthetic-proof.pdf", result.stdout + result.stderr)
        self.assertFalse(destination.exists(), "an incomplete copy was kept")

    def test_changed_evidence_stops_the_copy(self):
        copied = self.prepare("changed-evidence")
        path = copied["state"] / "invoices" / "INV-1_v1_synthetic.pdf"
        path.write_bytes(b"%PDF-1.4 tampered invoice\n")  # same kind of file, different bytes
        self.frozen(copied)
        result, destination = self.backup(copied)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("do not match the recorded hash", result.stdout + result.stderr)
        self.assertFalse(destination.exists())

    def test_evidence_outside_the_book_storage_or_traversing_is_refused(self):
        for key, expected in (("outside", "outside the book data directory"),
                             ("../escape.csv", "unsafe path")):
            with self.subTest(key=key):
                copied = self.prepare("unsafe-" + key.replace("/", "-"))
                relative = Path("statement-imports") / "synthetic-register.csv"
                connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
                try:
                    if key == "outside":
                        escaped = copied["directory"] / "outside-storage.csv"
                        escaped.write_bytes(DOCUMENTS[relative])
                        connection.execute("UPDATE ledger_statement_import SET storage_key=?",
                                           (str(escaped),))
                    else:
                        connection.execute("UPDATE ledger_statement_import SET storage_key=?", (key,))
                    connection.commit()
                finally:
                    connection.close()
                self.frozen(copied)
                result, destination = self.backup(copied)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn(expected, result.stdout + result.stderr)
                self.assertFalse(destination.exists())

    # --- the copy is taken only from a held, recognized, compatible book ----------------

    def test_create_copy_refuses_a_book_reopened_under_the_locks(self):
        # The hold is read before the locks; a thaw that lands before the copy starts
        # must be caught by the recheck taken under the locks (not a silent copy).
        copied = self.prepare("reopened")
        self.frozen(copied)
        destination = self.destination()
        real_drain = maintenance.drain

        def drain_then_reopen(timeout=None, source=None):
            lock = real_drain(timeout, source)
            maintenance._remove_hold(source)  # an operator thaw lands before the copy begins
            return lock

        with patch.object(maintenance, "drain", drain_then_reopen):
            with self.assertRaises(recovery.RecoveryError) as caught:
                recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                     copied["ledger"], NATIVE / "release.json", destination)
        self.assertIn("reopened", str(caught.exception))
        self.assertFalse(destination.exists(), "a reopened book left a partial copy")

    def test_create_copy_refuses_to_copy_a_rehearsal(self):
        # A rehearsal copy carries a durable job hold with the recovery-copy actor;
        # it is never a backup source.
        copied = self.prepare("rehearsal-source")
        (copied["directory"] / "profile.json").write_text(json.dumps(copied["profile"]),
                                                          encoding="utf-8")
        maintenance.write_hold(maintenance.HELD, "job", recovery.REHEARSAL_REASON,
                               "recovery-copy", source=copied["state"])
        destination = self.destination()
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                 copied["ledger"], NATIVE / "release.json", destination)
        self.assertIn("rehearsal", str(caught.exception))
        self.assertFalse(destination.exists(), "a rehearsal copy was backed up")

    def test_create_copy_refuses_an_unrecognized_or_incompatible_book(self):
        # A damaged initialization record is no longer a recognized, intact book.
        copied = self.prepare("unrecognized")
        self.frozen(copied)
        (copied["state"] / installation.MARKER_FILE).write_text("0" * 64, encoding="ascii")
        destination = self.destination()
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                 copied["ledger"], NATIVE / "release.json", destination)
        self.assertIn("recognized, intact", str(caught.exception))
        self.assertFalse(destination.exists(), "an unrecognized book was copied")

    def test_create_copy_removes_the_copy_when_final_verification_fails(self):
        copied = self.prepare("final-verify")
        self.frozen(copied)
        destination = self.destination()

        def boom(*args, **kwargs):
            raise recovery.RecoveryError("forced final verification failure")

        with patch.object(recovery, "verify_copy", boom):
            with self.assertRaises(recovery.RecoveryError) as caught:
                recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                     copied["ledger"], NATIVE / "release.json", destination)
        self.assertIn("forced final verification failure", str(caught.exception))
        self.assertFalse(destination.exists(), "a failed final verification left a partial copy")

    # --- the copy is revalidated from its own metadata and bound to the manifest ---------

    def test_verify_copy_binds_identity_installation_and_release_to_the_manifest(self):
        copied = self.prepare("bind")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        manifest_path = destination / recovery.MANIFEST_FILE
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        for change, expected in (
                ({"book_identity": "f" * 64}, "signing key does not match its manifest"),
                ({"installation_id": "0" * 32}, "installation record does not match its manifest"),
                ({"release": "not-the-copy"}, "release manifest does not match its manifest")):
            with self.subTest(**change):
                manifest_path.write_text(json.dumps({**manifest, **change}, sort_keys=True),
                                         encoding="utf-8")
                with self.assertRaises(recovery.RecoveryError) as caught:
                    recovery.verify_copy(destination)
                self.assertIn(expected, str(caught.exception))
        manifest_path.write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        self.assertTrue(recovery.verify_copy(destination)["verified"])

    def test_verify_copy_fails_cleanly_on_malformed_or_missing_manifest_metadata(self):
        copied = self.prepare("manifest-metadata")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        manifest_path = destination / recovery.MANIFEST_FILE
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        missing = {name: value for name, value in manifest.items() if name != "installation_id"}
        manifest_path.write_text(json.dumps(missing, sort_keys=True), encoding="utf-8")
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.verify_copy(destination)
        self.assertIn("incomplete", str(caught.exception))
        manifest_path.write_text(json.dumps({**manifest, "book_identity": None}, sort_keys=True),
                                 encoding="utf-8")
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.verify_copy(destination)
        self.assertIn("malformed metadata", str(caught.exception))

    def test_verify_copy_refuses_a_nonlegacy_copy_missing_its_installation_record(self):
        copied = self.prepare("missing-ledger")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        (destination / "init" / "installation.json").unlink()
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.verify_copy(destination)
        self.assertIn("missing", str(caught.exception))

    # --- the archive verifies or it does not --------------------------------------------

    def test_a_truncated_member_is_detected(self):
        copied = self.prepare("truncated")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        member = destination / "books" / "invoices" / "INV-1_v1_synthetic.pdf"
        member.write_bytes(member.read_bytes()[:12])
        refused = self.verify(copied, destination)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("truncated", refused.stdout + refused.stderr)
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.verify_copy(destination)
        self.assertIn("truncated", str(caught.exception))

    def test_a_changed_or_missing_member_is_detected(self):
        copied = self.prepare("changed-member")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        key = destination / "books" / installation.KEY_FILE
        original = key.read_bytes()
        key.write_bytes(b"x" * len(original))  # same size, different bytes
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.verify_copy(destination)
        self.assertIn("does not match its manifest", str(caught.exception))
        key.write_bytes(original)
        receipt = destination / "books" / "receipts" / "synthetic-proof.pdf"
        saved = receipt.read_bytes()
        receipt.unlink()
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.verify_copy(destination)
        self.assertIn("missing", str(caught.exception))
        receipt.write_bytes(saved)
        extra = destination / "books" / "invoices" / "unexplained.pdf"
        extra.write_bytes(b"not part of this copy\n")
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.verify_copy(destination)
        self.assertIn("Unexpected file", str(caught.exception))
        extra.unlink()
        self.assertTrue(recovery.verify_copy(destination)["verified"])

    def test_a_copy_is_bound_to_the_active_book_and_a_wrong_key_is_refused(self):
        copied = self.prepare("wrong-key")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        other = self.copy_book(self.book_b, "wrong-key-other")
        with self.assertRaises(recovery.RecoveryError) as caught:
            recovery.verify_copy(destination, state=other["state"], ledger_path=other["ledger"])
        self.assertIn("does not belong to the active book", str(caught.exception))
        # The active book's signing key is replaced: the recorded copy no longer
        # matches the live installation, so verify-backup refuses it.
        (copied["state"] / installation.KEY_FILE).write_text("0" * 64, encoding="ascii")
        refused = self.verify(copied, destination)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("signing key", refused.stdout + refused.stderr)
        self.assertTrue(recovery.verify_copy(destination)["verified"],
                        "the copy itself was damaged by the identity check")

    def test_verification_reads_only_the_copy(self):
        copied = self.prepare("isolated")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        # Damage the live source after the copy: a rehearsal that read live
        # evidence paths would now disagree with the copy it is verifying.
        for relative, digest in copied["documents"].items():
            (copied["state"] / relative).write_bytes(b"live bytes changed after the copy\n")
            member = "books/" + relative.as_posix()
            self.assertEqual(recovery._digest(destination / member), digest,
                             "the copy did not keep its own bytes: " + member)
            self.assertNotEqual(digest,
                                hashlib.sha256((copied["state"] / relative).read_bytes()).hexdigest())
        report = recovery.verify_copy(destination)
        self.assertTrue(report["verified"])
        # And it still verifies with the live book gone entirely.
        shutil.rmtree(copied["state"])
        self.assertTrue(recovery.verify_copy(destination)["verified"])

    # --- the rehearsal cannot launch or send --------------------------------------------

    def _rehearsal_env(self, destination):
        environment = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT), str(NATIVE)]),
                           BOOKS_STATE_DIR=str(destination / "books"),
                           BOOKS_PROFILE=str(destination / "settings" / "installation.json"),
                           BOOKS_INSTALL_RECORD=str(destination / "init" / "installation.json"))
        for name in ("DJANGO_DATA_DIR", "DJANGO_TEST_DB", "DJANGO_SETTINGS_MODULE",
                     "DJANGO_SECRET_KEY", "BOOKS_PAIRING_HASH", "BOOKS_PROXY_IP"):
            environment.pop(name, None)
        return environment

    def _rehearsal(self, destination, *arguments, timeout=TIMEOUT):
        return subprocess.run([sys.executable, str(SERVER), *arguments], cwd=str(ROOT),
                              env=self._rehearsal_env(destination), capture_output=True,
                              text=True, timeout=timeout)

    def test_the_copy_carries_a_durable_job_hold_no_operator_can_clear(self):
        copied = self.prepare("job-hold")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        hold = maintenance.read_hold(destination / "books")
        self.assertEqual(hold["kind"], "job")
        self.assertEqual(hold["status"], maintenance.HELD)
        status = self._rehearsal(destination, "status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        self.assertEqual(json.loads(status.stdout)["maintenance"], maintenance.HELD)
        refused = self._rehearsal(destination, "thaw")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("approved maintenance job", refused.stdout + refused.stderr)
        self.assertEqual(maintenance.read_hold(destination / "books")["status"], maintenance.HELD,
                         "an operator thaw cleared the rehearsal hold")
        # The hold survives a restart of the rehearsal: it is a file in the copy.
        again = self._rehearsal(destination, "init")
        self.assertEqual(again.returncode, 0, again.stdout + again.stderr)
        self.assertIn('"maintenance": "held"', again.stdout)

    def test_the_copy_cannot_run_a_reminder_scan_or_a_password_recovery(self):
        copied = self.prepare("no-reminders")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        database = destination / "books" / "db.sqlite3"
        before = hashlib.sha256(database.read_bytes()).hexdigest()
        scans = query({"state": destination / "books"}, "SELECT count(*) FROM core_reminderrun")[0][0]
        for command in (["scan_reminders"], ["changepassword", "owner"], ["check"], ["new"]):
            with self.subTest(command=command[0]):
                refused = self._rehearsal(destination, *command)
                self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
                self.assertIn("maintenance hold", refused.stderr)
        self.assertEqual(query({"state": destination / "books"},
                               "SELECT count(*) FROM core_reminderrun")[0][0], scans)
        self.assertEqual(hashlib.sha256(database.read_bytes()).hexdigest(), before,
                         "a refused rehearsal command wrote into the copy")

    def test_the_copy_serves_only_the_maintenance_page(self):
        copied = self.prepare("no-traffic")
        self.frozen(copied)
        _result, destination = self.backup(copied)
        directory = Path(self.subtest("rehearsal-wsgi"))
        environment = dict(self._rehearsal_env(destination),
                           DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DEBUG="1",
                           DJANGO_ALLOWED_HOSTS="books.internal.example",
                           DJANGO_DATA_DIR=str(destination / "books"), BOOKS_PROXY_IP=PROXY_IP)
        subprocess.run([sys.executable, "-c", WSGI_CHILD, str(directory), PROXY_IP, "https", "no"],
                       cwd=str(ROOT), env=environment, capture_output=True, text=True,
                       timeout=TIMEOUT, check=True)
        answer = json.loads((directory / "status.txt").read_text(encoding="utf-8"))
        self.assertEqual(answer["status"], "503 Service Unavailable")
        self.assertEqual(answer["headers"].get("Retry-After"), maintenance.RETRY_AFTER)
        database = destination / "books" / "db.sqlite3"
        self.assertEqual(query({"state": destination / "books"},
                               "SELECT count(*) FROM core_reminderrun")[0][0], 0)
        self.assertTrue(recovery.verify_copy(destination)["verified"])

    # --- the reusable verified-copy API and the shared snapshot primitives ---------------

    def test_verify_copy_reverifies_without_the_launcher(self):
        copied = self.prepare("api")
        self.frozen(copied)
        destination = self.destination()
        report = recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                      copied["ledger"], NATIVE / "release.json", destination)
        self.assertTrue(report["verified"])
        self.assertEqual(report["members"], len(copy_records(destination)) - 1)
        self.assertEqual(recovery.facts(destination)["copy_sha256"], report["copy_sha256"])
        again = recovery.verify_copy(destination, state=copied["state"], ledger_path=copied["ledger"])
        self.assertEqual(again["copy_sha256"], report["copy_sha256"])
        self.assertEqual(again["evidence_rows"], len(DOCUMENTS))

    def test_copy_staging_reuses_the_same_verified_primitives(self):
        copied = self.prepare("staging")
        staging = Path(self.subtest("staging")) / "stage"
        summary = recovery.copy_staging(copied["state"], staging)
        self.assertTrue((staging / "db.sqlite3").is_file())
        self.assertTrue((staging / "invoices" / "INV-1_v1_synthetic.pdf").is_file())
        self.assertGreater(summary["members"], 3)
        connection = sqlite3.connect(str(staging / "db.sqlite3"))
        try:
            recovery.check_database(connection)
        finally:
            connection.close()
        with self.assertRaises(recovery.RecoveryError):
            recovery.copy_staging(copied["state"], copied["state"] / "inside")
        staging2 = Path(self.subtest("staging-existing")) / "stage"
        staging2.mkdir(mode=0o700)
        with self.assertRaises(recovery.RecoveryError):
            recovery.copy_staging(copied["state"], staging2)


class RecoverySourceSafetyTests(InstallationFixture):
    """Nothing a rehearsal does may reach the live installation it came from."""

    def test_a_rehearsal_leaves_the_source_book_and_its_evidence_untouched(self):
        copied = self.copy_book(self.book_a, "source-safety")
        seed_documents(copied)
        self.run_launcher(copied, "freeze")
        destination = Path(self.subtest("source-safety-dest")) / "copy"
        (destination.parent).mkdir(mode=0o700, exist_ok=True)
        verified = recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                        copied["ledger"], NATIVE / "release.json", destination)
        self.assertTrue(verified["verified"])
        environment = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT), str(NATIVE)]),
                           BOOKS_STATE_DIR=str(destination / "books"),
                           BOOKS_PROFILE=str(destination / "settings" / "installation.json"),
                           BOOKS_INSTALL_RECORD=str(destination / "init" / "installation.json"))
        for name in ("DJANGO_DATA_DIR", "DJANGO_TEST_DB", "DJANGO_SETTINGS_MODULE",
                     "DJANGO_SECRET_KEY", "BOOKS_PAIRING_HASH", "BOOKS_PROXY_IP"):
            environment.pop(name, None)
        before = book_records(copied["state"])
        digests = {relative: hashlib.sha256((copied["state"] / relative).read_bytes()).hexdigest()
                   for relative in DOCUMENTS}
        for command in ("scan_reminders", "check", "preflight", "status", "thaw", "init"):
            subprocess.run([sys.executable, str(SERVER), command], cwd=str(ROOT), env=environment,
                           capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(book_records(copied["state"]), before, "the rehearsal changed the source book")
        for relative, digest in digests.items():
            self.assertEqual(hashlib.sha256((copied["state"] / relative).read_bytes()).hexdigest(),
                             digest, "the rehearsal read or rewrote live evidence: " + str(relative))
        self.assertTrue(all((destination / "books" / name).stat().st_size == 0
                            for name in maintenance.LOCK_FILES
                            if (destination / "books" / name).exists()))
