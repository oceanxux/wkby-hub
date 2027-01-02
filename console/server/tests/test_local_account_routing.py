"""同址分组的账号路由契约，复用隔离目录、临时 SQLite 和模拟腾讯传输。"""
from __future__ import annotations

import json
import time
import unittest
from unittest import mock

import httpx

from server import config, upstreamsvc
from server.services import accountrouting, grouppool, spendguard, tencent, wb2api
from server.tests.test_local_single_account import SingleGroupFixture


class LocalRoutingTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    A, B = 'aaa-long-uid', 'bbb-long-uid'

    def setUp(self):
        super().setUp()
        self.cfg = self.root / 'upstream.json'
        self.enterContext(mock.patch.object(config, 'UPSTREAM_CONFIG', self.cfg))
        self.enterContext(mock.patch.object(grouppool, '_round_robin', accountrouting.RoundRobin()))
        self.set_single(False)

    def set_single(self, enabled):
        self.group = upstreamsvc.update_upstream(self.group['id'], {'local_single_account': enabled})
        self.client = grouppool.GroupPoolClient(self.group)

    def prioritize(self, path, priority):
        wb2api.set_account_priority(path.name, priority, self.directory)

    async def test_demote_sticky_binding_and_restore_highest_eligible_tier(self):
        self.assertEqual((await self.chat()).status_code, 200)
        self.prioritize(self.b, 10)
        self.assertEqual((await self.chat()).status_code, 200)
        high = grouppool._runtime_for(self.gkey, self.B)
        for field, blocked in (
            ('cool_until', time.time() + 3600), ('disabled', True), ('manual_disabled', True),
            ('in_flight', 2), ('model_blocks', {'m': (time.time() + 3600, 'blocked')}),
        ):
            with self.subTest(field=field), mock.patch.object(high, field, blocked):
                self.assertEqual((await self.chat()).status_code, 200)
                self.assertEqual(self.calls[-1], self.A)
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.A, self.B] + [self.A] * 5 + [self.B])
        self.assertEqual({row['uid']: row['priority'] for row in self.status()['accounts']},
                         {self.A: 0, self.B: 10})

    async def test_fail_closed_scopes_full_configured_tier_to_requested_realm(self):
        self.prioritize(self.a, -20)
        self.prioritize(self.b, -10)
        self.prioritize(self.put('global-uid', zone='global'), 1000)
        config.save_account_routing_config({'failover': 'fail_closed'})
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.B])
        grouppool._runtime_for(self.gkey, self.B).cool_until = time.time() + 600
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual((await self.client.post('/v1/tools/search', json={'realm': 'cn'})).status_code, 503)
        with mock.patch.object(tencent, 'fetch_models') as fetch:
            self.assertEqual((await self.client.get('/v1/models', realm='cn')).status_code, 503)
            fetch.assert_not_awaited()
        self.assertEqual(self.calls, [self.B])
        config.save_account_routing_config({'failover': 'tier_fallback'})
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls[-1], self.A)

    async def test_hot_policy_uses_model_scoped_round_robin_and_rolling_affinity(self):
        self.cfg.write_text('{"account_routing":{"strategy":"round_robin","affinity_ttl_seconds":5}}')
        for _ in range(2):
            self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls, [self.A, self.A])
        sticky = grouppool._sticky_by_group[self.gkey]
        sticky['cn', 'conv:1'] = (self.A, time.time() - 6)
        self.assertEqual((await self.chat()).status_code, 200)
        self.assertEqual(self.calls[-1], self.B)
        config.save_account_routing_config({'affinity': False})
        for model in ('m', 'another', 'm', 'another'):
            self.assertEqual((await self.chat(model)).status_code, 200)
        self.assertEqual(self.calls[-4:], [self.A, self.A, self.B, self.B])
        self.assertEqual(sticky['cn', 'conv:1'][0], self.B)
        config.save_account_routing_config({'affinity': True, 'affinity_ttl_seconds': 0})
        for _ in range(2):
            await self.chat()
        self.assertEqual(self.calls[-2:], [self.A, self.B])
        config.save_account_routing_config({'strategy': 'priority_fill'})
        for _ in range(3):
            await self.chat()
        self.assertEqual(self.calls[-3:], [self.A] * 3)
        self.cfg.write_text('{"account_routing":{"strategy":"invalid"}}')
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual(len(self.calls), 12)

    async def test_search_and_catalogue_use_same_tier(self):
        self.prioritize(self.b, 40)
        r = await self.client.post('/v1/tools/search', json={'query': 'test'})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(self.calls, [self.B])
        with mock.patch.object(tencent, 'fetch_models', return_value=(True, [{'id': 'test'}])) as fetch:
            self.assertEqual((await self.client.get('/v1/models')).status_code, 200)
            self.assertEqual(fetch.await_args.args[0]['uid'], self.B)

    async def test_fixed_owner_does_not_change_implicitly_when_its_tier_is_demoted(self):
        self.set_single(True)
        self.prioritize(self.b, 10)
        self.assertEqual((await self.chat()).status_code, 200)
        original = self.raw()
        self.prioritize(self.a, 20)
        self.assertEqual((await self.chat()).status_code, 200)
        config.save_account_routing_config({'failover': 'fail_closed'})
        self.assertEqual((await self.chat()).status_code, 503)
        self.assertEqual(self.status()['single_account']['cn']['state'], 'unavailable')
        self.assertEqual(self.raw(), original)
        self.assertEqual(self.calls, [self.B, self.B])

    async def test_priority_never_replays_a_refusal_on_a_backup(self):
        self.prioritize(self.b, 10)
        for status, code in ((401, 12153), (403, 11140), (429, 429)):
            async def refuse(_request):
                return httpx.Response(status, json={'code': code}, headers={'retry-after': '120'})

            self.behavior = refuse
            grouppool.reset_state()
            self.calls.clear()
            with self.subTest(status=status):
                self.assertGreaterEqual((await self.chat()).status_code, 400)
                self.assertEqual(self.calls, [self.B])

    async def test_reserve_guard_precedes_dispatch_and_preflight_refusal_stops_fallback(self):
        self.prioritize(self.b, 10)
        wb2api.set_account_credit_reserve(self.b.name, 20, self.directory)
        config.save_account_routing_config({'failover': 'fail_closed'})
        with (mock.patch.object(tencent, 'fetch_credits', return_value=(True, 10, 'ok', [])),
              mock.patch.object(spendguard, '_confirmed_free', return_value=False) as free):
            r = await self.chat()
            self.assertEqual(r.json()['error']['code'], 'credit_reserve')
            free.assert_awaited_once()
            self.assertFalse(self.calls)
        config.save_account_routing_config({'failover': 'tier_fallback'})

        async def denied(auth):
            auth['_spend_check'].observe(httpx.Response(429, headers={'retry-after': '60'}, json={'code': 429}))
            return False, None, 'limited', []

        with mock.patch.object(tencent, 'fetch_credits', side_effect=denied) as check:
            r = await self.chat()
            self.assertEqual(r.status_code, 429)
            check.assert_awaited_once()
        self.assertFalse(self.calls)
