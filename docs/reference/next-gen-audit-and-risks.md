# TG-SignPulse 五轮深度审计发现与风险矩阵

> **基线提交**：`a390e697`（`dev` 分支，审计日期：2026-12-07）  
> **审计纪律**：全部结论均经本地源码逐行核实并附精确 `file:line` 证据；不因存在 ORM 模型而推定迁移完成，不遗漏既有修复的残余缺口。  
> **关联文档**：[现状与目标架构](./next-gen-architecture.md) · [基线测量、实施路线图与交付报告骨架](./next-gen-baseline-and-roadmap.md)

---

## 1. Audit 1 — 架构与依赖审计发现

### 1.1 超大模块（胖路由 / 胖服务）热点

| 类别 | 文件 | 实测行数 | 核心职责过载问题 |
|---|---|---:|---|
| 胖服务 | `backend/services/plugins.py` | 3,556 | 37 项插件领域操作、Pydantic Schema、市场下载、AST 审计、沙箱测试、KV 存储全堆单文件；直接导入 FastAPI `HTTPException` (`L23`) |
| 胖引擎 | `tg_signer/core/plugins.py` | 2,793 | `PluginRegistry`、`PluginContext`、权限归一化、市场包识别与动态加载耦合 |
| 胖引擎 | `tg_signer/ai_tools.py` | 2,510 | 视觉/文本识别、参数降级、多节点故障转移与业务提示词耦合，独立于 JEV 决策引擎 |
| 胖服务 | `backend/services/sign_tasks.py` | 2,137 | 虽已拆出 `sign_task_crud.py` / `sign_task_runner.py`（1,537 行），仍混杂列表缓存、墓碑镜像、活跃日志/状态、后台任务排空等职责 (`L102-L169`) |
| 胖路由 | `backend/api/routes/accounts.py` | 1,460 | 内联大量业务编排、限流 key 组装 (`L78-L98`) 与同步批量巡检 (`L579-L654`) |
| 胖路由 | `backend/api/routes/ops.py` | 1,435 | 路由层直接持 `FileLock`、解压归档、`dispose()` DB 引擎、编排全系统启停 (`L174-L255`, `L987-L1112`)、直接 `object_session(current_user).close()` (`L77-L81`) |
| 胖路由 | `backend/api/routes/sign_tasks_v2.py` | 1,324 | 路由内直接维护 WebSocket 日志流消费/去重/合并状态机 (`L1217-L1324`) |

### 1.2 反向依赖、跨模块穿透与生命周期遗漏

1. **反向导入路由层**：
   - `backend/main.py:L265` 中间件反向导入 `backend.api.routes.ops`（`restore_in_progress`, `track_restore_request`）。
   - `backend/main.py:L463` 启动逻辑反向导入路由层私有函数 `backend.api.routes.plugins._get_disabled_plugins`。
2. **跨模块直接读写私有成员**：
   - `backend/api/routes/ops.py:L155-L172, L280-L294` 直接清空 `_global_settings_cache()`、改写 `telegram_service._accounts_cache = None`、`semantic._generation = -1`、`sign_task_service._draining = False`，直接遍历 APScheduler `_executors`/`_pending_futures` 与 `tg_signer.core.client._CLIENT_INSTANCES`。
   - `backend/services/keyword_monitor/runtime.py:L123-L145` 直接读取 `_CLIENT_INSTANCES` 并检查私有属性 `_tg_signpulse_no_updates`。
   - `backend/services/sign_task_runner.py:L113, L147, L237, L282, L579` 跨文件直接访问 `SignTaskService` 私有属性（`_active_logs`、`_account_last_run_end` 等）。
3. **优雅关闭资源遗漏**：
   - `backend/main.py:L697-L765` 的 `on_shutdown()` **未关闭 `SemanticRuntime`**（`backend/services/semantic/runtime.py:L226-L239` 仅在备份恢复时关闭），也**未关闭 `tg_signer/core/monitor.py:L50-L59` 的 `_monitor_http_client`**。
   - `backend/services/semantic/runtime.py:L151-L154` 的 `is_current()` 每次直接 `SignTaskService()` 新建实例而非复用单例。
4. **`UserSigner` Mixin 隐式契约**：
   - `UserSigner` 组合 4 个 Mixin + `BaseUserWorker`（`tg_signer/core/runtime.py:L507-L517`），跨 Mixin 大量依赖无类型声明的动态属性（`_event_bus`、`_event_publish_tasks`、`account_unavailable_alert_handler`、`_skip_peer_warmup`）及 `UserSignerWorkerContext(extra="allow")` 自由写入（`signer_runner.py:L115, L1415, L1454-L1461`）。
5. **模块级全局单例与延迟导入热点**：
   - 全仓存在 12+ 处进程级可变全局单例（含 `tg_signer/core/client.py:L143` 模块 import 期创建的 `asyncio.Semaphore(50)`、`backend/api/routes/user.py:L47` 路由层 `_pending_totp_secrets`、`backend/scheduler/__init__.py:L15-L20` 内存调度状态）。
   - `main.py`、`scheduler/__init__.py`、`sign_task_runner.py`、`account_lifecycle.py` 普遍依赖函数内延迟 `import` 规避循环依赖。

---

## 2. Audit 2 — 状态与持久化审计发现

### 2.1 全量数据资产的真实权威来源（Source of Truth）

| 数据类别 | 真实权威来源 | 存储形态 | 关键一致性/安全备注 | 源码证据 |
|---|---|---|---|---|
| 用户与登录日志 | `<data_dir>/db.sqlite` (`users`, `login_logs`) | SQLite ORM | 已入主库；密钥 `.app_secret_key` 0600 落盘 | `backend/models/user.py:L9-18` |
| 通配符删除墓碑 | `<data_dir>/db.sqlite` (`wildcard_tombstones`) | SQLite ORM + 内存镜像 | 唯一已在生产启用的新 ORM 表 | `backend/models/wildcard_tombstone.py:L8-25`, `sign_tasks.py:L642-800` |
| 账号与凭据/代理/设备 | `<session_dir>/accounts.json` + `<acc>.session` | JSON + Pyrogram SQLite | **ORM `Account` 表生产未启用**；`accounts.json` 写路径存在 Lost Update 竞态 | `backend/utils/tg_session.py:L77-250, L612-686` |
| 任务定义 | `<workdir>/signs/<acc>/<task>/config.json` | JSON 文件 | **ORM `SignTaskModel` 生产未启用**；30s `TTLCache` | `backend/services/sign_tasks.py:L1291-1323`, `sign_task_crud.py:L477-516` |
| 任务模板 / 数据字典 | `task_templates.json` / `data_dicts/*.json` | JSON 文件 | 模板修改逐文件扇出；字典 `_stats.json` 5s 节流、内置游标纯内存 | `sign_task_templates.py:L145-221`, `data_dict.py:L19-43` |
| 任务计划时间与补偿 | 静态：`config.json`；动态：APScheduler 内存 | JSON + **纯内存** | `_RANGE_COMPENSATION_RUNS` / `_ADAPTIVE_NEXT_RUNS` 重启丢失 | `backend/scheduler/__init__.py:L15-20` |
| 历史明细与索引 | `history/<acc>__<task>.json` + `_recent_index.jsonl` + `config.json(last_run)` | JSON + JSONL（双写） | **ORM `SignTaskHistoryModel` 生产未启用**；明细与索引非原子写 | `sign_task_history_store.py:L198-229` |
| 运行工件 | `run_artifacts/<run_id>.json` | JSON 文件 | 脱敏后落盘，按 mtime 滚动清理 | `backend/services/run_artifacts.py:L39-85` |
| 关键词监听游标/命中 | `keyword_monitor/{seen.json, rule_state.json, hits.jsonl}` | JSON / JSONL + 内存 | `seen.json` 30s 节流落盘（崩溃最多丢 30s 游标）；`hits.jsonl` 全量常驻内存 | `keyword_monitor/runtime.py:L254-257`, `hits.py:L25-35` |
| JEV 配置/记录/熔断 | `.jev_config.json` + `semantic/records.json` + 内存熔断 | JSON + **纯内存** | **`SemanticStore` 多处纯读接口误走 `_mutate()` 触发全量 `fsync` 写盘** | `backend/services/semantic/store.py:L33-57, L90-117` |
| 通知出站队列 | `<workdir>/notification_outbox.db` | **独立 SQLite** | WAL + `BEGIN IMMEDIATE`，仅存元数据与 `payload_hash` | `backend/services/notification_outbox.py:L205-298` |
| 插件 KV 与启停 | `plugin_storage.db` + `.global_settings.json` | **独立 SQLite** + JSON | 运行指标纯内存 | `tg_signer/core/plugin_storage.py:L176-202` |
| 全局设置 / AI / TG API | `.global_settings.json` / `.openai_config.json` / `.telegram_api.json` | JSON 文件 | AI/JEV key 加密；**全局设置内密钥与 `.telegram_api.json` 全明文** | `backend/services/config_mixins.py:L1583-1940` |

### 2.2 数据库迁移与 PostgreSQL 真实完成度

1. **ORM 迁移实际仅完成 3/8**：`backend/models/` 虽已定义 `SignTaskModel`、`SignTaskHistoryModel`、`StorageMigrationRunModel`、`StorageMigrationItemModel`、`Account`（`backend/models/sign_task.py:L19-81`、`account.py:L9-24`），但生产代码完全未启用，仅由离线脚本 `tools/migrate_json_to_orm.py` 与单测引用。
2. **两套割裂的 Revision/CAS 体系**：ORM 侧 `cas_update_sign_task()`（整型 `revision`）未接入生产；生产侧实际使用 `tg_signer/semantic/models.py:L96-106` 的 `config_revision`（SHA-256）+ 进程内 `path_write_lock`。
3. **离线迁移脚本字段错配 Bug**：`tools/migrate_json_to_orm.py:L60-62` 读取 `is_wildcard`/`cron`/`random_window`，但生产 `config.json` 实际落盘字段为 `account_names`（含 `"*"`）、`sign_at`、`range_start`/`range_end`、`random_seconds`（`sign_task_config_build.py:L216-245`），直接运行会导致索引列失真。
4. **PostgreSQL 支持为半成品**：
   - `backend/core/database.py:L34-55` 对 `+asyncpg` 仅做 `importlib` 检查，随即把 URL 交给**同步 `create_engine()`**，传入 `postgresql+asyncpg://` 将直接崩溃。
   - 当前默认虚拟环境未安装 `psycopg`/`psycopg2-binary`/`asyncpg`；全仓**零真实 PostgreSQL 集成测试**。
   - 迁移账本仅停留在 `SCHEMA_VERSION = 1`（`database.py:L18, L72-147`）；即使切到 PG，任务/历史/账号/插件 KV/通知 Outbox/Session 仍全部留在本地文件与独立 SQLite。

### 2.3 凭据安全与脱敏、备份恢复风险

1. **明文高敏凭据落盘**：`.global_settings.json` 明文保存 `telegram_bot_token`、`webdav_password`、`global_proxy` 及企微/飞书/钉钉/Discord/ServerChan/Bark/Custom Webhook URL；`.telegram_api.json` 明文保存全局 `api_id`/`api_hash`（`backend/services/config_mixins.py:L1583-1940`）。
2. **全量配置导出脱敏遗漏**：`export_all_configs()`（`config_mixins.py:L857-866`）导出 `"telegram"` 块，但 `_SECRET_FIELD_NAMES`（`L589-597`）**未包含 `api_hash`**，导致自定义全局 `api_hash` 以明文导出。
3. **`.spbak` 备份与恢复局限**：整包读入内存加密存在 `MAX_ENCRYPT_INPUT_BYTES = 100MB` 硬上限（`backup_crypto.py:L25`）；`.app_secret_key` 不在归档内，跨机恢复未同步密钥会导致已加密字段全部不可解密；外部路径与 PG 库不会被归档（`backup_manifest.py:L123-134`）。

### 2.4 提交 `53459ce2`（5 项架构修复）复核与残余缺口

下表记录审计时点。Batch 2b 已实现克隆的通知渠道、模板 ID 和指标规则透传。Batch 8 补齐启停扇出，并增加克隆的 HTTP 回归。

| 修复项 | 已解决部分 | 残余缺口（源码证据） |
|---|---|---|
| 1. 启停 500 | `PATCH /toggle-enabled` 先解析真实账号不再 500 | 仅翻转 `first_real_account` 单副本，**未扇出**同 `task_group_id` 兄弟账号，与批量启停语义不一致（`sign_tasks_v2.py:L641-662` vs `batch.py:L130-159`） |
| 2. 白名单字段 | `notify_channel_ids` / `metric_rules` 纳入读写白名单 | `clone_task`（`sign_task_crud.py:L587-617`）仍漏传 `notify_channel_ids`、`template_id`、`metric_rules` |
| 3. 历史索引锁 | 索引读写/重建统一持 `path_write_lock` 且无反向死锁 | 进程内锁无跨进程保护；`record_run` 写明细与写索引分两步且索引失败被吞（`sign_task_history_store.py:L199-227`） |
| 4. `last_run` 锁 | 写入与清理均持 `path_write_lock` | `rename_account_references`（`sign_task_crud.py:L982-1011`）改写 `config.json` **未持锁** |
| 5. 通配剥离锁 | `_strip_wildcard_marker` 持同一路径锁 | `delete_task` 跨目录删除 + DB 写墓碑 + 剥离兄弟配置无事务保护，崩溃后可能复活已删任务（`sign_task_crud.py:L1177-1208`） |

---

## 3. Audit 3 — 运行时与并发审计发现

### 3.1 致命与高危运行时缺陷

1. **R-1 [Critical] 链式任务清理必抛 `TypeError` 且句柄泄漏**：
   - `backend/services/sign_task_runner.py:L1119-L1126` 使用裸 `asyncio.create_task(_run_chained_wrapper())`，其 `finally` 调用 `svc._unregister_background_run(chain_key)` **缺少第二个必填参数 `task`**（定义于 `sign_tasks.py:L1844-L1852`），每次链式任务结束必抛 `TypeError` 并导致 `_background_run_tasks` 永久泄漏。
   - 另 `sign_task_runner.py:L1336-L1340` 直接 `pop(task_key, None)` 未校验任务对象身份，并发重入可能误删新运行的取消句柄。
2. **R-2 [Critical] `normal_run` 绕过引用计数且 `only_once=True` 无限重试**：
   - `tg_signer/core/signer_runner.py:L1158-L1215` 直接调用 `self.app.start()/stop()` 绕过 `Client.__aenter__/__aexit__` 的 `_CLIENT_REFS` 与锁；且 `except (OSError, errors.Unauthorized)` 后直接 `await asyncio.sleep(30); continue`，**未判断 `only_once`**，遇到连接错误或会话失效会无限循环直至 `task_timeout` 强杀。
3. **R-3 [High] 外部副作用崩溃窗口与回执漏标**：
   - `OperationReceipt`（`tg_signer/core/operation_receipts.py:L16-36`）仅驻留内存，直到整任务结束的 `_runner_record_artifact` 才落盘；`ExecutionGraph.resume_from_node_id`（`flow_engine.py:L209`）无节点级持久化 Checkpoint。外部发包后、产物落盘前崩溃，重启补跑会整任务重放。
   - 当内联按钮无 `callback_data` 回退调用 `click_inline_button_unified`（`tg_signer/core/telegram_actions.py:L33-81`、`signer_actions.py:L116-119`）时，**未调用 `mark_operation_attempted()`**，存在漏标。
4. **R-4 [High] 双 MTProto 连接争抢与孤儿连接**：
   - 文件会话模式下，`keyword_monitor`（`in_memory=False`，`keyword_monitor/runtime.py:L1102-1158`）与 `sign_task_runner`（`in_memory=True`，`sign_task_runner.py:L356-366`）并发对同一账号建立两套独立 MTProto 连接共用同一 `auth_key`，存在 `AUTH_KEY_DUPLICATED` 与 updates 分流丢消息风险。
   - `check_account_status`（`backend/services/telegram/accounts.py:L839-845`）直接 `connect()` + `get_me()` 不递增 `_CLIENT_REFS` 也不释放，产生孤儿长连接。
   - `keyword_monitor/runtime.py:L1130-1147` 重建监听时调用 `close_client_by_name`，后者等锁 5s 超时后会强制清零 `_CLIENT_REFS` 并关闭连接（`client.py:L965-987`），可能打断在途任务。
5. **R-5 [High] 五层重试乘法放大与 FloodWait 截断**：
   - SDK Invoke Patch → `call_with_retry(4)` → PulseFlow Node / Keyword Retry → `SignerRunner` flow attempts / `normal_run while-True` → Backend Runner SQLite lock retry 形成五层叠加。
   - `_patched_invoke`（`tg_signer/core/client.py:L168-212`）将 `GetChannelDifference` 的 FloodWait 强行截断为 `min(e.value, 3.0)`，且重试耗尽后伪造空更新（`ChannelDifferenceEmpty`/`DifferenceEmpty`）**静默丢消息**。
   - `call_with_retry`（`tg_signer/compat.py:L429-468`）内部静默等待 `<=300s` 的 FloodWait 不上报 `FloodBackoffManager`；且 `FloodBackoffManager` 纯内存存储重启清零。

### 3.2 调度、事件循环与内存隐患

- **R-6 [Medium] 调度状态纯内存与跨午夜/时区边界**：
  - `_RANGE_COMPENSATION_RUNS`、`_ADAPTIVE_NEXT_RUNS` 与 `range-oneshot-*` 纯内存存储，窗口内重启必然重新随机（`backend/scheduler/__init__.py:L16-21, L269-276, L890-901`）。
  - 跨午夜任务（如 `22:00–06:00`）补偿窗口按 `[start_dt, end_dt)`，但 `task_succeeded_today` 与 `_daily_terminal_failure_recorded` 按自然日 `date()` 判断（`sign_task_daily.py:L23-86`、`scheduler/__init__.py:L179`），存在跨日误跳过/误补偿。
  - 运行时修改系统时区时 `scheduler.timezone` 不变但新 `CronTrigger` 用新时区，导致时区分裂（`scheduler/__init__.py:L101, L774-783`）。
- **R-7 [Medium] 事件循环同步阻塞**：
  - 全量同步 SQLAlchemy 引擎在 `async def` 路由中直接执行同步 SQLite 查询（`database.py:L50-73`）。
  - SSE 兜底扫描（`events.py:L130, L156-163`）、`sync_jobs()` 磁盘扫盘（`scheduler/__init__.py:L798-801`）、`_job_maintenance()` 清理磁盘（`L595-602`）、`Client.save_session_string` 同步 `os.fsync`（`client.py:L672-693`）、`device_keepalive` 扫盘（`device_keepalive.py:L178-184`）均直接在事件循环线程执行。
- **后台任务与内存增长**：
  - `background_job.py:L311` 裸 `asyncio.create_task` 与 `async_utils.py:L69-74` 延迟清理任务未纳入 `on_shutdown` 统一监督。
  - `KeywordMonitorService` 的 `_task_logs` / `_task_status` / `_seen*` 字典无 key 级驱逐上限（`keyword_monitor/runtime.py:L80-88`）；`_CLIENT_ASYNC_LOCKS` 按 key 永不驱逐（`client.py:L381, L664-666`）；`sign_history_events` 无全局最大 SSE 订阅者上限。

### 3.3 SDK Monkey Patch 完整评估

| # | 目标 | 位置 | 副作用 | 必要性 | 后续处置建议（Batch 4） |
|---|---|---|---|---|---|
| 1 | `sqlite3.connect`（双层！） | `backend/main.py:L20-33` + `tg_signer/core/client.py:L56-69` | **高**：全局劫持标准库影响所有模块 | **低** | 收敛移除，改为各 SQLite 连接显式传参 |
| 2 | `SQLiteStorage.open` | `tg_signer/core/client.py:L82-139` | **中**：同步 SQLite I/O 阻塞事件循环 | **高**（防 kurigram `VACUUM` 独占锁） | 收敛至 `KurigramAdapter` 并卸载至有界线程池 |
| 3 | `BaseClient.invoke` | `tg_signer/core/client.py:L142-216` | **高**：跨 loop Semaphore、截断 FloodWait、伪造空更新丢消息 | **中**（背压有价值，吞错危险） | 重构入 `RateLimitManager` + `KurigramAdapter`，严禁伪造空更新与截断 FloodWait |
| 4 | `Session.START_TIMEOUT` | `tg_signer/core/client.py:L224` | 极低 | 低-中 | 收敛入 `KurigramAdapter` 显式配置 |
| 5 | 媒体/头像解析补丁 | `tg_signer/compat.py:L473-593, L763-766` | 低 | **中-高**（防新协议崩溃） | 保留并收敛至 `KurigramAdapter` + 回归测试 |

---

## 4. 统一风险矩阵

| ID | 级别 | 领域 | 风险描述 | 源码证据 | 缓解策略 | 归属 Batch |
|---|---|---|---|---|---|---|
| **RISK-01** | **Critical** | 运行时 | 链式任务清理少传 `task` 必抛 `TypeError` 并泄漏后台任务句柄 | `sign_task_runner.py:L1119-1126` | 统一由 `TaskSupervisor` 托管并修复取消句柄注销签名 | **Batch 1** |
| **RISK-02** | **Critical** | 运行时 | `normal_run` 绕过引用计数且 `only_once=True` 捕获 `(OSError, Unauthorized)` 无限循环 | `signer_runner.py:L1158-1215` | 接入 `AccountActor` / `Client` 生命周期与统一错误分类，终止 `only_once` 无限重试 | **Batch 1 / 4** |
| **RISK-03** | **High** | 副作用安全 | Operation Receipt 纯内存、无 Checkpoint 落盘、`click_inline_button_unified` 漏标，崩溃窗口导致重复外部操作 | `operation_receipts.py:L16-36`, `telegram_actions.py:L33-81` | 持久化 Operation Intent/Receipt + 节点 Checkpoint + `UNCERTAIN` 状态防重放 | **Batch 3** |
| **RISK-04** | **High** | Telegram 网关 | 文件模式下监听与签到同账号双 MTProto 连接共用 `auth_key`；`check_account_status` 泄露孤儿连接 | `keyword_monitor/runtime.py:L1102-1158`, `accounts.py:L839-845` | 建立 `TelegramGateway` + `AccountActor` 单账号会话所有权与引用计数延迟回收 | **Batch 4** |
| **RISK-05** | **High** | 限流与重试 | 五层重试乘法放大；`_patched_invoke` 截断 FloodWait 并伪造空更新静默丢消息 | `client.py:L168-212`, `compat.py:L429-468` | 集中式 `ErrorClassifier` + `RateLimitManager`，严格遵守 FloodWait，移除伪造空响应 | **Batch 1 / 4** |
| **RISK-06** | **High** | 数据一致性 | `accounts.json` 写前读缓存无锁就地修改导致 Lost Update；`rename_account_references` 无锁改写 `config.json` | `tg_session.py:L198-250, L612-686`, `sign_task_crud.py:L982-1011` | 统一 Repository + `UnitOfWork` 事务落库，过渡期补全文件写锁 | **Batch 2** |
| **RISK-07** | **High** | 安全/凭据 | `.global_settings.json` 与 `.telegram_api.json` 明文存高敏密钥；全量导出 `_SECRET_FIELD_NAMES` 漏 `api_hash` | `config_mixins.py:L589-597, L1583-1940` | `CredentialRepository` 统一加密存储与脱敏出口，补齐 `api_hash` 脱敏 | **Batch 2** |
| **RISK-08** | **High** | 数据迁移 | ORM 模型仅启用 3/8；`migrate_json_to_orm.py` 字段映射错配；PG `+asyncpg` 同步引擎崩溃且无测试 | `models/sign_task.py`, `database.py:L34-55`, `migrate_json_to_orm.py:L60-62` | 实施 9 阶段版本化迁移（Preflight→Rollback），修正字段映射与 PG 同步/异步驱动及集成测试 | **Batch 2** |
| **RISK-09** | **Medium** | 性能/I/O | `SemanticStore` 纯读接口走 `_mutate()` 触发全量 `fsync`；200 任务冷扫盘 P95 达 102.9ms；事件循环存在多处同步 I/O | `semantic/store.py:L90-117`, `events.py:L130`, `scheduler/__init__.py:L798` | 读写分离 + 统一 DB 索引分页查询 + 同步 I/O 卸载有界线程池 | **Batch 2 / 9** |
| **RISK-10** | **Medium** | 调度语义 | 随机窗口计划纯内存重启重新随机；跨午夜去重自然日口径冲突；运行时切换时区分裂 | `scheduler/__init__.py:L16-21, L774-783`, `sign_task_daily.py:L23-86` | 持久化计划时间 + 持久化执行队列 + `Trigger Idempotency Key` + 窗口口径统一 | **Batch 5** |
| **RISK-11** | **Medium** | 模块耦合 | `plugins.py`(3556 行)、`ops.py`(1435 行) 胖模块与反向导入/私有属性穿透；`on_shutdown` 未关闭 `SemanticRuntime` 与 `_monitor_http_client` | `main.py:L265, L463, L697-765`, `ops.py:L155-294` | `RuntimeLifecycle` 统一资源注册释放 + 按领域拆分 Application Service / Use Case | **Batch 1 / 8** |
| **RISK-12** | **Medium** | 功能一致性 | `toggle-enabled` 未扇出兄弟副本；`clone_task` 漏传 `notify_channel_ids`/`template_id`/`metric_rules`；`delete_task` 跨目录与墓碑表非原子 | `sign_tasks_v2.py:L641-662`, `sign_task_crud.py:L587-617, L1177-1208` | 在 `TaskRepository` + `UnitOfWork` 下统一单任务与共享任务组操作语义 | **Batch 2 / 8** |
| **RISK-13** | **Low-Med** | 备份与运维 | `.spbak` 整包内存加密受 100MB 硬上限；`APP_SECRET_KEY` 未提示/校验跨机恢复一致性 | `backup_crypto.py:L25`, `backup_manifest.py:L123-134` | 流式分块加密 + 恢复前密钥指纹预检 + 升级文档指引 | **Batch 10** |
