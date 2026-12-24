package server

import (
	"testing"
	"time"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/pool"
	"workbuddy2api/internal/upstream"
)

func TestApplyErrorPolicyModelBusy14003OnlyCoolsModel(t *testing.T) {
	p := pool.New("")
	p.Add(&auth.Auth{UID: "u1", AccessToken: "at", Domain: "www.workbuddy.ai"})
	h := &Handler{cfg: Config{Pool: p, SoftCooldown: 10 * time.Minute}}

	body := `{"code":14003,"msg":"too many requests","displayMsg":{"zh":"模型繁忙，请换模型或稍后重试"}}`
	h.applyErrorPolicy("u1", upstream.ErrSoftRate, body, "global:kimi-k3.2-flash", nil)

	// 账号级不应进入冷却，其他模型应仍可选中。
	if picked := p.Pick("global:hy4flash"); picked == nil || picked.UID != "u1" {
		t.Fatalf("other model should stay selectable after 14003, got=%v", picked)
	}
	// 被 14003 命中的模型应处于模型级短冷却，状态里记录 "14003 model busy"。
	sts := p.List()
	if len(sts) != 1 {
		t.Fatalf("list len=%d want 1", len(sts))
	}
	if sts[0].Cooling {
		t.Errorf("account-level Cooling should be false on 14003")
	}
	if len(sts[0].RateLimitedModels) != 1 || sts[0].RateLimitedModels[0].Model != "global:kimi-k3.2-flash" ||
		sts[0].RateLimitedModels[0].Reason != "14003 model busy" {
		t.Fatalf("unexpected rate_limited_models: %+v", sts[0].RateLimitedModels)
	}
	rem := time.Until(sts[0].RateLimitedModels[0].Until)
	if rem <= 0 || rem > 35*time.Second {
		t.Errorf("14003 cooldown duration=%s want ~30s", rem)
	}
}
