# 运维手册

## 面板运维 API

登录后可用（需 JWT）：

| 端点 | 说明 |
| --- | --- |
| `GET /api/ops/scheduled-jobs` | 查看 APScheduler 下次执行时间 |
| `GET /api/ops/health-audit` | 一键只读体检：任务配置完整性、账号会话、调度器、存储空间与 AI 配置，返回评分与建议 |
| `POST /api/ops/ai-diagnose` | 强脱敏只读 AI 排障（支持 OpenAI 兼容 / Responses / Anthropic / Gemini / Cloudflare） |
| `GET /api/ops/backup/status` | 数据目录备份状态与关键路径体积（含 `backup_target`、WebDAV 就绪状态） |
| `POST /api/ops/backup/export` | 完整备份：根据设置的备份目标策略（`backup_target`：`auto` / `webdav`）上传 WebDAV；未配置或参数 target=download 时回退浏览器下载流 |
| `POST /api/ops/backup/webdav/test` | 测试全局设置中的 WebDAV 连通性 |
| `GET /api/ops/backup/webdav/files` | 列出远端目录 `.spbak` / `.tar.gz` 备份（PROPFIND） |
| `GET /api/ops/backup/webdav/download?name=` | 流式下载指定远端 `.spbak` / `.tar.gz`（安全文件名） |
| `GET /api/ops/memory` | 进程内存监控统计（若已启动） |
| `GET /api/ops/version` | 本地版本、Git SHA/分支、构建时间、Python 版本 |
| `POST /api/ops/version/check?force=false` | 远程更新检查（GitHub Releases；可关；失败 soft-fail） |
| `POST /api/config/bot/test` | Bot 通知测试发送 |
| `POST /api/config/import-preview` | 配置导入预览（不写盘） |
| `POST /api/sign-tasks/{name}/clone` | 克隆签到任务 |
| `GET /api/sign-tasks/runs/active` | 内存中进行中的签到 run（phase / 账号 / 任务） |
| `GET /api/sign-tasks/{name}/run/status` | 单任务 run 状态（含 `state` / `phase` / `failure_category`） |
| `POST /api/sign-tasks/{name}/run/cancel` | 取消进行中的签到 run（协作式 cancel） |
| `POST /api/batch/sign-tasks` | 新版签到任务批量 enable/disable/delete/run |
| `POST /api/events/ticket` + `GET /api/events/sign-history?ticket=` | 签到历史 SSE：先用 Bearer JWT 换 60 秒一次性票据，再用票据建流（URL 不放长效 JWT） |
| `GET /api/accounts/{account_name}/logs/export` | 导出指定账号的纯文本历史执行日志（`.log`） |
| `POST /api/accounts/status/check` | 同步批量账号会话检测（兼容；账号多时易阻塞） |
| `POST /api/accounts/status/check-jobs` | 异步批量账号会话检测 Job（可取消、可查进度） |
| `GET /api/accounts/status/check-jobs/{job_id}` | 查询批量检测 Job 状态 / 结果 |
| `POST /api/accounts/status/check-jobs/{job_id}/cancel` | 取消进行中的批量检测 Job |
| `GET /api/keyword-hits` | 关键词命中记录列表（可按账号/任务过滤） |
| `GET /api/keyword-hits/groups` | 命中记录分组（`group_by=task\|account\|chat`） |
| `GET /api/keyword-hits/export` | 导出命中记录 CSV（UTF-8 BOM） |
| `DELETE /api/keyword-hits` | 清空命中记录（可按账号/任务过滤） |

### 运行时诊断

在 **系统设置 → 运行时诊断** 查看当前进程的组件状态、队列积压、账号连接、FloodWait 冷却、延迟与资源指标。列表按需读取，可选择执行队列、持久化运行、JEV 决策观测或存储迁移。

| 端点 | 说明 |
| --- | --- |
| `GET /api/ops/runtime-status` | 就绪、调度器角色和锁状态 |
| `GET /api/ops/runtime-diagnostics` | 生命周期、进程指标、持久化队列汇总与 Telegram 连接统计 |
| `GET /api/runtime/queue` | 队列状态、尝试次数、执行时间和租约。支持 `status`、`limit` 和 `offset` |
| `GET /api/runtime/runs` | 执行状态与业务结果。可使用 `status=UNCERTAIN` 排查不确定运行 |
| `GET /api/runtime/runs/{run_id}` | 节点检查点、恢复边界与未确认操作。使用 `offset` 与 `operation_offset` 分别分页 |
| `GET /api/runtime/accounts` | 当前进程有连接或处于 FloodWait 冷却的账号 |
| `GET /api/runtime/storage` | 任务配置权威来源、迁移模式和最近一次迁移账本 |

当运行处于 `UNCERTAIN`，从运行详情读取账号、时间、节点和操作状态，然后在 Telegram 中核验动作是否已经发生。处理前避免再次执行可能已经生效的动作。现有任务日志依然用于查看实时运行和历史结果，诊断中的持久化运行列表只展示已入库记录。

### 持久执行队列与一键回退

默认情况下，定时、随机窗口、启动补跑与补偿触发不再由 APScheduler 直接执行，而是：

```text
APScheduler 触发
  → Trigger Idempotency Key 准入
  → SQLite execution_queue（去重/延迟/过期）
  → 有界 AsyncIO ExecutionWorker（租约 + 心跳 + fencing）
  → 既有 run_task_with_logs 执行入口
```

- **队列表自动升级**：升级旧数据卷时，启动流程会按 schema 版本账本执行 v2 迁移，自动创建 `execution_queue` 与 `schedule_plans` 表；迁移可重入，不会清空已有数据，也不需要手工改库。
- **查看积压**：`GET /api/runtime/queue` 与 `GET /api/ops/runtime-diagnostics` 的 `queue.metrics` 展示 queued/leased/running/succeeded/failed/expired 与最久等待时间；`worker_active=false` 表示当前进程没有队列 Worker。终态队列记录仅用于诊断与去重，保留 30 天后由每日维护任务分批清理，活动与延迟中的作业不受影响。
- **一键回退**：设置环境变量 `APP_EXECUTION_QUEUE_ENABLED=false`（或全局设置文件中的 `execution_queue_enabled: false`）后重启。新触发会回到原有 APScheduler 直接执行链路；已经入队的作业仍由当前 Worker 在处理完之前消费，重启后 Worker 不再启动。删除该变量/键并重启即恢复队列模式。
- **持久执行回退**：若仅想关闭持久检查点/UNCERTAIN 熔断、保留队列调度，设置 `APP_DURABLE_EXECUTION_ENABLED=false`（或全局设置 `durable_execution_enabled: false`）后重启。Worker 消费的签到运行会回退为直接调用 `run_task_with_logs`，不写 `flow_runs`/检查点/回执。`UNCERTAIN` 仅阻止盲目重发，不会触发自动重试，需面板 `/api/runtime/runs` 人工介入。含子流程/并行分支的执行图暂不启用持久检查点（子图检查点命名空间尚在演进），会回退非持久执行并记录一条 WARNING 日志；关闭 durable 开关即可统一回退。
- **统一 Telegram 连接回退**：默认签到、PulseFlow 与关键词监听的发送/预热路径经统一 `TelegramGateway` 借用既有客户端连接（账号级写串行、FloodWait 冷却按账号隔离、peer 预热缓存）。设置 `APP_GATEWAY_ENABLED=false`（或全局设置文件 `gateway_enabled: false`，面板暂未提供开关）后重启即恢复全部直连路径；Gateway 初始化/绑定失败或客户端未连接时也会逐次自动回退，不影响登录与执行。该开关不改变 Session/凭据/任务数据。
- **自动降级**：Worker 启动失败、队列表不可写或入队异常时，调度器会记录错误并自动回退直接执行，不会静默丢任务。
- **边界**：队列保证同一触发键不重复建运行、失效 Worker 被 fencing 淘汰；Telegram 外部操作的不确定回执与检查点恢复属于独立持久化范围，不因此宣称 Exactly-Once。
- **入队范围**：本块仅**调度/补偿触发**入队（定时、随机窗口、启动补跑、补偿）；**手动 HTTP / 批量 / ChatOps 即时执行保持现有同步直跑、不进队列**，避免异步化改变手动执行体验。任务停用、删除或账号重命名时，其尚未领取的队列作业会被置为 cancelled，执行入口也会二次复查任务存在且启用。

### JEV 语义引擎与智能自愈 API

| 端点 | 说明 |
| --- | --- |
| `GET /api/semantic/config` | 获取 JEV 语义配置、运行状态、缓存命中率、熔断器状态 (`stats`) 与容量统计 |
| `PATCH /api/semantic/config` | 热更新 JEV 语义引擎配置（`enabled`、`base_url`、`model`、`api_key`、`timeout_seconds`） |
| `POST /api/semantic/test` | 测试 JEV 语义服务连通性（带 SSRF 检查与凭据外送隔离） |
| `GET /api/semantic/observations` | 查询执行中记录的决策上下文观测事件（`Observations`，支持按账号、任务与类型分页筛选） |
| `PUT /api/semantic/observations/{id}/label` | 为观测记录添加或更新人工复核标签与意图 |
| `GET /api/semantic/suggestions` | 查询规则自愈建议列表（`Suggestions`，支持状态过滤：`pending` / `applied` / `dismissed`） |
| `POST /api/semantic/suggestions/{id}/apply` | 采纳指定规则建议并原子热更新对应任务动作配置 |
| `POST /api/semantic/suggestions/{id}/dismiss` | 忽略指定规则建议 |

### 完整备份落点：WebDAV 与本地归档

用户操作步骤见 **[备份与恢复](/guide/backup-webdav)**。实现要点：

1. 上传/测试/列表前前端会先落盘备份连接配置；服务端只读已保存设置。
2. `GET /api/config/settings` 不回传 WebDAV 密码、Bot Token、全局代理与推送矩阵的明文，均仅 `*_set`。
3. 配置 JSON 导出脱敏上述密钥；导入占位不覆盖已有值。
4. **落点策略（`backup_target`）**：
   - `auto`（默认）：已配置 WebDAV 时自动上传至 WebDAV 远端；未配置或参数携带 `target=download` 时回退为浏览器下载流。
   - `webdav`：仅上传至 WebDAV，未配置时报错阻止。
5. **自动备份**：WebDAV 上传成功后清理本地临时副本并按 `auto_backup_keep` 轮转远端旧包；上传失败保留本地副本并发送 Bot 告警通知。
6. 下载为流式响应。默认单进程 SQLite 可使用面板在线恢复。也可按备份指南停服后恢复数据目录。
7. `GET /api/ops/backup/status` 含 `webdav_configured`、`backup_target`、`auto_backup_enabled`、最近本地自动备份列表。

### 数据库升级与回滚

- 启动时 `main.py:on_startup` 依次执行 `init_engine()`、`Base.metadata.create_all()` 和 `run_migrations()`。当前 `dev` 按 `schema_version` 账本补跑 v1–v7 未执行的迁移，v6 新增 `passkey_credentials`，v7 增加运行记录和签到历史的复合索引，v2.11.0 的 v3 库可直升 v7。
- `current_version = max(applied)` 大于 `SCHEMA_VERSION` 时启动失败。例如支持 v5 的程序读取 v6 库会报 `数据库 schema 版本 v6 高于当前程序支持的 v5，请升级程序版本后再启动`。
- **回滚**时先停止服务，同时恢复升级前的应用数据和数据库并保留原 `APP_SECRET_KEY`，再启动与备份匹配的固定版本或不可变 digest。外部 PostgreSQL 需单独从 `pg_dump` 或快照恢复。备份之后的变更会丢失，包括新注册的 Passkey。
- 隔离验证、备份清单和 Passkey、TOTP 回滚注意事项见 **[升级与回滚（数据库 v3 → v7）](./upgrade-rollback.md)**。
- **签到历史对账**：可运行 `python tools/reconcile_task_history.py`（默认只读，支持 `--account`、`--task`、`--run-id`、`--history-dir`）核对历史 JSON、轻量索引与 ORM 镜像；确认后加 `--apply` 重建索引并补齐缺失镜像，不会改写历史 JSON。

### 多实例与数据库

| 变量 | 说明 |
| --- | --- |
| `APP_DATABASE_URL` / `DATABASE_URL` | 可选 SQLAlchemy URL；设置后优先于本地 `db.sqlite` |
| `APP_SCHEDULER_LOCK` | 默认 `1`：启用 `data/.scheduler.lock`；`0` 关闭 |
| `APP_LEGACY_TASKS_READONLY` | 历史变量，已无路由消费。`/api/tasks` 已删除；盘点 ORM 残留用 `python tools/check_legacy_tasks.py` |
| `APP_MONITOR_ACCOUNT_ALLOWLIST` | 逗号分隔账号名，仅这些账号挂关键词监听 |
| `APP_MONITOR_SHARD` | 形如 `i/n`（如 `0/3`），按账号名哈希分片监听，多实例各跑一个分片 |

### 上线检查清单（dev → 生产）

1. **数据目录**：持久化挂载 `APP_DATA_DIR`（含 `db.sqlite` / `sessions` / `.signer`），确认可写。
2. **旧 API**：`/api/tasks` 已删除；发布前可执行 `python tools/check_legacy_tasks.py` 盘点 ORM 残留。
3. **单实例**：保持 1 个后端写进程；多副本时必须配调度锁 + 监听分片，且**同一账号 session 不共享**。
4. **Postgres（可选）**。设置 `APP_DATABASE_URL` 时安装 `psycopg2-binary`。升级到 schema v7 前单独执行 `pg_dump` 或制作快照。支持 v3、v5 和 v6 的旧程序均会拒绝 v7 库，回滚方式见 [升级与回滚](./upgrade-rollback.md)。
5. **反向代理**：按 [Nginx 样例](../deploy/nginx.md) 配置 SSE/WebSocket；`/api/events/*` 关闭缓冲与 access log。
6. **健康检查**：`/healthz`、`/readyz`（含锁与只读状态）；登录后看 `/api/ops/runtime-status`。
7. **边界冒烟**（可选）：`python scripts/prod_boundary_check.py`

同一 `data/` 上多副本时：只有获得调度锁的实例会注册签到/旧任务 job。Telegram 监听仍建议单实例。

## 健康检查

系统提供三个健康端点：

| 端点 | 用途 |
| --- | --- |
| `/health` | 基础存活检查 |
| `/healthz` | 基础存活检查，Docker `HEALTHCHECK` 使用此端点 |
| `/readyz` | 检查启动完成标志；就绪时附带调度锁状态与实例角色。存在损坏任务配置（`sync_failures > 0`）或自动化降级时返回 HTTP 200 且 `status=degraded`，启动中/未就绪返回 503 |

示例：

```bash
curl http://127.0.0.1:8080/health
curl http://127.0.0.1:8080/healthz
curl http://127.0.0.1:8080/readyz
```

当 `/readyz` 返回 `503` 时，说明应用还在启动中。
就绪状态不代表数据库、Telegram 连接或业务任务均已通过健康检查。

## 版本与更新检查

- 本地版本真相源：`tg_signer.__version__`。镜像可通过 `APP_VERSION` 覆盖；空值或占位 `0.0.0` 不覆盖包版本。
- 构建元数据：`GIT_SHA`、`GIT_BRANCH`、`BUILD_TIME`（Docker/CI 注入）。
- 远程检查默认开启；内网可设 `APP_UPDATE_CHECK=0`。

示例：

```bash
curl -H "Authorization: Bearer $TOKEN" http://127.0.0.1:8080/api/ops/version
curl -X POST -H "Authorization: Bearer $TOKEN" \
  "http://127.0.0.1:8080/api/ops/version/check?force=true"
```

## 告警配置

建议至少配置三类告警：

| 告警 | 建议阈值 | 响应动作 |
| --- | --- | --- |
| `/readyz` 连续失败 | 3 次以上 | 检查启动日志、数据库锁和数据目录权限 |
| 任务失败率升高 | 15 分钟内失败率超过 30% | 检查账号状态、代理和目标机器人响应 |
| 监听任务无事件 | 预期活跃聊天 30 分钟无命中 | 检查 Telegram 会话、监听任务状态和 updates 设置 |

通知通道可选：

- Telegram Bot 全局通知
- Bark / ServerChan / 自定义 Webhook
- 外部监控系统通过 `/healthz`、`/readyz` 主动探测

## 查看日志

### Docker 日志

```bash
docker logs -f tg-signpulse
```

### 面板内任务日志

适合查看：

- 哪一步动作失败
- AI 动作有没有拿到答案
- 按钮有没有点击成功
- 监听任务是不是命中了关键词

> **观测性说明**：任务执行日志与运行状态是**内存态**，任务结束后约 60 秒、运行状态约 10 分钟无更新即被回收（`ACTIVE_LOG_CLEANUP_DELAY_SECONDS` / `RUN_STATUS_CLEANUP_DELAY_SECONDS`）；面板账号列表有 5 秒 TTL 缓存。历史日志（含完整流程日志）持久化在 `history/`，不受上述回收影响——长时间未刷新看到空的任务日志属正常回收，不是数据丢失。
