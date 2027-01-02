import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';

function compile(file, modules) {
  const code = ts.transpileModule(readFileSync(new URL(file, import.meta.url), 'utf8'), {
    fileName: file,
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  const out = {};
  new Function('require', 'exports', code)(id => modules[id], out);
  return out;
}

const models = ['free', 'cn:free', 'paid', 'other', 'global:free', 'global:paid'].map(id => ({id}));
const status = {enabled: true, source: 'environment', rules: {'cn:free': 'cn:paid'}};

async function mount(t, read, write = async rules => rules, isAdmin = true) {
  const dom = new JSDOM('<div id="root"></div>', {url: 'https://panel.example/settings/models'});
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  const globals = {window: dom.window, IS_REACT_ACT_ENVIRONMENT: true};
  for (const key of ['document', 'Node', 'HTMLElement', 'HTMLInputElement', 'NodeFilter',
    'CustomEvent', 'Event', 'MutationObserver', 'getComputedStyle']) globals[key] = dom.window[key];
  for (const [key, value] of Object.entries(globals)) {
    Object.defineProperty(globalThis, key, {value, configurable: true, writable: true});
  }
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    await new Promise(resolve => setTimeout(resolve, 0));
    dom.window.close();
    for (const key of Object.keys(globals)) {
      if (previous[key]) Object.defineProperty(globalThis, key, previous[key]);
      else delete globalThis[key];
    }
  });

  const errors = [], writes = [], successes = [];
  const translate = (key, params) => [key, ...Object.values(params ?? {})].join(' ');
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': await import('lucide-react'),
    '@radix-ui/react-alert-dialog': await import('@radix-ui/react-alert-dialog'),
    '@/lib/api': {
      errText: e => e.message,
      settingsApi: {
        rateFallbackStatus: read,
        saveRateFallback: async body => { writes.push(body); return write(body); },
      },
    },
    '@/lib/i18n/provider': {useT: () => translate},
    '@/lib/i18n/rich-text': {RichText: ({text}) => text},
    '@/lib/toast': {notify: {err: text => errors.push(text), ok: text => successes.push(text)}},
    '@/lib/utils': {cn: () => ''},
    '@/components/ui/button': {Button: 'button', buttonVariants: () => ''},
    '@/components/ui/scroll-area': {ScrollArea: 'div'},
    '@/components/ui/label': {Label: 'label'},
    '@/components/ui/select': {
      Select: ({children, onValueChange, ...props}) =>
        h('select', {...props, onChange: e => onValueChange(e.target.value)}, children),
      SelectTrigger: () => h('option', {value: ''}), SelectValue: () => null,
      SelectContent: ({children}) => children, SelectItem: 'option',
    },
  };
  modules['@/components/ui/table'] = compile('../../ui/table.tsx', modules);
  modules['@/components/ui/alert-dialog'] = compile('../../ui/alert-dialog.tsx', modules);
  modules['@/components/common/layout/ConfirmDialog'] = compile('../layout/ConfirmDialog.tsx', modules);
  const {RateFallbackPanel} = compile('./RateFallbackPanel.tsx', modules);
  await act(async () => root.render(h(RateFallbackPanel, {models, isAdmin})));
  const select = (index, value) => act(async () => {
    const input = document.querySelectorAll('select')[index];
    input.value = value;
    input.dispatchEvent(new Event('change', {bubbles: true}));
  });
  return {errors, successes, writes, select, hide: () => act(async () => root.render(null))};
}

const query = selector => document.querySelector(selector);
const click = selector => act(async () => query(selector).click());
const submit = '[role=alertdialog] button:last-child';
const trigger = 'section > div:first-child button';
const options = index => [...document.querySelectorAll('select')[index].options].map(o => o.value);

test('failed and malformed reads never appear editable, and retry restores the actual rules', async t => {
  let calls = 0;
  const {writes} = await mount(t, async () => {
    if (++calls === 1) throw new Error('offline');
    return calls === 2 ? {...status, rules: null} : status;
  });
  for (let i = 0; i < 2; i++) {
    assert.equal(query('select'), null);
    assert.doesNotMatch(document.body.textContent, /rateFallbackEmpty/);
    await click('[role=alert] button');
  }
  assert.match(query('tbody').textContent, /cn:free/);
  assert.match(query('[role=status]').textContent, /rateFallbackEnvironment/);
  assert.deepEqual(writes, []);
});

test('billing confirmation is cancellable, single-flight and scoped to one model and region', async t => {
  let finish;
  const {writes, successes, select} = await mount(t, async () => status, body =>
    new Promise(resolve => { finish = () => resolve(body); }));
  assert.deepEqual(options(0), ['', 'free', 'paid', 'other', 'global:free', 'global:paid']);
  await select(0, 'global:free');
  assert.deepEqual(options(1), ['', 'global:paid']);
  await select(1, 'global:paid');
  await click(trigger);
  assert.match(query('[role=alertdialog]').textContent, /rateFallbackCost global:free global:paid/);
  await click('[role=alertdialog] button:first-child');
  assert.deepEqual(writes, []);
  await select(0, 'free');
  assert.deepEqual(options(1), ['', 'paid', 'other']);
  assert.ok(query(trigger).disabled, 'switching source clears the previous target');
  await select(1, 'paid');
  assert.ok(query(trigger).disabled, 'cn: destinations and bare model names are equivalent');
  await select(1, 'other');
  await click(trigger);
  assert.match(query('[role=alertdialog]').textContent, /rateFallbackEnvironment/);
  await act(async () => { query(submit).click(); query(submit).click(); });
  assert.ok(query(submit).disabled);
  assert.deepEqual(writes, [{free: 'other'}]);
  assert.deepEqual(successes, []);
  await act(async () => finish());
  assert.equal(query('[role=alertdialog]'), null);
  assert.deepEqual(successes, ['settings.rateFallbackSaved']);
  assert.doesNotMatch(document.body.textContent, /rateFallbackEnvironment/);
});

test('a competing edit or deployment switch invalidates the entire pending write', async t => {
  let current = status;
  const {writes, errors} = await mount(t, async () => current);
  await click('tbody button');
  current = {...status, source: 'database', rules: {free: 'other'}};
  await click(submit);
  assert.match(query('tbody').textContent, /other/);
  await click('tbody button');
  current = {...current, enabled: false};
  await click(submit);
  assert.equal(query('button'), null);
  assert.match(query('[role=status]').textContent, /rateFallbackDisabled/);
  assert.deepEqual(writes, []);
  assert.deepEqual(errors, Array(2).fill('settings.rateFallbackChanged'));
});

test('deletion keeps rules and dialog on failure and only clears after confirmation', async t => {
  let calls = 0;
  const {errors, writes, successes} = await mount(t, async () => status, async body => {
    if (++calls === 1) throw new Error('offline');
    return calls === 2 ? status.rules : body;
  });
  await click('tbody button');
  assert.match(query('[role=alertdialog]').textContent, /rateFallbackDelete cn:free cn:paid/);
  assert.deepEqual(writes, []);
  await click(submit);
  await click(submit);
  assert.deepEqual(errors, ['offline', 'settings.rateFallbackUnconfirmed']);
  assert.match(query('tbody').textContent, /cn:paid/);
  assert.deepEqual(successes, []);
  await click(submit);
  assert.deepEqual(writes, [{}, {}, {}]);
  assert.deepEqual(successes, ['settings.rateFallbackRemoved']);
  assert.match(document.body.textContent, /rateFallbackEmpty/);
});

test('viewers can see the rules without write controls', async t => {
  await mount(t, async () => status, undefined, false);
  assert.ok(query('tbody'));
  assert.equal(query('button, select'), null);
});

test('failed preflight stays open and leaving settings cancels an unfinished preflight', async t => {
  let calls = 0, finish;
  const {errors, writes, hide} = await mount(t, async () => {
    if (++calls === 1) return status;
    if (calls === 2) throw new Error('offline');
    return new Promise(resolve => { finish = () => resolve(status); });
  });
  await click('tbody button');
  await click(submit);
  assert.deepEqual(errors, ['offline']);
  assert.ok(query(submit));
  await click(submit);
  assert.ok(query(submit).disabled);
  await hide();
  await act(async () => finish());
  assert.deepEqual(writes, []);
});
