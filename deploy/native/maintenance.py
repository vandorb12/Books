"""Local operator maintenance holds for one recognized book (M12-002).

Standard library only, so the launcher, the WSGI boundary and the reminder
service can consult the hold before Django or the book database is touched.

Contract: UPGRADE_ROADMAP.md §Proposed operator flow step 2 ("Enter maintenance.
Warn active sessions, prevent new writes, stop scheduled writers, drain in-flight
work and exclude competing instances. Serve a maintenance page during migration.
A restart must respect the freeze."), M12_TICKETS.md 002 (active change commits
or aborts completely; new writes, reminders and commands blocked; restart stays
frozen; authorized recovery path), PERMISSIONS.md §Authority by operation
(maintenance is a local operator procedure; the ordinary web process cannot
enter or leave maintenance) and DEC-UPGRADE-001 (maintenance mode is supported;
Books performs no automatic action).

Mechanics:
- One durable state file inside book storage records the hold. It survives a
  restart, so a restart remains frozen. An absent file means open. A present but
  unreadable hold fails closed: nothing is admitted and no thaw is allowed.
- Cross-process admission uses OS file locks the kernel releases if a holder
  dies. In-flight requests and commands hold a shared admission lock for their
  full lifecycle, including a streamed WSGI response's close. freeze and thaw
  serialize on an exclusive transition lock and drain by taking the admission
  lock exclusively, so a freeze is acknowledged only after every in-flight
  change has committed or aborted completely, and a racing thaw cannot interleave.
- freeze records a pending hold durably before draining; if the freeze is
  interrupted the pending hold survives and admissions stay closed.
- A hold whose kind is "job" belongs to the approved maintenance job (M12-004
  and later). thaw refuses to clear it: no unrestricted thaw of a future
  migration or recovery hold. A "retired" hold records a completed rollback
  cutover (M12-005): the retired release is not reopened by thaw or by the
  authorized maintenance path either, so one book derived from one identity is
  in service at a time.
- Locking uses POSIX flock where the host has it and the Win32 LockFileEx
  shared/exclusive byte-range model on Windows. No third-party dependency.
"""
import errno
import json
import os
import secrets
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

STATE_ENV = "BOOKS_STATE_DIR"
DEFAULT_STATE = "/var/lib/books"
STATE_FILE = ".maintenance"
JOB_FILE = ".maintenance-job"  # the approved maintenance job's durable progress record (M12-004)
ADMIT_FILE = ".maintenance-admit"
TRANSITION_FILE = ".maintenance-transition"
WRITER_FILE = ".maintenance-writer"
LOCK_FILES = frozenset({ADMIT_FILE, TRANSITION_FILE, WRITER_FILE})
OPEN = "open"
FREEZING = "freezing"
FROZEN = "frozen"
HELD = "held"
RESTORING = "restoring"
RETIRED = "retired"
OPERATOR_KINDS = frozenset({FREEZING, FROZEN})
JOB_KINDS = frozenset({HELD, RESTORING, RETIRED})
RETRY_SECONDS = 0.05
RETRY_AFTER = "900"
MAINTENANCE_MESSAGE = b"Books is under maintenance. No changes are being accepted. Try again later.\n"


class MaintenanceError(Exception):
    """The maintenance state is unreadable or the requested change is not allowed."""


def state_dir(source=None):
    """The book storage directory: given explicitly, or from BOOKS_STATE_DIR."""
    if source is not None:
        return Path(source)
    return Path(os.environ.get(STATE_ENV) or DEFAULT_STATE)


def state_path(source=None):
    return state_dir(source) / STATE_FILE


def read_hold(source=None):
    """The recorded hold, or None when the book is open. A dangling or symlinked
    hold is invalid state, not an absent one."""
    path = state_path(source)
    if path.is_symlink():
        raise MaintenanceError("The maintenance record is a symlink")
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as problem:
        raise MaintenanceError("The maintenance record cannot be read") from problem
    if not isinstance(raw, dict):
        raise MaintenanceError("The maintenance record is not a valid object")
    fields = {name: str(raw.get(name, "")) for name in ("status", "kind", "reason", "actor")}
    if fields["status"] not in OPERATOR_KINDS | JOB_KINDS:
        raise MaintenanceError("The maintenance record has an unknown status")
    if fields["kind"] not in ("operator", "job"):
        raise MaintenanceError("The maintenance record names no valid owner")
    # A status and an owner must agree: an operator hold is only freezing/frozen,
    # a job hold only a job status. An inconsistent pair is invalid state, not a
    # hold to reason about, and fails closed like an unreadable one.
    if fields["kind"] == "operator" and fields["status"] not in OPERATOR_KINDS:
        raise MaintenanceError("An operator maintenance hold cannot have status " + fields["status"])
    if fields["kind"] == "job" and fields["status"] not in JOB_KINDS:
        raise MaintenanceError("A maintenance job hold cannot have status " + fields["status"])
    if not fields["reason"] or not fields["actor"]:
        raise MaintenanceError("The maintenance record is incomplete")
    fields["changed_at"] = str(raw.get("changed_at", ""))
    return fields


def status(source=None):
    """open, or the recorded hold status. Invalid state raises: callers fail closed."""
    hold = read_hold(source)
    return OPEN if hold is None else hold["status"]


def admissible(value):
    return value == OPEN


def _open_lock_file(path):
    if path.is_symlink():
        raise MaintenanceError("The maintenance lock is a symlink")
    flags = os.O_RDWR | os.O_CREAT
    if os.name == "nt":
        flags |= getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as problem:
        raise MaintenanceError("The maintenance lock cannot be opened: " + str(problem)) from problem
    try:
        os.fchmod(fd, 0o600)
    except (OSError, AttributeError):
        pass  # Windows: the CRT applies the process umask
    return fd


class FileLock:
    """An OS file lock held until released or the holding process exits.

    kind "shared": one in-flight request or command. kind "exclusive": a
    freeze/thaw transition or drain. The kernel releases the lock if the holder
    dies, so a crashed worker cannot pin the drain. The lock belongs to the open
    file descriptor: it survives a fork and clears when the last descriptor for
    it closes. Each Books process — the serving launcher, each command, each
    operator freeze or thaw — opens its own descriptor, so one process never
    hides a book from another's admission check."""

    def __init__(self, path, fd, kind):
        self.path, self.fd, self.kind, self.closed = path, fd, kind, False

    @classmethod
    def acquire(cls, path, kind, blocking=True, timeout=None):
        """kind "shared" maps to POSIX LOCK_SH / LockFileEx shared; "exclusive"
        to LOCK_EX / LOCKFILE_EXCLUSIVE_LOCK. timeout None blocks, 0 tries once,
        a positive number polls until the deadline. Returns None when refused."""
        fd = _open_lock_file(Path(path))
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            if os.name == "posix":
                import fcntl
                flags = fcntl.LOCK_SH if kind == "shared" else fcntl.LOCK_EX
                if not blocking or deadline is not None:
                    flags |= fcntl.LOCK_NB
                try:
                    fcntl.flock(fd, flags)
                    break
                except OSError as problem:
                    if problem.errno not in (errno.EACCES, errno.EAGAIN):
                        os.close(fd)
                        raise MaintenanceError("The maintenance lock failed: " + str(problem)) from problem
            else:
                if _windows_lock(fd, kind == "exclusive",
                                 blocking and deadline is None):
                    break  # acquired
            if deadline is None:
                time.sleep(RETRY_SECONDS)
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                os.close(fd)
                return None
            time.sleep(min(RETRY_SECONDS, remaining))
            blocking = False
        return cls(path, fd, kind)

    def release(self):
        if self.closed:
            return
        self.closed = True
        if os.name != "posix":
            try:
                _windows_unlock(self.fd)
            except Exception:
                pass  # closing the handle releases the lock anyway
        try:
            os.close(self.fd)
        except OSError:
            pass


def _windows_lock(fd, exclusive, block):
    import ctypes
    overlapped = ctypes.c_byte * 32
    handle = ctypes.c_void_p(_osfhandle(fd))
    flags = (0x2 if exclusive else 0) | (0 if block else 0x1)
    return bool(ctypes.windll.kernel32.LockFileEx(handle, flags, 0, 1, 0, overlapped()))


def _windows_unlock(fd):
    import ctypes
    overlapped = ctypes.c_byte * 32
    handle = ctypes.c_void_p(_osfhandle(fd))
    ctypes.windll.kernel32.UnlockFileEx(handle, 0, 1, 0, overlapped())


def _osfhandle(fd):
    import msvcrt
    return msvcrt.get_osfhandle(fd)


def transition_lock(timeout=None, source=None):
    return FileLock.acquire(state_dir(source) / TRANSITION_FILE, "exclusive", timeout=timeout)


def drain(timeout=None, source=None):
    """Take the admission lock exclusively: returns once every in-flight request
    and command has finished, and refuses new admissions while held."""
    return FileLock.acquire(state_dir(source) / ADMIT_FILE, "exclusive", timeout=timeout)


def admit(source=None):
    """The shared in-flight lock one request or command holds for its whole
    lifecycle. Returns None when the admission lock cannot be opened."""
    return FileLock.acquire(state_dir(source) / ADMIT_FILE, "shared")


def writer_lock(source=None):
    """The exclusive lock that lets exactly one instance serve this book.
    Returns (lock, None) or (None, reason)."""
    lock = FileLock.acquire(state_dir(source) / WRITER_FILE, "exclusive", timeout=0)
    if lock is None:
        return None, ("Another Books instance is already serving this book. "
                      "Only one instance may own the writable book.")
    return lock, None


def _write_hold_atomic(path, hold):
    record = {"status": hold["status"], "kind": hold["kind"], "reason": hold["reason"],
              "actor": hold["actor"],
              "changed_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    temporary = path.parent / (path.name + "." + secrets.token_hex(6) + ".new")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            json.dump(record, stream, sort_keys=True)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except OSError as problem:
        try:
            temporary.unlink()
        except OSError:
            pass
        raise MaintenanceError("The maintenance record cannot be written: " + str(problem)) from problem
    if os.name == "posix":
        directory_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)
    return record


def write_hold(status_value, kind, reason, actor, source=None):
    """Record a durable hold. The operator commands use kind "operator";
    write_hold is also the entry point the approved maintenance job (M12-004)
    will use for its own kinds, which thaw may not clear."""
    if status_value not in OPERATOR_KINDS | JOB_KINDS or kind not in ("operator", "job"):
        raise MaintenanceError("Refusing to record an invalid maintenance hold")
    if kind == "operator" and status_value not in OPERATOR_KINDS:
        raise MaintenanceError("Refusing to record an invalid maintenance hold")
    if kind == "job" and status_value not in JOB_KINDS:
        raise MaintenanceError("Refusing to record an invalid maintenance hold")
    if not reason or not actor:
        raise MaintenanceError("A maintenance hold must name its reason and actor")
    path = state_path(source)
    if path.is_symlink():
        raise MaintenanceError("The maintenance record is a symlink")
    return _write_hold_atomic(path, {"status": status_value, "kind": kind,
                                     "reason": reason, "actor": actor})


def _remove_hold(source=None):
    path = state_path(source)
    try:
        path.unlink()
    except FileNotFoundError:
        return
    except OSError as problem:
        raise MaintenanceError("The maintenance record cannot be cleared: " + str(problem)) from problem
    if os.name == "posix":
        directory_fd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(directory_fd)
        finally:
            os.close(directory_fd)


def freeze(reason="operator maintenance", actor="operator", timeout=None, source=None):
    """open -> freezing (durable) -> drain -> frozen, acknowledged only after the
    drain. A pending freezing hold survives an interrupted freeze and keeps
    admissions closed. Returns (ok, facts)."""
    transition = transition_lock(timeout, source)
    if transition is None:
        return False, {"status": status(source),
                       "reason": "Another maintenance transition is in progress."}
    try:
        try:
            hold = read_hold(source)
        except MaintenanceError as problem:
            return False, {"status": "invalid", "reason": str(problem)
                           + ". Thaw is refused until the record is verified."}
        if hold is not None and hold["kind"] != "operator":
            return False, {"status": hold["status"],
                           "reason": "This hold is owned by the approved maintenance job; "
                                     "freeze will not overwrite it."}
        if hold is not None and hold["status"] == FROZEN:
            return True, {"status": FROZEN, "already": True}
        if hold is not None and hold["status"] != FREEZING:
            return False, {"status": hold["status"], "reason": "freeze accepts an open book only."}
        if hold is None:
            write_hold(FREEZING, "operator", reason, actor, source)
        drain_lock = drain(timeout, source)
        if drain_lock is None:
            return False, {"status": FREEZING,
                           "reason": "In-flight work is still draining; the pending freeze "
                                     "stays in force and no new work is admitted."}
        drain_lock.release()
        record = write_hold(FROZEN, "operator", reason, actor, source)
        return True, {"status": FROZEN, "reason": reason, "actor": actor,
                      "changed_at": record["changed_at"]}
    finally:
        transition.release()


def thaw(actor="operator", timeout=None, source=None, verify=None):
    """frozen or a completed operator freezing -> open. Refuses a job hold, an
    invalid record, and any change that would leave a pending hold unverified.
    Takes the transition lock, so a thaw cannot race a freeze, and drains, so
    an admitted in-flight request finishes before the book reopens.

    When a verify callback is supplied the operator must pass it before the hold
    is cleared: after the drain and while the transition lock is still held, the
    book's recognized identity and exact schema compatibility are re-checked. If
    the book is missing, swapped, or incompatible the hold stays in force and the
    thaw is refused, so an operator can never reopen a book this release cannot
    safely serve (M12-002 authorized recovery path; UPGRADE_ROADMAP.md
    §Persistent installation). The callback returns (ok, reason) and is provided
    by the launcher, which is the only place that may consult the installation
    record; maintenance itself stays standard-library only."""
    transition = transition_lock(timeout, source)
    if transition is None:
        return False, {"status": status(source),
                       "reason": "Another maintenance transition is in progress."}
    try:
        try:
            hold = read_hold(source)
        except MaintenanceError as problem:
            return False, {"status": "invalid", "reason": str(problem)
                           + ". Thaw is refused until the record is verified."}
        if hold is None:
            return True, {"status": OPEN, "already": True}
        if hold["kind"] != "operator":
            return False, {"status": hold["status"],
                           "reason": "This hold is owned by the approved maintenance job. "
                                     "Only that job may end it; run status and follow the "
                                     "maintenance job guidance."}
        if hold["status"] not in OPERATOR_KINDS:
            return False, {"status": hold["status"], "reason": "thaw accepts a frozen book only."}
        drain_lock = drain(timeout, source)
        if drain_lock is None:
            return False, {"status": hold["status"],
                           "reason": "In-flight work is still draining; the book stays closed."}
        drain_lock.release()
        if verify is not None:
            try:
                verified, reason = verify()
            except Exception as problem:  # a failed check fails closed, never reopens
                return False, {"status": hold["status"],
                               "reason": "The book could not be verified before thaw: " + str(problem)}
            if not verified:
                return False, {"status": hold["status"],
                               "reason": reason or "The book is not safe to return to service."}
        _remove_hold(source)
        return True, {"status": OPEN, "reason": "operator thaw", "actor": actor}
    finally:
        transition.release()


def end_hold(kind, source=None):
    """End a recorded hold from the approved maintenance path only (M12-005 return to
    service, UPGRADE_ROADMAP.md step 5: "Reopen only after validation"). The caller
    must already hold the transition lock and the exclusive drain and must have
    re-read the hold under them; that is why an ordinary operator `thaw` still
    refuses a job hold while the authorized maintenance comparison may close its
    own. The hold owner must match `kind`; an invalid record fails closed.
    """
    hold = read_hold(source)
    if hold is None:
        raise MaintenanceError("There is no recorded hold to end.")
    if hold["kind"] != kind:
        raise MaintenanceError("This hold is owned by " + hold["kind"]
                               + "; the " + kind + " maintenance path cannot end it.")
    if hold["status"] == RETIRED:
        # A retirement records a completed rollback cutover (M12-005): the book it retired is not
        # reopened by any maintenance command, so exactly one book derived from one identity is in
        # service. Clearing it would let a retired release and its returned target serve at once.
        raise MaintenanceError("This hold records a completed rollback cutover; the retired release"
                               " is not reopened by a maintenance command. Preserve both states and"
                               " reconcile with the owner before switching.")
    _remove_hold(source)
    return {"status": OPEN, "reason": "maintenance comparison complete", "actor": hold["actor"]}


def facts(source=None):
    """{"status": ...} for the launcher summary; "invalid" never guesses open."""
    try:
        hold = read_hold(source)
    except MaintenanceError:
        return {"status": "invalid"}
    if hold is None:
        return {"status": OPEN}
    return {"status": hold["status"], "kind": hold["kind"], "reason": hold["reason"],
            "actor": hold["actor"], "changed_at": hold["changed_at"]}


def frozen_response(start_response):
    start_response("503 Service Unavailable",
                   [("Content-Type", "text/plain; charset=utf-8"),
                    ("Retry-After", RETRY_AFTER)])
    return [MAINTENANCE_MESSAGE]


def maintenance_app(environ, start_response):
    """The serving entry point while a hold is recorded: a plain 503 maintenance
    page with Retry-After, for every request, without importing Django."""
    return frozen_response(start_response)


class Guarded:
    """Holds the shared admission lock for the full request lifecycle: until the
    response iterable is exhausted and closed, including a streamed response."""

    def __init__(self, inner, lock):
        self._inner, self._lock, self._closed = inner, lock, False

    def __iter__(self):
        return iter(self._inner)

    def close(self):
        # Idempotent: a WSGI server may call close() and the interpreter may then
        # reach __del__, and a failing inner.close() must not be retried. The lock
        # is always released exactly once, even when the inner close raises.
        if self._closed:
            return
        self._closed = True
        try:
            close = getattr(self._inner, "close", None)
            if close is not None:
                close()
        finally:
            self._lock.release()

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def guarded(environ, start_response, books):
    """Admission gate in front of the book application. The hold is checked
    before Django is consulted, and checked again with the shared lock held so a
    freeze that began in between still drains this request."""
    try:
        if not admissible(status()):
            return frozen_response(start_response)
        lock = admit()
        if lock is None:
            return frozen_response(start_response)
    except MaintenanceError:
        return frozen_response(start_response)
    try:
        if not admissible(status()):
            lock.release()
            return frozen_response(start_response)
    except MaintenanceError:
        lock.release()
        return frozen_response(start_response)
    try:
        iterable = books(environ, start_response)
    except BaseException:
        lock.release()
        raise
    return Guarded(iterable, lock)
