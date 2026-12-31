"""M12-005 return to service: the operator gate after a verified conversion, the
compatible replacement path, the clean rollback drill, and the exclusive cutover that returns a
staged rollback target to service under its own matching prior release while retiring the
original book's release.

Synthetic disposable books only. Every book, profile, installation record, release
manifest, recovery copy, restored target and job record here is created in a temporary
directory and deleted afterwards. No real book, profile, settings file, service state,
timer or host path is read or written, nothing is installed or downloaded, no external
destination outside the test's own temporary tree is touched, and the packaged
`deploy/native/release.json` is only read: the prior-to-current pair used here is a
test-only candidate manifest, so no supported release pair and no guest or platform
support is claimed (M12_TICKETS.md OPEN row).

Contract: M12_TICKETS.md 005 ("Failed check holds freeze. Restore matching old files
and state, invalidate sessions and stale forms. Preserve both versions if writes
resumed"), UPGRADE_ROADMAP.md §Proposed operator flow steps 5 and 6 and §Release tests,
M0_TECHNICAL_PLAN §Backup, restore, and update gate, M0_RETENTION §Product behavior,
PERMISSIONS.md §Authority by operation (a restore invalidates sessions and stale
submissions), DEC-UPGRADE-001. The migration job itself (M12-004) is tested in
core.tests_m12_004; here it is exercised to produce real converted books.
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
import return_service  # noqa: E402

from core.tests_m12_001 import MANIFEST, applied_names, synthetic_profile  # noqa: E402
from core.tests_m12_003 import DOCUMENTS, seed_documents  # noqa: E402
from core.tests_m12_004 import PRIOR_HEAD, PRIOR_MIGRATIONS, document_digests  # noqa: E402

SERVER = NATIVE / "server.py"
TIMEOUT = 600
#: The apps a real book carries beside core. The core migration head is what the
#: upgrade flow compares, so these are applied by name and core stays at its head.
SUPPORT_APPS = ("contenttypes", "auth", "sessions")


def seed_business(copied):
    """Non-empty operational facts written straight into the synthetic book:
    the business reminder schedule, an owner login, a posted journal pair (balances),
    an issued invoice with an applied payment (receivables), a work week, and two
    stale stored sessions."""
    state = copied["state"]
    now = "2026-12-18 09:00:00"
    connection = sqlite3.connect(str(state / "db.sqlite3"))
    try:
        client = connection.execute("SELECT id FROM core_client ORDER BY id LIMIT 1").fetchone()[0]
        invoice = connection.execute("SELECT id FROM core_invoice ORDER BY id LIMIT 1").fetchone()[0]
        connection.execute("UPDATE core_invoice SET frozen_service_cents = ?, frozen_reimbursements_cents"
                           " = 0, frozen_total_cents = ?, frozen_terms = ? WHERE id = ?",
                           (10000, 10000, "Net 30", invoice))
        connection.execute("INSERT INTO core_business (created_at, updated_at, name, postal_address,"
                           " phone, contact_details, payment_to, currency, default_payment_term,"
                           " late_payment_wording, confirmation_weekday, confirmation_time,"
                           " followup_weekday, followup_time, billing_cadence, review_from)"
                           " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                           (now, now, "Synthetic IT Shop", "", "", "", "", "USD", "net30", "",
                            "fri", "18:00:00", "mon", "09:00:00", "weekly", "2026-11-01"))
        connection.execute("INSERT INTO auth_user (password, last_login, is_superuser, username,"
                           " first_name, last_name, email, is_staff, is_active, date_joined)"
                           " VALUES (?,?,?,?,?,?,?,?,?,?)",
                           ("pbkdf2_sha256$1000$synthetic$owner", None, 1, "owner", "", "", "", 1, 1, now))
        account = connection.execute("INSERT INTO core_financialaccount (created_at, updated_at, name,"
                                     " account_type, ownership, institution, last4, currency, is_active)"
                                     " VALUES (?,?,?,?,?,?,?,?,?)",
                                     (now, now, "Synthetic Checking", "checking", "business",
                                      "Synthetic Bank", "4321", "USD", 1)).lastrowid
        accounts = [row[0] for row in connection.execute(
            "SELECT id FROM core_ledgeraccount ORDER BY id LIMIT 2")]
        entry = connection.execute("INSERT INTO ledger_journal_entry (entry_type, status,"
                                   " economic_date, recorded_at, actor, reason, currency, event_key,"
                                   " source_refs, sealed_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                                   ("normal", "posted", "2026-12-01", now, "synthetic-operator",
                                    "synthetic receipt", "USD", "m12-005-synthetic", "[]", None)).lastrowid
        for direction in ("debit", "credit"):
            connection.execute("INSERT INTO ledger_journal_line (entry_id, account_id, direction,"
                               " amount_cents, currency, memo, recorded_at) VALUES (?,?,?,?,?,?,?)",
                               (entry, accounts[0 if direction == "debit" else 1], direction, 10000,
                                "USD", "synthetic", now))
        payment = connection.execute("INSERT INTO core_clientpayment (client_id, request_id,"
                                     " amount_cents, currency, status, received_on,"
                                     " destination_account_id, reference, evidence_note,"
                                     " consumed_cents, reserved_cents, recorded_by, recorded_at,"
                                     " confirmed_by, needs_review, review_note)"
                                     " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                                     (client, "2" * 32, 10000, "USD", "received", "2026-12-05", account,
                                      "", "", 4000, 0, "synthetic-operator", now, "synthetic-operator",
                                      0, "")).lastrowid
        connection.execute("INSERT INTO core_paymentapplication (payment_id, invoice_id, amount_cents,"
                           " effective_date, status, actor, created_at, component_review_status,"
                           " component_note, funding_kind, legacy_review_signature)"
                           " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                           (payment, invoice, 4000, "2026-12-05", "applied", "synthetic-operator",
                            now, "unreviewed", "", "direct", "")).lastrowid
        service = connection.execute("INSERT INTO core_service (created_at, updated_at, name, is_active)"
                                     " VALUES (?,?,?,?)", (now, now, "Synthetic Support", 1)).lastrowid
        engagement = connection.execute("INSERT INTO core_engagement (created_at, updated_at, client_id,"
                                        " service_id, description, expected_weekly_hours,"
                                        " default_payment_term, late_payment_wording, is_active)"
                                        " VALUES (?,?,?,?,?,?,?,?,?)",
                                        (now, now, client, service, "Synthetic engagement", 40, "", "", 1)).lastrowid
        connection.execute("INSERT INTO core_workweek (engagement_id, service_start_date,"
                           " service_end_date, baseline_hours, status, revision, created_at, updated_at)"
                           " VALUES (?,?,?,?,?,?,?,?)",
                           (engagement, "2026-12-07", "2026-12-11", 40, "confirmed", 1, now, now))
        for key in ("synthetic-session-key-1", "synthetic-session-key-2"):
            connection.execute("INSERT INTO django_session (session_key, session_data, expire_date)"
                               " VALUES (?,?,?)", (key, "synthetic-stale-form-data", "2026-12-18 17:00:00"))
        connection.commit()
    finally:
        connection.close()


def query(copied, sql):
    connection = sqlite3.connect(str(Path(copied["state"]) / "db.sqlite3"))
    try:
        return connection.execute(sql).fetchall()
    finally:
        connection.close()


def digests(state):
    return {str(path.relative_to(state)): hashlib.sha256(path.read_bytes()).hexdigest()
            for path in sorted(Path(state).rglob("*")) if path.is_file() and not path.is_symlink()}


def book_digests(state):
    """The book's own data — its database family, documents, key and marker — excluding the
    maintenance records a cutover is allowed to change (the hold and the job record)."""
    excluded = {maintenance.STATE_FILE, maintenance.JOB_FILE} | maintenance.LOCK_FILES
    return {name: digest for name, digest in digests(state).items()
            if Path(name).name not in excluded}


class ReturnToServiceTests(unittest.TestCase):
    """One synthetic prior-release book and one current book, each copied per test."""

    @classmethod
    def setUpClass(cls):
        cls.scratch = tempfile.TemporaryDirectory(prefix="books-m12-005-class-")
        cls.root = Path(cls.scratch.name)
        cls.prior_manifest = dict(MANIFEST, migrations=list(PRIOR_MIGRATIONS),
                                  migration_head=PRIOR_HEAD, release="m12.005-prior-synthetic",
                                  supported_sources=[])
        cls.candidate_manifest = dict(MANIFEST, release="m12.005-candidate-synthetic",
                                      supported_sources=[PRIOR_HEAD])
        cls.books = {"prior": cls.build_book("prior", cls.prior_manifest, PRIOR_HEAD),
                     "current": cls.build_book("current", MANIFEST, None)}

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    @classmethod
    def migrate(cls, data_dir, target=None, app=None):
        environment = dict(os.environ, PYTHONPATH=str(ROOT), DJANGO_DEBUG="1",
                           DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=str(data_dir))
        environment.pop("DJANGO_TEST_DB", None)
        environment.pop("DJANGO_SECRET_KEY", None)
        arguments = [sys.executable, "manage.py", "migrate"]
        if app:
            arguments.append(app)
        if target:
            arguments += ["core", target]
        arguments += ["--no-input", "--verbosity", "0"]
        result = subprocess.run(arguments, cwd=ROOT, env=environment, capture_output=True,
                                text=True, timeout=TIMEOUT)
        assert result.returncode == 0, result.stdout + result.stderr

    @classmethod
    def build_book(cls, name, manifest, head):
        state = cls.root / "books" / name
        ledger = cls.root / "records" / name / "installation.json"
        profile = synthetic_profile(release=manifest["release"])
        key = installation.prepare_new(state, profile, manifest, ledger)
        cls.migrate(state, head)
        for app in SUPPORT_APPS:  # a real book also carries its login and session tables
            cls.migrate(state, app=app)
        installation.finalize_new(state, profile, manifest, ledger, installation.identity_of(key))
        return {"state": state, "ledger": ledger, "profile": profile,
                "identity": installation.identity_of(key)}

    # --- fixtures ---------------------------------------------------------------------

    def subtest(self, name):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-005-")
        self.addCleanup(holder.cleanup)
        return holder.name

    def fresh(self, name, base="prior"):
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

    def backup(self, copied, manifest=None):
        destination = self.destination()
        report = recovery.create_copy(copied["state"], copied["directory"] / "profile.json",
                                      copied["ledger"], manifest or copied["prior"], destination)
        return report, destination

    def job(self, copied, destination, approval=None):
        return migration_job.run(copied["state"], copied["directory"] / "profile.json",
                                 copied["ledger"], copied["candidate"], destination, approval=approval)

    def return_service(self, copied, copy=None, timeout=None):
        return return_service.run(copied["state"], copied["directory"] / "profile.json",
                                  copied["ledger"], copied["candidate"], copy=copy, timeout=timeout)

    def restore(self, copied, copy, target, timeout=None):
        return return_service.restore(copied["state"], copied["directory"] / "profile.json",
                                      copied["ledger"], copied["candidate"], copy, target,
                                      timeout=timeout)

    def return_restored(self, copied, copy, target, timeout=None):
        """Return the staged target under the prior release it returns to: the synthetic prior
        manifest, and a disposable migration tree carrying exactly the migrations that manifest
        declares. That is the matching prior code the verified copy's release requires."""
        return self.return_restored_under(copied, copy, target, copied["prior"], self.prior_tree(),
                                          timeout=timeout)

    def return_restored_under(self, copied, copy, target, manifest, tree, timeout=None):
        with patch.object(migration_job, "MIGRATIONS", Path(tree)):
            return return_service.return_restored(copied["state"], copied["directory"] / "profile.json",
                                                  copied["ledger"], manifest, copy, target,
                                                  timeout=timeout)

    def prior_tree(self):
        """A disposable copy of this repository's migration tree, truncated at the synthetic prior
        head: the tree the synthetic prior release's manifest actually declares."""
        tree = Path(self.subtest("prior-tree")) / "migrations"
        tree.mkdir(mode=0o700)
        for name in PRIOR_MIGRATIONS:
            shutil.copy2(migration_job.MIGRATIONS / (name + ".py"), tree / (name + ".py"))
        return tree

    def retired_target(self, target):
        return str(recovery._normalized(target / "books"))

    def prepared(self, name, base="prior"):
        """A frozen synthetic book with documents, business facts and a verified copy,
        taken with the release that book is installed with."""
        copied = self.fresh(name, base)
        seed_documents(copied)
        seed_business(copied)
        self.freeze(copied)
        manifest = copied["prior"] if base == "prior" else copied["candidate"]
        _report, destination = self.backup(copied, manifest)
        return copied, destination

    def converted(self, name):
        """A frozen prior book the real job has converted and validated; held, not reopened."""
        copied, destination = self.prepared(name)
        plan = self.job(copied, destination)
        done = self.job(copied, destination, approval=plan["approval"])
        assert done["conversion"] == "converted", done
        return copied, destination, plan, done

    def applied(self, copied):
        return applied_names(copied["state"] / "db.sqlite3")

    # --- the operator gate and the reopen ---------------------------------------------

    def test_v01_mileage_upgrade_rehearses_then_reopens(self):
        original = "0070_book_setup"
        names = MANIFEST["migrations"]
        self.prior_manifest = dict(MANIFEST, migrations=names[:names.index(original)+1],
                                   migration_head=original, release="0.1", supported_sources=[])
        self.candidate_manifest = dict(MANIFEST, release="0.1.1", supported_sources=[original])
        self.books = {"prior": self.build_book("original-v01", self.prior_manifest, original)}
        copied, destination = self.prepared("mileage-v01")
        documents = document_digests(copied["state"])
        invoices = query(copied, "SELECT id, frozen_total_cents FROM core_invoice")
        plan = self.job(copied, destination)
        self.assertEqual(self.applied(copied)[-1], original)
        self.assertEqual(self.job(copied, destination, plan["approval"])["conversion"], "converted")
        self.assertEqual(self.return_service(copied)["return"], "reopened")
        self.assertEqual(self.applied(copied)[-1], "0072_mileage_income")
        self.assertEqual(documents, document_digests(copied["state"]))
        self.assertEqual(invoices, query(copied, "SELECT id, frozen_total_cents FROM core_invoice"))
        self.assertEqual(len(query(copied, "SELECT name FROM sqlite_master WHERE type='trigger' "
                                   "AND tbl_name='ledger_receipt_component_review'")), 2)

    def test_a_validated_conversion_returns_to_service_exactly_once(self):
        copied, destination, plan, done = self.converted("return-once")
        before = self.applied(copied)
        documents = document_digests(copied["state"])
        copy_sha256 = recovery.facts(destination)["copy_sha256"]
        self.assertEqual(len(query(copied, "SELECT session_key FROM django_session")), 2)

        report = self.return_service(copied)
        self.assertEqual(report["return"], "reopened")
        self.assertEqual(report["conversion"], "converted")
        self.assertEqual(report["migration_head"], MANIFEST["migration_head"])
        self.assertEqual(report["identity"], copied["identity"])
        self.assertEqual(report["copy_sha256"], copy_sha256)
        self.assertEqual(report["evidence_rows"], len(DOCUMENTS))
        self.assertEqual(report["book_files"], len(DOCUMENTS) + 2)  # documents + key + marker
        self.assertEqual(report["sessions_invalidated"], 2)
        self.assertRegex(report["comparison_sha256"], r"^[0-9a-f]{64}$")
        # Reopened exactly once: the job hold is gone and the record is completed.
        self.assertIsNone(maintenance.read_hold(copied["state"]))
        record = migration_job.read_record(copied["state"])
        self.assertEqual(record["phase"], migration_job.RETURNED)
        self.assertEqual(record["plan_sha256"], plan["approval"])
        # Stale forms across the change: no stored session survives the reopen.
        self.assertEqual(query(copied, "SELECT session_key FROM django_session"), [])
        self.assertEqual(self.applied(copied), before)
        self.assertEqual(document_digests(copied["state"]), documents)
        self.assertEqual(recovery.facts(destination)["copy_sha256"], copy_sha256)
        self.assertTrue(recovery.verify_copy(destination)["verified"])
        # A repeated command resumes nothing a second time.
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("already returned to service", str(caught.exception))
        self.assertIn("exactly once", str(caught.exception))

    def test_a_returned_book_can_plan_a_future_upgrade(self):
        copied, destination, _plan, _done = self.converted("future-upgrade")
        self.return_service(copied)
        # The completed book is exactly compatible with this release again.
        preflight = self.launcher(copied, "preflight")
        self.assertEqual(preflight.returncode, 0, preflight.stdout + preflight.stderr)
        self.assertTrue(json.loads(preflight.stdout)["schema_compatible"])
        self.assertEqual(maintenance.status(copied["state"]), maintenance.OPEN)
        # A completed record is not a dead end: a later release plans a new job against it.
        self.freeze(copied)
        again = self.job(copied, destination)
        self.assertEqual(again["conversion"], "not required")
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.RETURNED)
        # And a later compatible replacement is still compared against a fresh verified copy,
        # under the same hold, and reopens exactly once.
        _report, later_copy = self.backup(copied, copied["candidate"])
        reopened = self.return_service(copied, copy=later_copy)
        self.assertEqual(reopened["return"], "reopened")
        self.assertEqual(reopened["conversion"], "not required")
        self.assertEqual(reopened["sessions_invalidated"], 0)  # the first reopen already cleared them
        self.assertIsNone(maintenance.read_hold(copied["state"]))
        self.assertEqual(maintenance.status(copied["state"]), maintenance.OPEN)

    def test_a_compatible_replacement_returns_after_the_baseline_comparison(self):
        copied, destination = self.prepared("compatible", base="current")
        before = self.applied(copied)
        self.assertEqual(len(query(copied, "SELECT session_key FROM django_session")), 2)
        report = self.return_service(copied, copy=destination)
        self.assertEqual(report["return"], "reopened")
        self.assertEqual(report["conversion"], "not required")
        self.assertEqual(report["sessions_invalidated"], 2)
        self.assertEqual(self.applied(copied), before)
        self.assertIsNone(migration_job.read_record(copied["state"]))
        self.assertIsNone(maintenance.read_hold(copied["state"]))
        self.assertEqual(query(copied, "SELECT session_key FROM django_session"), [])
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied, copy=destination)
        self.assertIn("only while the book is held", str(caught.exception))

    def test_the_compatible_path_refuses_a_stale_copy_a_missing_copy_or_an_incompatible_book(self):
        copied, destination = self.prepared("compatible-stale", base="current")
        path = copied["state"] / "receipts" / "synthetic-proof.pdf"
        path.write_bytes(path.read_bytes() + b"changed during maintenance\n")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied, copy=destination)
        self.assertIn("stale", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.FROZEN)
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("recovery copy taken during the freeze", str(caught.exception))
        # A prior-release book is not a compatible replacement under this release.
        prior, prior_copy = self.prepared("compatible-prior")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(prior, copy=prior_copy)
        self.assertIn("not exactly compatible", str(caught.exception))
        self.assertEqual(maintenance.read_hold(prior["state"])["status"], maintenance.FROZEN)
        self.assertEqual(self.applied(prior), sorted(PRIOR_MIGRATIONS))

    # --- failed comparisons hold the freeze ---------------------------------------------

    def test_the_comparison_holds_the_freeze_when_a_fact_changed(self):
        copied, destination, _plan, _done = self.converted("measures")
        # A document byte change is refused.
        path = copied["state"] / "receipts" / "synthetic-proof.pdf"
        path.write_bytes(path.read_bytes() + b"changed after the conversion\n")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("document", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        path.write_bytes(path.read_bytes().replace(b"changed after the conversion\n", b""))

        def change_balances():  # one more posted line against the same chart account
            connection_insert(copied, "INSERT INTO ledger_journal_entry (entry_type, status,"
                                      " economic_date, recorded_at, actor, reason, currency,"
                                      " event_key, source_refs, sealed_at) VALUES"
                                      " ('normal', 'posted', '2026-12-15', '2026-12-15 09:00:00',"
                                      " 'x', 'changed after the conversion', 'USD',"
                                      " 'm12-005-changed', '[]', NULL)")
            connection_insert(copied, "INSERT INTO ledger_journal_line (entry_id, account_id,"
                                      " direction, amount_cents, currency, memo, recorded_at)"
                                      " VALUES ((SELECT id FROM ledger_journal_entry ORDER BY id"
                                      " DESC LIMIT 1), (SELECT id FROM core_ledgeraccount ORDER BY"
                                      " id LIMIT 1), 'debit', 2500, 'USD', 'changed',"
                                      " '2026-12-15 09:00:00')")

        def change_receivables():  # one more applied payment against the issued invoice
            connection_insert(copied, "INSERT INTO core_paymentapplication (payment_id, invoice_id,"
                                      " amount_cents, effective_date, status, actor, created_at,"
                                      " component_review_status, component_note, funding_kind,"
                                      " legacy_review_signature) VALUES ((SELECT id FROM"
                                      " core_clientpayment LIMIT 1), (SELECT id FROM core_invoice"
                                      " WHERE status = 'issued' LIMIT 1), 100, '2026-12-15',"
                                      " 'applied', 'x', '2026-12-15 09:00:00', 'unreviewed', '',"
                                      " 'direct', '')")

        def change_counts():  # a record appeared that the verified baseline never saw
            connection_insert(copied, "INSERT INTO core_client (created_at, updated_at, name,"
                                      " email, default_payment_term, late_payment_wording,"
                                      " is_active, contact_details, phone, postal_address) VALUES"
                                      " ('2026-12-15 09:00:00', '2026-12-15 09:00:00',"
                                      " 'Added later', '', 'net30', '', 1, '', '', '')")

        def change_authentication():
            connection_execute(copied, "UPDATE auth_user SET password = 'changed-login-credential'"
                                       " WHERE username = 'owner'")

        def change_reminders():
            connection_execute(copied, "UPDATE core_business SET confirmation_time = '21:30:00'")

        mutations = {"balances": change_balances, "receivables": change_receivables,
                     "invoices_work": change_counts, "owner_authentication": change_authentication,
                     "reminder_settings": change_reminders}
        for name, mutate in mutations.items():
            with self.subTest(fact=name):
                mutate()
                with self.assertRaises(return_service.ReturnError) as caught:
                    self.return_service(copied)
                self.assertIn(name, str(caught.exception))
                self.assertIn("verified baseline", str(caught.exception))
                self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
                self.assertEqual(migration_job.read_record(copied["state"])["phase"],
                                 migration_job.VALIDATED)

    def test_a_tampered_copy_or_a_forged_job_record_refuses_the_reopen(self):
        copied, destination, _plan, _done = self.converted("tampered-copy")
        member = destination / "books" / "receipts" / "synthetic-proof.pdf"
        member.write_bytes(member.read_bytes() + b"tampered\n")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("refused", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

        copied, destination, _plan, _done = self.converted("forged-record")
        record = migration_job.read_record(copied["state"])
        migration_job._write_record(copied["state"], {**record, "copy_sha256": "f" * 64})
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("no longer matches the copy the migration job verified", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

    def test_return_service_refuses_a_failed_or_interrupted_job_and_guides_the_rollback(self):
        real_apply = migration_job._apply
        for kind in ("failed", "interrupted"):
            with self.subTest(kind=kind):
                copied, destination = self.prepared("job-" + kind)
                plan = self.job(copied, destination)

                def sabotage(books, *args, **kwargs):
                    if Path(books).resolve() == copied["state"].resolve():
                        if kind == "failed":
                            return subprocess.CompletedProcess(["manage.py", "migrate"], 1, "",
                                                               "simulated migration failure")
                        raise KeyboardInterrupt
                    return real_apply(books, *args, **kwargs)

                with patch.object(migration_job, "_apply", sabotage):
                    if kind == "failed":
                        with self.assertRaises(migration_job.MigrationError):
                            self.job(copied, destination, approval=plan["approval"])
                    else:
                        with self.assertRaises(KeyboardInterrupt):
                            self.job(copied, destination, approval=plan["approval"])
                phase = migration_job.read_record(copied["state"])["phase"]
                self.assertIn(phase, (migration_job.FAILED, migration_job.CONVERTING))
                with self.assertRaises(return_service.ReturnError) as caught:
                    self.return_service(copied)
                self.assertIn("Only a validated conversion", str(caught.exception))
                self.assertIn("server.py restore", str(caught.exception))
                self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

    def test_return_service_refuses_while_another_transition_holds_the_lock(self):
        copied, destination, _plan, _done = self.converted("locked")
        lock = maintenance.transition_lock(timeout=5, source=copied["state"])
        self.assertIsNotNone(lock)
        self.addCleanup(lock.release)
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied, timeout=2)
        self.assertIn("transition is in progress", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

    # --- the clean rollback drill -------------------------------------------------------

    def test_a_clean_rollback_drill_restores_the_matching_prior_release_into_a_new_target(self):
        copied, destination, _plan, _done = self.converted("rollback-drill")
        live_before = digests(copied["state"])
        target = Path(self.subtest("rollback")) / "clean-target"
        report = self.restore(copied, destination, target)
        self.assertEqual(report["restore"], "staged")
        self.assertEqual(report["release"], self.prior_manifest["release"])
        self.assertEqual(report["database_head"], PRIOR_HEAD)
        self.assertIn("exactly compatible", report["prior_release_check"])
        self.assertEqual(report["sessions_invalidated"], 2)  # restored sessions are stale forms too
        self.assertEqual(report["copy_sha256"], recovery.facts(destination)["copy_sha256"])
        # The target is held for the prior-release checks, never serviceable.
        hold = maintenance.read_hold(target / "books")
        self.assertEqual((hold["kind"], hold["status"]), ("job", maintenance.RESTORING))
        self.assertEqual(query({"state": target / "books"}, "SELECT session_key FROM django_session"), [])
        profile_copy = recovery._copied_profile(destination)
        release_copy = recovery._copied_release(destination)
        facts = installation.preflight(target / "books", profile_copy, release_copy,
                                       target / "init" / "installation.json")
        self.assertTrue(facts["schema_compatible"], facts["reasons"] + facts["upgrade"])
        self.assertEqual(facts["database_head"], PRIOR_HEAD)
        # No overwrite, no automatic switch: the live book and its failed state are untouched.
        self.assertEqual(digests(copied["state"]), live_before)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.VALIDATED)
        self.assertTrue(recovery.verify_copy(destination)["verified"])
        # A second drill into the same target is refused; nothing is overwritten.
        with self.assertRaises(return_service.ReturnError) as caught:
            self.restore(copied, destination, target)
        self.assertIn("must be a new directory", str(caught.exception))

    def test_the_rollback_drill_after_an_interrupted_job_preserves_both_states(self):
        copied, destination = self.prepared("rollback-interrupted")
        plan = self.job(copied, destination)
        real_apply = migration_job._apply

        def crash(books, *args, **kwargs):
            if Path(books).resolve() == copied["state"].resolve():
                raise KeyboardInterrupt
            return real_apply(books, *args, **kwargs)

        with patch.object(migration_job, "_apply", crash):
            with self.assertRaises(KeyboardInterrupt):
                self.job(copied, destination, approval=plan["approval"])
        live_before = digests(copied["state"])
        target = Path(self.subtest("rollback-interrupted")) / "clean-target"
        report = self.restore(copied, destination, target)
        self.assertEqual(report["database_head"], PRIOR_HEAD)  # the interrupted book never converted
        self.assertEqual((maintenance.read_hold(target / "books")["status"]), maintenance.RESTORING)
        self.assertEqual(digests(copied["state"]), live_before)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.CONVERTING)

    def test_a_failed_drill_leaves_no_partial_target(self):
        copied, destination, _plan, _done = self.converted("drill-failure")
        live_before = digests(copied["state"])
        target = Path(self.subtest("drill-failure")) / "clean-target"
        real_write = recovery._write_file

        def sabotage(source, target_path, member, members):
            if member == recovery.SETTINGS + "/installation.json":
                raise OSError("simulated write failure mid-restore")
            return real_write(source, target_path, member, members)

        with patch.object(recovery, "_write_file", sabotage):
            with self.assertRaises(return_service.ReturnError) as caught:
                self.restore(copied, destination, target)
        self.assertIn("rollback restore refused", str(caught.exception))
        self.assertIn("simulated write failure", str(caught.exception))
        # A refusal never leaves a partial restore, and nothing of the live book or the copy moved.
        self.assertFalse(target.exists())
        self.assertEqual(digests(copied["state"]), live_before)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.VALIDATED)
        self.assertTrue(recovery.verify_copy(destination)["verified"])

    def test_the_rollback_refuses_bad_targets_and_refuses_once_writes_resumed(self):
        copied, destination, _plan, _done = self.converted("rollback-unsafe")
        root = Path(self.subtest("rollback-unsafe"))
        existing = root / "existing"
        existing.mkdir(mode=0o700)
        for target, expected in ((existing, "must be a new directory"),
                                 (copied["state"] / "target", "outside book storage"),
                                 (destination / "target", "outside the verified recovery copy")):
            with self.subTest(target=str(target)):
                with self.assertRaises(return_service.ReturnError) as caught:
                    self.restore(copied, destination, target)
                self.assertIn(expected, str(caught.exception))
        # Reopen, then a write resumes service.
        self.return_service(copied)
        connection_insert(copied, "INSERT INTO core_client (created_at, updated_at, name, email,"
                                  " default_payment_term, late_payment_wording, is_active,"
                                  " contact_details, phone, postal_address) VALUES"
                                  " ('2026-12-18 10:00:00', '2026-12-18 10:00:00', 'New work',"
                                  " '', 'net30', '', 1, '', '', '')")
        target = root / "clean-target"
        with self.assertRaises(return_service.ReturnError) as caught:  # the book is in service
            self.restore(copied, destination, target)
        self.assertIn("before reopening", str(caught.exception))
        self.freeze(copied)
        with self.assertRaises(return_service.ReturnError) as caught:  # new writes exist
            self.restore(copied, destination, target)
        self.assertIn("new writes have resumed", str(caught.exception))
        self.assertIn("reconcile", str(caught.exception))
        # Both versions are preserved for reconciliation.
        self.assertTrue(query(copied, "SELECT id FROM core_client WHERE name = 'New work'"))
        self.assertTrue(recovery.verify_copy(destination)["verified"])
        self.assertFalse(target.exists())
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.FROZEN)

    # --- returning a staged rollback target to service --------------------------------------

    def test_a_staged_rollback_target_returns_to_service_with_its_matching_prior_release(self):
        copied, destination, _plan, _done = self.converted("return-restored")
        target = Path(self.subtest("return-restored")) / "clean-target"
        second = Path(self.subtest("return-restored-second")) / "second-target"
        self.restore(copied, destination, target)
        self.restore(copied, destination, second)
        target_books = target / "books"
        copy_sha256 = recovery.facts(destination)["copy_sha256"]
        live_before = book_digests(copied["state"])
        self.assertEqual(maintenance.read_hold(target_books)["status"], maintenance.RESTORING)

        report = self.return_restored(copied, destination, target)
        self.assertEqual(report["return"], "restored")
        self.assertEqual(report["phase"], maintenance.OPEN)
        # Returned under the matching synthetic prior release: the manifest and the migration tree
        # the verified copy's release declares, never this release's candidate manifest.
        self.assertEqual(report["release"], self.prior_manifest["release"])
        self.assertEqual(report["migration_head"], PRIOR_HEAD)
        self.assertEqual(report["identity"], copied["identity"])
        self.assertEqual(report["copy_sha256"], copy_sha256)
        self.assertEqual(report["evidence_rows"], len(DOCUMENTS))
        self.assertEqual(report["book_files"], len(DOCUMENTS) + 2)  # documents + key + marker
        self.assertEqual(report["sessions_invalidated"], 0)  # already cleared at staging
        self.assertEqual(report["source_hold"], maintenance.RETIRED)
        self.assertEqual(report["retired_target"], self.retired_target(target))

        # Only the target is reopened; it is now open and compatible with the prior release.
        self.assertIsNone(maintenance.read_hold(target_books))
        self.assertEqual(maintenance.status(target_books), maintenance.OPEN)
        facts = installation.preflight(target_books, recovery._copied_profile(destination),
                                       recovery._copied_release(destination),
                                       target / "init" / "installation.json")
        self.assertTrue(facts["schema_compatible"], facts["reasons"] + facts["upgrade"])
        self.assertEqual(facts["database_head"], PRIOR_HEAD)
        self.assertEqual(applied_names(target_books / "db.sqlite3"), sorted(PRIOR_MIGRATIONS))
        # The target carries the copy's own settings, release manifest and installation record.
        self.assertEqual(digests(target / "settings"), digests(destination / "settings"))
        self.assertEqual((target / "release.json").read_bytes(), (destination / "release.json").read_bytes())
        self.assertEqual(digests(target / "init"), digests(destination / "init"))

        # Exclusive cutover: the original book is retired, not reopened. Its hold names the target,
        # and its data, documents and recorded job are preserved.
        hold = maintenance.read_hold(copied["state"])
        self.assertEqual((hold["kind"], hold["status"]), ("job", maintenance.RETIRED))
        self.assertIn(self.retired_target(target), hold["reason"])
        record = migration_job.read_record(copied["state"])
        self.assertEqual(record["phase"], migration_job.VALIDATED)
        self.assertEqual(record["retired_target"], self.retired_target(target))
        self.assertEqual(record["copy_sha256"], copy_sha256)
        self.assertEqual(book_digests(copied["state"]), live_before)
        self.assertTrue(recovery.verify_copy(destination)["verified"])

        # Afterwards no path reopens the retired source or returns a second staged target.
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("retired", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.RETIRED)
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored(copied, destination, second)
        self.assertIn("retired", str(caught.exception))
        self.assertEqual(maintenance.read_hold(second / "books")["status"], maintenance.RESTORING)
        third = Path(self.subtest("return-restored-third")) / "third-target"
        with self.assertRaises(return_service.ReturnError) as caught:
            self.restore(copied, destination, third)
        self.assertIn("retired", str(caught.exception))
        self.assertFalse(third.exists())

        # A repeat finds no hold and refuses; the target is not reopened twice.
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored(copied, destination, target)
        self.assertIn("no hold", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.RETIRED)

    def test_the_restored_return_refuses_a_release_that_is_not_the_prior_release_the_copy_carries(self):
        """return-restored runs under the prior release it returns to: the manifest executing here
        must be the copy's release manifest and the tree executing here must carry the migrations
        that manifest declares."""
        copied, destination, _plan, _done = self.converted("restored-release-gate")
        target = Path(self.subtest("restored-release-gate")) / "clean-target"
        self.restore(copied, destination, target)
        target_books = target / "books"

        # This release's real tree cannot run the prior manifest: it carries one migration more.
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored_under(copied, destination, target, copied["prior"],
                                       migration_job.MIGRATIONS)
        self.assertIn("release tree", str(caught.exception))
        self.assertEqual(maintenance.read_hold(target_books)["status"], maintenance.RESTORING)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

        # A tree truncated at the prior head cannot run this release's candidate manifest either.
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored_under(copied, destination, target, copied["candidate"], self.prior_tree())
        self.assertIn("release tree", str(caught.exception))
        self.assertEqual(maintenance.read_hold(target_books)["status"], maintenance.RESTORING)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

        # A manifest naming a different prior release is not the one the copy carries, even with a
        # tree that matches its migration set.
        other = copied["directory"] / "other-prior.json"
        other.write_text(json.dumps(dict(self.prior_manifest, release="m12.005-other-prior-synthetic"),
                                    sort_keys=True), encoding="utf-8")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored_under(copied, destination, target, other, self.prior_tree())
        self.assertIn("not the prior release", str(caught.exception))
        self.assertIn(self.prior_manifest["release"], str(caught.exception))
        self.assertEqual(maintenance.read_hold(target_books)["status"], maintenance.RESTORING)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        self.assertEqual(applied_names(target_books / "db.sqlite3"), sorted(PRIOR_MIGRATIONS))
        # The matching prior release does return it.
        reopened = self.return_restored(copied, destination, target)
        self.assertEqual(reopened["release"], self.prior_manifest["release"])
        self.assertIsNone(maintenance.read_hold(target_books))

    def test_an_interrupted_cutover_retires_the_source_and_the_same_command_completes_it(self):
        copied, destination, _plan, _done = self.converted("cutover-interrupted")
        target = Path(self.subtest("cutover-interrupted")) / "clean-target"
        self.restore(copied, destination, target)
        target_books = target / "books"
        live_before = book_digests(copied["state"])
        real_end = maintenance.end_hold

        def crash(kind, source=None):
            if Path(source).resolve() == target_books.resolve():
                raise OSError("simulated failure while clearing the staged target")
            return real_end(kind, source)

        with patch.object(maintenance, "end_hold", crash):
            with self.assertRaises(return_service.ReturnError) as caught:
                self.return_restored(copied, destination, target)
        self.assertIn("rollback return refused", str(caught.exception))
        self.assertIn("simulated failure", str(caught.exception))
        # Fail closed, both books closed: the source is retired, the target is still held, and the
        # retired source is not reopened by the return-to-service gate either.
        hold = maintenance.read_hold(copied["state"])
        self.assertEqual((hold["kind"], hold["status"]), ("job", maintenance.RETIRED))
        self.assertIn(self.retired_target(target), hold["reason"])
        self.assertEqual(maintenance.read_hold(target_books)["status"], maintenance.RESTORING)
        self.assertEqual(book_digests(copied["state"]), live_before)
        record = migration_job.read_record(copied["state"])
        self.assertEqual(record["phase"], migration_job.VALIDATED)
        self.assertEqual(record["retired_target"], self.retired_target(target))
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("retired", str(caught.exception))
        # The same command against the same target completes the recorded cutover; a different
        # target is refused while it stays held.
        reopened = self.return_restored(copied, destination, target)
        self.assertEqual(reopened["return"], "restored")
        self.assertIsNone(maintenance.read_hold(target_books))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.RETIRED)
        self.assertEqual(book_digests(copied["state"]), live_before)

    def test_the_restored_return_refuses_a_wrong_copy_or_a_rehearsal(self):
        copied, destination, _plan, _done = self.converted("restored-wrong-copy")
        target = Path(self.subtest("restored-wrong-copy")) / "clean-target"
        self.restore(copied, destination, target)
        target_books = target / "books"

        # A tampered copy is not the verified copy the target was staged from.
        member = destination / "books" / "receipts" / "synthetic-proof.pdf"
        member.write_bytes(member.read_bytes() + b"tampered\n")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored(copied, destination, target)
        self.assertIn("refused", str(caught.exception))
        self.assertEqual(maintenance.read_hold(target_books)["status"], maintenance.RESTORING)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        member.write_bytes(member.read_bytes().replace(b"tampered\n", b""))

        # A recovery copy (a rehearsal, carrying its own job hold) is not a staged target.
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored(copied, destination, destination)
        self.assertIn("no restore receipt", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

    def test_the_restored_return_refuses_a_modified_or_wrong_release_staged_target(self):
        copied, destination, _plan, _done = self.converted("restored-modified")
        target = Path(self.subtest("restored-modified")) / "clean-target"
        self.restore(copied, destination, target)
        target_books = target / "books"

        # A document added to the staged target after staging changes its staged state.
        document = target_books / "receipts" / "synthetic-proof.pdf"
        document.write_bytes(document.read_bytes() + b"written into the staged target\n")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored(copied, destination, target)
        self.assertIn("changed since it was staged", str(caught.exception))
        self.assertEqual(maintenance.read_hold(target_books)["status"], maintenance.RESTORING)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

        # A target whose release manifest no longer matches the copy is a wrong candidate.
        copied, destination, _plan, _done = self.converted("restored-wrong-release")
        target = Path(self.subtest("restored-wrong-release")) / "clean-target"
        self.restore(copied, destination, target)
        target_books = target / "books"
        (target / "release.json").write_text(json.dumps(self.candidate_manifest, sort_keys=True),
                                             encoding="utf-8")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_restored(copied, destination, target)
        self.assertIn("does not match the verified copy's release.json", str(caught.exception))
        self.assertEqual(maintenance.read_hold(target_books)["status"], maintenance.RESTORING)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        self.assertFalse(migration_job.read_record(copied["state"])["phase"] == migration_job.RETURNED)

    def test_the_return_refuses_a_candidate_changed_after_the_job(self):
        copied, destination, _plan, _done = self.converted("candidate-changed")
        manifest = json.loads(copied["candidate"].read_text(encoding="utf-8"))
        manifest["migrations"] = ["0000_placeholder"] + manifest["migrations"]  # head unchanged
        copied["candidate"].write_text(json.dumps(manifest, sort_keys=True), encoding="utf-8")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("candidate", str(caught.exception))
        self.assertIn("migrations", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.VALIDATED)

    def test_the_return_refuses_a_profile_or_installation_record_changed_after_the_copy(self):
        copied, destination, _plan, _done = self.converted("profile-changed")
        profile_path = copied["directory"] / "profile.json"
        profile = json.loads(profile_path.read_text(encoding="utf-8"))
        profile["pairing"] = "f" * 64
        profile_path.write_text(json.dumps(profile), encoding="utf-8")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("installation profile has changed", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

        copied, destination, _plan, _done = self.converted("record-changed")
        record = json.loads(copied["ledger"].read_text(encoding="utf-8"))
        record["release"] = "changed-after-the-copy"
        copied["ledger"].write_text(json.dumps(record, sort_keys=True), encoding="utf-8")
        with self.assertRaises(return_service.ReturnError) as caught:
            self.return_service(copied)
        self.assertIn("installation record has changed", str(caught.exception))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)

    # --- the real launcher ---------------------------------------------------------------

    def test_the_launcher_returns_service_and_runs_the_rollback_drill(self):
        copied, destination, _plan, _done = self.converted("launcher")
        reopened = self.launcher(copied, "return-service")
        self.assertEqual(reopened.returncode, 0, reopened.stdout + reopened.stderr)
        report = json.loads(reopened.stdout)
        self.assertEqual(report["return"], "reopened")
        self.assertEqual(report["sessions_invalidated"], 2)
        self.assertIsNone(maintenance.read_hold(copied["state"]))
        repeated = self.launcher(copied, "return-service")
        self.assertEqual(repeated.returncode, 1, repeated.stdout + repeated.stderr)
        self.assertIn("Return to service refused", repeated.stdout + repeated.stderr)
        status = json.loads(self.launcher(copied, "status").stdout)
        self.assertEqual(status["maintenance"], maintenance.OPEN)
        self.assertEqual(status["migration_job"]["job_phase"], migration_job.RETURNED)
        # A drill after the reopen with no new writes stages a clean held target.
        self.freeze(copied)
        target = Path(self.subtest("launcher-rollback")) / "clean-target"
        drilled = self.launcher(copied, "restore", str(destination), str(target))
        self.assertEqual(drilled.returncode, 0, drilled.stdout + drilled.stderr)
        drill = json.loads(drilled.stdout)
        self.assertEqual(drill["restore"], "staged")
        self.assertEqual((maintenance.read_hold(target / "books")["status"]), maintenance.RESTORING)
        missing_arguments = self.launcher(copied, "restore", str(destination))
        self.assertEqual(missing_arguments.returncode, 1)
        self.assertIn("new target directory", missing_arguments.stderr)
        # And the gate before any conversion: the ordinary commands refuse a held
        # unconverted book, and return-service names the rollback instead of reopening.
        prior, prior_copy = self.prepared("launcher-refused")
        _plan = self.job(prior, prior_copy)  # rehearsed only
        refused = self.launcher(prior, "return-service")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("Only a validated conversion", refused.stdout + refused.stderr)
        self.assertEqual(maintenance.read_hold(prior["state"])["status"], maintenance.FROZEN)

    def test_the_launcher_refuses_to_return_a_prior_release_target_under_this_release(self):
        copied, destination, _plan, _done = self.converted("launcher-restored")
        target = Path(self.subtest("launcher-restored")) / "clean-target"
        drilled = self.launcher(copied, "restore", str(destination), str(target))
        self.assertEqual(drilled.returncode, 0, drilled.stdout + drilled.stderr)
        # This launcher carries this release's manifest and migration tree, not the prior release the
        # verified copy carries: the rollback return is refused and nothing is opened.
        refused = self.launcher(copied, "return-restored", str(destination), str(target))
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("Rollback return refused", refused.stdout + refused.stderr)
        self.assertIn("prior release", refused.stdout + refused.stderr)
        self.assertEqual(maintenance.read_hold(target / "books")["status"], maintenance.RESTORING)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.HELD)
        missing = self.launcher(copied, "return-restored", str(destination))
        self.assertEqual(missing.returncode, 1)
        self.assertIn("staged target directory", missing.stderr)
        # Run under the matching prior release it returns to, the cutover completes and is recorded.
        reopened = self.return_restored(copied, destination, target)
        self.assertEqual(reopened["return"], "restored")
        self.assertIsNone(maintenance.read_hold(target / "books"))
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.RETIRED)
        self.assertEqual(migration_job.read_record(copied["state"])["phase"], migration_job.VALIDATED)
        status = json.loads(self.launcher(copied, "status").stdout)
        self.assertEqual(status["maintenance"], maintenance.RETIRED)
        self.assertEqual(status["migration_job"]["job_phase"], migration_job.VALIDATED)
        self.assertEqual(status["migration_job"]["job_retired_target"], self.retired_target(target))
        # And this release's return-service refuses the retired book.
        refused = self.launcher(copied, "return-service", str(destination))
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("retired", refused.stdout + refused.stderr)
        self.assertEqual(maintenance.read_hold(copied["state"])["status"], maintenance.RETIRED)


def connection_execute(copied, sql, parameters=()):
    connection = sqlite3.connect(str(Path(copied["state"]) / "db.sqlite3"))
    try:
        row = connection.execute(sql, parameters).fetchone()
        connection.commit()
        return row
    finally:
        connection.close()


def connection_insert(copied, sql, parameters=()):
    connection = sqlite3.connect(str(Path(copied["state"]) / "db.sqlite3"))
    try:
        inserted = connection.execute(sql, parameters).lastrowid
        connection.commit()
        return inserted
    finally:
        connection.close()
