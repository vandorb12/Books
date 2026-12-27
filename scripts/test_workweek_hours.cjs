// Run with: node scripts/test_workweek_hours.cjs
const { test } = require('node:test');
const assert = require('node:assert/strict');
const { hundredths, attach } = require('../templates/core/workweek_hours.js');

function page() {
  const fields = Object.fromEntries(['service_date', 'category', 'hours', 'note'].map(name =>
    [name, { value: '', validity: { valid: true, badInput: false } }]));
  const controls = Object.fromEntries(['confirm-hours', 'save-hours-only', 'hours-change',
    'hours-result', 'hours-guidance'].map(id => ['#' + id, {}]));
  const listeners = {};
  attach({ dataset: { currentHours: '40.00' },
    elements: { namedItem: name => fields[name] },
    querySelector: selector => controls[selector],
    addEventListener: (event, callback) => { listeners[event] = callback; } });
  return { fields, controls, listeners, enter(delta) {
    fields.service_date.value = '2026-09-14';
    fields.category.value = 'Other';
    fields.hours.value = delta;
    listeners.input();
  } };
}

test('empty form confirms unchanged hours; save-only requires an adjustment', () => {
  const { controls } = page();
  assert.equal(controls['#confirm-hours'].textContent, 'Confirm 40.00 hours');
  assert.equal(controls['#confirm-hours'].disabled, false);
  assert.equal(controls['#save-hours-only'].disabled, true);
});
test('typed reduction previews 38 and permits both save paths', () => {
  const p = page(); p.enter('-2');
  assert.equal(p.controls['#hours-result'].textContent, '38.00');
  assert.equal(p.controls['#confirm-hours'].textContent, 'Save changes and confirm 38.00 hours');
  assert.equal(p.controls['#confirm-hours'].disabled, false);
  assert.equal(p.controls['#save-hours-only'].disabled, false);
});
test('incomplete adjustment blocks submission and tells the user what is missing', () => {
  const p = page(); p.fields.hours.value = '-2'; p.listeners.input();
  assert.equal(p.controls['#confirm-hours'].disabled, true);
  assert.match(p.controls['#hours-guidance'].textContent, /service date/);
  let blocked = false;
  p.listeners.submit({ preventDefault() { blocked = true; } });
  assert.equal(blocked, true);
});
test('bad numeric input cannot masquerade as an empty form', () => {
  const p = page(); p.fields.hours.validity.badInput = true; p.listeners.input();
  assert.equal(p.controls['#confirm-hours'].disabled, true);
});
test('negative totals and excess precision are blocked; zero and positive totals work', () => {
  const p = page();
  for (const delta of ['-41', '-2.001', '10000']) {
    p.enter(delta); assert.equal(p.controls['#confirm-hours'].disabled, true);
  }
  p.enter('-40'); assert.equal(p.controls['#hours-result'].textContent, '0.00');
  assert.equal(p.controls['#confirm-hours'].disabled, false);
  p.enter('+0.01'); assert.equal(p.controls['#hours-result'].textContent, '40.01');
  assert.equal(p.controls['#hours-change'].textContent, '+0.01');
});
test('out-of-week dates block and clearing the form restores unchanged confirmation', () => {
  const p = page(); p.enter('-2'); p.fields.service_date.validity.valid = false;
  p.listeners.change(); assert.equal(p.controls['#confirm-hours'].disabled, true);
  for (const field of Object.values(p.fields)) { field.value = ''; field.validity.valid = true; }
  p.listeners.input(); assert.equal(p.controls['#confirm-hours'].textContent, 'Confirm 40.00 hours');
  assert.equal(p.controls['#confirm-hours'].disabled, false);
});
test('preview arithmetic preserves hundredths without rounding input', () => {
  assert.equal(hundredths('-.25'), -25);
  assert.equal(hundredths('+2.10'), 210);
  for (const bad of ['NaN', 'Infinity', '1e2', '2.001', '']) assert.equal(hundredths(bad), null);
});
