// content_guard.go 出站响应正文保护层（P2-7，借鉴 workbuddy2api-panel）：
//   - ThinkTag：剥离 hy4 漏进 content 的 <think:SUF>...</think:SUF> 归位到 reasoning_content；
//   - MarkupRepair：把漏成纯文本的 DSML 原生工具调用还原为标准 delta.tool_calls。
//
// 通过前置流转换器在 StreamHint 原逻辑之前清洗 SSE 帧，原 StreamHint 的统计与收尾零改动。
package upstream

import (
	"bufio"
	"encoding/json"
	"fmt"
	"io"
	"strings"
)

// transformContentStream 在后台 goroutine 读上游 SSE，清洗后写入 pipe 供调用方逐行消费。
// 返回 io.ReadCloser，调用方务必 defer Close() 以防提前退出时写端 goroutine 阻塞泄漏。
func transformContentStream(r io.Reader, tt *ThinkTag, mr *MarkupRepair) io.ReadCloser {
	pr, pw := io.Pipe()
	go func() {
		var closeErr error
		defer func() {
			if closeErr != nil {
				_ = pw.CloseWithError(closeErr)
			} else {
				_ = pw.Close()
			}
		}()
		br := bufio.NewReaderSize(r, 64*1024)
		sawTool := false
		var frameObj map[string]any

		writeObj := func(obj map[string]any) error {
			raw, err := json.Marshal(obj)
			if err != nil {
				return err
			}
			_, err = fmt.Fprintf(pw, "data: %s\n\n", raw)
			return err
		}
		synthFrame := func(delta map[string]any, finish any) map[string]any {
			obj := map[string]any{
				"id":      "chatcmpl-wb2api",
				"object":  "chat.completion.chunk",
				"created": int64(0),
				"choices": []any{map[string]any{"index": float64(0), "delta": delta, "finish_reason": finish}},
			}
			if frameObj != nil {
				for _, k := range []string{"id", "model", "created"} {
					if v, ok := frameObj[k]; ok {
						obj[k] = v
					}
				}
			}
			return obj
		}

		// feedMarkup 仅经过 DSML 修复层（避免 flushRemain 二次喂进 tt.Feed）。
		feedMarkup := func(txt string) error {
			if mr != nil {
				emit, calls := mr.Feed(txt)
				if emit != "" {
					if err := writeObj(synthFrame(map[string]any{"content": emit}, nil)); err != nil {
						return err
					}
				}
				if len(calls) > 0 {
					sawTool = true
					if err := writeObj(synthFrame(map[string]any{"tool_calls": markupToolCalls(calls, 900)}, nil)); err != nil {
						return err
					}
				}
				return nil
			}
			if txt != "" {
				return writeObj(synthFrame(map[string]any{"content": txt}, nil))
			}
			return nil
		}

		// processContent 把一段上游 content 过一遍 tt / mr，产出的正文/思考/工具帧按序写出。
		processContent := func(txt string) error {
			if tt != nil {
				think, body := tt.Feed(txt)
				if think != "" {
					if err := writeObj(synthFrame(map[string]any{"reasoning_content": think}, nil)); err != nil {
						return err
					}
				}
				txt = body
			}
			return feedMarkup(txt)
		}

		flushRemain := func() error {
			if tt != nil {
				think, body := tt.Flush()
				if think != "" {
					if err := writeObj(synthFrame(map[string]any{"reasoning_content": think}, nil)); err != nil {
						return err
					}
				}
				if body != "" {
					if err := feedMarkup(body); err != nil {
						return err
					}
				}
			}
			if mr != nil {
				tail := mr.Flush()
				if tail != "" {
					if err := writeObj(synthFrame(map[string]any{"content": tail}, nil)); err != nil {
						return err
					}
				}
			}
			return nil
		}

		for {
			line, err := br.ReadString('\n')
			trimmed := strings.TrimRight(line, "\r\n")
			if strings.HasPrefix(trimmed, "data: ") {
				payload := strings.TrimPrefix(trimmed, "data: ")
				if payload == "[DONE]" {
					if ferr := flushRemain(); ferr != nil {
						return
					}
					_, _ = io.WriteString(pw, "data: [DONE]\n\n")
					return
				}
				parts := SplitConcatenatedJSON(payload)
				for _, part := range parts {
					frameObj = nil
					if json.Unmarshal([]byte(part), &frameObj) != nil {
						_, _ = fmt.Fprintf(pw, "data: %s\n\n", part)
						continue
					}
					// 若该帧是合成帧模板且无 delta（仅 usage/finish），原样保留透传。
					choices, _ := frameObj["choices"].([]any)
					handled := false
					for _, ci := range choices {
						c, _ := ci.(map[string]any)
						if c == nil {
							continue
						}
						d, _ := c["delta"].(map[string]any)
						if d == nil {
							continue
						}
						if tcs, ok := d["tool_calls"].([]any); ok && len(tcs) > 0 {
							sawTool = true
						}
						txt, _ := d["content"].(string)
						// 纯 role / reasoning_content / tool_calls 帧且不带 content：原样透传
						if txt == "" {
							continue
						}
						// 有 content：先把同帧其余非 content / 非 finish_reason 部分剥掉透传，content 交给状态机展开
						delete(d, "content")
						emptyDelta := len(d) == 0
						fr := c["finish_reason"]
						delete(c, "finish_reason")
						usageVal, hasUsage := frameObj["usage"]
						if hasUsage && fr != nil {
							delete(frameObj, "usage")
						}
						if !emptyDelta || len(choices) > 1 {
							if err := writeObj(frameObj); err != nil {
								return
							}
						}
						if err := processContent(txt); err != nil {
							return
						}
						if fr != nil {
							if err := flushRemain(); err != nil {
								return
							}
							frs, _ := fr.(string)
							if sawTool && frs == "stop" {
								frs = "tool_calls"
							}
							fin := synthFrame(map[string]any{}, frs)
							if hasUsage {
								fin["usage"] = usageVal
							}
							if err := writeObj(fin); err != nil {
								return
							}
						}
						handled = true
						break
					}
					if !handled {
						// 未走 content 展开的帧（纯 finish / usage / reasoning）：若 finish=stop 且此前还原过工具调用则改为 tool_calls
						if sawTool {
							if choices, ok := frameObj["choices"].([]any); ok {
								for _, ci := range choices {
									if c, ok := ci.(map[string]any); ok {
										if c["finish_reason"] == "stop" {
											c["finish_reason"] = "tool_calls"
										}
									}
								}
							}
						}
						_ = writeObj(frameObj)
					}
				}
			} else if trimmed != "" {
				_, _ = io.WriteString(pw, line)
			}
			if err != nil {
				_ = flushRemain()
				if err != io.EOF {
					closeErr = err
				}
				return
			}
		}
	}()
	return pr
}
