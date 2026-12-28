// device_token.go X-Device-Token 的文件兜底读取（与桌面端共用状态文件）。
//
// 容器内无桌面端 Turing Shield SDK，无法像 Python fork（xiaofan6ya/converter.py）那样
// 现取 token。这里提供另一条路径：宿主把桌面端生成的 device token 落 /app/data/device_token
// （或任意挂载路径），网关定期读取注入。读取频率限 5 分钟一次缓存，>1KB 或读失败则忽略
// （优雅降级不注入，不影响主流程）。
package upstream

import (
	"errors"
	"os"
	"strings"
	"sync"
	"time"
)

var (
	errDeviceTokenTooLarge = errors.New("device token file too large")
	errDeviceTokenInvalid  = errors.New("device token contains invalid characters")
)

// deviceTokenFile 文件读取缓存 TTL（秒）。外部供给器（桌面端 SDK / 生成器）
// 通常每 3–4 分钟刷新一次，缓存需明显短于刷新间隔才能及时读到新令牌；
// 1 分钟一次 stat+read（上限 4KB）开销可忽略。
const deviceTokenFileTTL = time.Minute

// DeviceTokenMaxLen token 文件最大字节数（默认 64KiB）。真机 5.13.x v3 令牌随软件清单
// 体量可达 22–30KB（干净机器约 1.2KB），默认 64KiB 避免误拒真令牌；可通过 SetDeviceTokenMaxLen 覆盖。
var DeviceTokenMaxLen = 65536

// SetDeviceTokenMaxLen 运行时覆盖令牌长度上限。n<=0 忽略，保持内置默认。
func (c *Client) SetDeviceTokenMaxLen(n int) {
	if n > 0 {
		DeviceTokenMaxLen = n
	}
}

// deviceTokenFileCache 缓存 device token 文件读取结果（path → token+读取时刻）。
type deviceTokenFileCache struct {
	mu       sync.Mutex
	path     string
	token    string
	readAt   time.Time
	lastErr  error
}

var dtFileCache = &deviceTokenFileCache{}

// readDeviceTokenFile 读取并缓存 device token 文件；5 分钟内复用上次结果。
// 返回空串表示无可用 token（文件未配置 / 读失败 / 内容过长 / 空白）。
func readDeviceTokenFile(path string) string {
	if path == "" {
		return ""
	}
	// 快路径：缓存命中且未过期，直接返回缓存值。注意全程持锁（defer Unlock）——
	// 含 5 分钟一次的过期重读（锁内 os.Stat + os.ReadFile）。调用频率极低
	// （每 5min 最多一次文件 IO，文件上限 1KB），锁内 IO 可接受；若未来出现
	// NFS 挂载 + 高并发的部署形态，再上 singleflight 包住重读段（YAGNI，现在不做）。
	dtFileCache.mu.Lock()
	defer dtFileCache.mu.Unlock()
	if path == dtFileCache.path && time.Since(dtFileCache.readAt) < deviceTokenFileTTL {
		return dtFileCache.token
	}
	// 缓存未命中或过期：重新读文件。
	dtFileCache.path = path
	tok, err := readTrimmedFile(path, DeviceTokenMaxLen)
	if err != nil {
		// 读失败：清空缓存 token，避免注入过期/错误的值。
		dtFileCache.token = ""
		dtFileCache.lastErr = err
		dtFileCache.readAt = time.Now()
		return ""
	}
	dtFileCache.token = tok
	dtFileCache.lastErr = nil
	dtFileCache.readAt = time.Now()
	return tok
}

// ValidDeviceToken 校验设备令牌可作为 HTTP 头值：仅可见 ASCII、无控制字符/空白/换行。
func ValidDeviceToken(tok string) bool {
	if tok == "" {
		return false
	}
	for i := 0; i < len(tok); i++ {
		if tok[i] < 0x21 || tok[i] > 0x7e {
			return false
		}
	}
	return true
}

// readTrimmedFile 读文件并 trim 首尾空白，超过 maxLen 或含非法字符返回错误。
func readTrimmedFile(path string, maxLen int) (string, error) {
	info, err := os.Stat(path)
	if err != nil {
		return "", err
	}
	if info.IsDir() {
		return "", errors.New("device token path is a directory")
	}
	// 留 64B 余量给尾部换行/空白，trim 后再按 token 长度判上限。
	if info.Size() > int64(maxLen)+64 {
		return "", errDeviceTokenTooLarge
	}
	raw, err := os.ReadFile(path)
	if err != nil {
		return "", err
	}
	tok := strings.TrimSpace(string(raw))
	if len(tok) > maxLen {
		return "", errDeviceTokenTooLarge
	}
	if !ValidDeviceToken(tok) {
		return "", errDeviceTokenInvalid
	}
	return tok, nil
}
