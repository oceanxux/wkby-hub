package server

import (
	"bytes"
	"context"
	"encoding/json"
	"io"
	"net/http"
	"strings"
	"time"

	"workbuddy2api/internal/auth"
)

// One budget per incoming request. A local admission refusal is not an
// upstream failure and does not use up a paid attempt. Bound preflight work
// independently, even if the operator configured a very large account pool.
type creditChecks struct {
	denied  int
	elapsed time.Duration
}

const (
	reserveCheckLimit = 8
	reserveCheckTime  = 6 * time.Second
)

func (c *creditChecks) more(ctx context.Context) bool {
	return ctx.Err() == nil && c.denied < reserveCheckLimit && c.elapsed < reserveCheckTime
}

func (c *creditChecks) reject() bool {
	c.denied++
	return false
}

// Never use a case-insensitive, ambiguous or missing model field as evidence
// that an outbound chat is free. Check the actual payload after rewrites.
func singleChatModel(body []byte, expected string) string {
	if expected == "" || strings.TrimSpace(expected) != expected {
		return ""
	}
	d := json.NewDecoder(bytes.NewReader(body))
	if tok, err := d.Token(); err != nil || tok != json.Delim('{') {
		return ""
	}
	found := false
	for d.More() {
		tok, err := d.Token()
		key, ok := tok.(string)
		if err != nil || !ok {
			return ""
		}
		if strings.EqualFold(key, "model") {
			var name string
			if found || key != "model" || d.Decode(&name) != nil || name != expected {
				return ""
			}
			found = true
		} else if d.Decode(new(json.RawMessage)) != nil {
			return ""
		}
	}
	if tok, err := d.Token(); err != nil || tok != json.Delim('}') || !found || d.Decode(new(any)) != io.EOF {
		return ""
	}
	return expected
}

// The watcher replaces every Auth when any file changes. A change to another
// file is harmless, a changed billing identity or policy is not.
func (h *Handler) sameCreditAccount(a *auth.Auth) bool {
	cur := h.cfg.Pool.AuthByUID(a.UID)
	return cur == a || (cur != nil && cur.CreditReserve == a.CreditReserve &&
		cur.Realm() == a.Realm() && cur.EnterpriseID == a.EnterpriseID &&
		cur.FilePath == a.FilePath && cur.AccessTokenValue() == a.AccessTokenValue())
}

func (c *creditChecks) allow(ctx context.Context, h *Handler, a *auth.Auth, model string, body []byte) bool {
	if !h.sameCreditAccount(a) || ctx.Err() != nil {
		return c.reject()
	}
	if a.CreditReserve == 0 {
		return true
	}
	if a.CreditReserve < 0 || !c.more(ctx) {
		return c.reject()
	}
	start := time.Now()
	probe, cancel := context.WithTimeout(ctx, reserveCheckTime-c.elapsed)
	defer cancel()
	ok, err := h.cfg.Upstream.CheckCreditReserve(probe, a, a.CreditReserve, singleChatModel(body, model))
	c.elapsed += time.Since(start)
	if err != nil || !ok || probe.Err() != nil || !h.sameCreditAccount(a) {
		return c.reject()
	}
	return true
}

// Existing non-chat operations return only after a search or a submission
// has finished. Release before handling the response (including video polls).
// Media without a reserve keeps the original concurrency rules outside fixed mode.
func (c *creditChecks) submit(ctx context.Context, h *Handler, a *auth.Auth, search bool, model string, send func()) bool {
	if search || a.CreditReserve != 0 || h.cfg.Pool.SingleAccountEnabled() {
		release := h.cfg.Pool.Lease(a)
		if release == nil {
			if a.CreditReserve != 0 {
				c.reject()
			}
			return false
		}
		defer release()
	}
	if !c.allow(ctx, h, a, "", nil) || !h.cfg.Pool.CanDispatch(a, model) {
		return false
	}
	send()
	return true
}

func reserveUnavailable(w http.ResponseWriter) {
	writeOpenAIError(w, http.StatusServiceUnavailable, "credit_reserve",
		"No eligible account passed the credit reserve check. Check the balance and model pricing.")
}
