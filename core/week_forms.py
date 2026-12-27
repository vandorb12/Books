"""M10-002 helpers: write credentials for every ordinary workweek form.

Controlling documents: M10_002_TICKET.md, PERMISSIONS.md (Submission;
enforcement rules 1-2), M10_ROADMAP.md owner decisions, AGENTS.md rule 5.

Each ordinary workweek form (adjust only, confirm with an optional
adjustment, skip, reopen with acknowledgment, correct) carries four hidden
fields the view issues when it renders the form and checks when it accepts
the POST:

* ``submission_id`` — a fresh random UUID per rendered form. The browser
  returns it unchanged; ``core.week_changes.execute_week_change`` replays an
  exact retry and refuses changed reuse of an accepted id.
* ``expected_revision`` — the saved week's revision as the owner saw it.
  It is never inferred on POST: a POST without a well-formed revision is
  refused, so missing or malformed metadata fails safely even on legacy
  POSTs.
* ``form_proof`` — signature covering the account, week, form and metadata.
* ``saved_hours`` — signed display context only: the hours the form was
  showing, so a conflict page can compare what the owner saw with what is
  saved now. It is display-only and never trusted for any write.
"""

import uuid

from django.core import signing


class WeekCommandMetadataError(Exception):
    """A missing or invalid form must never acquire fresh authority."""


def week_command(request, week, action, total):
    """Bind the exact rendered snapshot to this principal and form."""
    command = {
        "submission_id": str(uuid.uuid4()),
        "expected_revision": str(week.revision),
        "saved_hours": f"{total:.2f}",
    }
    proof = signing.dumps(
        [request.user.pk, week.pk, action, command], salt="books.week.command.v1"
    )
    return {**command, "form_proof": proof}


def parse_week_command(request, week):
    """Verify the original snapshot. Never infer missing fields from the database."""
    action = request.resolver_match.url_name.removeprefix("workweek_")
    if action == "add_adjustment":
        action = "confirm"  # Two buttons share the hours form.
    fields = ("submission_id", "expected_revision", "saved_hours")
    error = WeekCommandMetadataError(
        "Books could not verify this form’s saved-week protection. Nothing was saved. "
        "Review the current week and try again."
    )
    if any(len(request.POST.getlist(key)) != 1 for key in (*fields, "form_proof")):
        raise error
    try:
        original = signing.loads(request.POST["form_proof"], salt="books.week.command.v1")
    except signing.BadSignature:
        raise error from None
    posted = {key: request.POST[key] for key in fields}
    if original != [request.user.pk, week.pk, action, posted]:
        raise error
    return {
        "submission_id": uuid.UUID(posted["submission_id"]),
        "expected_revision": int(posted["expected_revision"]),
        "saved_hours_seen": posted["saved_hours"],
    }
