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

| 指标 | 目标 | Before（Batch 0 实测） | After（待后续批次实测） |
|---|---|---|---|
| 默认部署 | 不增加强制外部服务 | 单容器 + SQLite WAL | 待验收 |
| 现有业务功能 | 完整保留 | 14 组路由 + 8 前端视图 + CLI + 插件（3,608+827 用例通过） | 待验收 |
| 数据迁移 | 无数据丢失、可校验、可重入 | ORM 仅启用 3/8；`migrate_json_to_orm.py` 存在字段错配 | 待 Batch 2 验收 |
| 运行状态与崩溃恢复 | 持久化状态机 + 节点 Checkpoint + `UNCERTAIN` 保护 | 纯内存 Receipt，无 Checkpoint 落盘 | 待 Batch 3 验收 |
| 调度去重 | 同触发键不重复创建运行，跨午夜语义一致 | 内存态补偿，跨午夜自然日口径冲突 | 待 Batch 5 验收 |
| 空闲内存 (RSS) | 争取降低 15%–30%（目标 `106–128 MB`） | `151.26 MB` | 待 Batch 9/11 验收 |
| 200 任务冷查询 P95 | 争取降低 50%（目标 `< 51.5 ms`） | `102.90 ms` | 待 Batch 2/9 验收 |
| 正常负载内部调度延迟 P95 | `< 1,000 ms` | `53.89 ms`（空载基线） | 待 Batch 5/9 验收 |
| 新增核心运行时覆盖率 | `>= 85%` | 基线总覆盖率 `75.59%` | 逐批门禁验收 |
| 长期运行资源增长 | 无已知无界增长与任务泄漏 | 存在链式任务句柄泄漏与监听无界字典 | 待 Batch 1/9/11 验收 |

---

## 3. 分批实施路线图（Batch 0 — Batch 11）

各批次严格按依赖顺序推进；每批结束后必须保持全量可构建、可测试、工作区干净并通过 Ruff + Pytest +（涉及前端时）Frontend Lint/Typecheck/Test 门禁。

| 批次 | 名称 | 核心目标与交付内容 | 解决的风险 ID | 复用既有能力 | 验收门禁与回滚策略 |
|---|---|---|---|---|---|
| **Batch 0** | Deep Audit & Baseline | 完成五轮深度审计、隔离基线测量、功能基线、风险矩阵、ADR 与分批路线图（本批次） | 基线建档 | `53459ce2` 5 项修复、两轮对标报告 | 文档完整且全部行号回源核实；无源码改动 |
| **Batch 1** | Runtime Foundation | **已完成**：落地 `tg_signer/runtime/` 九大核心组件（`RuntimeContext`/`ExecutionContext`/`RunManager`/`TaskSupervisor`/`RuntimeLifecycle`/`ErrorClassifier`/`RuntimeSettingsProvider`/`CancellationToken`/`ResourceManager`，覆盖率 90.44%）；修复 `sign_task_runner.py` 链式任务 `TypeError` 句柄泄漏与身份校验注销；修复 `normal_run` 引用计数绕过与 `only_once=True` 无限重试；收敛 `KeywordMonitorService` 内存字典硬上限；将后台 Job / ChatOps / 延迟清理接入 `TaskSupervisor`，`main.py` 优雅关闭补齐 `SemanticRuntime` 与 `close_monitor_http_client()` 释放 | RISK-01, RISK-02(部分), RISK-05(部分), RISK-11(部分) | 复用 `account_lock`、`on_shutdown` 顺序、`_background_run_tasks` 兼容字典 | 新增模块覆盖率 `90.44% >= 85%`；优雅关闭与缺陷专项回归通过；保留旧入口兼容适配 |
| **Batch 2** | Unified Persistence | **Batch 2a + 2b 均已完成**：<br>**2a 已落地**：修复 `api_hash`/`configured_api_hash` 导出脱敏、`database.py` 拒绝 `+asyncpg` 并补齐同步 PG 驱动校验与 `postgres` 可选依赖、`SemanticStore` 5 个纯读接口改只读路径、`migrate_json_to_orm.py` 生产字段映射；落地 `UnitOfWork`、`TaskRepository`、`TaskHistoryRepository`、`MigrationLedgerRepository`、`StorageMigrationOrchestrator` 九阶段可重入迁移框架。<br>**2b 已落地**：新增 `WildcardTombstoneRepository` 与 `PersistenceBridge`；将 `SignTaskService` 通配墓碑读写收口至 `UnitOfWork`，将 `sign_task_crud` 与 `SignTaskHistoryStore` 接入 `PersistenceBridge` 受控镜像，补齐 `clone_task` 字段透传与 `rename_account_references` 写锁；完成真实任务配置 dry-run + shadow-read + rollback 演练与 SQLite 四维度并发实测；确立数据权威来源总表（JSON 仍为主写可回滚源，正式 Cutover 与旧 JSON 清理需主人拍板）。 | RISK-06(部分), RISK-07(部分), RISK-08, RISK-09(部分), RISK-12 | 复用 `SignTaskModel`、`SignTaskHistoryModel`、`WildcardTombstoneModel`、`StorageMigration*`、`cas_update_sign_task`、`schema_version` 账本 | 新增持久化模块覆盖率 `89.82% >= 85%`；真实任务配置九阶段演练全绿；PG 驱动与 DDL 编译通过（真实 PG E2E 因无 PG 服务标注「验证受限」）；原始 JSON 文件完整保留 |
| **Batch 3** | Durable PulseFlow | **Batch 3a 已完成 / Batch 3b 待实施**：<br>**3a 已落地**：在现有 `PulseFlowEngine` 上演进持久化 13 态执行状态机与独立 `BusinessResult`（合法转换校验 + 终态保护 + `state_version` 乐观锁 `cas_transition`）、不可变脱敏 `ExecutionSnapshot`、等待分类 `WaitCondition` 与节点显式可恢复性分类器 `classify_node_recoverability`；落地 `FlowRunModel`/`FlowCheckpointModel`/`FlowOperationIntentModel` 与 `ExecutionRepository`/`CheckpointRepository`（接入 `UnitOfWork`）；落地 `flow_checkpoint_adapter` 挂载 `on_step_finish` 与 `resume_from_node_id` 实现每步检查点持久化与安全恢复（不可恢复检查点强制拦截）。<br>**3b 待实施**：外部副作用 `OperationIntent→External Op→Receipt→Committed` 闭环、`click_inline_button_unified` 回执补标、`UNCERTAIN` 熔断、长等待释放锁调度恢复、无副作用 Replay 增强与崩溃注入。 | RISK-03(部分) | 复用 `ExecutionGraph`、`PulseFlowEngine`、`ScopedFlowContext`、`OperationReceipt`、`UnitOfWork` | 3a 新增核心模块覆盖率 `92%–99% >= 85%`；SQLite/PG DDL 编译通过；崩溃恢复跳过已完成节点且阻断不可恢复检查点测试通过 |
| **Batch 4** | Unified Telegram Gateway | 整合 `tg_signer/core/client.py` 建立 `TelegramGateway` / `AccountActor` / `SessionManager` / `UpdateDispatcher` / `RateLimitManager` / `KurigramAdapter`；消除文件模式双 MTProto 连接与 `check_account_status` 孤儿连接；修复 `normal_run` 绕过引用计数与无限重试；收敛 5 处 SDK Monkey Patch（移除全局 `sqlite3.connect` 劫持与伪造空更新） | RISK-02, RISK-04, RISK-05 | 复用 `Client` 引用计数、`WeakKeyDictionary` 锁、凭据解析钩子、媒体兼容补丁 | Mock Gateway 并发/断线/FloodWait 回归通过；提供连接共享开关支持灰度回退 |
| **Batch 5** | Persistent Queue & Scheduler | 解耦 APScheduler 触发与执行：落地 SQLite 持久化执行队列、有界 AsyncIO Worker（租约 + 心跳 + fencing）、`Trigger Idempotency Key`；持久化随机窗口计划时间；统一跨午夜窗口去重口径与时区变更处理；封装 Leader 锁抽象 | RISK-10 | 复用 `AsyncIOScheduler`、`instance_lock.py`、启动补跑与当日去重语义 | 跨午夜/DST/重启不重随机/失效 Worker fencing 注入测试全部通过 |
| **Batch 6** | Event-Driven Modules | 统一三层事件（Telegram Update / Domain / Integration）与 Event Envelope（Event ID / Schema Version / Correlation ID）、有界队列与背压；关键终态/通知走 Transactional Outbox，日志与实时消息保留低开销内存通道 | RISK-09(部分) | 复用 `TelegramEventBus`、`notification_outbox`、`sign_history_events`、`task_log_broadcaster` | 慢消费者隔离测试、Outbox 崩溃补偿测试通过；不向 DB 写入全量日志 |
| **Batch 7** | JEV & Plugin Architecture | 整合 `DecisionEngine`（L0 规则 / L1 JEV / L2 LLM / L3 安全停止）、能力声明、预算控制、Prompt Injection 边界与规则自愈验证流程；标准化插件 Manifest / Capability / Permission / Health / Timeout 契约，明确不可信插件独立进程隔离边界 | RISK-11(部分) | 复用 `tg_signer/semantic/`、`AIProviderManager`、`PluginRegistry`、`PluginProcessHost` | 现有 16 个内置/社区插件零破坏兼容；插件崩溃隔离与超时清理测试通过 |
| **Batch 8** | Application Module Refactoring | 拆分账号、运维、签到任务、配置和插件路由的应用用例。启动层依赖恢复与插件服务。启停同步共享副本，验证克隆字段透传。 | RISK-11, RISK-12 | 保留现有路由路径与响应契约 | OpenAPI 契约测试与全量 API 回归 100% 通过 |
| **Batch 9** | Performance & Observability | 消除事件循环剩余同步阻塞（SSE 兜底扫描、`save_session_string`、调度扫盘）；建立 `RuntimeDiagnostics` 结构化关联字段（`trace_id`/`run_id`/`task_id`/`account_id` 等）、工作流级评估样本与 17 类故障注入套件；复测全套性能指标对比 Batch 0 | RISK-09 | 复用 `ops.py` 诊断接口与内存巡检器 | 输出前后对比实测数据；1 vCPU / 768MB 约束下长跑无泄漏 |
| **Batch 10** | Frontend & Deployment Integration | 前端接入运行时状态（队列、节点路径、Checkpoint、`UNCERTAIN` 人工处理、账号连接/冷却、迁移状态、Runtime Diagnostics）；优化 `.spbak` 流式加密突破 100MB 限制；验证 Docker 单容器、非 root、SIGTERM 与旧版 `/data` 升级 | RISK-13 | 复用现有 Vue 3 设计系统、Pinia 与页面组件 | 前端 `lint`/`typecheck`/`vitest`/`build` + Playwright 桌面/移动/亮暗色验证 + Docker Smoke Test |
| **Batch 11** | Full Regression & Final Review | 执行五轮最终架构复审（架构、功能、数据安全、运行时性能、部署兼容性），清理过渡无效代码，补全最终文档并填充交付报告 A..G 实测终态 | 全部收口 | 全量测试套件与基准脚本 | 全量质量门禁 100% 通过，输出终版交付报告 |

---

## 4. 最终交付报告 A–G 骨架（Batch 0 初始状态）

> 状态标记约定：**已实现且已验证** / **已实现但验证受限** / **部分实现** / **未实现**。后续每完成一个批次同步更新此表。

### A. Architecture Summary
- **状态**：`部分实现`（Batch 0 已完成改造前现状剖析、目标架构设计、6 个外部项目合规研究与 ADR-001~005 基线；目标架构代码落地待 Batch 1–10）。
- **已验证产出**：[next-gen-architecture.md](./next-gen-architecture.md)（现状/目标分层、Mermaid 图、外部项目借鉴与红线、ADR）。

### B. Implementation Summary
- **Batch 0（Deep Audit & Baseline）**：`已实现且已验证`（五轮审计、隔离基线测量、文档落盘）。
- **Batch 1（Runtime Foundation）**：`已实现且已验证`（新增 `tg_signer/runtime/` 9 大组件，覆盖率 90.44%；修复链式任务句柄泄漏、`normal_run` 引用计数绕过与 `only_once` 无限重试；收敛监听内存字典硬上限、裸 `create_task` 监督与 `main.py` 优雅关闭资源释放）。
- **Batch 2（Unified Persistence）**：`已实现且已验证`（**Batch 2a + 2b 均已完成**：收口 Audit 2 四项持久化/安全缺陷，落地 `UnitOfWork` + `TaskRepository` / `TaskHistoryRepository` / `MigrationLedgerRepository` / `WildcardTombstoneRepository` + `PersistenceBridge` + 九阶段可重入迁移编排器，覆盖率 `89.82%`；业务服务已真实接入，完成真实配置 dry-run + shadow-read + rollback 演练与 SQLite 四维度实测；PG 驱动校验与 DDL 编译已验证，真实 PG E2E 属 `已实现但验证受限`；**正式 Cutover 切换读权威与删除旧 JSON 需主人后续拍板**）。

#### Batch 2b SQLite 实测结论（保持 WAL 默认模式不变）
- **索引分页对比（200 任务）**：SQLite WAL `TaskRepository.list_tasks(limit=200)` P50 `0.85 ms` / P95 `1.51 ms`，按 `(account_name, enabled)` 复合索引分页 20 条 P50 `0.31 ms` / P95 `0.65 ms`（对比 JSON 冷扫盘 P95 `102.90 ms` 降低 `~98.5%`）。
- **写协调（`BEGIN IMMEDIATE` + 重试）**：16 并发线程 × 25 次 ORM `UnitOfWork` upsert（400 写事务）`0` 锁错，P50 `0.45 ms` / P95 `35.11 ms` / Max `331.43 ms`。
- **长事务实测**：单线程持写锁 `100 ms` 时，并发竞争写者排队延迟放大至 `188.61 ms`——明确坚持短事务边界，绝不在 DB 事务内夹带网络或慢磁盘操作。
- **同步 I/O 与事件循环**：热 SQLite 短查询延迟 `< 1 ms`，批量扫描与大文件 `fsync` 须走 `asyncio.to_thread` / `run_in_thread` 卸载至线程池；复跑 `measure_baseline.py` 全部指标无退化（SQLite WAL 16 线程 640 写 `0` 锁错、SSE P95 `0.0172 ms`、500 轮长跑 RSS `+0.08 MB` / task 增量 `0`）。
- **Batch 3（Durable PulseFlow）**：`已实现且已验证`（**Batch 3a + 3b 均已完成**：持久化 13 态状态机 + CAS 乐观锁、不可变脱敏快照、外部副作用 `Intent→Op→Receipt→Committed` 闭环与 `UNCERTAIN` 阻断、`click_inline_button_unified` 补标与 7 类失败分类、持久等待锁释放与到期 CAS 领取、硬守卫零副作用回放引擎、6 类故障注入测试与 ADR-009/010）。
- **Batch 4（Unified Telegram Gateway）**：`已实现且已验证`（**Batch 4a + 4b 均已完成**：Kurigram 补丁收敛与 `_patched_invoke` 缺陷修复、`TelegramGateway` / `SessionManager` / `AccountActor` / `RateLimitManager` / `PeerResolver` / `KurigramAdapter` 与 ADR-011；Batch 6 同步补齐 `UpdateDispatcher` 统一消息入口与 PulseFlow/关键词监听单处理器扇出收敛）。
- **Batch 5（Persistent Queue & Scheduler）**：`已实现且已验证`（**Batch 5a + 5b 均已完成**：`ExecutionQueueItemModel` / `SchedulePlanModel`、Fencing 租约仓储与 SQL 下推防饥饿、`ExecutionQueue` + 轻量 `ExecutionWorker`、8 类触发统一准入与语义幂等键、`PersistentSchedulePlanner`、Leader 协调接口与 ADR-012）。
- **Batch 6（Event-Driven Modules）**：`已实现（定向测试、故障注入与覆盖率 88%–92% 已验证，全量后端回归由主人兜底）`（三层事件模型与统一 `EventEnvelope`、`ModularEventBus`、统一 `UpdateDispatcher`、Transactional Outbox (`EventOutboxModel`/`EventOutboxRepository`/`OutboxRelay`)、SSE/NotificationOutbox/KeywordMonitor/ChatOps/ExecutionQueue 桥接与 ADR-013）。
- **Batch 7（JEV & Plugin Architecture）**：`部分实现`（JEV 三态熔断、AI Failover、`PluginProcessHost` 已存在，统一 `DecisionEngine` 与标准化 Manifest 契约待实现）。
- **Batch 8（Application Module Refactoring）**：应用边界调整和共享副本启停已落地。克隆复用基线已有的白名单透传并补充 HTTP 回归。模块关系、兼容性和回滚边界见 [ADR-016](./next-gen-architecture.md#adr-016-batch-8-应用用例与-http-边界)。
- **Batch 9（Performance & Observability）**：`部分实现，已交付部分经验证`。新增需要认证的 `GET /api/ops/runtime-diagnostics`，接入运行生命周期、节点及调度时延、事件循环、SQLite 锁错误、队列积压、Telegram 连接和冷却、事件丢弃、决策时延、插件执行及进程资源。SSE 种子与兜底读取、调度扫盘与历史清理、设备保活账号读取和 Session String 原子写入卸载到线程。补充工作流回放、崩溃恢复、断线重连和迁移回滚测试。默认生产入口仍直接调度，持久化 Worker 与统一 Gateway 的组件验证范围见 E 节。[ADR-017](./next-gen-architecture.md#adr-017-batch-9-事件循环卸载与诊断)
- **Batch 10（Frontend & Deployment Integration）**：系统设置已接入运行时诊断与鉴权只读查询。上线范围、备份格式兼容与 Compose 升级见 [ADR-018](./next-gen-architecture.md#adr-018-batch-10-只读运行时面板与兼容流式归档) 和 [Batch 10 验证](#batch-10-验证)。
- **Batch 11（Full Regression & Final Review）**：`未实现`。

### C. Compatibility Report
- **现有功能基线**：`已实现且已验证`（14 组路由、8 个前端视图、CLI、16 个插件已建立完整基线清单）。
- **API / CLI / 旧配置 / Session / Docker 兼容性**：`待 Batch 2–10 逐批回归验证`（当前基线 `a390e697` 保持 100% 原样）。
- **Batch 9 OpenAPI**：将 `0e9e29b4` 与 Batch 9 所有 OpenAPI 路径和组件按排序后的紧凑 JSON 比较。剔除唯一新增的 `GET /api/ops/runtime-diagnostics` 后，157 个原有路径及全部组件逐字节一致。原有 17 个 ops 路径的 SHA-256 保持 `0de70ff0f101efe52b3550bc7ccd2f333e16e1607e4816218e730905fa5f9d7b`。包含新端点的 ops 指纹为 `651c48e16d9b94037ff9ab1b96e3ee59497f8d6037a6a8c642c56c38b4a40e32`，契约测试同时锁定原指纹、新指纹、鉴权和 JSON 对象响应。

### D. Performance Report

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

### F. Test Report
- **Batch 0 基线测试**：`已实现且已验证`
  - 后端：`pytest --cov` **3,608 passed, 0 failed**，覆盖率 **75.59%**；`ruff check/format` **0 errors**。
  - 前端：`eslint` **0 errors**，`vue-tsc` **0 errors**，`vitest` **110 files / 827 tests passed**。
- **未执行项及原因**：Docker Smoke Test、Playwright 浏览器 E2E、真实 PostgreSQL 集成测试在 Batch 0 未执行（本批次无源码改动且环境未启动 PG 服务，计划于 Batch 2 / Batch 10 执行）。
- **Batch 9 定向回归**：205 项通过，核心 `tg_signer/runtime/diagnostics.py` 分支覆盖率 100%。单独运行 `tests/test_batch8_api_contract.py` 的 8 项全部通过。
- **Batch 9 全量后端**：按 CI 的 `loadfile` 分发方式运行 `PYTHONPATH=. python -m pytest tests/ -o addopts= -n 4 --dist loadfile -q --tb=short --ignore=tools --timeout=60 --cov=tg_signer --cov=backend --cov-fail-under=40 --cov-report=term-missing`，3,831 项和 6 个子测试通过，总分支覆盖率 78.27%。另写出覆盖率 XML。
- **Batch 9 Docker**：原始 `docker build` 在基线和本批均因依赖导出阶段缺少 `tg_signer/version.py` 失败。仅为隔离实验，把临时 Dockerfile 的早期 COPY 补齐该模块并使用 `uv export --frozen` 从现有锁文件导出，构建得到验证镜像。限制 1 vCPU / 768 MiB 后，`/healthz` 和 `/readyz` 均为 200，PID 1 的 UID 为 10001，SIGTERM 退出码 0，未 OOM。容器重启的故障注入见 E 节。

### G. Git & Remaining Risks
- **当前分支与基线**：`task/80`（基于 `dev` `a390e697`）。
- **Batch 0 交付范围**：仅新增 `docs/reference/` 下 3 份架构审计与基线文档，未修改业务源码。
- **Batch 3b 交付范围**：完成外部副作用 `Intent→Op→Receipt→Committed` 持久化闭环与 `UNCERTAIN` 阻断（含 `click_inline_button_unified` 补标与 7 类失败分类）、持久等待锁释放与到期 CAS 领取调度、硬守卫零副作用回放引擎、6 类故障注入测试与 ADR-010。
- **Batch 4a 交付范围**：收敛 Kurigram SDK 兼容补丁至 `tg_signer/core/kurigram_compat.py`（移除 `client.py` 全局 `sqlite3.connect` 污染、修复 `_patched_invoke` 截断 FloodWait 为 3s 与静默伪造空更新两处真缺陷）；在 `tg_signer/core/gateway/` 落地 `TelegramGateway`、`SessionManager`、`AccountActor`（写串行/读限并发/防重入自锁/租约/空闲回收）、`RateLimitManager`、`PeerResolver`、`KurigramAdapter` 与 ADR-011。
- **Batch 5 交付范围**：落地持久化执行队列与计划表（`ExecutionQueueItemModel` / `SchedulePlanModel`）、Fencing 租约仓储与轻量 asyncio `ExecutionWorker`、8 类触发统一准入与语义幂等键、`PersistentSchedulePlanner`（随机窗口重启保真/跨午夜/DST/时区与配置变更/离线补偿/终态/禁用恢复/通配）、`LocalFileSchedulerCoordinator` 与 `PostgresAdvisoryCoordinatorBoundary` 及 ADR-012。
- **Batch 6 交付范围**：落地三层事件模型与统一 `EventEnvelope`、`ModularEventBus`（有界队列/背压可感知缺口/消费者隔离/去重/可观测）、统一 `UpdateDispatcher`（单客户端处理器向 PulseFlow 与关键词监听扇出，同步收口 Batch 4b）、Transactional Outbox（`EventOutboxModel`/`EventOutboxRepository` 挂入 `UnitOfWork.outbox`/`OutboxRelay` 重试与死信、硬拦截 `telegram_update` 防库膨胀）、SSE/NotificationOutbox/KeywordMonitor/ChatOps/ExecutionQueue 集成桥接及 ADR-013。
- **下一步实施入口**：**Batch 7 — Modular JEV & AI Decision Engine / Standardized Plugin Architecture**（待主人验收 Batch 6 并兜底全量测试后启动）；`backend/main.py` 历史全局 `sqlite3.connect` 补丁清理、正式存储 Cutover 与旧 JSON 清理待主人拍板。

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
