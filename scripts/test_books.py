"""Run Books Django tests in independent SQLite processes."""
import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
CACHE = ROOT / ".pytest_cache" / "books"
HISTORY = CACHE / "seconds.json"
MAX_AUTO_JOBS = 16


def assign(ids, history, workers):
    """Give each next heaviest class to the least loaded worker."""
    classes = defaultdict(list)
    for name in ids:
        classes[name.rsplit(".", 1)[0]].append(name)
    bins = [[] for _ in range(min(workers, len(classes)))]
    loads = [0.0] * len(bins)
    costs = {
        key: sum(history.get(name, 0.4) for name in names)
        for key, names in classes.items()
    }
    for key in sorted(classes, key=costs.get, reverse=True):
        index = min(range(len(bins)), key=loads.__getitem__)
        bins[index].extend(classes[key])
        loads[index] += costs[key]
    return bins


def history_from(path):
    try:
        values = json.loads(path.read_text(encoding="utf8"))
        return {k: v for k, v in values.items()
                if type(v) in (float, int) and 0 < v < 86400}
    except (OSError, ValueError, AttributeError):
        return {}


def isolate(folder):
    # Do this before importing Django, even in the discovery process.
    os.environ.update(
        DJANGO_DATA_DIR=str(folder / "data"),
        DJANGO_TEST_DB=str(folder / "test.sqlite3"),
        DJANGO_SETTINGS_MODULE="config.settings",
        TEMP=str(folder), TMP=str(folder), TMPDIR=str(folder),
    )
    tempfile.tempdir = str(folder)
    sys.path.insert(0, str(ROOT))
    os.chdir(ROOT)
    import django
    django.setup()


def worker(folder):
    isolate(folder)
    from django.test.runner import DiscoverRunner
    from django.test.utils import iter_test_cases

    labels, names = json.loads((folder / "plan.json").read_text())
    selected = set(names)
    times = {}

    class TimedResult(unittest.TextTestResult):
        def startTest(self, test):
            super().startTest(test)
            self.started = time.monotonic()

        def stopTest(self, test):
            times[test.id()] = max(0.001, time.monotonic() - self.started)
            super().stopTest(test)

    class Runner(DiscoverRunner):
        def build_suite(self, *args, **kwargs):
            # Filter Django's own order, including TestCase before TransactionTestCase.
            suite = super().build_suite(*args, **kwargs)
            return self.test_suite(t for t in iter_test_cases(suite) if t.id() in selected)

        def get_resultclass(self):
            return TimedResult

        def run_suite(self, *args, **kwargs):
            result = super().run_suite(*args, **kwargs)
            for test, reason in result.skipped:
                print("SKIP", test.id(), json.dumps(str(reason)), flush=True)
            (folder / "result.json").write_text(json.dumps(
                [result.testsRun, len(result.skipped), times]))
            return result

    return int(bool(Runner(interactive=False, verbosity=0).run_tests(labels)))


def launch(folder, labels, names):
    folder.mkdir()
    (folder / "plan.json").write_text(json.dumps([labels, names]))
    start = time.monotonic()
    with (folder / "output.log").open("wb") as log:
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--worker", str(folder)],
            stdout=log, stderr=subprocess.STDOUT,
        )
    elapsed = time.monotonic() - start
    result = folder / "result.json"
    count, skips, times = json.loads(result.read_text()) if result.exists() else (0, 0, {})
    ok = proc.returncode == 0 and count == len(names) and set(times) == set(names)
    print(f"{folder.name}: {count}/{len(names)} tests, {skips} skipped, "
          f"{elapsed:.1f}s {'OK' if ok else 'FAILED'}", flush=True)
    if not ok or skips:
        print((folder / "output.log").read_text(errors="replace"), flush=True)
    return ok, times, skips


def run(folder, labels, jobs):
    start = time.monotonic()
    isolate(folder)
    from django.test.runner import DiscoverRunner
    from django.test.utils import iter_test_cases

    runner = DiscoverRunner(interactive=False, verbosity=0)
    runner.setup_test_environment()
    try:
        suite = runner.build_suite(labels)
        ids = [test.id() for test in iter_test_cases(suite)]
    finally:
        runner.teardown_test_environment()
    if not ids or len(set(ids)) != len(ids):
        raise SystemExit("Empty or duplicate test selection")
    history = history_from(HISTORY)
    if jobs is None:
        # Avoid starting many Django instances for a small focused selection.
        cpu_budget = max(1, (os.cpu_count() or 1) // 2)
        jobs = min(MAX_AUTO_JOBS, cpu_budget, 1 + (len(ids) - 1) // 20)
    groups = assign(ids, history, jobs)
    print(f"Books: {len(ids)} tests, {len(groups)} workers, "
          f"{sum(i in history for i in ids)} cached timings", flush=True)
    ok, skips, measured = True, 0, {}
    with ThreadPoolExecutor(len(groups)) as pool:
        pending = [pool.submit(launch, folder / f"group-{i+1}", labels, names)
                   for i, names in enumerate(groups)]
        for task in as_completed(pending):
            passed, times, skipped = task.result()
            ok &= passed
            measured.update(times)
            skips += skipped
    ok &= set(measured) == set(ids)
    if ok:
        history.update(measured)
        tmp = HISTORY.with_suffix(".tmp")
        tmp.write_text(json.dumps(history, sort_keys=True), encoding="utf8")
        tmp.replace(HISTORY)
    print(f"{'PASS' if ok else 'FAIL'} {len(measured)}/{len(ids)} tests, "
          f"{skips} skipped, {time.monotonic()-start:.1f}s", flush=True)
    return int(not ok)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("labels", nargs="*", default=["core"])
    parser.add_argument("-j", "--jobs", type=int, help="maximum worker processes")
    args = parser.parse_args()
    if args.jobs is not None and args.jobs < 1:
        parser.error("jobs must be positive")
    CACHE.mkdir(parents=True, exist_ok=True)
    with (CACHE / "run.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            parser.error("Another Books test run is active. Wait for its result.")
        with tempfile.TemporaryDirectory(prefix="books-tests-") as temp:
            return run(Path(temp), args.labels, args.jobs)


if __name__ == "__main__":
    if sys.argv[1:2] == ["--worker"]:
        sys.exit(worker(Path(sys.argv[2])))
    sys.exit(main())
