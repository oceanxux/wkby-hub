import assert from 'node:assert/strict';
import {test} from 'node:test';
import {requestLogDiagnosis} from './request-log-hint.ts';
import {egressLabel, firstByteMs} from './request-log-network.ts';

const t = (key, params) => params ? key + '/' + params.name : key;

test('first body byte preserves zero, stays separate from first frame and total latency', () => {
  const row = {latency_ms: 750, first_frame_ms: 505, first_token_ms: 660};
  assert.equal(firstByteMs(null), null);
  for (const ms of [undefined, null, -1, 12.5, 751, NaN, Infinity, '0', false]) {
    assert.equal(firstByteMs({...row, first_byte_ms: ms}), null);
  }
  for (const ms of [0, 25, 505]) {
    assert.equal(firstByteMs({...row, first_byte_ms: ms}), ms);
  }
  assert.equal(firstByteMs({latency_ms: 0, first_byte_ms: 0}), 0);
});

test('built-in egress labels differ from same-named routes and viewers see no route names', () => {
  for (const name of ['direct', 'global', 'internal', 'pool']) {
    assert.equal(egressLabel(name, true, t), 'logs.egress' + name[0].toUpperCase() + name.slice(1));
    assert.equal(egressLabel('route:' + name, true, t), 'logs.egressNamed/' + name);
    assert.equal(egressLabel('route:' + name, false, t), 'logs.egressPool');
  }
  for (const name of ['SG-2.backup_1', 'a'.repeat(32)]) {
    assert.equal(egressLabel(name, true, t), 'logs.egressNamed/' + name);
    assert.equal(egressLabel(name, false, t), 'logs.egressPool');
  }
});

test('legacy, malformed and sensitive routes cannot reach the detail text or copied diagnosis', () => {
  for (const value of [
    undefined, null, '', true, 1, {}, '__direct__', '__pool__', '.', '..', 'a'.repeat(33),
    'socks5://user:pass@proxy.invalid:3128', 'user:pass@proxy.invalid', 'proxy.invalid:3128',
    '192.0.2.10', '[2001:db8::1]', 'direct\n', 'route:unknown', 'route:direct:1',
  ]) {
    assert.equal(egressLabel(value, true, t), 'logs.notCollected');
    assert.equal(egressLabel(value, false, t), 'logs.notCollected');
  }
  const detail = {status: 503, error: '{"code":"no_healthy_account"}', egress_route: 'private-line'};
  assert.doesNotMatch(requestLogDiagnosis(detail).summary, /egress|private-line/);
});
