/**
 * Account routing orchestration pure helpers (zero runtime imports; Node testable).
 *
 * Mirrors CPA-style priority tiers for accounts themselves: higher priority
 * layers are preferred, members inside a layer are selected with existing
 * weight multipliers, and sticky sessions move away when the bound account is
 * unavailable or below the active layer.
 */
export type AccountRoutingStrategy = 'round_robin' | 'weighted_round_robin' | 'priority_fill';
export type AccountRoutingFailover = 'fail_closed' | 'tier_fallback';
export type AccountRoutingEditorMode = 'classic' | 'routing';

export const ACCOUNT_ROUTING_STORAGE_KEY = 'wb.account-routing-editor-mode';
export const ACCOUNT_PRIORITY_BOUNDS = {min: -1000, max: 1000} as const;
export const ACCOUNT_WEIGHT_BOUNDS = {min: 0.1, max: 100} as const;
export const ACCOUNT_PRIORITY_LEVELS = [0, -20, -30] as const;

/**
 * 上/下移一层时使用的目标层级（与渲染层级一致）：固定层级 0/-20/-30 始终
 * 可落位，成员/草稿里已存在的自定义层级也参与相邻步进；只有越过可见层级
 * 边界时才合成新的 ±10 层级。没有自定义层级时保持固定层级的原语义。
 */
function stepTargetPriority(
  current: number,
  direction: 'up' | 'down',
  draft: Record<string, number> = {},
  members: readonly AccountRoutingMember[] = [],
): number | null {
  const visible = new Set<number>([...ACCOUNT_PRIORITY_LEVELS, clampAccountPriority(current)]);
  // 渲染层级按“生效优先级”（草稿优先于已保存成员值）计算；不能把成员旧值
  // 也并入可见层级，否则最后一个成员移走后的自定义层会变成幽灵层。
  for (const member of members) {
    const effective = draft[member.file] !== undefined
      ? draft[member.file] : member.priority;
    visible.add(clampAccountPriority(effective));
  }
  const levels = [...visible].sort((a, b) => b - a);
  return adjacentAccountPriorities(levels, levels.indexOf(current))[direction];
}

/** 渲染时直接复用已排序的可见层级，避免每个按钮都遍历整组账号。 */
export function adjacentAccountPriorities(levels: readonly number[], index: number) {
  const p = levels[index];
  return {
    up: levels[index - 1] ?? (p > 0 && p < ACCOUNT_PRIORITY_BOUNDS.max
      ? Math.min(ACCOUNT_PRIORITY_BOUNDS.max, p + 10) : null),
    down: levels[index + 1] ?? (p > ACCOUNT_PRIORITY_BOUNDS.min
      ? Math.max(ACCOUNT_PRIORITY_BOUNDS.min, p - 10) : null),
  };
}

export interface AccountRoutingConfig {
  strategy: AccountRoutingStrategy;
  affinity: boolean;
  affinity_ttl_seconds: number;
  failover: AccountRoutingFailover;
}

export interface AccountRoutingResponse extends AccountRoutingConfig {
  mirrored?: boolean;
  reload_scheduled?: boolean;
  reload_hint?: 'manual' | 'unknown';
}

export interface AccountRoutingIdentity {
  expected_uid: string;
  expected_realm: 'cn' | 'global';
  expected_enterprise_id: string;
}

export type RoutingEdit = {priority?: number; weight?: number};

/** 仅在已登录的布局中留存。键包括分组与版本，值不含凭据或余额。 */
export interface RoutingSessionDraft {
  groupId: number | null;
  realm: 'cn' | 'global';
  edits: Map<string, RoutingEdit>;
  policy: AccountRoutingConfig | null;
  savedPolicy: AccountRoutingConfig | null;
  ttl: string;
}

export function routingScope(groupId: number | null, realm: 'cn' | 'global'): string {
  return `${groupId ?? 'default'}:${realm}`;
}

export const DEFAULT_ACCOUNT_ROUTING: AccountRoutingConfig = {
  strategy: 'weighted_round_robin',
  affinity: true,
  affinity_ttl_seconds: 1800,
  failover: 'tier_fallback',
};

export interface AccountRoutingMember {
  file: string;
  uid: string;
  nickname: string;
  credits: number | null;
  weight: number;
  priority: number;
  enabled: boolean;
  health: 'healthy' | 'cooling' | 'disabled' | 'unknown';
}

export interface AccountRoutingTier {
  priority: number;
  members: AccountRoutingMember[];
}

export interface AccountRoutingDraft {
  priorities: Record<string, number>;
  weights: Record<string, number>;
  enabled: Record<string, boolean>;
}

export interface AccountRoutingChange {
  key: string;
  kind: 'priority' | 'weight' | 'enabled';
  file: string;
  label: string;
  from: number | boolean;
  to: number | boolean;
}

export function readAccountRoutingMode(): AccountRoutingEditorMode {
  try {
    return window.localStorage.getItem(ACCOUNT_ROUTING_STORAGE_KEY) === 'routing' ? 'routing' : 'classic';
  } catch {
    return 'classic';
  }
}

export function writeAccountRoutingMode(mode: AccountRoutingEditorMode): void {
  try {
    window.localStorage.setItem(ACCOUNT_ROUTING_STORAGE_KEY, mode);
  } catch {
    /* storage unavailable; session state still applies */
  }
}

export function clampAccountPriority(value: unknown): number {
  if (typeof value === 'boolean') return 0;
  if (typeof value === 'string') {
    const text = value.trim();
    if (!/^[+-]?\d+$/.test(text)) return 0;
    value = Number(text);
  }
  if (typeof value !== 'number' || !Number.isFinite(value)) return 0;
  return Math.max(ACCOUNT_PRIORITY_BOUNDS.min,
    Math.min(ACCOUNT_PRIORITY_BOUNDS.max, Math.trunc(value)));
}

export function parseAccountPriorityInput(value: string): number | null {
  const text = value.trim();
  if (!/^[+-]?\d+$/.test(text)) return null;
  const n = Number(text);
  if (!Number.isInteger(n) || n < ACCOUNT_PRIORITY_BOUNDS.min || n > ACCOUNT_PRIORITY_BOUNDS.max) return null;
  return n;
}

export function parseAccountWeightInput(value: string): number | null {
  const text = value.trim();
  if (!/^(?:\d+\.?\d*|\.\d+)$/.test(text)) return null;
  const n = Number(text);
  return n >= ACCOUNT_WEIGHT_BOUNDS.min && n <= ACCOUNT_WEIGHT_BOUNDS.max ? n : null;
}

export function parseAccountAffinityTtl(value: string): number | null {
  const text = value.trim();
  if (!/^\d+$/.test(text)) return null;
  const n = Number(text);
  return n <= 86400 ? n : null;
}

export function clampAccountWeight(value: unknown): number {
  if (typeof value === 'boolean') return 1;
  if (typeof value === 'string') {
    const text = value.trim();
    if (!/^[+-]?(?:\d+\.?\d*|\.\d+)$/.test(text)) return 1;
    value = Number(text);
  }
  if (typeof value !== 'number' || !Number.isFinite(value) || value <= 0) return 1;
  return Math.max(ACCOUNT_WEIGHT_BOUNDS.min, Math.min(ACCOUNT_WEIGHT_BOUNDS.max, value));
}

/** Build descending priority tiers. Missing priority means layer 0. */
export function buildAccountTiers<T extends AccountRoutingMember>(members: readonly T[]) {
  const byPriority = new Map<number, T[]>();
  for (const member of members) {
    const priority = clampAccountPriority(member.priority);
    const list = byPriority.get(priority);
    if (list) list.push(member);
    else byPriority.set(priority, [member]);
  }
  return [...byPriority.entries()]
    .sort(([left], [right]) => right - left)
    .map(([priority, list]) => ({
      priority,
      members: list.slice().sort((left, right) => {
        if (left.enabled !== right.enabled) return left.enabled ? -1 : 1;
        return right.weight - left.weight;
      }),
    }));
}

/** Tier label: 0 -> primary, -20 -> backup 1, -30 -> backup 2, other -> custom. */
export function accountTierLabel(priority: number): {kind: 'primary' | 'backup' | 'custom'; index: number} {
  const p = clampAccountPriority(priority);
  if (p === 0) return {kind: 'primary', index: 0};
  if (p === -20) return {kind: 'backup', index: 1};
  if (p === -30) return {kind: 'backup', index: 2};
  return {kind: 'custom', index: 0};
}

/** 预览只使用可见账号。固定的空层不是已配置层，不能阻止备用层成为首层。 */
export function previewAccountTier(
  tiers: readonly AccountRoutingTier[], failover: AccountRoutingFailover,
): number | null {
  for (const tier of tiers) {
    if (!tier.members.length) continue;
    if (tier.members.some((m) => m.enabled && m.health === 'healthy')) return tier.priority;
    if (failover === 'fail_closed') break;
  }
  return null;
}

export function accountWeightPercentages(
  tiers: readonly AccountRoutingTier[],
  draftWeights: Record<string, number>,
): Record<string, number> {
  const out: Record<string, number> = {};
  for (const tier of tiers) {
    const active = tier.members.filter((m) => m.enabled);
    const total = active.reduce((sum, m) => sum + Math.max(0.1, draftWeights[m.file] ?? m.weight), 0);
    for (const member of tier.members) {
      out[member.file] = !member.enabled || total <= 0
        ? 0
        : Math.round(((Math.max(0.1, draftWeights[member.file] ?? member.weight) / total) * 1000)) / 10;
    }
  }
  return out;
}

export function stepAccountPriority(
  draft: Record<string, number>,
  file: string,
  direction: 'up' | 'down',
  members: readonly AccountRoutingMember[],
): Record<string, number> {
  const member = members.find((m) => m.file === file);
  if (!member) return {...draft};
  const current = clampAccountPriority(draft[file] ?? clampAccountPriority(member.priority));
  const target = stepTargetPriority(current, direction, draft, members);
  if (target === null || target === current) return {...draft};
  return {...draft, [file]: target};
}

export function canStepAccountPriority(
  draft: Record<string, number>,
  file: string,
  direction: 'up' | 'down',
  members: readonly AccountRoutingMember[],
): boolean {
  const member = members.find((m) => m.file === file);
  if (!member) return false;
  const current = clampAccountPriority(draft[file] ?? clampAccountPriority(member.priority));
  const target = stepTargetPriority(current, direction, draft, members);
  return target !== null && target !== current;
}

export function moveAccountToTier(
  draft: Record<string, number>,
  file: string,
  targetPriority: number,
  members: readonly AccountRoutingMember[],
): Record<string, number> {
  const current = draft[file] ?? clampAccountPriority(members.find((m) => m.file === file)?.priority ?? 0);
  const target = clampAccountPriority(targetPriority);
  if (current === target) return {...draft};
  return {...draft, [file]: target};
}

export function validateAccountTierMove(
  priority: number,
  failover: AccountRoutingFailover,
): string | null {
  if (!Number.isInteger(priority) || priority < ACCOUNT_PRIORITY_BOUNDS.min || priority > ACCOUNT_PRIORITY_BOUNDS.max) {
    return 'priority_out_of_range';
  }
  if (failover === 'fail_closed' && priority < 0) return null;
  return null;
}

export function validateAccountRoutingDraft(
  draft: AccountRoutingDraft,
  members: readonly AccountRoutingMember[],
): string | null {
  for (const member of members) {
    const p = draft.priorities[member.file] ?? clampAccountPriority(member.priority);
    if (!Number.isInteger(p) || p < ACCOUNT_PRIORITY_BOUNDS.min || p > ACCOUNT_PRIORITY_BOUNDS.max) {
      return 'accountRouting.priorityInvalid';
    }
    const w = draft.weights[member.file] ?? member.weight;
    if (!Number.isFinite(w) || w <= 0 || w < ACCOUNT_WEIGHT_BOUNDS.min || w > ACCOUNT_WEIGHT_BOUNDS.max) {
      return 'accountRouting.weightInvalid';
    }
  }
  return null;
}

export function collectAccountRoutingChanges(
  saved: AccountRoutingDraft,
  draft: AccountRoutingDraft,
  members: readonly AccountRoutingMember[],
): AccountRoutingChange[] {
  const out: AccountRoutingChange[] = [];
  for (const member of members) {
    const label = member.nickname || member.uid.slice(0, 8);
    const prevP = saved.priorities[member.file] ?? clampAccountPriority(member.priority);
    const nextP = draft.priorities[member.file] ?? prevP;
    if (prevP !== nextP) out.push({key: `p:${member.file}`, kind: 'priority', file: member.file, label, from: prevP, to: nextP});
    const prevW = saved.weights[member.file] ?? clampAccountWeight(member.weight);
    const nextW = draft.weights[member.file] ?? prevW;
    if (prevW !== nextW) out.push({key: `w:${member.file}`, kind: 'weight', file: member.file, label, from: prevW, to: nextW});
    const prevE = saved.enabled[member.file] ?? member.enabled;
    const nextE = draft.enabled[member.file] ?? prevE;
    if (prevE !== nextE) out.push({key: `e:${member.file}`, kind: 'enabled', file: member.file, label, from: prevE, to: nextE});
  }
  return out;
}

export function validateAccountRoutingPolicy(patch: Partial<AccountRoutingConfig>): string | null {
  if (patch.strategy !== undefined &&
      !['round_robin', 'weighted_round_robin', 'priority_fill'].includes(patch.strategy)) {
    return 'accountRouting.policyInvalid';
  }
  if (patch.affinity !== undefined && typeof patch.affinity !== 'boolean') return 'accountRouting.policyInvalid';
  if (patch.affinity_ttl_seconds !== undefined &&
      (!Number.isInteger(patch.affinity_ttl_seconds) || patch.affinity_ttl_seconds < 0 || patch.affinity_ttl_seconds > 86400)) {
    return 'accountRouting.affinityTtlInvalid';
  }
  if (patch.failover !== undefined &&
      !['fail_closed', 'tier_fallback'].includes(patch.failover)) return 'accountRouting.policyInvalid';
  return null;
}

/** 不能把缺字段、错误页或失败回执补成一份“成功”的默认配置。 */
export function readAccountRoutingPolicy(value: AccountRoutingResponse): AccountRoutingConfig | null {
  if (!value || typeof value !== 'object' || ('ok' in value && value.ok !== true)
      || 'error' in value || typeof value.strategy !== 'string' || typeof value.affinity !== 'boolean'
      || !Number.isInteger(value.affinity_ttl_seconds) || typeof value.failover !== 'string'
      || validateAccountRoutingPolicy(value)) return null;
  const {strategy, affinity, affinity_ttl_seconds, failover} = value;
  return {strategy, affinity, affinity_ttl_seconds, failover};
}

export function sameRoutingPolicy(a: AccountRoutingConfig, b: AccountRoutingConfig): boolean {
  return a.strategy === b.strategy && a.affinity === b.affinity
    && a.affinity_ttl_seconds === b.affinity_ttl_seconds && a.failover === b.failover;
}

export function accountRoutingPatch(saved: AccountRoutingConfig, draft: AccountRoutingConfig): Partial<AccountRoutingConfig> {
  return {
    ...(draft.strategy !== saved.strategy && {strategy: draft.strategy}),
    ...(draft.affinity !== saved.affinity && {affinity: draft.affinity}),
    ...(draft.affinity_ttl_seconds !== saved.affinity_ttl_seconds && {affinity_ttl_seconds: draft.affinity_ttl_seconds}),
    ...(draft.failover !== saved.failover && {failover: draft.failover}),
  };
}

export type AccountPriorityItem = {file: string; priority: number} & AccountRoutingIdentity;
export interface AccountPriorityResult {
  ok: boolean;
  saved: number;
  reload_triggered: boolean;
  results: {ok: boolean; file: string; uid?: string; priority?: number; error?: string; changed?: boolean}[];
}

/** 只接收与请求逐条匹配的回执。部分成功时 ok=false，失败项保留供重试。 */
export function confirmedPriorities(items: readonly AccountPriorityItem[], response: AccountPriorityResult): Set<string> {
  const accepted = new Set<string>();
  if (!response || typeof response.ok !== 'boolean' || !Array.isArray(response.results)) return accepted;
  const replies = new Map<string, AccountPriorityResult['results'][number] | null>();
  for (const row of response.results) {
    if (row && typeof row.file === 'string') replies.set(row.file, replies.has(row.file) ? null : row);
  }
  for (const item of items) {
    const row = replies.get(item.file);
    if (row?.ok === true && row.uid === item.expected_uid && row.priority === item.priority) accepted.add(item.file);
  }
  // 总数、逐条回执或整体结果相互矛盾时，不能把整批视为成功。
  if (response.saved !== response.results.filter((r) => r?.ok === true).length
      || (accepted.size === items.length && (!response.ok || response.results.length !== items.length))) {
    accepted.clear();
  }
  return accepted;
}
