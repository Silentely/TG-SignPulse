/**
 * TaskForm 核心数据转换逻辑
 * 从 TaskForm.vue 提取的纯函数，便于单元测试和调试
 */

import type {
  TaskActionItem,
  RawTaskAction,
  BuiltAction,
  TaskActionType,
  FlowStep,
  FlowActionParams,
} from './types'
import type { SignTaskChat } from './api/sign-tasks'

/** 后端动作类型 ID → 前端类型名映射 */
const ACTION_TYPE_MAP: Record<number, TaskActionType> = {
  1: 'send_text',
  2: 'send_dice',
  3: 'click_text_button',
  4: 'vision_click',
  5: 'calc_send',
  6: 'vision_send',
  7: 'calc_click',
  9: 'bot_cmd',
  10: 'join_chat',
  11: 'poetry_reply',
  12: 'ai_group_reply',
  99: 'custom_plugin',
}

const DEFAULT_CMD_PREFIX = '/start'

export const JOIN_CHAT_DAILY_LIMIT = 5
export const JOIN_CHAT_MAX_INTERVAL_SECONDS = 60

export function joinChatValidation(action: TaskActionItem) {
  const target = action.value.trim()
  const validTarget = /^(?:@[a-z][a-z0-9_]{0,31}|(?:https?:\/\/)?t\.me\/(?:\+[a-z0-9_-]+|joinchat\/[a-z0-9_-]+|[a-z][a-z0-9_]{0,31})\/?)$/i.test(target)
    || (/^-100[0-9]{1,16}$/.test(target) && BigInt(target) >= -(2n ** 63n))
    || target.includes('{{') || target.includes('{dict:')
  const validLimit = (value: number | undefined, max: number) =>
    value === undefined || (Number.isInteger(value) && value >= 1 && value <= max)
  return {
    target: !validTarget,
    dailyLimit: !validLimit(action.dailyLimit, JOIN_CHAT_DAILY_LIMIT),
    interval: !validLimit(action.minIntervalSeconds, JOIN_CHAT_MAX_INTERVAL_SECONDS),
  }
}

const PREVIOUS_REPLY_SUCCESS_PATTERNS = [
  "签到成功",
  "打卡成功",
  "(已|今天已|今日已)签到",
  "(?:请勿|无需|不可|不能)?重复签到",
  "获得.+?(?:经验|积分|金币|能量|流量|点数|GB|MB|KB)",
  "连续签到.+?天",
  "出席率\\s*成功",
  "(?i)(?:success|successfully|checked[- ]?in)",
]

export const DEFAULT_REPLY_SUCCESS_PATTERNS = [
  ...PREVIOUS_REPLY_SUCCESS_PATTERNS,
  '每日成功出勤',
]

export const DEFAULT_REPLY_FAILURE_PATTERNS = [
  "签到失败",
  "打卡失败",
  "操作失败",
  "验证码错误|验证失败",
  "回答超时|答题超时",
  "(?:签到)?机会(?:已)?用完|(?:今日|今天|当天)(?:已)?(?:不能|不可|无法)再?签到",
  "出席率\\s*失败",
  "(?i)(?:failed|failure|invalid)",
]

/** 升级历史默认组合，保留自定义规则。 */
export function upgradeReplyPatterns(patterns: string[] | undefined, success: boolean): string[] {
  const old = success
    ? [
        ['签到成功'],
        ['出席率\\s*成功', '签到成功', '操作成功'],
        PREVIOUS_REPLY_SUCCESS_PATTERNS,
        [
          "签到成功",
          "打卡成功",
          "(已|今天已|今日已)签到",
          "获得.+?(?:经验|积分|金币|能量|流量|点数|GB|MB|KB)",
          "连续签到.+?天",
          "出席率\\s*成功",
          "(?i)(?:success|successfully|checked[- ]?in)",
        ],
      ]
    : [
      ['出席率\\s*失败', '签到失败', '操作失败'],
      DEFAULT_REPLY_FAILURE_PATTERNS.filter(p => p !== '回答超时|答题超时' && !p.startsWith('(?:签到)?机会')),
    ]
  const defaults = success ? DEFAULT_REPLY_SUCCESS_PATTERNS : DEFAULT_REPLY_FAILURE_PATTERNS
  if (!patterns?.length || old.some(group => group.length === patterns.length && group.every(p => patterns.includes(p)))) {
    return [...defaults]
  }
  return [...patterns]
}

export const DEFAULT_REPLY_RETRY_KEYWORDS = [
  "再试",
  "重试",
  "稍后",
  "请稍后",
  "人数较多",
  "繁忙",
  "系统繁忙",
  "请 10 秒后",
  "try again",
  "slow down",
  "busy",
]


let _actionIdCounter = 0

/** 生成唯一的动作 ID（替代 Date.now()+Math.random()） */
export function nextActionId(): number {
  return ++_actionIdCounter
}

/** 重置 ID 计数器（仅用于测试） */
export function resetActionIdCounter(): void {
  _actionIdCounter = 0
}

/** 将单个后端动作转换为前端动作项 */
export function parseSingleAction(raw: RawTaskAction): TaskActionItem[] {
  const items: TaskActionItem[] = []

  if (raw.delay) {
    items.push({
      id: nextActionId(),
      type: 'delay',
      value: String(raw.delay),
      aiPrompt: '',
    })
  }

  const type = ACTION_TYPE_MAP[raw.action]
  if (!type) return items

  const item: TaskActionItem = {
    id: nextActionId(),
    type,
    value: '',
    aiPrompt: '',
  }

  switch (type) {
    case 'send_text':
      item.value = raw.text || ''
      break
    case 'click_text_button':
      item.value = raw.text || ''
      if (raw.match_mode === 'exact') item.matchMode = raw.match_mode
      if (item.matchMode && raw.button_index != null) item.buttonIndex = raw.button_index
      break
    case 'send_dice':
      item.value = raw.dice || ''
      break
    case 'join_chat':
      item.value = String(raw.chat ?? '')
      if (raw.daily_limit != null) item.dailyLimit = raw.daily_limit
      if (raw.min_interval_seconds != null) item.minIntervalSeconds = raw.min_interval_seconds
      break
    case 'bot_cmd':
      item.value = raw.bot_username || ''
      item.commandPrefix = raw.command_prefix || DEFAULT_CMD_PREFIX
      break
    case 'vision_click':
    case 'calc_send':
    case 'vision_send':
    case 'calc_click':
      item.aiPrompt = raw.ai_prompt || ''
      break
    case 'ai_group_reply':
      if (raw.reply_requirement != null) item.replyRequirement = raw.reply_requirement
      if (raw.remind_after_days != null) item.remindAfterDays = raw.remind_after_days
      if (raw.confirmed_provider != null) item.confirmedProvider = raw.confirmed_provider
      if (raw.confirmed_model != null) item.confirmedModel = raw.confirmed_model
      if (raw.confirmed_endpoint_fingerprint != null) item.confirmedEndpointFingerprint = raw.confirmed_endpoint_fingerprint
      if (raw.confirmed_chat_id != null) item.confirmedChatId = raw.confirmed_chat_id
      break
    case 'poetry_reply':
      item.aiPrompt = raw.ai_prompt || ''
      if (raw.reply_mode === 'auto' || raw.reply_mode === 'text' || raw.reply_mode === 'button') {
        item.replyMode = raw.reply_mode
      }
      break
    case 'custom_plugin':
      item.value = raw.plugin_name || ''
      item.plugin_name = raw.plugin_name || ''
      item.params = raw.params ? { ...raw.params } : {}
      item.mode = raw.mode || 'reactive'
      break
  }

  if (raw.timeout != null) item.timeout = raw.timeout
  if (raw.timeout_exact) item.timeoutExact = true
  if (raw.continue_on_error !== undefined) {
    item.continue_on_error = Boolean(raw.continue_on_error)
  }
  if (raw.skip_if_matched) {
    item.skip_if_matched = String(raw.skip_if_matched)
  }
  if (raw.stop_flow_on_terminal !== undefined) {
    item.stop_flow_on_terminal = Boolean(raw.stop_flow_on_terminal)
  }
  if (raw.wait_for_reply) {
    item.wait_for_reply = true
    if (Array.isArray(raw.reply_success_patterns)) {
      item.reply_success_patterns = upgradeReplyPatterns(raw.reply_success_patterns, true)
    }
    if (Array.isArray(raw.reply_failure_patterns)) {
      item.reply_failure_patterns = upgradeReplyPatterns(raw.reply_failure_patterns, false)
    }
    if (raw.reply_timeout_seconds != null && Number(raw.reply_timeout_seconds) > 0) {
      item.reply_timeout_seconds = Number(raw.reply_timeout_seconds)
    }
    if (Array.isArray(raw.reply_retry_keywords)) {
      item.reply_retry_keywords = [...raw.reply_retry_keywords]
    }
    if (raw.reply_retry_interval !== undefined) {
      item.reply_retry_interval = raw.reply_retry_interval
    }
    if (raw.reply_retry_max_attempts !== undefined) {
      item.reply_retry_max_attempts = raw.reply_retry_max_attempts
    }
  }
  if (raw.semantic_result || raw.wait_for_reply) {
    item.semantic_result = { mode: 'assist', ...raw.semantic_result }
  }
  if (raw.semantic_button || type === 'click_text_button') {
    item.semantic_button = { mode: 'assist', ...raw.semantic_button }
  }
  if (raw.semantic_triage) {
    item.semantic_triage = { ...raw.semantic_triage }
  }
  items.push(item)
  return items
}

/** 解析后端动作列表为前端动作项 */
export function parseActions(rawActions: RawTaskAction[]): TaskActionItem[] {
  return rawActions.flatMap(parseSingleAction)
}

const isGroupReplyActionType = (value: unknown): boolean =>
  String(value).toUpperCase() === 'AI_GROUP_REPLY' || String(value) === '12'

const graphReplyAction = (node: Record<string, unknown>): TaskActionItem | null => {
  if (!isGroupReplyActionType(node.action_type ?? node.action)) return null
  const raw = (node.params ?? node.config ?? {}) as FlowActionParams
  return {
    id: nextActionId(),
    type: 'ai_group_reply',
    value: '',
    aiPrompt: '',
    replyRequirement: raw.reply_requirement,
    remindAfterDays: raw.remind_after_days,
    confirmedProvider: raw.confirmed_provider,
    confirmedModel: raw.confirmed_model,
    confirmedEndpointFingerprint: raw.confirmed_endpoint_fingerprint,
    confirmedChatId: raw.confirmed_chat_id,
  }
}

/** 递归遍历 flow_graph（含 parallel 分支与 subflow），提取 AI 群聊回复节点。 */
const collectGraphReplyActions = (
  graph: unknown,
  out: TaskActionItem[],
  visited: WeakSet<object>,
): void => {
  if (!graph || typeof graph !== 'object' || visited.has(graph)) return
  visited.add(graph)
  const nodes = (graph as { nodes?: unknown }).nodes
  const nodeList = Array.isArray(nodes)
    ? nodes
    : nodes && typeof nodes === 'object'
      ? Object.values(nodes as Record<string, unknown>)
      : []
  for (const item of nodeList) {
    if (!item || typeof item !== 'object') continue
    const node = item as Record<string, unknown>
    const action = graphReplyAction(node)
    if (action) out.push(action)
    if (node.subflow_graph && typeof node.subflow_graph === 'object') {
      collectGraphReplyActions(node.subflow_graph, out, visited)
    }
    if (Array.isArray(node.branches)) {
      for (const branch of node.branches) collectGraphReplyActions(branch, out, visited)
    }
  }
}

/**
 * 从目标会话的 actions / steps / flow_graph 中提取全部「AI 群聊回复」动作项，
 * 用于保存校验的确认校验（flow_graph 高级流程中的该动作同样纳入检查）。
 * 返回空数组表示该会话没有 AI 群聊回复动作。
 */
export function collectGroupReplyActions(chat: SignTaskChat | undefined): TaskActionItem[] {
  if (!chat) return []
  const out: TaskActionItem[] = []
  const visited = new WeakSet<object>()
  if (Array.isArray(chat.actions) && chat.actions.length) {
    out.push(...parseActions(chat.actions).filter((a) => a.type === 'ai_group_reply'))
  }
  if (Array.isArray(chat.steps) && chat.steps.length) {
    const steps = parseStepsToActions(chat.steps)
    if (steps) out.push(...steps.filter((a) => a.type === 'ai_group_reply'))
    for (const step of chat.steps) {
      if (!step || typeof step !== 'object') continue
      const node = step as unknown as Record<string, unknown>
      if (node.subflow_graph && typeof node.subflow_graph === 'object') {
        collectGraphReplyActions(node.subflow_graph, out, visited)
      }
      if (Array.isArray(node.branches)) {
        for (const branch of node.branches) collectGraphReplyActions(branch, out, visited)
      }
    }
  }
  if (chat.flow_graph) collectGraphReplyActions(chat.flow_graph, out, visited)
  return out
}

/** 将单个前端动作项转换为后端动作 */
export function buildSingleAction(
  action: TaskActionItem,
  prevAction?: TaskActionItem,
): BuiltAction | null {
  if (action.type === 'delay') return null

  const result: BuiltAction = { action: 0 }

  switch (action.type) {
    case 'send_text':
      result.action = 1
      result.text = action.value
      break
    case 'send_dice':
      result.action = 2
      result.dice = action.value || '🎲'
      break
    case 'click_text_button':
      result.action = 3
      result.text = action.value
      if (action.matchMode) result.match_mode = action.matchMode
      if (action.matchMode && action.buttonIndex != null) result.button_index = action.buttonIndex
      break
    case 'vision_click':
      result.action = 4
      if (action.aiPrompt) result.ai_prompt = action.aiPrompt
      break
    case 'calc_send':
      result.action = 5
      if (action.aiPrompt) result.ai_prompt = action.aiPrompt
      break
    case 'vision_send':
      result.action = 6
      if (action.aiPrompt) result.ai_prompt = action.aiPrompt
      break
    case 'calc_click':
      result.action = 7
      if (action.aiPrompt) result.ai_prompt = action.aiPrompt
      break
    case 'ai_group_reply':
      result.action = 12
      if (action.replyRequirement != null) result.reply_requirement = action.replyRequirement
      if (action.remindAfterDays != null) result.remind_after_days = action.remindAfterDays
      if (action.confirmedProvider != null) result.confirmed_provider = action.confirmedProvider
      if (action.confirmedModel != null) result.confirmed_model = action.confirmedModel
      if (action.confirmedEndpointFingerprint != null) result.confirmed_endpoint_fingerprint = action.confirmedEndpointFingerprint
      if (action.confirmedChatId != null) result.confirmed_chat_id = action.confirmedChatId
      break
    case 'poetry_reply':
      result.action = 11
      if (action.aiPrompt) result.ai_prompt = action.aiPrompt
      if (action.replyMode && action.replyMode !== 'auto') result.reply_mode = action.replyMode
      break
    case 'bot_cmd': {
      result.action = 9
      result.bot_username = (action.value || '').trim().replace(/^@/, '')
      const cmdPrefix = (action.commandPrefix ?? '').trim()
      // 空/空白的命令前缀，以及等于后端默认值 /start 的前缀，都不落盘；
      // 保证自动加群图（bot_cmd 未设前缀或设默认前缀）能原样回填，不会退化成只读摘要。
      if (cmdPrefix && cmdPrefix !== DEFAULT_CMD_PREFIX) result.command_prefix = cmdPrefix
      break
    }
    case 'join_chat':
      result.action = 10
      result.chat = action.value.trim()
      if (action.dailyLimit !== undefined) result.daily_limit = action.dailyLimit
      if (action.minIntervalSeconds !== undefined) result.min_interval_seconds = action.minIntervalSeconds
      break
    case 'custom_plugin': {
      result.action = 99
      const rawName = action.value !== undefined && action.value !== '' ? action.value : (action.plugin_name || '')
      result.plugin_name = rawName.trim()
      result.params = action.params ? { ...action.params } : {}
      if (action.mode) result.mode = action.mode
      break
    }
  }

  if (action.timeout !== undefined) result.timeout = action.timeout
  if (action.timeoutExact && action.timeout !== undefined) result.timeout_exact = true

  // 从前一个可附加到当前动作的延时卡片获取延迟值。
  if (prevAction?.type === 'delay' && prevAction.value && !prevAction.standaloneDelay) {
    result.delay = prevAction.value
  }

  if (action.continue_on_error) {
    result.continue_on_error = true
  }
  if (action.skip_if_matched && action.skip_if_matched.trim()) {
    result.skip_if_matched = action.skip_if_matched.trim()
  }
  if (action.stop_flow_on_terminal) {
    result.stop_flow_on_terminal = true
  }
  if (action.wait_for_reply) {
    result.wait_for_reply = true
    if (action.reply_success_patterns && action.reply_success_patterns.length > 0) {
      const cleaned = action.reply_success_patterns.map(s => s.trim()).filter(Boolean)
      if (cleaned.length > 0) {
        result.reply_success_patterns = cleaned
      }
    }
    if (action.reply_failure_patterns && action.reply_failure_patterns.length > 0) {
      const cleaned = action.reply_failure_patterns.map(s => s.trim()).filter(Boolean)
      if (cleaned.length > 0) {
        result.reply_failure_patterns = cleaned
      }
    }
    if (action.reply_timeout_seconds !== undefined) {
      result.reply_timeout_seconds = Number(action.reply_timeout_seconds)
    }
    if (action.reply_retry_keywords && action.reply_retry_keywords.length > 0) {
      const cleaned = action.reply_retry_keywords.map(s => s.trim()).filter(Boolean)
      if (cleaned.length > 0) {
        result.reply_retry_keywords = cleaned
      }
    }
    if (action.reply_retry_interval !== undefined) {
      result.reply_retry_interval = Number(action.reply_retry_interval)
    }
    if (action.reply_retry_max_attempts !== undefined) {
      result.reply_retry_max_attempts = Number(action.reply_retry_max_attempts)
    }
  }
  if (action.semantic_result || action.wait_for_reply) {
    result.semantic_result = { mode: 'assist', ...action.semantic_result }
  }
  if (action.semantic_button || action.type === 'click_text_button') {
    result.semantic_button = { mode: 'assist', ...action.semantic_button }
  }
  if (action.semantic_triage) {
    result.semantic_triage = { ...action.semantic_triage }
  }
  return result
}

/** 将前端动作列表构建为后端动作列表 */
export function buildActions(actions: TaskActionItem[]): BuiltAction[] {
  const result: BuiltAction[] = []
  for (let i = 0; i < actions.length; i++) {
    const built = buildSingleAction(actions[i], i > 0 ? actions[i - 1] : undefined)
    if (built) result.push(built)
  }
  return result
}

const DECIMAL_DIGIT = /\p{Decimal_Number}/u

function normalizeDelayDigit(digit: string): string {
  const codePoint = digit.codePointAt(0)!
  let start = codePoint
  while (DECIMAL_DIGIT.test(String.fromCodePoint(start - 1))) start--
  // Unicode 十进制数字按连续的十个码点编码。
  return String((codePoint - start) % 10)
}

export function parseDelayRange(value: string): [number, number] | null {
  const bounds = value.split('-')
  if (bounds.length !== 2) return null
  const [start, end] = bounds.map(bound => {
    const decimal = bound.replace(/^\p{White_Space}+|\p{White_Space}+$/gu, '')
      .replace(/(?![0-9])\p{Decimal_Number}/gu, normalizeDelayDigit)
      .replace(/(?<=\d)_(?=\d)/g, '')
    return /^\+?(?:\d+(?:\.\d*)?|\.\d+)(?:e\+?\d+)?$/i.test(decimal) ? Number(decimal) : NaN
  })
  return Number.isFinite(start) && Number.isFinite(end) ? [start, end] : null
}

/** 按后续动作的索引收集不能写入动作 delay 参数的延时。 */
export function collectStandaloneDelays(actions: TaskActionItem[]): Map<number, (number | string)[]> {
  const delays = new Map<number, (number | string)[]>()
  let actionIndex = 0
  for (let i = 0; i < actions.length; i++) {
    const action = actions[i]
    if (action.type !== 'delay') {
      actionIndex++
      continue
    }
    const next = actions[i + 1]
    if (!action.standaloneDelay && next && next.type !== 'delay') continue

    const value = action.value.trim()
    if (!value) continue
    const seconds = parseDelayRange(action.value) ? action.value : Number(value)
    if (typeof seconds === 'number' && (!Number.isFinite(seconds) || seconds < 0)) continue
    const atPosition = delays.get(actionIndex) ?? []
    atPosition.push(seconds)
    delays.set(actionIndex, atPosition)
  }
  return delays
}

/**
 * 将带有 wait_for_reply 的动作列表转换为 PulseFlow steps 列表
 */
export function actionsToFlowSteps(
  actions: BuiltAction[],
  standaloneDelays?: ReadonlyMap<number, (number | string)[]>,
): FlowStep[] {
  const steps: FlowStep[] = []

  type PlanItem =
    | { kind: 'delay'; seconds: number | string; stepId: string }
    | { kind: 'action'; action: BuiltAction; stepId: string }
    | { kind: 'wait'; parentAction: BuiltAction; stepId: string }

  const plan: PlanItem[] = []
  for (let i = 0; i <= actions.length; i++) {
    standaloneDelays?.get(i)?.forEach((seconds, index) => {
      plan.push({ kind: 'delay', seconds, stepId: `delay_${i}_${index}` })
    })
    const act = actions[i]
    if (!act) break
    if (act.delay && !parseDelayRange(act.delay) && parseFloat(act.delay) > 0) {
      plan.push({ kind: 'delay', seconds: parseFloat(act.delay), stepId: `step_${i}_delay` })
    }
    const actStepId = `step_${i}`
    plan.push({ kind: 'action', action: act, stepId: actStepId })
    if (act.wait_for_reply) {
      plan.push({ kind: 'wait', parentAction: act, stepId: `step_${i}_wait` })
    }
  }

  for (let idx = 0; idx < plan.length; idx++) {
    const item = plan[idx]
    const nextStepId = idx + 1 < plan.length ? plan[idx + 1].stepId : 'COMPLETE'

    if (item.kind === 'delay') {
      steps.push({
        step_id: item.stepId,
        node_type: 'delay',
        delay_seconds: item.seconds,
        next_step_id: nextStepId,
      })
    } else if (item.kind === 'action') {
      const act = item.action
      const actionTypeMap: Record<number, string> = {
        1: 'SEND_TEXT',
        2: 'SEND_DICE',
        3: 'CLICK_KEYBOARD_BY_TEXT',
        4: 'CHOOSE_OPTION_BY_IMAGE',
        5: 'REPLY_BY_CALCULATION_PROBLEM',
        6: 'REPLY_BY_IMAGE_RECOGNITION',
        7: 'CLICK_BUTTON_BY_CALCULATION_PROBLEM',
        9: 'TRIGGER_BOT_COMMAND',
        10: 'JOIN_CHAT',
        11: 'REPLY_BY_POETRY',
        12: 'AI_GROUP_REPLY',
        99: 'CUSTOM_PLUGIN',
      }
      const actTypeName = actionTypeMap[act.action] || 'SEND_TEXT'
      const params: FlowActionParams = {}
      // The runner samples this range just before the action executes.
      if (act.delay && parseDelayRange(act.delay)) params.delay = act.delay
      if (act.text !== undefined) params.text = act.text
      if (act.dice !== undefined) params.dice = act.dice
      if (act.ai_prompt !== undefined) params.ai_prompt = act.ai_prompt
      if (act.action === 12) {
        if (act.reply_requirement != null) params.reply_requirement = act.reply_requirement
        if (act.remind_after_days != null) params.remind_after_days = act.remind_after_days
        if (act.confirmed_provider != null) params.confirmed_provider = act.confirmed_provider
        if (act.confirmed_model != null) params.confirmed_model = act.confirmed_model
        if (act.confirmed_endpoint_fingerprint != null) params.confirmed_endpoint_fingerprint = act.confirmed_endpoint_fingerprint
        if (act.confirmed_chat_id != null) params.confirmed_chat_id = act.confirmed_chat_id
      }
      if (act.reply_mode !== undefined) params.reply_mode = act.reply_mode
      if (act.bot_username !== undefined) params.bot_username = act.bot_username
      if (act.command_prefix !== undefined) params.command_prefix = act.command_prefix
      if (act.chat !== undefined) params.chat = act.chat
      if (act.daily_limit !== undefined) params.daily_limit = act.daily_limit
      if (act.min_interval_seconds !== undefined) params.min_interval_seconds = act.min_interval_seconds
      if (act.plugin_name !== undefined) params.plugin_name = act.plugin_name
      if (act.params !== undefined) params.params = act.params
      if (act.mode !== undefined) params.mode = act.mode
      if (act.semantic_button) params.semantic_button = { ...act.semantic_button }
      if (act.action === 3 && act.match_mode === 'exact') {
        params.match_mode = act.match_mode
        if (act.button_index != null) params.button_index = act.button_index
      }
      if (act.semantic_triage) params.semantic_triage = { ...act.semantic_triage }
      if (act.continue_on_error) params.continue_on_error = true
      if (act.skip_if_matched) params.skip_if_matched = act.skip_if_matched

      const step: FlowStep = {
        step_id: item.stepId,
        node_type: 'action',
        action_type: actTypeName,
        params,
        next_step_id: nextStepId,
      }
      if (act.timeout) step.timeout_seconds = act.timeout
      if (act.timeout_exact) step.timeout_exact = true
      if (act.continue_on_error) step.on_failure_step_id = nextStepId
      if (act.stop_flow_on_terminal) step.terminal_policy = 'stop_flow'
      steps.push(step)
    } else if (item.kind === 'wait') {
      const act = item.parentAction
      const cleanedSuccess = act.reply_success_patterns?.map(s => s.trim()).filter(Boolean) || []
      const successPatterns = cleanedSuccess.length > 0
        ? upgradeReplyPatterns(cleanedSuccess, true)
        : [...DEFAULT_REPLY_SUCCESS_PATTERNS]
      const cleanedFailure = act.reply_failure_patterns?.map(s => s.trim()).filter(Boolean) || []
      const failurePatterns = cleanedFailure.length > 0
        ? upgradeReplyPatterns(cleanedFailure, false)
        : [...DEFAULT_REPLY_FAILURE_PATTERNS]
      const cleanedRetry = act.reply_retry_keywords?.map(s => s.trim()).filter(Boolean) || []
      const retryKeywords = cleanedRetry.length > 0
        ? cleanedRetry
        : [...DEFAULT_REPLY_RETRY_KEYWORDS]
      const retryInterval = act.reply_retry_interval !== undefined ? Number(act.reply_retry_interval) : 10
      const maxRetries = act.reply_retry_max_attempts !== undefined ? Number(act.reply_retry_max_attempts) : 3

      const step: FlowStep = {
        step_id: item.stepId,
        node_type: 'wait_event',
        event_type: 'ANY',
        success_patterns: successPatterns,
        failure_patterns: failurePatterns,
        retry_keywords: retryKeywords,
        retry_interval: retryInterval,
        max_retries: maxRetries,
        next_step_id: nextStepId,
        on_failure_step_id: 'FAIL',
      }
      if (act.reply_timeout_seconds !== undefined) step.timeout_seconds = act.reply_timeout_seconds
      if (act.semantic_result) step.semantic_result = { ...act.semantic_result }
      steps.push(step)
    }
  }

  return steps
}

/** 解析后端工作流 steps 列表为前端动作项（回显动作序列及等待回复配置） */
export function parseStepsToActions(steps: FlowStep[]): TaskActionItem[] | null {
  if (!Array.isArray(steps) || steps.length === 0) return null
  const items: TaskActionItem[] = []
  let i = 0
  while (i < steps.length) {
    const step = steps[i]
    if (!step || typeof step !== 'object') return null
    const ntype = String(step.node_type || 'action').toLowerCase()
    if (ntype === 'delay') {
      const value = String(step.delay_seconds ?? step.seconds ?? 1)
      items.push({
        id: nextActionId(),
        type: 'delay',
        value,
        aiPrompt: '',
        ...(parseDelayRange(value) ? { standaloneDelay: true } : {}),
      })
      i++
      continue
    }
    if (ntype === 'action') {
      const actType = step.action_type || step.action || 1
      const params = { ...step.config, ...step.params }
      let actionNum = 1
      if (typeof actType === 'string') {
        const at = actType.toUpperCase()
        if (at === 'SEND_TEXT' || at === '1') actionNum = 1
        else if (at === 'SEND_DICE' || at === '2') actionNum = 2
        else if (at === 'CLICK_KEYBOARD_BY_TEXT' || at === '3') actionNum = 3
        else if (at === 'CHOOSE_OPTION_BY_IMAGE' || at === '4') actionNum = 4
        else if (at === 'REPLY_BY_CALCULATION_PROBLEM' || at === '5') actionNum = 5
        else if (at === 'REPLY_BY_IMAGE_RECOGNITION' || at === '6') actionNum = 6
        else if (at === 'CLICK_BUTTON_BY_CALCULATION_PROBLEM' || at === '7') actionNum = 7
        else if (at === 'TRIGGER_BOT_COMMAND' || at === '9') actionNum = 9
        else if (at === 'JOIN_CHAT' || at === '10') actionNum = 10
        else if (at === 'AI_GROUP_REPLY' || at === '12') actionNum = 12
        else if (at === 'REPLY_BY_POETRY' || at === '11') actionNum = 11
        else if (at === 'CUSTOM_PLUGIN' || at === '99') actionNum = 99
      } else if (typeof actType === 'number') {
        actionNum = actType
      }
      const rawAct: RawTaskAction = {
        action: actionNum,
        delay: params.delay,
        text: params.text,
        dice: params.dice,
        ai_prompt: params.ai_prompt,
        reply_mode: params.reply_mode,
        reply_requirement: params.reply_requirement,
        remind_after_days: params.remind_after_days,
        confirmed_provider: params.confirmed_provider,
        confirmed_model: params.confirmed_model,
        confirmed_endpoint_fingerprint: params.confirmed_endpoint_fingerprint,
        confirmed_chat_id: params.confirmed_chat_id,

        bot_username: params.bot_username,
        command_prefix: params.command_prefix,
        chat: params.chat,
        daily_limit: params.daily_limit,
        min_interval_seconds: params.min_interval_seconds,
        plugin_name: params.plugin_name,
        params: params.params,
        mode: params.mode,
        timeout: step.timeout_seconds,
        timeout_exact: step.timeout_exact,
        match_mode: params.match_mode,
        button_index: params.button_index,
        continue_on_error: step.on_failure_step_id !== 'FAIL' && step.on_failure_step_id !== '_TERMINAL_FAIL' && !!step.on_failure_step_id,
        skip_if_matched: params.skip_if_matched ?? step.skip_if,
        stop_flow_on_terminal: step.terminal_policy === 'stop_flow',
        semantic_button: params.semantic_button,
        semantic_triage: params.semantic_triage,
      }
      const parsed = parseSingleAction(rawAct)
      if (parsed.length === 0) {
        i++
        continue
      }
      items.push(...parsed.slice(0, -1))
      const actionItem = parsed[parsed.length - 1]

      // 检查后续紧邻节点是否为配套的 wait_event
      if (i + 1 < steps.length) {
        const nextStep = steps[i + 1]
        const nextNtype = String(nextStep.node_type || '').toLowerCase()
        if (nextNtype === 'wait_event') {
          actionItem.wait_for_reply = true
          if (nextStep.semantic_result) {
            actionItem.semantic_result = { ...nextStep.semantic_result }
          }
          actionItem.reply_success_patterns = Array.isArray(nextStep.success_patterns) && nextStep.success_patterns.length > 0
            ? upgradeReplyPatterns(nextStep.success_patterns, true)
            : (Array.isArray(nextStep.filter_patterns) && nextStep.filter_patterns.length > 0 ? [...nextStep.filter_patterns] : [])
          actionItem.reply_failure_patterns = Array.isArray(nextStep.failure_patterns)
            ? upgradeReplyPatterns(nextStep.failure_patterns, false)
            : []
          if (nextStep.timeout_seconds != null && Number(nextStep.timeout_seconds) > 0) {
            actionItem.reply_timeout_seconds = Number(nextStep.timeout_seconds)
          }
          if (Array.isArray(nextStep.retry_keywords)) {
            actionItem.reply_retry_keywords = [...nextStep.retry_keywords]
          }
          if (nextStep.retry_interval !== undefined) {
            actionItem.reply_retry_interval = Number(nextStep.retry_interval)
          }
          if (nextStep.max_retries !== undefined) {
            actionItem.reply_retry_max_attempts = Number(nextStep.max_retries)
          }
          i++ // 跳过已配对的 wait_event 节点
        }
      }
      items.push(actionItem)
      i++
      continue
    }
    // 遇到其他复杂控制节点则不属于 actions 自动升级模式
    return null
  }
  return items.length > 0 ? items : null
}
