<span id="chinese"></span>

# 群保号定时冒泡 (group_keepalive)

[English](#english) | [简体中文](#chinese)

面向 Telegram 群组保号与活跃度维持场景的 Context v2 社区主动执行插件。

## 功能特性

- **多行随机发言**：配置多行候选文案，每次触发随机抽取其中非空的一行发送，支持 `{dict:名称}` 素材字典宏与模板变量。
- **冷却期防刷屏**：使用插件作用域持久化存储（`storage`）记录上次发言时间；在 `min_interval_minutes` 内重复触发将直接跳过，避免高频刷屏。
- **可选自动撤回**：支持在发送后 `1–20` 秒内自动撤回刚发出的消息（`0` 表示不撤回）；上限严格限制在 `20` 秒，避免触碰 30 秒插件执行超时。
- **无权限安全降级**：若群组禁止撤回消息或缺少权限，仅记录警告日志并返回成功，不导致任务失败重试或重复刷屏。

## 权限声明

- `message_write`：向目标会话发送与撤回消息。
- `storage`：持久化记录上次发言时间以执行冷却间隔控制。

## 配置参数

| 参数名 | 类型 | 默认值 | 必填 | 说明 |
| :--- | :--- | :--- | :--- | :--- |
| `messages_text` | string | `冒泡打卡\n日常活跃一下\n路过看看` | 是 | 多行候选文案，每行一条，支持 `{dict:...}` 素材字典宏 |
| `delete_after_seconds` | int | `0` | 否 | 发送后自动撤回延迟秒数（`0–20`，`0` 表示不撤回） |
| `min_interval_minutes` | int | `60` | 否 | 最小发言冷却间隔（分钟），冷却期内触发直接跳过 |

---

<span id="english"></span>

# Group Keep-Alive (group_keepalive)

English | [简体中文](#chinese)

Active Context v2 community plugin designed for Telegram group keep-alive and periodic activity maintenance.

## Features

- **Random Multiline Messages**: Picks a random non-empty line from multiline message text on each run, with `{dict:...}` material dictionary macro support.
- **Storage-Backed Cooldown**: Persists the last sent timestamp in scoped `storage` and skips runs within `min_interval_minutes` to prevent spamming.
- **Optional Auto-Delete**: Optionally deletes the sent message after `1–20` seconds (`0` disables deletion), capped at `20` seconds to stay within the 30-second plugin timeout budget.
- **Graceful Permission Fallback**: Logs a warning and returns success if message deletion is forbidden, preventing task retries and duplicate spam.

## Permissions

- `message_write`: Send and optionally delete keep-alive messages in the target chat.
- `storage`: Persist the last sent timestamp for cooldown enforcement.

## Configuration Parameters

| Parameter | Type | Default | Required | Description |
| :--- | :--- | :--- | :--- | :--- |
| `messages_text` | string | `冒泡打卡\n日常活跃一下\n路过看看` | Yes | Multiline candidate messages (one per line; supports `{dict:...}` macros) |
| `delete_after_seconds` | int | `0` | No | Auto-delete delay in seconds (`0–20`; `0` disables auto-delete) |
| `min_interval_minutes` | int | `60` | No | Minimum cooldown interval in minutes between messages |
