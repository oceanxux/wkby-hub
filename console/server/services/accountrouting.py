"""同址分组的账号路由。只从调用方已准入的候选中选择，不负责续期、消费或重试。"""
from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass

from .. import config


@dataclass(frozen=True)
class Policy:
    strategy: str
    affinity: bool
    affinity_ttl_seconds: int
    failover: str

    @property
    def ttl(self) -> int:
        # 与 Go session.Router.Resolve 一致，TTL=0 关闭亲和读写。
        return self.affinity_ttl_seconds if self.affinity else 0

    def permitted(self, accounts: list[dict], realm: str) -> list[dict]:
        """fail_closed 以该版本完整配置的最高层为限，不能从已过滤的健康账号推断。"""
        if self.failover != 'fail_closed':
            return accounts
        return highest_tier([a for a in accounts if a['realm'] == realm])


def current_policy() -> Policy | None:
    try:
        return Policy(**config.account_routing_config())
    except config.AccountRoutingError:
        # 读不到 fail_closed 时不得静默切回允许降级。
        return None


async def load_policy() -> Policy | None:
    """每个请求使用一份快照。不要在账号池锁内等待数据库或配置锁。"""
    return await asyncio.to_thread(current_policy)


def highest_tier(accounts: list[dict]) -> list[dict]:
    if len(accounts) < 2:
        return accounts
    top = max(a.get('priority', 0) for a in accounts)
    return [a for a in accounts if a.get('priority', 0) == top]


class RoundRobin:
    """调用方在池锁内使用。模型 ID 来自请求，限制不同游标总数。"""

    def __init__(self) -> None:
        self._cursors: OrderedDict[tuple[str, str, str], int] = OrderedDict()

    def pick(self, group: str, realm: str, model: str, candidates: list[dict]) -> dict:
        key = (group, realm, model)
        ordered = sorted(candidates, key=lambda a: a['uid'])
        cursor = self._cursors.pop(key, 0) % len(ordered)
        self._cursors[key] = (cursor + 1) % len(ordered)
        if len(self._cursors) > 4096:
            self._cursors.popitem(last=False)
        return ordered[cursor]

    def clear(self, group: str | None = None) -> None:
        if group is None:
            self._cursors.clear()
        else:
            for key in [key for key in self._cursors if key[0] == group]:
                del self._cursors[key]


def priority_fill(candidates: list[dict]) -> dict:
    return min(candidates, key=lambda a: (-a['pick_weight'], a['uid']))
