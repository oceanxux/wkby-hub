# wkby-hub

多架构自托管双服务栈（`gateway` 网关 + `console` 管理面板），原生支持 `linux/amd64` 与 `linux/arm64`，已内置自定义出站协议头对齐，开箱即用。

## 镜像列表（AMD64 & ARM64）

- 网关容器（`wkby-gateway`，监听 `7863`）：`ghcr.io/oceanxux/wkby-hub-gateway:latest`
- 面板容器（`wkby-console`，监听 `6891 -> 7864`）：`ghcr.io/oceanxux/wkby-hub-console:latest`

---

## 一、Docker Compose 快速部署（直接复制使用）

### 1. 创建目录

```bash
mkdir -p /opt/wkby-hub/{auths,data,wb2api-data}
cd /opt/wkby-hub
```

### 2. 复制保存 `docker-compose.yml`

> 需核对两处：
> 1. `WB2API_KEY`：改成你自己的强密钥（与下方 `config.json` 里的 `api_key` 保持一致）；
> 2. `group_add`：执行 `stat -c '%g' /var/run/docker.sock` 查看宿主机 Docker 组 GID，若不是 `997` 请替换为实际值。

```yaml
services:
  gateway:
    image: ghcr.io/oceanxux/wkby-hub-gateway:latest
    container_name: wkby-gateway
    restart: unless-stopped
    environment:
      - TZ=Asia/Shanghai
      - WB2A_UA_STYLE=cli
      - WB2A_DEVICE_HEADERS=off
    ports:
      - "127.0.0.1:7863:7863"
    volumes:
      - ./auths:/app/auths
      - ./wb2api-data:/app/data
      - ./config.json:/app/config.json:ro

  console:
    image: ghcr.io/oceanxux/wkby-hub-console:latest
    container_name: wkby-console
    restart: unless-stopped
    depends_on:
      - gateway
    user: "10001:10001"
    group_add:
      - "997"
    environment:
      - TZ=Asia/Shanghai
      - HOME=/app
      - WB_FIX_OWNERSHIP=0
      - WB2API_BASE=http://gateway:7863
      - WB2API_KEY=CHANGE_ME_STRONG_KEY
      - WB2API_CONTAINER=wkby-gateway
      - WB_SECURE_COOKIE=true
    ports:
      - "127.0.0.1:6891:7864"
    volumes:
      - ./data:/app/data
      - ./auths:/opt/workbuddy2api/auths
      - ./config.json:/opt/workbuddy2api/config.json
      - ./wb2api-data:/opt/workbuddy2api/data
      - /var/run/docker.sock:/var/run/docker.sock
```

### 3. 复制保存 `config.json`

将 `api_key` 替换为与 `docker-compose.yml` 中 `WB2API_KEY` 相同的强密钥：

```json
{
  "listen": ":7863",
  "api_key": "CHANGE_ME_STRONG_KEY",
  "auth_dir": "./auths",
  "state_file": "./data/state.json",
  "admin": {
    "enabled": true
  },
  "global": {
    "enabled": true,
    "chat_base": "",
    "billing_base": ""
  },
  "schedule": {
    "checkin_hours": [9, 21],
    "activity_hours": [10],
    "keepalive_hours": [22],
    "checkin_enabled": true,
    "activity_enabled": true,
    "keepalive_enabled": true,
    "travel_enabled": false,
    "school_enabled": false,
    "cat_enabled": false,
    "random_delay_minutes": 10,
    "account_delay_min_seconds": 120,
    "account_delay_max_seconds": 300
  },
  "upstream": {
    "timeout_seconds": 120,
    "header_timeout_seconds": 120,
    "idle_timeout_seconds": 300,
    "user_agent": "WorkBuddy/5.12.5 WorkBuddy/5.12.5 CLI/2.181.0",
    "client_version": "5.12.5",
    "cli_version": "2.181.0",
    "client_name": "WorkBuddy",
    "gzip_body": true,
    "http2": false,
    "tls_fingerprint": "node",
    "head_keepalive": "1.5s",
    "conn_pool_per_credential": true,
    "ua_style": "cli",
    "device_headers": "off"
  },
  "prompt": {
    "mode": "passthrough",
    "file": ""
  },
  "session_sticky": {
    "enabled": true,
    "ttl": "30m",
    "gc_interval": "5m"
  }
}
```

### 4. 设置权限并启动

```bash
chown -R 10001:10001 auths data wb2api-data config.json
chmod 600 config.json

docker compose pull
docker compose up -d
```

验证启动状态：

```bash
docker compose ps
curl -s http://127.0.0.1:7863/healthz
```

> 默认仅监听 `127.0.0.1:7863`（网关）与 `127.0.0.1:6891`（面板），公网访问请配置 Nginx / Caddy / 1Panel 反向代理并启用 HTTPS。

---

## 二、常用运维命令

```bash
# 查看日志
docker compose logs -f gateway
docker compose logs -f console

# 拉取最新镜像并更新
docker compose pull && docker compose up -d

# 修改 config.json 后重启网关
docker compose restart gateway

# 备份凭证、数据与配置
tar -czf wkby-backup-$(date +%F).tar.gz auths data wb2api-data config.json docker-compose.yml
```

---

## 免责声明

1. 本项目**仅供个人学习使用**，严禁用于任何商业用途、对外提供公开服务或任何违法违规用途。
2. 使用者应自觉遵守所在国家或地区的法律法规以及相关平台的服务条款；因违反相关规定或滥用所导致的一切后果与法律责任，均由使用者自行承担，与本项目作者无关。
3. 本项目按“现状”（AS IS）提供，作者不对代码的稳定性、可用性及安全性作任何形式的担保，亦不对使用过程中可能造成的任何直接或间接损失负责。
4. 请在下载、了解与学习完成后 **24 小时内** 自行删除相关文件；如本项目涉及任何版权或合规问题，请联系作者，将在核实后第一时间下架处理。
