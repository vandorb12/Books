"""M12-002 freeze: durable operator maintenance state, drain before acknowledge,
command and reminder exclusion, restart stays frozen, second-instance exclusion,
WSGI 503 gating, and the operator thaw recovery path.

Synthetic disposable books only: every state directory, installation record and
database here is created in a temporary directory and deleted afterwards. No
real book, service, timer, profile or host path is read or written, and no
system service is touched. Cross-process behavior is exercised with real
multiprocessing barriers and real launcher subprocesses against synthetic
books: the restarted-service check reserves its own ephemeral loopback
listener and passes it to gunicorn as an inherited fd, so it never contacts
a service on the default port. Windows uses the Win32 LockFileEx
shared/exclusive byte-range model, and scripts/check_m12_linux.py runs the
same module on a disposable Linux guest with POSIX flock.

Contract: M12_TICKETS.md 002, UPGRADE_ROADMAP.md §Proposed operator flow step
2 and §Persistent installation, PERMISSIONS.md §Authority by operation,
DEC-UPGRADE-001. No M12-003+ behavior exists here; the job-kind hold is only
the reserved entry point the approved maintenance job will use.
"""
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import multiprocessing
from pathlib import Path

# Spawn, never fork: a forked child would inherit the parent's lock descriptors,
# and POSIX flock treats a second descriptor for the same open file description
# as a competing lock, so a forked child could block on its own inherited copy.
# Spawned children open the locks independently, exactly as the launcher, the
# serving process and the operator commands do on a real installation.
CONTEXT = multiprocessing.get_context("spawn")
Barrier, Event, Process = CONTEXT.Barrier, CONTEXT.Event, CONTEXT.Process

ROOT = Path(__file__).resolve().parents[1]
NATIVE = ROOT / "deploy" / "native"
if str(NATIVE) not in sys.path:
    sys.path.append(str(NATIVE))  # appended, so the repository packages win

import installation  # noqa: E402
import maintenance  # noqa: E402

from core.tests_m12_001 import (MANIFEST, InstallationFixture, book_files,  # noqa: E402
                                synthetic_profile)

SERVER = NATIVE / "server.py"
TIMEOUT = 180
PROXY_IP = "10.0.0.3"

# Test-only child launcher for the serving check. The harness reserves a private
# loopback listener (bind to port 0, listen) and hands it to this child as an
# inherited file descriptor; the child then runs the real deploy/native/server.py
# "start" path and the real gunicorn arbiter and worker, replacing only gunicorn's
# --bind argument with the inherited fd://N. Nothing in the launcher or the serving
# stack is modified, and no request can reach a service on the default 8080 or a
# proxy: gunicorn inherits the already-listening socket (sock.create_sockets takes
# an fd:// bind as an int and adopts it with socket.fromfd) instead of binding.
SERVE_LAUNCHER = r"""
import os
import runpy
import sys
from pathlib import Path

fd = int(sys.argv[1])
server = Path(sys.argv[2])
sys.path[:0] = [str(server.parent), str(server.parent / "vendor")]  # as server.py does
sys.argv = [str(server), "start"]
for name in ("GUNICORN_CMD_ARGS", "LISTEN_FDS", "PORT"):  # no ambient gunicorn settings
    os.environ.pop(name, None)
from gunicorn.app import wsgiapp
_real_run = wsgiapp.run


def _run_on_reserved_socket():
    argv = list(sys.argv)
    for index, argument in enumerate(argv):
        if argument.startswith("--bind="):
            argv[index] = "--bind=fd://%d" % fd
            break
    else:
        raise RuntimeError("launcher never received a bind to replace; refusing to serve")
    sys.argv = argv
    return _real_run()


wsgiapp.run = _run_on_reserved_socket
runpy.run_path(str(server), run_name="__main__")
"""

WSGI_CHILD = r"""
import io
import json
import sys
import time
from pathlib import Path

from config.native_wsgi import application

directory = Path(sys.argv[1])
remote, scheme, hold = sys.argv[2], sys.argv[3], sys.argv[4] == "hold"
environ = {
    "REQUEST_METHOD": "GET", "PATH_INFO": "/", "QUERY_STRING": "",
    "SERVER_NAME": "books.internal.example", "SERVER_PORT": "443",
    "SERVER_PROTOCOL": "HTTP/1.1", "HTTP_HOST": "books.internal.example",
    "HTTP_X_FORWARDED_PROTO": scheme, "REMOTE_ADDR": remote,
    "wsgi.input": io.BytesIO(b""), "wsgi.errors": sys.stderr, "wsgi.url_scheme": "https",
}
statuses, headers = [], {}


def start_response(status, response_headers, exc_info=None):
    statuses.append(status)
    headers.update(dict(response_headers))


result = application(environ, start_response)
(directory / "status.txt").write_text(json.dumps({"status": statuses[0], "headers": headers}),
                                      encoding="utf-8")
if hold:
    (directory / "returned").write_text("1", encoding="utf-8")
    deadline = time.monotonic() + 60
    while not (directory / "release").exists() and time.monotonic() < deadline:
        time.sleep(0.05)
body = b"".join(chunk for chunk in result)
close = getattr(result, "close", None)
if close is not None:
    close()
(directory / "closed").write_text(body[:120].decode("utf-8", "replace"), encoding="utf-8")
"""


def _status(state):
    return maintenance.status(state)


def _has_reason(reasons, phrase):
    """Reasons are full sentences for the operator; match the phrase, not a guess."""
    return any(phrase in reason for reason in reasons)


def _book_records(state):
    """The book's own records. The maintenance lock files are zero-length
    admission anchors rather than book data, so they are checked separately."""
    return {name: digest for name, digest in book_files(state).items()
            if name not in maintenance.LOCK_FILES}


def _locks_are_empty(state):
    return all((state / name).stat().st_size == 0 for name in maintenance.LOCK_FILES
               if (state / name).exists())


def _mark(log, tag, event):
    with open(log, "a", encoding="utf-8") as stream:
        stream.write("%s %s %s\n" % (tag, event, time.time()))


def _wait_for(predicate, timeout=90):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def _hold_admission(state, tag, log, release):
    """Stand-in for one admitted in-flight request: holds the shared admission
    lock until the harness releases it, exactly as the WSGI guard does for the
    full request lifecycle."""
    lock = maintenance.FileLock.acquire(Path(state) / maintenance.ADMIT_FILE, "shared")
    _mark(log, tag, "admitted")
    try:
        release.wait(120)
    finally:
        lock.release()
        _mark(log, tag, "finished")


def _shared_holder(state, tag, log, barrier, release):
    lock = maintenance.FileLock.acquire(Path(state) / maintenance.ADMIT_FILE, "shared")
    _mark(log, tag, "held")
    barrier.wait(timeout=90)
    release.wait(120)
    lock.release()
    _mark(log, tag, "released")


def _try_admit(state, log, tag):
    """Blocking shared attempt: proves an exclusive drain refuses new admissions."""
    lock = maintenance.FileLock.acquire(Path(state) / maintenance.ADMIT_FILE, "shared")
    _mark(log, tag, "admitted")
    lock.release()


def _transaction_writer(state, tag, log, marker, commit, barrier, release):
    """One admitted in-flight database change. Both writers cross a real
    barrier while holding the admission lock, then write: one commits and one
    aborts, each completely, before either releases the lock."""
    lock = maintenance.FileLock.acquire(Path(state) / maintenance.ADMIT_FILE, "shared")
    _mark(log, tag, "admitted")
    barrier.wait(timeout=90)  # both are in flight before either touches the book
    database = sqlite3.connect(str(Path(state) / "db.sqlite3"), isolation_level=None)
    try:
        database.execute("PRAGMA busy_timeout = 90000")
        database.execute("BEGIN")
        if commit:
            release.wait(120)  # the harness releases only while a freeze is draining
            database.execute("INSERT INTO django_migrations (app, name, applied) VALUES (?, ?, ?)",
                             ("core", marker, "2026-12-18 12:00:00"))
            _mark(log, tag, "in-transaction")
            database.commit()
            _mark(log, tag, "committed")
        else:
            database.execute("INSERT INTO django_migrations (app, name, applied) VALUES (?, ?, ?)",
                             ("core", marker, "2026-12-18 12:00:00"))
            _mark(log, tag, "in-transaction")
            release.wait(120)  # holds the write lock open until the freeze is draining
            database.rollback()
            _mark(log, tag, "aborted")
    finally:
        database.close()
        lock.release()
        _mark(log, tag, "finished")


def _hold_writer(state, ready, release):
    """Stand-in for one serving instance: holds the exclusive writer lock."""
    lock = maintenance.FileLock.acquire(Path(state) / maintenance.WRITER_FILE, "exclusive",
                                        timeout=10)
    if lock is None:
        return
    ready.set()
    release.wait(120)
    lock.release()


class ChildLifecycle:
    """Every spawned holder is released and joined at teardown, even when an
    assertion fails partway through. A stray child would otherwise keep a
    disposable book's admission lock open."""

    def _start(self, target, arguments, release=None):
        worker = Process(target=target, args=arguments)
        worker.start()
        self.addCleanup(self._retire, worker, release)
        return worker

    @staticmethod
    def _retire(worker, release):
        if release is not None:
            try:
                release.set()
            except (EOFError, OSError, ValueError):  # already gone
                pass
        worker.join(90)
        if worker.is_alive():
            worker.terminate()
            worker.join(90)


class AdmissionLockTests(ChildLifecycle, unittest.TestCase):
    """The cross-process lock model itself: shared admissions, exclusive
    transitions and drains, exercised with real multiprocessing barriers."""

    def setUp(self):
        holder = tempfile.TemporaryDirectory(prefix="books-m12-002-locks-")
        self.addCleanup(holder.cleanup)
        self.state = Path(holder.name)
        self.log = self.state / "events.log"

    def _log_has(self, text):
        return self.log.is_file() and text in self.log.read_text(encoding="utf-8")

    def test_shared_holders_are_concurrent_and_a_drain_waits_for_all_of_them(self):
        barrier = Barrier(4)  # three in-flight holders plus this harness
        release = Event()
        workers = [self._start(_shared_holder,
                               (self.state, "r%d" % index, self.log, barrier, release), release)
                   for index in range(3)]
        for index in range(3):
            self.assertTrue(_wait_for(lambda: self._log_has("r%d held" % index)),
                            "holder %d never admitted" % index)
        barrier.wait(timeout=90)  # proves all three were in flight together
        self.assertIsNone(maintenance.FileLock.acquire(
            self.state / maintenance.ADMIT_FILE, "exclusive", timeout=0),
            "a drain succeeded while three requests were in flight")
        release.set()
        for worker in workers:
            worker.join(90)
        drain = maintenance.FileLock.acquire(self.state / maintenance.ADMIT_FILE,
                                             "exclusive", timeout=30)
        self.assertIsNotNone(drain, "the drain never completed after the requests finished")
        drain.release()

    def test_an_exclusive_drain_blocks_new_admissions(self):
        drain = maintenance.FileLock.acquire(self.state / maintenance.ADMIT_FILE,
                                             "exclusive", timeout=30)
        self.assertIsNotNone(drain)
        worker = self._start(_try_admit, (self.state, self.log, "late"))
        time.sleep(1.5)
        self.assertFalse(self._log_has("late admitted"),
                         "a new admission succeeded while the drain held the lock")
        drain.release()
        self.assertTrue(_wait_for(lambda: self._log_has("late admitted")),
                        "the new admission never completed after the drain released")
        worker.join(90)

    def test_a_hold_state_file_round_trips_durably_across_process_restarts(self):
        maintenance.write_hold(maintenance.FROZEN, "operator", "upgrade rehearsal",
                               "operator", source=self.state)
        # A fresh read (what every later process sees after a restart):
        self.assertEqual(_status(self.state), maintenance.FROZEN)
        hold = maintenance.read_hold(self.state)
        self.assertEqual(hold["kind"], "operator")
        self.assertEqual(hold["reason"], "upgrade rehearsal")
        self.assertTrue(hold["changed_at"])
        ok, result = maintenance.thaw(timeout=30, source=self.state)
        self.assertTrue(ok, result)
        self.assertEqual(_status(self.state), maintenance.OPEN)
        self.assertFalse((self.state / maintenance.STATE_FILE).exists())

    def test_invalid_or_incomplete_holds_fail_closed(self):
        (self.state / maintenance.STATE_FILE).write_text("{\"status\": 42", encoding="utf-8")
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.read_hold(self.state)
        ok, result = maintenance.thaw(timeout=10, source=self.state)
        self.assertFalse(ok)
        self.assertEqual(result["status"], "invalid")
        ok, result = maintenance.freeze(timeout=10, source=self.state)
        self.assertFalse(ok)
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.write_hold("banana", "operator", "x", "operator", source=self.state)
        with self.assertRaises(maintenance.MaintenanceError):
            maintenance.write_hold(maintenance.FROZEN, "ghost", "x", "operator",
                                   source=self.state)

    def test_a_non_object_hold_fails_closed(self):
        # A hold file that parses as JSON but is not an object is invalid state,
        # not an absent hold: read_hold must raise MaintenanceError (never an
        # AttributeError from .get), facts must not guess open, and thaw refuses.
        for payload in ("42", "[1, 2]", '"frozen"', "true", "null"):
            with self.subTest(payload=payload):
                (self.state / maintenance.STATE_FILE).write_text(payload, encoding="utf-8")
                with self.assertRaises(maintenance.MaintenanceError):
                    maintenance.read_hold(self.state)
                self.assertEqual(maintenance.facts(self.state), {"status": "invalid"})
                ok, result = maintenance.thaw(timeout=10, source=self.state)
                self.assertFalse(ok)
                self.assertEqual(result["status"], "invalid")

    def test_inconsistent_status_and_kind_are_rejected(self):
        # An operator hold is only freezing/frozen; a job hold only a job status.
        # Neither an inconsistent record is written nor is one accepted when read.
        for status_value, kind in ((maintenance.HELD, "operator"),
                                   (maintenance.RESTORING, "operator"),
                                   (maintenance.RETIRED, "operator"),
                                   (maintenance.FROZEN, "job"),
                                   (maintenance.FREEZING, "job")):
            with self.subTest(status=status_value, kind=kind):
                (self.state / maintenance.STATE_FILE).unlink(missing_ok=True)
                with self.assertRaises(maintenance.MaintenanceError):
                    maintenance.write_hold(status_value, kind, "x", "operator",
                                           source=self.state)
                self.assertFalse((self.state / maintenance.STATE_FILE).exists())
                (self.state / maintenance.STATE_FILE).write_text(
                    json.dumps({"status": status_value, "kind": kind,
                                "reason": "x", "actor": "operator"}), encoding="utf-8")
                with self.assertRaises(maintenance.MaintenanceError):
                    maintenance.read_hold(self.state)
                self.assertEqual(maintenance.facts(self.state), {"status": "invalid"})


class MaintenanceFreezeTests(ChildLifecycle, InstallationFixture):
    """The operator freeze against a recognized synthetic book, end to end."""

    def _launcher_env(self, copied, profile=None):
        environment = dict(os.environ, PYTHONPATH=os.pathsep.join([str(ROOT), str(NATIVE)]),
                           BOOKS_STATE_DIR=str(copied["state"]),
                           BOOKS_PROFILE=str(copied["directory"] / "profile.json"),
                           BOOKS_INSTALL_RECORD=str(copied["ledger"]))
        (copied["directory"] / "profile.json").write_text(
            json.dumps(profile or copied["profile"]), encoding="utf-8")
        for name in ("DJANGO_DATA_DIR", "DJANGO_TEST_DB", "DJANGO_SETTINGS_MODULE",
                     "DJANGO_SECRET_KEY", "BOOKS_PAIRING_HASH", "BOOKS_PROXY_IP"):
            environment.pop(name, None)
        return environment

    def _run(self, copied, *arguments, timeout=TIMEOUT):
        return subprocess.run([sys.executable, str(SERVER), *arguments], cwd=str(ROOT),
                              env=self._launcher_env(copied), capture_output=True,
                              text=True, timeout=timeout)

    def _spawn(self, copied, *arguments):
        process = subprocess.Popen([sys.executable, str(SERVER), *arguments], cwd=str(ROOT),
                                   env=self._launcher_env(copied), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        self.addCleanup(self._terminate, process)
        return process

    @staticmethod
    def _terminate(process):
        if process.poll() is None:  # an unfinished command must not hold a lock open
            process.terminate()
            try:
                process.wait(timeout=60)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=60)

    def _freeze(self, copied):
        result = self._run(copied, "freeze")
        assert result.returncode == 0, result.stdout + result.stderr
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN)
        return result

    def _db_digest(self, copied):
        return hashlib.sha256((copied["state"] / "db.sqlite3").read_bytes()).hexdigest()

    def _sql(self, copied, query):
        connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
        try:
            return connection.execute(query).fetchall()
        finally:
            connection.close()

    def _wsgi(self, copied, remote=PROXY_IP, scheme="https"):
        directory = Path(self.subtest("wsgi"))
        environment = dict(self._launcher_env(copied), DJANGO_SETTINGS_MODULE="config.settings",
                           DJANGO_DEBUG="1", DJANGO_ALLOWED_HOSTS="books.internal.example",
                           DJANGO_DATA_DIR=str(copied["state"]), BOOKS_PROXY_IP=PROXY_IP)
        subprocess.run([sys.executable, "-c", WSGI_CHILD, str(directory), remote, scheme, "no"],
                       cwd=str(ROOT), env=environment, capture_output=True, text=True,
                       timeout=TIMEOUT, check=True)
        return json.loads((directory / "status.txt").read_text(encoding="utf-8"))

    # --- freeze, drain, acknowledge -------------------------------------------------

    def test_freeze_status_and_thaw_are_operator_commands_with_durable_state(self):
        copied = self.copy_book(self.book_a, "cycle")
        self.assertEqual(_status(copied["state"]), maintenance.OPEN)
        frozen = self._freeze(copied)
        self.assertIn('"status": "frozen"', frozen.stdout)
        status = self._run(copied, "status")
        self.assertEqual(status.returncode, 0, status.stdout + status.stderr)
        report = json.loads(status.stdout)
        self.assertEqual(report["maintenance"], maintenance.FROZEN)
        self.assertFalse(report["may_start"])
        self.assertTrue(report["may_maintain"])
        thaw = self._run(copied, "thaw")
        self.assertEqual(thaw.returncode, 0, thaw.stdout + thaw.stderr)
        self.assertEqual(_status(copied["state"]), maintenance.OPEN)
        # The durable record lives inside book storage and is removed on thaw.
        self.assertFalse((copied["state"] / maintenance.STATE_FILE).exists())

    def test_freeze_is_acknowledged_only_after_inflight_requests_finish(self):
        copied = self.copy_book(self.book_a, "drain")
        log = copied["directory"] / "events.log"
        release = Event()
        worker = self._start(_hold_admission,
                             (copied["state"], "request-1", log, release), release)
        self.assertTrue(_wait_for(lambda: log.is_file() and "request-1 admitted"
                                  in log.read_text(encoding="utf-8")),
                        "the stand-in request never admitted")
        freeze = self._spawn(copied, "freeze")
        self.assertTrue(_wait_for(lambda: _status(copied["state"]) == maintenance.FREEZING),
                        "the freeze never recorded its pending hold")
        time.sleep(0.75)
        self.assertIsNone(freeze.poll(),
                          "freeze acknowledged while a request was still in flight")
        release.set()
        worker.join(90)
        out, err = freeze.communicate(timeout=90)
        self.assertEqual(freeze.returncode, 0, out + err)
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN)

    def test_inflight_transactions_commit_or_abort_completely_before_the_freeze_acks(self):
        copied = self.copy_book(self.book_a, "transactions")
        log = copied["directory"] / "events.log"
        barrier = Barrier(3)  # both writers plus this harness
        release = Event()
        committing = self._start(_transaction_writer,
                                 (copied["state"], "commit", log, "0091_commit_writer",
                                  True, barrier, release), release)
        aborting = self._start(_transaction_writer,
                               (copied["state"], "abort", log, "0092_abort_writer",
                                False, barrier, release), release)
        barrier.wait(timeout=90)  # both are in flight before either touches the book
        self.assertTrue(_wait_for(lambda: log.is_file() and "abort in-transaction"
                                  in log.read_text(encoding="utf-8")))
        freeze = self._spawn(copied, "freeze")
        self.assertTrue(_wait_for(lambda: _status(copied["state"]) == maintenance.FREEZING))
        time.sleep(0.5)
        self.assertIsNone(freeze.poll(), "freeze acked while transactions were open")
        release.set()  # the committing writer finishes; the aborting writer then aborts
        committing.join(90)
        aborting.join(90)
        out, err = freeze.communicate(timeout=90)
        self.assertEqual(freeze.returncode, 0, out + err)
        names = {name for name, in self._sql(copied, "SELECT name FROM django_migrations "
                                                    "WHERE name LIKE '009%'")}
        self.assertEqual(names, {"0091_commit_writer"},
                         "an in-flight change did not commit or abort completely")
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN)

    def test_freeze_and_thaw_cannot_interleave(self):
        copied = self.copy_book(self.book_a, "race")
        log = copied["directory"] / "events.log"
        release = Event()
        worker = self._start(_hold_admission,
                             (copied["state"], "request-2", log, release), release)
        self.assertTrue(_wait_for(lambda: log.is_file() and "request-2 admitted"
                                  in log.read_text(encoding="utf-8")))
        freeze = self._spawn(copied, "freeze")
        self.assertTrue(_wait_for(lambda: _status(copied["state"]) == maintenance.FREEZING),
                        "the freeze never recorded its pending hold")
        thaw = self._spawn(copied, "thaw")  # a thaw cannot race a freeze mid-drain
        time.sleep(0.5)
        self.assertIsNone(freeze.poll(), "freeze acked while a request was in flight")
        self.assertIsNone(thaw.poll(), "thaw proceeded while the freeze held the transition lock")
        release.set()
        worker.join(90)
        first, second = freeze.communicate(timeout=90), thaw.communicate(timeout=90)
        self.assertEqual(freeze.returncode, 0, first[0] + first[1])
        self.assertEqual(thaw.returncode, 0, second[0] + second[1])
        # Serialized, not interleaved: the freeze acknowledged, then the thaw reopened.
        self.assertEqual(_status(copied["state"]), maintenance.OPEN,
                         "a racing freeze/thaw left a half state")

    def test_a_freeze_that_cannot_drain_fails_closed_as_a_pending_freeze(self):
        copied = self.copy_book(self.book_a, "drain-timeout")
        log = copied["directory"] / "events.log"
        release = Event()
        worker = self._start(_hold_admission,
                             (copied["state"], "request-3", log, release), release)
        self.assertTrue(_wait_for(lambda: log.is_file() and "request-3 admitted"
                                  in log.read_text(encoding="utf-8")))
        refused = self._run(copied, "freeze", "1")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("Freeze refused", refused.stderr)
        self.assertIn("drain", refused.stdout + refused.stderr)
        self.assertEqual(_status(copied["state"]), maintenance.FREEZING)
        refused_command = self._run(copied, "scan_reminders")
        self.assertEqual(refused_command.returncode, 1)
        self.assertIn("maintenance hold", refused_command.stderr)
        release.set()
        worker.join(90)
        completed = self._run(copied, "freeze")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN)

    def test_a_pending_freeze_survives_an_interrupted_freeze(self):
        copied = self.copy_book(self.book_a, "interrupted")
        log = copied["directory"] / "events.log"
        release = Event()
        worker = self._start(_hold_admission,
                             (copied["state"], "request-4", log, release), release)
        self.assertTrue(_wait_for(lambda: log.is_file() and "request-4 admitted"
                                  in log.read_text(encoding="utf-8")))
        freeze = self._spawn(copied, "freeze")
        self.assertTrue(_wait_for(lambda: _status(copied["state"]) == maintenance.FREEZING))
        freeze.terminate()
        freeze.wait(timeout=60)  # the freeze process dies mid-drain
        self.assertEqual(_status(copied["state"]), maintenance.FREEZING,
                         "the pending hold did not survive the interruption")
        refused = self._run(copied, "scan_reminders")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("maintenance hold", refused.stderr)
        release.set()
        worker.join(90)
        completed = self._run(copied, "freeze")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN)
        thaw = self._run(copied, "thaw")
        self.assertEqual(thaw.returncode, 0, thaw.stdout + thaw.stderr)
        self.assertEqual(_status(copied["state"]), maintenance.OPEN)

    def test_thaw_waits_for_an_admitted_request_before_reopening(self):
        copied = self.copy_book(self.book_a, "thaw-drain")
        self._freeze(copied)
        log = copied["directory"] / "events.log"
        release = Event()
        # A request that was already admitted when the freeze completed.
        worker = self._start(_hold_admission,
                             (copied["state"], "request-5", log, release), release)
        self.assertTrue(_wait_for(lambda: log.is_file() and "request-5 admitted"
                                  in log.read_text(encoding="utf-8")))
        thaw = self._spawn(copied, "thaw")
        time.sleep(0.75)
        self.assertIsNone(thaw.poll(), "thaw reopened while a request was in flight")
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN)
        release.set()
        worker.join(90)
        out, err = thaw.communicate(timeout=90)
        self.assertEqual(thaw.returncode, 0, out + err)
        self.assertEqual(_status(copied["state"]), maintenance.OPEN)

    # --- command and reminder exclusion ---------------------------------------------

    def test_reminders_password_recovery_checks_and_new_refuse_during_a_freeze(self):
        copied = self.copy_book(self.book_a, "commands")
        before = self._db_digest(copied)
        self._freeze(copied)
        for command in (["scan_reminders"], ["changepassword", "owner"], ["check"], ["new"],
                        ["init"]):
            with self.subTest(command=command[0]):
                result = self._run(copied, *command)
                if command[0] == "init":
                    # A restart-time init must not start normal service either.
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn('"maintenance": "frozen"', result.stdout)
                else:
                    self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
                    self.assertIn("maintenance hold", result.stderr)
        self.assertEqual(self._db_digest(copied), before,
                         "a refused command touched the book database")

    def test_the_reminder_timer_writes_nothing_during_a_freeze_and_resumes_after_thaw(self):
        copied = self.copy_book(self.book_a, "timer")
        open_scan = self._run(copied, "scan_reminders")
        self.assertEqual(open_scan.returncode, 0, open_scan.stdout + open_scan.stderr)
        runs_before = self._sql(copied, "SELECT count(*) FROM core_reminderrun")[0][0]
        self.assertGreaterEqual(runs_before, 1)
        self._freeze(copied)
        snapshot = (self._sql(copied, "SELECT source, cycle, due, version FROM "
                                      "core_reminderoccurrence ORDER BY source, cycle"),
                    self._sql(copied, "SELECT count(*) FROM core_reminderrun")[0][0],
                    self._db_digest(copied))
        refused = self._run(copied, "scan_reminders")
        self.assertEqual(refused.returncode, 1)
        self.assertIn("maintenance hold", refused.stderr)
        self.assertEqual(self._sql(copied, "SELECT source, cycle, due, version FROM "
                                           "core_reminderoccurrence ORDER BY source, cycle"),
                         snapshot[0])
        self.assertEqual(self._sql(copied, "SELECT count(*) FROM core_reminderrun")[0][0],
                         snapshot[1])
        self.assertEqual(self._db_digest(copied), snapshot[2])
        thaw = self._run(copied, "thaw")
        self.assertEqual(thaw.returncode, 0, thaw.stdout + thaw.stderr)
        resumed = self._run(copied, "scan_reminders")
        self.assertEqual(resumed.returncode, 0, resumed.stdout + resumed.stderr)
        self.assertGreater(self._sql(copied, "SELECT count(*) FROM core_reminderrun")[0][0],
                           snapshot[1])

    # --- restart and serving ---------------------------------------------------------

    def test_restart_stays_frozen_and_thaw_returns_the_book_to_service(self):
        copied = self.copy_book(self.book_a, "restart")
        self._freeze(copied)
        before = self._db_digest(copied)
        init = self._run(copied, "init")  # books-init.service runs this on every boot
        self.assertEqual(init.returncode, 0, init.stdout + init.stderr)
        self.assertIn('"maintenance": "frozen"', init.stdout)
        preflight = self._run(copied, "preflight")
        self.assertEqual(preflight.returncode, 1)
        facts = json.loads(preflight.stdout)
        self.assertEqual(facts["maintenance"], maintenance.FROZEN)
        self.assertFalse(facts["may_start"])
        self.assertIn("maintenance hold", " ".join(facts["reasons"]))
        refused = self._run(copied, "scan_reminders")
        self.assertEqual(refused.returncode, 1)
        self.assertEqual(self._db_digest(copied), before)
        thaw = self._run(copied, "thaw")
        self.assertEqual(thaw.returncode, 0, thaw.stdout + thaw.stderr)
        started = self._run(copied, "preflight")
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertEqual(json.loads(started.stdout)["maintenance"], maintenance.OPEN)

    def test_a_second_instance_cannot_own_the_same_book(self):
        copied = self.copy_book(self.book_a, "second-instance")
        before = self._db_digest(copied)
        ready, release = Event(), Event()
        serving = self._start(_hold_writer, (copied["state"], ready, release), release)
        self.assertTrue(ready.wait(60), "the stand-in serving instance never took the lock")
        second_ready, second_release = Event(), Event()
        competitor = self._start(_hold_writer, (copied["state"], second_ready, second_release),
                                 second_release)
        competitor.join(60)
        self.assertFalse(second_ready.is_set(),
                         "a second instance acquired the writer lock for the same book")
        refused = self._run(copied, "start")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("already serving", refused.stderr)
        self.assertEqual(self._db_digest(copied), before)
        release.set()
        serving.join(90)
        after = self._run(copied, "scan_reminders")  # the exclusion clears with the instance
        self.assertEqual(after.returncode, 0, after.stdout + after.stderr)

    @unittest.skipUnless(os.name == "posix", "the packaged gunicorn serving path is Linux")
    def test_a_restarted_service_serves_only_the_maintenance_page(self):
        import urllib.error
        import urllib.request
        copied = self.copy_book(self.book_a, "serving")
        loopback = dict(copied["profile"], proxy="127.0.0.1")
        self._freeze(copied)
        before = _book_records(copied["state"])
        # Isolated listener: a private ephemeral loopback port is reserved here
        # (bind to port 0, then listen) and passed to the serving child as an
        # inherited fd, so this check talks only to the instance it started and
        # never to a service already running on the default 8080 or through a
        # proxy. The launcher and a real gunicorn worker still serve; only the
        # bind argument is exchanged for fd://N (see SERVE_LAUNCHER above).
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(128)
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        server = subprocess.Popen([sys.executable, "-c", SERVE_LAUNCHER, str(listener.fileno()),
                                   str(SERVER)], cwd=str(ROOT),
                                  env=self._launcher_env(copied, profile=loopback),
                                  pass_fds=(listener.fileno(),),
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        try:
            code = headers = None
            deadline = time.monotonic() + 45
            while time.monotonic() < deadline:
                try:
                    urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=3)
                except urllib.error.HTTPError as problem:
                    code, headers = problem.code, dict(problem.headers)
                    break
                except OSError:
                    time.sleep(0.25)
            if code is None:  # the serving child never answered: report its own log
                server.terminate()
                server.wait(timeout=60)
                self.fail("the maintenance service never answered; launcher output:\n"
                          + server.stdout.read())
            self.assertEqual(code, 503, "the frozen service did not answer with the maintenance page")
            self.assertEqual(headers.get("Retry-After"), maintenance.RETRY_AFTER)
            self.assertEqual(_status(copied["state"]), maintenance.FROZEN)
            self.assertEqual(_book_records(copied["state"]), before,
                             "serving the maintenance page touched the book")
            self.assertTrue(_locks_are_empty(copied["state"]),
                            "the maintenance-mode instance wrote into a lock file")
        finally:
            server.terminate()
            server.wait(timeout=60)
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN)

    # --- the WSGI boundary -------------------------------------------------------------

    def test_a_frozen_book_answers_503_before_django_touches_the_database(self):
        copied = self.copy_book(self.book_a, "wsgi-frozen")
        self._freeze(copied)
        before = self._db_digest(copied)
        answer = self._wsgi(copied)
        self.assertEqual(answer["status"], "503 Service Unavailable")
        self.assertEqual(answer["headers"].get("Retry-After"), maintenance.RETRY_AFTER)
        self.assertEqual(self._db_digest(copied), before,
                         "the 503 path consulted the book database")
        # No web bypass: a request cannot change the maintenance state.
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN)
        # The proxy boundary still runs first, frozen or not.
        refused = self._wsgi(copied, remote="10.0.0.4")
        self.assertEqual(refused["status"], "403 Forbidden")
        thawed = self._run(copied, "thaw")
        self.assertEqual(thawed.returncode, 0, thawed.stdout + thawed.stderr)
        open_answer = self._wsgi(copied)
        self.assertTrue(open_answer["status"].startswith(("200", "302")), open_answer["status"])

    def test_admission_is_held_for_the_full_lifecycle_of_a_streamed_response(self):
        copied = self.copy_book(self.book_a, "wsgi-stream")
        directory = Path(self.subtest("wsgi-stream"))
        environment = dict(self._launcher_env(copied), DJANGO_SETTINGS_MODULE="config.settings",
                           DJANGO_DEBUG="1", DJANGO_ALLOWED_HOSTS="books.internal.example",
                           DJANGO_DATA_DIR=str(copied["state"]), BOOKS_PROXY_IP=PROXY_IP)
        child = subprocess.Popen([sys.executable, "-c", WSGI_CHILD, str(directory),
                                  PROXY_IP, "https", "hold"], cwd=str(ROOT), env=environment,
                                 stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertTrue(_wait_for(lambda: (directory / "returned").exists()),
                            "the WSGI response never returned")
            drain = maintenance.FileLock.acquire(copied["state"] / maintenance.ADMIT_FILE,
                                                 "exclusive", timeout=0)
            self.assertIsNone(drain, "the drain succeeded while the response was still open")
            (directory / "release").write_text("1", encoding="utf-8")
            self.assertTrue(_wait_for(lambda: (directory / "closed").exists()),
                            "the child never consumed and closed the response")
            drain = maintenance.FileLock.acquire(copied["state"] / maintenance.ADMIT_FILE,
                                                 "exclusive", timeout=30)
            self.assertIsNotNone(drain,
                                 "admission was not released when the response closed")
            drain.release()
            answer = json.loads((directory / "status.txt").read_text(encoding="utf-8"))
            self.assertTrue(answer["status"].startswith(("200", "302")), answer["status"])
        finally:
            if child.poll() is None:
                child.terminate()
            child.wait(timeout=60)

    def test_the_proxy_boundary_still_rejects_untrusted_requests(self):
        copied = self.copy_book(self.book_a, "wsgi-proxy")
        for remote, scheme in (("10.0.0.4", "https"), (PROXY_IP, "http")):
            with self.subTest(remote=remote, scheme=scheme):
                answer = self._wsgi(copied, remote=remote, scheme=scheme)
                self.assertEqual(answer["status"], "403 Forbidden")

    # --- future holds and invalid state ------------------------------------------------

    def test_a_job_hold_blocks_everything_and_thaw_refuses_to_clear_it(self):
        copied = self.copy_book(self.book_a, "job-hold")
        maintenance.write_hold(maintenance.HELD, "job", "migration job (M12-004)",
                               "maintenance-job", source=copied["state"])
        before = self._db_digest(copied)
        refused_thaw = self._run(copied, "thaw")
        self.assertEqual(refused_thaw.returncode, 1, refused_thaw.stdout + refused_thaw.stderr)
        self.assertIn("Thaw refused", refused_thaw.stderr)
        self.assertIn("approved maintenance job", refused_thaw.stderr + refused_thaw.stdout)
        refused_freeze = self._run(copied, "freeze")
        self.assertEqual(refused_freeze.returncode, 1)
        self.assertIn("approved maintenance job", refused_freeze.stderr + refused_freeze.stdout)
        refused_command = self._run(copied, "scan_reminders")
        self.assertEqual(refused_command.returncode, 1)
        self.assertIn("maintenance hold", refused_command.stderr)
        answer = self._wsgi(copied)
        self.assertEqual(answer["status"], "503 Service Unavailable")
        preflight = self._run(copied, "preflight")
        self.assertEqual(json.loads(preflight.stdout)["maintenance"], maintenance.HELD)
        self.assertEqual(self._db_digest(copied), before)

    def test_an_invalid_hold_fails_closed_for_every_path(self):
        copied = self.copy_book(self.book_a, "invalid-hold")
        (copied["state"] / maintenance.STATE_FILE).write_text("{\"nonsense\": true}",
                                                               encoding="utf-8")
        before = self._db_digest(copied)
        status = self._run(copied, "status")
        self.assertIn('"maintenance": "invalid"', status.stdout)
        for command in ("scan_reminders", "changepassword", "thaw", "freeze"):
            with self.subTest(command=command):
                result = self._run(copied, *([command] if command != "changepassword"
                                             else [command, "owner"]))
                self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        answer = self._wsgi(copied)
        self.assertEqual(answer["status"], "503 Service Unavailable")
        self.assertEqual(self._db_digest(copied), before)

    # --- the authorized thaw recovery gate (M12-002) ---------------------------------

    def test_thaw_refuses_to_reopen_a_swapped_book(self):
        # After a freeze, the initialization record no longer matches the signing
        # key: the book is no longer a recognized installation. Thaw must keep the
        # hold in force rather than reopen a swapped book (UPGRADE_ROADMAP.md
        # §Persistent installation: check identity before allowing writes).
        copied = self.copy_book(self.book_a, "thaw-swapped")
        self._freeze(copied)
        before = self._db_digest(copied)
        (copied["state"] / installation.MARKER_FILE).write_text("0" * 64, encoding="ascii")
        refused = self._run(copied, "thaw")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("Thaw refused", refused.stderr)
        self.assertIn("recognized", refused.stderr + refused.stdout)
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN,
                         "a refused thaw cleared the hold")
        self.assertEqual(self._db_digest(copied), before, "a refused thaw touched the book")
        refused_command = self._run(copied, "scan_reminders")
        self.assertEqual(refused_command.returncode, 1)
        self.assertIn("maintenance hold", refused_command.stderr)

    def test_thaw_refuses_to_reopen_a_book_with_an_incompatible_schema(self):
        # The book has applied a core migration this release does not contain, so
        # its schema is not exactly compatible. Thaw must refuse and stay frozen;
        # only the approved migration job (M12-004) may bring it forward.
        copied = self.copy_book(self.book_a, "thaw-incompatible")
        self._freeze(copied)
        connection = sqlite3.connect(str(copied["state"] / "db.sqlite3"))
        try:
            connection.execute("INSERT INTO django_migrations (app, name, applied) "
                               "VALUES ('core', '9999_from_a_newer_release', "
                               "'2026-12-18 12:00:00')")
            connection.commit()
        finally:
            connection.close()
        refused = self._run(copied, "thaw")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("Thaw refused", refused.stderr)
        self.assertIn("compatible", refused.stderr + refused.stdout)
        self.assertEqual(_status(copied["state"]), maintenance.FROZEN,
                         "a refused thaw cleared the hold")

    def test_thaw_reopens_a_compatible_book_and_a_command_then_reaches_django(self):
        # The recovery gate must not block a genuinely compatible book: after an
        # authorized thaw the book reopens, and a launcher command actually reaches
        # Django (the operator check runs the framework check; a reminder scan
        # writes a run) rather than stopping at the preflight.
        copied = self.copy_book(self.book_a, "thaw-serve")
        self._freeze(copied)
        thaw = self._run(copied, "thaw")
        self.assertEqual(thaw.returncode, 0, thaw.stdout + thaw.stderr)
        self.assertEqual(_status(copied["state"]), maintenance.OPEN)
        check = self._run(copied, "check")
        self.assertEqual(check.returncode, 0, check.stdout + check.stderr)
        self.assertIn("System check", check.stdout + check.stderr)
        runs_before = self._sql(copied, "SELECT count(*) FROM core_reminderrun")[0][0]
        scan = self._run(copied, "scan_reminders")
        self.assertEqual(scan.returncode, 0, scan.stdout + scan.stderr)
        self.assertGreater(self._sql(copied, "SELECT count(*) FROM core_reminderrun")[0][0],
                           runs_before, "the reopened book's reminder scan did not reach Django")

    def test_a_symlinked_hold_is_refused(self):
        copied = self.copy_book(self.book_a, "symlink-hold")
        target = copied["directory"] / "somewhere-else.json"
        target.write_text(json.dumps({"status": maintenance.FROZEN, "kind": "operator",
                                      "reason": "x", "actor": "operator"}), encoding="utf-8")
        try:
            os.symlink(str(target), str(copied["state"] / maintenance.STATE_FILE))
        except OSError:
            self.skipTest("This host does not allow creating a symlink here")
        preflight = self._run(copied, "preflight")
        self.assertEqual(preflight.returncode, 1)
        self.assertTrue(_has_reason(json.loads(preflight.stdout)["reasons"],
                                    "maintenance record is a symlink"),
                        preflight.stdout + preflight.stderr)

    @unittest.skipIf(os.name != "posix", "POSIX permission bits do not exist on this host")
    def test_a_group_readable_hold_blocks_startup(self):
        copied = self.copy_book(self.book_a, "hold-permissions")
        self._freeze(copied)
        os.chmod(copied["state"] / maintenance.STATE_FILE, 0o644)
        preflight = self._run(copied, "preflight")
        self.assertEqual(preflight.returncode, 1)
        self.assertTrue(_has_reason(json.loads(preflight.stdout)["reasons"],
                                    "readable by group or other"),
                        preflight.stdout + preflight.stderr)

    # --- M12-001 behavior preserved ----------------------------------------------------

    def test_maintenance_files_never_break_recognition_or_blank_initialization(self):
        copied = self.copy_book(self.book_a, "recognition")
        self._freeze(copied)
        preflight = self._run(copied, "preflight")
        facts = json.loads(preflight.stdout)
        self.assertEqual(facts["storage"], "book")
        self.assertEqual(facts["ledger"], "match")
        self.assertEqual(facts["maintenance"], maintenance.FROZEN)
        self.assertNotIn("Unmanaged file", " ".join(facts["reasons"]))
        thawed = self._run(copied, "thaw")
        self.assertEqual(thawed.returncode, 0, thawed.stdout + thawed.stderr)
        healthy = self._run(copied, "preflight")
        self.assertEqual(healthy.returncode, 0, healthy.stdout + healthy.stderr)

        fresh = self.copy_book(self.book_b, "blank")
        shutil.rmtree(fresh["state"])
        shutil.rmtree(fresh["ledger"].parent)
        initialized = self._run(fresh, "new")
        self.assertEqual(initialized.returncode, 0, initialized.stdout + initialized.stderr)
        facts = json.loads(self._run(fresh, "preflight").stdout)
        self.assertEqual(facts["maintenance"], maintenance.OPEN)
        self.assertTrue(facts["may_start"])

    def test_a_hold_recorded_on_blank_storage_is_inconsistent_and_blocks_initialization(self):
        fresh = self.copy_book(self.book_b, "blank-hold")
        shutil.rmtree(fresh["state"])
        shutil.rmtree(fresh["ledger"].parent)
        fresh["state"].mkdir(mode=0o700)
        maintenance.write_hold(maintenance.FROZEN, "operator", "fixture", "operator",
                               source=fresh["state"])
        refused = self._run(fresh, "new")
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("maintenance hold", refused.stderr)
        self.assertFalse((fresh["state"] / "db.sqlite3").exists())
