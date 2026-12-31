# Books Â· screen and action inventory

Topic IDs refer to the user guide. Browser means the sidebar was exercised at both 1320px and 360px in Chrome. Render means a synthetic Django client exercise verified one Help control and panel on the rendered page. These routes have no separate browser interaction claim. Individual state walkthroughs remain open unless listed. A command can re-render a page on error. Downloads need guidance on their parent screen. The M13 guided first-book flow uses the user-manual topic `setup` and the administrator-manual topic `first`.

Route | Path | Kind | Topic | Status
---|---|---|---|---
help_center | `/help/` | screen | glossary | browser
legacy_list | `/legacy/` | screen | cutover | browser
legacy_create | `/legacy/new/` | screen | cutover | browser
legacy_detail | `/legacy/<int:pk>/` | screen | cutover | render
legacy_edit | `/legacy/<int:pk>/edit/` | screen | cutover | browser
legacy_pdf | `/legacy/<int:pk>/pdf/` | file | cutover | via parent
invoice_numbering_setup | `/invoices/numbering/` | screen | start | browser
home | `/` | screen | overview | browser
book_setup | `/setup/books/` | screen | setup | render
change_reminder | `/reminders/change/` | command | overview | via parent
reminder_preferences | `/reminders/` | screen | overview | browser
business_settings | `/business/` | screen | start | browser
login | `/accounts/login/` | screen | start | public
logout | `/accounts/logout/` | command | start | via parent
client_list | `/clients/` | screen | start | browser
client_create | `/clients/new/` | screen | start | browser
client_detail | `/clients/<int:pk>/` | screen | start | render
client_toggle | `/clients/<int:pk>/toggle/` | command | start | via parent
service_list | `/services/` | screen | start | browser
service_create | `/services/new/` | screen | start | browser
service_update | `/services/<int:pk>/` | screen | start | browser
service_toggle | `/services/<int:pk>/toggle/` | command | start | via parent
engagement_list | `/engagements/` | screen | start | browser
engagement_create | `/engagements/new/` | screen | start | browser
engagement_detail | `/engagements/<int:pk>/` | screen | start | render
engagement_toggle | `/engagements/<int:pk>/toggle/` | command | start | via parent
rate_correct | `/rates/<int:pk>/correct/` | screen | start | render
category_list | `/categories/` | screen | start | browser
category_create | `/categories/new/` | screen | start | browser
category_update | `/categories/<int:pk>/` | screen | start | browser
category_toggle | `/categories/<int:pk>/toggle/` | command | start | via parent
payment_source_list | `/payment-sources/` | screen | start | browser
payment_source_create | `/payment-sources/new/` | screen | start | browser
payment_source_update | `/payment-sources/<int:pk>/` | screen | start | browser
payment_source_toggle | `/payment-sources/<int:pk>/toggle/` | command | start | via parent
account_list | `/accounts/financial/` | screen | start | browser
account_create | `/accounts/financial/new/` | screen | start | browser
account_update | `/accounts/financial/<int:pk>/` | screen | start | browser
account_toggle | `/accounts/financial/<int:pk>/toggle/` | command | start | via parent
work_calendar | `/work/calendar/` | screen | hours | browser
workweek_pending_list | `/work/` | screen | hours | browser
workweek_unbilled_list | `/work/unbilled/` | screen | hours | browser
workweek_detail | `/work/<int:pk>/` | screen | hours | pilot
workweek_daily_entry | `/work/<int:pk>/daily/` | screen | hours | browser
workweek_quick_edit | `/work/<int:pk>/edit-week/` | command | hours | browser
workweek_confirm | `/work/<int:pk>/confirm/` | command | hours | via parent
workweek_skip | `/work/<int:pk>/skip/` | command | hours | via parent
workweek_reopen | `/work/<int:pk>/reopen/` | command | hours | via parent
workweek_add_adjustment | `/work/<int:pk>/adjust/` | command | hours | via parent
workweek_correct | `/work/<int:pk>/correct/` | command | hours | via parent
engagement_set_first_week | `/engagements/<int:pk>/first-week/` | screen | hours | browser
holiday_calendar_settings | `/settings/holidays/` | screen | hours | browser
invoice_draft_list | `/invoices/` | screen | drafts | browser
invoice_draft_create | `/invoices/new/` | screen | drafts | browser
invoice_draft_detail | `/invoices/<int:pk>/` | screen | drafts | browser
invoice_receipts_download | `/invoices/<int:pk>/with-receipts/` | file | drafts | via parent
invoice_draft_add_week | `/invoices/<int:pk>/add-week/` | command | drafts | via parent
invoice_draft_select_weeks | `/invoices/<int:pk>/select-weeks/` | command | drafts | via parent
invoice_draft_select_expenses | `/invoices/<int:pk>/select-expenses/` | command | drafts | via parent
invoice_draft_remove_item | `/invoices/<int:pk>/remove-item/` | command | drafts | via parent
invoice_draft_add_purchase | `/invoices/<int:pk>/add-purchase/` | command | drafts | via parent
invoice_draft_abandon | `/invoices/<int:pk>/abandon/` | command | drafts | via parent
invoice_draft_review_rates | `/invoices/<int:pk>/review-rates/` | command | drafts | via parent
invoice_draft_set_terms | `/invoices/<int:pk>/set-terms/` | command | drafts | via parent
purchase_list | `/purchases/` | screen | drafts | browser
purchase_create | `/purchases/new/` | screen | drafts | browser
purchase_detail | `/purchases/<int:pk>/` | screen | drafts | render
purchase_upload_receipt | `/purchases/<int:pk>/receipt/` | command | drafts | via parent
receipt_download | `/receipts/<int:pk>/download/` | file | drafts | via parent
expense_capture_list | `/expenses/` | screen | expenses | browser
expense_capture_create | `/expenses/new/` | screen | expenses | browser
expense_capture_detail | `/expenses/<int:pk>/` | screen | expenses | render
expense_capture_upload_receipt | `/expenses/<int:pk>/receipt/` | command | expenses | via parent
expense_receipt_download | `/expense-receipts/<int:pk>/download/` | file | expenses | via parent
statement_import_list | `/statements/` | screen | statements | browser
statement_import_stage | `/statements/stage/` | screen | statements | browser
statement_import_detail | `/statements/<int:pk>/` | screen | statements | render
statement_import_download | `/statements/<int:pk>/download/` | file | statements | via parent
statement_register_review | `/statements/<int:pk>/register/` | screen | statements | render
account_register | `/accounts/financial/<int:account_pk>/register/` | screen | statements | render
statement_match | `/statements/movements/<int:movement_pk>/match/` | screen | statements | render
statement_classify | `/statements/movements/<int:movement_pk>/classify/` | screen | statements | render
statement_classify_historical | `/statements/movements/<int:movement_pk>/historical-expense/` | screen | statements | render
account_reconcile | `/accounts/financial/<int:account_pk>/reconcile/` | screen | statements | render
statement_reconciliation_evidence | `/accounts/financial/<int:account_pk>/reconcile/statement/<uuid:evidence_id>/` | file | statements | via parent
account_reconcile_history | `/accounts/financial/<int:account_pk>/reconcile/<int:reconciliation_id>/history/` | screen | statements | render
account_coverage | `/accounts/financial/<int:account_pk>/coverage/` | screen | statements | render
expense_review | `/expenses/<int:pk>/review/` | screen | expenses | render
expense_reimbursement | `/expenses/<int:pk>/reimbursement/` | screen | expenses | render
expense_refund | `/expenses/<int:pk>/refund/` | screen | expenses | render
expense_correction | `/expenses/<int:pk>/correct/` | screen | expenses | render
mileage_rates | `/engagements/<int:pk>/mileage/` | screen | drafts | browser
mileage_trip_list | `/mileage/` | screen | drafts | browser
mileage_trip_create | `/mileage/new/` | screen | drafts | browser
mileage_trip_detail | `/mileage/<int:pk>/` | screen | drafts | browser
invoice_draft_add_trips | `/invoices/<int:pk>/add-trips/` | command | drafts | via parent
invoice_draft_mileage_support | `/invoices/<int:pk>/mileage-support/` | screen | drafts | render
invoice_finalize_review | `/invoices/<int:pk>/finalize/` | screen | issue | render
invoice_finalize_confirm | `/invoices/<int:pk>/finalize/confirm/` | command | issue | via parent
invoice_detail | `/invoices/<int:pk>/detail/` | screen | issue | browser
receivables | `/receivables/` | screen | payments | browser
payment_list | `/payments/` | screen | payments | browser
payment_record | `/payments/new/` | screen | payments | browser
payment_detail | `/payments/<int:pk>/` | screen | payments | browser
payment_confirm | `/payments/<int:pk>/confirm/` | command | payments | via parent
payment_apply | `/payments/<int:pk>/apply/` | screen | payments | render
payment_reverse | `/payments/<int:pk>/reverse/` | command | payments | via parent
receipt_review_queue | `/payments/review/` | screen | payments | browser
receipt_review | `/payments/<int:pk>/review/` | screen | payments | render
receipt_review_confirm | `/payments/<int:pk>/review/confirm/` | command | payments | via parent
payment_application_reverse | `/payment-applications/<int:pk>/reverse/` | command | payments | via parent
funds_list | `/funds/` | screen | payments | browser
funds_classify | `/funds/<int:pk>/classify/` | command | payments | via parent
refund_create | `/funds/<int:pk>/refund/` | command | payments | via parent
refund_detail | `/refunds/<int:pk>/` | screen | payments | render
refund_confirm | `/refunds/<int:pk>/confirm/` | command | payments | via parent
refund_cancel | `/refunds/<int:pk>/cancel/` | command | payments | via parent
refund_reverse | `/refunds/<int:pk>/reverse/` | command | payments | via parent
funded_correction_list | `/corrections/funded/` | screen | payments | browser
funded_correction_review | `/invoices/<int:pk>/correct-funded/` | screen | payments | render
funded_correction_retract | `/invoices/<int:pk>/correct-funded/retract/` | command | payments | via parent
funded_correction_propose | `/invoices/<int:pk>/correct-funded/propose/` | command | payments | via parent
funded_correction_detail | `/corrections/funded/<int:pk>/` | screen | payments | render
funded_correction_confirm | `/corrections/funded/<int:pk>/confirm/` | command | payments | via parent
funded_correction_cancel | `/corrections/funded/<int:pk>/cancel/` | command | payments | via parent
funded_correction_review_credit | `/corrections/funded/<int:pk>/review-credit/` | command | payments | via parent
journal | `/journal/` | screen | reports | browser
journal_entry | `/journal/<int:pk>/` | screen | reports | render
reports | `/reports/` | screen | reports | browser
report_trial_balance | `/reports/trial-balance/` | screen | reports | browser
report_account_detail | `/reports/accounts/<str:code>/` | screen | reports | render
report_profit_and_loss | `/reports/profit-and-loss/` | screen | reports | browser
report_financial_position | `/reports/financial-position/` | screen | reports | browser
report_cash_movement | `/reports/cash-movement/` | screen | reports | browser
report_clients | `/reports/clients/` | screen | reports | browser
report_expenses | `/reports/expenses/` | screen | reports | browser
report_receivables_aging | `/reports/receivables-aging/` | screen | reports | browser
report_reimbursements | `/reports/reimbursements/` | screen | reports | browser
report_close_exceptions | `/reports/close-exceptions/` | screen | reports | browser
report_preparer_packet | `/reports/preparer-packet/` | screen | reports | browser
month_review_index | `/reports/months/` | screen | reports | browser
month_review_page | `/reports/months/<str:month>/` | screen | reports | browser
export_archive | `/export/archive/` | screen | reports | browser
export_archive_preview | `/export/archive/preview/` | command | reports | via parent
export_archive_download | `/export/archive/download/` | command | reports | via parent
export_adapters | `/export/adapters/` | screen | reports | browser
export_adapters_build | `/export/adapters/build/` | command | reports | via parent
opening_checkpoint | `/cutover/opening/` | screen | cutover | browser
opening_checkpoint_confirm | `/cutover/opening/confirm/` | command | cutover | via parent
historical_backfill_queue | `/backfill/` | screen | cutover | browser
historical_backfill | `/backfill/<int:account_pk>/` | screen | cutover | render
historical_backfill_confirm | `/backfill/<int:account_pk>/confirm/` | command | cutover | via parent
historical_backfill_history | `/backfill/<int:account_pk>/history/` | screen | cutover | render
historical_backfill_correction | `/backfill/<int:account_pk>/correct/<int:payment_id>/` | screen | cutover | render
historical_backfill_correction_confirm | `/backfill/<int:account_pk>/correct/<int:payment_id>/confirm/` | command | cutover | via parent
historical_expense_correction | `/backfill/<int:account_pk>/expense/<int:item_pk>/correct/` | screen | cutover | render
historical_expense_correction_confirm | `/backfill/<int:account_pk>/expense/<int:item_pk>/correct/confirm/` | command | cutover | via parent
invoice_pdf_download | `/invoices/<int:pk>/download/` | file | issue | via parent
invoice_mark_submitted | `/invoices/<int:pk>/submit/` | command | issue | via parent
invoice_revision_edit | `/invoices/<int:pk>/correct/` | screen | issue | render
invoice_revision_review | `/invoice-revisions/<int:pk>/` | screen | issue | render
invoice_resume_replacement | `/invoices/<int:pk>/resume/` | command | issue | via parent
invoice_void | `/invoices/<int:pk>/void/` | screen | issue | browser
invoice_work_correction | `/invoices/<int:pk>/correct-work/` | screen | issue | render
invoice_create_replacement | `/invoices/<int:pk>/replace/` | screen | issue | render
invoice_retract_repair | `/invoices/<int:pk>/retract-repair/` | screen | issue | render

Template | Kind | Topic
---|---|---
templates/base.html | layout | help
templates/core/_manuals.html | fragment | help
templates/core/_page_help.html | fragment | help
templates/core/_overview.html | fragment | overview
templates/core/_report_notices.html | layout | reports
templates/core/_report_shell.html | layout | reports
templates/core/_scope_state.html | layout | reports
templates/core/_week_command.html | fragment | hours
templates/core/_week_help.html | fragment | hours
templates/core/accounts_list.html | screen | start
templates/core/book_setup.html | screen | setup
templates/core/book_setup_account.html | partial | setup
templates/core/book_setup_customer.html | partial | setup
templates/core/book_setup_finish.html | screen | setup
templates/core/book_setup_week.html | partial | setup
templates/core/categories_list.html | screen | start
templates/core/clients_list.html | screen | start
templates/core/cutover_opening.html | screen | cutover
templates/core/cutover_opening_preview.html | screen | cutover
templates/core/engagement_detail.html | screen | start
templates/core/engagements_list.html | screen | start
templates/core/expense_capture_create.html | screen | expenses
templates/core/expense_capture_detail.html | screen | expenses
templates/core/expense_capture_list.html | screen | expenses
templates/core/expense_correction.html | screen | expenses
templates/core/expense_refund.html | screen | expenses
templates/core/expense_reimbursement.html | screen | expenses
templates/core/expense_review.html | screen | expenses
templates/core/export_adapters.html | screen | reports
templates/core/export_archive.html | screen | reports
templates/core/form_page.html | shared screen | start
templates/core/network_admin.html | native network decisions | networks
templates/core/funded_correction_detail.html | screen | payments
templates/core/funded_correction_list.html | screen | payments
templates/core/funded_correction_review.html | screen | payments
templates/core/funds_list.html | screen | payments
templates/core/help_center.html | screen | help
templates/core/historical_backfill.html | screen | cutover
templates/core/historical_backfill_correction.html | screen | cutover
templates/core/historical_backfill_correction_preview.html | screen | cutover
templates/core/historical_backfill_history.html | screen | cutover
templates/core/historical_backfill_preview.html | screen | cutover
templates/core/historical_backfill_queue.html | screen | cutover
templates/core/historical_expense_correction.html | screen | cutover
templates/core/holiday_calendar.html | screen | hours
templates/core/home.html | screen | overview
templates/core/invoice_create_replacement.html | screen | issue
templates/core/invoice_detail.html | screen | issue
templates/core/invoice_draft_create.html | screen | drafts
templates/core/invoice_draft_detail.html | screen | drafts
templates/core/invoice_draft_list.html | screen | drafts
templates/core/invoice_draft_mileage_support.html | screen | drafts
templates/core/invoice_finalize_review.html | screen | issue
templates/core/invoice_pdf.html | PDF | issue
templates/core/invoice_retract_repair.html | screen | issue
templates/core/invoice_revision_edit.html | screen | issue
templates/core/invoice_revision_review.html | screen | issue
templates/core/invoice_void.html | screen | issue
templates/core/invoice_work_correction.html | screen | issue
templates/core/journal_entry_detail.html | screen | reports
templates/core/journal_list.html | screen | reports
templates/core/legacy_detail.html | screen | cutover
templates/core/legacy_edit.html | screen | cutover
templates/core/legacy_list.html | screen | cutover
templates/core/mileage_trip_create.html | screen | drafts
templates/core/mileage_trip_detail.html | screen | drafts
templates/core/mileage_rates.html | screen | drafts
templates/core/mileage_trip_list.html | screen | drafts
templates/core/month_review.html | screen | reports
templates/core/month_review_index.html | screen | reports
templates/core/numbering_setup.html | screen | start
templates/core/payment_apply.html | screen | payments
templates/core/payment_detail.html | screen | payments
templates/core/payment_list.html | screen | payments
templates/core/payment_record.html | screen | payments
templates/core/payment_sources_list.html | screen | start
templates/core/purchase_create.html | screen | drafts
templates/core/purchase_detail.html | screen | drafts
templates/core/purchase_list.html | screen | drafts
templates/core/rate_correct.html | screen | start
templates/core/receipt_review.html | screen | payments
templates/core/receipt_review_preview.html | screen | payments
templates/core/receipt_review_queue.html | screen | payments
templates/core/receivables.html | screen | payments
templates/core/refund_detail.html | screen | payments
templates/core/report_account_detail.html | screen | reports
templates/core/report_cash_movement.html | screen | reports
templates/core/report_clients.html | screen | reports
templates/core/report_close_exceptions.html | screen | reports
templates/core/report_expenses.html | screen | reports
templates/core/report_financial_position.html | screen | reports
templates/core/report_index.html | screen | reports
templates/core/report_landing_cards.html | layout | reports
templates/core/report_preparer_packet.html | screen | reports
templates/core/report_profit_and_loss.html | screen | reports
templates/core/report_receivables_aging.html | screen | reports
templates/core/report_reimbursements.html | screen | reports
templates/core/report_trial_balance.html | screen | reports
templates/core/services_list.html | screen | start
templates/core/statement_classification.html | screen | statements
templates/core/statement_coverage.html | screen | statements
templates/core/statement_historical_expense.html | screen | statements
templates/core/statement_import_detail.html | screen | statements
templates/core/statement_import_list.html | screen | statements
templates/core/statement_import_stage.html | screen | statements
templates/core/statement_match.html | screen | statements
templates/core/statement_reconciliation.html | screen | statements
templates/core/statement_reconciliation_history.html | screen | statements
templates/core/statement_register_account.html | screen | statements
templates/core/statement_register_review.html | screen | statements
templates/core/week_conflict.html | conflict response | hours
templates/core/workweek_detail.html | screen | hours
templates/core/daily_entry.html | screen | hours
templates/core/work_calendar.html | screen | hours
templates/core/workweek_pending.html | screen | hours
templates/core/workweek_unbilled.html | screen | hours
templates/registration/login.html | screen | start
templates/registration/first_owner.html | native pairing only | start

templates/core/private_name.html | private DNS records | networks
