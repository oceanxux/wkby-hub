package upstream

import (
	"errors"
	"io"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// delayedReader 第一次 Read 前先睡 delay（上游 200 已回、首帧迟到）。
type delayedReader struct {
	r     io.Reader
	delay time.Duration
	slept bool
}

func (d *delayedReader) Read(p []byte) (int, error) {
	if !d.slept {
		d.slept = true
		time.Sleep(d.delay)
	}
	return d.r.Read(p)
}

const hbStream = `data: {"id":"c","choices":[{"index":0,"delta":{"content":"hi"}}]}` + "\n\n" +
	`data: {"id":"c","choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}` + "\n\n" +
	"data: [DONE]\n\n"

// TestHeadKeepaliveTicksUntilFirstFrame 首帧迟到：等待期间按间隔补注释帧，首帧之后一条都不再补。
func TestHeadKeepaliveTicksUntilFirstFrame(t *testing.T) {
	rec := httptest.NewRecorder()
	r := &delayedReader{r: strings.NewReader(hbStream), delay: 60 * time.Millisecond}
	if err := StreamHint(rec, r, nil, WithHeadKeepalive(10*time.Millisecond)); err != nil {
		t.Fatalf("StreamHint: %v", err)
	}
	body := rec.Body.String()
	first := strings.Index(body, "data: ")
	if first < 0 || strings.Count(body[:first], ": keepalive\n\n") < 2 {
		t.Fatalf("首帧迟到期间心跳不足:\n%s", body)
	}
	if strings.Contains(body[first:], ": keepalive") {
		t.Fatalf("首帧之后还在心跳:\n%s", body)
	}
	if ct := rec.Result().Header.Get("Content-Type"); ct != "text/event-stream" {
		t.Fatalf("心跳提交的 Content-Type=%q", ct)
	}
}

// TestHeadKeepaliveQuietWhenFast 首帧及时到达：一条注释都不写（正常流零改动）。
func TestHeadKeepaliveQuietWhenFast(t *testing.T) {
	rec := httptest.NewRecorder()
	if err := StreamHint(rec, strings.NewReader(hbStream), nil, WithHeadKeepalive(time.Second)); err != nil {
		t.Fatalf("StreamHint: %v", err)
	}
	if strings.Contains(rec.Body.String(), ": keepalive") {
		t.Fatalf("首帧及时到达却写了心跳:\n%s", rec.Body)
	}
}

// TestHeadKeepaliveStopsAtFirstErrorFrame 首帧到达即停心跳：首帧是上游 error 帧时照常透传 error 帧，且不再写心跳。
func TestHeadKeepaliveStopsAtFirstErrorFrame(t *testing.T) {
	rec := httptest.NewRecorder()
	r := &delayedReader{r: strings.NewReader(`data: {"error":{"message":"busy","code":"x"}}` + "\n\ndata: [DONE]\n\n"), delay: 40 * time.Millisecond}
	err := StreamHint(rec, r, nil, WithHeadKeepalive(10*time.Millisecond))
	var ue *Error
	if !errors.As(err, &ue) {
		t.Fatalf("StreamHint err = %v, want *Error", err)
	}
	body := rec.Body.String()
	if strings.Count(body[:strings.Index(body, "data: ")], ": keepalive\n\n") < 1 {
		t.Fatalf("首帧迟到期间应有心跳:\n%s", body)
	}
	if strings.Contains(body[strings.Index(body, "data: "):], ": keepalive") || !strings.Contains(body, `"error"`) {
		t.Fatalf("首帧后仍有心跳或 error 帧丢失:\n%s", body)
	}
}

type failWriter struct{ n int }

func (f *failWriter) Header() http.Header        { return http.Header{} }
func (f *failWriter) WriteHeader(statusCode int) {}
func (f *failWriter) Write(p []byte) (int, error) {
	f.n++
	return 0, errors.New("client disconnected")
}

func TestHeadKeepaliveStopsOnWriteError(t *testing.T) {
	// 上游永远阻塞不返回第一行，模拟首帧迟迟不来
	pr, _ := io.Pipe()
	fw := &failWriter{}
	done := make(chan error, 1)
	go func() {
		done <- StreamHint(fw, pr, nil, WithHeadKeepalive(10*time.Millisecond))
	}()
	select {
	case err := <-done:
		if err == nil || !strings.Contains(err.Error(), "client disconnected") {
			t.Fatalf("应返回心跳写错误，实际 err=%v", err)
		}
	case <-time.After(1 * time.Second):
		t.Fatal("心跳写失败后未及时退出 StreamHint（仍在死等上游首帧）")
	}
}
