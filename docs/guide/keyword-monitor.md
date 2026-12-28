# 关键词监听

## 什么是关键词监听

关键词监听用于长期监听某个聊天、群组或频道中的新消息，一旦命中指定关键词，就立即执行通知、转发或后续动作。

这类任务通常使用执行模式 `listen`。

## 适用场景

- 监听机器人回执
- 监听抽奖口令
- 监听活动关键词
- 监听某条消息后再自动回复
- 监听到验证消息后继续 AI 识图或点按钮

## 匹配方式

当前支持四种匹配模式：

- `contains`：包含
- `exact`：完全匹配
- `regex`：正则表达式
- `all`：不筛选关键词，监听范围内任意新消息都会命中。适合需要全量转发或审计的场景

默认行为：

- 监听任务默认 `ignore_case = true`
- `contains` 和 `exact` 支持换行或逗号分隔多个关键词
- `regex` 模式按”每行一个正则”处理

## 推送通道

`push_channel` 支持以下值：

### 1. `continue`

命中后继续执行动作序列。

适合：

- 监听后立刻回复文本
- 监听后继续点按钮
- 监听后调用 AI 识图或计算

### 2. `telegram`

只发送 Telegram Bot 通知。

依赖全局设置里的：

- `telegram_bot_token`
- `telegram_bot_chat_id`
- `telegram_bot_message_thread_id`，可选

### 3. `forward`

把命中的消息整理后转发到指定聊天。

支持：

- `forward_chat_id`
- `forward_message_thread_id`

### 4. `bark`

把命中消息推送到 Bark。

支持：

- `bark_url`

### 5. `custom`

把命中消息推送到自定义 URL。

支持两种方式：

- `GET` 模板 URL：URL 中可使用 `{title}`、`{body}`、`{url}`
- `POST JSON`：如果 URL 中没有模板变量，则直接发 JSON

### 6. `server_chan`

把命中消息推送到 Server酱（ServerChan）。面板监听任务选择 `server_chan` 通道后需填写 sendkey；未配置 sendkey 时静默跳过。

面板监听任务的 `push_channel` 支持：`continue`、`telegram`、`forward`、`bark`、`custom`、`server_chan`。

> CLI / `tg_signer` 监控配置（`MatchConfig`）另支持 `push_via_server_chan` + `server_chan_send_key`，与面板 `push_channel` 是同一能力的两种表达。

## UDP/HTTP 外部转发

执行引擎支持在监听命中后把原始消息转发到外部系统：

- `udp`：适合发给本机或内网的轻量事件接收器，字段包括 `host`、`port`。
- `http`：适合调用 Webhook，字段包括 `url`，系统会发送 JSON 负载。

外部转发适合接入现有自动化平台、审计流水线或自建告警系统。生产环境建议只指向内网地址或可信 HTTPS 端点。

## 后续动作

当 `push_channel = continue` 时，可以继续执行动作序列。

支持的后续动作类型为：

- `1` 发送文本
- `2` 发送骰子
- `3` 点击文字按钮
- `4` 根据图片选择选项
- `5` 回复计算题
- `6` AI 识图后回复文本
- `7` AI 计算后点击按钮
- `99` 自定义插件（见 [自定义插件](plugins.md)）
- `9` 触发 Bot 命令：向指定 Bot 发送命令，参数从关键词捕获值或消息内 `t.me/bot?start=` 深链自动替换
  - `bot_username`：目标 Bot（可选；消息含深链时可自动解析）
  - `command_prefix`：命令前缀，默认 `/start`
  - `start_param`：参数模板，默认 `{keyword}`
  - `multi_match`：是否批量发送全部捕获值，默认 `true`
  - `parse_deep_links`：是否解析消息内深链，默认 `true`
  - `send_interval`：批量发送间隔秒数，默认 `2`（等待而非跳过）
  - `max_batch`：单次最多发送条数，默认 `5`

> ⚠️ **风险提示**：请勿轻易调高 `max_batch`。短时间内向同一 Bot 连发大量 `/start` 容易触发 Telegram 风控、限流，严重时可能导致账号受限或封禁。若消息中的注册码超过 5 条，默认只处理前 5 条。

后续动作同样支持 `ai_prompt`。加群动作（`JOIN_CHAT`，`action=10`）与 AI 群聊回复（`AI_GROUP_REPLY`，`action=12`）仅支持定时任务，不在此列表中；监听规则里配置的这些动作不会执行（编辑器的监听继续动作也已隐藏）。

## 文本模板变量

在后续文本动作里，可以使用这些变量：

| 变量 | 含义 |
| --- | --- |
| `{keyword}` | 命中的关键词或正则捕获值 |
| `{message}` | 原消息全文 |
| `{text}` | 原消息全文 |
| `{sender}` | 发送者 |
| `{chat_id}` | 来源聊天 ID |
| `{chat_title}` | 来源聊天标题 |
| `{message_id}` | 原消息 ID |
| `{url}` | 原消息链接 |
| `{task_name}` | 当前任务名 |
| `{account_name}` | 当前执行账号名 |

## 目标聊天与话题

监听规则支持：

- `chat_id`
- `message_thread_id`

如果你只想监听某个论坛话题，请填写 `message_thread_id`。否则留空即可。

## 发送者过滤（白名单）

监听规则支持按发送者用户名过滤，仅匹配指定账号发送的消息：

- `sender_filter`：填写用户名（不带 `@`），多个用逗号或换行分隔
- 留空表示不过滤，监听所有人的消息

示例：填写 `user1,user2` 则只监听这两个用户发送的消息，其他人发送的消息会被忽略。

## 自定义推送 URL 的 JSON 负载

当 `custom_url` 不包含模板变量时，系统会 `POST` 一个 JSON 负载，常见字段包括：

- `title`
- `body`
- `text`
- `keyword`
- `account_name`
- `task_name`
- `chat_id`
- `chat_title`
- `sender`
- `message_id`
- `url`

## 实战示例

### 示例 1：命中后只通知

- 模式：`contains`
- 关键词：`已开奖`
- 推送：`telegram`

### 示例 2：命中后继续回复

- 模式：`regex`
- 关键词：`验证码[:：]\s*(\w+)`
- 推送：`continue`
- 后续动作：发送文本 `{keyword}`

### 示例 3：命中后转发到指定话题

- 推送：`forward`
- `forward_chat_id`：`-1001234567890`
- `forward_message_thread_id`：目标话题 ID

### 示例 4：命中后自动触发 Bot 注册命令

- 模式：`regex`
- 关键词：`Register_(\w+)`
- 推送：`continue`
- 后续动作：触发 Bot 命令
  - Bot 用户名：`GYFMsky_bot`
  - 命令前缀：`/start`（默认）

当消息包含 `MSKY-30-Register_KsdaqumLAS` 时，正则捕获 `KsdaqumLAS`，
系统自动向 `@GYFMsky_bot` 发送 `/start KsdaqumLAS`。

一条消息出现多个 `Register_xxx` 时，默认会按间隔（默认 2 秒）依次发送，最多 **5** 条（`max_batch`）。

### 示例 5：消息内多条 `t.me/bot?start=` 深链抢注

消息示例：

```text
已为您生成了30天注册码3个
t.me/shrekpublicbot?start=SAKURA-30-Register_Ywyx26Doxi
t.me/shrekpublicbot?start=SAKURA-30-Register_QjElUtgTgs
t.me/shrekpublicbot?start=SAKURA-30-Register_Q2NK4Yw68E
```

推荐配置：

- 模式：`contains` 或 `regex`（任意能命中该消息的规则即可，例如关键词 `注册码`）
- 推送：`continue`
- 后续动作：触发 Bot 命令
  - Bot 用户名：可留空（自动从深链解析 `shrekpublicbot`），也可手动填写
  - 命令前缀：`/start`

系统会依次发送：

```text
/start SAKURA-30-Register_Ywyx26Doxi
/start SAKURA-30-Register_QjElUtgTgs
/start SAKURA-30-Register_Q2NK4Yw68E
```

> **优先级**：若消息中存在可解析的 `t.me/?start=` 深链，优先使用深链中的**完整** `start` 参数（而不是正则只捕获后缀）。

> ⚠️ **风险提示**：`max_batch` 默认 5。调高后短时间连发 `/start` 可能触发 Telegram 风控、限流甚至账号封禁，请勿为抢注盲目加大。

> **注意**：通过 API 发送给 Bot 的 `/start` 消息**不会显示在 Telegram 客户端的对话列表中**，这是 Telegram 的设计行为，不影响功能。Bot 端确实收到了消息并会正常响应。可通过任务日志中的「Bot 命令触发成功」确认发送状态。

## 忽略自身与时间窗（面板）

面板监听动作（`action=8`）额外支持：

| 字段 | 默认 | 说明 |
| --- | --- | --- |
| `ignore_self` | `true` | 忽略本账号发出的消息，避免自动回复死循环 |
| `active_time_start` / `active_time_end` | 空 | `HH:MM` 时间窗；均有效时才启用，支持跨午夜（如 `23:00`–`02:00`） |

时间窗按**系统设置中的任务时区**判断，与调度器时区一致。

## 命中记录

命中事件除任务流程日志外，会写入结构化命中库（`data` 工作目录下 `keyword_monitor/hits.jsonl`，约保留最近 5000 条）。

面板：打开**监听任务**的日志弹窗 →「命中记录」Tab，支持列表、按会话/账号/任务分组、导出 CSV、按任务清空。

API（需登录）：

| 端点 | 说明 |
| --- | --- |
| `GET /api/keyword-hits` | 列表（`account_name` / `task_name` / `limit` / `offset`） |
| `GET /api/keyword-hits/groups` | 分组（`group_by=task\|account\|chat`） |
| `GET /api/keyword-hits/export` | CSV 导出 |
| `DELETE /api/keyword-hits` | 清空（可按账号/任务过滤） |

## 规则运行状态与防抖保护

对于频繁推送或不稳定的消息源，监听规则（`action`）支持持久化运行状态控制：

| 配置字段 | 默认 | 说明 |
| --- | --- | --- |
| `state_cooldown_seconds` / `state_cooldown_minutes` | 0 | 冷却时间（秒/分钟）。触发后在窗口期内的命中直接跳过，防止高频刷屏 |
| `state_failure_threshold` | 0 | 连续失败阈值。后续动作处理连续失败达到此阈值时，自动转入静默状态 |
| `state_silence_seconds` / `state_silence_minutes` | 0 | 静默保护时长（秒/分钟）。静默到期后自动恢复正常监听 |
| `state_catch_up_on_start` | `false` | 重启补触发。服务重启后，若规则冷却时间已过，放行一次补触发机会 |

状态持久化保存在 `keyword_monitor/rule_state.json` 中，进程重启后状态不丢失。

## 设计建议

- 监听规则尽量按聊天拆分，避免一个任务承载太多不同语义
- 正则规则优先做小范围、强约束匹配
- 若命中后还要交互，直接使用 `continue`，不要再拆成第二个独立定时任务
- 如果命中消息来自机器人验证流程，下一步动作建议紧跟 AI 动作

