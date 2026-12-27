"""Exercise the M10 transition on disposable SQLite storage, never an installed book."""
import os
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def check(folder):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    os.environ.update(DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=folder)
    import django

    django.setup()
    from django.db import connection
    from django.db.migrations.executor import MigrationExecutor

    if Path(connection.settings_dict["NAME"]).resolve().parent != Path(folder).resolve():
        raise RuntimeError("Unexpected database location")
    old = [("core", "0061_local_reminders")]
    new = [("core", "0062_week_revision")]

    def migrate(target):
        executor = MigrationExecutor(connection)
        executor.migrate(target)
        return executor.loader.project_state(target).apps

    newer = [("core", "0063_m10_003_invoice_week_audit")]

    def check_integrity():
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA foreign_key_check")
            if cursor.fetchall():
                raise AssertionError("Foreign key violation")
            cursor.execute("PRAGMA integrity_check")
            if cursor.fetchall() != [("ok",)]:
                raise AssertionError("SQLite integrity check failed")

    def check_append_only(submission):
        """The stored boundary must refuse an edit and a deletion of a receipt."""
        for label, sql in (
                ("update", "UPDATE core_week_change_receipt SET actor_username = 'x' "
                           "WHERE submission_id = %s"),
                ("delete", "DELETE FROM core_week_change_receipt WHERE submission_id = %s")):
            try:
                with connection.cursor() as cursor:
                    cursor.execute(sql, [str(submission)])
            except Exception:
                continue
            raise AssertionError(f"{label} of an accepted receipt was allowed")
        with connection.cursor() as cursor:
            cursor.execute("SELECT name FROM sqlite_master WHERE type='trigger' "
                           "AND tbl_name='core_week_change_receipt'")
            names = {row[0] for row in cursor.fetchall()}
        if names != {"core_week_change_receipt_no_update",
                     "core_week_change_receipt_no_delete"}:
            raise AssertionError(f"append-only triggers missing: {sorted(names)}")

    try:
        apps = migrate(old)

        def create(model, **kwargs):
            return apps.get_model("core", model).objects.create(**kwargs)

        create("Business", name="Synthetic upgrade")
        client = create("Client", name="Synthetic client")
        service = create("Service", name="Support")
        engagement = create("Engagement", client=client, service=service,
                            description="Synthetic", expected_weekly_hours=Decimal("40"))
        week = create("WorkWeek", engagement=engagement, service_start_date=date(2026, 9, 21),
                      service_end_date=date(2026, 9, 25), baseline_hours=Decimal("40"))
        create("WorkAdjustment", work_week=week, service_date=date(2026, 9, 22),
               category="Vacation", hours=Decimal("-2"), note="Synthetic legacy")
        before = {
            name: apps.get_model("core", name).objects.values().get()
            for name in ("WorkWeek", "WorkAdjustment")
        }
        # Reversal is tested only on an untouched upgrade copy, before any
        # new submissions. Actual recovery uses the full matching snapshot.
        for target in (new, old, new):
            apps = migrate(target)
            for model, original in before.items():
                row = apps.get_model("core", model).objects.values(*original).get()
                if row != original:
                    raise AssertionError(f"Legacy {model} changed during {target}")
            if target == new:
                if apps.get_model("core", "WorkWeek").objects.get().revision != 1:
                    raise AssertionError("Wrong initial revision")
                if apps.get_model("core", "WeekChangeReceipt").objects.exists():
                    raise AssertionError("Fabricated history for legacy adjustment")
            check_integrity()
        print("Synthetic 0061 to 0062, reverse and reapply passed")

        # M10-003 B: making the recorded account id optional rebuilds the receipt
        # table on SQLite. A book that already has receipts must keep every row,
        # keep the append-only triggers, and keep them after a rollback.
        receipt_id = uuid.uuid4()
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO core_week_change_receipt (submission_id, work_week_id, "
                "actor_user_id, actor_username, source, login_reference, browser_label, "
                "created_at, operation, reason, old_status, new_status, "
                "old_effective_hours, new_effective_hours, old_revision, new_revision, "
                "payload_digest, adjustment_ids, event_ids) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s, datetime('now'), %s, %s, %s, %s, "
                "%s, %s, %s, %s, %s, '[]', '[]')",
                [str(receipt_id), week.pk, 1, "owner", "service", "", "",
                 "confirm", "corrected before the audit fields existed",
                 "needs_confirmation", "confirmed", "40", "40", 1, 2, "0" * 64],
            )
        older = new
        for target in (newer, older, newer):
            migrate(target)
            with connection.cursor() as cursor:
                cursor.execute("PRAGMA table_info(core_week_change_receipt)")
                columns = {row[1] for row in cursor.fetchall()}
                wanted = [name for name in ("actor_user_id", "actor_username", "source",
                                            "operation", "old_revision", "new_revision",
                                            "staged_by") if name in columns]
                cursor.execute(
                    f"SELECT {', '.join(wanted)} FROM core_week_change_receipt "
                    "WHERE submission_id = %s", [str(receipt_id)])
                row = cursor.fetchone()
            expected = [1, "owner", "service", "confirm", 1, 2]
            if "staged_by" in wanted:
                expected.append("")
            if list(row) != expected:
                raise AssertionError(f"Receipt history changed during {target}: {row}")
            check_append_only(receipt_id)
            check_integrity()
        print("Synthetic 0062 to 0063, reverse and reapply kept the receipt and its "
              "append-only boundary")
        apps = migrate(newer)
        rate = create("EffectiveRate", engagement_id=engagement.pk,
                      effective_from=date(2026, 9, 1), hourly_cents=10000)
        invoice = create("Invoice", client_id=client.pk, status="draft")
        allocation = create("InvoiceWorkAllocation", invoice_id=invoice.pk,
                            work_week_id=week.pk, description_snapshot="Original")
        create("InvoiceRateSegment", allocation_id=allocation.pk, rate_id=rate.pk,
               hourly_cents=10000, allocated_hours=Decimal("38"), line_cents=380000)
        history = {name: apps.get_model("core", name).objects.values().get()
                   for name in ("Business", "WorkWeek", "WorkAdjustment", "EffectiveRate",
                                "Invoice", "InvoiceWorkAllocation", "InvoiceRateSegment")}
        calendar = [("core", "0069_reviewed_prices")]
        for target in (calendar, newer, calendar):
            apps = migrate(target)
            for name, previous in history.items():
                assert apps.get_model("core", name).objects.values(*previous).get() == previous, name
            if target == calendar:
                assert apps.get_model("core", "Business").objects.get().followup_weekday == "mon"
                assert apps.get_model("core", "EffectiveRate").objects.get().weekend_hourly_cents is None
                assert apps.get_model("core", "InvoiceRateSegment").objects.get().day_kind == "regular"
                assert apps.get_model("core", "InvoiceWorkAllocation").objects.get().reviewed_prices == []
            check_append_only(receipt_id)
            check_integrity()
        print("Synthetic 0063 to 0069, reverse and reapply preserved weekly and billing evidence")
    finally:
        connection.close()


if __name__ == "__main__":
    with TemporaryDirectory(prefix="books-week-upgrade-") as directory:
        check(directory)
