# 自定义 Action 插件扩展机制

插件 Worker 提供超时、资源和进程故障隔离，但不构成操作系统安全沙箱。可信插件代码仍使用应用用户的文件系统和网络权限；Context v2 capability grant 只约束经过宿主 RPC 的操作。

TG-SignPulse 提供了轻量、低侵入、零破坏兼容的自定义 Action 插件扩展机制（对应动作 ID `99`：`CUSTOM_PLUGIN`）。

## 背景与设计理念

在自动化签到与消息编排场景中，除官方内置的 1～9 号通用动作外，常会遇到特定且确定性的验证场景：
- **纯文本算式秒答**：某些签到 Bot 会发送形如“`请在 30 秒内输入 2*31 的答案`”的纯文本数学算式。此类问题通过本地正则与分支运算即可在数毫秒内解答，**无需调用大语言模型（LLM），从而节约 AI 成本、Token 消耗以及网络延迟**。
- **特定协议或签名验证**：某些私有 Bot 需要特定 Hash 响应或动态 Token 计算。
- **外部系统联动**：触发签到时调用自建 Webhook 或读取外部本地缓存。

通过自定义 Action 插件机制，可以编写纯 Python 函数扩展动作行为，既可在宿主机直接热挂载，也可在 Docker 容器环境下免重新构建镜像运行。

---

## 核心设计与保障

1. **动作编号规范**：自定义插件固定分配动作 ID `99`（`SupportAction.CUSTOM_PLUGIN`），预留 `10～98` 给未来官方内置通用动作。
2. **向后 100% 兼容**：现有 1～9 号动作逻辑、历史配置文件格式完全不受影响。
3. **主服务防雪崩与进程树隔离**：每个插件独立捕获加载异常，单个插件发生语法错误或缺少第三方包不会导致主服务或定时调度器崩溃。同步插件默认调度至独立 Worker 进程树执行，与主服务完全物理隔离。
4. **防死锁与进程组 SIGKILL 硬终止熔断**：插件执行具备默认与显式配置的超时熔断（`timeout`）。当插件执行超时（如进入同步死循环），宿主会立即向子进程所在进程组广播 `SIGKILL` 强杀整棵进程树，彻底回收孤儿进程并避免主事件循环与线程池卡死。
5. **容器热挂载（零构建）**：预设目录扫描映射至 `/data/plugins`，与官方 Docker Compose `./data:/data` 挂载点原生契合。
6. **元数据管理与智能回退**：原生支持插件版本（`version`）、更新日期（`updated_at`）与作者（`author`）信息展示，未显式声明时版本默认 `1.0.0`，更新日期自动回退为文件的最后物理修改时间（`mtime`）。

---

## 进程树级硬终止与 IPC 代理架构

为了处理自定义插件可能包含同步死循环（例如 `while True: pass`、C 扩展锁死）、恶意阻塞或资源泄露导致宿主服务卡死的问题，TG-SignPulse 采用**独立子进程 Worker + 双向 JSON-RPC 管道代理 + 跨平台进程树硬终止（Process Group SIGKILL）**。这提供崩溃和超时控制，但不构成操作系统安全沙箱。

重要边界：Context v2 grants 只约束经过宿主 RPC 的操作，不约束子进程自身的文件系统与网络能力。社区插件因此一律视为管理员信任代码；默认不加载，必须在「扩展插件」页面开启「允许加载社区插件」开关（对应全局设置 `allow_community_plugins`，或环境变量 `PLUGINS_ALLOW_COMMUNITY=true`）。取值优先级为「设置文件显式键 > 环境变量 > 默认关闭」，面板会显示当前来源；保存开关后插件立即重新加载：关闭后市场安装/更新被拒绝，已安装的社区插件会保留在列表中并标记为停用，仍可在插件列表逐个手动启用；重新开启后已安装且未单独停用的社区插件自动恢复，无需手动重载。仓库 `community_plugins/` 目录只作为市场来源，不会自动注册为已安装插件。

```text
┌─────────────────────────────────────────────────────────────┐
│                      宿主进程 (Host Process)                 │
│  - Pyrogram Telegram Client / 会话网络连接                  │
│  - 定时调度器 (Signer Loop) / Web API 服务                  │
│                                                             │
│         │  stdin (JSON-RPC)          ▲ stdout (JSON-RPC)     │
│         │  (初始化上下文 / RPC 响应)  │ (RPC 调用 / 日志回传) │
│         ▼                            │                      │
│  ┌───────────────────────────────────────────────────────┐  │
│  │     子进程组 (New Session / PGID / Process Group)     │  │
│  │                                                       │  │
│  │   Worker 子进程 (python -m tg_signer.core.plugin_worker) │  │
│  │   - 独立 Python Worker 与 RPC 上下文                    │  │
│  │   - 动态加载并执行插件代码 (ctx.reply / click / log)   │  │
│  │   - 派生的孙子进程 (如有)                             │  │
│  └───────────────────────────────────────────────────────┘  │
│         │                                                   │
│         └────── [超时触发] ───► os.killpg(SIGKILL) ─────────┘
│                                 (毫秒级彻底销毁整个进程树)
└─────────────────────────────────────────────────────────────┘
```

### 1. 架构工作机制

1. **子进程组隔离创建**：
   - 宿主进程通过 `asyncio.create_subprocess_exec` 启动轻量级 Worker 进程（`python -m tg_signer.core.plugin_worker`）；
   - 在类 Unix（Linux / macOS）系统下，使用 `start_new_session=True` 为 Worker 创建全新的独立会话与独立进程组（Process Group ID）；在 Windows 环境下同样记录 PID 并由进程树杀手进行递归管理。
2. **轻量双向 JSON-RPC 管道通信**：
   - **上下文初始化**：宿主将插件名称、源码路径、当前 Telegram 消息摘要（`message`）、会话 ID（`chat_id`）及自定义参数（`params`）通过子进程 `stdin` 发送；
   - **双向透明代理**：
     - **日志实时透传 (`type: "log"`)**：Worker 内通过 `ctx.log()` 输出的各级别日志实时回传至宿主，并无缝归档到账号运行日志与前端 SSE 流；子进程内代码的普通 `print` 输出会被捕获为调试日志，不会破坏 IPC 管道数据；
     - **RPC 逆向调用 (`type: "call"`)**：当插件调用 `await ctx.reply()`、`await ctx.send_message()`、`await ctx.click()`、`await ctx.react()`、`await ctx.send_chat_action()`、`await ctx.read_chat_history()` 等方法时，Worker 发送 RPC 请求至宿主，宿主在真实的 Pyrogram 客户端会话上下文中执行真正的 Telegram 网络请求，并将消息模型序列化后响应给 Worker；
     - **执行结果交付 (`type: "return"`)**：插件函数执行完成并返回布尔值结果，宿主接收后完成本次动作调度。
3. **超时硬终止（Hard Kill）与彻底回收**：
   - 传统方案痛点：在单一进程线程池模型下，`asyncio.wait_for` 超时只能放弃等待协程，底层运行在线程中的同步死循环（如 `while True: pass`）依然占用 CPU 与 Python GIL，无法强制中断，最终拖垮整个主服务。
   - 硬终止保障：当 Worker 执行超过任务设置的超时时间（任务配置的 `timeout` 或测试接口默认 `5.0s`）时，宿主端 `PluginProcessHost` 会立即向 Worker 所在进程组发送 `SIGKILL` 信号（类 Unix 环境通过 `os.killpg(pgid, signal.SIGKILL)`，Windows 环境通过 `taskkill /F /T` 强杀整棵进程树）。无论插件内部是否包含死循环或派生了子进程，操作系统内核都会在毫秒级强制释放所有内存、文件句柄和进程资源，彻底杜绝孤儿进程与主进程阻塞。

### 2. 插件执行控制

任务动作、关键词监听后续动作与 Web 调试统一通过独立子进程执行同步和异步插件。`PLUGIN_ISOLATION_ENGINE` 不再用于切换生产执行策略，不支持通过 `in_process` 绕过进程隔离。

#### 调试台超时配置 (`PLUGIN_TEST_TIMEOUT`)

在 Web 管理面板侧边栏「扩展插件」菜单中进行在线单次「调试」时：
- 默认插件测试超时时间为 **`5.0`** 秒；
- 可通过设置环境变量 `PLUGIN_TEST_TIMEOUT`（如 `PLUGIN_TEST_TIMEOUT=10.0`）自定义测试超时阈值；
- 也可在调试台单次请求中通过 `timeout` 参数指定超时（契约范围 `(0, 300]` 秒，超出将被拒绝）；
- 若测试超时，系统将触发硬终止，并在测试结果弹窗中展示 `killed: true` 标识与 `[error] 插件执行超时（时间限制 X 秒）` 警告；执行引擎类型为 `subprocess`。

---

## 插件加载与目录规范

系统启动时会扫描并加载以下目录下的插件（按优先级生效）：

1. **环境变量指定目录**：`PLUGINS_DIR` 或 `TG_SIGNER_PLUGINS_DIR`
2. **数据持久化目录**：`APP_DATA_DIR/plugins`（Docker 容器内默认为 `/data/plugins`，对应宿主机 `./data/plugins`）
3. **本地工作目录**：`./plugins`

### 目录结构

系统同时支持**单文件插件**与**多文件目录型插件**：

```text
plugins/
├── math_solver/              # 目录型插件（推荐）
│   ├── main.py               # 插件入口文件（或 __init__.py）
│   └── helper.py             # 内部辅助模块（支持相对导入）
└── my_single_plugin.py       # 单文件插件
```

> **Docker 挂载说明**：
> 在 `docker-compose.yml` 默认挂载 `./data:/data` 的情况下，在宿主机项目根目录创建 `./data/plugins/你的插件/main.py`，重启容器即可自动识别，**无需构建新镜像**。也可以在 Web 界面直接点击 **新建插件** 自动生成模板代码。

---

## 插件开发指南

### 1. 注册装饰器与元数据声明

除 6 款官方历史内置白名单插件外，所有第三方及自定义扩展插件均受安全门禁约束，必须显式声明 **Context v2** 规范（`context_version=2`、`plugin_api="2.0"` 与 `permissions` 权限数组）：

```python
from tg_signer.core.plugins import PluginContext, PluginRegistry

VERSION = "1.0.0"
UPDATED_AT = "2026-11-06"
AUTHOR = "Developer"
PERMISSIONS = ["storage", "message_write"]

@PluginRegistry.register(
    name="my_plugin",         # 插件唯一标识名（与任务配置中的 plugin_name 一致）
    mode="reactive",          # 执行模式："reactive"（监听响应）或 "active"（主动执行）
    description="我的自定义插件说明",
    version=VERSION,          # 版本号（默认 1.0.0）
    updated_at=UPDATED_AT,    # 更新日期（未填自动读取文件修改日期 mtime）
    author=AUTHOR,            # 开发者署名
    context_version=2,        # 必须显式声明为 2，启用严格宿主 RPC 能力控制
    plugin_api="2.0",         # 插件运行时契约版本（当前标准为 2.0）
    min_app_version="2.8.0",  # 最低支持的 TG-SignPulse 版本（Context v2 自 2.8.0 起强制）
    permissions=PERMISSIONS,  # 声明所需能力清单（使用规范权限名）
    params_schema=[...],      # 可选：前端动态参数表单 Schema
)
async def my_handler(ctx: PluginContext) -> bool:
    # reactive 模式返回 True 表示处理成功并结束当前动作；返回 False 表示未命中，继续监听
    ...
```

### 2. 执行模式详解

| 模式 | 适用场景 | 触发时机 | 返回值约定 |
| :--- | :--- | :--- | :--- |
| **`reactive`（监听响应）** | 验证码秒答、Bot 挑战问题应答、表情表态 | 收到目标会话推送的新消息时触发；若未及时收到，超时前会自动从最近历史消息中回退重试 | 返回 `True` 表示命中并应答完毕，流程推进到下一步；返回 `False` 表示非目标消息，继续等待下条消息 |
| **`active`（主动执行）** | 主动发起请求、调用外部 API / Webhook、本地状态统计、前置模拟 | 任务流水线调度到该动作时立即调用一次 | 返回 `True` / 非 False 表示执行成功；返回 `False` 表示执行失败 |

无权限的 Context v2 `reactive` 插件可在注册时声明 `output_contract="reply_classification"`，按 `{"handled": true, "outputs": {"reply_classification": "success"}}` 返回分类（可选值 `success` / `already_handled` / `retry` / `unknown`）。宿主会校验结果并禁止该插件调用宿主 RPC；工作流可用 `vars.reply_classification` 或 `steps.<节点 ID>.reply_classification` 读取分类。

### 3. `PluginContext` 运行时 API

插件函数的唯一入参为 `ctx: PluginContext`，提供以下完整上下文能力：

| 属性 / 方法 | 说明 | 所需权限 |
| :--- | :--- | :--- |
| `ctx.message` | 当前收到的 Telegram 消息对象（`pyrogram.types.Message`）。包含 `text`、`photo`、`id` 等。 | `message_read` |
| `ctx.chat_id` | 当前会话 ID（`int`）。 | 无 |
| `ctx.params` | 任务配置中透传的自定义参数字典（`dict`）。 | 无 |
| `await ctx.reply(text: str, **kwargs)` | 快捷引用当前消息进行回复，自动继承会话重试与 FloodWait 退避。 | `message_write` |
| `await ctx.send_message(text: str, **kwargs)` | 向当前会话主动发送新文本消息。 | `message_write` |
| `await ctx.click(text_or_index: str \| int, **kwargs)` | 点击当前消息上的内联键盘按钮。 | `buttons` |
| `await ctx.react(emoji: str, message_id=None)` | 为指定消息打上 Telegram Emoji 表态（如 👍/🎉）。 | `reactions` |
| `await ctx.edit_message(text: str, message_id=None)` | 编辑指定消息内容（默认编辑当前上下文触发的消息）。 | `message_write` |
| `await ctx.delete_message(message_id=None)` | 删除指定消息（默认删除当前上下文触发的消息）。 | `message_write` |
| `await ctx.send_chat_action(action="typing")` | 广播 Telegram 交互状态（如 `typing` 正在输入）。 | `message_write` |
| `await ctx.read_chat_history(max_id=0)` | 标记会话已读，主动消除客户端未读红点。 | `message_read` |
| `await ctx.request_web_view(bot_peer, from_bot_menu=True, platform="android")` | 获取 Telegram 小程序 WebView 凭据（`initData`）。 | `web_app` |
| `await ctx.send_photo(photo, caption=None)` | 发送图片文件或 bytes 数据至当前会话。 | `message_write` |
| `await ctx.send_document(document, caption=None)` | 发送文档文件或二进制数据。 | `message_write` |
| `await ctx.pin_message(message_id=None)` | 置顶当前或指定消息。 | `message_write` |
| `await ctx.unpin_message(message_id=None)` | 取消置顶当前或指定消息。 | `message_write` |
| `await ctx.get_messages(message_ids)` | 获取单条或批量历史消息对象。 | `message_read` |
| `await ctx.forward_messages(chat_id, from_chat_id, message_ids)` | 跨会话转发消息。 | `message_write` |
| `ctx.storage` | 针对当前插件与会话隔离的持久化键值存储（`get` / `set` / `increment`）。 | `storage` |
| `ctx.global_storage` | 全局跨账号与跨任务共享的插件持久化存储。 | `global_storage` |
| `ctx.storage_for(scope)` | 按作用域获取存储客户端（支持 `"chat"`、`"account"`、`"task"`、`"global"`）。 | `storage` |
| `ctx.log(msg: str, level="INFO")` | 记录日志，自动打通至账户运行日志、Web 调试窗口及前端 SSE 实时流。 | 无 |

> 历史别名 `telegram_read`、`telegram_send`、`chat_action` 仍会被接受并归一化为 `message_read`、`message_write`、`message_write`；新插件请直接声明规范权限名。

### 4. 插件命名与文案守则（坚持通俗易懂的人类语言）

在开发官方精选插件或社区扩展插件时，**所有命名、文案与说明文档必须严格遵循“通俗易懂的人类语言”原则**，避免术语混乱与理解成本：

- **名称直观**：直奔主题，说明它“做什么”（如：`自动标记会话已读`、`随机等待延迟`、`会话消息自动清理`），严禁使用“全景观察与清理卫士”、“智能矩阵中枢”等夸大、堆砌概念的 AI 生成式词汇。
- **描述清晰**：用 1~2 句话写明触发时机与实际效果，杜绝使用“原子聚合”、“多维赋能”、“生态闭环”等空泛词藻。
- **参数说明接地气**：表单配置项的 `label` 和 `description` 必须具有明确的实际操作指引，清晰标明单位（如秒、次）和默认值含义，避免过度技术化包装。

---

## 官方开箱预置插件库

TG-SignPulse 官方预置了 7 个经过严格单测与实战验证的生产级标准插件（位于 `plugins/` 目录）：

1. **`math_solver`**（纯文本计算题秒答插件）：
   - **运行模式**：`reactive`
   - **适用场景**：识别消息中的四则运算算式（加减乘除，如 `2*31`、`15+27` 等），自动计算并回复答案。
   - **参数配置**：`reply_prefix`（可选，回复前缀如“答案是：”）。

2. **`regex_reply`**（通用正则匹配提取与回复插件）：
   - **运行模式**：`reactive`
   - **适用场景**：从 Bot 消息中提取纯文本验证码、动态 Token、口令等内容并自动回复。
   - **参数配置**：
     - `pattern`：正则表达式（如 `验证码[：:\s]+([a-zA-Z0-9]+)` 或 `\b\d{4,6}\b`）；
     - `template`：回复模板（默认为 `{1}` 对应第 1 捕获组，无捕获组时为全文）；
     - `reply_to`：是否引用原消息回复（布尔值，默认 `true`）。

3. **`keyword_reactor`**（关键词表情表态与快捷回复插件）：
   - **运行模式**：`reactive`
   - **适用场景**：监听新接收到的消息，满足关键词匹配时自动为消息添加表情表态（Reaction 如 👍/🎉）并可同时发送附加回复。
   - **参数配置**：
     - `keyword`：匹配关键词或正则；
     - `emoji`：表情符号（默认 `👍`）；
     - `match_mode`：匹配模式（`contains` / `exact` / `regex`）；
     - `reply_text`：可选附加回复文本。

4. **`daily_checkin_helper`**（日常签到辅助与打卡统计插件）：
   - **运行模式**：`reactive`
   - **适用场景**：配合前置发送签到指令的动作，匹配签到回复中的内联签到/领取按钮，成功点击后通过持久化存储累计签到次数与最后签到时间。
   - **参数配置**：
     - `button_keywords`：内联按钮模糊匹配词（逗号分隔）；
     - `track_stats`：是否记录签到统计（默认 `true`，仅在成功点击按钮时累计）。

5. **`reply_classifier`**（回复状态分类插件）：
   - **运行模式**：`reactive`
   - **适用场景**：读取触发回复的文本或描述，在本地输出 `success`、`already_handled`、`retry` 或 `unknown`，供 PulseFlow 条件节点分流。
   - **输出契约**：返回 `{"handled": true, "outputs": {"reply_classification": "success"}}`。在 PulseFlow 中可用 `vars.reply_classification` 或 `steps.<节点 ID>.reply_classification` 读取，请为 `unknown` 配置默认分支。

6. **`webhook_pusher`**（主动型 HTTP Webhook 通知推送插件）：
   - **运行模式**：`active`
   - **适用场景**：任务调度执行时，主动将打卡事件、会话信息与时间戳通过 JSON 格式 POST 到外部 Webhook（支持自建 API、Discord、企业微信、飞书等）。
   - **参数配置**：
     - `webhook_url`：目标 Webhook 地址（必填，HTTP/HTTPS）；
     - `auth_token`：可选，HTTP Bearer 鉴权 Token；
     - `custom_message`：可选，附加自定义推送说明文本。

7. **`stock_sniper`**（商店 Bot 补货监控与自动抢购助手）：
   - **运行模式**：`reactive`
   - **适用场景**：配合定时巡检（如 Cron 每 1~2 分钟），智能解析商店机器人内联键盘商品菜单，监控售罄标识（如 `Sold out`）。仅在缺货变为有货时触发报警，支持 Webhook / Bark 外部推送，并可选支持自动模拟点击抢购。
   - **参数配置**：
     - `target_keyword`：目标商品关键词（如 `31B Token`）；
     - `sold_out_tag`：缺货标识文本（默认 `Sold out`）；
     - `notify_webhook`：可选，报警推送 Webhook 或 Bark URL；
     - `auto_checkout`：可选，发现补货时是否自动点击商品按钮。

---

## 社区插件市场精选库 (Marketplace)

除内置插件外，官方维护了社区插件市场（位于 `community_plugins/` 目录），提供经过静态安全审计的即插即用扩展。可在 Web 界面 **扩展插件** → **插件市场** 标签页一键安装。安装与更新受「允许加载社区插件」开关约束：开关关闭时市场安装/更新按钮不可点击、接口返回 409；已安装的社区插件仍保留在插件列表中，但默认停用，可逐个手动启用。安装后会复制到本地插件目录并写入市场标记，插件配置与本地文件在开关切换时均会保留。

仓库 `community_plugins/` 目录只作为插件市场的内容来源，开关开启时也不会自动出现在「已安装插件」列表；只有点击市场卡片的「安装」把插件复制到本地插件目录后，才会注册并显示为已安装。本地安装的社区插件在列表中标注「社区目录」，可卸载并跟踪市场更新。

| 插件标识 | 名称 | 模式 | 分类 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| **`auto_read_marker`** | 自动标记会话已读 | `active` | 消息编排 | 在执行签到前自动将目标会话标记为已读，模拟真人点开会话阅读消息的习惯 |
| **`bing_daily_quote`** | 必应每日一图与早安语 | `active` | 实用工具 | 获取必应每日一图与每日名言，向指定群组或会话发送图文消息 |
| **`chat_cleaner`** | 会话消息自动清理 | `reactive` | 消息编排 | 签到完成后按配置延迟自动删除触发指令与 Bot 回复消息，保持会话整洁 |
| **`checkin_observer`** | 签到积分记录与消息清理 | `reactive` | 签到辅助 | 自动解析签到回复中的积分余额与连签天数，并支持延迟清理消息 |
| **`crypto_price_tracker`** | 加密货币行情监控 | `reactive` | 通知推送 | 监听并解析会话中的代币行情消息，自动提取 BTC、ETH 等价格并记录 |
| **`dice_roller`** | 自动掷骰子与抽签 | `reactive` | 互动娱乐 | 响应群聊或机器人中的掷骰子/抽签口令（如 /roll、/dice），自动计算点数并回复 |
| **`group_keepalive`** | 群保号定时冒泡 | `active` | 消息编排 | 从多行文案随机抽取一条发到群组（支持素材宏），内置冷却防刷屏与 0–20 秒可选自动撤回 |
| **`jitter_delay`** | 随机等待延迟 | `active` | 实用工具 | 在执行签到前增加随机等待时间，打乱固定执行周期，避免并发请求 |
| **`typing_simulator`** | 模拟打字输入状态 | `active` | 实用工具 | 在发送消息前向会话发送“正在输入”等状态，贴近真人行为习惯 |
| **`mini_app_claim`** | 小程序自动签到 | `active` | 签到辅助 | 自动获取 Telegram 小程序签到凭证并完成每日打卡领奖，无需打开页面 |

开发者欢迎向官方仓库的 `dev` 分支提交 PR 贡献插件，详细指引参见：[TG-SignPulse 社区插件贡献指南](https://github.com/Silentely/TG-SignPulse/blob/dev/community_plugins/README.md)。

---

## Web 界面全生命周期管理

进入 Web 管理面板侧边栏 **扩展插件**，即可体验完整的插件开发与维护中心：

1. **已安装插件与市场双标签**：
   - 顶部提供「已安装插件」与「插件市场」标签切换。在插件市场中可按分类检索、查看详情，一键拉取安装与热更新。
2. **元数据与状态可视化**：
   - 直观展示每个插件的运行模式（`reactive` / `active`）、版本徽章（`v1.0.0`）、更新日期、开发者署名及启停状态。
3. **在线「新建插件」**：
   - 点击右上角 **新建插件**，选择基础模板（响应式监听、主动执行型、状态计数型），一键在 `/data/plugins` 生成插件脚手架代码。
4. **安全「查看源码」与代码编辑**：
   - 点击任意插件卡片上的 **查看源码**，即可在只读高亮模式下查看当前代码，并支持一键复制；对于自定义插件还支持代码编辑与语法校验。
5. **安全「删除」**：
   - 自定义插件卡片提供 **删除** 按钮，二次确认后安全物理删除对应目录或文件；官方内置插件受内核保护，禁止删除。
6. **免打卡「调试」**：
   - 点击插件右侧的 **调试** 按钮，输入模拟文本即可实时观察匹配结果、回复内容、Reaction 表态以及运行日志，秒级验证业务逻辑。
   - 调试执行的持久化存储与重置均作用于独立的测试命名空间（`__test__:{chat_id}:{插件名}`），与生产持久化数据完全隔离，调试不会污染线上状态。
   - 单次调试超时可通过 `timeout` 参数自定义，契约上限为 300 秒。
7. **运行指标与执行历史**：
   - 面板展示每个插件的调用次数、成功率、平均耗时与最近执行结果脉冲；执行历史保留最近 30 条。
   - 指标按触发来源区分：`manual_test`（调试台模拟）、`reactive`（消息监听任务）、`active`（主动定时任务）。

---

## 插件管理 API

| 接口 | 方法 | 说明 |
| :--- | :--- | :--- |
| `/api/plugins` | `GET` | 获取当前所有已加载插件的元数据列表（含名称、模式、描述、版本、更新时间、作者、源码路径、参数 Schema）。 |
| `/api/plugins/reload` | `POST` | 清空当前加载缓存并重新全量扫描加载所有配置目录下的插件，返回最新状态。 |
| `/api/plugins/market` | `GET` | 获取插件市场中的社区插件目录清单。 |
| `/api/plugins/market/{id}/install` | `POST` | 一键安装并热加载指定的社区市场插件。 |
| `/api/plugins/market/{id}/update` | `POST` | 检查并热更新指定的社区市场插件至最新版本。 |
| `/api/plugins/{name}/source` | `GET` | 安全只读获取指定插件的 Python 源代码（含路径遍历防范与 2MB 限制）。 |
| `/api/plugins/{name}/source` | `PUT` | 安全保存修改后的插件源代码（触发安全门禁与语法校验）。 |
| `/api/plugins/create` | `POST` | 根据选定脚手架模板（reactive / active / storage）在线创建新插件并自动热加载。 |
| `/api/plugins/{name}` | `DELETE` | 安全删除指定自定义插件文件/目录并热重载（官方内置插件禁止删除，返回 403）。 |
| `/api/plugins/{name}/test` | `POST` | Web 调试接口：模拟传入消息文本和参数，在独立 Worker 中执行测试，返回匹配结果、回复内容、日志、耗时以及子进程硬终止状态（killed）。 |
| `/api/plugins/{name}/storage` | `GET` | 查看指定插件在各命名空间下的持久化键值存储记录。 |
| `/api/plugins/{name}/storage` | `DELETE` | 清空指定插件在各命名空间下的持久化存储数据。 |
