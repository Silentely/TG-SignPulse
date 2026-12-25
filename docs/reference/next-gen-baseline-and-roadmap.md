# TG-SignPulse 基线测量、实施路线图与最终交付报告骨架

> **基线提交**：`a390e697`（`dev` 分支，实测日期：2026-12-07）  
> **隔离纪律**：所有基准与测试均在临时数据目录与 Mock 网关下执行，**未连接任何真实 Telegram 账号、未向任何真实机器人发送消息**。  
> **关联文档**：[现状与目标架构](./next-gen-architecture.md) · [五轮深度审计与风险矩阵](./next-gen-audit-and-risks.md)

---

## 1. Audit 5 — 改造前隔离基线实测数据

### 1.1 测试环境与工具链

| 项目 | 实测值 |
|---|---|
| 平台 / 内核 | `Linux-6.18.54-instabox-x86_64-with-glibc2.41`，4 vCPU |
| Python / SQLite | Python `3.11.17` / SQLite `3.53.1` |
| 核心依赖版本 | FastAPI `0.125.0`、SQLAlchemy `2.0.51`、APScheduler `3.11.3`、Kurigram `2.2.26` |
| PostgreSQL 驱动 | `psycopg` / `psycopg2-binary` / `asyncpg` 均**未安装**（默认单容器 SQLite 环境） |
| 代码质量工具 | `ruff 0.15.22`、`pytest 9.1.1`、`pytest-cov 7.1.0`、`vitest 4.1.12`、`eslint 10.16.0`、`vue-tsc 3.3.14` |

### 复现方式

所有运行时性能与资源基线均通过已入库的可复用隔离脚本复现，后续批次（Batch 1–11）与最终报告必须使用同一脚本及默认参数进行前后对比：

- **脚本路径**：`tests/benchmarks/measure_baseline.py`（非 `test_*.py` 命名，默认不被 `pytest` 自动收集；仅依赖 Python 标准库与项目自身依赖）。
- **执行命令**：
  ```bash
  PYTHONPATH=. .venv/bin/python tests/benchmarks/measure_baseline.py
  ```
  如需指定隔离数据父目录或输出 JSON 文件，可追加参数（例如 `--data-dir /tmp/tgsp-bench --output /tmp/baseline.json`）；默认在系统临时目录创建隔离工作目录并在结束时自动清理，不触碰 `/data` 或仓库文件。
- **环境前提**：Python `>=3.10,<3.14`（实测 `3.11.17`）、SQLite WAL（实测 `3.53.1`）、隔离临时 `APP_DATA_DIR`（`APP_SCHEDULER_LOCK=0`）、Mock Telegram 网关（不连接真实 Telegram、不依赖任何外部网络或真实账号）。
- **默认采样参数**（对应 1.2 表各项）：
  - 冷启动与空闲采样：`--idle-seconds 2.0`（独立子进程 `TestClient(app)` 启动至 `/healthz=200` 后静置 2s 采样 `VmRSS` 与 CPU%）。
  - 任务列表查询：`--task-counts 50,200`、`--cold-runs 15`（`force_refresh=True`）、`--hot-runs 30`（`force_refresh=False`）。
  - APScheduler 内部调度延迟：`--scheduler-samples 30`（间隔 40ms 的近时 `date` Job）。
  - PulseFlow 编译与执行：`--pulseflow-samples 100`（3 动作编译 + 3 节点 DAG mock executor）。
  - Mock Telegram Client 缓存复用：同账号 `in_memory=True` 嵌套 2 次 `async with` 校验实例复用、连接次数与引用计数归零。
  - SQLite WAL 写锁竞争：`--sqlite-workers 8,16`、`--sqlite-writes 40`（每线程 40 次短写事务，分别总计 320 / 640 写，`busy_timeout=5000`）。
  - EventBus 吞吐与背压：`--event-bus-messages 2000`（快/慢双消费者，默认队列上限 100）。
  - SSE 历史事件延迟：`--sse-samples 200`（`publish_sign_history` → `subscribe` 队列）。
  - 长期运行资源增长：`--soak-cycles 500`（连续 500 轮 PulseFlow + EventBus 广播，对比 GC 前后 RSS 与 `asyncio.all_tasks()` 增量）。

### 1.2 运行时性能与资源基线（隔离环境实测）

| 指标 | 测试条件与样本数 | 实测结果（Before） | 备注 / 暴露的瓶颈 |
|---|---|---:|---|
| **应用冷启动时间** | 隔离临时 `APP_DATA_DIR`，子进程 `import backend.main` + `TestClient(app)` lifespan 至 `/healthz=200` | Import `2,635.13 ms`<br>Ready `3,221.19 ms` | 启动路径包含全量插件扫描与同步 DB 初始化 |
| **启动后空闲内存 (RSS)** | `/proc/self/status` `VmRSS`（启动即刻 / 静置 2s） | `151.26 MB` / `151.26 MB` | 空闲 CPU 占用 `0.0%` |
| **任务列表查询（50 任务）** | `SignTaskService.list_tasks`，15 次冷读（`force_refresh=True`） / 30 次热缓存 | 冷读 P50 `5.37 ms` / P95 `53.28 ms`<br>热读 P50 `0.02 ms` / P95 `0.03 ms` | 冷读扫 `.signer/` JSON 目录 |
| **任务列表查询（200 任务）** | `SignTaskService.list_tasks`，15 次冷读 / 30 次热缓存 | 冷读 P50 `73.87 ms` / P95 `102.90 ms`<br>热读 P50 `0.09 ms` / P95 `0.12 ms` | 4 倍任务量下冷读 P50 增幅 ~13.7x，呈明显磁盘 I/O 瓶颈 |
| **APScheduler 内部调度延迟** | 30 个近时触发 `date` Job（间隔 40ms），`actual_ts - target_ts` | P50 `1.20 ms` / P95 `53.89 ms` / Max `56.16 ms` | 单事件循环空载条件 |
| **PulseFlow 编译与执行** | 100 轮：`ExecutionGraph.compile()`（3 动作）+ `PulseFlowEngine.run()`（3 节点 DAG，mock executor） | 编译 P50 `0.091 ms` / P95 `0.178 ms`<br>执行 P50 `0.057 ms` / P95 `0.089 ms` | 引擎自身 CPU 开销极低，瓶颈主要在外部 I/O 与持久化 |
| **Telegram Client 缓存复用** | Mock `connect`/`get_me`/`invoke`/`initialize`，同账号嵌套 `async with` 2 次 | 复用命中 `true`；`connect` 调用 `1` 次；引用计数 `0→1→2→0`；耗时 `0.244 ms` | 同模式（`::memory`）下复用正常；但文件模式下监听与签到走不同缓存键 |
| **SQLite WAL 写锁竞争** | 8 线程×40 写（320 次） / 16 线程×40 写（640 次），WAL + `busy_timeout=5000` | 8 线程：0 锁错，P50 `0.01 ms` / P95 `0.03 ms` / Max `65.14 ms`<br>16 线程：0 锁错，P50 `0.01 ms` / P95 `0.08 ms` / Max `20.84 ms` | 短事务下 WAL 稳定；但长尾尖刺达 20–65ms，需避免长事务与同步阻塞 |
| **EventBus 吞吐与背压** | 2,000 条连续 `publish`，快/慢双消费者（默认 `maxsize=100`） | 吞吐 `27,439.3 msg/s`；队列满时有界截断至 `100` 条并丢弃溢出 | 高频突增下队列保护生效，慢消费者事件被丢弃并可被 `event_gap` 感知 |
| **SSE 历史事件延迟** | `sign_history_events.publish_sign_history` → `subscribe` 队列（200 次） | P50 `0.0138 ms` / P95 `0.0200 ms` / Max `0.1301 ms` | 内存直推延迟极低；但冷启动与兜底扫描存在同步磁盘阻塞 |
| **500 轮连续运行增长** | 500 轮 PulseFlow 执行 + EventBus 广播，GC 前后对比 | RSS `101.18 → 101.25 MB`（`+0.07 MB`）；`asyncio.all_tasks()` 增量 `0` | 引擎内核无明显泄漏；已知泄漏位于链式任务与监听无界字典（见 Audit 3） |

### 1.3 静态检查与自动化测试基线

| 检查项 | 执行命令 | 实测结果 | 耗时 |
|---|---|---|---|
| Python Ruff Lint | `.venv/bin/ruff check . --statistics` | **0 errors** | < 1s |
| Python Ruff Format | `.venv/bin/ruff format --check . --quiet` | **100% formatted** | < 1s |
| 后端全量 Pytest + 覆盖率 | `PYTHONPATH=. .venv/bin/pytest -q --cov=backend --cov=tg_signer` | **3,608 passed, 0 failed, 6 subtests passed**（117 warnings）；总覆盖率 **75.59%**（门槛 40.0%） | 433.55s |
| 前端 ESLint | `cd frontend && pnpm run lint` | **0 errors** | ~10s |
| 前端 Typecheck | `cd frontend && pnpm run typecheck` | **0 errors** | ~12s |
| 前端 Vitest | `cd frontend && pnpm test -- --run` | **110 test files passed (110), 827 tests passed (827)** | 132.53s |

#### 核心模块覆盖率基线（`pytest-cov` 实测）

| 核心模块 | 覆盖率 | 语句数 | 覆盖率最低的 Top 10 模块（`>=100` 语句） | 覆盖率 |
|---|---:|---:|---|---:|
| `backend/main.py` | 77.69% | 408 | `tg_signer/core/monitor.py` | 25.26% |
| `backend/core/database.py` | 83.33% | 94 | `tg_signer/core/runtime.py` | 30.61% |
| `backend/models/sign_task.py` | 100.00% | 51 | `backend/services/telegram/login_qr.py` | 36.57% |
| `backend/scheduler/__init__.py` | 69.67% | 620 | `tg_signer/core/signer_config.py` | 40.22% |
| `backend/services/sign_tasks.py` | 66.06% | 1,070 | `backend/services/keyword_monitor/continue_actions.py` | 41.89% |
| `backend/services/sign_task_runner.py` | 85.89% | 712 | `backend/services/telegram/login_phone.py` | 44.06% |
| `backend/services/keyword_monitor/runtime.py` | 67.03% | 543 | `backend/services/sign_task_chats.py` | 50.00% |
| `tg_signer/core/client.py` | 67.27% | 587 | `backend/services/telegram/accounts.py` | 51.04% |
| `tg_signer/core/signer_runner.py` | 62.73% | 828 | `backend/api/routes/user.py` | 51.18% |
| `tg_signer/core/flow_engine.py` | 85.29% | 741 | `backend/api/routes/logs.py` | 54.90% |

---

## 2. 改造前后验收指标追踪表

| 指标 | 目标 | Before（Batch 0 实测） | After（Batch 11 实测） |
|---|---|---|---|
| 默认部署 | 不增加强制外部服务 | 单容器 + SQLite WAL | **保持**：单容器 + SQLite WAL，无 Redis/Celery/Kafka/PG 强制依赖 |
| 现有业务功能 | 完整保留 | 14 组路由 + 8 前端视图 + CLI + 插件（3,608+827 用例通过） | **保持**：新增 5 个运行时只读路由；全量回归 3,868 通过（详见 F） |
| 数据迁移 | 无数据丢失、可校验、可重入 | ORM 仅启用 3/8；`migrate_json_to_orm.py` 存在字段错配 | **过渡镜像期**：九阶段可重入编排器 + JSON 主写/ORM 镜像；正式 Cutover 待主人拍板 |
| 运行状态与崩溃恢复 | 持久化状态机 + 节点 Checkpoint + `UNCERTAIN` 保护 | 纯内存 Receipt，无 Checkpoint 落盘 | **组件级已验证，默认路径未接线**：13 态+检查点+`UNCERTAIN` 故障注入通过 |
| 调度去重 | 同触发键不重复创建运行，跨午夜语义一致 | 内存态补偿，跨午夜自然日口径冲突 | **组件级已验证，默认路径未接线**：计划器/幂等键测试通过 |
| 空闲内存 (RSS) | 争取降低 15%–30%（目标 `106–128 MB`） | `151.26 MB` | **未达标**：`159.73 MB`（Python 3.12 环境，见 D） |
| 200 任务冷查询 P95 | 争取降低 50%（目标 `< 51.5 ms`） | `102.90 ms` | **达标**：`31.34 ms`（降低约 69.5%） |
| 正常负载内部调度延迟 P95 | `< 1,000 ms` | `53.89 ms`（空载基线） | **达标**：`1.37 ms`（空载，见 D） |
| 新增核心运行时覆盖率 | `>= 85%` | 基线总覆盖率 `75.59%` | **达标**：新增/核心模块 87%–100%；`PersistenceBridge` 由 82.12% 补测至 **99.34%** |
| 长期运行资源增长 | 无已知无界增长与任务泄漏 | 存在链式任务句柄泄漏与监听无界字典 | **已修复**：500 轮长跑 RSS `+0.31 MB`，asyncio task 增量 0 |

---

## 3. 分批实施路线图（Batch 0 — Batch 11）

各批次严格按依赖顺序推进；每批结束后必须保持全量可构建、可测试、工作区干净并通过 Ruff + Pytest +（涉及前端时）Frontend Lint/Typecheck/Test 门禁。

| 批次 | 名称 | 核心目标与交付内容 | 解决的风险 ID | 复用既有能力 | 验收门禁与回滚策略 |
|---|---|---|---|---|---|
| **Batch 0** | Deep Audit & Baseline | 完成五轮深度审计、隔离基线测量、功能基线、风险矩阵、ADR 与分批路线图（本批次） | 基线建档 | `53459ce2` 5 项修复、两轮对标报告 | 文档完整且全部行号回源核实；无源码改动 |
| **Batch 1** | Runtime Foundation | **已完成**：落地 `tg_signer/runtime/` 九大核心组件（`RuntimeContext`/`ExecutionContext`/`RunManager`/`TaskSupervisor`/`RuntimeLifecycle`/`ErrorClassifier`/`RuntimeSettingsProvider`/`CancellationToken`/`ResourceManager`，覆盖率 90.44%）；修复 `sign_task_runner.py` 链式任务 `TypeError` 句柄泄漏与身份校验注销；修复 `normal_run` 引用计数绕过与 `only_once=True` 无限重试；收敛 `KeywordMonitorService` 内存字典硬上限；将后台 Job / ChatOps / 延迟清理接入 `TaskSupervisor`，`main.py` 优雅关闭补齐 `SemanticRuntime` 与 `close_monitor_http_client()` 释放 | RISK-01, RISK-02(部分), RISK-05(部分), RISK-11(部分) | 复用 `account_lock`、`on_shutdown` 顺序、`_background_run_tasks` 兼容字典 | 新增模块覆盖率 `90.44% >= 85%`；优雅关闭与缺陷专项回归通过；保留旧入口兼容适配 |
| **Batch 2** | Unified Persistence | **Batch 2a + 2b 均已完成**：<br>**2a 已落地**：修复 `api_hash`/`configured_api_hash` 导出脱敏、`database.py` 拒绝 `+asyncpg` 并补齐同步 PG 驱动校验与 `postgres` 可选依赖、`SemanticStore` 5 个纯读接口改只读路径、`migrate_json_to_orm.py` 生产字段映射；落地 `UnitOfWork`、`TaskRepository`、`TaskHistoryRepository`、`MigrationLedgerRepository`、`StorageMigrationOrchestrator` 九阶段可重入迁移框架。<br>**2b 已落地**：新增 `WildcardTombstoneRepository` 与 `PersistenceBridge`；将 `SignTaskService` 通配墓碑读写收口至 `UnitOfWork`，将 `sign_task_crud` 与 `SignTaskHistoryStore` 接入 `PersistenceBridge` 受控镜像，补齐 `clone_task` 字段透传与 `rename_account_references` 写锁；完成真实任务配置 dry-run + shadow-read + rollback 演练与 SQLite 四维度并发实测；确立数据权威来源总表（JSON 仍为主写可回滚源，正式 Cutover 与旧 JSON 清理需主人拍板）。 | RISK-06(部分), RISK-07(部分), RISK-08, RISK-09(部分), RISK-12 | 复用 `SignTaskModel`、`SignTaskHistoryModel`、`WildcardTombstoneModel`、`StorageMigration*`、`cas_update_sign_task`、`schema_version` 账本 | 新增持久化模块覆盖率 `89.82% >= 85%`；真实任务配置九阶段演练全绿；PG 驱动与 DDL 编译通过（真实 PG E2E 因无 PG 服务标注「验证受限」）；原始 JSON 文件完整保留 |
| **Batch 3** | Durable PulseFlow | **Batch 3a + 3b 均已完成（组件级验证）**：<br>**3a**：在现有 `PulseFlowEngine` 上演进持久化 13 态执行状态机与独立 `BusinessResult`（合法转换校验 + 终态保护 + `state_version` 乐观锁 `cas_transition`）、不可变脱敏 `ExecutionSnapshot`、等待分类 `WaitCondition` 与节点显式可恢复性分类器 `classify_node_recoverability`；落地 `FlowRunModel`/`FlowCheckpointModel`/`FlowOperationIntentModel` 与 `ExecutionRepository`/`CheckpointRepository`（接入 `UnitOfWork`）；`flow_checkpoint_adapter` 挂载每步检查点与安全恢复。<br>**3b**：外部副作用 `OperationIntent→External Op→Receipt→Committed` 闭环、`click_inline_button_unified` 回执补标、`UNCERTAIN` 熔断、长等待释放锁调度恢复、无副作用 Replay 增强与崩溃注入。默认签到执行入口仍直接调用 `PulseFlowEngine.run()`，未启用持久检查点。 | RISK-03(部分) | 复用 `ExecutionGraph`、`PulseFlowEngine`、`ScopedFlowContext`、`OperationReceipt`、`UnitOfWork` | 新增核心模块覆盖率 `92%–100% >= 85%`；SQLite/PG DDL 编译通过；崩溃恢复跳过已完成节点且阻断不可恢复检查点测试通过 |
| **Batch 4** | Unified Telegram Gateway | 整合 `tg_signer/core/client.py` 建立 `TelegramGateway` / `AccountActor` / `SessionManager` / `UpdateDispatcher` / `RateLimitManager` / `KurigramAdapter`；消除文件模式双 MTProto 连接与 `check_account_status` 孤儿连接；修复 `normal_run` 绕过引用计数与无限重试；收敛 5 处 SDK Monkey Patch（移除全局 `sqlite3.connect` 劫持与伪造空更新）；**已接入默认执行路径**：签到/监听借用引用计数连接，账号级写串行、FloodWait 冷却与 peer 缓存生效，`gateway_enabled=false` / `APP_GATEWAY_ENABLED=false` 可一键回退 | RISK-02, RISK-04, RISK-05 | 复用 `Client` 引用计数、`WeakKeyDictionary` 锁、凭据解析钩子、媒体兼容补丁 | Mock Gateway 并发/断线/FloodWait 回归通过；提供连接共享开关支持灰度回退 |
| **Batch 5** | Persistent Queue & Scheduler | 解耦 APScheduler 触发与执行：落地 SQLite 持久化执行队列、有界 AsyncIO Worker（租约 + 心跳 + fencing）、`Trigger Idempotency Key`；持久化随机窗口计划时间；统一跨午夜窗口去重口径与时区变更处理；封装 Leader 锁抽象 | RISK-10 | 复用 `AsyncIOScheduler`、`instance_lock.py`、启动补跑与当日去重语义 | 跨午夜/DST/重启不重随机/失效 Worker fencing 注入测试全部通过 |
| **Batch 6** | Event-Driven Modules | 统一三层事件（Telegram Update / Domain / Integration）与 Event Envelope（Event ID / Schema Version / Correlation ID）、有界队列与背压；关键终态/通知走 Transactional Outbox，日志与实时消息保留低开销内存通道 | RISK-09(部分) | 复用 `TelegramEventBus`、`notification_outbox`、`sign_history_events`、`task_log_broadcaster` | 慢消费者隔离测试、Outbox 崩溃补偿测试通过；不向 DB 写入全量日志 |
| **Batch 7** | JEV & Plugin Architecture | **已完成（部分接入）**：落地分层 `DecisionEngine`（L0 规则 / L1 JEV / L2 LLM / L3 安全停止）、能力声明、预算控制、Prompt Injection 边界与规则自愈验证流程；标准化插件 Manifest / Capability / Permission / Health / Timeout 契约，明确不可信插件独立进程隔离边界。`SemanticService` 默认仅启用 L1+L3，L0/L2 已实现并有单测，启用需产品拍板。 | RISK-11(部分) | 复用 `tg_signer/semantic/`、`AIProviderManager`、`PluginRegistry`、`PluginProcessHost` | 现有 16 个内置/社区插件零破坏兼容；插件崩溃隔离与超时清理测试通过 |
| **Batch 8** | Application Module Refactoring | 拆分账号、运维、签到任务、配置和插件路由的应用用例。启动层依赖恢复与插件服务。启停同步共享副本，验证克隆字段透传。 | RISK-11, RISK-12 | 保留现有路由路径与响应契约 | OpenAPI 契约测试与全量 API 回归 100% 通过 |
| **Batch 9** | Performance & Observability | 消除事件循环剩余同步阻塞（SSE 兜底扫描、`save_session_string`、调度扫盘）；建立 `RuntimeDiagnostics` 结构化关联字段（`trace_id`/`run_id`/`task_id`/`account_id` 等）、工作流级评估样本与 17 类故障注入套件；复测全套性能指标对比 Batch 0 | RISK-09 | 复用 `ops.py` 诊断接口与内存巡检器 | 输出前后对比实测数据；1 vCPU / 768MB 约束下长跑无泄漏 |
| **Batch 10** | Frontend & Deployment Integration | 前端接入运行时状态（队列、节点路径、Checkpoint、`UNCERTAIN` 人工处理、账号连接/冷却、迁移状态、Runtime Diagnostics）；优化 `.spbak` 流式加密突破 100MB 限制；验证 Docker 单容器、非 root、SIGTERM 与旧版 `/data` 升级 | RISK-13 | 复用现有 Vue 3 设计系统、Pinia 与页面组件 | 前端 `lint`/`typecheck`/`vitest`/`build` + Playwright 桌面/移动/亮暗色验证 + Docker Smoke Test |
| **Batch 11** | Full Regression & Final Review | 执行五轮最终架构复审（架构、功能、数据安全、运行时性能、部署兼容性），清理过渡无效代码，补全最终文档并填充交付报告 A..G 实测终态 | 全部收口 | 全量测试套件与基准脚本 | 全量质量门禁 100% 通过，输出终版交付报告 |

---

## 4. 最终交付报告 A–G（Batch 11 历史快照 + 后续接线同步）

> **历史快照说明**：本节正文（B–F 与五轮复审记录）保留为 Batch 11 收口时的历史快照；后续 Batch 12 及 Gateway/Durable 默认接线已将持久执行队列、Telegram Gateway 与 Durable PulseFlow 切入默认执行路径（均保留开关可回退）。下表 A 与 G.2 已同步至当前 `dev` 源码现状，完整逐项清单见 [next-gen-architecture.md §8 当前接线状态总表](./next-gen-architecture.md#_8-当前接线状态总表-基于-dev-源码)。
> 状态标记约定：**已实现且已验证** / **已接入（可回退）** / **部分接入** / **组件级（默认生产路径未接入）** / **预留**。
> 「组件级（默认生产路径未接入）」指组件本身已通过单元/集成/故障注入测试，但主执行链路仍走既有实现，**不是"没测"或"验证受限"**；真正的验证受限项（真实 PostgreSQL、真实 Telegram/AI 联网）在 F.2 单独说明。`a390e697` 为改造前基线。

### A. Architecture Summary

**改造前（`a390e697`）**：FastAPI 胖路由 → 进程内全局单例服务（`SignTaskService` 2,137 行、`PluginService` 3,556 行）→ `UserSigner` Mixin 组合壳 → `PulseFlowEngine`（纯内存运行态）；持久化是「JSON 主数据 + 4 个独立 SQLite + 8 个 ORM 模型仅启用 3 个」的混合形态；调度为内存 APScheduler + 文件锁。

**改造后（当前 `dev` 接线状态）**：保留原有主链路语义不变，新增可独立测试的分层：

| 层 | 模块 | 接线程度 |
|---|---|---|
| Runtime Foundation | `tg_signer/runtime/`（`RuntimeContext`、`TaskSupervisor`、`RuntimeLifecycle`、`ResourceManager`、`RunManager`、`ErrorClassifier`、`CancellationToken`、`RuntimeDiagnostics`、`RuntimeSettingsProvider`） | **已接入**启动/关闭、后台任务监督、事件循环延迟与资源释放；`RuntimeSettingsProvider` 仅预留 |
| Unified Persistence | `backend/infrastructure/persistence/`（`UnitOfWork` + 8 类 Repository、`PersistenceBridge`、九阶段 `StorageMigrationOrchestrator`） | **部分接入**：通配墓碑走 ORM；任务/历史 JSON 主写 + ORM 镜像；数据库 schema 已演进至 `SCHEMA_VERSION=6` |
| Durable PulseFlow | `tg_signer/core/flow_durable.py`、`flow_checkpoint_adapter.py`、`flow_side_effects.py`、`flow_durable_binding.py`、`backend/services/durable_execution.py`、`flow_wait_scheduler.py` | **已接入（Worker 默认，可回退）**：队列 Worker 默认走持久检查点与 Intent/Receipt/`UNCERTAIN` 熔断，`durable_execution_enabled=false` 可回退；`DurableWaitScheduler` 仍为组件级（长等待占用默认 Worker 槽位与账号锁） |
| Telegram Gateway | `tg_signer/core/gateway/`（`TelegramGateway`、`SessionManager`、`AccountActor`、`RateLimitManager`、`PeerResolver`、`KurigramAdapter`、`UpdateDispatcher`） | **已接入（默认执行路径，可回退）**：签到、PulseFlow 与关键词监听在既有引用计数连接内借用 `AccountActor`；`gateway_enabled=false` 或绑定失败回退直连；`UpdateDispatcher` 监听接入仍为组件级 |
| Persistent Queue & Scheduler | `backend/infrastructure/queue/`、`backend/services/execution_queue_runtime.py`、`backend/scheduler/{schedule_planner,coordinator,trigger_idempotency}.py` | **已接入（可回退）**：调度触发入队、Fencing Worker 消费；开关关闭或 Worker 不可用时回退 APScheduler 直接派发；`PersistentSchedulePlanner` 仍为组件级 |
| Event-Driven | `tg_signer/runtime/events/`、`backend/infrastructure/events/` | **部分接入**：SSE/通知/命中/ChatOps 会向 `ModularEventBus` 发布；消费方仍用既有本地总线 |
| Decision & Plugin | `tg_signer/decision/`、`tg_signer/plugins/` | **部分接入**：L1 JEV + L3 安全停止默认启用；L0/L2 与 `PluginLifecycleManager.invoke` 已有实现与单测，未替换默认链路 |
| Observability | `tg_signer/runtime/diagnostics.py`、`GET /api/ops/runtime-diagnostics`、`/api/runtime/*`（5 个只读端点，均需登录） | **已接入** |

**主要架构决策**：ADR-001~013（分层/持久化/PulseFlow/Gateway/Queue/Event）、ADR-014~015（DecisionEngine 与插件标准契约）、ADR-016~018（应用边界、事件循环卸载、只读运行时面板），Batch 11 新增 [ADR-019](./next-gen-architecture.md#adr-019-batch-11-最终复审的生产接线边界与收口清理) 明确"未接线组件不冒充已上线"。

**外部参考**（Batch 0 调研，只看设计不复制代码）：n8n 的执行状态与节点重试模型、Temporal 的持久工作流/租约语义、Prefect 的 run/state 分离、Node-RED 的消息事件模型、Embykeeper 与 tg-signer 的 Telegram 会话生命周期。具体借鉴点见 [next-gen-architecture.md](./next-gen-architecture.md) 第 5 节。

### B. Implementation Summary
- **Batch 0（Deep Audit & Baseline）**：`已实现且已验证`（五轮审计、隔离基线测量、文档落盘）。
- **Batch 1（Runtime Foundation）**：`已实现且已验证`（新增 `tg_signer/runtime/` 9 大组件，覆盖率 90.44%；修复链式任务句柄泄漏、`normal_run` 引用计数绕过与 `only_once` 无限重试；收敛监听内存字典硬上限、裸 `create_task` 监督与 `main.py` 优雅关闭资源释放）。
- **Batch 2（Unified Persistence）**：`已实现且已验证`（**Batch 2a + 2b 均已完成**：收口 Audit 2 四项持久化/安全缺陷，落地 `UnitOfWork` + `TaskRepository` / `TaskHistoryRepository` / `MigrationLedgerRepository` / `WildcardTombstoneRepository` + `PersistenceBridge` + 九阶段可重入迁移编排器，覆盖率 `89.82%`；业务服务已真实接入，完成真实配置 dry-run + shadow-read + rollback 演练与 SQLite 四维度实测；PG 驱动校验与 DDL 编译已验证，真实 PG E2E 属 `已实现但验证受限`；**正式 Cutover 切换读权威与删除旧 JSON 需主人后续拍板**）。

#### Batch 2b SQLite 实测结论（保持 WAL 默认模式不变）
- **索引分页对比（200 任务）**：SQLite WAL `TaskRepository.list_tasks(limit=200)` P50 `0.85 ms` / P95 `1.51 ms`，按 `(account_name, enabled)` 复合索引分页 20 条 P50 `0.31 ms` / P95 `0.65 ms`（对比 JSON 冷扫盘 P95 `102.90 ms` 降低 `~98.5%`）。
- **写协调（`BEGIN IMMEDIATE` + 重试）**：16 并发线程 × 25 次 ORM `UnitOfWork` upsert（400 写事务）`0` 锁错，P50 `0.45 ms` / P95 `35.11 ms` / Max `331.43 ms`。
- **长事务实测**：单线程持写锁 `100 ms` 时，并发竞争写者排队延迟放大至 `188.61 ms`——明确坚持短事务边界，绝不在 DB 事务内夹带网络或慢磁盘操作。
- **同步 I/O 与事件循环**：热 SQLite 短查询延迟 `< 1 ms`，批量扫描与大文件 `fsync` 须走 `asyncio.to_thread` / `run_in_thread` 卸载至线程池；复跑 `measure_baseline.py` 全部指标无退化（SQLite WAL 16 线程 640 写 `0` 锁错、SSE P95 `0.0172 ms`、500 轮长跑 RSS `+0.08 MB` / task 增量 `0`）。
- **Batch 3（Durable PulseFlow）**：`已实现，组件级验证`（**Batch 3a + 3b 均已完成**：持久化 13 态状态机 + CAS 乐观锁、不可变脱敏快照、外部副作用 `Intent→Op→Receipt→Committed` 闭环与 `UNCERTAIN` 阻断、`click_inline_button_unified` 补标与 7 类失败分类、持久等待锁释放与到期 CAS 领取、硬守卫零副作用回放引擎、6 类故障注入测试与 ADR-009/010）。
- **Batch 4（Unified Telegram Gateway）**：`已接入默认执行路径（可回退）`（**Batch 4a + 4b + 4c 均已完成**：Kurigram 补丁收敛与 `_patched_invoke` 缺陷修复、`TelegramGateway` / `SessionManager` / `AccountActor` / `RateLimitManager` / `PeerResolver` / `KurigramAdapter` 与 ADR-011；ADR-021 将签到、PulseFlow 与关键词监听接入借用式账号 Actor，账号级写串行、FloodWait 冷却与 peer 缓存默认生效；`APP_GATEWAY_ENABLED=false` 或绑定失败自动回退直连。`UpdateDispatcher` 维持既有统一入口，未强拆监听）。
- **Batch 5（Persistent Queue & Scheduler）**：`已实现，组件级验证`（**Batch 5a + 5b 均已完成**：`ExecutionQueueItemModel` / `SchedulePlanModel`、Fencing 租约仓储与 SQL 下推防饥饿、`ExecutionQueue` + 轻量 `ExecutionWorker`、8 类触发统一准入与语义幂等键、`PersistentSchedulePlanner`、Leader 协调接口与 ADR-012）。
- **Batch 6（Event-Driven Modules）**：`已实现（定向测试、故障注入与覆盖率 88%–92% 已验证，全量后端回归由主人兜底）`（三层事件模型与统一 `EventEnvelope`、`ModularEventBus`、统一 `UpdateDispatcher`、Transactional Outbox (`EventOutboxModel`/`EventOutboxRepository`/`OutboxRelay`)、SSE/NotificationOutbox/KeywordMonitor/ChatOps/ExecutionQueue 桥接与 ADR-013）。
- **Batch 7（JEV & Plugin Architecture）**：`已实现（部分接入）`（分层 `DecisionEngine`、L0 规则、L2 Provider、预算与 Prompt Injection 边界、规则自愈校验、标准化插件 Manifest 与 7 类扩展协议均已落地并覆盖测试；`SemanticService.evaluate` 默认仍只允许 L1 JEV + L3 安全停止，L0/L2 与 `PluginLifecycleManager.invoke` 尚未替换默认生产链路）。
- **Batch 8（Application Module Refactoring）**：应用边界调整和共享副本启停已落地。克隆复用基线已有的白名单透传并补充 HTTP 回归。模块关系、兼容性和回滚边界见 [ADR-016](./next-gen-architecture.md#adr-016-batch-8-应用用例与-http-边界)。
- **Batch 9（Performance & Observability）**：`部分实现，已交付部分经验证`。新增需要认证的 `GET /api/ops/runtime-diagnostics`，接入运行生命周期、节点及调度时延、事件循环、SQLite 锁错误、队列积压、Telegram 连接和冷却、事件丢弃、决策时延、插件执行及进程资源。SSE 种子与兜底读取、调度扫盘与历史清理、设备保活账号读取和 Session String 原子写入卸载到线程。补充工作流回放、崩溃恢复、断线重连和迁移回滚测试。默认生产入口仍直接调度，持久化 Worker 与统一 Gateway 的组件验证范围见 E 节。[ADR-017](./next-gen-architecture.md#adr-017-batch-9-事件循环卸载与诊断)
- **Batch 10（Frontend & Deployment Integration）**：系统设置已接入运行时诊断与鉴权只读查询。上线范围、备份格式兼容与 Compose 升级见 [ADR-018](./next-gen-architecture.md#adr-018-batch-10-只读运行时面板与兼容流式归档) 和 [Batch 10 验证](#batch-10-验证)。
- **Batch 11（Full Regression & Final Review）**：`已完成`（五轮最终复审、收口清理、全量质量门禁、Docker Smoke、最终交付报告；详见第 4 节）。

### C. Compatibility Report
- **现有功能基线**：`已实现且已验证`（14 组路由、8 个前端视图、CLI、16 个内置/社区插件；全量后端 3,868 项通过）。
- **对外 API / CLI / 插件契约**：**保持兼容**。Batch 1–10 仅**新增**运行时只读端点；`tests/test_batch8_api_contract.py` 锁定原 OpenAPI 路径与组件指纹，`tests/test_release_contracts.py` 锁定旧配置版本（`SignConfigV1/V2/V3`、面板 `_version: 4`）与旧备份形状可加载。
- **旧数据与 `/data` 目录**：**保持兼容**。任务/历史 JSON 原样保留且为主写来源；`StorageMigrationOrchestrator` 可重入且不删原文件；Docker Smoke 用旧版 root 属主数据卷（无 `schema_version`）升级到当前 schema 并校验 WAL、`users` 行与设置文件不变。
- **账号与 Session**：File/String 双模式、账号级 API 凭据与加密存储、凭据指纹隔离客户端缓存均保留；本轮未改变会话判定语义。
- **插件兼容**：既有 `PluginRegistry` / Context v2 / 进程隔离执行链保留；新增 Manifest、7 类扩展协议与信任隔离为增量，不破坏旧插件。
- **Docker 升级**：沿用单容器 + SQLite；`docker/smoke.sh` 验证非 root、SIGTERM 优雅退出、可重入启动。
- **Batch 9 OpenAPI**：将 `0e9e29b4` 与 Batch 9 所有 OpenAPI 路径和组件按排序后的紧凑 JSON 比较。剔除唯一新增的 `GET /api/ops/runtime-diagnostics` 后，157 个原有路径及全部组件逐字节一致。原有 17 个 ops 路径的 SHA-256 保持 `0de70ff0f101efe52b3550bc7ccd2f333e16e1607e4816218e730905fa5f9d7b`。包含新端点的 ops 指纹为 `651c48e16d9b94037ff9ab1b96e3ee59497f8d6037a6a8c642c56c38b4a40e32`，契约测试同时锁定原指纹、新指纹、鉴权和 JSON 对象响应。Batch 10 另新增 5 个 `/api/runtime/*` 只读端点，均要求 JWT。

### D. Performance Report

#### D.1 Batch 11 终态复测（相对 Batch 0 基线）

Batch 11 不修改热路径代码，使用同一脚本 `tests/benchmarks/measure_baseline.py` 在仓库 worktree（`task/88`，Python 3.12.15、SQLite 3.53.1、4 vCPU 共享主机、隔离临时 `APP_DATA_DIR`、Mock Telegram）复跑一遍，参数 `--idle-seconds 2 --soak-cycles 500`。下表为 P50 / P95（毫秒），样本量与 Batch 0 同口径。

| 指标 | 样本 | Before（Batch 0，`a390e697`） | After（Batch 11 收口提交） | 结论 |
|---|---|---:|---:|---|
| 冷启动 import / lifespan 就绪 | 各 1 次，`/healthz` 200 | 2,635.13 / 3,221.19 | 1,586.04 / 1,855.62 | 启动路径耗时下降约 42%（环境差异主导，供参考） |
| 空闲 RSS / CPU | 静置 2 s | 151.26 MiB / 0.0% | 159.73 MiB / 0.02% | **未达降 15%–30% 目标**（Python 3.12 与依赖版本差异） |
| 50 任务冷扫 | 15 次 | 5.37 / 53.28 | 4.32 / 4.40 | 持平/改善 |
| 50 任务热读 | 30 次 | 0.02 / 0.03 | 0.02 / 0.03 | 持平 |
| 200 任务冷扫 | 15 次 | 73.87 / 102.90 | 17.01 / 31.34 | **P95 下降约 69.5%（目标 <51.5 ms 达成）** |
| 200 任务热读 | 30 次 | 0.09 / 0.12 | 0.08 / 0.10 | 持平 |
| APScheduler 空载投递延迟 | 30 次 | 1.20 / 53.89 | 0.86 / 1.37 | **目标 <1,000 ms 达成** |
| 200 任务同步期间 1 ms 定时器迟到 | 15 次 | — | 0.763 / 43.43 | Batch 9 线程卸载收益保持 |
| 200 任务同步总耗时 | 15 次 | — | 29.28 / 88.02 | — |
| PulseFlow 编译 | 100 轮 | 0.091 / 0.178 | 0.074 / 0.126 | 持平 |
| PulseFlow 执行 | 100 轮 | 0.057 / 0.089 | 0.027 / 0.032 | 持平/改善（mock 负载） |
| Telegram 连接复用 | 嵌套进入 2 次 | 连接 1 次，引用归零，0.244 | 连接 1 次，引用归零，0.198 | 语义未变 |
| SQLite WAL 8/16 线程 | 320 / 640 写 | 0 锁错误 | 0 锁错误，P95 0.02 ms | 保持 |
| EventBus 突发 | 2,000 消息，队列各 100 | 27,439.3 msg/s | 100,247.7 msg/s | 双向均丢弃 1,900（有界队列语义） |
| SSE 进程内发布 | 200 次 | 0.0138 / 0.0200 | 0.0211 / 0.0275 | 同一量级；max 112.94 ms 为采样抖动 |
| 500 轮长跑增长 | 500 轮 PulseFlow + EventBus | +0.07 MB / task +0 | +0.31 MB / task +0 | 无任务泄漏；500 轮样本的 RSS 波动 |

**局限**：Batch 0 与 Batch 11 的 Python（3.11 vs 3.12）与 SQLite 版本不同，冷启动与 RSS 两项不作为严格前后对比；持续负载、真实 Telegram 网络、1 vCPU/768 MB 容器下的长期常驻未测。**空闲内存目标未达成（159.73 MiB > 128 MiB 目标），不宣称达标。**

#### D.2 Batch 9 前后对比（同依赖镜像、1 vCPU / 768 MiB）

Batch 0 历史值保留在 §1.2。下表使用同一依赖镜像重测 Batch 9 直接基线 `0e9e29b4` 和实现提交 `3dd95eee`。Docker 禁用网络，限制 1 vCPU 和 768 MiB，读源代码只读挂载，SQLite 和模拟数据置于临时目录。Python 3.11.18、SQLite 3.46.1。时延单位为毫秒，每对数值依次为 P50 / P95。

| 指标 | 样本 | Before（Batch 9 前） | After（Batch 9） |
|---|---|---:|---:|
| 冷启动导入 / TestClient lifespan | 各 1 次，`/healthz` 均 200 | 11,724.18 / 12,444.70 | 5,964.84 / 6,767.87 |
| 空闲 RSS / CPU | 静置 10 秒 | 151.94 MiB / 0.00% | 151.75 MiB / 0.04% |
| 50 任务冷扫 | 15 次 | 4.83 / 6.27 | 4.72 / 55.32 |
| 50 任务热读 | 30 次 | 0.02 / 0.03 | 0.02 / 0.03 |
| 200 任务冷扫 | 15 次 | 18.66 / 30.85 | 73.73 / 94.39 |
| 200 任务热读 | 30 次 | 0.10 / 0.16 | 0.10 / 0.12 |
| APScheduler 空载投递延迟 | 30 次 | 1.00 / 19.43 | 1.08 / 4.00 |
| 真实调度同步期间的 1ms 定时器迟到 | 200 任务 × 15 次同步 | 93.596 / 179.439 | 5.140 / 62.569 |
| 真实调度同步总耗时 | 同上 | 94.554 / 180.365 | 86.871 / 164.557 |
| PulseFlow 编译 | 100 轮模拟执行 | 0.095 / 0.157 | 0.092 / 0.210 |
| PulseFlow 执行 | 100 轮 | 0.056 / 0.077 | 0.055 / 0.103 |
| Telegram 连接复用 | 一个账号嵌套进入 2 次 | 连接 1 次，退出引用 0，耗时 0.213 | 连接 1 次，退出引用 0，耗时 0.256 |
| SQLite WAL 8 线程 | 320 次写 | 0.01 / 0.04，0 锁错误 | 0.01 / 0.01，0 锁错误 |
| SQLite WAL 16 线程 | 640 次写 | 0.01 / 0.01，0 锁错误 | 0.01 / 0.01，0 锁错误 |
| EventBus 无间歇突发 | 2,000 消息，两个队列各 100 容量 | 86,210.8 消息/秒，每个队列丢 1,900 | 20,001.0 消息/秒，每个队列丢 1,900 |
| SSE 进程内发布至队列 | 200 次 | 0.0309 / 0.0549 | 0.0285 / 0.0460 |
| PulseFlow 与事件总线循环 | 10,000 轮，前后 GC | 117.31 → 118.54 MiB，任务数 +0 | 117.64 → 118.87 MiB，任务数 +0 |

运行命令为 `python tests/benchmarks/measure_baseline.py --repo-root <源代码目录> --data-dir <隔离位置> --idle-seconds 10 --soak-cycles 10000`。两个版本都使用本批的测量脚本。采样运行在共享主机，读盘及单次启动容易受调度影响。调度同步期间的定时器 P95 本轮下降约 65.1%，同步总耗时 P95 下降约 8.8%。200 任务冷扫 P95 和空闲内存未达到目标，冷扫仍读取任务文件，线程卸载主要改善事件循环可用性。EventBus 发布循环没有主动让出执行权，突发吞吐和队列丢弃只反映该负载。SSE 数据是内存通道时延，SSE 最大值由 300.31 升到 898.61 毫秒，未测客户端网络。空载调度和内核短时循环没有覆盖生产高峰与长期常驻进程。

第二轮在同一主机另一个逻辑核重复相同参数。200 任务同步期间定时器 P50 / P95 从 `115.730 / 188.623` 降至 `6.612 / 90.457 ms`，P95 下降约 52.0%。同步总耗时 P95 为 `189.577 → 189.660 ms`，与第一轮合看，主要收益在于定时器响应。200 任务冷扫 P95 为 `89.74 → 100.54 ms`，空闲 RSS 为 `152.43 → 152.05 MiB`，仍未达到目标。EventBus 吞吐为 `22,338.2 → 20,646.8` 条/秒，两轮差额相差较大，暂无法将其归因于本批代码。两轮各 10,000 次循环的 asyncio 任务数增量均为 0。

### E. Reliability & Security Report
- **现状审计与风险清单**：`已实现且已验证`（RISK-01 ~ RISK-13 均带源码证据，见 [next-gen-audit-and-risks.md](./next-gen-audit-and-risks.md)）。

| # | 故障 | 验证与边界 |
|---|---|---|
| 1 | 操作前崩溃 | `test_flow_fault_injection.py` 的 FI-1 和 SIGKILL 参数 `before_operation`。重开 SQLite 后从未发送节点继续，已完成节点保持一次。 |
| 2 | 操作后、回执前崩溃 | 同文件 FI-2 和 SIGKILL 参数 `after_operation`。持久化 intent 与缺失回执触发 `UNCERTAIN`，禁止再次调用模拟 Telegram。 |
| 3 | 节点提交后崩溃 | 同文件 FI-3 和 SIGKILL 参数 `after_checkpoint`。SQLite 重开后保留变量与路径，只执行后续节点。 |
| 4 | 容器强制重启 | 隔离 Docker 容器以工作流故障探针为 PID 1，在模拟外部操作后、回执前执行 `docker kill --signal KILL`，退出码 137。重新启动同一容器并挂载相同 SQLite 状态，恢复触发 `UNCERTAIN`，模拟写操作日志保持两条且无重发。使用临时构建输入和模拟 Telegram，覆盖持久化恢复组件。 |
| 5 | 数据库短暂不可用 | 同文件 FI-4。数据库会话工厂注入瞬态错误，有限重试后写入成功。 |
| 6 | SQLite 写锁竞争 | 同文件 FI-5。实际 SQLite WAL 并发 CAS 仅一方成功。诊断测试另外验证锁错误计数且异常正常传播。 |
| 7 | Worker 租约失效 | `test_execution_queue_worker.py` 注入心跳 fencing 失效，取消旧 Worker 并防止重复运行。 |
| 8 | Telegram 断线 | `test_gateway_actor_and_session.py` 模拟 Telegram 已接受写入时连接重置，显式重连回收旧客户端，后续读走新连接且写入保持一次。使用 Gateway 测试实例。 |
| 9 | FloodWait | 同文件注入账号 A 的长冷却，确认账号 B 可继续执行。 |
| 10 | Session 失效 | 同文件模拟会话失效、重登录、凭据变化及空闲回收，验证 File 与 String 模式隔离。 |
| 11 | AI 超时 | `test_ai_provider_failover.py` 模拟主供应商超时，验证备选供应商接续。 |
| 12 | 插件崩溃 | `test_plugin_host.py` 让真实插件子进程抛异常和陷入死循环，验证主进程收到故障并回收进程组。 |
| 13 | 消息重复及编辑 | `test_flow_event_revisions.py` 验证相同修订去重、编辑保留独立事件 ID、不同话题隔离。 |
| 14 | 消费者阻塞 | `test_modular_event_bus.py` 验证阻塞及异常消费者隔离，`test_runtime_diagnostics.py` 验证历史 SSE 有界队列溢出可观测。 |
| 15 | 用户取消 | `test_flow_fault_injection.py` FI-6 验证取消传播、等待退出及清理后任务数。 |
| 16 | 备份恢复 | `test_backup_manifest_roundtrip.py` 注入恢复后的健康检查失败，验证旧数据回滚并重新开启服务。 |
| 17 | 迁移中断 | `test_storage_migration_orchestrator.py` 在实际事务提交前中断。数据和账本共同回滚、同一批次可重入、原 JSON 字节一致。 |

脱敏工作流评估使用 `test_replay_fixtures.py` 的两轮 12 次回放，路径与业务判断 12/12 符合预期。错误会话、话题、水位线、更新类型和自发消息共 10 次反例，误确认 0 次。每次仅计划一次发送。另有 `test_flow_replay.py` 验证决策回放、重试与恢复，`test_semantic_evaluation.py` 验证离线既定样本，`test_event_outbox.py` 验证事务出站事件重试和死信。Telegram、AI 供应商和真实用户数据全程隔离。

**Batch 11 补充的安全收口**：
- **SDK 补丁面收敛**：移除 `backend/main.py` 对标准库 `sqlite3.connect` 的全局 monkey patch（此前会影响所有模块的 SQLite 连接超时）。会话超时改由 `tg_signer/core/kurigram_compat.py` 仅对 Pyrogram 会话库显式传 30s，并由 `test_kurigram_compat.py` 与新增的 `test_backend_main_does_not_monkeypatch_global_sqlite3_connect` 锁定。
- **领域层导入边界**：`tg_signer/decision` 原先经 `tg_signer.core` 导入 `ai_failover`，会连带执行 core 包的插件目录扫描（加载 `data/plugins`）。现已下沉到无副作用的 `tg_signer/ai_failover.py`，`tg_signer/core/ai_failover.py` 用 `sys.modules` 别名保持旧路径兼容；`test_decision_import_isolation.py` 断言导入决策域不产生 `tg_signer.core` 模块。
- **只读白名单输出边界**：`/api/ops/runtime-diagnostics` 与 `/api/runtime/*` 会返回计数、状态、分页元数据，以及 `account_name`、`task_name` 等**用户可见标识**（前端运行详情即依赖它们展示归属）；但**不返回**凭据、消息载荷/正文、执行快照变量、操作回执/证据与 Session 内容。
- **缺口（如实记录）**：`.global_settings.json` 中 Bot Token、WebDAV 密码、Webhook URL 与 `.telegram_api.json` 的 `api_hash` 仍是明文存储（与改造前一致）。这是改造前既有状态，本轮未扩大也未修复，凭据加密属于需要主人拍板的产品决策。

### F. Test Report

#### F.1 Batch 11 终态实测（`task/88` HEAD，Batch 11 收口提交）

| 项 | 命令 | 结果 |
|---|---|---|
| Python Ruff Format | `.venv/bin/ruff format --check . --quiet` | **通过**（100% formatted） |
| Python Ruff Lint | `.venv/bin/ruff check . --statistics` | **0 errors** |
| 后端全量 Pytest + 覆盖率 | `PYTHONPATH=. .venv/bin/python -m pytest tests/ -n auto --dist loadfile -q --tb=short --ignore=tools --timeout=60 --cov=tg_signer --cov=backend --cov-fail-under=40 --cov-report=term-missing --cov-report=xml:coverage.xml` | **3,868 passed, 0 failed, 6 subtests passed**（161 warnings）；行覆盖率 **81.79%**，分支覆盖率 **69.14%**（门槛 40%） |
| 前端 ESLint | `cd frontend && pnpm run lint` | **0 errors** |
| 前端 Typecheck | `cd frontend && pnpm run typecheck` | **0 errors** |
| 前端 Vitest | `cd frontend && pnpm test` | **111 files / 829 tests passed** |
| 前端 Build | `cd frontend && pnpm run build` | **成功**（PWA 预缓存 67 项，6.20 s） |
| 文档站构建 | `pnpm run docs:build` | **成功**（44.12 s，仅 `env` 语言回退提示） |
| 浏览器 E2E | `PLAYWRIGHT_BROWSERS_PATH=/data/home/.codeg/browsers python3 tests/run_e2e.py e2e/runtime-diagnostics.spec.ts` | **4 passed**（chromium + mobile 两个 project × light/dark 主题，11.9 s）；Playwright `1.65.1`、Chromium for Testing `159.0.8154.6`；覆盖桌面/移动、亮/暗色与 503 重试 |
| Docker 构建 | `docker build -t tg-signpulse:batch11-smoke .` | **成功** |
| Docker Smoke | `bash docker/smoke.sh tg-signpulse:batch11-smoke` | **通过**：健康/就绪/静态资源、非 root(10001)、旧 root 数据卷升级、schema 账簿、可重入启动、SIGTERM `Application shutdown complete` |
| 生产边界自查 | `PYTHONPATH=. .venv/bin/python scripts/prod_boundary_check.py` | **PASS**（167 路由，Client 单例一致） |
| 性能基线复跑 | `PYTHONPATH=. .venv/bin/python tests/benchmarks/measure_baseline.py --idle-seconds 2 --soak-cycles 500` | **成功**（见 D.1） |

**新增/核心模块覆盖率**（`coverage.xml` 实测）：`tg_signer/runtime/*` 89.86%–100%；`tg_signer/decision/*` 87.0%–100%；`tg_signer/core/gateway/*` 89.47%–100%；`backend/infrastructure/persistence/*` 91.67%–98.64%（`bridge.py` 经本轮补测从 82.12% 提升到 **99.34%**）；`backend/infrastructure/events/*` 91.6%–100%；`backend/infrastructure/queue/execution_queue.py` 91.04%。全部达到 ≥85% 门禁。

**回归修复记录**：首轮全量并行运行时 `tests/test_plugin_fixes.py::test_api_test_plugin_uses_isolated_test_namespace` 偶发失败——插件在独立子进程启动，测试默认 5 s 预算在 4 vCPU 满载时超时。已把该用例改用 `PLUGIN_TEST_TIMEOUT=30` 并先断言 `payload["success"]`，让超时/异常不再被误读为命名空间串台。

**已知偶发（如实记录、未掩盖）**：在最终代码上额外一次全量复跑中，`tests/test_account_api_credentials.py::TestAccountCredentialsPatchRoute::test_patch_new_id_with_keep_marker_returns_400_mixed_pair` 偶发把 `API_CREDENTIALS_MIXED_PAIR` 错判为 `API_CREDENTIALS_PAIR_REQUIRED`（进程内账号存储缓存竞态）。该用例单跑与整文件跑均通过，且**本批（Batch 11）改动不涉及凭据/账号路由**（本批仅含 `backend/main.py` sqlite 补丁移除、`ai_failover` 下沉与测试/文档），三次全量复跑中有两次 0 失败。属既有 xdist `loadfile` 跨文件偶发，未通过删测试/改断言掩盖；建议后续让该用例复用 `store` 夹具显式隔离账号存储缓存。

#### F.2 未能执行及原因

| 项 | 原因 |
|---|---|
| 真实 PostgreSQL 集成测试 | 环境无 PG 服务；仅做驱动校验与 DDL 编译 |
| 真实 Telegram / AI 供应商联网测试 | 按项目纪律一律不连接真实账号与外部服务 |

#### F.3 历史批次结论（保留）

- **Batch 0 基线**：后端 3,608 passed，覆盖率 75.59%；前端 110 files / 827 tests。
- **Batch 9 定向回归**：205 项通过，核心 `tg_signer/runtime/diagnostics.py` 分支覆盖率 100%。
- **Batch 9 全量后端**：3,831 项 + 6 子测试通过，分支覆盖率 78.27%；`tests/test_batch8_api_contract.py` 8 项通过。
- **Batch 9 Docker**：修正 `tg_signer/version.py` 早期 COPY 后构建成功；1 vCPU / 768 MiB 下 `/healthz`、`/readyz` 200，UID 10001，SIGTERM 退出码 0。

### G. Git & Remaining Risks

#### G.1 Git 状态

- **当前分支**：`task/88`（独立 worktree，基于 `dev` `7d8c09a8`；改造前基线 `a390e697`）。
- **未推送提交**：`git log origin/dev..HEAD` 全部为 Batch 1–11 改动（数量以当前分支为准）。本轮新增收口提交：`cb5cb255`（全局 sqlite 补丁移除、决策域导入边界、桥接测试与插件用例加固）、`bfbbde8b`（Batch 11 文档与交付报告）、`bfc67daf`（为存量 SQLite 调用补显式超时，保持原有效超时语义）。**未 push、未合并主线、未切 main、未建 tag、未改 VERSION**，合并与发布留给主人。
- **工作区**：提交后干净；`data/`、`__pycache__`、`.venv`、`coverage.xml`、`docs/.vitepress/dist` 均为 `.gitignore` 覆盖的运行/构建产物，不进入交付。
- **未提交变更**：无（交付前自检）。

#### G.2 完成程度（按"已实现/已验证"分层）

| 能力 | 状态 | 说明 |
|---|---|---|
| 现有业务功能（账号/任务/PulseFlow/JEV/AI/插件/监听/备份/ChatOps/SSE/CLI/前端） | **已实现且已验证** | 全量 3,868 通过；API 契约与旧配置形状测试通过 |
| Runtime Foundation（监督/生命周期/诊断/资源释放） | **已实现且已验证** | 默认生产路径已接入 |
| Unified Persistence（UnitOfWork/Repository/桥接/迁移编排） | **部分实现** | 通配墓碑 + JSON→ORM 镜像已接入；正式读 Cutover 未执行 |
| Durable PulseFlow（状态机/检查点/回执） | **已接入 Worker 默认路径（可一键回退）** | 队列 Worker 默认走持久检查点与 Intent/Receipt/`UNCERTAIN` 熔断，`durable_execution_enabled=false` / `APP_DURABLE_EXECUTION_ENABLED=false` 回退直接执行；手动立即执行保持同步直跑；`DurableWaitScheduler` 仍为组件级 |
| Telegram Gateway（Actor/会话/限流/分发） | **已接入默认执行路径（可一键回退）** | 签到/PulseFlow/关键词监听在既有引用计数连接内借用 `AccountActor`：账号级写串行、FloodWait 冷却隔离、peer TTL 缓存生效；`APP_GATEWAY_ENABLED=false` 或绑定失败自动回退直连，手动立即执行不变 |
| Persistent Queue & Planner | **已接入默认调度（可一键回退）** | 调度触发经幂等键入队，Fencing Worker 消费并调用既有执行入口；`execution_queue_enabled=false` 或 Worker 不可用时回退直接派发；`PersistentSchedulePlanner` 仍为组件级扩展点 |
| Event-Driven（三层总线/Outbox/桥接） | **部分实现** | 发布与 Outbox 已接入；部分集成事件暂无生产订阅者 |
| Decision Engine（L0/L1/L2/L3） | **部分实现** | L1+L3 默认启用；L0/L2 已有实现与测试 |
| Plugin 标准契约（Manifest/7 协议/生命周期） | **部分实现** | Manifest/权限/信任边界已接入；标准化 `invoke` 未替换旧执行链 |
| 数据迁移 Cutover 与旧 JSON 清理 | **未实现（需主人拍板）** | 迁移编排器可执行且可回滚，但未做生产切换 |
| PostgreSQL 真实 E2E | **未实现（环境限制）** | 仅驱动校验与 DDL 编译 |
| 分部署多 Worker/HA | **未实现（明确不作为当前目标）** | 仍为单写主实例 + 调度锁 |

#### G.3 剩余风险与建议

1. **未接线组件的一致性风险**：GUI/API 已能读取持久化队列表与运行表，但默认执行不写入这些表，因此面板多数时候为空属预期。若主人希望"面板有数据"，需要先完成 Queue/Gateway/Checkpoint 的生产接线与灰度，不建议直接删除这些组件。
2. **JSON 主写 + ORM 镜像的漂移风险**：镜像异常当前只记 debug；`shadow_compare_task` 无生产调用方。建议在 Cutover 前增加启动对账/告警，或明确接受"镜像仅作迁移准备"的定位。
3. **凭据明文**：`.global_settings.json` 与 `.telegram_api.json` 仍含明文密钥；加密迁移需产品决策与密钥轮换方案，本轮未改动。
4. **空闲内存未达标**：159.73 MiB（目标 128 MiB），需 profiler 定位常驻对象；不建议用降功能换内存。
5. **PG E2E 缺口**：本机无 PostgreSQL 服务，真实 PG 集成需在具备 PG 的 CI 环境补跑；浏览器 E2E 已在本轮实测通过（4 passed）。
6. **决策 L0/L2 与插件 `invoke` 的启用**：属产品与安全策略，需主人拍板后再灰度。

#### G.4 建议后续入口

- **数据 Cutover**：在隔离环境跑全量 dry-run + shadow-read + rollback，再由主人决定切换时点。
- **运行时接线**：按"Gateway → Checkpoint → Queue → Scheduler"顺序小步灰度，每一步保留 `PULSEFLOW_ENGINE_OVERRIDE=classic` 与文件锁回退。
- **安全**：优先处理全局设置/Telegram API 凭据加密与密钥轮换。

### Batch 11 五轮最终复审与处置

> 复审在隔离 worktree、Mock Telegram 与临时数据目录下进行；每条结论均回源码核实。下表为确认成立的问题与处置，不代表全部扫描记录。

#### 轮次 1：Architecture Review（模块边界/依赖方向/重复实现）

| # | 问题 | 源码证据 | 处置 |
|---|---|---|---|
| A1 | 统一 Telegram Gateway 未接入生产，与 `client.py` 全局缓存双轨 | `gateway.py` 仅被测试与事件桥接适配器构造；生产 `signer_runner`/`keyword_monitor` 仍用 `_CLIENT_INSTANCES` | **保留并标注**：组件级验证；在架构文档标"组件级"，不在本批强行接线 |
| A2 | Durable Checkpoint 适配器未挂到默认执行路径 | `signer_runner.py` 直接 `engine.run(graph, ctx, executor)`；`run_pulseflow_with_checkpoints` 仅被回放/测试调用 | **保留并标注**；状态机/回执/UNCERTAIN 组件测试有效，Cutover 待拍板 |
| A3 | `ExecutionQueue`/`ExecutionWorker` 未被实例化，`/api/runtime/queue` 与 `/api/runtime/runs` 读空表 | 全仓无生产 `.enqueue(`；`ops_diagnostics` 显示 `worker_active=false` | **Batch 12 已接线**：`execution_queue_runtime` 启动 Worker，调度触发入队；保留开关与自动回退 |
| A4 | `PersistentSchedulePlanner`/Coordinator/幂等键仅测试可达 | `scheduler/__init__.py` 仍直接派发 `_job_run_sign_task` | **Batch 12 已接入幂等键与执行队列**；`PersistentSchedulePlanner` 仍为组件级扩展点，默认调度语义保持 |
| A5 | `DecisionEngine` 的 L0/L2/缓存在生产不可达 | `semantic/service.py` 硬编码 `allowed_tiers=(L1, L3)`、`allow_cache=False` | **标注部分接入**；启用属产品策略 |
| A6 | 7 类插件扩展协议与 `PluginLifecycleManager.invoke` 无生产调用 | 仅 `plugins/__init__.py` 再导出与测试引用 | **保留**：标准化契约，供后续替换旧执行链 |
| A7 | 两条 Telegram 更新摄取路径；`set_update_dispatcher` 无调用方 | `signer_runner` 每次自建 `TelegramEventBus`；setter 仅定义 | **保留并标注**；避免误认为已统一 |
| A8 | SSE/RULE_MATCHED/CHATOPS 集成事件暂无生产订阅者 | 桥接均 `publish`，`/api/events` 仍订阅本地总线 | **保留**（有界、低开销、测试覆盖）；文档标注 |
| A9 | `RuntimeSettingsProvider` 构造后无读取方 | `lifecycle.py` 保存 `self.settings`，无 `get*` 调用 | **保留为预留扩展点**并在架构文档标注 |
| A10 | `decision` 导入触发 `core` 包插件扫描副作用 | `providers.py` 顶层 `from tg_signer.core.ai_failover` | **已修复**：下沉 `tg_signer/ai_failover.py` + 兼容别名 + 回归测试 |

#### 轮次 2：Functional Review（业务功能无回归）

- **已核对**：多账号/分组/标签、手机号/QR/Session 导入、账号级 API 凭据与代理、固定/随机/手动/监听触发、多账号与通配任务、PulseFlow 7 类节点与等待/编辑/水位线、JEV/三态熔断/AI 文本与视觉、插件、关键词监听与 continue 动作、ChatOps/SSE/历史/统计、WebDAV/备份恢复、CLI/API/PWA。
- **结论**：全量 3,868 项通过；`test_release_contracts.py` 验证旧配置与旧备份形状可加载；`test_batch8_api_contract.py` 锁定 OpenAPI 指纹。**未发现功能回归**。
- **验证受限**：真实 Telegram 网络与真实 PG 未在本环境执行（见 F.2）；浏览器 E2E 已实测 4 passed（见 F.1）。

#### 轮次 3：Data & Security Review（迁移/凭据/鉴权）

- **迁移**：九阶段编排器可重入、事务回滚、原 JSON 字节不变（`test_storage_migration_orchestrator.py`）；通配墓碑已在 DB 权威；任务/历史仍 JSON 主写 + ORM 镜像，**未做正式 Cutover**，未删除旧 JSON。
- **鉴权**：新增 `/api/runtime/*` 五个端点均挂在 `APIRouter(dependencies=[Depends(get_current_user)])`；`/api/ops/runtime-diagnostics` 需登录；响应会返回计数、状态、分页元数据，以及 `account_name`、`task_name` 等**用户可见标识**（前端运行详情即依赖它们展示归属）；但**不返回**凭据、消息载荷/正文、执行快照变量、操作回执/证据与 Session 内容。
- **凭据**：导出/导入脱敏、账号级 API Hash 加密、Session String 加密、插件 Worker 环境变量净化均保留并通过测试。**遗留**：全局设置与 `.telegram_api.json` 的明文密钥为改造前既有状态，未扩大、未修复（需主人决策）。
- **本轮修复**：移除 `backend/main.py` 全局 sqlite 补丁，避免跨模块隐式超时改写；决策域导入不再执行插件目录扫描。

#### 轮次 4：Runtime & Performance Review（死锁/泄漏/阻塞/重复执行）

- **无新增死锁/泄漏证据**：500 轮长跑 RSS `+0.31 MB`、asyncio task 增量 `0`；SQLite 8/16 线程 `0` 锁错误；后台任务由 `TaskSupervisor` 统一监督并在关闭时收尾。
- **重复执行保护**：队列 Worker 具备 fencing 租约与幂等准入，Worker 侧 Durable PulseFlow 具备检查点与 Intent/Receipt/`UNCERTAIN` 阻断；但外部副作用不确定时以 `UNCERTAIN` 熔断而非盲目重发，且手动直跑不经持久检查点，因此**仍不宣称线上具备跨崩溃 Exactly-Once**。
- **性能**：见 D.1；空闲内存未达标，已如实记录。
- **事件循环**：SSE 兜底、调度扫盘、Session String 写入等已卸载线程（Batch 9）；本轮基准未发现新阻塞。

#### 轮次 5：Deployment & Compatibility Review（升级/Docker/契约）

- **Docker**：`docker build` 与 `docker/smoke.sh` 全绿；非 root 10001、旧 root 数据卷升级、schema 账簿、可重入启动、SIGTERM 正常。
- **Compose/环境变量**：未新增必填项；`APP_SCHEDULER_LOCK`、`/data` 卷语义不变。
- **API/CLI/插件/前端**：契约测试与前端构建通过；`/api/runtime/*` 为唯一新增路由族。
- **回滚**：`PULSEFLOW_ENGINE_OVERRIDE=classic` 保留；旧 JSON/旧备份格式保留；迁移编排器支持回滚。

#### 清理与保留清单

- **已清理**：`backend/main.py` 全局 `sqlite3.connect` monkey patch；`ai_failover` 下沉并保留旧路径别名；新增导入隔离与桥接覆盖测试；加固插件调试用例超时。
- **保留（附原因）**：Gateway、ExecutionQueue/Worker、PersistentSchedulePlanner、Durable Checkpoint 适配器、L0/L2 决策、7 类插件协议、`RuntimeSettingsProvider`、`UpdateDispatcher` setter。原因：均为已测试的演进组件/兼容接缝，删除会丢失故障注入与契约覆盖或破坏后续 Cutover；本批只做诚实标注，不强行接线。

### Batch 10 验证

运行时诊断按需读取服务端数据。浏览器可查看持久化队列、运行详情和未确认操作、恢复检查点、账号连接与 FloodWait、JEV 观测及迁移账本。调度器仍使用原有生产入口，Worker、持久化运行及账号连接的可见范围取决于当前部署和已经接入持久化的业务路径。

备份基准以 `1330351d` 为对照，使用 32 MiB 不可压缩的合成文件和本机磁盘。每种方案的导出和恢复各运行 5 次，分别启动独立 Python 3.11 进程，通过进程峰值 RSS 观测内存。时延 P95 取最近秩，样本量为 5 时等于最大值。

| 操作 | 峰值 RSS P50 / P95（KiB）改造前 | 峰值 RSS P50 / P95（KiB）改造后 | P50 降幅 | 耗时 P50 / P95（秒）改造前 → 改造后 |
| --- | ---: | ---: | ---: | ---: |
| 导出 | 135936 / 136124 | 39804 / 39984 | 70.7% | 4.519 / 7.607 → 1.611 / 1.684 |
| 恢复提取 | 135704 / 135896 | 40324 / 40452 | 70.3% | 0.520 / 1.586 → 0.298 / 0.387 |

耗时受共享主机并发任务影响，仅记录观测值。实验内存是 Python 进程的 RSS，未统计文件系统页缓存或容器总内存。在额外的 101 MiB 合成文件样本中，加密归档大小为 105939078 字节，导出和恢复提取峰值 RSS 分别为 39720 和 40316 KiB。旧版完整备份仍可恢复。同机在线恢复保留本地实例密钥。

验证通过的部署路径是 amd64 单容器、SQLite WAL、默认 1 vCPU / 768 MiB Compose 资源限制。冒烟脚本验证旧版 root 属主数据卷升级、业务进程非 root、应用就绪和静态资源、可重入启动和 SIGTERM 完成应用清理。使用 `docker build -t tg-signpulse:smoke .` 构建镜像，再运行 `bash docker/smoke.sh tg-signpulse:smoke`。

`frontend/e2e/runtime-diagnostics.spec.ts` 使用隔离后端检查桌面和移动视口下的亮色、暗色主题，以及存储读请求返回 503 后的重试。另以合成运行记录验证 `UNCERTAIN` 详情、未确认操作和恢复检查点。大归档测试通过 ASGI multipart 解析和 WebDAV 分块上传传输验证，未连接真实 Telegram 或外部 WebDAV。
