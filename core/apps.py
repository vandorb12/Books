"""Core app configuration.

- Enables SQLite WAL mode on file-backed connections (M0_TECHNICAL_PLAN.md:
  "SQLite in WAL mode on a persistent local Linux filesystem"). WAL mode is
  a persistent property of the database file, but setting it on connection
  open also covers freshly created files and is idempotent.
"""

from django.apps import AppConfig
from django.db.backends.signals import connection_created


def _enable_sqlite_wal(sender, connection, **kwargs):
    if connection.settings_dict.get("ENGINE") != "django.db.backends.sqlite3":
        return
    name = str(connection.settings_dict.get("NAME") or "")
    if not name or name == ":memory:":
        # In-memory databases cannot use WAL; nothing to enable.
        return
    if connection.connection is None:
        return
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA journal_mode=WAL;")


class CoreConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "core"

    def ready(self):
        connection_created.connect(_enable_sqlite_wal, dispatch_uid="core.enable_sqlite_wal")
        # Register core's production security system checks (Django does not
        # auto-import app checks modules; see core/checks.py).
        from . import checks  # noqa: F401
