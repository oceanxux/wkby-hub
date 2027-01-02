'use client';

import {useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState} from 'react';
import {accountApi, errText} from '@/lib/api';
import {useI18n} from '@/lib/i18n/provider';
import {useRealm, type Realm} from '@/lib/realm-context';
import {notify} from '@/lib/toast';
import {RELOAD_SCHEDULED_EVENT} from '@/lib/reload-state';
import {
  availabilityOf, isAccountAmbiguous, isAccountBanned, isRealmUnavailable, manualCoolingUntil, sessionInvalid,
} from '@/lib/account-status';
import {
  ACCOUNT_PRIORITY_LEVELS, DEFAULT_ACCOUNT_ROUTING, accountRoutingPatch, accountWeightPercentages, buildAccountTiers,
  clampAccountPriority, clampAccountWeight, confirmedPriorities, parseAccountAffinityTtl, previewAccountTier,
  readAccountRoutingPolicy, routingScope, sameRoutingPolicy,
  type AccountRoutingConfig, type AccountRoutingIdentity, type AccountRoutingMember, type AccountRoutingResponse,
  type RoutingEdit,
} from '@/lib/account-routing';
import type {Account, AccountsResponse} from '@/lib/types';

export interface RoutingBoardProps {
  upstreamId: number | null;
  realm: Realm;
  pool: AccountsResponse;
  accounts: Account[];
  onDirtyChange: (dirty: boolean) => void;
  onBusyChange: (busy: boolean) => void;
  onRefresh: () => Promise<boolean>;
  locked: boolean;
}

interface Member extends AccountRoutingMember {
  activePriority?: number;
  key: string;
  expected: AccountRoutingIdentity;
  canToggle: boolean;
}

function toMember(a: Account): Member {
  const held = manualCoolingUntil(a) !== null;
  const protectedHold = isAccountBanned(a) || sessionInvalid(a);
  const stopped = a.disabled_by_panel === true || (a.manual_disabled === true && !held) || a.disabled === true;
  const availability = availabilityOf(a);
  return {
    // 改名停用、恢复时沿用同一份草稿。换号、换企业或换版不能接收旧草稿。
    key: JSON.stringify([a.file.replace(/\.disabled$/, ''), a.uid, a.enterprise_id ?? '', a.realm ?? 'cn']),
    file: a.file,
    uid: a.uid,
    nickname: a.nickname || '',
    expected: {expected_uid: a.uid, expected_realm: a.realm ?? 'cn', expected_enterprise_id: a.enterprise_id ?? ''},
    credits: typeof a.credits === 'number' ? a.credits : null,
    weight: clampAccountWeight(a.weight),
    priority: clampAccountPriority(a.priority),
    activePriority: a.in_pool === true && !a.poolUnknown && Number.isInteger(a.active_priority)
      ? a.active_priority : undefined,
    enabled: !stopped,
    canToggle: !held && !isAccountAmbiguous(a) && !isRealmUnavailable(a) && !a.poolSessionMismatch
      && !(stopped && protectedHold),
    health: stopped ? 'disabled' : availability === 'cooling' ? 'cooling'
      : availability === 'online' && a.healthy !== false && !a.poolSessionMismatch ? 'healthy' : 'unknown',
  };
}

function removeEdit(edits: Map<string, RoutingEdit>, key: string, field: keyof RoutingEdit) {
  const edit = {...edits.get(key)};
  delete edit[field];
  if (Object.keys(edit).length) edits.set(key, edit);
  else edits.delete(key);
}

export function useAccountRouting({
  upstreamId, realm, pool, accounts, onDirtyChange, onBusyChange, onRefresh, locked,
}: RoutingBoardProps) {
  const {t, tp} = useI18n();
  const {routingDrafts} = useRealm();
  const scope = routingScope(upstreamId, realm);
  const [restored] = useState(() => routingDrafts.get(scope));
  const [edits, setEdits] = useState(() => restored?.edits ?? new Map<string, RoutingEdit>());
  // 刷新中（或刷新失败）仍显示服务端已确认的改动。新列表到达后以新列表为准。
  const [confirmed, setConfirmed] = useState<{source: Account[]; changes: Map<string, RoutingEdit>} | null>(null);
  const [policy, setPolicy] = useState<AccountRoutingConfig>(restored?.policy ?? DEFAULT_ACCOUNT_ROUTING);
  const [ttl, setTtl] = useState(restored?.policy ? restored.ttl : String(DEFAULT_ACCOUNT_ROUTING.affinity_ttl_seconds));
  const [savedPolicy, setSavedPolicy] = useState<AccountRoutingConfig | null>(null);
  const [details, setDetails] = useState<AccountRoutingResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [operation, setOperation] = useState<'save' | 'refresh' | 'toggle' | null>(null);
  const [errors, setErrors] = useState<string[]>([]);
  const sequence = useRef(0);
  const writing = useRef(false);
  useLayoutEffect(() => () => onBusyChange(false), [onBusyChange]);
  const busy = operation !== null || locked;
  const policyAvailable = upstreamId === null || pool.local_group_pool === true;

  // 每次分组切换时父组件以 scope 为 key 重新挂载。只接受同组且有明确归属的账号。
  const validScope = pool.upstream?.id === upstreamId && pool.upstream.is_default === (upstreamId === null)
    && pool.manageable !== false;
  const baseMembers = useMemo(() => {
    if (!validScope) return [];
    const list = accounts.filter((a) => (a.realm ?? 'cn') === realm && !!a.uid && !!a.file).map(toMember);
    if (confirmed?.source !== pool.accounts) return list;
    return list.map((m) => ({...m, ...confirmed.changes.get(m.key)}));
  }, [validScope, accounts, realm, pool.accounts, confirmed]);
  const byKey = useMemo(() => new Map(baseMembers.map((member) => [member.key, member])), [baseMembers]);
  const members = useMemo(() => baseMembers.map((m) => ({...m, ...edits.get(m.key)})), [baseMembers, edits]);
  const tiers = useMemo(() => {
    const all = buildAccountTiers(members);
    for (const priority of ACCOUNT_PRIORITY_LEVELS) {
      if (!all.some((tier) => tier.priority === priority)) all.push({priority, members: []});
    }
    return all.sort((a, b) => b.priority - a.priority);
  }, [members]);
  const shares = useMemo(() => accountWeightPercentages(tiers, {}), [tiers]);
  const active = policyAvailable && (upstreamId !== null || details?.mirrored !== false)
    ? previewAccountTier(tiers, policy.failover) : null;
  const ttlNumber = parseAccountAffinityTtl(ttl);
  const policyChanged = savedPolicy ? !sameRoutingPolicy(policy, savedPolicy)
    || ttlNumber !== savedPolicy.affinity_ttl_seconds : !!restored?.policy;
  const conflicted = !validScope || byKey.size !== baseMembers.length
    || [...edits.keys()].some((key) => !byKey.has(key)) || (policyChanged && !policyAvailable);
  const count = [...edits.values()].reduce((n, edit) => n + Object.keys(edit).length, policyChanged ? 1 : 0);
  const dirty = count > 0;

  useLayoutEffect(() => {
    onDirtyChange(dirty);
    onBusyChange(operation !== null);
    if (dirty) routingDrafts.set(scope, {
      groupId: upstreamId, realm, edits, policy: policyChanged ? policy : null, ttl,
      savedPolicy: savedPolicy ?? restored?.savedPolicy ?? null,
    });
    else routingDrafts.delete(scope);
  }, [dirty, operation, onDirtyChange, onBusyChange, routingDrafts, scope, upstreamId, realm, edits, policyChanged,
    policy, ttl, savedPolicy, restored]);

  const applyPolicy = useCallback((next: AccountRoutingConfig) => {
    setPolicy(next);
    setTtl(String(next.affinity_ttl_seconds));
  }, []);

  const load = useCallback(async (refresh: boolean) => {
    if (writing.current) return;
    const request = ++sequence.current;
    if (refresh) setOperation('refresh');
    setLoadError(null);
    try {
      const [response, refreshed] = await Promise.all([
        policyAvailable ? accountApi.routingConfig() : Promise.resolve(DEFAULT_ACCOUNT_ROUTING),
        refresh ? onRefresh() : Promise.resolve(true),
      ]);
      if (request !== sequence.current) return;
      const next = readAccountRoutingPolicy(response);
      if (!next || !refreshed) {
        setLoadError(next ? 'accounts.refreshFailed' : 'accountRouting.policyInvalid');
        return;
      }
      setDetails(response);
      setSavedPolicy(next);
      if (refresh || !restored?.policy) applyPolicy(next);
      else if (restored.savedPolicy) {
        // 站内导航期间别人可能改过共享策略，恢复时只覆盖本次草稿实际编辑的字段。
        setPolicy({...next, ...accountRoutingPatch(restored.savedPolicy, restored.policy)});
        if (parseAccountAffinityTtl(restored.ttl) === restored.savedPolicy.affinity_ttl_seconds) {
          setTtl(String(next.affinity_ttl_seconds));
        }
      }
      if (refresh) {
        setEdits(new Map());
        setErrors([]);
      }
    } catch (e) {
      if (request === sequence.current) setLoadError(errText(e));
    } finally {
      if (request === sequence.current) {
        setLoading(false);
        setOperation(null);
      }
    }
  }, [applyPolicy, onRefresh, policyAvailable, restored]);

  useEffect(() => {
    void load(false);
    return () => { sequence.current = sequence.current + 1; };
  }, [load]);

  function update(member: Member, field: keyof RoutingEdit, value: number) {
    const base = byKey.get(member.key);
    if (!base || busy || conflicted) return;
    setEdits((previous) => {
      const next = new Map(previous);
      if (value === base[field]) removeEdit(next, member.key, field);
      else next.set(member.key, {...next.get(member.key), [field]: value});
      return next;
    });
    setErrors([]);
  }

  function discard() {
    if (busy) return;
    if (savedPolicy) applyPolicy(savedPolicy);
    setEdits(new Map());
    setErrors([]);
  }

  async function refreshAfterWrite() {
    try {
      await onRefresh();
    } catch {
      notify.warn(t('accounts.refreshFailed'));
    }
  }

  async function toggle(member: Member) {
    if (writing.current || busy || conflicted || !member.canToggle || !byKey.has(member.key)) return;
    const request = sequence.current;
    writing.current = true;
    setOperation('toggle');
    try {
      const result = await accountApi.setDisabled(member.file, member.enabled, upstreamId, member.expected);
      if (request !== sequence.current) return;
      if (result?.ok !== true || result.disabled !== member.enabled
          || result.file?.replace(/\.disabled$/, '') !== member.file.replace(/\.disabled$/, '')) {
        notify.warn(result?.message ? tp(result.message) : t('accountRouting.toggleFailed'));
      } else {
        const message = member.enabled ? 'accountRouting.disabledSaved' : 'accountRouting.enabledSaved';
        notify.ok(t(message), result.message ? tp(result.message) : undefined);
      }
    } catch (e) {
      if (request === sequence.current) notify.err(errText(e));
    } finally {
      // 启用失败也可能已改回原文件名。只有列表能确认新文件名与真实停用位。
      if (request === sequence.current) await refreshAfterWrite();
      writing.current = false;
      setOperation(null);
    }
  }

  async function save() {
    if (writing.current || busy || !dirty || conflicted || !savedPolicy) return;
    if (ttlNumber === null) {
      notify.warn(t('accountRouting.affinityTtlInvalid'));
      return;
    }
    const request = sequence.current;
    writing.current = true;
    setOperation('save');
    const pending = new Map(edits);
    const failures: string[] = [];
    let scheduled = false;
    let warning: string | undefined;
    try {
      const priorities = baseMembers.flatMap((member) => {
        const priority = edits.get(member.key)?.priority;
        return priority === undefined ? [] : [{file: member.file, priority, ...member.expected}];
      });
      if (priorities.length) {
        try {
          const response = await accountApi.savePriorities(priorities, upstreamId);
          if (request !== sequence.current) return;
          const confirmed = confirmedPriorities(priorities, response);
          if (confirmed.size && response.reload_triggered) scheduled = true;
          for (const member of baseMembers) {
            if (edits.get(member.key)?.priority === undefined) continue;
            if (confirmed.has(member.file)) removeEdit(pending, member.key, 'priority');
            else {
              const error = Array.isArray(response?.results)
                && response.results.find((row) => row?.file === member.file)?.error;
              failures.push(`${member.nickname || member.file} · ${error ? tp(error) : t('accountRouting.partialFailed')}`);
            }
          }
        } catch (e) {
          failures.push(`${t('accountRouting.priorityLabel')} · ${errText(e)}`);
        }
      }
      for (const member of baseMembers) {
        if (request !== sequence.current) return;
        const weight = edits.get(member.key)?.weight;
        if (weight === undefined) continue;
        try {
          const value = weight === 1 ? 0 : weight;
          // 编排可能连续保存多个权重，交给账号目录热加载，避免逐个请求重启。
          const response = await accountApi.setWeight(member.file, value, upstreamId, member.expected, false);
          if (response?.ok !== true || response.weight !== value || response.file !== member.file) {
            throw new Error(t('accountRouting.partialFailed'));
          }
          if (response.reload_triggered) scheduled = true;
          removeEdit(pending, member.key, 'weight');
        } catch (e) {
          failures.push(`${member.nickname || member.file} · ${errText(e)}`);
        }
      }
      if (request !== sequence.current) return;
      if (policyChanged && policyAvailable) {
        try {
          const submitted = {...policy, affinity_ttl_seconds: ttlNumber};
          const patch = accountRoutingPatch(savedPolicy, submitted);
          const response = await accountApi.saveRoutingConfig(patch);
          if (request !== sequence.current) return;
          const accepted = readAccountRoutingPolicy(response);
          if (!accepted || !sameRoutingPolicy(accepted, {...accepted, ...patch})) throw new Error(t('accountRouting.partialFailed'));
          setDetails(response);
          setSavedPolicy(accepted);
          applyPolicy(accepted);
          if (response.reload_scheduled) scheduled = true;
          if (response.mirrored === false) warning = t('accountRouting.notMirrored');
          else if (response.reload_hint) warning = t(response.reload_hint === 'manual'
            ? 'accountRouting.reloadManual' : 'accountRouting.reloadUnknown');
        } catch (e) {
          failures.push(`${t('accountRouting.policyTitle')} · ${errText(e)}`);
        }
      }
      if (request !== sequence.current) return;
      if (scheduled) window.dispatchEvent(new Event(RELOAD_SCHEDULED_EVENT));
      if (edits.size) {
        const changes = new Map(confirmed?.source === pool.accounts ? confirmed.changes : []);
        for (const [key, edit] of edits) {
          const accepted = {...changes.get(key)};
          if (edit.priority !== undefined && pending.get(key)?.priority === undefined) accepted.priority = edit.priority;
          if (edit.weight !== undefined && pending.get(key)?.weight === undefined) accepted.weight = edit.weight;
          changes.set(key, accepted);
        }
        setConfirmed({source: pool.accounts, changes});
      }
      setEdits(pending);
      setErrors(failures);
      if (failures.length) notify.err(t('accountRouting.saveFailed', {message: failures[0]}));
      else if (warning) notify.warn(t('accountRouting.saved', {count}), warning);
      else notify.ok(t('accountRouting.saved', {count}), scheduled ? t('settings.applying') : undefined);
      if (edits.size) await refreshAfterWrite();
    } finally {
      writing.current = false;
      setOperation(null);
    }
  }

  return {
    members, tiers, shares, active, busy, operation, loading, loadError, errors, policy, details, policyAvailable,
    conflicted, validScope, count, dirty, ttl, ttlNumber, savedPolicy, setTtl, setPolicy, load, update, toggle, discard, save,
  };
}
