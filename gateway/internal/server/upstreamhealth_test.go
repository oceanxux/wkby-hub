package server

import (
	"testing"
	"time"
)

func newTestUpHealth(now *time.Time) *upHealth {
	return &upHealth{now: func() time.Time { return *now }}
}

func TestUpHealthSlowRatioFires(t *testing.T) {
	now := time.Date(2026, 12, 24, 15, 0, 0, 0, time.Local)
	u := newTestUpHealth(&now)
	for i := 0; i < 6; i++ {
		u.record(200, 2*time.Second)
	}
	if !u.lastWarn.IsZero() {
		t.Fatal("慢请求未到阈值不应告警")
	}
	for i := 0; i < 4; i++ {
		u.record(200, 20*time.Second)
	}
	if u.lastWarn.IsZero() {
		t.Fatalf("慢请求 40%% 应告警（%s）", u.summary())
	}
}

func TestUpHealthFailRatioFiresAndThrottle(t *testing.T) {
	now := time.Date(2026, 12, 24, 15, 0, 0, 0, time.Local)
	u := newTestUpHealth(&now)
	for i := 0; i < 8; i++ {
		u.record(200, time.Second)
	}
	for i := 0; i < 3; i++ {
		u.record(502, 0)
	}
	first := u.lastWarn
	if first.IsZero() {
		t.Fatalf("11 条里 3 条 5xx 应告警（%s）", u.summary())
	}
	// 10 分钟内持续失败不重复告警
	now = now.Add(2 * time.Minute)
	for i := 0; i < 20; i++ {
		u.record(503, 0)
	}
	if !u.lastWarn.Equal(first) {
		t.Fatal("冷却期内不应重复告警")
	}
}

func TestUpHealthIgnores499AndSlidesOut(t *testing.T) {
	now := time.Date(2026, 12, 24, 15, 0, 0, 0, time.Local)
	u := newTestUpHealth(&now)
	for i := 0; i < 20; i++ {
		u.record(499, 30*time.Second)
	}
	if !u.lastWarn.IsZero() {
		t.Fatal("499 不应参与告警统计")
	}
	// 先造一轮慢告警，再把时间推进 6 分钟，旧桶滑出后恢复正常
	for i := 0; i < 10; i++ {
		u.record(200, 15*time.Second)
	}
	if u.lastWarn.IsZero() {
		t.Fatal("10 条慢请求应触发告警")
	}
	now = now.Add(6 * time.Minute)
	u.lastWarn = time.Time{}
	for i := 0; i < 15; i++ {
		u.record(200, time.Second)
	}
	if !u.lastWarn.IsZero() {
		t.Fatal("旧桶滑出窗口后不应再告警")
	}
}
