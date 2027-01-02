import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';
import {test} from 'node:test';
import {JSDOM} from 'jsdom';
import React, {act, createElement as h} from 'react';
import {createRoot} from 'react-dom/client';
import * as runtime from 'react/jsx-runtime';
import ts from 'typescript';
import * as chatProxy from '../../../lib/chat-proxy.ts';

const direct = {
  available: true, effective_source: 'upstream', config_inference_direct: true,
  chat_uses_socks: false, inference_direct: true, local_inference_mode: 'proxy',
};
const pending = {...direct, pending_reload: true, config_inference_direct: false};
const applied = {...pending, pending_reload: false, chat_uses_socks: true, inference_direct: false};

async function mount(t, proxyApi) {
  const dom = new JSDOM('<div id="root"></div>', {url: 'https://panel.test/', pretendToBeVisual: true});
  const globals = {window: dom.window, document: dom.window.document, Event: dom.window.Event,
    CustomEvent: dom.window.CustomEvent, IS_REACT_ACT_ENVIRONMENT: true};
  const previous = Object.getOwnPropertyDescriptors(globalThis);
  for (const [key, value] of Object.entries(globals)) Object.defineProperty(globalThis, key, {value, configurable: true});
  const root = createRoot(document.getElementById('root'));
  t.after(async () => {
    await act(async () => root.unmount());
    dom.window.close();
    for (const key of Object.keys(globals)) {
      if (previous[key]) Object.defineProperty(globalThis, key, previous[key]);
      else delete globalThis[key];
    }
  });
  const notices = [], timers = new Map();
  let nextTimer = 0;
  window.setTimeout = fn => { timers.set(++nextTimer, fn); return nextTimer; };
  window.clearTimeout = id => timers.delete(id);
  const tr = (key, params) => key + (params ? ' ' + params.mode : '');
  const modules = {
    react: React, 'react/jsx-runtime': runtime, 'lucide-react': {Loader2: () => null, Route: () => null, RefreshCw: () => null},
    '@/lib/i18n/provider': {useI18n: () => ({t: tr, tp: x => x})},
    '@/lib/toast': {notify: Object.fromEntries(['ok', 'err', 'warn'].map(type => [type, (...args) => notices.push([type, ...args])]))},
    '@/lib/api': {proxyApi, errText: e => e.message},
    '@/lib/reload-state': {RELOAD_SCHEDULED_EVENT: 'reload-scheduled'},
    '@/lib/chat-proxy': chatProxy,
    '@/components/ui/switch': {Switch: ({checked, disabled, onCheckedChange}) =>
      h('button', {role: 'switch', 'aria-checked': checked, disabled, onClick: () => onCheckedChange(!checked)})},
    '@/components/ui/button': {Button: ({onClick, disabled}) => h('button', {id: 'refresh', disabled, onClick})},
  };
  const mod = {};
  const source = readFileSync(new URL('./ChatProxySwitch.tsx', import.meta.url), 'utf8');
  const code = ts.transpileModule(source, {
    fileName: 'ChatProxySwitch.tsx',
    compilerOptions: {jsx: ts.JsxEmit.ReactJSX, module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022},
  }).outputText;
  new Function('require', 'exports', code)(id => modules[id], mod);
  await act(async () => root.render(h(mod.ChatProxySwitch)));
  return {notices, timers, toggle: document.querySelector('[role="switch"]'),
    refresh: document.getElementById('refresh'), tick: () => act(async () => {
      assert.equal(timers.size, 1);
      const [id, fn] = [...timers][0];
      timers.delete(id);
      fn();
    })};
}

test('proxy switch displays saved, live and local modes independently and ignores stale polls', async t => {
  let finish;
  const writes = [];
  let reads = 0;
  const {notices, timers, tick, toggle} = await mount(t, {
    chatProxy: async () => !reads++ ? pending : new Promise(resolve => { finish = resolve; }),
    saveChatProxy: async target => { writes.push(target); return {...direct, reload_scheduled: true}; },
  });
  assert.equal(toggle.getAttribute('aria-checked'), 'true');
  assert.match(document.body.textContent, /chatProxyConfigured settings.chatProxyOn/);
  assert.match(document.body.textContent, /chatProxyRuntime settings.chatProxyOff/);
  assert.match(document.body.textContent, /chatProxyLocal settings.chatProxyForced/);
  assert.match(document.body.textContent, /chatProxyPendingReload/);
  await tick();
  assert.equal(timers.size, 0, 'do not queue polls while the previous one is in flight');
  let reloads = 0;
  window.addEventListener('reload-scheduled', () => { reloads++; });
  await act(async () => toggle.click());
  assert.deepEqual(writes, [false]);
  assert.equal(reloads, 1);
  assert.equal(notices[0][0], 'ok');
  await act(async () => finish(applied));
  assert.equal(toggle.getAttribute('aria-checked'), 'false');
  assert.equal(timers.size, 0);
  assert.doesNotMatch(document.body.textContent, /chatProxyPendingReload/);
});

test('proxy unavailable and invalid replies disable the switch, refresh recovers, failed writes never announce success', async t => {
  let response = {available: false, error: 'offline'};
  const {notices, refresh, toggle} = await mount(t, {
    chatProxy: async () => response, saveChatProxy: async () => ({...pending, ok: false}),
  });
  assert.equal(toggle.disabled, true);
  assert.match(document.body.textContent, /offline/);
  assert.doesNotMatch(document.body.textContent, /chatProxyLoading/);
  response = '<html>login page</html>';
  await act(async () => refresh.click());
  assert.equal(toggle.disabled, true);
  response = {...direct, effective_source: 'config'};
  await act(async () => refresh.click());
  assert.match(document.body.textContent, /chatProxyConfigOnly/);
  assert.doesNotMatch(document.body.textContent, /chatProxyRuntime/);
  assert.equal(toggle.disabled, false);
  await act(async () => toggle.click());
  assert.equal(toggle.getAttribute('aria-checked'), 'false');
  assert.deepEqual(notices.map(n => n[0]), ['err']);
});

test('proxy manual reload hint survives polling until upstream applies the saved setting', async t => {
  let snapshot = direct;
  const {notices, tick, timers, toggle} = await mount(t, {
    chatProxy: async () => snapshot, saveChatProxy: async () => ({...pending, reload_hint: 'manual'}),
  });
  await act(async () => toggle.click());
  assert.equal(notices[0][0], 'warn');
  snapshot = pending;
  await tick();
  assert.match(document.body.textContent, /chatProxyReloadManual/);
  snapshot = applied;
  await tick();
  assert.equal(timers.size, 0);
  assert.doesNotMatch(document.body.textContent, /chatProxyReloadManual|chatProxyPendingReload/);
  assert.match(document.body.textContent, /chatProxyRuntime settings.chatProxyOn/);
});

test('proxy polling stops when hidden and rechecks immediately on return', async t => {
  let reads = 0;
  const {timers} = await mount(t, {chatProxy: async () => ++reads === 1 ? pending : applied});
  assert.equal(timers.size, 1);
  const visible = value => act(async () => {
    Object.defineProperty(document, 'hidden', {configurable: true, value: !value});
    document.dispatchEvent(new Event('visibilitychange'));
  });
  await visible(false);
  assert.equal(timers.size, 0);
  assert.equal(reads, 1);
  await visible(true);
  assert.equal(reads, 2);
  assert.equal(timers.size, 0);
  assert.doesNotMatch(document.body.textContent, /chatProxyPendingReload/);
});
