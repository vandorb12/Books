"""Race two workweek commands on separate connections to a disposable SQLite file."""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4


def check(directory):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=directory)
    import django

    django.setup()
    from django.core.management import call_command
    from django.db import connection, connections
    from django.contrib.auth import get_user_model
    from core.models import WorkWeek
    from core.tests_m2_001 import _make_base, _make_owner
    from core.week_changes import execute_week_change, WeekChangeConflict, WeekAuthorizationError

    if Path(connection.settings_dict["NAME"]).resolve().parent != Path(directory).resolve():
        raise RuntimeError("Unexpected database location")
    call_command("migrate", interactive=False, verbosity=0)
    user = _make_owner()
    _, _, _, engagement = _make_base()

    def submit(request_id):
        try:
            actor = get_user_model().objects.get(pk=user.pk)
            barrier.wait(timeout=10)
            result = execute_week_change(
                week_id=week.pk, expected_revision=1, user=actor,
                submission_id=request_id, operation="add_adjustment",
                payload={"category": "Vacation", "hours": "-2",
                         "service_date": week.service_start_date.isoformat()})
            return "retry" if result.replayed else "saved"
        except WeekChangeConflict:
            return "conflict"
        finally:
            connections.close_all()

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            for index in range(12):
                same_id = bool(index % 2)
                monday = date(2026, 9, 21) + timedelta(weeks=index)
                week = WorkWeek.objects.create(
                    engagement=engagement, service_start_date=monday,
                    service_end_date=monday + timedelta(days=4), baseline_hours=Decimal("40"))
                barrier = Barrier(2)
                first = uuid4()
                results = sorted(pool.map(submit, [first, first if same_id else uuid4()]))
                week.refresh_from_db()
                actual = (results, week.effective_hours, week.revision,
                          week.adjustments.count(), week.change_receipts.count())
                expected = (["retry" if same_id else "conflict", "saved"],
                            Decimal("38"), 2, 1, 1)
                print("Same submission" if same_id else "Different submissions", actual)
                if actual != expected:
                    raise AssertionError(expected)
        # Replay from a cached login object after an operator disables it.
        get_user_model().objects.filter(pk=user.pk).update(is_active=False)
        try:
            execute_week_change(
                week_id=week.pk, expected_revision=1, user=user,
                submission_id=first, operation="add_adjustment",
                payload={"category": "Vacation", "hours": "-2",
                         "service_date": week.service_start_date.isoformat()})
        except WeekAuthorizationError:
            print("Revoked account denied on replay")
        else:
            raise AssertionError("Deactivated actor replayed a submission")
    finally:
        connections.close_all()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="books-week-race-") as folder:
        check(folder)
