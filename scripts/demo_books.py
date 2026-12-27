"""Disposable Books walkthrough. Run with the project Python, never imported by the app."""
from datetime import date
import os
from pathlib import Path
import secrets
import sys
import tempfile
from wsgiref.simple_server import make_server


def check_restore(source):
    """Restore the disposable book at its original path with the source offline."""
    import subprocess
    import shutil
    from django.db import connections
    from scripts.snapshot_books import snapshot, check_database
    import sqlite3
    from contextlib import closing

    connections.close_all()
    root = source.parent.resolve()
    if (source.resolve() != root / "book" or not root.name.startswith("books-demo-")
            or root.parent != Path(tempfile.gettempdir()).resolve()):
        raise RuntimeError("Recovery check requires the disposable demo location")
    target = root / "snapshot"
    snapshot(source, target)
    # Absolute document paths require the original layout on the replacement host.
    # Move the disposable original out of reach before reading any restored bytes.
    original = root / "original"
    source.rename(original)
    shutil.copytree(target, source)
    with closing(sqlite3.connect(original / "db.sqlite3")) as before, \
            closing(sqlite3.connect(source / "db.sqlite3")) as after:
        check_database(after)
        for table, in before.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            sql = 'SELECT COUNT(*) FROM "' + table.replace('"', '""') + '"'
            assert before.execute(sql).fetchone() == after.execute(sql).fetchone()
    subprocess.run([sys.executable, "manage.py", "shell", "-c", """
from hashlib import sha256
from pathlib import Path
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import Client
from core.models import InvoicePDF, ReceiptDocument, ReminderOccurrence
browser = Client(HTTP_HOST="127.0.0.1")
browser.force_login(get_user_model().objects.get(username="synthetic-owner"))
home = browser.get("/")
assert home.status_code == 200 and b"$3,850.00" in home.content
assert ReminderOccurrence.objects.exists()
pdf = InvoicePDF.objects.get(is_current=True)
receipt = ReceiptDocument.objects.get(filename="sample-proof.pdf")
for record, url in [(pdf, f"/invoices/{pdf.invoice_id}/download/"),
                    (receipt, f"/receipts/{receipt.pk}/download/")]:
    assert Path(record.storage_path).resolve().is_relative_to(settings.DATA_DIR.resolve())
    response = browser.get(url)
    assert response.status_code == 200
    payload = b"".join(response.streaming_content) if response.streaming else response.content
    assert payload.startswith(b"%PDF") and sha256(payload).hexdigest() == record.sha256_hex
print("Restored SQLite, reminders, balance and authenticated PDF and receipt hashes verified.")
"""], cwd=Path(__file__).resolve().parents[1], check=True,
                   env=dict(os.environ, DJANGO_DATA_DIR=str(source)))


def demo(directory, check):
    os.environ.update(DJANGO_SETTINGS_MODULE="config.settings", DJANGO_DATA_DIR=str(directory),
                      DJANGO_DEBUG="1", DJANGO_ALLOWED_HOSTS="127.0.0.1",
                      DJANGO_SECRET_KEY=secrets.token_urlsafe(48))
    import django
    django.setup()
    from django.conf import settings
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application
    from django.db import connections
    from django.test import Client

    from core.invoices import add_allocation, create_draft
    from core.tests_m7_003 import DatedAgingBookTests

    if Path(settings.DATABASES["default"]["NAME"]).resolve() != Path(directory).resolve() / "db.sqlite3":
        raise RuntimeError("Demo requires its own empty database.")
    settings.SESSION_COOKIE_NAME = "books_demo_" + secrets.token_hex(6)
    settings.CSRF_COOKIE_NAME = settings.SESSION_COOKIE_NAME + "_csrf"
    try:
        call_command("migrate", verbosity=0)
        fixture = DatedAgingBookTests()
        fixture.client = Client()
        password = secrets.token_urlsafe(18)
        try:
            fixture.setUp()
            day = date(2026, 5, 10)
            fixture.applied_payment(fixture.invoice, 15000, day, day, "Synthetic May")
            draft = create_draft(fixture.billing_client)
            for monday in (date(2026, 4, 20), date(2026, 4, 27)):
                add_allocation(draft, fixture._confirmed_week(monday))
            from core.models import WorkWeek
            pilot = WorkWeek.objects.create(
                engagement=fixture.engagement, service_start_date=date(2026, 5, 11),
                service_end_date=date(2026, 5, 17), baseline_hours=40)
            fixture.owner.set_password(password)
            fixture.owner.save()
        finally:
            fixture.doCleanups()  # release the fixture's pinned April clock
        if check:
            browser = Client(HTTP_HOST="127.0.0.1")
            assert browser.login(username=fixture.owner.username, password=password)
            review = browser.get(f"/work/{pilot.pk}/")
            assert b'week-panel' in review.content
            assert b"hours day by day" in review.content
            calendar = browser.get("/work/calendar/?view=week&date=2026-05-11")
            assert calendar.status_code == 200 and b"Edit week" in calendar.content
            assert f"/work/{pilot.pk}/".encode() in calendar.content
            page = browser.get("/")
            assert page.status_code == 200
            for value in (b"80.00 h reserved", b"40.00 h available", b"$3,850.00"):
                assert value in page.content, value
            call_command("scan_reminders")
            from core.purchases import create_purchase, upload_receipt
            purchase = create_purchase(fixture.billing_client, day, "Synthetic cable", 1200)
            upload_receipt(purchase, b"%PDF-1.4 synthetic receipt", "sample-proof.pdf",
                           "application/pdf")
            check_restore(Path(directory))
            print("Verified disposable Overview, login, draft, free work and payment.")
            return
        with make_server("127.0.0.1", 0, get_wsgi_application()) as server:
            address = f"http://127.0.0.1:{server.server_port}/"
            print(f"Synthetic Books only. Open {address}")
            print(f"Review http://127.0.0.1:{server.server_port}/work/{pilot.pk}/")
            print(f"Calendar http://127.0.0.1:{server.server_port}/work/calendar/?view=week&date=2026-05-11")
            print(f"User {fixture.owner.username}   Temporary password {password}", flush=True)
            print("Stop with Ctrl+C to discard this book.", flush=True)
            if "--open" in sys.argv:
                import webbrowser
                try:
                    webbrowser.open_new_tab(address)
                except (OSError, webbrowser.Error):
                    print("Open the printed address in your browser.")
            try:
                server.serve_forever()
            except KeyboardInterrupt:
                pass
    finally:
        connections.close_all()


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    with tempfile.TemporaryDirectory(prefix="books-demo-") as tmp:
        demo(Path(tmp) / "book", "--check" in sys.argv)
