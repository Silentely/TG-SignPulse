# 系统架构

## 总览

TG-SignPulse 由四个核心层组成：

1. Vue 3 前端面板
2. FastAPI 后端 API
3. 调度与任务服务
4. `tg_signer` Telegram 执行引擎

## 前端

前端负责：

- 登录与鉴权
- 账号管理
- 任务创建与编辑
- AI 配置
- 全局设置
- 运行日志展示

开发模式默认运行在：

```text
http://localhost:5173
```

## 后端 API

主要路由包括：

- `/api/auth` — 认证与登录
- `/api/user` — 用户管理
- `/api/accounts` — 账号管理
- `/api/sign-tasks` — 签到任务配置（**主路径**，文件存储）
- `/api/task-templates` — 任务模板管理、复制与引用查询
- `/api/batch/sign-tasks` — 签到任务批量操作（enable/disable/delete/run）
- `/api/ops` — 运维：调度预览、备份状态/导出、内存统计
- `/api/logs` — 执行日志
- `/api/config` — 系统配置
- `/api/events` — 签到历史 SSE 事件流与单次票据签发
- `/api/plugins` — 自定义 Action 插件管理、诊断、测试与市场
- `/api/keyword-hits` — 关键词命中记录查询与导出
- `/api/tasks` — **已移除**（请用 `/api/sign-tasks`）
- `/api/batch/tasks` — **已移除**（请用 `/api/batch/sign-tasks`）

后端负责：

- JWT 鉴权
- 数据库存储
- 账号登录流程
- 任务增删改查
- 调度同步
- 关键词监听生命周期管理

## 调度层

调度层基于 APScheduler。

主要职责：

- 读取已启用任务
- 为 `fixed` 与 `range` 任务生成调度
- 在任务变更后同步调度项
- `listen` 模式则交给关键词监听服务，而不是普通 Cron

## 任务服务

`SignTaskService` 负责：

- 任务创建、更新、删除
- 共享任务的账号聚合
- 手动执行任务
- 历史记录和流程日志
- 失败通知

执行细节由 `sign_task_runner.execute_sign_task` 分阶段完成（账号锁、冷却、重试、超时、落历史）；取消（`CancelledError`）不写失败历史、不发失败通知。开发者地图见仓库 [`backend/CLAUDE.md`](../../backend/CLAUDE.md)。

历史列表依赖 `history/_recent_index.jsonl` 轻量索引（供 SSE / 最近日志），详情仍读各任务 history JSON。

## 关键词监听服务

`KeywordMonitorService` 负责：

- 从任务配置中提取监听规则
- 挂载 Telegram message handler
- 匹配关键词、正则和话题
- 触发通知、转发或继续动作
- 在任务变化后重建监听器
- 按 (账号, 会话) 持久化已处理消息水位（`seen.json`），避免重连补投重复命中
- 命中后的 continue 动作（发文本/骰子/点键盘/AI/Bot 命令等）在 `continue_actions` 模块执行

分片与 allowlist 见环境变量 `APP_MONITOR_SHARD`、`APP_MONITOR_ACCOUNT_ALLOWLIST`。

## 执行引擎

`tg_signer` 负责真正和 Telegram 交互：

- 发送文本
- 发送骰子
- 点击按钮
- 等待消息变化
- 调用 AI 识图 / OCR / 计算
- 自定义 Action 插件执行（动作类型 `99`）：独立 Worker 子进程沙箱与双向 JSON-RPC IPC 通信
- 处理 FloodWait、重试和部分异常恢复

### AI 调用与故障转移

AI 请求汇聚在 `tg_signer/ai_tools.py` 的 `_create_visual_completion`：

- 主节点使用 `AsyncOpenAI`，走完整的参数兼容降级阶梯（`reasoning_effort` / `response_format` /
  `temperature` 等逐步裁剪），并带视觉重试。
- 主节点彻底失败后转「备用节点」，复用 `tg_signer/ai_failover.py` 的
  `AIProviderManager`：以 OpenAI 兼容 HTTP 直连，携带全局预算与单节点隔离
  （`abort_on_config_error=False`，单个节点配置错误不中断其余节点）。
- 备用节点来源：`.openai_config.json` 的 `fallback_providers` 字段，或环境变量
  `OPENAI_FALLBACK_PROVIDERS`（JSON 数组）。备用节点密钥以 Fernet 密文落盘，
  读取时逐个解密；前端「留空」表示沿用已保存密钥。
- `AIProviderManager` 同时被后端复用（经 `backend/services/ai_provider_manager.py`
  兼容再导出），保证 CLI 与后端共用同一套故障转移逻辑。

### PulseFlow (v4) 与核心可靠性架构

执行体系已全面切流至 **PulseFlow (v4)** 引擎单轨运行，具备以下核心架构契约：

- **单轨执行与拓扑编译**：签到任务与工作流统一通过 `ExecutionGraph.compile()` 编译为确定性 DAG 拓扑并由 `PulseFlowEngine` 执行。配置支持保留紧急回滚闸门 `PULSEFLOW_ENGINE_OVERRIDE=classic`，可在特殊运维场景下一键回滚经典分支并记录 Critical 级别告警（注：若任务配置为 `flow_graph` 图结构，经典引擎因不支持图结构将显式抛出异常拒绝，指引移除回滚开关以恢复 PulseFlow 执行）。
- **FlowResult 唯一契约与结构化捕获**：`PulseFlowEngine.run()` 返回统一的 `FlowResult`（继承自 `MutableMapping`，100% 字典兼容器），严格承载执行轨迹与四字段提取结果。Telegram 进站事件统一采集为 `TargetMessage` 结构化对象（支持多目标、频道话题 thread_id、媒体类型及采集来源），彻底解耦自由格式字典。
- **日志多任务隔离与无归属拦截**：内部日志流基于 `(account, task, run_id)` 三元组结合 `ContextVar` 实现多线程与异步任务间严格隔离；对外 REST 与 WebSocket 接口维持 `(account, task)` 二元组平滑向下兼容。未关联特定执行上下文的底层系统日志（无归属日志）被确定性拦截丢弃，杜绝跨任务串台污染。
- **插件全领域解耦**：`backend/api/routes/plugins.py` 完成全面轻量化，所有 37 个 API 领域操作下沉至 `backend/services/plugins.py` 中的 `PluginService`，实现进程生命周期、热重载原子文件锁、市场下载与动态沙箱调用的领域驱动设计。

## 自动化运行时分层（下一代演进）

在原有「路由 → 服务 → 引擎」结构之上，项目新增了一套可独立测试的运行时组件。
下表区分**默认生产路径已经使用的组件**与**已实现、经组件级测试但尚未切入默认生产路径的组件**，
避免把组件能力误读为线上已启用能力：

| 分层 | 模块 | 默认生产路径 |
|------|------|--------------|
| Runtime Foundation | `tg_signer/runtime/`（`RuntimeContext`/`TaskSupervisor`/`RuntimeLifecycle`/`ResourceManager`/`RunManager`/`ErrorClassifier`/`CancellationToken`/`RuntimeDiagnostics`/`RuntimeSettingsProvider`） | **已接入**：启动/关闭、后台任务监督、事件循环延迟、资源释放；`RuntimeSettingsProvider` 为预留配置入口，当前无读取方 |
| Unified Persistence | `backend/infrastructure/persistence/`（`UnitOfWork`/Repository/`PersistenceBridge`/九阶段迁移编排器） | **部分接入**：通配墓碑走 ORM；任务配置与历史以 JSON 为主写、ORM 镜像双写；正式读切换与旧 JSON 清理未执行 |
| Durable PulseFlow | `tg_signer/core/flow_durable.py`、`flow_checkpoint_adapter.py`、`flow_side_effects.py`、`flow_durable_binding.py`、`backend/services/durable_execution.py`、`backend/infrastructure/persistence/flow_adapters.py` | **已接入（Worker 默认，可回退）**：队列 Worker 的签到运行走持久检查点（每步落盘）、外部副作用 Operation Intent/Receipt 与 `UNCERTAIN` 熔断；崩溃/重启按聊天作用域安全恢复、跳过已完成节点、不重复外部操作。`durable_execution_enabled=false` / `APP_DURABLE_EXECUTION_ENABLED=false` 或初始化失败时回退既有 `run_task_with_logs` 直接执行。手动「立即执行」仍为同步直跑；含子流程/并行分支的图暂回退非持久执行（子图检查点命名空间尚在演进） |
| Telegram Gateway | `tg_signer/core/gateway/`（`TelegramGateway`/`SessionManager`/`AccountActor`/`RateLimitManager`/`PeerResolver`/`KurigramAdapter`/`UpdateDispatcher`） | **已接入默认执行路径（可回退）**：签到、PulseFlow 与关键词监听取得账号 `AccountActor` 并**借用** `client.py` 引用计数连接（不重复连接、不提前关闭）；写操作经账号级写锁串行，经 `RateLimitManager` 统一 FloodWait 冷却/单层重试，peer 预热经 `PeerResolver` 按账号 + 客户端作用域 TTL 缓存。`gateway_enabled=false` / `APP_GATEWAY_ENABLED=false` 或绑定失败时回退既有直连；手动「立即执行」保持同步直跑。`UpdateDispatcher` 暂维持既有统一入口，未强拆监听 |
| Persistent Queue & Scheduler | `backend/infrastructure/queue/`、`backend/services/execution_queue_runtime.py`、`backend/scheduler/trigger_idempotency.py` | **已接入（可回退）**：APScheduler 触发经幂等键准入写入 `execution_queue`，由 Fencing Worker 消费并调用既有 `run_task_with_logs`；`execution_queue_enabled=false` / `APP_EXECUTION_QUEUE_ENABLED=false` 或 Worker 未运行时回退直接派发。`SchedulePlanModel`/`PersistentSchedulePlanner` 仍为组件级扩展点 |
| Event-Driven | `tg_signer/runtime/events/`、`backend/infrastructure/events/` | **子集接入**：SSE/通知/关键词命中/ChatOps 桥接会向 `ModularEventBus` 发布；`/api/events` 等消费方仍使用既有本地总线，集成事件暂无生产订阅者 |
| Decision Engine | `tg_signer/decision/` | **子集接入**：`SemanticService.evaluate` 仅允许 L1 JEV + L3 安全停止；L0 规则与 L2 LLM Provider 已实现并有单测，生产默认策略未启用 |
| Plugin Architecture | `tg_signer/plugins/`（Manifest/7 类协议/生命周期管理器/信任隔离） | **子集接入**：Manifest 与信任/权限边界已接入插件服务；标准化 `PluginLifecycleManager.invoke` 尚未替换既有 `PluginProcessHost` 执行链 |
| Observability | `tg_signer/runtime/diagnostics.py`、`GET /api/ops/runtime-diagnostics`、`/api/runtime/*` | **已接入**：需登录认证的只读诊断与运行时记录查询；队列/运行详情仅反映已经写入持久化的记录 |

持久执行队列已接入默认单容器调度链路，但保留运行时开关、Worker 不可用自动回退与旧 APScheduler 直接执行路径；
其余「组件级」模块均配有单元/集成/故障注入测试，**在默认执行路径中暂不改变现有任务语义**，
正式切入仍需配套数据迁移、灰度与回滚演练。

## 数据流

### 定时任务

```text
Scheduler
  -> Trigger Idempotency Key
  -> execution_queue (SQLite, 可回退为直接执行)
  -> ExecutionWorker
  -> SignTaskService
  -> tg_signer core
  -> Telegram
  -> Log / History / Notification
```

### 监听任务

```text
Telegram Update
  -> KeywordMonitorService
  -> Keyword Match
  -> Push / Forward / Continue Actions
  -> Log / History
```

## 存储层

主要存储分为四部分：

- `db.sqlite`：面板数据库
- `sessions/`：Telegram 会话
- `plugins/`：自定义 Action 插件源码与配置
- `.signer/`：任务配置与运行相关数据

AI、全局设置和 Telegram API 配置则单独保存在数据目录根部的 JSON 文件中。

## 设计特点

- 前后端可一体容器化部署
- 任务与账号关系支持从单账号扩展到多账号共享
- 监听任务与定时任务共用动作模型
- AI 提示词支持逐动作覆盖
- 数据目录与运行目录分离，便于迁移与备份

## 扩展约束

当前部署模型以**单写主实例**为主：APScheduler、Telegram 客户端会话和关键词监听器默认在持有调度锁的进程内协调。

- **数据库**：**默认仍是 SQLite（WAL）**，并未取消或强制迁走。可通过 `APP_DATABASE_URL` / `DATABASE_URL` **可选**切换到 PostgreSQL 等（SQLAlchemy URL，需对应驱动）。面板元数据可外置，但 **Telegram session 仍不宜多进程共享同一账号文件**。
- **调度锁**：启动时尝试获取 `data/.scheduler.lock`（`APP_SCHEDULER_LOCK=0` 可关闭）。仅锁持有者注册 `sign-` 业务 job（旧 ORM `db-` job 已随旧任务体系移除），降低多副本重复签到风险。
- **文件配置并发（进程内锁限制）**：任务配置与状态回写（`config.json` 等）依赖 `path_write_lock` 进行“读-改-写”互斥。该锁为**进程内锁（threading.RLock）**，仅保证单 Python 进程内各线程与协程的读写串行化，**不支持多个 API 副本同时挂载共享文件目录进行跨进程并发写入**。若有多副本诉求，需保持单主写入或待后续架构演进（迁移至数据库事务或跨进程分布式锁）。
- **监听分片**：`APP_MONITOR_SHARD=i/n` + 可选 `APP_MONITOR_ACCOUNT_ALLOWLIST`，按账号拆分关键词监听；**同一账号的 session 仍只能由一个进程持有**。
- **旧任务 API**：`/api/tasks` 已移除，统一 `/api/sign-tasks`。
- **任务队列**：默认生产路径为 **APScheduler 触发 → SQLite 持久执行队列 → 有界 AsyncIO Worker → 持久 PulseFlow（检查点 + 副作用回执）或既有 `run_task_with_logs` 执行入口**。固定定时、随机窗口、启动补跑与补偿触发统一经 Trigger Idempotency Key 准入；同一有效触发键在活动期内只保留一个作业，Worker 使用租约、心跳与 fencing token 防止失效实例双跑。队列、计划表与 durable 表（`flow_runs`/`flow_checkpoints`/`flow_operation_intents`）由版本化迁移（当前 `SCHEMA_VERSION=7`，兼容自旧版自动演进）自动补齐，旧库升级无需人工操作。可通过环境变量 `APP_EXECUTION_QUEUE_ENABLED=false` 或全局设置 `execution_queue_enabled=false` 回退为 APScheduler 直接执行；`APP_DURABLE_EXECUTION_ENABLED=false`（或全局设置 `durable_execution_enabled=false`）回退为队列 Worker 直接调用 `run_task_with_logs` 而不写检查点；Worker 未启动或入队失败时也会自动回退。**不引入 Redis/Celery 等外部服务**，SQLite + 单容器仍是完整默认模式。外部副作用在不确定时标记 `UNCERTAIN` 并禁止盲目重发，因此不宣称跨崩溃的 Exactly-Once 语义。当前 `DurableWaitScheduler` 仍为组件级未接入默认执行路径，长等待步骤执行期间会占用默认有界 Worker 槽位与对应账号锁。
- **Telegram 连接**：签到/PulseFlow 的发送与 peer 预热、以及关键词监听的发送路径经统一 `TelegramGateway` 借用既有 `client.py` 引用计数连接：同账号写操作受控串行，FloodWait 冷却按账号隔离（一个账号冷却不阻塞其它账号），peer 预热结果按账号 + 客户端作用域 TTL 缓存。`APP_GATEWAY_ENABLED=false`（或全局设置 `gateway_enabled=false`）或网关绑定失败时自动回退直连，登录、会话文件、凭据与既有 `async with client` 生命周期均不改变。
- 数据库锁定的排查步骤见 [运维手册 - 场景 2：数据库锁定](ops.md#场景-2数据库锁定)。
- 反向代理可以扩展入口流量，但不等同于后端多副本扩展。
# Reliability contracts

Task runs expose execution status separately from business status. A Telegram
message event includes chat/topic scope and a revision; an event delivery gap
must be reported as `unknown`. Plugin v2 identity and grants constrain host RPC
operations, while trusted v1 workers remain process-isolated rather than fully
sandboxed. Run artifacts and replay fixtures are redacted and never contact
Telegram or external providers.
