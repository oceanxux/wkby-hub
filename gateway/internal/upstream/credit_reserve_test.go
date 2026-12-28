package upstream

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net/http"
	"strings"
	"sync"
	"testing"
	"time"

	"workbuddy2api/internal/auth"
)

// All checks use an in-memory RoundTripper, including tests for the official
// host allowlist. An accidental redirect or an extra lookup fails the test.
func reserveTestClient(rt rtFunc) *Client {
	c := New()
	c.GlobalEnabled = true
	c.HTTP.Transport = rt
	return c
}

func reservePackages(rows string) string {
	return `{"code":0,"data":{"Response":{"Data":{"Accounts":[` + rows + `]}}}}`
}

func reserveModels(rows string) string {
	return `{"code":0,"data":{"models":[` + rows + `]}}`
}

func TestCreditReserveDisabledAndUntrusted(t *testing.T) {
	ctx, cancel := context.WithCancel(context.Background())
	cancel()
	c := reserveTestClient(func(*http.Request) (*http.Response, error) {
		t.Fatal("disabled, canceled or untrusted check sent a request")
		return nil, nil
	})
	for _, floor := range []int64{0, -1} {
		if ok, err := c.CheckCreditReserve(ctx, nil, floor, ""); !ok || err != nil {
			t.Errorf("floor %d got %t %v", floor, ok, err)
		}
	}
	a := &auth.Auth{AccessToken: "test-token", UID: "test-account"}
	if ok, err := c.CheckCreditReserve(ctx, a, 1, "m"); ok || !errors.Is(err, context.Canceled) {
		t.Fatalf("canceled got %t %v", ok, err)
	}
	for _, account := range []*auth.Auth{
		nil, {}, {AccessToken: " "}, {AccessToken: "test", EnterpriseID: " "},
		{AccessToken: "test", EnterpriseID: "team", Domain: "www.workbuddy.ai"},
		{AccessToken: "test", Domain: "https://elsewhere.invalid"},
		{AccessToken: "test", ProxyName: "missing-proxy-for-reserve-test"},
	} {
		if ok, err := c.CheckCreditReserve(context.Background(), account, 1, "m"); ok || err == nil {
			t.Error("accepted missing credential, mismatched realm or route")
		}
	}
	c.BillingBaseCN = "https://www.codebuddy.cn@elsewhere.invalid"
	if ok, err := c.CheckCreditReserve(context.Background(), a, 1, ""); ok || err == nil {
		t.Error("untrusted billing base accepted")
	}
	a.Domain = "www.workbuddy.ai"
	c.ChatBaseGlobal = "https://www.workbuddy.ai.elsewhere.invalid"
	if ok, err := c.CheckCreditReserve(context.Background(), a, 1, "m"); ok || err == nil {
		t.Error("untrusted catalog base accepted")
	}
}

func TestCreditReservePersonal(t *testing.T) {
	const floor int64 = 50
	for _, tt := range []struct {
		name, rows     string
		allow, unknown bool
	}{
		{"strictly above", `{"CapacityRemain":50.000001}`, true, false},
		{"equal", `{"CapacityRemain":50}`, false, false},
		{"explicit zero", `{"CapacityRemain":0}`, false, false},
		{"sum exactly", `{"CapacityRemain":49.7},{"CapacityRemain":0.1},{"CapacityRemain":0.2}`, false, false},
		{"credits only", `{"CapacityUnit":"point","CapacityRemain":15000},{"OriginUnit":"credit","CapacityRemain":10}`, false, false},
		{"cycle wins", `{"CapacityRemain":2000,"CycleCapacitySize":100,"CycleCapacityRemain":50}`, false, false},
		{"used correction", `{"CycleCapacitySize":100,"CycleCapacityRemain":99,"CycleCapacityUsed":50}`, false, false},
		{"sum", `{"CapacityRemain":45},{"CycleCapacitySize":100,"CycleCapacityRemain":65,"CycleCapacityUsed":94}`, true, false},
		{"empty", "", false, true},
		{"unit conflict", `{"CapacityUnit":"credits","OriginUnit":"point","CapacityRemain":250}`, false, true},
		{"null unit", `{"CapacityUnit":null,"CapacityRemain":500}`, false, true},
		{"point only", `{"CapacityUnit":"point","CapacityRemain":900}`, false, true},
		{"missing one", `{"CapacityRemain":200},{}`, false, true},
		{"missing cycle", `{"CycleCapacitySize":100,"CapacityRemain":100}`, false, true},
		{"negative", `{"CapacityRemain":-10},{"CapacityRemain":200}`, false, true},
		{"null size", `{"CycleCapacitySize":null,"CapacityRemain":200}`, false, true},
		{"exceeds size", `{"CycleCapacitySize":100,"CycleCapacityRemain":200}`, false, true},
		{"string", `{"CapacityRemain":"999"}`, false, true},
		{"exponent", `{"CapacityRemain":1e5}`, false, true},
		{"excess precision", `{"CapacityRemain":50.0000001}`, false, true},
		{"sum overflow", `{"CapacityRemain":9223372036854},{"CapacityRemain":1}`, false, true},
		{"value overflow", `{"CapacityRemain":9223372036854.775808}`, false, true},
		{"duplicate key", `{"CapacityRemain":0,"capacityRemain":500}`, false, true},
		{"expired", `{"CycleEndTime":"2001-01-02 15:04:05","CapacityRemain":100}`, false, true},
		{"invalid expiration", `{"CycleEndTime":"bad","CapacityRemain":100}`, false, true},
	} {
		t.Run(tt.name, func(t *testing.T) {
			calls := 0
			c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
				calls++
				var payload struct {
					PageNumber, PageSize int
					ProductCode          string
				}
				if r.Method != http.MethodPost || r.URL.String() != defaultBillingBaseCN+billingMeterPathV2 ||
					r.Header.Get("Authorization") != "Bearer test-token" || r.Header.Get("X-User-Id") != "uid" ||
					json.NewDecoder(r.Body).Decode(&payload) != nil ||
					payload.PageNumber != 1 || payload.PageSize != 100 || payload.ProductCode != "p_tcaca" {
					t.Fatal("wrong billing identity, path or payload")
				}
				return jsonResp(200, reservePackages(tt.rows)), nil
			})
			model := ""
			if tt.allow || tt.unknown {
				model = "m" // neither a positive balance nor a lookup error may probe a catalog
			}
			ok, err := c.CheckCreditReserve(context.Background(), &auth.Auth{AccessToken: "test-token", UID: "uid"}, floor, model)
			if ok != tt.allow || (err != nil) != tt.unknown || calls != 1 {
				t.Fatalf("got %t %v (%d calls)", ok, err, calls)
			}
		})
	}
}

func TestCreditReserveFreeRequiresFreshExactChatID(t *testing.T) {
	for _, tt := range []struct {
		name, rows string
		allow      bool
	}{
		{"zero", `{"id":"m","credits":"x0"}`, true},
		{"zero decimal", `{"id":"m","credits":"x0.00"}`, true},
		{"paid", `{"id":"m","credits":"x0.0001"}`, false},
		{"tag", `{"id":"m","tags":["badge:限时免费"]}`, false},
		{"bare number", `{"id":"m","credits":0}`, false},
		{"bare string", `{"id":"m","credits":"0"}`, false},
		{"padding", `{"id":"m","credits":"x0 "}`, false},
		{"suffix", `{"id":"m","credits":"x0.00 credits"}`, false},
		{"case", `{"id":"M","credits":"x0"}`, false},
		{"name", `{"name":"m","credits":"x0"}`, false},
		{"missing state", `{"id":"m","credits":"x0","disabled":null}`, false},
		{"disabled", `{"id":"m","credits":"x0","disabled":true}`, false},
		{"media", `{"id":"m","credits":"x0","tags":["text-to-image"]}`, false},
		{"tiny output", `{"id":"m","credits":"x0","maxOutputTokens":128}`, false},
		{"duplicate model", `{"id":"m","credits":"x0"},{"id":"m","credits":"x0"}`, false},
		{"mixed", `{"id":"m","credits":"x0"},{"id":"m","credits":"x5"}`, false},
		{"duplicate price", `{"id":"m","credits":"x3","credits":"x0"}`, false},
	} {
		t.Run(tt.name, func(t *testing.T) {
			calls := 0
			c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
				calls++
				if r.Header.Get("Authorization") != "Bearer test" || r.Header.Get("Cache-Control") == "" {
					t.Fatal("missing identity or freshness requirement")
				}
				switch calls {
				case 1:
					return jsonResp(200, reservePackages(`{"CapacityRemain":0}`)), nil
				case 2:
					if r.Method != http.MethodGet || r.URL.String() != defaultChatBaseCN+v3ConfigPath {
						t.Fatalf("unexpected catalog destination %q", r.URL.Host)
					}
					return jsonResp(200, reserveModels(tt.rows)), nil
				}
				t.Fatal("unexpected extra request")
				return nil, nil
			})
			ok, err := c.CheckCreditReserve(context.Background(), &auth.Auth{AccessToken: "test"}, math.MaxInt64, "m")
			if ok != tt.allow || (ok && err != nil) || calls != 2 {
				t.Fatalf("got %t %v (%d calls)", ok, err, calls)
			}
		})
	}
}

func TestCreditReserveEnterprise(t *testing.T) {
	for _, tt := range []struct {
		fields         string
		allow, unknown bool
	}{
		{`"limitNum":100,"credit":39.999999`, true, false},
		{`"limitNum":100,"credit":40`, false, false},
		{`"limitNum":100,"credit":90`, false, false},
		{`"limitNum":-1,"credit":0`, false, true},
		{`"limitNum":100,"credit":101`, false, true},
		{`"limitNum":100,"credit":null`, false, true},
		{`"limitNum":100`, false, true},
		{`"limitNum":100,"credit":0,"cycleEndTime":"2001-01-02T15:04:05"`, false, true},
	} {
		c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
			b, err := io.ReadAll(r.Body)
			if err != nil || string(b) != "{}" || r.URL.String() != defaultBillingBaseCN+reserveEnterprisePath ||
				r.Header.Get("X-Enterprise-Id") != "team" || r.Header.Get("X-Tenant-Id") != "team" {
				t.Fatal("bad enterprise request")
			}
			return jsonResp(200, `{"code":0,"data":{`+tt.fields+`}}`), nil
		})
		ok, err := c.CheckCreditReserve(context.Background(), &auth.Auth{AccessToken: "test", EnterpriseID: "team"}, 60, "")
		if ok != tt.allow || (err != nil) != tt.unknown {
			t.Errorf("%s got %t %v", tt.fields, ok, err)
		}
	}
}

func TestCreditReserveGlobal404AndFreshPrices(t *testing.T) {
	var calls int
	c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
		want := []string{billingMeterPath, billingMeterPathV2, v3ConfigPath}[calls%3]
		calls++
		if r.URL.String() != defaultGlobalBase+want || r.Header.Get("Authorization") != "Bearer test" {
			t.Fatal("wrong global route or token")
		}
		switch want {
		case billingMeterPath:
			return jsonResp(404, "missing"), nil
		case billingMeterPathV2:
			return jsonResp(200, reservePackages(`{"CapacityRemain":5}`)), nil
		}
		if calls == 3 {
			return jsonResp(200, v3Fixture), nil
		}
		return jsonResp(200, reserveModels(`{"id":"deepseek-v4.1-flash","credits":"x1"}`)), nil
	})
	for _, want := range []bool{true, false} {
		ok, err := c.CheckCreditReserve(context.Background(), &auth.Auth{AccessToken: "test", Domain: "www.workbuddy.ai"}, 5, "deepseek-v4.1-flash")
		if ok != want || err != nil {
			t.Fatalf("want %t got %t %v", want, ok, err)
		}
	}
	if calls != 6 {
		t.Fatalf("calls %d", calls)
	}
}

func TestCreditReserveRejectsUntrustedResponses(t *testing.T) {
	const secret = "private-response"
	valid := reservePackages(`{"CapacityRemain":100}`)
	for _, tt := range []struct {
		status int
		body   string
	}{
		{0, ""},
		{307, valid},
		{429, valid},
		{500, valid},
		{200, `{"code":0,"data":null}`},
		{200, `{"code":7,"msg":"private-response"}`},
		{200, strings.Replace(valid, `"code":0,`, "", 1)},
		{200, strings.Replace(valid, `"code":0`, `"code":7,"code":0`, 1)},
		{200, strings.Replace(valid, `"Accounts":`, `"TotalCount":2,"Accounts":`, 1)},
		{200, valid + strings.Repeat(" ", reserveMaxBody)},
		{200, valid + secret},
	} {
		calls := 0
		c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
			calls++
			if tt.status == 0 {
				return nil, errors.New(secret)
			}
			resp := jsonResp(tt.status, tt.body)
			resp.Header.Set("Location", "https://elsewhere.invalid/"+secret)
			return resp, nil
		})
		ok, err := c.CheckCreditReserve(context.Background(), &auth.Auth{AccessToken: secret, Domain: "workbuddy.ai"}, 50, "m")
		if ok || err == nil || strings.Contains(err.Error(), secret) || calls != 1 {
			t.Fatalf("status %d got %t %v (%d calls)", tt.status, ok, err, calls)
		}
	}
}

func TestCreditReserveCancellationAndTokenChange(t *testing.T) {
	for _, stage := range []string{"billing", "catalog", "changed"} {
		t.Run(stage, func(t *testing.T) {
			a := &auth.Auth{AccessToken: "initial"}
			ctx, cancel := context.WithCancel(context.Background())
			defer cancel()
			calls := 0
			c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
				calls++
				if deadline, ok := r.Context().Deadline(); !ok || time.Until(deadline) > 5*time.Second {
					t.Fatal("missing deadline")
				}
				if stage == "changed" {
					a.Lock()
					a.AccessToken = "different"
					a.Unlock()
				} else if stage == "billing" || r.URL.Path == v3ConfigPath {
					cancel()
					if r.Context().Err() == nil {
						t.Fatal("lost cancellation")
					}
					return nil, r.Context().Err()
				}
				return jsonResp(200, reservePackages(`{"CapacityRemain":0}`)), nil
			})
			ok, err := c.CheckCreditReserve(ctx, a, 1, "m")
			if ok || err == nil || stage != "changed" && !errors.Is(err, context.Canceled) ||
				stage == "catalog" && calls != 2 || stage != "catalog" && calls != 1 {
				t.Fatalf("got %t %v (%d calls)", ok, err, calls)
			}
		})
	}
	ctx, cancel := context.WithTimeout(context.Background(), 25*time.Millisecond)
	defer cancel()
	c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
		<-r.Context().Done()
		return nil, r.Context().Err()
	})
	if ok, err := c.CheckCreditReserve(ctx, &auth.Auth{AccessToken: "test"}, 1, "m"); ok || !errors.Is(err, context.DeadlineExceeded) {
		t.Fatalf("deadline got %t %v", ok, err)
	}
}

func TestCreditReserveConcurrentAccounts(t *testing.T) {
	c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
		if r.URL.Path != v3ConfigPath {
			return jsonResp(200, reservePackages(`{"CapacityRemain":1}`)), nil
		}
		price := "x1"
		if r.Header.Get("Authorization") == "Bearer free" && r.URL.Host == "copilot.tencent.com" {
			price = "x0"
		}
		return jsonResp(200, reserveModels(fmt.Sprintf(`{"id":"m","credits":%q}`, price))), nil
	})
	accounts := []*auth.Auth{{AccessToken: "free"}, {AccessToken: "paid"}, {AccessToken: "free", Domain: "workbuddy.ai"}}
	var wg sync.WaitGroup
	for i := 0; i < 48; i++ {
		wg.Add(1)
		go func(a *auth.Auth) {
			defer wg.Done()
			ok, err := c.CheckCreditReserve(context.Background(), a, 1, "m")
			if ok != (a == accounts[0]) || err != nil {
				t.Errorf("cross-account decision got %t %v", ok, err)
			}
		}(accounts[i%len(accounts)])
	}
	wg.Wait()
}

func TestCreditReserveRejectsStaleAndFailedCatalog(t *testing.T) {
	for _, status := range []int{200, 302, 404, 500} {
		calls := 0
		c := reserveTestClient(func(r *http.Request) (*http.Response, error) {
			calls++
			if calls == 1 {
				return jsonResp(200, `{"code":0,"data":{"limitNum":200,"credit":200}}`), nil
			}
			if r.URL.Path != v3ConfigPath || r.Header.Get("X-Enterprise-Id") != "team" || r.Header.Get("X-Tenant-Id") != "team" {
				t.Fatal("wrong enterprise catalog")
			}
			resp := jsonResp(status, reserveModels(`{"id":"m","credits":"x0"}`))
			resp.Header.Set("Age", "10")
			resp.Header.Set("Location", "https://elsewhere.invalid")
			return resp, nil
		})
		ok, err := c.CheckCreditReserve(context.Background(), &auth.Auth{AccessToken: "test", EnterpriseID: "team"}, 50, "m")
		if ok || err == nil || calls != 2 {
			t.Errorf("catalog status %d got %t %v (%d calls)", status, ok, err, calls)
		}
	}
}
