import { describe, it, expect, beforeEach } from 'vitest'
import {
  parseActions,
  parseSingleAction,
  buildSingleAction,
  buildActions,
  actionsToFlowSteps,
  parseStepsToActions,
  collectGroupReplyActions,
  nextActionId,
  resetActionIdCounter,
  DEFAULT_REPLY_SUCCESS_PATTERNS,
} from '../lib/task-form-utils'
import type { RawTaskAction, TaskActionItem } from '../lib/types'
import type { SignTaskChat } from '../lib/api/sign-tasks'

it('round-trips an exported exact button position and explicit timeout', () => {
  const [action] = parseStepsToActions([{
    step_id: 'click', node_type: 'action', action_type: 'CLICK_KEYBOARD_BY_TEXT',
    params: { text: '签到', match_mode: 'exact', button_index: 1 },
    timeout_seconds: 25, timeout_exact: true,
  }])!
  expect(actionsToFlowSteps(buildActions([action]))[0]).toMatchObject({
    params: { text: '签到', match_mode: 'exact', button_index: 1 },
    timeout_seconds: 25, timeout_exact: true,
  })
})

it('defaults JEV assistance on for legacy actions and preserves explicit off', () => {
  const parsed = parseSingleAction({ action: 3, text: '签到', wait_for_reply: true })[0]
  expect(parsed.semantic_button?.mode).toBe('assist')
  expect(parsed.semantic_result?.mode).toBe('assist')
  parsed.semantic_button = { mode: 'off' }
  parsed.semantic_result = { mode: 'off' }
  const rebuilt = actionsToFlowSteps(buildActions([parsed]))
  expect(rebuilt[0].params?.semantic_button?.mode).toBe('off')
  expect(rebuilt[1].semantic_result?.mode).toBe('off')
  const fresh = buildSingleAction({ id: 100, type: 'click_text_button', value: '签到', aiPrompt: '', wait_for_reply: true })!
  expect(fresh.semantic_button?.mode).toBe('assist')
  expect(fresh.semantic_result?.mode).toBe('assist')
})

it('preserves JEV policies through actions, flow steps and editing', () => {
  const button = { mode: 'assist', goal: '返回首页', min_probability: 0.98 }
  const result = { mode: 'assist', goal: '确认今日已完成' }
  const steps = actionsToFlowSteps([{
    action: 3, text: '返回主菜单', continue_on_error: true,
    semantic_button: button, semantic_result: result, wait_for_reply: true,
  }])
  expect(steps[0].params?.semantic_button).toEqual(button)
  expect(steps[0].params?.continue_on_error).toBe(true)
  expect(steps[1].semantic_result).toEqual(result)
  const parsed = parseStepsToActions(steps)!
  expect(parsed[0].semantic_button).toEqual(button)
  expect(parsed[0].semantic_result).toEqual(result)
  const rebuilt = actionsToFlowSteps(buildActions(parsed))
  expect(rebuilt[0].params?.semantic_button).toEqual(button)
  expect(rebuilt[1].semantic_result).toEqual(result)
})

describe('nextActionId', () => {
  beforeEach(() => resetActionIdCounter())

  it('返回递增的唯一 ID', () => {
    const id1 = nextActionId()
    const id2 = nextActionId()
    expect(id2).toBeGreaterThan(id1)
  })

  it('重置后从 1 开始', () => {
    nextActionId()
    nextActionId()
    resetActionIdCounter()
    expect(nextActionId()).toBe(1)
  })
})

describe('parseSingleAction', () => {
  beforeEach(() => resetActionIdCounter())

  it('解析 send_text 动作 (action=1)', () => {
    const raw: RawTaskAction = { action: 1, text: '签到' }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(1)
    expect(result[0].type).toBe('send_text')
    expect(result[0].value).toBe('签到')
  })

  it('解析 send_dice 动作 (action=2)', () => {
    const raw: RawTaskAction = { action: 2, dice: '🎲' }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(1)
    expect(result[0].type).toBe('send_dice')
    expect(result[0].value).toBe('🎲')
  })

  it('解析 click_text_button 动作 (action=3)', () => {
    const raw: RawTaskAction = { action: 3, text: '确认' }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(1)
    expect(result[0].type).toBe('click_text_button')
    expect(result[0].value).toBe('确认')
  })

  it('解析 vision_click 动作 (action=4)', () => {
    const raw: RawTaskAction = { action: 4, ai_prompt: '点击图片中的按钮' }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(1)
    expect(result[0].type).toBe('vision_click')
    expect(result[0].aiPrompt).toBe('点击图片中的按钮')
  })

  it('解析 calc_send 动作 (action=5)', () => {
    const raw: RawTaskAction = { action: 5, ai_prompt: '计算 1+1' }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(1)
    expect(result[0].type).toBe('calc_send')
  })

  it('解析 bot_cmd 动作 (action=9)', () => {
    const raw: RawTaskAction = { action: 9, bot_username: 'mybot', command_prefix: '/go' }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(1)
    expect(result[0].type).toBe('bot_cmd')
    expect(result[0].value).toBe('mybot')
    expect(result[0].commandPrefix).toBe('/go')
  })

  it('bot_cmd 使用默认 command_prefix', () => {
    const raw: RawTaskAction = { action: 9, bot_username: 'mybot' }
    const result = parseSingleAction(raw)
    expect(result[0].commandPrefix).toBe('/start')
  })

  it('解析带 delay 的动作生成两个项', () => {
    const raw: RawTaskAction = { action: 1, text: 'hello', delay: 5 }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(2)
    expect(result[0].type).toBe('delay')
    expect(result[0].value).toBe('5')
    expect(result[1].type).toBe('send_text')
    expect(result[1].value).toBe('hello')
  })

  it('忽略未知动作类型', () => {
    const raw: RawTaskAction = { action: 999, text: 'test' }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(0)
  })

  it('忽略无 delay 值的 delay 字段', () => {
    const raw: RawTaskAction = { action: 1, text: 'test', delay: 0 }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(1)
    expect(result[0].type).toBe('send_text')
  })
})

describe('parseActions', () => {
  beforeEach(() => resetActionIdCounter())

  it('解析多个动作', () => {
    const raw: RawTaskAction[] = [
      { action: 1, text: '签到' },
      { action: 2, dice: '🎲' },
    ]
    const result = parseActions(raw)
    expect(result).toHaveLength(2)
    expect(result[0].type).toBe('send_text')
    expect(result[1].type).toBe('send_dice')
  })

  it('空数组返回空', () => {
    expect(parseActions([])).toHaveLength(0)
  })

  it('混合 delay 和动作', () => {
    const raw: RawTaskAction[] = [
      { action: 1, text: 'hello', delay: 3 },
      { action: 2 },
    ]
    const result = parseActions(raw)
    expect(result).toHaveLength(3)  // delay + send_text + send_dice
    expect(result[0].type).toBe('delay')
    expect(result[1].type).toBe('send_text')
    expect(result[2].type).toBe('send_dice')
  })
})

describe('buildSingleAction', () => {
  it('send_text 转换为 action=1', () => {
    const item: TaskActionItem = { id: 1, type: 'send_text', value: '签到', aiPrompt: '' }
    const result = buildSingleAction(item)
    expect(result).toEqual({ action: 1, text: '签到' })
  })

  it('send_dice 转换为 action=2', () => {
    const item: TaskActionItem = { id: 1, type: 'send_dice', value: '', aiPrompt: '' }
    const result = buildSingleAction(item)
    expect(result).toEqual({ action: 2, dice: '🎲' })
  })

  it('send_dice 使用自定义 emoji', () => {
    const item: TaskActionItem = { id: 1, type: 'send_dice', value: '🎯', aiPrompt: '' }
    const result = buildSingleAction(item)
    expect(result).toEqual({ action: 2, dice: '🎯' })
  })

  it('bot_cmd 转换为 action=9', () => {
    const item: TaskActionItem = { id: 1, type: 'bot_cmd', value: 'mybot', aiPrompt: '', commandPrefix: '/go' }
    const result = buildSingleAction(item)
    expect(result).toEqual({ action: 9, bot_username: 'mybot', command_prefix: '/go' })
  })

  it('bot_cmd 空白命令前缀不落盘（避免自动加群图回填失败）', () => {
    const item: TaskActionItem = { id: 1, type: 'bot_cmd', value: 'mybot', aiPrompt: '', commandPrefix: '   ' }
    const result = buildSingleAction(item)
    expect(result).toEqual({ action: 9, bot_username: 'mybot' })
    expect(result).not.toHaveProperty('command_prefix')
  })

  it('bot_cmd 默认 /start 前缀不落盘（回填后仍为默认，图一致）', () => {
    const item: TaskActionItem = { id: 1, type: 'bot_cmd', value: 'mybot', aiPrompt: '', commandPrefix: '/start' }
    const result = buildSingleAction(item)
    expect(result).toEqual({ action: 9, bot_username: 'mybot' })
    expect(result).not.toHaveProperty('command_prefix')
  })

  it('delay 返回 null', () => {
    const item: TaskActionItem = { id: 1, type: 'delay', value: '5', aiPrompt: '' }
    expect(buildSingleAction(item)).toBeNull()
  })

  it('从前一个 delay 动作获取延迟值', () => {
    const prev: TaskActionItem = { id: 1, type: 'delay', value: '3', aiPrompt: '' }
    const curr: TaskActionItem = { id: 2, type: 'send_text', value: 'hello', aiPrompt: '' }
    const result = buildSingleAction(curr, prev)
    expect(result?.delay).toBe('3')
  })

  it('vision_click 无 aiPrompt 时不设置 ai_prompt', () => {
    const item: TaskActionItem = { id: 1, type: 'vision_click', value: '', aiPrompt: '' }
    const result = buildSingleAction(item)
    expect(result).toEqual({ action: 4 })
    expect(result).not.toHaveProperty('ai_prompt')
  })

  it('vision_click 有 aiPrompt 时设置 ai_prompt', () => {
    const item: TaskActionItem = { id: 1, type: 'vision_click', value: '', aiPrompt: '点击按钮' }
    const result = buildSingleAction(item)
    expect(result).toEqual({ action: 4, ai_prompt: '点击按钮' })
  })
})

describe('buildActions', () => {
  it('过滤 delay 动作', () => {
    const items: TaskActionItem[] = [
      { id: 1, type: 'delay', value: '3', aiPrompt: '' },
      { id: 2, type: 'send_text', value: 'hello', aiPrompt: '' },
    ]
    const result = buildActions(items)
    expect(result).toHaveLength(1)
    expect(result[0].action).toBe(1)
    expect(result[0].delay).toBe('3')
  })

  it('空数组返回空', () => {
    expect(buildActions([])).toHaveLength(0)
  })
})

describe('custom_plugin (action=99)', () => {
  beforeEach(() => resetActionIdCounter())

  it('parseSingleAction 正确解析 action=99 且保留 plugin_name 与 params', () => {
    const raw: RawTaskAction = {
      action: 99,
      plugin_name: 'math_solver',
      params: { precision: 2, allow_negative: true },
      mode: 'reactive',
      timeout: 15,
    }
    const result = parseSingleAction(raw)
    expect(result).toHaveLength(1)
    expect(result[0].type).toBe('custom_plugin')
    expect(result[0].value).toBe('math_solver')
    expect(result[0].plugin_name).toBe('math_solver')
    expect(result[0].params).toEqual({ precision: 2, allow_negative: true })
    expect(result[0].mode).toBe('reactive')
    expect(result[0].timeout).toBe(15)
  })

  it('buildSingleAction 完整回写 action=99 与对应字段，防止数据冲刷丢失', () => {
    const item: TaskActionItem = {
      id: 1,
      type: 'custom_plugin',
      value: 'math_solver',
      aiPrompt: '',
      plugin_name: 'math_solver',
      params: { precision: 2 },
      mode: 'active',
      timeout: 20,
    }
    const result = buildSingleAction(item)
    expect(result).toEqual({
      action: 99,
      plugin_name: 'math_solver',
      params: { precision: 2 },
      mode: 'active',
      timeout: 20,
    })
  })

  it('buildSingleAction 优先使用 value 回写 plugin_name（支持 UI 重命名与 trim）', () => {
    const item: TaskActionItem = {
      id: 1,
      type: 'custom_plugin',
      value: '  new_solver  ',
      aiPrompt: '',
      plugin_name: 'old_solver',
      params: { precision: 2 },
      mode: 'active',
      timeout: 20,
    }
    const result = buildSingleAction(item)
    expect(result?.plugin_name).toBe('new_solver')
  })

  it('端到端往返：parseActions -> buildActions 保持插件配置一致', () => {
    const original: RawTaskAction[] = [
      {
        action: 99,
        plugin_name: 'auto_quiz',
        params: { strict: false },
        mode: 'reactive',
      },
    ]
    const parsed = parseActions(original)
    const built = buildActions(parsed)
    expect(built).toHaveLength(1)
    expect(built[0].action).toBe(99)
    expect(built[0].plugin_name).toBe('auto_quiz')
    expect(built[0].params).toEqual({ strict: false })
    expect(built[0].mode).toBe('reactive')
  })
})


describe('wait_for_reply and actionsToFlowSteps', () => {
  beforeEach(() => resetActionIdCounter())

  it('distinguishes an inherited reply timeout from an explicit 90 seconds', () => {
    const [send, wait] = actionsToFlowSteps([{ action: 1, text: '/checkin', wait_for_reply: true }])
    expect(wait).not.toHaveProperty('timeout_seconds')
    const actions = parseStepsToActions([send, wait])!
    expect(actions[0].reply_timeout_seconds).toBeUndefined()

    actions[0].reply_timeout_seconds = 90
    expect(actionsToFlowSteps(buildActions(actions))[1].timeout_seconds).toBe(90)
  })

  it('parseSingleAction and buildSingleAction preserve wait_for_reply settings', () => {
    const raw: RawTaskAction = {
      action: 1,
      text: '/checkin',
      wait_for_reply: true,
      reply_success_patterns: ['出席率\\s*成功'],
      reply_failure_patterns: ['签到失败', '操作失败'],
      reply_timeout_seconds: 45,
    }
    const parsed = parseSingleAction(raw)
    expect(parsed).toHaveLength(1)
    expect(parsed[0].wait_for_reply).toBe(true)
    expect(parsed[0].reply_success_patterns).toEqual(['出席率\\s*成功'])
    expect(parsed[0].reply_failure_patterns).toEqual(['签到失败', '操作失败'])
    expect(parsed[0].reply_timeout_seconds).toBe(45)

    const built = buildSingleAction(parsed[0])
    expect(built?.wait_for_reply).toBe(true)
    expect(built?.reply_success_patterns).toEqual(['出席率\\s*成功'])
    expect(built?.reply_failure_patterns).toEqual(['签到失败', '操作失败'])
    expect(built?.reply_timeout_seconds).toBe(45)
  })

  it('actionsToFlowSteps builds interconnected send and wait steps preserving multi-action order', () => {
    const actions = [
      { action: 1, text: '/start' },
      {
        action: 1,
        text: '/checkin',
        wait_for_reply: true,
        reply_success_patterns: ['出席率\\s*成功'],
        reply_failure_patterns: ['签到失败'],
        reply_timeout_seconds: 30,
      },
      { action: 1, text: '/balance' },
    ]
    const steps = actionsToFlowSteps(actions)
    expect(steps).toHaveLength(4)

    // step 0: /start -> step_1
    expect(steps[0].step_id).toBe('step_0')
    expect(steps[0].node_type).toBe('action')
    expect(steps[0].params?.text).toBe('/start')
    expect(steps[0].next_step_id).toBe('step_1')

    // step 1: /checkin -> step_1_wait
    expect(steps[1].step_id).toBe('step_1')
    expect(steps[1].node_type).toBe('action')
    expect(steps[1].params?.text).toBe('/checkin')
    expect(steps[1].next_step_id).toBe('step_1_wait')

    // step 1 wait: wait_event -> step_2
    expect(steps[2].step_id).toBe('step_1_wait')
    expect(steps[2].node_type).toBe('wait_event')
    expect(steps[2].event_type).toBe('ANY')
    expect(steps[2].success_patterns).toEqual(['出席率\\s*成功'])
    expect(steps[2].failure_patterns).toEqual(['签到失败'])
    expect(steps[2].timeout_seconds).toBe(30)
    expect(steps[2].next_step_id).toBe('step_2')
    expect(steps[2].on_failure_step_id).toBe('FAIL')

    // step 2: /balance -> COMPLETE
    expect(steps[3].step_id).toBe('step_2')
    expect(steps[3].node_type).toBe('action')
    expect(steps[3].params?.text).toBe('/balance')
    expect(steps[3].next_step_id).toBe('COMPLETE')
  })

  it('parseStepsToActions round-trips steps back to action with wait_for_reply', () => {
    const steps = [
      {
        step_id: 'step_0',
        node_type: 'action',
        action_type: 'SEND_TEXT',
        params: { text: '/checkin' },
        next_step_id: 'step_0_wait',
      },
      {
        step_id: 'step_0_wait',
        node_type: 'wait_event',
        event_type: 'ANY',
        success_patterns: ['出席率\\s*成功'],
        failure_patterns: ['签到失败'],
        timeout_seconds: 30,
        next_step_id: 'COMPLETE',
        on_failure_step_id: 'FAIL',
      },
    ]
    const actions = parseStepsToActions(steps)
    expect(actions).toHaveLength(1)
    expect(actions![0].type).toBe('send_text')
    expect(actions![0].value).toBe('/checkin')
    expect(actions![0].wait_for_reply).toBe(true)
    expect(actions![0].reply_success_patterns).toEqual(['出席率\\s*成功'])
    expect(actions![0].reply_failure_patterns).toEqual(['签到失败'])
    expect(actions![0].reply_timeout_seconds).toBe(30)
  })
  it('supports wait_for_reply on vision_click or click_text_button in multi-step scenarios', () => {
    const actions = [
      { action: 1, text: '/checkin' },
      {
        action: 4, // vision_click
        ai_prompt: '识别图中签到按钮并点击',
        wait_for_reply: true,
        reply_success_patterns: ['签到成功'],
        reply_failure_patterns: ['失败'],
        reply_timeout_seconds: 30,
      },
    ]
    const steps = actionsToFlowSteps(actions)
    expect(steps).toHaveLength(3)
    expect(steps[0].step_id).toBe('step_0')
    expect(steps[0].action_type).toBe('SEND_TEXT')
    expect(steps[0].next_step_id).toBe('step_1')

    expect(steps[1].step_id).toBe('step_1')
    expect(steps[1].action_type).toBe('CHOOSE_OPTION_BY_IMAGE')
    expect(steps[1].params?.ai_prompt).toBe('识别图中签到按钮并点击')
    expect(steps[1].next_step_id).toBe('step_1_wait')

    expect(steps[2].step_id).toBe('step_1_wait')
    expect(steps[2].node_type).toBe('wait_event')
    expect(steps[2].success_patterns).toEqual(DEFAULT_REPLY_SUCCESS_PATTERNS)
    expect(steps[2].next_step_id).toBe('COMPLETE')
  })
})

it('upgrades known legacy reply defaults when loading actions and steps', () => {
  const raw = { action: 1, text: '/checkin', wait_for_reply: true,
    reply_success_patterns: ['签到成功'],
    reply_failure_patterns: ['出席率\\s*失败', '签到失败', '操作失败'] }
  const parsed = parseActions([raw])
  expect(parsed[0].reply_success_patterns).toContain('打卡成功')
  expect(parsed[0].reply_failure_patterns).toContain('回答超时|答题超时')
  const steps = actionsToFlowSteps([raw])
  expect(parseStepsToActions(steps)![0].reply_failure_patterns).toContain('回答超时|答题超时')
  expect(parseActions([{ ...raw, reply_success_patterns: ['我的专用成功'] }])[0].reply_success_patterns).toEqual(['我的专用成功'])
})

it('includes daily attendance in new and saved default reply rules', () => {
  const action = { action: 1, text: '/checkin', wait_for_reply: true }
  const previousDefaults = [
    '签到成功',
    '打卡成功',
    '(已|今天已|今日已)签到',
    '(?:请勿|无需|不可|不能)?重复签到',
    '获得.+?(?:经验|积分|金币|能量|流量|点数|GB|MB|KB)',
    '连续签到.+?天',
    '出席率\\s*成功',
    '(?i)(?:success|successfully|checked[- ]?in)',
  ]

  expect(actionsToFlowSteps([action])[1].success_patterns).toContain('每日成功出勤')
  expect(parseActions([{ ...action, reply_success_patterns: previousDefaults }])[0].reply_success_patterns)
    .toContain('每日成功出勤')
})

describe('JOIN_CHAT form payload', () => {
  it.each(['JOIN_CHAT', '10', 10])('round-trips JOIN_CHAT action type %s with target and limits', (actionType) => {
    const params = { chat: '-1001234567890123456', daily_limit: 3, min_interval_seconds: 9 }
    const [form] = parseStepsToActions([{ step_id: 'join', node_type: 'action', action_type: actionType, params }])!
    expect(form).toMatchObject({
      type: 'join_chat', value: params.chat, dailyLimit: 3, minIntervalSeconds: 9,
    })
    expect(buildActions([form])).toEqual([{ action: 10, ...params }])
    expect(actionsToFlowSteps(buildActions([form]))[0]).toMatchObject({
      action_type: 'JOIN_CHAT', params,
    })
  })

  it('hydrates legacy numeric JOIN_CHAT targets without adding omitted safeguards', () => {
    const [form] = parseActions([{ action: 10, chat: -1001234567 }])
    expect(form).toMatchObject({ type: 'join_chat', value: '-1001234567' })
    expect(buildActions([form])).toEqual([{ action: 10, chat: '-1001234567' }])
  })
})

describe('REPLY_BY_POETRY form payload', () => {
  it.each(['REPLY_BY_POETRY', '11', 11])('round-trips REPLY_BY_POETRY action type %s with reply_mode and ai_prompt', (actionType) => {
    const params = { ai_prompt: '只回复下句', reply_mode: 'button' as const }
    const [form] = parseStepsToActions([{ step_id: 'poetry', node_type: 'action', action_type: actionType, params }])!
    expect(form).toMatchObject({
      type: 'poetry_reply', aiPrompt: '只回复下句', replyMode: 'button',
    })
    expect(buildActions([form])).toEqual([{ action: 11, ...params }])
    expect(actionsToFlowSteps(buildActions([form]))[0]).toMatchObject({
      action_type: 'REPLY_BY_POETRY', params,
    })
  })

  it('omits default auto reply_mode when building action 11 payload', () => {
    const [form] = parseActions([{ action: 11, ai_prompt: '补全诗句', reply_mode: 'text' }])
    expect(form).toMatchObject({ type: 'poetry_reply', aiPrompt: '补全诗句', replyMode: 'text' })
    expect(buildActions([form])).toEqual([{ action: 11, ai_prompt: '补全诗句', reply_mode: 'text' }])
    form.replyMode = 'auto'
    expect(buildActions([form])).toEqual([{ action: 11, ai_prompt: '补全诗句' }])
  })
})

describe('collectGroupReplyActions', () => {
  it('collects AI_GROUP_REPLY from actions, steps and nested flow_graph branches', () => {
    const action = { action: 12, reply_requirement: '简短', confirmed_chat_id: -42 }
    const chat = {
      chat_id: -42,
      name: 'Group',
      action_interval: 1,
      actions: [action],
      steps: [{ step_id: 's', node_type: 'action', action_type: 12, params: { reply_requirement: '步骤' } }],
      flow_graph: {
        entry_node_id: 'parallel',
        nodes: {
          parallel: {
            node_type: 'parallel',
            branches: [{
              entry_node_id: 'branch',
              nodes: {
                branch: { action_type: 'AI_GROUP_REPLY', params: { reply_requirement: '分支' } },
              },
            }],
          },
        },
      },
    } as unknown as SignTaskChat
    const results = collectGroupReplyActions(chat)
    expect(results.every((item) => item.type === 'ai_group_reply')).toBe(true)
    expect(results.map((item) => item.replyRequirement)).toEqual(
      expect.arrayContaining(['简短', '步骤', '分支']),
    )
  })

  it('returns an empty list when the chat has no AI group reply', () => {
    expect(collectGroupReplyActions({
      chat_id: 1, name: 'x', action_interval: 1, actions: [{ action: 1, text: 'hi' }],
    } as unknown as SignTaskChat)).toEqual([])
  })
})
