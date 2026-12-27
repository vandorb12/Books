(() => {
  const panel = document.querySelector('#week-panel');
  if (!panel.showModal) return;
  const opener = document.querySelector('#week-help');
  panel.querySelector('.panel-bar').append(document.querySelector('#week-lesson .guide-path'));
  panel.append(document.querySelector('#week-lesson'));
  document.querySelector('#week-guide').hidden = true;
  opener.hidden = false;
  let x, y;
  opener.addEventListener('click', () => {
    x = window.scrollX;
    y = window.scrollY;
    const preview = panel.querySelector('#guide-preview');
    if (preview) {
      preview.hidden = false;
      const result = document.querySelector('#hours-result').textContent;
      const valid = !document.querySelector('#confirm-hours').disabled;
      preview.textContent = (valid ? 'After confirmation: ' + result + ' hours. ' : '')
        + document.querySelector('#hours-guidance').textContent;
    }
    panel.showModal();
    panel.scrollTop = 0;
  });
  panel.querySelector('button').addEventListener('click', () => panel.close());
  panel.addEventListener('close', () => {
    opener.focus({preventScroll:true});
    window.scrollTo(x, y);
  });

  const weekHints = {
    'id_service_date': 'Choose the day the change happened, even if you enter it later.',
    'id_category': 'Pick a suggestion or type your own reason, such as Extra support.',
    'id_hours': 'For half an hour less, enter -0.50.',
    'id_note': 'Give yourself a reminder for later. It will appear under Saved adjustments.',
    'confirm-hours': 'Finishes review. To change the total later you must reopen the week.',
    'save-hours-only': 'Saves one change. You can enter another before confirming.',
    'correction-reason': 'Explain the mistake for the permanent week history.',
    'skip-reason': 'Skipping discards unsaved changes in the hours form.'
  };
  const fields = {
    start: 'First day to include. Use the same range when comparing reports.',
    end: 'The last day is included.',
    as_of: 'Choose a single cutoff date instead of a range.',
    notice_date: 'When you heard about the payment. Confirm its arrival separately.',
    evidence_note: 'Record what supports this payment so you can check it later.',
    capture_date: 'Use the transaction date shown on the supporting evidence.',
    vendor: 'Enter the supplier as shown on the receipt.',
    category: 'Describe the purpose. How you paid is a separate choice.',
    funding_account: 'Choose the account that actually paid for this item.',
    period_start: 'First day covered by this statement.',
    period_end: 'Last day included on this statement.',
    opening_balance: 'Use the opening figure from the statement, including its sign.',
    closing_balance: 'Use the closing figure from the statement, including its sign.',
    personal_amount: 'Check that both parts add up to the full charge.',
    business_amount: 'Enter only the share supported by the business purpose.',
    payment_term_override: 'Check the resulting due date against the client agreement.',
    retraction_date: 'Use the date the original invoice was actually withdrawn.',
    received_on: 'Use the day the money actually arrived.',
    destination_account: 'Choose the account that received the deposit.',
    reference: 'Use the reference on the supporting record to find it later.',
    submission_reference: 'Use the identifier returned by the submission service.',
    effective_from: 'First date this price applies to work.',
    hourly_rate: 'Use the agreed price for one hour of service.',
    weekend_rate: 'Saturday and Sunday only. Leave blank to use the regular price.',
    followup_weekday: 'Check the same week again only if it is still open.',
    followup_time: 'Pacific time. Invoice reminders keep their own schedule.',
    first_expected_week_start: 'Choose the Monday of the first week to review.',
    reason: 'Explain what happened so you can reconstruct this decision later.',
    receipt_file: 'Check the supplier, date and total before attaching the file.',
    payment_source: 'Choose how you paid. Decide business use separately.',
    business_purpose: 'Describe how this relates to your work.',
    review_business_purpose: 'Describe how this relates to your work.',
    work_week: 'Selecting this week and saving reserves it for this draft.',
    trip: 'Include this trip in the supporting mileage report.',
    purchase: 'Check that the client agreed to reimburse this item.',
    confirm: 'Read the acknowledgment before agreeing to the action.',
    amount: 'Check the full amount and decimal places against the source.',
    service_date: 'Use the day the work occurred.',
    new_hours: 'Check the proposed total against the time record.'
  };
  const actions = [
    [/^preview|re-preview/i, 'Review the proposed result before making a final decision.'],
    [/^remove this/i, 'Removes the item from this draft immediately.'],
    [/^mark as submitted/i, 'Records an external submission. Books does not send the invoice.'],
    [/^create invoice PDF/i, 'Issues the invoice and preserves its PDF. Check the totals first.'],
    [/^save payment/i, 'Check the date and receiving account. Without both the evidence stays pending.'],
    [/^confirm as received/i, 'Records the deposit so you can apply it to invoices.'],
    [/^mark month reviewed/i, 'Records your decision. Future changes can require another review.'],
    [/^download this approved/i, 'Rechecks the preview before preparing the private archive.'],
    [/^deactivate/i, 'Keeps earlier records while retiring this choice.'],
    [/^reactivate/i, 'Makes this choice available for new work again.'],
    [/^snooze/i, 'Keeps the item visible and pauses its emphasis until tomorrow.'],
    [/^undo snooze/i, 'Restores attention to this item now.'],
    [/^apply scope|recalculate aging|apply filters|show coverage/i, 'Refreshes this view without changing your records.'],
    [/^reverse/i, 'Check the original record and what depends on it before reversing.'],
    [/^confirm|^record|^save|^capture|^add |^continue|^classify|^propose|^replace|^update|^build |^upload/i,
      document.querySelector('#week-lesson .guide-next')?.textContent.trim()]
  ];
  const controls = document.querySelectorAll('main form :is(input:not([type=hidden]), select, textarea, button)');
  let dismiss;
  const isWeek = Boolean(document.querySelector('.week-page'));
  controls.forEach((field, index) => {
    let message = isWeek && weekHints[field.id];
    if (!message && field.tagName === 'BUTTON') {
      message = actions.find(([pattern]) => pattern.test(field.textContent.trim()))?.[1];
    } else if (!message) {
      message = fields[field.name] || (field.name.startsWith('week_') && 'Split the hours across rates so they add up to the confirmed total.');
    }
    if (!message) return;
    const id = isWeek && weekHints[field.id] ? field.id : 'books-control-' + index;
    const tip = document.createElement('span');
    tip.id = id + '-tip';
    tip.className = 'week-tip';
    tip.role = 'tooltip';
    tip.textContent = message;
    document.body.append(tip);
    field.setAttribute('aria-describedby', [field.getAttribute('aria-describedby'), tip.id].filter(Boolean).join(' '));
    function position() {
      if (!tip.classList.contains('visible')) return;
      const box = field.getBoundingClientRect();
      tip.style.left = Math.max(8, Math.min(box.left, window.innerWidth - tip.offsetWidth - 12)) + 'px';
      tip.style.top = (box.top > tip.offsetHeight + 16
        ? box.top - tip.offsetHeight - 12 : box.bottom) + 'px';
      tip.style.visibility = box.bottom < 0 || box.top > innerHeight ? 'hidden' : '';
    }
    const show = () => {
      if (field.disabled) return;
      if (dismiss) dismiss();
      dismiss = hide;
      window.addEventListener('scroll', position, {passive:true});
      window.addEventListener('resize', position);
      tip.classList.add('visible');
      position();
    };
    const hide = () => {
      tip.classList.remove('visible');
      window.removeEventListener('scroll', position);
      window.removeEventListener('resize', position);
    };
    field.addEventListener('focus', show);
    field.addEventListener('blur', hide);
    field.addEventListener('mouseenter', show);
    field.addEventListener('mouseleave', () => { if (!field.matches(':focus')) hide(); });
    field.addEventListener('keydown', e => { if (e.key === 'Escape') hide(); });
  });
})();
