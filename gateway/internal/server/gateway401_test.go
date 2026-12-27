package server

import (
	"testing"
	"time"
)

func TestGateway401GateCoalescesBurst(t *testing.T) {
	var g gateway401Gate
	base := time.Now()
	if !g.claim("u1", base) {
		t.Fatalf("first 401 in window must be claimed")
	}
	if g.claim("u1", base.Add(1*time.Second)) {
		t.Fatalf("second 401 within burst window must be coalesced")
	}
	if g.claim("u1", base.Add(4*time.Second)) {
		t.Fatalf("third 401 within burst window must be coalesced")
	}
	// 不同账号互不干扰
	if !g.claim("u2", base.Add(1*time.Second)) {
		t.Fatalf("other account must not be affected")
	}
	// 跨过合并窗后重新计一次
	if !g.claim("u1", base.Add(gateway401BurstWindow+time.Millisecond)) {
		t.Fatalf("401 after burst window must be claimed again")
	}
}
