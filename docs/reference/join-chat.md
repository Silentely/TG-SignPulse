# 加入群组 / 频道（JOIN_CHAT）动作规范与风险声明

> **状态**：规划 / 草案。实现形态为内置 `JOIN_CHAT` 动作节点（`ActionNode`，走 `ACTION_MODEL_MAP`），插件接口为次选，尚未实现。
>
> ⚠️ **高滥用风险操作，请先读完全文再决定是否使用。**

## 1. 定位与形态（规划）

- **内置 `JOIN_CHAT` 动作节点**：`action_type: "JOIN_CHAT"`，注册进 `ACTION_MODEL_MAP`，复用现有动作管线的渲染 / 延迟 / `ai_prompt` / 重试。
- 作为 PulseFlow 的**前置节点**使用，可串后续签到 / 点击 / 监听 / AI 动作节点。
- 接入**外部副作用安全**：操作走持久化的 `Operation Intent → Receipt → Committed`，崩溃不盲目重发；无法自动完成的场景入库为 `UNCERTAIN` / 等待态，不谎称成功。
- 经**统一 Gateway 写锁 + RateLimitManager 冷却**执行（账号级写串行、FloodWait 统一退避）。
- 可选（次选）：`PluginContext` 暴露受 `permissions` 白名单保护的 `join_chat` 代理，经宿主回调到底层客户端，不在插件子进程直接碰 Telegram 客户端。

## 2. 支持的入参

| 入参形态 | 说明 |
|---|---|
| `@username` / `群组id`（含 `-100` 前缀） | 直接 join 指定 chat |
| 公开链接 `t.me/xxx` | 解析并 join |
| 私有邀请链接 `t.me/+xxxx` | 需有效邀请码；失效即报错 |
| 开启了入群密码 / 请求访问的群 | 归入 `PENDING_APPROVAL`（见第 3 节），不直接声称成功 |

## 3. 结果分类（四态，必须显式返回，不得把"不确定"冒充成功）

1. **已加入（JOINED）** —— 已是成员或 join 成功。
2. **待审批（PENDING_APPROVAL）** —— 请求已发出但**通过权在群主**（`InviteRequestSent`、入群请求待批、入群密码已提交待批）。标记等待 / 人工，不算成功，不重试死循环。
3. **需人工验证（NEEDS_MANUAL）** —— 遇到下文第 4 / 5 节所列**任一项脚本无法自动完成**的验证。
4. **失败（FAILED）** —— 链接失效 / 权限不足 / 群不存在等确定性失败。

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

## 6. 护栏（实现时的硬约束）

1. **账号级限速 + 每日加群配额**（不可配置为无限），超出即停止并给可读错误，绝不忽略 Telegram 退避。
2. **重试预算收敛**：`NEEDS_MANUAL` / `PENDING_APPROVAL` 不做定时重试（等人工 / 等待态）；仅确定性瞬时错误（网络 / FloodWait）进统一退避重试，且受外层 `sign_task_flow_retry_attempts` 约束。
3. **外部副作用安全**：JOIN 走 `Intent → Receipt → Committed`；不确定时落 `UNCERTAIN`，**禁止盲目重发、禁止自动切旧引擎重复执行**。
4. **幂等**：已在群内（`UserAlreadyParticipant`）→ 归 `JOINED`，不重复发请求。
5. **不泄露敏感信息**：日志不打印邀请链接明文凭据 / 群口令等敏感字段。

## 7. 动作用例（示例编排）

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
- ADR-024：`docs/reference/next-gen-architecture.md`（形态决策：内置动作为主、AI 覆盖边界、滥用风险处置）
- ADR 清单：`docs/reference/next-gen-baseline-and-roadmap.md`