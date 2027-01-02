"""Network-independent coverage for the request log's transport metrics."""
from __future__ import annotations

import asyncio
import unittest
from unittest import mock

import httpx

from server import config, logsafe
from server.services import grouppool, requesttiming


class _Chunks(httpx.AsyncByteStream):
    def __init__(self, parts):
        self.parts = parts
        self.closed = 0

    async def __aiter__(self):
        for part in self.parts:
            await asyncio.sleep(0)
            yield part

    async def aclose(self):
        self.closed += 1


class RequestTimingTest(unittest.IsolatedAsyncioTestCase):
    async def test_sync_and_stream_capture_the_first_nonempty_chunk_not_completion(self):
        for streaming in (True, False):
            with self.subTest(streaming=streaming):
                body = _Chunks([b'', b'hello', b' world'])
                transport = httpx.MockTransport(lambda req: httpx.Response(200, stream=body))
                factory = httpx.AsyncClient
                with mock.patch.object(httpx, 'AsyncClient', lambda **kw: factory(transport=transport, **kw)):
                    client = config._build_client(20, None)
                with mock.patch.object(requesttiming, '_now', return_value=10.125) as now:
                    async with client:
                        with requesttiming.measure():
                            resp = await client.send(client.build_request('POST', 'http://test.invalid'), stream=streaming)
                        if streaming:
                            self.assertIsNone(requesttiming.first_byte_ms(resp, 10))
                        wrapped = grouppool._GroupResponse(200, upstream_response=resp)
                        self.assertEqual(await resp.aread(), b'hello world')
                    now.assert_called_once_with()
                for item in (resp, wrapped):
                    self.assertEqual(requesttiming.first_byte_ms(item, 10), 125)
                self.assertEqual(body.closed, 1)

    async def test_missing_body_and_concurrent_unmeasured_requests_stay_unknown(self):
        async def call(parts, measured):
            body = _Chunks(parts)
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda req: httpx.Response(200, stream=body)),
                event_hooks={'response': [requesttiming.response_hook]},
            ) as client:
                if measured:
                    with requesttiming.measure():
                        return await client.post('http://test.invalid')
                return await client.post('http://test.invalid')

        with mock.patch.object(requesttiming, '_now', return_value=10):
            results = await asyncio.gather(call([b''], True), call([b'x'], False), call([b'x'], True))
        self.assertEqual([requesttiming.first_byte_ms(r, 10) for r in results], [None, None, 0])


class RouteLabelTest(unittest.TestCase):
    def test_legacy_rows_cannot_expose_urls_addresses_or_custom_names_to_viewers(self):
        for name in ('pool', 'global', 'internal', 'direct'):
            self.assertEqual(logsafe.safe_egress_label(name, admin=False), name)
            self.assertEqual(logsafe.safe_egress_label('route:' + name, admin=True), 'route:' + name)
            self.assertEqual(logsafe.safe_egress_label('route:' + name, admin=False), 'pool')
        for invalid in (None, '', ' ', 'route:other', 'a' * 33, '.', '__direct__', '__pool__',
                        'socks5://user:pass@host', '192.0.2.1', '[::1]', 'proxy.invalid:123', 'line\n'):
            for admin in (True, False):
                self.assertIsNone(logsafe.safe_egress_label(invalid, admin=admin))
        self.assertEqual(logsafe.safe_egress_label('line-4', admin=False), 'pool')
        self.assertEqual(logsafe.safe_egress_label('line-4', admin=True), 'line-4')
