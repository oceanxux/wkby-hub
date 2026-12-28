// watch.go 轮询账号目录，适用于原生和容器部署。账号文件由写入方原子替换。
// 同名、等长且保留修改时间的替换也要生效，尤其是账号的余额保护设置。
package pool

import (
	"crypto/sha256"
	"encoding/hex"
	"errors"
	"hash"
	"log"
	"os"
	"path/filepath"
	"sync"
	"time"

	"workbuddy2api/internal/auth"
)

// NewWatched 创建服务端账号池。仅在目录首次完整可读时恢复状态，
// 防止尚未挂载的目录被当成空目录并清除冷却或手动停用记录。
func NewWatched(stateFp, dir string, store StoreSnapshotter) (*Pool, func(), error) {
	return newWatched(stateFp, dir, store, 5*time.Second)
}

func newWatched(stateFp, dir string, store StoreSnapshotter, interval time.Duration) (*Pool, func(), error) {
	if dir != "" {
		if _, err := auth.LoadAuthFilesStrict(dir); err != nil {
			// Windows 对普通文件调用 ReadDir 可能也会报告路径不存在。
			if _, statErr := os.Stat(dir); !os.IsNotExist(err) || !os.IsNotExist(statErr) {
				return nil, nil, err
			}
		}
	}
	p := New("")
	p.stateFp = stateFp
	p.SetStore(store)
	if stateFp != "" {
		p.startFlusher()
	}
	state := authWatch{restore: stateFp != ""}
	return p, state.start(p, dir, interval), nil
}

// StartAuthDirWatch 在接收请求前再同步一次，覆盖首次加载与开始监听之间的写入。
// 目录暂时不可读时保留已有池并重试。停止函数可重复调用，返回后不再更新池。
func (p *Pool) StartAuthDirWatch(dir string) func() {
	return p.startAuthDirWatch(dir, 5*time.Second)
}

func (p *Pool) startAuthDirWatch(dir string, watchInterval time.Duration) func() {
	return (&authWatch{}).start(p, dir, watchInterval)
}

func (state *authWatch) start(p *Pool, dir string, watchInterval time.Duration) func() {
	if dir == "" {
		log.Printf("[watch] auths 目录未配置，跳过热加载监听")
		return func() {}
	}
	state.poll(p, dir)
	log.Printf("[watch] auths 目录监听已启用（每 %s 检查一次）", watchInterval)

	done, stopped := make(chan struct{}), make(chan struct{})
	ticker := time.NewTicker(watchInterval)
	go func() {
		defer close(stopped)
		defer ticker.Stop()
		for {
			select {
			case <-done:
				return
			case <-ticker.C:
				state.poll(p, dir)
			}
		}
	}()
	return sync.OnceFunc(func() {
		close(done)
		<-stopped
	})
}

type authWatch struct {
	last          string
	ready, failed bool
	restore       bool
}

func (s *authWatch) poll(p *Pool, dir string) {
	// 未变化时只计算指纹，不重新解析或替换池里的凭证。
	var fp string
	ok := true
	if s.ready || s.restore {
		fp, ok = dirFingerprint(dir)
	}
	if ok && (!s.ready || s.last != fp) {
		if !s.ready && s.restore {
			fp, ok = p.restoreAuthDir(dir)
		} else {
			fp, ok = p.reloadAuthDir(dir)
		}
	}
	if !ok {
		if !s.failed {
			log.Printf("WARN: [watch] 账号目录暂时无法完整读取，保留当前账号池并自动重试")
		}
		s.failed = true
		return
	}
	if s.failed || (s.ready && fp != s.last) {
		log.Printf("[watch] 已同步账号目录")
	}
	s.last, s.ready, s.failed = fp, true, false
}

// 在独立的临时池中恢复状态，避免把只有 UID 的占位条目交给选号或定时任务。
// 目录重新核对成功才整体移交。读取磁盘和 Redis 时不持有服务池的锁。
func (p *Pool) restoreAuthDir(dir string) (string, bool) {
	p.mu.RLock()
	pending := &Pool{stateFp: p.stateFp, store: p.store, byUID: make(map[string]*entry)}
	p.mu.RUnlock()
	pending.load()
	pending.RestoreFromSnapshot()
	fp, ok := pending.reloadAuthDir(dir)
	if !ok {
		return "", false
	}
	p.mu.Lock()
	p.byUID = pending.byUID
	p.primary = pending.primary
	p.persistFails = pending.persistFails
	if pending.dirty.Load() {
		p.dirty.Store(true)
	}
	p.mu.Unlock()
	return fp, true
}

// reloadAuthDir 只提交完整读取、核对过的快照。读取期间可能发生停用、
// 凭证更新或首次补写 realm。变化时重读一次，持续变化则留待下一轮。
func (p *Pool) reloadAuthDir(dir string) (string, bool) {
	for i := 0; i < 2; i++ {
		var loaded authFingerprint
		accounts, err := auth.LoadDirWithReader(dir, loaded.read)
		if err != nil {
			return "", false
		}
		current, ok := dirFingerprint(dir)
		if !ok {
			return "", false
		}
		if current == loaded.sum() {
			p.SyncToDir(accounts)
			return current, true
		}
	}
	return "", false
}

// authFingerprint 仅保留摘要。文件名按字节排序，NUL 分隔文件名，
// 固定长度摘要区分内容。被拒绝的文件独立标记，避免每轮重复告警。
type authFingerprint struct{ h hash.Hash }

func (fp *authFingerprint) read(path string) ([]byte, error) {
	raw, err := auth.ReadAuthFile(path)
	if err != nil && !errors.Is(err, auth.ErrUnsafeAuthFile) {
		return nil, err
	}
	if fp.h == nil {
		fp.h = sha256.New()
	}
	fp.h.Write([]byte(filepath.Base(path)))
	if err != nil {
		fp.h.Write([]byte{0, 0})
	} else {
		fp.h.Write([]byte{0, 1})
		digest := sha256.Sum256(raw)
		fp.h.Write(digest[:])
	}
	return raw, err
}

func (fp *authFingerprint) sum() string {
	if fp.h == nil {
		return ""
	}
	return hex.EncodeToString(fp.h.Sum(nil))
}

// 空目录是有效快照。目录或文件读取失败时不可把空结果当作全部删除。
func dirFingerprint(dir string) (string, bool) {
	files, err := auth.LoadAuthFilesStrict(dir)
	if err != nil {
		return "", false
	}
	var fp authFingerprint
	for _, f := range files {
		if _, err := fp.read(f); err != nil && !errors.Is(err, auth.ErrUnsafeAuthFile) {
			return "", false
		}
	}
	return fp.sum(), true
}
