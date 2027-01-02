"""同址独立目录的提示词缓存保护。只持久化规则、身份摘要和计数，不读请求日志。"""
from __future__ import annotations

import json
import logging
import re
import time
import uuid
from dataclasses import dataclass

from .. import db
from . import accountcache, grouppin

DEFAULT = dict(enabled=False, threshold=1, consecutive=3, min_tokens=1024)
PAUSE_ID = re.compile(r'[a-f0-9]{32}')
_SCOPE = 'id=? AND base_url=? AND auth_dir=?'
logger = logging.getLogger('workbuddy.cacheguard')


def _integer(value, low: int, high: int) -> bool:
    return type(value) is int and low <= value <= high


def _tokens(value: object) -> int | None:
    # 网关的 JSON 数字解码为 float64。两端均接受数值为整数的 0.0，拒绝布尔值、字符串及小数。
    if type(value) is float and value.is_integer():
        value = int(value)
    return value if _integer(value, 0, 10**9) else None


def valid_policy(policy: object) -> bool:
    return (isinstance(policy, dict) and policy.keys() == DEFAULT.keys()
            and type(policy['enabled']) is bool and _integer(policy['threshold'], 0, 99)
            and _integer(policy['consecutive'], 2, 100) and _integer(policy['min_tokens'], 1, 10_000_000))


def valid_record(item: dict) -> bool:
    return (isinstance(item, dict) and _integer(item.get('streak'), 1, 100)
            and _integer(item.get('hit'), 0, 10**9) and _integer(item.get('miss'), 0, 10**9)
            and item['hit'] + item['miss'] > 0 and _integer(item.get('at'), 1, 253402300799)
            and ('pause_id' not in item or isinstance(item['pause_id'], str)
                 and bool(PAUSE_ID.fullmatch(item['pause_id']))))


@dataclass
class Snapshot:
    key: tuple
    policy: dict
    generation: str
    records: dict
    reviews: dict

    def paused(self, account: dict) -> bool:
        return bool(self.records and self.records.get(grouppin.identity(account), {}).get('pause_id'))

    def start(self, account: dict) -> Observation | None:
        if not self.policy['enabled']:
            return None
        owner = grouppin.identity(account)
        return Observation(self.key, owner, self.generation, self.reviews.get(owner))

    def save(self, conn) -> None:
        raw = json.dumps(dict(policy=self.policy, generation=self.generation, records=self.records,
                              reviews=self.reviews), separators=(',', ':'))
        if conn.execute('UPDATE upstreams SET local_cache_guard=? WHERE ' + _SCOPE, (raw, *self.key)).rowcount != 1:
            raise ValueError('缓存保护分组已变更')


def read(group: dict) -> Snapshot:
    return _read(grouppin.scope(group), required=False)


def _read(key: tuple, *, required: bool) -> Snapshot:
    row = db.query_one('SELECT local_cache_guard FROM upstreams WHERE ' + _SCOPE, key)
    if row is None and required:
        raise ValueError('缓存保护分组已变更')
    if row is None or row[0] == '{}':
        return Snapshot(key, DEFAULT.copy(), '', {}, {})
    state = json.loads(row[0])
    if (not isinstance(state, dict) or not valid_policy(state.get('policy'))
            or not PAUSE_ID.fullmatch(state.get('generation', ''))
            or not isinstance(state.get('records'), dict) or not isinstance(state.get('reviews'), dict)
            or any(not valid_record(rec) for rec in state['records'].values())):
        raise ValueError('缓存保护状态异常')
    return Snapshot(key, state['policy'], state['generation'], state['records'], state['reviews'])


def manage(group: dict, *, policy: dict | None = None, pause_id: str = '') -> Snapshot:
    """与其它进程的请求收尾串行化。修改规则丢弃未达标的计数，已经停单的账号另行逐个复核。"""
    key = grouppin.scope(group)
    if policy is None and not pause_id:
        return _read(key, required=True)
    with db._lock, db.connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        state = _read(key, required=True)
        if pause_id:
            owner = next((k for k, r in state.records.items() if r.get('pause_id') == pause_id), None)
            if owner is None:
                raise ValueError('缓存保护暂停已变更')
            del state.records[owner]
            state.reviews[owner] = pause_id
        elif not valid_policy(policy):
            raise ValueError('缓存保护规则无效')
        elif policy == state.policy:
            return state
        else:
            state.policy = policy
            state.records = {k: r for k, r in state.records.items() if r.get('pause_id')}
            state.generation = uuid.uuid4().hex
            state.reviews.clear()
        state.save(conn)
        return state


@dataclass
class Observation:
    key: tuple
    owner: str
    generation: str
    review: str | None
    hit: int | None = None
    miss: int | None = None
    finished: bool = False
    incomplete: bool = False

    def frame(self, event: dict) -> None:
        # 只取同一帧的两个实测值，不能拼接不同帧或从输入总量反推。
        usage = event.get('usage')
        if isinstance(usage, dict):
            self.hit = _tokens(usage.get('prompt_cache_hit_tokens'))
            self.miss = _tokens(usage.get('prompt_cache_miss_tokens'))
        choices = event.get('choices')
        if isinstance(choices, list) and any(isinstance(c, dict) and c.get('finish_reason') for c in choices):
            self.finished = True

    def complete(self, done: bool) -> None:
        if not done and not self.finished:
            return  # 未完整收尾
        paused = False
        try:
            with db._lock, db.connect() as conn:
                conn.execute('BEGIN IMMEDIATE')
                state = _read(self.key, required=True)
                row = state.records.get(self.owner, {})
                if (self.generation != state.generation or self.review != state.reviews.get(self.owner)
                        or row.get('pause_id') or not state.policy['enabled']):
                    return
                if not self._low(state.policy):
                    if not row:
                        return
                    del state.records[self.owner]
                else:
                    streak = row.get('streak', 0) + 1
                    record = dict(hit=self.hit, miss=self.miss, streak=streak, at=int(time.time()))
                    if streak >= state.policy['consecutive']:
                        record['pause_id'] = uuid.uuid4().hex
                        paused = True
                    state.records[self.owner] = record
                state.save(conn)
            if paused:
                accountcache.invalidate(self.key[0])
        except grouppin.READ_ERRORS as exc:
            # 已完成的响应绝不因统计写盘失败而改成异常或换号重放。
            logger.warning('分组缓存保护未写入 group=%s error=%s', self.key[0], type(exc).__name__)

    def _low(self, policy: dict) -> bool:
        if self.incomplete or self.hit is None or self.miss is None:
            return False
        total = self.hit + self.miss
        # 与日志中 Math.round(100 * hit / (hit + miss)) 的显示口径一致。
        return total >= policy['min_tokens'] and (200 * self.hit + total) // (2 * total) <= policy['threshold']
