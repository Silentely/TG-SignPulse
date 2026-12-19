# 升级与回滚（数据库 schema v3 → v5）

本页说明从 **v2.11.0（schema v3）** 升级到当前 `dev` 线（schema v5）时的升级路径、正确回滚方式，以及 SQLite 与外部 PostgreSQL 的备份差异。**升级前请先读完本页并在隔离环境验证。**

> **核验快照（2026-12-19）**：当前 `dev` HEAD 为 `d9349f31c652f6248cf4ca3e51299a50948fad90`；`v2.11.0` 为附注标签，指向 commit `7bb9d538a70106e0a3933d2e74342f26d5df6707`（是 `dev` HEAD 的祖先，中间相隔 28 个提交）。
>
> 不要用 `latest`、`dev` 这类会移动的镜像标签推断镜像内实际提交；部署与回滚请固定到明确的版本标签、不可变 digest 或构建 `GIT_SHA`，启动后用 `GET /api/ops/version`（或镜像标签/digest 记录）核对。

## 1. 版本与数据库结构对照

| 代码版本 | `SCHEMA_VERSION` | 迁移账本 | 关键结构 |
|----------|------------------|----------|----------|
| `v2.11.0`（`7bb9d538`） | `3` | v1、v2、v3 | 基础表、`execution_queue`、`schedule_plans`、`flow_runs` / `flow_checkpoints` / `flow_operation_intents`；`users.totp_secret` 为 `VARCHAR(64)`（PostgreSQL），无恢复码列 |
| 当前 `dev`（`d9349f31`） | `5` | v1–v5 | v4 新增 `flow_debug_sessions`；v5 新增 `users.totp_recovery_codes TEXT`，PostgreSQL 同时把 `users.totp_secret` 扩为 `TEXT`；另由 `create_all` 创建 `account_cleanup_receipts` |

**成功启动 `dev` 本身就会自动把 v3 数据库迁移到 v5**，无需创建或修改任何任务，也不需要手工执行迁移脚本。

启动迁移入口（两版本一致）：

```text
backend/main.py: lifespan -> on_startup()
  -> init_engine()
  -> Base.metadata.create_all(bind=get_engine())
  -> run_migrations(get_engine())
  -> ensure_admin(db)
```

- `backend/core/database.py::run_migrations` 读取 `schema_version` 表，按 `max(applied)` 取得当前版本，再顺序执行尚未登记的 `MIGRATIONS`（dev 为 1–5）。
- 在线备份恢复 `backend/services/backup_restore.py::_start_restore_services` 也会重新执行 `create_all` + `run_migrations`，同样受版本守卫约束。
- `create_all` 会先于迁移按当前 ORM 建出缺失的表，因此 dev 启动还可能提前创建 `flow_debug_sessions`、`account_cleanup_receipts` 等新表；新增列和版本账本仍由 `run_migrations` 完成。

## 2. 更高版本数据库会被旧程序拒绝（保留守卫）

`run_migrations` 的精确守卫：

```python
current_version = max(applied, default=0)
if current_version > SCHEMA_VERSION:
    raise RuntimeError(
        f"数据库 schema 版本 v{current_version} 高于当前程序支持的 "
        f"v{SCHEMA_VERSION}，请升级程序版本后再启动"
    )
```

- 对已迁移到 v5 的数据库启动 **v2.11.0**，会抛出：

  ```text
  RuntimeError: 数据库 schema 版本 v5 高于当前程序支持的 v3，请升级程序版本后再启动
  ```

  uvicorn 启动日志会记录 `数据库迁移失败: ...` 与 `Application startup failed. Exiting.`，进程以非零状态退出（实测退出码 `3`）。
- 该守卫是刻意保留的安全边界：**没有 down migration，也不会自动降级数据库**。不要为了让旧程序启动而绕过它。

### 什么不是回滚

- **删表/删列/删新动作不是回滚**：删除 `flow_debug_sessions`、`totp_recovery_codes` 或任务里的新动作既不覆盖全部 v4/v5 残留，也无法还原 dev 已写入的加密设置、TOTP 密文和恢复码数据。
- **编辑 `schema_version` 不是回滚**：删除账本中的 v4/v5 记录后，旧程序确实能通过版本检查启动，但新表、新列（PostgreSQL 上还有列类型变更）与其数据全部残留；若只删最高记录，仍会因 `max(applied) > 3` 被拒绝。这不是受支持的降级方式。
- **仅移除新动作或回退应用代码不是回滚**：应用数据（SQLite 或外部 PostgreSQL）与加密配置必须一并恢复到升级前状态。

## 3. 升级前：隔离验证与备份

### 先用隔离环境验证

- 用**一次性数据库**和**隔离的应用数据目录**（例如单独 `APP_DATA_DIR` 与 `APP_DB_PATH`，或单独的 PostgreSQL 测试库）演练升级与回滚；不要直接拿生产数据卷、真实账号或凭据做实验。
- 隔离环境不要配置真实 Telegram 账号、session、Bot Token、WebDAV 或通知凭据；也不要在测试中创建或编辑任务。若使用测试 harness，请禁用调度器和延迟启动自动化，避免真实调度或 Telegram 动作。
- 至少确认：启动日志出现 v4/v5 迁移、`schema_version` 为 1–5、新表/新列存在、旧数据可读、重复启动幂等。

### 备份清单

| 项目 | SQLite（默认） | 外部 PostgreSQL（设置 `APP_DATABASE_URL`） |
|------|----------------|--------------------------------------------|
| 数据库 | 停止服务后备份整个应用数据目录；必须包含 `db.sqlite` 及其 `db.sqlite-wal` / `db.sqlite-shm`（若存在），或在停机后做一次 `wal_checkpoint` 再拷贝 | 用 `pg_dump`（建议自定义格式或含 `--no-owner`）或云厂商快照**独立**备份整个数据库 |
| 应用数据 | `data/` 全目录（`.global_settings.json`、`.openai_config.json`、`.telegram_api.json`、`sessions/`、`.signer/`、`plugins/`、`logs/` 等） | 同样备份应用数据目录，但它**不包含外部数据库** |
| 密钥 | 保留原 `APP_SECRET_KEY`（未显式设置时保留 `data/.app_secret_key`）；与备份一起安全保存 | 同左 |
| 验证 | 备份后校验文件校验和，并在临时目录尝试打开备份库、查询 fixture | 在临时数据库/临时实例里做一次恢复并查表验证 |

> 面板的完整归档（`.spbak` / `.tar.gz`）在 SQLite 部署下可包含 `db.sqlite`，但**不会**包含外部 PostgreSQL 数据，也不包含 `.admin_bootstrap_password` 与 `.app_secret_key`；使用外部 PostgreSQL 或自动生成密钥时必须另行备份。详见 [备份与恢复（WebDAV）](/guide/backup-webdav)。

**升级前备份必须与要回滚到的版本匹配**（回到 v2.11.0 就保留 v3 升级前的备份），并确认备份可恢复后再开始升级。

## 4. 升级步骤

1. 停止待升级的旧版本服务，按上表完成 pre-dev 备份并校验。
2. 用固定版本标签、不可变 digest 或明确 `GIT_SHA` 的 `dev` 镜像启动，确认镜像提交不来自可变 tag。
3. 观察启动日志出现 `数据库迁移：已应用 v4`、v5 迁移日志（补齐 `totp_recovery_codes`）和 `已应用 v5`。
4. 核对数据库：`schema_version` 包含 1–5、`flow_debug_sessions` 存在、`users.totp_recovery_codes` 存在；SQLite `PRAGMA integrity_check` / PostgreSQL 查询业务数据确认 fixture 与任务配置保留。
5. 升级后首次登录、TOTP、会话与配置保存正常后，再切换生产流量。

## 5. 正确回滚步骤

> **会丢失数据**：备份之后产生的变更（账号、任务、历史、日志、密码、TOTP、设置等）在恢复后不会保留。回滚前先把需要保留的数据导出或另做一份最新备份。

1. **停止新版本服务**，确保没有写入中的任务或恢复流程。
2. **恢复应用数据与数据库**（两者必须一起回到升级前备份）：
   - **SQLite**：将 pre-dev 备份的完整数据目录恢复到目标位置（包含 `db.sqlite` 以及当时存在的 `-wal`/`-shm` 文件，并恢复原 `.app_secret_key` 等密钥文件）。
   - **外部 PostgreSQL**：先恢复数据库（`pg_restore` / `psql` / 快照恢复到干净库或清空后覆盖），再恢复应用数据目录；只拷回应用卷不能让外部数据库回退。
3. **恢复匹配的密钥**：v2.11.0 依赖原 `APP_SECRET_KEY` / `.app_secret_key` 解密 session、账号 API Hash、AI 密钥等密文；升级后若更换过密钥，也必须回到升级前密钥。
4. **清理不兼容的新配置（仅作兼容处理）**：若备份后新建了 v2.11.0 不认识的任务动作（例如 `JOIN_CHAT`）或任务配置，启动前删除这些新任务/动作；**这一步不等于数据库回滚**，数据库与设置仍需按第 2 步恢复。
5. **用固定版本的旧镜像/代码启动**（如 `v2.11.0` 标签或对应不可变 digest），确认未使用 `latest`/`dev` 等移动标签。
6. **启动后验证**：`/readyz` 正常、登录与 TOTP 正常、原 fixture 数据（用户、任务、账号、历史）可读；确认数据库 `schema_version` 回到 1–3 且没有 v4/v5 残留。
7. 若旧版本仍报 `数据库 schema 版本 v5 高于当前程序支持的 v3`，说明数据库（SQLite 文件或外部 PostgreSQL）尚未恢复到 v3 备份，**不要修改 `schema_version` 绕过**，应重新执行备份恢复。

## 6. dev 新增加密与新功能的回滚注意

当前 `dev` 相对 v2.11.0 增加了多项依赖新数据格式的能力，v2.11.0 不识别或无法解密，因此必须恢复升级前数据库与设置：

- **全局设置密文**：`.global_settings.json` 中的 `telegram_bot_token`、`webdav_password`、`wecom_webhook_url`、`feishu_webhook_url`、`dingtalk_webhook_url`、`discord_webhook_url`、`server_chan_send_key`、`bark_url`、`custom_url`、`global_proxy` 共 10 个字段在 dev 中落盘为 `fernet:` 密文；v2.11.0 不会解密这些值，回滚后 Bot/WebDAV/通知配置将不可用。恢复升级前 `.global_settings.json` 或整个数据目录。
- **TOTP 密钥加密**：`users.totp_secret` 在 dev 中为 `fernet:` 密文（长度可超过旧版 `VARCHAR(64)`）。v2.11.0 会把密文当作 base32 密钥验证，登录二步验证失败。
- **一次性恢复码**：`users.totp_recovery_codes` 列及 8 个恢复码仅 dev 支持；v2.11.0 不识别，回滚后须恢复升级前 TOTP 配置。
- **新表与新配置**：`flow_debug_sessions`（调试会话）、`account_cleanup_receipts`（账号清理回执）、调试/加群等新任务字段在 v2.11.0 中不存在；恢复旧任务配置或移除不兼容任务后再启动。
- **密钥一致性**：session string、账号 API Hash、AI key、全局设置与 TOTP 密文都依赖同一 `APP_SECRET_KEY` / `.app_secret_key`。备份、恢复与回滚必须保留原密钥，否则密文无法解密。

## 7. SQLite 与外部 PostgreSQL 的差异

- 两套后端使用同一个 `schema_version` 账本和同一套迁移函数；版本守卫同样生效。
- v5 迁移在 PostgreSQL 上会执行 `ALTER TABLE users ALTER COLUMN totp_secret TYPE TEXT`；SQLite 不强制长度，也不改列类型。回滚到 v2.11.0 时如果残留该结构，旧程序无法真正还原列类型。
- **应用卷/应用数据目录拷贝不包含外部 PostgreSQL**。使用 `APP_DATABASE_URL` 时，必须单独 `pg_dump` / 快照备份和恢复；只恢复 `data/` 会导致应用版本与数据库版本错配或读到未回滚的数据。
- 本次隔离核验使用一次性 PostgreSQL 17 实例验证了 v3 → v5、v5 拒绝、备份恢复到新库与账本篡改残留；其他 PostgreSQL 大版本及云托管快照未逐一测试，生产前请按自己的版本做恢复演练。

## 8. 本次隔离核验结果（2026-12-19）

| 场景 | SQLite | PostgreSQL 17 |
|------|--------|----------------|
| 用 v2.11.0 建 v3 库并写入合成 fixture（用户、账号、队列、计划、flow run、标记文件） | 通过（`schema_version` = 1、2、3） | 通过（`schema_version` = 1、2、3） |
| 保留 pre-dev 备份并校验校验和/可恢复性 | 通过 | 通过（`pg_dump`） |
| 仅跑 dev 启动（禁用调度器、延迟自动化与真实 Telegram 动作，未创建/编辑任务） | 自动迁到 v5，`flow_debug_sessions`、`totp_recovery_codes` 出现，旧数据保留 | 同左；`totp_secret` 变为 `text`，`totp_recovery_codes` 为 `text` |
| dev 再次启动 | 幂等，无新迁移日志，账本不变 | 幂等，无新迁移日志 |
| v2.11.0 对 v5 库启动 | 拒绝：`数据库 schema 版本 v5 高于当前程序支持的 v3，请升级程序版本后再启动`（uvicorn 退出码 3） | 同左 |
| 将 pre-dev 备份恢复到全新位置后启动 v2.11.0 | 启动成功，读回全部 fixture 与标记文件 | 启动成功，读回全部 fixture |
| 仅删除 `schema_version` 的 4/5 行后用 v2.11.0 启动 | 能启动，但新表/新列/v5 数据仍在，证明不是回滚 | 能启动，`flow_debug_sessions`、`account_cleanup_receipts`、`totp_recovery_codes` 与 `totp_secret` 类型均残留 |

未覆盖的缺口：未启动 GHCR 实际镜像做端到端升级（本次使用 `git archive` 的 `7bb9d538` 与当前 `dev` 源码副本）；镜像内提交仍需用不可变标签/digest 与 `/api/ops/version` 核对；未测试其他 PostgreSQL 版本与云快照；未测试在线 `.spbak` 恢复路径的完整 UI 流程。

## 相关文档

- [Docker 部署](../deploy/docker.md) — 镜像版本策略与升级维护
- [备份与恢复（WebDAV）](../guide/backup-webdav.md) — 完整归档、恢复步骤与 PostgreSQL 说明
- [运维手册](./ops.md) — 数据库变量、恢复与上线检查清单
- [认证说明](/auth.md) — TOTP 与 `APP_SECRET_KEY` 说明
