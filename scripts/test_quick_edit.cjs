// M10-007 browser acceptance: edit an unconfirmed week from the Work calendar.
// Disposable, loopback-only book from test_weekend_billing.cjs. No owner data.
const assert = require('node:assert/strict');
const {withBook} = require('./test_weekend_billing.cjs');

const WEEK = '2026-04-06';          // the pending week the editor may reach
const NEXT = '2026-04-13';          // a second pending week, untouched until phase 5
const HELD = '2026-03-30';          // confirmed and held by the draft: read-only

const cal = (engagement, date, extra = '') =>
  '/work/calendar/?view=week&date=' + date + '&client=1&engagement=' + engagement + extra;

async function checkQuickEdit({page, engagement, week, pending, following}) {
  const editor = cal(engagement, WEEK, '&edit=' + pending);
  const back = '**view=week&date=' + WEEK + '&client=1&engagement=' + engagement;
  const base = new URL(page.url());
  const browser = page.context().browser();
  const origin = base.origin;
  const session = await page.context().cookies();
  const dialogs = [];
  page.on('dialog', async d => { dialogs.push(d.type()); await d.dismiss(); });

  // 1. Desktop and phone: the control appears only for the week it can reach,
  //    opens by keyboard, and Escape alone leaves a clean edit.
  for (const width of [1320, 360]) {
    await page.setViewportSize({width, height: 850});
    await page.goto(cal(engagement, WEEK));
    const main = page.locator('main');
    assert.equal(await main.locator('a.cal-editbtn').count(), 1, 'control at ' + width);
    assert.equal(await main.locator('#week-editor').count(), 0, 'no form before choosing');
    await main.locator('a.cal-editbtn').focus();
    await page.keyboard.press('Enter');
    await page.waitForURL('**&edit=' + pending);
    assert(await page.locator('#week-editor').isVisible(), 'editor at ' + width);
    assert.equal(await page.locator('.cal-editrow').count(), 7, 'seven service days');
    assert.equal((await page.innerText('#cal-entered-total')).trim(), '40.00 h');
    const overflow = await page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
    assert(overflow <= 1, 'editor overflows by ' + overflow + 'px at ' + width);
    if (process.env.BOOKS_SCREENSHOT_DIR) {
      const path = require('node:path').join(process.env.BOOKS_SCREENSHOT_DIR, 'quickedit' + width + '.png');
      await page.screenshot({path, fullPage: true});
    }
    // Help for this page, keyboard only. Closing help must not leave the editor.
    await page.locator('#week-help').focus();
    await page.keyboard.press('Enter');
    await page.locator('#week-panel[open]').waitFor();
    assert.match(await page.innerText('#week-panel'), /calendar/i);
    await page.keyboard.press('Escape');
    assert(await page.locator('#week-editor').isVisible(), 'closing help stays editing');
    // Escape with nothing changed: a clean leave, no prompt, filters intact.
    await page.keyboard.press('Escape');
    await page.waitForURL(back);
    assert.equal(new URL(page.url()).searchParams.get('edit'), null);
  }

  // 2. Unsaved changes: in-app navigation offers Save, Discard or Keep editing.
  await page.goto(editor);
  await page.fill('#id_hours_5', '4');
  await page.fill('#id_category_5', 'Extra work');
  assert.equal((await page.innerText('#cal-entered-total')).trim(), '44.00 h');
  await page.getByRole('link', {name: /Unbilled work/}).click();
  await page.locator('#cal-leave').waitFor({state: 'visible'});
  await page.click('#cal-leave-keep');
  assert(await page.locator('#week-editor').isVisible(), 'Keep editing stays');
  await page.getByRole('link', {name: /Unbilled work/}).click();
  await page.locator('#cal-leave').waitFor({state: 'visible'});
  await page.click('#cal-leave-discard');
  await page.waitForURL('**/work/unbilled/');
  await page.goto(cal(engagement, WEEK));
  assert.match(await page.innerText('main'), /40\.00/, 'discarded nothing was saved');

  // 3. Save through the offer succeeds before leaving; Cancel and Escape leave
  //    an unsaved edit without any browser prompt.
  await page.goto(editor);
  await page.fill('#id_hours_5', '4');
  await page.getByRole('link', {name: /Enter day by day instead/}).click();
  await page.click('#cal-leave-save');
  await page.locator('#week-editor .errorlist').first().waitFor();
  assert.equal(await page.inputValue('#id_hours_5'), '4');
  await page.fill('#id_category_5', 'Extra work');
  await page.getByRole('link', {name: /Open week review/}).click();
  await page.locator('#cal-leave').waitFor({state: 'visible'});
  await page.click('#cal-leave-save');
  await page.waitForURL(url => url.pathname === '/work/' + pending + '/');
  assert.match(await page.innerText('body'), /still needs confirmation/);
  await page.goto(cal(engagement, WEEK));
  assert.match(await page.innerText('main'), /44\.00/);
  assert.deepEqual(await page.locator('main a.cal-editbtn').count(), 1);
  await page.goto(editor);
  await page.fill('#id_hours_6', '2');
  await page.fill('#id_category_6', 'Extra work');
  await page.getByRole('link', {name: /Cancel/}).click();
  await page.waitForURL(back);
  assert.match(await page.innerText('main'), /44\.00/, 'Cancel changed nothing');
  await page.goto(editor);
  await page.fill('#id_hours_6', '2');
  await page.fill('#id_category_6', 'Extra work');
  await page.keyboard.press('Escape');
  await page.waitForURL(back);
  assert.match(await page.innerText('main'), /44\.00/, 'Escape changed nothing');
  assert.deepEqual(dialogs, [], 'no native leave prompt for an explicit Cancel or save');

  // 4. Two tabs on the same week: the stale submission is refused and keeps its
  //    entered values beside the saved hours.
  const second = await browser.newContext({baseURL: origin});
  await second.addCookies(session);
  const other = await second.newPage();
  other.setDefaultTimeout(6000);
  await page.goto(editor);
  await other.goto(editor);
  await page.fill('#id_hours_5', '6');
  await page.fill('#id_category_5', 'Extra work');
  await page.click('#week-editor button[type=submit]');
  await page.waitForURL(back);
  assert.match(await page.innerText('main'), /46\.00/);
  await other.fill('#id_hours_6', '2');
  await other.fill('#id_category_6', 'Extra work');
  await other.fill('#id_note_6', 'Sunday service call');
  await other.click('#week-editor button[type=submit]');
  await other.getByRole('heading', {name: 'This week changed before your submission was saved'}).waitFor();
  assert.match(await other.innerText('main'), /46\.00 hours/);
  assert.match(await other.innerText('main'), /it showed 44\.00 hours/);
  assert.match(await other.innerText('main'), /Your unsaved entry/);
  assert.match(await other.innerText('main'), /Sunday 2026-04-12 · 2 · Extra work · Sunday service call/);
  await second.close();

  // 5. No JavaScript: the same editor saves through the plain form POST.
  const noJs = await browser.newContext({baseURL: origin, javaScript: false});
  await noJs.addCookies(session);
  const plain = await noJs.newPage();
  plain.setDefaultTimeout(6000);
  const plainEditor = cal(engagement, NEXT, '&edit=' + following);
  await plain.goto(plainEditor);
  // The noscript note is in the served page. (Playwright disables script
  // execution only, so the browser still hides the <noscript> block itself.)
  assert.match(await plain.content(), /needs JavaScript/);
  assert.equal(await plain.locator('.cal-editrow').count(), 7);
  await plain.locator('#id_hours_5').click();
  await plain.keyboard.press('Control+a');          // replace the prefilled 0
  await plain.locator('#id_hours_5').pressSequentially('4');
  await plain.locator('#id_category_5').pressSequentially('Extra work');
  await plain.click('#week-editor button[type=submit]');
  await plain.waitForURL('**view=week&date=' + NEXT + '&client=1&engagement=' + engagement);
  assert.match(await plain.innerText('main'), /44\.00/);
  await noJs.close();

  // 6. A confirmed week keeps its own audited correction flow: no shortcut,
  //    no editor, on the calendar or on its own page.
  await page.goto(cal(engagement, HELD));
  assert.equal(await page.locator('main a.cal-editbtn').count(), 0);
  assert.equal(await page.locator('#week-editor').count(), 0);
  await page.goto('/work/' + week + '/');
  assert.match(await page.innerText('main'), /Change confirmed hours/);

  console.log('PASS: quick week edit - widths, keyboard, help, Escape, unsaved offer, '
    + 'save, stale second tab, no-JS save, held week read-only');
}

withBook(checkQuickEdit).catch(error => {console.error(error); process.exitCode = 1;});
