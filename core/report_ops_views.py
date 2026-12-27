"""M7-003 operational report pages and the owner month-review page.

Controlling documents: ``M7_003_TICKET.md`` (client/vendor/category detail,
receivables aging, reimbursements, reconciliation and close exceptions, the
preparer packet, and owner-only Mark month reviewed), ``M0_REPORTS.md``
(operational report sections and the close rule), and the M7_ROADMAP accepted
month-end signoff decision.

The six operational pages follow the M7-002 read-only discipline exactly:
``@login_required``, ``@require_GET``, the shared M7-001 scope form
(``report_views._report_request``), and no page posts, confirms, corrects,
ages or archives anything — every number comes from the accepted read models
in ``core.report_operations``.

M11-001 changed presentation only on these pages: each renders the one scope
state ``core.report_views`` resolved (what the controls asked for, what the page
actually applied, and the printed reason when the two differ), and the aging
page names its single balance date readably beside the ISO form its accepted
read, links and tests already use. No read model, amount, coverage judgment or
as-of rule moved.

The month-review page is the one page in this slice that may write, and only
the owner's explicit confirmation writes: the POST branch calls
``core.month_review.mark_month_reviewed`` with the digest the page previewed,
the reviewer taken from the logged-in account (never a posted name), a
per-form-render request id for exact-retry idempotency, and the owner's own
reason. The self-hosted deployment is single-owner (M0_TECHNICAL_PLAN), so
the authenticated session is the owner boundary; the action records a review
decision and posts nothing — no journal entry, no lock, no period change.
Every refusal (blocker, stale preview, replay conflict, competing signoff)
redirects back with its message and records nothing.
"""

from __future__ import annotations

import datetime
import uuid

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import Http404
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET

from . import month_review as mr
from . import report_dates
from . import report_operations as ro
from .report_views import _render, _report_request, _scope_context, month_index_window


def _month_param(raw: str) -> datetime.date:
    """Parse the ``YYYY-MM-DD`` month-start path segment. Only the first day
    of a real month names a month; anything else is a 404, never a guessed
    month."""
    try:
        month = datetime.date.fromisoformat(raw)
    except ValueError:
        raise Http404("Month links name a month start: YYYY-MM-01.") from None
    if month.day != 1:
        raise Http404("Month links name a month start: YYYY-MM-01.")
    return month


# --- operational report pages (read-only) ------------------------------------


@login_required
@require_GET
def report_clients(request):
    """Client income detail: cash-basis receipts attributed to clients
    through their recorded source links, with the billed-but-unpaid
    receivables view shown beside it and never merged into it."""
    report_request, scope_state = _report_request(request)
    report = ro.client_income_detail(report_request)
    return _render(request, "core/report_clients.html", report, active="clients",
                   scope_state=scope_state)


@login_required
@require_GET
def report_expenses(request):
    """Expense category detail with the vendors each posted expense names,
    and the unreviewed captures in the window disclosed separately as close
    blockers with no posted amount."""
    report_request, scope_state = _report_request(request)
    report = ro.expense_category_detail(report_request)
    return _render(request, "core/report_expenses.html", report, active="expenses",
                   scope_state=scope_state)


@login_required
@require_GET
def report_receivables_aging(request):
    """Receivables aging as of the window end, built entirely from the
    accepted receivables projections: derived payment status, aging buckets,
    awaiting-submission, paid, void/replaced history and legacy archives in
    their own sections."""
    report_request, scope_state = _report_request(request)
    report = ro.receivables_aging(report_request)
    return _render(request, "core/report_receivables_aging.html", report,
                   active="receivables_aging", scope_state=scope_state,
                   extra={"as_of_display":
                          report_dates.as_of_label(report["as_of"])})


@login_required
@require_GET
def report_reimbursements(request):
    """Reimbursable purchases and mileage trips in the window: billed or
    unbilled, each purchase's derived recovery state, and the receipt
    checklist. Nothing here marks recovery."""
    report_request, scope_state = _report_request(request)
    report = ro.reimbursements_summary(report_request)
    return _render(request, "core/report_reimbursements.html", report,
                   active="reimbursements", scope_state=scope_state)


@login_required
@require_GET
def report_close_exceptions(request):
    """Reconciliation status and close exceptions over the window: exactly
    the blockers and disclosed follow-ups a month signoff is refused or
    confirmed against, plus each month's derived review state."""
    report_request, scope_state = _report_request(request)
    report = ro.reconciliation_and_close(report_request)
    return _render(request, "core/report_close_exceptions.html", report,
                   active="close_exceptions", scope_state=scope_state)


@login_required
@require_GET
def report_preparer_packet(request):
    """One inspectable preparer packet assembled from the accepted reads —
    result, owner flows, reconciliation state, category detail and every
    unresolved item, each section keeping its own coverage label."""
    report_request, scope_state = _report_request(request)
    report = ro.preparer_packet(report_request)
    return _render(request, "core/report_preparer_packet.html", report,
                   active="preparer_packet", scope_state=scope_state)


# --- month review pages -------------------------------------------------------


@login_required
@require_GET
def month_review_index(request):
    """Every month the posted journal activity spans, with each month's
    derived review state. Reads only; the readiness detail lives on each
    month's own page."""
    report_request, scope_state = _report_request(request, default_window=month_index_window)
    index = ro.reviewed_months_index(report_request)
    return render(request, "core/month_review_index.html", {
        "index": index,
        "active_report": "months",
        **_scope_context(report_request, scope_state),
    })


@login_required
def month_review_page(request, month: str):
    """One month's close review: readiness blockers and disclosed
    follow-ups, the derived review status, the full immutable signoff
    history, and the owner's Mark month reviewed confirmation.

    GET reads only. Only the confirm POST can write, and it records a
    MonthReview decision — never a posting, lock or reconciliation change.
    """
    month_first = _month_param(month)
    try:
        view = mr.month_review_view(month_first)
    except mr.MonthReviewInputError as exc:
        raise Http404(str(exc)) from None

    if request.method == "POST":
        return _handle_signoff_post(request, month_first, view)

    return render(request, "core/month_review.html", {
        "view": view,
        "month": month_first.isoformat(),
        # A fresh request id per form render: an exact double-submit replays
        # idempotently, while a refused attempt that the owner fixes and
        # resubmits arrives as a new request against the new readiness facts.
        "signoff_request_id": str(uuid.uuid4()),
        "active_report": "months",
    })


def _handle_signoff_post(request, month_first: datetime.date, view: dict):
    action = (request.POST.get("action") or "").strip().lower()
    if action != "confirm":
        messages.error(request, "No confirmation was submitted; nothing was recorded.")
        return redirect("month_review_page", month=month_first.isoformat())
    if (request.POST.get("confirm") or "").strip() != "yes":
        messages.error(
            request,
            "Mark month reviewed needs your explicit confirmation on this "
            "page. Nothing was recorded.",
        )
        return redirect("month_review_page", month=month_first.isoformat())

    digest = (request.POST.get("preview_digest") or "").strip()
    reason = (request.POST.get("reason") or "").strip()
    raw_request_id = (request.POST.get("request_id") or "").strip()
    try:
        request_id = uuid.UUID(raw_request_id)
    except ValueError:
        messages.error(
            request,
            "This form's request identity was damaged, so nothing was "
            "recorded. Reload the month page and confirm again.",
        )
        return redirect("month_review_page", month=month_first.isoformat())

    try:
        result = mr.mark_month_reviewed(
            month_first,
            reviewer=request.user.get_username(),
            reason=reason,
            expected_digest=digest,
            request_id=request_id,
        )
    except mr.MonthReviewBlocked as exc:
        messages.error(request, f"{exc}")
    except mr.MonthReviewStale as exc:
        messages.error(request, f"{exc} Reload the month page to see the "
                                "current readiness facts and confirm those.")
    except mr.MonthReviewReplayConflict as exc:
        messages.error(request, f"{exc}")
    except mr.MonthReviewConflict as exc:
        messages.error(request, f"{exc}")
    except mr.MonthReviewInputError as exc:
        messages.error(request, f"{exc}")
    else:
        review = result["review"]
        if result["replayed"]:
            messages.success(
                request,
                f"This month is already reviewed by that same request "
                f"(revision {review.revision}). Nothing was recorded twice.",
            )
        else:
            disclosed = len(view["followups"])
            messages.success(
                request,
                f"Month {month_first.isoformat()} marked reviewed "
                f"(revision {review.revision}, review {review.review_id}). "
                f"Recorded without posting anything"
                + (f"; {disclosed} follow-up item(s) disclosed." if disclosed
                   else "; no follow-up items were open.")
                + " A later correction or backfill that touches this month "
                "will show Needs Recheck here while this decision stays "
                "inspectable.",
            )
    return redirect("month_review_page", month=month_first.isoformat())
