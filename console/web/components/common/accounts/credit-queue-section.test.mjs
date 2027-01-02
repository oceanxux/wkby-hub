import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';
import * as queue from '../../../lib/credit-queue.ts';

async function mountQueue(t) {
  const dom = new JSDOM('<div id="root"></div>', {pretendToBeVisual: true});
  const globals = {window: dom.window, document: dom.window.document, IS_REACT_ACT_ENVIRONMENT: true};
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) {
    Object.defineProperty(globalThis, key, {value, configurable: true});
  }
  const {createRoot} = await import('react-dom/client');
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    dom.window.close();
    for (const key of Object.keys(globals)) {
      if (previous[key]) Object.defineProperty(globalThis, key, previous[key]);
      else delete globalThis[key];
    }
  });

  const state = {
    plan: {enabled: false, slots: 2, threshold: 100, interval_minutes: 5, revision: 'first'},
    managed: 0, running: false, restoring: false,
  };
  let refresh;
  let interval;
  const calls = [];
  const errors = [];
  const status = () => ({
    plan: state.plan, running: state.running, restoring: state.restoring, progress: state.progress,
    groups: [{id: 0, managed: state.managed, pending: 0, exempt: 0, last_round: state.lastRound}],
  });
  const accountApi = {
    creditQueue: async () => {calls.push('read'); return status();},
    saveCreditQueue: async value => {
      calls.push(value.enabled ? 'on' : 'off');
      state.plan = {...value, revision: 'next'};
      return status();
    },
    restoreCreditQueue: async () => {
      calls.push('restore');
      state.managed = state.lastRound ? 0 : 1;
      state.lastRound = {restore: true, failed: state.managed};
      return status();
    },
    runCreditQueue: async () => {calls.push('run'); state.managed = 8; return status();},
  };
  const hide = () => null;
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': {Loader2: hide, Play: hide, Save: hide, RotateCcw: hide},
    axios: {isAxiosError: e => !!e.isAxiosError},
    '@/lib/credit-queue': queue, '@/lib/api': {accountApi, errText: e => e.message},
    '@/lib/toast': {notify: {ok() {}, err: message => errors.push(message)}},
    '@/lib/use-heartbeat': {useHeartbeat(load, ms) {refresh = load; interval = ms;}},
    '@/lib/format': {fmtDateTime: () => 'now'},
    '@/lib/i18n/provider': {useT: () => (key, args) => [key, ...Object.values(args ?? {})].join(' ')},
    '@/components/ui/input': {Input: 'input'}, '@/components/ui/label': {Label: 'label'},
    '@/components/ui/button': {Button: 'button'},
    '@/components/ui/switch': {Switch: ({checked, onCheckedChange}) => h('button', {
      id: 'toggle', onClick: () => onCheckedChange(!checked),
    })},
    '@/components/common/states/LoadError': {
      LoadError: ({message, onRetry}) => h('button', {onClick: onRetry}, message),
    },
    '@/components/common/layout/ConfirmDialog': {
      ConfirmDialog: ({trigger, onConfirm}) => React.cloneElement(trigger, {onClick: onConfirm}),
    },
  };
  const output = {};
  const code = ts.transpileModule(readFileSync(new URL('./CreditQueueSection.tsx', import.meta.url), 'utf8'), {
    fileName: 'CreditQueueSection.tsx',
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  new Function('require', 'exports', code)(id => modules[id], output);
  const toggle = () => act(async () => document.getElementById('toggle').click());
  const find = key => Array.from(document.querySelectorAll('button')).find(el => el.textContent.trim() === key);
  const click = key => act(async () => find(key).click());
  const edit = (field, value) => act(async () => {
    const input = document.getElementById('credit-queue-' + field);
    Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set.call(input, value);
    input.dispatchEvent(new window.Event('input', {bubbles: true}));
  });
  const example = () => document.querySelector('aside')?.textContent;

  await act(async () => root.render(h(output.CreditQueueSection)));
  return {calls, errors, state, status, accountApi, refresh, interval: () => interval, toggle, click, edit, find, example};
}

// 挂载设置区和真实草稿校验。示例只读本地参数，不能为了预览而改动账号或触发查分。
test('credit queue illustrates a draft without writes and keeps restore separate from turning off', async t => {
  const {calls, state, refresh, toggle, click, edit, find, example} = await mountQueue(t);
  assert.equal(example(), undefined);
  await toggle();
  assert.match(example(), /example 10.*keep 2.*standby 8.*nextCheck 5.*below 100.*shortfall/);
  await edit('slots', '50');
  await edit('threshold', '0');
  await edit('interval_minutes', '1');
  assert.match(example(), /keep 10.*standby 0.*nextCheck 1.*noThreshold/);
  assert.doesNotMatch(example(), /shortfall/);
  await edit('slots', '');
  assert.equal(example(), undefined);
  assert.ok(find('common.save').disabled);
  await click('settings.revert');
  assert.deepEqual(calls, ['read']);

  await toggle();
  state.plan = {...state.plan, revision: 'other'};
  await act(refresh);
  assert.equal(example(), undefined);
  assert.ok(find('common.save').disabled);
  assert.match(document.body.textContent, /creditQueue.stale/);
  await click('settings.revert');
  assert.deepEqual(calls, ['read', 'read']);

  await toggle();
  await click('common.save');
  assert.equal(state.managed, 0);
  await click('tasks.planRunNow');
  await toggle();
  assert.match(document.body.textContent, /creditQueue.turnOff creditQueue.restore/);
  assert.equal(find('creditQueue.restore'), undefined);
  await click('common.save');
  assert.equal(state.managed, 8);
  assert.match(document.body.textContent, /creditQueue.parked 8/);
  assert.doesNotMatch(document.body.textContent, /creditQueue.remaining/);
  await click('creditQueue.restore');
  assert.match(document.body.textContent, /creditQueue.remaining 1/);
  await click('creditQueue.restore');
  assert.equal(find('creditQueue.restore'), undefined);
  assert.doesNotMatch(document.body.textContent, /creditQueue.remaining|creditQueue.parked/);
  assert.deepEqual(calls, ['read', 'read', 'on', 'read', 'run', 'read', 'off', 'read', 'restore', 'read', 'restore', 'read']);

  state.plan = {...state.plan, enabled: true, revision: 'active'};
  state.lastRound = {at: 1798555462, active: 6, enabled: 0, disabled: 0, failed: 0, unknown: 6, restore: false};
  await act(refresh);
  assert.match(document.body.textContent, /creditQueue.failures 6 0.*creditQueue.unverifiedKept/);
  assert.doesNotMatch(document.body.textContent, /creditQueue.unknownReason/);
  state.lastRound = {...state.lastRound, unknown_reasons: {schema: 4, group_mismatch: 2}};
  await act(refresh);
  assert.deepEqual([...document.querySelectorAll('li dl > div')].map(el => el.textContent), [
    'creditQueue.unknownReason.schema4', 'creditQueue.unknownReason.group_mismatch2',
  ]);
  state.lastRound = {...state.lastRound, unknown_reasons: {'private-account': 6}};
  await act(refresh);
  assert.doesNotMatch(document.body.textContent, /private-account|creditQueue.unknownReason/);
  state.lastRound = {...state.lastRound, active: 2, disabled: 4, unknown: 0};
  await act(refresh);
  assert.match(document.body.textContent, /creditQueue.results 2 0 4/);
  assert.doesNotMatch(document.body.textContent, /creditQueue.unknownReason|creditQueue.unverifiedKept/);
  assert.ok(calls.slice(-4).every(call => call === 'read'));
});

test('queue reads cannot hold the refresh after a write or override newer data', async t => {
  const {accountApi, calls, state, refresh, interval, toggle, click, find} = await mountQueue(t);
  const read = accountApi.creditQueue;
  let finish;
  let oldSignal;
  accountApi.creditQueue = signal => new Promise(resolve => {oldSignal = signal; finish = resolve;});
  const old = {plan: state.plan, running: true, groups: []};
  await act(async () => {void refresh();});
  accountApi.creditQueue = read;
  await toggle();
  await click('common.save');
  assert.deepEqual(calls, ['read', 'on', 'read']);
  assert.ok(oldSignal.aborted);
  assert.equal(interval(), 3000);
  await act(async () => finish(old));
  assert.ok(find('tasks.planRunNow'));
  assert.doesNotMatch(document.body.textContent, /creditQueue.running/);
  await toggle();
  await click('common.save');
  assert.equal(interval(), 30000);
});

test('a failed queue refresh stops stale activity and retry only reads the current state', async t => {
  const {accountApi, calls, state, refresh, click, find} = await mountQueue(t);
  state.plan.enabled = true;
  state.running = true;
  await act(refresh);
  assert.match(document.body.textContent, /creditQueue.running/);
  const read = accountApi.creditQueue;
  accountApi.creditQueue = async () => {throw new Error('sensitive upstream error');};
  await act(refresh);
  assert.doesNotMatch(document.body.textContent, /creditQueue.running|sensitive upstream/);
  assert.ok(find('creditQueue.loadFailed'));
  accountApi.creditQueue = read;
  state.running = false;
  await click('creditQueue.loadFailed');
  assert.ok(find('tasks.planRunNow'));
  assert.equal(find('creditQueue.loadFailed'), undefined);
  assert.deepEqual(calls, ['read', 'read', 'read']);
});

test('queue progress only displays known server stages and consistent group counts for a running round', async t => {
  const {state, refresh, interval} = await mountQueue(t);
  const activity = () => document.querySelector('[role="status"]')?.textContent ?? '';
  state.plan.enabled = true;
  state.running = true;
  const progress = {group_id: 0, stage: 'status', checked: 4, unknown: 1};
  for (const stage of ['status', 'pacing', 'balance', 'write']) {
    state.progress = {...progress, stage};
    await act(refresh);
    assert.equal(interval(), 3000);
    assert.match(activity(), /accounts.groupDefault/);
    assert.ok(activity().includes('creditQueue.stage.' + stage));
    assert.match(activity(), /creditQueue.checked 4 1/);
  }
  state.restoring = true;
  await act(refresh);
  assert.match(activity(), /creditQueue.restoring/);
  assert.doesNotMatch(activity(), /creditQueue.checked/);
  state.restoring = false;
  for (const invalid of [undefined, null, {stage: 'private-user'}, {group_id: 1}, {checked: -1},
    {checked: '4'}, {unknown: 5}, {unknown: 1.5}, {unknown: 'private-user'}]) {
    state.progress = invalid && {...progress, ...invalid};
    await act(refresh);
    assert.match(activity(), /creditQueue.running/);
    assert.doesNotMatch(activity(), /private-user|creditQueue.checked|creditQueue.stage/);
  }
  state.progress = progress;
  state.running = false;
  await act(refresh);
  assert.equal(interval(), 30000);
  assert.equal(activity(), '');
});

test('an unconfirmed run stays locked until the next read and never retries the write', async t => {
  const {state, accountApi, calls, errors, status, refresh, click, find} = await mountQueue(t);
  state.plan.enabled = true;
  await act(refresh);
  let finish;
  accountApi.creditQueue = () => new Promise(resolve => {finish = resolve;});
  accountApi.runCreditQueue = async () => {
    calls.push('run');
    throw Object.assign(new Error('timeout'), {isAxiosError: true});
  };
  await click('tasks.planRunNow');
  assert.ok(find('tasks.planRunNow').disabled);
  assert.deepEqual(errors, ['creditQueue.unconfirmed']);
  await click('tasks.planRunNow');
  await act(async () => finish(status()));
  assert.equal(find('tasks.planRunNow').disabled, false);
  assert.deepEqual(calls, ['read', 'read', 'run']);
});
