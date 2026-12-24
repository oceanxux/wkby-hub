// upstreamhealth.go 上游「劣化但不报错」的滑窗告警（借鉴 workbuddy2api-panel）。
//
// 问题：网关只在请求失败时说话。上游慢到不可用时请求仍回 200，一条 WARN 都没有。
// 这里对所有 chat 请求按 5 分钟滑窗（20 个 15s 桶）采样，命中「慢请求占比 ≥30%」
// 或「5xx 占比 ≥10%」时聚合打一条 WARN（10 分钟内不重复）。
// 纯观测：不改任何请求路径、不影响选号、不发额外上游请求。
package server

import (
	"fmt"
	"log"
	"sync"
	"time"
)

const (
	upHealthWindow    = 5 * time.Minute
	upHealthWarnEvery = 10 * time.Minute
	upHealthMinSample = 10
	upHealthSlowTTFB  = 8 * time.Second
	upHealthSlowRatio = 0.30
	upHealthFailRatio = 0.10
	upHealthMinFail   = 3
	upHealthBuckets   = 20
	upHealthBucket    = upHealthWindow / upHealthBuckets
)

type upBucket struct {
	id                int64
	total, slow, fail int
	worst             time.Duration
}

type upHealth struct {
	mu       sync.Mutex
	buckets  [upHealthBuckets]upBucket
	lastWarn time.Time
	now      func() time.Time
}

func (u *upHealth) clock() time.Time {
	if u.now != nil {
		return u.now()
	}
	return time.Now()
}

// recordChatUpHealth 供 chatStat.done 单一收口调用。
// TTFB 取不到（如非流式请求未观测）时不计入慢请求，只按 HTTP 状态判 5xx。
func recordChatUpHealth(status int, ttfb time.Duration) {
	globalUpHealth.record(status, ttfb)
}

var globalUpHealth upHealth

func (u *upHealth) record(status int, ttfb time.Duration) {
	// 客户端主动断连（499）或本地未发出请求不计入，避免用户点「停止」污染慢/坏比例。
	if status == 499 {
		return
	}
	now := u.clock()
	u.mu.Lock()
	defer u.mu.Unlock()

	fail := status >= 500 && status <= 599
	id := now.UnixNano() / int64(upHealthBucket)
	b := &u.buckets[id%upHealthBuckets]
	if b.id != id {
		*b = upBucket{id: id}
	}
	b.total++
	if fail {
		b.fail++
	} else if ttfb >= upHealthSlowTTFB {
		b.slow++
		b.worst = max(b.worst, ttfb)
	}

	total, slow, fails, worst := u.windowLocked(id)
	if total < upHealthMinSample {
		return
	}
	slowBad := float64(slow) >= float64(total)*upHealthSlowRatio
	failBad := fails >= upHealthMinFail && float64(fails) >= float64(total)*upHealthFailRatio
	if !slowBad && !failBad {
		return
	}
	if !u.lastWarn.IsZero() && now.Sub(u.lastWarn) < upHealthWarnEvery {
		return
	}
	u.lastWarn = now
	log.Printf("WARN: [server] upstream degraded: 最近 %s 内 %d 条 chat 请求，"+
		"TTFB>=%s 占 %d%%（最慢 %s），5xx 占 %d%%——上游整体劣化，"+
		"请检查 provider 状态或调大客户端超时",
		upHealthWindow, total, upHealthSlowTTFB, upHealthPercent(slow, total),
		worst.Round(100*time.Millisecond), upHealthPercent(fails, total))
}

func (u *upHealth) windowLocked(cur int64) (total, slow, fails int, worst time.Duration) {
	for _, b := range u.buckets {
		if b.total == 0 || b.id <= cur-upHealthBuckets || b.id > cur {
			continue
		}
		total += b.total
		slow += b.slow
		fails += b.fail
		worst = max(worst, b.worst)
	}
	return
}

func upHealthPercent(n, total int) int {
	if total == 0 {
		return 0
	}
	return n * 100 / total
}

func (u *upHealth) summary() string {
	u.mu.Lock()
	defer u.mu.Unlock()
	total, slow, fails, _ := u.windowLocked(u.clock().UnixNano() / int64(upHealthBucket))
	return fmt.Sprintf("samples=%d slow=%d fails=%d lastWarn=%s",
		total, slow, fails, u.lastWarn.Format(time.RFC3339))
}
