"""M3-002 guided payment views (auth-gated).

M10-009 adds the read-only "Suggest earliest due first" action on the apply
screen (core/payment_suggestions.py, DEC-PAY-ORDER-001). Suggestions never
write; only the explicit save path applies money, and it re-checks the reviewed
split inside the existing application transaction.
"""

import datetime

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from . import ledger_corrections as corrections
from . import payment_suggestions as suggestions
from . import posting
from .funds import FundsServiceError
from .models import ClientPayment, PaymentApplication
from .payment_forms import PaymentApplyForm, PaymentRecordForm
from .payments import (
    PaymentServiceError,
    apply_payment,
    available_funds_cents,
    confirm_payment,
    dollars_to_cents,
    new_request_id,
    record_payment,
    reverse_application,
    reverse_payment,
)

# C2a: once an operational action posts through the ledger boundary, that boundary
# can refuse it (a mapping gate, a posting identity conflict, a linked reversal the
# correction boundary blocks). The whole action rolls back in that case, so the
# guided routes below state the refusal the owner can act on instead of letting a
# posting/correction error reach the caller as an unhandled error page. MappingError
# and MappingConflict are PostingError subclasses.
POSTING_REFUSAL = (posting.PostingError, corrections.LedgerCorrectionError)
MUTATION_REFUSAL = (PaymentServiceError, FundsServiceError) + POSTING_REFUSAL
PAYMENT_REVERSAL_REFUSAL = (PaymentServiceError,) + POSTING_REFUSAL


def refusal_message(exc):
    """Plain refusal text for the guided screens.

    Every service refusal here is a ValidationError subclass, whose __str__
    renders the internal message list ("['...']"). The owner needs the sentence,
    so the messages are joined instead.
    """
    if isinstance(exc, ValidationError):
        return " ".join(str(message) for message in exc.messages)
    return str(exc)


@login_required
def payment_list(request):
    payments = (
        ClientPayment.objects.select_related("client", "destination_account")
        .prefetch_related("applications__invoice", "applications__legacy_invoice")
        .order_by("-recorded_at")
    )
    rows = [
        {"payment": payment, "available_cents": available_funds_cents(payment)}
        for payment in payments
    ]
    return render(request, "core/payment_list.html", {"rows": rows})


@login_required
def payment_record(request):
    if request.method == "POST":
        form = PaymentRecordForm(request.POST)
        if form.is_valid():
            data = form.cleaned_data
            try:
                cents = dollars_to_cents(data["amount"])
                payment = record_payment(
                    data["client"],
                    cents,
                    request_id=data.get("request_id"),
                    notice_date=data["notice_date"],
                    reference=data["reference"],
                    evidence_note=data["evidence_note"],
                    actor=request.user.username,
                )
                if data["received_on"] and data["destination_account"]:
                    confirm_payment(
                        payment,
                        data["received_on"],
                        data["destination_account"],
                        actor=request.user.username,
                    )
                    messages.success(
                        request,
                        f"Recorded a received payment of ${cents / 100:.2f} from {data['client'].name}.",
                    )
                    return redirect("payment_apply", pk=payment.pk)
                messages.success(
                    request,
                    f"Saved pending evidence for ${cents / 100:.2f} from {data['client'].name}. "
                    "It stays pending until you confirm the receipt date and receiving account.",
                )
                return redirect("payment_detail", pk=payment.pk)
            except PaymentServiceError as exc:
                messages.error(request, str(exc))
    else:
        form = PaymentRecordForm(initial={"request_id": new_request_id()})
    return render(request, "core/payment_record.html", {"form": form})


@login_required
def payment_detail(request, pk):
    payment = get_object_or_404(
        ClientPayment.objects.select_related("client", "destination_account", "duplicate_of"),
        pk=pk,
    )
    applications = payment.applications.select_related("invoice", "legacy_invoice").order_by("created_at")
    corrections = payment.corrections.select_related("application").order_by("-created_at")
    from .models import FinancialAccount
    return render(
        request,
        "core/payment_detail.html",
        {
            "payment": payment,
            "applications": applications,
            "corrections": corrections,
            "accounts": FinancialAccount.objects.filter(is_active=True).order_by("name"),
            "available_cents": available_funds_cents(payment),
        },
    )


@login_required
@require_POST
def payment_confirm(request, pk):
    """Confirm a pending payment as received: requires the receipt date and the
    actual receiving account (LOCKED M3-DEST-001)."""
    payment = get_object_or_404(ClientPayment, pk=pk)
    received_on = request.POST.get("received_on")
    account_id = request.POST.get("destination_account")
    account = None
    if account_id:
        from .models import FinancialAccount
        account = FinancialAccount.objects.filter(pk=account_id, is_active=True).first()
    try:
        received_date = datetime.date.fromisoformat(received_on) if received_on else None
        confirm_payment(
            payment,
            received_date,
            account,
            acknowledge_duplicate=bool(request.POST.get("acknowledge_duplicate")),
            actor=request.user.username,
        )
        messages.success(request, "Payment confirmed as received. It can now fund an application.")
        return redirect("payment_apply", pk=payment.pk)
    except (PaymentServiceError, ValueError) as exc:
        messages.error(request, str(exc) or "Provide both the receipt date and the receiving account.")
        return redirect("payment_detail", pk=payment.pk)


@login_required
def payment_apply(request, pk):
    payment = get_object_or_404(ClientPayment, pk=pk)
    if payment.status != "received":
        messages.error(
            request,
            "This payment is not confirmed as received, so it cannot fund an application. "
            "Confirm the receipt date and receiving account first.",
        )
        return redirect("payment_detail", pk=payment.pk)

    # M10-009 (DEC-PAY-ORDER-001): "Suggest earliest due first" is an explicit
    # read-only action. It only fills the amount fields with a proposal; nothing
    # is applied until the owner saves the reviewed amounts below.
    suggestion = None
    suggestion_snapshot = None
    if request.method == "POST" and request.POST.get("suggest"):
        form = PaymentApplyForm(payment, request.POST)
        try:
            manual, cleared = suggestions.read_owner_amounts(form, request.POST)
            sources = {}
            for key, field_name in form.source_keys.items():
                source = request.POST.get(field_name)
                if source and source != form.SOURCE_OTHER:
                    sources[f"{key[0]}:{key[1]}"] = form.pool_funding_kind.get(source, source)
            suggestion = suggestions.suggest_split(
                payment, manual=manual, cleared=cleared, sources=sources)
        except suggestions.SuggestionError as exc:
            messages.error(request, refusal_message(exc))
        else:
            data = request.POST.copy()
            for row in suggestion["rows"]:
                key = form.field_keys[(row["kind"], row["target"].pk)]
                if row["origin"] == "manual":
                    # A customer direction or a manual entry stands exactly as typed.
                    continue
                data[key] = (
                    f"{row['cents'] // 100}.{row['cents'] % 100:02d}" if row["cents"] else ""
                )
                if row["origin"] == "suggested" and form.reviewed is not None:
                    data[form.source_keys[(row["kind"], row["target"].pk)]] = ""
            form = PaymentApplyForm(payment, data)
            suggestion_snapshot = suggestions.sign_snapshot(
                suggestions.build_snapshot(payment, suggestion)
            )
    elif request.method == "POST":
        # A repeated save that carries the same operation identity is answered
        # with the original result instead of a confusing "no funds left" error,
        # reusing the durable request identity the application service already
        # keeps (M3_002_TICKET behavior 6; core/payments.py R4).
        prior_request = (request.POST.get("request_id") or "").strip()
        if prior_request and PaymentApplication.objects.filter(
            request_id=prior_request, payment=payment
        ).exists():
            messages.success(
                request,
                "This application was already saved. Nothing was applied a second time.",
            )
            return redirect("payment_detail", pk=payment.pk)
        form = PaymentApplyForm(payment, request.POST)
        if form.is_valid():
            from .funds import funding_kind_for
            from .models import FUNDING_KIND_ADVANCE, FUNDING_KIND_CREDIT, FUNDING_KIND_DIRECT

            base_request = form.cleaned_data.get("request_id") or new_request_id()
            effective_date = form.cleaned_data["effective_date"]
            ordinary_kind = funding_kind_for(payment)
            entries = []
            for row in form.applications:
                entry = {
                    "invoice": row["target"],
                    "amount_cents": row["cents"],
                    "effective_date": effective_date,
                }
                # C2a: the funding kind comes from the source the owner named on
                # this row — a correction credit, one of the receipt's own reviewed
                # pools, or the receipt's standing purpose — never from an amount.
                if row["credit"] is not None:
                    entry["funding_kind"] = FUNDING_KIND_CREDIT
                    entry["source_credit"] = row["credit"]
                elif row["pool"] == PaymentApplyForm.SOURCE_RECEIPT_CREDIT:
                    entry["funding_kind"] = FUNDING_KIND_CREDIT
                    entry["source_receipt_credit"] = True
                elif row["pool"] == PaymentApplyForm.SOURCE_RECEIPT_ADVANCE:
                    entry["funding_kind"] = FUNDING_KIND_ADVANCE
                    entry["source_receipt_advance"] = True
                elif row["pool"] == PaymentApplyForm.SOURCE_RECEIPT_DIRECT:
                    entry["funding_kind"] = FUNDING_KIND_DIRECT
                else:
                    entry["funding_kind"] = ordinary_kind
                if row["service_cents"] is not None:
                    # Exact reviewed components only: the form already refused a
                    # partial split, so nothing here is inferred.
                    entry["service_cents"] = row["service_cents"]
                    entry["reimbursement_cents"] = row["reimbursement_cents"]
                    entry["mileage_cents"] = row.get("mileage_cents", 0)
                entries.append(entry)
            try:
                # C1/C3: the whole reviewed batch — every target and every funding
                # source — is one atomic operation under one durable request id.
                # M10-009: a confirmed split that came from a suggestion is
                # re-checked inside this same transaction against the live
                # eligibility, balances, source limits and available funds. A
                # changed balance stops the whole save for review — it is never
                # silently recomputed and the split is never partly applied. An
                # empty token means the owner allocated by hand (manual path).
                with transaction.atomic():
                    suggestions.verify_reviewed_context(
                        payment, request.POST.get(suggestions.SNAPSHOT_FIELD)
                    )
                    created = apply_payment(
                        payment, entries, actor=request.user.username, request_id=base_request
                    )
                messages.success(request, f"Applied {len(created)} application(s).")
                return redirect("payment_detail", pk=payment.pk)
            except MUTATION_REFUSAL as exc:
                messages.error(request, refusal_message(exc))
    else:
        form = PaymentApplyForm(
            payment,
            initial={"effective_date": timezone.localdate(), "request_id": new_request_id()},
        )

    from .funds import correction_credit_spendable_cents
    from .payments import correction_credit_remaining, target_balance_cents

    suggested_rows = {
        (row["kind"], row["target"].pk): row for row in (suggestion["rows"] if suggestion else [])
    }
    preview = [
        {
            "kind": kind,
            "target": target,
            "label": target.number or getattr(target, "original_id", None) or target.pk,
            "balance_cents": target_balance_cents(target),
            "due_date": target.due_date,
            "missing_due_date": target.due_date is None,
            "suggestion": suggested_rows.get((kind, target.pk)),
            "suggestion_note": (
                suggestions.ORIGIN_NOTES.get(suggested_rows[(kind, target.pk)]["origin"])
                if (kind, target.pk) in suggested_rows
                else None
            ),
            "field": form[form.field_keys[(kind, target.pk)]],
            "source_field": form[form.source_keys[(kind, target.pk)]],
            "component_fields": (
                [form[key] for key in form.component_keys[(kind, target.pk)]]
                if (kind, target.pk) in form.component_keys
                else []
            ),
        }
        for kind, target in form.targets
    ]
    if suggestion is not None:
        # The proposal is read in the order it was suggested: due date first,
        # missing due dates last (DEC-PAY-ORDER-001). The manual screen keeps
        # its existing order.
        rank = {
            row["identity"]: index for index, row in enumerate(suggestion["rows"])
        }
        preview.sort(
            key=lambda item: rank.get(
                suggestions.target_identity(item["kind"], item["target"]), len(rank)
            )
        )
    from .payments import available_funds_cents

    spendable_credit = correction_credit_spendable_cents(payment)
    available = available_funds_cents(payment)
    if suggestion_snapshot is None and request.method == "POST":
        submitted = request.POST.get(suggestions.SNAPSHOT_FIELD)
        if submitted:
            # A refused save re-anchors the confirmation recheck on the balances
            # this page now shows, so the next save is checked against what the
            # owner actually reviewed. A token that fails to read carries its
            # review intent no further.
            try:
                suggestion_snapshot = suggestions.refresh_snapshot(payment, submitted)
            except suggestions.SuggestionError:
                suggestion_snapshot = suggestions.sign_snapshot(suggestions.build_snapshot(payment))
    return render(
        request,
        "core/payment_apply.html",
        {
            "payment": payment,
            "form": form,
            "preview": preview,
            "available_cents": available,
            "credit_cents": spendable_credit,
            "other_available_cents": max(available - spendable_credit, 0),
            # M10-009: the proposal the owner is reviewing, and the signed token
            # that re-checks it if they then save.
            "suggestion": suggestion,
            "suggestion_snapshot": suggestion_snapshot or "",
            # C2a: the receipt's own reviewed pools, with the same headroom the
            # service enforces, so the screen states the real limits.
            "reviewed_pools": [
                {
                    "label": PaymentApplyForm.REVIEWED_POOLS[source][0],
                    "available_cents": headroom or 0,
                }
                for source, headroom in form.pool_headroom.items()
            ],
            # A reviewed receipt always states its own components, even when a
            # pool is already fully spent, so the columns match the form fields.
            "reviewed_components": form.reviewed is not None,
            "mileage_split": form.reviewed if (form.reviewed or {}).get("mileage_cents") else None,
            "credits": [
                {"credit": c, "remaining_cents": correction_credit_remaining(c)}
                for c in form.credits
            ],
        },
    )


@login_required
@require_POST
def payment_reverse(request, pk):
    payment = get_object_or_404(ClientPayment, pk=pk)
    reason = (request.POST.get("reason") or "").strip()
    try:
        reverse_payment(payment, reason, actor=request.user.username)
        messages.success(request, "Payment reversed. Original records are preserved.")
    except PAYMENT_REVERSAL_REFUSAL as exc:
        messages.error(request, refusal_message(exc))
    return redirect("payment_detail", pk=payment.pk)


@login_required
@require_POST
def application_reverse(request, pk):
    from .models import PaymentApplication

    application = get_object_or_404(PaymentApplication, pk=pk)
    reason = (request.POST.get("reason") or "").strip()
    try:
        reverse_application(application, reason, actor=request.user.username)
        messages.success(request, "Application reversed. The original is preserved.")
    except PAYMENT_REVERSAL_REFUSAL as exc:
        messages.error(request, refusal_message(exc))
    return redirect("payment_detail", pk=application.payment_id)
