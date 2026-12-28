package upstream

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"io"
	"math"
	"net/http"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"

	"workbuddy2api/internal/auth"
)

const (
	reserveEnterprisePath = "/v2/billing/meter/get-enterprise-user-usage"
	reserveScale          = 1_000_000
	reserveMaxBody        = 1 << 20
)

var (
	errReserveUnknown = errors.New("credit reserve could not be verified")
	zeroMultiplier    = regexp.MustCompile(`^x0(?:\.0+)?$`)
)

// CheckCreditReserve 只读的请求前准入。floor 是整数积分；空 chatModel 表示
// 搜索、媒体等不能按聊天目录判价的请求。余额未知时连免费例外也不放行。
// 这是一次实时快照，不预计本次消费，也不修改选号权重、冷却或缓存。
func (c *Client) CheckCreditReserve(ctx context.Context, a *auth.Auth, floor int64, chatModel string) (ok bool, err error) {
	if floor <= 0 {
		return true, nil
	}
	if err := ctx.Err(); err != nil {
		return false, err
	}
	if c == nil || a == nil {
		return false, errReserveUnknown
	}
	ctx, cancel := context.WithTimeout(ctx, 5*time.Second)
	defer cancel()

	token, domain, realm := a.AccessTokenValue(), a.DomainValue(), a.Realm()
	enterprise := a.EnterpriseID != ""
	// 保底只信任当前账号的官方域。global 对话声明 X-No-Enterprise-Id，
	// 企业账单无法证明它实际使用的额度；也不能把 global 凭证送到 CN。
	billing, chat := defaultBillingBaseCN, defaultChatBaseCN
	if realm == "global" {
		if enterprise {
			return false, errReserveUnknown
		}
		billing, chat = defaultGlobalBase, defaultGlobalBase
	}
	if strings.TrimSpace(token) == "" || strings.TrimSpace(a.EnterpriseID) != a.EnterpriseID ||
		(strings.Contains(domain, "://") && strings.TrimRight(domain, "/") != chat) ||
		realm != auth.ResolveRealm(a.RealmStored(), domain) || c.billingBase(a) != billing || c.chatBase(a) != chat {
		return false, errReserveUnknown
	}
	// 保活可能在两个请求之间刷新 token / domain。决策不得跨凭据或跨域。
	current := func() bool {
		return a.AccessTokenValue() == token && a.DomainValue() == domain && a.Realm() == realm
	}
	defer func() {
		if ctx.Err() != nil {
			ok, err = false, ctx.Err()
		} else if !current() {
			ok, err = false, errReserveUnknown
		}
	}()

	base, err := c.clientFor(a, false)
	if err != nil {
		return false, errReserveUnknown
	}
	client := &http.Client{
		Transport: base.Transport, Timeout: base.Timeout,
		CheckRedirect: func(*http.Request, []*http.Request) error { return http.ErrUseLastResponse },
	}
	paths, payload := c.billingMeterPaths(a), userResourceRequestBody()
	if enterprise {
		paths, payload = []string{reserveEnterprisePath}, map[string]any{}
	}
	body, err := json.Marshal(payload)
	if err != nil {
		return false, errReserveUnknown
	}
	var data json.RawMessage
	for i, path := range paths {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost, billing+path, bytes.NewReader(body))
		if err != nil {
			return false, errReserveUnknown
		}
		c.BillingHeaders(req, a)
		if !current() || req.Header.Get("Authorization") != "Bearer "+token {
			return false, errReserveUnknown
		}
		var status int
		data, status, err = readReserveData(client, req)
		if status == http.StatusNotFound && i+1 < len(paths) {
			continue
		}
		if err != nil {
			return false, err
		}
		break
	}
	remain, err := reserveBalance(data, enterprise)
	if err != nil {
		return false, err
	}
	if floor <= math.MaxInt64/reserveScale && remain > floor*reserveScale {
		return true, nil
	}
	if chatModel == "" || strings.TrimSpace(chatModel) != chatModel {
		return false, nil
	}

	// 只认本次 /v3/config 的唯一精确 ID。副目录可能同 ID 不同价格；
	// FetchModels 还会回退、合并、写缓存，不能用于这个判定。
	req, err := c.newV3Request(ctx, a)
	if err != nil || req.URL.String() != chat+v3ConfigPath || !current() ||
		req.Header.Get("Authorization") != "Bearer "+token {
		return false, errReserveUnknown
	}
	if enterprise {
		req.Header.Set("X-Enterprise-Id", a.EnterpriseID)
		req.Header.Set("X-Tenant-Id", a.EnterpriseID)
	}
	data, _, err = readReserveData(client, req)
	if err != nil {
		return false, err
	}
	return reserveFreeChat(data, chatModel)
}

func reserveFreeChat(data json.RawMessage, chatModel string) (bool, error) {
	var catalog struct{ Models []dynModelEntry }
	if json.Unmarshal(data, &catalog) != nil || len(catalog.Models) == 0 {
		return false, errReserveUnknown
	}
	found := false
	for _, m := range catalog.Models {
		if m.ID != chatModel {
			continue
		}
		if found || m.Disabled || m.MaxOutputTokens < 0 || nonChatModel(m.ID, m.MaxOutputTokens, m.Tags) ||
			!zeroMultiplier.MatchString(m.Credits) {
			return false, nil
		}
		found = true
	}
	return found, nil
}

// 不能复用 doJSON 的宽松默认 code=0 或含响应片段的错误。总超时覆盖
// 404 重试与后续目录查询；对解压后的正文额外读 1 字节，拒绝截断。
func readReserveData(client *http.Client, req *http.Request) (json.RawMessage, int, error) {
	if req.Context().Err() != nil {
		return nil, 0, req.Context().Err()
	}
	req.Header.Set("Cache-Control", "no-cache, no-store")
	resp, err := client.Do(req)
	if err != nil {
		return nil, 0, errReserveUnknown
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, errReserveUnknown
	}
	if age := resp.Header.Get("Age"); age != "" && age != "0" {
		return nil, 0, errReserveUnknown
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, reserveMaxBody+1))
	var envelope struct {
		Code *int
		Data json.RawMessage
	}
	if err != nil || len(raw) > reserveMaxBody || req.Context().Err() != nil ||
		json.Unmarshal(raw, &envelope) != nil || envelope.Code == nil || *envelope.Code != 0 ||
		len(envelope.Data) == 0 || !utf8.Valid(raw) || !reserveValidFields(req.Context(), raw) {
		return nil, 0, errReserveUnknown
	}
	return envelope.Data, resp.StatusCode, nil
}

// encoding/json 会合并重复键，可能把付费条目覆盖为免费，或混合两份账单。
// null 对字符串、bool 等字段也会静默保留零值。按结构逐层检查，显式限制深度。
func reserveValidFields(ctx context.Context, raw []byte) bool {
	dec := json.NewDecoder(bytes.NewReader(raw))
	dec.UseNumber()
	var visit func(int, string) bool
	visit = func(depth int, field string) bool {
		if depth > 48 || ctx.Err() != nil {
			return false
		}
		t, err := dec.Token()
		if err != nil {
			return false
		}
		if t == nil {
			switch field {
			case "CAPACITYUNIT", "ORIGINUNIT", "CYCLEENDTIME", "TOTALCOUNT", "DISABLED", "TAGS", "MAXOUTPUTTOKENS":
				return false
			}
		}
		if t != json.Delim('{') && t != json.Delim('[') {
			return true
		}
		keys := make(map[string]bool)
		for dec.More() {
			var key string
			if t == json.Delim('{') {
				k, err := dec.Token()
				name, ok := k.(string)
				if err != nil || !ok {
					return false
				}
				key = strings.ToUpper(name)
				if keys[key] {
					return false
				}
				keys[key] = true
			}
			if !visit(depth+1, key) {
				return false
			}
		}
		_, err = dec.Token()
		return err == nil
	}
	return visit(0, "")
}

// 整数保底与小数账单用相同的百万分之一积分比较。区别缺省、null、
// 明确 0；不接收字符串、负值、指数、超出精度或溢出的数字。
type reserveAmount struct {
	units int64
	set   bool
}

func (v *reserveAmount) UnmarshalJSON(raw []byte) error {
	if len(raw) == 0 || len(raw) > 32 || raw[0] < '0' || raw[0] > '9' {
		return errReserveUnknown
	}
	whole, fraction, _ := strings.Cut(string(raw), ".")
	fraction = strings.TrimRight(fraction, "0")
	if len(fraction) > 6 {
		return errReserveUnknown
	}
	units, err := strconv.ParseInt(whole+fraction+"000000"[len(fraction):], 10, 64)
	if err != nil {
		return errReserveUnknown
	}
	v.units, v.set = units, true
	return nil
}

func reserveBalance(data json.RawMessage, enterprise bool) (int64, error) {
	now := time.Now()
	active := func(end string) bool {
		if end == "" {
			return true
		}
		at, err := time.ParseInLocation(packageEndLayout, strings.Replace(end, "T", " ", 1), softRateResetLoc)
		return err == nil && at.After(now)
	}
	if enterprise {
		// 企业专用接口的 credit 是本周期已用，limitNum 是分配额度。
		// 不限量(-1)与未知的响应均不构成可核验的数值余额。
		var e struct {
			LimitNum, Credit reserveAmount
			CycleEndTime     string
		}
		if json.Unmarshal(data, &e) != nil || !e.LimitNum.set || !e.Credit.set ||
			e.Credit.units > e.LimitNum.units || !active(e.CycleEndTime) {
			return 0, errReserveUnknown
		}
		return e.LimitNum.units - e.Credit.units, nil
	}
	var resource struct {
		Response struct {
			Error json.RawMessage
			Data  struct {
				TotalCount *int
				Accounts   []struct {
					CapacityUnit, OriginUnit, CycleEndTime                    string
					CapacitySize, CapacityUsed, CapacityRemain                reserveAmount
					CycleCapacitySize, CycleCapacityUsed, CycleCapacityRemain reserveAmount
				}
			}
		}
	}
	if json.Unmarshal(data, &resource) != nil || resource.Response.Error != nil {
		return 0, errReserveUnknown
	}
	page := resource.Response.Data
	if len(page.Accounts) > 100 || (page.TotalCount != nil && *page.TotalCount != len(page.Accounts)) {
		return 0, errReserveUnknown
	}
	var total int64
	found := false
	for _, item := range page.Accounts {
		if !isCreditPackage(item.CapacityUnit, item.OriginUnit) {
			continue
		}
		if !isCreditPackage("", item.OriginUnit) {
			return 0, errReserveUnknown
		}
		size, used, remain := item.CapacitySize.units, item.CapacityUsed.units, item.CapacityRemain
		if item.CycleCapacitySize.units > 0 {
			size, used, remain = item.CycleCapacitySize.units, item.CycleCapacityUsed.units, item.CycleCapacityRemain
		} else if item.CycleCapacityRemain.units > 0 || item.CycleCapacityUsed.units > 0 {
			return 0, errReserveUnknown
		}
		if !remain.set || (size > 0 && (used > size || remain.units > size)) || !active(item.CycleEndTime) {
			return 0, errReserveUnknown
		}
		// 周期包与普通包都取保守值 min(remain, size-used)，复用既有口径。
		r, _, _ := packageRemainUsed(respAccount{
			CycleCapacitySize: size, CycleCapacityUsed: used, CycleCapacityRemain: remain.units,
			CapacityRemain: remain.units,
		})
		if r > math.MaxInt64-total {
			return 0, errReserveUnknown
		}
		total += r
		found = true
	}
	if !found {
		return 0, errReserveUnknown
	}
	return total, nil
}
