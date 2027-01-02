'use client';

import {useCallback, useEffect, useId, useRef, useState} from 'react';
import {Loader2, RefreshCw, Route} from 'lucide-react';
import {proxyApi, errText} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import {RELOAD_SCHEDULED_EVENT} from '@/lib/reload-state';
import type {ChatProxyState} from '@/lib/types';
import {chatProxyDisplay, shouldPollChatProxy} from '@/lib/chat-proxy';
import {Switch} from '@/components/ui/switch';
import {Button} from '@/components/ui/button';

export const CHAT_PROXY_CHANGED_EVENT = 'workbuddy:chat-proxy-changed';

/** 开关只编辑 config.json。上游运行值与本地分组实际策略分别展示。 */
export function ChatProxySwitch({embedded = false}: {embedded?: boolean}) {
  const {t, tp} = useI18n();
  const description = useId();
  const [state, setState] = useState<ChatProxyState | null>(null);
  const [busy, setBusy] = useState(false);
  const [refreshing, setRefreshing] = useState(false);
  const [hint, setHint] = useState<ChatProxyState['reload_hint']>();
  const sequence = useRef(0);
  const writing = useRef(false);
  const polls = useRef(0);
  const display = chatProxyDisplay(state);

  // 旧轮询不能覆盖刚刚保存的目标，也不能在卸载后再把结果写回新面板。
  const load = useCallback(async (manual = false) => {
    if (writing.current) return;
    const request = ++sequence.current;
    if (manual) {
      polls.current = 0;
      setRefreshing(true);
    }
    try {
      const next = await proxyApi.chatProxy();
      if (request !== sequence.current) return;
      const view = chatProxyDisplay(next);
      if (view.runtimeUsesSocks !== null && view.runtimeUsesSocks === view.usesSocks) setHint(undefined);
      setState(next ?? {available: false, inference_direct: null, chat_uses_socks: null});
    } catch (e) {
      if (request !== sequence.current) return;
      setState({available: false, error: errText(e), inference_direct: null, chat_uses_socks: null});
    } finally {
      if (request === sequence.current) setRefreshing(false);
    }
  }, []);

  useEffect(() => {
    void load();
    const onChanged = (event: Event) => {
      if (writing.current) return;
      const next = (event as CustomEvent<ChatProxyState>).detail;
      if (chatProxyDisplay(next).usesSocks === null) {
        void load(true);
        return;
      }
      sequence.current++;
      polls.current = 0;
      setRefreshing(false);
      setState(next);
      setHint(next.reload_hint);
    };
    window.addEventListener(CHAT_PROXY_CHANGED_EVENT, onChanged);
    return () => {
      sequence.current = sequence.current + 1;
      window.removeEventListener(CHAT_PROXY_CHANGED_EVENT, onChanged);
    };
  }, [load]);

  // 每次读取完成后再排下一次。切到后台暂停计时，回到页面时立即核对实际线路。
  useEffect(() => {
    if (busy || refreshing || !state) return;
    let reading = false;
    let timer: number | undefined;
    const tick = () => {
      window.clearTimeout(timer);
      if (document.hidden || reading) return;
      reading = true;
      polls.current++;
      void load().finally(() => { reading = false; });
    };
    if (!document.hidden && shouldPollChatProxy(state) && polls.current < 20) {
      timer = window.setTimeout(tick, 1500);
    }
    document.addEventListener('visibilitychange', tick);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [state, busy, refreshing, load]);

  async function toggle(next: boolean) {
    if (writing.current || refreshing || display.usesSocks === null) return;
    const request = ++sequence.current;
    writing.current = true;
    setBusy(true);
    try {
      const saved = await proxyApi.saveChatProxy(next);
      if (request !== sequence.current) return;
      if (chatProxyDisplay(saved).usesSocks !== next) {
        throw new Error(saved?.error || t('settings.chatProxyUnconfirmed'));
      }
      polls.current = 0;
      setState(saved);
      setHint(saved.reload_hint);
      window.dispatchEvent(new CustomEvent(CHAT_PROXY_CHANGED_EVENT, {detail: saved}));
      if (saved.reload_scheduled) window.dispatchEvent(new Event(RELOAD_SCHEDULED_EVENT));
      if (saved.reload_hint) {
        notify.warn(t('settings.chatProxySaved'), t(saved.reload_hint === 'manual'
          ? 'settings.chatProxyReloadManual' : 'settings.chatProxyReloadUnknown'));
      } else {
        notify.ok(t('settings.chatProxySaved'), saved.reload_scheduled ? t('settings.applying') : undefined);
      }
    } catch (e) {
      if (request !== sequence.current) return;
      notify.err(t('settings.chatProxySaveFailed'), errText(e));
      writing.current = false;
      void load(true);
    } finally {
      writing.current = false;
      setBusy(false);
    }
  }

  const available = display.usesSocks !== null;
  const local = state?.local_inference_mode;
  const mode = (socks: boolean) => t(socks ? 'settings.chatProxyOn' : 'settings.chatProxyOff');
  return (
    <div className={embedded ? 'min-w-0 rounded-xl bg-background/70 px-2.5 py-2' : 'min-w-0 rounded-[20px] bg-muted p-4'}>
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-2 text-sm font-medium">
          <Route className="h-4 w-4 shrink-0" />
          {t('settings.chatProxyTitle')}
          {busy && <Loader2 aria-hidden className="h-3.5 w-3.5 shrink-0 animate-spin text-muted-foreground" />}
        </div>
        <Switch checked={display.checked} disabled={busy || refreshing || !available}
                aria-label={t('settings.chatProxyTitle')} aria-describedby={description}
                onCheckedChange={(value) => void toggle(value)} />
      </div>
      <div className="mt-2 flex items-start gap-1 text-xs leading-5">
        <div id={description} role="status" className="min-w-0 flex-1 [overflow-wrap:anywhere]">
          {!state ? t('settings.chatProxyLoading') : available ? (
            <>
              <div>{t('settings.chatProxyConfigured', {mode: mode(display.checked)})}</div>
              <div>{display.runtimeUsesSocks === null ? t('settings.chatProxyConfigOnly')
                : t('settings.chatProxyRuntime', {mode: mode(display.runtimeUsesSocks)})}</div>
            </>
          ) : (
            <div role="alert" className="text-destructive">
              {t('settings.chatProxyUnavailable')}
              {typeof state.error === 'string' && state.error && <div>{tp(state.error)}</div>}
            </div>
          )}
          {local && ['proxy', 'direct', 'inherit'].includes(local) && (
            <div>{t('settings.chatProxyLocal', {mode: local === 'proxy' ? t('settings.chatProxyForced')
              : local === 'direct' ? mode(false) : t('settings.chatProxyInherited')})}</div>
          )}
          {display.pending && <p>{t('settings.chatProxyPendingReload')}</p>}
        </div>
        <Button variant="ghost" size="icon" className="size-9 shrink-0 rounded-full"
                disabled={busy || refreshing || !state} aria-label={t('common.refresh')}
                onClick={() => void load(true)}>
          <RefreshCw className={refreshing ? 'animate-spin' : ''} />
        </Button>
      </div>
      {(display.showEnvOverride || hint) && (
        <div role="alert" className="mt-2 rounded-lg border border-amber-500/30 bg-amber-500/10 px-2 py-1.5 text-xs leading-5 text-amber-800 [overflow-wrap:anywhere] dark:text-amber-300">
          {hint && <p>{t(hint === 'manual' ? 'settings.chatProxyReloadManual' : 'settings.chatProxyReloadUnknown')}</p>}
          {display.showEnvOverride && <p>{t('settings.chatProxyEnvOverride')}</p>}
        </div>
      )}
      <p className="mt-2 text-xs leading-5 text-muted-foreground [overflow-wrap:anywhere]">{t('settings.chatProxyHint')}</p>
    </div>
  );
}
