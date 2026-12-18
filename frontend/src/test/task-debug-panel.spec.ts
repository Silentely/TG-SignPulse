import { enableAutoUnmount, flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Ref } from 'vue'
import TaskDebugPanel from '../components/tasks/TaskDebugPanel.vue'
import TaskForm from '../components/tasks/TaskForm.vue'
import { listAccounts } from '../lib/api'
import i18n, { loadLocaleMessages, type SupportedLocale } from '../i18n'
import * as api from '../lib/api/debug-sessions'
import { createSignTask, listSignTasks, resolveTaskTarget, type SignTask } from '../lib/api/sign-tasks'
import { createTaskTemplate } from '../lib/api/task-templates'
import { parseTaskSchedule } from '../lib/task-schedule'

vi.mock('../lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('../lib/api')>(),
  listAccounts: vi.fn(),
  getAccountChats: vi.fn(async () => []),
  getPlugins: vi.fn(async () => []),
}))
vi.mock('../lib/api/debug-sessions')
vi.mock('../lib/api/sign-tasks')
vi.mock('../lib/api/task-templates')

const debug = vi.mocked(api)
const first = { action: 1, text: '/start', continue_on_error: false, timeout: 44 }
const click = { action: 3, text: '12', match_mode: 'exact' as const, semantic_button: { mode: 'off' as const } }
const menuRevision = 'a'.repeat(64)
const selectedClick = { ...click, source_message_id: 100, source_message_revision: menuRevision, source_button_index: 1 }
const reply = { message_id: 100, revision: menuRevision, text: '请选择第 12 条', buttons: [
  { text: '取消12', index: 0 }, { text: '12', index: 1 }, { text: '使用手册', url: 'https://example.org/help' },
  { text: '危险链接', url: 'javascript:alert(1)' }, { text: '位置缺失' },
], links: ['https://t.me/ExampleBot', 'javascript:alert(2)'] }
const target = { id: -100123, name: 'Test Bot', resolved: { username: 'ExampleBot' } }

function preview(action: api.DebugAction, index: number, effects: api.DebugNextStep['side_effects']): api.DebugNextStep {
  return { action, index, side_effects: effects, requires_confirmation: effects.length > 0, retry_observation_only: false }
}

function session(overrides: Partial<api.DebugSession> = {}): api.DebugSession {
  return {
    id: 'debug', account_name: 'first', chat_id: target.id, resolved_target: target.resolved,
    status: 'paused', version: 1, expires_at: Date.now() / 1000 + 1800, next_index: 0,
    actions: [first], next_step: preview(first, 0, ['send_message']), last_result: null, ...overrides,
  }
}

function mountPanel() {
  return mount(TaskDebugPanel, {
    props: {
      accounts: ['first', 'second'], initialAccount: 'first', initialTarget: target,
      initialActions: [{ id: 9, type: 'send_text', value: '/start', aiPrompt: '' }],
      schedule: parseTaskSchedule('09:00'),
    },
    global: { plugins: [i18n] },
  })
}

function button(wrapper: VueWrapper, label: string) {
  const match = wrapper.findAll('button').find(item => item.text() === label || item.attributes('aria-label') === label)
  if (!match) throw new Error(`缺少按钮 ${label}`)
  return match
}

async function press(wrapper: VueWrapper, label: string) {
  await button(wrapper, label).trigger('click')
  await flushPromises()
}

async function start(wrapper: VueWrapper, initial = session()) {
  debug.createDebugSession.mockResolvedValueOnce(initial)
  debug.getDebugSession.mockResolvedValue(initial)
  await press(wrapper, '创建调试会话')
}

function apiError(status: number) {
  return Object.assign(new Error('后端校验详情'), { status })
}

enableAutoUnmount(afterEach)

beforeEach(() => vi.resetAllMocks())

describe('任务编辑器测试运行', () => {
  it('确认每次真实操作，观察回复后追加动作，核查未知结果并导出任务与模板', async () => {
    const panel = mountPanel()
    await start(panel)
    expect(debug.createDebugSession).toHaveBeenCalledWith({
      account_name: 'first', chat_id: target.id, resolved_target: target.resolved,
      actions: [{ action: 1, text: '/start' }],
    })
    expect(panel.text()).toContain('真实操作：发送消息')
    await press(panel, '执行下一步')
    expect(debug.stepDebugSession).not.toHaveBeenCalled()
    await press(panel, '取消')
    expect(debug.stepDebugSession).not.toHaveBeenCalled()

    const firstDone = session({
      version: 3, next_index: 1, next_step: null,
      last_result: { index: 0, status: 'success', message: '收到菜单', replies: [
        reply, { message_id: 101, text: '旧回复', buttons: [{ text: '版本缺失', index: 0 }] },
      ] },
    })
    debug.stepDebugSession.mockResolvedValueOnce(firstDone)
    await press(panel, '执行下一步')
    await press(panel, '确认并执行')
    expect(debug.stepDebugSession).toHaveBeenLastCalledWith('debug', { version: 1, confirm_side_effects: true })
    expect(panel.text()).toContain('第 1 步结果 · 成功')
    expect(panel.text()).toContain('请选择第 12 条')
    expect(panel.get('a[href="https://example.org/help"]').attributes('rel')).toBe('noopener noreferrer')
    expect(panel.get('a[href="https://t.me/ExampleBot"]').text()).toBe('https://t.me/ExampleBot')
    expect(panel.find('a[href^="javascript:"]').exists()).toBe(false)
    expect(panel.find('[aria-label="追加点击动作：位置缺失"]').exists()).toBe(false)
    expect(panel.find('[aria-label="追加点击动作：版本缺失"]').exists()).toBe(false)

    await press(panel, '追加点击动作：12')
    expect(panel.get<HTMLInputElement>('input[aria-label="按钮文字"]').element.value).toBe('12')
    const second = { ...firstDone, version: 4, actions: [first, selectedClick], next_step: preview(selectedClick, 1, ['click_button', 'send_message']) }
    debug.editDebugActions.mockResolvedValueOnce(second)
    await press(panel, '应用动作修改')
    // 已执行动作的显式 false 和后端 timeout 不得被表单转换丢弃。
    expect(debug.editDebugActions).toHaveBeenCalledWith('debug', { version: 3, actions: [first, selectedClick] })

    const unknown = {
      ...second, version: 6, status: 'unknown' as const, next_step: null,
      last_result: { index: 1, status: 'unknown' as const, message: '请核查' },
    }
    debug.stepDebugSession.mockResolvedValueOnce(unknown)
    await press(panel, '执行下一步')
    await press(panel, '确认并执行')
    expect(panel.text()).toContain('第 2 步结果 · 结果未知')
    expect(panel.text()).not.toContain('执行下一步')
    expect(panel.text()).not.toContain('保存为新任务')
    debug.resolveDebugStep.mockResolvedValueOnce({ ...second, version: 7, last_result: {
      ...unknown.last_result, manual_disposition: 'not_applied',
    } })
    await press(panel, '确认未生效，允许重试')
    expect(debug.resolveDebugStep).toHaveBeenLastCalledWith('debug', { version: 6, disposition: 'not_applied' })
    debug.stepDebugSession.mockResolvedValueOnce({ ...unknown, version: 9 })
    await press(panel, '执行下一步')
    expect(debug.stepDebugSession).toHaveBeenCalledTimes(2)
    await press(panel, '确认并执行')
    expect(debug.stepDebugSession).toHaveBeenLastCalledWith('debug', { version: 7, confirm_side_effects: true })

    const finished = session({
      version: 10, actions: [first, selectedClick], next_index: 2, next_step: null,
      last_result: { ...unknown.last_result, manual_disposition: 'applied' },
    })
    debug.resolveDebugStep.mockResolvedValueOnce(finished)
    debug.getDebugSession.mockResolvedValue(finished)
    await press(panel, '确认已生效，继续下一步')
    expect(debug.resolveDebugStep).toHaveBeenLastCalledWith('debug', { version: 9, disposition: 'applied' })

    debug.exportDebugSession.mockResolvedValueOnce({ chat_id: target.id, resolved_target: target.resolved, actions: [first, click] })
    vi.mocked(listSignTasks).mockResolvedValueOnce([{ name: '已有任务' } as SignTask]).mockResolvedValue([])
    await press(panel, '保存为新任务')
    await panel.get('input[maxlength="80"]').setValue('已有任务')
    await press(panel, '创建并启用定时任务')
    expect(panel.text()).toContain('该账号下已有同名任务')
    expect(createSignTask).not.toHaveBeenCalled()
    debug.exportDebugSession.mockResolvedValueOnce({ chat_id: target.id, resolved_target: target.resolved, actions: [first, click] })
    vi.mocked(createSignTask).mockRejectedValueOnce(apiError(409))
    await panel.get('input[maxlength="80"]').setValue('并发创建')
    await press(panel, '创建并启用定时任务')
    expect(panel.text()).toContain('该账号下已有同名任务')
    expect(panel.emitted('task-created')).toBeUndefined()
    debug.exportDebugSession.mockResolvedValueOnce({ chat_id: target.id, resolved_target: target.resolved, actions: [first, click] })
    await panel.get('input[maxlength="80"]').setValue('验证流程')
    await press(panel, '创建并启用定时任务')
    expect(createSignTask).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({
      name: '验证流程', account_name: 'first', account_names: ['first'], sign_at: '09:00', execution_engine: 'v4',
      chats: [{ chat_id: target.id, name: target.name, resolved_target: target.resolved, action_interval: 0, source_account: 'first', actions: [first, click] }],
    }))
    expect(panel.emitted('task-created')).toHaveLength(1)
    expect(panel.text()).toContain('已创建任务「验证流程」')

    const steps = [{ step_id: 'step_0', node_type: 'delay', delay_seconds: 2 }]
    debug.exportDebugSession.mockResolvedValueOnce({ chat_id: target.id, resolved_target: target.resolved, steps })
    await press(panel, '保存为模板')
    await panel.get('input[maxlength="80"]').setValue('测试模板')
    await press(panel, '创建模板')
    expect(createTaskTemplate).toHaveBeenCalledWith({
      name: '测试模板', description: '',
      fields: { execution_engine: 'v4', chats: [{
        chat_id: target.id, name: target.name, resolved_target: target.resolved, action_interval: 0, steps,
      }] },
    })
    expect(panel.text()).toContain('共享模板')

    debug.cancelDebugSession.mockResolvedValueOnce({ ...finished, version: 11, status: 'cancelled' })
    await press(panel, '取消会话')
    await start(panel, session({ actions: [first, selectedClick] }))
    expect(debug.createDebugSession).toHaveBeenLastCalledWith(expect.objectContaining({
      actions: [first, selectedClick],
    }))
  })

  it('以快照及原始位置区分同名按钮，菜单刷新不会替换已排队动作的版本', async () => {
    const panel = mountPanel()
    const menu = {
      message_id: 100,
      revision: menuRevision,
      text: '请选择',
      buttons: [
        { text: '刷新', index: 0 }, { text: '签到', index: 1 },
        { text: '帮助', url: 'https://example.org/help' }, { text: '网站', url: 'https://example.org' },
        { text: '签到', index: 4 },
      ],
    }
    const initial = session({
      version: 3, next_index: 1, next_step: null,
      last_result: { index: 0, status: 'success', message: '收到菜单', replies: [menu] },
    })
    await start(panel, initial)
    await press(panel, '追加点击动作：刷新')
    expect(button(panel, '追加点击动作：签到（第 2 个按钮）').text()).toContain('第 2 个按钮')
    await press(panel, '追加点击动作：签到（第 5 个按钮）')
    expect(panel.findAll<HTMLInputElement>('input[aria-label="按钮文字"]').every(input => input.element.readOnly)).toBe(true)

    const refresh = { ...selectedClick, text: '刷新', source_button_index: 0 }
    const beforeRefresh = { ...selectedClick, text: '签到', source_button_index: 4 }
    const queued = {
      ...initial, version: 4, actions: [first, refresh, beforeRefresh], next_step: preview(refresh, 1, ['click_button']),
    }
    debug.editDebugActions.mockResolvedValueOnce(queued)
    await press(panel, '应用动作修改')
    expect(debug.editDebugActions).toHaveBeenLastCalledWith('debug', {
      version: 3, actions: [first, refresh, beforeRefresh],
    })

    const nextRevision = 'b'.repeat(64)
    const updated = {
      ...queued, version: 5, next_index: 2, next_step: preview(beforeRefresh, 2, ['click_button']),
      last_result: { index: 1, status: 'success' as const, message: '菜单已更新', replies: [{ ...menu, revision: nextRevision }] },
    }
    debug.stepDebugSession.mockResolvedValueOnce(updated)
    await press(panel, '执行下一步')
    await press(panel, '确认并执行')
    await press(panel, '追加点击动作：签到（第 2 个按钮）')
    const afterRefresh = { ...selectedClick, text: '签到', source_message_revision: nextRevision, source_button_index: 1 }
    debug.editDebugActions.mockResolvedValueOnce({ ...updated, version: 6, actions: [...updated.actions, afterRefresh] })
    await press(panel, '应用动作修改')
    expect(debug.editDebugActions).toHaveBeenLastCalledWith('debug', {
      version: 5, actions: [first, refresh, beforeRefresh, afterRefresh],
    })
  })

  it('编辑后续动作或另开会话时保留缺少版本的旧绑定', async () => {
    const panel = mountPanel()
    const legacy = { ...click, source_message_id: 100 }
    const old = { ...click, text: '旧菜单' }
    const initial = session({
      version: 4, actions: [legacy, old], next_index: 1, next_step: preview(old, 1, ['click_button']),
    })
    await start(panel, initial)
    await panel.get('input[aria-label="按钮文字"]').setValue('新菜单')
    const edited = { ...old, text: '新菜单' }
    const updated = { ...initial, version: 5, actions: [legacy, edited] }
    debug.editDebugActions.mockResolvedValueOnce(updated)
    await press(panel, '应用动作修改')
    expect(debug.editDebugActions).toHaveBeenLastCalledWith('debug', {
      version: 4, actions: [legacy, edited],
    })

    debug.cancelDebugSession.mockResolvedValueOnce({ ...updated, status: 'cancelled', version: 6 })
    await press(panel, '取消会话')
    await start(panel, session({ actions: [legacy, edited] }))
    expect(debug.createDebugSession).toHaveBeenLastCalledWith(expect.objectContaining({
      actions: [legacy, edited],
    }))
  })

  it('旧按钮失效时本地化重选提示，并可从新菜单绑定按钮', async () => {
    const panel = mountPanel()
    const initial = session({
      version: 3, actions: [first, selectedClick], next_index: 1,
      next_step: preview(selectedClick, 1, ['click_button']),
    })
    await start(panel, initial)

    const newRevision = 'b'.repeat(64)
    const rejected = session({
      ...initial, version: 5, last_result: {
        index: 1, status: 'failed', error_code: 'DEBUG_BUTTON_RESELECT_REQUIRED',
        message: '所选消息或按钮已变化或不可读取，请重新选取按钮',
        replies: [{ message_id: 101, text: 'Updated menu', revision: newRevision, buttons: [{ text: 'Confirm', index: 0 }] }],
      },
    })
    debug.stepDebugSession.mockResolvedValueOnce(rejected)
    await press(panel, '执行下一步')
    await press(panel, '确认并执行')
    expect(panel.text()).toContain('从当前回复中重新选取按钮')

    await loadLocaleMessages('en-US')
    const locale = i18n.global.locale as Ref<SupportedLocale>
    const originalLocale = locale.value
    try {
      locale.value = 'en-US'
      await flushPromises()
      expect(panel.text()).toContain('The selected button is out of date or unavailable. Remove the failed action and select a button from the current replies.')
      expect(panel.text()).not.toContain(rejected.last_result!.message)
      expect(panel.text()).toContain('Updated menu')
      await press(panel, 'Remove this action')
      await press(panel, 'Append a click action for Confirm')
      const nextClick = {
        ...selectedClick, text: 'Confirm', source_message_id: 101, source_message_revision: newRevision, source_button_index: 0,
      }
      debug.editDebugActions.mockResolvedValueOnce({ ...rejected, version: 6, actions: [first, nextClick] })
      await press(panel, 'Apply action changes')
      expect(debug.editDebugActions).toHaveBeenLastCalledWith('debug', {
        version: 5, actions: [first, nextClick],
      })
    } finally {
      locale.value = originalLocale
    }
  })

  it('过期后重新创建会话仍提交消息版本与按钮位置', async () => {
    const panel = mountPanel()
    await start(panel, session({ status: 'expired', actions: [selectedClick], next_step: null }))
    await start(panel, session({ id: 'renewed', actions: [selectedClick] }))
    expect(debug.createDebugSession).toHaveBeenLastCalledWith(expect.objectContaining({
      actions: [selectedClick],
    }))
  })

  it('切换账号后重新解析目标，并保留解析得到的用户名和数字 ID', async () => {
    const panel = mountPanel()
    await panel.get('input[aria-label="动作文本"]').setValue('/start REF-demo')
    await panel.get('select').setValue('second')
    expect(button(panel, '创建调试会话').attributes('disabled')).toBeDefined()
    await panel.get('input').setValue('https://t.me/ResolvedBot')
    vi.mocked(resolveTaskTarget).mockResolvedValueOnce({
      id: 321, type: 'bot', title: 'Resolved bot', username: 'ResolvedBot',
    })
    await press(panel, '解析目标')
    expect(resolveTaskTarget).toHaveBeenCalledWith(expect.any(String), 'second', 'https://t.me/ResolvedBot', expect.any(AbortSignal))
    await start(panel, session({ chat_id: 321, account_name: 'second', resolved_target: { username: 'ResolvedBot' } }))
    expect(debug.createDebugSession).toHaveBeenCalledWith(expect.objectContaining({
      account_name: 'second', chat_id: 321, resolved_target: { username: 'ResolvedBot' },
      actions: [{ action: 1, text: '/start REF-demo' }],
    }))
  })

  it('从编辑器的已有 steps 创建调试，并在执行和保存模板时保留动作超时', async () => {
    const step = {
      step_id: 'click', node_type: 'action', action_type: 'CLICK_KEYBOARD_BY_TEXT',
      params: { text: '签到', semantic_button: { mode: 'off' } }, timeout_seconds: 120,
    }
    vi.mocked(listAccounts).mockResolvedValueOnce({ accounts: [{ name: 'first' }] } as Awaited<ReturnType<typeof listAccounts>>)
    const form = mount(TaskForm, {
      props: { lockTaskName: true, initialTask: {
        name: '已有任务', account_name: 'first', sign_at: '09:00', random_seconds: 0, sign_interval: 1, enabled: true,
        chats: [{ chat_id: target.id, name: target.name, action_interval: 0, steps: [step] }],
      } },
      global: { plugins: [i18n], stubs: {
        CustomSelect: true, MultiSelect: true, TaskFormAdvancedSection: true,
        TaskFormTargetSection: true, TaskFormActionsSection: true,
      } },
    })
    await flushPromises()
    await press(form, '测试运行')
    const timedClick = { action: 3, text: '签到', timeout: 120, semantic_button: { mode: 'off' as const } }
    const initial = session({ actions: [timedClick], next_step: preview(timedClick, 0, ['click_button']) })
    await start(form, initial)
    expect(debug.createDebugSession).toHaveBeenCalledWith(expect.objectContaining({ actions: [timedClick] }))
    const done = { ...initial, version: 3, next_index: 1, next_step: null }
    debug.stepDebugSession.mockResolvedValueOnce(done)
    await press(form, '执行下一步')
    await press(form, '确认并执行')
    expect(debug.stepDebugSession).toHaveBeenCalledWith('debug', { version: 1, confirm_side_effects: true })
    debug.exportDebugSession.mockResolvedValueOnce({ chat_id: target.id, steps: [step] })
    debug.getDebugSession.mockResolvedValue(done)
    await press(form, '保存为模板')
    await form.get('input[maxlength="80"]').setValue('自定义超时')
    await press(form, '创建模板')
    expect(createTaskTemplate).toHaveBeenCalledWith(expect.objectContaining({
      fields: expect.objectContaining({ chats: [expect.objectContaining({ steps: [step] })] }),
    }))
  })

  it.each(['1-3', '2e0-4e0'])('创建会话时提交编辑器中的随机延时 %s，服务端回填后原样显示', async (range) => {
    const panel = mount(TaskDebugPanel, {
      props: {
        accounts: ['first'], initialAccount: 'first', initialTarget: target, schedule: parseTaskSchedule('09:00'),
        initialActions: [{ id: 9, type: 'delay', value: range, aiPrompt: '' }],
      },
      global: { plugins: [i18n] },
    })
    const delay = { action: 'DELAY' as const, delay_seconds: range }
    await start(panel, session({ actions: [delay], next_step: preview(delay, 0, []) }))
    expect(debug.createDebugSession).toHaveBeenCalledWith(expect.objectContaining({ actions: [delay] }))
    expect(panel.get<HTMLInputElement>('fieldset input').element.value).toBe(range)
  })

  it('等待回复时保留当前动作，并根据后端预告确认仅观察中的 AI 调用', async () => {
    const panel = mountPanel()
    const observation = { ...preview(first, 0, ['call_ai']), retry_observation_only: true }
    const pending = session({
      next_step: observation,
      last_result: { index: 0, status: 'failed', message: '等待回复超时' },
    })
    await start(panel, pending)
    expect(panel.find('input[aria-label="动作文本"]').exists()).toBe(false)
    expect(panel.text()).toContain('真实操作：调用 AI')
    await press(panel, '仅观察回复')
    expect(debug.stepDebugSession).not.toHaveBeenCalled()
    debug.stepDebugSession.mockResolvedValueOnce({
      ...pending, version: 3, next_step: { ...observation, side_effects: [], requires_confirmation: false },
    })
    await press(panel, '确认并执行')
    expect(debug.stepDebugSession).toHaveBeenLastCalledWith('debug', { version: 1, confirm_side_effects: true })
    debug.stepDebugSession.mockResolvedValueOnce({ ...pending, version: 5, next_index: 1, next_step: null })
    await press(panel, '仅观察回复')
    expect(debug.stepDebugSession).toHaveBeenLastCalledWith('debug', { version: 3, confirm_side_effects: false })
  })

  it('可在已完成卡片之后编辑、排序和删除后续卡片，并保留独立延时', async () => {
    const panel = mountPanel()
    const delay = { action: 'DELAY' as const, delay_seconds: 2 }
    const initial = session({
      version: 3, next_index: 1, actions: [first, delay, click], next_step: preview(delay, 1, []),
    })
    await start(panel, initial)
    expect(panel.findAll('input').map(input => input.element.value)).toEqual(['2', '12'])

    await panel.get('input[aria-label="按钮文字"]').setValue('下一页')
    await press(panel, '下移该动作')
    expect(panel.findAll('input').map(input => input.element.value)).toEqual(['下一页', '2'])
    await press(panel, '添加动作')
    await panel.findAll('button[aria-label="删除该动作"]').at(-1)?.trigger('click')
    expect(panel.findAll('input')).toHaveLength(2)

    debug.editDebugActions.mockResolvedValueOnce({ ...initial, version: 4, actions: [first, { ...click, text: '下一页' }, delay] })
    await press(panel, '应用动作修改')
    expect(debug.editDebugActions).toHaveBeenCalledWith('debug', {
      version: 3, actions: [first, { ...click, text: '下一页' }, delay],
    })
  })

  it('409 自动读取新版本，继续真实操作前重新确认', async () => {
    const panel = mountPanel()
    await start(panel)
    debug.stepDebugSession.mockRejectedValueOnce(apiError(409))
    debug.getDebugSession.mockResolvedValueOnce(session({ version: 2 }))
    await press(panel, '执行下一步')
    await press(panel, '确认并执行')
    expect(panel.text()).toContain('会话状态已更新')
    expect(debug.getDebugSession).toHaveBeenCalledWith('debug')
    expect(panel.text()).not.toContain('确认并执行')
    await press(panel, '执行下一步')
    expect(debug.stepDebugSession).toHaveBeenCalledTimes(1)
    debug.stepDebugSession.mockResolvedValueOnce(session({ version: 4 }))
    await press(panel, '确认并执行')
    expect(debug.stepDebugSession).toHaveBeenLastCalledWith('debug', { version: 2, confirm_side_effects: true })
  })

  it.each([
    [404, '调试会话不存在或已清理'],
    [410, '调试会话已过期'],
    [422, '调试配置未通过校验：后端校验详情'],
  ])('显示 %s 的可操作提示', async (code, message) => {
    const panel = mountPanel()
    await start(panel)
    debug.stepDebugSession.mockRejectedValueOnce(apiError(code))
    await press(panel, '执行下一步')
    await press(panel, '确认并执行')
    expect(panel.get('[role="alert"]').text()).toContain(message)
    expect(panel.findAll('button').some(item => item.text() === '创建调试会话')).toBe(code !== 422)
  })

  it('执行进行中按领取后的版本取消，忽略较早返回的状态', async () => {
    const panel = mountPanel()
    await start(panel)
    let finish!: (value: api.DebugSession) => void
    debug.stepDebugSession.mockImplementationOnce(() => new Promise(resolve => { finish = resolve }))
    debug.getDebugSession.mockResolvedValueOnce(session({ version: 2, status: 'running', next_step: null }))
    debug.cancelDebugSession.mockResolvedValueOnce(session({ version: 4, status: 'cancelled', next_step: null }))
    await press(panel, '执行下一步')
    await press(panel, '确认并执行')
    expect(panel.text()).toContain('正在执行')
    await press(panel, '取消会话')
    expect(debug.cancelDebugSession).toHaveBeenCalledWith('debug', { version: 2 })
    finish(session({ version: 3, status: 'cancelling', next_step: null }))
    await flushPromises()
    expect(panel.text()).toContain('会话已取消')
  })
})
