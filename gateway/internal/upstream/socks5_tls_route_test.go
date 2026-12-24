package upstream

import (
	"crypto/tls"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/http/httptest"
	"net/url"
	"sync/atomic"
	"testing"
	"time"
)

// TestSocks5RouteHTTPSDoesNotBypassProxy 回归审核 P0-1：绑了 socks5:// 线路后访问 https，
// 必须经 SOCKS5 代理隧道建立连接（且 TLS 由代理后的目标完成），绝不能绕过代理直连。
func TestSocks5RouteHTTPSDoesNotBypassProxy(t *testing.T) {
	var hits atomic.Int32
	target := httptest.NewUnstartedServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		w.WriteHeader(http.StatusOK)
	}))
	target.TLS = &tls.Config{}
	target.StartTLS()
	defer target.Close()

	// 起一个最小 SOCKS5 代理，记录 CONNECT 次数并桥接 TCP。
	ln, err := net.Listen("tcp", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	defer ln.Close()
	var connects atomic.Int32
	stop := make(chan struct{})
	defer close(stop)
	go func() {
		for {
			c, err := ln.Accept()
			if err != nil {
				return
			}
			go func(c net.Conn) {
				defer c.Close()
				hdr := make([]byte, 2)
				if _, err := io.ReadFull(c, hdr); err != nil {
					return
				}
				// auth methods
				ams := make([]byte, int(hdr[1]))
				_, _ = io.ReadFull(c, ams)
				_, _ = c.Write([]byte{5, 0})
				req := make([]byte, 4)
				if _, err := io.ReadFull(c, req); err != nil || req[1] != 1 {
					return
				}
				var host string
				switch req[3] {
				case 1:
					b := make([]byte, 4)
					_, _ = io.ReadFull(c, b)
					host = net.IP(b).String()
				case 3:
					lb := make([]byte, 1)
					_, _ = io.ReadFull(c, lb)
					b := make([]byte, int(lb[0]))
					_, _ = io.ReadFull(c, b)
					host = string(b)
				}
				pb := make([]byte, 2)
				_, _ = io.ReadFull(c, pb)
				port := int(pb[0])<<8 | int(pb[1])
				remote, err := net.DialTimeout("tcp", fmt.Sprintf("%s:%d", host, port), 3*time.Second)
				if err != nil {
					return
				}
				connects.Add(1)
				_, _ = c.Write([]byte{5, 0, 0, 1, 0, 0, 0, 0, 0, 0})
				go io.Copy(remote, c)
				_, _ = io.Copy(c, remote)
				remote.Close()
			}(c)
		}
	}()

	// 临时给线路表注册一条 socks5:// 线路（不走全局缓存污染）
	u, _ := url.Parse("socks5://" + ln.Addr().String())
	ConfigureProxies(map[string]string{"test-s5-regress": u.String()})
	defer ConfigureProxies(nil)

	tr, err := TransportFor("test-s5-regress")
	if err != nil {
		t.Fatal(err)
	}
	if tr.DialTLSContext == nil {
		t.Fatal("默认 node 指纹下 TransportFor 应配置 DialTLSContext")
	}
	// 测试自签证书，临时设置 InsecureSkipVerify 验证我们的闭包会动态读取 TLSClientConfig。
	tr.TLSClientConfig = &tls.Config{InsecureSkipVerify: true}
	client := &http.Client{Transport: tr, Timeout: 5 * time.Second}
	resp, err := client.Get(target.URL)
	if err != nil {
		t.Fatalf("经 socks5 请求 https 失败: %v", err)
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK || hits.Load() != 1 || connects.Load() != 1 {
		t.Fatalf("status=%d targetHits=%d proxyConnects=%d，期望代理被使用", resp.StatusCode, hits.Load(), connects.Load())
	}
}
