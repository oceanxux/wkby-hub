"""模型中心的登录、回退和重试。只写临时账号，所有 HTTP 请求由本地合成回执处理。"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock

import httpx

from server import config
from server.routers import models
from server.services import accountrisk, modelcatalog, realm, tencent, wb2api


class CatalogRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.auths = root / 'auths'
        self.auths.mkdir()
        self.enterContext(mock.patch.multiple(
            config, AUTH_DIR=self.auths, UPSTREAM_CONFIG=root / 'config.json',
            WB2API_BASE='https://gateway.invalid', WB2API_KEY='synthetic-key'))
        self.enterContext(mock.patch.object(realm, 'global_enabled', return_value=True))
        self.enterContext(mock.patch.object(tencent, 'chat_base', return_value='https://provider.invalid'))
        self.dead = self.enterContext(mock.patch.object(wb2api, '_session_dead_cached', return_value=set()))
        self.enterContext(mock.patch.object(accountrisk, 'paused_cached', return_value=False))
        self.requests = []
        self.gateway = httpx.Response(200, json={'data': []})
        self.provider = httpx.Response(200, json={'code': 0, 'data': {'models': [{'id': 'chat'}]}})
        self.v3 = None
        self.enterContext(mock.patch.object(
            config, 'http_client',
            side_effect=lambda *_, **kw: httpx.AsyncClient(transport=httpx.MockTransport(self.respond))))
        self.enterContext(mock.patch.object(config, 'account_proxy', return_value=None))
        modelcatalog.invalidate()
        self.addCleanup(modelcatalog.invalidate)

    def respond(self, request):
        self.requests.append(request)
        if request.url.host == 'gateway.invalid':
            result = self.gateway
        elif request.url.path == '/v3/config' and self.v3 is not None:
            result = self.v3
        else:
            result = self.provider
        if isinstance(result, Exception):
            raise result
        return result

    def login(self, uid='test', lifetime=900):
        name, _ = tencent.write_auth_file({
            'uid': uid, 'realm': 'cn', 'nickname': 'Sample', 'access_token': 'local-' + uid,
            'domain': 'codebuddy.cn', 'expires_at': int(time.time()) + lifetime,
        })
        return name

    async def catalog(self, force=False, role='admin'):
        return await models.model_catalog('cn', force, {'role': role})

    async def test_empty_gateway_then_first_login_and_disable_invalidate_cached_results(self):
        failure = await self.catalog()
        self.assertEqual((failure['source'], failure['models']), ('none', []))
        self.assertIn('默认分组', failure['errors'][0])
        self.assertIn('空列表', failure['errors'][1])
        self.assertTrue((await self.catalog())['cached'])
        self.assertEqual(len(self.requests), 1)
        name = self.login()
        first = await self.catalog()
        self.assertEqual((first['source'], first['cached']), ('tencent', False))
        self.assertEqual(first['summary']['chat'], 1)
        self.assertTrue(first['builtin_media'])
        self.assertNotIn('local-test', json.dumps(first))
        self.assertCountEqual([r.url.path for r in self.requests[1:]],
                              ['/console/enterprises/personal/models', '/v3/config'])
        for req in self.requests[1:]:
            self.assertEqual(req.headers.get('authorization'), 'Bearer local-test')
            for key, value in realm.device_fingerprint_headers('test').items():
                self.assertEqual(req.headers.get(key), value)
        self.assertTrue((await self.catalog())['cached'])
        wb2api.set_account_disabled(name, True)
        self.assertIsNone(modelcatalog.cached_ids('cn'))
        self.assertEqual((await self.catalog())['source'], 'none')
        self.assertEqual(len(self.requests), 3, '停用后不再请求原账号或网关')

    async def test_relogin_replaces_expired_account_fallback_without_waiting_for_ttl(self):
        self.login(lifetime=-300)
        self.gateway = httpx.Response(200, json={'data': [{'id': 'cn:gateway-only'}]})
        fallback = await self.catalog()
        self.assertEqual(fallback['source'], 'upstream')
        self.assertIn('过期', fallback['errors'][0])
        self.login()
        direct = await self.catalog()
        self.assertEqual((direct['source'], direct['errors']), ('tencent', []))
        self.assertNotIn('gateway-only', json.dumps(direct))

    async def test_only_actual_online_queries_count_towards_the_three_account_limit(self):
        for n in range(7):
            self.login(str(n), lifetime=900 - n * 30)
        self.dead.return_value = {'0', '1', '2'}
        self.assertEqual((await self.catalog())['source'], 'tencent')
        self.assertEqual([r.headers['authorization'] for r in self.requests], ['Bearer local-3'] * 2)
        self.requests.clear()
        self.provider = httpx.Response(500)
        self.assertEqual((await self.catalog(force=True))['source'], 'none')
        attempts = [r.headers['authorization'] for r in self.requests if r.url.host == 'provider.invalid']
        self.assertEqual(attempts, ['Bearer local-3'] * 2 + ['Bearer local-4'] * 2 + ['Bearer local-5'] * 2)

    async def test_admin_retry_recovers_after_gateway_outage_while_viewers_observe_cache(self):
        self.gateway = httpx.ConnectError('private-address-with-secret')
        first = await self.catalog()
        self.assertIn('无法连接', first['errors'][-1])
        self.assertNotIn('secret', str(first))
        self.gateway = httpx.Response(200, json=[{'id': 'cn:here'}, {'id': 'global:elsewhere'}])
        viewer = await self.catalog(force=True, role='viewer')
        self.assertEqual((viewer['source'], viewer['cached']), ('none', True))
        self.assertEqual(len(self.requests), 1)
        recovered = await self.catalog(force=True)
        self.assertEqual(recovered['source'], 'upstream')
        self.assertEqual(recovered['models'][0]['id'], 'here')
        self.assertNotIn('elsewhere', json.dumps(recovered))

    async def test_malformed_empty_or_denied_gateway_has_no_synthetic_models_or_raw_errors(self):
        for response, message in (
                (httpx.Response(401, text='secret'), 'API 密钥'),
                (httpx.Response(200, html='<h1>secret</h1>'), '格式异常'),
                (httpx.Response(200, json={'error': 'secret', 'data': [{'id': 'fake'}]}), '格式异常'),
                (httpx.Response(200, json={'code': 403, 'data': [{'id': 'fake'}]}), '格式异常'),
                (httpx.Response(200, json={'data': None}), '格式异常'),
                (httpx.Response(200, json={'data': []}), '空列表'),
                (httpx.Response(200, json={'data': [None, {'id': 'global:other'}]}), '当前版本')):
            with self.subTest(message=message):
                self.gateway = response
                result = await self.catalog(force=True)
                self.assertEqual((result['source'], result['models']), ('none', []))
                self.assertIn(message, result['errors'][-1])
                self.assertNotIn('secret', str(result))

    async def test_bad_gateway_metadata_does_not_discard_a_valid_model(self):
        self.gateway = httpx.Response(200, json={'data': [
            {'id': ' cn: valid ', 'reasoning_supported_efforts': 123, 'name': {'label': 'bad'},
             'tags': 3, 'context_length': 'N/A', 'max_output_tokens': '8000', 'image_input_sources': 1},
        ]})
        result = await self.catalog()
        self.assertEqual(result['source'], 'upstream')
        item = result['models'][0]
        self.assertEqual((item['id'], item['name'], item['efforts'], item['tags']), ('valid', '', [], []))
        self.assertEqual((item['context_length'], item['max_output_tokens']), (0, 8000))

    async def test_missing_or_unreadable_v3_is_partial_and_never_authoritative(self):
        self.login()
        for response in (httpx.Response(200, json={'code': 0, 'data': {'models': None}}),
                         httpx.Response(200, json={'code': 0, 'data': []}),
                         httpx.ConnectError('private route and secret')):
            with self.subTest(response=response):
                self.v3 = response
                result = await self.catalog(force=True)
                self.assertTrue(result['partial'])
                self.assertEqual(result['source'], 'tencent')
                self.assertIn('/v3/config', str(result['errors']))
                self.assertNotIn('secret', str(result))
                self.assertIsNone(await modelcatalog.authoritative_models('cn'))
        self.v3 = None
        self.provider = httpx.Response(200, json={'code': 0, 'data': [None, 4, {'error': 'secret'}]})
        failed = await self.catalog(force=True)
        self.assertEqual((failed['source'], failed['models']), ('none', []))
        self.assertNotIn('secret', str(failed))

    async def test_provider_wait_survives_directory_changes_and_is_reported_as_remaining_seconds(self):
        now = int(time.time())
        self.login()
        good = self.provider
        self.provider = httpx.Response(429, headers={'Retry-After': '150'}, json={'error': 'secret'})
        with mock.patch.object(modelcatalog.time, 'time', return_value=now) as clock:
            denied = await self.catalog()
            self.assertEqual((denied['source'], denied['retry_after']), ('none', 150))
            self.assertNotIn('secret', str(denied))
            self.provider = good
            self.login('new')
            clock.return_value += 90
            waiting = await self.catalog(force=True)
            self.assertEqual((waiting['source'], waiting['retry_after']), ('none', 60))
            self.assertEqual(len(self.requests), 2)
            clock.return_value += 60
            self.assertEqual((await self.catalog(force=True))['source'], 'tencent')

    async def test_gateway_retry_after_does_not_block_recovery_once_wait_is_over(self):
        self.gateway = httpx.Response(503, headers={'Retry-After': '120'}, text='secret')
        with mock.patch.object(modelcatalog.time, 'time', return_value=time.time()) as clock:
            first = await self.catalog()
            self.assertIn('503', first['errors'][-1])
            self.assertNotIn('secret', str(first))
            self.gateway = httpx.Response(200, json={'data': [{'id': 'cn:valid'}]})
            clock.return_value += 80
            self.assertEqual((await self.catalog(force=True))['retry_after'], 40)
            self.assertEqual(len(self.requests), 1)
            clock.return_value += 40
            self.assertEqual((await self.catalog(force=True))['source'], 'upstream')
