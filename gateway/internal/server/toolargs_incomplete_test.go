package server

import (
	"io"
	"strings"
	"testing"
	"time"
)

func TestChatStatsReaderIncompleteToolCalls(t *testing.T) {
	// 截断的工具调用 JSON
	sseBroken := strings.Join([]string{
		`data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"read_file","arguments":"{\"path\":\"/tmp/a"}}]}}]}`,
		`data: {"usage":{"completion_tokens":10,"prompt_tokens":5}}`,
		`data: [DONE]`,
		``,
	}, "\n")
	sr := newChatStatsReaderSince(strings.NewReader(sseBroken), time.Now())
	if _, err := io.ReadAll(sr); err != nil {
		t.Fatalf("read broken: %v", err)
	}
	inc := sr.IncompleteToolCalls()
	if len(inc) != 1 || inc[0] != "read_file" {
		t.Fatalf("IncompleteToolCalls() = %v, want [read_file]", inc)
	}

	// 完整的工具调用 JSON
	sseOK := strings.Join([]string{
		`data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"call_1","function":{"name":"read_file","arguments":"{\"path\":"}}]}}]}`,
		`data: {"choices":[{"delta":{"tool_calls":[{"index":0,"function":{"arguments":"\"/tmp/a\"}"}}]}}]}`,
		`data: [DONE]`,
		``,
	}, "\n")
	srOK := newChatStatsReaderSince(strings.NewReader(sseOK), time.Now())
	if _, err := io.ReadAll(srOK); err != nil {
		t.Fatalf("read ok: %v", err)
	}
	if incOK := srOK.IncompleteToolCalls(); len(incOK) != 0 {
		t.Fatalf("IncompleteToolCalls() = %v, want empty", incOK)
	}
}
