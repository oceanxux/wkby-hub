package server

import (
	"testing"

	"workbuddy2api/internal/auth"
	"workbuddy2api/internal/pool"
	"workbuddy2api/internal/upstream"
)

func TestApplyErrorPolicyModelPool14024OnlyCoolsModel(t *testing.T) {
	p := pool.New("")
	p.Add(&auth.Auth{UID: "u1", AccessToken: "at", RefreshToken: "rt", ExpiresAt: 9999999999})
	h := NewHandler(Config{Pool: p, Upstream: upstream.New()})

	body := `{"code":14024,"msg":"UsageLimitExceededModelPool"}`
	uerr := upstream.HTTPError(429, nil, body)
	if uerr == nil || uerr.Kind != upstream.ErrSoftRate {
		t.Fatalf("expected ErrSoftRate for 14024, got %+v", uerr)
	}
	h.applyErrorPolicy("u1", uerr.Kind, body, "glm-5.2", uerr)

	sts := p.StatusSnapshot().Accounts
	if len(sts) != 1 {
		t.Fatalf("expected 1 status, got %d", len(sts))
	}
	st := sts[0]
	if st.Cooling {
		t.Fatalf("account-level Cooling should be false on 14024")
	}
	if len(st.RateLimitedModels) != 1 || st.RateLimitedModels[0].Model != "glm-5.2" {
		t.Fatalf("unexpected rate_limited_models: %+v", st.RateLimitedModels)
	}
}
