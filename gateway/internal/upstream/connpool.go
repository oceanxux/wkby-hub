// connpool.go 按「账号凭据 + 出口线路基座」隔离出站连接池（借鉴 workbuddy2api-panel）。
//
// 为什么需要：*http.Transport 按 (host,port) 复用空闲连接，多账号共池会让同一条
// TLS 连接先后出现不同 Authorization，削弱 TLS 指纹与头序对齐。
// 隔离键为 sha256(realm + "\x00" + UID)（AT 轮换不拆池；UID 为空回落基座池）。
// 派生池从当前出口线路的基座 Transport Clone，保证命名线路与直连各自隔离不混池。
package upstream

import (
	"crypto/sha256"
	"encoding/hex"
	"net/http"
	"sync"
	"time"

	"workbuddy2api/internal/auth"
)

func credKey(a *auth.Auth) string {
	if a == nil || a.UID == "" {
		return ""
	}
	sum := sha256.Sum256([]byte(a.Realm() + "\x00" + a.UID))
	return hex.EncodeToString(sum[:8])
}

type credPoolEntry struct {
	baseTr *http.Transport // 派生时的源 Transport；线路切换导致源变了则重建
	tr     *http.Transport
	used   time.Time
}

type credPools struct {
	mu      sync.Mutex
	entries map[string]*credPoolEntry
	enabled bool
	max     int
	idle    time.Duration
}

const (
	derivedMaxIdleConns   = 4
	derivedMaxIdlePerHost = 2
)

func newCredPools(enabled bool) *credPools {
	return &credPools{entries: map[string]*credPoolEntry{}, enabled: enabled, max: 512, idle: 30 * time.Minute}
}

func (p *credPools) transport(key string, baseTr *http.Transport) *http.Transport {
	if key == "" || baseTr == nil {
		return baseTr
	}
	now := time.Now()
	p.mu.Lock()
	if !p.enabled {
		p.mu.Unlock()
		return baseTr
	}
	if e := p.entries[key]; e != nil && e.baseTr == baseTr {
		e.used = now
		tr := e.tr
		p.mu.Unlock()
		return tr
	}
	tr := baseTr.Clone()
	tr.MaxIdleConns = derivedMaxIdleConns
	tr.MaxIdleConnsPerHost = derivedMaxIdlePerHost
	old := p.entries[key]
	p.entries[key] = &credPoolEntry{baseTr: baseTr, tr: tr, used: now}
	p.evictLocked(now)
	p.mu.Unlock()
	if old != nil {
		old.tr.CloseIdleConnections()
	}
	return tr
}

func (p *credPools) evictLocked(now time.Time) {
	var victims []*http.Transport
	if p.idle > 0 {
		for k, e := range p.entries {
			if now.Sub(e.used) > p.idle {
				victims = append(victims, e.tr)
				delete(p.entries, k)
			}
		}
	}
	for p.max > 0 && len(p.entries) > p.max {
		oldestKey := ""
		var oldest time.Time
		for k, e := range p.entries {
			if oldestKey == "" || e.used.Before(oldest) {
				oldestKey, oldest = k, e.used
			}
		}
		if e := p.entries[oldestKey]; e != nil {
			victims = append(victims, e.tr)
			delete(p.entries, oldestKey)
		}
	}
	for _, tr := range victims {
		tr.CloseIdleConnections()
	}
}

func (p *credPools) setEnabled(on bool) {
	p.mu.Lock()
	if p.enabled == on {
		p.mu.Unlock()
		return
	}
	p.enabled = on
	old := p.entries
	p.entries = map[string]*credPoolEntry{}
	p.mu.Unlock()
	for _, e := range old {
		e.tr.CloseIdleConnections()
	}
}

func (p *credPools) size() int {
	p.mu.Lock()
	defer p.mu.Unlock()
	return len(p.entries)
}

// poolForClient 在保留原 client 超时参数的前提下，返回按凭据分池后的 client 副本。
func (p *credPools) poolForClient(base *http.Client, a *auth.Auth) *http.Client {
	if p == nil || base == nil {
		return base
	}
	baseTr, ok := base.Transport.(*http.Transport)
	if !ok {
		return base
	}
	tr := p.transport(credKey(a), baseTr)
	if tr == baseTr {
		return base
	}
	cp := *base
	cp.Transport = tr
	return &cp
}

func (c *Client) ConfigureConnPool(enabled bool, maxIdentities int, idle time.Duration) {
	if c.connPools == nil {
		return
	}
	c.connPools.setEnabled(enabled)
	c.connPools.mu.Lock()
	if maxIdentities > 0 {
		c.connPools.max = maxIdentities
	}
	if idle > 0 {
		c.connPools.idle = idle
	}
	c.connPools.mu.Unlock()
}

func (c *Client) ConnPoolSize() int {
	if c.connPools == nil {
		return 0
	}
	return c.connPools.size()
}
