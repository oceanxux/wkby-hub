# wkby-hub

Dual-service self-hosted stack (`gateway` + `console`) with multi-arch Docker image builds (`linux/amd64`, `linux/arm64`).

## Layout

- `gateway/` — API gateway service (`:7863`)
- `console/` — Web management console (`:7864`)
- `docker-compose.yml` — Production deployment template
- `config.example.json` — Configuration template
- `.github/workflows/build-images.yml` — Multi-arch GHCR image build workflow

## Quick Start

1. Copy `config.example.json` to `config.json` and replace `api_key` with a strong secret.
2. Create runtime directories (`auths/`, `data/`, `wb2api-data/`) with owner `10001:10001`.
3. Set `WB2API_KEY` in `.env` (matching `api_key` in `config.json`) and check `group_add` matches your host docker group GID (`stat -c '%g' /var/run/docker.sock`).
4. Start both services:

```bash
docker compose pull
docker compose up -d
```

## Images

Pushing to `src` or tagging `v*` automatically builds and publishes:

- `ghcr.io/oceanxux/wkby-hub-gateway:latest`
- `ghcr.io/oceanxux/wkby-hub-console:latest`
