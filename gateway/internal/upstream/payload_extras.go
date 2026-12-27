// payload_extras.go 出站 chat body 的客户端形态字段：cache_retention / reasoning_summary / extra_vars。
//
// 三条规则（与客户端逐条对齐，均「缺才补、已有不动」）：
//  1. cache_retention —— 缺省 "long"。
//  2. reasoning_summary —— 启用思考（reasoning_effort / reasoningEffort / reasoning.effort 为串
//     或 thinking.type=enabled）且缺失时补 "auto"。
//  3. extra_vars —— 补 {initiator, interactionType, harnessMetadata(JSON字符串)}，
//     harnessVersion 取本网关出站 CLI 版本，contextWindowId 按会话键派生稳定 UUIDv7。
package upstream

import (
	"crypto/sha256"
	"encoding/json"
	"fmt"
	"strings"
	"time"
)

const defaultCacheRetention = "long"

var procStartMs = time.Now().UnixMilli()

type harnessMetadata struct {
	SchemaVersion   int                 `json:"schemaVersion"`
	HarnessVersion  string              `json:"harnessVersion"`
	StepIndex       int                 `json:"stepIndex"`
	ContextWindowID string              `json:"contextWindowId"`
	Agent           harnessMetadataAgnt `json:"agent"`
}

type harnessMetadataAgnt struct {
	Depth int `json:"depth"`
}

// InjectClientExtras 在出站 chat body JSON 上补齐客户端形态字段（缺才补、已有不动）。
func InjectClientExtras(src []byte, cliVersion, convKey, convReqID string) []byte {
	if len(src) == 0 {
		return src
	}
	var obj map[string]any
	if err := json.Unmarshal(src, &obj); err != nil {
		return src
	}
	injectClientExtras(obj, cliVersion, convKey, convReqID)
	out, err := json.Marshal(obj)
	if err != nil {
		return src
	}
	return out
}

func injectClientExtras(obj map[string]any, cliVersion, convKey, convReqID string) {
	if obj == nil {
		return
	}
	if _, has := obj["cache_retention"]; !has {
		obj["cache_retention"] = defaultCacheRetention
	}
	if _, has := obj["reasoning_summary"]; !has && reasoningRequested(obj) {
		obj["reasoning_summary"] = "auto"
	}
	if _, has := obj["extra_vars"]; !has {
		if ev := buildClientExtraVars(obj, cliVersion, convKey, convReqID); ev != nil {
			obj["extra_vars"] = ev
		}
	}
}

func reasoningRequested(obj map[string]any) bool {
	for _, k := range []string{"reasoning_effort", "reasoningEffort"} {
		if _, ok := obj[k].(string); ok {
			return true
		}
	}
	if r, ok := obj["reasoning"].(map[string]any); ok {
		if _, ok := r["effort"].(string); ok {
			return true
		}
	}
	if th, ok := obj["thinking"].(map[string]any); ok {
		if typ, _ := th["type"].(string); strings.EqualFold(strings.TrimSpace(typ), "enabled") {
			return true
		}
	}
	return false
}

func buildClientExtraVars(obj map[string]any, cliVersion, convKey, convReqID string) map[string]any {
	if cliVersion == "" {
		cliVersion = defaultCliVersion
	}
	raw, err := json.Marshal(harnessMetadata{
		SchemaVersion:   1,
		HarnessVersion:  cliVersion,
		StepIndex:       0,
		ContextWindowID: contextWindowIDFor(convKey, convReqID),
		Agent:           harnessMetadataAgnt{Depth: 0},
	})
	if err != nil {
		return nil
	}
	return map[string]any{
		"harnessMetadata": string(raw),
		"initiator":       trailingInitiator(obj),
		"interactionType": "prompt",
	}
}

func trailingInitiator(obj map[string]any) string {
	msgs, ok := obj["messages"].([]any)
	if !ok || len(msgs) == 0 {
		return "user"
	}
	last, ok := msgs[len(msgs)-1].(map[string]any)
	if !ok {
		return "user"
	}
	if role, _ := last["role"].(string); strings.EqualFold(strings.TrimSpace(role), "user") {
		return "user"
	}
	return "agent"
}

func contextWindowIDFor(convKey, convReqID string) string {
	seed := convKey
	if seed == "" {
		seed = convReqID
	}
	if seed == "" {
		seed = "\x00no-conversation"
	}
	sum := sha256.Sum256([]byte("wb2a:ctxwin:" + seed))
	var b [16]byte
	ms := uint64(procStartMs)
	b[0] = byte(ms >> 40)
	b[1] = byte(ms >> 32)
	b[2] = byte(ms >> 24)
	b[3] = byte(ms >> 16)
	b[4] = byte(ms >> 8)
	b[5] = byte(ms)
	copy(b[6:], sum[:10])
	b[6] = (b[6] & 0x0f) | 0x70 // version 7
	b[8] = (b[8] & 0x3f) | 0x80 // RFC 4122 variant
	return fmt.Sprintf("%x-%x-%x-%x-%x", b[0:4], b[4:6], b[6:8], b[8:10], b[10:16])
}
