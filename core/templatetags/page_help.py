"""Task guidance for authenticated HTML responses, including failed submissions."""
from django import template

register = template.Library()
PAGES = {}


def topic(anchor, title, routes, advice):
    for route in routes.split():
        if route in PAGES:
            raise ValueError(f"Duplicate help topic for {route}")
        PAGES[route] = {"anchor": anchor, "title": title, "advice": advice}


topic("overview", "Your next task", "home change_reminder",
      "Resume work already in a draft before starting another. Check free hours and unpaid balances separately. Snoozing leaves the item visible and changes only when it gets attention.")
topic("overview", "Reminder timing", "reminder_preferences",
      "Check the next scheduled time in Pacific time. A Monday hours prompt covers the week just ended. Changes affect prompts and leave recorded work alone.")
topic("start", "Business details", "business_settings",
      "Compare contact information with what clients should see. After saving, review a draft and the next hours reminder.")
topic("setup", "Guided book setup", "book_setup",
      "Progress saves when you choose Continue. Back revisits a saved step, Save and exit keeps your place, and Overview shows the resume checklist until setup finishes. A stale or repeated submission is refused and writes nothing twice. The first backup offer is operator-only: this page cannot take one or mark one done. Nothing here changes bookkeeping records, network settings or the pairing.")
topic("start", "Clients", "client_list client_create client_detail client_toggle",
      "Look for an existing or inactive client first. Check billing details before saving. Connect the client to a service under Engagements. Deactivation keeps earlier invoices.")
topic("start", "Service menu", "service_list service_create service_update service_toggle",
      "Use a description the client will recognize. Reuse the same service across engagements. Set the agreed price on the engagement.")
topic("start", "Engagements", "engagement_list engagement_create engagement_detail engagement_toggle",
      "Connect one client with the service you provide. Check weekly hours and add the rate effective on the first service date. A new price needs a new effective date.")
topic("start", "Correct a rate", "rate_correct",
      "Use this for an error in an earlier rate. Explain the change and check affected drafts afterward. For a new price going forward add a dated rate instead.")
topic("start", "Categories", "category_list category_create category_update category_toggle",
      "Choose a description of what the money was for. Check for a reusable category before adding one. A category alone cannot decide tax treatment.")
topic("start", "Payment sources", "payment_source_list payment_source_create payment_source_update payment_source_toggle",
      "Record how you paid and verify which account supplied the money. During expense review decide separately how much was business use.")
topic("start", "Financial accounts", "account_list account_create account_update account_toggle",
      "Check the account type and purpose before saving. Compare its opening balance to a statement. Keep both sides of a transfer linked to the right accounts.")
topic("start", "Invoice numbering", "invoice_numbering_setup",
      "Compare the next number with the last invoice you actually issued. Resolve overlaps with older invoices before creating a PDF.")
topic("cutover", "Legacy invoices", "legacy_list legacy_create legacy_edit legacy_detail",
      "Compare the original PDF, number, dates, client and covered weeks. Saving for review gives you a chance to check them. Reviewed coverage prevents billing those weeks again.")
topic("cutover", "Opening balances", "opening_checkpoint opening_checkpoint_confirm",
      "Use the balance at the boundary date. Compare its direction with the statement before confirming. Check the journal afterward. Earlier activity still needs evidence.")
topic("cutover", "Fill a history gap", "historical_backfill_queue historical_backfill historical_backfill_confirm historical_backfill_history",
      "Choose one account and interval supported by records. Compare the preview with the statement, then check coverage after posting. Leave unsupported dates open.")
topic("cutover", "Correct earlier records", "historical_backfill_correction historical_backfill_correction_confirm historical_expense_correction historical_expense_correction_confirm",
      "Identify the original record and the supporting evidence. Confirm only the intended difference. Recheck affected balances and earlier month reviews afterward.")
topic("hours", "Work calendar", "work_calendar",
      "Choose a month, week or day. Filter by client or engagement. Hours worked uses actual dates. Billing cycle groups each confirmed week with the month containing Wednesday. Weekly hours without a known day stay separate. Payment labels refer to the whole invoice.")
topic("hours", "Weekly review", "workweek_pending_list",
      "Open a week and compare the starting hours with actual work. Confirm the total to make positive hours available for billing. Check the engagement’s first Monday if weeks are missing.")
topic("hours", "Daily hours for one week", "workweek_daily_entry",
      "Compare each service day with the hours Books already holds and enter what you actually worked. A blank weekday stops the save; 0 records a real day off. Weekend hours are optional. Give a reason for every changed day, then confirm. This entry describes the selected week only: the engagement’s usual hours, this week’s starting baseline and every other week stay as they are.")
topic("hours", "Edit a week from the calendar", "workweek_quick_edit",
      "Correct the days of one saved week that is still waiting for confirmation, then save without confirming it. Books records only the dated differences, each with the reason you gave, and leaves every other client and week on the page read-only. A week you confirmed before, a skipped week, a week held by an invoice or a week known only as a weekly total keeps its own controls.")
topic("hours", "Unbilled work", "workweek_unbilled_list",
      "Choose the client and check each week before starting a draft. Look in existing drafts for reserved time. Open a free week to correct its hours.")
topic("hours", "First service week", "engagement_set_first_week",
      "Choose the Monday of the first week you want to track. An earlier start can create a long review queue. Check Work after saving.")
topic("hours", "Holiday calendar", "holiday_calendar_settings",
      "Use the bundled dates offline. If you opt into a refresh, compare the proposed dates before accepting. Enter any time off on the relevant week yourself.")
topic("drafts", "Start or resume", "invoice_draft_list invoice_draft_create",
      "Check existing drafts for the same client and dates first. Start a draft to select available work. You will review the PDF separately.")
topic("drafts", "Build a draft", "invoice_draft_detail invoice_draft_add_week invoice_draft_select_weeks invoice_draft_select_expenses invoice_draft_remove_item invoice_draft_add_purchase invoice_draft_abandon invoice_draft_review_rates invoice_draft_set_terms invoice_draft_add_trips",
      "Selected work is held for this draft. Removing an item takes effect immediately. Check the saved items and totals before moving to the PDF review.")
topic("drafts", "Client purchases", "purchase_list purchase_create purchase_detail purchase_upload_receipt",
      "Record a reimbursable item once. Check the client and amount, attach the matching proof and verify it opens. Use the existing expense if it was already captured there.")
topic("drafts", "Mileage support", "mileage_trip_list mileage_trip_create mileage_trip_detail invoice_draft_mileage_support mileage_rates",
      "Check service date, purpose and distance against the trip record. Set mileage rates in Engagements. Only trips selected for billing add a charge. Review rates on the support report.")
topic("issue", "Final review", "invoice_finalize_review invoice_finalize_confirm",
      "Check client, dates, rates, receipts and total against your agreement. Creating the PDF records the invoice. Submit it through your usual channel and record that step separately.")
topic("issue", "Invoice history", "invoice_detail invoice_mark_submitted invoice_resume_replacement",
      "Compare the latest PDF, submission history and money applied before choosing a correction. A payment can change the amount due without changing the original document.")
topic("issue", "Invoice revision", "invoice_revision_edit invoice_revision_review invoice_work_correction",
      "Compare the original with the proposed hours, rates and total. Read the effect on linked work before confirming. Check the resulting document and history.")
topic("issue", "Void an invoice", "invoice_void",
      "Confirm the cancellation and check for money already received. Explain why the invoice should be void. Inspect linked work afterward before rebilling.")
topic("issue", "Replacement and retraction", "invoice_create_replacement invoice_retract_repair",
      "Verify the real retraction and its date first. Keep supporting evidence. Review any replacement against the original and resume an existing correction before creating another.")
topic("payments", "Outstanding invoices", "receivables",
      "Check submission and due dates first. Compare applications with the current balance. Use the dated aging report for a prior month.")
topic("payments", "Incoming payments", "payment_list payment_record",
      "Look up the payer and reference before recording money. Supply both receipt date and receiving account when the deposit is confirmed. Pending evidence leaves the invoice balance unchanged.")
topic("payments", "Payment history", "payment_detail payment_confirm payment_reverse payment_application_reverse",
      "Check the original deposit and each application. A wrong allocation calls for reversing that application. Reverse the entire payment only if the receipt itself was wrong.")
topic("payments", "Apply money", "payment_apply",
      "Enter customer instructions first. Suggest earliest due first fills the remainder. Edit any amount or enter zero to skip a row. Check funding sources and the unapplied balance before choosing Check and save.")
topic("payments", "Review incoming money", "receipt_review_queue receipt_review receipt_review_confirm",
      "Compare the receipt with the deposit and allocate each component to the cent. Check the preview before posting and verify the journal afterward.")
topic("payments", "Funds and credits", "funds_list funds_classify refund_create",
      "Identify why money remains before classifying it. Keep uncertain funds for review. Proposing a refund starts a separate decision.")
topic("payments", "Return client funds", "refund_detail refund_confirm refund_cancel refund_reverse",
      "Check the payee and amount. Confirm only an actual return of money. Cancel an unused proposal or correct a mistaken record through its reversal history.")
topic("payments", "Correct a funded invoice", "funded_correction_list funded_correction_review funded_correction_detail funded_correction_retract funded_correction_propose funded_correction_confirm funded_correction_cancel funded_correction_review_credit",
      "Trace the original receipt and applications. Compare the proposed split to the exact amount affected and verify the remaining credit after confirmation.")
topic("expenses", "Capture spending", "expense_capture_list expense_capture_create expense_capture_detail expense_capture_upload_receipt",
      "Check for an existing charge first. Record the full amount and how you paid. Attach matching evidence and verify the file. Capture leaves the accounting decision for review.")
topic("expenses", "Review a charge", "expense_review",
      "Split business and personal use to the exact total. Check the funding source separately. Preview the posting and resolve missing information before confirming.")
topic("expenses", "Bill a client", "expense_reimbursement",
      "Check the client agreement and the eligible share of this expense. After adding it to billing, select it once on the client’s draft.")
topic("expenses", "Vendor refund", "expense_refund",
      "Compare the amount returned with the original expense and prior refunds. Preview the effect, then check the remaining amount after recording it.")
topic("expenses", "Correct an expense", "expense_correction",
      "Compare the earlier review with the corrected fields. Explain the discrepancy and check both the original and correcting entries afterward.")
topic("statements", "Statement files", "statement_import_list statement_import_stage statement_import_detail",
      "Check account, dates and amount signs in the preview. Keep the original file and resolve parsing errors before confirming. Review imported rows separately.")
topic("statements", "Account register", "statement_register_review account_register",
      "Check the mapping against the source account. Resolve duplicate candidates before accepting new rows. Registration still leaves unmatched activity to review.")
topic("statements", "Match or pair", "statement_match",
      "For an existing receipt or charge, compare its date, amount and reference. For a transfer check opposite sides in two tracked accounts. Confirm the preview once to avoid duplicate posting.")
topic("statements", "Classify a movement", "statement_classify statement_classify_historical",
      "Rule out duplicates, matches and transfers first. Explain the purpose and compare the full amount to the preview. Leave it for review if evidence is missing.")
topic("statements", "Reconcile an account", "account_reconcile account_reconcile_history account_coverage",
      "Compare the statement period and ending balance with the register. Investigate differences and missing dates before confirmation. Check coverage and history again after a correction.")
topic("reports", "Journal", "journal journal_entry",
      "Trace the source event and compare both sides of the entry. To fix an error follow the source record’s correction path. Earlier postings remain visible.")
topic("reports", "Choose a report", "reports",
      "Open a question card or a date shortcut: a shortcut changes the dates to the window it names, a card keeps the dates you chose. A date range answers activity, one date answers a balance. Read the coverage notices before sharing figures. Each names the account, what is open and the next step; opening its link changes nothing.")
topic("reports", "Account balances", "report_trial_balance report_account_detail report_financial_position",
      "Check the date and included accounts. Follow a balance to its journal lines. Balanced totals alone cannot establish complete coverage: a Partial notice names the open dates and accounts, and opening it posts nothing.")
topic("reports", "Business activity", "report_profit_and_loss report_cash_movement report_clients report_expenses report_reimbursements",
      "Compare the same dates and account coverage across reports. Follow the detail to the source. Moving money between accounts differs from earning or spending it. Money received and money still owed are reported apart.")
topic("reports", "Dated receivables", "report_receivables_aging",
      "Read the balance at the end of the selected period. A later payment changes today's invoice without changing that earlier balance.")
topic("reports", "Closing checks", "report_close_exceptions report_preparer_packet",
      "Check coverage, unresolved items and dated balances before relying on this period. A notice link opens the review screen for those dates and returns you to the same dated report. It reconciles, posts, applies or clears nothing.")
topic("reports", "Month review", "month_review_index month_review_page",
      "Compare coverage and follow-ups for the selected month. Recording a review preserves your decision without locking the period or posting money.")
topic("reports", "Portable archive", "export_archive export_archive_preview export_archive_download",
      "With no dates the export covers all posted history through today. For a comparison, type the report's dates and clear unused fields. Check dates, privacy scope and evidence omissions. Preview again after a change. Verify the downloaded manifest against the book. Keep a separate recovery backup.")
topic("reports", "Target exports", "export_adapters export_adapters_build",
      "Check the approved selection and target-specific limits. Compare the package in a disposable destination before importing real records. Retain the canonical archive.")
topic("glossary", "Find an answer", "help_center",
      "Search by task or term, then choose the user or administrator result. Clear the search to see every section. Search stays on this device.")


@register.simple_tag
def page_help(route):
    if route == "network_admin":
        return dict(anchor="networks", title="Review private networks",
                    advice="Approve only a network you recognize. Check the interface and subnet with the server operator.")
    return PAGES.get(route)
