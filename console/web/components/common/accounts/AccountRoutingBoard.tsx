'use client';

import {useState} from 'react';
import {
  ChevronDown, ChevronUp, CircleDot, GripVertical, HeartPulse, Loader2, MoreHorizontal, RefreshCw, Save, Settings2, Users,
} from 'lucide-react';
import {useI18n} from '@/lib/i18n/provider';
import {notify} from '@/lib/toast';
import {
  accountTierLabel, adjacentAccountPriorities, parseAccountPriorityInput, parseAccountWeightInput,
  type AccountRoutingStrategy, type AccountRoutingFailover,
} from '@/lib/account-routing';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Input} from '@/components/ui/input';
import {Switch} from '@/components/ui/switch';
import {Popover, PopoverContent, PopoverTrigger} from '@/components/ui/popover';
import {Select, SelectContent, SelectItem, SelectTrigger, SelectValue} from '@/components/ui/select';
import {EmptyState} from '@/components/common/layout/EmptyState';
import {ConfirmDialog} from '@/components/common/layout/ConfirmDialog';
import {ChatProxySwitch} from '@/components/common/settings/ChatProxySwitch';
import {Dialog, DialogBody, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle} from '@/components/animate-ui/radix/dialog';
import {useAccountRouting, type RoutingBoardProps} from './useAccountRouting';

type Editor = ReturnType<typeof useAccountRouting>;
type Member = Editor['members'][number];

function RoutingPolicy({editor}: {editor: Editor}) {
  const {t} = useI18n();
  const {policy, setPolicy, details, busy, ttl, ttlNumber, setTtl} = editor;
  if (!editor.policyAvailable) {
    return (
      <div className="rounded-[20px] bg-muted p-4 text-xs leading-5 text-muted-foreground">
        {t('accountRouting.remotePolicy')}
      </div>
    );
  }
  return (
    <div className="rounded-[20px] bg-muted p-4">
      <h3 className="mb-1 flex items-center gap-2 text-sm font-medium">
        <Settings2 className="size-4 shrink-0" />
        {t('accountRouting.policyTitle')}
      </h3>
      <p className="mb-3 text-xs leading-5 text-muted-foreground">{t('accountRouting.policySubtitle')}</p>
      {(details?.mirrored === false || details?.reload_hint) && (
        <p role="status" className="mb-3 rounded-lg bg-amber-500/10 p-2 text-xs leading-5 text-amber-800 dark:text-amber-300">
          {t(details.mirrored === false ? 'accountRouting.notMirrored'
            : details.reload_hint === 'manual' ? 'accountRouting.reloadManual' : 'accountRouting.reloadUnknown')}
        </p>
      )}
      <fieldset disabled={busy} className="min-w-0 space-y-3">
        <label className="block space-y-1.5">
          <span className="text-xs font-medium">{t('accountRouting.strategyLabel')}</span>
          <Select disabled={busy} value={policy.strategy}
                  onValueChange={(strategy) => setPolicy({...policy, strategy: strategy as AccountRoutingStrategy})}>
            <SelectTrigger className="h-auto min-h-9 w-full rounded-full bg-background text-left text-xs whitespace-normal" aria-label={t('accountRouting.strategyLabel')}>
              <SelectValue>{t(policy.strategy === 'round_robin' ? 'accountRouting.strategyRoundRobin'
                : policy.strategy === 'priority_fill' ? 'accountRouting.strategyPriorityFill' : 'accountRouting.strategyWeighted')}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="round_robin">{t('accountRouting.strategyRoundRobin')}</SelectItem>
              <SelectItem value="weighted_round_robin">{t('accountRouting.strategyWeighted')}</SelectItem>
              <SelectItem value="priority_fill">{t('accountRouting.strategyPriorityFill')}</SelectItem>
            </SelectContent>
          </Select>
          <span className="block text-xs leading-5 text-muted-foreground">{t('accountRouting.strategyHint')}</span>
        </label>
        <div className="flex items-center justify-between gap-2 rounded-xl bg-background/70 px-2.5 py-2">
          <div className="min-w-0">
            <div className="text-xs font-medium">{t('accountRouting.affinityLabel')}</div>
            <div className="text-xs leading-5 text-muted-foreground">{t('accountRouting.affinityHint')}</div>
          </div>
          <Switch checked={policy.affinity} disabled={busy} aria-label={t('accountRouting.affinityLabel')}
                  onCheckedChange={(affinity) => setPolicy({...policy, affinity})} />
        </div>
        <label className="block space-y-1.5">
          <span className="text-xs font-medium">{t('accountRouting.affinityTtlLabel')}</span>
          <Input className="h-9 rounded-xl bg-background text-base tabular-nums sm:text-xs" inputMode="numeric"
                 aria-label={t('accountRouting.affinityTtlLabel')} aria-invalid={ttlNumber === null}
                 value={ttl} onChange={(e) => setTtl(e.target.value)} />
          {ttlNumber === null
            ? <span role="alert" className="block text-xs text-destructive">{t('accountRouting.affinityTtlInvalid')}</span>
            : <span className="block text-xs text-muted-foreground">{t('accountRouting.affinityTtlHint')}</span>}
        </label>
        <label className="block space-y-1.5">
          <span className="text-xs font-medium">{t('accountRouting.failoverLabel')}</span>
          <Select disabled={busy} value={policy.failover}
                  onValueChange={(failover) => setPolicy({...policy, failover: failover as AccountRoutingFailover})}>
            <SelectTrigger className="h-auto min-h-9 w-full rounded-full bg-background text-left text-xs whitespace-normal" aria-label={t('accountRouting.failoverLabel')}>
              <SelectValue>{t(policy.failover === 'fail_closed' ? 'accountRouting.failoverClosed' : 'accountRouting.failoverTier')}</SelectValue>
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="tier_fallback">{t('accountRouting.failoverTier')}</SelectItem>
              <SelectItem value="fail_closed">{t('accountRouting.failoverClosed')}</SelectItem>
            </SelectContent>
          </Select>
          <span className="block text-xs leading-5 text-muted-foreground">{t('accountRouting.failoverHint')}</span>
        </label>
      </fieldset>
      <div className="mt-4"><ChatProxySwitch embedded /></div>
    </div>
  );
}

function RoutingMember({
  member, percent, disabled, adjacent, onMove, onEdit, onToggle, onDrag,
}: {
  member: Member;
  percent?: number;
  disabled: boolean;
  adjacent: ReturnType<typeof adjacentAccountPriorities>;
  onMove: (priority: number) => void;
  onEdit: (field: 'priority' | 'weight') => void;
  onToggle: () => void;
  onDrag: (member: Member | null) => void;
}) {
  const {t} = useI18n();
  const [open, setOpen] = useState(false);
  const name = member.nickname || t('accountRouting.unnamed');
  const tail = t('accountRouting.uidTail', {tail: member.uid.slice(-4)});
  const label = t('accountRouting.memberActions', {name: `${name} · ${tail}`});
  const health = member.health === 'healthy' ? 'stateHealthy' : member.health === 'cooling' ? 'stateCooling'
    : member.health === 'disabled' ? 'stateDisabled' : 'stateUnknown';
  const moveButtons = (inMenu: boolean) => (['up', 'down'] as const).map((direction) => {
    const target = adjacent[direction];
    const Icon = direction === 'up' ? ChevronUp : ChevronDown;
    const action = t(direction === 'up' ? 'accountRouting.moveUp' : 'accountRouting.moveDown');
    return (
      <Button key={direction} type="button" variant="ghost" size={inMenu ? 'sm' : 'icon'}
              className={inMenu ? 'h-9 w-full justify-start rounded-lg text-xs' : 'size-10 rounded-lg sm:hidden'}
              aria-label={inMenu ? action : `${action} · ${name} · ${tail}`}
              disabled={disabled || target === null}
              onClick={() => { setOpen(false); if (target !== null) onMove(target); }}>
        <Icon className="size-4" />{inMenu && action}
      </Button>
    );
  });
  return (
    <div draggable={!disabled} data-account-file={member.file}
         onDragStart={(event) => {
           if (disabled) { event.preventDefault(); return; }
           event.dataTransfer.effectAllowed = 'move';
           event.dataTransfer.setData('text/plain', 'move');
           onDrag(member);
         }}
         onDragEnd={() => onDrag(null)}
         className={`flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1 rounded-xl border bg-background p-2.5 sm:flex-nowrap ${
           member.health === 'healthy' ? 'border-emerald-500/40' : 'border-border'
         }`}>
      <span className="hidden cursor-grab text-muted-foreground sm:inline-flex" aria-hidden>
        <GripVertical className="size-4" />
      </span>
      <div className="flex min-w-0 basis-full items-start gap-2 sm:flex-1">
        <span aria-hidden className="grid size-7 shrink-0 place-items-center rounded-lg bg-blue-500/10 text-xs font-semibold text-blue-700 dark:text-blue-400">
          {Array.from(member.nickname || member.uid || '?')[0].toUpperCase()}
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex min-w-0 flex-wrap items-center gap-x-1.5 gap-y-1">
            <span className="max-w-full truncate text-xs font-medium" title={name}>{name}</span>
            <span className="font-mono text-xs text-muted-foreground">{tail}</span>
            {member.health !== 'healthy' && (
              <Badge variant={member.health === 'cooling' ? 'destructive' : 'secondary'} className="text-xs">
                {t(`accountRouting.${health}`)}
              </Badge>
            )}
          </div>
          <div className="mt-0.5 flex flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
            <span>{t('accountRouting.credits', {value: member.credits === null ? '—' : String(member.credits)})}</span>
            <span>{t('accountRouting.weight', {value: String(member.weight)})}</span>
            {member.activePriority !== undefined && member.activePriority !== member.priority && (
              <span className="text-amber-800 dark:text-amber-300">{t('accountRouting.activePriority', {priority: member.activePriority})}</span>
            )}
            {member.health === 'healthy' && <span>{t('accountRouting.stateHealthy')}</span>}
          </div>
        </div>
      </div>
      {percent !== undefined && (
        <span className="text-xs font-medium tabular-nums text-muted-foreground">
          {t('accountRouting.weightPercent', {percent: String(percent)})}
        </span>
      )}
      <div className="ml-auto flex shrink-0 items-center">
        {moveButtons(false)}
        <Popover open={open && !disabled} onOpenChange={setOpen}>
          <PopoverTrigger asChild>
            <Button type="button" variant="ghost" size="icon" className="size-10 rounded-lg sm:size-9"
                    aria-label={label} disabled={disabled}>
              <MoreHorizontal className="size-4" />
            </Button>
          </PopoverTrigger>
          <PopoverContent aria-label={label} align="end" collisionPadding={12}
                          className="max-h-[var(--radix-popover-content-available-height)] w-auto min-w-44 max-w-[calc(100vw-1.5rem)] overflow-y-auto rounded-xl p-1">
            {moveButtons(true)}
            {(['weight', 'priority'] as const).map((field) => (
              <Button key={field} variant="ghost" size="sm" className="h-9 w-full justify-start rounded-lg text-xs"
                      onClick={() => { setOpen(false); onEdit(field); }}>
                <Settings2 className="size-4" />
                {t(field === 'weight' ? 'accountRouting.editWeight' : 'accountRouting.editPriority')}
              </Button>
            ))}
            {member.canToggle && (
              <>
                <div className="my-1 h-px bg-border" />
                <Button variant="ghost" size="sm" className="h-9 w-full justify-start rounded-lg text-xs"
                        onClick={() => { setOpen(false); onToggle(); }}>
                  <CircleDot className="size-4" />
                  {t(member.enabled ? 'accountRouting.disable' : 'accountRouting.enable')}
                </Button>
              </>
            )}
          </PopoverContent>
        </Popover>
      </div>
    </div>
  );
}

export function AccountRoutingBoard(props: RoutingBoardProps) {
  const {t} = useI18n();
  const editor = useAccountRouting(props);
  const {
    dirty, busy, count, members, shares, tiers, active, policy, operation, conflicted,
    loading, loadError, errors, validScope, policyAvailable, ttlNumber, savedPolicy, update, load, save, discard,
  } = editor;
  const [dragged, setDragged] = useState<Member | null>(null);
  const [overTier, setOverTier] = useState<number | null>(null);
  const [editing, setEditing] = useState<{member: Member; field: 'weight' | 'priority'; value: string} | null>(null);
  const closed = policyAvailable && policy.failover === 'fail_closed';
  const levels = tiers.map((tier) => tier.priority);
  const isWeight = editing?.field === 'weight';
  const editTitle = t(isWeight ? 'accountRouting.weightTitle' : 'accountRouting.priorityTitle');
  const editMember = editing && members.find((m) => m.key === editing.member.key);

  function confirmEdit() {
    if (!editing || busy || conflicted || !editMember) return;
    const value = isWeight ? parseAccountWeightInput(editing.value) : parseAccountPriorityInput(editing.value);
    if (value === null) {
      notify.warn(t(isWeight ? 'accountRouting.weightInvalid' : 'accountRouting.priorityInvalid'));
      return;
    }
    update(editMember, editing.field, value);
    setEditing(null);
  }

  function tierTitle(priority: number) {
    const {kind, index} = accountTierLabel(priority);
    return kind === 'primary' ? t('accountRouting.tierPrimary')
      : kind === 'backup' ? t('accountRouting.tierBackup', {index: String(index)}) : t('accountRouting.tierCustom');
  }

  if (loading) {
    return (
      <div role="status" className="flex items-center justify-center gap-2 rounded-[20px] bg-muted py-12 text-xs text-muted-foreground">
        <Loader2 className="size-4 animate-spin" />
        {t('accountRouting.loading')}
      </div>
    );
  }
  const refresh = (
    <Button variant="outline" size="sm" className="h-9 rounded-full" disabled={busy}
            onClick={dirty ? undefined : () => void load(true)}>
      <RefreshCw className={operation === 'refresh' ? 'animate-spin' : ''} />
      {t('accountRouting.refresh')}
    </Button>
  );

  return (
    <div className="min-w-0 space-y-4 [overflow-wrap:anywhere]" aria-busy={busy}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="min-w-0 sm:flex-1">
          <h2 className="flex items-center gap-2 text-sm font-semibold">
            <Users className="size-4" />
            {t('accountRouting.title')}
          </h2>
          <p className="mt-1 text-xs leading-5 text-muted-foreground">{t('accountRouting.subtitle')}</p>
        </div>
        {dirty ? (
          <ConfirmDialog trigger={refresh} destructive confirmDisabled={busy}
                         title={t('accountRouting.unsavedSwitchTitle')} description={t('accountRouting.unsavedSwitchDesc')}
                         confirmText={t('accountRouting.discardRefresh')} onConfirm={() => load(true)} />
        ) : refresh}
      </div>
      {loadError && (
        <div role="alert" className="text-xs leading-5 text-destructive">
          {t('accountRouting.loadFailed', {message: loadError === 'accounts.refreshFailed'
            || loadError === 'accountRouting.policyInvalid' ? t(loadError) : loadError})}
        </div>
      )}
      {conflicted && <p role="alert" className="text-xs text-destructive">{t('accountRouting.accountChanged')}</p>}
      {errors.length > 0 && (
        <ul role="alert" className="max-h-40 space-y-1 overflow-auto rounded-xl bg-destructive/5 p-3 text-xs text-destructive">
          {errors.map((error, i) => <li key={i}>{error}</li>)}
        </ul>
      )}
      {savedPolicy && validScope && (
        <div className="grid min-w-0 grid-cols-1 items-start gap-4 xl:grid-cols-[minmax(0,1fr)_300px]">
          <section className="min-w-0 rounded-[20px] bg-muted p-2.5 sm:p-4" aria-label={t('accountRouting.title')}>
            <div className="mb-4 flex flex-wrap items-center gap-2">
              <span className="flex items-center gap-2 text-sm font-medium">
                <span className={`size-2.5 rounded-full ${active === null ? 'bg-muted-foreground' : 'bg-emerald-500'}`} />
                {t('accountRouting.entry')}
              </span>
              <span className="text-xs text-muted-foreground">
                {t('accountRouting.entrySummary', {total: members.length, stopped: members.filter((m) => !m.enabled).length})}
              </span>
            </div>
            {!members.length ? (
              <EmptyState icon={Users} title={t('accountRouting.emptyTitle')} description={t('accountRouting.emptyDesc')} />
            ) : (
              <ol className="relative space-y-3 pl-3 sm:pl-6">
                {tiers.map((tier, i) => {
                  const isActive = active === tier.priority;
                  const adjacent = adjacentAccountPriorities(levels, i);
                  return (
                    <li key={tier.priority} data-priority={tier.priority}
                        onDragOver={(event) => {
                          if (!dragged || busy || conflicted) return;
                          event.preventDefault();
                          setOverTier(tier.priority);
                        }}
                        onDragLeave={(event) => {
                          if (event.currentTarget.contains(event.relatedTarget as Node | null)) return;
                          setOverTier((current) => current === tier.priority ? null : current);
                        }}
                        onDrop={(event) => {
                          if (!dragged) return;
                          event.preventDefault();
                          update(dragged, 'priority', tier.priority);
                          setDragged(null);
                          setOverTier(null);
                        }}>
                      {i > 0 && policyAvailable && !closed && (
                        <p className="mb-2 text-xs text-muted-foreground">{t('accountRouting.tierConnector')}</p>
                      )}
                      <div className={`relative rounded-2xl border p-2 transition-colors sm:p-3 ${
                        overTier === tier.priority ? 'border-emerald-500/70 bg-emerald-500/5'
                          : isActive ? 'border-emerald-500/50 bg-background' : 'border-border bg-background/60'
                      }`}>
                        <span aria-hidden className={`absolute -left-3 top-5 size-2 rounded-full sm:-left-4 ${
                          isActive ? 'bg-emerald-500' : 'border border-muted-foreground/50 bg-background'
                        }`} />
                        <div className="mb-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs">
                          <span className={`grid size-5 place-items-center rounded-full font-semibold ${
                            isActive ? 'bg-emerald-700 text-white' : 'bg-muted text-muted-foreground'
                          }`}>{i + 1}</span>
                          <span className="font-semibold">{tierTitle(tier.priority)}</span>
                          <span className="text-muted-foreground">{t('accountRouting.tierPriority', {priority: tier.priority})}</span>
                          {policyAvailable && tier.members.length > 0 && (
                            <span className={`ml-auto flex items-center gap-1 text-xs ${
                              isActive ? 'text-emerald-700 dark:text-emerald-400' : 'text-muted-foreground'
                            }`}>
                              <CircleDot className="size-3 shrink-0" />
                              {t(isActive ? 'accountRouting.tierActive'
                                : closed ? 'accountRouting.tierInactive' : 'accountRouting.tierStandby')}
                            </span>
                          )}
                        </div>
                        {tier.members.length === 0 ? (
                          <div className="rounded-xl border border-dashed border-border px-3 py-4 text-center text-xs text-muted-foreground">
                            {t('accountRouting.tierEmpty')}
                          </div>
                        ) : (
                          <div className="space-y-2">
                            {tier.members.map((member) => (
                              <RoutingMember key={member.file} member={member} disabled={busy || conflicted}
                                             percent={policyAvailable && policy.strategy === 'weighted_round_robin' ? shares[member.file] : undefined}
                                             adjacent={adjacent}
                                             onMove={(priority) => update(member, 'priority', priority)}
                                             onEdit={(field) => setEditing({member, field, value: String(member[field])})}
                                             onToggle={() => void editor.toggle(member)}
                                             onDrag={(next) => { setDragged(next); setOverTier(null); }} />
                            ))}
                          </div>
                        )}
                      </div>
                    </li>
                  );
                })}
                {policyAvailable && (
                  <li className="flex min-h-8 flex-wrap items-center gap-x-2 text-xs text-muted-foreground">
                    {t(closed ? 'accountRouting.failoverClosed' : 'accountRouting.tierExhaustedDesc')}
                  </li>
                )}
              </ol>
            )}
          </section>
          <aside className="min-w-0 space-y-4">
            <RoutingPolicy editor={editor} />
            <div className="rounded-[20px] bg-muted p-4">
              <h3 className="mb-2 flex items-center gap-2 text-sm font-medium">
                <HeartPulse className="size-4" />
                {t('accountRouting.tierSummaryTitle')}
              </h3>
              <div className="space-y-1.5 text-xs text-muted-foreground">
                {tiers.map((tier) => (
                  <div key={tier.priority} className="flex items-center justify-between gap-2">
                    <span>{tierTitle(tier.priority)} ({tier.priority})</span>
                    <span className="tabular-nums">{tier.members.filter((m) => m.enabled).length}/{tier.members.length}</span>
                  </div>
                ))}
              </div>
              <p className="mt-3 text-xs leading-5 text-muted-foreground">{t('accountRouting.reloadHint')}</p>
            </div>
          </aside>
        </div>
      )}
      {dirty && (
        <div className="sticky bottom-[calc(5rem+env(safe-area-inset-bottom))] z-20 mx-auto flex w-full max-w-xl flex-wrap items-center gap-2 rounded-2xl border border-border/70 bg-background/95 px-3 py-2 shadow-lg backdrop-blur md:bottom-28">
          <span role="status" className="text-xs font-medium">{t('accountRouting.dirty', {count})}</span>
          <div className="ml-auto flex flex-wrap items-center gap-2">
            <Button variant="ghost" size="sm" className="h-9 rounded-full" disabled={busy || !savedPolicy} onClick={discard}>
              {t('accountRouting.discard')}
            </Button>
            <Button size="sm" className="h-9 rounded-full" disabled={busy || conflicted || !savedPolicy || ttlNumber === null}
                    onClick={() => void save()}>
              {operation === 'save' ? <Loader2 className="size-4 animate-spin" /> : <Save className="size-4" />}
              {t('accountRouting.save')}
            </Button>
          </div>
        </div>
      )}
      {editing && (
        <Dialog open onOpenChange={(open) => { if (!open) setEditing(null); }}>
          <DialogContent className="max-w-sm grid-cols-[minmax(0,1fr)]">
            <DialogHeader>
              <DialogTitle>{editTitle}</DialogTitle>
              <DialogDescription>{t(isWeight ? 'accountRouting.weightHint' : 'accountRouting.priorityHint')}</DialogDescription>
            </DialogHeader>
            <DialogBody>
              <div className="space-y-2 px-6 pb-4">
                <p className="text-xs [overflow-wrap:anywhere]">{editing.member.nickname || editing.member.uid}</p>
                {(!editMember || conflicted) && <p role="alert" className="text-xs text-destructive">{t('accountRouting.accountChanged')}</p>}
                <Input className="h-10 rounded-xl bg-background text-base tabular-nums sm:text-sm"
                       inputMode={isWeight ? 'decimal' : 'text'} aria-label={editTitle}
                       value={editing.value} onChange={(event) => setEditing({...editing, value: event.target.value})}
                       onKeyDown={(event) => { if (event.key === 'Enter' && !event.nativeEvent.isComposing) confirmEdit(); }} />
              </div>
            </DialogBody>
            <DialogFooter>
              <Button variant="outline" className="rounded-full" onClick={() => setEditing(null)}>{t('common.cancel')}</Button>
              <Button className="rounded-full" disabled={!editMember || busy || conflicted} onClick={confirmEdit}>{t('common.confirm')}</Button>
            </DialogFooter>
          </DialogContent>
        </Dialog>
      )}
    </div>
  );
}
