from django.core.management.base import BaseCommand, CommandError

from core.reminders import scan


class Command(BaseCommand):
    help = "Refresh local reminder occurrences without changing the books."

    def handle(self, *args, **options):
        try:
            scan()
        except Exception as exc:
            raise CommandError(f"Reminder scan failed ({type(exc).__name__}). Retry after checking job health.") from None
        self.stdout.write("Reminder scan complete.")
