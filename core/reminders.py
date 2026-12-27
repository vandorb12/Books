"""Local reminder timing. Only current source actions may render."""
from datetime import datetime, time, timedelta
from itertools import batched
from time import sleep
from uuid import uuid4

from django.core import signing
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import Max
from django.utils import timezone

from .db_conflicts import retry_conflicts
from .models import Business, ReminderDecision, ReminderOccurrence, ReminderRun
from .overview import overview_groups
from .workweeks import PACIFIC, confirmation_due, followup_due, next_confirmation, pacific_instant

SALT = "books.reminder.v1"


def timing(item, now, business):
    today = now.astimezone(PACIFIC).date()
    if item["kind"] == "confirm" and business:
        # The stored due stays the first prompt for this week. The follow-up is a
        # second prompt of the same task (DEC-WORK-REVIEW-002): dashboard() surfaces
        # it, and it never rewrites an earlier due or adds a second task row.
        # Existing pending work or a schedule change can still precede the threshold.
        return item["monday"], min(confirmation_due(business, item["monday"]), now)
    if item["kind"] in {"draft", "bill", "submit"}:
        monthly = business and business.billing_cadence == "monthly"
        cycle = today.replace(day=1) if monthly else today - timedelta(days=today.weekday())
        return cycle, pacific_instant(cycle, time(9))
    return item.get("cycle", today), item.get("due", pacific_instant(today, time()))


def latest_decisions():
    latest = ReminderDecision.objects.values("source").annotate(last=Max("pk")).values("last")
    return {d.source: d for d in ReminderDecision.objects.filter(pk__in=latest)}


@transaction.atomic
def dashboard(now, pages=None):
    unavailable = []
    groups = overview_groups(now, unavailable=unavailable)
    expenses = next((i["count"] for _, items in groups for i in items
                     if i["kind"] == "expenses"), 0)
    if pages is not None:
        groups = [(heading, Paginator(items, 12).get_page(pages.get(heading)))
                  for heading, items in groups]
    decisions = latest_decisions()
    business = Business.objects.first()
    tomorrow = now.astimezone(PACIFIC).date() + timedelta(days=1)
    until = pacific_instant(tomorrow, time(9))
    for _, items in groups:
        for item in items:
            previous = decisions.get(item["key"])
            quiet = (previous and previous.version == item["version"]
                     and previous.until and previous.until > now)
            _, due = timing(item, now, business)
            item["quiet_until"] = previous.until if quiet else None
            if item["kind"] == "confirm" and business and not quiet:
                followup = followup_due(business, item["monday"])
                if now >= followup:
                    item["followup_due"] = True
                else:
                    item["followup_at"] = followup.astimezone(PACIFIC)
            item["emphasis"] = not quiet and due <= now and item.get("highlight", True)
            item["token"] = signing.dumps([
                str(uuid4()), item["key"], item["version"], previous.pk if previous else 0,
                None if quiet else until.isoformat()], salt=SALT)
    last = ReminderRun.objects.filter(finished__isnull=False, failed=False).order_by("-finished").first()
    recent = ReminderRun.objects.order_by("-pk").first()
    return dict(groups=groups, unavailable=unavailable, checked=now,
                expense_needs_review_count=expenses,
                next_check=next_confirmation(business, now) if business else None,
                last_scan=last and last.finished,
                scan_failed=recent and recent.failed,
                stale=last and now - last.finished > timedelta(minutes=30))


def decide(token, now):
    request_id, key, version, prior, value = signing.loads(token, salt=SALT)
    until = datetime.fromisoformat(value) if value else None

    @transaction.atomic
    def save():
        replay = ReminderDecision.objects.filter(request_id=request_id).first()
        if replay:
            return (replay.source, replay.version, replay.until) == (key, version, until)
        previous = ReminderDecision.objects.filter(source=key).order_by("-pk").first()
        if (previous.pk if previous else 0) != prior:
            return False
        if until and until != pacific_instant(now.astimezone(PACIFIC).date()+timedelta(days=1), time(9)):
            return False
        if not until and not (previous and previous.until and previous.until > now):
            return False
        live = any(i["key"] == key and i["version"] == version
                   for _, items in overview_groups(now, unavailable=[]) for i in items)
        if not live:
            return False
        ReminderDecision.objects.create(source=key, version=version, request_id=request_id, until=until)
        return True
    return retry_conflicts(save)


def data_version():
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA data_version")
        return cursor.fetchone()[0]


class ScanChanged(Exception):
    """A concurrent commit requires a fresh read of the source queues."""


def scan(now=None):
    """Replayable batches. Restart from sources if another connection committed."""
    now = now or timezone.now()
    run = retry_conflicts(lambda: ReminderRun.objects.create(started=now))

    def reconcile():
        generation = data_version()
        business = Business.objects.first()
        groups = overview_groups(now)
        rows = (i for _, items in groups for i in items)
        count = 0
        for batch in batched(rows, 100):
            records = []
            for item in batch:
                cycle, due = timing(item, now, business)
                if due <= now:
                    records.append(ReminderOccurrence(
                        source=item["key"], version=item["version"], cycle=cycle,
                        due=due, checked=now))
            count += len(batch)
            with transaction.atomic():
                # Acquire the SQLite writer before validating this read generation.
                ReminderRun.objects.filter(pk=run.pk).update(scanned=count)
                if data_version() != generation:
                    raise ScanChanged
                ReminderOccurrence.objects.bulk_create(
                    records, update_conflicts=True, unique_fields=["source", "cycle"],
                    update_fields=["version", "due", "checked"])
        if data_version() != generation:
            raise ScanChanged

    try:
        for attempt in range(5):
            try:
                retry_conflicts(reconcile)
            except ScanChanged:
                sleep(.05 * (2 ** attempt))
                continue
            retry_conflicts(lambda: ReminderRun.objects.filter(pk=run.pk).update(
                finished=max(now, timezone.now())))
            return
        raise RuntimeError("Books changed repeatedly during reminder scan.")
    except Exception:
        retry_conflicts(lambda: ReminderRun.objects.filter(pk=run.pk).update(failed=True))
        raise
