# 配置参考

## 核心环境变量

| 变量 | 默认值 | 必须 | 说明 |
|------|--------|------|------|
| `APP_SECRET_KEY` | 自动生成并落盘 | ✅ 生产必设 | 当前数据密钥，用于敏感设置、TOTP 和默认备份加密 |
| `APP_SECRET_KEY_ID` | `default` | | 当前数据密钥标识，轮换时使用新 ID |
| `APP_SECRET_KEY_PREVIOUS` | `{}` | | 历史数据密钥 JSON 对象，最多 8 个，仅用于解密 |
| `APP_JWT_SECRET_KEY` | 回退到当前 `APP_SECRET_KEY` | | 独立签发和验证 JWT，详见[停服轮换](#离线密钥轮换) |
| `ADMIN_PASSWORD` | 随机生成 | ✅ 建议设置 | 首次启动时 `admin` 的初始密码 |
| `APP_CORS_ALLOW_ORIGINS` | `http://127.0.0.1:3000,http://localhost:3000` | | 允许访问后端 API 的前端来源（逗号分隔） |
| `APP_DATA_DIR` | `/data` | | 数据目录 |
| `APP_HOST` | `127.0.0.1` | | 本地直接运行时的监听地址 |
| `APP_PORT` | `3000` | | 本地直接运行时的监听端口 |
| `PORT` | `8080` | | Docker 容器内实际监听端口 |
| `TZ` | `Asia/Hong_Kong` (本地) / `Asia/Shanghai` (容器) | | 时区，影响任务调度 |
| `LOG_LEVEL` / `APP_LOG_LEVEL` | `INFO` | | 后端日志级别，可选 `DEBUG`、`INFO`、`WARNING`、`ERROR`、`CRITICAL` |
| `DISABLE_ACCESS_LOG` | 未设置 | | 本地直接运行时，设为 `1`、`true` 或 `yes` 禁用 Uvicorn 访问日志；Docker 入口仅在 `LOG_LEVEL=DEBUG` 时启用访问日志 |
| `APP_DATABASE_URL` / `DATABASE_URL` | （空=本地 SQLite） | | SQLAlchemy URL，可切换 Postgres 等 |
| `APP_DURABLE_RUN_RETENTION_DAYS` | `30` | | 持久运行保留天数，非正数回退到默认值。只清理成功、失败、取消、超时的已结束运行及其检查点与操作回执 |
| `APP_TASK_MIRROR_STARTUP_RECONCILE` | `true` | | 启动后只读核对任务 JSON 与 ORM 镜像，设为 `false` 关闭 |
| `APP_TASK_DELETION_STARTUP_REPLAY` | `true` | | 启动后重放未完成的任务删除。关闭后，通配任务展开前仍会尝试重放 |
| `SIGN_HISTORY_MAX_SUBSCRIBERS` | `64` | | 每进程签到历史 SSE 连接上限，超限返回 HTTP 503 |
| `TASK_LOG_MAX_SUBSCRIBERS_PER_STREAM` | `32` | | 单个账号、任务、运行组合的日志订阅上限，超限时 WebSocket 关闭码为 1008 |
| `TASK_LOG_MAX_TOTAL_SUBSCRIBERS` | `256` | | 每进程任务日志订阅总上限，超限时 WebSocket 关闭码为 1008 |
| `APP_SCHEDULER_LOCK` | `1` | | 多实例调度文件锁；`0` 关闭 |
| `APP_LEGACY_TASKS_READONLY` | `1` | | 历史变量；旧 `/api/tasks` 路由已删除，无效果 |
| `APP_MONITOR_SHARD` | （空） | | 监听分片 `i/n`，如 `0/3` |
| `APP_MONITOR_ACCOUNT_ALLOWLIST` | （空） | | 逗号分隔，仅这些账号参与关键词监听 |
| `APP_VERSION` | （空=使用包版本） | | 覆盖显示/比较用版本号；空或 `0.0.0` 占位回退包版本 |
| `GIT_SHA` | （空） | | Git commit SHA |
| `GIT_BRANCH` | （空） | | Git 分支或 tag 名 |
| `BUILD_TIME` | （空） | | UTC 构建时间 ISO 字符串 |
| `APP_UPDATE_CHECK` | `1` | | `0/false/off` 关闭服务端远程版本检查 |
| `APP_UPDATE_CHECK_URL` | GitHub Releases latest | | 远程版本 JSON 源（必须 https） |
| `APP_ACCESS_TOKEN_EXPIRE_HOURS` | `12` | | JWT Token 过期时间（小时） |
| `APP_TOTP_VALID_WINDOW` | `1` | | 面板 2FA 时间窗口容差（0=仅当前30s） |
| `ENABLE_API_DOCS` | `false` | | 启用 Swagger UI 与 OpenAPI 规范端点（`/docs`、`/redoc`、`/openapi.json`）；默认关闭以加固生产安全 |
| `APP_MAX_REQUEST_BODY_BYTES` | `4194304`（4 MiB） | | 单次 HTTP 请求体上限（字节，钳制在 1 KiB ~ 1 GiB）。超限返回 413 JSON（含 `request_id`）；`/api/ops/backup/import` 豁免，会话导入与插件上传按各自业务上限放行 |
| `APP_TRUST_PROXY_HEADERS` | 未设置 | | 设为 `1`/`true`/`yes`/`on` 时信任 `X-Forwarded-Proto` 判断 HTTPS 并下发 HSTS；仅部署在可信反向代理后可开启，纯 HTTP 自托管保持关闭 |
| `WEB_CONCURRENCY` | `1` | | Web Worker 进程数。TG-SignPulse 采用单写进程原子文件模型，生产环境请务必保持为 `1` |

### Passkey

Passkey（通行密钥）是可选的面板登录方式，默认关闭。生产环境启用时，请使用固定域名和浏览器信任的 HTTPS 证书。纯局域网 HTTP 部署保持 `APP_PASSKEY_ENABLED=0`。本地开发可使用 `http://localhost`。

将下面的域名替换为面板实际使用的域名，将变量设在服务运行环境中，然后重启服务。使用仓库的 Docker Compose 配置时，将变量加入 `app` 服务的 `environment`。

```text
APP_PASSKEY_ENABLED=1
APP_PASSKEY_RP_ID=sign.example.com
APP_PASSKEY_ORIGINS=https://sign.example.com
WEB_CONCURRENCY=1
```

`GET /api/auth/passkey/status` 无需登录，返回 HTTP 200 和 `{"enabled": true}` 或 `{"enabled": false}`。关闭功能时，其他 Passkey 端点返回 HTTP 404。

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `APP_PASSKEY_ENABLED` | `0` | 设置为 `1` 启用 Passkey |
| `APP_PASSKEY_POLICY` | `optional` | 当前只支持可选策略，用户可继续选择密码登录 |
| `APP_PASSKEY_RP_ID` | 空 | 启用时必填。填写小写注册域名或其子域名，例如 `sign.example.com`。本地开发可用 `localhost` |
| `APP_PASSKEY_ORIGINS` | 空 | 启用时必填。填写浏览器实际访问的来源，多个来源以逗号分隔，例如 `https://sign.example.com` |
| `APP_PASSKEY_RP_NAME` | `TG-SignPulse` | 身份验证器显示的服务名称 |
| `APP_PASSKEY_CHALLENGE_TTL_SECONDS` | `120` | 服务端一次性挑战有效期，建议设为 60 至 180 秒 |
| `APP_PASSKEY_TIMEOUT_MS` | `60000` | 请求浏览器完成操作的超时，单位为毫秒 |
| `APP_PASSKEY_MAX_PER_USER` | `10` | 每个用户可注册的 Passkey 数量上限 |

RP ID 和来源主机名需要是注册域名或其子域名。服务启动时使用依赖内置的 Public Suffix List 快照离线校验，拒绝 `co.uk`、`com.cn`、`github.io` 等公共后缀。每个来源须精确填写为 `scheme://host[:port]`，主机名须等于 RP ID 或是同一注册域内的子域名。例如 `https://sign.example.co.uk` 可以使用 `example.co.uk` 或 `sign.example.co.uk` 作为 RP ID。RP ID 中不能有裸 IP、协议、端口、路径或通配符，来源中的默认端口应省略。开发示例为 `APP_PASSKEY_RP_ID=localhost` 和 `APP_PASSKEY_ORIGINS=http://localhost:5173`。WebAuthn 来源来自显式配置，跨域访问还需按部署配置 `APP_CORS_ALLOW_ORIGINS`。启用后，配置缺失或无效会阻止服务启动。

启用后，在支持 WebAuthn 的浏览器中打开面板。首次使用时先用密码登录，在「个人中心 → 通行密钥」中添加通行密钥，按提示使用设备解锁方式、安全密钥或支持通行密钥的密码管理器完成验证。以后可在登录页选择「使用通行密钥登录」，完成设备验证后直接登录面板，无需再输入 TOTP 验证码。也可继续使用密码及已配置的 TOTP 或恢复码登录。

添加和撤销均需复核当前密码。已启用 TOTP 的用户还需输入验证码或一次性恢复码。同一个验证码在 2 分钟内不可重复使用，若刚用该验证码登录，请等验证器刷新出新码或使用未用过的恢复码。用恢复码通过注册复核时，该码已被消费，即使随后取消浏览器提示也需使用新码重试。撤销通行密钥会使该用户的所有现有面板令牌失效，面板会要求重新登录。

挑战保存在服务进程内。启用时请保持单个 Web Worker，进程重启后需重新开始注册或登录。

如果设备丢失，可用密码和适用的 TOTP 或恢复码登录，撤销旧通行密钥并补注册。管理员可在使用同一数据库配置的服务环境中执行 `python -m scripts.reset_user_passkeys <username>`，删除该用户的全部通行密钥并吊销现有面板令牌。服务进程会按数据库中更新后的令牌世代号拒绝旧注册挑战。旧挑战提交后即被消费，未提交的挑战按有效期过期。Docker Compose 中可执行 `docker compose exec --user app app python -m scripts.reset_user_passkeys <username>`。

### 时区管理

时区可通过两种方式配置：

**方式一：环境变量（部署时）**

在 Docker Compose 或启动命令中设置 `TZ` 环境变量：

```yaml
environment:
  - TZ=Asia/Shanghai
```

**方式二：Web 面板（运行时）**

进入 **设置** → **通用设置** → **时区**，选择目标时区后保存。支持 22 个常用时区：

| 区域 | 可选时区 |
|------|----------|
| 亚洲 | Shanghai、Hong Kong、Tokyo、Seoul、Singapore、Taipei、Bangkok、Dubai、Kolkata |
| 欧洲 | London、Berlin、Paris、Moscow |
| 美洲 | New York、Chicago、Denver、Los Angeles、Sao Paulo |
| 大洋洲/非洲 | Sydney、Cairo、Auckland |
| 通用 | UTC |

**生效规则：**

- 面板设置优先于环境变量
- 修改后立即生效，定时任务调度器会自动切换到新时区
- 影响所有 Cron 定时任务的触发时间、日志中的时间显示以及签到日历的日期归属

## 调度与任务执行

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `SIGN_TASK_FLOW_RETRY_ATTEMPTS` | `1` | 流程级重试缺省值（面板「高级参数」可覆盖）。**仅当任务 config 未写入 `retry_count` 键时生效**；任务表单/创建接口写入的 `retry_count` 优先 |
| `SIGN_TASK_RETRY_BACKOFF_STEPS` | `0` | 流程重试时回退的步数（0 = 从失败步骤继续，不重发已完成的步骤） |
| `SIGN_TASK_RETRY_DELAY` | `1.0` | 流程重试等待秒数兜底值（仅当目标聊天未配置 `action_interval` 时生效；已配置时按其指数退避加抖动） |
| `SIGN_TASK_HISTORY_MAX_ENTRIES` | `100` | 每个任务保留的历史记录条数 |
| `SIGN_TASK_HISTORY_MAX_FLOW_LINES` | `5000` | 历史记录中保留的最大流程日志行数 |
| `SIGN_TASK_HISTORY_MAX_LINE_CHARS` | `2000` | 单行日志最大字符数 |
| `SIGN_TASK_HISTORY_MAX_AGE_DAYS` | `3` | 启动时清理超过 N 天的 history/*.json |
| `SIGN_TASK_LIST_CACHE_TTL` | `30` | 任务列表内存缓存秒数 |
| `SIGN_TASK_LAST_TARGET_HISTORY_LIMIT` | `8` | 回填 last_target 时拉取聊天历史条数 |
| `SIGN_TASK_HISTORY_LOOKBACK` | `12` | 执行中查找按钮/回退处理时拉取的最近消息条数 |
| `SIGN_TASK_POST_SEND_TERMINAL_TIMEOUT` | `3` | 发送文本/骰子后等待 bot「已签到/签到成功」的秒数；`0` 关闭 |
| `SIGN_TASK_PEER_DIALOG_LIMIT` | `500` | 任务执行前通过 `get_dialogs` 预热会话缓存的上限条数（最小 1），为内存会话填充频道 access_hash |
| `CHATS_CACHE_TTL_SECONDS` | `1800` | 账号会话列表缓存文件（`chats_cache.json`）有效期（秒）；刷新时与历史旧缓存增量合并 |
| `PULSEFLOW_ENGINE_OVERRIDE` | （空=PulseFlow v4） | 紧急回退开关。设为 `classic` 或 `v3` 触发紧急回滚 Classic 引擎运行并记录 Critical 级别告警；若任务为 `flow_graph` 图结构任务则显式拒绝抛错 |
| `APP_GATEWAY_ENABLED` | `true` | 是否让签到/PulseFlow/关键词监听经统一 `TelegramGateway` 借用既有连接（账号级写串行、FloodWait 冷却、peer 缓存）。设为 `false`（或全局设置文件 `gateway_enabled: false`，面板暂未提供开关）回退直连；绑定失败时也会自动回退 |
| `APP_EXECUTION_QUEUE_ENABLED` | `true` | 调度触发是否先写入 SQLite 持久执行队列；`false` 或 Worker 不可用时回退 APScheduler 直接执行 |
| `APP_DURABLE_EXECUTION_ENABLED` | `true` | 队列 Worker 的签到运行是否启用持久检查点与 `UNCERTAIN` 恢复；`false` 时回退 `run_task_with_logs` 直接执行 |

> 说明：已移除「签到前扫历史今日终态即跳过」。手动/定时均直接执行动作流；若 bot 在执行过程中返回「已签到 / 签到成功」等，再停止后续步骤。定时是否当日应跑仍由本地 `sign_record`（`get_now()` / `TZ`·`APP_TIMEZONE`，默认香港时区）控制。

## AI 视觉相关

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `AI_VISION_TIMEOUT` | `25` | 单次 AI 视觉请求超时秒数（最小 3），受动作剩余时间限制 |
| `SIGN_TASK_AI_ACTION_TIMEOUT` | `60` | 一次 AI 动作的总时限（秒，最小 10），包含主备切换、参数降级和重试 |
| `AI_VISION_RETRY_ATTEMPTS` | `2` | AI 视觉请求总尝试次数（含首次请求，最小 1） |
| `AI_VISION_RETRY_DELAY` | `0.6` | 重试基础延迟秒数（线性递增：attempt × delay） |
| `AI_VISION_MAX_TOKENS` | `512` | AI 视觉输出 token 预算（含思考 token，最小 16）；响应被截断（finish_reason=length）时自动翻倍重试（封顶 4096） |
| `AI_VISION_REASONING_EFFORT` | 未设置 | AI 视觉推理力度，可选 `low`/`medium`/`high`/`none`（none 关闭思考，仅部分厂商/模型支持，如商汤 SenseNova、DeepSeek；未配置或非法值不发送）。面板「AI 模型配置」可设置，选「默认（不设置）」即清除该环境变量。若网关拒绝该参数（如 Vercel AI Gateway 返回 400 Invalid input），请求会自动降级重试，无需按模型/渠道配置（见下方说明） |
| `AI_VISION_MAX_EDGE` | `640` | 图片预处理最大边长像素 |
| `AI_VISION_JPEG_QUALITY` | `85` | 图片预处理 JPEG 压缩质量 |
| `AI_VISION_WHITE_THRESHOLD` | `245` | 图片白色边框裁剪阈值 |

> 说明：AI 视觉请求采用「参数兼容降级阶梯」——先按完整参数（`response_format: {"type":"json_object"}` + `reasoning_effort`）发起；被网关以 400/403/422 参数校验类错误拒绝（如 Vercel AI Gateway 的 `Invalid input`）时，自动依次降级为去掉 `reasoning_effort`、改用 Vercel 官方 `reasoning: {"enabled": false}` 关闭思考（仅当设置为 `none` 时启用，且优先与 JSON mode 组合）、去掉 `response_format`、最后退回裸请求重试，确保不因参数不兼容而失败。认证（401）、配额（429）与 5xx 瞬时错误不触发降级；上下文超长、内容策略等非参数错误也不触发降级。
>
> 针对 OpenAI GPT-5 与 o 系列（o1/o3/o4）等新架构模型：系统自动适配 `max_completion_tokens` 代替废弃的 `max_tokens`，并自动省略不支持的 `temperature` 参数；当遭遇不同网关/代理对 token 参数或 `temperature` 的互斥报错时，系统会自动进行双向参数名互换及 `temperature` 剔除重试，并包含单次请求防振荡死循环熔断保护。
>
> 选型建议：视觉模型的强项语言与签到 Bot 的题面语言保持一致。Bot 提供英文界面时优先选英文视觉模型（如 `gpt-5-nano`、`gpt-4o`、Claude 系列或 Cloudflare 的 Llama 3.2 Vision）；中文界面的 Bot 优先选中文优化模型（如 Qwen-VL、GLM-4V）。详见 [AI 动作 · 视觉模型的语言选择](../guide/ai.md#视觉模型的语言选择)。

## JEV 语义接口配置

配置文件默认位于 `/data/.signer/.jev_config.json`，可在 **系统设置** → **JEV 设置** 中保存接口地址、模型、密钥与超时。使用方式与工作机制详见 [JEV 语义决策引擎](../guide/jev.md)。

| 环境变量 | 默认值 | 生效条件 |
|------|--------|------|
| `JEV_API_KEY` | 空 | 未保存可解密的非空密钥时兜底使用 |
| `JEV_BASE_URL` | `https://api.typesafe.ai/v1` | 未保存接口地址，或保存值仍为官方默认地址时使用 |
| `JEV_MODEL` | `jev-1.13.0` | 未保存模型，或保存值仍为默认模型时使用 |

这些变量不会自动启用语义功能；`enabled` 默认 `false`。通过面板保存的非默认接口地址和模型优先于环境变量。

## 容器相关

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `APP_AUTO_FIX_DATA_PERMS` | `1` | 容器启动时自动修复 `/data` 权限 |
| `APP_UID` | `10001` | 容器默认运行 UID |
| `APP_GID` | `10001` | 容器默认运行 GID |

## 面板保存的配置文件

这些文件位于数据目录根部，由面板自动管理：

| 文件 | 说明 |
|------|------|
| `.app_secret_key` | 自动生成的数据密钥 |
| `.admin_bootstrap_password` | 初始管理员密码（自动生成时写入） |
| `.global_settings.json` | 全局设置（面板「系统设置」保存） |
| `.openai_config.json` | AI 配置（面板「AI 设置」保存） |
| `.rate_limit_blocks.json` | 限流活动封锁记录（0600 权限，自动恢复与清理） |
| `.telegram_api.json` | Telegram API 配置 |
| `.signer/.jev_config.json` | JEV 语义接口配置（位于工作目录 `.signer/` 下） |

## 全局设置文件

`.global_settings.json` 常见字段：

```json
{
  "sign_interval": 1,
  "log_retention_days": 3,
  "data_dir": "/data",
  "global_proxy": "<Fernet加密的密文>",
  "telegram_bot_notify_enabled": true,
  "telegram_bot_login_notify_enabled": true,
  "telegram_bot_task_failure_enabled": true,
  "telegram_bot_token": "<Fernet加密的密文>",
  "telegram_bot_chat_id": "123456789",
  "telegram_bot_message_thread_id": null
}
```

> ⚠️ `telegram_bot_token`、`webdav_password`、通知 Webhook 与推送密钥（`wecom_webhook_url` / `feishu_webhook_url` / `dingtalk_webhook_url` / `discord_webhook_url` / `server_chan_send_key` / `bark_url` / `apprise_urls`）、`custom_url` 与 `global_proxy` 会以 `fernet:` 密文落盘，面板读写时自动加解密；首次读取旧版明文设置文件会自动原子迁移为密文（权限 `0600`）。备份归档中同样保存密文，恢复时需提供对应的数据密钥和 ID；密钥不匹配或密文损坏时，相关字段按未配置处理且不会误发通知。

## AI 配置文件

`.openai_config.json`：

```json
{
  "api_key": "<Fernet加密的密文>",
  "base_url": "https://api.openai.com/v1",
  "model": "gpt-5-nano"
}
```

> ⚠️ `api_key` 字段存储的是 Fernet 加密后的密文（以 `fernet:` 开头），由面板自动加密/解密。从旧版本升级后首次保存会自动将明文转换为加密格式。

支持任何 OpenAI 兼容接口（如 Azure OpenAI、本地 LLM 等）及 Cloudflare Workers AI：
- 若使用 Cloudflare Workers AI，`model` 填写以 `@cf/` 开头的模型（例如 `@cf/meta/llama-3.2-11b-vision-instruct`），`base_url` 填写 Cloudflare Account AI 接口地址（如 `https://api.cloudflare.com/client/v4/accounts/{account_id}/ai`），`api_key` 填写 Cloudflare API Token。系统自动适配 Cloudflare REST 调用规范与图片格式。

## JEV 语义配置文件

`.signer/.jev_config.json`：

```json
{
  "enabled": true,
  "drift_enabled": false,
  "mode": "official",
  "base_url": "https://api.typesafe.ai/v1",
  "model": "jev-1.13.0",
  "api_key": "<Fernet加密的密文>",
  "timeout_seconds": 8.0
}
```

- `enabled`：是否在打卡中启用 SystemOne 语义决策。
- `drift_enabled`：是否保存脱敏按钮标签以生成可供回放审核的按钮规则建议，默认关闭。
- `mode`：运行模式，`official`（官方托管服务）或 `custom`（自定义端点）。
- `base_url`：语义决策服务端点。
- `model`：默认模型 `jev-1.13.0`。
- `api_key`：访问凭据，保存时经过 Fernet 对称加密。

## Telegram API 配置文件

`.telegram_api.json`：

```json
{
  "api_id": "123456",
  "api_hash": "your_hash",
  "is_custom": true
}
```

不设置时使用内置默认配置。自定义配置从 [my.telegram.org](https://my.telegram.org) 获取。

## 数据目录结构

```text
/data
├── db.sqlite                    # 主数据库（SQLite WAL）
├── .app_secret_key              # 自动生成的数据密钥
├── .admin_bootstrap_password    # 初始密码
├── .global_settings.json        # 全局设置
├── .openai_config.json          # AI 配置
├── .telegram_api.json           # Telegram API 配置
├── .rate_limit_blocks.json      # 限流活动封锁记录（可选）
├── logs/                        # 任务执行日志文件
├── sessions/                    # Telegram 会话
│   ├── accounts.json            # 账号元数据（session string 模式）
│   └── *.session                # Session 文件（file 模式）
└── .signer/                     # 签到引擎工作目录
    ├── .jev_config.json         # JEV 语义接口配置
    ├── signs/                   # 任务配置
    │   └── <account_name>/
    │       └── <task_name>/
    │           └── config.json
    ├── history/                 # 执行历史 JSON
    ├── avatars/                 # 头像缓存
    └── users/                   # 用户信息缓存
```

## 数据目录选择逻辑

系统按以下优先级决定数据目录：

1. `APP_DATA_DIR` 环境变量
2. 数据目录覆盖文件（`.tg_signpulse_data_dir`）
3. `/data`
4. 如果 `/data` 不可写 → 降级到 `/tmp/tg-signpulse`（⚠️ 非持久化）

## 会话模式说明

| 模式 | 存储方式 | 适用场景 |
|------|----------|----------|
| `file` | 本地 `.session` SQLite 文件 | 默认，稳定，适合 amd64 |
| `string` | 内存 + `accounts.json` | arm64 推荐，避免 SQLite 兼容问题 |

切换模式：设置 `TG_SESSION_MODE=string`。

## 离线密钥轮换

新写入的密文形如 `fernet:<id>:<token>`。ID 公开可见，可用 1–32 个英文字母、数字、下划线或短横线，区分大小写。带 ID 的密文只用对应密钥验证。没有 ID 的旧 `fernet:<token>` 和默认加密的 v1 归档依次尝试当前和历史数据密钥。历史密钥使用 JSON 对象配置，键为旧 ID，值为对应的原始密钥字符串。重复 ID、当前 ID、空密钥或超过 8 个历史密钥都会导致配置检查失败。

**升级前先做快照。** 首次写入新格式后，旧程序无法识别。停掉所有面板、调度器、CLI 和副本，备份整个数据目录、自定义目录、数据库、原有环境配置和密钥。外部 PostgreSQL 另做快照或 `pg_dump`。使用自动密钥时，先从原数据目录的 `.app_secret_key` 取得旧值，和快照分开保管。保留已有的历史密钥条目。

1. 在密钥管理系统中分别生成高强度数据密钥和 JWT 签名密钥，例如各执行一次 `openssl rand -hex 32`。新部署可以直接分离。已有部署首次换用独立 JWT 密钥时，原登录令牌立即失效，需要重新登录。如需延续会话，可先把 `APP_JWT_SECRET_KEY` 固定为此前签名密钥，待计划中的会话切换窗口再独立更换。未固定 JWT 密钥时，轮换数据密钥也会使旧令牌失效。历史数据密钥不会参与 JWT 验签。
2. 在服务和工具共用的环境中设置以下变量。将占位值替换为实际密钥。首次从默认 ID 轮换的配置示例如下，已有自定义 ID 时把 `default` 换为实际旧 ID。**每次更换数据密钥都要更换 ID**，保留期内不得复用。Compose 需在服务的 `environment` 中传入这些变量，独立命令行进程也需使用同一组环境变量。

   ```dotenv
   APP_SECRET_KEY=<新的数据密钥>
   APP_SECRET_KEY_ID=v2
   APP_SECRET_KEY_PREVIOUS='{"default":"<原数据密钥>"}'
   APP_JWT_SECRET_KEY=<稳定的签名密钥>
   ```

3. 在仓库根目录用服务账号执行以下命令。先核对 `APP_DATA_DIR`、`APP_SIGNER_WORKDIR`、`APP_SESSION_DIR`、`APP_DB_PATH` 和数据库 URL 与实际部署一致，完整 URL 优先。使用 SQLite 时先正常关闭连接，确认 WAL 已合并，保留所有待恢复的日志文件。PostgreSQL 需安装与服务相同的同步驱动。

   ```bash
   python tools/rotate_secret_keys.py --dry-run
   python tools/rotate_secret_keys.py --apply
   python tools/rotate_secret_keys.py --dry-run
   ```

   默认只读预检。`checked` 是成功解密验证的密文数，`pending` 是执行前需重加密的数量，`rotated` 是实际更新数，`invalid` 是无法解密且原样保留的密文数。工具检查工作目录和数据根目录中的全局设置、Telegram API、AI 主备节点和语义服务配置、会话目录的 `accounts.json`、会话及工作目录顶层的会话字符串文件、`session_backup` 下账号重置备份的 `*.session_string` 和 `*.store_session_string`，以及数据库 `users.totp_secret`。轮换会同步更新会话备份清单中的大小和哈希。明文保持原样。`invalid > 0` 时，工具继续处理其余值并以退出码 1 报告异常。先排查配置及原备份再执行写入。

   Docker 默认服务名为 `app`。停服后，使用包含工具的新镜像及原挂载卷，按实际 UID/GID 运行。将最后的 `--dry-run` 换为 `--apply` 执行写入。

   ```bash
   docker compose stop app
   docker compose run --rm --no-deps --user 10001:10001 --entrypoint python app /app/tools/rotate_secret_keys.py --dry-run
   ```

4. 再次预检，确认 `checked` 与部署相符且 `pending=0`、`invalid=0`。在隔离副本上移除历史密钥并验证读取、2FA、任务与新备份恢复。各实例使用相同配置重启。历史归档和其他 CLI 工作目录需单独管理。历史快照仍可能需要旧密钥，按保留期离线托管，恢复前临时配置匹配的历史 ID 和密钥。还原旧数据后重新预检并轮换。

**中断与回滚。** 工具在写入前验证全部目标，文件逐个原子替换，TOTP 批量使用数据库事务。中断时部分文件可能已写入新版本，保留同一套新旧密钥并停服重跑即可。若要退回旧程序，同时恢复写入前的文件、数据库和对应密钥配置，回滚会丢失快照后的变更。遇到密钥泄露时应同步更换受影响的实际凭据和签名密钥，旧归档中的数据仍可用旧密钥解开。

## 安全建议

| 建议 | 说明 |
|------|------|
| 固定 `APP_SECRET_KEY` | 持久保存数据密钥及 ID，独立管理 JWT 签名密钥 |
| 设置 `ADMIN_PASSWORD` | 避免使用随机密码后忘记 |
| 启用 HTTPS | 通过 Nginx/Caddy 反向代理 |
| 收紧 CORS | 只允许实际前端域名 |
| 启用 2FA | 面板支持 TOTP 两步验证 |
| 定期备份 | 备份整个 `data/` 目录 |
| 不暴露测试镜像 | `test-*` 镜像仅用于测试环境 |

## 重要默认行为

- `APP_TOTP_VALID_WINDOW` 未设置时，实际默认是 `1`（允许前后各 1 个 30s 窗口）
- `ADMIN_PASSWORD` 未设置时，随机生成密码写入 `.admin_bootstrap_password`
- `APP_SECRET_KEY` 未设置时，自动生成并持久化到 `.app_secret_key`
- `TG_SESSION_MODE=string` 时，session string 存入 `sessions/accounts.json`
- 任务日志默认保留 3 天，由每日凌晨 3 点的维护任务自动清理
- 本地直接运行默认记录 Uvicorn access log，并过滤健康检查端点；可设置 `DISABLE_ACCESS_LOG=1` 关闭。Docker 入口默认关闭，仅在 `LOG_LEVEL=DEBUG` 时启用
- TOTP 验证具有重放保护：同一验证码在 2 分钟窗口内不可重复使用
- `TG_GLOBAL_CONCURRENCY` 未设置时，自动根据 CPU 核心数计算（上限为 5）

## 配置缓存行为

`backend.core.config.get_settings()` 使用 `functools.lru_cache()` 缓存环境变量解析结果。

- 进程启动后修改 `.env` 或环境变量不会自动生效，需要重启后端进程。
- 测试中如果临时修改环境变量，需要调用 `get_settings.cache_clear()` 后再重新导入或读取配置。

## 面板高级设置字段（`.global_settings.json`）

以下字段可在系统设置中配置；`null`/空表示回退环境变量或内置默认。

| 字段 | 说明 |
|------|------|
| `sign_interval` | 多账号签到间隔秒数 |
| `sign_task_execution_timeout` | 单次执行超时（秒） |
| `sign_task_account_cooldown` | 账号冷却（秒） |
| `sign_task_flow_retry_attempts` | 流程重试次数 |
| `sign_task_history_max_age_days` | 历史保留天数 |
| `ai_vision_timeout` / `ai_vision_retry_attempts` / `ai_vision_reasoning_effort` | AI 视觉超时、重试次数与思考度（可选 `low` / `medium` / `high` / `none`） |
| `telegram_bot_task_success_enabled` | 任务成功通知 |
| `apprise_urls` | Apprise 聚合推送 URL 列表（多行字符串，每行一个 URL，最多 20 条，加密落盘；仅允许内置 HTTP 通知协议与公网地址）。任务可通过 `notify_channel_ids` 选择 `apprise` 渠道分发 |
| `telegram_bot_quiet_hours_*` | 静默时段 |
| `telegram_bot_chatops_enabled` / `telegram_bot_admin_user_ids` | Bot 远程指令（ChatOps）开关与管理员 user_id 白名单（逗号分隔）；白名单留空时不校验发送者身份 |
| `auto_backup_enabled` / `interval_hours` / `keep` | 自动备份（开启状态、执行间隔小时数与保留快照份数） |
| `backup_target` | 备份目标策略，可选 `auto`（智能选择：已配置 WebDAV 时上传远端，未配置时提供本地归档下载）、`webdav`（仅 WebDAV 备份）。默认 `auto` |
| `webdav_url` / `webdav_username` / `webdav_password` / `webdav_remote_dir` | 完整备份 WebDAV 目标（面板「数据管理」；用法见 [备份与恢复](/guide/backup-webdav)） |
| `require_proxy_for_telegram` | 强制 Telegram 连接使用代理；开启后无有效代理的连接一律阻断（`PROXY_REQUIRED_BLOCKED`），含登录、状态检测、设备/会话操作、签到执行与关键词监听 |
| `allow_community_plugins` | 允许运行已从市场安装的社区插件，默认关闭，可在「扩展插件」页面用「允许加载社区插件」开关修改；同步为环境变量 `PLUGINS_ALLOW_COMMUNITY=true`。仓库 `community_plugins/` 目录只作为市场内容来源，不会自动加载为已安装插件；只有市场安装并复制到本地插件目录的插件才会注册，列表中标注「社区目录」。取值优先级为「设置文件显式键 > 环境变量 > 默认关闭」：设置文件尚无该键时继承环境变量，面板保存后以设置文件为准，保存其他设置不会把环境变量推导值固化进设置文件；配置导出只携带面板显式保存过的开关值。`GET /api/config/settings` 同时返回只读字段 `allow_community_plugins_source`（`file` / `env` / `default`），面板据此显示当前取值来源。面板保存该开关时会立即重建插件注册表：关闭后市场安装/更新被拒绝，已安装的社区插件保留在列表中但默认停用，可在插件列表逐个手动启用（选择会持久化到 `community_plugins_gate_off_enabled`）；重新开启后已安装且未单独停用的社区插件自动恢复，无需手动重载或重启。重载会保留仍在使用插件的运行指标与调用历史。直接编辑设置文件时，重启或点「重新加载」后生效。社区插件属于管理员信任代码，不构成操作系统安全沙箱 |
