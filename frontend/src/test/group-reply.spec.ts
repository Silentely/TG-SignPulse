import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { reactive } from 'vue'
import i18n from '../i18n'
import TaskFormFlowSection, { createDefaultAdaptiveState, createDefaultListenerState } from '../components/tasks/TaskFormFlowSection.vue'
import TaskActionStepCard from '../components/tasks/TaskActionStepCard.vue'
import CustomSelect from '../components/CustomSelect.vue'
import TaskGroupReplyConfig from '../components/tasks/TaskGroupReplyConfig.vue'
import { request } from '../lib/api/core'
import { parseActions, buildActions, actionsToFlowSteps, parseStepsToActions } from '../lib/task-form-utils'
import type { TaskActionItem } from '../lib/types'

vi.mock('../lib/api/core', () => ({
  request: vi.fn(), withToken: vi.fn(), getAuthToken: () => 'token', LONG_TIMEOUT_MS: 600000,
}))

const params = {
  reply_requirement: '简短', remind_after_days: 25, confirmed_provider: 'openai',
  confirmed_model: 'model', confirmed_endpoint_fingerprint: 'fp', confirmed_chat_id: -42,
}
const config = { has_config: true, provider: 'openai', model: 'model', endpoint_fingerprint: 'fp' }
const sent = '2026-09-01T12:00:00+00:00'

beforeEach(() => {
  vi.resetAllMocks()
  vi.mocked(request).mockResolvedValueOnce({ last_success_at: sent }).mockResolvedValueOnce(config)
})

function render(saved = false) {
  const action = reactive(parseActions([{ action: 12, ...(saved ? params : {}) }])[0])
  const wrapper = mount(TaskGroupReplyConfig, {
    props: { action, account: 'alice', chatId: -42 },
    global: { plugins: [i18n], stubs: { RouterLink: true } },
  })
  return { wrapper, action }
}

describe('AI_GROUP_REPLY', () => {
  it('round trips raw actions and flow params', () => {
    const raw = [{ action: 12, ...params }]
    const actions = parseActions(raw)
    expect(actions[0]).toMatchObject({ type: 'ai_group_reply', remindAfterDays: 25, replyRequirement: '简短' })
    expect(buildActions(actions)).toEqual(raw)
    const steps = actionsToFlowSteps(buildActions(actions))
    expect(steps[0]).toMatchObject({ action_type: 'AI_GROUP_REPLY', params })
    expect(buildActions(parseStepsToActions(steps)!)).toEqual(raw)
  })

  it('requires consent for the exact chat and endpoint', async () => {
    const { wrapper, action } = render()
    await flushPromises()
    expect(wrapper.get('button').element.disabled).toBe(true)
    expect(wrapper.text()).toContain('openai / model')
    await wrapper.get('input[type=checkbox]').setValue(true)
    expect(buildActions([action])).toEqual([{ action: 12, confirmed_provider: 'openai', confirmed_model: 'model',
      confirmed_endpoint_fingerprint: 'fp', confirmed_chat_id: -42 }])
    expect(wrapper.get('button').element.disabled).toBe(false)
    await wrapper.setProps({ chatId: -43 })
    expect(wrapper.get('button').element.disabled).toBe(true)
    await wrapper.setProps({ chatId: -42 })
    expect(action.confirmedChatId).toBeUndefined()
    expect(wrapper.get('button').element.disabled).toBe(true)
    await wrapper.get('input[type=checkbox]').setValue(true)
    action.confirmedProvider = 'gemini'
    await flushPromises()
    expect(wrapper.get('button').element.disabled).toBe(true)
  })

  it('keeps confirmation when only the account changes', async () => {
    // 确认只绑定「目标群 + AI 端点」，账号属于任务绑定层面的上下文；更换账号不应清除确认。
    const { wrapper, action } = render(true)
    await flushPromises()
    await wrapper.setProps({ account: 'bob' })
    expect(buildActions([action])).toEqual([{ action: 12, ...params }])
    expect(wrapper.get('button').element.disabled).toBe(false)
  })

  it('clears saved confirmation on target chat change', async () => {
    const { wrapper, action } = render(true)
    await flushPromises()
    await wrapper.setProps({ chatId: -43 })
    expect(buildActions([action])).toEqual([{ action: 12, reply_requirement: '简短', remind_after_days: 25 }])
    expect(wrapper.get('button').element.disabled).toBe(true)
  })

  it('clears saved confirmation when loading the AI settings fails', async () => {
    vi.mocked(request).mockReset().mockResolvedValueOnce({}).mockRejectedValueOnce(new Error('offline'))
    const { action } = render(true)
    await flushPromises()
    expect(action.confirmedChatId).toBeUndefined()
  })

  it('discards consent when the saved fingerprint is stale', async () => {
    vi.mocked(request).mockReset().mockResolvedValueOnce({}).mockResolvedValueOnce({ ...config, endpoint_fingerprint: 'changed' })
    const { action, wrapper } = render(true)
    await flushPromises()
    expect(action.confirmedEndpointFingerprint).toBeUndefined()
    expect(wrapper.get('button').element.disabled).toBe(true)
  })

  it('offers group replies only for scheduled actions', async () => {
    const wrapper = mount(TaskFormFlowSection, {
      props: {
        scheduleMode: 'listen', editingExisting: false, canEditTargetFlow: true,
        flowEditorEnabled: true, preservedTargetLabel: '',
        listener: { ...createDefaultListenerState(), pushChannel: 'continue' },
        adaptive: createDefaultAdaptiveState(), actions: parseActions([{ action: 2, dice: '🎲' }]),
      },
      global: { plugins: [i18n], stubs: { TaskFormListenSection: true, CustomSelect: true } },
    })
    const options = () => wrapper.getComponent(CustomSelect).props('options').map(option => option.value)
    expect(options()).not.toContain('ai_group_reply')
    await wrapper.setProps({ scheduleMode: 'scheduled' })
    expect(options()).toContain('ai_group_reply')
    const card = wrapper.getComponent(TaskActionStepCard)
    const debug = mount(TaskActionStepCard, {
      props: { ...card.props(), debugMode: true },
      global: { plugins: [i18n], stubs: { CustomSelect: true } },
    })
    expect(debug.getComponent(CustomSelect).props('options')).toContainEqual(
      expect.objectContaining({ value: 'ai_group_reply', disabled: true }),
    )
    debug.unmount()
    wrapper.unmount()
  })

  it.each(['ready', 'skipped', 'failed'])('renders %s without sending', async status => {
    const { wrapper } = render(true)
    await flushPromises()
    expect(wrapper.text()).toContain(new Date(sent).toLocaleString('zh'))
    expect(request).toHaveBeenCalledWith('/sign-tasks/ai-group-reply/status?account_name=alice&chat_id=-42', {}, 'token')
    vi.mocked(request).mockResolvedValueOnce({
      status,
      reason: 'reason',
      candidates_count: 8,
      temperature: 0.75,
      candidates: [
        { index: 1, message_id: 44, text: 'first msg', prompt_text: '[U1] first msg', speaker: 'U1', reply_to_index: null },
        { index: 2, message_id: 45, text: 'original', prompt_text: '[U2](回#1) original', speaker: 'U2', reply_to_index: 1 },
      ],
      ...(status === 'ready' && { quote_text: 'original', quote_message_id: 45, reply_text: 'answer' }),
    })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(3)
    expect(request).toHaveBeenLastCalledWith('/sign-tasks/ai-group-reply/preview', {
      method: 'POST', body: JSON.stringify({ account_name: 'alice', chat_id: -42, ...params }),
    }, 'token', 600000)
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupReminderHint'))
    expect(wrapper.text()).toContain('reason')
    const reasonEl = wrapper.findAll('p').find(node => node.text() === 'reason')
    expect(reasonEl?.classes()).toContain(status === 'failed' ? 'text-[var(--sp-danger-text)]' : 'text-[var(--sp-text-secondary)]')
    expect(wrapper.text()).toContain('8')
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupPreviewTemperature', { value: '0.75' }))
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupPreviewCandidatesSummary', { count: 2 }))
    expect(wrapper.text()).toContain('first msg')
    expect(wrapper.text()).toContain('U2')
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.group_' + status))
    if (status === 'ready') {
      expect(wrapper.text()).toContain('#45 original')
      expect(wrapper.text()).toContain('answer')
      expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupPreviewCandidateSelected'))
    }
    await wrapper.get('textarea').setValue('new')
    expect(wrapper.text()).not.toContain('reason')
  })

  it('sends only after explicit confirmation and refreshes the last sent time', async () => {
    const { wrapper } = render(true)
    await flushPromises()
    vi.mocked(request).mockResolvedValueOnce({
      status: 'ready', reason: '', candidates_count: 1, quote_message_id: 45,
      quote_text: 'original', reply_text: 'answer', draft_token: 'draft-token',
    })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(request).toHaveBeenCalledTimes(3)
    const updated = '2026-09-02T12:00:00+00:00'
    vi.mocked(request).mockResolvedValueOnce({ status: 'sent', reason: '' }).mockResolvedValueOnce({ last_success_at: updated })
    const confirm = wrapper.findAll('button').find(node => node.text() === i18n.global.t('taskForm.groupConfirmSend', { chat: '-42' }))
    expect(confirm).toBeDefined()
    await confirm!.trigger('click')
    await flushPromises()
    expect(request).toHaveBeenNthCalledWith(4, '/sign-tasks/ai-group-reply/confirm', {
      method: 'POST', body: JSON.stringify({ account_name: 'alice', chat_id: -42, draft_token: 'draft-token' }),
    }, 'token', 600000)
    expect(request).toHaveBeenCalledTimes(5)
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.group_sent'))
    expect(wrapper.text()).toContain(new Date(updated).toLocaleString('zh'))
    expect(wrapper.findAll('button').some(node => node.text() === confirm!.text())).toBe(false)
  })

  it('discards a draft after changing the reply interval', async () => {
    const { wrapper } = render(true)
    await flushPromises()
    vi.mocked(request).mockResolvedValueOnce({ status: 'ready', reason: '', candidates_count: 1, draft_token: 'draft-token' })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.findAll('button')).toHaveLength(2)
    await wrapper.get('input[type=number]').setValue(7)
    expect(wrapper.findAll('button')).toHaveLength(1)
    expect(request).toHaveBeenCalledTimes(3)
  })

  it('refreshes configuration after a confirmation mismatch', async () => {
    const { wrapper, action } = render(true)
    await flushPromises()
    vi.mocked(request).mockRejectedValueOnce({ status: 400 }).mockResolvedValueOnce({ ...config, provider: 'gemini' })
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('gemini')
    expect(action.confirmedChatId).toBeUndefined()
    expect(wrapper.get('button').element.disabled).toBe(true)
  })

  it('disables confirmation and preview for topic targets', async () => {
    const action = reactive(parseActions([{ action: 12, ...params }])[0])
    const wrapper = mount(TaskGroupReplyConfig, {
      props: { action, account: 'alice', chatId: -42, threadId: 7 },
      global: { plugins: [i18n], stubs: { RouterLink: true } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupTopicUnavailable'))
    expect(wrapper.find('input[type="checkbox"]').exists()).toBe(false)
    expect(wrapper.find('button').exists()).toBe(false)
  })

  it('preserves a custom or disabled reminder when switching action types', async () => {
    const action = reactive({ id: 101, type: 'ai_group_reply', value: '', aiPrompt: '', remindAfterDays: 10 } as TaskActionItem)
    const wrapper = mount(TaskActionStepCard, {
      props: {
        action, index: 0, total: 1, allowCustomPlugin: true,
        availablePlugins: [], pluginInfo: null,
      },
      global: { plugins: [i18n], stubs: { CustomSelect: true, TaskGroupReplyConfig: true } },
    })
    const select = wrapper.getComponent(CustomSelect)
    select.vm.$emit('update:modelValue', 'send_text')
    await flushPromises()
    expect(action.type).toBe('send_text')
    select.vm.$emit('update:modelValue', 'ai_group_reply')
    await flushPromises()
    expect(action.remindAfterDays).toBe(10)

    // 用户显式清空（关闭提醒）后切换走再切回，也应保持留空。
    action.remindAfterDays = undefined
    select.vm.$emit('update:modelValue', 'send_text')
    await flushPromises()
    select.vm.$emit('update:modelValue', 'ai_group_reply')
    await flushPromises()
    expect(action.remindAfterDays).toBeUndefined()
  })

  it('applies the 25-day default only when first choosing AI group reply', async () => {
    const action = reactive({ id: 102, type: 'send_text', value: '', aiPrompt: '' } as TaskActionItem)
    const wrapper = mount(TaskActionStepCard, {
      props: {
        action, index: 0, total: 1, allowCustomPlugin: true,
        availablePlugins: [], pluginInfo: null,
      },
      global: { plugins: [i18n], stubs: { CustomSelect: true, TaskGroupReplyConfig: true } },
    })
    wrapper.getComponent(CustomSelect).vm.$emit('update:modelValue', 'ai_group_reply')
    await flushPromises()
    expect(action.remindAfterDays).toBe(25)
  })

  it.each([
    [{ has_config: false }, 'groupAiUnconfigured'],
    [{ has_config: true, api_key_decrypt_failed: true }, 'groupKeyDecryptFailed'],
  ] as const)('hides preview button and differentiates unavailable AI state %o', async (aiState, key) => {
    vi.mocked(request).mockReset().mockResolvedValueOnce({}).mockResolvedValueOnce(aiState)
    const { wrapper } = render(false)
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t(`taskForm.${key}`))
    expect(wrapper.findAll('button').some(btn => btn.text().includes(i18n.global.t('taskForm.groupPreview')))).toBe(false)
    wrapper.unmount()
  })

  it('validates reminder days inline and shows order/multi-target warnings', async () => {
    const action = reactive(parseActions([{ action: 12, ...params }])[0])
    const wrapper = mount(TaskGroupReplyConfig, {
      props: {
        action, account: 'alice', chatId: -42, chatName: 'Tech Group',
        hasPrecedingMessageAction: true, multiTargetBlocked: true,
      },
      global: { plugins: [i18n], stubs: { RouterLink: true } },
    })
    await flushPromises()
    expect(wrapper.text()).toContain('Tech Group (-42)')
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupOrderWarning'))
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupSingleTarget'))
    const daysInput = wrapper.get('input[type="number"]')
    await daysInput.setValue('0')
    expect(daysInput.attributes('aria-invalid')).toBe('true')
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupDaysInvalid'))
    await daysInput.setValue('15')
    expect(daysInput.attributes('aria-invalid')).toBe('false')
    wrapper.unmount()
  })

  it('groups AI group reply under AI Reply and hides macros and reply rules in advanced drawer', async () => {
    const action = reactive({ id: 103, type: 'ai_group_reply', value: '', aiPrompt: '' } as TaskActionItem)
    const wrapper = mount(TaskActionStepCard, {
      props: {
        action, index: 0, total: 1, allowCustomPlugin: true,
        availablePlugins: [], pluginInfo: null,
      },
      global: { plugins: [i18n], stubs: { CustomSelect: true, TaskGroupReplyConfig: true } },
    })
    const opts = wrapper.getComponent(CustomSelect).props('options') as Array<{ value: string; group?: boolean; indent?: boolean }>
    const groupIdx = opts.findIndex(o => o.value === '_ai_reply')
    const replyIdx = opts.findIndex(o => o.value === 'ai_group_reply')
    const poetryIdx = opts.findIndex(o => o.value === 'poetry_reply')
    expect(groupIdx).toBeGreaterThan(-1)
    expect(opts[groupIdx].group).toBe(true)
    expect(replyIdx).toBe(groupIdx + 1)
    expect(opts[replyIdx].indent).toBe(true)
    expect(poetryIdx).toBe(replyIdx + 1)
    expect(opts[poetryIdx].indent).toBe(true)

    await wrapper.findAll('button').find(btn => btn.attributes('title')?.includes('高级'))!.trigger('click')
    expect(wrapper.text()).not.toContain('{{ date }}')
    expect(wrapper.text()).not.toContain(i18n.global.t('taskForm.waitForReply'))
    wrapper.unmount()
  })

  it('binds consent to effective_reply_ai and renders dedicated reply error states', async () => {
    const dedicated = {
      has_config: true,
      provider: 'openai',
      model: 'vision-model',
      endpoint_fingerprint: 'primary-fp',
      effective_reply_ai: {
        source: 'reply',
        has_config: true,
        provider: 'anthropic',
        model: 'claude-reply',
        base_url: 'https://reply.example/v1',
        endpoint_fingerprint: 'reply-fp',
      },
    }
    vi.mocked(request).mockReset().mockResolvedValueOnce({}).mockResolvedValueOnce(dedicated)
    const { wrapper, action } = render(false)
    await flushPromises()
    expect(wrapper.text()).toContain(i18n.global.t('taskForm.groupSourceReply'))
    expect(wrapper.text()).toContain('https://reply.example/v1')
    expect(wrapper.text()).toContain('anthropic / claude-reply')
    await wrapper.get('input[type=checkbox]').setValue(true)
    expect(action.confirmedProvider).toBe('anthropic')
    expect(action.confirmedModel).toBe('claude-reply')
    expect(action.confirmedEndpointFingerprint).toBe('reply-fp')
    wrapper.unmount()

    vi.mocked(request).mockReset().mockResolvedValueOnce({}).mockResolvedValueOnce({
      has_config: true,
      provider: 'openai',
      model: 'vision-model',
      endpoint_fingerprint: 'primary-fp',
      effective_reply_ai: {
        source: 'reply',
        has_config: false,
        api_key_decrypt_failed: true,
        error_code: 'AI_KEY_DECRYPT_FAILED',
      },
    })
    const broken = render(false)
    await flushPromises()
    expect(broken.wrapper.text()).toContain(i18n.global.t('taskForm.groupReplyAiDecryptFailed'))
    expect(broken.wrapper.findAll('button').some(btn => btn.text().includes(i18n.global.t('taskForm.groupPreview')))).toBe(false)
    broken.wrapper.unmount()
  })
})
