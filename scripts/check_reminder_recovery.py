"""Exercise upgrades, concurrent scans and database restore in disposable books."""
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]


def run():
    with tempfile.TemporaryDirectory(prefix="books-recovery-") as tmp:
        base = Path(tmp)
        env = dict(os.environ, DJANGO_DATA_DIR=str(base / "first"), DJANGO_DEBUG="1")
        manage = [sys.executable, "manage.py"]

        def command(*args):
            return subprocess.run(manage + list(args), cwd=ROOT, env=env, check=True)

        command("migrate", "core", "0059", "--verbosity=0")
        command("shell", "-c", """
from core.models import Client, Engagement, Service
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from datetime import timedelta
executor = MigrationExecutor(connection)
node, = [n for n in executor.loader.graph.nodes if n[0]=='core' and n[1].startswith('0059')]
old = executor.loader.project_state([node]).apps
old.get_model('core', 'Business').objects.create(name='Synthetic')
today = timezone.localdate()
Engagement.objects.create(client=Client.objects.create(name='Synthetic'),
    service=Service.objects.create(name='Example'), description='Example',
    expected_weekly_hours=40, first_expected_week_start=today-timedelta(days=today.weekday(),weeks=530))
""")
        command("migrate", "--verbosity=0")
        jobs = [subprocess.Popen(manage + ["scan_reminders"], cwd=ROOT, env=env) for _ in range(2)]
        codes = [job.wait(timeout=120) for job in jobs]
        assert codes == [0, 0], codes
        target = base / "restored"
        target.mkdir()
        db = sqlite3.connect(base / "first" / "db.sqlite3")
        copy = sqlite3.connect(target / "db.sqlite3")
        try:
            db.backup(copy)
            query = "SELECT id, source, cycle, version FROM core_reminderoccurrence ORDER BY id"
            before = db.execute(query).fetchall()
            assert len(before) >= 529
            assert db.execute("SELECT count(*) FROM core_workweek").fetchone()[0] == 0
            env["DJANGO_DATA_DIR"] = str(target)
            command("scan_reminders")
            assert before == copy.execute(query).fetchall()
            assert copy.execute("SELECT count(*) FROM core_reminderrun WHERE finished IS NOT NULL").fetchone()[0] == 3
            print(len(before), "occurrences stable across overlap and restore")
            # On the restored copy, force two Work visits to see the same
            # unmaterialized week while Overview and the timer are active.
            command("shell", "-c", """
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from django.db import connections
from django.utils import timezone
from core import workweeks
from core.models import Business, Engagement, WorkWeek
from core.reminders import scan, dashboard, decide
now = timezone.now()
eng = Engagement.objects.get()
eng.first_expected_week_start = workweeks.latest_due_week(Business.objects.get(), now)
eng.save()
barrier = Barrier(2)
original = workweeks.eligible_weeks_for_engagement

def same_read(*args, **kwargs):
    result = original(*args, **kwargs)
    if not kwargs.get('business'):
        barrier.wait(timeout=20)
    return result

def worker(op):
    try:
        return op()
    finally:
        connections.close_all()

def visit():
    return len(workweeks.materialize_eligible_weeks(eng, now))

def hours():
    return dict(dashboard(now)['groups'])['Hours']

assert len(hours()) == 1
token = hours()[0]['token']
with patch.object(workweeks, 'eligible_weeks_for_engagement', same_read):
    with ThreadPoolExecutor(5) as pool:
        results = list(pool.map(worker, [visit, visit, lambda: scan(now),
                                         lambda: decide(token, now), hours]))
assert sum(results[:2]) == 1 and results[3] and len(results[4]) == 1
assert WorkWeek.objects.count() == 1 and hours()[0]['quiet_until']
workweeks.confirm_week(WorkWeek.objects.get(), 'synthetic')
assert not hours()
print('Overlapping Work visits, Overview, snooze, scan and confirmation passed')
""")
        finally:
            db.close()
            copy.close()


if __name__ == "__main__":
    run()
