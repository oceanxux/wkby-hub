# wkby-hub

多架构自托管双服务栈（`gateway` 网关 + `console` 管理面板），原生支持 `linux/amd64` 与 `linux/arm64`，已内置自定义出站协议头对齐，开箱即用，无需额外挂载补丁文件。

## 目录结构

```text
wkby-hub/
├── gateway/                # API 网关服务（Go，监听 :7863）
├── console/                # Web 管理面板（Python + Next.js，监听 :7864）
├── docker-compose.yml      # 生产环境一键编排文件
├── config.example.json     # 网关配置模板
└── .github/workflows/      # 多架构镜像自动构建（GHCR）
```

## 预构建镜像（AMD64 & ARM64）

每次推送代码到 `src` 分支或打 `v*` 标签，GitHub Actions 会自动构建并发布双架构镜像：

- 网关镜像：`ghcr.io/oceanxux/wkby-hub-gateway:latest`
- 面板镜像：`ghcr.io/oceanxux/wkby-hub-console:latest`

---

## 快速部署（Docker Compose，推荐）

### 1. 准备目录与配置文件

在服务器创建一个部署目录（例如 `/opt/wkby-hub`）：

```bash
mkdir -p /opt/wkby-hub/{auths,data,wb2api-data}
cd /opt/wkby-hub

# 下载 compose 与配置模板（来自 src 分支）
curl -fsSLO https://raw.githubusercontent.com/oceanxux/wkby-hub/src/docker-compose.yml
curl -fsSLO https://raw.githubusercontent.com/oceanxux/wkby-hub/src/config.example.json
cp config.example.json config.json
```

### 2. 配置密钥与权限

1. 生成一个随机强密钥，并填入 `config.json` 的 `"api_key"` 字段：

```bash
KEY=$(openssl rand -hex 16)
echo "WB2API_KEY=${KEY}" > .env
sed -i "s/CHANGE_ME_STRONG_KEY/${KEY}/g" config.json
```

2. 调整目录属主（容器默认以 UID/GID `10001:10001` 运行）：

```bash
chown -R 10001:10001 auths data wb2api-data config.json
chmod 600 config.json .env
```

3. 核对宿主机 Docker 组 GID（用于面板容器通过 `docker.sock` 管理网关重启/读日志）：

```bash
stat -c '%g' /var/run/docker.sock
```

如果输出结果不是 `997`，请将 `docker-compose.yml` 中 `console.group_add` 的 `"997"` 改为宿主机实际 GID。

### 3. 启动服务

```bash
docker compose pull
docker compose up -d
```

检查状态与健康度：

```bash
docker compose ps
curl -s http://127.0.0.1:7863/healthz
```

### 4. 默认端口与反向代理

- 网关 API：`127.0.0.1:7863`
- 管理面板：`127.0.0.1:6891`（映射到容器内 `7864`）

默认仅监听本机回环地址，公网访问请配合 Nginx / Caddy / 1Panel 反向代理并开启 HTTPS（已默认开启 `WB_SECURE_COOKIE=true`）。

---

## 单容器 Docker Run 用法（不使用 Compose）

如需手动分别启动两个容器：

```bash
docker network create wkby-net

# 1. 启动网关
docker run -d \
  --name wkby-gateway \
  --network wkby-net \
  --restart unless-stopped \
  -e TZ=Asia/Shanghai \
  -e WB2A_UA_STYLE=cli \
  -e WB2A_DEVICE_HEADERS=off \
  -p 127.0.0.1:7863:7863 \
  -v $(pwd)/auths:/app/auths \
  -v $(pwd)/wb2api-data:/app/data \
  -v $(pwd)/config.json:/app/config.json:ro \
  ghcr.io/oceanxux/wkby-hub-gateway:latest

# 2. 启动面板（将 997 替换为宿主机 docker.sock 实际 GID）
docker run -d \
  --name wkby-console \
  --network wkby-net \
  --restart unless-stopped \
  --user 10001:10001 \
  --group-add 997 \
  -e TZ=Asia/Shanghai \
  -e HOME=/app \
  -e WB_FIX_OWNERSHIP=0 \
  -e WB2API_BASE=http://wkby-gateway:7863 \
  -e WB2API_KEY="替换成config.json里的api_key" \
  -e WB2API_CONTAINER=wkby-gateway \
  -e WB_SECURE_COOKIE=true \
  -p 127.0.0.1:6891:7864 \
  -v $(pwd)/data:/app/data \
  -v $(pwd)/auths:/opt/workbuddy2api/auths \
  -v $(pwd)/config.json:/opt/workbuddy2api/config.json \
  -v $(pwd)/wb2api-data:/opt/workbuddy2api/data \
  -v /var/run/docker.sock:/var/run/docker.sock \
  ghcr.io/oceanxux/wkby-hub-console:latest
```

---

## 日常运维命令

```bash
# 查看实时日志
docker compose logs -f gateway
docker compose logs -f console

# 更新到最新镜像
docker compose pull && docker compose up -d

# 仅重启网关（修改 config.json 后）
docker compose restart gateway

# 备份核心数据（账号凭证 + 状态 + 配置）
tar -czf wkby-backup-$(date +%F).tar.gz auths data wb2api-data config.json .env
```

## 本地从源码构建（可选）

如果不想拉取 GHCR 镜像，也可以在克隆 `src` 分支后本地直接构建：

```bash
git clone -b src https://github.com/oceanxux/wkby-hub.git
cd wkby-hub

docker build -t ghcr.io/oceanxux/wkby-hub-gateway:latest ./gateway
docker build \
  --build-arg UPSTREAM_IMAGE=ghcr.io/oceanxux/wkby-hub-gateway:latest \
  -t ghcr.io/oceanxux/wkby-hub-console:latest ./console
```
