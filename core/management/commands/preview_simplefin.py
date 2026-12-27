import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from core.simplefin import SimpleFINError, preview_account


class Command(BaseCommand):
    help = "Preview a local SimpleFIN JSON fixture without connecting or importing."

    def add_arguments(self, parser):
        parser.add_argument("fixture", type=Path)
        parser.add_argument("--account", required=True)
        parser.add_argument("--kind", choices=("checking", "card"), required=True)
        parser.add_argument("--polarity", required=True,
                            choices=("positive_is_increase", "positive_is_decrease"))

    def handle(self, *, fixture, account, kind, polarity, **options):
        try:
            with fixture.open("rb") as source:
                raw = source.read(2_000_001)
            if len(raw) > 2_000_000:
                raise CommandError("SimpleFIN fixture exceeds 2 MB.")
            result = preview_account(json.loads(raw), account_id=account,
                                     is_card=kind == "card", polarity=polarity)
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise CommandError("Could not read a valid local JSON fixture.") from exc
        except SimpleFINError as exc:
            raise CommandError(str(exc)) from exc
        if result is None:
            self.stdout.write("No posted transactions.")
        elif not result.ok:
            raise CommandError("Statement preview rejected the fixture.")
        else:
            self.stdout.write(f"{result.valid_row_count} posted rows. "
                              f"Net balance change: {result.total_delta_cents} cents.")
