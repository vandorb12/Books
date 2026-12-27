"""M6-001: authenticated statement-import pages (list, detail, download, stage).

Controlling documents: ``M6_001_TICKET.md`` (profile and stage a CSV),
``M0_TECHNICAL_PLAN.md`` (protected originals, authenticated attachment
downloads), ``M0_RETENTION.md`` (preserved evidence).

This module adds no parsing or staging logic of its own. It is the plain
front end for the accepted service in ``core.statement_imports``:

* GET reads only. It never writes an import, a profile, or a file.
* The preview submit (``action=preview``) calls the read-only
  ``preview_import`` and shows its exact counts, signed effect, and
  line-numbered errors over a bounded page of rows. It writes nothing.
* Only the confirm submit (``action=confirm``) reaches ``confirm_import``,
  with the same file re-selected, the same mapping, and the preview's
  signed token. The service refuses a stale or altered token, replays an
  exact duplicate, and records parse-failed evidence with its errors.
* Originals are served only through the authenticated attachment download,
  opened through the service's safe-path checks.

No journal, register, expense, or receipt is created anywhere here: that
is M6-002+. Money is shown as exact integer cents.
"""

from django import forms
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse

from . import statement_csv, statement_imports
from .models import (
    ACCOUNT_TYPE_CREDIT_CARD,
    CURRENCY_USD,
    FinancialAccount,
    StatementImport,
    StatementImportProfile,
)

PREVIEW_ACTION = "preview"
CONFIRM_ACTION = "confirm"

#: Bounded pages: a preview or detail never dumps an entire statement.
PREVIEW_ROWS_SHOWN = 50
DETAIL_ROWS_SHOWN = 200
LIST_ROWS_SHOWN = 100

DELIMITER_LABELS = {",": "comma", ";": "semicolon", "\t": "tab"}
#: Stable select tokens (what the browser reliably sends) translated back to
#: the parser's delimiter characters. A literal tab in a ``<option value>``
#: is not a dependable round trip, so the select carries these words and the
#: view maps them to the exact delimiter the parser and the signed token bind.
DELIMITER_FROM_TOKEN = {label: delim for delim, label in DELIMITER_LABELS.items()}
DATE_FORMAT_LABELS = {
    "%Y-%m-%d": "YYYY-MM-DD",
    "%m/%d/%Y": "MM/DD/YYYY",
    "%d/%m/%Y": "DD/MM/YYYY",
}
SIGNED_POLARITY_LABELS = {
    "positive_is_increase": "A positive amount means the balance increased",
    "positive_is_decrease": "A positive amount means the balance decreased",
}
SPLIT_POLARITY_LABELS = {
    "debit_is_increase": "A debit-column value means the balance increased",
    "debit_is_decrease": "A debit-column value means the balance decreased",
}


def _dollars(cents):
    """Exact two-decimal dollars for one signed integer-cent amount."""
    cents = int(cents)
    sign = "-" if cents < 0 else ""
    cents = abs(cents)
    return f"{sign}{cents // 100}.{cents % 100:02d}"


def _balance_noun(account):
    return ("amount owed" if account.account_type == ACCOUNT_TYPE_CREDIT_CARD
            else "funds held")


def _sign_note(preview, account):
    """How the interpreted signs read for this account's own balance."""
    noun = _balance_noun(account)
    if preview.mode == "signed":
        direction = ("increased" if preview.polarity == "positive_is_increase"
                     else "decreased")
        return (f"A positive amount in the file means the account's {noun} "
                f"{direction}; a negative amount means the opposite. The "
                "file's sign is never guessed.")
    direction = ("increased" if preview.polarity == "debit_is_increase"
                 else "decreased")
    return (f"A value in the debit column means the account's {noun} "
            f"{direction}; the credit column always means the opposite.")


def _mapping_display(mapping):
    """The mapping as plain owner-readable rows, delimiter named out."""
    order = ["date", "description", "date_format", "delimiter", "polarity",
             "amount", "debit", "credit", "external_id", "currency"]
    rows = []
    for key in order:
        if key in mapping:
            value = mapping[key]
            if key == "delimiter":
                value = DELIMITER_LABELS.get(value, repr(value))
            elif key == "date_format":
                value = DATE_FORMAT_LABELS.get(value, value)
            elif key == "polarity":
                value = dict(SIGNED_POLARITY_LABELS,
                             **SPLIT_POLARITY_LABELS).get(value, value)
            rows.append((key, value))
    return rows


def _preview_context(preview, account, token, mapping):
    """Everything the preview card shows, taken from the service's own
    facts, plus the bounded row page and the signed token."""
    shown = [
        {
            "ordinal": row.ordinal,
            "lines": (f"lines {row.line_start}" if row.line_start == row.line_end
                      else f"lines {row.line_start}-{row.line_end}"),
            "raw": ", ".join(row.raw_fields),
            "amount": (None if row.amount_delta_cents is None
                       else _dollars(row.amount_delta_cents)),
            "errors": list(row.errors),
        }
        for row in preview.rows[:PREVIEW_ROWS_SHOWN]
    ]
    return {
        "preview": preview,
        "preview_rows": shown,
        "preview_rows_truncated": len(preview.rows) > PREVIEW_ROWS_SHOWN,
        "preview_total_rows": len(preview.rows),
        "preview_sign_note": _sign_note(preview, account),
        "preview_delta": _dollars(preview.total_delta_cents),
        "preview_increase": _dollars(preview.total_increase_cents),
        "preview_decrease": _dollars(preview.total_decrease_cents),
        "preview_token": token,
        "preview_mapping_rows": _mapping_display(mapping),
        "balance_noun": _balance_noun(account),
    }


class StatementStageForm(forms.Form):
    """One statement upload plus the explicit mapping the owner declares.

    A saved mapping version for the chosen account can be selected instead
    of typing fields; the service re-derives and re-checks everything, so
    the browser never supplies a mapping hash or a storage key. Money is
    never typed here at all: the file carries the amounts."""

    account = forms.ModelChoiceField(
        label="Which tracked account?",
        queryset=FinancialAccount.objects.none(),
        required=True,
        empty_label="Choose an active account",
        help_text="Active, USD, checking/savings (funds held) or card "
                  "(amount owed). The service refuses any other account.",
    )
    profile = forms.ModelChoiceField(
        label="Saved mapping (optional)",
        queryset=StatementImportProfile.objects.select_related("account"),
        required=False,
        empty_label="New mapping - type the fields below",
        help_text="A versioned saved mapping for the chosen account. A "
                  "changed mapping becomes a new saved version.",
    )
    file = forms.FileField(
        label="Statement CSV file",
        help_text="UTF-8 (a BOM is accepted), at most "
                  f"{statement_imports.MAX_UPLOAD_BYTES} bytes. On the "
                  "confirm step, choose the same file again.",
    )
    date_column = forms.CharField(max_length=120, required=False,
                                  label="Date column name")
    description_column = forms.CharField(max_length=120, required=False,
                                         label="Description column name")
    date_format = forms.ChoiceField(
        required=False, label="Date format",
        choices=[("", "Choose")] + [(f, DATE_FORMAT_LABELS[f])
                                    for f in statement_csv.ALLOWED_DATE_FORMATS])
    delimiter = forms.ChoiceField(
        required=False, label="Delimiter",
        choices=[("", "Choose")] + [(DELIMITER_LABELS[d], DELIMITER_LABELS[d])
                                    for d in statement_csv.ALLOWED_DELIMITERS])
    amount_mode = forms.ChoiceField(
        required=False, label="Amount mode",
        choices=[("", "Choose"),
                 ("signed", "One signed amount column"),
                 ("split", "Separate debit and credit columns")])
    amount_column = forms.CharField(max_length=120, required=False,
                                    label="Amount column name (signed mode)")
    debit_column = forms.CharField(max_length=120, required=False,
                                   label="Debit column name (split mode)")
    credit_column = forms.CharField(max_length=120, required=False,
                                    label="Credit column name (split mode)")
    polarity = forms.ChoiceField(
        required=False, label="What do the signs mean?",
        choices=[("", "Choose")]
        + list(SIGNED_POLARITY_LABELS.items())
        + list(SPLIT_POLARITY_LABELS.items()))
    external_id_column = forms.CharField(max_length=120, required=False,
                                         label="Transaction ID column (optional)")
    currency_column = forms.CharField(max_length=120, required=False,
                                      label="Currency column (optional)")

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["account"].queryset = FinancialAccount.objects.filter(
            is_active=True, currency=CURRENCY_USD,
            account_type__in=statement_imports.SUPPORTED_BALANCE_TYPES,
        ).order_by("name")

    def clean_file(self):
        upload = self.cleaned_data["file"]
        if upload.size > statement_imports.MAX_UPLOAD_BYTES:
            raise forms.ValidationError(
                f"file too large: {upload.size} bytes (limit "
                f"{statement_imports.MAX_UPLOAD_BYTES})")
        return upload

    def clean(self):
        cleaned = super().clean()
        account = cleaned.get("account")
        profile = cleaned.get("profile")
        if account is None:
            return cleaned
        if profile is not None and profile.account_id != account.pk:
            self.add_error(
                "profile",
                "That saved mapping belongs to a different account. Choose "
                "one for the selected account, or declare a new mapping.")
            return cleaned
        if profile is None:
            try:
                cleaned["mapping"] = self._typed_mapping(cleaned)
            except statement_csv.StatementMappingError as exc:
                self.add_error(None, str(exc))
        else:
            cleaned["mapping"] = dict(profile.mapping)
        return cleaned

    def _typed_mapping(self, cleaned):
        missing = [
            label for key, label in (
                ("date_column", "date column"),
                ("description_column", "description column"),
                ("date_format", "date format"),
                ("delimiter", "delimiter"),
                ("amount_mode", "amount mode"),
                ("polarity", "polarity"),
            )
            if not (cleaned.get(key) or "").strip()
        ]
        if missing:
            raise statement_csv.StatementMappingError(
                "a new mapping needs: " + ", ".join(missing))
        delimiter = DELIMITER_FROM_TOKEN.get(cleaned["delimiter"])
        if delimiter is None:
            raise statement_csv.StatementMappingError(
                "delimiter must be one of: " + ", ".join(
                    DELIMITER_LABELS[d] for d in statement_csv.ALLOWED_DELIMITERS))
        mapping = {
            "date": cleaned["date_column"],
            "description": cleaned["description_column"],
            "date_format": cleaned["date_format"],
            "delimiter": delimiter,
            "polarity": cleaned["polarity"],
        }
        mode = cleaned["amount_mode"]
        if mode == "signed":
            if not cleaned["amount_column"].strip():
                raise statement_csv.StatementMappingError(
                    "signed mode needs the amount column name")
            mapping["amount"] = cleaned["amount_column"]
        elif mode == "split":
            if not (cleaned["debit_column"].strip()
                    and cleaned["credit_column"].strip()):
                raise statement_csv.StatementMappingError(
                    "split mode needs both the debit and the credit "
                    "column names")
            mapping["debit"] = cleaned["debit_column"]
            mapping["credit"] = cleaned["credit_column"]
        else:
            raise statement_csv.StatementMappingError(
                "amount mode must be 'signed' or 'split'")
        allowed_polarities = (
            statement_csv.SIGNED_POLARITIES if mode == "signed"
            else statement_csv.SPLIT_POLARITIES)
        if mapping["polarity"] not in allowed_polarities:
            raise statement_csv.StatementMappingError(
                f"'{mapping['polarity']}' is not a {mode}-mode polarity; "
                "choose one of: " + ", ".join(allowed_polarities))
        for key, source in (("external_id", "external_id_column"),
                            ("currency", "currency_column")):
            value = (cleaned.get(source) or "").strip()
            if value:
                mapping[key] = value
        return mapping

    def content_bytes(self):
        return self.cleaned_data["file"].read()

    def display_name(self):
        return self.cleaned_data["file"].name


def _accounts_with_imports():
    return StatementImport.objects.select_related(
        "profile", "profile__account").order_by("-created_at")


@login_required
def statement_import_list(request):
    """Recent staged statement imports. GET reads only."""
    imports = list(_accounts_with_imports()[:LIST_ROWS_SHOWN])
    total = StatementImport.objects.count()
    return render(request, "core/statement_import_list.html", {
        "imports": imports,
        "total": total,
        "truncated": total > LIST_ROWS_SHOWN,
    })


@login_required
def statement_import_detail(request, pk):
    """One import's preserved facts and its bounded row page. GET reads
    only; nothing here registers, judges, or posts."""
    imported = get_object_or_404(
        StatementImport.objects.select_related("profile", "profile__account"),
        pk=pk)
    total_rows = imported.rows.count()
    rows = list(imported.rows.order_by("ordinal")[:DETAIL_ROWS_SHOWN])
    valid = [r for r in rows if not r.errors]
    delta = sum(r.amount_cents for r in valid if r.amount_cents is not None)
    row_display = [
        {
            "ordinal": r.ordinal,
            "line_start": r.line_start,
            "line_end": r.line_end,
            "raw": ", ".join(str(field) for field in r.raw_fields),
            "date": r.statement_date,
            "amount": None if r.amount_cents is None else _dollars(r.amount_cents),
            "errors": r.errors,
        }
        for r in rows
    ]
    return render(request, "core/statement_import_detail.html", {
        "import": imported,
        "account": imported.profile.account,
        "balance_noun": _balance_noun(imported.profile.account),
        "mapping_rows": _mapping_display(imported.profile.mapping),
        "rows": row_display,
        "total_rows": total_rows,
        "truncated": total_rows > DETAIL_ROWS_SHOWN,
        "shown_valid": len(valid),
        "shown_error": len(rows) - len(valid),
        "shown_delta": _dollars(delta),
    })


@login_required
def statement_import_download(request, pk):
    """The exact preserved original, authenticated attachment only."""
    imported = get_object_or_404(StatementImport, pk=pk)
    try:
        handle = statement_imports.open_original(imported)
    except statement_imports.StatementStorageError as exc:
        messages.error(request, str(exc))
        return redirect("statement_import_detail", pk=imported.pk)
    return FileResponse(handle, as_attachment=True,
                       filename=imported.original_filename,
                       content_type="text/csv")


@login_required
def statement_import_stage(request):
    """Stage one statement CSV: read-only preview, then explicit confirm.

    GET never writes. The preview POST never writes. Only the confirm POST
    reaches the staging service, and it must carry the same file (re-
    selected), the same mapping, and the preview's signed token. A busy
    database (StatementImportConflict) wrote nothing, so the response keeps
    the owner's original signed token and the Confirm button — reselecting
    the same file and confirming again replays the exact same preview."""
    if request.method != "POST":
        return render(request, "core/statement_import_stage.html", {
            "form": StatementStageForm(),
        })

    action = request.POST.get("action")
    form = StatementStageForm(request.POST, request.FILES)
    if not form.is_valid():
        if action == CONFIRM_ACTION:
            messages.error(
                request, "Confirmation needs the same file chosen again: "
                "pick the file you previewed, keep the mapping unchanged, "
                "and confirm again.")
        return render(request, "core/statement_import_stage.html", {"form": form})

    account = form.cleaned_data["account"]
    mapping = form.cleaned_data["mapping"]
    actor = request.user.get_username()

    if action == PREVIEW_ACTION:
        try:
            preview, token = statement_imports.preview_import(
                account.pk, mapping, form.content_bytes(),
                form.display_name(), actor)
        except (statement_csv.StatementMappingError,
                statement_imports.StatementImportError) as exc:
            form.add_error(None, str(exc))
            return render(request, "core/statement_import_stage.html",
                          {"form": form})
        context = {"form": form, "account": account}
        context.update(_preview_context(preview, account, token, mapping))
        return render(request, "core/statement_import_stage.html", context)

    if action != CONFIRM_ACTION:
        messages.error(request, "Choose Preview or Confirm.")
        return render(request, "core/statement_import_stage.html", {"form": form})

    token = request.POST.get("token") or ""
    content = form.content_bytes()
    try:
        imported = statement_imports.confirm_import(
            account.pk, mapping, content, form.display_name(), actor, token)
    except statement_imports.StatementTokenError as exc:
        messages.error(request, f"{exc} Then confirm the fresh preview.")
        return render(request, "core/statement_import_stage.html", {"form": form})
    except statement_imports.StatementImportConflict as exc:
        # A busy database (or a request-id collision) is a safe retry: the
        # confirmation wrote nothing. Keep the owner's original signed token
        # and the Confirm button so they can reselect the same file and
        # confirm the exact same preview again. All signed validation still
        # runs on the retry; the fresh preview token is deliberately ignored
        # so the retry replays the original request id.
        messages.error(
            request,
            f"{exc} Reselect the same file you previewed, keep the account "
            "and mapping unchanged, and press Confirm again: your "
            "confirmation token is preserved and nothing was staged.")
        try:
            retry_preview, _fresh_token = statement_imports.preview_import(
                account.pk, mapping, content, form.display_name(), actor)
        except (statement_csv.StatementMappingError,
                statement_imports.StatementImportError):
            return render(request, "core/statement_import_stage.html",
                          {"form": form})
        context = {"form": form, "account": account}
        context.update(_preview_context(retry_preview, account, token, mapping))
        return render(request, "core/statement_import_stage.html", context)
    except (statement_csv.StatementMappingError,
            statement_imports.StatementImportError) as exc:
        form.add_error(None, str(exc))
        return render(request, "core/statement_import_stage.html", {"form": form})

    messages.success(
        request,
        f"Staged '{imported.original_filename}' ({imported.byte_length} "
        f"bytes) for '{account.name}'. Nothing was registered, reconciled, "
        "or posted. Review the rows before adding them to the register.")
    return redirect("statement_import_detail", pk=imported.pk)
