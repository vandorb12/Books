"""M12-001 installation identity: offline preflight, explicit new, and the
consumable one-time installer authorization held outside book storage.

Synthetic disposable books only: every state directory, installation record and
database here is created in a temporary directory and deleted afterwards. No
real book, settings file or host path is read or written.
"""
import hashlib
import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import installation  # noqa: E402
import maintenance  # noqa: E402

MANIFEST = installation.load_manifest(NATIVE / "release.json")


def synthetic_profile(**changes):
    """A synthetic installer profile in the shape the browser builder writes."""
    profile = {"host": "books.internal.example", "proxy": "10.0.0.3",
               "pairing": hashlib.sha256(b"synthetic-installation-code").hexdigest(),
               "installation_id": hashlib.sha256(b"synthetic-installer").hexdigest()[:32],
               "bootstrap": hashlib.sha256(b"synthetic-bootstrap").hexdigest(),
               "release": "m12.001-dev"}
    profile.update(changes)
    return profile


def legacy_profile(**changes):
    """The profile shape the M11 builder actually wrote (git f606a20): host,
    proxy and pairing only — no installation id and no bootstrap authorization.
    A genuinely legacy book is only recognized against such a profile."""
    profile = {"host": "books.internal.example", "proxy": "10.0.0.3",
               "pairing": hashlib.sha256(b"synthetic-installation-code").hexdigest()}
    profile.update(changes)
    return profile


def applied_names(database):
    """The core migration rows recorded in a synthetic book database."""
    connection = sqlite3.connect(str(database))
    try:
        return sorted(name for name, in connection.execute(
            "SELECT name FROM django_migrations WHERE app='core'"))
    finally:
        connection.close()


def snapshot(directory):
    """Content hashes of the regular files under a directory."""
    directory = Path(directory)
    return {str(path.relative_to(directory)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(directory.rglob("*")) if path.is_file() and not path.is_symlink()}


def book_files(directory):
    """Book contents excluding the transient SQLite -wal/-shm sidecars that a
    read-only open can leave beside the database. They are known companions
    (installation.COMPANION_FILES), never book records."""
    return {name: value for name, value in snapshot(directory).items()
            if name not in installation.COMPANION_FILES}


def anchor_of(database):
    connection = sqlite3.connect(str(database))
    try:
        return int(connection.execute("PRAGMA user_version").fetchone()[0] or 0)
    finally:
        connection.close()


class InstallationFixture(unittest.TestCase):
    """Builds one recognized book and one foreign book once, then lets each
    test copy what it needs into its own temporary directory."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="books-m12-001-class-")
        cls.root = Path(cls.scratch.name)
        cls.book_a = cls.build_book("a", synthetic_profile())
        cls.book_b = cls.build_book("b", synthetic_profile(
            installation_id=hashlib.sha256(b"other-installer").hexdigest()[:32]))

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    @classmethod
    def migrate(cls, data_dir):
        """Real Django migrations into an isolated synthetic data directory."""
        environment = dict(os.environ, PYTHONPATH=str(ROOT), DJANGO_DEBUG="1",
                           DJANGO_SETTINGS_MODULE="config.settings",
                           DJANGO_DATA_DIR=str(data_dir))
        environment.pop("DJANGO_TEST_DB", None)
        environment.pop("DJANGO_SECRET_KEY", None)
        result = subprocess.run([sys.executable, "manage.py", "migrate", "--no-input", "--verbosity", "0"],
                                cwd=ROOT, env=environment, capture_output=True, text=True, timeout=600)
        assert result.returncode == 0, result.stdout + result.stderr
        return Path(data_dir) / "db.sqlite3"

    @classmethod
    def build_book(cls, name, profile, state=None):
        """Explicit initialization exactly as the launcher performs it."""
        state = Path(state) if state else cls.root / "books" / name
        ledger = cls.root / "records" / name / "installation.json"
        key = installation.prepare_new(state, profile, MANIFEST, ledger)
        cls.migrate(state)
        record = installation.finalize_new(state, profile, MANIFEST, ledger,
                                           installation.identity_of(key))
        return {"state": state, "ledger": ledger, "profile": profile, "record": record,
                "identity": installation.identity_of(key)}

    def copy_book(self, book, name="copy"):
        directory = Path(self.subtest(name))
        shutil.copytree(book["state"], directory / "state")
        (directory / "records").mkdir()
        shutil.copy2(book["ledger"], directory / "records" / "installation.json")
        return {"state": directory / "state", "ledger": directory / "records" / "installation.json",
                "profile": dict(book["profile"]), "directory": directory}

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-001-")
        self.addCleanup(holder.cleanup)
        return holder.name

    def facts(self, copied, profile=None, manifest=None):
        return installation.preflight(copied["state"], profile or copied["profile"],
                                      manifest or MANIFEST, copied["ledger"])

    def book_snapshot(self, copied):
        """Hashes of the book storage and its installation record, excluding the
        synthetic profile this test supplies."""
        state = {"state/" + name: value for name, value in snapshot(copied["state"]).items()}
        record = {"record/" + name: value for name, value in snapshot(copied["ledger"].parent).items()}
        return {**state, **record}

    def run_launcher(self, copied, *arguments, profile=None, manifest=True):
        """Run the real launcher against one synthetic installation."""
        environment = dict(os.environ, PYTHONPATH=str(ROOT),
                           BOOKS_STATE_DIR=str(copied["state"]),
                           BOOKS_PROFILE=str(copied["directory"] / "profile.json"),
                           BOOKS_INSTALL_RECORD=str(copied["ledger"]))
        environment.pop("DJANGO_TEST_DB", None)
        environment.pop("DJANGO_SECRET_KEY", None)
        (copied["directory"] / "profile.json").write_text(
            json.dumps(profile or copied["profile"]), encoding="utf-8")
        return subprocess.run([sys.executable, str(NATIVE / "server.py"), *arguments],
                              cwd=ROOT, env=environment, capture_output=True, text=True, timeout=600)


class ReleaseManifestTests(unittest.TestCase):
    def test_manifest_matches_the_repository_migrations(self):
        actual = installation.migrations_in(ROOT / "core" / "migrations")
        self.assertEqual(MANIFEST["migrations"], actual)
        self.assertEqual(MANIFEST["migration_head"], actual[-1])
        self.assertEqual(MANIFEST["migration_app"], "core")

    def test_mileage_release_only_accepts_v01_and_makes_no_platform_claim(self):
        self.assertEqual(MANIFEST["source_tag"], "v0.1.1")
        self.assertIsNone(MANIFEST["source_commit"])
        self.assertEqual(MANIFEST["release"], "0.1.1")
        self.assertEqual(MANIFEST["app_version"], MANIFEST["release"])
        self.assertEqual(MANIFEST["platform_claim"], "none")
        self.assertEqual(MANIFEST["supported_sources"], ["0070_book_setup"])
        self.assertIn("verified recovery copy", MANIFEST["supported_sources_status"])

    def test_manifest_with_a_head_that_is_not_in_its_set_is_unusable(self):
        broken = dict(MANIFEST, migration_head="0070_invented")
        path = Path(tempfile.mkdtemp()) / "release.json"
        path.write_text(json.dumps(broken), encoding="utf-8")
        with self.assertRaises(installation.InstallationError):
            installation.load_manifest(path)


class ExplicitInitializationTests(InstallationFixture):
    def test_lab_is_explicit_once_and_preserves_pairing(self):
        for mode, args in (("new", ["--lab-data"]), ("init", [])):
            with self.subTest(mode=mode):
                book = self.copy_book(self.book_b)
                shutil.rmtree(book["state"])
                shutil.rmtree(book["ledger"].parent)
                invalid = self.run_launcher(book, mode, "--lab-dtaa")
                self.assertNotEqual(invalid.returncode, 0)
                self.assertTrue(self.facts(book)["may_initialize"])
                result = self.run_launcher(book, mode, *args)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertTrue(self.facts(book)["may_start"])
                before = self.book_snapshot(book)
                for operation in ("init", "new", "start"):
                    refusal = self.run_launcher(book, operation, "--lab-data")
                    self.assertNotEqual(refusal.returncode, 0)
                    self.assertIn("lab", refusal.stderr.lower())
                self.assertEqual(self.run_launcher(book, "init").returncode, 0)
                self.assertEqual(self.book_snapshot(book), before)
                db = sqlite3.connect(book["state"] / "db.sqlite3")
                try:
                    def count(table):
                        return db.execute("SELECT COUNT(*) FROM " + table).fetchone()[0]
                    self.assertEqual(count("auth_user"), 0)
                    self.assertEqual(count("core_business"), 0)
                    self.assertEqual(count("core_clientpayment"), 0)
                    self.assertEqual(count("ledger_journal_entry"), 0)
                    self.assertEqual(count("core_workweek"), 3 if args else 0)
                    self.assertEqual(count("core_workweekevent"), 2 if args else 0)
                    self.assertEqual(count("core_invoice"), 1 if args else 0)
                    if args:
                        self.assertEqual(db.execute("SELECT status, number FROM core_invoice").fetchone(),
                                         ("draft", None))
                finally:
                    db.close()

    def test_explicit_new_creates_a_recognized_book(self):
        book = self.book_a
        facts = installation.preflight(book["state"], book["profile"], MANIFEST, book["ledger"])
        self.assertEqual(facts["storage"], "book")
        self.assertEqual(facts["identity"], book["identity"])
        self.assertEqual(facts["ledger"], "match")
        self.assertEqual(facts["database_head"], MANIFEST["migration_head"])
        self.assertEqual(facts["database_anchor"], int(book["identity"][:8], 16) & installation.ANCHOR_MASK)
        self.assertTrue(facts["may_start"])
        self.assertFalse(facts["may_initialize"])
        self.assertEqual(facts["reasons"], [])

    def test_the_installer_authorization_is_consumed_outside_book_storage(self):
        book = self.book_a
        self.assertFalse(Path(book["ledger"]).is_relative_to(book["state"]))
        record = json.loads(Path(book["ledger"]).read_text(encoding="utf-8"))
        self.assertEqual(record["book_identity"], book["identity"])
        self.assertEqual(record["installation_id"], book["profile"]["installation_id"])
        self.assertNotIn(book["profile"]["bootstrap"], json.dumps(record))
        self.assertEqual(record["migration_head"], MANIFEST["migration_head"])

    def test_new_command_initializes_blank_storage_then_refuses_a_second_book(self):
        copied = self.copy_book(self.book_b)
        shutil.rmtree(copied["state"])
        shutil.rmtree(copied["ledger"].parent)
        first = self.run_launcher(copied, "new")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        facts = self.facts(copied)
        self.assertEqual(facts["storage"], "book")
        self.assertTrue(facts["may_start"])
        second = self.run_launcher(copied, "new")
        self.assertEqual(second.returncode, 1)
        self.assertIn("already installed", second.stderr)

    def test_start_never_creates_a_blank_book(self):
        copied = self.copy_book(self.book_b)
        shutil.rmtree(copied["state"])
        shutil.rmtree(copied["ledger"].parent)
        result = self.run_launcher(copied, "start")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("may_initialize", result.stderr)
        self.assertFalse(copied["state"].exists())

    def test_finalize_new_refuses_to_use_the_same_installer_twice(self):
        copied = self.copy_book(self.book_a, "second-use")
        before = self.book_snapshot(copied)
        with self.assertRaises(installation.InstallationError) as caught:
            installation.finalize_new(copied["state"], copied["profile"], MANIFEST,
                                      copied["ledger"], self.book_a["identity"])
        self.assertIn("already been used", str(caught.exception))
        self.assertEqual(self.book_snapshot(copied), before)

    def test_prepare_new_refuses_storage_that_is_not_blank(self):
        copied = self.copy_book(self.book_a)
        (copied["state"] / "notes.txt").write_text("leftover", encoding="utf-8")
        with self.assertRaises(installation.InstallationError):
            installation.prepare_new(copied["state"], copied["profile"], MANIFEST, copied["ledger"])
        self.assertEqual((copied["state"] / "notes.txt").read_text(), "leftover")


class ReplacementRejectedTests(InstallationFixture):
    def test_missing_storage_stops_and_stays_absent(self):
        copied = self.copy_book(self.book_a)
        shutil.rmtree(copied["state"])
        before = snapshot(copied["directory"])
        facts = self.facts(copied)
        self.assertEqual(facts["storage"], "missing")
        self.assertEqual(facts["ledger"], "consumed")
        self.assertFalse(facts["may_start"])
        self.assertFalse(facts["may_initialize"])
        self.assertIn("already initialized a book", " ".join(facts["reasons"]))
        with self.assertRaises(installation.InstallationError):
            installation.prepare_new(copied["state"], copied["profile"], MANIFEST, copied["ledger"])
        self.assertFalse(copied["state"].exists())
        self.assertEqual(snapshot(copied["directory"]), before)

    def test_a_missing_mount_is_not_an_invitation_to_claim_the_installer_again(self):
        copied = self.copy_book(self.book_a)
        shutil.rmtree(copied["state"])
        result = self.run_launcher(copied, "init")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("already initialized a book", result.stderr)
        self.assertFalse(copied["state"].exists())

    def test_swapped_database_is_rejected(self):
        copied = self.copy_book(self.book_a)
        foreign = self.book_b["state"] / "db.sqlite3"
        shutil.copyfile(foreign, copied["state"] / "db.sqlite3")
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"])
        self.assertFalse(facts["may_maintain"])
        self.assertIn("different installation", " ".join(facts["reasons"]))

    def test_a_recorded_book_cannot_look_like_a_pre_m12_database(self):
        copied = self.copy_book(self.book_a)
        database = copied["state"] / "db.sqlite3"
        connection = sqlite3.connect(str(database))
        connection.execute("PRAGMA user_version = 0")
        connection.commit()
        connection.close()
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"])
        self.assertIn("no installation anchor", " ".join(facts["reasons"]))

    def test_a_foreign_book_pair_is_rejected_by_the_installation_record(self):
        copied = self.copy_book(self.book_a)
        for name in (installation.KEY_FILE, installation.MARKER_FILE):
            shutil.copyfile(self.book_b["state"] / name, copied["state"] / name)
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"])
        self.assertEqual(facts["ledger"], "mismatch")
        self.assertIn("does not match the recorded installation", " ".join(facts["reasons"]))

    def test_a_forged_initialization_record_is_rejected(self):
        copied = self.copy_book(self.book_a)
        (copied["state"] / installation.MARKER_FILE).write_text("0" * 64, encoding="utf-8")
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"])
        self.assertIn("initialization record does not match", " ".join(facts["reasons"]))

    def test_incomplete_storage_is_rejected_and_left_untouched(self):
        for kept in ([installation.KEY_FILE], [installation.KEY_FILE, installation.MARKER_FILE],
                     [installation.MARKER_FILE, installation.DATABASE_FILE],
                     [installation.KEY_FILE, installation.DATABASE_FILE]):
            with self.subTest(kept=kept):
                directory = Path(self.subtest("incomplete"))
                state = directory / "state"
                state.mkdir()
                for name in kept:
                    shutil.copy2(self.book_a["state"] / name, state / name)
                before = snapshot(state)
                ledger = directory / "records" / "installation.json"
                ledger.parent.mkdir()
                shutil.copy2(self.book_a["ledger"], ledger)
                facts = installation.preflight(state, synthetic_profile(), MANIFEST, ledger)
                self.assertEqual(facts["storage"], "incomplete")
                self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
                self.assertIn("Incomplete installation", " ".join(facts["reasons"]))
                with self.assertRaises(installation.InstallationError):
                    installation.prepare_new(state, synthetic_profile(), MANIFEST, ledger)
                self.assertEqual(snapshot(state), before)

    def test_symlinks_in_book_storage_are_rejected(self):
        for name in (installation.DATABASE_FILE, installation.KEY_FILE):
            with self.subTest(name=name):
                copied = self.copy_book(self.book_a, "symlink")
                try:
                    shutil.move(str(copied["state"] / name),
                                str(copied["directory"] / ("real-" + name)))
                    os.symlink(str(copied["directory"] / ("real-" + name)),
                               str(copied["state"] / name))
                except OSError:
                    self.skipTest("This host does not allow creating a symlink here")
                facts = self.facts(copied)
                self.assertFalse(facts["may_start"])
                self.assertIn("Refusing symlink in book storage", " ".join(facts["reasons"]))

    def test_a_symlink_is_refused_even_where_the_host_cannot_create_one(self):
        """The rule is checked even when this test host forbids real symlinks."""
        from unittest.mock import patch
        copied = self.copy_book(self.book_a, "reported-symlink")
        target = copied["state"] / installation.DATABASE_FILE
        real = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda path: path == target or real(path)):
            facts = self.facts(copied)
        self.assertEqual(facts["storage"], "incomplete")
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("Refusing symlink in book storage", " ".join(facts["reasons"]))
        self.assertIn("Incomplete installation", " ".join(facts["reasons"]))

    def test_anchored_book_without_its_installation_record_is_rejected(self):
        copied = self.copy_book(self.book_a)
        copied["ledger"].unlink()
        facts = self.facts(copied)
        self.assertEqual(facts["ledger"], "missing")
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("installation record is missing", " ".join(facts["reasons"]))

    def test_a_legacy_profile_cannot_claim_an_anchored_book(self):
        copied = self.copy_book(self.book_a)
        facts = self.facts(copied, profile=legacy_profile())
        self.assertEqual(facts["ledger"], "foreign")
        self.assertFalse(facts["may_start"] or facts["may_maintain"])
        self.assertIn("different installation", " ".join(facts["reasons"]))

    def test_a_different_bootstrap_authorization_is_rejected(self):
        copied = self.copy_book(self.book_a)
        facts = self.facts(copied, profile=synthetic_profile(
            bootstrap=hashlib.sha256(b"different-bootstrap").hexdigest()))
        self.assertEqual(facts["ledger"], "mismatch")
        self.assertFalse(facts["may_start"] or facts["may_maintain"])
        self.assertIn("initialization authorization does not match", " ".join(facts["reasons"]))

    def test_a_dangling_installation_record_is_rejected(self):
        copied = self.copy_book(self.book_a)
        copied["ledger"].unlink()
        try:
            os.symlink(str(copied["directory"] / "nowhere"), str(copied["ledger"]))
        except OSError:
            self.skipTest("This host does not allow creating a symlink here")
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("installation record is a symlink", " ".join(facts["reasons"]))

    def test_a_dangling_or_symlinked_record_path_is_refused_even_where_the_host_cannot_make_one(self):
        """The rule is checked even when this test host forbids real symlinks."""
        from unittest.mock import patch
        for target_name in ("file", "parent"):
            with self.subTest(target=target_name):
                copied = self.copy_book(self.book_a, "reported-" + target_name)
                target = copied["ledger"] if target_name == "file" else copied["ledger"].parent
                real = Path.is_symlink
                with patch.object(Path, "is_symlink", lambda path: path == target or real(path)):
                    facts = self.facts(copied)
                self.assertFalse(facts["may_start"] or facts["may_maintain"])
                self.assertIn("installation record", " ".join(facts["reasons"]))
                self.assertIn("symlink", " ".join(facts["reasons"]))

    def test_storage_holding_only_dangling_links_is_not_blank(self):
        directory = Path(self.subtest("dangling-storage"))
        state = directory / "state"
        state.mkdir(mode=0o700)
        try:
            os.symlink(str(directory / "nowhere"), str(state / installation.DATABASE_FILE))
        except OSError:
            self.skipTest("This host does not allow creating a symlink here")
        ledger = directory / "records" / "installation.json"
        facts = installation.preflight(state, synthetic_profile(), MANIFEST, ledger)
        self.assertEqual(facts["storage"], "incomplete")
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("Refusing symlink in book storage", " ".join(facts["reasons"]))
        with self.assertRaises(installation.InstallationError):
            installation.prepare_new(state, synthetic_profile(), MANIFEST, ledger)

    def test_dangling_links_in_storage_are_refused_even_where_the_host_cannot_make_one(self):
        from unittest.mock import patch
        directory = Path(self.subtest("reported-dangling-storage"))
        state = directory / "state"
        state.mkdir(mode=0o700)
        (state / installation.DATABASE_FILE).write_text("placeholder", encoding="ascii")
        target = state / installation.DATABASE_FILE
        real = Path.is_symlink
        with patch.object(Path, "is_symlink", lambda path: path == target or real(path)):
            facts = installation.preflight(state, synthetic_profile(), MANIFEST,
                                           directory / "records" / "installation.json")
        self.assertEqual(facts["storage"], "incomplete")
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("Refusing symlink in book storage", " ".join(facts["reasons"]))

    @unittest.skipIf(os.name != "posix", "POSIX permission bits do not exist on this host")
    def test_group_readable_private_key_blocks_startup(self):
        copied = self.copy_book(self.book_a, "key-permissions")
        os.chmod(copied["state"] / installation.KEY_FILE, 0o644)
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"] or facts["may_maintain"])
        self.assertIn("readable by group or other", " ".join(facts["reasons"]))

    @unittest.skipIf(os.name != "posix", "POSIX permission bits do not exist on this host")
    def test_group_accessible_storage_directory_blocks_startup(self):
        copied = self.copy_book(self.book_a, "dir-permissions")
        os.chmod(copied["state"], 0o755)
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"] or facts["may_maintain"])
        self.assertIn("Book storage is not private", " ".join(facts["reasons"]))

    def test_permission_rules_fail_closed_even_where_the_host_reports_no_bits(self):
        """On a platform that reports no permission bits the rule is still enforced."""
        from unittest.mock import patch
        copied = self.copy_book(self.book_a, "reported-permissions")
        real = installation.private_bits
        with patch.object(installation, "private_bits",
                          lambda path: 0o004 if Path(path).name == installation.KEY_FILE else real(path)):
            facts = self.facts(copied)
        self.assertFalse(facts["may_start"] or facts["may_maintain"])
        self.assertIn("readable by group or other", " ".join(facts["reasons"]))
        with patch.object(installation, "private_bits",
                          lambda path: 0o077 if Path(path) == copied["state"] else real(path)):
            facts = self.facts(copied)
        self.assertFalse(facts["may_start"] or facts["may_maintain"])
        self.assertIn("Book storage is not private", " ".join(facts["reasons"]))

    def test_a_foreign_installer_profile_cannot_drive_this_installation(self):
        copied = self.copy_book(self.book_a)
        facts = self.facts(copied, profile=synthetic_profile(
            installation_id=hashlib.sha256(b"someone-elses-installer").hexdigest()[:32]))
        self.assertEqual(facts["ledger"], "foreign")
        self.assertFalse(facts["may_start"] or facts["may_initialize"])
        self.assertIn("different installation", " ".join(facts["reasons"]))

    def test_an_invalid_profile_stops_before_any_book_work(self):
        copied = self.copy_book(self.book_a)
        broken = dict(copied["profile"], pairing="not-a-digest")
        before = self.book_snapshot(copied)
        result = self.run_launcher(copied, "preflight", profile=broken)
        self.assertEqual(result.returncode, 1)
        self.assertIn("installation profile", result.stdout + result.stderr)
        self.assertEqual(self.book_snapshot(copied), before)


class MigrationCompatibilityTests(InstallationFixture):
    def test_a_downgrade_stops_before_initialization(self):
        copied = self.copy_book(self.book_a)
        connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
        connection.execute("INSERT INTO django_migrations (app, name, applied) VALUES "
                           "('core', '0099_from_a_newer_release', '2026-12-18 09:00:00')")
        connection.commit()
        connection.close()
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"])
        self.assertTrue(facts["may_maintain"])
        self.assertIn("does not contain", " ".join(facts["reasons"] + facts["upgrade"]))

    def test_a_missing_middle_migration_is_rejected(self):
        copied = self.copy_book(self.book_a, "missing-middle")
        connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
        connection.execute("DELETE FROM django_migrations WHERE app='core' AND name='0040_refundintent_source_receipt_credit'")
        connection.commit()
        connection.close()
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("do not match this release", " ".join(facts["reasons"]))
        self.assertIn("missing 0040_refundintent_source_receipt_credit", " ".join(facts["reasons"]))

    def test_a_duplicate_migration_row_is_rejected(self):
        copied = self.copy_book(self.book_a, "duplicate-row")
        connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
        connection.execute("INSERT INTO django_migrations (app, name, applied) VALUES "
                           "('core', '0020_business_phone_business_postal_address_client_phone_and_more', "
                           "'2026-12-18 09:00:00')")
        connection.commit()
        connection.close()
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("more than once", " ".join(facts["reasons"]))

    def test_a_foreign_core_migration_below_the_head_is_rejected(self):
        copied = self.copy_book(self.book_a, "foreign-row")
        connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
        connection.execute("INSERT INTO django_migrations (app, name, applied) VALUES "
                           "('core', '0012_foreign_name', '2026-12-18 09:00:00')")
        connection.commit()
        connection.close()
        facts = self.facts(copied)
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("foreign 0012_foreign_name", " ".join(facts["reasons"]))

    def test_an_unsupported_jump_is_named_and_blocks_service(self):
        ahead = dict(MANIFEST, migrations=MANIFEST["migrations"] + ["0098_next_release"],
                     migration_head="0098_next_release")
        facts = self.facts(self.copy_book(self.book_a), manifest=ahead)
        self.assertFalse(facts["may_start"])
        self.assertIn("Unsupported jump", " ".join(facts["reasons"] + facts["upgrade"]))

    def test_a_supported_source_names_the_upgrade_job_instead(self):
        ahead = dict(MANIFEST, migrations=MANIFEST["migrations"] + ["0098_next_release"],
                     migration_head="0098_next_release",
                     supported_sources=[MANIFEST["migration_head"]])
        facts = self.facts(self.copy_book(self.book_a), manifest=ahead)
        self.assertFalse(facts["may_start"])
        self.assertTrue(facts["may_maintain"])
        self.assertIn("Upgrade required", " ".join(facts["reasons"] + facts["upgrade"]))


class StorageGuidanceTests(InstallationFixture):
    """The guidance an operator reads must name the storage the preflight actually found. The
    Ubuntu 26.04 guest reported `storage=book`, `may_start=True`, `reasons=[]` beside the guidance
    "Book storage is missing", because the mount warning a genuinely absent volume needs was written
    once and never revised for a healthy, a held or an incompatible book. The mount warning is kept
    where the volume really is absent (UPGRADE_ROADMAP.md §Persistent installation: replacement
    storage that is missing, empty, wrong or incomplete stops with recovery guidance)."""

    def hold(self, state, status_value=maintenance.FROZEN, kind="operator"):
        maintenance.write_hold(status_value, kind, "guidance fixture", "operator", source=state)

    def newer_row(self, copied, name="0099_from_a_newer_release"):
        connection = sqlite3.connect(str(copied["state"] / installation.DATABASE_FILE))
        connection.execute("INSERT INTO django_migrations (app, name, applied) VALUES "
                           "('core', ?, '2026-12-19 09:00:00')", (name,))
        connection.commit()
        connection.close()

    def test_a_healthy_book_is_not_reported_as_missing_storage(self):
        facts = self.facts(self.book_a)
        self.assertEqual(facts["storage"], "book")
        self.assertTrue(facts["may_start"])
        self.assertEqual(facts["reasons"], [])
        self.assertNotIn("Book storage is missing", facts["guidance"])
        self.assertIn("Book storage is present and recognized", facts["guidance"])
        self.assertIn("Normal service may start", facts["guidance"])

    def test_the_launcher_status_and_its_refusals_name_the_storage_they_found(self):
        copied = self.copy_book(self.book_a, "status-guidance")
        status = self.run_launcher(copied, "status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        report = json.loads(status.stdout)
        self.assertEqual(report["storage"], "book")
        self.assertTrue(report["may_start"])
        self.assertEqual(report["reasons"], [])
        self.assertNotIn("Book storage is missing", report["guidance"])
        self.assertIn("Book storage is present and recognized", report["guidance"])
        refused = self.run_launcher(copied, "new")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        refusal = json.loads(refused.stderr)
        self.assertIn("already installed", " ".join(refusal["reasons"]))
        self.assertNotIn("Book storage is missing", refusal["guidance"])
        self.assertIn("Book storage is present and recognized", refusal["guidance"])

    def test_a_frozen_book_names_the_hold_instead_of_a_missing_mount(self):
        copied = self.copy_book(self.book_a, "frozen-guidance")
        self.hold(copied["state"])
        facts = self.facts(copied)
        self.assertEqual(facts["maintenance"], maintenance.FROZEN)
        self.assertFalse(facts["may_start"])
        self.assertTrue(facts["may_maintain"])
        self.assertNotIn("Book storage is missing", facts["guidance"])
        self.assertIn("Book storage is present and recognized", facts["guidance"])
        self.assertIn("maintenance hold", facts["guidance"])
        self.assertIn("authorized thaw", facts["guidance"])
        status = self.run_launcher(copied, "status")
        report = json.loads(status.stdout)
        self.assertEqual(report["maintenance"], maintenance.FROZEN)
        self.assertEqual(report["storage"], "book")
        self.assertNotIn("Book storage is missing", report["guidance"])
        self.assertIn("maintenance hold", report["guidance"])
        # The hold is named exactly once: "reasons" and "upgrade" are separate lists, so the
        # launcher's combined report does not print the same maintenance-hold note twice.
        hold_notes = [note for note in report["reasons"] if "recorded maintenance hold" in note]
        self.assertEqual(len(hold_notes), 1,
                         "the maintenance hold is reported " + str(len(hold_notes))
                         + " times: " + json.dumps(report["reasons"]))

    def test_an_incompatible_book_names_the_schema_not_a_missing_mount(self):
        copied = self.copy_book(self.book_a, "incompatible-guidance")
        self.newer_row(copied)
        facts = self.facts(copied)
        self.assertEqual(facts["storage"], "book")
        self.assertFalse(facts["may_start"] or facts["schema_compatible"])
        self.assertTrue(facts["may_maintain"])
        self.assertNotIn("Book storage is missing", facts["guidance"])
        self.assertIn("applied core migrations do not match this release", facts["guidance"])
        self.assertIn("approved maintenance job", facts["guidance"])

    def test_a_held_book_with_an_incompatible_schema_names_both_facts(self):
        copied = self.copy_book(self.book_a, "held-incompatible-guidance")
        self.newer_row(copied)
        self.hold(copied["state"])
        facts = self.facts(copied)
        self.assertEqual(facts["maintenance"], maintenance.FROZEN)
        self.assertFalse(facts["may_start"] or facts["schema_compatible"])
        self.assertTrue(facts["may_maintain"])
        self.assertNotIn("Book storage is missing", facts["guidance"])
        self.assertIn("do not match this release", facts["guidance"])
        self.assertIn("the book is held", facts["guidance"])

    def test_an_unverifiable_maintenance_record_is_not_a_missing_mount(self):
        copied = self.copy_book(self.book_a, "invalid-record-guidance")
        (copied["state"] / maintenance.STATE_FILE).write_text('{"status": "banana"}', encoding="utf-8")
        facts = self.facts(copied)
        self.assertEqual(facts["maintenance"], "invalid")
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertNotIn("Book storage is missing", facts["guidance"])
        self.assertIn("maintenance record cannot be verified", facts["guidance"])

    def test_an_unrecognized_book_pair_asks_for_the_book_not_for_a_mount(self):
        copied = self.copy_book(self.book_a, "missing-record-guidance")
        copied["ledger"].unlink()
        facts = self.facts(copied)
        self.assertEqual(facts["storage"], "book")
        self.assertEqual(facts["ledger"], "missing")
        self.assertNotIn("Book storage is missing", facts["guidance"])
        self.assertIn("Book storage is present", facts["guidance"])
        self.assertIn("installation record", facts["guidance"])

    def test_a_genuinely_missing_volume_still_warns_about_the_mount(self):
        copied = self.copy_book(self.book_a, "missing-volume-guidance")
        shutil.rmtree(copied["state"])
        facts = self.facts(copied)
        self.assertEqual(facts["storage"], "missing")
        self.assertIn("Book storage is missing", facts["guidance"])
        self.assertIn("Check the mount", facts["guidance"])

    def test_blank_storage_authorized_for_initialization_is_not_reported_as_missing(self):
        copied = self.copy_book(self.book_a, "blank-guidance")
        for path in sorted(copied["state"].iterdir()):
            shutil.rmtree(path) if path.is_dir() else path.unlink()
        copied["ledger"].unlink()
        facts = self.facts(copied)
        self.assertEqual(facts["storage"], "blank")
        self.assertTrue(facts["may_initialize"])
        self.assertIn("Run the explicit initialization", facts["guidance"])
        self.assertNotIn("Book storage is missing", facts["guidance"])

    def test_incomplete_storage_still_asks_for_the_whole_book(self):
        directory = Path(self.subtest("incomplete-guidance"))
        state = directory / "state"
        state.mkdir(mode=0o700)
        shutil.copy2(self.book_a["state"] / installation.KEY_FILE, state / installation.KEY_FILE)
        ledger = directory / "records" / "installation.json"
        ledger.parent.mkdir()
        shutil.copy2(self.book_a["ledger"], ledger)
        facts = installation.preflight(state, synthetic_profile(), MANIFEST, ledger)
        self.assertEqual(facts["storage"], "incomplete")
        self.assertIn("Restore the whole book data directory", facts["guidance"])
        self.assertNotIn("Book storage is missing", facts["guidance"])


class ReadThroughWalTests(InstallationFixture):
    """Preflight must read the book exactly as the writer left it. The newest
    committed change can still be resident in db.sqlite3-wal (NATIVE_INSTALL.md
    §Operations: "Keep the database, WAL state, documents ... together", and the
    preflight "writes nothing"), and UPGRADE_ROADMAP.md §Persistent installation
    requires the supported schema be checked before any replacement is allowed to
    write. The read-only open is a WAL reader, never an immutable open."""

    def test_preflight_sees_a_committed_change_still_in_the_wal_and_writes_nothing(self):
        copied = self.copy_book(self.book_a, "wal-resident")
        database = copied["state"] / installation.DATABASE_FILE
        wal = copied["state"] / (installation.DATABASE_FILE + "-wal")
        marker = "0013_still_in_the_wal"

        # A read transaction held open across the commit is what keeps the change
        # in the WAL: SQLite cannot reset a WAL that a reader is still using, so
        # the committed page stays in db.sqlite3-wal when the writer closes
        # instead of being checkpointed into the main database file.
        reader = sqlite3.connect(str(database), isolation_level=None)
        self.addCleanup(reader.close)
        reader.execute("BEGIN")
        reader.execute("SELECT count(*) FROM django_migrations").fetchone()
        writer = sqlite3.connect(str(database))
        try:
            writer.execute("INSERT INTO django_migrations (app, name, applied) VALUES "
                           "('core', ?, '2026-12-18 09:00:00')", (marker,))
            writer.commit()
        finally:
            writer.close()

        self.assertTrue(wal.is_file(), "the book has no WAL to read through")
        self.assertGreater(wal.stat().st_size, 0, "the committed change was checkpointed away")
        self.assertIn(marker.encode("ascii"), wal.read_bytes(), "the change is not in the WAL")

        def digests():
            return {name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for name, path in (("database", database), ("wal", wal))}

        before = digests()
        facts = self.facts(copied)
        # The offline preflight saw the WAL-resident row: it appears among the
        # applied core migration names the preflight reported, and it blocks
        # service. An immutable open would have ignored the WAL and missed it.
        self.assertIn(marker, facts["database_applied"])
        self.assertEqual(facts["database_migrations"], len(MANIFEST["migrations"]) + 1)
        self.assertEqual(facts["database_head"], MANIFEST["migration_head"])
        self.assertFalse(facts["may_start"] or facts["may_maintain"])
        self.assertIn("foreign " + marker, " ".join(facts["reasons"]))

        # Reading through the WAL wrote nothing and did not checkpoint or reset
        # it. The transient -shm sidecar may change and is deliberately not
        # compared.
        self.assertEqual(digests(), before)
        self.assertIn(marker.encode("ascii"), wal.read_bytes())
        connection = sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        finally:
            connection.close()
        self.assertEqual(digests(), before)


class HistoricalBookTests(InstallationFixture):
    def test_a_pre_m12_book_is_recognized_without_adoption_or_mutation(self):
        directory = Path(self.subtest("legacy"))
        state = directory / "state"
        state.mkdir(mode=0o700)
        key = state / installation.KEY_FILE
        key.write_text(secrets.token_urlsafe(64), encoding="ascii")
        self.migrate(state)
        identity = installation.identity_of(key.read_text(encoding="ascii"))
        (state / installation.MARKER_FILE).write_text(identity, encoding="ascii")
        ledger = directory / "records" / "installation.json"
        copied = {"state": state, "ledger": ledger, "profile": legacy_profile(),
                  "directory": directory}
        before = book_files(state)
        facts = installation.preflight(state, legacy_profile(), MANIFEST, ledger)
        self.assertEqual(facts["storage"], "book-legacy")
        self.assertEqual(facts["ledger"], "absent")
        self.assertTrue(facts["may_start"])
        self.assertEqual(facts["reasons"], [])
        self.assertNotIn("Book storage is missing", facts["guidance"])
        self.assertIn("initialized before M12", facts["guidance"])
        self.assertIn("Normal service may start", facts["guidance"])
        self.assertEqual(anchor_of(state / "db.sqlite3"), 0)
        self.assertEqual(book_files(state), before)
        self.assertFalse(ledger.exists())
        with self.assertRaises(installation.InstallationError):
            installation.prepare_new(state, legacy_profile(), MANIFEST, ledger)

    def test_a_new_installer_authorization_cannot_claim_a_historical_book(self):
        directory = Path(self.subtest("legacy-modern-profile"))
        state = directory / "state"
        state.mkdir(mode=0o700)
        key = state / installation.KEY_FILE
        key.write_text(secrets.token_urlsafe(64), encoding="ascii")
        self.migrate(state)
        (state / installation.MARKER_FILE).write_text(
            installation.identity_of(key.read_text(encoding="ascii")), encoding="ascii")
        before = book_files(state)
        facts = installation.preflight(state, synthetic_profile(), MANIFEST,
                                       directory / "records" / "installation.json")
        self.assertEqual(facts["storage"], "book-legacy")
        self.assertFalse(facts["may_start"] or facts["may_maintain"] or facts["may_initialize"])
        self.assertIn("no installation anchor", " ".join(facts["reasons"]))
        self.assertEqual(book_files(state), before)

    def test_the_launcher_serves_a_historical_book_without_adopting_it(self):
        directory = Path(self.subtest("legacy-launcher"))
        state = directory / "state"
        state.mkdir(mode=0o700)
        key = state / installation.KEY_FILE
        key.write_text(secrets.token_urlsafe(64), encoding="ascii")
        self.migrate(state)
        (state / installation.MARKER_FILE).write_text(
            installation.identity_of(key.read_text(encoding="ascii")), encoding="ascii")
        copied = {"state": state, "ledger": directory / "records" / "installation.json",
                  "profile": legacy_profile(), "directory": directory}
        result = self.run_launcher(copied, "init")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("book-legacy", result.stdout)
        self.assertEqual(anchor_of(state / "db.sqlite3"), 0)
        self.assertFalse(copied["ledger"].exists())
        maintenance = self.run_launcher(copied, "check")
        self.assertEqual(maintenance.returncode, 0, maintenance.stdout + maintenance.stderr)

    def test_restart_of_a_recognized_book_reuses_it_without_writes(self):
        copied = self.copy_book(self.book_a, "restart")
        first = self.run_launcher(copied, "init")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        self.assertIn("recognized", first.stdout)
        before = self.book_snapshot(copied)
        second = self.run_launcher(copied, "preflight")
        self.assertEqual(second.returncode, 0, second.stdout + second.stderr)
        facts = json.loads(second.stdout)
        self.assertEqual(facts["storage"], "book")
        self.assertTrue(facts["may_start"])
        self.assertEqual(self.book_snapshot(copied), before)


class MaintenanceGateTests(InstallationFixture):
    """Operator commands must not push an incompatible schema into Django or
    bypass the approved migration job (M12-004, still OPEN)."""

    def test_operator_migrate_reports_inventory_and_applies_nothing(self):
        copied = self.copy_book(self.book_a, "migrate-gate")
        before = applied_names(copied["state"] / "db.sqlite3")
        result = self.run_launcher(copied, "migrate")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("approved maintenance job", result.stderr)
        self.assertIn('"storage": "book"', result.stdout)
        self.assertEqual(applied_names(copied["state"] / "db.sqlite3"), before)

    def test_reminders_and_password_recovery_wait_for_a_compatible_schema(self):
        copied = self.copy_book(self.book_a, "incompatible")
        connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
        connection.execute("INSERT INTO django_migrations (app, name, applied) VALUES "
                           "('core', '0099_from_a_newer_release', '2026-12-18 09:00:00')")
        connection.commit()
        connection.close()
        for command in ("scan_reminders", "changepassword", "check"):
            with self.subTest(command=command):
                arguments = [command] + (["owner"] if command == "changepassword" else [])
                result = self.run_launcher(copied, *arguments)
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                self.assertIn("does not contain", result.stderr)
        self.assertEqual(applied_names(copied["state"] / "db.sqlite3"),
                         sorted(MANIFEST["migrations"] + ["0099_from_a_newer_release"]))

    def test_scan_reminders_runs_against_a_recognized_compatible_book(self):
        copied = self.copy_book(self.book_a, "reminders-ok")
        result = self.run_launcher(copied, "scan_reminders")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
