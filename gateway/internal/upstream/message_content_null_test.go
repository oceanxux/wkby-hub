package upstream

import (
	"encoding/json"
	"testing"
)

func TestNormalizeMessageContentNullMissingEmptyArray(t *testing.T) {
	src := `{
		"model":"deepseek-v4.1-flash",
		"messages":[
			{"role":"system","content":"hi"},
			{"role":"assistant","content":null,"tool_calls":[{"id":"c1","type":"function","function":{"name":"f","arguments":"{}"}}]},
			{"role":"tool","tool_call_id":"c1","content":[]},
			{"role":"user"},
			{"role":"user","content":[{"type":"text","text":"ok"}]}
		]
	}`
	out := PrepareBodyOpt([]byte(src), false)
	var obj struct {
		Messages []map[string]any `json:"messages"`
	}
	if err := json.Unmarshal(out, &obj); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if len(obj.Messages) != 5 {
		t.Fatalf("len(messages) = %d, want 5", len(obj.Messages))
	}
	for _, idx := range []int{1, 2, 3} {
		got, ok := obj.Messages[idx]["content"].(string)
		if !ok || got != "" {
			t.Errorf("messages[%d].content = %#v, want empty string", idx, obj.Messages[idx]["content"])
		}
	}
	if _, ok := obj.Messages[4]["content"].([]any); !ok {
		t.Errorf("messages[4].content should remain array, got %#v", obj.Messages[4]["content"])
	}
}
