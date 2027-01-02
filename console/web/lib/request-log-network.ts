import type {TFn} from './i18n/provider';
import type {RequestLog} from './types';

/** 首字节必须是实际记录值。缺失时不能拿首帧或总耗时填充。 */
export function firstByteMs(row: Pick<RequestLog, 'first_byte_ms' | 'latency_ms'> | null): number | null {
  if (!row) return null;
  const ms = row.first_byte_ms;
  if (ms == null || !Number.isSafeInteger(ms) || ms < 0 || ms > row.latency_ms) return null;
  return ms;
}

/** 出口只表示面板这一跳。旧配置可能有与内置标签同名的线路，后端用 route: 区分。 */
export function egressLabel(route: RequestLog['egress_route'], isAdmin: boolean, t: TFn): string {
  switch (route) {
    case 'direct': return t('logs.egressDirect');
    case 'global': return t('logs.egressGlobal');
    case 'internal': return t('logs.egressInternal');
    case 'pool': return t('logs.egressPool');
  }
  if (typeof route !== 'string') return t('logs.notCollected');
  const name = route.replace(/^route:(direct|global|internal|pool)$/, '$1');
  // 与 proxyroutes.NAME_RE 一致，额外排除 IP。旧接口返回了地址时也不展示或复制。
  if (!/^[A-Za-z0-9._-]{1,32}$/.test(name) || /^\d+(?:\.\d+){3}$/.test(name)
      || ['.', '..', '__direct__', '__pool__'].includes(name)) {
    return t('logs.notCollected');
  }
  return isAdmin ? t('logs.egressNamed', {name}) : t('logs.egressPool');
}
