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

#### 配置项说明（环境变量 / 权限 / 挂载）

**网关 `gateway` 部分：**

| 配置项 | 作用说明 |
| --- | --- |
| `WB2A_UA_STYLE=cli` | 出站 User-Agent 形态：`cli` 使用官方 CLI 三段式 `WorkBuddy/<ver> ... CLI/<cliVer>`（对应下面 `config.json` 里的 `ua_style`）。 |
| `WB2A_DEVICE_HEADERS=off` | 账号级稳定设备头（`X-Device-Token` 等）开关：`off` 关闭注入（对应 `config.json` 里的 `device_headers`）。 |
| `ports: "127.0.0.1:7863:7863"` | 只绑定到宿主机本地回环，公网无法直接访问网关端口；外部访问走面板或 Nginx/Caddy 反代。 |
| `./auths:/app/auths` | 账号 OAuth 凭证 JSON 存放目录，与面板共享。 |
| `./wb2api-data:/app/data` | 网关运行状态目录（`state.json`、模型目录缓存等），与面板挂载的 `./wb2api-data` 是同一个目录。 |
| `./config.json:/app/config.json:ro` | 网关主配置文件，以**只读**方式挂载进网关容器。 |

**面板 `console` 环境变量：**

| 环境变量 | 取值 / 默认 | 作用说明 |
| --- | --- | --- |
| `TZ=Asia/Shanghai` | 时区 | 面板日志、定时任务时间显示统一用东八区。 |
| `HOME=/app` | 路径 | 指定容器内 HOME 目录，避免非 root 用户运行时找不到家目录。 |
| `WB_FIX_OWNERSHIP=0` | `1`（开）/ `0`（关），默认开 | **启动时自动修正挂载目录属主的开关**。开启时入口脚本会检测挂载目录的 UID/GID（或用 `PUID`/`PGID` 环境变量）自动 `chown` 后降权运行。这里显式设了 `user: "10001:10001"` 让容器直接以 10001 运行，所以设为 `0` 跳过自动 `chown` 逻辑（注意：宿主机 `./data` 等目录必须提前 `chown -R 10001:10001`，否则挂载目录不可写会导致面板启动失败）。 |
| `WB2API_BASE=http://gateway:7863` | 网关地址 | 面板后端调用 Go 网关的地址。Docker Compose 内部通过服务名 `gateway` 解析到网关容器 IP（所以这里是 `http://gateway:7863` 而不是 `127.0.0.1`）。 |
| `WB2API_KEY=CHANGE_ME_STRONG_KEY` | 强随机密钥 | 面板调用网关 `/v1/*` 接口时携带的鉴权 Key。**必须与 `config.json` 里的 `api_key` 完全一致**，否则面板调网关全部 401。若留空，面板会尝试直接读挂载的 `config.json` 里的 `api_key`。 |
| `WB2API_CONTAINER=wkby-gateway` | 容器名（默认 `workbuddy2api`） | **网关容器的名称**，供面板通过 Docker Socket 执行运维操作：修改配置后重启网关（`docker restart wkby-gateway`）、读取网关容器日志、检查镜像版本/在线更新网关等。必须和上面网关服务的 `container_name: wkby-gateway` 一致。 |
| `WB_SECURE_COOKIE=true` | `auto` / `true` / `false`（默认 `auto`） | 面板登录会话 Cookie 是否强制带 `Secure` 标志（强制仅 HTTPS 发送）。设为 `true` 适合已配 HTTPS 反代的场景；如果直接用纯 HTTP（如局域网 `http://192.168.x.x:6891`）登录，浏览器会拒绝带 `Secure` 的 Cookie 导致**登录不上**，此时需改为 `false`。 |

**面板 `console` 权限与卷挂载：**

| 配置项 | 作用说明 |
| --- | --- |
| `user: "10001:10001"` | 业务进程以 UID/GID 10001 运行（非 root，安全收敛）。 |
| `group_add: ["997"]` | 把宿主机的 **Docker 组 GID** 附加进面板容器进程。因为挂载了 `/var/run/docker.sock`（属组通常是宿主机 `docker` 组），不加这个面板无权限访问 Docker Socket，`WB2API_CONTAINER` 相关的重启/更新/读日志功能会报权限拒绝。查看方法：`stat -c '%g' /var/run/docker.sock`（macOS 无 `/var/run/docker.sock` 原生权限问题可忽略；群晖/NAS 常见是 999 或 101，必须按实际改）。 |
| `/var/run/docker.sock` | 挂载 Docker 守护进程套接字，让面板能重启网关容器、执行网关内任务脚本和检查容器状态。**注意这赋予面板较高宿主机权限，因此面板端口默认只监听 `127.0.0.1`。** |
| `./config.json:/opt/workbuddy2api/config.json` | 面板侧读取和修改网关配置文件（在线改签到排程、上游超时等设置时写入此文件）。 |
| `./wb2api-data:/opt/workbuddy2api/data` | 面板与网关共享状态数据目录，使面板能直接读写网关的模型缓存、状态快照等。 |

### 3. 复制保存 `config.json`

将 `api_key` 替换为与 `docker-compose.yml` 中 `WB2API_KEY` 相同的强密钥：

```json
{
  "listen": ":7863",
  "api_key": "CHANGE_ME_STRONG_KEY",
  "auth_dir": "./auths",
  "state_file": "./data/state.json",
  "cooldown": {
    "soft_rate": "600s",
    "soft_rate_max": "2h"
  },
  "schedule": {
    "checkin_hours": [9, 21],
    "travel_hours": [9, 21],
    "activity_hours": [10],
    "keepalive_hours": [22],
    "school_hours": [12],
    "cat_hours": [1],
    "checkin_enabled": true,
    "travel_enabled": false,
    "activity_enabled": true,
    "keepalive_enabled": true,
    "school_enabled": false,
    "cat_enabled": false,
    "random_delay_minutes": 10,
    "account_delay_min_seconds": 120,
    "account_delay_max_seconds": 300
  },
  "admin": {
    "enabled": true
  },
  "global": {
    "enabled": true,
    "chat_base": "",
    "billing_base": ""
  },
  "upstream": {
    "timeout_seconds": 120,
    "header_timeout_seconds": 120,
    "idle_timeout_seconds": 300,
    "user_agent": "WorkBuddy/5.12.5 WorkBuddy/5.12.5 CLI/2.181.0",
    "client_version": "5.12.5",
    "cli_version": "2.181.0",
    "device_token": "",
    "device_token_file": "",
    "client_name": "WorkBuddy",
    "passthrough_ip": false,
    "gzip_body": true,
    "http2": false,
    "tls_fingerprint": "node",
    "head_keepalive": "1.5s",
    "conn_pool_per_credential": true,
    "ua_style": "cli",
    "device_headers": "off"
  },
  "features": {
    "sanitize_blacklist_fingerprints": true,
    "sanitize_extra_features": [],
    "sanitize_extra_rewrites": []
  },
  "prompt": {
    "mode": "passthrough",
    "file": ""
  },
  "upstash": {
    "url": "",
    "token": ""
  },
  "pool": {
    "max_in_flight": 3,
    "max_in_flight_global": 2,
    "breaker_threshold": 3,
    "breaker_cooldown": "30m",
    "breaker_cooldown_max": "6h",
    "degrade_threshold": 5,
    "degrade_cooldown": "10m",
    "degrade_cooldown_max": "2h",
    "idle_weight_per_hour": 0.5,
    "idle_weight_max": 5.0,
    "expiring_soon": "168h",
    "cost_explore_interval": "30m"
  },
  "session_sticky": {
    "enabled": true,
    "ttl": "30m",
    "gc_interval": "5m"
  }
}
```

> **优先级提醒**：Docker Compose 的 `gateway.environment` 里如果设置了同名环境变量（例如 `WB2A_UA_STYLE=cli`、`WB2A_DEVICE_HEADERS=off`），其优先级**高于**这里的 `config.json` 文件。改了 `config.json` 里的 `ua_style` 却不生效时，先检查并删掉 compose 里对应的环境变量行，然后 `docker compose up -d` 重建容器（仅 `docker restart` 不会加载新的 compose 环境变量，重启网关则 `docker compose restart gateway`）。

#### `config.json` 字段说明

**顶层基础配置**

| 字段 | 示例 / 默认 | 说明 |
| --- | --- | --- |
| `listen` | `":7863"` | 网关容器内监听地址和端口，一般不动。 |
| `api_key` | `"CHANGE_ME_STRONG_KEY"` | 客户端调用网关 `/v1/*` 时的 `Authorization: Bearer` 密钥，也是 `/status`、`/admin/*` 的管理鉴权密钥。务必改成强随机值。 |
| `auth_dir` | `"./auths"` | 账号凭证 JSON 存放目录（对应容器挂载的 `/app/auths`）。 |
| `state_file` | `"./data/state.json"` | 账号池状态、冷却记录、成本账本持久化文件路径。 |

**`cooldown`（限流与冷却）**

| 字段 | 示例 / 默认 | 说明 |
| --- | --- | --- |
| `soft_rate` | `"600s"` | 触发 429 / 软限流后的基础冷却时长（10 分钟），连续触发按指数退避拉长。 |
| `soft_rate_max` | `"2h"` | 软限流指数退避的最大封顶时间（2 小时）。 |
| `credit_exhausted` | 不填（默认硬冷却到次日 04:00） | 积分耗尽后的冷却时长（如 `"10m"`）。不填则按老规矩冷却到次日凌晨 4 点等签到恢复。 |

**`schedule`（定时任务排程）**

| 字段 | 说明 |
| --- | --- |
| `checkin_hours` / `travel_hours` / `activity_hours` / `keepalive_hours` / `school_hours` / `cat_hours` | 各类任务的执行小时（0–23，东八区）：签到、猫猫旅行、活跃上报、token 保活、开学季脚本、夜猫子任务。 |
| `*_enabled` | 上述任务的独立总开关。`travel_enabled`（旅行）、`school_enabled`、`cat_enabled` 默认关闭，按需开启。 |
| `random_delay_minutes` | 到点后的随机延迟窗口（分钟），避免多号每天准点同一秒触发。 |
| `account_delay_min_seconds` / `account_delay_max_seconds` | 相邻账号执行同一任务之间的随机间隔（秒），默认 120–300 秒，防批量并发风控。 |

**`admin` 与 `global`（管理端点与多区域）**

| 字段 | 示例 / 默认 | 说明 |
| --- | --- | --- |
| `admin.enabled` | `true`（代码默认 false） | 开启后允许面板调用 `/admin/accounts/{uid}/disable` 等运维端点（鉴权仍用 `api_key`）。面板管理账号需要开启它。 |
| `global.enabled` | `true` | 国际版（`workbuddy.ai`）账号路由总开关。设 `false` 则锁死纯国内版（`cn`）模式。 |
| `global.chat_base` / `global.billing_base` | `""` | 国际版对话 / 计费接口域名覆盖，空则用内置官方域名 `https://www.workbuddy.ai` / `https://www.codebuddy.ai`。一般留空。 |

**`upstream`（出站与协议头伪装）**

| 字段 | 说明 |
| --- | --- |
| `timeout_seconds` | 短请求（刷新 token、签到、查余额、拉模型列表）总超时秒数，默认 120。 |
| `header_timeout_seconds` | 聊天 SSE **首字节（响应头）**到达前最大等待秒数，默认回落 `timeout_seconds`（120）。超时后换号重试。 |
| `idle_timeout_seconds` | 聊天 SSE **流中空闲**上限秒数（默认 300），有数据持续吐出则不断，防止半死长连接挂死。 |
| `user_agent` | 显式指定出站 `User-Agent`。**一旦非空会覆盖 `ua_style` 拼接出来的 UA**，优先级最高。 |
| `ua_style` | UA 形态：`"desktop"` = 官方桌面端单段 `WorkBuddy/5.12.5`；`"cli"` = 官方 CLI 三段式 `WorkBuddy/5.12.5 WorkBuddy/5.12.5 CLI/2.181.0`。 |
| `client_version` / `cli_version` | 拼 UA 和 `X-IDE-Version` 请求头用的客户端版本号与 CLI 版本号。 |
| `device_token` / `device_token_file` | `X-Device-Token` 风控设备令牌的兜底值或读取文件路径。账号自身 `auths/*.json` 里配了的优先。 |
| `client_name` | 注入的归属头取值（`X-Product` / `X-IDE-Name`），默认 `"WorkBuddy"`；填 `"SaaS"` 还原为第三方 SaaS 标识（不建议）。 |
| `passthrough_ip` | 是否把客户端真实 IP（`X-Forwarded-For`）透传给上游腾讯接口。默认 `false`，保护隐私也避免代理 IP 触发异常。 |
| `gzip_body` | 聊天请求体超过 64KB 时 gzip 压缩后再发给上游，窄带宽下省上传时间。 |
| `http2` | 出站是否用 HTTP/2，默认 `false`（HTTP/1.1 长连接最稳）。开启后 TLS 指纹复刻会自动关闭（官方指纹不带 h2 ALPN）。 |
| `device_headers` | 设备风控头注入策略（`"hub"` 默认 / `"off"` 关闭），compose 里 `WB2A_DEVICE_HEADERS=off` 会覆盖它。 |
| `tls_fingerprint` | **新增**：出站 TLS 握手指纹，`"node"`（默认，用 uTLS 复刻官方 Node/OpenSSL 指纹并对齐请求头顺序与大小写）或 `"go"`（Go 原生指纹，回滚排障用）。环境变量 `WB2A_TLS_FINGERPRINT` 可覆盖。 |
| `head_keepalive` | **新增**：首帧 SSE 注释心跳间隔，默认 `"1.5s"`。上游回了 200 但首个正文帧未到时向客户端发 `: keepalive` 防超时断连；填 `"0"` 关闭。环境变量 `WB2A_HEAD_KEEPALIVE` 可覆盖。 |
| `conn_pool_per_credential` | **新增**：按账号凭据隔离出站 TCP/TLS 连接池（默认 `true`），避免同一条加密连接上先后出现不同账号的 `Authorization` 触发关联风控。环境变量 `WB2A_CONN_POOL_PER_CREDENTIAL` 可覆盖。 |

**`features` 与 `prompt`（内容清洗与系统提示词）**

| 字段 | 说明 |
| --- | --- |
| `features.sanitize_blacklist_fingerprints` | 是否清洗出站消息里容易触发上游内容防火墙/渠道校验的客户端黑名单指纹特征（默认 `true`）。 |
| `features.sanitize_extra_features` / `sanitize_extra_rewrites` | 自行追加需要清洗的特征词列表、以及 `[["原串","替换串"]]` 精确替换对。 |
| `prompt.mode` | 系统提示词模式：`"passthrough"`（默认，原样透传客户端 system，内容拦截时自动降级重试）/ `"custom"`（用网关自带中性提示词替换客户端 system）/ `"append"`（在客户端 system 后追加中性提示词）。 |
| `prompt.file` | 自定义提示词文本文件路径（对应容器内路径）；空则用内置中性提示词。 |

**`upstash`（可选的 Redis 状态镜像）**

| 字段 | 说明 |
| --- | --- |
| `upstash.url` / `upstash.token` | 填 Upstash Redis 地址与 token 后，会话粘性绑定和池状态可异步镜像到 Redis，容器重启后恢复粘性不跳号。留空则纯内存 + 本地文件，个人单实例不用配。 |

**`pool`（账号池并发与熔断保护）**

| 字段 | 示例 / 默认 | 说明 |
| --- | --- | --- |
| `max_in_flight` / `max_in_flight_global` | `3` / `2` | 单账号最大同时在途请求数（国内 / 国际版）。超出的请求会换其他号或排队。 |
| `breaker_threshold` | `3` | 连续硬错误达到该次数触发熔断（账号暂时踢出候选池）。 |
| `breaker_cooldown` / `breaker_cooldown_max` | `"30m"` / `"6h"` | 熔断基础时长与指数退避封顶时长。 |
| `degrade_threshold` | `5` | 「不罚号类」失败（如请求参数错误、传输抖动）连续累计达到该次数，临时降权移出候选池。 |
| `degrade_cooldown` / `degrade_cooldown_max` | `"10m"` / `"2h"` | 降权持续时长与上限钳制。 |
| `idle_weight_per_hour` / `idle_weight_max` | `0.5` / `5.0` | 账号闲置时间越久，下次被抽中的权重越高（闲置加分，上限 5 倍），避免冷号长期不用被风控。 |
| `expiring_soon` | `"168h"`（7 天） | 距离积分到期小于该窗口的账号优先排前面消耗，防积分过期作废。 |
| `cost_explore_interval` | `"30m"` | 空闲探索窗口：每隔一段时间允许选一次未测过单价的模型/账号组合，以发现免费或低价渠道。 |

**`session_sticky`（会话粘性）**

| 字段 | 示例 / 默认 | 说明 |
| --- | --- | --- |
| `enabled` | `true` | 开启后同一个会话（`conversation_id` 或首条用户消息派生键）尽量固定到同一个账号，保证多轮对话前缀缓存命中。 |
| `ttl` | `"30m"` | 绑定关系的滚动过期时间：每次活跃请求都会续期，连续 30 分钟无请求则解绑重新选号。 |
| `gc_interval` | `"5m"` | 后台清理过期会话映射的周期。 |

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
