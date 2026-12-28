# 升级与回滚（数据库 schema v3 → v7）

本页说明从 **v2.11.0（schema v3）** 升级到 v2.12.0（schema v7）时的升级路径、回滚方式，以及 SQLite 与外部 PostgreSQL 的备份差异。**升级前请先读完本页并在隔离环境验证。**

> **核验快照（2026-12-19）**。当时核验的交付程序提交为 `37e294e85f8d`。历史 v6 功能快照 `39cfb935` 首次引入 Passkey，其数据库模型和迁移与交付程序一致。历史 v5 快照 `24e26430` 与此前核验的 `d9349f31` 使用相同迁移代码。`v2.11.0` 标签指向提交 `7bb9d538a70106e0a3933d2e74342f26d5df6707`。
>
> 不要用 `latest`、`dev` 这类会移动的镜像标签推断镜像内实际提交；部署与回滚请固定到明确的版本标签、不可变 digest 或构建 `GIT_SHA`，启动后用 `GET /api/ops/version`（或镜像标签/digest 记录）核对。

## 1. 版本与数据库结构对照

| 代码版本 | `SCHEMA_VERSION` | 迁移账本 | 关键结构 |
|----------|------------------|----------|----------|
| `v2.11.0`（`7bb9d538`） | `3` | v1、v2、v3 | 基础表、`execution_queue`、`schedule_plans`、`flow_runs` / `flow_checkpoints` / `flow_operation_intents`；`users.totp_secret` 为 `VARCHAR(64)`（PostgreSQL），无恢复码列 |
| 历史 `dev`（`24e26430`） | `5` | v1–v5 | v4 新增 `flow_debug_sessions`，v5 新增 `users.totp_recovery_codes TEXT`，PostgreSQL 同时把 `users.totp_secret` 扩为 `TEXT`。另由 `create_all` 创建 `account_cleanup_receipts` |
| 历史 v6 功能快照（`39cfb935`） | `6` | v1–v6 | v6 新增 `passkey_credentials`，用于存储账号的 Passkey 凭据及其使用状态 |
| 历史 v6 交付程序（`37e294e85f8d`） | `6` | v1–v6 | 继续使用相同的数据库模型与迁移，补充 Passkey 域名校验、CLI 挑战失效语义与数据库异常脱敏 |
| v2.12.0 | `7` | v1–v7 | 为 `flow_runs` 和 `sign_task_histories` 增加按时间和主键分页的复合索引 |

**启动 v2.12.0 会自动把旧数据库迁移到 v7**。Passkey 默认关闭时也会执行 v6 迁移。

各快照沿用以下启动迁移入口。

```text
backend/main.py: lifespan -> on_startup()
  -> init_engine()
  -> Base.metadata.create_all(bind=get_engine())
  -> run_migrations(get_engine())
  -> ensure_admin(db)
```

- `backend/core/database.py::run_migrations` 读取 `schema_version` 表，按 `max(applied)` 取得当前版本，再顺序执行尚未登记的 `MIGRATIONS`（v2.12.0 为 1–7）。
- 在线备份恢复 `backend/services/backup_restore.py::_start_restore_services` 也会重新执行 `create_all` + `run_migrations`，同样受版本守卫约束。
- `create_all` 会先于迁移按当前 ORM 建出缺失的表，例如 `flow_debug_sessions`、`account_cleanup_receipts` 和 `passkey_credentials`。v6 迁移会检查并补建 `passkey_credentials`，v7 会补齐复合索引，各自完成后登记账本。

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

| 程序 | 数据库 | `RuntimeError` 信息 |
|------|--------|---------------------|
| v2.11.0（v3） | v5 | 数据库 schema 版本 v5 高于当前程序支持的 v3，请升级程序版本后再启动 |
| v2.11.0（v3） | v6 | 数据库 schema 版本 v6 高于当前程序支持的 v3，请升级程序版本后再启动 |
| 历史 dev（v5） | v6 | 数据库 schema 版本 v6 高于当前程序支持的 v5，请升级程序版本后再启动 |
| 历史 dev（v6） | v7 | 数据库 schema 版本 v7 高于当前程序支持的 v6，请升级程序版本后再启动 |

历史 v5 启动核验中，uvicorn 记录了 `数据库迁移失败: ...` 和 `Application startup failed. Exiting.`，进程退出码为 `3`。回退应用版本时，请恢复与目标版本匹配的备份。

### 回滚时需要恢复的状态

- 守卫只检查账本中的最高版本。手工删除较高版本的账本行不会恢复旧结构，`passkey_credentials` 等新表、列及其中的数据仍会残留。PostgreSQL 上还会残留 v5 对 `users.totp_secret` 的类型变更。
- 通过匹配的备份同时恢复应用数据、数据库和加密配置。手工删除新表、新列或新动作无法还原升级后写入的设置和 TOTP 密文。

## 3. 升级前：隔离验证与备份

### 先用隔离环境验证

- 用**一次性数据库**和**隔离的应用数据目录**（例如单独 `APP_DATA_DIR` 与 `APP_DB_PATH`，或单独的 PostgreSQL 测试库）演练升级与回滚；不要直接拿生产数据卷、真实账号或凭据做实验。
- 隔离环境不要配置真实 Telegram 账号、session、Bot Token、WebDAV 或通知凭据；也不要在测试中创建或编辑任务。若使用测试 harness，请禁用调度器和延迟启动自动化，避免真实调度或 Telegram 动作。
- 从 v3 升级时，确认日志记录 v4 至 v7 迁移，`schema_version` 包含 1–7，新表、新列和索引存在，旧数据可读，重复启动幂等。

### 备份清单

| 项目 | SQLite（默认） | 外部 PostgreSQL（设置 `APP_DATABASE_URL`） |
|------|----------------|--------------------------------------------|
| 数据库 | 停止服务后备份整个应用数据目录；必须包含 `db.sqlite` 及其 `db.sqlite-wal` / `db.sqlite-shm`（若存在），或在停机后做一次 `wal_checkpoint` 再拷贝 | 用 `pg_dump`（建议自定义格式或含 `--no-owner`）或云厂商快照**独立**备份整个数据库 |
| 应用数据 | `data/` 全目录（`.global_settings.json`、`.openai_config.json`、`.telegram_api.json`、`sessions/`、`.signer/`、`plugins/`、`logs/` 等） | 同样备份应用数据目录，但它**不包含外部数据库** |
| 密钥 | 保留原 `APP_SECRET_KEY`（未显式设置时保留 `data/.app_secret_key`）；与备份一起安全保存 | 同左 |
| 验证 | 备份后校验文件校验和，并在临时目录尝试打开备份库、查询 fixture | 在临时数据库/临时实例里做一次恢复并查表验证 |

> 面板的完整归档（`.spbak` / `.tar.gz`）在 SQLite 部署下可包含 `db.sqlite`，但**不会**包含外部 PostgreSQL 数据，也不包含 `.admin_bootstrap_password` 与 `.app_secret_key`；使用外部 PostgreSQL 或自动生成密钥时必须另行备份。详见 [备份与恢复（WebDAV）](/guide/backup-webdav)。

**升级前备份必须与要回滚到的版本匹配**。回到 v2.11.0 时保留 v3 备份，回到支持 v5 或 v6 的版本时保留相应备份，并确认备份可恢复后再开始升级。

## 4. 升级步骤

1. 停止待升级的旧版本服务，按上表完成 pre-dev 备份并校验。
2. 用固定版本标签、不可变 digest 或明确 `GIT_SHA` 的 v2.12.0 镜像启动，确认镜像提交不来自可变 tag。
3. 确认启动日志记录升级前版本之后的各项迁移，最后一项为 `数据库迁移：已应用 v7`。
4. 检查 `schema_version` 包含 1–7，并确认 `ix_flow_runs_created_id`、`ix_flow_runs_status_created_id` 和 `ix_history_executed_id` 存在。SQLite 可运行 `PRAGMA integrity_check`，并在 PostgreSQL 或 SQLite 查询业务数据，核对已有账号和任务。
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
6. **启动后验证**。检查 `/readyz`，验证密码和 TOTP 登录，并核对用户、任务、账号和历史。回到 v2.11.0 时，确认 `schema_version` 为 1–3，且数据结构匹配 v3。回到支持 v5 或 v6 的旧版本时，确认账本的最高版本与目标版本一致。
7. 若旧版本仍报数据库版本过高，检查 SQLite 文件或外部 PostgreSQL 是否指向正确的恢复目标，再重新恢复与目标版本匹配的备份。

## 6. v2.12.0 新增加密与新功能的回滚注意

v2.12.0 相对 v2.11.0 增加了多项依赖新数据格式的能力，v2.11.0 不识别或无法解密，因此必须恢复升级前数据库与设置：

- **密码哈希升级为 Argon2id**：v2.12.0 的新密码默认使用 `$argon2id$` 哈希，历史 bcrypt 密文会在密码验证成功后透明升级。v2.11.0 只认识 bcrypt，无法校验 Argon2id 密文，回滚后需恢复升级前数据库（`users.password_hash`），或确认旧版本能读取升级后的哈希。
- **全局设置密文**：`.global_settings.json` 中的 `telegram_bot_token`、`webdav_password`、`wecom_webhook_url`、`feishu_webhook_url`、`dingtalk_webhook_url`、`discord_webhook_url`、`server_chan_send_key`、`bark_url`、`custom_url`、`apprise_urls`、`global_proxy` 共 11 个字段在 v2.12.0 中落盘为 `fernet:` 密文，其中 `apprise_urls` 为通知聚合渠道新增字段；v2.11.0 不会解密这些值，回滚后 Bot/WebDAV/通知配置将不可用。恢复升级前 `.global_settings.json` 或整个数据目录。
- **TOTP 密钥加密**：`users.totp_secret` 在 v2.12.0 中为 `fernet:` 密文（长度可超过旧版 `VARCHAR(64)`）。v2.11.0 会把密文当作 base32 密钥验证，登录二步验证失败。
- **一次性恢复码**：`users.totp_recovery_codes` 列及 8 个恢复码仅 v2.12.0 支持；v2.11.0 不识别，回滚后须恢复升级前 TOTP 配置。
- **Passkey**。v6 把注册凭据存入 `passkey_credentials`。回到 v5 或更早版本时，使用匹配的升级前备份，并使用密码及适用的 TOTP 或恢复码登录。备份之后注册的 Passkey 会随数据库恢复丢失，重新升级后需重新注册。关闭 Passkey 只影响认证功能，数据库 schema 版本仍由迁移账本决定。
- **新表与新配置**：`flow_debug_sessions`（调试会话）、`account_cleanup_receipts`（账号清理回执）、调试/加群等新任务字段在 v2.11.0 中不存在；恢复旧任务配置或移除不兼容任务后再启动。
- **密钥一致性**：session string、账号 API Hash、AI key、全局设置与 TOTP 密文都依赖同一 `APP_SECRET_KEY` / `.app_secret_key`。备份、恢复与回滚必须保留原密钥，否则密文无法解密。

## 7. SQLite 与外部 PostgreSQL 的差异

- 两套后端使用同一个 `schema_version` 账本和同一套迁移函数；版本守卫同样生效。
- v5 迁移在 PostgreSQL 上会执行 `ALTER TABLE users ALTER COLUMN totp_secret TYPE TEXT`；SQLite 不强制长度，也不改列类型。回滚到 v2.11.0 时如果残留该结构，旧程序无法真正还原列类型。
- **应用卷/应用数据目录拷贝不包含外部 PostgreSQL**。使用 `APP_DATABASE_URL` 时，必须单独 `pg_dump` / 快照备份和恢复；只恢复 `data/` 会导致应用版本与数据库版本错配或读到未回滚的数据。
- PostgreSQL 17 的历史 v5 隔离核验覆盖了 v3 → v5、v2.11.0 拒绝 v5、备份恢复和账本改动后仍有新结构残留。v6 的单独核验使用 PostgreSQL 17.12 完成了 v5 → v6 迁移。

## 8. 隔离核验结果（2026-12-19）

### 交付程序 v6（`37e294e85f8d`）

| 场景 | SQLite（交付程序） | PostgreSQL 17.12（历史功能快照 `39cfb935`） |
|------|--------|-----------------|
| v3 → v6 | 通过，原有用户和合成数据可读，账本为 1–6 | 本轮未单独演练直升 |
| v5 → v6 及重复迁移 | 通过，表和账本齐全，重复迁移保留已有记录 | 通过，保留原用户令牌世代，重复迁移幂等 |
| 旧程序打开 v6 库 | v2.11.0 与历史 v5 程序均触发上文的版本守卫 | 同一版本守卫逻辑，未单独复跑 |
| 备份及恢复 | v5 SQLite 备份恢复后迁移到 v6，v6 备份恢复后保留已登记的 Passkey 凭据 | v6 备份恢复未单独演练 |

本轮使用交付程序复跑了 SQLite 迁移、备份恢复和版本守卫，并覆盖 Passkey 的 IDNA 配置及数据库异常回滚。PostgreSQL 列记录的是历史功能快照的实库验证范围。两个提交的数据库模型和迁移一致，本轮复测使用 SQLite。

### 历史 v5 核验

| 场景 | SQLite | PostgreSQL 17 |
|------|--------|----------------|
| 用 v2.11.0 建 v3 库并写入合成 fixture（用户、账号、队列、计划、flow run、标记文件） | 通过（`schema_version` = 1、2、3） | 通过（`schema_version` = 1、2、3） |
| 保留 pre-dev 备份并校验校验和/可恢复性 | 通过 | 通过（`pg_dump`） |
| 启动历史 v5 版本（禁用调度器及真实 Telegram 动作） | 自动迁到 v5，`flow_debug_sessions`、`totp_recovery_codes` 出现，旧数据保留 | 同左，`totp_secret` 变为 `text`，`totp_recovery_codes` 为 `text` |
| 历史 v5 版本再次启动 | 幂等，无新迁移日志，账本不变 | 幂等，无新迁移日志 |
| v2.11.0 对 v5 库启动 | 拒绝：`数据库 schema 版本 v5 高于当前程序支持的 v3，请升级程序版本后再启动`（uvicorn 退出码 3） | 同左 |
| 将 pre-dev 备份恢复到全新位置后启动 v2.11.0 | 启动成功，读回全部 fixture 与标记文件 | 启动成功，读回全部 fixture |
| 历史 v5 库删除账本 v4、v5 行后用 v2.11.0 启动 | 守卫放行，v5 数据和结构仍然残留 | 守卫放行，`flow_debug_sessions`、`account_cleanup_receipts`、`totp_recovery_codes` 与 `totp_secret` 类型均残留 |

上述核验使用源码快照与隔离数据库。GHCR 实际镜像的端到端升级、其他 PostgreSQL 版本、云快照以及在线 `.spbak` 恢复的完整 UI 流程仍需在对应部署环境验证。

## 相关文档

- [Docker 部署](../deploy/docker.md) — 镜像版本策略与升级维护
- [备份与恢复（WebDAV）](../guide/backup-webdav.md) — 完整归档、恢复步骤与 PostgreSQL 说明
- [运维手册](./ops.md) — 数据库变量、恢复与上线检查清单
- [认证说明](/auth.md) — TOTP 与 `APP_SECRET_KEY` 说明
