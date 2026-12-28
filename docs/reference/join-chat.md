# 加入群组 / 频道（JOIN_CHAT）动作规范与风险声明

> **状态**：已实现。内置 `JOIN_CHAT` 动作节点（`ActionNode`，`action=10`），仅支持在定时任务的 PulseFlow 流程中使用；关键词监听的继续动作（`continue_actions`）不支持加群。
>
> **升级/回退提示**：旧版本不认识 `action=10`。创建过加群任务后，如需回退到不支持 `JOIN_CHAT` 的版本，请先在任务中移除加群动作，避免旧版本加载配置失败。
>
> ⚠️ **高滥用风险操作，请先读完全文再决定是否使用。**

## 1. 定位与形态

- **内置 `JOIN_CHAT` 动作节点**：`action_type: "JOIN_CHAT"`，注册进 `ACTION_MODEL_MAP`，复用现有动作管线的模板渲染 / 延迟 / 重试。
- 作为 PulseFlow 的**前置节点**使用，可串后续签到 / 点击 / 监听 / AI 动作节点。
- 接入**外部副作用安全**：操作走持久化的 `Operation Intent → Receipt → Committed`，崩溃不盲目重发；无法自动完成的场景如实返回等待态或不确定态，不谎称成功。
- 经**统一 Gateway 写锁 + RateLimitManager 冷却**执行（账号级写串行、FloodWait 统一退避）。
- 加群动作**不走经典引擎回退**。设置 `PULSEFLOW_ENGINE_OVERRIDE=classic` 时会直接报错，需移除该环境变量后重试。

## 2. 支持的入参

| 入参形态 | 说明 |
|---|---|
| `@username` / `群组id`（含 `-100` 前缀） | 直接 join 指定 chat |
| 公开链接 `t.me/xxx` | 解析并 join |
| 私有邀请链接 `t.me/+xxxx` | 需有效邀请码；失效即报错 |
| 开启了入群密码 / 请求访问的群 | 归入 `PENDING_APPROVAL`（见第 3 节），不直接声称成功 |

动作字段：

| 字段 | 说明 |
|---|---|
| `chat` | 加群目标，支持 `@username`、`-100` 开头的群组 ID、公开链接、私有邀请链接，以及运行时模板变量 |
| `daily_limit` | 可选的账号每日加群请求上限，整数 `1–5`；留空使用服务端默认值 `5` |
| `min_interval_seconds` | 可选的最短加群间隔，整数 `1–60` 秒；留空使用服务端默认值 `1` |

护栏只会被收紧，不会被动作配置放宽：最终每日上限取 `min(daily_limit, 5)`，最终间隔取 `max(min_interval_seconds, 1)`。

### 从机器人的回复读取加群目标

在定时任务的 `flow_graph` 中配置「发送文本 → 等待事件 → 提取链接 → 加入群组 / 频道」。以下 YAML 示例在同一个流程里支持正文中的链接、带文字的超链接和内联 URL 按钮。将 `456` 换成回复机器人的 Telegram 用户 ID，`/join` 换成发给该机器人的命令。

```yaml
flow_graph:
  entry_node_id: send
  nodes:
    send:
      action_type: SEND_TEXT
      params:
        text: /join
      next_node_id: reply
    reply:
      node_type: wait_event
      event_type: ANY
      metadata:
        sender_id: 456
      next_node_id: extract
    extract:
      node_type: extractor
      source_field: prev.links
      regex: '(?i)^((?:https?://)?t\.me/(?:\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|[A-Za-z][A-Za-z0-9_]{0,31})/?)$'
      export_vars:
        "1": join_target
      metadata:
        required: true
      next_node_id: join
    join:
      action_type: JOIN_CHAT
      params:
        chat: '{{ vars.join_target }}'
```

- `prev.links` 读取紧邻的等待节点捕获到的链接。提取器按 URL 按钮、文字超链接、正文可见链接的顺序逐条匹配，使用首条完整匹配的链接。没有匹配时，`required: true` 让提取步骤明确失败。隔了其他步骤时可用 `steps.reply.links`，其中 `reply` 是等待节点 ID。
- 已知按钮位置时，可以用 `source_field: prev.buttons.0.url` 提取，或直接把 JOIN_CHAT 的 `chat` 设为 <span v-pre>`{{ steps.reply.buttons[0].url }}`</span>。按钮按从上到下、从左到右排序，从 0 开始，普通回调按钮也占位。按钮字段为 `text` 和 `url`，回调数据和小程序地址不进入流程作用域。
- JOIN_CHAT 在运行时校验解析后的目标，非法地址会失败。URL 按钮只提供链接，真正的加群请求由 JOIN_CHAT 发出。私有邀请链接在执行日志和步骤追踪中脱敏，运行时值会保存在检查点中供中断后续跑。

### 完整示例：自动加群 → 签到

**典型场景**：机器人要求先加入指定群组 / 频道才允许签到——例如向机器人发送 `/start` 后，机器人回复群/频道链接或「加入频道」按钮，加入后再发送签到命令。

在**任务编辑器**里配置只需两块动作，无需手写 JSON：

1. **动作一：加入群组 / 频道（JOIN_CHAT）**，把加群目标切到「**从机器人回复识别链接或按钮**」，填写：
   - **发给机器人的命令**：机器人用来下发加群链接的命令（如 `/start`、`/join`），默认 `/join`；
   - **机器人用户 ID**（可选）：限定只等这个机器人回复，避免把别的消息误判成链接来源；私聊可留空，群聊建议填写；
   - **识别范围**：默认「消息链接和按钮」，会依次找 URL 按钮 → 文字超链接 → 正文里直接写的 `t.me` 链接，找到首个受支持的加群链接即加入；找不到时该步骤明确失败、不会错加。
2. **动作二：发送文本**：填加群成功后的签到命令（如 `/checkin`、`签到`）。

> 注意：
> - **不要**在动作一前面再单独加一个「发送文本 /start」：自动模式内部会先发送上面的命令并等待下一条回复，重复发送会打乱流程。
> - 「触发 Bot 命令」动作用于 `t.me/<Bot>?start=...` 深链场景，这里不需要。
> - 如果机器人要先点击一个回调按钮（不是 URL 链接）才回复群链接，单次等待无法覆盖，需要按上面的 `flow_graph` 编排「发送文本 → 等待 → 点击按钮 → 等待 → 提取 → 加群 → 签到」，或在 Telegram 里确认该机器人的实际交互方式。

编辑器的「配置方法」入口会展开这四步说明并支持一键复制示例，同时醒目提示加群的高滥用风险。前端生成的流程等价于如下 `flow_graph`（含一步后续签到）：

```yaml
flow_graph:
  entry_node_id: send
  nodes:
    send:
      action_type: SEND_TEXT
      params:
        text: /join                 # 发给机器人要加群链接的命令
      on_skip_node_id: sign         # 机器人可能已对 /join 跳过，直接进签到
      next_node_id: reply
    reply:
      node_type: wait_event
      event_type: ANY
      metadata:
        sender_id: 456              # 可选：限定机器人
      next_node_id: extract
    extract:
      node_type: extractor
      source_field: prev.links      # URL 按钮/文字超链接/正文链接
      regex: '(?i)^((?:https?://)?t\.me/(?:\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|[A-Za-z][A-Za-z0-9_]{0,31})/?)$'
      export_vars:
        "1": join_target
      metadata:
        required: true
      next_node_id: join
    join:
      action_type: JOIN_CHAT
      params:
        chat: '{{ vars.join_target }}'
      next_node_id: sign
    sign:
      action_type: SEND_TEXT
      params:
        text: /checkin              # 加群成功后签到命令
      next_node_id: COMPLETE
```

- 加群结果按第 3 节四态返回：`JOINED` 继续签到；`PENDING_APPROVAL`（需管理员审批/口令）、`NEEDS_MANUAL`（含验证码等无法自动完成的验证）、`FAILED`（链接失效/超配额）都会如实停下，**不会**在不确定时盲目继续签到或重发加群请求，避免把未确认的副作用当成成功。
- 若目标群**只有**加群、不需要后续签到，就只配动作一这一块，`sign` 节点省略即可。
- 前端做不到的旧版流程（手动 `flow_graph` 实现了任意 JSON 结构）编辑时会按只读摘要保留，不会丢弃；只有前端的「加群卡片」或「自动加群」生成的图才能可视化回填编辑。

## 3. 结果分类（四态，必须显式返回，不得把"不确定"冒充成功）

1. **已加入（JOINED）** —— 已是成员或 join 成功。
2. **待审批（PENDING_APPROVAL）** —— 请求已发出但**通过权在群主**（`InviteRequestSent`、入群请求待批、入群密码已提交待批）。标记等待 / 人工，不算成功，不重试死循环。
3. **需人工验证（NEEDS_MANUAL）** —— 遇到下文第 4 / 5 节所列**任一项脚本无法自动完成**的验证；无法解析数字群组 ID 时也会返回此状态，提示改用可用邀请链接或在客户端处理。
4. **失败（FAILED）** —— 链接失效 / 权限不足 / 群不存在 / 达到每日配额 / 触发长时 FloodWait 等确定性失败。

运行结果会同步写入任务历史失败分类：`join_chat_needs_manual`、`join_chat_pending_approval`、`join_chat_failed`。需要人工或等待中的类别不会自动定时重试。

## 4. 明确限制条件：脚本不能保证自动完成的验证（触发点）

> 以下场景 TG-SignPulse 的 `JOIN_CHAT` **不能保证自动完成**，会如实标记为「需人工」或「待审批」，不以成功上报，也不无限重试：

1. **入群验证码 / Captcha / 图形验证**（含图像点选、点图块、滑块、拼图等）——脚本无法自动完成。
2. **要求先添加一个指定 Bot、再通过该 Bot / 反骚扰验证才算入群** —— 属于多步人工 / 第三方流程，单次 `JOIN_CHAT` 无法覆盖。
3. **私有群需管理员审批**（`InviteRequestSent` 等）——只能"发出申请"，**审批权在群主**。
4. **登录验证 / 短信 / 邮箱 / 二次人机验证** —— 不在 `JOIN_CHAT` 语义内。
5. **邀请链接失效 / 权限不足 / 群不存在** —— 确定性失败，`FAILED`。

## 5. 关于"用现有 AI 动作尝试自动过验证"的边界与高风险声明

> ⚠️ **现有 AI 动作对加群验证并不能做到全类型覆盖。**

现有 AI 相关动作仅 4 类（`ACTION_MODEL_MAP`）：图片识别后回文本（`REPLY_BY_IMAGE_RECOGNITION`）、图片识别后选选项（`CHOOSE_OPTION_BY_IMAGE`）、数学题后回文本（`REPLY_BY_CALCULATION_PROBLEM`）、计算题后点**按钮**（`CLICK_BUTTON_BY_CALCULATION_PROBLEM`）。它们能应对的验证形态是**有限**的：

- ✅ 可以尝试衔接的：**计算题 + 可见按钮**、**文本 / 选项形式的验证**（可串 `JOIN_CHAT → WaitEventNode 等验证题消息 → 对应 AI 动作 → WaitEventNode 确认通过`）。
- ❌ **做不到**的：**任意图形验证码的坐标定位 + 点击**（AI 动作没有"图像坐标 / 元素定位点击"抽象）、需先加指定 Bot 的多步流程、二次人机 / 短信验证等。

**关键风险**：即便用现有 AI 动作去自动过验证，也**不保证覆盖所有验证类型**。目标群 / 机器人可能采用本项目 AI 动作无法处理的验证方式，此时动作会**卡住、失败、或反复触发验证**，进而**可能导致账号被该群 / 该机器人封锁（拉黑 / 禁入）**。

> 🚨 **因此造成的任何账号风险（包括但不限于：账号被 FloodWait、被封禁、被要求人机复核、被目标群或机器人封锁、被拉黑），本项目与作者均不承担任何责任。用户需谨慎评估是否使用本动作与 AI 自动过验证，并自行承担后果。** 使用本动作时：
> - 仅在确实需要在该群 / 频道内签到 / 监听，且已确认该群**没有**第 4 节所列无法自动完成的校验时才使用；
> - 对"前往验证 / 跳题图 / 点图块"类验证，**不要依赖 AI 自动通过**，按其验证类型归 `NEEDS_MANUAL` 处理；
> - 严格受制于账号级限速 / 每日加群配额，禁止忽略 Telegram 退避。

## 6. 护栏（实现约束）

1. **账号级限速 + 每日加群配额**（不可配置为无限）：默认每个账号每 UTC 日最多 5 次加群请求，动作只能把上限调低到 `1–5`；超出即停止并给可读错误，绝不忽略 Telegram 退避。
2. **间隔控制**：同一账号两次加群请求默认至少间隔 1 秒，动作可调到 `1–60` 秒；配额与冷却记录在账号工作目录的 `join_chat_quota.db`，重启后仍然生效。
3. **重试预算收敛**：`NEEDS_MANUAL` / `PENDING_APPROVAL` 不做定时重试（等人工 / 等待态）；仅确定性瞬时错误（网络 / FloodWait）进统一退避重试，且受外层 `sign_task_flow_retry_attempts` 约束。长时 FloodWait 会登记账号冷却并返回失败，不做节点内重发。
4. **外部副作用安全**：JOIN 走 `Intent → Receipt → Committed`；结果不确定时落 `UNCERTAIN`，**禁止盲目重发、禁止自动切旧引擎重复执行**。子流程 / 并行分支中的加群动作同样受保护。
5. **幂等**：已在群内（`UserAlreadyParticipant`）→ 归 `JOINED`，不重复发请求。
6. **不泄露敏感信息**：日志不打印邀请链接明文凭据 / 群口令等敏感字段；Kurigram 的调试发送日志也会过滤加群请求载荷。

## 7. 动作用例（示例编排）

最简单、零 JSON 的做法是直接在任务编辑器的「加入群组 / 频道」动作卡片里选「从回复链接或按钮加入」，再串一个签到动作（见上文「完整示例：自动加群 → 签到」）。进阶/需要 AI 衔接时，可这样编排：

```
JOIN_CHAT(目标群 @xxx)
  └─ WaitEventNode(等"验证消息"到来)          # 若目标群有验证
       └─ (若为计算题+按钮) CLICK_BUTTON_BY_CALCULATION_PROBLEM
       └─ (若为文本/选项)   REPLY_BY_IMAGE_RECOGNITION / CHOOSE_OPTION_BY_IMAGE
  └─ WaitEventNode(确认已成为成员 / 等新成员)
  └─ 后续签到 / 点击 / 监听节点
```

> 只有目标群的验证属于第 5 节"✅ 可以尝试衔接"的类型，才建议把 AI 动作串进流程；否则按 `NEEDS_MANUAL` 交给人工。

## 8. 相关文档入口

- 动作类型清单：`docs/guide/tasks.md`
- 功能概览：`docs/features.md`
