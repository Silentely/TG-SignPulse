# TG-SignPulse 下一代运行时架构：现状、目标架构与外部参考

> **基线提交**：`a390e697`（`dev` 分支，审计日期：2026-12-07）  
> **阶段**：Batch 0 — Deep Audit & Baseline（纯审计与设计文档，本批次不引入代码重构）  
> **关联文档**：[五轮深度审计与风险矩阵](./next-gen-audit-and-risks.md) · [基线测量、实施路线图与交付报告骨架](./next-gen-baseline-and-roadmap.md)

---

## 1. 演进目标与全局约束

TG-SignPulse 已从传统 Telegram 自动签到工具演进为具备多账号管理、任务编排、实时监听、PulseFlow 工作流、JEV 语义决策、AI 视觉/文本验证、插件扩展、ChatOps、通知矩阵和备份恢复的综合自动化平台。本轮架构演进的目标是在**保留全部既有业务能力、兼容既有持久化目录与单容器部署模式**的前提下，渐进演进为：

> **A lightweight, reliable, extensible and event-driven Telegram Automation Platform.**

### 核心非谈判约束

1. **功能完整性**：完整保留所有已实现的账号、任务、监听、PulseFlow v4、JEV/AI、插件、ChatOps、通知、WebDAV/加密备份、API/CLI/Web UI/PWA 与安全认证机制；不得通过删功能、降测试门槛或改断言掩盖回归。
2. **默认轻量单容器部署**：继续以 **Python + FastAPI + SQLAlchemy + SQLite (WAL) + APScheduler + Kurigram + Vue 3 + Docker 单容器** 为默认生产模式；不强制引入 Redis、Celery、Kafka、RabbitMQ、Temporal Server 或强制 PostgreSQL。
3. **平滑升级与可回滚**：保留 `/data` 持久化目录、旧配置版本（`SignConfigV1/V2/V3` 与面板 `_version: 4`）、旧版 `.spbak`/`.tar.gz` 备份恢复及 `PULSEFLOW_ENGINE_OVERRIDE=classic` 紧急回滚边界；不直接删除旧 JSON 配置和历史文件。
4. **复用优先**：优先复用并整合既有成熟模块（如 `SignTaskModel`/`SignTaskHistoryModel`/`StorageMigration*`、`cas_update_sign_task()`、`WildcardTombstoneModel`、`PulseFlowEngine`、`TelegramEventBus`、`PluginProcessHost`、提交 `53459ce2` 合入的 5 项并发/字段修复）。

---

## 2. 现有架构现状与代码规模

### 2.1 仓库代码规模（`a390e697` 实测）

| 目录 | 文件数 | 代码行数 | 主要职责 |
|---|---:|---:|---|
| `backend/` | 142 (`.py`) | 50,421 | FastAPI 路由（14 组）、业务服务、APScheduler 调度、ORM 模型、安全与运维 |
| `tg_signer/` | 68 (`.py`) | 29,515 | Telegram 客户端封装、UserSigner Mixin、PulseFlow v4、JEV 语义、AI 工具、插件宿主、CLI |
| `frontend/src/` | 295 (`.vue/.ts/.js/.css`) | 67,684 | Vue 3 + Pinia + Tailwind CSS 4 + vue-i18n + PWA 管理面板 |
| `plugins/` | 6 (`.py`) | 851 | 内置官方动作插件 |
| `community_plugins/` | 10 (`.py`) | 1,476 | 社区插件市场目录（受独立门禁控制，安装后加载） |
| `tests/` | 291 (`.py`) | 80,129 | 后端与引擎自动化测试（当前 3,608 通过，总覆盖率 75.59%） |

### 2.2 当前分层与主要结构特征

- **表现层**：Vue 3 SPA（由 FastAPI 托管 `/web` 静态产物，`backend/main.py:L355-L434`）+ Click CLI（`tg_signer/cli/signer.py`、`tg_signer/cli/monitor.py`）+ Telegram ChatOps Bot（`backend/services/chatops_bot.py`）。
- **API 路由层**：`backend/api/routes/__init__.py:L20-L42` 挂载 14 个路由模块至 `/api`；旧 `/api/tasks` 已彻底移除。路由层存在明显的“胖路由”聚集（如 `ops.py` 1,435 行、`accounts.py` 1,460 行、`sign_tasks_v2.py` 1,324 行）。
- **业务服务层**：以进程内全局单例服务为主（`SignTaskService` 2,137 行 + `sign_task_runner.py` 1,537 行 + `sign_task_crud.py`、`PluginService` 3,556 行、`KeywordMonitorService`、`TelegramService`、`SemanticRuntime`）。
- **调度层**：`AsyncIOScheduler`（纯内存 JobStore）+ `filelock` 单主实例锁（`backend/scheduler/instance_lock.py`），重启时扫描磁盘重建 Job，附带启动延迟 10s 补跑与内存态时间段补偿。
- **执行引擎层**：`BackendUserSigner(UserSigner)` 继承 4 个 Mixin + `BaseUserWorker`（`tg_signer/core/runtime.py:L507-L517`）；已单轨切流至 PulseFlow v4（`ExecutionGraph.compile()` → `PulseFlowEngine` → `TelegramNodeExecutor` → `TelegramEventBus`），并保留受控的 `PULSEFLOW_ENGINE_OVERRIDE=classic` 紧急回滚闸门。
- **持久化层**：高度碎片化的混合存储——业务主数据（账号、任务、历史、监听游标、全局设置、JEV 记录）以 JSON/JSONL 文件为主；SQLite 分散为 4 类独立库（`db.sqlite`、`plugin_storage.db`、`notification_outbox.db`、`*.session`）；`backend/models/` 已定义 8 个 ORM 模型但生产仅启用 3 个（`User`、`LoginLog`、`WildcardTombstoneModel`）。

---

## 3. 完整功能基线清单

改造前后必须 100% 保持以下已核实业务功能（源码验证于 `a390e697`）：

### 3.1 Web API 与核心业务域（`backend/api/routes/__init__.py:L20-L42`）

| 路由前缀 | 模块 | 已核实核心功能 |
|---|---|---|
| `/api/auth` | `auth.py` | 管理员登录、限流、登录审计日志、TOTP 二次验证、密码重置 TOTP |
| `/api/user` | `user.py` | 修改密码/用户名、TOTP 启停与二维码、`token_epoch` 令牌吊销 |
| `/api/accounts` | `accounts.py` | 多账号列表/标签/代理/设备画像 CRUD、手机号验证码/QR 扫码/Session 导入导出、同步与异步状态巡检、活跃设备踢出/重置、官方消息、头像缓存、账号日志、对话/话题发现 |
| `/api/sign-tasks` | `sign_tasks_v2.py` | 单账号/多账号共享/通配符（`*`）签到任务 CRUD、启停、立即执行/取消、活跃状态、历史与日历视图、PulseFlow 编译校验与 Mermaid 预览、WebSocket 实时执行日志 |
| `/api/task-templates` | `task_templates.py` | 任务模板 CRUD、独立复制、引用任务查询、保存同步公共字段至引用任务 |
| `/api/batch` | `batch.py` | `POST /sign-tasks` 批量 `enable` / `disable` / `delete` / `run` |
| `/api/logs` | `logs.py` | 登录审计日志、任务历史查询/详情/清理、运行工件 `/artifacts/{run_id}`、离线回放 `POST /replay` |
| `/api/events` | `events.py` | 一次性流票据 `POST /ticket`、签到历史实时 SSE 推送流 |
| `/api/keyword-hits` | `keyword_hits.py` | 关键词监听命中列表、按任务/账号/会话分组、UTF-8 BOM CSV 导出、清空 |
| `/api/plugins` | `plugins.py` | 插件列表/重载/启停/批量启停、社区插件门禁开关、在线编辑/语法检查/格式化/AST 审计、沙箱测试、KV 存储管理、插件市场安装与导入导出、诊断指标 |
| `/api/data-dict` & `/api/data-dict-presets` | `data_dict.py` | 模板变量素材字典 CRUD、内置预设引用、随机/轮询采样、使用统计 |
| `/api/semantic` | `semantic.py` | JEV SystemOne 配置、连接测试（含 SSRF 防护）、三态熔断统计、观测记录与规则自愈建议 |
| `/api/config` | `config.py` | 全局设置、AI 主/备节点配置、Telegram API 凭据、单任务与全量配置导入导出 |
| `/api/ops` | `ops.py` | 权威调度预览、加密备份 `.spbak`/`.tar.gz` 导出与 503 维护门禁在线热恢复、WebDAV 自动备份、进程内存统计、运维诊断 Runbook、版本/运行时状态 |
| 根探针 | `backend/main.py` | `/health`、`/healthz`、`/readyz`（含主备角色与子系统健康度） |

### 3.2 自动化引擎、CLI 与前端视图基线

- **PulseFlow v4 引擎**（`tg_signer/core/flow_*`）：支持 `ACTION`、`WAIT_EVENT`、`CONDITION`、`EXTRACTOR`、`DELAY`、`SUBFLOW`、`PARALLEL` 7 类节点、四级作用域变量、消息水位线与编辑修订去重、话题（`message_thread_id`）隔离、操作回执防重放、关键词重试、语义决策（`observe`/`assist`）、Classic 回滚边界保护。
- **动作类型**：发文本、发骰子、按文字点按钮（Inline/Reply）、AI 识图选按钮/回复、计算题点按钮/回复、关键词监听、自定义插件动作（动作类型 `99`，独立子进程 IPC 隔离与权限 grants）。
- **常驻后台能力**：固定 Cron / 随机时间段 / 监听三模式调度、启动补跑、当日去重、自适应冷却重排、任务链（`next_task_on_success`）、每日维护与设备保活、FloodWait 账号级退避、多渠道通知矩阵与 `notification_outbox`、ChatOps Bot（`/status`/`/tasks`/`/run`/`/cooldown`/`/help`）、内存巡检与自动 GC。
- **CLI**（`tg_signer/cli/`）：`tg-signer` 主命令组与 `tg-signer monitor` 子命令组。
- **前端 Vue 3 SPA**（`frontend/src/router/index.ts:L6-L43`）：`/login`、`/dashboard`、`/accounts`、`/tasks`、`/plugins`、`/logs`、`/settings`、404 兜底及 PWA 支持。

### 3.3 既有能力与近期修复复用清单

- **提交 `53459ce2` 合入的 5 项修复**（Batch 0 已逐行核实，后续批次直接保留并补齐残余缺口）：
  1. `PATCH /toggle-enabled` 空/通配账号解析（避免 500；残余：需补齐兄弟副本扇出一致性）。
  2. `notify_channel_ids` 与 `metric_rules` 白名单透传（残余：`clone_task` 补齐透传）。
  3. 历史索引操作统一持 `path_write_lock` 且避免反向锁死锁（残余：迁移至 DB 事务解决跨进程与索引/明细原子性）。
  4. `last_run` 读-改-写纳入路径锁（残余：`rename_account_references` 补锁，最终消除双写）。
  5. `_strip_wildcard_marker` 持同一路径锁（残余：删除任务跨目录与墓碑表需纳入统一事务）。
- **已有两轮对标调研报告**（`/tmp/tg-signpulse-benchmark.md`、`/tmp/tg-signpulse-benchmark-2.md`）：其中固定任务启动补跑、非手动当日去重、任务级通知渠道、模板实体与引用同步、回复数值抽取、签到日历与可视化排程均已落入当前 `a390e697` 代码库，后续演进不得回退这些能力。

---

## 4. 目标架构（Modular Monolith + Event-Driven Runtime + Ports & Adapters）

### 4.1 逻辑分层架构

```mermaid
flowchart TD
    subgraph Presentation["Presentation Layer"]
        WebUI["Vue 3 SPA / PWA"]
        REST["REST API & SSE / WS"]
        CLI["Click CLI"]
        ChatOps["Telegram ChatOps Bot"]
    end

    subgraph Application["Application Layer"]
        UseCases["Commands / Queries / Application Services"]
    end

    subgraph Domain["Domain Modules"]
        ModAcc["Accounts"]
        ModTask["Tasks & Templates"]
        ModExec["Executions"]
        ModMon["Monitoring"]
        ModNotify["Notifications & Integrations"]
        ModSys["System & Backup"]
    end

    subgraph Runtime["Automation Runtime"]
        Supervisor["RuntimeLifecycle & TaskSupervisor"]
        Trigger["Trigger Manager (APScheduler)"]
        Queue["Persistent Execution Queue (SQLite / PG)"]
        RunMgr["RunManager & State Machine"]
        PulseFlow["Durable PulseFlow Engine & Checkpoint"]
    end

    subgraph Gateway["Unified Telegram Gateway"]
        Actor["Account Actor (Single Ownership)"]
        SessionMgr["Session & Connection Manager"]
        Dispatcher["Update Dispatcher"]
        RateLimit["FloodWait & RateLimit Manager"]
        Adapter["Kurigram SDK Adapter"]
    end

    subgraph Extension["Decision & Extension Layer"]
        Decision["DecisionEngine (L0 Rules / L1 JEV / L2 LLM / L3 Stop)"]
        Plugins["Standardized Plugin Registry & Isolated Workers"]
    end

    subgraph Infra["Infrastructure Layer"]
        Repo["Repositories & UnitOfWork"]
        DB["SQLite WAL (Default) / PostgreSQL (Optional)"]
        Secrets["Secrets / Fernet Encryption"]
        Outbox["Transactional Outbox & Event Bus"]
        Obs["Runtime Diagnostics & Structured Logging"]
    end

    Presentation --> Application
    Application --> Domain
    Application --> Runtime
    Domain --> Repo
    Runtime --> Gateway
    Runtime --> Extension
    Runtime --> Repo
    Runtime --> Outbox
    Gateway --> Adapter
    Repo --> DB
    Infra --> Secrets
    Infra --> Obs
```

### 4.2 目标执行链路（调度解耦 + 持久化队列 + 副作用保护）

```mermaid
flowchart LR
    Trigger["Trigger (Cron / Range / Manual / Monitor / ChatOps / Plugin)"] --> Admission["Run Admission (Idempotency Key + Dedup)"]
    Admission --> Queue["Persistent Execution Queue (SQLite WAL)"]
    Queue --> Worker["AsyncIO Execution Worker (Lease + Heartbeat + Fencing)"]
    Worker --> RunMgr["RunManager (Immutable Snapshot + State Machine)"]
    RunMgr --> PulseFlow["PulseFlow Runtime (Checkpoint + Durable Wait)"]
    PulseFlow --> Intent["Operation Intent Persisted"]
    Intent --> Gateway["Telegram Gateway (Account Actor)"]
    Gateway --> Receipt["Receipt Persisted / UNCERTAIN Guard"]
    Receipt --> Outbox["Transactional Outbox (History + Notify + SSE)"]
```

### 4.3 依赖边界与渐进目录原则

- **依赖方向**：`Presentation → Application → Domain / Runtime → Ports ← Infrastructure / Gateway / Extension`。核心领域与运行时不得直接 `import fastapi`、全局路由模块或 Telegram SDK 内部实现对象。
- **反过度抽象**：不机械为每个单行函数制造接口或强行移动全部现有文件；仅在职责边界、可测性或循环依赖得到真实改善时按批次迁移（参考总纲建议的 `backend/bootstrap|application|modules|infrastructure` 与 `tg_signer/runtime|pulseflow|telegram|decision|plugins` 逻辑边界，保留兼容 re-export 过渡层）。

---

## 5. Audit 4 — 外部参考项目研究与许可证合规边界

本轮研究严格通过 GitHub REST API、`LICENSE.md` 原文与 DeepWiki 对 6 个成熟开源项目进行只读核实。**零代码复制、零重型框架引入**；未直接核实的内部实现均明确标注。

### 5.1 参考项目许可证与定位总览

| 项目 | 仓库地址 | 核实许可证（SPDX / 原文） | 借鉴合规红线 |
|---|---|---|---|
| **n8n** | `https://github.com/n8n-io/n8n` | **Sustainable Use License v1.0**（Fair-code）；`.ee.` 为 Enterprise License | **严禁复制任何代码或直接嵌入**，仅借鉴通用架构概念 |
| **Temporal** | `https://github.com/temporalio/temporal` | **MIT** | 仅借鉴编排/副作用分层与超时心跳语义，不引入集群服务 |
| **Embykeeper** | `https://github.com/emby-keeper/emby-keeper` | **GPL-3.0**（强传染性 Copyleft） | **严禁复制任何代码**，仅参考多账号连接池与隔离思路 |
| **tg-signer** | `https://github.com/amchii/tg-signer` | **BSD-3-Clause** | 上游血缘库，保留版权声明下持续跟踪协议兼容与故障修复 |
| **Node-RED** | `https://github.com/node-red/node-red` | **Apache-2.0** | 仅借鉴轻量消息流契约、作用域存储与注册表治理思想 |
| **Prefect** | `https://github.com/PrefectHQ/prefect` | **Apache-2.0** | 仅借鉴运行态状态机、策略守卫与 SQLite WAL 调优，不引入 Server |

### 5.2 逐项目「借鉴了什么 / 明确不引入什么」

| 项目 | 核实来源 | 值得借鉴的设计思想（映射 Phase） | 明确不引入 / 不照搬的部分及原因 |
|---|---|---|---|
| **n8n** | GitHub API、`LICENSE.md`、`workflow-execute.ts`、`run-execution-data.v1.ts`、`wait-tracker.ts`、`execution-lifecycle-hooks.ts` | 1. 已完成结果与可恢复执行栈/等待态（`wait_till`/`wait_reason`）分离（Phase 3）<br>2. `Claim-before-Resume` 原子认领防重入恢复（Phase 3/5）<br>3. 启动对账收敛残留 `running`/`waiting` 为 `crashed`/`interrupted`（Phase 1/3）<br>4. `ExecutionLifecycleHooks` 将落盘、统计、通知与执行核心解耦（Phase 3/6/9） | 1. 不复制任何代码（Fair-code 许可证限制）<br>2. 不照搬 Redis Queue / `ScalingService` 分布式模式<br>3. 不照搬基于全量事件日志重建执行树的重型 `recoverFromLogs` |
| **Temporal** | GitHub API、`history-service.md`、`mutable_state_impl.go`、`matchingservice` proto | 1. 确定性编排（Workflow）与外部副作用（Activity）严格分层，承认外部操作非 Exactly-Once 而依赖幂等键/回执（Phase 3）<br>2. 区分排队超时（Schedule-to-Start）与执行超时（Start-to-Close）（Phase 3/5）<br>3. 状态迁移与 Outbox 事件同事务原子提交（Phase 2/6）<br>4. 长任务心跳失联检测（Phase 5） | 1. 不引入 Temporal Server / SDK<br>2. 不引入全量 Event Sourcing 代码级 Replay<br>3. 不照搬分片 Sticky Queue / RangeID 分布式协议 |
| **Embykeeper** | GitHub API、`cli.py`、`schedule.py`、`checkin_main.py`、`monitor_main.py`、`session.py` | 1. 按职责拆分定时签到、监听、发送三类并发管理器并支持账号增删热更新（Phase 4）<br>2. 引用计数 Client 池 + Watchdog 延迟回收（Grace Period），避免短间隔连续任务频繁断连握手（Phase 4/10）<br>3. `(account, target)` 粒度独立退避重调度（Phase 4/5） | 1. **严禁复制代码**（GPL-3.0 传染性）<br>2. **明确否决**「遇到 SQLite session 锁就新建后缀 `.session` 文件」的变通——易引发孤儿会话与 `AUTH_KEY_DUPLICATED`<br>3. 不退回硬编码站点子类模式 |
| **tg-signer** | GitHub API、PR #146 (`74e5b7e`)、`tg_signer/core.py`、`automation/engine.py`、`_kurigram/` | 1. 逐目标（Per-Chat）异常隔离 + 成功后清理 per-route 消息缓存（Phase 3/4）<br>2. 每个 action 结束放进 `finally` 强制清理 `waiting_message`/Waiter 防止迟到回复串台（Phase 3）<br>3. Dirty-flag 按需写盘与运行时动态覆盖下次执行时间（Phase 2/5）<br>4. 持续同步上游 Kurigram 兼容与论坛话题/验证码修复（Phase 4） | 1. 不引入上游 `tg_signer/webui/` 与独立 `state.json` 双轨存储<br>2. 不照搬 1 秒全量轮询的 `UserAutomation` 定时器循环 |
| **Node-RED** | GitHub API、`Flow.js`、`Node.js`、`context/index.js`、`registry/lib/index.js` | 1. 节点显式完成契约（`done`）与并行分支上下文克隆防污染（Phase 3）<br>2. 作用域化错误兜底（Scoped Catch / Fallback）（Phase 3）<br>3. Node/Flow/Global 作用域与内存/持久化存储后端正交解耦（Phase 3/8）<br>4. 统一插件注册表元数据治理（Phase 8） | 1. 不引入 Node.js 运行时或 Node-RED 引擎<br>2. 不把命名空间上下文隔离误当作安全沙箱 |
| **Prefect** | GitHub API、`core_policy.py`、`objects.py`、`configurations.py` (`AioSqliteConfiguration`)、`foreman.py` | 1. 「状态类型（`StateType`）」与「细分原因标签」分离，明确区分业务 `FAILED` 与进程中断 `CRASHED`（Phase 3）<br>2. 集中式状态迁移守卫（Policy）取代散落 `if status == ...`（Phase 3/5）<br>3. SQLite WAL + `busy_timeout` + `synchronous=NORMAL` + `foreign_keys=ON` + 热点读后写 `BEGIN IMMEDIATE`（Phase 2）<br>4. 轻量后台巡检（Late / Zombie / Cancellation Cleanup）（Phase 1/5） | 1. 不引入 Prefect SDK / Server / Docket 框架<br>2. 不引入通用结果缓存跳过实时交互型签到执行 |

---

## 6. 核心架构决策记录（ADR 初始基线）

### ADR-001：坚持 SQLite WAL 单容器默认生产模式，补齐真实 PostgreSQL 可选支持

- **原有问题**：当前业务状态分散在 JSON/JSONL 与 4 个独立 SQLite 库；`APP_DATABASE_URL` 名义支持 PostgreSQL 但同步引擎遇到 `+asyncpg` 会崩溃且无真实集成测试。
- **候选方案**：(A) 强制切换 PostgreSQL + Redis；(B) 保持 SQLite WAL 为默认单容器模式，将核心业务状态收敛至统一持久化层，同时修正 PG 同步驱动约束并补齐 PG 集成测试。
- **最终方案**：选 **(B)**。
- **兼容性与回滚**：保留 `/data/db.sqlite` 与原有 JSON 文件备份；通过版本化迁移（Preflight → Backup → Backfill → Shadow Read → Cutover）提供可重入升级与回滚能力。

### ADR-002：PulseFlow 单轨演进，引入持久化状态机与 Operation Intent/Receipt 保护

- **原有问题**：`OperationReceipt` 纯内存驻留、`resume_from_node_id` 无落盘实现，外部操作发出后至产物落盘前崩溃会触发补跑重放；`click_inline_button_unified` 存在漏标。
- **最终方案**：在现有 `PulseFlowEngine` 之上增量演进持久化状态机（`PENDING/QUEUED/RUNNING/WAITING/RETRYING/PAUSED/RECOVERING/SUCCEEDED/FAILED/CANCELLED/TIMED_OUT/INTERRUPTED/UNCERTAIN`）、不可变执行快照、最小化 Checkpoint 与 `Intent Persisted → External Operation → Receipt Persisted` 协议；不确定状态标记 `UNCERTAIN` 并禁止盲目重发或切回 Classic。
- **兼容性与回滚**：保持 `FlowResult` 字典兼容契约与 `PULSEFLOW_ENGINE_OVERRIDE=classic` 既有受控边界。

### ADR-003：Account Actor 显式会话所有权，消除文件模式下双 MTProto 连接争抢

- **原有问题**：文件会话模式下 `keyword_monitor`（`in_memory=False`）与 `sign_task_runner`（`in_memory=True`）对同一账号并发建立两套独立 MTProto 连接共用同一 `auth_key`；`normal_run` 和 `check_account_status` 绕过引用计数。
- **最终方案**：建立 `TelegramGateway` + `AccountActor` + `UpdateDispatcher`，单账号在同一进程内收敛为明确会话所有权与受控并发（冲突写操作串行、非冲突只读受限并发、等待事件不阻塞 Dispatcher），并对客户端采用引用计数 + Watchdog 优雅延迟回收。
- **风险与回滚**：需针对文件模式与字符串模式分别完成双端回归测试后方可切换连接共享，保留配置开关以便灰度回退。

### ADR-004：APScheduler 触发与持久化执行队列解耦

- **原有问题**：APScheduler 直接执行业务协程，随机时间段补偿与自适应冷却全在内存，重启即重新随机；跨午夜去重口径冲突。
- **最终方案**：APScheduler 仅负责时间触发与持久化计划时间，触发后经 `Trigger Idempotency Key` 准入写入 SQLite 持久化执行队列，由有界 AsyncIO Worker 凭租约、心跳与 fencing token 认领执行。

### ADR-005：插件标准化契约与受信任/不可信安全边界分离

- **原有问题**：`backend/services/plugins.py`（3,556 行）与 `tg_signer/core/plugins.py`（2,793 行）职责过重，需明确区分进程隔离与安全沙箱边界。
- **最终方案**：保留既有插件兼容性与 `PluginProcessHost` 独立进程机制，标准化 Manifest / Capability / Permission / Health / Timeout 契约，明确标注「Python 进程内上下文约束 ≠ 安全沙箱」，不可信社区插件强制走独立进程与权限/凭据最小化隔离。

### ADR-006（Batch 1 落地）：统一 Automation Runtime Foundation 落于 `tg_signer/runtime/` 并以兼容适配器渐进收敛

- **原有问题**：FastAPI lifespan、签到任务链、延迟清理、后台 Job、ChatOps 各自直接调用裸 `asyncio.create_task`，缺乏统一取消、超时与优雅关闭；`on_shutdown` 遗漏 `SemanticRuntime` 与 `_monitor_http_client` 释放；链式任务 `finally` 少传参数导致 `TypeError` 句柄泄漏；`normal_run` 绕过引用计数且 `only_once=True` 无限重试；`KeywordMonitorService` 内存字典缺乏写入上限保护。
- **候选方案**：(A) 将运行时基础放进 `backend/core/` 并在 `tg_signer` 中反向调用；(B) 在 `tg_signer/runtime/` 建立无框架依赖的统一运行时基础模块，由 `backend` 与 `tg_signer` 共同消费，并通过兼容适配保留既有对外接口与字典属性。
- **最终方案**：选 **(B)**。在 `tg_signer/runtime/` 落地 `CancellationToken`、`ErrorClassifier`、`RuntimeSettingsProvider`、`ResourceManager`、`TaskSupervisor`、`ExecutionContext`、`RunManager`、`RuntimeLifecycle`、`RuntimeContext` 九大基础组件（单元测试覆盖率 `90.44%`），并渐进接入 `backend/main.py`、`sign_tasks.py`、`sign_task_runner.py`、`background_job.py`、`chatops_bot.py`、`tg_signer/async_utils.py`。
- **兼容性与回滚**：100% 保留既有 REST API、CLI、插件契约、`_background_run_tasks` 字典与 `Client` 测试替身回退逻辑（`normal_run` 仅在目标实现了异步 `__aenter__/__aexit__` 时走上下文管理器）；若后续需要调整单点接入，可按单个小粒度提交独立回滚而不影响其他层。

### ADR-007（Batch 2a 落地）：统一持久化边界（UnitOfWork + Repository）、九阶段版本化迁移与 PostgreSQL 同步驱动契约

- **原有问题**：(1) `export_all_configs()` 遗漏 `api_hash`/`configured_api_hash` 脱敏；(2) `backend/core/database.py` 放行 `+asyncpg` 却交给同步 `create_engine` 导致运行时崩溃；(3) `SemanticStore` 5 个纯读接口误走 `_mutate()` 触发全量 `fsync` 写盘；(4) `tools/migrate_json_to_orm.py` 字段映射与生产 `config.json` 错配；(5) 缺乏统一 `UnitOfWork` / Repository 边界与可校验、可回滚的多阶段迁移框架。
- **最终方案**：
  - 在 `backend/infrastructure/persistence/` 落地 `UnitOfWork`（支持 SQLite `BEGIN IMMEDIATE` 与 `SQLITE_BUSY` 有限重试）、`TaskRepository`、`TaskHistoryRepository`、`MigrationLedgerRepository` 及九阶段可重入编排器 `StorageMigrationOrchestrator`（`Preflight→Backup→Inventory→Backfill→Validation→Shadow Read→Cutover Preview→Verification→Rollback`），覆盖率 `91.59%`。
  - 明确同步引擎只接受同步 PostgreSQL 驱动（`postgresql+psycopg2://` / `postgresql+psycopg://`），显式拒绝 `+asyncpg`；在 `pyproject.toml` 新增可选依赖组 `postgres = ["psycopg2-binary>=2.9.9"]`，保持默认单容器 SQLite WAL 零新增强制依赖。
  - **严格拆分 Batch 2a / Batch 2b**：Batch 2a 完成缺陷收口、Repository/UnitOfWork、九阶段迁移框架与 PG 驱动契约，**不删除任何 `/data` 旧 JSON 文件、不强制切换现有业务读路径**；Batch 2b 承接生产业务读/写全面切流至 ORM（含 `AccountRepository`/凭据加密表迁入与旧 JSON 退场策略，删旧文件需主人拍板）。
- **兼容性与回滚**：`tools/migrate_json_to_orm.py` 保留原有 `run_migration` / `rollback_migration` 签名与 `dry_run=True` 零数据库触碰契约；`rollback()` 仅按批次撤销 `revision=1` 的未改动记录并记录 `storage_mode=json`，绝不破坏回填后新增/修改的业务数据或原始 JSON 文件。

### ADR-008（Batch 2b 落地）：业务服务渐进接入 Repository/UnitOfWork 与权威来源治理

- **原有问题**：2a 建成 `UnitOfWork` 与 Repository 后，`SignTaskService` 仍直接手写 `get_session_local()` 查询 `WildcardTombstoneModel`，任务 CRUD 与历史落盘尚未流经新数据访问层；各类数据的权威来源与 Cutover 边界缺乏明确契约。
- **最终方案**：
  - 通配墓碑（`WildcardTombstoneModel`）完全收口至 `UnitOfWork` + `WildcardTombstoneRepository`；
  - 签到任务配置（`create`/`update`/`toggle`/`delete`）与历史记录（`record_run`/`clear_history`）保持 JSON 为主写格式，经 `PersistenceBridge` 受控镜像写入 `TaskRepository` / `TaskHistoryRepository`（单事务、异常隔离不阻断主写路径），并补齐 `clone_task` 字段透传与 `rename_account_references` 路径写锁；
  - 确立明确的数据权威来源总表（见下文第 7 节），**严禁默认删除或切走旧 JSON 文件**，正式 Cutover 需全量一致性校验通过且由主人拍板后执行。
- **兼容性与回滚**：JSON 主写与对外 API/CLI/插件契约 100% 不变；ORM 镜像异常自动降级仅记 debug 日志，随时可无损停用或通过 `StorageMigrationOrchestrator.rollback()` 撤销批次数据。

### ADR-009（Batch 3a 落地）：在现有 PulseFlowEngine 上增量演进持久化状态机、不可变快照与可恢复性显式门禁

- **原有问题**：原有 `PulseFlowEngine` 的运行状态与 `OperationReceipt` 仅驻留内存，`resume_from_node_id` 无持久化检查点支撑；外部操作发出后崩溃无显式不可恢复保护。
- **最终方案**：
  - 严守「不另造并行工作流引擎」纪律，在 `tg_signer/core/flow_durable.py` 定义持久化 `ExecutionStatus`（13 态 + 终态不可逆保护 + `ALLOWED_EXECUTION_TRANSITIONS`）与独立的 `BusinessResult`、深拷贝脱敏的不可变 `ExecutionSnapshot`、`WaitCondition`（区分短交互/长定时/FloodWait/重试/消息等待与释放 Worker 锁策略）及 `classify_node_recoverability()` 显式恢复分类器。
  - 在 `backend/models/execution.py` 落地 `FlowRunModel`、`FlowCheckpointModel`、`FlowOperationIntentModel`（兼容 SQLite 与 PostgreSQL dialect），通过 `ExecutionRepository`（含 `state_version` 乐观锁 `cas_transition`）与 `CheckpointRepository` 接入 `UnitOfWork`。
  - 通过 `tg_signer/core/flow_checkpoint_adapter.py` 挂载现有 `PulseFlowEngine.run()` 的 `on_step_finish` 钩子与 `graph.resume_from_node_id`，实现每步持久化检查点与安全断点恢复；对 `recoverable=False`（如外部副作用未确认）的检查点强制抛出 `NonRecoverableCheckpointError` 阻断盲目重放。
- **拆分边界**：Batch 3a 完成状态机、不可变快照、检查点持久化与安全恢复适配（覆盖率 92%–99%）；Batch 3b 承接外部副作用 `Intent→Op→Receipt→Committed` 完整闭环、补齐 `click_inline_button_unified` 回执标记、`UNCERTAIN` 熔断、长等待释放锁调度恢复与无副作用 Workflow Replay 增强。

### ADR-010（Batch 3b 落地）：外部副作用 Intent/Receipt 闭环、持久等待锁释放与硬守卫零副作用回放

- **原有问题**：外部动作发出后若在回执落库前崩溃，仅凭内存状态无法在进程重启后阻止盲目重发；`click_inline_button_unified` 入口未调用 `mark_operation_attempted()`；长定时与长退避占用 Worker/账号互斥锁；离线回放缺少运行时底层零副作用硬守卫。
- **最终方案**：
  - **外部副作用闭环与 UNCERTAIN 熔断**：在 `backend/infrastructure/persistence/execution_repositories.py` 落地 `OperationIntentRepository`（挂入 `UnitOfWork.operation_intents`）；在 `tg_signer/core/operation_receipts.py` 引入 `operation_attempted_hook` 并在 `tg_signer/core/telegram_actions.py` 的 `click_inline_button_unified` 补齐 `mark_operation_attempted()`；在 `tg_signer/core/flow_side_effects.py` 落地 `SideEffectGuard`（`Operation Planned -> Intent 持久化 -> 外部操作 -> Receipt 持久化 -> 节点 Committed`）与 `inspect_run_side_effect_safety()`。外部操作发出后若回执未落库或发生异常/取消，账本停留在 `attempted` / `unknown`，恢复前硬性阻断盲目重发与旧引擎降级（绝不宣称全局 Exactly-Once），并按 `UncertainSideEffectPolicy` 映射至 `UNCERTAIN` 或 `PAUSED`。同步补齐 `ErrorClassifier` 7 类失败分类（瞬态网络 / FloodWait / Session 失效 / 权限不足 / 不可重试业务错 / 回执不确定 / 用户取消）。
  - **持久化等待与定时释放锁**：在 `tg_signer/core/flow_wait_scheduler.py` 落地 `DurableWaitScheduler` 与 `WaitCondition` 水位线守卫。长定时 / 超阈值 FloodWait / 长退避落检查点并 CAS 转入 `WAITING` / `RETRYING` 后立即释放 Worker 与账号互斥锁；到期通过 `CheckpointRepository.list_due_waits()` + `ExecutionRepository.cas_transition(..., RECOVERING)` 原子领取（并发多 worker 仅 1 个成功）；恢复时通过 `TelegramEventBus` 历史缓冲与 `(chat_id, message_thread_id, min_message_id, since_timestamp, event_types)` 守卫，保证极速回复不丢失且无跨话题污染。
  - **硬守卫零副作用回放**：在 `tg_signer/core/flow_replay.py` 落地 `PulseFlowReplayEngine`、`ReplayTranscript`（强制凭据脱敏）与 `ReplayTelegramClientGuard`，并在 `operation_receipts.py` 引入 `replay_mode_active` ContextVar；回放直接驱动真实 `PulseFlowEngine` 验证路径、条件、JEV 决策、重试恢复与失败分类，任何真实 Telegram 连接/发送/点击/转发尝试均被硬性拦截并抛出 `ReplaySideEffectBlockedError`。
- **验收与边界**：通过 6 类故障注入测试（执行前崩溃、发出后回执前崩溃、节点完成后崩溃、DB 短暂不可用、SQLite 写锁竞争、用户取消）；对外 API / CLI / 插件契约不变；不触及 Phase 4 Gateway / Phase 5 队列 / Phase 6 事件总线。

### ADR-011（Batch 4a 落地）：Unified Telegram Gateway 骨架、AccountActor 并发模型与 Kurigram 补丁收敛

- **监听模式与普通执行模式为何当前使用不同缓存键/客户端**：
  - 源码证据位于 `tg_signer/core/client.py:get_client()`：`key = f"{base_key}::cred={credential_fp}::memory" if in_memory else f"{base_key}::cred={credential_fp}"`。
  - 原因有三：（1）关键词监听等常驻场景以文件模式（`in_memory=False`）长期挂载 `.session` SQLite 库，而签到任务在存在 `.session_string` 时以内存模式（`in_memory=True`）短时运行，双键隔离可避免同账号争抢同一个 SQLite 文件锁；（2）监听模式长期 `no_updates=False`，普通执行模式可能 `no_updates=True` 且引用计数归零即断连；（3）`::cred={fp}` 防止凭据变更复用旧连接。
  - **本批决策**：在 Batch 4b 完成统一 `UpdateDispatcher` 并以端到端测试验证前，**严禁强行合并 `file` 与 `memory` 双键**；`SessionManager` 显式按 `f"{account_name}::file"` 与 `f"{account_name}::memory"` 维持隔离。
- **Kurigram SDK Monkey Patch 逐项盘点与收敛（`tg_signer/core/kurigram_compat.py`）**：
  1. `sqlite3.connect` 全局替换（原 `client.py:55-69`）：**已从 `tg_signer/core/client.py` 移除全局替换**，改为局部 `connect_session_sqlite()` 仅服务于 Pyrogram `SQLiteStorage.open`，不再影响全应用 SQLAlchemy/插件/测试数据库连接。（注：`backend/main.py:20-33` 仍有历史全局 `sqlite3.connect` 补丁，保留待主人拍板后再删。）
  2. `SQLiteStorage.open` 补丁：**保留并迁入 `kurigram_compat.py`**（`kurigram==2.2.26` 上游 `open()` 仍执行独占锁 `VACUUM` 且超时 1s），仅影响 Pyrogram 会话库，已加幂等标记。
  3. `BaseClient.invoke` 补丁：**保留更新轮询背压，修复两处真缺陷**：（a）不再把 `FloodWait` 截断为 3 秒，而是按真实秒数等待（不超过 `TG_UPDATES_MAX_FLOOD_WAIT_SECONDS`，默认 30s），超上限时告警、上报并向上抛出原始 `FloodWait`；（b）对 `GetChannelDifference` / `GetDifference` 重试耗尽不再静默伪造 `ChannelDifferenceEmpty` / `DifferenceEmpty`，而是记录 `ERROR` 与诊断计数并向上传播真实异常。
  4. `Session.START_TIMEOUT = 5`：保留于 `kurigram_compat.py`。
- **Gateway 与 AccountActor 落地（`tg_signer/core/gateway/`，零 `backend` 逆向依赖）**：
  - `KurigramAdapter` 复用现有 `tg_signer/core/client.py` 工厂、引用计数与锁，不另起炉灶。
  - `RateLimitManager` 按账号独立冷却（长 FloodWait 不阻塞其他账号）、统一 `ErrorClassifier` 7 类错误分类、单层有界重试并打标 `gateway_retried=True` 消除乘法重试。
  - `PeerResolver` 提供按账号隔离的 TTL 实体解析缓存与失效机制。
  - `AccountActor` 提供显式 `ConnectionState`、写操作 `_write_lock` 严格串行、只读操作 `_read_sem` 受控并发、同协程写重入检测 `ActorReentrancyError`（防自锁死锁）、执行租约 `ExecutionLease` 与订阅计数。
  - `SessionManager` 与 `TelegramGateway` 统一管理凭据/代理/设备指纹变更自动重建、重登、Session 失效标记、断线重连、空闲回收与健康检查快照。
- **拆分边界**：Batch 4a 交付 SDK 补丁收敛、`_patched_invoke` 缺陷修复及 Gateway/Actor/Session/RateLimit/PeerResolver 核心骨架；Batch 4b 承接 `UpdateDispatcher` 统一消息入口（新消息/编辑/回调/连接状态/账号失效、背压/去重/顺序/回放）并将 PulseFlow 与关键词监听收敛至同一消费接口。

### ADR-012（Batch 5 落地）：持久化执行队列（Fencing 租约）、随机窗口计划持久化与 Leader 协调边界

- **原有问题**：APScheduler 触发直接耦合业务执行，无持久化队列与租约保护；随机时间段任务在进程重启后会重新随机触发时间；触发去重缺少语义区分，易误拦合法手动运行；单实例文件锁散落于调用方，未封装协调边界。
- **最终方案**：
  - **持久化执行队列与 Fencing 租约**：在 `backend/models/execution.py` 新增 `ExecutionQueueItemModel`（`execution_queue`）与 `SchedulePlanModel`（`schedule_plans`），兼容 SQLite 与 PostgreSQL dialect；在 `backend/infrastructure/persistence/queue_repositories.py` 落地 `ExecutionQueueRepository` 与 `SchedulePlanRepository` 并接入 `UnitOfWork`（`uow.queue`、`uow.schedule_plans`）。所有 `claim_next`、`mark_running`、`heartbeat`、`complete_job`、`fail_job`、`reclaim_expired_leases` 均强制校验 `(lease_owner, fencing_token)` 并递增 `fencing_token`，彻底杜绝失效 Worker 恢复后的双跑与状态覆盖；支持优先级、延迟执行、队列容量上限、过期任务淘汰、单账号并发限制、账号轮询公平调度与积压/等待指标快照。
  - **统一触发准入与轻量 Worker**：在 `backend/infrastructure/queue/execution_queue.py` 落地 `TriggerSource`（覆盖 scheduled / random_window / manual / keyword / api / chatops / plugin / compensation 8 类入口）、`ExecutionQueue`（与 `ExecutionRepository` 同一 UoW 原子同步 `FlowRunModel` 状态）及 `ExecutionWorker`（基于 Batch 1 `TaskSupervisor`，定时心跳续租，fencing 失效立刻取消本地协程，优雅关闭零泄漏）。
  - **调度计划持久化与语义幂等键**：在 `backend/scheduler/trigger_idempotency.py` 区分手动/API/ChatOps（不以粗糙每日去重阻挡用户正常手动执行）、计划/随机窗口、离线补偿、失败重试与事件触发；在 `backend/scheduler/schedule_planner.py` 落地 `PersistentSchedulePlanner`，随机窗口持久化 `planned_run_at` 重启直接复用，支持跨午夜窗口、DST 时区切换、配置/时区变更重算、离线补偿、当日终态跳过、账号禁用与恢复、通配展开防重。
  - **Leader/Worker 协调边界**：在 `backend/scheduler/coordinator.py` 将现有 `instance_lock.py` 封装为 `LocalFileSchedulerCoordinator`（保持默认单实例文件锁保护），并预留 `PostgresAdvisoryCoordinatorBoundary` 扩展接口（不实现分布式）。
- **边界与约束**：不触及 Telegram Gateway（Batch 4）与事件总线（Batch 6）；对外 API / CLI / 插件契约不变。

### ADR-013（Batch 6 落地）：三层事件架构、统一 UpdateDispatcher 与 Transactional Outbox 可靠性分层

- **原有问题**：`TelegramEventBus`、关键词监听客户端处理器、`sign_history_events` (SSE)、`notification_outbox` 与 `chatops_bot` 各自维护独立的进程内通道或直接调用 `client.add_handler`，缺乏统一事件信封、关联追踪、慢消费者可感知丢弃缺口与同事务可靠投递边界。
- **最终方案**：
  - **三层事件与统一 `EventEnvelope`**（`tg_signer/runtime/events/`，零框架依赖）：明确区分 `telegram_update`（5 类更新）、`domain`（12 类业务事件）、`integration`（5 类集成事件），统一携带 `event_id`、`schema_version`、`correlation_id`、`run_id`/`task_id`/`account_id`、`occurred_at`、`type`、`payload`（敏感字段自动脱敏）。
  - **低开销内存总线 `ModularEventBus`**：按订阅者隔离有界队列、支持 `DROP_OLDEST`/`DROP_NEWEST` 背压与可感知 `DeliveryGap`、按 `idempotency_key`/`event_id` 有界 TTL 去重、独立回调消费者任务隔离（慢/阻塞/异常消费者不拖垮发布端或其他订阅者）、订阅取消后零投递与完整可观测指标。
  - **统一 `UpdateDispatcher`**（`tg_signer/core/gateway/update_dispatcher.py`，同步闭环 Batch 4b）：按 `(account, chat, thread)` 隔离、去重、顺序分发并支持水位线历史回补；通过 `attach_client()` 在单客户端仅注册一对 `MessageHandler`/`EditedMessageHandler`，同时向 PulseFlow（`bridge_to_flow_bus`）与关键词监听（`KeywordMonitorDispatcherAdapter`）扇出，消除无序重复注册。
  - **可靠性分层与 Transactional Outbox**（`backend/models/execution.py` `EventOutboxModel` + `EventOutboxRepository` 接入 `UnitOfWork.outbox` + `OutboxRelay`）：任务终态（`RunCompleted`/`RunFailed`）与关键通知/Webhook 与业务状态在同一 UoW 事务内原子落盘，由 `OutboxRelay` 后台按幂等键去重、指数退避重试与死信（`dead_letter` + `requeue_dead_letter`）可靠投递；**强制禁止 `telegram_update` 写入 `event_outbox`**（`OutboxReliabilityError`），普通运行日志与实时消息仅走低开销内存通道，杜绝数据库膨胀。
  - **渐进接入既有子系统**（`backend/infrastructure/events/bridges.py`）：`sign_history_events` 保持原 API 并同步发布 `SSEEventPublished`、`NotificationOutboxBridge` 衔接既有 `NotificationOutbox` 回执语义、`KeywordMonitorService` 发射 `RuleMatched` 并支持挂载 `UpdateDispatcher`、`chatops_bot` 发射 `ChatOpsEventPublished`、`ExecutionQueue` 支持终态同事务写 Outbox。
- **兼容性与边界**：对外 REST API / SSE / CLI / 插件契约与既有测试替身 100% 保持兼容；不触及 JEV/AI（Batch 7）与模块大拆分（Batch 8）。

### ADR-014（Batch 7a 落地）：统一 DecisionEngine 门面、分级决策（L0–L3）、Prompt Injection 信任边界与自愈验证门禁

- **原有问题**：JEV 语义决策（`tg_signer/semantic/`）、多节点 AI 故障转移（`tg_signer/core/ai_failover.py`）与规则自愈补丁（`backend/services/semantic/suggestions.py`）分散在不同模块，缺乏统一的 L0/L1/L2/L3 分级决策路由、文本/视觉能力声明、Token 与费用预算上限、全链路 `DecisionTrace`、统一的外部消息 Prompt Injection 边界以及禁止运行时直接篡改任务的自愈门禁。
- **最终方案**：
  - 在 `tg_signer/decision/`（零 `backend` / FastAPI 依赖）落地 `DecisionEngine` 门面，整合 `DecisionRouter`、`DeterministicRuleEngine`（L0）、`JEVSemanticEngine` + `SystemOneAdapter`（L1，**直接复用现有 `JevClient` / `SemanticService` / `CircuitBreaker` / `JevDecisionCache`，零重写、零降级**）、`ProviderRegistry` + `CapabilityResolver` + `BudgetTracker` + `LLMDecisionProvider`（L2，复用 `AIProviderManager` 保持与 AxonHub 等 OpenAI 兼容网关良好兼容，不重复造 API 网关）与 L3 安全停止/人工复核兜底。
  - **Prompt Injection 与动作授权边界**（`tg_signer/decision/security.py`）：外部 Telegram 消息强制经 `<untrusted_telegram_message>` 边界隔离并扫描中英文越权指令；AI 结构化 JSON 输出强校验并拒绝空内容、越界置信度、越界选项、`tool_calls`/`shell_command` 等未授权字段，严禁 AI 获得任意工具、系统命令或凭据访问权。
  - **规则自愈验证流程**（`tg_signer/decision/self_healing.py`）：强制 `DRAFT → VALIDATED（白名单路径）→ VERIFIED（影子回放验证）→ APPROVED（人工审批）→ APPLIED`，**硬性禁止修改正在执行的任务（`is_task_running=True`）或配置版本已漂移的任务**。
- **兼容性与边界**：原有 `tg_signer/semantic/` 与 `backend/services/semantic/` 100% 保持原签名与语义；新增模块覆盖率 `88.10%`。

### ADR-015（Batch 7b 落地）：标准化插件 Manifest、7 类扩展协议与受信任/不可信安全边界

- **原有问题**：既有插件体系集中在动作插件（`PluginRegistry` + `PluginProcessHost`），缺少面向 Trigger / Condition / DecisionProvider / Notification / Integration / Bot 的统一扩展协议、标准化 Manifest/健康检查与配置持久化抽象，且需明确区分主进程上下文约束与真正安全沙箱的边界。
- **最终方案**：
  - 在 `tg_signer/plugins/`（零 `backend` / FastAPI 依赖）落地 `PluginManifest`（兼容 `PluginMeta` 与现有 v1/v2 插件）、7 类扩展协议（`ActionPlugin`/`TriggerPlugin`/`ConditionPlugin`/`DecisionProviderPlugin`/`NotificationPlugin`/`IntegrationPlugin`/`BotPlugin` + `PluginLifecycleHooks`）、`ExtensionRegistry`（与既有 `PluginRegistry` 双向同步）与 `PluginLifecycleManager`（默认 `subprocess_runner` 直接桥接既有 `tg_signer/core/plugin_host.py:PluginProcessHost`，独立启停与配置持久化至 `PluginStore` SQLite WAL、超时/取消传播、异常隔离不崩核心运行时、`finally` 资源清理与健康状态追踪）。
  - **真实接入既有路径**：`tg_signer/core/plugins.py`（`PluginRegistry.set_disabled`/`unregister`）、`tg_signer/core/plugin_runtime.py`（`SubprocessPluginAdapter.execute` 校验隔离策略并同步健康状态）与 `backend/services/plugins.py`（`toggle_plugin` 同步持久化）均已接入默认 `PluginLifecycleManager`；`tg_signer/semantic/service.py`（`SemanticService.evaluate`）、`backend/services/semantic/runtime.py`（`SemanticRuntime.decision_engine`）与 `backend/services/semantic/suggestions.py`（`apply_checked_patch`）均已接入 `DecisionEngine` / `DecisionRouter` / `RuleHealingValidator`。
  - **受控上下文与命名空间隔离**（`tg_signer/plugins/security.py`）：`ScopedPluginContext` 按 `(plugin_name, account_id, granted_permissions)` 最小化隔离，阻断跨账号访问与敏感凭据读取；`ScopedPluginStoreFacade` 按插件名严格限定存储 namespace（`plugin_ext:<plugin_name>`），禁止跨插件读写与篡改宿主持久化状态（生命周期状态仅提供只读视图）；`IsolationPolicyEnforcer` 强制 `untrusted_community` 插件仅允许 `subprocess` 隔离执行，禁止 `in_process` 放行。
  - **不强行插件化内部核心业务**：保留账号、调度、PulseFlow 核心等内部模块的既有实现。
- **不可信社区插件隔离深度——候选方案对比（待主人拍板）**：

| 方案 | 隔离机制 | 优点 | 局限 / 安全边界 | 部署复杂度与权限要求 |
|---|---|---|---|---|
| **方案 A（本次落地，默认）**：独立子进程 + 环境变量脱敏 + AST 阻断门禁 | `PluginProcessHost` 独立子进程 + `build_sanitized_worker_env` + `kill_process_tree` + `enforce_plugin_security` + 市场开关 | 零额外基础设施、兼容默认非 root 单容器自托管、开箱可用 | **不是完整安全沙箱**：子进程与宿主共享同一容器文件系统与网络栈，无法防恶意原生扩展/文件系统越权 | 低（无特权要求，默认单容器即用） |
| **方案 B**：OS 级进程沙箱强化（Linux namespace / seccomp-bpf / 只读挂载） | 在 `PluginProcessHost` 启动子进程时施加 seccomp 过滤、独立 user/net/mount namespace 或 `prlimit` | 显著收敛系统调用面与网络/文件系统逃逸风险，仍在单容器内运行 | 跨平台（macOS/Windows 开发机）不可用；部分 Docker 默认 seccomp/userns 配置下嵌套 namespace 可能受限 | 中（需配置容器 capabilities 或 seccomp profile） |
| **方案 C**：独立无网络只读侧车容器（Sidecar Worker） | 社区插件运行在独立只读文件系统、`--network=none`、无敏感卷挂载的专用 Worker 容器，通过受控 RPC 通信 | 最强隔离边界，最接近生产级不可信代码沙箱 | 破坏“单容器零额外服务”的默认轻量部署体验，运维与镜像维护成本明显上升 | 高（需 Compose 多容器编排或外部运行时） |

- **当前结论与边界声明**：本次按 **方案 A** 完成实际落地与默认桥接，并在代码常量 `SECURITY_BOUNDARY_STATEMENT` 及本文档中如实写明**「主进程内上下文限制 ≠ 安全沙箱；当前进程级隔离提供内存/环境/异常隔离，不是完整 OS 级安全沙箱」**；是否进一步演进至方案 B 或方案 C 留待主人拍板。

### ADR-016（Batch 8）应用用例与 HTTP 边界

启动流程原先读取路由模块中的恢复维护状态和插件私有设置。配置持久化层借用签到 CRUD 的私有校验，并直接访问签到任务单例。评估过按路由文件长度拆分和引入通用用例接口两种方案。现有服务已经有可复用的调用入口，本批按具体业务用例拆分，保留路由签名、鉴权、序列化与错误映射。

| HTTP 入口 | 应用层边界 | 下游依赖 |
|---|---|---|
| 账号 | `account_profile`、`account_session_import`、`account_status`、`avatar_cache` | Telegram 服务、账号存储和运行协调。同步状态接口与后台 Job 共用探测策略。 |
| 运维 | `backup_operations`、`backup_restore`、`ops_diagnostics` | 归档、WebDAV、运行时和调度器。恢复维护门禁与恢复操作共用服务层状态。 |
| 签到任务 | `sign_task_group`、`sign_task_flow_preview`、`sign_task_chat_avatar`、签到服务门面 | 任务组选择、PulseFlow 图编译、Telegram 头像缓存和运行日志。 |
| 配置 | `config_workflows` | 配置读写、运行时同步和通知。持久化 Mixin 与签到 CRUD 共用 `sign_task_config_inspect` 校验。 |
| 插件 | `PluginService`、`initialize_plugins_registry()` | 插件注册表与独立子进程测试宿主。路由和启动流程直接调用公开服务入口。 |

启停操作以请求账号副本的状态为准。现有同组副本按路径排序加锁，校验组身份后，仅修改 `enabled`，再同步 ORM 镜像、调度和缓存。旧无组 ID 的通配配置以实际通配标记识别。同名通配残留规则继续用于删除等既有路径。文件写入异常时尝试回滚已经写入的副本。每份 JSON 仍采用原子替换，进程被强制终止和文件系统持续故障仍可能造成组内部分写入。

克隆继续使用现有创建路径。HTTP 回归核对 `notify_channel_ids`、`metric_rules`、`template_id` 在响应及重读时一致。开放接口使用 `13ee9970` 的 OpenAPI 路径、方法、请求和响应模型作为对照。部署继续使用原有数据和会话目录，本批无需数据迁移。若需回滚应用代码，可按领域回退提交，配置仍可由旧版本读取。

### ADR-017（Batch 9）事件循环卸载与诊断

磁盘扫描、会话缓存的加密与 `fsync` 原先会阻塞事件循环。比较了改用全异步存储与把现有同步 I/O 卸载到线程池两种方案。选用标准库线程池，复用会话文件加密和原子写入。调度应用快照前重新验证调度器身份与调度锁，逐作业保留扫描期间的 CRUD 更新、删除和原地改期。删除前没有 cron 的任务也会被记为变更。线程侧串行扫描，即使协程已取消，下一次扫描也要等在途线程退出。SSE 在发出 `ready` 前完成订阅并使用现有历史去重键，退出流时释放订阅。

任务扫描记录缓存代数和源目录、配置文件的版本标记。调度应用与任务列表缓存发布前都核对这些标记，配置用例或直接 JSON 编辑造成的变化会令旧快照失效。扫描最多尝试三次，持续冲突时由后续同步重新处理。启动补跑在执行入口前重读候选配置，重新判定计划时刻与当日成功记录，并核对配置未在重读期间再次变化。

运行时诊断复用应用生命周期和运维服务。认证端点提供固定维度的进程内计数与耗时汇总，同时读取队列及事件积压和进程资源。结构化事件包含关联字段，任务、账号、节点和 Worker 标识使用进程内带密钥哈希。节点和 SSE 事件使用 DEBUG 级别。数据目录、会话缓存格式和原有 API 契约兼容，代码可独立回滚，无需数据迁移。

本批 SQLite 指标统计返回给应用的锁错误，AI 耗时覆盖已接入的 Failover 调用路径，JEV 耗时覆盖客户端查询。生产调度尚未将所有触发接入持久 Worker，Telegram Gateway 的统一生产装配仍待完成。对应故障测试和可观测数据的范围见 [基线与故障验证](./next-gen-baseline-and-roadmap.md)。

### ADR-018（Batch 10）只读运行时面板与兼容流式归档

在系统设置中加入按需读取的运行时诊断，将进程内汇总与持久化记录分别呈现。面板复用现有认证、设置布局以及 JEV 观测接口。新增运行时接口采用字段白名单与分页。队列载荷、工作流快照、检查点变量、操作证据和凭据不进入接口响应。保留现有实时运行与历史日志入口，持久化记录以数据库实际写入为准。

`UNCERTAIN` 详情提供操作节点、状态与时间供人工核验。当前执行进程可能存在尚未确认的在途操作，只有进入 `UNCERTAIN` 的运行才显示人工核验提示。此次接入沿用现有的 Scheduler、Worker 与 Telegram 客户端装配。账号连接与冷却是当前进程的观察值，任务配置仍以 JSON 为准，迁移模式与数据账本分别显示。

加密备份继续使用 `.spbak` v1 头部、PBKDF2-SHA256、AES-256-GCM 和单个末尾认证标签。比较了新建逐块认证格式与使用增量 GCM 保留现有格式两种方案。选择后者以保留旧归档恢复能力，并使 WebDAV 原有文件流上传链路可直接复用。恢复把解密数据写入私有临时文件，认证成功后才解压和验证清单。在线恢复保留部署实例的本地密钥文件。默认 Docker 将暂存放在数据卷上，解压和上传大小仍受 500 MiB 恢复限制。大于 100 MiB 的新归档由采用流式实现的版本恢复。

Standalone 持续使用单容器与 SQLite。镜像在降权后以同 UID 的 Tini 管理 Uvicorn，兼容既有数据卷，保留原 capability 和只读根文件系统。旧自定义 Compose 需调整 `init` 设置。备份格式、数据库结构与公开契约无需迁移，回滚前应保存应用数据及用于解密的原实例密钥。参阅 [Docker 部署](../deploy/docker.md) 与 [备份与恢复](../guide/backup-webdav.md)。

### ADR-019（Batch 11）最终复审的生产接线边界与收口清理

> 历史快照提示：本节记录 Batch 11 时的阶段边界；后续持久执行队列（ADR-020）、Telegram Gateway（ADR-021）及 Durable Checkpoint 均已按可回退方式切入默认执行路径，当前接线现状请以 [第 8 节 当前接线状态总表](#_8-当前接线状态总表-基于-dev-源码) 为准。

- **原有问题**：五轮最终复审确认，Batch 1–10 中的 Gateway、持久化执行队列、`PersistentSchedulePlanner`、Durable Checkpoint 适配器与 DecisionEngine 的 L0/L2 能力均已实现并通过组件级测试，但默认生产入口仍直接走 `client.py` 引用计数客户端、APScheduler 直接派发与 `PulseFlowEngine.run()`。此前的交付描述容易被读成"线上已启用"，与真实执行路径不符。
- **最终方案**：
  - 保持默认执行语义不变，不把未经生产灰度验证的队列/网关/检查点切入主链路；在 [系统架构](./architecture.md#自动化运行时分层-下一代演进) 与 [最终交付报告](./next-gen-baseline-and-roadmap.md#_4-最终交付报告-a–g-batch-11-终态) 中逐项标注"已接入 / 部分接入 / 组件级"，并保留 `PULSEFLOW_ENGINE_OVERRIDE=classic` 回滚闸门。
  - 本轮只落地经过复审证明安全且低风险的收口：移除 `backend/main.py` 对标准库 `sqlite3.connect` 的全局 monkey patch；把 `ai_failover` 实现下沉到 `tg_signer/ai_failover.py`，`tg_signer.core.ai_failover` 用 `sys.modules` 别名保持兼容，消除决策域导入触发插件目录扫描的副作用；补充 `PersistenceBridge.rename_account`/异常降级/时间解析测试与插件调试命名空间超时加固。
  - 未接线的组件保留为明确标注的扩展点，不删除：删除会丢失已通过的故障注入与契约测试，并与"仍承担兼容职责的适配器不得贸然删除"的约束冲突。
- **兼容性与回滚**：公开 API/CLI/插件契约不变；`tg_signer.core.ai_failover` 旧导入路径继续可用；移除全局 sqlite 补丁后，Pyrogram 会话超时由 `kurigram_compat` 显式传递 30s，其余模块保有各自显式超时。
- **已知边界**：L0 确定性规则与 L2 LLM Provider 的启用属于产品策略，需主人拍板；持久化队列/检查点/Gateway 的正式 Cutover 需配套迁移、灰度与回滚演练，不在本批强行推进。

### ADR-020（Batch 12）持久执行队列切入默认调度链路

- **原有问题**：`ExecutionQueue`/`ExecutionWorker` 已通过租约、fencing 与故障注入测试，但 APScheduler 仍直接派发 `_job_run_sign_task` 执行业务协程；随机窗口长延迟占用调度协程，重启后无法从持久队列恢复，`/api/runtime/queue` 长期读空表。
- **最终方案**：新增 `backend/services/execution_queue_runtime.py` 作为生产接线层。调度触发先经 `Trigger Idempotency Key` 准入写入 SQLite `execution_queue`，由持调度锁的主实例启动的有界 `ExecutionWorker` 消费，并调用既有 `SignTaskService.run_task_with_logs(force=False)`；成功/跳过/失败映射为 `BusinessResult`，不改变任务业务判定。随机窗口延迟改为持久 `available_at`，并以窗口结束时间作为 `expires_at`，不再让调度协程长时间 sleep 或依赖内存 one-shot。
- **兼容与迁移**：新增 schema v2 迁移，自动、可重入地补齐 `execution_queue`/`schedule_plans` 表；旧 JSON、旧任务历史、账号与 Session 存储不变。队列作业写入与 FlowRun 在同一 UoW 事务提交；旧 Worker 由 fencing token 淘汰，不能完成新租约下的作业。
- **回滚**：`execution_queue_enabled=false`、`APP_EXECUTION_QUEUE_ENABLED=false` 或 Worker 未运行/入队异常时，调度器自动回退原有 APScheduler 直接执行路径；无需回滚数据库结构。
- **边界**：本批只保证同一触发键不重复建运行、停机重领与并发 fencing，不宣称 Telegram 外部操作 Exactly-Once；持久检查点与 `UNCERTAIN` 人工核验仍按 ADR-002 独立灰度。

### ADR-021（Batch 4c，路线图 Batch 4 收尾）统一 Telegram Gateway 切入默认执行路径

- **原有问题**：`TelegramGateway`/`AccountActor`/`RateLimitManager`/`PeerResolver` 已完成组件级验证，但生产默认仍直接使用 `client.py` 的引用计数客户端：发送路径没有账号级统一写串行，FloodWait 冷却只在各层各自处理，peer 预热每次重新解析；无法为后续会话所有权与运行时可观测性提供单一口径。
- **最终方案**：新增 `tg_signer/core/gateway/runtime.py` 作为默认接线层。签到、PulseFlow 与关键词监听在既有 `async with client` 连接生命周期内，按账号规格取得 `AccountActor` 并**借用**该连接：写操作经账号级写锁串行并由 `RateLimitManager` 统一 FloodWait 冷却与单层有界重试；经绑定执行的读操作（peer 解析、监听消息读取）受有界并发约束；peer 预热结果按账号 + 客户端作用域 TTL 缓存（string session 每轮新客户端仍会重新预热）。借用模式不重复 `connect()`、不关闭客户端，客户端关闭（引用计数归零/监听停止）时自动解除绑定。按钮回调确认等自带超时/重试语义的链路只借用写锁串行化，保留原有错误处理。
- **开关与回退**：`gateway_enabled` / `APP_GATEWAY_ENABLED`（默认开启；面板暂未提供开关，可通过环境变量或全局设置文件配置）；关闭、客户端未连接、Gateway 初始化/绑定失败时逐次回退既有直连路径。开关解析器由 backend 启动时注册，CLI 直接读取环境变量。**登录、Session 导入、凭据与旧数据格式均不变；手动「立即执行」仍为同步直跑，但其发送操作同样经 Gateway 串行与冷却**。
- **兼容与迁移**：不新增数据库表、不改变 `/data` 目录结构、不迁移旧 JSON/Session；`AccountClientSpec` 仅复用 `get_client` 的凭据与代理解析口径（设备字段当前无调用入口，保持默认）。新旧客户端缓存键、`file`/`memory` 模式隔离与引用计数语义保持原样（ADR-011 决策继续有效）。
- **回滚**：`APP_GATEWAY_ENABLED=false`（或全局设置 `gateway_enabled: false`）重启即恢复全部直连路径；无需回滚数据或回退版本。
- **已知边界**：`Message.click` 兜底、部分只读历史扫描、插件上下文内的直接客户端调用，以及关键词监听 continue 动作里的按钮回调请求仍走 SDK 既有链路（任务级账号锁仍保证同账号任务串行）；`UpdateDispatcher` 维持现有统一入口，未在本批强拆监听。同账号 `file`/`memory` 双模式仍按 ADR-011 保持独立 Actor（写锁不跨模式共享），但账号 FloodWait 冷却按账号名共享（保护同一账号），避免提前合并会话；FloodWait 超过 300 秒时不再在发送调用内长时间阻塞，而是以 `FloodWaitActiveError`（含整数 `value` 与 `retry_after_seconds`）记录账号冷却并快速失败，由任务级失败分类与冷却策略接手（300 秒与既有 `call_with_retry(max_flood_wait=300)` 对齐；捕获原始 Pyrogram `FloodWait` 类型的自定义代码需改用共享解析器）。

---

## 7. 数据权威来源（Source of Truth）治理总表（Batch 2b 确立）

| 数据类别 | 当前权威来源 | 同步/镜像与访问层状态 | 迁移状态 | 下一步与 Cutover 前置条件 |
|---|---|---|---|---|
| **用户认证与登录审计** (`users`, `login_logs`) | **SQLite / PG DB** | SQLAlchemy ORM 直接读写 | 已在 DB 权威 | 保持不变 |
| **Schema 版本与迁移账本** (`schema_version`, `storage_migration_*`) | **SQLite / PG DB** | 经 `MigrationLedgerRepository` + `UnitOfWork` | 已在 DB 权威 | 保持不变 |
| **通配任务删除墓碑** (`wildcard_tombstones`) | **SQLite / PG DB** | 已收口至 `WildcardTombstoneRepository` + `UnitOfWork`（带进程内降级镜像） | **已在 DB 权威** | 保持不变 |
| **签到任务配置** (`signs/*/*/config.json`) | **JSON 文件**（主写） | `sign_task_crud` 经 `PersistenceBridge` 实时镜像至 `TaskRepository`；`StorageMigrationOrchestrator` 已通过真实配置 dry-run + shadow-read + rollback 演练 | **过渡镜像期**（JSON 主写 + ORM 镜像） | 待全量一致性校验与主人拍板后再执行 Controlled Cutover；**禁止自动删旧 JSON** |
| **签到运行历史** (`history/*.json`, `_recent_index.jsonl`) | **JSON / JSONL**（主写） | `SignTaskHistoryStore` 经 `PersistenceBridge` 幂等镜像至 `TaskHistoryRepository` | **过渡镜像期**（JSON 主写 + ORM 镜像） | 待历史查询接口切流至 `TaskHistoryRepository` 索引分页，保留旧 JSON 归档 |
| **通知出站队列 / 插件 KV** (`notification_outbox.db`, `plugin_storage.db`) | **独立 SQLite**（WAL + `BEGIN IMMEDIATE`） | 各自独立轻量封装，已开启 WAL | 独立 DB 权威 | 单容器默认保持独立防写锁互相干扰；多实例 PG 模式再评估收敛 |
| **账号、凭据、全局设置、模板、数据字典、JEV 记录、监听游标** | **JSON 文件**（`accounts.json` 等） | 尚未迁入主库 ORM；已修复 `api_hash`/`configured_api_hash` 导出脱敏与 `SemanticStore` 只读路径 | JSON 权威（待后续批次） | 结合安全与业务优先级按需引入 `AccountRepository` / `CredentialRepository` |
| **Session 文件、运行工件、备份归档、图片缓存** | **文件系统**（`/data/sessions`, `run_artifacts`, `backups`） | 文件系统原生适合大对象与 Pyrogram SQLite | 长期保持文件系统 | 保持文件系统存储与 `.spbak` 校验兼容 |
| **活跃运行态、调度补偿、熔断状态** | **进程内存** | 部分已接入 `RunManager`（Batch 1） | 待 Batch 3 / Batch 5 持久化 | Batch 3 落地 Durable Checkpoint；Batch 5 落地持久化队列与计划时间 |

---

## 8. 当前接线状态总表（基于 dev 源码）

下表以当前 `dev` 源码实现为准，逐项说明下一代架构组件的真实生产接线程度、保留原因与运行限制（不改变默认策略）：

| 组件 / 抽象 | 源码位置 | 当前接线状态 | 说明与已知限制 |
|---|---|---|---|
| **Runtime Foundation**（生命周期/任务监督/资源管理/诊断） | `tg_signer/runtime/`、`backend/main.py` | **已接入** | 启动/关闭、后台任务监督、事件循环延迟与只读诊断 `/api/ops/runtime-diagnostics`、`/api/runtime/*` 已进入默认运行路径 |
| **Persistent Execution Queue & Worker** | `backend/services/execution_queue_runtime.py`、`backend/infrastructure/queue/`、`backend/scheduler/trigger_idempotency.py` | **已接入（可回退）** | 调度触发经幂等键写入 SQLite `execution_queue`，由持调度锁实例的 Fencing Worker 消费；`execution_queue_enabled=false` 或 `APP_EXECUTION_QUEUE_ENABLED=false` 回退直接派发 |
| **Durable PulseFlow（检查点 + 副作用回执）** | `backend/services/durable_execution.py`、`tg_signer/core/flow_durable*.py`、`tg_signer/core/flow_checkpoint_adapter.py` | **已接入（Worker 默认，可回退）** | 队列 Worker 默认经 `DurableExecutionController.prepare -> run_task_with_logs -> conclude` 执行，PulseFlow 默认走 `run_pulseflow_with_checkpoints`；`durable_execution_enabled=false` 或 `APP_DURABLE_EXECUTION_ENABLED=false` 回退直接执行。手动「立即执行」保持同步直跑 |
| **Telegram Gateway（借用式 AccountActor）** | `tg_signer/core/gateway/runtime.py`、`tg_signer/core/runtime.py`、`tg_signer/core/signer_runner.py`、`backend/services/keyword_monitor/runtime.py` | **已接入（默认执行路径，可回退）** | 启动注册 Gateway 开关解析器；签到、PulseFlow 与关键词监听写/读默认经 `gateway_runtime.ensure_binding` 借用 `AccountActor`；`gateway_enabled=false` / `APP_GATEWAY_ENABLED=false` 或绑定失败时回退直连 |
| **Unified Persistence（UnitOfWork / Bridge / Migration）** | `backend/infrastructure/persistence/`、`backend/core/database.py`（`SCHEMA_VERSION=7`） | **部分接入** | 通配墓碑已在 DB 权威；任务配置与运行历史仍以 JSON 为主写 + ORM 镜像双写；九阶段 `StorageMigrationOrchestrator` 的正式 Cutover 读切换尚未执行（需人工拍板） |
| **Event-Driven（ModularEventBus / Outbox）** | `tg_signer/runtime/events/`、`backend/infrastructure/events/` | **部分接入** | SSE/通知/关键词命中/ChatOps 桥接已向 `ModularEventBus` 发布；`/api/events` 等消费方仍订阅既有本地总线，部分集成事件暂无生产订阅者 |
| **Decision Engine（L0 / L1 / L2 / L3）** | `tg_signer/decision/`、`tg_signer/semantic/service.py` | **部分接入** | 生产路径 `SemanticService.evaluate` 默认仅允许 `(L1_JEV, L3_SAFE_STOP)`；L0 规则与 L2 LLM Provider 已有组件与单测，未在默认策略启用 |
| **Plugin Architecture（Manifest / 生命周期）** | `tg_signer/plugins/manager.py`、`tg_signer/core/plugin_runtime.py` | **部分接入** | Manifest、权限边界与运行记录已接入；实际执行仍走 `PluginProcessHost`，`PluginLifecycleManager.invoke` 为组件级未替换旧执行链 |
| **DurableWaitScheduler** | `backend/infrastructure/persistence/flow_adapters.py` | **组件级** | `claim_due_waits` 仅由组件/故障注入测试调用，未接入默认 durable 路径；**运行限制**：长等待步骤执行期间会占用默认有界 Worker 槽位与账号锁 |
| **PersistentSchedulePlanner** | `backend/scheduler/schedule_planner.py` | **组件级** | 仅由单测覆盖，生产调度仍由 APScheduler + Trigger Idempotency Key 驱动，保留作后续调度计划持久化扩展点 |
| **UpdateDispatcher 监听接入（`set_update_dispatcher`）** | `backend/services/keyword_monitor/runtime.py`、`backend/infrastructure/events/bridges.py` | **组件级** | `set_update_dispatcher` 暂无生产调用方；关键词监听与签到仍维持各自既有更新接收入口 |
| **RuntimeSettingsProvider** | `tg_signer/runtime/settings.py`、`tg_signer/runtime/lifecycle.py` | **预留** | 仅由 `RuntimeContext` 构造保存，全仓暂无 `.settings.get*` 读取方；生产运行时设置当前统一由 `backend/services/runtime_settings.py` 与 `tg_signer/reply_settings.py` 提供 |

### PERS-4 任务配置读取切流

默认从 JSON 读取。回填完成后，先用 `cutover(run_id, apply=False)` 校验镜像。预览返回 `preview_only=true`，状态文件保持原样。显式调用 `cutover(run_id, apply=True)` 会重新扫描并核对当前任务配置，校验通过后原子写入切流标记。运行时的 `migration_mode` 和 `task_storage` 随已生效的标记报告 `json` 或 `orm`。旧版标记仍按 JSON 模式处理。

ORM 模式从 `SignTaskModel.config_json` 读取账号目录下的任务配置。任务目录继续决定成员和所有权，旧版单层任务目录沿用 JSON。镜像不可用、缺失、损坏或落后于文件时回读 JSON，并记录告警及进程累计次数。任务配置继续双写并长期保留 JSON。`revert()` 只切回 JSON 读取，任务文件、镜像行和迁移账本均保留。销毁性批次回滚需要先恢复 JSON 读取。

在项目根目录使用当前配置指向的任务目录和数据库。回填前可运行以下命令。

- `python -m tools.migrate_json_to_orm --preflight` 检查源目录，并按现有数据库迁移流程准备目标表结构。检查通过退出码为 0，未通过为 1。
- `python -m tools.migrate_json_to_orm --backup BACKUP_DIR` 将源任务 JSON 和 SHA-256 清单复制到指定目录下的独立批次目录。备份只访问文件系统。
- `python -m tools.migrate_json_to_orm --dry-run` 只扫描源任务目录。

以下命令可检查回填结果。

- `python -m tools.migrate_json_to_orm --verify` 汇总 JSON 任务数及匹配数。
- `python -m tools.migrate_json_to_orm --shadow-read` 列出缺失、配置哈希及索引字段差异。

两者均从 JSON 向 ORM 单向核对配置内容及索引字段，兼容 JSON 排版差异。退出码 0 表示一致，1 表示存在差异或源文件解析失败，2 表示参数或环境错误。

- `python -m tools.migrate_json_to_orm --cutover RUN_ID` 预览切流。
- `python -m tools.migrate_json_to_orm --cutover RUN_ID --apply` 校验并切流。
- `python -m tools.migrate_json_to_orm --revert` 恢复 JSON 读取。

在同一工作目录串行执行迁移命令。切流标记与任务目录共享工作目录，各进程在后续配置读取时重新检查标记。

签到历史与轻量索引、ORM 镜像不一致时，使用 `python tools/reconcile_task_history.py [--history-dir DIR] [--account NAME] [--task NAME] [--run-id ID]` 只读对账；确认后加 `--apply` 重建索引并补齐缺失 ORM 镜像，历史 JSON 保持原样。
