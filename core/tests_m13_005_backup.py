"""M13-005 slice B: the first Books backup under DEC-ONBOARD-008, as a local operator command.

Synthetic disposable books only: every book, installation record, profile, document, snapshot
and destination here is created in a temporary directory and deleted afterwards. No real book,
profile, settings file, service state, timer or host path is read or written, nothing is
installed or downloaded, and no destination outside the test's own temporary tree is touched.
The command is exercised through the real `deploy/native/server.py` launcher in its own process,
exactly as an operator runs it, so the trusted native Django setup that records the marker is
the one the packaged launcher performs.

Contract: DECISIONS.md DEC-ONBOARD-008 (offer a first Books backup, allow skip, keep the Overview
reminder until the first successful backup), M13_TICKETS.md M13-005 (test success, skip, failure
and retry), PERMISSIONS.md §Authority by operation (backup is a local operator procedure; the
Owner column and every web grant carry a dash), ONBOARDING_ROADMAP.md §Save and recovery rules
(progress position and revision are untouched, a retried request records no duplicate),
docs/manuals/Administrator.md §Backup · Take a daily snapshot (the same quiescent staging
primitive; off-host copies and recovery drills stay a separate procedure), and AGENTS.md rule 5
(record through an auditable action, never a silent overwrite).

How the shared snapshot primitive is used here: `recovery.copy_staging` runs in its
`omit_lock_files` mode, the mode its own docstring reserves for a command that holds exclusive
maintenance locks throughout. The three transient lock anchors are the locks this command holds,
so they are not copied as book records, and on Windows even the holder cannot read a locked
file's bytes; the durable `.maintenance` hold and `.maintenance-job` records are still copied,
and the daily snapshot helper (scripts/snapshot_books.py) keeps the default mode unchanged.
Because the copy no longer trips over the held locks, every behavior below is exercised here,
with no platform skips: the completed snapshot, the marker contract, and each refusal.

These tests prove: every refusal writes no book record and leaves no partial snapshot, no hold is
bypassed and none is cleared, the existing maintenance locks are honored and released, the
destination may not be the book or the operator or key storage, no web route or wizard step is
added, and the marker contract is one saved row carrying a timestamp only. They deliberately
prove no off-site storage and no restore drill: Administrator.md owns those.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import installation  # noqa: E402
import maintenance  # noqa: E402
import recovery  # noqa: E402

from core import onboarding  # noqa: E402
from core.onboarding_backup import (MARKER_ABSENT, MARKER_AFTER_SKIP, MARKER_ALREADY,  # noqa: E402
                                    MARKER_RECORDED, STEP_KEY, BackupRefused, first_backup)
from core.tests_m12_001 import InstallationFixture, synthetic_profile  # noqa: E402
from core.tests_m12_003 import seed_documents  # noqa: E402

BUSINESS = ("Synthetic IT Shop", "USD")
PROGRESS = {"stage": "in_progress", "revision": 4, "current_step": "payment_account"}


def query(copied, sql, parameters=()):
    """Read one statement straight out of the synthetic book database."""
    connection = sqlite3.connect(str(Path(copied["state"]) / installation.DATABASE_FILE))
    try:
        return connection.execute(sql, parameters).fetchall()
    finally:
        connection.close()


def seed_setup(copied, skipped=False):
    """The synthetic book mid-guided-setup: the business, its BookSetup row at a known stage,
    revision and current step, and optionally the guide's own Skip for now marker for this very
    step (DEC-ONBOARD-008 lets the owner skip). Written straight into the synthetic book."""
    now = "2026-12-22 09:00:00"
    connection = sqlite3.connect(str(Path(copied["state"]) / installation.DATABASE_FILE))
    try:
        business = connection.execute(
            "INSERT INTO core_business (created_at, updated_at, name, postal_address, phone,"
            " contact_details, payment_to, currency, default_payment_term, late_payment_wording,"
            " confirmation_weekday, confirmation_time, followup_weekday, followup_time,"
            " billing_cadence, review_from) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (now, now, BUSINESS[0], "", "", "", "", BUSINESS[1], "net30", "", "fri", "18:00:00",
             "mon", "09:00:00", "weekly", "2026-12-01")).lastrowid
        setup = connection.execute(
            "INSERT INTO core_booksetup (created_at, updated_at, business_id, stage,"
            " current_step, revision) VALUES (?,?,?,?,?,?)",
            (now, now, business, PROGRESS["stage"], PROGRESS["current_step"],
             PROGRESS["revision"])).lastrowid
        if skipped:
            connection.execute(
                "INSERT INTO core_booksetupstep (setup_id, key, status, recorded_at, data)"
                " VALUES (?,?,?,?,?)", (setup, STEP_KEY, "skipped", now, '{"skipped": true}'))
        connection.commit()
    finally:
        connection.close()
    return {"business": business, "setup": setup}


def progress(copied):
    """The guided-setup progress fields this command must never change."""
    return query(copied, "SELECT stage, revision, current_step FROM core_booksetup")[0]


def open_copy(destination):
    """The snapshot's own database, opened read-only."""
    return sqlite3.connect((Path(destination) / installation.DATABASE_FILE).resolve().as_uri()
                           + "?mode=ro", uri=True)


def verified_copy(destination):
    """The same integrity, foreign-key and migration check the recovery copy uses, run here
    independently of the command."""
    with closing(open_copy(destination)) as connection:
        recovery.check_database(connection)
        return sorted(name for name, in connection.execute(
            "SELECT name FROM django_migrations WHERE app='core'"))


def copy_files(destination):
    return sorted(path.relative_to(destination).as_posix()
                  for path in Path(destination).rglob("*") if path.is_file())


def plant(directory):
    """Put a link inside synthetic book storage — the one condition `copy_staging` refuses on
    every platform, a link where a book file belongs. Windows uses a junction (no elevated
    privilege needed), elsewhere a symlink. If the host cannot create either, the test says so."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory.parent / "outside-target"
    target.mkdir(exist_ok=True)
    link = directory / "planted-link"
    if os.name == "nt":
        built = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)],
                               capture_output=True, text=True)
        if built.returncode != 0 or not link.is_junction():
            raise unittest.SkipTest("This Windows host cannot create a junction: "
                                    + (built.stdout + built.stderr).strip())
    else:
        try:
            os.symlink(str(target), str(link))
        except OSError as problem:
            raise unittest.SkipTest("This host cannot create a test symlink: " + str(problem))
    return link


class FirstBackupTests(InstallationFixture):
    """`server.py first-backup <new absolute private directory>` against synthetic books."""

    def setUp(self):
        super().setUp()
        self.destinations = {}  # name -> the directory this test asked the command to create
        self.holders = []

    def tearDown(self):
        for holder in self.holders:
            holder.release()
        super().tearDown()

    def prepare(self, name, seeded=False):
        """One synthetic installation, with document evidence, and (when asked) a book
        mid-guided-setup. Seeding is explicit so a test never carries two setup records."""
        copied = self.copy_book(self.book_a, name)
        copied["documents"] = seed_documents(copied)
        if seeded:
            copied["setup"] = seed_setup(copied)
        return copied

    def destination(self, name="snapshot"):
        directory = Path(self.subtest("dest-" + name))
        (directory / "staging").mkdir(mode=0o700)
        self.destinations[name] = directory / "staging" / name
        return self.destinations[name]

    def environment(self, copied, profile=None):
        """The launcher's isolated environment for one synthetic installation."""
        environment = dict(os.environ, PYTHONPATH=str(ROOT),
                           BOOKS_STATE_DIR=str(copied["state"]),
                           BOOKS_PROFILE=str(copied["directory"] / "profile.json"),
                           BOOKS_INSTALL_RECORD=str(copied["ledger"]))
        environment.pop("DJANGO_TEST_DB", None)
        environment.pop("DJANGO_SECRET_KEY", None)
        (copied["directory"] / "profile.json").write_text(json.dumps(profile or copied["profile"]),
                                                          encoding="utf-8")
        return environment

    def run_launcher(self, copied, *arguments, profile=None):
        """Run the real launcher against one synthetic installation, as an operator would."""
        return subprocess.run([sys.executable, str(NATIVE / "server.py"), *arguments], cwd=ROOT,
                              env=self.environment(copied, profile), capture_output=True,
                              text=True, timeout=600)

    def succeed(self, copied, destination, profile=None):
        result = self.run_launcher(copied, "first-backup", str(destination), profile=profile)
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)

    def refuse(self, copied, destination, profile=None):
        result = self.run_launcher(copied, "first-backup", destination, profile=profile)
        assert result.returncode != 0, result.stdout + result.stderr
        return result.stderr

    def free_locks(self, copied):
        """Every maintenance lock the command used is free again for the next holder."""
        transition = maintenance.transition_lock(0, copied["state"])
        self.assertIsNotNone(transition)
        drain = maintenance.drain(0, copied["state"])
        self.assertIsNotNone(drain)
        drain.release()
        transition.release()

    def hold(self, lock):
        """Keep a maintenance lock held until the test ends."""
        self.holders.append(lock)
        return lock

    def marker_rows(self, copied):
        return query(copied, "SELECT key, status, data FROM core_booksetupstep ORDER BY id")

    def record(self, copied, times=1):
        """Drive the marker recording alone, in a child process, through the launcher's own
        trusted native Django setup (`server.configure` then `django.setup`) against the
        synthetic book database. The recording is what the command performs after a verified
        snapshot, so its contract can be proven without completing a snapshot."""
        script = Path(self.subtest("marker-child")) / "record.py"
        script.write_text(
            "import json, sys\n"
            "sys.path.append({!r}); sys.path.append({!r})\n".format(str(ROOT), str(NATIVE)) +
            "import django, installation, server\n"
            "server.configure(installation.load_profile(server.PROFILE),\n"
            "                 installation.read_key(server.STATE))\n"
            "django.setup()\n"
            "from core.onboarding_backup import _record_marker\n"
            "print(json.dumps([_record_marker() for _ in range(int(sys.argv[1]))]))\n",
            encoding="utf-8")
        result = subprocess.run([sys.executable, str(script), str(times)], cwd=ROOT,
                                env=self.environment(copied), capture_output=True, text=True,
                                timeout=600)
        assert result.returncode == 0, result.stdout + result.stderr
        return json.loads(result.stdout)

    def book_bytes(self, copied):
        """The book's own file digests, so a refusal can be shown to have entered nothing."""
        return {path.relative_to(copied["state"]).as_posix(): hashlib.sha256(path.read_bytes())
                .hexdigest()
                for path in sorted(copied["state"].rglob("*"))
                if path.is_file() and path.name not in maintenance.LOCK_FILES}

    # --- The refusals: nothing is written, nothing is bypassed ------------------------------

    def test_the_command_is_refused_while_a_hold_is_recorded(self):
        copied = self.prepare("frozen")
        seed_setup(copied)
        assert self.run_launcher(copied, "freeze").returncode == 0
        destination = self.destination("frozen")

        stderr = self.refuse(copied, str(destination))
        self.assertIn("while the book is open", stderr)
        self.assertFalse(destination.exists())
        self.assertEqual(self.marker_rows(copied), [])
        # The command did not lift, clear or bypass the recorded hold.
        self.assertEqual(maintenance.status(copied["state"]), maintenance.FROZEN)
        self.free_locks(copied)

    def test_a_maintenance_job_hold_is_refused_not_bypassed(self):
        """The first backup is not a way around the approved maintenance job's own hold
        (M12-004): while any hold is recorded the operator uses freeze then backup."""
        copied = self.prepare("job-hold")
        seed_setup(copied)
        maintenance.write_hold(maintenance.HELD, "job", "synthetic maintenance job",
                               "approved job", source=copied["state"])
        destination = self.destination("job-hold")
        try:
            stderr = self.refuse(copied, str(destination))
            self.assertIn("while the book is open", stderr)
            self.assertFalse(destination.exists())
            self.assertEqual(self.marker_rows(copied), [])
            self.assertEqual(maintenance.status(copied["state"]), maintenance.HELD)
        finally:
            (Path(copied["state"]) / maintenance.STATE_FILE).unlink()  # synthetic cleanup
        self.free_locks(copied)

    def test_a_refused_destination_writes_nothing(self):
        copied = self.prepare("refused-destination")
        seed_setup(copied)
        seeded, before = progress(copied), self.book_bytes(copied)

        missing = Path(self.subtest("missing-parent")) / "staging" / "snapshot"
        self.assertIn("parent directory first", self.refuse(copied, str(missing)))
        self.assertFalse(missing.parent.exists())

        existing = self.destination("existing")
        existing.mkdir(mode=0o700)
        (existing / "keep.txt").write_text("do not touch me", encoding="utf-8")
        self.assertIn("must be a new directory", self.refuse(copied, str(existing)))
        self.assertEqual((existing / "keep.txt").read_text(encoding="utf-8"), "do not touch me")

        self.assertIn("absolute directory", self.refuse(copied, "relative-snapshot"))
        inside = copied["state"] / "staging"
        self.assertIn("outside the book storage", self.refuse(copied, str(inside)))
        self.assertFalse(inside.exists())

        self.assertEqual(self.marker_rows(copied), [])
        self.assertEqual(progress(copied), seeded)   # progress position and revision untouched
        self.assertEqual(self.book_bytes(copied), before)  # the book itself was not entered
        self.free_locks(copied)

    def test_operator_and_key_storage_are_refused_destinations(self):
        """No first backup may be aimed at the book, the installation record, the settings, the
        network storage that carries the installation's certificate authority and leaf keys
        (DEC-NET-010 keeps that recovery package separate) or the release tree."""
        copied = self.prepare("protected")
        seed_setup(copied)  # a real guided-setup row, so "nothing reached the book" is proven
        scratch = Path(self.subtest("protected-storage"))
        network = scratch / "run" / "books-network"
        network.mkdir(parents=True, mode=0o700)
        profile = copied["directory"] / "profile.json"
        profile.write_text(json.dumps(copied["profile"]), encoding="utf-8")
        protected = (copied["state"], copied["ledger"].parent, profile.parent, network, NATIVE)
        candidates = [copied["state"] / "staging", copied["state"], copied["ledger"].parent,
                      copied["ledger"].parent / "snapshot", network / "leaf-copy", scratch / "run",
                      NATIVE / "first-backup-snapshot"]
        for candidate in candidates:
            with self.subTest(str(candidate)):
                before = candidate.exists()
                with self.assertRaises(BackupRefused) as caught:
                    first_backup(copied["state"], profile, copied["ledger"],
                                 NATIVE / "release.json", candidate, protected=protected)
                self.assertIn("outside the book storage", str(caught.exception))
                self.assertEqual(candidate.exists(), before)  # nothing was created or entered
        self.assertEqual(self.marker_rows(copied), [])  # nothing reached the book
        self.free_locks(copied)

    def test_the_command_waits_for_a_busy_transition_then_refuses(self):
        copied = self.prepare("transition-busy")
        seed_setup(copied)
        self.hold(maintenance.transition_lock(5, copied["state"]))
        destination = self.destination("transition-busy")
        stderr = self.refuse(copied, str(destination))
        self.assertIn("transition is in progress", stderr)
        self.assertFalse(destination.exists())
        self.assertEqual(self.marker_rows(copied), [])

    def test_the_command_drains_inflight_work_and_refuses_while_it_runs(self):
        """The exclusive drain is the same admission lock one request or command holds (M12-002):
        a shared holder is in-flight work, and the snapshot refuses rather than copying through
        it."""
        copied = self.prepare("drain-busy")
        seed_setup(copied)
        self.hold(maintenance.admit(copied["state"]))  # one in-flight request, held shared
        destination = self.destination("drain-busy")
        stderr = self.refuse(copied, str(destination))
        self.assertIn("still draining", stderr)
        self.assertFalse(destination.exists())
        self.assertEqual(self.marker_rows(copied), [])

    def test_a_book_the_installer_does_not_match_is_refused(self):
        directory = Path(self.subtest("foreign"))
        copied = {"state": directory / "state", "profile": dict(self.book_b["profile"]),
                  "directory": directory}
        shutil.copytree(self.book_b["state"], copied["state"])
        (directory / "records").mkdir()
        shutil.copy2(self.book_b["ledger"], directory / "records" / "installation.json")
        copied["ledger"] = directory / "records" / "installation.json"
        seed_setup(copied)
        destination = self.destination("foreign")
        stderr = self.refuse(copied, str(destination), profile=self.book_a["profile"])
        self.assertIn("matching record", stderr)
        self.assertFalse(destination.exists())
        self.assertEqual(self.marker_rows(copied), [])

    def test_an_uninitialized_installation_is_refused(self):
        """There is no fresh-install shortcut here: the command needs the paired book, and a blank
        installation stops with the launcher's own guidance."""
        directory = Path(self.subtest("blank-installation"))
        copied = {"directory": directory, "state": directory / "books" / "blank",
                  "ledger": directory / "records" / "blank" / "installation.json",
                  "profile": synthetic_profile()}
        stderr = self.refuse(copied, str(self.destination("blank")))
        self.assertIn("no installed book", stderr)
        self.assertFalse((directory / "books").exists())

    def test_a_copy_that_fails_leaves_no_partial_snapshot_and_no_marker(self):
        """A snapshot that cannot complete is a refusal, not a partial backup: `copy_staging`
        removes its own staging directory, no marker is recorded, and the locks are released."""
        copied = self.prepare("failed-copy")
        seed_setup(copied)
        seeded = progress(copied)
        plant(copied["state"] / "invoices")
        destination = self.destination("failed-copy")

        stderr = self.refuse(copied, str(destination))
        self.assertIn("Unexpected link in book storage", stderr)
        self.assertFalse(destination.exists())  # the partial staging was removed
        self.assertEqual(self.marker_rows(copied), [])
        self.assertEqual(progress(copied), seeded)
        self.assertEqual(maintenance.status(copied["state"]), maintenance.OPEN)
        self.free_locks(copied)

    # --- No new web authority (PERMISSIONS.md: backup is an operator local procedure) ---------

    def test_the_command_adds_no_web_route_or_wizard_step(self):
        from django.urls import get_resolver
        named = {str(name) for name in get_resolver().reverse_dict.keys()}
        self.assertFalse([name for name in named if "backup" in name])
        self.assertNotIn(STEP_KEY, onboarding.step_keys())  # not a browser-offered step yet

    def test_the_marker_contract_is_one_saved_row_with_a_timestamp_only(self):
        """The durable evidence the Overview reminder consumes, recorded against a real migrated
        synthetic book through the launcher's trusted native Django setup: one row per book and
        key, `saved` status, a `completed_at` timestamp and nothing else, and a saved marker is
        never rewritten. A book with no guided-setup record records nothing and gains no row."""
        copied = self.prepare("marker")
        self.assertEqual(self.record(copied, 2), [MARKER_ABSENT, MARKER_ABSENT])
        self.assertEqual(query(copied, "SELECT COUNT(*) FROM core_booksetup"), [(0,)],
                         "the recording never invents a guided-setup row")
        self.assertEqual(query(copied, "SELECT COUNT(*) FROM core_booksetupstep"), [(0,)])

        seed_setup(copied)
        seeded = progress(copied)
        self.assertEqual(self.record(copied), [MARKER_RECORDED])
        rows = self.marker_rows(copied)
        self.assertEqual([(key, status) for key, status, _ in rows], [(STEP_KEY, "saved")])
        evidence = json.loads(rows[0][2])
        self.assertEqual(list(evidence), ["completed_at"])
        self.assertTrue(datetime.fromisoformat(evidence["completed_at"]).tzinfo is not None)
        text = json.dumps(evidence)
        for secret in (str(copied["state"]), "path", "destination", "key", "password", "pairing"):
            self.assertNotIn(secret, text)

        self.assertEqual(self.record(copied, 2), [MARKER_ALREADY, MARKER_ALREADY])
        again = self.marker_rows(copied)
        self.assertEqual(len(again), 1)  # a retried request records no duplicate receipt
        self.assertEqual(json.loads(again[0][2]), evidence)  # the original evidence stands
        self.assertEqual(progress(copied), seeded)  # stage, current_step and revision untouched

    def test_the_recording_turns_the_guides_skip_into_one_saved_row(self):
        """DEC-ONBOARD-008: the guide may Skip for now, and the Overview reminder stays until the
        first successful backup. The completed fact replaces that marker in the same row."""
        copied = self.prepare("marker-skip")
        seed_setup(copied, skipped=True)
        seeded = progress(copied)
        self.assertEqual([(key, status) for key, status, _ in self.marker_rows(copied)],
                         [(STEP_KEY, "skipped")])

        self.assertEqual(self.record(copied), [MARKER_AFTER_SKIP])
        rows = self.marker_rows(copied)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1]), (STEP_KEY, "saved"))
        evidence = json.loads(rows[0][2])
        self.assertEqual(list(evidence), ["completed_at"])  # the skip claim is gone
        self.assertEqual(self.record(copied), [MARKER_ALREADY])
        self.assertEqual(self.marker_rows(copied), rows)
        self.assertEqual(progress(copied), seeded)

    # --- The completed snapshot on an open book ------------------------------------------------

    def test_first_backup_snapshots_an_open_book_and_records_the_marker(self):
        copied = self.prepare("success")
        seed_setup(copied)
        seeded = progress(copied)
        destination = self.destination("first")
        report = self.succeed(copied, destination)

        self.assertEqual(set(report), {"destination", "verified", "members", "bytes", "snapshot",
                                       "setup_marker", "recorded"})
        self.assertTrue(report["verified"])
        self.assertGreater(report["members"], 3)
        self.assertGreater(report["bytes"], 0)
        self.assertEqual(report["setup_marker"], MARKER_RECORDED)
        self.assertTrue(report["recorded"])

        # The snapshot is a new directory holding the verified data root.
        self.assertTrue((destination / installation.DATABASE_FILE).is_file())
        self.assertIn("invoices/INV-1_v1_synthetic.pdf", copy_files(destination))
        self.assertEqual(verified_copy(destination),
                         [name for name, in query(copied, "SELECT name FROM django_migrations"
                                                  " WHERE app='core' ORDER BY name")])
        self.assertEqual(report["snapshot"]["database_migrations"],
                         len(verified_copy(destination)))

        # One durable marker, saved, carrying a timestamp and nothing else.
        rows = self.marker_rows(copied)
        self.assertEqual([row[0] for row in rows], [STEP_KEY])
        self.assertEqual(rows[0][1], "saved")
        evidence = json.loads(rows[0][2])
        self.assertEqual(list(evidence), ["completed_at"])
        self.assertTrue(datetime.fromisoformat(evidence["completed_at"]).tzinfo is not None)
        text = json.dumps(evidence)
        for secret in (str(copied["state"]), str(destination), "pairing", "password", "key"):
            self.assertNotIn(secret, text)

        # Progress position and revision are untouched, and the locks are released.
        self.assertEqual(progress(copied), seeded)
        self.free_locks(copied)

    def test_the_snapshot_carries_the_book_records_and_document_bytes(self):
        """Restore evidence, not a restore claim: the snapshot holds the book's own records and
        every pinned document byte for byte, and it is not a held or serving copy."""
        copied = self.prepare("evidence")
        seed_setup(copied)
        destination = self.destination("evidence")
        self.succeed(copied, destination)

        # Read the delivered directory before opening it: a read-only open of a WAL database can
        # itself leave SQLite's transient companions beside the database.
        names = {Path(name).name for name in copy_files(destination)}
        self.assertFalse(names & maintenance.LOCK_FILES,
                         "the transient lock anchors are the locks this command holds, not book "
                         "records to carry into a snapshot")
        self.assertNotIn(maintenance.STATE_FILE, names)  # an open book holds nothing, and none is invented
        self.assertFalse(names & set(installation.COMPANION_FILES),
                         "the snapshot is the settled db.sqlite3 plus its documents, not that "
                         "database plus an unpinned WAL")

        with closing(open_copy(destination)) as connection:
            recovery.check_database(connection)
            self.assertEqual(connection.execute("SELECT name, currency FROM core_business").fetchall(),
                             [BUSINESS])
            self.assertEqual(connection.execute("SELECT stage, revision, current_step"
                                                " FROM core_booksetup").fetchall(),
                             [(PROGRESS["stage"], PROGRESS["revision"], PROGRESS["current_step"])])
            pinned = (connection.execute("SELECT storage_path, sha256_hex FROM core_invoicepdf")
                      .fetchall()
                      + connection.execute("SELECT storage_path, sha256_hex"
                                           " FROM core_expensereceiptfile").fetchall())
            self.assertEqual(len(pinned), 2)
            for storage_path, digest in pinned:
                relative = Path(storage_path).relative_to(copied["state"])
                self.assertEqual(hashlib.sha256((destination / relative).read_bytes()).hexdigest(),
                                 digest)
            statement = connection.execute("SELECT storage_key, file_sha256"
                                           " FROM ledger_statement_import").fetchone()
            self.assertEqual(hashlib.sha256((destination / "statement-imports"
                                             / statement[0]).read_bytes()).hexdigest(), statement[1])

    def test_a_second_run_records_no_second_marker(self):
        copied = self.prepare("repeat")
        seed_setup(copied)
        first = self.succeed(copied, self.destination("repeat-one"))
        recorded = json.loads(self.marker_rows(copied)[0][2])

        second = self.succeed(copied, self.destination("repeat-two"))
        self.assertEqual(first["setup_marker"], MARKER_RECORDED)
        self.assertEqual(second["setup_marker"], MARKER_ALREADY)
        self.assertFalse(second["recorded"])

        # Both snapshots stand and verify; the book carries exactly one receipt.
        self.assertEqual(verified_copy(self.destinations["repeat-one"]),
                         verified_copy(self.destinations["repeat-two"]))
        rows = self.marker_rows(copied)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1], "saved")
        self.assertEqual(json.loads(rows[0][2]), recorded)  # the original evidence is not rewritten
        self.free_locks(copied)

    def test_two_simultaneous_runs_record_one_receipt(self):
        """Two attempts started together are serialized by the transition lock, so a doubled click
        of the guide's Create first backup records one receipt, not two."""
        copied = self.prepare("race")
        seed_setup(copied)
        children = [subprocess.Popen([sys.executable, str(NATIVE / "server.py"), "first-backup",
                                      str(self.destination("race-one"))], cwd=ROOT,
                                     env=self.environment(copied), stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True),
                    subprocess.Popen([sys.executable, str(NATIVE / "server.py"), "first-backup",
                                      str(self.destination("race-two"))], cwd=ROOT,
                                     env=self.environment(copied), stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True)]
        outcomes = []
        for child in children:
            stdout, stderr = child.communicate(timeout=600)
            assert child.returncode == 0, stdout + stderr
            outcomes.append(json.loads(stdout))

        self.assertEqual(sorted(report["setup_marker"] for report in outcomes),
                         sorted([MARKER_RECORDED, MARKER_ALREADY]))
        self.assertEqual(sum(1 for report in outcomes if report["recorded"]), 1)
        rows = self.marker_rows(copied)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1]), (STEP_KEY, "saved"))
        # Both snapshots stand and verify: the second was a real snapshot, not a replay.
        self.assertEqual(verified_copy(self.destinations["race-one"]),
                         verified_copy(self.destinations["race-two"]))
        self.free_locks(copied)

    def test_the_writer_lock_is_not_taken(self):
        """A serving instance keeps the writable book; the operator snapshot does not evict it and
        does not need it (the same boundary `server.py backup` respects)."""
        copied = self.prepare("writer")
        seed_setup(copied)
        writer, refusal = maintenance.writer_lock(source=copied["state"])
        self.assertIsNotNone(writer, refusal)
        self.hold(writer)
        report = self.succeed(copied, self.destination("writer"))
        self.assertTrue(report["verified"])
        self.assertEqual(len(self.marker_rows(copied)), 1)

    def test_a_book_with_no_guided_setup_record_snapshots_and_records_nothing(self):
        """A book paired before guided setup, or one whose owner never opted in, gets the snapshot
        and no marker: this command never creates a BookSetup row."""
        copied = self.prepare("no-setup")
        report = self.succeed(copied, self.destination("no-setup"))
        self.assertEqual(report["setup_marker"], MARKER_ABSENT)
        self.assertFalse(report["recorded"])
        self.assertTrue(report["verified"])
        self.assertEqual(query(copied, "SELECT COUNT(*) FROM core_booksetupstep"), [(0,)])
        self.assertEqual(query(copied, "SELECT COUNT(*) FROM core_booksetup"), [(0,)])
        verified_copy(self.destinations["no-setup"])

    def test_the_guides_skip_marker_becomes_the_completed_fact_in_one_row(self):
        """DEC-ONBOARD-008: the Overview reminder stays until the first successful backup. The
        guide's Skip for now marker is the same row, updated to saved."""
        copied = self.prepare("skip")
        seed_setup(copied, skipped=True)
        self.assertEqual([(STEP_KEY, "skipped")],
                         [(key, status) for key, status, _ in self.marker_rows(copied)])

        report = self.succeed(copied, self.destination("skip"))
        self.assertEqual(report["setup_marker"], MARKER_AFTER_SKIP)
        self.assertTrue(report["recorded"])
        rows = self.marker_rows(copied)
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0][0], rows[0][1]), (STEP_KEY, "saved"))
        evidence = json.loads(rows[0][2])
        self.assertEqual(list(evidence), ["completed_at"])
        self.assertNotIn("skipped", evidence)

    def test_a_frozen_book_backs_up_normally_after_an_authorized_thaw(self):
        """The refusal leaves the maintenance flow intact: after an authorized thaw the same
        command succeeds on the same book and destination parent."""
        copied = self.prepare("thaw")
        seed_setup(copied)
        assert self.run_launcher(copied, "freeze").returncode == 0
        self.assertIn("while the book is open", self.refuse(copied, str(self.destination("thaw"))))
        assert self.run_launcher(copied, "thaw").returncode == 0
        report = self.succeed(copied, self.destination("thaw-after"))
        self.assertEqual(report["setup_marker"], MARKER_RECORDED)
        self.assertEqual(len(self.marker_rows(copied)), 1)
