"""页面查询余额应遵循账号、暂停和等待状态，不做隐式测活。"""
from __future__ import annotations

import asyncio
from collections import Counter
import json
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest
from unittest import mock

import httpx

from server import config, db, upstreamsvc
from server.routers import accounts, stats
from server.services import accountrisk, creditqueue, credits, grouppool, pgsync, poolbalance, renew, tencent, wb2api
from server.services.filelock import refresh_lock
from server.services.refreshwait import RefreshWait


class AutomaticCreditsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.folder = self.root / 'auths'
        self.folder.mkdir()
        self.enterContext(mock.patch.object(config, 'AUTH_DIR', self.folder))
        self.enterContext(mock.patch.object(config, 'DB_PATH', self.root / 'isolated.db'))
        self.enterContext(mock.patch.object(config, 'USERS_FILE', self.root / 'users.json'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(db.connect().close)
        for name in ('_cache', '_pending_checks', '_restrictions', '_waits'):
            self.enterContext(mock.patch.object(credits, name, {}))
        self.enterContext(mock.patch.object(wb2api, '_SESSION_DEAD_CACHE', {'at': 0, 'set': set()}))
        self.enterContext(mock.patch.object(upstreamsvc, 'forward_api_key', return_value=''))
        self.local = self.enterContext(mock.patch.object(upstreamsvc, 'uses_local_group_pool', return_value=False))
        self.pool = {'connected': True, 'accounts': []}
        self.status = self.enterContext(mock.patch.object(wb2api, 'get_status', return_value=self.pool))
        self.sent = Counter()
        self.responses = {}
        self.now = int(time.time())
        self.enterContext(mock.patch.object(time, 'time', side_effect=lambda: self.now))
        self.enterContext(mock.patch.object(
            config, 'http_client', side_effect=lambda *args, **kwargs:
            httpx.AsyncClient(transport=httpx.MockTransport(self.billing))))

    async def billing(self, request):
        uid = request.headers['X-User-Id']
        self.sent[uid] += 1
        await asyncio.sleep(0)
        return self.responses.get(uid) or httpx.Response(200, json={
            'code': 0, 'data': {'Accounts': [{'CapacityRemain': 23, 'CapacityUnit': 'credits'}]},
        })

    def write(self, uid, *, disabled=False, expired=False, stamp='a', enterprise=''):
        file = self.folder / (f'workbuddy-{uid}.json' + ('.disabled' if disabled else ''))
        raw = {'account': {'uid': uid, 'enterpriseId': enterprise},
               'auth': {'realm': 'cn', 'accessToken': 'private-access',
                        'refreshToken': f'private-refresh-{stamp}', 'expiresAt': self.now + (-1 if expired else 3600)}}
        file.write_text(json.dumps(raw), encoding='utf-8')
        return file, raw

    async def read(self, force=False, filename=None):
        return await accounts.refresh_all_credits(force, None, filename, {'role': 'admin' if force else 'viewer'})

    def receipt(self, uid, **changes):
        return {'uid': uid, 'realm': 'cn', 'manual_disabled': True, 'manual_reason': '面板手动停用',
                'checkin_at': self.now, 'checkin_scope': wb2api.gateway_billing_scope(uid, 'cn', ''),
                'refresh_succeeded_at': 0, **changes}

    async def test_manual_stop_reconciles_gateway_checkin_once_even_after_cache_expiry(self):
        path, _ = self.write('stopped')
        before = path.read_bytes()
        self.now -= 1
        self.assertEqual((await self.read())['credits']['stopped'], 23)
        self.now += 1
        receipt = self.receipt('stopped', credits=99999)
        self.pool['accounts'] = [receipt]
        self.responses['stopped'] = httpx.Response(200, json={
            'code': 0, 'data': {'Accounts': [{'CapacityRemain': 123, 'CapacityUnit': 'credits'}]},
        })
        with mock.patch.object(poolbalance, 'publish') as publish, \
                mock.patch.object(wb2api, 'set_manual_disabled') as toggle, \
                mock.patch.object(tencent, 'checkin') as sign:
            replies = await asyncio.gather(*(self.read() for _ in range(3)))
            self.assertTrue(all(r['credits']['stopped'] == 123 for r in replies))
            self.assertEqual(sum(bool(r['meta']['stopped'].get('income_recorded')) for r in replies), 1)
            self.assertEqual(self.sent, {'stopped': 2})
            self.now += 61
            credits.invalidate()  # 模拟重启，持久化的同一份账单已覆盖这次签到。
            repeat = await self.read()
            self.assertEqual((repeat['skipped'], repeat['failed']), (1, []))
            self.assertFalse(repeat['meta']['stopped'].get('income_recorded'))
            self.assertEqual(self.sent, {'stopped': 2})
            publish.assert_not_called()
            toggle.assert_not_awaited()
            sign.assert_not_awaited()
        self.assertTrue(receipt['manual_disabled'])
        self.assertEqual(path.read_bytes(), before)
        self.assertTrue(accounts._checkin_block_reason(receipt))
        self.assertFalse((await self.read(True, path.name))['meta']['stopped'].get('income_recorded'))
        self.assertEqual(stats.credits_flow(7, 'cn')['total']['income'], 100)
        self.assertEqual(stats.credits_flow(7, 'global')['total']['income'], 0)
        self.assertEqual(db.count_checkin_logs(), 0)

    async def test_checkin_during_a_slow_bill_and_a_same_second_bill_still_need_one_lookup(self):
        self.now = accounts._today_start() + 3600
        self.write('slow')
        self.write('same')

        async def delayed(_):
            self.now += 1
            self.pool['accounts'].append(self.receipt('slow'))
            self.now += 1
            return True, 23, 'ok', []

        self.now -= 2
        with mock.patch.object(tencent, 'fetch_credits', side_effect=delayed):
            await self.read(filename='workbuddy-slow.json')
        await self.read(filename='workbuddy-same.json')
        self.pool['accounts'].append(self.receipt('same'))
        with mock.patch.object(tencent, 'fetch_credits', return_value=(True, 123, 'ok', [])) as fetch:
            await asyncio.gather(self.read(), self.read())
            credits.invalidate()
            await self.read()
            self.assertEqual(fetch.await_count, 2)
        self.assertEqual(stats.credits_flow(7, 'cn')['total']['income'], 200)

    async def test_new_package_counts_even_when_net_balance_is_flat_and_uid_has_another_bill(self):
        self.write('shared')
        self.now -= 1
        old = [{'at': self.now + 1, 'amount': 100}]
        with mock.patch.object(tencent, 'fetch_credits', return_value=(True, 100, 'ok', old)):
            await self.read()
        self.now += 1
        self.pool['accounts'] = [self.receipt('shared', credits=100)]
        other = credits._billing_scope({}, self.root / 'other')
        credits.record_balance('shared', '', 900, scope=other, checkin_through=self.now)
        new = [{'at': self.now + 86400, 'amount': 100, 'created': self.now}]
        with mock.patch.object(tencent, 'fetch_credits', return_value=(True, 100, 'ok', new)) as fetch:
            self.assertTrue((await self.read())['meta']['shared']['income_recorded'])
            credits.invalidate()
            await self.read()
            fetch.assert_awaited_once()
        self.assertEqual(stats.credits_flow(7, 'cn')['total']['income'], 100)

    async def test_manual_receipt_requires_a_current_supported_unblocked_account(self):
        for uid, changes in {
            'missing': {'checkin_at': None}, 'future': {'checkin_at': self.now + 1},
            'old': {'checkin_at': accounts._today_start() - 1}, 'other': {'checkin_scope': 'other'},
            'stale': {'refresh_succeeded_at': self.now},
            'paused': {'refresh_risk': {'paused': True}}, 'review': {'refresh_risk': {'needs_review': True}},
            'disabled': {'disabled': True}, 'revoked': {'disabled': True, 'disabled_reason': '401 token revoked'},
            'queue': {'manual_reason': creditqueue._PREFIX + '余额 99'},
            'expired': {}, 'renamed': {}, 'skip': {}, 'dead': {},
            'team': {'checkin_scope': wb2api.gateway_billing_scope('team', 'cn', 'test-enterprise')},
        }.items():
            path, raw = self.write(uid, disabled=uid == 'renamed', expired=uid == 'expired',
                                   enterprise='test-enterprise' if uid == 'team' else '')
            if uid == 'skip':
                path.write_text(json.dumps(dict(raw, skip_tasks=True)), encoding='utf-8')
            self.pool['accounts'].append(self.receipt(uid, **changes))
        db.set_setting(credits._SESSION_DEAD_KEY, {'dead': self.now})
        result = await self.read()
        self.assertEqual((result['total'], result['skipped'], result['failed']), (0, len(self.pool['accounts']), []))
        self.assertFalse(self.sent)
        self.assertFalse(credits.snapshot_entries()['accounts'])

    async def test_checkin_receipt_is_discarded_when_tasks_are_turned_off_while_waiting(self):
        path, raw = self.write('changed')
        self.pool['accounts'] = [self.receipt('changed')]

        def change(*_):
            path.write_text(json.dumps(dict(raw, skip_tasks=True)), encoding='utf-8')
            return ''

        with mock.patch.object(credits, '_credit_hold', side_effect=change):
            self.assertFalse((await self.read())['succeeded'])
        self.assertFalse(self.sent)

    async def test_manual_checkin_waits_after_failure_and_first_balance_only_sets_baseline(self):
        self.write('new')
        self.pool['accounts'] = [self.receipt('new', credits=5555)]
        self.pool['status_error'] = 'incomplete'
        self.assertEqual((await self.read())['skipped'], 1)
        self.assertFalse(self.sent)
        del self.pool['status_error']
        self.responses['new'] = httpx.Response(429, headers={'Retry-After': '120'})
        self.assertEqual(len((await self.read())['failed']), 1)
        self.responses.clear()
        self.now += 61
        await self.read()
        self.assertEqual(self.sent, {'new': 1})
        self.now += 60
        result = await self.read()
        self.assertEqual(result['credits']['new'], 23)
        self.assertFalse(result['meta']['new'].get('income_recorded'))
        self.assertEqual(self.sent, {'new': 2})
        self.assertEqual(stats.credits_flow(7, 'cn')['total']['income'], 0)

    async def test_auto_skip_and_recheck_only_when_requested(self):
        self.write('expired', expired=True)
        self.write('panel', disabled=True)
        for uid in ('manual', 'revoked', 'policy', 'marked', 'cooling', 'ok', 'paused', 'review'):
            self.write(uid)
        self.pool['accounts'] = [
            {'uid': 'manual', 'manual_disabled': True},
            {'uid': 'revoked', 'disabled': True, 'disabled_reason': '401 token revoked'},
            {'uid': 'policy', 'disabled': True, 'disabled_reason': 'account restricted by upstream (policy restriction)'},
            {'uid': 'cooling', 'cooling': True, 'cool_reason': '6004'},
            {'uid': 'paused', 'refresh_risk': {'until': self.now + 240}},
            {'uid': 'review', 'refresh_risk': {'needs_review': True}},
        ]
        wb2api._session_dead_cached(self.folder)  # 列表可能仍缓存着空集。
        db.set_setting(credits._SESSION_DEAD_KEY, {'marked': self.now})
        reply = await self.read()
        self.status.assert_awaited_once()
        self.assertEqual(self.sent, {'cooling': 1, 'ok': 1})
        self.assertEqual((reply['total'], reply['succeeded'], reply['skipped'], reply['failed']), (2, 2, 8, []))
        self.assertEqual(reply['meta']['policy']['auth_status'], 'account_restricted')
        self.assertIn('marked', credits.session_dead_uids())
        for uid in ('manual', 'marked', 'paused'):
            await self.read(True, f'workbuddy-{uid}.json')
        self.assertEqual(self.sent, {'cooling': 1, 'ok': 1, 'manual': 1, 'marked': 1})
        self.assertNotIn('marked', credits.session_dead_uids())

    async def test_one_remote_result_per_batch_and_cached_protection_when_disconnected(self):
        for uid in ('protected', 'ordinary'):
            self.write(uid)
        self.pool['accounts'] = [{'uid': 'protected', 'refresh_risk': {
            'until': self.now + 240, 'last_failure_at': self.now, 'failures': 1}}]
        await self.read()
        self.assertTrue(accountrisk.paused_cached('protected', self.folder))
        self.pool.update(connected=False, accounts=[])
        self.now += 61
        await self.read()
        self.assertEqual(self.status.await_count, 2)
        self.assertEqual(self.sent, {'ordinary': 2})
        self.assertTrue(accountrisk.paused_cached('protected', self.folder))

    async def test_shared_gateway_uses_own_group_status_and_skips_disabled_group(self):
        self.write('only')
        self.local.return_value = True
        group = {'id': 2, 'auth_dir': str(self.folder), 'enabled': False}
        with mock.patch.object(accounts, '_group', return_value=group), \
                mock.patch.object(grouppool, 'group_pool_status', return_value={
                    'accounts': [{'uid': 'only', 'manual_disabled': True}]}) as status:
            self.assertEqual((await self.read())['skipped'], 1)
            status.assert_not_called()
            group['enabled'] = True
            self.assertEqual((await self.read())['skipped'], 1)
            status.assert_called_once_with(group)
        self.status.assert_not_awaited()
        self.assertFalse(self.sent)

    async def test_simultaneous_pages_coalesce_success_and_rejection_until_next_confirmation(self):
        for uid in ('ok', 'gone', 'restricted'):
            self.write(uid)
        self.responses.update(
            gone=httpx.Response(401, json={'code': 12153, 'message': 'session dead'}),
            restricted=httpx.Response(403, json={'code': 11140, 'message': 'request illegal'}),
        )
        replies = await asyncio.gather(*(self.read() for _ in range(5)))
        self.assertTrue(all(r['credits']['ok'] == 23 for r in replies))
        self.assertEqual(self.sent, {'ok': 1, 'gone': 1, 'restricted': 1})
        self.assertFalse(credits.session_dead_uids())
        self.now += 61
        await self.read()
        self.assertEqual(credits.session_dead_uids(), {'gone'})
        self.now += 61
        reply = await self.read()
        self.assertEqual(self.sent, {'ok': 3, 'gone': 2, 'restricted': 1})
        self.assertEqual(reply['meta']['restricted']['auth_status'], 'account_restricted')
        self.responses.clear()
        await self.read(True)
        self.assertFalse(credits.session_dead_uids())
        self.assertEqual(self.sent, {'ok': 4, 'gone': 3, 'restricted': 2})
        self.assertFalse(credits._waits)

    async def test_retry_after_restricts_manual_and_automatic_queries_until_deadline(self):
        for key in ('personal', 'enterprise', 'plain'):
            self.write(key, enterprise='test-enterprise' if key == 'enterprise' else '')
        self.responses.update(
            personal=httpx.Response(429, headers={'Retry-After': '7200'}, text='private-error'),
            enterprise=httpx.Response(503, json={'code': 503, 'retry_after': 180}),
            plain=httpx.Response(429, json={'code': 429}),
        )
        await self.read()
        self.responses.clear()
        for force in (False, True):
            reply = await self.read(force)
            self.assertEqual(reply['succeeded'], 0)
            self.assertNotIn('private', repr((credits._waits, reply)))
        self.assertEqual(self.sent, {'personal': 1, 'enterprise': 1, 'plain': 1})
        self.now += 181
        await self.read(True)
        self.assertEqual(self.sent, {'personal': 1, 'enterprise': 2, 'plain': 2})
        self.now += 7200
        await self.read(True)
        self.assertEqual(self.sent['personal'], 2)

    async def test_wait_survives_restart_and_stays_private_and_session_scoped(self):
        self.write('private-user')
        self.responses['private-user'] = httpx.Response(429, headers={'Retry-After': '7200'}, text='private-error')
        await self.read()
        credits._waits.clear()
        self.responses.clear()
        # 另一连接能读到，且异地备份过滤掉本机等待。
        other = sqlite3.connect(str(config.DB_PATH))
        self.addCleanup(other.close)
        rows = other.execute("SELECT key,value FROM settings WHERE key GLOB 'credits-retry:*'").fetchall()
        self.assertEqual(len(rows), 1)
        self.assertRegex(rows[0][0], r'^credits-retry:[0-9a-f]{64}$')
        self.assertEqual(int(rows[0][1]), (self.now + 7200) * 1000)
        self.assertNotIn('private', repr(rows))
        self.assertFalse(pgsync._filter_rows('settings', ['key', 'value'], rows))
        self.now += 180
        await self.read(True)
        self.assertEqual(self.sent['private-user'], 1)
        self.write('private-user', stamp='rotated')
        self.assertEqual((await self.read())['succeeded'], 1)
        self.assertEqual(self.sent['private-user'], 2)

    async def test_durable_deadlines_do_not_shorten_or_grow_unbounded(self):
        keys = [credits._wait_setting('scope', uid, b'fake') for uid in ('one', 'two')]
        with mock.patch.object(credits, '_WAIT_LIMIT', 1):
            await asyncio.to_thread(credits._save_wait, keys[0], self.now + 120)
            await asyncio.to_thread(credits._save_wait, keys[0], self.now + 40)
            self.assertEqual(db.get_setting(keys[0]), (self.now + 120) * 1000)
            await asyncio.to_thread(credits._save_wait, keys[0], self.now + 180)
            with self.assertLogs(credits.__name__, 'WARNING'):
                await asyncio.to_thread(credits._save_wait, keys[1], self.now + 160)
            self.assertEqual(db.get_setting(keys[0]), (self.now + 180) * 1000)
            self.assertIsNone(db.get_setting(keys[1]))
            self.now += 181
            await asyncio.to_thread(credits._save_wait, keys[1], self.now + 90000)
            self.assertIsNone(db.get_setting(keys[1]))
            await asyncio.to_thread(credits._save_wait, keys[1], self.now + 300)
            self.assertIsNone(db.get_setting(keys[0]))
            self.assertEqual(db.get_setting(keys[1]), (self.now + 300) * 1000)

    async def test_account_change_while_waiting_for_local_check_skips_old_credentials(self):
        self.write('held')

        def rewrite(*args):
            self.write('held', stamp='new')
            return ''

        with mock.patch.object(credits, '_credit_hold', side_effect=rewrite):
            self.assertEqual((await self.read())['succeeded'], 0)
        self.assertFalse(self.sent)
        self.assertFalse(credits._pending_checks)
        self.assertEqual((await self.read())['succeeded'], 1)

    async def test_shared_refresh_wait_preserves_record_and_does_not_cross_credentials(self):
        for kind in ('gateway', 'throttle', 'pending', 'unsaved'):
            path, raw = self.write(kind)
            with refresh_lock(path):
                opts = {} if kind == 'unsaved' else {'wait': 240, 'step': 60 if kind == 'gateway' else 0}
                RefreshWait(path).write(renew._account_payload(raw, self.folder), kind, **opts)
        before = {p: p.read_bytes() for p in self.folder.glob('*.wait')}
        self.assertEqual(len(before), 4)
        await self.read()
        await self.read(True)
        self.assertFalse(self.sent)
        self.assertEqual(before, {p: p.read_bytes() for p in self.folder.glob('*.wait')})
        self.write('unsaved', stamp='new')
        await self.read()
        self.assertEqual(self.sent, {'unsaved': 1})
        self.now += 241
        await self.read()
        self.assertEqual(set(self.sent), {'pending', 'gateway', 'throttle', 'unsaved'})

    async def test_cached_expiry_ranking_requires_matching_session_and_group_without_probing(self):
        path, raw = self.write('rank')
        parsed = grouppool._parse_group_account(path, raw)
        self.assertIsNotNone(parsed)
        amount = [{'at': self.now + 1800, 'amount': 7}]
        with mock.patch.object(tencent, 'fetch_credits', return_value=(True, 10, 'ok', amount)) as fetch:
            await self.read()
            with mock.patch.object(wb2api, 'read_account_file_any', side_effect=AssertionError('disk')):
                hit = credits.cached_expiring_credits(parsed)
                self.assertEqual(hit, (10, amount))
                hit[1][0]['amount'] = 999
                self.assertEqual(credits.cached_expiring_credits(parsed)[1][0]['amount'], 7)
                for override in ({'file': 'another.json'}, {'refresh_token': 'rotated'},
                                 {'_risk_auth_dir': str(self.root)}, {'enterprise_id': 'another'},
                                 {'disabled': True}, {'is_expired': True}, {'access_token': 'another'},
                                 {'needs_relogin': True}, {'refresh_succeeded_at': self.now}):
                    self.assertIsNone(credits.cached_expiring_credits({**parsed, **override}))
                self.now += 61
                self.assertIsNone(credits.cached_expiring_credits(parsed))
            fetch.assert_awaited_once()
