'use client';

import {useEffect, useRef, useState} from 'react';
import {CircleAlert, Plus, Save, Trash2} from 'lucide-react';

import {settingsApi, type RateFallbackStatus} from '@/lib/api';
import {useT} from '@/lib/i18n/provider';
import {RichText} from '@/lib/i18n/rich-text';
import {notify} from '@/lib/toast';
import type {ModelInfo} from '@/lib/types';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {Button} from '@/components/ui/button';
import {Label} from '@/components/ui/label';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table';

type Rules = RateFallbackStatus['rules'];

// /api/models 去掉国内版前缀，保留 global:。存量规则可能仍有 cn:。
function modelKey(id: string) {
  return id.trim().replace(/^cn:/, '');
}

function sameRules(a: Rules, b: Rules) {
  return Object.keys(a).length === Object.keys(b).length &&
    Object.entries(a).every(([key, value]) => Object.hasOwn(b, key) && b[key] === value);
}

function validRules(rules: Rules) {
  return !!rules && typeof rules === 'object' && !Array.isArray(rules) &&
    Object.entries(rules).every(([key, value]) => !!key.trim() && typeof value === 'string' && !!value.trim());
}

async function readStatus() {
  const status = await settingsApi.rateFallbackStatus();
  if (!status || typeof status.enabled !== 'boolean' ||
      !['default', 'database', 'environment'].includes(status.source) || !validRules(status.rules)) {
    return null;
  }
  return status;
}

function ModelPicker({label, value, options, disabled, onChange}: {
  label: string;
  value: string;
  options: string[];
  disabled: boolean;
  onChange: (value: string) => void;
}) {
  const t = useT();
  return (
    <div className="min-w-0 space-y-1.5">
      <Label className="text-xs text-muted-foreground">{label}</Label>
      <Select value={value} onValueChange={onChange} disabled={disabled || !options.length}>
        <SelectTrigger className="w-full bg-background" aria-label={label} title={value || undefined}>
          <SelectValue placeholder={t('chat.selectModel')}>
            {value && <span className="truncate">{value}</span>}
          </SelectValue>
        </SelectTrigger>
        <SelectContent className="w-[var(--radix-select-trigger-width)]">
          {options.map(id => (
            <SelectItem key={id} value={id} className="whitespace-normal wrap-anywhere">{id}</SelectItem>
          ))}
        </SelectContent>
      </Select>
    </div>
  );
}

export function RateFallbackPanel({models, isAdmin}: {models: ModelInfo[]; isAdmin: boolean}) {
  const t = useT();
  const [status, setStatus] = useState<RateFallbackStatus | null>(null);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const [source, setSource] = useState('');
  const [target, setTarget] = useState('');
  const [saving, setSaving] = useState(false);
  const pending = useRef<Promise<void> | null>(null);
  const mounted = useRef(false);

  useEffect(() => {
    let active = true;
    mounted.current = true;
    readStatus().then(
      data => {
        if (!active) return;
        if (data) setStatus(data);
        else setFailed(true);
      },
      () => { if (active) setFailed(true); },
    );
    return () => {
      active = false;
      mounted.current = false;
    };
  }, [attempt]);

  const rules = status?.rules ?? {};
  const editable = isAdmin && !!status?.enabled;
  const fromEnv = status?.source === 'environment';
  const ids = [...new Set(models.map(m => modelKey(m.id)).filter(id => id && !id.includes('*')))];
  const selected = ids.includes(source) ? source : '';
  const targets = selected ? ids.filter(id => id !== selected &&
    id.startsWith('global:') === selected.startsWith('global:')) : [];
  const existing = Object.keys(rules).find(id => modelKey(id) === selected);
  const canSave = editable && !saving && targets.includes(target) &&
    (!existing || modelKey(rules[existing]) !== target);
  const saveText = existing ? t('common.save') : t('settings.rateFallbackAdd');
  const envNote = fromEnv ? t('settings.rateFallbackEnvironment') : '';

  function save(src: string, dst?: string) {
    // 同一帧的第二次点击也须等待写入，不能提前关闭确认框。
    if (pending.current) return pending.current;
    if (!editable || !status || (dst && !canSave)) return;
    setSaving(true);
    pending.current = (async () => {
      // API 一次替换整张表。确认前后配置有变时给管理员看新版，重新确认再写入。
      const latest = await readStatus();
      if (!mounted.current) return;
      if (!latest) throw new Error(t('state.loadFailed'));
      if (!latest.enabled || latest.source !== status.source || !sameRules(latest.rules, rules)) {
        setStatus(latest);
        notify.err(t('settings.rateFallbackChanged'));
        return;
      }
      const next = {...rules};
      for (const key of Object.keys(next)) {
        if (modelKey(key) === modelKey(src)) delete next[key];
      }
      if (dst) next[src] = dst;
      const saved = await settingsApi.saveRateFallback(next, latest.revision);
      if (!validRules(saved) || !sameRules(saved, next)) throw new Error(t('settings.rateFallbackUnconfirmed'));
      if (!mounted.current) return;
      setStatus({rules: saved, source: 'database', enabled: true});
      setSource('');
      setTarget('');
      notify.ok(dst ? t('settings.rateFallbackSaved') : t('settings.rateFallbackRemoved'));
    })().finally(() => {
      pending.current = null;
      setSaving(false);
    });
    return pending.current;
  }

  return (
    <section className="min-w-0 overflow-hidden rounded-[20px] bg-muted">
      <div className="space-y-3 p-4">
        <div className="space-y-1">
          <h3 className="text-sm font-medium">{t('settings.rateFallbackTitle')}</h3>
          <p className="text-xs leading-relaxed text-muted-foreground">
            <RichText text={t('settings.rateFallbackDesc')} />
          </p>
        </div>
        {failed ? (
          <div role="alert" className="flex items-center justify-between gap-2 text-xs">
            {t('state.loadFailed')}
            <Button variant="outline" size="sm" onClick={() => {
              setFailed(false);
              setAttempt(n => n + 1);
            }}>{t('state.retry')}</Button>
          </div>
        ) : !status ? (
          <p role="status" className="text-xs text-muted-foreground">{t('common.loading')}</p>
        ) : !status.enabled || fromEnv ? (
          <p role="status" className="flex items-start gap-2 text-xs leading-relaxed">
            <CircleAlert className="mt-0.5 size-3.5 shrink-0" aria-hidden />
            {status.enabled ? envNote : t('settings.rateFallbackDisabled')}
          </p>
        ) : null}
        {editable && (
          <div className="grid grid-cols-1 items-end gap-3 sm:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto]">
            <ModelPicker
              label={t('settings.rateFallbackSource')}
              options={ids}
              value={selected}
              disabled={saving}
              onChange={value => {
                setSource(value);
                setTarget('');
              }}
            />
            <ModelPicker
              label={t('settings.rateFallbackTarget')}
              options={targets}
              value={targets.includes(target) ? target : ''}
              disabled={saving}
              onChange={setTarget}
            />
            <ConfirmDialog
              trigger={
                <Button className="rounded-full" disabled={!canSave}>
                  {existing ? <Save /> : <Plus />}
                  {saveText}
                </Button>
              }
              contentClassName="overflow-y-auto"
              title={t('settings.rateFallbackConfirm')}
              description={[t('settings.rateFallbackCost', {source, target}), envNote].filter(Boolean).join(' ')}
              confirmText={t('common.save')}
              confirmDisabled={!canSave}
              onConfirm={() => save(source, target)}
            />
          </div>
        )}
        {editable && (!ids.length || (selected && !targets.length)) && (
          <p role="status" className="text-xs text-muted-foreground">{t('settings.rateFallbackNoTargets')}</p>
        )}
      </div>
      {status && (Object.keys(rules).length ? (
        <Table>
          <TableHeader>
            <TableRow className="border-y border-border/60 hover:bg-transparent">
              <TableHead className="pl-4 text-xs">{t('settings.rateFallbackSource')}</TableHead>
              <TableHead className="text-xs">{t('settings.rateFallbackTarget')}</TableHead>
              {editable && <TableHead className="pr-4 text-right text-xs">{t('accounts.colActions')}</TableHead>}
            </TableRow>
          </TableHeader>
          <TableBody>
            {Object.entries(rules).map(([src, dst]) => (
              <TableRow key={src} className="border-b border-border/40">
                <TableCell className="pl-4 font-mono text-xs whitespace-normal wrap-anywhere">{src}</TableCell>
                <TableCell className="font-mono text-xs whitespace-normal wrap-anywhere">{dst}</TableCell>
                {editable && (
                  <TableCell className="pr-4 text-right">
                    <ConfirmDialog
                      trigger={
                        <Button variant="ghost" size="icon" className="size-8 text-destructive" disabled={saving}
                          aria-label={t('settings.rateFallbackDelete', {source: src, target: dst})}>
                          <Trash2 className="size-3.5" />
                        </Button>
                      }
                      contentClassName="overflow-y-auto"
                      title={t('settings.rateFallbackDelete', {source: src, target: dst})}
                      description={[t('settings.rateFallbackDeleteHint'), envNote].filter(Boolean).join(' ')}
                      destructive
                      confirmDisabled={saving}
                      confirmText={t('common.delete')}
                      onConfirm={() => save(src)}
                    />
                  </TableCell>
                )}
              </TableRow>
            ))}
          </TableBody>
        </Table>
      ) : (
        <p className="border-t border-border/60 px-4 py-5 text-center text-xs text-muted-foreground">
          {t('settings.rateFallbackEmpty')}
        </p>
      ))}
    </section>
  );
}
