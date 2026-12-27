# Docker 部署

## 镜像策略

| 触发条件 | 镜像 / 行为 | 用途 |
|----------|--------------|------|
| `main` 推送 | 测试 + 推送 `…:main` / `…:main-<sha>` | 稳定主干滚动镜像 |
| `dev` 推送 | 测试 + 推送 `…:dev` / `…:dev-<sha>` | 开发/预发 |
| Git 标签 `v*` | 测试 + **一次**推送 `…:vX.Y.Z` + `…:latest` | 正式发版（多架构） |
| 手动 `workflow_dispatch` | 按当前分支走对应标签规则 | 应急补镜像 |

> 发版流程：`merge → main`（更新 `main` / `main-<sha>`）→ 打 `vX.Y.Z` 并 push tag（更新 `vX.Y.Z` / `latest`）。

### Actions 运行记录清理

`Docker Image` 工作流在每次运行结束时（无论测试/构建成功与否）会清理**本工作流**的历史记录：

- 至少保留最近 **3** 次已完成运行
- 删除 **3 天前**的其余已完成运行
- 无定时任务，仅随本工作流触发

## 快速部署

### docker run

```bash
docker run -d \
  --name tg-signpulse \
  --restart unless-stopped \
  -p 8080:8080 \
  -v $(pwd)/data:/data \
  -e TZ=Asia/Shanghai \
  -e APP_SECRET_KEY=$(openssl rand -base64 32) \
  -e ADMIN_PASSWORD=your_strong_password \
  ghcr.io/silentely/tg-signpulse:latest
```

### Docker Compose（推荐）

```yaml
services:
  app:
    image: ghcr.io/silentely/tg-signpulse:latest
    container_name: tg-signpulse
    restart: unless-stopped
    ports:
      - "8080:8080"
    volumes:
      - ./data:/data
    environment:
      PORT: 8080
      TZ: Asia/Shanghai
      APP_DATA_DIR: /data
      APP_SECRET_KEY: replace-with-a-long-random-string
      ADMIN_PASSWORD: replace-with-a-strong-password
      APP_SCHEDULER_LOCK: "1"
      # APP_DATABASE_URL: postgresql+psycopg2://...
      # APP_MONITOR_SHARD: "0/2"
    mem_limit: 768m
    cpus: 1.0
    init: false
    read_only: true
    tmpfs:
      - /tmp
      - /app/__pycache__
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    cap_add:
      - CHOWN
      - SETUID
      - SETGID
      - DAC_OVERRIDE
    stop_grace_period: 30s
    logging:
      driver: "json-file"
      options:
        max-size: "10m"
        max-file: "3"
```

启动：

```bash
docker compose up -d
```

镜像内置 Tini。入口先降权，再由同一 UID 的 Tini 转发 SIGTERM 给 Uvicorn 并回收子进程。若从旧 Compose 升级，请将自定义配置的 `init` 改为 `false`，使镜像内的 Tini 成为容器的 PID 1。直接使用 `docker run` 时省略 `--init`。

### 上线后快速自检

```bash
curl -sS http://127.0.0.1:8080/readyz
# 期望: {"status":"ready","scheduler_lock_held":true,"legacy_tasks_removed":true,"legacy_tasks_writable":false,...}

curl -sS -H "Authorization: Bearer <token>" http://127.0.0.1:8080/api/ops/runtime-status
# 旧 /api/tasks 已移除；ORM 残留盘点: python tools/check_legacy_tasks.py --json
```

更多边界说明见 [运维手册 - 上线检查清单](../reference/ops.md#上线检查清单dev--生产)。

## 升级与回滚（schema v3 → v7）

- **固定版本**：部署与回滚请使用明确版本标签、不可变 digest 或构建 `GIT_SHA`，不要依赖 `latest` / `dev` 等移动标签推断镜像内提交；启动后可用 `/api/ops/version` 核对。
- **升级前备份**：停止旧容器后备份整个 `/data`（SQLite 的 `db.sqlite` 及其 `-wal`/`-shm`、`.app_secret_key`、`.global_settings.json`、`.signer/`、`sessions/` 等），并单独保存原 `APP_SECRET_KEY`。使用外部 PostgreSQL（`APP_DATABASE_URL`）时，`/data` **不包含**数据库，须另行 `pg_dump` / 快照备份。先在隔离库和隔离数据目录演练，不要拿生产卷试升级。
- **升级行为**。从 v2.11.0（schema v3）启动当前 `dev` 会自动迁移到 schema v7，补齐 `flow_debug_sessions`、`users.totp_recovery_codes`、`passkey_credentials` 及运行记录和签到历史的复合索引。PostgreSQL 的 v5 迁移还会把 `users.totp_secret` 扩为 `TEXT`。v2.11.0 和支持 schema v5、v6 的旧程序均会拒绝 v7 库。
- **正确回滚**：停止新容器 → 恢复升级前的 `/data` 与数据库（外部 PostgreSQL 同步恢复）→ 恢复匹配的 `APP_SECRET_KEY` → 启动固定的旧版本镜像。备份之后产生的变更会丢失；仅删除新任务动作或修改 `schema_version` **不是回滚**，新表/新列与密文残留会导致旧版本异常。
- 回滚时使用与目标版本匹配的数据库和设置。Passkey 在 v6 才可用，恢复升级前备份后请使用密码及适用的 TOTP 或恢复码登录。回到 v2.11.0 还需恢复旧版本可读取的全局设置和 TOTP 密钥。详见 **[升级与回滚（数据库 v3 → v7）](../reference/upgrade-rollback.md)** 与 [备份与恢复](../guide/backup-webdav.md)。

### 本地源码构建

仓库根目录的 `Dockerfile` 为多阶段构建（Node 构建前端 → Python 运行时）。需要基于未发布的本地改动构建镜像时：

```bash
docker build -t tg-signpulse:local .

docker run -d \
  --name tg-signpulse \
  --restart unless-stopped \
  -p 8080:8080 \
  -v $(pwd)/data:/data \
  -e TZ=Asia/Shanghai \
  tg-signpulse:local
```

使用本地镜像执行部署冒烟测试：

```bash
bash docker/smoke.sh tg-signpulse:local
```

测试使用隔离的命名卷和无外部网络的单容器，验证旧 SQLite 数据升级、权限修复、显式非 root 启动、健康及就绪检查以及 SIGTERM 后的应用关闭。

## 端口与健康检查

| 端点 | 说明 |
|------|------|
| `:8080` | 容器默认监听端口 |
| `GET /healthz` | 快速健康检查 |
| `GET /readyz` | 服务就绪检查（就绪或可降级运行时返回 200，响应体区分 `ready` 与 `degraded`。启动中或未就绪时返回 503） |

Docker 内置健康检查已配置，间隔 30s，超时 10s。

## 数据持久化

**必须挂载 `/data`**，否则所有数据在容器重建后丢失。

`/data` 目录包含：

```text
/data
├── db.sqlite                    # 主数据库
├── .app_secret_key              # 数据密钥，默认也用于 JWT 签名
├── .admin_bootstrap_password    # 初始密码
├── .global_settings.json        # 全局设置
├── .openai_config.json          # AI 配置
├── .telegram_api.json           # Telegram API 配置
├── logs/                        # 执行日志
├── sessions/                    # Telegram 会话
├── plugins/                     # 自定义 Action 插件
└── .signer/                     # 签到引擎数据
```

> ⚠️ 容器入口在 `/data` 不存在、无法修复属主，或以非 root 身份启动但目录不可写时会报错退出。请先修正挂载卷权限。

未设置 `TMPDIR` 时，上传等操作的临时文件写入 `/data/.tg-signpulse-temp`。该目录仅应用用户可读写，临时文件占用数据卷磁盘空间。显式设置 `TMPDIR` 时，请保证目标目录可由应用用户写入，并为大文件上传留足空间。

> ⚠️ **防呆说明（单实例 / 单 Worker 约束）**：
> 系统采用本地文件化配置与进程内互斥锁（`path_write_lock`）。生产部署时**请保持单副本（Single Replica）与单 Worker（默认 Uvicorn 启动项）运行**：
> 1. **切勿**在 Kubernetes / 容器编排中使用多副本（`replicas > 1`）同时挂载同一个 NFS / 共享存储卷，否则多个 API 副本并发修改同一任务配置时会导致跨进程写入覆盖（丢失更新）。
> 2. **切勿**在容器启动命令中添加 `--workers N` 启动多个 Worker 进程。
> 高并发请求依靠 FastAPI / Uvicorn 异步 IO 即可满足；若需多实例容灾或监控分片，请参考 [架构设计 - 扩展约束](../reference/architecture.md#扩展约束)。

## 权限处理

容器入口脚本会自动：

1. 以 root 启动时，将 `/data` 属主修正为 `APP_UID:APP_GID`（默认 `10001:10001`）并补充属主读写权限
2. 通过 `gosu` 降权至该 UID/GID 运行应用；属主修复失败则退出
3. 显式以非 root 身份启动时，仅检查 `/data` 是否可写，不自动修复权限

如果不需要自动修复权限：

```bash
APP_AUTO_FIX_DATA_PERMS=0
```

默认容器用户：UID=10001, GID=10001。

## 反向代理

生产环境若需 TLS 终止、SSE / WebSocket 正确转发，请使用完整样例：

- 文档：[Nginx 反向代理](./nginx.md)
- 配置文件：`docker/nginx.conf.example`

### 最小 Nginx（仅 HTTP 反代）

```nginx
server {
    listen 80;
    server_name panel.example.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection "upgrade";
    }
}
```

### Caddy

```
panel.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

> 💡 使用反向代理时，建议将容器端口绑定到本地：`-p 127.0.0.1:8080:8080`  
> SSE 路径 `/api/events/` 必须关闭 `proxy_buffering`，详见 [nginx.md](./nginx.md)。

## CI/CD 缓存

镜像构建建议分层缓存：

- 前端：先复制 `package.json`、`pnpm-lock.yaml`、`pnpm-workspace.yaml` 与各 workspace 的 `package.json`，运行 `pnpm install --frozen-lockfile`，再复制源码构建。
- 后端：优先缓存 Python wheel / pip 下载目录，依赖文件变化时再失效。
- Docker Buildx：启用 registry cache 或 GitHub Actions cache，减少多平台构建耗时。

预发流程建议：

1. 使用 `dev` 分支构建生成的 `dev-<sha>` 标签。
2. 预发环境显式部署该 sha 标签并验证。
