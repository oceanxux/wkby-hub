"""流量分类出口路由、代理池健康与限流（纯标准库，可独立单测）。

本模块把「API 推理」与「账号类请求（登录 / 刷新令牌 / 签到 / 积分 / 任务）」
的路由拆成两条可独立配置的策略，同时补齐代理池的粘性、失败冷却与显式故障
切换。所有默认值都保持既有行为（`inherit` + 原优先级），老部署升级后不会
突然换出口。

设计约束：
  · 不把代理地址/密码写进日志或返回值；对外只出现**线路名**或固定标签
    （`direct` / `global` / `internal`）；
  · 账号类流量代理失败时默认 fail-closed，绝不静默直连泄漏真实出口；
  · 纯逻辑模块，不导入 httpx/fastapi（缺依赖时仍可直接跑单测）。
"""
from __future__ import annotations

import asyncio
import contextvars
import hashlib
import logging
import math
import threading
import time
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from inspect import isawaitable

from .. import config

logger = logging.getLogger('workbuddy.egress')

TRAFFIC_CLASSES = ('inference', 'account')
MODES = ('inherit', 'direct', 'proxy')
FAILOVER_MODES = ('fail_closed', 'pool', 'direct')
STICKY_MODES = ('window', 'hash', 'off')
DIRECT_LABEL = 'direct'
GLOBAL_LABEL = 'global'
_RESERVED_LABELS = (DIRECT_LABEL, GLOBAL_LABEL, 'internal', 'pool')


def _route_label(route: str) -> str:
    """把线路表里的原始名字转成对外/内部标签。

    旧部署可能已有名为 `direct` / `global` 的代理线路（新保留名之前合法）；
    它们仍是真实代理线路，标签加前缀避免与内部哨兵混淆（健康/限流/日志）。
    """
    r = str(route or '')
    if r == config.DIRECT_ROUTE:
        return DIRECT_LABEL
    if r in _RESERVED_LABELS:
        return f'route:{r}'
    return r


def _decision_label(route: str, source: str) -> str:
    """按路由来源生成标签：只有真实线路名才做旧名加前缀，哨兵来源保持不变。"""
    if source in ('global',):
        return GLOBAL_LABEL
    if source in ('direct', 'bound-direct'):
        return DIRECT_LABEL
    if source in ('pool', 'bound', 'failover-pool'):
        return _route_label(route)
    return _route_label(route)


_CURRENT_CLASS = contextvars.ContextVar('wb_traffic_class', default='account')


def set_traffic_class(klass: str) -> None:
    _CURRENT_CLASS.set('inference' if klass == 'inference' else 'account')


def classify_current() -> str:
    return 'inference' if _CURRENT_CLASS.get() == 'inference' else 'account'


class EgressError(RuntimeError):
    """出口策略相关的用户可见错误（不包含代理凭据）。"""


@dataclass(frozen=True)
class RouteDecision:
    """一次出站的路由决定。

    proxy：真正传给 httpx 的值；``''`` 表示强制直连，``None`` 表示沿用
    ``config.http_client`` 的默认（全局代理/直连）语义。
    route：日志/指标用的稳定标签（线路名、``direct``、``global``）。
    source：决定来源，便于排障（bound / pool / global / fallback / failover）。
    """
    proxy: str | None = field(repr=False)
    route: str
    source: str
    klass: str = ''
    failover: str = 'fail_closed'
    # 解析时是否已知是显式代理（True 时 http_client 应显式传 proxy）；未配置
    # 全局代理的 inherit 路径为 False，调用形态与历史逐字一致。
    explicit: bool = False


def _routing_cfg() -> dict:
    try:
        return config.proxy_routing_config()
    except Exception as exc:
        # 此处不能猜测设置为 inherit，数据库故障可能导致强制代理被静默绕过。
        raise EgressError('无法读取出口路由策略，已停止出站') from exc


def configured_traffic_mode(klass: str) -> str:
    """只读取显式流量分类配置（settings/env），不叠加「聊天走 SOCKS5」开关。

    用于管理端→上游这一跳的日志标签与 hop_decision：该跳目标通常是内网/本机
    地址，本来就不受出口代理影响；即使上游是公网地址，upstream.inference_direct
    也只约束上游发往腾讯的生成流量，不能把管理端到自己上游的连接强行改直连
    （否则会绕过用户配置的全局出口代理或在公网场景下泄漏出口）。
    """
    cfg = _routing_cfg()
    key = 'inference_mode' if klass == 'inference' else 'account_mode'
    mode = str(cfg.get(key) or 'inherit').lower()
    return mode if mode in MODES else 'inherit'


def traffic_mode(klass: str) -> str:
    mode = configured_traffic_mode(klass)
    # 全局「聊天请求也走 SOCKS5」开关（upstream.inference_direct=true 表示聊天直连）
    # 同时作用于管理端本地分组池发出的生成请求：未显式配置 direct/proxy 时跟随。
    # 只用于本地推理出口（select_route/open_client），不得作用于管理端→上游的 hop。
    if mode == 'inherit' and klass == 'inference':
        reader = getattr(config, 'upstream_inference_direct', None)
        if callable(reader):
            try:
                if reader() is True:
                    return 'direct'
            except Exception:  # noqa: BLE001 —— 读取失败保持 inherit 旧行为
                pass
    return mode


def failover_mode(klass: str) -> str:
    cfg = _routing_cfg()
    key = 'inference_failover' if klass == 'inference' else 'account_failover'
    mode = str(cfg.get(key) or 'fail_closed').lower()
    return mode if mode in FAILOVER_MODES else 'fail_closed'


def sticky_mode() -> str:
    mode = str(_routing_cfg().get('sticky_mode') or 'window').lower()
    return mode if mode in STICKY_MODES else 'window'


def _failover_label(klass: str) -> str:
    return failover_mode(klass)


def _is_direct_route(route: str) -> bool:
    # route:direct / route:global 是「用户真的建了同名代理线路」的加前缀标签，
    # 它们是代理而不是内部哨兵，不能按直连处理。
    return route in (DIRECT_LABEL, config.DIRECT_ROUTE)


def _is_health_tracked(route: str) -> bool:
    """线路健康冷却只跟踪具名代理线路；直连与全局兜底代理不参与冷却。"""
    return bool(route) and not _is_direct_route(route) and route != GLOBAL_LABEL


def _raw_route_name(route: str) -> str:
    """对外标签 → 线路表里的原始名字（用于健康/冷却/排除集合匹配）。"""
    label = str(route or '')
    if label.startswith('route:') and label[6:] in _RESERVED_LABELS:
        return label.split(':', 1)[1]
    return label


def _health_key(route: str) -> str:
    """健康/冷却表键：使用标签（真实线路的 direct/global 旧名已加 route: 前缀）。"""
    return str(route or '')


# ── 线路健康 / 失败冷却 ────────────────────────────────────────────────
_HEALTH_LOCK = threading.Lock()
_HEALTH: dict[str, dict] = {}
_HEALTH_TARGETS: dict[str, int] = {}
_HEALTH_STAMP: tuple | None = None


def _sync_health_targets() -> None:
    """换址或改凭据后，同名新线路不能沿用旧地址的冷却。权重调整保留健康记录。"""
    global _HEALTH_STAMP, _HEALTH_TARGETS
    stamp = config._inference_config_stamp()
    if stamp == _HEALTH_STAMP:
        return
    with _HEALTH_LOCK:
        if stamp == _HEALTH_STAMP:
            return
        # 仅在内存中比较同一进程内的地址标识，不把地址或标识放进健康快照。
        targets = {_route_label(name): hash(url) for name, url in config.proxy_routes().items()}
        for name in list(_HEALTH):
            if _HEALTH_TARGETS.get(name) != targets.get(name):
                del _HEALTH[name]
        _HEALTH_TARGETS, _HEALTH_STAMP = targets, stamp


def _health_cfg() -> tuple[int, int]:
    cfg = _routing_cfg()
    try:
        threshold = max(1, int(cfg.get('failure_threshold') or 1))
    except (TypeError, ValueError):
        threshold = 1
    try:
        cooldown = max(0, int(cfg.get('failure_cooldown_seconds') or 0))
    except (TypeError, ValueError):
        cooldown = 0
    return threshold, cooldown


def is_cooling(route: str, now: float | None = None) -> bool:
    if not _is_health_tracked(route):
        return False
    _sync_health_targets()
    key = _health_key(route)
    ts = time.time() if now is None else now
    with _HEALTH_LOCK:
        rec = _HEALTH.get(key)
        return bool(rec and float(rec.get('until') or 0) > ts)


def cooling_routes(now: float | None = None) -> set[str]:
    _sync_health_targets()
    ts = time.time() if now is None else now
    with _HEALTH_LOCK:
        return {name for name, rec in _HEALTH.items()
                if float(rec.get('until') or 0) > ts}


def _safe_error(error: object) -> str:
    """运行时健康记录只保留错误类型/短码，剥离可能的 URL 凭据。"""
    text = str(error or '')
    if not text:
        return ''
    if '://' in text:
        # 地址中的用户名、密码、查询参数和路径都有可能携带凭据。
        return '***@***'
    from ..logsafe import redact_log_text
    return redact_log_text(text, 120)


def note_failure(route: str, error: str = '') -> bool:
    """记一次传输层失败；返回是否由此进入冷却（用于精确日志）。"""
    if not _is_health_tracked(route):
        return False
    _sync_health_targets()
    route = _health_key(route)
    threshold, cooldown = _health_cfg()
    ts = time.time()
    newly = False
    with _HEALTH_LOCK:
        if route not in _HEALTH and len(_HEALTH) >= 2000:
            # 上限：线路表增删时不让健康表无限增长；淘汰最久未活动的条目。
            oldest = min(_HEALTH, key=lambda k: float(_HEALTH[k].get('last_failure_at') or 0))
            _HEALTH.pop(oldest, None)
        rec = _HEALTH.setdefault(route, {
            'fails': 0, 'until': 0.0, 'last_error': '',
            'last_failure_at': 0.0, 'last_success_at': 0.0,
            'successes': 0, 'latency_ms': None,
        })
        # 上一轮冷却已结束：从 1 重新计数，避免冷却刚解除就立刻再次熔断。
        if float(rec.get('until') or 0) and float(rec['until']) <= ts:
            rec['fails'] = 0
            rec['until'] = 0.0
        rec['fails'] = int(rec.get('fails') or 0) + 1
        rec['last_failure_at'] = ts
        rec['last_error'] = _safe_error(error)
        if cooldown > 0 and rec['fails'] >= threshold:
            rec['until'] = ts + cooldown
            newly = True
    if newly:
        logger.warning('出口线路 %s 连续失败 %d 次，进入冷却 %ds（failover=%s）',
                       route, threshold, cooldown, failover_mode('account'))
    return newly


def note_success(route: str, latency_ms: int | None = None) -> None:
    if not _is_health_tracked(route):
        return
    _sync_health_targets()
    route = _health_key(route)
    ts = time.time()
    with _HEALTH_LOCK:
        rec = _HEALTH.setdefault(route, {
            'fails': 0, 'until': 0.0, 'last_error': '',
            'last_failure_at': 0.0, 'last_success_at': 0.0,
            'successes': 0, 'latency_ms': None,
        })
        rec['fails'] = 0
        rec['until'] = 0.0
        rec['successes'] = int(rec.get('successes') or 0) + 1
        rec['last_success_at'] = ts
        if latency_ms is not None and latency_ms >= 0:
            try:
                rec['latency_ms'] = int(latency_ms)
            except (TypeError, ValueError):
                pass


def health_snapshot() -> dict[str, dict]:
    _sync_health_targets()
    ts = time.time()
    with _HEALTH_LOCK:
        return {
            name: {**rec, 'cooling': float(rec.get('until') or 0) > ts}
            for name, rec in _HEALTH.items()
        }


def reset_health() -> None:
    global _HEALTH_STAMP
    with _HEALTH_LOCK:
        _HEALTH.clear()
        _HEALTH_TARGETS.clear()
        _HEALTH_STAMP = None


# ── 路由决定 ───────────────────────────────────────────────────────────
def _pool_pick(auth: dict, exclude: frozenset[str] | set[str] = frozenset()
               ) -> tuple[str | None, str]:
    """从启用中的代理池挑一条（健康过滤 + 粘性），失败返回 (None, '')。"""
    available = config.pool_routes()
    excluded = {_raw_route_name(name) for name in exclude}
    candidates = [name for name in available if name not in excluded]
    if not candidates:
        return None, ''
    # 走 config 的公开访问器/既有选择器，保持策略与测试打桩口径一致。
    picker = getattr(config, '_sticky_pick', None)
    if callable(picker):
        chosen = picker(auth, candidates)
    else:
        chosen = config.choose_pool_route(candidates)
    if not chosen or chosen not in available:
        return None, ''
    config._validate_route(chosen, available[chosen])
    config.note_route_use(chosen)
    return config._render_for(auth, available[chosen]), chosen


def _failover_decision(auth: dict, klass: str, failed_route: str) -> RouteDecision | None:
    mode = failover_mode(klass)
    if mode == 'direct':
        return RouteDecision('', DIRECT_LABEL, 'failover-direct', klass, mode, explicit=True)
    if mode == 'pool':
        if not config.proxy_pool_config().get('enabled'):
            return None
        exclude = {_raw_route_name(x) for x in cooling_routes()} | {_raw_route_name(failed_route)}
        try:
            proxy, route = _pool_pick(auth, exclude)
        except Exception:  # noqa: BLE001 —— 切换失败时保持 fail-closed
            proxy, route = None, ''
        if route:
            return RouteDecision(proxy, _route_label(route), 'failover-pool', klass, mode,
                                 explicit=True)
    return None


def _apply_health(auth: dict, klass: str, proxy: str | None, route: str,
                  source: str, *, explicit: bool = False) -> RouteDecision:
    mode = failover_mode(klass)
    if route and is_cooling(route):
        alt = _failover_decision(auth, klass, route)
        if alt is not None:
            logger.warning('出口线路 %s 冷却中，按 failover=%s 切换到 %s',
                           route, mode, alt.route)
            return alt
        raise EgressError(
            f'出口线路 {route} 连续失败后处于冷却期（failover={mode}，不自动直连泄漏出口）；'
            f'请等待冷却结束、检查线路，或显式设置 failover=pool/direct')
    return RouteDecision(proxy, route, source, klass, mode, explicit=explicit)


_TRANSPORT_ERROR_NAMES = frozenset({
    'ConnectError', 'ConnectTimeout', 'ReadTimeout', 'WriteTimeout',
    'ReadError', 'WriteError', 'RemoteProtocolError', 'NetworkError',
    'TimeoutError', 'ConnectionError', 'OSError',
})


def _is_transport_error(exc: BaseException) -> bool:
    """只有链路异常计入冷却。HTTP 拒绝、代理策略拒绝和本端校验失败均不计入。"""
    if isinstance(exc, PermissionError) or type(exc).__name__ == 'SSLCertVerificationError':
        return False
    if type(exc).__name__ in ('ConnectError', 'ConnectTimeout') and not _can_failover(exc):
        return False
    return any(cls.__name__ in _TRANSPORT_ERROR_NAMES for cls in type(exc).__mro__)


def _can_failover(exc: BaseException) -> bool:
    """仅对建连失败换线。读写异常时上游可能已经处理，代理拒绝也不得换线绕过。"""
    cause = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if (getattr(cause, 'response', None) is not None
                or type(cause).__name__ in ('ProxyError', 'SSLCertVerificationError', 'PermissionError')):
            return False
        cause = cause.__cause__ or cause.__context__
    # 旧版自定义客户端用 ConnectionError 表示建连失败。它的子类中还有断流、
    # 写入失败等异常，不能用 isinstance 将这些异常当成未发送。
    return type(exc) in (ConnectionError, ConnectionRefusedError) or type(exc).__name__ in (
        'ConnectError', 'ConnectTimeout',
    )


def select_route(auth: dict, klass: str = 'account') -> RouteDecision:
    """按流量类别解析本次出站路线（含健康冷却与显式故障切换）。"""
    kind = 'inference' if klass == 'inference' else 'account'
    mode = traffic_mode(kind)
    if mode == 'direct':
        return RouteDecision('', DIRECT_LABEL, 'class-direct', kind, failover_mode(kind),
                             explicit=True)
    # 只有池中所有候选线路都在冷却时才允许按策略切换。绑定线路缺失、停用、
    # 配置错误均原样拒绝，避免根据用户可控的线路名或错误文案决定是否直连。
    cooling = {_raw_route_name(x) for x in cooling_routes()}
    try:
        proxy, route, source = config.resolve_account_proxy_route(
            auth, require_proxy=mode == 'proxy',
            exclude=frozenset(cooling) if cooling else None)
    except config.ProxyPoolCooling as exc:
        alt = _failover_decision(auth, kind, '')
        if alt is not None:
            return alt
        raise EgressError(
            f'代理池所有线路均处于冷却期（failover={failover_mode(kind)}），'
            f'已拒绝发出请求') from exc
    label = _decision_label(route, source)
    return _apply_health(auth, kind, proxy, label, source, explicit=proxy is not None)


# ── 请求级路由上下文与客户端包装 ─────────────────────────────────────
import contextvars as _contextvars

_REQUEST_ROUTE: _contextvars.ContextVar[str] = _contextvars.ContextVar(
    'wb_egress_route', default='')


def set_current_route(route: str) -> None:
    """为当前请求任务记录出口标签（_record / 日志在无显式参数时读取）。"""
    _REQUEST_ROUTE.set(str(route or ''))


def current_request_route() -> str:
    return _REQUEST_ROUTE.get() or ''


def route_of(client: object) -> str:
    """取客户端包装上的出口标签；没有则返回空串。"""
    return str(getattr(client, 'egress_route', '') or '')


def hop_route_label(upstream: dict | None) -> str:
    """管理端 → 上游这一跳的兜底出口标签（日志用；不包含代理地址）。

    能拿到实际客户端时优先用 ``route_of(client)``（代理池线路名）；这里只
    在尚未构造客户端（错误路径）或 inherit 未改变调用形状时使用。proxy 模式
    配了代理池时返回 ``pool``，避免误记成 direct。
    """
    from urllib.parse import urlsplit
    from .. import upstreamsvc
    if upstreamsvc.uses_local_group_pool(upstream):
        # 本端分组直接发出请求。创建客户端前尚无实际出口，不能记成上游内网跳。
        return ''
    base = str((upstream or {}).get('base_url') or '').strip()
    host = ''
    try:
        host = urlsplit(base).hostname or ''
    except ValueError:
        host = ''
    if host and config._is_internal_host(host):       # noqa: SLF001 —— 同一份内网判断
        return 'internal'
    mode = configured_traffic_mode('inference')
    if mode == 'direct':
        return DIRECT_LABEL
    if config.global_http_proxy():
        return GLOBAL_LABEL
    if mode == 'proxy':
        return 'pool' if config.proxy_pool_config().get('enabled') else ''
    return DIRECT_LABEL


class BoundClient:
    """按流量类别绑定出口的客户端包装。

    · 每类流量（inference/account）的出口由 `select_route` 决定后绑定到这里；
    · 并发/速率限制在真正发请求前排队；
    · 仅在建连失败且显式允许时，按 failover 策略换线一次
      （pool=池内换线 / direct=显式允许直连 / fail_closed=抛出明确错误）；
    · 收到任何 HTTP 响应（含 4xx/5xx）视为线路可达，记录延迟样本；
    · 其余属性透传给底层 httpx 客户端。
    """

    def __init__(self, client, decision: RouteDecision, *, auth: dict | None = None,
                 uid: str = '', klass: str = '',
                 timeout=None, connect=None, lane: str = '') -> None:
        self._client = client
        self.decision = decision
        self.egress_route = decision.route
        self.egress_uid = str(uid or '')
        # 流量类别以调用方显式 klass 为准；未传入时回退 decision.klass，避免
        # hop 客户端默认成 account 导致 failover 策略/限流按另一类别执行。
        self.egress_kind = klass if klass else (decision.klass or 'account')
        self.egress_failover = decision.failover
        self._auth = dict(auth or {})
        self._timeout = timeout
        self._connect = connect
        self._lane = lane
        self._entered_client = None
        self._streams: set[ProxiedResponse] = set()
        self.before_request = None
        self._scope = ''

    def __getattr__(self, name: str):
        return getattr(self._request_client, name)

    @property
    def _request_client(self):
        return self._entered_client if self._entered_client is not None else self._client

    async def __aenter__(self):
        # 客户端可能发送多次请求或同时打开几个流。每次发送单独排队，不能共用
        # 一个上下文名额。尤其不要在尚未进入客户端的情况下排队丢失池借用。
        enter = getattr(self._client, '__aenter__', None)
        if callable(enter):
            try:
                self._entered_client = await enter()
            except BaseException:
                await _close_client(self._client)
                raise
        return self

    async def _close_streams(self) -> None:
        cancelled = None
        for response in tuple(self._streams):
            try:
                await response.aclose()
            except asyncio.CancelledError as exc:
                cancelled = exc
            except Exception:  # noqa: BLE001 —— 继续归还其它请求
                pass
        if cancelled is not None:
            raise cancelled

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        try:
            await self._close_streams()
        finally:
            # _BorrowedClient 的 __aenter__ 返回共享的原始客户端。只能退出借用包装。
            self._entered_client = None
            exit_ = getattr(self._client, '__aexit__', None)
            if callable(exit_):
                await exit_(exc_type, exc, tb)
            else:
                await _close_client(self._client)
        return False

    async def aclose(self) -> None:
        try:
            await self._close_streams()
        finally:
            await _close_client(self._client)

    async def _send(self, method: str, *args, stream: bool = False, **kwargs):
        return await attempt_request(self, method, *args, stream=stream, **kwargs)

    async def post(self, *args, **kwargs):
        return await self._send('post', *args, **kwargs)

    async def get(self, *args, **kwargs):
        return await self._send('get', *args, **kwargs)

    async def put(self, *args, **kwargs):
        return await self._send('put', *args, **kwargs)

    async def delete(self, *args, **kwargs):
        return await self._send('delete', *args, **kwargs)

    async def head(self, *args, **kwargs):
        return await self._send('head', *args, **kwargs)

    async def patch(self, *args, **kwargs):
        return await self._send('patch', *args, **kwargs)

    async def options(self, *args, **kwargs):
        return await self._send('options', *args, **kwargs)

    async def request(self, method: str, *args, **kwargs):
        return await self._send('request', method, *args, **kwargs)

    async def send(self, req, *, stream: bool = False, **kwargs):
        return await self._send('send', req, stream=stream, **kwargs)

    def stream(self, method: str, url: str, **kwargs):
        """`async with client.stream(method, url, ...) as resp:` 兼容封装。

        httpx 的 `stream()` 是上下文管理器；这里转成基于 attempt_request 的
        异步上下文，使媒体/测活等调用同样享受健康记录、限流与 failover，
        避免 `__getattr__` 直接透传底层 httpx 而绕过这些逻辑。
        """
        bound = self

        class _StreamCtx:
            def __init__(self):
                self._resp = None

            async def __aenter__(self):
                self._resp = await attempt_request(bound, 'stream', method, url,
                                                   stream=True, **kwargs)
                return self._resp

            async def __aexit__(self, exc_type, exc, tb):
                if self._resp is not None:
                    try:
                        await self._resp.aclose()
                    finally:
                        self._resp = None
                return False

        return _StreamCtx()



def wrap_client(client, decision: RouteDecision, *, auth: dict | None = None,
                uid: str = '', klass: str = '',
                timeout=None, connect=None, lane: str = '') -> BoundClient:
    if isinstance(client, BoundClient):
        return client
    return BoundClient(client, decision, auth=auth, uid=uid, klass=klass,
                       timeout=timeout, connect=connect, lane=lane)


def _base_http_client(decision: RouteDecision, *, timeout, connect, lane: str = ''):
    """按历史调用形状创建底层 httpx 客户端（不增加多余关键字）。

    · 决策为「沿用默认」（proxy=None 且 source=direct/inherit 未显式绑定时）只传
      ``(timeout, connect, lane?)``，与历史调用一字不差；
    · 决策为显式直连（proxy=''）时传 ``proxy=''``，强制绕过全局代理；
    · 决策为某条代理时传 ``proxy=<地址>``。
    """
    kwargs: dict = {'connect': connect}
    if lane:
        kwargs['lane'] = lane
    if decision.proxy is None and not decision.explicit:
        return config.http_client(timeout, **kwargs)
    return config.http_client(timeout, proxy=decision.proxy or '', **kwargs)


def open_client(auth: dict, klass: str, *, timeout, connect, lane: str = '') -> 'BoundClient':
    """解析路线并返回绑定该路线的客户端（同步：与 config.http_client 一致）。"""
    kind = 'inference' if klass == 'inference' else 'account'
    decision = select_route(auth, kind)
    client = _base_http_client(decision, timeout=timeout, connect=connect, lane=lane)
    uid = str(auth.get('uid') or '') if isinstance(auth, dict) else ''
    bound = BoundClient(client, decision, auth=auth if isinstance(auth, dict) else {},
                        uid=uid, klass=kind, timeout=timeout, connect=connect, lane=lane)
    bound._scope = 'account'
    return bound


def _check_dispatch_route(bound: BoundClient, decision: RouteDecision) -> None:
    """排队期间配置可能变更。只复核原线路，不重新选号或把失效绑定改成默认出口。"""
    if not bound._scope:
        return
    hop = bound._scope == 'hop'
    mode = (configured_traffic_mode if hop else traffic_mode)(bound.egress_kind)
    source = decision.source
    if ((mode == 'direct') != (source == 'class-direct')
            or (mode == 'proxy' and source in ('direct', 'bound-direct'))):
        raise EgressError('流量出口策略已变更，未发送请求')
    if source.startswith('failover-') and failover_mode(bound.egress_kind) != decision.failover:
        raise EgressError('出口故障切换策略已变更，未发送请求')
    if source in ('direct', 'global'):
        if (config.global_http_proxy() or '') != (decision.proxy or ''):
            raise EgressError('全局出口配置已变更，未发送请求')
        if not hop and config.proxy_pool_config()['enabled'] and config.pool_routes():
            raise EgressError('代理池配置已变更，未发送请求')
    if source in ('pool', 'failover-pool') and not config.proxy_pool_config()['enabled']:
        raise EgressError('代理池已停用，未发送请求')
    if source in ('bound', 'pool', 'failover-pool'):
        name = _raw_route_name(decision.route)
        entry = config._raw_routes().get(name)
        if (not entry or not entry['enabled'] or name in config.RESERVED_PROXY_ROUTES
                or config._render_for(bound._auth, entry['url']) != decision.proxy):
            raise EgressError('代理线路已停用、移除或地址已变更，未发送请求')
        if is_cooling(decision.route):
            raise EgressError('代理线路已进入冷却，未发送请求')
    if source.startswith('failover-') and bound._auth.get('proxy'):
        # 备用出口不能绕过排队期间对原绑定的停用和删除。
        name = str(bound._auth['proxy']).strip()
        entry = config._raw_routes().get(name)
        if (not entry or not entry['enabled'] or
                (bound.decision.source == 'bound'
                 and config._render_for(bound._auth, entry['url']) != bound.decision.proxy)):
            raise EgressError('账号绑定的代理线路已变更，未发送请求')


async def _close_client(client) -> None:
    close = getattr(client, 'aclose', None)
    if callable(close):
        try:
            result = close()
            if isawaitable(result):
                await result
        except Exception:  # noqa: BLE001 —— 清理错误不能覆盖原始异常
            pass


class ProxiedResponse:
    """流、所用线路和名额一一对应，直到读完、关闭或取消。"""

    def __init__(self, resp, bound: BoundClient, *, route: str, latency_ms: int,
                 state: dict, stream_ctx, alternate) -> None:
        self._resp = resp
        self._bound = bound
        self._route = route
        self._latency_ms = latency_ms
        self._state = state
        self._stream_ctx = stream_ctx
        self._alternate = alternate
        bound._streams.add(self)

    def __getattr__(self, name: str):
        return getattr(self._resp, name)

    async def _finish(self, error: BaseException | None = None) -> None:
        if self._state is None:
            return
        state, self._state = self._state, None
        self._bound._streams.discard(self)
        try:
            if error is None:
                note_success(self._route, self._latency_ms)
            elif _is_transport_error(error):
                note_failure(self._route, type(error).__name__)
            if self._stream_ctx is not None:
                await self._stream_ctx.__aexit__(None, None, None)
            else:
                await self._resp.aclose()
        finally:
            limiter.release(state)
            await _close_client(self._alternate)

    async def _iterate(self, method: str, *args, **kwargs):
        try:
            async for chunk in getattr(self._resp, method)(*args, **kwargs):
                yield chunk
        except BaseException as exc:
            await self._finish(exc)
            raise
        else:
            await self._finish()

    def aiter_bytes(self, *args, **kwargs):
        return self._iterate('aiter_bytes', *args, **kwargs)

    def aiter_raw(self, *args, **kwargs):
        return self._iterate('aiter_raw', *args, **kwargs)

    def aiter_text(self, *args, **kwargs):
        return self._iterate('aiter_text', *args, **kwargs)

    def aiter_lines(self):
        return self._iterate('aiter_lines')

    async def aread(self) -> bytes:
        try:
            data = await self._resp.aread()
        except BaseException as exc:
            await self._finish(exc)
            raise
        await self._finish()
        return data

    async def aclose(self) -> None:
        await self._finish()


async def _invoke(client, method: str, args, kwargs, stream: bool):
    if method == 'stream':
        ctx = client.stream(*args, **kwargs)
        if isawaitable(ctx):
            ctx = await ctx
        return await ctx.__aenter__(), ctx
    if method == 'send':
        kwargs = {**kwargs, 'stream': stream}
    return await getattr(client, method)(*args, **kwargs), None


async def attempt_request(bound: BoundClient, method: str, *args,
                          stream: bool = False, **kwargs):
    """逐请求限流。只有确认尚未发出业务请求的建连故障可以切换一次。

    备用客户端仅属于本次请求，不能改变其它请求的绑定或提前关掉仍在读取的流。
    等待名额后再次校验调用方提供的账号限制，拒绝和取消均不触发故障切换。
    """
    decision = bound.decision
    for retry in (False, True):
        route = decision.route
        state = await limiter.acquire(route=route, account_id=bound.egress_uid,
                                      klass=bound.egress_kind)
        alternate = None
        try:
            if bound.before_request is not None:
                check = bound.before_request()
                if isawaitable(check):
                    await check
            _check_dispatch_route(bound, decision)
            if retry:
                # 不能在等待名额期间沿用已被撤销的直连或换线授权。
                if failover_mode(bound.egress_kind) != decision.failover:
                    raise EgressError('出口故障切换策略已变更，请重试')
                alternate = _base_http_client(decision, timeout=bound._timeout,
                                              connect=bound._connect, lane=bound._lane)
            client = alternate if retry else bound._request_client
            bound.egress_route = route
            started = time.monotonic()
            try:
                resp, ctx = await _invoke(client, method, args, kwargs, stream)
            except Exception as exc:
                transport = _is_transport_error(exc)
                if transport:
                    note_failure(route, type(exc).__name__)
                if (not retry and _can_failover(exc)
                        and decision.failover != 'fail_closed'
                        and failover_mode(bound.egress_kind) == decision.failover
                        and not kwargs.get('follow_redirects')):
                    alt = alternate_route(bound._auth, bound.egress_kind, route)
                    if alt is not None and alt.route != route and alt.failover == decision.failover:
                        logger.warning('出口 %s 建连失败（%s），按 failover=%s 切换到 %s',
                                       route, type(exc).__name__, decision.failover, alt.route)
                        decision = alt
                        continue
                if retry and transport:
                    raise EgressError(
                        f'出口 {route} 故障切换后仍失败（{type(exc).__name__}），'
                        '已停止重试，请检查代理配置') from exc
                if transport and decision.failover == 'fail_closed' and is_cooling(route):
                    raise EgressError(
                        f'出口 {route} 连续失败已进入冷却（{type(exc).__name__}），'
                        'fail-closed，已停止重试，请检查代理配置') from exc
                raise
            latency_ms = int((time.monotonic() - started) * 1000)
            if stream:
                wrapped = ProxiedResponse(resp, bound, route=route, latency_ms=latency_ms,
                                          state=state, stream_ctx=ctx, alternate=alternate)
                state = None  # 由流式响应统一归还名额和备用客户端
                return wrapped
            note_success(route, latency_ms)
            return resp
        finally:
            if state is not None:
                limiter.release(state)
                await _close_client(alternate)


def upstream_hop_client(upstream: dict | None, *, timeout, connect, klass: str = 'inference'):
    """管理端 → 上游转发用的客户端：按流量类别决定是否强制直连/走全局代理。

    ``None``（inherit）时不改变既有调用形状；返回值总是带 ``egress_route`` 标签的
    包装（仅用于日志，不改变底层池复用键）。
    """
    decision = hop_decision(klass, upstream=upstream)
    kind = 'inference' if klass == 'inference' else 'account'
    if decision is None:
        cfg = _routing_cfg()
        if not (cfg.get('exit_concurrency') or cfg.get('exit_rate_per_min')
                or failover_mode(kind) != 'fail_closed') or hop_route_label(upstream) == 'internal':
            return config.http_client(timeout, connect=connect)
        proxy = config.global_http_proxy() or None
        label = GLOBAL_LABEL if proxy else DIRECT_LABEL
        decision = RouteDecision(proxy, label, label, kind, failover_mode(kind))
    client = _base_http_client(decision, timeout=timeout, connect=connect)
    bound = wrap_client(client, decision, klass=kind, timeout=timeout, connect=connect)
    bound._scope = 'hop'
    return bound


def alternate_route(auth: dict, klass: str, failed_route: str) -> RouteDecision | None:
    """一次传输失败后可重试的候选路线（由 failover 策略显式决定）。"""
    if not failed_route or failed_route == DIRECT_LABEL:
        return None
    alt = _failover_decision(auth, 'inference' if klass == 'inference' else 'account',
                             failed_route)
    if alt is not None:
        return alt
    # 同一类别里其它池线路若不在冷却，也可能作为 pool 故障切换的候选。
    return None


def hop_decision(klass: str = 'inference', *, upstream: dict | None = None
                 ) -> RouteDecision | None:
    """管理端 → 上游这一跳的模式；``None`` 表示沿用既有默认（不改调用形状）。

    目标为内网/本机地址时，`_proxy_transport` 本来就强制直连（代理绕不回内网），
    这里直接返回显式直连，不因全局代理/代理池配置而报错；公网目标才按类别选
    全局代理或代理池线路，均无可用出口时明确报错（proxy 模式不静默直连）。
    """
    kind = 'inference' if klass == 'inference' else 'account'
    # 该跳只按显式分类配置走 direct/proxy；不跟随 upstream.inference_direct
    # （后者只影响上游向腾讯发起的生成请求，以及本地分组池推理）。
    mode = configured_traffic_mode(kind)
    base = str((upstream or {}).get('base_url') or '').strip()
    host = ''
    try:
        from urllib.parse import urlsplit
        host = urlsplit(base).hostname or ''
    except ValueError:
        host = ''
    internal = bool(host and config._is_internal_host(host))
    if mode == 'direct':
        return RouteDecision('', DIRECT_LABEL, 'class-direct', kind, failover_mode(kind),
                             explicit=True)
    if mode == 'proxy':
        if internal:
            return RouteDecision('', DIRECT_LABEL, 'internal-direct', kind,
                                 failover_mode(kind), explicit=True)
        global_proxy = config.global_http_proxy()
        if global_proxy:
            config._validate_route('全局上游代理', global_proxy)
            return RouteDecision(global_proxy, GLOBAL_LABEL, 'global', kind,
                                 failover_mode(kind), explicit=True)
        if config.proxy_pool_config().get('enabled'):
            try:
                proxy, route = _pool_pick({}, {_raw_route_name(x) for x in cooling_routes()})
            except Exception:  # noqa: BLE001
                proxy, route = None, ''
            if route:
                return RouteDecision(proxy, _route_label(route), 'pool', kind,
                                     failover_mode(kind), explicit=True)
        raise EgressError('当前流量类别要求走代理，但管理端到上游这一跳没有可用的出口代理'
                          '（全局出口代理为空，代理池关闭或无可用线路）；请配置全局出口代理/'
                          '代理池，或把该类别的模式改为 inherit/direct')
    return None


# ── 每账号 / 每出口并发与速率限制 ───────────────────────────────────────
class ExitLimiter:
    """进程内限流器：每账号并发、每出口并发与每出口每分钟速率。

    所有上限为 0 时快速放行（保持既有行为）。信号量按事件循环隔离，跨循环
    不会复用绑定旧循环的对象。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sems: dict[tuple[int, str, str], tuple[asyncio.Semaphore, int]] = {}
        self._times: dict[str, deque[float]] = {}

    def reset(self) -> None:
        with self._lock:
            self._sems.clear()
            self._times.clear()

    def _sem(self, kind: str, key: str, limit: int) -> asyncio.Semaphore:
        loop_id = id(asyncio.get_running_loop())
        cache_key = (loop_id, kind, key)
        with self._lock:
            entry = self._sems.get(cache_key)
            if entry is not None and entry[1] == limit:
                return entry[0]
            sem = asyncio.Semaphore(limit)
            self._sems[cache_key] = (sem, limit)
            return sem

    async def _rate_wait(self, route: str, rate: int) -> None:
        if rate <= 0 or not route:
            return
        while True:
            now = time.monotonic()
            with self._lock:
                dq = self._times.setdefault(route, deque())
                while dq and now - dq[0] >= 60.0:
                    dq.popleft()
                if len(dq) < rate:
                    dq.append(now)
                    return
                wait = max(0.01, 60.0 - (now - dq[0]))
            await asyncio.sleep(min(wait, 5.0))

    def release(self, state: dict) -> None:
        """释放 `acquire()` 占用的名额（幂等；可在同步代码里调用）。"""
        acquired = state.get('acquired') or []
        state['acquired'] = []
        for sem in reversed(acquired):
            sem.release()

    async def acquire(self, *, route: str = '', account_id: str = '', klass: str = '') -> dict:
        """获取并发/速率名额并返回释放标记（配合 `release` 使用）。

        不用 async contextmanager：流式响应需要在另一个任务/协程里释放，
        异步生成器的 `__aexit__` 不能在同步 `aclose()` 路径里安全驱动。
        """
        cfg = _routing_cfg()
        try:
            exit_limit = max(0, int(cfg.get('exit_concurrency') or 0))
            rate = max(0, int(cfg.get('exit_rate_per_min') or 0))
            account_limit = max(0, int(cfg.get('account_concurrency') or 0))
        except (TypeError, ValueError):
            exit_limit = rate = account_limit = 0
        state = {'acquired': []}
        if exit_limit <= 0 and rate <= 0 and (account_limit <= 0 or not account_id):
            return state
        try:
            if account_limit > 0 and account_id:
                sem = self._sem('account', account_id, account_limit)
                await sem.acquire()
                state['acquired'].append(sem)
            if exit_limit > 0 and route:
                sem = self._sem('exit', route, exit_limit)
                await sem.acquire()
                state['acquired'].append(sem)
            await self._rate_wait(route, rate)
            return state
        except BaseException:
            self.release(state)
            raise

    @asynccontextmanager
    async def guard(self, *, route: str = '', account_id: str = '', klass: str = ''):
        state = await self.acquire(route=route, account_id=account_id, klass=klass)
        try:
            yield state
        finally:
            self.release(state)


limiter = ExitLimiter()


# ── 容量评估与警告 ─────────────────────────────────────────────────────
_LAST_WARN: str = ''
_WARN_LOCK = threading.Lock()


def capacity_report(account_count: int, enabled_routes: int,
                    bound_counts: dict[str, int] | None = None,
                    inference_mode: str | None = None,
                    account_mode: str | None = None) -> dict:
    """估算出口是否够用并给出可执行警告（不改变路由行为）。"""
    cfg = _routing_cfg()
    try:
        per_exit = max(1, int(cfg.get('max_accounts_per_exit') or 1))
    except (TypeError, ValueError):
        per_exit = 1
    count = max(0, int(account_count or 0))
    exits = max(0, int(enabled_routes or 0))
    recommended = (count + per_exit - 1) // per_exit if count else 0
    warnings: list[str] = []
    inf_mode = inference_mode or traffic_mode('inference')
    acc_mode = account_mode or traffic_mode('account')
    if count and inf_mode == 'direct' and count > per_exit:
        warnings.append(
            f'API 推理当前为 direct（直连）：{count} 个账号共用本机出口 IP，'
            f'软件无法凭空增加 IP；若担心上游按 IP 聚类，请为推理配置代理池'
            f'（至少 {recommended} 个出口，每出口建议 ≤{per_exit} 个账号）')
    if count and exits == 0 and (count > per_exit or inf_mode != 'direct' or acc_mode != 'direct'):
        warnings.append(
            f'当前没有已启用的代理出口，{count} 个账号将全部共用一个出口 IP（单 IP 风险）')
    elif count and exits and count > exits * per_exit:
        warnings.append(
            f'{count} 个账号只有 {exits} 个代理出口（每出口建议 ≤{per_exit} 个），'
            f'单出口多账号仍是单 IP 风险；建议至少扩容到 {recommended} 个出口')
    bound = bound_counts or {}
    for route, n in sorted(bound.items()):
        if n > per_exit:
            warnings.append(
                f'线路 {config.safe_route_name(route)} 绑定了 {n} 个账号（阈值 {per_exit}）：同一出口 IP 上的'
                f'账号会被上游按 IP 聚类，建议拆分到更多出口')
    return {
        'accounts': count,
        'enabled_routes': exits,
        'max_accounts_per_exit': per_exit,
        'recommended_exits': recommended,
        'inference_mode': inf_mode,
        'account_mode': acc_mode,
        'warnings': warnings,
        'ok': not warnings,
    }


def warn_capacity(report: dict) -> bool:
    """把容量警告写进日志（同一组内容只打一次，避免读接口刷屏）。"""
    global _LAST_WARN
    warnings = list(report.get('warnings') or [])
    if not warnings:
        return False
    signature = '|'.join(sorted(warnings))
    with _WARN_LOCK:
        if signature == _LAST_WARN:
            return False
        _LAST_WARN = signature
    for line in warnings:
        logger.warning('出口容量警告：%s', line)
    return True


def is_egress_error(exc: BaseException | None) -> bool:
    """异常链里是否包含出口策略错误（登录/网关判定本地拒绝、未到上游用）。"""
    cause = exc
    seen = set()
    while cause is not None and id(cause) not in seen:
        seen.add(id(cause))
        if isinstance(cause, EgressError):
            return True
        cause = cause.__cause__
    return False


def reset_runtime_state() -> None:
    """测试隔离：清空健康表、限流器与警告去重状态。"""
    global _LAST_WARN
    reset_health()
    limiter.reset()
    with _WARN_LOCK:
        _LAST_WARN = ''
    setter = getattr(config, 'set_runtime_inference_direct', None)
    if callable(setter):
        setter(None)


def weighted_hash_pick(uid: str, names: list[str], weights: dict[str, int]) -> str:
    """按 uid 稳定映射到某条线路（加权 rendezvous 哈希）。

    每个账号对每条线路独立算一个伪随机分数，取分数最高者；同一 uid + 同一
    线路集合结果稳定。增删一条线路时，只有原本归到该线路（或新线路抢到）的
    账号会移动，其余账号保持原出口，避免「加一条线就整池换 IP」。
    """
    if not names:
        return ''
    best_name = ''
    best_score = -1
    for name in sorted(names):
        weight = max(1, int(weights.get(name, 100)))
        digest = hashlib.sha256(f'{uid}\x00{name}'.encode('utf-8')).digest()
        # 权重越大分数区间越大：把 64bit 随机值缩放后再按权重取对数加权。
        unit = max(1e-12, (int.from_bytes(digest[:8], 'big') + 1) / float(1 << 64))
        score = weight / -math.log(unit)
        if score > best_score:
            best_score = score
            best_name = name
    return best_name
