from django.core.management.base import BaseCommand

from core.ledger import ensure_chart


class Command(BaseCommand):
    help = (
        "Seed the M4-001 ledger chart of accounts (structure/reference roles "
        "only). Repeatable: preserves existing IDs and owner labels and creates "
        "no opening balances or postings."
    )

    def handle(self, *args, **options):
        created = ensure_chart()
        if created:
            self.stdout.write(f"Seeded {len(created)} new ledger account(s): {', '.join(created)}")
        else:
            self.stdout.write("Ledger chart already present; no new accounts created.")
