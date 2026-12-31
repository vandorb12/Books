"""M12-004 migration job: one explicit one-shot operator conversion of a frozen book.

Synthetic disposable books only. Every book, profile, installation record, release
manifest, recovery copy, rehearsal clone and job record here is created in a temporary
directory and deleted afterwards. No real book, profile, settings file, service state,
timer or host path is read or written, nothing is installed or downloaded, no external
destination outside the test's own temporary tree is touched, and the packaged
`deploy/native/release.json` is only read: the supported prior-to-current pair used
here is a test-only candidate manifest, so no supported release pair and no guest or
platform support is claimed (M12_TICKETS.md OPEN row).

Contract: M12_TICKETS.md 004 ("Compatible replacement requires no conversion. Required
change waits for approval. Retry and interrupted migration cannot duplicate writes or
bypass checks. No silent migration of initialized books"), UPGRADE_ROADMAP.md
§Proposed operator flow steps 3 and 4 and §Release tests, M0_TECHNICAL_PLAN §Backup,
restore, and update gate, M0_RETENTION §Product behavior, PERMISSIONS.md §Authority by
operation, DEC-UPGRADE-001. The return-to-service comparison (M12-005) is not here:
the job deliberately leaves the converted book held.
"""
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import installation  # noqa: E402
import maintenance  # noqa: E402
import migration_job  # noqa: E402
import recovery  # noqa: E402

from core.tests_m12_001 import MANIFEST, applied_names, synthetic_profile  # noqa: E402
from core.tests_m12_003 import DOCUMENTS, seed_documents  # noqa: E402

SERVER = NATIVE / "server.py"
TIMEOUT = 600
MIGRATIONS = [str(name) for name in MANIFEST["migrations"]]
LAST_MIGRATION = MIGRATIONS[-1]
PRIOR_MIGRATIONS = MIGRATIONS[:-1]
PRIOR_HEAD = MIGRATIONS[-2]


def document_digests(state):
    return {relative: hashlib.sha256((Path(state) / relative).read_bytes()).hexdigest()
            for relative in DOCUMENTS}


class MigrationJobTests(unittest.TestCase):
    """One synthetic prior-release book, one current book and one converted book,
    each copied per test."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="books-m12-004-class-")
        cls.root = Path(cls.scratch.name)
        # The prior release the synthetic book was installed with, and the candidate
        # release that declares the prior-to-current pair. Both are test-only files in
        # the test's own temporary tree; deploy/native/release.json is never changed.
        cls.prior_manifest = dict(MANIFEST, migrations=list(PRIOR_MIGRATIONS), migration_head=PRIOR_HEAD,
                                  release="m12.004-prior-synthetic", supported_sources=[])
        cls.candidate_manifest = dict(MANIFEST, release="m12.004-candidate-synthetic",
                                      supported_sources=[PRIOR_HEAD])
        cls.books = {"prior": cls.build_book("prior", cls.prior_manifest, PRIOR_HEAD),
                     "current": cls.build_book("current", MANIFEST, None),
                     "converted": cls.build_converted()}

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    @classmethod
    def migrate(cls, data_dir, target=None):
        """Real Django migrations into an isolated synthetic data directory."""
        environment = dict(os.environ, PYTHONPATH=str(ROOT), DJANGO_DEBUG="1",
                           DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=str(data_dir))
        environment.pop("DJANGO_TEST_DB", None)
        environment.pop("DJANGO_SECRET_KEY", None)
        arguments = [sys.executable, "manage.py", "migrate"] + (["core", target] if target else [])
        arguments += ["--no-input", "--verbosity", "0"]
        result = subprocess.run(arguments, cwd=ROOT, env=environment, capture_output=True,
                                text=True, timeout=TIMEOUT)
        assert result.returncode == 0, result.stdout + result.stderr

    @classmethod
    def build_book(cls, name, manifest, head):
        """Explicit initialization exactly as the launcher performs it, at `head`."""
        state = cls.root / "books" / name
        ledger = cls.root / "records" / name / "installation.json"
        profile = synthetic_profile(release=manifest["release"])
        key = installation.prepare_new(state, profile, manifest, ledger)
        cls.migrate(state, head)
        installation.finalize_new(state, profile, manifest, ledger, installation.identity_of(key))
        return {"state": state, "ledger": ledger, "profile": profile,
                "identity": installation.identity_of(key)}

    @classmethod
    def build_converted(cls):
        """A book the job has already converted and validated, with its hold and
        progress record left in place for the return-to-service gate (M12-005)."""
        book = cls.build_book("converted", cls.prior_manifest, PRIOR_HEAD)
        cls.migrate(book["state"])  # the candidate release's migrations, applied once
        maintenance.write_hold(maintenance.HELD, "job", migration_job.JOB_REASON,
                               migration_job.JOB_ACTOR, source=book["state"])
        migration_job._write_record(book["state"], {
            "version": migration_job.JOB_VERSION, "job": "0" * 16, "phase": migration_job.VALIDATED,
            "reason": "", "binding_sha256": "0" * 64, "plan_sha256": "0" * 64,
            "release": cls.candidate_manifest["release"], "source_head": PRIOR_HEAD,
            "target_head": MANIFEST["migration_head"], "planned": [LAST_MIGRATION]})
        return book

    # --- fixtures ---------------------------------------------------------------------

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-004-")
        self.addCleanup(holder.cleanup)
        return holder.name

    def fresh(self, name, base="prior"):
        """An independent copy of one class-level synthetic book."""
        book = self.books[base]
        directory = Path(self.subtest(name))
        shutil.copytree(book["state"], directory / "state")
        (directory / "records").mkdir(mode=0o700)
        shutil.copy2(book["ledger"], directory / "records" / "installation.json")
        prior = directory / "prior-release.json"
        prior.write_text(json.dumps(self.prior_manifest, sort_keys=True), encoding="utf-8")
        candidate = directory / "candidate-release.json"
        candidate.write_text(json.dumps(self.candidate_manifest, sort_keys=True), encoding="utf-8")
        profile_path = directory / "profile.json"
        profile_path.write_text(json.dumps(book["profile"]), encoding="utf-8")
        return {"state": directory / "state", "ledger": directory / "records" / "installation.json",
                "profile": dict(book["profile"]), "directory": directory, "prior": prior,
                "candidate": candidate, "identity": book["identity"]}

    def destination(self, name="recovery-copy"):
        directory = Path(self.subtest("dest-" + name))
        (directory / "off-host").mkdir(mode=0o700)
        return directory / "off-host" / name

    def launcher(self, copied, *arguments):
        environment = dict(os.environ, PYTHONPATH=str(ROOT), BOOKS_STATE_DIR=str(copied["state"]),
                           BOOKS_PROFILE=str(copied["directory"] / "profile.json"),
                           BOOKS_INSTALL_RECORD=str(copied["ledger"]))
        environment.pop("DJANGO_TEST_DB", None)
        environment.pop("DJANGO_SECRET_KEY", None)
        return subprocess.run([sys.executable, str(SERVER), *arguments], cwd=str(ROOT), env=environment,
                              capture_output=True, text=True, timeout=TIMEOUT)

    def freeze(self, copied):
        result = self.launcher(copied, "freeze")
        assert result.returncode == 0, result.stdout + result.stderr
        return result

    def backup(self, copied, destination=None):
        """The M12-003 copy, taken with the release the book is installed with."""
        destination = destination or self.destination()
        report = recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                      copied["ledger"], copied["prior"], destination)
        return report, destination

    def job(self, copied, destination, approval=None, manifest=None):
        return migration_job.run(copied["state"], copied["directory"] / "profile.json", copied["ledger"],
                                 manifest or copied["candidate"], destination, approval=approval)

    def prepared(self, name="prepared"):
        """A frozen prior book with a verified recovery copy of its current state."""
        copied = self.fresh(name)
        copied["documents"] = seed_documents(copied)
        self.freeze(copied)
        _report, destination = self.backup(copied)
        return copied, destination

    def applied(self, copied):
        return applied_names(copied["state"] / "db.sqlite3")

    # --- what this release may do to this book ----------------------------------------

    def test_a_compatible_book_needs_no_conversion(self):
        copied = self.fresh("compatible", base="current")
        self.freeze(copied)
        before = self.applied(copied)
        report = self.job(copied, self.destination())
        self.assertEqual(report["conversion"], "not required")
        self.assertEqual(report["source_head"], MANIFEST["migration_head"])
        self.assertEqual(report["target_head"], MANIFEST["migration_head"])
        self.assertNotIn("planned", report)
        self.assertEqual(self.applied(copied), before)
        self.assertIsNone(migration_job.read_record(copied["state"]))
        self.assertEqual(maintenance.read_hold(copied["state"])["kind"], "operator")
        # The same answer through the real launcher command, with the packaged manifest.
        command = self.launcher(copied, "migrate-job", str(self.destination("compatible-copy")))
        self.assertEqual(command.returncode, 0, command.stdout + command.stderr)
        self.assertEqual(json.loads(command.stdout)["conversion"], "not required")
        self.assertEqual(self.applied(copied), before)

    def test_an_unsupported_jump_names_the_required_intermediate_release(self):
        copied = self.fresh("unsupported")
        self.freeze(copied)
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, self.destination(), manifest=NATIVE / "release.json")
        self.assertIn("Unsupported jump", str(caught.exception))
        self.assertIn(PRIOR_HEAD, str(caught.exception))
        self.assertIn("intermediate release", str(caught.exception))
        self.assertEqual(self.applied(copied), sorted(PRIOR_MIGRATIONS))
        self.assertIsNone(migration_job.read_record(copied["state"]))

    def test_a_downgrade_is_refused(self):
        copied = self.fresh("downgrade", base="current")
        connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
        connection.execute("INSERT INTO django_migrations (app, name, applied) VALUES "
                           "('core', '0099_from_a_newer_release', '2026-12-18 09:00:00')")
        connection.commit()
        connection.close()
        self.freeze(copied)
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, self.destination())
        self.assertIn("will not downgrade", str(caught.exception))
        self.assertEqual(self.applied(copied), sorted(MIGRATIONS + ["0099_from_a_newer_release"]))

    def test_a_candidate_manifest_this_tree_cannot_account_for_is_refused(self):
        copied = self.fresh("candidate-mismatch")
        unplanned = dict(self.candidate_manifest, migrations=MIGRATIONS + ["0098_invented_release"],
                         migration_head="0098_invented_release", supported_sources=[PRIOR_HEAD])
        copied["candidate"].write_text(json.dumps(unplanned, sort_keys=True), encoding="utf-8")
        self.freeze(copied)
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, self.destination())
        self.assertIn("does not match the migrations in this release tree", str(caught.exception))
        self.assertEqual(self.applied(copied), sorted(PRIOR_MIGRATIONS))

    def test_the_packaged_release_manifest_accepts_only_v01(self):
        packaged = installation.load_manifest(NATIVE / "release.json")
        self.assertEqual(packaged["supported_sources"], ["0070_book_setup"])
        self.assertIn("verified recovery copy", packaged["supported_sources_status"])
        self.assertEqual(packaged["migration_head"], MANIFEST["migration_head"])
        # The pair used by these tests is a test-only candidate release, not a claim.
        self.assertEqual(self.candidate_manifest["supported_sources"], [PRIOR_HEAD])

    # --- the gates before anything is converted ---------------------------------------

    def test_the_job_refuses_without_an_operator_freeze(self):
        copied = self.fresh("open")
        seed_documents(copied)
        before = self.applied(copied)
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, self.destination())
        self.assertIn("Enter maintenance first", str(caught.exception))
        self.assertEqual(self.applied(copied), before)

    def test_the_job_refuses_a_book_a_maintenance_job_already_holds(self):
        copied = self.fresh("job-held")
        seed_documents(copied)
        maintenance.write_hold(maintenance.HELD, "job", migration_job.JOB_REASON,
                               migration_job.JOB_ACTOR, source=copied["state"])
        before = self.applied(copied)
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, self.destination())
        self.assertIn("does not re-run itself", str(caught.exception))
        self.assertEqual(self.applied(copied), before)

    def test_the_job_refuses_without_a_verified_recovery_copy(self):
        copied, _destination = self.prepared("no-copy")
        missing = self.destination("absent")  # destination() names a new directory that was never written
        before = self.applied(copied)
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, missing)
        self.assertIn("verified recovery copy", str(caught.exception))
        self.assertEqual(self.applied(copied), before)
        self.assertIsNone(migration_job.read_record(copied["state"]))

    def test_a_stale_recovery_copy_is_refused_even_for_the_same_book(self):
        for change in ("document", "database"):
            with self.subTest(change=change):
                copied, destination = self.prepared("stale-" + change)
                if change == "document":
                    path = copied["state"] / "receipts" / "synthetic-proof.pdf"
                    path.write_bytes(path.read_bytes() + b"added after the copy\n")
                else:
                    connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
                    connection.execute("INSERT INTO core_client (created_at, updated_at, name, email,"
                                       " default_payment_term, late_payment_wording, is_active,"
                                       " contact_details, phone, postal_address) VALUES"
                                       " (?,?,?,?,?,?,?,?,?,?)",
                                       ("2026-12-18 09:00:00", "2026-12-18 09:00:00", "Added later", "",
                                        "net30", "", 1, "", "", ""))
                    connection.commit()
                    connection.close()
                before = self.applied(copied)
                with self.assertRaises(migration_job.MigrationError) as caught:
                    self.job(copied, destination)
                self.assertIn("stale", str(caught.exception))
                self.assertIn("new recovery copy", str(caught.exception))
                self.assertEqual(self.applied(copied), before)
                self.assertIsNone(migration_job.read_record(copied["state"]))
                self.assertTrue(recovery.verify_copy(destination)["verified"],
                                "the copy itself was damaged by the staleness check")

    def test_the_launcher_command_gates_the_job_before_the_book_is_touched(self):
        copied = self.fresh("launcher-gates")
        seed_documents(copied)
        before = self.applied(copied)
        refused = self.launcher(copied, "migrate-job", str(self.destination("gate-copy")))
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("frozen", refused.stdout + refused.stderr)
        self.freeze(copied)
        missing_arguments = self.launcher(copied, "migrate-job")
        self.assertEqual(missing_arguments.returncode, 1, missing_arguments.stdout + missing_arguments.stderr)
        self.assertIn("needs the verified recovery copy directory", missing_arguments.stderr)
        self.assertEqual(self.applied(copied), before)
        no_copy = self.launcher(copied, "migrate-job", str(self.destination("absent-copy")))
        self.assertEqual(no_copy.returncode, 1, no_copy.stdout + no_copy.stderr)
        self.assertIn("Migration job refused", no_copy.stdout + no_copy.stderr)
        # The packaged manifest declares no supported pair, so the real command names
        # the intermediate release instead of converting anything.
        _report, destination = self.backup(copied)
        jump = self.launcher(copied, "migrate-job", str(destination))
        self.assertEqual(jump.returncode, 1, jump.stdout + jump.stderr)
        self.assertIn("Unsupported jump", jump.stdout + jump.stderr)
        self.assertEqual(self.applied(copied), sorted(PRIOR_MIGRATIONS))
        self.assertIsNone(migration_job.read_record(copied["state"]))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.FROZEN)

    # --- rehearsal, approval, conversion ---------------------------------------------

    def test_the_job_rehearses_then_waits_for_approval_and_converts_once(self):
        copied, destination = self.prepared("plan-then-approve")
        before = self.applied(copied)
        documents = document_digests(copied["state"])
        copy_sha256 = recovery.facts(destination)["copy_sha256"]

        plan = self.job(copied, destination)
        self.assertEqual(plan["conversion"], "awaiting approval")
        self.assertEqual(plan["phase"], migration_job.REHEARSED)
        self.assertEqual(plan["source_head"], PRIOR_HEAD)
        self.assertEqual(plan["target_head"], MANIFEST["migration_head"])
        self.assertEqual(plan["planned"], [LAST_MIGRATION])
        self.assertEqual(plan["rehearsal_head"], MANIFEST["migration_head"])  # the real migrations ran
        self.assertRegex(plan["approval"], r"^[0-9a-f]{64}$")
        # Rehearsal only: the live book is still the prior release, still frozen by the operator.
        self.assertEqual(self.applied(copied), before)
        hold = maintenance.read_hold(copied["state"])
        self.assertEqual((hold["kind"], hold["status"]), ("operator", maintenance.FROZEN))
        record = migration_job.read_record(copied["state"])
        self.assertEqual(record["phase"], migration_job.REHEARSED)
        self.assertEqual(record["plan_sha256"], plan["approval"])
        self.assertEqual(record["source_head"], PRIOR_HEAD)
        # The rehearsal clone is disposable and the verified backup is untouched.
        leftovers = [path.name for path in destination.parent.iterdir()
                     if path.name.startswith(destination.name + "-rehearsal")]
        self.assertEqual(leftovers, [])
        self.assertEqual(recovery.facts(destination)["copy_sha256"], copy_sha256)
        self.assertTrue(recovery.verify_copy(destination)["verified"])
        self.assertEqual(document_digests(copied["state"]), documents)

        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, destination, approval="f" * 64)
        self.assertIn("does not match", str(caught.exception))
        self.assertEqual(self.applied(copied), before)
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.REHEARSED)

        converted = self.job(copied, destination, approval=plan["approval"])
        self.assertEqual(converted["conversion"], "converted")
        self.assertEqual(converted["phase"], migration_job.VALIDATED)
        self.assertEqual(converted["approval"], plan["approval"])
        self.assertEqual(converted["plan_sha256"], plan["approval"])
        self.assertEqual(converted["migration_head"], MANIFEST["migration_head"])
        self.assertEqual(converted["migrations"], len(MIGRATIONS))
        self.assertEqual(converted["evidence_rows"], len(DOCUMENTS))
        # The book files that must travel unchanged: the three documents plus the
        # signing key and the initialization record.
        self.assertEqual(converted["book_files"], len(DOCUMENTS) + 2)
        self.assertEqual(self.applied(copied), sorted(MIGRATIONS))
        self.assertEqual(document_digests(copied["state"]), documents, "the conversion changed a document")
        self.assertEqual(recovery.facts(destination)["copy_sha256"], copy_sha256,
                         "the conversion changed the verified backup")
        # The job holds the book open for the return-to-service gate (M12-005).
        hold = maintenance.read_hold(copied["state"])
        self.assertEqual((hold["kind"], hold["status"]), ("job", maintenance.HELD))
        self.assertEqual(hold["actor"], migration_job.JOB_ACTOR)
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.VALIDATED)
        refused = self.launcher(copied, "thaw")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("approved maintenance job", refused.stdout + refused.stderr)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

    def test_the_approval_digest_is_bound_to_source_candidate_and_rehearsal(self):
        copied, destination = self.prepared("binding")
        before = self.applied(copied)
        plan = self.job(copied, destination)
        # A different candidate release (different manifest bytes) is a different plan, so
        # the digest the earlier rehearsal reported authorizes nothing.
        copied["candidate"].write_text(json.dumps(dict(self.candidate_manifest,
                                                       release="m12.004-other-candidate"),
                                                  sort_keys=True), encoding="utf-8")
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, destination, approval=plan["approval"])
        self.assertIn("does not match", str(caught.exception))
        self.assertIn("rehearsal", str(caught.exception))
        self.assertEqual(self.applied(copied), before)
        self.assertNotEqual(migration_job.read_record(copied["state"])["plan_sha256"], plan["approval"])
        # A plan that converted nothing is made afresh for the changed candidate, so the
        # recorded plan does not dead-end the operator: the fresh run reports a fresh digest.
        again = self.job(copied, destination)
        self.assertEqual(again["conversion"], "awaiting approval")
        self.assertNotEqual(again["approval"], plan["approval"])
        self.assertEqual(again["approval"], migration_job.read_record(copied["state"])["plan_sha256"])
        self.assertEqual(self.applied(copied), before)
        # A different source state is a different plan too, and the stale copy is refused.
        copied["candidate"].write_text(json.dumps(self.candidate_manifest, sort_keys=True), encoding="utf-8")
        path = copied["state"] / "invoices" / "INV-1_v1_synthetic.pdf"
        path.write_bytes(path.read_bytes() + b"changed after the rehearsal\n")
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, destination)
        self.assertIn("stale", str(caught.exception))
        self.assertEqual(self.applied(copied), before)

    def test_a_recorded_plan_that_converted_nothing_does_not_block_a_fresh_plan(self):
        # The recorded rehearsal must not strand the operator: the job can be run again,
        # against a new verified copy of the same frozen book, and it rehearses and reports
        # its digest afresh instead of refusing because a plan is already on record.
        copied, first_copy = self.prepared("replanned")
        before = self.applied(copied)
        first = self.job(copied, first_copy)
        self.assertEqual(first["conversion"], "awaiting approval")
        self.assertEqual(self.applied(copied), before)
        # The unconverted prior book cannot be reopened under this release: thaw refuses
        # the incompatible schema, so the book stays frozen until it is converted or the
        # verified copy is restored.
        refused = self.launcher(copied, "thaw")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("not exactly compatible", refused.stdout + refused.stderr)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.FROZEN)
        _report, second_copy = self.backup(copied)
        again = self.job(copied, second_copy)
        self.assertEqual(again["conversion"], "awaiting approval")
        # A new copy is its own bytes, so the earlier plan's digest does not carry over to
        # it: the job rehearses again and reports a fresh digest instead of refusing.
        self.assertNotEqual(again["copy_sha256"], first["copy_sha256"])
        self.assertNotEqual(again["approval"], first["approval"])
        self.assertEqual(self.applied(copied), before)
        converted = self.job(copied, second_copy, approval=again["approval"])
        self.assertEqual(converted["conversion"], "converted")
        self.assertEqual(converted["approval"], again["approval"])
        self.assertEqual(self.applied(copied), sorted(MIGRATIONS))
        self.assertEqual(maintenance.read_hold(copied["state"])["kind"], "job")
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.VALIDATED)
        self.assertTrue(recovery.verify_copy(first_copy)["verified"], "the first copy was disturbed")

    def test_a_changed_copy_after_the_rehearsal_is_refused_before_converting(self):
        copied, destination = self.prepared("copy-changed")
        before = self.applied(copied)
        plan = self.job(copied, destination)
        member = destination / "books" / "receipts" / "synthetic-proof.pdf"
        member.write_bytes(member.read_bytes() + b"tampered\n")
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, destination, approval=plan["approval"])
        self.assertIn("verified recovery copy", str(caught.exception))
        self.assertEqual(self.applied(copied), before)

    # --- failure and interruption -----------------------------------------------------

    def test_a_failed_migration_step_keeps_the_book_held_and_records_the_failure(self):
        copied, destination = self.prepared("failed-step")
        before = self.applied(copied)
        plan = self.job(copied, destination)
        real_apply = migration_job._apply

        def failing(books, *args, **kwargs):
            if Path(books).resolve() == copied["state"].resolve():
                return subprocess.CompletedProcess(["manage.py", "migrate"], 1, "",
                                                   "simulated migration failure")
            return real_apply(books, *args, **kwargs)

        with patch.object(migration_job, "_apply", failing):
            with self.assertRaises(migration_job.MigrationError) as caught:
                self.job(copied, destination, approval=plan["approval"])
        self.assertIn("simulated migration failure", str(caught.exception))
        self.assertIn("stays held", str(caught.exception))
        self.assertEqual(self.applied(copied), before, "a failed migration wrote into the book")
        hold = maintenance.read_hold(copied["state"])
        self.assertEqual((hold["kind"], hold["status"]), ("job", maintenance.HELD))
        record = migration_job.read_record(copied["state"])
        self.assertEqual(record["phase"], migration_job.FAILED)
        self.assertIn("simulated migration failure", record["reason"])
        # No automatic retry: the recorded failure has to be dealt with first.
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, destination, approval=plan["approval"])
        self.assertIn("recorded phase failed", str(caught.exception))
        self.assertIn("does not resume or retry", str(caught.exception))
        self.assertEqual(self.applied(copied), before)

    def test_an_interrupted_job_stays_held_and_cannot_be_resumed(self):
        copied, destination = self.prepared("interrupted")
        before = self.applied(copied)
        plan = self.job(copied, destination)
        real_apply = migration_job._apply

        def crash(books, *args, **kwargs):
            if Path(books).resolve() == copied["state"].resolve():
                raise KeyboardInterrupt  # the operator's process stops mid-conversion
            return real_apply(books, *args, **kwargs)

        with patch.object(migration_job, "_apply", crash):
            with self.assertRaises(KeyboardInterrupt):
                self.job(copied, destination, approval=plan["approval"])
        record = migration_job.read_record(copied["state"])
        self.assertEqual(record["phase"], migration_job.CONVERTING)  # the durable pre-conversion marker
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        self.assertEqual(self.applied(copied), before)
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, destination, approval=plan["approval"])
        self.assertIn("recorded phase converting", str(caught.exception))
        self.assertIn("restore the verified recovery copy", str(caught.exception))
        self.assertEqual(self.applied(copied), before)
        refused = self.launcher(copied, "thaw")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

    def test_a_recorded_job_is_one_shot_and_a_second_run_applies_nothing(self):
        copied = self.fresh("one-shot", base="converted")
        before = self.applied(copied)
        self.assertEqual(before, sorted(MIGRATIONS))
        with self.assertRaises(migration_job.MigrationError) as caught:
            self.job(copied, self.destination("one-shot-copy"), approval="0" * 64)
        self.assertIn("already run against this book", str(caught.exception))
        self.assertIn("recorded phase validated", str(caught.exception))
        self.assertIn("one-shot", str(caught.exception))
        self.assertEqual(self.applied(copied), before)
        # And the same book through the launcher command: the ordinary commands refuse
        # while the job hold is recorded, so nothing can be converted twice.
        refused = self.launcher(copied, "migrate-job", str(self.destination("one-shot-copy2")), "0" * 64)
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("frozen", refused.stdout + refused.stderr)
        self.assertEqual(self.applied(copied), before)

    def test_ordinary_startup_and_operator_commands_never_migrate_a_held_book(self):
        copied = self.fresh("never-migrates", base="converted")
        before = self.applied(copied)
        expectations = {"init": 0, "preflight": 1, "migrate": 1, "scan_reminders": 1, "check": 1}
        for command, expected in expectations.items():
            with self.subTest(command=command):
                result = self.launcher(copied, command)
                self.assertEqual(result.returncode, expected, result.stdout + result.stderr)
        self.assertEqual(self.applied(copied), before, "an ordinary startup applied a migration")
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        status = json.loads(self.launcher(copied, "status").stdout)
        self.assertEqual(status["maintenance"], maintenance.HELD)
        self.assertEqual(status["migration_job"]["job_phase"], migration_job.VALIDATED)
        self.assertEqual(status["migration_job"]["job_target_head"], MANIFEST["migration_head"])
        self.assertEqual(status["storage"], "book")  # the job record does not break recognition
        self.assertNotIn("Unmanaged file", json.dumps(status))
        self.assertIn("maintenance hold", json.dumps(status["reasons"]))

    def test_the_job_record_survives_a_restart_and_still_blocks_a_second_conversion(self):
        copied = self.fresh("durable", base="converted")
        before = self.applied(copied)
        self.assertTrue((copied["state"] / maintenance.JOB_FILE).is_file())
        if os.name == "posix":
            self.assertEqual(installation.private_bits(copied["state"] / maintenance.JOB_FILE), 0)
        restarted = self.launcher(copied, "init")
        self.assertEqual(restarted.returncode, 0, restarted.stdout + restarted.stderr)
        self.assertIn('"maintenance": "held"', restarted.stdout)
        self.assertEqual(self.applied(copied), before)
        with self.assertRaises(migration_job.MigrationError):
            self.job(copied, self.destination("durable-copy"))
        self.assertEqual(self.applied(copied), before)

    # --- the packaged layout (no manage.py, bundled vendor, isolated flags) -----------

    def build_packaged_layout(self, packaged, vendor):
        """Copy the packaged launcher layout the build installs into /opt/books: the
        launcher modules at the application root, core/, config/, templates/ and the
        bundled vendor beside them, and deliberately no manage.py. The vendor is the
        bundled Linux vendor the payload carries, referenced so the isolated child can
        only reach Django through it."""
        packaged = Path(packaged)
        packaged.mkdir(mode=0o700)
        for folder, suffixes in (("core", {".py"}), ("config", {".py"}),
                                 ("templates", {".html", ".js", ".css"})):
            for file in sorted((ROOT / folder).rglob("*")):
                if file.suffix not in suffixes or file.name.startswith("tests"):
                    continue
                target = packaged / file.relative_to(ROOT)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(file, target)
        for name in ("server.py", "installation.py", "maintenance.py", "recovery.py",
                     "migration_job.py", "release.json"):
            shutil.copy2(NATIVE / name, packaged / name)
        link = packaged / "vendor"
        link.mkdir(mode=0o700)
        for entry in Path(vendor).iterdir():
            os.symlink(str(entry), str(link / entry.name))
        return packaged

    @unittest.skipUnless(os.name == "posix", "the packaged layout uses the bundled Linux vendor")
    def test_a_packaged_layout_without_manage_py_converts_with_bundled_vendor(self):
        """A real synthetic conversion through the copied packaged layout — no manage.py,
        Django only from the bundled vendor, and the child started with the isolated
        -I -B -S flags the packaged service uses (M12-004; M0_TECHNICAL_PLAN §Backup,
        restore, and update gate). The packaged job must convert a prior book to this
        release's head exactly, leave the book held, and not disturb the verified copy."""
        try:
            import django  # noqa: F401  (only to locate the bundled vendor in the guest)
        except ImportError as problem:
            self.skipTest("no importable vendor in this guest: " + str(problem))
        vendor = Path(os.environ.get("BOOKS_VENDOR_DIR") or Path(django.__file__).resolve().parents[1])
        if not (vendor / "django").is_dir():
            self.skipTest("the bundled vendor is not present in this guest: " + str(vendor))

        directory = Path(self.subtest("packaged"))
        packaged = self.build_packaged_layout(directory / "opt-books", vendor)
        self.assertFalse((packaged / "manage.py").exists(), "the packaged layout must have no manage.py")

        # A real synthetic prior-release book, frozen, with a verified recovery copy.
        copied = self.fresh("packaged-book")
        copied["documents"] = seed_documents(copied)
        self.freeze(copied)
        _report, destination = self.backup(copied)
        before = self.applied(copied)
        copy_sha256 = recovery.facts(destination)["copy_sha256"]
        self.assertEqual(before, sorted(PRIOR_MIGRATIONS))

        # An isolated child reaches Django only through the copied bundled vendor.
        probe = subprocess.run([sys.executable, "-I", "-B", "-S", "-c",
                                "import sys; sys.path[:0] = sys.argv[1:]; import django; print(django.__file__)",
                                str(packaged), str(packaged / "vendor")],
                               capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(probe.returncode, 0, probe.stdout + probe.stderr)
        imported = Path(probe.stdout.strip())
        self.assertTrue(imported.is_relative_to(packaged / "vendor"),
                        "the isolated child did not import Django from the bundled vendor: " + str(imported))

        # Run the packaged job exactly as the packaged launcher would: isolated, no manage.py.
        driver = (
            "import sys, json\n"
            "packaged, state, profile, ledger, manifest, copy = sys.argv[1:7]\n"
            "sys.path[:0] = [packaged]\n"
            "import migration_job\n"
            "plan = migration_job.run(state, profile, ledger, manifest, copy)\n"
            "if plan.get('conversion') != 'awaiting approval':\n"
            "    print(json.dumps({'stage': 'plan', 'plan': plan})); sys.exit(3)\n"
            "done = migration_job.run(state, profile, ledger, manifest, copy, approval=plan['approval'])\n"
            "print(json.dumps({'stage': 'done', 'plan': plan, 'converted': done}))\n"
        )
        result = subprocess.run([sys.executable, "-I", "-B", "-S", "-c", driver,
                                 str(packaged), str(copied["state"]), str(copied["directory"] / "profile.json"),
                                 str(copied["ledger"]), str(copied["candidate"]), str(destination)],
                                capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(report["stage"], "done", report)
        converted = report["converted"]
        self.assertEqual(converted["conversion"], "converted")
        self.assertEqual(converted["phase"], migration_job.VALIDATED)
        self.assertEqual(converted["migration_head"], MANIFEST["migration_head"])
        self.assertEqual(converted["migrations"], len(MIGRATIONS))
        # A real conversion happened in the book: the applied set is now this release's.
        self.assertEqual(self.applied(copied), sorted(MIGRATIONS))
        # The verified copy is untouched, and the book stays held for the return-to-service gate.
        self.assertEqual(recovery.facts(destination)["copy_sha256"], copy_sha256)
        self.assertTrue(recovery.verify_copy(destination)["verified"])
        hold = maintenance.read_hold(copied["state"])
        self.assertEqual((hold["kind"], hold["status"]), ("job", maintenance.HELD))
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.VALIDATED)
