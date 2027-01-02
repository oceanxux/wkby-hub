"""同址分组通过真实出口选择器、临时账号和 MockTransport 验证请求不被重放。"""
from __future__ import annotations

import asyncio
import json
import unittest
from unittest import mock

import httpx

from server import config, db, upstreamsvc
from server.services import egress, grouppool
from server.tests.test_local_single_account import SingleGroupFixture


class _Interrupted(httpx.AsyncByteStream):
    def __init__(self, first=b''):
        self.first = first
        self.closed = False

    async def __aiter__(self):
        if self.first:
            yield self.first
        raise httpx.ReadTimeout('private-marker')

    async def aclose(self):
        self.closed = True


class LocalGroupEgressTest(SingleGroupFixture, unittest.IsolatedAsyncioTestCase):
    A, B = 'aaa-long-uid', 'bbb-long-uid'
    PROXY = 'http://user:private-marker@proxy.invalid:8123'

    def setUp(self):
        super().setUp()
        self.group = upstreamsvc.update_upstream(self.group['id'], {'local_single_account': False})
        self.client = grouppool.GroupPoolClient(self.group)
        cfg = self.root / 'config.json'
        cfg.write_text(json.dumps({'proxies': {
            'bound': self.PROXY,
            'disabled': {'url': self.PROXY, 'enabled': False},
        }}), encoding='utf-8')
        self.enterContext(mock.patch.multiple(config, UPSTREAM_CONFIG=cfg, HTTP_PROXY=''))
        db.set_setting('proxy_pool', {'enabled': False})
        db.set_setting('proxy_routing', {'inference_mode': 'inherit', 'account_mode': 'inherit',
                                         'failure_threshold': 3, 'inference_failover': 'fail_closed'})
        self.bind('bound')
        self.reset()
        self.addCleanup(egress.reset_runtime_state)

    def bind(self, route):
        doc = json.loads(self.a.read_text(encoding='utf-8'))
        doc['proxy'] = route
        self.a.write_text(json.dumps(doc), encoding='utf-8')

    def reset(self):
        grouppool.reset_state()
        egress.reset_runtime_state()
        config.http_client.reset_mock()
        self.calls.clear()

    def request(self, stream):
        if stream == 'search':
            return self.client.post('/v1/tools/search', json={'query': 'q'})
        req = self.client.build_request('POST', '/v1/chat/completions', json={'model': 'm'})
        return self.client.send(req, stream=stream)

    def assert_failed_once(self, response, *, route='bound'):
        self.assertGreaterEqual(response.status_code, 400, response.text)
        self.assertNotIn('private-marker', response.text)
        self.assertEqual(self.calls, [self.A])
        self.assertEqual(config.http_client.call_count, 1)
        self.assertEqual(response.wb_egress_route, route)
        self.assertEqual(grouppool._runtime_for(self.gkey, self.A).in_flight, 0)

    async def test_invalid_binding_does_not_pick_an_unbound_account(self):
        for stream in (False, True, 'search'):
            for route in ('disabled', 'missing', self.PROXY, config.DIRECT_ROUTE):
                with self.subTest(stream=stream, route=route):
                    self.reset()
                    self.bind(route)
                    mode = 'proxy' if route == config.DIRECT_ROUTE else 'inherit'
                    db.set_setting('proxy_routing', {'inference_mode': mode, 'account_mode': mode})
                    response = await self.request(stream)
                    self.assertEqual(response.status_code, 503, response.text)
                    self.assertEqual(response.json()['error']['code'], 'egress_unavailable')
                    self.assertNotIn('private-marker', response.text)
                    self.assertNotIn('proxy.invalid', response.text)
                    config.http_client.assert_not_called()
                    self.assertEqual(grouppool._runtime_for(self.gkey, self.A).err_total, 0)

    async def test_unreachable_balance_check_cannot_move_a_bound_request_to_direct(self):
        async def unreachable(_):
            raise httpx.ConnectError('private-marker')

        self.behavior = unreachable
        for stream in (False, True, 'search'):
            for route in ('disabled', 'bound'):
                with self.subTest(stream=stream, route=route):
                    self.reset()
                    updated = {**json.loads(self.a.read_text(encoding='utf-8')),
                               'proxy': route, 'credit_reserve': 30}
                    self.a.write_text(json.dumps(updated), encoding='utf-8')
                    response = await self.request(stream)
                    self.assertEqual(response.status_code, 503, response.text)
                    self.assertEqual(response.json()['error']['code'], 'credit_reserve')
                    self.assertEqual(self.calls, [] if route == 'disabled' else [self.A])
                    self.assertNotIn('private-marker', response.text)

    async def test_missing_catalog_exit_does_not_retry_unbound_credentials(self):
        self.bind('disabled')
        response = await self.client.get('/v1/models', realm='cn')
        self.assertEqual(response.status_code, 503)
        config.http_client.assert_not_called()

    async def test_first_proxy_connect_error_does_not_escape_via_another_account(self):
        async def disconnected(_):
            raise httpx.ConnectError('private-marker')

        self.behavior = disconnected
        for stream in (False, True, 'search'):
            with self.subTest(stream=stream):
                self.reset()
                response = await self.request(stream)
                self.assert_failed_once(response)
                self.assertEqual(response.json()['error']['code'], 'egress_unavailable')
                self.assertEqual(config.http_client.call_args.kwargs['proxy'], self.PROXY)
                self.assertEqual(egress.health_snapshot()['bound']['fails'], 1)
                self.assertEqual(grouppool._runtime_for(self.gkey, self.A).err_total, 0)

    async def test_uncertain_delivery_never_replays_on_another_account(self):
        db.set_setting('proxy_routing', {'inference_failover': 'direct'})
        for route in ('bound', ''):
            self.bind(route)
            for stream in (False, True):
                for exc in (httpx.ReadTimeout, httpx.WriteError, httpx.RemoteProtocolError):
                    with self.subTest(route=route, stream=stream, error=exc):
                        self.reset()

                        async def interrupted(_):
                            raise exc('private-marker')

                        self.behavior = interrupted
                        response = await self.request(stream)
                        self.assert_failed_once(response, route=route or 'direct')

    async def test_explicit_connect_failover_is_limited_to_one_switch_on_the_same_account(self):
        db.set_setting('proxy_routing', {'inference_failover': 'direct', 'account_failover': 'direct'})
        for stream in (False, True, 'search'):
            for bad_gateway in (False, True):
                with self.subTest(stream=stream, bad_gateway=bad_gateway):
                    self.reset()

                    async def reply(request):
                        if len(self.calls) == 1:
                            raise httpx.ConnectError('private-marker')
                        if bad_gateway:
                            return httpx.Response(502, text='bad gateway')
                        if request.url.path.endswith('/search'):
                            return httpx.Response(200, json={'code': 0, 'data': []})
                        return httpx.Response(200, content=b'data: {"choices":[{"delta":{"content":"ok"}}]}\n\n')

                    self.behavior = reply
                    response = await self.request(stream)
                    await response.aread()
                    self.assertEqual(self.calls, [self.A, self.A])
                    self.assertEqual([call.kwargs['proxy'] for call in config.http_client.call_args_list],
                                     [self.PROXY, ''])
                    if bad_gateway:
                        self.assertGreaterEqual(response.status_code, 500)
                    else:
                        self.assertEqual(response.status_code, 200)
                    self.assertEqual(response.wb_egress_route, 'direct')

    async def test_changed_binding_before_explicit_failover_prevents_second_send(self):
        db.set_setting('proxy_routing', {'inference_failover': 'direct', 'account_failover': 'direct'})

        async def disconnected(_):
            self.bind('disabled')
            raise httpx.ConnectError('private-marker')

        self.behavior = disconnected
        for stream in (False, True, 'search'):
            with self.subTest(stream=stream):
                self.reset()
                self.bind('bound')
                response = await self.request(stream)
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response.json()['error']['code'], 'account_changed')
                self.assertEqual(self.calls, [self.A])
                self.assertEqual(grouppool._runtime_for(self.gkey, self.A).in_flight, 0)

    async def test_revalidate_protections_after_waiting_for_exit_slot(self):
        db.set_setting('proxy_routing', {'exit_concurrency': 1, 'account_concurrency': 1})
        original = self.a.read_text(encoding='utf-8')
        acquire = egress.limiter.acquire
        for stream in (False, True, 'search'):
            for change in ('pause', 'binding', 'credit_reserve'):
                with self.subTest(stream=stream, change=change):
                    self.reset()
                    self.a.write_text(original, encoding='utf-8')
                    queued = asyncio.Event()

                    async def wait_for_slot(**kwargs):
                        queued.set()
                        return await acquire(**kwargs)

                    held = await acquire(route='bound')
                    with mock.patch.object(egress.limiter, 'acquire', side_effect=wait_for_slot), \
                            mock.patch.object(grouppool, '_account_paused', return_value=False) as paused:
                        task = asyncio.create_task(self.request(stream))
                        try:
                            await asyncio.wait_for(queued.wait(), timeout=2)
                            if change == 'pause':
                                paused.return_value = True
                            elif change == 'binding':
                                self.bind('disabled')
                            else:
                                updated = {**json.loads(original), 'credit_reserve': 30}
                                self.a.write_text(json.dumps(updated), encoding='utf-8')
                        finally:
                            egress.limiter.release(held)
                        response = await asyncio.wait_for(task, timeout=2)
                    self.assertEqual(response.status_code, 503)
                    error = response.json()['error']
                    expected = {'pause': 'paused', 'binding': 'account_changed', 'credit_reserve': 'credit_reserve'}
                    self.assertEqual(error.get('reason') or error['code'], expected[change])
                    self.assertEqual(self.calls, [])
                    self.assertEqual(egress.health_snapshot(), {})
                    self.assertEqual(grouppool._runtime_for(self.gkey, self.A).in_flight, 0)
                    check = await asyncio.wait_for(acquire(route='bound', account_id=self.A), timeout=2)
                    egress.limiter.release(check)

    async def test_http_and_first_event_errors_keep_their_status_and_route(self):
        cases = (
            (403, b'Forbidden', 503),
            (429, b'{"code":6004}', 429),
            (502, b'bad gateway', 503),
            (404, b'{"code":11102}', 404),
            (200, b'data: {"error":{"code":11102}}\n\n', 404),
            (200, b'data: {"error":{"code":11128}}\n\n', 400),
            (200, b'data: {"error":{"code":"unknown"}}\n\n', 502),
            (200, b'', 502),
        )
        for stream in (False, True):
            for status, body, expected in cases:
                with self.subTest(stream=stream, status=status, body=body):
                    self.reset()

                    async def reject(_):
                        return httpx.Response(status, content=body)

                    self.behavior = reject
                    response = await self.request(stream)
                    self.assert_failed_once(response)
                    self.assertEqual(response.status_code, expected)
                    if expected == 429:
                        self.assertGreater(int(response.headers['retry-after']), 0)

    async def test_plain_direct_still_handles_missing_models_and_transient_bad_gateway(self):
        self.bind('')
        for stream in (False, True):
            for status in (404, 502):
                with self.subTest(stream=stream, status=status):
                    self.reset()

                    async def first_only(_):
                        self.behavior = None
                        if status == 404:
                            return httpx.Response(status, json={'code': 11102})
                        return httpx.Response(status, text='bad gateway')

                    self.behavior = first_only
                    response = await self.request(stream)
                    self.assertEqual(response.status_code, 200, response.text)
                    await response.aread()
                    self.assertEqual(self.calls, [self.A, self.B])
                    self.assertEqual(response.wb_egress_route, 'direct')

    async def test_search_and_inference_use_separate_modes(self):
        db.set_setting('proxy_routing', {'inference_mode': 'direct', 'account_mode': 'inherit'})
        for stream in (False, True, 'search'):
            with self.subTest(stream=stream):
                self.reset()
                response = await self.request(stream)
                self.assertEqual(response.status_code, 200, response.text)
                await response.aread()
                self.assertEqual(self.calls, [self.A])
                self.assertEqual(response.wb_egress_route, 'bound' if stream == 'search' else 'direct')
                self.assertEqual(config.http_client.call_args.kwargs['proxy'],
                                 self.PROXY if stream == 'search' else '')

    async def test_interrupted_response_never_replays_or_loses_a_known_refusal(self):
        for stream in (False, True):
            for status in (200, 429, 502):
                with self.subTest(stream=stream, status=status):
                    self.reset()
                    broken = _Interrupted()

                    async def interrupted(_):
                        return httpx.Response(status, stream=broken)

                    self.behavior = interrupted
                    response = await self.request(stream)
                    self.assert_failed_once(response)
                    self.assertEqual(response.status_code, {200: 502, 429: 429, 502: 503}[status])
                    self.assertTrue(broken.closed)

    async def test_partial_answer_does_not_generate_twice(self):
        for stream in (False, True):
            with self.subTest(stream=stream):
                self.reset()
                broken = _Interrupted(b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n')

                async def interrupted(_):
                    return httpx.Response(200, stream=broken)

                self.behavior = interrupted
                response = await self.request(stream)
                if stream:
                    self.assertEqual(response.status_code, 200)
                    iterator = response.aiter_bytes()
                    self.assertEqual(await anext(iterator), broken.first)
                    with self.assertRaises(httpx.ReadTimeout):
                        await anext(iterator)
                    await response.aclose()
                    self.assertEqual(self.calls, [self.A])
                else:
                    self.assert_failed_once(response)
                    self.assertEqual(response.json()['error']['code'], 'upstream_stream_error')
                self.assertTrue(broken.closed)
                rt = grouppool._runtime_for(self.gkey, self.A)
                self.assertEqual((rt.in_flight, rt.success_count), (0, 0))
