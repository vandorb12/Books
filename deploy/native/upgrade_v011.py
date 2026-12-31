"""Upgrade the browser-installed Ubuntu 26.04 Books v0.1 appliance in place."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile


HERE = Path(__file__).resolve().parent
LIVE = Path("/opt/books")
OLD = Path("/opt/books-v0.1-before-0.1.1")
NEXT = Path("/opt/books-v0.1.1-stage")
PYTHON = "/usr/bin/python3.14"
TIMERS = ("books-reminders.timer", "books-network-refresh.timer")


def require(ok, message):
    if not ok:
        raise SystemExit(message)


def digest(path):
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def stage(live, candidate):
    """Only patch matched v0.1 files. Keep the installed wheels and operator tools."""
    require(live.is_dir() and not live.is_symlink(), "Expected the original /opt/books directory.")
    require(not candidate.exists() and not candidate.is_symlink(), "Staging path already exists.")
    require(not any(p.is_symlink() for p in live.rglob("*")), "Unexpected link in application files.")
    plan = json.loads((HERE / "v01-upgrade-files.json").read_text())
    sources = {}
    for name, (before, after) in plan.items():
        target = live / name
        require(target.resolve().is_relative_to(live.resolve()), "Unexpected patch path.")
        source = HERE / name if name == "release.json" else HERE.parents[1] / name
        require((digest(target) if target.is_file() else None) == before,
                f"Unexpected v0.1 file: {name}. No data changed.")
        require(digest(source) == after, f"Wrong update source: {name}")
        sources[name] = source
    shutil.copytree(live, candidate, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    for name, source in sources.items():
        target = candidate / name
        shutil.copyfile(source, target)
        target.chmod(0o644)
        require(digest(target) == plan[name][1], f"Staging failed: {name}")
    require(json.loads((candidate / "release.json").read_text())["release"] == "0.1.1",
            "Unexpected candidate release.")


def server(app, *args):
    command = ["/usr/sbin/runuser", "-u", "books", "--", PYTHON, "-I", "-B", "-S",
               str(app / "server.py"), *map(str, args)]
    return subprocess.run(command, cwd=app, text=True, stdout=subprocess.PIPE,
                          check=True).stdout.strip()


def system(*args):
    subprocess.run(["/usr/bin/systemctl", *args], check=True)


def main():
    require(os.geteuid() == 0 and sys.version_info[:2] == (3, 14),
            "Run as root inside the Ubuntu 26.04 Books container with Python 3.14.")
    require(not OLD.exists() and not OLD.is_symlink(), "Previous application already exists.")
    require((LIVE / "vendor").is_dir() and Path("/var/lib/books/db.sqlite3").is_file(),
            "Cannot identify the native installation.")
    unit = subprocess.check_output(["/usr/bin/systemctl", "show", "books.service",
                                    "-p", "ExecStart", "--value"], text=True)
    require(PYTHON in unit and "/opt/books/server.py" in unit, "Unexpected Books service.")
    system("is-active", "--quiet", "books.service")
    server(LIVE, "preflight")
    require(input("Verified a separate, restorable container backup including book storage? Type BACKED UP: ")
            == "BACKED UP", "Cancelled before changes.")
    stage(LIVE, NEXT)
    active = [timer for timer in TIMERS if subprocess.run(
        ["/usr/bin/systemctl", "is-active", "--quiet", timer]).returncode == 0]
    directory = Path(tempfile.mkdtemp(prefix="books-before-011-", dir="/var/backups"))
    shutil.chown(directory, user="books", group="books")
    backup = directory / "recovery"
    print("Recovery copy location:", backup, flush=True)
    if active:
        system("stop", *active)
    server(LIVE, "freeze")
    system("stop", "books.service", "books-reminders.service", "books-network-refresh.service")
    server(LIVE, "backup", backup)
    server(LIVE, "verify-backup", backup)
    plan = json.loads(server(NEXT, "migrate-job", backup))
    require(plan.get("conversion") == "awaiting approval" and plan.get("source_head") == "0070_book_setup"
            and plan.get("rehearsal_head") == "0072_mileage_income", "Unexpected migration plan.")
    print("Verified backup. Rehearsal passed for v0.1 to v0.1.1.")
    if input("Type UPGRADE to convert this book, or press Enter to reopen v0.1: ") != "UPGRADE":
        server(LIVE, "thaw")
        system("start", "books.service", *active)
        print("Cancelled. Previous application still active. Staged files retained at", NEXT)
        return
    result = json.loads(server(NEXT, "migrate-job", backup, plan["approval"]))
    require(result.get("conversion") == "converted", "Conversion did not validate.")
    LIVE.rename(OLD)
    NEXT.rename(LIVE)
    result = json.loads(server(LIVE, "return-service"))
    require(result.get("return") == "reopened", "Reopening checks did not pass.")
    server(LIVE, "preflight")
    system("start", "books.service", *active)
    system("is-active", "--quiet", "books.service")
    print("Books v0.1.1 started. Check totals, documents and recent trips before entering new work.")


if __name__ == "__main__":
    try:
        main()
    except (Exception, KeyboardInterrupt, SystemExit):
        print("Stopped. Preserve the recovery copy and original container backup. "
              "If paused, do not force a restart or initialize a new book.", file=sys.stderr)
        raise
