package auth

import (
	"bytes"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"io"
	"os"
	"path/filepath"
	"strings"
	"sync"
)

// 热加载前后的 *Auth 各有自己的 mu，可能同时回写同一个文件。
var saveMu sync.Mutex

var errStorageChanged = errors.New("auth file changed, reload before saving")

// MaxAuthFileBytes 为面板的 2 MiB 导入上限留出格式化空间。
const MaxAuthFileBytes = 4 << 20

// ErrUnsafeAuthFile 表示应跳过的非普通文件或超大文件。
var ErrUnsafeAuthFile = errors.New("auth file is not regular or exceeds 4 MiB")

// ReadAuthFile 拒绝符号链接，核对实际打开的文件，并限制读取期间增长的文件。
func ReadAuthFile(path string) ([]byte, error) {
	fi, err := os.Lstat(path)
	if err != nil {
		return nil, err
	}
	if !fi.Mode().IsRegular() || fi.Size() > MaxAuthFileBytes {
		return nil, ErrUnsafeAuthFile
	}
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	actual, err := f.Stat()
	if err != nil {
		return nil, err
	}
	if !os.SameFile(fi, actual) {
		return nil, errStorageChanged
	}
	raw, err := io.ReadAll(io.LimitReader(f, MaxAuthFileBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > MaxAuthFileBytes {
		return nil, ErrUnsafeAuthFile
	}
	return raw, nil
}

// 只保留上次读写时的凭证指纹，避免长期持有轮换前的明文。
func (a *Auth) tokenVersion() [32]byte {
	raw, _ := json.Marshal([2]string{a.AccessToken, a.RefreshToken})
	return sha256.Sum256(raw)
}

// AdoptNewerTokens 在跨进程刷新重试前采纳刚从磁盘解析出的凭证。
// 同时记录写回基线。面板设置仍由热加载整体替换，不原地修改。
func (a *Auth) AdoptNewerTokens(disk *Auth) bool {
	if disk == nil || disk == a || disk.UID != a.UID {
		return false
	}
	a.mu.Lock()
	defer a.mu.Unlock()
	if disk.RefreshToken == "" || disk.RefreshToken == a.RefreshToken {
		return false
	}
	a.AccessToken, a.RefreshToken, a.ExpiresAt = disk.AccessToken, disk.RefreshToken, disk.ExpiresAt
	if disk.Domain != "" {
		a.Domain = disk.Domain
	}
	a.storedTokens, a.onDisk = disk.tokenVersion(), true
	return true
}

// 手工停用会把 .json 改名成 .json.disabled。旧刷新任务不能复活它。
func (a *Auth) readForSave() ([]byte, error) {
	raw, err := ReadAuthFile(a.FilePath)
	if os.IsNotExist(err) && !a.onDisk {
		if _, disabledErr := os.Lstat(a.FilePath + ".disabled"); os.IsNotExist(disabledErr) {
			return nil, nil // 全新文件
		}
		return nil, errStorageChanged
	}
	return raw, err
}

// 刷新只拥有凭证字段。磁盘中的策略（含新值、显式 0 及删除键）、账号信息、
// 插件扩展字段均优先，避免旧内存把新设置重置。UseNumber 避免大整数失真。
func (a *Auth) mergeStored(before []byte, fresh map[string]any) (map[string]any, error) {
	if before == nil {
		return fresh, nil
	}
	disk, err := Parse(before)
	if err != nil {
		return nil, err
	}
	if disk.UID != a.UID {
		return nil, errStorageChanged
	}
	if a.storedTokens != [32]byte{} && disk.storedTokens != a.storedTokens && disk.storedTokens != a.tokenVersion() {
		return nil, errStorageChanged
	}
	var doc map[string]any
	dec := json.NewDecoder(bytes.NewReader(before))
	dec.UseNumber()
	if err := dec.Decode(&doc); err != nil {
		return nil, err
	}
	credentials, nested := doc["auth"].(map[string]any)
	if !nested {
		// 存量扁平文件沿用 SaveAtomic 的嵌套化迁移，不在顶层留下旧凭证。
		credentials = make(map[string]any)
		doc["auth"] = credentials
		account, _ := doc["account"].(map[string]any)
		if account == nil {
			account = make(map[string]any)
			doc["account"] = account
		}
		account["uid"], account["enterpriseId"], account["nickname"] = disk.UID, disk.EnterpriseID, disk.Nickname
		for k := range doc {
			switch strings.ToLower(k) {
			case "accesstoken", "refreshtoken", "expiresat", "domain", "realm", "uid", "enterpriseid", "nickname":
				delete(doc, k)
			}
		}
	}
	// 结构体解码接受大小写变体；别在新键旁边保留另一份旧 token。
	for k := range credentials {
		switch strings.ToLower(k) {
		case "accesstoken", "refreshtoken", "expiresat", "domain", "realm":
			delete(credentials, k)
		}
	}
	for k, v := range fresh["auth"].(map[string]any) {
		credentials[k] = v
	}
	if disk.realm != "" {
		credentials["realm"] = disk.realm
	}
	return doc, nil
}

// 调用方持 a.mu。临时文件不匹配账号 glob，替换前再次核对磁盘内容。
func (a *Auth) saveMerged(fresh map[string]any) error {
	saveMu.Lock()
	defer saveMu.Unlock()
	// 临时文件写入期间若面板刚好改了策略，重新读取并合并一次。
	// 若实际改动的是凭证或 UID，重试仍会被 mergeStored 拒绝。
	err := a.saveLatest(fresh)
	if errors.Is(err, errStorageChanged) {
		err = a.saveLatest(fresh)
	}
	return err
}

func (a *Auth) saveLatest(fresh map[string]any) error {
	before, err := a.readForSave()
	if err != nil {
		return err
	}
	if before != nil {
		a.onDisk = true
	}
	doc, err := a.mergeStored(before, fresh)
	if err != nil {
		return err
	}
	raw, err := json.MarshalIndent(doc, "", "  ")
	if err != nil {
		return err
	}
	if len(raw) > MaxAuthFileBytes {
		raw, err = json.Marshal(doc)
		if err != nil {
			return err
		}
		if len(raw) > MaxAuthFileBytes {
			return ErrUnsafeAuthFile
		}
	}
	tmp, err := os.CreateTemp(filepath.Dir(a.FilePath), ".auth-*.tmp")
	if err != nil {
		return err
	}
	defer os.Remove(tmp.Name())
	_, writeErr := tmp.Write(raw)
	closeErr := tmp.Close()
	if writeErr != nil || closeErr != nil {
		return errors.Join(writeErr, closeErr)
	}
	current, err := a.readForSave()
	if err != nil {
		return err
	}
	if (before == nil) != (current == nil) || !bytes.Equal(before, current) {
		return errStorageChanged
	}
	if err := os.Rename(tmp.Name(), a.FilePath); err != nil {
		return err
	}
	a.storedTokens, a.onDisk = a.tokenVersion(), true
	return nil
}
