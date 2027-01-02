'use client';

import {useCallback, useEffect, useId, useRef, useState} from 'react';
import {Loader2, RefreshCw, ShieldCheck} from 'lucide-react';
import {http} from '@/lib/api';
import {fmtDateTime, fmtNumber} from '@/lib/format';
import {useT} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Label} from '@/components/ui/label';
import {Switch} from '@/components/ui/switch';
import {
  Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from '@/components/animate-ui/radix/dialog';

type Policy = {enabled: boolean; threshold: number; consecutive: number; min_tokens: number};
type Account = {
  uid: string; realm: 'cn' | 'global'; nickname: string; hit: number; miss: number;
  streak: number; at: number; pause_id?: string;
};
type Status = {mode: 'gateway' | 'local'; scope: string; policy: Policy; accounts: Account[]};
type Props = {upstreamId: number | null; groupName: string; paused: number; onChange: () => void};

const fields = [
  ['threshold', 0, 99], ['consecutive', 2, 100], ['min_tokens', 1, 10_000_000],
] as const;
const endpoint = '/api/cache-guard';

function edit(policy: Policy) {
  return {
    enabled: policy.enabled, threshold: String(policy.threshold),
    consecutive: String(policy.consecutive), min_tokens: String(policy.min_tokens),
  };
}

function errorKey(error: unknown) {
  switch ((error as {response?: {data?: {detail?: string}}})?.response?.data?.detail) {
    case 'shared_pool': return 'cacheGuard.shared';
    case 'external_pool': return 'cacheGuard.external';
    case 'gateway_unsupported': return 'cacheGuard.unsupported';
    case 'gateway_auth': return 'cacheGuard.auth';
    case 'guard_changed':
    case 'group_changed': return 'cacheGuard.changed';
    default: return 'cacheGuard.failed';
  }
}

export function CacheGuardButton({paused, ...props}: Props) {
  const t = useT();
  const [open, setOpen] = useState(false);
  return (
    <>
      <Button type="button" variant="outline" size="sm" className="rounded-full" onClick={() => setOpen(true)}>
        <ShieldCheck aria-hidden="true" />
        {t('cacheGuard.button')}
        {paused > 0 && <span className="rounded-full bg-amber-500/15 px-2 tabular-nums text-amber-800 dark:text-amber-300">
          {t('cacheGuard.count', {n: paused})}
        </span>}
      </Button>
      {open && <GuardDialog {...props} close={() => setOpen(false)} />}
    </>
  );
}

function GuardDialog({upstreamId, groupName, onChange, close}: Omit<Props, 'paused'> & {close: () => void}) {
  const t = useT();
  const id = useId();
  const [data, setData] = useState<Status>();
  const [draft, setDraft] = useState<ReturnType<typeof edit>>();
  const [error, setError] = useState('');
  const [busy, setBusy] = useState<'loading' | 'saving' | ''>('loading');
  const pending = useRef<AbortController | null>(null);

  const request = useCallback(async (action: 'load' | 'save' | 'resume', body?: object) => {
    if (pending.current) return;
    const controller = new AbortController();
    pending.current = controller;
    setBusy(action === 'load' ? 'loading' : 'saving');
    setError('');
    const options = {params: {upstream_id: upstreamId ?? 0}, signal: controller.signal};
    try {
      const response = await (action === 'load' ? http.get<Status>(endpoint, options)
        : action === 'save' ? http.put<Status>(endpoint, body, options)
        : http.post<Status>(endpoint + '/resume', body, options));
      if (controller.signal.aborted) return;
      setData(response.data);
      setDraft(edit(response.data.policy));
      if (action !== 'load') {
        notify.ok(t(action === 'resume' ? 'cacheGuard.resumed' : 'cacheGuard.saved'));
        onChange();
      }
    } catch (e) {
      if (!controller.signal.aborted) setError(errorKey(e));
    } finally {
      if (pending.current === controller) {
        pending.current = null;
        setBusy('');
      }
    }
  }, [upstreamId, t, onChange]);

  useEffect(() => {
    void request('load');
    return () => {
      pending.current?.abort();
      pending.current = null;
    };
  }, [request]);

  const invalid = new Set(fields.filter(([key, min, max]) =>
    draft && (!/^\d+$/.test(draft[key]) || Number(draft[key]) < min || Number(draft[key]) > max),
  ).map(([key]) => key));
  const dirty = data && draft && (data.policy.enabled !== draft.enabled
    || fields.some(([key]) => data.policy[key] !== Number(draft[key])));
  const canSave = !busy && dirty && !invalid.size;
  const saving = busy === 'saving';
  const paused = data?.accounts.filter((a) => a.pause_id).length ?? 0;

  return (
    <Dialog open onOpenChange={(next) => { if (!next && !saving) close(); }}>
      <DialogContent className="max-w-xl grid-cols-[minmax(0,1fr)] grid-rows-[auto_minmax(0,1fr)_auto]"
                     showCloseButton={!saving}>
        <DialogHeader className="px-5 pt-5 pr-12 pb-3 sm:pl-6">
          <DialogTitle className="leading-6">{t('cacheGuard.title')}</DialogTitle>
          <DialogDescription className="truncate pt-1" title={groupName}>{groupName}</DialogDescription>
        </DialogHeader>
        <DialogBody>
          <div className="space-y-4 px-5 pb-4 text-sm sm:px-6" aria-busy={!!busy}>
            {error && <p role="alert" className="text-destructive">{t(error)}</p>}
            {busy === 'loading' && <p role="status">{t('common.loading')}</p>}
            {data && draft && (
              <>
                <form id={id} className="space-y-3" onSubmit={(event) => {
                  event.preventDefault();
                  if (canSave) void request('save', {scope: data.scope, policy: {
                    enabled: draft.enabled, threshold: Number(draft.threshold),
                    consecutive: Number(draft.consecutive), min_tokens: Number(draft.min_tokens),
                  }});
                }}>
                  <div className="flex items-center justify-between gap-4">
                    <Label className="leading-5" htmlFor={id + '-enabled'}>{t('cacheGuard.enable')}</Label>
                    <Switch id={id + '-enabled'} aria-label={t('cacheGuard.enable')}
                            checked={draft.enabled} disabled={!!busy}
                            onCheckedChange={(enabled) => setDraft({...draft, enabled})} />
                  </div>
                  <p className="text-xs leading-5 text-muted-foreground">
                    {t(data.mode === 'gateway' ? 'cacheGuard.gateway' : 'cacheGuard.local')}
                  </p>
                  <div className="grid gap-3 sm:grid-cols-3">
                    {fields.map(([key, min, max]) => (
                      <div key={key} className="grid min-w-0 grid-cols-[1fr_7rem] items-center gap-x-3 gap-y-1 sm:grid-cols-1 sm:grid-rows-[1fr_auto_auto] sm:items-end">
                        <Label htmlFor={id + key} className="text-xs leading-5">{t(`cacheGuard.${key}`)}</Label>
                        <Input id={id + key} required inputMode="numeric" autoComplete="off" value={draft[key]}
                               className="h-10 tabular-nums" disabled={!!busy}
                               aria-invalid={invalid.has(key)} aria-describedby={id + key + '-range'}
                               onChange={(e) => setDraft({...draft, [key]: e.target.value})} />
                        <span id={id + key + '-range'} className={invalid.has(key) ? 'text-xs text-destructive' : 'text-xs text-muted-foreground'}>
                          {fmtNumber(min)}–{fmtNumber(max)}
                        </span>
                      </div>
                    ))}
                  </div>
                  <p className="text-xs leading-5 text-muted-foreground">{t('cacheGuard.rule')}</p>
                  <p className="rounded-xl bg-amber-500/10 px-3 py-2 text-xs leading-5 text-amber-900 dark:text-amber-200">
                    {t('cacheGuard.caution')}
                  </p>
                </form>
                <section aria-labelledby={id + '-accounts'} className="space-y-2 border-t pt-3">
                  <div className="flex flex-wrap items-center justify-between gap-2">
                    <h3 id={id + '-accounts'} className="font-medium">{t('cacheGuard.review')}</h3>
                    <span className="tabular-nums text-muted-foreground">{t('cacheGuard.count', {n: paused})}</span>
                  </div>
                  <p className="text-xs leading-5 text-muted-foreground">{t('cacheGuard.manual')}</p>
                  {data.accounts.length === 0 && <p className="text-xs text-muted-foreground">{t('cacheGuard.empty')}</p>}
                  <ul className="divide-y">
                    {data.accounts.map((row) => (
                      <li className="flex flex-wrap items-center justify-between gap-3 py-3" key={row.realm + row.uid}>
                        <div className="min-w-0 flex-1 basis-56 space-y-1 text-xs">
                          <p className="break-all font-medium">{row.nickname || row.uid} · {t(row.realm === 'global' ? 'realm.global' : 'realm.cn')}</p>
                          <p className="break-all text-muted-foreground">{row.uid} · {fmtDateTime(row.at)}</p>
                          <p className="tabular-nums">{t('cacheGuard.sample', {
                            n: row.streak, pct: Math.round(100 * row.hit / (row.hit + row.miss)),
                            hit: fmtNumber(row.hit), miss: fmtNumber(row.miss),
                          })}</p>
                        </div>
                        {row.pause_id ? (
                          <ConfirmDialog title={t('cacheGuard.confirm')}
                            description={t('cacheGuard.confirmBody', {uid: row.uid})}
                            confirmText={t('cacheGuard.resume')}
                            trigger={<Button type="button" variant="outline" disabled={!!busy || !!dirty}>
                              {t('cacheGuard.resume')}
                            </Button>}
                            onConfirm={() => request('resume', {scope: data.scope, pause_id: row.pause_id})} />
                        ) : <span className="text-xs text-muted-foreground">{t('cacheGuard.watching')}</span>}
                      </li>
                    ))}
                  </ul>
                </section>
              </>
            )}
          </div>
        </DialogBody>
        <DialogFooter className="flex-row flex-wrap gap-2 border-t px-5 sm:px-6">
          <Button type="button" variant="ghost" className="mr-auto" disabled={!!busy || !!dirty}
                  onClick={() => void request('load')}>
            <RefreshCw aria-hidden="true" />{t('common.refresh')}
          </Button>
          <Button type="button" variant="outline" disabled={saving} onClick={close}>
            {t(dirty ? 'common.cancel' : 'common.close')}
          </Button>
          {data && <Button type="submit" form={id} disabled={!canSave}>
            {saving && <Loader2 className="motion-safe:animate-spin" aria-hidden="true" />}{t('common.save')}
          </Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
