// headcase.go 出站请求头大小写拼写映射表。
// 由 headOrderConn 在写出 wire 字节时按本表替换 header key（见 headorder.go）。
package upstream

// officialHeaderSpelling key 为小写，value 为线上真实拼写。
var officialHeaderSpelling = map[string]string{
	"accept": "Accept", "accept-encoding": "Accept-Encoding", "accept-language": "Accept-Language",
	"authorization": "Authorization", "content-encoding": "Content-Encoding", "content-length": "Content-Length",
	"content-type": "Content-Type", "cookie": "Cookie", "origin": "Origin", "referer": "Referer",
	"user-agent": "User-Agent", "x-agent-intent": "X-Agent-Intent", "x-agent-purpose": "X-Agent-Purpose",
	"x-agent-runtime": "X-Agent-Runtime", "x-agent-type": "X-Agent-Type",
	"x-agent-core": "X-Agent-Core", "x-feature-module": "X-Feature-Module", "x-b3-sampled": "X-B3-Sampled",
	"x-domain": "X-Domain", "x-private-data": "X-Private-Data", "x-product": "X-Product",
	"x-requested-with": "X-Requested-With", "x-user-id": "X-User-Id", "x-client-platform": "X-Client-Platform",
	"x-client-version": "X-Client-Version", "x-client-product": "X-Client-Product",
	"x-no-enterprise-id": "X-No-Enterprise-Id", "x-auth-method": "X-Auth-Method", "x-userinfo": "X-Userinfo",
	"x-device-token": "X-Device-Token",
	"x-stainless-arch": "x-stainless-arch", "x-stainless-lang": "x-stainless-lang",
	"x-stainless-os": "x-stainless-os", "x-stainless-package-version": "x-stainless-package-version",
	"x-stainless-retry-count": "x-stainless-retry-count", "x-stainless-runtime": "x-stainless-runtime",
	"x-stainless-runtime-version": "x-stainless-runtime-version", "acp-connection-id": "acp-connection-id",
	"x-codebuddy-request": "x-codebuddy-request", "baggage": "baggage", "traceparent": "traceparent", "b3": "b3",
	"x-conversation-id": "X-Conversation-ID", "x-conversation-message-id": "X-Conversation-Message-ID",
	"x-conversation-request-id": "X-Conversation-Request-ID", "x-request-id": "X-Request-ID",
	"x-root-request-id": "X-Root-Request-ID", "x-trace-id": "X-Trace-ID", "x-ide-type": "X-IDE-Type",
	"x-ide-name": "X-IDE-Name", "x-ide-version": "X-IDE-Version", "x-b3-traceid": "X-B3-TraceId",
	"x-b3-parentspanid": "X-B3-ParentSpanId", "x-b3-spanid": "X-B3-SpanId",
}
