# TG-SignPulse 文档

> Telegram 多账号自动化、任务编排、关键词监听和 AI 验证处理控制台。

<p align="center">
  <img src="/screenshots/dashboard.png" alt="TG-SignPulse 仪表盘概览" style="border-radius: 8px; box-shadow: 0 6px 24px rgba(0,0,0,0.25); border: 1px solid var(--vp-c-divider);">
</p>

## 产品简介

TG-SignPulse 用来集中管理多个 Telegram 账号，并把「发送消息、点击按钮、识图答题、监听关键词、推送通知」这些动作组合成可重复执行的自动化流程。它同时提供 Web 面板、后端 API、调度器和执行引擎，适合长期稳定挂机。

## 适用场景

- 自动签到、每日打卡、积分领取
- 机器人交互流程编排
- 群组或频道关键词监听与自动响应
- AI 识图、OCR、计算题、按钮验证
- JEV 原生语义决策与按钮规则自愈
- 多账号共享同一套任务模板
- Docker / VPS 持续部署

## 技术架构

| 层级 | 技术 |
|------|------|
| 前端 | Vue 3、Vue Router、Pinia、Tailwind CSS 4、Vite、PWA |
| 后端 | FastAPI、Uvicorn、SQLAlchemy、SQLite (WAL)、APScheduler |
| 认证 | JWT (HS256)、TOTP 2FA、bcrypt、Rate Limiting |
| Telegram | Pyrogram / Kurigram、Session File / String 双模式 |
| AI | OpenAI SDK（兼容接口）、识图 / OCR / 计算题 / AI 群聊回复 |
| 语义引擎 | **JEV (SystemOne 协议)**、三态熔断降级 (closed/half_open/open)、规则优化建议 |
| 数据库 | **默认 SQLite**；可选 `APP_DATABASE_URL` 使用 PostgreSQL |
| 部署 | Docker Multi-stage、GitHub Actions、GHCR |

## 核心能力

- **多账号管理**：支持短信登录、二维码登录、2FA 密码、状态检测、重新登录
- **任务编排**：支持固定时间、时间段随机执行、监听触发三种执行模式
- **AI 动作**：支持识图选项、OCR 文本提取、计算题作答、AI 推断后点按钮、AI 群聊回复（读取最近 20 条群消息、引用回复/跳过、只读预览、确认门、去重防重与 25 天发言间隔与未发送通知）
- **素材字典选择器**：发送文本旁「插入字典」按钮（搜索字典、随机/轮询、整句/混排插入、已删除提示）
- **JEV 语义决策**：专为 Telegram 打造的原生语义决策引擎、三态熔断保护与规则自愈建议（Suggestions）
- **关键词监听**：支持包含、完全匹配、正则；支持继续执行后续动作
- **推送通知**：支持 Telegram Bot、转发、Bark、自定义 URL
- **多账号共享任务**：一套任务可绑定多个账号执行
- **运维友好**：提供健康检查、日志可视化、导入导出、持久化数据目录

## 文档导航

### 快速开始

| 文档 | 说明 |
|------|------|
| [快速开始](guide/quick-start.md) | 5 分钟部署、登录、添加账号、创建第一个任务 |

### 部署方式

| 文档 | 说明 |
|------|------|
| [Docker 部署](deploy/docker.md) | Docker、Compose、GHCR 镜像、升级与持久化 |

### 使用指南

| 文档 | 说明 |
|------|------|
| [账号管理](guide/accounts.md) | 短信登录、二维码登录、2FA、代理、会话模式 |
| [任务编排](guide/tasks.md) | 任务模型、动作类型、执行模式、多账号共享 |
| [AI 动作](guide/ai.md) | OpenAI 配置、默认模型、自定义提示词 |
| [JEV 语义决策](guide/jev.md) | 专为 Telegram 打造的按钮语义推断、三态熔断降级与智能规则建议 |
| [自定义插件](guide/plugins.md) | 本地 Action 插件扩展、进程控制与测试 |
| [关键词监听](guide/keyword-monitor.md) | 监听模式、推送通道、后续动作、模板变量 |
| [备份与恢复](guide/backup-webdav.md) | 完整备份、自动备份、远端下载、换机恢复 |

### 配置指南

| 文档 | 说明 |
|------|------|
| [配置参考](reference/configuration.md) | 环境变量、数据目录、配置文件、默认行为 |
| [运维手册](reference/ops.md) | 健康检查、日志、备份恢复、升级建议 |
| [升级与回滚](reference/upgrade-rollback.md) | v2.11.0 → v2.12.0 数据库迁移（v3 → v7）、备份与回滚步骤 |
| [系统架构](reference/architecture.md) | 前后端、调度器、执行引擎、数据流 |
| [加群动作与风险](reference/join-chat.md) | JOIN_CHAT 动作、四态结果、护栏与风险声明 |
| [开发规范](reference/development.md) | Python/前端基线、测试与变更原则 |

### 其他

| 文档 | 说明 |
|------|------|
| [常见问题](faq.md) | 登录、AI、镜像、数据持久化、监听常见问题 |

## 目录结构

```text
TG-SignPulse/
├── backend/            # FastAPI 后端
│   ├── api/            #   API 路由层（含 semantic.py 语义决策）
│   ├── core/           #   配置、认证、数据库
│   ├── models/         #   SQLAlchemy 数据模型
│   ├── services/       #   业务逻辑层（签到、监听、Telegram、semantic/）
│   ├── scheduler/      #   APScheduler 调度器
│   └── utils/          #   工具函数
├── tg_signer/          # Telegram 自动化引擎
│   ├── core/           #   签到执行核心（Client / runtime / 动作 / 匹配）
│   ├── semantic/       #   JEV 语义客户端与 SystemOne 协议
│   ├── config.py       #   任务配置模型 (V1→V2→V3)
│   ├── ai_tools.py     #   AI 工具集成
│   └── async_utils.py  #   异步工具
├── frontend/           # Vue 3 前端
│   ├── src/
│   │   ├── views/      #     页面组件
│   │   ├── components/ #     通用组件（含 settings/JevSettings, TaskRuleSuggestionsPanel）
│   │   ├── stores/     #     Pinia 状态管理
│   │   ├── composables/#     组合式函数
│   │   └── lib/        #     API 调用与类型定义
│   └── vite.config.ts
├── docker/             # Docker 入口脚本
├── docs/               # 项目文档 (VitePress)
├── Dockerfile          # 多阶段构建
├── docker-compose.yml  # Compose 编排
└── pyproject.toml      # Python 项目配置
```

## 数据目录结构

```text
/data
├── db.sqlite                    # 主数据库
├── .app_secret_key              # 数据密钥，默认也用于 JWT 签名
├── .admin_bootstrap_password    # 初始管理员密码
├── .global_settings.json        # 全局设置
├── .openai_config.json          # AI 配置
├── .telegram_api.json           # Telegram API 配置
├── logs/                        # 任务执行日志
├── sessions/                    # Telegram 会话文件
│   ├── accounts.json            # 账号元数据
│   └── *.session                # Session 文件
├── plugins/                     # 自定义 Action 插件
└── .signer/                     # 签到引擎工作目录
    ├── .jev_config.json         # JEV 语义接口配置
    ├── signs/                   # 任务配置
    │   └── <account>/
    │       └── <task>/config.json
    ├── history/                 # 执行历史
    └── avatars/                 # 头像缓存
```

## 运行架构

```text
Browser (Vue 3 SPA)
  └── FastAPI API (/api)
        ├── AuthService (JWT + TOTP)
        ├── Runtime Foundation (RuntimeContext / TaskSupervisor / 生命周期 / 诊断)
        ├── TelegramService (账号管理)
        ├── SignTaskService (任务 CRUD + 执行)
        ├── SemanticService (JEV 语义决策、熔断、规则建议)
        ├── PluginService (自定义插件进程控制与 IPC)
        ├── KeywordMonitorService (后台监听)
        ├── APScheduler (定时触发)
        ├── SQLite (WAL mode) + PersistenceBridge (JSON 主写 / ORM 镜像)
        └── tg_signer Engine
              ├── Pyrogram/Kurigram Client
              ├── PulseFlow v4 (ExecutionGraph / 持久化检查点与副作用组件)
              ├── OpenAI API (AI 多模态动作)
              ├── JevClient (SystemOne 语义决策与熔断降级)
              └── Telegram API
```

> 运行时组件（持久化队列、Gateway、Durable Checkpoint、L0/L2 决策）的"已接入 / 组件级"边界见
> [系统架构 - 自动化运行时分层](reference/architecture.md#自动化运行时分层-下一代演进)。

## 镜像版本说明

| 触发条件 | 行为 | 用途 |
|----------|------|------|
| `main` 推送 | `main` / `main-<sha>` | 稳定主干滚动镜像 |
| `dev` 推送 | `dev` / `dev-<sha>` | 开发预发 |
| Git 标签 `v*` | `vX.Y.Z` + `latest` | 正式发版（一次构建） |

## 推荐阅读顺序

1. [快速开始](guide/quick-start.md)
2. [Docker 部署](deploy/docker.md)
3. [账号管理](guide/accounts.md)
4. [任务编排](guide/tasks.md)
5. [JEV 语义决策](guide/jev.md)
6. [备份与恢复](guide/backup-webdav.md)
7. [配置参考](reference/configuration.md)
8. [AI 动作](guide/ai.md)
9. [关键词监听](guide/keyword-monitor.md)
