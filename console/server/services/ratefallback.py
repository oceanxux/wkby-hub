"""同版本、单次请求的备用模型规则。管理员明确配置前关闭。

只有上游在输出前明确报告 6004 或模型冷却才可触发。账号不可用、认证拒绝、
预留积分、通用限流、排队或单独的 Retry-After 均不能授权第二次调用。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from typing import Any, Awaitable, Callable

from .. import db, keysvc
from . import egress, grouppool, requesttiming, upstreamerrors

logger = logging.getLogger('workbuddy.ratefallback')

SETTING_KEY = 'rate_limit_fallback_map'
_MODEL_ID = re.compile(r'[^\s:*\x00-\x1f\x7f]{1,256}')
_MISSING = object()


def enabled() -> bool:
    return os.environ.get('WB_RATE_FALLBACK_ENABLED', '1').strip().lower() in ('1', 'true', 'on', 'yes')


def _split_realm(model: str) -> tuple[str, str]:
    if model.startswith('global:'):
        return 'global', model[7:]
    return 'cn', model.removeprefix('cn:')


def validate(raw: object) -> dict[str, str]:
    """验证整张表。裸名和 cn: 是同一个来源，禁止同一来源出现两种目标。"""
    if not isinstance(raw, dict) or len(raw) > 256:
        raise ValueError('限流回退配置必须是一个对象，最多 256 条规则')
    clean: dict[str, str] = {}
    seen: dict[tuple[str, str], str] = {}
    for raw_k, raw_v in raw.items():
        if not isinstance(raw_k, str) or not isinstance(raw_v, str):
            raise ValueError('模型名必须是字符串')
        k, v = raw_k.strip(), raw_v.strip()
        src_realm, src_bare = _split_realm(k)
        dst_realm, dst_bare = _split_realm(v)
        if not _MODEL_ID.fullmatch(src_bare) or not _MODEL_ID.fullmatch(dst_bare):
            raise ValueError('请填写有效的具体模型名，不支持通配符或多重版本前缀')
        if src_realm != dst_realm:
            raise ValueError('限流回退不支持跨版本（国内版 / 国际版）跳转')
        if src_bare == dst_bare:
            raise ValueError('回退目标不能与原模型相同')
        src = (src_realm, src_bare)
        if src in seen:
            if seen[src] != dst_bare:
                raise ValueError('同一原模型不能指定多个备用模型')
            continue
        clean[k] = v
        seen[src] = dst_bare
    return clean


def configuration() -> dict:
    """配置缺失才读取环境变量。库内显式 {}、损坏的值和不可用的数据库不能开启计费。"""
    return _configuration(db.get_setting(SETTING_KEY, _MISSING, strict=True))


def _configuration(raw: object) -> dict:
    source = 'database'
    if raw is _MISSING:
        env = os.environ.get('WB_RATE_FALLBACK_MAP', '').strip()
        raw, source = (json.loads(env), 'environment') if env else ({}, 'default')
    return {'rules': validate(raw), 'source': source, 'enabled': enabled()}


def revision(state: dict) -> str:
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()


class RulesChanged(Exception):
    pass


def save_if_current(clean: dict[str, str], expected: str) -> None:
    """把最后一次比对和写入放在同一 SQLite 事务，防止覆盖其他管理员的改动。"""
    def replace(current):
        if expected != f'"{revision(_configuration(current))}"':
            raise RulesChanged
        return clean

    db.update_setting(SETTING_KEY, replace, _MISSING, strict=True)


def load_map() -> dict[str, str]:
    if not enabled():
        return {}
    try:
        return configuration()['rules']
    except Exception:  # noqa: BLE001 - 保留原始上游结果，不记录可能含敏感内容的配置
        logger.warning('Failed to read model fallback rules, skipping fallback')
        return {}


def target_for(model: str | None, key: dict | None = None) -> str | None:
    if not isinstance(model, str) or not model.strip():
        return None
    realm, bare = _split_realm(model.strip())
    key = key or {}
    if keysvc._norm_realm(key.get('realm')) not in ('', realm):
        return None
    table = load_map()
    target = table.get(f'{realm}:{bare}')
    if not target and realm == 'cn':
        target = table.get(bare)
    if not target:
        return None
    # 裸名在旧上游可能走跨版本合池。备用模型始终固定版本，且单独比对调用密钥的白名单。
    dest_realm, dest = _split_realm(target)
    pinned = f'{dest_realm}:{dest}'
    if dest_realm != realm or dest == bare or not keysvc.model_allowed(key, pinned):
        return None
    return pinned


def model_cooling(status: int, data: object) -> bool:
    """在错误脱敏和状态码归一化前判定，避免冲突字段被摘要抹掉后误触付费调用。"""
    if status not in (429, 503) or not isinstance(data, dict):
        return False
    error = data.get('error', data)
    if not isinstance(error, dict):
        return False
    nodes = [data, error] if error is not data else [error]
    message = error.get('message')
    if isinstance(message, str) and message.lstrip().startswith('{'):
        try:
            nested = json.loads(message)
        except (ValueError, RecursionError):
            return False
        if not isinstance(nested, dict):
            return False
        nodes.append(nested)
    codes = set()
    reasons = set()
    for node in nodes:
        if (node.get('success') or node.get('choices') or node.get('output')
                or node.get('usage') or node.get('delta') or node.get('externalRevocation')):
            return False
        fields = {str(node[k]).strip() for k in ('code', 'errCode', 'errorCode', 'error_code') if k in node}
        if len(fields) > 1:
            return False
        codes.update(fields)
        if node.get('reason') is not None:
            reasons.add(str(node['reason']).strip())
        if node.get('type') not in (None, '', 'error', 'api_error', 'rate_limit_error', 'rate_limit_exceeded'):
            return False
    reasons.discard('')
    if reasons - {'model_cooling'}:
        return False
    if status == 503:
        positive = (error.get('code') == 'no_healthy_account' and error.get('reason') == 'model_cooling'
                    and codes <= {'503', 'no_healthy_account'})
    else:
        positive = (codes <= {'429', '6004', 'rate_limit_exceeded'}
                    and ('6004' in codes or 'model_cooling' in reasons
                         or (isinstance(message, str) and re.match(r'^\s*6004\s*[:：]', message))))
    if not positive:
        return False
    # 用业务信封模式检查凭据冲突，HTTP 429/503 本身不会被 auth_signal 当作认证响应。
    return not any(upstreamerrors.auth_signal(200, json.dumps(node)) for node in nodes)


def should_fallback(failure: Any) -> bool:
    if (not failure or failure.status not in (429, 503) or failure.request_rejected
            or failure.credit_reserved):
        return False
    if failure.model_cooling is not None:
        return failure.model_cooling
    return model_cooling(failure.status, failure.body)


def attempted_model(body: dict, mapped: str | None) -> str:
    """备用请求发出后若连接中断，不会返回新的 mapped。按最终请求体记录尝试的模型。"""
    actual = body.get('model')
    return actual if isinstance(actual, str) and actual else mapped or ''


async def post_with_fallback(
    upstream: dict,
    url: str,
    body: dict,
    headers: dict,
    *,
    key: dict | None,
    mapped: str | None,
    http_failure_fn: Callable[[Any, Any], Any],
    timeout_fn: Callable[[], float],
):
    async def _send():
        async with grouppool.upstream_client(upstream, timeout_fn(), connect=5) as client:
            egress.set_current_route(egress.route_of(client))
            with requesttiming.measure():
                resp = await client.post(url, json=body, headers=headers)
            egress.set_current_route(egress.route_of(client) or egress.current_request_route())
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            data = None
        failure = http_failure_fn(resp, data)
        return resp, data, failure

    resp, data, failure = await _send()
    if failure and should_fallback(failure):
        current = body.get('model') if isinstance(body, dict) else mapped
        fb = target_for(current, key)
        if fb:
            logger.info(
                '[ratefallback] sync %s -> %s (status=%s)',
                current,
                fb,
                getattr(failure, 'status', None),
            )
            if isinstance(body, dict):
                body['model'] = fb
            mapped = fb
            resp, data, failure = await _send()

    return resp, data, failure, mapped


async def stream_with_fallback(
    upstream: dict,
    url: str,
    body: dict,
    headers: dict,
    *,
    key: dict | None,
    mapped: str | None,
    handshake_fn: Callable[..., Awaitable[tuple[Any, Any]]],
    timeout_fn: Callable[[], float],
    handshake_limit: int = 1 << 20,
):
    async def _open():
        client = grouppool.upstream_client(upstream, timeout_fn(), connect=5)
        try:
            egress.set_current_route(egress.route_of(client))
            req = client.build_request('POST', url, json=body, headers=headers)
            with requesttiming.measure():
                resp = await client.send(req, stream=True)
        except BaseException:
            await client.aclose()
            raise
        failure, chunks = await handshake_fn(resp, client, limit=handshake_limit)
        return client, resp, failure, chunks

    client, resp, failure, chunks = await _open()
    if failure and should_fallback(failure):
        current = body.get('model') if isinstance(body, dict) else mapped
        fb = target_for(current, key)
        if fb:
            logger.info(
                '[ratefallback] stream %s -> %s (status=%s)',
                current,
                fb,
                getattr(failure, 'status', None),
            )
            if isinstance(body, dict):
                body['model'] = fb
            mapped = fb
            client, resp, failure, chunks = await _open()

    return client, resp, failure, chunks, mapped
