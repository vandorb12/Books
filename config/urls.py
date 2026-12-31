from core import billing_views
"""Root URL configuration.

M1: owner auth + configuration records. No admin site, no public signup
(technical plan; M1 ticket D-9).
"""

from django.contrib.auth.views import LogoutView
from django.urls import path

from core import views, reminder_views, help_views
from core import onboarding_views
from core import work_calendar
from core import payment_views
from core import funds_views
from core import funded_correction_views
from core import journal_views
from core import report_views
from core import report_ops_views
from core import export_adapter_views
from core import export_views
from core import cutover_views
from core import receipt_review_views
from core import historical_batch_views
from core import expense_reimbursement_views, expense_review_views
from core import expense_refund_views, expense_correction_views
from core import statement_views
from core import statement_register_views
from core import statement_match_views
from core import statement_classification_views
from core import statement_historical_expense_views
from core import statement_reconciliation_views
from core import historical_expense_correction_views

urlpatterns = [
    path("help/", help_views.help_center, name="help_center"),
    path("legacy/", billing_views.legacy_list, name="legacy_list"),
    path("legacy/new/", billing_views.legacy_edit, name="legacy_create"),
    path("legacy/<int:pk>/", billing_views.legacy_detail, name="legacy_detail"),
    path("legacy/<int:pk>/edit/", billing_views.legacy_edit, name="legacy_edit"),
    path("legacy/<int:pk>/pdf/", billing_views.legacy_pdf, name="legacy_pdf"),
    path("invoices/numbering/", billing_views.numbering_setup, name="invoice_numbering_setup"),
    path("", views.home, name="home"),
    # M13-001 slice A: the guided book setup wizard (entry, exploration and
    # durable resume). Progress marks only; pairing and sign-in unchanged.
    path("setup/books/", onboarding_views.book_setup, name="book_setup"),
    path("reminders/change/", reminder_views.change_reminder, name="change_reminder"),
    path("reminders/", reminder_views.preferences, name="reminder_preferences"),
    path("business/", views.business_settings, name="business_settings"),
    path("accounts/login/", views.throttled_login, name="login"),
    path("accounts/logout/", LogoutView.as_view(), name="logout"),
    # Clients
    path("clients/", views.client_list, name="client_list"),
    path("clients/new/", views.client_create, name="client_create"),
    path("clients/<int:pk>/", views.client_detail, name="client_detail"),
    path("clients/<int:pk>/toggle/", views.client_toggle, name="client_toggle"),
    # Reusable service menu
    path("services/", views.service_list, name="service_list"),
    path("services/new/", views.service_create, name="service_create"),
    path("services/<int:pk>/", views.service_update, name="service_update"),
    path("services/<int:pk>/toggle/", views.service_toggle, name="service_toggle"),
    # Engagements and rates
    path("engagements/", views.engagement_list, name="engagement_list"),
    path("engagements/new/", views.engagement_create, name="engagement_create"),
    path("engagements/<int:pk>/", views.engagement_detail, name="engagement_detail"),
    path("engagements/<int:pk>/toggle/", views.engagement_toggle, name="engagement_toggle"),
    path("rates/<int:pk>/correct/", views.rate_correct, name="rate_correct"),
    # Expense categories
    path("categories/", views.category_list, name="category_list"),
    path("categories/new/", views.category_create, name="category_create"),
    path("categories/<int:pk>/", views.category_update, name="category_update"),
    path("categories/<int:pk>/toggle/", views.category_toggle, name="category_toggle"),
    # Payment sources
    path("payment-sources/", views.payment_source_list, name="payment_source_list"),
    path("payment-sources/new/", views.payment_source_create, name="payment_source_create"),
    path("payment-sources/<int:pk>/", views.payment_source_update, name="payment_source_update"),
    path("payment-sources/<int:pk>/toggle/", views.payment_source_toggle, name="payment_source_toggle"),
    # Financial accounts
    path("accounts/financial/", views.account_list, name="account_list"),
    path("accounts/financial/new/", views.account_create, name="account_create"),
    path("accounts/financial/<int:pk>/", views.account_update, name="account_update"),
    path("accounts/financial/<int:pk>/toggle/", views.account_toggle, name="account_toggle"),
    # M2-001: Work weeks
    path("work/", views.workweek_pending_list, name="workweek_pending_list"),
    path("work/unbilled/", views.workweek_unbilled_list, name="workweek_unbilled_list"),
    # M10-005: read-only Work calendar (month/week/day). The existing queue
    # and review URLs above and below stay valid; browsing here writes nothing.
    path("work/calendar/", work_calendar.work_calendar, name="work_calendar"),
    path("work/<int:pk>/", views.workweek_detail, name="workweek_detail"),
    path("work/<int:pk>/confirm/", views.workweek_confirm, name="workweek_confirm"),
    path("work/<int:pk>/skip/", views.workweek_skip, name="workweek_skip"),
    path("work/<int:pk>/reopen/", views.workweek_reopen, name="workweek_reopen"),
    path("work/<int:pk>/adjust/", views.workweek_add_adjustment, name="workweek_add_adjustment"),
    path("work/<int:pk>/correct/", views.workweek_correct, name="workweek_correct"),
    # M10-006: manual day entry for the selected week alone. The ordinary weekly
    # confirm/adjust/skip/reopen/correct URLs above stay exactly as they were.
    path("work/<int:pk>/daily/", views.workweek_daily_entry, name="workweek_daily_entry"),
    # M10-007: the save target for the calendar's quick week editor. The editor
    # itself is rendered by the GET-only Week view (core.work_calendar).
    path("work/<int:pk>/edit-week/", views.workweek_quick_edit,
         name="workweek_quick_edit"),
    path("engagements/<int:pk>/first-week/", views.engagement_set_first_week, name="engagement_set_first_week"),
    # W8a: Holiday calendar settings
    path("settings/holidays/", views.holiday_calendar_settings, name="holiday_calendar_settings"),
    # M2-002: Invoice drafts
    path("invoices/", views.invoice_draft_list, name="invoice_draft_list"),
    path("invoices/new/", views.invoice_draft_create, name="invoice_draft_create"),
    path("invoices/<int:pk>/", views.invoice_draft_detail, name="invoice_draft_detail"),
    path("invoices/<int:pk>/with-receipts/", views.invoice_receipts_download, name="invoice_receipts_download"),
    path("invoices/<int:pk>/add-week/", views.invoice_draft_add_week, name="invoice_draft_add_week"),
    path("invoices/<int:pk>/select-weeks/", views.invoice_draft_select_weeks, name="invoice_draft_select_weeks"),
    path("invoices/<int:pk>/select-expenses/", views.invoice_draft_select_expenses, name="invoice_draft_select_expenses"),
    path("invoices/<int:pk>/remove-item/", views.invoice_draft_remove_item, name="invoice_draft_remove_item"),
    path("invoices/<int:pk>/add-purchase/", views.invoice_draft_add_purchase, name="invoice_draft_add_purchase"),
    path("invoices/<int:pk>/abandon/", views.invoice_draft_abandon, name="invoice_draft_abandon"),
    path("invoices/<int:pk>/review-rates/", views.invoice_draft_review_stale_rates, name="invoice_draft_review_rates"),
    path("invoices/<int:pk>/set-terms/", views.invoice_draft_set_terms, name="invoice_draft_set_terms"),
    # M2-003: Purchase reimbursements and receipts
    path("purchases/", views.purchase_list, name="purchase_list"),
    path("purchases/new/", views.purchase_create, name="purchase_create"),
    path("purchases/<int:pk>/", views.purchase_detail, name="purchase_detail"),
    path("purchases/<int:pk>/receipt/", views.purchase_upload_receipt, name="purchase_upload_receipt"),
    path("receipts/<int:pk>/download/", views.receipt_download, name="receipt_download"),
    # M5-001: Expense capture and evidence (capture only; no review/posting)
    path("expenses/", views.expense_capture_list, name="expense_capture_list"),
    path("expenses/new/", views.expense_capture_create, name="expense_capture_create"),
    path("expenses/<int:pk>/", views.expense_capture_detail, name="expense_capture_detail"),
    path("expenses/<int:pk>/receipt/", views.expense_capture_upload_receipt, name="expense_capture_upload_receipt"),
    path("expense-receipts/<int:pk>/download/", views.expense_receipt_download, name="expense_receipt_download"),
    # M6-001: statement import staging (list, detail, authenticated original
    # download, read-only preview -> explicit confirm). The only write path is
    # the confirm POST, which delegates entirely to core.statement_imports.
    path("statements/", statement_views.statement_import_list, name="statement_import_list"),
    path("statements/stage/", statement_views.statement_import_stage, name="statement_import_stage"),
    path("statements/<int:pk>/", statement_views.statement_import_detail, name="statement_import_detail"),
    path("statements/<int:pk>/download/", statement_views.statement_import_download, name="statement_import_download"),
    # M6-002: the owner's register review. The review GET and the review submit are
    # read-only previews of the accepted plan; only the confirm submit reaches
    # core.statement_register_confirmation, and only after the signed context issued
    # for the exact preview the owner reviewed is checked. The account register page
    # reports what the register already holds plus how many staged rows are still
    # unregistered. Nothing here posts, classifies, reconciles, or decides a duplicate
    # automatically.
    path("statements/<int:pk>/register/", statement_register_views.statement_register_review, name="statement_register_review"),
    path("accounts/financial/<int:account_pk>/register/", statement_register_views.account_register, name="account_register"),
    # M6-003: the owner's movement match page. GET and the preview submits read only;
    # only the confirm submit writes, and only through core.statement_match /
    # core.statement_transfers, from the facts the page's own signed token carries.
    # The URL names only the movement; candidate, pairing and settlement facts come
    # from the signed preview, never from the address.
    path("statements/movements/<int:movement_pk>/match/", statement_match_views.match_movement, name="statement_match"),
    # M6-004: the owner's guided forward expense classification. GET and the preview
    # submit read only; only the confirm submit writes, and only through
    # core.statement_classification, from the facts the page's own signed token carries
    # (movement, actor, request UUID, preview digest, the reviewed split and category,
    # and the reviewed-candidates acknowledgement when competing candidates were shown).
    # The URL names only the movement: the split, category and dates come from the
    # signed preview, never from the address.
    path("statements/movements/<int:movement_pk>/classify/", statement_classification_views.classify_movement, name="statement_classify"),
    # M6-004: the same guided review for a purchase that happened BEFORE the account's
    # verified opening checkpoint. GET and the preview submit read only; only the confirm
    # submit writes, and only through core.statement_historical_expense, from the facts
    # the page's own signed token carries (movement, actor and reviewer, request UUID,
    # preview signature, the reviewed split, category, typed purchase date and texts, and
    # the reviewed-candidates acknowledgement when competing candidates were shown). The
    # URL names only the movement: the event key, journal lines, opening bridge and anchor
    # facts are derived by the accepted service and never accepted from the browser.
    path("statements/movements/<int:movement_pk>/historical-expense/",
         statement_historical_expense_views.review_historical_movement,
         name="statement_classify_historical"),
    # M6-005 slice A: the owner's statement reconciliation page for one account.
    # The GET lists stored evidence and reviewed periods with stable links and
    # shows the first/later/historical input form; the upload POST preserves one
    # PDF through core.statement_reconciliation_evidence; the preview POST is
    # read-only and delegates entirely to core.statement_reconciliation. The
    # original download reads protected storage through the accepted reader,
    # scoped to this account by the stable evidence id. Confirmation is a later
    # slice: the confirm submit is refused here before anything is read.
    path("accounts/financial/<int:account_pk>/reconcile/",
         statement_reconciliation_views.reconcile_account,
         name="account_reconcile"),
    path("accounts/financial/<int:account_pk>/reconcile/statement/<uuid:evidence_id>/",
         statement_reconciliation_views.statement_evidence_original,
         name="statement_reconciliation_evidence"),
    # M6-005 owner review-history slice: every accepted revision of one account's
    # reconciliation checkpoint. GET-only and read-only: it lists each immutable
    # StatementReconciliationReview exactly as it was saved, beside the protected
    # statement file that review read. It re-previews nothing, recalculates nothing
    # against current state and writes nothing; a checkpoint of another account or a
    # missing one is a 404, an anonymous visit redirects to login, and a POST is
    # refused before it can reach any write.
    path("accounts/financial/<int:account_pk>/reconcile/<int:reconciliation_id>/history/",
         statement_reconciliation_views.reconciliation_history,
         name="account_reconcile_history"),
    # M6-005 owner coverage page: the authenticated, GET-only statement date
    # coverage view for one account. It reads only through
    # core.statement_coverage.account_statement_coverage, and only for the
    # account named in the address. The owner must type an inclusive start and
    # end date; a missing, malformed or reversed pair returns the form with
    # errors and no range is ever invented. A POST is refused before anything
    # is read, a missing or foreign account is a 404, and nothing here writes,
    # confirms, rechecks, unlocks or re-hashes any stored source file.
    path("accounts/financial/<int:account_pk>/coverage/",
         statement_reconciliation_views.account_coverage,
         name="account_coverage"),
    # M5-002: guided expense review (facts -> exact read-only preview -> explicit
    # confirm) on one auth-gated GET/POST route. The only write path is the confirm
    # submit, which delegates entirely to the accepted service in core.expense_review;
    # the page itself never accepts an event key, revision, journal line or capture amount.
    path("expenses/<int:pk>/review/", expense_review_views.expense_review, name="expense_review"),
    # M5-003: guided reimbursement wiring; all linking decisions delegate to core.expense_reimbursements.
    path("expenses/<int:pk>/reimbursement/", expense_reimbursement_views.expense_reimbursement, name="expense_reimbursement"),
    # M5-004: guided vendor refund and expense correction. Both are the same accepted
    # preview/confirm boundary (GET reads only; the preview submit is read-only and
    # issues the request id; only the confirm submit reaches the service), and both
    # delegate entirely to core.expense_refunds / core.expense_corrections on the frozen
    # M4 posting and correction boundary. No route accepts an event key, revision,
    # journal line or ledger account from the browser.
    path("expenses/<int:pk>/refund/", expense_refund_views.expense_refund, name="expense_refund"),
    path("expenses/<int:pk>/correct/", expense_correction_views.expense_correction, name="expense_correction"),
    # M2-004: Personal Vehicle Mileage (independent part)
    path("engagements/<int:pk>/mileage/", views.mileage_rates, name="mileage_rates"),
    path("mileage/", views.mileage_trip_list, name="mileage_trip_list"),
    path("mileage/new/", views.mileage_trip_create, name="mileage_trip_create"),
    path("mileage/<int:pk>/", views.mileage_trip_detail, name="mileage_trip_detail"),
    # F4: Mileage trip selection on draft
    path("invoices/<int:pk>/add-trips/", views.invoice_draft_add_trips, name="invoice_draft_add_trips"),
    path("invoices/<int:pk>/mileage-support/", views.invoice_draft_mileage_support, name="invoice_draft_mileage_support"),
    # M2-005: Finalization, PDF, Submission
    path("invoices/<int:pk>/finalize/", views.invoice_finalize_review, name="invoice_finalize_review"),
    path("invoices/<int:pk>/finalize/confirm/", views.invoice_finalize_confirm, name="invoice_finalize_confirm"),
    path("invoices/<int:pk>/detail/", views.invoice_detail, name="invoice_detail"),
    # M3-001: Receivables visibility (read-only derived view)
    path("receivables/", views.receivables, name="receivables"),
    # M3-002: Record real payments and apply them
    path("payments/", payment_views.payment_list, name="payment_list"),
    path("payments/new/", payment_views.payment_record, name="payment_record"),
    path("payments/<int:pk>/", payment_views.payment_detail, name="payment_detail"),
    path("payments/<int:pk>/confirm/", payment_views.payment_confirm, name="payment_confirm"),
    path("payments/<int:pk>/apply/", payment_views.payment_apply, name="payment_apply"),
    path("payments/<int:pk>/reverse/", payment_views.payment_reverse, name="payment_reverse"),
    # M4-003 C1b: guided receipt ledger review (queue -> form -> signed preview
    # -> confirm -> journal). The only write path is the confirm POST, which
    # delegates entirely to the accepted C1a service in core.receipt_review.
    path("payments/review/", receipt_review_views.receipt_review_queue, name="receipt_review_queue"),
    path("payments/<int:pk>/review/", receipt_review_views.receipt_review, name="receipt_review"),
    path("payments/<int:pk>/review/confirm/", receipt_review_views.receipt_review_confirm, name="receipt_review_confirm"),
    path("payment-applications/<int:pk>/reverse/", payment_views.application_reverse, name="payment_application_reverse"),
    path("funds/", funds_views.funds_list, name="funds_list"),
    path("funds/<int:pk>/classify/", funds_views.funds_classify, name="funds_classify"),
    path("funds/<int:pk>/refund/", funds_views.refund_create, name="refund_create"),
    path("refunds/<int:pk>/", funds_views.refund_detail, name="refund_detail"),
    path("refunds/<int:pk>/confirm/", funds_views.refund_confirm, name="refund_confirm"),
    path("refunds/<int:pk>/cancel/", funds_views.refund_cancel, name="refund_cancel"),
    path("refunds/<int:pk>/reverse/", funds_views.refund_reverse, name="refund_reverse"),
    # M3-004: correct an invoice that already has payments
    path("corrections/funded/", funded_correction_views.funded_correction_list, name="funded_correction_list"),
    path("invoices/<int:pk>/correct-funded/", funded_correction_views.funded_correction_review, name="funded_correction_review"),
    path("invoices/<int:pk>/correct-funded/retract/", funded_correction_views.funded_correction_retract, name="funded_correction_retract"),
    path("invoices/<int:pk>/correct-funded/propose/", funded_correction_views.funded_correction_propose, name="funded_correction_propose"),
    path("corrections/funded/<int:pk>/", funded_correction_views.funded_correction_detail, name="funded_correction_detail"),
    path("corrections/funded/<int:pk>/confirm/", funded_correction_views.funded_correction_confirm, name="funded_correction_confirm"),
    path("corrections/funded/<int:pk>/cancel/", funded_correction_views.funded_correction_cancel, name="funded_correction_cancel"),
    # M4-003 C2b: reviewed composition of the funds a funded correction frees
    path("corrections/funded/<int:pk>/review-credit/", funded_correction_views.funded_correction_review_credit, name="funded_correction_review_credit"),
    # M4-005 UI: authenticated readable journal (GET-only, no posting path)
    path("journal/", journal_views.journal_list, name="journal"),
    path("journal/<int:pk>/", journal_views.journal_entry, name="journal_entry"),
    # M7-002 UI: authenticated ledger reports (GET-only derived reads). Every
    # page reuses the shared M7-001 request scope and coverage reader and reads
    # only through core.report_ledger; no page posts, corrects, confirms, ages
    # or archives anything (ticket boundary: no operational aging, archive or
    # posting changes).
    path("reports/", report_views.report_index, name="reports"),
    path("reports/trial-balance/", report_views.report_trial_balance,
         name="report_trial_balance"),
    path("reports/accounts/<str:code>/", report_views.report_account_detail,
         name="report_account_detail"),
    path("reports/profit-and-loss/", report_views.report_profit_and_loss,
         name="report_profit_and_loss"),
    path("reports/financial-position/", report_views.report_financial_position,
         name="report_financial_position"),
    path("reports/cash-movement/", report_views.report_cash_movement,
         name="report_cash_movement"),
    # M7-003 UI: operational report pages (GET-only derived reads over the
    # accepted read models in core.report_operations) plus the owner month
    # review. The month page's confirm POST is the slice's only write path
    # and it records a MonthReview decision through core.month_review —
    # never a posting, lock or reconciliation change.
    path("reports/clients/", report_ops_views.report_clients,
         name="report_clients"),
    path("reports/expenses/", report_ops_views.report_expenses,
         name="report_expenses"),
    path("reports/receivables-aging/", report_ops_views.report_receivables_aging,
         name="report_receivables_aging"),
    path("reports/reimbursements/", report_ops_views.report_reimbursements,
         name="report_reimbursements"),
    path("reports/close-exceptions/", report_ops_views.report_close_exceptions,
         name="report_close_exceptions"),
    path("reports/preparer-packet/", report_ops_views.report_preparer_packet,
         name="report_preparer_packet"),
    path("reports/months/", report_ops_views.month_review_index,
         name="month_review_index"),
    path("reports/months/<str:month>/", report_ops_views.month_review_page,
         name="month_review_page"),
    # M7-004 UI: the portable business archive. GET builds the preview of the
    # exact selection; the preview POST re-previews after a deselect; only the
    # download POST produces bytes, and it refuses when the approved selection
    # or a source file no longer matches. No page writes anything.
    path("export/archive/", export_views.export_archive, name="export_archive"),
    path("export/archive/preview/", export_views.export_archive_preview,
         name="export_archive_preview"),
    path("export/archive/download/", export_views.export_archive_download,
         name="export_archive_download"),
    # M7-005 UI: target adapters (GnuCash, QuickBooks Online) generated from the
    # canonical archive. The GET page previews the adapter contract and signs its own
    # approval token; the build POST is the only step that produces bytes, and it
    # rebuilds the approved archive first and refuses when the approved selection no
    # longer matches. No adapter route accepts an unapproved selection, a personal
    # package, or a refused migration strategy.
    path("export/adapters/", export_adapter_views.export_adapters,
         name="export_adapters"),
    path("export/adapters/build/", export_adapter_views.export_adapters_build,
         name="export_adapters_build"),
    # M4-005 UI: guided reviewed opening checkpoint (preview, then explicit confirm).
    # The only guided posting path in this slice, and it reaches only the reviewed
    # cutover commands in core.ledger_cutover. No manual journal editor (OPEN M4-UI-001).
    path("cutover/opening/", cutover_views.opening_checkpoint, name="opening_checkpoint"),
    path("cutover/opening/confirm/", cutover_views.opening_checkpoint_confirm, name="opening_checkpoint_confirm"),
    # M4-005 C3: guided source-backed historical backfill (queue -> selection ->
    # signed preview -> atomic confirm). The only write path is the confirm POST,
    # which delegates entirely to core.historical_batch; the pages never accept an
    # event key, revision, journal line, anchor date or anchor balance.
    path("backfill/", historical_batch_views.historical_backfill_queue, name="historical_backfill_queue"),
    path("backfill/<int:account_pk>/", historical_batch_views.historical_backfill, name="historical_backfill"),
    path("backfill/<int:account_pk>/confirm/", historical_batch_views.historical_backfill_confirm, name="historical_backfill_confirm"),
    # M4-005 C3 reviewed correction of a backfilled source (independent review F3):
    # the history page shows what each confirmed batch source reviewed and what
    # currently stands; the correction page states only the corrected source facts
    # and produces the signed preview; only the confirm POST writes, entirely
    # through core.historical_batch. No page accepts an event key, revision,
    # journal line, anchor date or anchor balance.
    path("backfill/<int:account_pk>/history/", historical_batch_views.historical_backfill_history, name="historical_backfill_history"),
    path("backfill/<int:account_pk>/correct/<int:payment_id>/", historical_batch_views.historical_backfill_correction, name="historical_backfill_correction"),
    path("backfill/<int:account_pk>/correct/<int:payment_id>/confirm/", historical_batch_views.historical_backfill_correction_confirm, name="historical_backfill_correction_confirm"),
    # M6-004 guided correction of a reviewed historical expense. Keyed on the
    # durable HistoricalExpenseBatchItem, never on a payment: the receipt
    # correction above is payment-keyed and is never offered over an expense row.
    # GET and the preview POST read only; only the confirm POST writes, entirely
    # through core.historical_expense_corrections. No page accepts an event key,
    # revision, journal line, funding account, economic date or anchor balance.
    path("backfill/<int:account_pk>/expense/<int:item_pk>/correct/",
         historical_expense_correction_views.historical_expense_correction,
         name="historical_expense_correction"),
    path("backfill/<int:account_pk>/expense/<int:item_pk>/correct/confirm/",
         historical_expense_correction_views.historical_expense_correction_confirm,
         name="historical_expense_correction_confirm"),
    path("invoices/<int:pk>/download/", views.invoice_pdf_download, name="invoice_pdf_download"),
    path("invoices/<int:pk>/submit/", views.invoice_mark_submitted, name="invoice_mark_submitted"),
    path("invoices/<int:pk>/correct/", billing_views.revision_edit, name="invoice_revision_edit"),
    path("invoice-revisions/<int:pk>/", billing_views.revision_review, name="invoice_revision_review"),
    path("invoices/<int:pk>/resume/", billing_views.resume_replacement, name="invoice_resume_replacement"),
    path("invoices/<int:pk>/void/", billing_views.invoice_void, name="invoice_void"),
    # M2-006 C3: Guided billed-week correction (second-round finding 4)
    path("invoices/<int:pk>/correct-work/", views.invoice_work_correction, name="invoice_work_correction"),
    # M2-006 C2: Submitted replacement after external retraction (finding 2)
    path("invoices/<int:pk>/replace/", views.invoice_create_replacement, name="invoice_create_replacement"),
    # Owner remediation 2026-10-11: audited repair of an already-invalid retraction
    path("invoices/<int:pk>/retract-repair/", views.invoice_retract_repair, name="invoice_retract_repair"),
]
