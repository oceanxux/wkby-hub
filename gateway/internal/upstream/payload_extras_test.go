package upstream

import (
	"encoding/json"
	"testing"
)

func TestInjectClientExtras(t *testing.T) {
	src := []byte(`{"model":"deepseek-v4.1-flash","reasoning_effort":"high","messages":[{"role":"user","content":"hi"}]}`)
	out := InjectClientExtras(src, "2.181.0", "conv-1", "req-1")

	var obj map[string]any
	if err := json.Unmarshal(out, &obj); err != nil {
		t.Fatalf("unmarshal: %v", err)
	}
	if got := obj["cache_retention"]; got != "long" {
		t.Fatalf("cache_retention = %#v, want long", got)
	}
	if got := obj["reasoning_summary"]; got != "auto" {
		t.Fatalf("reasoning_summary = %#v, want auto", got)
	}
	ev, ok := obj["extra_vars"].(map[string]any)
	if !ok {
		t.Fatalf("extra_vars missing or wrong type: %#v", obj["extra_vars"])
	}
	if ev["initiator"] != "user" || ev["interactionType"] != "prompt" {
		t.Fatalf("extra_vars = %#v", ev)
	}
	hmStr, ok := ev["harnessMetadata"].(string)
	if !ok || hmStr == "" {
		t.Fatalf("harnessMetadata should be JSON string, got %#v", ev["harnessMetadata"])
	}
	var hm harnessMetadata
	if err := json.Unmarshal([]byte(hmStr), &hm); err != nil {
		t.Fatalf("unmarshal harnessMetadata: %v", err)
	}
	if hm.HarnessVersion != "2.181.0" || hm.SchemaVersion != 1 || len(hm.ContextWindowID) != 36 {
		t.Fatalf("unexpected harnessMetadata: %+v", hm)
	}

	// 已有字段不覆盖
	srcCustom := []byte(`{"model":"m","cache_retention":"short","reasoning_summary":"concise","extra_vars":{"custom":1},"messages":[{"role":"tool","content":"ok"}]}`)
	outCustom := InjectClientExtras(srcCustom, "2.181.0", "conv-1", "req-1")
	var objCustom map[string]any
	if err := json.Unmarshal(outCustom, &objCustom); err != nil {
		t.Fatalf("unmarshal custom: %v", err)
	}
	if objCustom["cache_retention"] != "short" || objCustom["reasoning_summary"] != "concise" {
		t.Fatalf("existing fields overwritten: %#v", objCustom)
	}
	if evCustom, _ := objCustom["extra_vars"].(map[string]any); evCustom["custom"] != float64(1) {
		t.Fatalf("existing extra_vars overwritten: %#v", evCustom)
	}
}
