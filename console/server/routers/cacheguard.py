"""按实际选号池管理低缓存率暂停，仅管理员可访问。"""
from __future__ import annotations

import asyncio
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Query

from .. import config, security, upstreamsvc
from ..services import accountcache, cacheguard, grouppin, grouppool, wb2api

router = APIRouter(prefix='/api/cache-guard', tags=['accounts'])


def _target(upstream_id: int) -> tuple[dict, str]:
    group = upstreamsvc.default_upstream() if upstream_id == 0 else upstreamsvc.get_upstream(upstream_id)
    if not group:
        raise HTTPException(404, 'group_changed')
    if not group['is_default'] and not upstreamsvc.uses_local_group_pool(group):
        shared = upstreamsvc._same_base(group['base_url'], config.WB2API_BASE)
        raise HTTPException(409, 'shared_pool' if shared else 'external_pool')
    return group, grouppin.digest(*map(str, grouppin.scope(group)))


def _local(group: dict, policy: dict | None, pause_id: str) -> dict:
    try:
        state = cacheguard.manage(group, policy=policy, pause_id=pause_id)
    except grouppin.READ_ERRORS:
        raise HTTPException(409, 'guard_changed') from None
    rows = {}
    if state.records:
        for account in grouppool._load_group_accounts(Path(group['auth_dir'])):
            owner = grouppin.identity(account)
            if owner in state.records:
                rows[owner] = {**state.records[owner], 'uid': account['uid'], 'realm': account['realm'],
                               'nickname': account['nickname']}
    return {'policy': state.policy, 'accounts': list(rows.values())}


async def _gateway(group: dict, policy: dict | None, pause_id: str) -> dict:
    # 只有默认网关能走这里。不能把管理员的请求或默认密钥发往用户填写的其它地址。
    url = config.WB2API_BASE.rstrip('/') + '/admin/cache-guard'
    options = {'headers': wb2api._auth_headers(group['api_key']), 'follow_redirects': False}
    try:
        async with config.http_client(10, connect=3) as client:
            if pause_id:
                response = await client.post(url + '/resume', json={'pause_id': pause_id}, **options)
            elif policy is not None:
                response = await client.put(url, json=policy, **options)
            else:
                response = await client.get(url, **options)
    except Exception:
        raise HTTPException(502, 'gateway_unavailable') from None
    if response.status_code in (404, 405):
        raise HTTPException(409, 'gateway_unsupported')
    if response.status_code in (401, 403):
        raise HTTPException(502, 'gateway_auth')
    if response.status_code == 409:
        raise HTTPException(409, 'guard_changed')
    if response.status_code != 200:
        raise HTTPException(502, 'gateway_unavailable')
    try:
        return response.json()
    except (ValueError, RecursionError):
        raise HTTPException(502, 'gateway_unavailable') from None


def _public(data: dict) -> dict:
    # 不透传上游未约定的字段、错误正文和凭据。缺失状态不得假装成“关闭”。
    if (not isinstance(data, dict) or not cacheguard.valid_policy(data.get('policy'))
            or not isinstance(data.get('accounts'), list)):
        raise HTTPException(502, 'gateway_unavailable')
    rows = []
    for item in data['accounts']:
        if (not cacheguard.valid_record(item) or not isinstance(item.get('uid'), str) or not item['uid']
                or not isinstance(item.get('nickname'), str) or item.get('realm') not in ('cn', 'global')):
            raise HTTPException(502, 'gateway_unavailable')
        fields = ('uid', 'nickname', 'realm', 'streak', 'hit', 'miss', 'at', 'pause_id')
        rows.append({key: item[key] for key in fields if key in item})
    rows.sort(key=lambda row: ('pause_id' not in row, -row['at'], row['uid']))
    return {'policy': data['policy'], 'accounts': rows}


async def _manage(upstream_id: int, user: dict, *, body: dict | None = None, resume: bool = False) -> dict:
    group, scope = _target(upstream_id)
    policy, pause_id = None, ''
    if body is not None:
        if body.get('scope') != scope:
            raise HTTPException(409, 'group_changed')
        if resume:
            pause_id = body.get('pause_id')
            if (body.keys() != {'scope', 'pause_id'} or not isinstance(pause_id, str)
                    or not cacheguard.PAUSE_ID.fullmatch(pause_id)):
                raise HTTPException(400, 'invalid_pause')
        else:
            policy = body.get('policy')
            if body.keys() != {'scope', 'policy'} or not cacheguard.valid_policy(policy):
                raise HTTPException(400, 'invalid_policy')
    if group['is_default']:
        data = await _gateway(group, policy, pause_id)
    else:
        data = await asyncio.to_thread(_local, group, policy, pause_id)
    result = _public(data)
    if policy is not None and result['policy'] != policy:
        raise HTTPException(409, 'guard_changed')
    if pause_id and any(row.get('pause_id') == pause_id for row in result['accounts']):
        raise HTTPException(409, 'guard_changed')
    if body is not None:
        accountcache.invalidate(group['id'])
        security.audit(user, 'cache_guard.resume' if resume else 'cache_guard.configure', group['name'],
                       f'upstream_id={upstream_id} ' + (f'pause_id={pause_id}' if resume else str(policy)))
    return {**result, 'scope': scope, 'mode': 'gateway' if group['is_default'] else 'local'}


@router.get('')
async def status(upstream_id: int = Query(..., ge=0), user: dict = Depends(security.require_admin)) -> dict:
    return await _manage(upstream_id, user)


@router.put('')
async def configure(body: dict, upstream_id: int = Query(..., ge=0),
                    user: dict = Depends(security.require_admin)) -> dict:
    return await _manage(upstream_id, user, body=body)


@router.post('/resume')
async def resume(body: dict, upstream_id: int = Query(..., ge=0),
                 user: dict = Depends(security.require_admin)) -> dict:
    return await _manage(upstream_id, user, body=body, resume=True)
