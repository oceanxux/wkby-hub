package pool

import (
	"strings"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/logfmt"
)

// 每个版本只保存被固定的账号标识。冷却、并发、积分及登录状态仍以池中记录为准。
// 承接新请求才会建立绑定，读取状态或列出候选不能抢占名额。
type SingleAccountState struct {
	UID   string     `json:"uid,omitempty"`
	State string     `json:"state"`
	Until *time.Time `json:"until,omitempty"`
}

type SingleAccountStatus struct {
	Enabled bool               `json:"enabled"`
	CN      SingleAccountState `json:"cn"`
	Global  SingleAccountState `json:"global"`
}

func (p *Pool) SetSingleAccount(enabled bool) {
	p.mu.Lock()
	defer p.mu.Unlock()
	p.singleAccount = enabled
	if !enabled && len(p.primary) > 0 {
		p.primary = nil
		p.dirty.Store(true)
	}
}

func (p *Pool) SingleAccountEnabled() bool {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.singleAccount
}

// 显式停用且旧租约已释放，才可让出名额。登录失效、限流、余额不足、
// 保护暂停和并发满都要留在本账号，不能借冷却兜底或跨版本重发。
func (p *Pool) primaryLocked(realm string) *entry {
	if !p.singleAccount {
		return nil
	}
	e := p.byUID[p.primary[realm]]
	if e == nil || e.a.Realm() != realm || (e.manualDisabled && e.inFlight.Load() == 0) {
		return nil
	}
	return e
}

func (p *Pool) permitsLocked(e *entry) bool {
	if !p.singleAccount {
		return true
	}
	primary := p.primaryLocked(e.a.Realm())
	return primary == nil || primary == e
}

func (p *Pool) pinLocked(e *entry) {
	if !p.singleAccount {
		return
	}
	realm := e.a.Realm()
	if p.primary[realm] == e.a.UID {
		return
	}
	if p.primary == nil {
		p.primary = make(map[string]string)
	}
	p.primary[realm] = e.a.UID
	p.dirty.Store(true)
}

// 两个版本都有同名模型时，未指定版本的请求固定走国内版；仅有国际版时
// 使用国际版。不可用也不在两个身份之间回退。显式版本及专属模型不变。
func (p *Pool) singleRealmLocked(realm string) string {
	if !p.singleAccount || realm != "" {
		return realm
	}
	for _, e := range p.byUID {
		if e.a.Realm() == "cn" {
			return "cn"
		}
	}
	return "global"
}

func (p *Pool) SingleRealm(realm string) string {
	p.mu.RLock()
	defer p.mu.RUnlock()
	return p.singleRealmLocked(realm)
}

func (p *Pool) SingleStatus() SingleAccountStatus {
	p.mu.RLock()
	defer p.mu.RUnlock()
	now := time.Now()
	status := func(realm string) SingleAccountState {
		st := SingleAccountState{State: "idle"}
		if !p.singleAccount {
			return st
		}
		e := p.byUID[p.primary[realm]]
		if e == nil || e.a.Realm() != realm {
			st.State = "unavailable"
			for _, candidate := range p.byUID {
				if candidate.a.Realm() == realm && candidate.healthy(now) && !p.inFlightFull(candidate) {
					st.State = "idle"
					break
				}
			}
			return st
		}
		st.UID = logfmt.UID8(e.a.UID)
		switch {
		case e.manualDisabled || e.refreshRiskActive(now):
			st.State = "paused"
		case e.disabled:
			st.State = "unavailable"
			if strings.Contains(e.reason, "12153") || strings.Contains(e.reason, "401 auth rejected") {
				st.State = "reauth"
			}
		case !e.healthy(now):
			until := e.until
			if e.breakerUntil.After(until) {
				until = e.breakerUntil
			}
			if e.degradeUntil.After(until) {
				until = e.degradeUntil
			}
			st.State = "cooling"
			if until.After(now) {
				st.Until = &until
			}
		case p.inFlightFull(e):
			st.State = "busy"
		default:
			st.State = "ready"
		}
		return st
	}
	return SingleAccountStatus{Enabled: p.singleAccount, CN: status("cn"), Global: status("global")}
}

// 需要在余额或凭据复核后再次确认。暂停、换绑或已有的冷却不能被慢查询覆盖。
func (p *Pool) CanDispatch(a *auth.Auth, model string) bool {
	p.mu.RLock()
	defer p.mu.RUnlock()
	if !p.singleAccount {
		return true
	}
	e := p.primaryLocked(a.Realm())
	return e != nil && e.a == a && e.healthyForModel(time.Now(), model)
}

// ReplaceDisconnected 在上游尚未收到请求且本地配置的连接无法建立时，
// 仅允许一次转交。必须有另外独立配置的线路，不得回落到直连。
// 不能移动有其他在途请求、拒绝记录、暂停、冷却或额度保护的主账号。
func (p *Pool) ReplaceDisconnected(a *auth.Auth, model string, configured []string) bool {
	p.mu.Lock()
	defer p.mu.Unlock()
	known := make(map[string]bool, len(configured))
	for _, name := range configured {
		if name != "" {
			known[name] = true
		}
	}
	if !p.singleAccount || !known[a.ProxyName] || a.CreditReserve != 0 {
		return false
	}
	now := time.Now()
	src := p.primaryLocked(a.Realm())
	if src == nil || src.a != a || src.inFlight.Load() != 1 || !src.healthyForModel(now, model) || src.sessionDeadFails > 0 || src.softStreak > 0 {
		return false
	}
	var next *entry
	for _, e := range p.byUID {
		if e.a.Realm() != a.Realm() || !known[e.a.ProxyName] || e.a.ProxyName == a.ProxyName ||
			e.sessionDeadFails > 0 || e.softStreak > 0 || !e.healthyForModel(now, model) || e.inFlight.Load() != 0 || !p.creditFloorOKLocked(e) {
			continue
		}
		if next == nil || e.credits > next.credits || (e.credits == next.credits && e.a.UID < next.a.UID) {
			next = e
		}
	}
	if next == nil {
		return false
	}
	p.pinLocked(next)
	return true
}

// RetryAfter 返回当前固定账号实际还需等待的时间，不泄露余额及身份。
func (p *Pool) RetryAfter(realm, model string) time.Duration {
	p.mu.RLock()
	defer p.mu.RUnlock()
	if !p.singleAccount {
		return 0
	}
	e := p.primaryLocked(p.singleRealmLocked(realm))
	if e == nil || e.disabled || e.manualDisabled {
		return 0
	}
	until := e.until
	if e.breakerUntil.After(until) {
		until = e.breakerUntil
	}
	if e.degradeUntil.After(until) {
		until = e.degradeUntil
	}
	if m, ok := e.modelCooldowns[model]; ok && m.Until.After(until) {
		until = m.Until
	}
	if wait := time.Until(until); wait > 0 {
		return wait
	}
	return 0
}
