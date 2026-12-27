// Run from the repo root with Playwright, Chrome and the Books venv.
// Only the disposable, loopback book from test_onboarding is used.
const assert = require('node:assert/strict');
const {withBook, walkthrough} = require('./test_onboarding.cjs');

async function month(args) {
  await walkthrough({...args, scenario:'billing_now'});
  const {page:p} = args;
  const visit = async path => {
    const response = await p.goto(path);
    assert.equal(response.status(), 200, path);
  };
  const select = (name,value) => p.locator('[name="'+name+'"]').first().selectOption(value);
  const fill = (name,value) => p.locator('[name="'+name+'"]').first().fill(value);
  const click = selector => p.locator(selector).first().click();
  const button = name => p.getByRole('button',{name:new RegExp(name,'i')}).first().click();
  const link = name => p.getByRole('link',{name:new RegExp(name,'i')}).first().click();
  const expectText = async text => assert((await p.innerText('main')).includes(text),text);
  const csv = (name,text) => p.locator('[name="'+name+'"]').setInputFiles({
    name:'example.csv',mimeType:'text/csv',buffer:Buffer.from(text)
  });
  const overflow = new Set();
  async function help(guidance) {
    const fields = () => p.locator('main input:not([type=hidden]), main select, main textarea')
      .evaluateAll(xs => xs.map(x=>[x.name,x.value,x.checked]));
    const previous = await fields();
    for(const width of [360,1320]){
      await p.setViewportSize({width,height:830});
      const b=p.locator('#week-help');
      await b.focus();
      if(width===360) await b.tap();
      else await b.press('Enter');
      await p.locator('#week-panel').waitFor({state:'visible'});
      if(guidance) assert.match(await p.innerText('#week-panel'),guidance);
      const a=p.locator('#week-panel a[href*="/help/"]').first();
      assert.equal(await a.getAttribute('target'),'_blank');
      if(width===360 && new URL(p.url()).pathname==='/payments/new/') {
        const [manual]=await Promise.all([p.waitForEvent('popup'),a.tap()]);
        await manual.waitForLoadState();
        assert(new URL(manual.url()).hash);
        await manual.locator(new URL(manual.url()).hash).waitFor({state:'visible'});
        await manual.close();
      }
      await p.keyboard.press('Escape');
      await p.locator('#week-panel').waitFor({state:'hidden'});
      assert(await b.evaluate(x=>document.activeElement===x));
      const extra = await p.evaluate(()=>document.documentElement.scrollWidth-innerWidth);
      if(extra>1) overflow.add(new URL(p.url()).pathname+' '+width+' +'+extra);
      assert.deepEqual(await fields(),previous);
    }
    console.log('HELP',new URL(p.url()).pathname,...overflow);
  }
  try {

    await visit("/cutover/opening/");
    await help();
    await select("account", "1");
    await fill("closing_date", "2026-11-30");
    await fill("closing_balance", "1000");
    await fill("source_ref", "Sample Nov 1");
    await fill("reason", "Verified statement");
    await button("Preview");
    await button("Confirm and record");

    await visit("/accounts/financial/new/");
    await help();
    await fill("name", "Reserve");
    await select("account_type", "savings");
    await select("ownership", "business");
    await button("Add account");

    await visit("/cutover/opening/");
    await help();
    await select("account", "2");
    await fill("closing_date", "2026-11-30");
    await fill("closing_balance", "200");
    await fill("source_ref", "Sample Nov 2");
    await fill("reason", "Verified statement");
    await button("Preview");
    await button("Confirm and record");

    await visit("/work/1/");
    await help();
    await button("Confirm 40");

    await visit("/invoices/new/");
    await help();
    await select("client", "1");
    await button("Continue to work");
    await click("[name=work_week]");
    await button("Add selected");
    await expectText("$4398.00");

    await visit("/invoices/1/?step=expenses");
    await help(/Compare the selected expenses/);

    await visit("/invoices/1/?step=payment");
    await help(/Review the due date/);

    await visit("/invoices/1/finalize/");
    await help();
    await button("Create invoice PDF");
    await help(/Send the saved PDF/);
    await fill("submission_reference", "Synthetic submission");
    await button("Mark as Submitted");
    await help(/Submission is recorded/);

    await visit("/payments/new/");
    await help();
    await select("client", "1");
    await fill("amount", "4398.00");
    await fill("reference", "ACH-042");
    await fill("received_on", "2026-12-23");
    await select("destination_account", "1");
    await help();
    await button("Save payment");
    await fill("effective_date", "2026-12-23");
    await button("Suggest earliest");
    await help();
    await button("Check and save");
    await help(/Receipt confirmed/);
    await link("Review ledger split");
    await help();
    await fill("service", "4398");
    await fill("reimbursement", "0");
    await fill("credit", "0");
    await fill("advance", "0");
    await fill("reason", "Paid consulting in full");
    await button("Preview");
    await help();
    await button("Confirm and post");
    await visit("/invoices/1/detail/");
    await help(/Money is already linked/);

    await visit("/expenses/new/");
    await help();
    await fill("capture_date", "2026-12-17");
    await fill("vendor", "Synthetic shop");
    await fill("description", "Cables and household goods");
    await fill("amount", "100");
    await fill("business_purpose", "Client cabling");
    await select("funding_account", "1");
    await button("Capture expense");
    await help(/Still awaiting review/);

    await visit("/expenses/1/review/");
    await help();
    await select("classification", "mixed");
    await select("funding_account", "1");
    await select("expense_ledger", "9");
    await fill("business_amount", "60");
    await fill("personal_amount", "40");
    await button("Preview");
    await help(/Compare each line/);
    await button("Confirm and post");

    await visit("/expenses/1/");
    await help(/Check the recorded decision/);

    await visit("/expenses/1/correct/");
    await help();
    await fill("business_amount", "65");
    await fill("personal_amount", "35");
    await fill("reason", "Confirmed cable receipt includes another five dollars");
    await fill("effective_date", "2026-12-17");
    await button("Preview");
    await help();
    await button("Confirm and correct");

    await visit("/statements/");
    await help();

    // The repeated file is the same evidence, not another three events.
    const checking = "date,description,amount\n2026-12-17,Synthetic shop,-100.00\n2026-12-23,ACH-042,4398.00\n2026-12-23,Transfer to reserve,-300.00\n";
    const savings = "date,description,amount\n2026-12-23,Transfer from checking,300.00\n";
    for (const [account,content] of [["1",checking],["2",savings],["1",checking]]) {
      await visit("/statements/stage/");
      await help();
      await select("account", account);
      await csv("file", content);
      await fill("date_column", "date");
      await fill("description_column", "description");
      await fill("amount_column", "amount");
      await select("date_format", "%Y-%m-%d");
      await select("delimiter", "comma");
      await select("amount_mode", "signed");
      await select("polarity", "positive_is_increase");
      await button("Preview");
      await help();
      await csv("file", content);
      await button("Confirm this preview");
      await help();
      await click('main a[href$="/register/"]');
      await help();
      await button("Confirm these decisions");
      await expectText("Confirmed for");
    }

    await visit("/accounts/financial/1/register/");
    await help();

    for (const id of [1,2]) {
      await visit('/statements/movements/'+id+'/match/');
      await help();
      await button("Preview this match");
      await fill("reason", "Matched exact source and amount");
      await button("Confirm exactly");
      await expectText("Already resolved");
    }

    await visit("/statements/movements/3/match/");
    await help();
    await fill("settlement_date", "2026-12-23");
    await button("Preview this pairing");
    await fill("reason", "Matched exact source and amount");
    await button("Confirm exactly");

    for(const [account,balance] of [[1,'4998.00'],[2,'500.00']]) {
      await visit('/accounts/financial/'+account+'/reconcile/');
      await p.locator('[name=file]').setInputFiles({name:'statement-'+account+'.pdf',
        mimeType:'application/pdf',buffer:Buffer.from('%PDF-1.7 Synthetic December account '+account+' balance '+balance+'\n%%EOF\n')});
      await button('Save statement PDF');
      await fill('period_start','2026-12-01');
      await fill('period_end','2026-12-31');
      await fill('statement_balance',balance);
      await select('evidence',String(account));
      await p.locator('[name=full_statement_coverage]').check();
      await button('Preview this period');
      await help();
      await fill('reason','Verified December statement balance and all listed movements');
      await button('Confirm review');
      console.log('RECONCILE',(await p.innerText('main')).slice(0,170));
    }
    const scope='?start=2026-12-01&end=2026-12-31';
    await visit('/reports/profit-and-loss/'+scope);
    await help();
    await expectText('$4333.00');
    await visit('/reports/months/2026-12-01/');
    await help();
    await visit('/export/archive/'+scope);
    await help();
    const ack=p.locator('input[type=checkbox][name=acknowledge_omissions]');
    if(await ack.count()) await ack.check();
    const [download]=await Promise.all([p.waitForEvent('download'),button('Download this approved archive')]);
    assert.equal(await download.failure(),null);
    const python=process.platform==='win32'?'.venv/Scripts/python.exe':'.venv/bin/python';
    require('node:child_process').execFileSync(python,['-c',[
      'import zipfile,sys,csv,io',
      'with zipfile.ZipFile(sys.argv[1]) as z:',
      '    assert z.testzip() is None and "manifest.json" in z.namelist()',
      '    rows=list(csv.DictReader(io.StringIO(z.read("statement_import_rows.csv").decode("utf-8-sig"))))',
      '    assert len(rows)==7 and len({r["row_id"] for r in rows})==7',
      '    assert all(r["movement_id"] for r in rows)',
      '    assert len({r["movement_id"] for r in rows})==4',
      '    print("PASS exported ZIP members",len(z.namelist()))',
    ].join('\n'),await download.path()],{stdio:'inherit'});
    assert.deepEqual([...overflow],[]);
    console.log('PASS release month');
  } catch(e){
    console.error(p.url(),(await p.innerText('main')).slice(-850));
    throw e;
  }
}
withBook(month,'month').catch(e=>{console.error(e);process.exitCode=1});
