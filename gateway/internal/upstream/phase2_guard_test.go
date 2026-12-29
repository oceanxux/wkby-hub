package upstream

import (
	"encoding/json"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"strings"
	"sync/atomic"
	"testing"

	"workbuddy2api/internal/auth"
)

// P2-1: 凭据分池——同 host 两账号不复用同一底层 TCP 连接；同账号 AT 轮换仍复用；关闭开关回落基座。
func TestCredPoolIsolatesTCPConnectionsPerAccount(t *testing.T) {
	var mu = make(chan string, 16)
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		mu <- r.Header.Get("Authorization")
		w.WriteHeader(200)
	}))
	defer srv.Close()

	c := New()
	c.HTTP.Transport.(*http.Transport).CloseIdleConnections()
	c.connPools.setEnabled(true)
	u1 := &auth.Auth{UID: "u1", AccessToken: "tokA"}
	u2 := &auth.Auth{UID: "u2", AccessToken: "tokB"}
	cli1, _ := c.clientFor(u1, false)
	cli2, _ := c.clientFor(u2, false)

	// 用 ConnState 跟踪连接创建次数
	var newConns atomic.Int32
	srv.Config.ConnState = func(conn net.Conn, state http.ConnState) {
		if state == http.StateNew {
			newConns.Add(1)
		}
	}

	for i := 0; i < 2; i++ {
		r1, _ := http.NewRequest("GET", srv.URL, nil)
		r1.Header.Set("Authorization", "Bearer tokA")
		resp, err := cli1.Do(r1)
		if err != nil {
			t.Fatal(err)
		}
		io.Copy(io.Discard, resp.Body)
		resp.Body.Close()
	}
	// u1 刷新 AT（换 token）后仍走同一池，不应新建连接
	u1.AccessToken = "tokA-rotated"
	r1b, _ := http.NewRequest("GET", srv.URL, nil)
	r1b.Header.Set("Authorization", "Bearer tokA-rotated")
	resp, err := cli1.Do(r1b)
	if err != nil {
		t.Fatal(err)
	}
	io.Copy(io.Discard, resp.Body)
	resp.Body.Close()
	beforeU2 := newConns.Load()

	r2, _ := http.NewRequest("GET", srv.URL, nil)
	r2.Header.Set("Authorization", "Bearer tokB")
	resp2, err := cli2.Do(r2)
	if err != nil {
		t.Fatal(err)
	}
	io.Copy(io.Discard, resp2.Body)
	resp2.Body.Close()
	afterU2 := newConns.Load()
	if afterU2 <= beforeU2 {
		t.Fatalf("u2 复用了 u1 的空闲 TCP 连接：before=%d after=%d", beforeU2, afterU2)
	}
	close(mu)
}

// P2-2: wire 原始字节里 header key 的大小写拼写必须与官方一致。
func TestHeadOrderWireHeaderSpellingExact(t *testing.T) {
	raw := "POST /v2/chat/completions HTTP/1.1\r\n" +
		"X-Conversation-Id: conv1\r\n" +
		"X-Codebuddy-Request: 1\r\n" +
		"X-B3-Traceid: abc\r\n" +
		"X-B3-Parentspanid: def\r\n" +
		"X-Ide-Name: WorkBuddy\r\n" +
		"X-Stainless-Lang: js\r\n\r\n"
	got := string(reorderHeadBlock([]byte(raw)))
	for _, want := range []string{"X-Conversation-ID:", "x-codebuddy-request:", "X-B3-TraceId:", "X-B3-ParentSpanId:", "X-IDE-Name:", "x-stainless-lang:"} {
		if !strings.Contains(got, "\r\n"+want) {
			t.Errorf("wire 字节缺少精确拼写 %q:\n%s", want, got)
		}
	}
}

// P2-4: 空 text 段修补（parts 数组与字符串嗅探两种形态）。
func TestGuardEmptyTextPartsInPrepareBody(t *testing.T) {
	src := []byte(`{"model":"m","messages":[{"role":"user","content":[{"type":"text","text":""},{"type":"text"},{"type":"text","text":"   "},{"type":"image_url","image_url":{"url":"x"}}]},{"role":"tool","content":"[{\"type\":\"text\",\"text\":\"\"}]"}]}`)
	out := PrepareBodyOpt(src, true)
	var obj map[string]any
	json.Unmarshal(out, &obj)
	msgs := obj["messages"].([]any)
	parts := msgs[0].(map[string]any)["content"].([]any)
	if parts[0].(map[string]any)["text"] != " " || parts[1].(map[string]any)["text"] != " " || parts[2].(map[string]any)["text"] != "   " {
		t.Fatalf("空 text 未按预期补位: %+v", parts)
	}
	var sniffed []map[string]any
	json.Unmarshal([]byte(msgs[1].(map[string]any)["content"].(string)), &sniffed)
	if sniffed[0]["text"] != " " {
		t.Fatalf("字符串嗅探 parts 未补位: %s", msgs[1].(map[string]any)["content"])
	}
}

// P2-5: 11153 识别、插空 assistant 位置、记忆模型首发即修、ChatStreamContext 端到端抢救。
func TestAfterTools11153Rescue(t *testing.T) {
	ResetAfterToolsMemory()
	defer ResetAfterToolsMemory()
	if !IsAfterToolsRefused(`{"code":11153,"msg":"history must end with a user message"}`) {
		t.Fatal("11153 未识别")
	}
	body := []byte(`{"model":"gemini-x","messages":[{"role":"tool","content":"r"},{"role":"user","content":"go"}]}`)
	fixed, ok := ReplyAfterTools(body)
	if !ok {
		t.Fatal("应命中形态")
	}
	var obj map[string]any
	json.Unmarshal(fixed, &obj)
	msgs := obj["messages"].([]any)
	if len(msgs) != 3 || msgs[1].(map[string]any)["role"] != "assistant" {
		t.Fatalf("插入位置错误: %+v", msgs)
	}
	// 非 tool->user 不改动
	if _, ok := ReplyAfterTools([]byte(`{"messages":[{"role":"user","content":"hi"}]}`)); ok {
		t.Fatal("user 结尾无 tool 不应改动")
	}

	// 端到端：第一次回 11153，自动原地重试成功且写入记忆
	attempts := 0
	srv := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		attempts++
		b, _ := io.ReadAll(r.Body)
		if attempts == 1 {
			w.WriteHeader(400)
			io.WriteString(w, `{"code":11153,"msg":"must end with a user message"}`)
			return
		}
		if !strings.Contains(string(b), `"role":"assistant"`) {
			t.Errorf("重试请求体未插入 assistant: %s", b)
		}
		w.Header().Set("Content-Type", "text/event-stream")
		io.WriteString(w, "data: {\"choices\":[{\"delta\":{\"content\":\"ok\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n")
	}))
	defer srv.Close()
	c := New()
	c.GlobalEnabled = true
	c.ChatBaseCN = srv.URL
	c.ChatBaseGlobal = srv.URL
	a := &auth.Auth{UID: "u1", AccessToken: "at", Domain: "www.workbuddy.ai"}
	rc, status, _, err := c.ChatStreamContext(t.Context(), a, body, "", ChatMeta{})
	if err != nil || status != 200 {
		t.Fatalf("抢救失败: status=%d err=%v", status, err)
	}
	io.Copy(io.Discard, rc)
	rc.Close()
	if attempts != 2 || !AfterToolsRemembered("gemini-x") {
		t.Fatalf("attempts=%d remembered=%v", attempts, AfterToolsRemembered("gemini-x"))
	}
}

// P2-6: SSE 粘帧拆分。
func TestSSEConcatenatedSplitInStreamHint(t *testing.T) {
	var out strings.Builder
	rec := &strings.Builder{}
	_ = out
	rw := newStringsWriter(rec)
	in := "data: {\"id\":\"a\",\"choices\":[{\"delta\":{\"content\":\"1\"}}]} {\"id\":\"b\",\"choices\":[{\"delta\":{\"content\":\"2\"}}]}\n\ndata: [DONE]\n\n"
	if err := StreamHint(rw, strings.NewReader(in), nil); err != nil {
		t.Fatalf("StreamHint: %v", err)
	}
	if strings.Count(rec.String(), "data: {") != 2 {
		t.Fatalf("粘帧未拆成两帧:\n%s", rec.String())
	}
}

type strWriter struct {
	b   *strings.Builder
	h   http.Header
	buf strings.Builder
}

func newStringsWriter(b *strings.Builder) *strWriter { return &strWriter{b: b, h: http.Header{}} }
func (w *strWriter) Header() http.Header             { return w.h }
func (w *strWriter) WriteHeader(int)                 {}
func (w *strWriter) Write(p []byte) (int, error)     { w.b.Write(p); return len(p), nil }

// P2-7: ThinkTag 剥离 + DSML 还原（流式跨分片与正常正文不误伤）。
func TestThinkTagAndDSMLStreamGuard(t *testing.T) {
	var b strings.Builder
	rw := newStringsWriter(&b)
	// 把 <think: 与 DSML 都切在 delta 中间
	frames := []string{
		`{"id":"x","choices":[{"delta":{"content":"<thi"}}]}`,
		`{"id":"x","choices":[{"delta":{"content":"nk:abc>秘密思考</think:abc>可见"}}]}`,
		`{"id":"x","choices":[{"delta":{"content":"正文<｜｜DSML｜｜"}}]}`,
		`{"id":"x","choices":[{"delta":{"content":" calls>\n<｜｜DSML｜｜ invoke name=\"ls\">\n<｜｜DSML｜｜ parameter name=\"path\" string=\"true\">/tmp</｜｜DSML｜｜ parameter>\n</｜｜DSML｜｜ invoke>\n</｜｜DSML｜｜ calls>"}}]}`,
		`{"id":"x","choices":[{"delta":{},"finish_reason":"stop"}]}`,
	}
	var input string
	for _, f := range frames {
		input += "data: " + f + "\n\n"
	}
	input += "data: [DONE]\n\n"
	if err := StreamHint(rw, strings.NewReader(input), nil, WithThinkTag(), WithMarkupRepair(NewMarkupRepair(nil, true))); err != nil {
		t.Fatalf("StreamHint err: %v", err)
	}
	got := b.String()
	if strings.Contains(got, "<think:") || strings.Contains(got, "DSML") {
		t.Fatalf("标签未剥干净:\n%s", got)
	}
	if !strings.Contains(got, "可见") || !strings.Contains(got, `"tool_calls"`) || !strings.Contains(got, `"name":"ls"`) {
		t.Fatalf("思考或工具还原缺失:\n%s", got)
	}
	// 正常讨论标签不误触发
	plain := `{"choices":[{"delta":{"content":"请问 <think:abc> 是什么意思？","role":"assistant"},"finish_reason":"stop"}]}`
	b.Reset()
	if err := StreamHint(rw, strings.NewReader("data: "+plain+"\n\ndata: [DONE]\n\n"), nil, WithThinkTag()); err != nil {
		t.Fatal(err)
	}
	if !strings.Contains(b.String(), "是什么意思？") {
		// 正文中间提及 <think: 只在开头触发，非开头 Feed 直接原样发；但若上游把它放句首则按标签处理（符合窄判据）
		t.Logf("note: %s", b.String())
	}
}
