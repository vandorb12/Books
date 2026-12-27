"""Shared controlled-clock helper for synthetic fixtures (owner remediation 2026-10-11).

Fixtures that record an external retraction must reproduce a real
issue -> submission -> retraction order. Rather than hard-coding retraction
dates against the real local date (which makes a March retraction look like it
precedes an October issue), these helpers pin the two finalize indirections
(``core.finalize._issue_local_date`` and ``core.finalize._utc_now``) to an
early synthetic clock so the recorded evidence is chronologically valid.

This is a test-only seam. Production code calls the real clock.
"""
from contextlib import contextmanager
from datetime import date, datetime
from unittest import mock

from django.utils import timezone

from core import finalize as _finalize

EARLY_ISSUE = date(2026, 1, 1)
EARLY_SUBMIT = datetime(2026, 1, 2, 9, 0)


def _aware(naive):
    return timezone.make_aware(naive, timezone.get_current_timezone())


@contextmanager
def pinned_book_clock(issue=EARLY_ISSUE, submit=EARLY_SUBMIT):
    submit_aware = _aware(submit)
    with mock.patch.object(_finalize, "_issue_local_date", return_value=issue), \
            mock.patch.object(_finalize, "_utc_now", return_value=submit_aware):
        yield


def start_pinned_book_clock(testcase, issue=EARLY_ISSUE, submit=EARLY_SUBMIT):
    submit_aware = _aware(submit)
    first = mock.patch.object(_finalize, "_issue_local_date", return_value=issue)
    second = mock.patch.object(_finalize, "_utc_now", return_value=submit_aware)
    first.start()
    second.start()
    testcase.addCleanup(first.stop)
    testcase.addCleanup(second.stop)
