"""聊天（生成）请求是否走账号绑定 SOCKS5 的全局开关。

对应上游 config.json 的 `upstream.inference_direct`（布尔）：
  · chat_uses_socks = True  → inference_direct = False：生成请求沿用账号绑定 SOCKS5；
  · chat_uses_socks = False → inference_direct = True ：生成请求直连（账号任务仍走绑定线路）。

复用 `wb2api.load_upstream_config` / `save_upstream_config`：同一把配置锁、同一份
字段校验（只接受真布尔）、只改 `upstream.inference_direct`，不碰 proxies 等其它键。
热重载/重启由路由层沿用代理线路的 `reload.proxy_routes_changed()` 调度。

读取时优先使用上游 /status 的运行期实际值（合并了 WB2A_INFERENCE_DIRECT 环境覆盖），
上游不可达时才回落到 config.json 值并标记 effective_source='config'。
"""
from __future__ import annotations

import time

from .. import config

# 保存后热重载/重启等待窗口：期间 GET 仍返回 pending_reload（让前端保持已保存
# 目标显示并继续轮询）；运行期追上配置则立即清除，超过窗口仍未追上则视为环境
# 变量覆盖等持久差异（按 env override 提示）。
_PENDING_GRACE_SECONDS = config.INFERENCE_RELOAD_SECONDS
_pending_until: float = 0.0
_pending_config_direct: bool | None = None


def note_saved_state(state: object) -> None:
    """记录一次保存后的 pending 目标（route PUT 调用）。

    上游在保存时不可达（正在重启/单文件挂载重载）也进入等待窗口：运行期值此时
    未知，GET 不能立刻把开关弹回旧 config 或误报环境变量覆盖。
    """
    global _pending_until, _pending_config_direct
    if isinstance(state, dict) and state.get('available') is not False:
        pending = bool(state.get('pending_reload'))
        source = state.get('effective_source')
        if pending or source != 'upstream':
            _pending_until = time.monotonic() + _PENDING_GRACE_SECONDS
            cfg = state.get('config_inference_direct')
            _pending_config_direct = cfg if isinstance(cfg, bool) else None
            return
    clear_pending()


def clear_pending() -> None:
    global _pending_until, _pending_config_direct
    _pending_until = 0.0
    _pending_config_direct = None


def _apply_pending(out: dict) -> dict:
    global _pending_until, _pending_config_direct
    if _pending_until <= 0.0:
        return out
    if (time.monotonic() > _pending_until
            or (_pending_config_direct is not None
                and out.get('config_inference_direct') is not _pending_config_direct)):
        # 其它管理员或直接编辑文件已经修改目标，不能用旧请求覆盖新配置。
        clear_pending()
        return out
    if out.get('effective_source') != 'upstream':
        # 探测仍不可达：窗口内保留目标配置值并标 pending，避免旧 config 值误导。
        if out.get('available') is not False:
            out = dict(out)
            if _pending_config_direct is not None:
                out['inference_direct'] = _pending_config_direct
                out['chat_uses_socks'] = not _pending_config_direct
            out['pending_reload'] = True
        return out
    if _pending_config_direct is not None and out.get('inference_direct') is _pending_config_direct:
        clear_pending()
        return out
    out = dict(out)
    out['pending_reload'] = True
    return out


def _state_from_config(data: object) -> dict:
    if not isinstance(data, dict) or data.get('available') is False:
        error = ''
        if isinstance(data, dict):
            error = str(data.get('error') or '')
        return {
            'available': False,
            'error': error or '无法读取上游配置',
            'inference_direct': None,
            'chat_uses_socks': None,
            'effective_source': None,
            'config_inference_direct': None,
        }
    upstream = data.get('upstream')
    upstream = upstream if isinstance(upstream, dict) else {}
    direct = upstream.get('inference_direct') is True
    return {
        'available': True,
        'inference_direct': direct,
        'chat_uses_socks': not direct,
        'effective_source': 'config',
        'config_inference_direct': direct,
    }


def read_state() -> dict:
    from . import wb2api
    return _state_from_config(wb2api.load_upstream_config())


def _with_effective(config_state: dict, status: object) -> dict:
    """用上游 /status 的运行期实际值覆盖读取结果（如 WB2A_INFERENCE_DIRECT 覆盖）。"""
    if not config_state.get('available'):
        return config_state
    eff = (status.get('inference_direct') if isinstance(status, dict)
           and status.get('connected', True) is True else None)
    # 探测不可用时同时清掉旧观测，使本地池和面板一起回落到文件配置。
    config.set_runtime_inference_direct(eff)
    if not isinstance(eff, bool):
        return config_state
    out = dict(config_state)
    out['inference_direct'] = eff
    out['chat_uses_socks'] = not eff
    out['effective_source'] = 'upstream'
    out['config_inference_direct'] = config_state.get('config_inference_direct')
    return out


def display_state(state: dict) -> dict:
    """单独说明本地分组的实际模式，包括管理端环境和流量分类覆盖。"""
    from . import egress
    return {**_apply_pending(state), 'local_inference_mode': egress.traffic_mode('inference')}


async def read_effective_state() -> dict:
    """读取配置 + 上游运行期实际状态；探测失败保留 config 值并标明来源。

    保存后的等待窗口内若运行期仍是旧值，继续带 pending_reload，避免前端第一次
    轮询就把开关弹回旧值或误报环境变量覆盖。
    """
    from . import wb2api
    stamp = config._inference_config_stamp()
    config_state = _state_from_config(wb2api.load_upstream_config())
    try:
        status = await wb2api.get_status()
    except Exception:  # noqa: BLE001 —— 探测失败不阻断读取，明确标 config 来源
        status = None
    if stamp != config._inference_config_stamp():
        return display_state(read_state())
    return display_state(_with_effective(config_state, status))


async def effective_state_after_save(
    saved: dict, *, probe: object = None, saved_stamp: tuple | None = None,
) -> dict:
    """保存后返回面板开关的真实生效状态（而不是只回显刚写入文件的配置值）。

    上游单文件挂载/等待热重载期间，运行期值可能仍是旧值；若存在
    WB2A_INFERENCE_DIRECT 环境覆盖，运行期值甚至永远与刚写入的 config 不同。
    这里优先用调用方已查到的 probe status（或重新探测 /status），把 config
    值与运行期实际值一起返回，前端才能明确显示“已保存但尚未生效/被环境变量覆盖”。
    """
    saved = dict(saved or {})
    if not saved.get('available'):
        return saved
    stamp = saved_stamp or config._inference_config_stamp()
    status = probe
    if status is None and stamp == config._inference_config_stamp():
        from . import wb2api
        try:
            status = await wb2api.get_status()
        except Exception:  # noqa: BLE001 —— 探测失败保留 config 值并标明来源
            status = None
    if stamp != config._inference_config_stamp():
        # 保存到重载、状态探测结束期间可能又有人改了配置。旧观察不能写入新配置的缓存。
        current = read_state()
        if current.get('config_inference_direct') is not saved.get('config_inference_direct'):
            from . import wb2api
            raise wb2api.UpstreamConfigConflict('聊天代理目标已被其他操作修改，请刷新页面后重新核对')
        return current
    out = _with_effective(saved, status)
    out['config_inference_direct'] = saved.get('config_inference_direct', saved.get('inference_direct'))
    # 保存后运行期尚未追上刚写入的配置属于热重载等待窗口，不应误报为环境变量
    # 覆盖；只有运行期与配置不一致时仍保留该字段供前端在 pending_reload=false
    # 的再次 GET 后判为 env override。
    if out.get('effective_source') == 'upstream' and out.get('inference_direct') != out.get('config_inference_direct'):
        out['pending_reload'] = True
    return out


def save_state(chat_uses_socks: object) -> dict:
    if not isinstance(chat_uses_socks, bool):
        raise ValueError('chat_uses_socks 必须是布尔值')
    from . import wb2api
    data = wb2api.save_upstream_config({'upstream': {'inference_direct': not chat_uses_socks}})
    return _state_from_config(data)
