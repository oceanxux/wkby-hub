package server

import (
	"encoding/json"
	"errors"
	"io"
	"log"
	"net/http"
	"strings"
	"time"

	"workbuddy2api/internal/logfmt"
	"workbuddy2api/internal/pool"
	"workbuddy2api/internal/upstream"
)

// ---------------------------------------------------------------------------
// /v1/tools/search —— agenttool web search 透传（账号池轮转 + 15001 配额冷却）
// ---------------------------------------------------------------------------

// toolSearchRequest /v1/tools/search 入站请求体。
type toolSearchRequest struct {
	Realm          string   `json:"realm"`
	Query          string   `json:"query"`
	MaxResults     int      `json:"max_results"`
	AllowedDomains []string `json:"allowed_domains"`
	BlockedDomains []string `json:"blocked_domains"`
	Freshness      string   `json:"freshness"`
}

// toolSearchValidity 搜索配额冷却的统一时长（账号级，无模型豁免语义）。
// 15001 是日配额：与硬冷却不同，它随当日重置自然恢复，软冷却到次日 04:00 的
// 既有 CooldownUntilTomorrow4AM 语义最贴近（签到/配额刷新窗口一致），
// 但保守起见先给短软冷却——若上游日初即重置，短冷却让号更早回池；
// 持续 15001 的号会被后续请求反复冷却，自然收敛到“全天不可用”。
const toolSearchQuotaCooldown = 10 * time.Minute

// Scoped searches require the same realm in both the path and the request.
// Older servers do not have the scoped route, so a rolling update cannot
// silently turn a restricted search into an unrestricted one.
func setSearchAccount(w http.ResponseWriter, r *http.Request, uid string) {
	const header = "X-WB-Group-Account"
	w.Header().Del(header)
	if r.Header.Get("X-WB-Want-Account") != "1" || uid == "" {
		return
	}
	short := logfmt.UID8(uid)
	for _, c := range short {
		if !(c >= 'a' && c <= 'z' || c >= 'A' && c <= 'Z' || c >= '0' && c <= '9' || c == '-' || c == '_' || c == '.') {
			return
		}
	}
	w.Header().Set(header, short)
}

func (h *Handler) toolSearch(w http.ResponseWriter, r *http.Request) {
	start := time.Now()
	var req toolSearchRequest
	dec := json.NewDecoder(r.Body)
	if err := dec.Decode(&req); err != nil || dec.Decode(new(any)) != io.EOF {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid request body"})
		return
	}
	route := r.PathValue("realm")
	single := h.cfg.Pool.SingleAccountEnabled() || route != "" || r.Header.Get("X-WB-Search-Attempts") == "1"
	if (req.Realm != "" && req.Realm != "cn" && req.Realm != "global") || (route != "" && route != req.Realm) {
		writeJSON(w, http.StatusBadRequest, map[string]any{"error": "invalid or inconsistent search realm"})
		return
	}
	req.Query = strings.TrimSpace(req.Query)
	if req.Query == "" {
		writeJSON(w, http.StatusBadRequest, map[string]any{
			"error": "query is required",
		})
		return
	}
	if req.MaxResults <= 0 {
		req.MaxResults = 5
	}
	if req.MaxResults > 20 {
		req.MaxResults = 20
	}
	switch req.Freshness {
	case "", "d1", "m1", "y1":
	default:
		writeJSON(w, http.StatusBadRequest, map[string]any{
			"error": "freshness must be one of: d1, m1, y1",
		})
		return
	}

	// blocked_domains：官方 CLI 语义是拼进 query 文本（" -site:domain"）。
	// 在网关层完成拼接，调用方（DSH 插件）无需自行处理。
	q := req.Query
	for _, d := range req.BlockedDomains {
		d = strings.TrimSpace(d)
		if d != "" {
			q += " -site:" + d
		}
	}

	upReq := upstream.AgentToolSearchRequest{
		Query:          q,
		Type:           "text2text",
		MaxResults:     req.MaxResults,
		AllowedDomains: req.AllowedDomains,
		Freshness:      req.Freshness,
	}

	tried := map[string]bool{}
	var guard creditChecks
	var lastBody string
	var lastStatus int
	quotaExhausted := 0 // 15001 计数：全部号配额耗尽时末端语义化

	for i := 0; i < h.cfg.MaxRotate; i++ {
		acct := h.cfg.Pool.PickExcludingForRealm(tried, "", req.Realm)
		if acct == nil {
			break
		}
		// realm 由账号本身决定（agentToolSearchBase 分域），CN/global 都可搜。
		tried[acct.UID] = true
		var resp *upstream.AgentToolSearchResponse
		var err error
		if !guard.submit(r.Context(), h, acct, true, "", func() {
			setSearchAccount(w, r, acct.UID)
			resp, err = h.cfg.Upstream.AgentToolSearch(r.Context(), acct, upReq)
		}) {
			if h.cfg.Pool.SingleAccountEnabled() || !guard.more(r.Context()) {
				break
			}
			if acct.CreditReserve > 0 {
				i--
			}
			continue
		}

		var uerr *upstream.Error
		if errors.As(err, &uerr) {
			// A scoped client must see provider throttling and credential failures.
			if single || h.cfg.Pool.SingleAccountEnabled() {
				h.applyErrorPolicy(acct.UID, uerr.Kind, uerr.Msg, "", uerr)
				h.singleRetryAfter(w, req.Realm, "")
				status := uerr.Status
				if uerr.Kind == upstream.ErrSoftRate {
					status = http.StatusTooManyRequests
				} else if status < 400 || status > 599 {
					status = http.StatusBadGateway
				}
				writeJSON(w, status, map[string]any{"error": "search request was rejected"})
				return
			}
			lastStatus = uerr.Status
			lastBody = uerr.Msg
			switch uerr.Kind {
			case upstream.ErrSoftRate, upstream.ErrAccountFault, upstream.ErrWafBlock,
				upstream.ErrServer, upstream.ErrNotFound:
				// 账号级可轮转故障：走既有错误策略（冷却/计数）+ 换号。
				h.applyErrorPolicy(acct.UID, uerr.Kind, uerr.Msg, "", uerr)
				h.cfg.Pool.NoteError(acct.UID)
				continue
			case upstream.ErrSessionDead, upstream.ErrAuthRejected:
				h.applyErrorPolicy(acct.UID, uerr.Kind, uerr.Msg, "", uerr)
				continue
			default:
				// ErrClient / ErrBadParams / 其他：请求问题，不罚号不轮转，透传。
				writeJSON(w, http.StatusBadRequest, map[string]any{
					"error": "search request rejected by upstream",
					"code":  int(uerr.Kind),
					"msg":   uerr.Msg,
				})
				log.Printf("WARN: [server] search client error acct=%s: %s", logfmt.Label(acct.UID, acct.Nickname), uerr.Msg)
				return
			}
		}
		if err != nil {
			// 非分类错误（marshal 等本地问题）：透传 500。
			writeJSON(w, http.StatusInternalServerError, map[string]any{"error": "web search failed"})
			return
		}

		// 上游 200 但业务码非 0（搜索域的业务信封，如 15001）。
		if resp.Code != 0 {
			lastBody = resp.Msg
			lastStatus = http.StatusTooManyRequests
			if resp.IsQuotaExhausted() {
				quotaExhausted++
				// 15001 是账号级搜索日配额：软冷却该号（不熔断不禁用），换号重试。
				// 固定时长软冷却（不走 CooldownSoftRate 的 streak 退避：搜索配额
				// 与请求频率无关，固定 10 分钟即语义；恢复由上游日重置或冷却到期）。
				h.cfg.Pool.Cooldown(acct.UID, pool.CoolSoft, toolSearchQuotaCooldown, "15001 web search quota")
				if single || h.cfg.Pool.SingleAccountEnabled() {
					h.singleRetryAfter(w, req.Realm, "")
					writeJSON(w, http.StatusTooManyRequests, map[string]any{"error": "web search quota exhausted", "code": 15001})
					return
				}
				log.Printf("INFO: [server] search quota exhausted acct=%s, rotating", logfmt.Label(acct.UID, acct.Nickname))
				continue
			}
			if single || h.cfg.Pool.SingleAccountEnabled() {
				writeJSON(w, http.StatusBadGateway, map[string]any{"error": "web search failed", "code": resp.Code})
				return
			}
			// 其他业务码：原样透传（与 chat 的 error-passthrough 同哲学）。
			writeJSON(w, http.StatusOK, resp)
			return
		}

		// 成功：原样透传上游信封（results/total_results/response_time_ms/provider）。
		h.cfg.Pool.NoteSuccess(acct.UID)
		log.Printf("INFO: [server] search ok acct=%s results=%d ms=%d total=%s",
			logfmt.Label(acct.UID, acct.Nickname), len(resp.Results), resp.ResponseTimeMs,
			time.Since(start).Round(time.Millisecond))
		writeJSON(w, http.StatusOK, resp)
		return
	}

	if guard.denied > 0 && quotaExhausted == 0 && lastStatus == 0 && lastBody == "" {
		reserveUnavailable(w)
		return
	}
	// 轮转结束仍无成功。
	if quotaExhausted > 0 {
		// 全池搜索配额耗尽：429 + 语义化提示（DSH 插件按此提示用户）。
		writeJSON(w, http.StatusTooManyRequests, map[string]any{
			"error":  "web search quota exhausted on all available accounts (upstream code 15001); quota resets daily",
			"code":   "quota_web_search",
			"tried":  quotaExhausted,
			"detail": lastBody,
		})
		return
	}
	h.singleRetryAfter(w, req.Realm, "")
	status := http.StatusServiceUnavailable
	if lastStatus >= 400 {
		status = lastStatus
	}
	writeJSON(w, status, map[string]any{
		"error":  "no account available for web search",
		"detail": lastBody,
	})
}
