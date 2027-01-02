"""#641 实测缓存命中保护。只使用临时目录、合成账号和 MockTransport。"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from fastapi import FastAPI
import httpx

from server import config, db, security, upstreamsvc
from server.routers import cacheguard as routes
from server.services import accountcache, accountrouting, cacheguard, egress, grouppool, pgsync


class CacheGuardTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.multiple(
            config, AUTH_DIR=self.root / 'default', DATA_DIR=self.root,
            DB_PATH=self.root / 'manager.db', USERS_FILE=self.root / 'users.json',
            UPSTREAM_CONFIG=self.root / 'config.json', HTTP_PROXY='',
            WB2API_BASE='http://127.0.0.1:9763', upstream_api_key=lambda: 'test-admin'))
        self.enterContext(mock.patch.object(db, '_conn', None))
        self.addCleanup(lambda: db._conn and db._conn.close())
        self.enterContext(mock.patch.object(accountcache, '_cache', {}))
        self.enterContext(mock.patch.object(grouppool, '_runtime_by_group', {}))
        self.enterContext(mock.patch.object(grouppool, '_sticky_by_group', {}))
        self.group, self.other = self.group_at('first'), self.group_at('other')
        self.app = FastAPI()
        self.app.include_router(routes.router)
        self.role = 'admin'
        self.app.dependency_overrides[security.current_user] = lambda: {'username': 'test', 'role': self.role}
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://panel.test'))
        self.endpoint = '/api/cache-guard'
        self.params = {'upstream_id': self.group['id']}
        self.url = f'{self.endpoint}?upstream_id={self.group["id"]}'
        self.calls = []
        self.usage = dict(prompt_cache_hit_tokens=20, prompt_cache_miss_tokens=1980)
        self.sse = self.response(self.usage)
        self.policy = dict(cacheguard.DEFAULT, enabled=True, consecutive=2)
        self.no_network = self.enterContext(mock.patch.object(config, 'http_client',
            side_effect=AssertionError('no network')))

    def add_account(self, path: Path, uid='same-uid-01', name='a'):
        (path / f'workbuddy-{name}.json').write_text(json.dumps({
            'account': {'uid': uid, 'nickname': 'same nickname'},
            'auth': {'accessToken': 'test-access', 'refreshToken': 'test-refresh',
                     'realm': 'cn', 'expiresAt': 4102444800},
        }), encoding='utf8')

    def group_at(self, name):
        directory = self.root / name
        directory.mkdir()
        self.add_account(directory)
        return upstreamsvc.create_upstream(name, config.WB2API_BASE, auth_dir=str(directory))

    def account(self, group=None):
        return grouppool._load_group_accounts(Path((group or self.group)['auth_dir']))[0]

    async def enable(self, **changes):
        status = (await self.client.get(self.url)).json()
        result = await self.client.put(self.url, json={
            'scope': status['scope'], 'policy': {**self.policy, **changes}})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()['mode'], 'local')
        return result.json()

    @staticmethod
    def response(usage):
        event = dict(choices=[dict(delta={'content': 'hello'}, finish_reason='stop')], usage=usage)
        return ('data: ' + json.dumps(event) + '\n\ndata: [DONE]\n\n').encode()

    async def chat(self, *, stream=False, group=None, expected=200):
        def dispatch(request):
            self.calls.append(request.url.path)
            return httpx.Response(200, headers={'content-type': 'text/event-stream'}, content=self.sse)

        async def local_client(*_args, **_kwargs):
            return httpx.AsyncClient(transport=httpx.MockTransport(dispatch))

        client = grouppool.GroupPoolClient(group or self.group)
        body = {'model': 'm', 'messages': [{'role': 'user', 'content': 'hi'}]}
        with mock.patch.object(client, '_open_account_client', side_effect=local_client):
            resp = await client._handle_chat(body, {}, want_stream=stream)
            try:
                self.assertEqual(resp.status_code, expected, resp.text)
                if stream and expected == 200:
                    self.assertEqual(b''.join([b async for b in resp.aiter_bytes()]), self.sse)
                if expected == 503:
                    self.assertIn('paused', resp.text)
                    self.assertNotIn('same-uid', resp.text)
            finally:
                await resp.aclose()

    async def test_disabled_default_evidence_and_review(self):
        status = (await self.client.get(self.url)).json()
        self.assertEqual(status['policy'], cacheguard.DEFAULT)
        for _ in range(3):
            await self.chat()
        self.assertEqual(db.query_one('SELECT local_cache_guard FROM upstreams WHERE id=?',
                                     (self.group['id'],))[0], '{}')
        await self.enable()
        await self.chat()
        await self.chat(group=self.other)
        await self.chat(stream=True)
        status = (await self.client.get(self.url)).json()
        row, = status['accounts']
        self.assertEqual((row['streak'], row['hit'], row['miss'], row['uid']), (2, 20, 1980, 'same-uid-01'))
        self.assertNotIn('test-access', json.dumps(status))
        self.assertNotIn('test-refresh', str(db.query_one('SELECT local_cache_guard FROM upstreams')[0]))
        self.assertTrue(grouppool.group_pool_status(self.group)['accounts'][0]['cache_guard_paused'])
        self.assertEqual(grouppool.group_pool_status(self.other)['healthy'], 1)
        await self.chat(expected=503)
        self.assertEqual(len(self.calls), 6, 'trigger request must not be replayed')
        await self.enable(enabled=False)
        grouppool.reset_state()
        await self.chat(expected=503)
        review = {'scope': status['scope'], 'pause_id': row['pause_id']}
        resume = self.endpoint + '/resume'
        self.assertEqual((await self.client.post(resume, params={'upstream_id': self.other['id']},
                                                 json=review)).status_code, 409)
        self.assertEqual((await self.client.post(resume, params=self.params, json=review)).status_code, 200)
        self.assertEqual((await self.client.post(resume, params=self.params, json=review)).status_code, 409)
        await self.chat()
        self.no_network.assert_not_called()

    async def test_fixed_account_keeps_slot(self):
        self.group = upstreamsvc.update_upstream(self.group['id'], {'local_single_account': True})
        await self.enable()
        await self.chat(stream=True)
        self.add_account(Path(self.group['auth_dir']), 'same-uid-02', 'b')
        await self.chat()
        await self.chat(expected=503)
        self.assertEqual(len(self.calls), 2)
        status = grouppool.group_pool_status(self.group)
        self.assertEqual(status['single_account']['cn']['state'], 'paused')
        self.assertEqual(status['healthy'], 1)
        upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.group = upstreamsvc.get_upstream(self.group['id'])
        await self.chat()
        self.assertEqual(len(self.calls), 3)
        rows = (await self.client.get(self.url)).json()['accounts']
        self.assertEqual([(r['uid'], r['streak']) for r in rows], [('same-uid-01', 2), ('same-uid-02', 1)])

    async def test_paused_top_tier_cannot_fall_through_fail_closed(self):
        await self.enable()
        await self.chat()
        await self.chat(stream=True)
        directory = Path(self.group['auth_dir'])
        self.add_account(directory, 'same-uid-02', 'b')
        backup = directory / 'workbuddy-b.json'
        backup.write_text(json.dumps({**json.loads(backup.read_text()), 'priority': -20}))
        policy = accountrouting.Policy('priority_fill', False, 0, 'fail_closed')
        with mock.patch.object(accountrouting, 'load_policy', return_value=policy):
            await self.chat(expected=503)
            client = grouppool.GroupPoolClient(self.group)
            for realm in ('cn', ''):
                resp = await client._handle_tool_search({'query': 'test', 'realm': realm})
                self.assertEqual(resp.status_code, 503)
                self.assertIn('paused', resp.text)
        self.no_network.assert_not_called()
        self.assertEqual(len(self.calls), 2)

    async def test_pause_while_waiting_for_exit_slot_prevents_dispatch(self):
        await self.enable()
        self.observe(self.usage).complete(True)
        queued = asyncio.Event()
        release = asyncio.Event()
        acquire = egress.limiter.acquire

        async def wait_for_slot(**kwargs):
            queued.set()
            await release.wait()
            return await acquire(**kwargs)

        def dispatch(request):
            self.fail('a paused account reached the network')

        self.no_network.side_effect = lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(dispatch))
        client = grouppool.GroupPoolClient(self.group)
        with mock.patch.object(egress.limiter, 'acquire', side_effect=wait_for_slot):
            task = asyncio.create_task(client._handle_chat({'model': 'm'}, {}, want_stream=True))
            try:
                await asyncio.wait_for(queued.wait(), 3)
                self.observe(self.usage).complete(True)
            finally:
                release.set()
            response = await asyncio.wait_for(task, 3)
        self.assertEqual(response.status_code, 503)
        self.assertIn('paused', response.text)
        self.assertEqual(grouppool._runtime_for(grouppool._group_key(self.group), 'same-uid-01').in_flight, 0)

    def observe(self, usage, *, account=None):
        current = cacheguard.read(self.group)
        sample = current.start(account or self.account())
        sample.frame({'usage': usage})
        return sample

    async def test_no_partial_or_inferred_samples(self):
        await self.enable(min_tokens=1000)
        for hit, miss in [(None, 1000), (0, None), (0, 0), ('1', 9999), (True, 9999), (-1, 9999),
                          (1.1, 9999), (0, 999), (15, 985), (0, 10**12)]:
            self.observe(self.usage).complete(True)
            self.observe(dict(prompt_cache_hit_tokens=hit, prompt_cache_miss_tokens=miss,
                              prompt_tokens=10000)).complete(True)
            self.assertFalse(cacheguard.read(self.group).records, (hit, miss))
        self.observe(self.usage).complete(False)
        self.assertFalse(cacheguard.read(self.group).records)
        self.sse = (b'data: {"usage":{"prompt_cache_hit_tokens":1}}\n\n'
                    b'data: {"usage":{"prompt_cache_miss_tokens":9999}}\n\ndata: [DONE]\n\n')
        await self.chat()
        await self.chat(stream=True)
        self.assertFalse(cacheguard.read(self.group).records)
        self.sse = self.response(dict(prompt_cache_hit_tokens=14, prompt_cache_miss_tokens=986))
        await self.chat(stream=True)
        self.sse = self.response(dict(prompt_cache_hit_tokens=0, prompt_cache_miss_tokens=1000))
        await self.chat()
        self.assertTrue(cacheguard.read(self.group).paused(self.account()))

    async def test_concurrent_receipts_reviews_and_rebinding(self):
        original = await self.enable()
        pending = self.observe(self.usage)
        await self.enable(min_tokens=1)
        pending.complete(True)
        self.assertFalse(cacheguard.read(self.group).records)
        stale = self.observe(self.usage)
        samples = [self.observe(self.usage) for _ in range(8)]
        await asyncio.gather(*(asyncio.to_thread(obs.complete, True) for obs in samples))
        state = cacheguard.read(self.group)
        record, = state.records.values()
        self.assertEqual(record['streak'], 2)
        self.assertFalse(state.paused({**self.account(), 'realm': 'global', '_stored_realm': 'global'}))
        self.assertFalse(state.paused({**self.account(), 'enterprise_id': 'another'}))
        cacheguard.manage(self.group, pause_id=record['pause_id'])
        stale.complete(True)
        self.assertFalse(cacheguard.read(self.group).records)
        current = self.observe(self.usage)
        upstreamsvc.update_upstream(self.group['id'], {'name': 'renamed'})
        current.complete(True)
        self.assertEqual(len(cacheguard.read(self.group).records), 1)
        rebound = upstreamsvc.update_upstream(self.group['id'], {'auth_dir': self.other['auth_dir']})
        self.assertEqual(cacheguard.read(rebound).policy, cacheguard.DEFAULT)
        self.assertEqual((await self.client.put(self.url, json={'scope': original['scope'],
                               'policy': self.policy})).status_code, 409)
        self.assertNotIn('local_cache_guard', rebound)

    async def test_permissions_and_validation(self):
        self.role = 'viewer'
        for method, path in [('GET', self.endpoint), ('PUT', self.endpoint), ('POST', self.endpoint + '/resume')]:
            self.assertEqual((await self.client.request(method, path, params=self.params, json={})).status_code, 403)
        self.role = 'admin'
        self.assertEqual((await self.client.get(self.endpoint)).status_code, 422)
        initial = (await self.client.get(self.url)).json()
        for change in [dict(enabled=1), dict(threshold=-1), dict(threshold=100), dict(consecutive=1),
                       dict(consecutive=True), dict(min_tokens=1.5), dict(min_tokens=0), dict(extra='x')]:
            result = await self.client.put(self.url, json={'scope': initial['scope'], 'policy': {**self.policy, **change}})
            self.assertEqual(result.status_code, 400, change)
        shared = upstreamsvc.create_upstream('shared', config.WB2API_BASE)
        external = upstreamsvc.create_upstream('elsewhere', 'https://external.invalid')
        for g, error in [(shared, 'shared_pool'), (external, 'external_pool')]:
            result = await self.client.get(self.endpoint, params={'upstream_id': g['id']})
            self.assertEqual(result.json()['detail'], error)
        self.no_network.assert_not_called()

    async def test_default_gateway_auth_and_response_filtering(self):
        seen = []
        def gateway(request):
            self.assertEqual(request.headers.get('authorization'), 'Bearer test-admin')
            self.assertEqual(request.url.host, '127.0.0.1')
            seen.append((request.method, request.url.path))
            if len(seen) == 1:
                return httpx.Response(404, text='server detail')
            data = dict(policy=self.policy, accounts=[dict(uid='u', nickname='n', realm='cn', hit=1, miss=999,
                        at=123, streak=1, secret='hidden')], secret='hidden')
            return httpx.Response(200, json=data)

        self.no_network.side_effect = lambda *_a, **_kw: httpx.AsyncClient(transport=httpx.MockTransport(gateway))
        url = self.endpoint + '?upstream_id=0'
        unsupported = await self.client.get(url)
        self.assertEqual(unsupported.json()['detail'], 'gateway_unsupported')
        state = (await self.client.get(url)).json()
        self.assertNotIn('hidden', json.dumps(state))
        self.assertEqual(state['mode'], 'gateway')
        saved = await self.client.put(url, json={'scope': state['scope'], 'policy': self.policy})
        self.assertEqual(saved.status_code, 200)
        self.assertEqual(seen[-1], ('PUT', '/admin/cache-guard'))

    async def test_old_database_and_old_pg_rows_are_off(self):
        conn = db.connect()
        conn.execute('ALTER TABLE upstreams DROP COLUMN local_cache_guard')
        conn.commit()
        conn.close()
        db._conn = None
        self.assertEqual(cacheguard.read(self.group).policy, cacheguard.DEFAULT)
        conn = db.connect()
        sink = pgsync._SqliteSink(conn)
        keys = ['name', 'base_url', 'created_at', 'updated_at']
        self.assertIn('local_cache_guard', sink.accepts('upstreams', [*keys, 'local_cache_guard']))
        sink.write('upstreams', keys, [('old', config.WB2API_BASE, 1, 1)])
        conn.commit()
        self.assertEqual(db.query_one("SELECT local_cache_guard FROM upstreams WHERE name='old'")[0], '{}')
