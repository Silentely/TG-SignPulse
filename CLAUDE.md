# TG-SignPulse

> Telegram 消息监测系统 — 自动化 Telegram 签到、消息发送、关键词监控、AI 回复等任务的统一管理面板。

## 变更记录 (Changelog)

| 日期 | 版本 / 范围 | 说明 |
|------|------------|------|
| 2026-12-31 | 未发布 | AI 群聊回复支持预览后确认发送（草稿绑定用户/账号/群/AI 端点，一次性使用并复核引用与间隔）；JEV 按钮规则建议支持脱敏样本回放审核；新增内置 `reply_classifier` 回复分类插件与只读分类输出契约；AI 动作统一总时限并脱敏尝试日志，修复失败分类与超时处理。 |
| 2026-12-18 | 未发布 | 两步验证密钥加密落盘并兼容旧明文自动迁移，新增 8 个一次性恢复码；面板密码升级为 Argon2id 并透明迁移旧 bcrypt；新增账号会话安全备份重置、文件夹未缓存对话解析、脱敏任务模板分享、一键体检与只读 AI 排障、流式日志导出；支持 Apprise 聚合通知与社区群保号插件；AI 设置支持 OpenAI Responses / Anthropic / Gemini 原生协议。 |
| 2026-12-28 | v2.12.0 | 新增通行密钥登录、两步验证恢复码、任务单步调试、多账号批量操作和 Apprise 通知。数据库自动升级至 v7，回滚需恢复旧备份。 |
| 2026-12-14 | v2.11.0 | 新增任务模板同步、签到日历、排程预览、任务级通知和运行诊断。持久队列、PulseFlow 检查点和统一 Telegram 网关接入默认执行流程，优化备份内存占用和全局交互，修复签到回复确认、重复调度与同名任务勾选问题。 |
| 2026-11-25 | v2.10.0 | 支持账号级 Telegram API 凭据配置并加密存储；仪表盘核心卡片重构（近期执行统计、下一次计划执行与健康告警）；扩展插件页新增「允许加载社区插件」开关与精细化状态控制；任务素材字典支持内置预设回退与动作宏；完善 TOTP 分步登录链路；PulseFlow 节点记录执行耗时并输出状态日志；修复混合凭据漏洞、健康卡深链与会话判定等稳定性缺陷 |
| 2026-11-12 | v2.9.0 | 素材数据字典支持使用统计、内置词条模板与双栏管理；系统设置新增任务执行策略卡片、「强制 Telegram 使用代理」开关与 ChatOps 管理员 user_id 白名单；AI 视觉接入 Cloudflare Workers AI 并增强选项双语识别；社区插件改为默认关闭并按需启用，新增小程序自动签到插件；任务执行前多级预热会话 peer 并合并会话缓存，扩充等待机器人回复默认规则；完善插件能力与错误分类及多项稳定性修复；文档同步对齐新功能 |
| 2026-11-07 | v2.8.1 | 内置插件补齐 Context v2 声明与权限清单；修复插件在身份不完整时存储回退、作用域校验与 worker/宿主行为一致性问题；修复测试串行运行时插件加载缓存泄漏 |
| 2026-11-07 | v2.8.0 | 插件 Context v2 成为强制规范并新增权限沙箱、作用域存储与多项插件能力；执行引擎单轨切换至 PulseFlow v4 并移除引擎选择项；新增 5 款社区插件；流程增加操作回执与幂等校验，修复备份恢复、线程日志与锁释放问题 |
| 2026-10-28 | v2.7.0 | 新增 JEV 语义决策引擎（语义按钮匹配、三态熔断、规则建议、Dashboard 告警与设置页）；增强运行产物留存回放、Bot 契约漂移诊断、通知投递回执、账号生命周期回滚与备份恢复校验；流程事件按话题隔离并展示并行分支结果；修复插件迁移、备份恢复与前端交互问题 |
| 2026-10-19 | v2.6.2 | 修复监听模式下动作序列「自定义插件」禁用问题；支持内置 AI 动作与文本点击多目标顺序点击及防重试风控熔断（Issue #15） |
| 2026-10-16 | v2.6.1 | 修复 WebDAV 客户端重定向 301 探测失败；WebDAV 配置增加「跳过 SSL 证书校验」开关以兼容内网自建与自签证书（Issue #14） |
| 2026-10-14 | v2.6.0 | 接入 PulseFlow (v4) 任务执行引擎：七类控制节点配置化、三路互斥输入与自适应引擎路由、图结构静态校验与 Mermaid 预览、并行分支与断点子流程、v3→v4 灰度切流；新增官方内置 `stock_sniper` 插件；AI 动作超时放宽至 60 秒并修复任务运行态与引擎边界缺陷 |
| 2026-10-07 | v2.5.1 | 修复 WebDAV 自动填充触发「未保存修改」误报、任务编辑页多目标模式说明展示、账号纯数字自然排序及重命名底层连接锁死锁与 0 字节 session 清理（Issue #12） |
| 2026-10-01 | 系统加固与体验优化 | 修复限流器内存增长与计数清零漏洞；修复 ChatOps 停机异常与高频退避重试；优化前端日志实时连接状态展示与防跨代串台 |
| 2026-09-28 | 安全加固与缺陷修复 | 修复删除通配任务误伤同名任务问题；修复旧历史文件编码迁移；增强改密令牌吊销、正则防卡死与配置文件敏感信息脱敏 |
| 2026-09-25 | 稳定性与签到链路修复 | 修复多任务并发导致的连接提前断开与长 FloodWait 冷却漏记问题；修复跨请求账号锁残留与会话文件并发写入冲突 |
| 2026-09-22 | 核心引擎与 AI 适配 | 升级 Telegram 底层库为最新稳定版；优化视觉识别与多款新 AI 模型的参数自动兼容，修复超时与超长重试问题 |
| 2026-09-18 | v2.5.0 | 新增自定义插件与插件市场功能，支持在线调试与沙箱运行；接入 Telegram 机器人交互管理（ChatOps） |
| 2026-09-06 | v2.4.0 | 优化 TOTP 两步验证流程，增加随机时间段任务信息展示，修复多处边界异常 |
| 2026-08-11 | v2.3.0 | 架构全面重构：重做底层任务调度，支持日志实时流式推送；新增账号深链接入与多任务批量检测 |

> 完整历史变更请查阅 [`CHANGELOG.md`](./CHANGELOG.md)。

## 项目愿景

TG-SignPulse 是一个基于 Node.js (Vue 3) + Python (FastAPI) 的 Telegram 自动化任务管理平台，提供 Web 面板统一管理多个 Telegram 账号的定时签到、消息交互、关键词监控和 AI 辅助回复。

当前版本：`tg_signer.__version__` = **2.12.0**。

## 架构总览

```mermaid
graph TD
    A["(根) TG-SignPulse"] --> B["frontend/"];
    A --> C["backend/"];
    A --> D["tg_signer/"];
    A --> E["docs/"];
    A --> F["tests/"];
    A --> G["tools/"];
    B --> B1["Vue 3 + Vite + Pinia"];
    C --> C2["FastAPI + SQLAlchemy + APScheduler"];
    D --> D3["Pyrogram/kurigram + Click CLI"];
    E --> E4["VitePress 文档站"];
    F --> F1["pytest 测试套件"];
    G --> G2["迁移/盘点工具"];

    click B "./frontend/CLAUDE.md" "查看 frontend 模块文档"
    click C "./backend/CLAUDE.md" "查看 backend 模块文档"
    click D "./tg_signer/CLAUDE.md" "查看 tg_signer 模块文档"
    click E "./docs/CLAUDE.md" "查看 docs 模块文档"
    click F "./tests/CLAUDE.md" "查看 tests 模块文档"
```

### 技术栈

| 层级 | 技术选型 |
|------|----------|
| 前端 | Vue 3 + TypeScript + Vite + Pinia + Tailwind CSS 4 + vue-i18n + PWA |
| 后端 API | FastAPI + SQLAlchemy + APScheduler + Pydantic v1（`<2` 钉死） |
| Telegram 引擎 | Pyrogram / kurigram (`tg_signer` 子包) |
| 数据库 | 默认 SQLite (WAL)；可选 `APP_DATABASE_URL` / `DATABASE_URL`（如 PostgreSQL） |
| 认证 | JWT (HS256) + Argon2id（兼容 bcrypt 透明迁移）+ TOTP (pyotp) |
| 部署 | Docker 多阶段构建 + GHCR + docker-compose |
| 文档 | VitePress 1.6 |
| 测试 | pytest + pytest-asyncio + pytest-cov；前端 vitest |

## 模块索引

| 模块 | 路径 | 语言 | 职责 |
|------|------|------|------|
| 前端面板 | `frontend/` | TypeScript/Vue | Web 管理界面：Dashboard/Accounts/Tasks/Logs/Settings |
| 后端 API | `backend/` | Python | FastAPI REST、任务调度、账号管理、签到执行、关键词监控 |
| Telegram 引擎 | `tg_signer/` | Python | Pyrogram 封装、签到/监控 CLI、配置模型、AI 工具 |
| 文档站 | `docs/` | Markdown/VitePress | 用户指南、部署、架构与运维参考 |
| 测试 | `tests/` | Python | pytest 单元/集成（约 70 个 `test_*.py`） |
| 工具 | `tools/` | Python | 旧表盘点、session 迁移 |
| 脚本 | `scripts/` | Shell/JS | 备份、hooks、文档 agent 资源准备 |

## 运行与开发

### 前置要求

- Python 3.10–3.13（`requires-python = ">=3.10,<3.14"`）
- Node.js **22.23.1**（以 `.nvmrc` 为准；CI 与 Docker 同版本；`engines`: `>=22.23.1 <23`）

### 本地开发

```bash
# 后端 (开发常用 8080；Settings 默认 APP_PORT=3000)
pip install -e ".[dev]"
uvicorn backend.main:app --host 127.0.0.1 --port 8080

# 前端 (端口 3000，代理 /api 到 8080；仓库根目录安装 workspace 依赖)
pnpm install
pnpm --dir frontend run dev

# 文档站 (端口 5173)
pnpm run docs:dev
```

### Docker 部署

```bash
docker compose up -d

# 或直接使用 GHCR 镜像
docker run -d -p 8080:8080 -v ./data:/data ghcr.io/<owner>/tg-signpulse:latest
```

### 环境变量（常用）

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `APP_HOST` | `127.0.0.1` | 后端监听地址 |
| `APP_PORT` | `3000` | 后端监听端口 |
| `APP_DATA_DIR` | 自动检测 | 数据目录路径 |
| `APP_SECRET_KEY` | 自动生成 | JWT 签名密钥 |
| `APP_ACCESS_TOKEN_EXPIRE_HOURS` | `12` | Token 有效期 |
| `APP_DATABASE_URL` / `DATABASE_URL` | 空 | 非空时覆盖 SQLite 文件库 |
| `ADMIN_PASSWORD` | 随机生成 | 初始管理员密码 |
| `LOG_LEVEL` | `INFO` | 日志等级 |
| `TZ` / `APP_TIMEZONE` | `Asia/Hong_Kong` | 时区 |
| `APP_MONITOR_SHARD` | — | 监听分片 `i/n` |
| `APP_MONITOR_ACCOUNT_ALLOWLIST` | — | 监听账号白名单 |

## 测试策略

- **后端框架**: pytest + pytest-asyncio + pytest-xdist（可选）
- **覆盖门槛**: `pytest-cov` `fail_under = 40`；最近 `coverage.xml` 行覆盖约 **60%**（8647/14318）
- **运行**: 仓库根目录 `pytest`
- **测试目录**: `tests/`（factories / fixtures / mocks / utils）
- **后端用例**: 约 70 个 `test_*.py`（API、服务、runner、keyword_monitor、tg_session、SSE、ops 等）
- **前端**: `frontend/` 下 `pnpm test`（vitest，约 40 个 `*.spec.ts`）+ `pnpm run typecheck`

## 编码规范

- **Python**: PEP 8，ruff 静态检查（`line-length=88`，规则集显式 select，见 `pyproject.toml`）
- **TypeScript**: `vue-tsc` 严格模式 + Vite 构建
- **代码自动格式化与质量门禁**:
  - **AI / Claude / Agent 提交强制规范（重要）**：所有 AI Agent 与开发者在执行 git commit 前，**必须先对所修改的 Python 文件执行 `ruff format` 与 `ruff check --fix`**（或直接运行 `bash scripts/format`），并在提交前自检 `.venv/bin/ruff format --check .` 确保通过，杜绝 CI 镜像构建在 `Ruff format check` 步骤阻断。
  - **IDE 保存自动格式化**：根目录配置了 `.vscode/settings.json`，保存文件时自动触发 Ruff 格式化与 import 排序
  - **Git 自动修复钩子**：运行 `bash scripts/install-hooks` 安装 `pre-commit`（提交时自动格式化并暂存）与 `pre-push`（质量门禁）
  - **全量一键格式化**：`bash scripts/format`（或 `./.venv/bin/ruff format backend/ tg_signer/ tests/ scripts/`）
  - **开发规范文档**：详见 [`CONTRIBUTING.md`](./CONTRIBUTING.md)
- **注释**: 简体中文，描述意图与约束
- **提交语言**: 中文 Commit 信息（禁止过程性/AI 署名字眼）
- **文档与变更记录规范**:
  - CHANGELOG.md 与 CLAUDE.md 的变更历史**必须使用简明、通俗的人类自然语言书写**（如“修复了 xxx bug”、“优化了 xxx 体验”、“新增了 xxx 功能”）。
  - **严禁机械化罗列底层实现细节、严禁堆砌长篇流水账或测试统计数字**，务必做到让开发者一目了然。
  - 禁止出现「打磨全项目」「10 轮」「迭代」「补扫」等过程性空话。

## 关键架构洞察（扫描刷新 2026-08-05）

### tg_signer/core/ 包

`runtime.py` 约 487 行：`BaseUserWorker` 基座 + `UserSigner` 薄组合壳（继承 4 个 Mixin）。`__init__.py` 透传公共符号并触发 `_patched_invoke` 等 monkey-patch。外部仍 `from tg_signer.core import UserSigner`。

| 类/模块 | 位置 | 职责 |
|---------|------|------|
| `BaseUserWorker` | `runtime.py` | 配置加载、登录、消息发送、AI 工具获取 |
| `UserSigner` | `runtime.py` | 签到执行器组合壳 |
| `SignerRunnerMixin` | `signer_runner.py` | `sign_a_chat` / `normal_run` / 调度 / 消息入口 |
| `SignerActionsMixin` | `signer_actions.py` | 点击/发送/AI + wait_for 主循环 |
| `SignerMatchersMixin` | `signer_matchers.py` | 判定、状态标记、等待轮询 |
| `SignerConfigMixin` | `signer_config.py` | CLI 配置、签名记录、聊天缓存 |
| `UserMonitor` | `monitor.py` | 规则匹配 → 转发/推送 → AI 回复 |
| `UserSignerWorkerContext` | `context.py` | 消息缓存、回调答案、停止标志 |

**AI 交互场景（5 种）**：计算题、图片 OCR、图片选按钮、计算后点击、监控回复。

### Client 生命周期（`tg_signer/core/client.py`）

| 符号 | 约行号 | 职责 |
|------|--------|------|
| `Client(BaseClient)` | 196–324 | 引用计数共享、自动重连、session string |
| `get_client()` | 359–410 | 工厂 + 全局 `_CLIENT_INSTANCES` 缓存 |
| `close_client_by_name()` | 411–455 | 强制关闭，含锁超时 |

- 连接：`__aenter__` → ref+1 → 首次连接最多 5 次重试（SQLite 锁退避）
- 断开：`__aexit__` → ref-1 → 归零 stop 并清理全局字典
- 调用：`_patched_invoke` 信号量限流 + FloodWait 指数退避

### backend/utils/ 工具层（13 个业务模块）

| 模块 | 职责 |
|------|------|
| `time.py` | 统一 UTC（含秒精度 Z 后缀） |
| `time_window.py` | HH:MM 时间窗 / 跨午夜（静默时段等） |
| `tg_session.py` | accounts 存储 + 并发信号量 + session/代理解析 |
| `atomic_io.py` | JSON 原子写（锁 + fsync + rename） |
| `task_logs.py` | 流程日志解析 |
| `storage.py` | 数据目录发现/覆盖/回退 |
| `proxy.py` | 代理 URL 标准化 |
| `account_locks.py` | 账号级异步锁 |
| `cache.py` | TTLCache（签到任务列表等） |
| `memory_monitor.py` | RSS 告警 + GC |
| `names.py` / `paths.py` | 存储名校验 / 目录准备 |
| `version_info.py` | 版本解析与远程更新检查 |

> 历史列表走 `sign_task_history_index`；SSE 走 `sign_history_events` 进程内总线（30s 索引兜底）；`memory_monitor` 在 `main` 启动循环。

### tg_signer/config.py（约 473 行）

**迁移链**：`SignConfigV1` → `SignConfigV2` → `SignConfigV3`（当前）

| 模型 | 用途 |
|------|------|
| `SignConfigV3` | chats + sign_at + random_seconds |
| `SignChatV3` | actions 列表 + message_thread_id |
| `SignAction` + 9 子类 | 由 `SupportAction` / `action` 字段区分 |
| `MonitorConfig` / `MatchConfig` | 关键词监控与匹配（exact/contains/regex/all） |

**9 种动作**：发送文本、发送骰子、按文本点键盘、按图片选选项、计算题回复、图片识别回复、计算后点按钮、关键词监听通知、加入群组或频道（`JOIN_CHAT`，仅 PulseFlow 定时任务）。

### 前端结构要点

- **Components**：87 个 `.vue`（基础 UI / accounts / tasks / settings）
- **Composables**：23 个（`useI18n`≈49 引用、`useToast`≈19、`useConfirm`、任务列表/设置/Dashboard 等页面级）
- **Stores**：`auth`、`accounts`、`activeRuns`
- **API**：`frontend/src/lib/api.ts` 为 barrel；实现按域拆分到 `lib/api/*`（auth/accounts/sign-tasks/config/…）

### 签到任务体系（主路径唯一）

| 项 | 现状 |
|----|------|
| 路由 | `/api/sign-tasks`（`sign_tasks_v2.py`）+ `POST /api/batch/sign-tasks` |
| 存储 | JSON 文件（`signs_dir/account/task/config.json`） |
| 服务 | `services/sign_tasks.py` 门面 + runner/history/crud 等拆分模块 |
| 旧版 | `/api/tasks`、ORM Task/TaskLog、`services/tasks.py` **已完全移除** |

失败分类：`backend/services/sign_task_failure.py`（历史 `failure_category`）。  
运维：`/api/ops/scheduled-jobs`、`/backup/*`、`/memory`、`/runtime-status`、`/version`。  
残留旧表盘点：`tools/check_legacy_tasks.py`。  
监听分片：`APP_MONITOR_SHARD=i/n`、`APP_MONITOR_ACCOUNT_ALLOWLIST`。

### 签到 / 监听执行摘要

- **定时/手动签到**：`execute_sign_task` 分阶段流水线（配置 → 账号预检 → 账号锁+冷却 → `BackendUserSigner.run_once` → 历史+通知）；`CancelledError` 不写失败历史。细节见 [`backend/CLAUDE.md`](./backend/CLAUDE.md)。
- **CRUD/聚合**：`SignTaskCrudMixin` + `config_build` / `group`；对话列表 `chats_cache.json`（见 backend 专章）。
- **历史**：JSON 文件 + `_recent_index.jsonl` 轻量索引（SSE/最近列表）；详情仍读原 history。
- **关键词监听**：`KeywordMonitorService._on_message`（seen 去重 → 规则过滤 → 匹配 → 推送/continue）；continue 支持 action 1/2/3/4/5/6/7/9。
- **前端**：Tasks / Accounts / Logs / Dashboard / Settings 全链路见 [`frontend/CLAUDE.md`](./frontend/CLAUDE.md)。
- **CLI**：`tg-signer` 全局选项与子命令表见 [`tg_signer/CLAUDE.md`](./tg_signer/CLAUDE.md)。

### 部署与 CI

| 项 | 说明 |
|----|------|
| 镜像 | 多阶段 `Dockerfile`：Node **22.23.1** 构建前端 → Python **3.11-slim** 装包；静态资源进 `/web`；`HEALTHCHECK` → `/healthz` |
| 依赖解析 | `uv.lock` 纳入版本控制，为依赖的唯一真相来源：`Dockerfile` 与 CI 均 `uv export --format requirements-txt` 后 `pip install -r`，改 `pyproject.toml` 须同步 `uv lock` |
| 编排 | `docker-compose.yml`：数据卷 `./data:/data`，`APP_SCHEDULER_LOCK=1`，探针 `/readyz` |
| CI | `.github/workflows/docker.yml`：`test`（pytest 并行 + 核心 ruff）→ `frontend-test`（typecheck + vitest）→ 多架构 build/push GHCR（`main`/`dev`/`v*`） |
| 文档站 | VitePress，`docs/`；开发端口 5173。模块地图见 [`docs/CLAUDE.md`](./docs/CLAUDE.md) |
| 测试地图 | [`tests/CLAUDE.md`](./tests/CLAUDE.md) |

人类可读架构说明与运维场景：`docs/reference/architecture.md`、`docs/reference/ops.md`（与上表交叉对齐，不重复粘贴实现）。

## AI 使用指引

- 改代码前先读对应模块 `CLAUDE.md`（根 / backend / frontend / tg_signer / docs / tests）
- 跨模块改动需理解 `tg_signer/core/client.py` 生命周期与 `backend/services/` 调用链
- 配置模型：`tg_signer/config.py`；后端适配：`backend/services/sign_tasks.py` 及 `sign_task_*`
- 签到 runner / 历史 / 关键词 continue：优先 `backend/CLAUDE.md` 流水线与监控专章
- 前端 API：`frontend/src/lib/api.ts`（barrel）与 `lib/api/*`；类型：`lib/types.ts`；Tasks 列表见 frontend 专章
- 登录流程：`backend/services/telegram/`（`login_phone` / `login_qr` / `accounts` / `sessions`）
