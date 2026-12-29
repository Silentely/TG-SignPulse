import { describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import { buildTaskMetadataPatch, buildTargetFlowPatch } from '../lib/task-form-payload'
import type { SignTask } from '../lib/api'
import type { FlowStep, TaskActionItem } from '../lib/types'
import { buildJoinChatFlowGraph } from '../lib/task-join-chat-flow'
import TaskForm from '../components/tasks/TaskForm.vue'
import EditTaskModal from '../components/tasks/EditTaskModal.vue'

const ai = { has_config: true, provider: 'openai', model: 'current', endpoint_fingerprint: 'fp' }
const getAIConfig = vi.hoisted(() => vi.fn())
vi.mock('../lib/api/settings', () => ({ getAIConfig }))

const api = vi.hoisted(() => ({
  listAccounts: vi.fn(async () => ({ accounts: [{ name: 'a' }] })),
  getAccountChats: vi.fn(async () => []),
  searchAccountChats: vi.fn(async () => []),
  updateSignTask: vi.fn(async (..._args: unknown[]) => ({})),
}))
vi.mock('../lib/api', () => api)
vi.mock('../lib/api/core', () => ({ getAuthToken: () => 'token' }))
vi.mock('../composables/useI18n', () => ({ useI18n: () => ({ t: (key: string) => key }) }))
vi.mock('../composables/useToast', () => ({ useToast: () => ({ error: vi.fn(), show: vi.fn() }) }))

const original = {
  name: 'daily', account_name: 'a', account_names: ['a'], revision: 'rev1',
  sign_at: '09:00', random_seconds: 12, sign_interval: 5, enabled: true, tags: ['old'],
  chats: [
    { chat_id: 1, name: 'one', action_interval: 7, actions: [{ action: 1, text: 'one', extension: 1 }], custom: { keep: true } },
    { chat_id: 2, name: 'two', action_interval: 19, steps: [{ id: 'entry', type: 'send_message' }], initial_step_id: 'entry', flow_graph: { version: 1, nodes: [] }, extra: 'keep' },
  ],
} as unknown as SignTask

const BasicSectionStub = defineComponent({
  name: 'TaskFormBasicSection',
  props: { selectedAccounts: { type: Array, default: () => [] } },
  emits: ['update:selectedAccounts', 'update:scheduleMode'],
  setup(props, { emit, expose }) {
    expose({ validate: () => true, syncTagsFromInput: () => undefined })
    const removeAccountB = () => {
      emit('update:selectedAccounts', props.selectedAccounts.filter(account => account !== 'b'))
    }
    return { removeAccountB }
  },
  template: '<button data-testid="remove-account-b" @click="removeAccountB">Remove B</button>',
})

const TargetSectionStub = defineComponent({
  name: 'TaskFormTargetSection',
  props: {
    startActionMode: String,
    targetChats: { type: Array, default: () => [] },
    activeChatIndex: Number,
  },
  emits: ['add-target', 'apply-start-command', 'confirm-target', 'select-chat', 'update:selectedAccount', 'update:createMode'],
  template: `
    <div>
      <span data-testid="start-action-mode">{{ startActionMode }}</span>
      <button data-testid="add-target" @click="$emit('add-target')">Add target</button>
      <button data-testid="apply-start" @click="$emit('apply-start-command', '/start REF-xxx')">Apply</button>
      <button data-testid="split-targets" @click="$emit('update:createMode', 'split')">Split</button>
      <button data-testid="set-thread" @click="$emit('update:messageThreadId', '7')">Set thread</button>
    </div>
  `,
})

const ActionsSectionStub = defineComponent({
  name: 'TaskFormActionsSection',
  props: { actions: { type: Array, required: true } },
  emits: ['remove'],
  template: `
    <div>
      <input v-for="(action, index) in actions" :key="action.id" :data-testid="'action-' + index" v-model="action.value" />
      <button data-testid="remove-action" @click="$emit('remove', 0)">Remove action</button>
      <button data-testid="make-non-text" @click="actions[0].type = 'click_text_button'">Make non-text</button>
    </div>
  `,
})

const taskFormStubs = {
  TaskFormBasicSection: BasicSectionStub,
  TaskFormTargetSection: TargetSectionStub,
  TaskFormActionsSection: ActionsSectionStub,
  TaskFormAdvancedSection: true,
  TaskScheduleFields: true,
  CustomSelect: true,
  MultiSelect: true,
}

const mountNewTaskForm = async () => {
  api.listAccounts.mockResolvedValueOnce({ accounts: [{ name: 'a' }, { name: 'b' }] })
  const wrapper = mount(TaskForm, { global: { stubs: taskFormStubs } })
  await flushPromises()
  return wrapper
}

describe('AI group reply submit validation', () => {
  const confirmed = {
    type: 'ai_group_reply', confirmedProvider: ai.provider, confirmedModel: ai.model,
    confirmedEndpointFingerprint: ai.endpoint_fingerprint, confirmedChatId: -42,
  }

  async function setupReply() {
    const wrapper = await mountNewTaskForm()
    const targets = wrapper.findComponent(TargetSectionStub)
    targets.vm.$emit('select-chat', { id: -42, title: 'Group', type: 'group' })
    const action = wrapper.findComponent(ActionsSectionStub).props('actions')[0] as TaskActionItem
    Object.assign(action, confirmed)
    return { wrapper, targets, action }
  }

  it('checks the current provider, model, endpoint and target before saving', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const { wrapper, targets, action } = await setupReply()
    for (const key of ['confirmedProvider', 'confirmedModel', 'confirmedEndpointFingerprint'] as const) {
      action[key] = 'old'
      expect(wrapper.vm.validateForSubmit()).toBe(false)
      action[key] = confirmed[key]
      expect(wrapper.vm.validateForSubmit()).toBe(true)
    }
    targets.vm.$emit('select-chat', { id: -43, title: 'Other', type: 'group' })
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    wrapper.unmount()
  })

  it('fails closed during loading and after a configuration error', async () => {
    let reject!: () => void
    getAIConfig.mockReturnValueOnce(new Promise((_, fail) => { reject = () => fail(new Error('offline')) }))
    const { wrapper } = await setupReply()
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    reject()
    await flushPromises()
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    wrapper.unmount()
  })

  it.each([{ ...ai, has_config: false }, { ...ai, api_key_decrypt_failed: true }])('rejects unavailable AI %o', async config => {
    getAIConfig.mockResolvedValueOnce(config)
    const { wrapper } = await setupReply()
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    wrapper.unmount()
  })

  it('checks each saved group against its own confirmation when editing', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const chats = [1, 2].map(chat_id => ({
      chat_id, name: String(chat_id), action_interval: 1, actions: [{ action: 12, confirmed_provider: ai.provider,
        confirmed_model: ai.model, confirmed_endpoint_fingerprint: ai.endpoint_fingerprint, confirmed_chat_id: chat_id }],
    }))
    const wrapper = mount(TaskForm, {
      props: { initialTask: { ...original, chats }, lockTaskName: true },
      global: { stubs: taskFormStubs },
    })
    await flushPromises()
    expect(wrapper.vm.validateForSubmit()).toBe(true)
    wrapper.findComponent(TargetSectionStub).vm.$emit('update:activeChatIndex', 1)
    await flushPromises()
    const action = wrapper.findComponent(ActionsSectionStub).props('actions')[0] as TaskActionItem
    action.confirmedChatId = 1
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    wrapper.unmount()
  })

  it('rejects group replies retained when switching to listener continuation', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const { wrapper } = await setupReply()
    const flow = wrapper.getComponent({ name: 'TaskFormFlowSection' })
    flow.vm.$emit('patch-listener', { pushChannel: 'continue' })
    wrapper.getComponent(BasicSectionStub).vm.$emit('update:scheduleMode', 'listen')
    await flushPromises()
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    expect(wrapper.vm.validationSection).toBe('task-section-flow')
    wrapper.unmount()
  })

  it('rejects shared consent in split mode', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const { wrapper, targets } = await setupReply()
    expect(wrapper.vm.validateForSubmit()).toBe(true)
    await wrapper.get('[data-testid="add-target"]').trigger('click')
    targets.vm.$emit('select-chat', { id: -43, title: 'Other', type: 'group' })
    await wrapper.get('[data-testid="split-targets"]').trigger('click')
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    expect(wrapper.vm.validationSection).toBe('task-section-target')
    wrapper.unmount()
  })

  it('lets a newly added target confirm its own AI group reply when editing', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const task = {
      ...original,
      chats: [{
        chat_id: -42,
        name: 'A',
        action_interval: 1,
        actions: [{
          action: 12, reply_requirement: '简短', remind_after_days: 25,
          confirmed_provider: ai.provider, confirmed_model: ai.model,
          confirmed_endpoint_fingerprint: ai.endpoint_fingerprint, confirmed_chat_id: -42,
        }],
      }],
    }
    const wrapper = mount(TaskForm, {
      props: { initialTask: task, lockTaskName: true },
      global: { stubs: taskFormStubs },
    })
    await flushPromises()
    expect(wrapper.vm.validateForSubmit()).toBe(true)

    await wrapper.get('[data-testid="add-target"]').trigger('click')
    const targets = wrapper.findComponent(TargetSectionStub)
    let action = wrapper.findComponent(ActionsSectionStub).props('actions')[0] as TaskActionItem
    expect(action.type).toBe('ai_group_reply')
    expect(action.confirmedChatId).toBeUndefined()

    targets.vm.$emit('select-chat', { id: -43, title: 'B', type: 'group' })
    await flushPromises()
    action = wrapper.findComponent(ActionsSectionStub).props('actions')[0] as TaskActionItem
    Object.assign(action, {
      confirmedProvider: ai.provider, confirmedModel: ai.model,
      confirmedEndpointFingerprint: ai.endpoint_fingerprint, confirmedChatId: -43,
    })
    expect(wrapper.vm.validateForSubmit()).toBe(true)

    // 切回原目标后再保存，新增目标仍应保留自身的动作与独立确认。
    targets.vm.$emit('update:activeChatIndex', 0)
    await flushPromises()
    const patch = wrapper.vm.buildUpdatePatch()
    const added = patch.chats?.find((chat) => chat.chat_id === -43)
    expect(added?.actions?.[0]).toMatchObject({ action: 12, confirmed_chat_id: -43 })
    wrapper.unmount()
  })

  it('ignores an empty new target draft when building the update patch', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const task = {
      ...original,
      chats: [{
        chat_id: -42, name: 'A', action_interval: 1,
        actions: [{ action: 1, text: '/checkin' }],
      }],
    }
    const wrapper = mount(TaskForm, {
      props: { initialTask: task, lockTaskName: true },
      global: { stubs: taskFormStubs },
    })
    await flushPromises()
    await wrapper.get('[data-testid="add-target"]').trigger('click')
    await flushPromises()
    const chats = wrapper.vm.buildUpdatePatch().chats
    // 空草稿应被忽略：要么不产生 chats 补丁，要么补丁里不能出现 null。
    expect(chats?.some((chat) => chat == null) ?? false).toBe(false)
    wrapper.unmount()
  })

  it('validates AI group reply nodes inside a preserved flow_graph', async () => {
    const graph = (fingerprint: string) => ({
      version: 1,
      entry_node_id: 'step_0',
      nodes: {
        step_0: {
          node_type: 'action',
          action_type: 'AI_GROUP_REPLY',
          params: {
            reply_requirement: '简短',
            remind_after_days: 25,
            confirmed_provider: ai.provider,
            confirmed_model: ai.model,
            confirmed_endpoint_fingerprint: fingerprint,
            confirmed_chat_id: -42,
          },
          next_node_id: 'COMPLETE',
        },
      },
    })
    const mountWith = async (fingerprint: string) => {
      getAIConfig.mockResolvedValueOnce(ai)
      const wrapper = mount(TaskForm, {
        props: {
          initialTask: {
            ...original,
            chats: [{ chat_id: -42, name: 'Group', action_interval: 1, flow_graph: graph(fingerprint) }],
          },
          lockTaskName: true,
        },
        global: { stubs: taskFormStubs },
      })
      await flushPromises()
      return wrapper
    }
    let wrapper = await mountWith('stale-fingerprint')
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    wrapper.unmount()
    wrapper = await mountWith(ai.endpoint_fingerprint)
    expect(wrapper.vm.validateForSubmit()).toBe(true)
    wrapper.unmount()
  })

  it('rejects AI group replies on targets with a topic thread', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const wrapper = mount(TaskForm, {
      props: {
        initialTask: {
          ...original,
          chats: [{
            chat_id: -42,
            name: 'Topic',
            action_interval: 1,
            message_thread_id: 7,
            actions: [{
              action: 12, reply_requirement: '简短', remind_after_days: 25,
              confirmed_provider: ai.provider, confirmed_model: ai.model,
              confirmed_endpoint_fingerprint: ai.endpoint_fingerprint, confirmed_chat_id: -42,
            }],
          }],
        },
        lockTaskName: true,
      },
      global: { stubs: taskFormStubs },
    })
    await flushPromises()
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    wrapper.unmount()
  })

  it('rejects AI group replies on a new task whose target has a topic thread', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const { wrapper, targets } = await setupReply()
    targets.vm.$emit('update:messageThreadId', '7')
    await flushPromises()
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    wrapper.unmount()
  })

  it('disables linear debug when the draft contains AI group reply', async () => {
    getAIConfig.mockResolvedValueOnce(ai)
    const wrapper = await mountNewTaskForm()
    const actions = wrapper.findComponent(ActionsSectionStub).props('actions') as TaskActionItem[]
    actions[0].type = 'ai_group_reply'
    await flushPromises()
    const debug = wrapper.findAll('button').find(button => button.text() === 'taskDebug.title')!
    expect(debug.attributes('disabled')).toBeDefined()
    wrapper.unmount()
  })
})

describe('direct target start commands in new multi-target forms', () => {
  it('replaces an existing send-text action for every target in the shared action sequence', async () => {
    const wrapper = await mountNewTaskForm()
    await wrapper.get('[data-testid="action-0"]').setValue('/daily-checkin')
    await wrapper.get('[data-testid="add-target"]').trigger('click')
    expect(wrapper.get('[data-testid="start-action-mode"]').text()).toBe('replace')
    await wrapper.get('[data-testid="apply-start"]').trigger('click')
    expect(wrapper.get('[data-testid="action-0"]').element).toHaveProperty('value', '/start REF-xxx')
    wrapper.unmount()
  })

  it('fills an empty send-text action when multiple targets share the action sequence', async () => {
    const wrapper = await mountNewTaskForm()
    await wrapper.get('[data-testid="add-target"]').trigger('click')
    expect(wrapper.get('[data-testid="start-action-mode"]').text()).toBe('fill')
    await wrapper.get('[data-testid="apply-start"]').trigger('click')
    expect(wrapper.get('[data-testid="action-0"]').element).toHaveProperty('value', '/start REF-xxx')
    wrapper.unmount()
  })

  it.each([
    ['an empty sequence', 'remove-action', 0],
    ['a sequence without text actions', 'make-non-text', 1],
  ])('adds a send-text action to %s in split mode', async (_scenario, setupControl, index) => {
    const wrapper = await mountNewTaskForm()
    await wrapper.get('[data-testid="split-targets"]').trigger('click')
    expect(wrapper.vm.createMode).toBe('split')
    await wrapper.get(`[data-testid="${setupControl}"]`).trigger('click')
    await wrapper.get('[data-testid="add-target"]').trigger('click')
    expect(wrapper.get('[data-testid="start-action-mode"]').text()).toBe('add')
    await wrapper.get('[data-testid="apply-start"]').trigger('click')
    expect(wrapper.findAll('[data-testid^="action-"]')).toHaveLength(index + 1)
    expect(wrapper.get(`[data-testid="action-${index}"]`).element).toHaveProperty('value', '/start REF-xxx')
    wrapper.unmount()
  })
})

describe('任务编辑器测试运行入口', () => {
  it.each([
    [{}, undefined, false],
    [{ run_if: { variable: 'allowed' } }, undefined, true],
    [{ next_step_id: 'COMPLETE' }, undefined, true],
    [{}, 'join', true],
  ] as const)('只为线性动作及配套的回复等待开放测试运行 %#', async (patch, initial, disabled) => {
    const steps: FlowStep[] = [
      { step_id: 'send', action_type: 'SEND_TEXT', next_step_id: 'wait', params: { text: '/start' }, ...patch },
      { step_id: 'wait', node_type: 'wait_event', next_step_id: 'join', action_node_id: 'send' },
      { step_id: 'join', action_type: 'JOIN_CHAT', next_step_id: 'COMPLETE', params: { chat: '@Group' } },
    ]
    const wrapper = mount(TaskForm, {
      props: { initialTask: {
        ...original, chats: [{ chat_id: 1, name: 'Bot', action_interval: 0, steps, initial_step_id: initial }],
      }, lockTaskName: true },
      global: { stubs: { ...taskFormStubs, TaskDebugPanel: true } },
    })
    await flushPromises()
    const entry = wrapper.findAll('button').find(button => button.text() === 'taskDebug.title')!
    expect(entry.attributes('disabled') !== undefined).toBe(disabled)
    if (!disabled) {
      await entry.trigger('click')
      expect(wrapper.find('task-debug-panel-stub').exists()).toBe(true)
    }
    wrapper.unmount()
  })

  it('调试保存时阻止外层编辑弹窗关闭与提交', async () => {
    const form = defineComponent({
      emits: ['debug-saving'],
      template: `<button data-testid="begin-debug-save" @click="$emit('debug-saving', true)">Save debug flow</button>`,
    })
    const modal = defineComponent({
      props: { busy: Boolean },
      emits: ['close', 'shortcut-submit'],
      template: '<div><slot /><slot name="footer" /></div>',
    })
    const wrapper = mount(EditTaskModal, {
      props: { isOpen: true, task: original },
      global: { stubs: { TaskForm: form, Modal: modal } },
    })
    await wrapper.get('[data-testid="begin-debug-save"]').trigger('click')
    expect(wrapper.getComponent(modal).props('busy')).toBe(true)
    expect(wrapper.get('button.ui-btn-primary').attributes('disabled')).toBeDefined()
    wrapper.getComponent(modal).vm.$emit('close')
    wrapper.getComponent(modal).vm.$emit('shortcut-submit')
    await flushPromises()
    expect(wrapper.emitted('close')).toBeUndefined()
    expect(api.updateSignTask).not.toHaveBeenCalled()
    wrapper.unmount()
  })
})

describe('lossless task updates', () => {
  it('only masks metadata that changed, preserving raw per-target configurations', () => {
    const before = structuredClone(original)
    const patch = buildTaskMetadataPatch(original, { tags: ['new'], chats: [], random_seconds: 0 })
    expect(patch).toEqual({ revision: 'rev1', field_mask: ['tags'], tags: ['new'] })
    expect(original).toEqual(before)
  })

  it('emits explicit nulls when clearing a task chain field', () => {
    const chained = { ...original, next_task_on_success: 'later', next_task_delay_seconds: 10 } as SignTask
    const patch = buildTaskMetadataPatch(
      chained,
      { next_task_on_success: null, next_task_delay_seconds: null },
      { next_task_on_success: 'later', next_task_delay_seconds: 10 },
    )
    expect(patch).toEqual({
      revision: 'rev1',
      field_mask: ['next_task_on_success', 'next_task_delay_seconds'],
      next_task_on_success: null,
      next_task_delay_seconds: null,
    })
  })

  it('updates only the explicitly edited target and retains its unknown fields and interval', () => {
    const patch = buildTargetFlowPatch(original, '1:', { actions: [{ action: 1, text: 'changed' }] })!
    expect(patch.field_mask).toEqual(['chats'])
    expect(patch.chats![1]).toEqual(original.chats[1])
    expect(patch.chats![0]).toEqual({ ...original.chats[0], actions: [{ action: 1, text: 'changed' }] })
    expect(buildTargetFlowPatch(original, 'missing:', { actions: [] })).toBeNull()
  })

  it('initializes the form without leaking normalized defaults or replacing advanced targets', async () => {
    const wrapper = mount(TaskForm, {
      props: { initialTask: original, lockTaskName: true },
      global: { stubs: { CustomSelect: true, MultiSelect: true, TaskFormTargetSection: true, TaskFormListenSection: true, TaskFormActionsSection: true } },
    })
    await flushPromises()
    expect(wrapper.vm.buildMetadataPatch()).toEqual({ revision: 'rev1', field_mask: [] })
    expect(wrapper.vm.buildUpdatePatch()).toEqual({ revision: 'rev1', field_mask: [] })
    wrapper.unmount()
  })

  it('round-trips a resolved shared target and writes the start command only to its text action', async () => {
    api.listAccounts.mockResolvedValueOnce({ accounts: [{ name: 'a' }, { name: 'b' }] })
    const shared: SignTask = {
      ...original,
      account_names: ['a', 'b'],
      chats: [{
        chat_id: 123,
        name: 'Example',
        source_account: 'a',
        resolved_target: { username: 'ExampleBot' },
        action_interval: 1,
        actions: [{ action: 1, text: '/existing' }, { action: 3, text: 'Check in' }],
      }, original.chats[1]],
    }
    const wrapper = mount(TaskForm, {
      props: { initialTask: shared, lockTaskName: true },
      global: { stubs: { CustomSelect: true, MultiSelect: true, TaskFormTargetSection: true, TaskFormActionsSection: true } },
    })
    await flushPromises()
    expect(wrapper.vm.buildUpdatePatch().field_mask).toEqual([])

    const targets = wrapper.findComponent({ name: 'TaskFormTargetSection' })
    targets.vm.$emit('update:selectedAccount', 'b')
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    expect(wrapper.vm.validationSection).toBe('task-section-target')
    targets.vm.$emit('confirm-target', { id: 456, title: 'Second Bot', type: 'bot', username: 'SecondBot' })
    expect(wrapper.vm.buildUpdatePatch().chats?.[0]?.actions).toEqual(shared.chats[0]?.actions)
    targets.vm.$emit('apply-start-command', '/start REF-xxx')
    await flushPromises()

    const patch = wrapper.vm.buildUpdatePatch()
    expect(patch.chats?.[0]).toMatchObject({
      chat_id: 456,
      source_account: 'b',
      resolved_target: { username: 'SecondBot' },
      actions: [{ action: 1, text: '/start REF-xxx' }, { action: 3, text: 'Check in' }],
    })
    expect(patch.chats?.[1]).toEqual(original.chats[1])
    wrapper.unmount()
  })

  it('requires reconfirmation when any resolved target loses its source account', async () => {
    api.listAccounts.mockResolvedValueOnce({ accounts: [{ name: 'a' }, { name: 'b' }] })
    const shared: SignTask = {
      ...original,
      account_names: ['a', 'b'],
      chats: [
        { chat_id: 123, name: 'Bot A', source_account: 'a', resolved_target: { username: 'BotA' }, actions: [{ action: 1, text: '/start a' }] },
        { chat_id: 456, name: 'Bot B', source_account: 'b', resolved_target: { username: 'BotB' }, actions: [{ action: 1, text: '/start b' }] },
      ],
    } as unknown as SignTask
    const wrapper = mount(TaskForm, {
      props: { initialTask: shared, lockTaskName: true },
      global: { stubs: taskFormStubs },
    })
    await flushPromises()

    await wrapper.get('[data-testid="remove-account-b"]').trigger('click')
    await flushPromises()
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    expect(wrapper.vm.validationSection).toBe('task-section-target')
    await flushPromises()
    const targets = wrapper.findComponent(TargetSectionStub)
    expect(targets.props('activeChatIndex')).toBe(1)
    targets.vm.$emit('confirm-target', { id: 456, title: 'Bot B', type: 'bot', username: 'BotB' })
    expect(wrapper.vm.validateForSubmit()).toBe(true)
    expect(wrapper.vm.buildUpdatePatch().chats?.map(chat => chat.source_account)).toEqual(['a', 'a'])
    wrapper.unmount()
  })

  it('requires confirmation from the replacement source for a target chosen from the chat list', async () => {
    const wrapper = await mountNewTaskForm()
    const targets = wrapper.findComponent(TargetSectionStub)
    targets.vm.$emit('update:selectedAccount', 'b')
    targets.vm.$emit('select-chat', { id: 456, title: 'List chat', type: 'group' })
    expect(wrapper.vm.validateForSubmit()).toBe(true)

    await wrapper.get('[data-testid="remove-account-b"]').trigger('click')
    expect(wrapper.vm.validateForSubmit()).toBe(false)
    expect(wrapper.vm.validationSection).toBe('task-section-target')

    targets.vm.$emit('confirm-target', { id: 456, title: 'List chat', type: 'group' })
    expect(wrapper.vm.validateForSubmit()).toBe(true)
    expect(wrapper.vm.buildPayload().chats[0]).toMatchObject({ chat_id: 456, source_account: 'a' })
    wrapper.unmount()
  })

  it('validates the edit form before attempting a save', async () => {
    api.updateSignTask.mockClear()
    const validate = vi.fn(() => false)
    const form = defineComponent({
      setup(_, { expose }) { expose({ validateForSubmit: validate, buildUpdatePatch: () => ({}) }); return {} },
      template: '<div />',
    })
    const modal = defineComponent({ template: '<div><slot /><slot name="footer" /></div>' })
    const wrapper = mount(EditTaskModal, {
      props: { isOpen: true, task: original },
      global: { stubs: { TaskForm: form, Modal: modal } },
    })
    await wrapper.get('button.ui-btn-primary').trigger('click')
    expect(validate).toHaveBeenCalledOnce()
    expect(api.updateSignTask).not.toHaveBeenCalled()
    wrapper.unmount()
  })

  it('edits one target only after explicit opt-in and keeps the advanced target intact', async () => {
    const wrapper = mount(TaskForm, {
      props: { initialTask: original, lockTaskName: true },
      global: { stubs: { CustomSelect: true, MultiSelect: true, TaskFormTargetSection: true, TaskFormListenSection: true, TaskFormActionsSection: true } },
    })
    await flushPromises()
    expect(wrapper.findComponent({ name: 'TaskFormActionsSection' }).exists()).toBe(true)
    const section = wrapper.findComponent({ name: 'TaskFormActionsSection' })
    const actions = section.props('actions') as { value: string }[]
    actions[0]!.value = 'edited'
    await flushPromises()
    const patch = wrapper.vm.buildUpdatePatch()
    expect(patch.field_mask).toEqual(['chats'])
    expect(patch.chats![0]!.actions![0]!.text).toBe('edited')
    expect(patch.chats![0]!.action_interval).toBe(7)
    expect(patch.chats![1]).toEqual(original.chats[1])
    expect(wrapper.vm.buildFlowPatch('2:')).toBeNull()
    wrapper.unmount()
  })

  it('shows action editor for reply-confirmation steps that can be reconstructed', async () => {
    const replyTask = {
      ...original,
      chats: [{
        chat_id: 3,
        name: 'reply-bot',
        action_interval: 1,
        steps: [
          { step_id: 'step_0', node_type: 'action', action_type: 'SEND_TEXT', params: { text: '/checkin' }, next_step_id: 'step_0_wait' },
          { step_id: 'step_0_wait', node_type: 'wait_event', success_patterns: ['签到成功'], retry_keywords: ['稍后'], timeout_seconds: 90 },
        ],
      }],
    } as unknown as SignTask
    const wrapper = mount(TaskForm, {
      props: { initialTask: replyTask, lockTaskName: true },
      global: { stubs: { CustomSelect: true, MultiSelect: true, TaskFormTargetSection: true, TaskFormListenSection: true, TaskFormActionsSection: true } },
    })
    await flushPromises()
    expect(wrapper.findComponent({ name: 'TaskFormActionsSection' }).exists()).toBe(true)
    expect(wrapper.find('[data-testid="preserved-flow-summary"]').exists()).toBe(false)
    wrapper.unmount()
  })

  it.each(['2-4', '2e0-4e0', '+2_0- ٣e+1'])('preserves consecutive and trailing range delays for %s', async (range) => {
    const steps: FlowStep[] = [
      { step_id: 'start', node_type: 'action', action_type: 'SEND_TEXT', params: { text: '/start' }, next_step_id: 'delay1' },
      { step_id: 'delay1', node_type: 'delay', delay_seconds: '5-7', next_step_id: 'delay2' },
      { step_id: 'delay2', node_type: 'delay', delay_seconds: range, next_step_id: 'status' },
      { step_id: 'status', node_type: 'action', action_type: 'SEND_TEXT', params: { text: '/status' }, next_step_id: 'finish' },
      { step_id: 'finish', node_type: 'action', action_type: 'SEND_TEXT', params: { text: '/finish', delay: '1-2' }, next_step_id: 'tail' },
      { step_id: 'tail', node_type: 'delay', delay_seconds: range, next_step_id: 'COMPLETE' },
    ]
    const task = { ...original, chats: [{ chat_id: 1, name: 'bot', action_interval: 1, steps }] }
    const wrapper = mount(TaskForm, {
      props: { initialTask: task, lockTaskName: true },
      global: { stubs: taskFormStubs },
    })
    await flushPromises()
    expect(wrapper.findAll('[data-testid^="action-"]').map(input => (input.element as HTMLInputElement).value))
      .toEqual(['/start', '5-7', range, '/status', '1-2', '/finish', range])

    await wrapper.get('[data-testid="action-0"]').setValue('/restart')
    const saved = wrapper.vm.buildUpdatePatch().chats?.[0]
    expect(saved?.actions).toBeUndefined()
    expect(saved?.steps?.map(({ node_type, params, delay_seconds }) => ({ node_type, params, delay_seconds }))).toEqual([
      { node_type: 'action', params: { text: '/restart' } },
      { node_type: 'delay', delay_seconds: '5-7' },
      { node_type: 'delay', delay_seconds: range },
      { node_type: 'action', params: { text: '/status' } },
      { node_type: 'action', params: { text: '/finish', delay: '1-2' } },
      { node_type: 'delay', delay_seconds: range },
    ])
    const savedSteps = saved!.steps!
    expect(savedSteps.map(step => step.next_step_id))
      .toEqual([...savedSteps.slice(1).map(step => step.step_id), 'COMPLETE'])
    wrapper.unmount()
  })

  it('keeps reply timeouts and unsaved flow edits scoped to the active target', async () => {
    const replyTask: SignTask = {
      ...original,
      chats: [90, 30].map((timeout, index) => ({
        chat_id: index + 1,
        name: `bot-${index}`,
        action_interval: 1,
        steps: [
          { step_id: 'send', node_type: 'action', action_type: 'SEND_TEXT', params: { text: `/checkin_${index}` }, next_step_id: 'wait' },
          { step_id: 'wait', node_type: 'wait_event', timeout_seconds: timeout },
        ],
      })),
    }
    const wrapper = mount(TaskForm, {
      props: { initialTask: replyTask, lockTaskName: true },
      global: { stubs: { CustomSelect: true, MultiSelect: true, TaskFormTargetSection: true, TaskFormActionsSection: true } },
    })
    const targetSection = wrapper.findComponent({ name: 'TaskFormTargetSection' })
    const action = () => wrapper.findComponent({ name: 'TaskFormActionsSection' }).props('actions')[0]!
    const switchTarget = async (index: number) => {
      targetSection.vm.$emit('update:activeChatIndex', index)
      await flushPromises()
    }
    await flushPromises()
    expect(action()).toMatchObject({ value: '/checkin_0', reply_timeout_seconds: 90 })

    await switchTarget(1)
    expect(action()).toMatchObject({ value: '/checkin_1', reply_timeout_seconds: 30 })
    expect(wrapper.vm.isDirty).toBe(false)
    expect(wrapper.vm.buildUpdatePatch().field_mask).toEqual([])

    action().reply_timeout_seconds = 90
    await switchTarget(0)
    expect(action()).toMatchObject({ value: '/checkin_0', reply_timeout_seconds: 90 })
    expect(wrapper.vm.isDirty).toBe(true)
    await switchTarget(1)
    expect(action()).toMatchObject({ value: '/checkin_1', reply_timeout_seconds: 90 })
    const patch = wrapper.vm.buildUpdatePatch()
    expect(patch.chats?.[0]).toEqual(replyTask.chats[0])
    expect(patch.chats?.[1]?.steps?.[1]?.timeout_seconds).toBe(90)

    action().reply_timeout_seconds = 30
    await flushPromises()
    expect(wrapper.vm.isDirty).toBe(false)
    expect(wrapper.vm.buildUpdatePatch().field_mask).toEqual([])
    wrapper.unmount()
  })

  it('sends a notification-only mask from the edit modal without including flows', async () => {
    api.updateSignTask.mockClear()
    const form = defineComponent({
      setup(_, { expose }) {
        expose({ validateForSubmit: () => true, buildUpdatePatch: () => ({ revision: 'rev1', field_mask: [] }) })
        return {}
      },
      template: '<div />',
    })
    const modal = defineComponent({ template: '<div><slot name="header-extra" /><slot /><slot name="footer" /></div>' })
    const wrapper = mount(EditTaskModal, {
      props: { isOpen: true, task: original },
      global: { stubs: { TaskForm: form, Modal: modal } },
    })
    await wrapper.findAll('input[type="checkbox"]')[1]!.setValue(false)
    await wrapper.get('button.ui-btn-primary').trigger('click')
    expect(api.updateSignTask.mock.calls[0]?.[2]).toEqual({
      revision: 'rev1', field_mask: ['notify_on_success'], notify_on_success: false,
    })
    wrapper.unmount()
  })

  it('shows listen and action sections when editing an existing listen task with action 8', async () => {
    const listenTask = {
      ...original,
      execution_mode: 'listen',
      chats: [{
        chat_id: 100,
        name: 'listen-bot',
        action_interval: 5,
        actions: [
          {
            action: 8,
            keywords: ['签到', '打卡'],
            match_mode: 'contains',
            push_channel: 'continue',
            ignore_self: true,
            continue_actions: [
              { action: 1, text: '/sign', extension: 1 },
            ],
          },
        ],
      }],
    } as unknown as SignTask

    const wrapper = mount(TaskForm, {
      props: { initialTask: listenTask, lockTaskName: true },
      global: {
        stubs: {
          CustomSelect: true,
          MultiSelect: true,
          TaskFormTargetSection: true,
          TaskFormListenSection: true,
          TaskFormActionsSection: true,
        },
      },
    })
    await flushPromises()

    expect(wrapper.findComponent({ name: 'TaskFormListenSection' }).exists()).toBe(true)
    expect(wrapper.findComponent({ name: 'TaskFormActionsSection' }).exists()).toBe(true)
    expect(wrapper.find('[data-testid="preserved-flow-summary"]').exists()).toBe(false)

    const listenSection = wrapper.findComponent({ name: 'TaskFormListenSection' })
    expect(listenSection.props('keywords')).toBe('签到\n打卡')
    expect(listenSection.props('matchMode')).toBe('contains')
    expect(listenSection.props('pushChannel')).toBe('continue')

    const actionsSection = wrapper.findComponent({ name: 'TaskFormActionsSection' })
    const actions = actionsSection.props('actions') as { value: string }[]
    expect(actions).toHaveLength(1)
    expect(actions[0]!.value).toBe('/sign')

    expect(wrapper.vm.buildUpdatePatch()).toEqual({ revision: 'rev1', field_mask: [] })

    actions[0]!.value = '/checkin_now'
    await flushPromises()

    const patch = wrapper.vm.buildUpdatePatch()
    expect(patch.field_mask).toEqual(['chats'])
    expect(patch.chats).toHaveLength(1)
    expect(patch.chats![0]!.actions).toEqual([
      {
        action: 8,
        keywords: ['签到', '打卡'],
        match_mode: 'contains',
        push_channel: 'continue',
        ignore_self: true,
        continue_actions: [
          { action: 1, text: '/checkin_now' },
        ],
      },
    ])

    wrapper.unmount()
  })

  it('shows listen section without action section when editing bark push listen task', async () => {
    const barkListenTask = {
      ...original,
      execution_mode: 'listen',
      chats: [{
        chat_id: 200,
        name: 'bark-bot',
        actions: [
          {
            action: 8,
            keywords: ['重要通知'],
            match_mode: 'exact',
            push_channel: 'bark',
            bark_url: 'https://api.day.app/key/',
            ignore_self: true,
          },
        ],
      }],
    } as unknown as SignTask

    const wrapper = mount(TaskForm, {
      props: { initialTask: barkListenTask, lockTaskName: true },
      global: {
        stubs: {
          CustomSelect: true,
          MultiSelect: true,
          TaskFormTargetSection: true,
          TaskFormListenSection: true,
          TaskFormActionsSection: true,
        },
      },
    })
    await flushPromises()

    expect(wrapper.findComponent({ name: 'TaskFormListenSection' }).exists()).toBe(true)
    expect(wrapper.findComponent({ name: 'TaskFormActionsSection' }).exists()).toBe(false)
    expect(wrapper.find('[data-testid="preserved-flow-summary"]').exists()).toBe(false)

    wrapper.unmount()
  })
})

it('blocks invalid JOIN_CHAT drafts and saves the corrected action without changing other targets', async () => {
  const joinTask = {
    ...original,
    chats: [
      { chat_id: 1, name: 'one', actions: [{ action: 10, chat: '@group_name' }] },
      original.chats[1]!,
    ],
  } as SignTask
  const wrapper = mount(TaskForm, {
    props: { initialTask: joinTask, lockTaskName: true },
    global: { stubs: { CustomSelect: true, MultiSelect: true, TaskFormTargetSection: true, TaskFormListenSection: true, TaskFormActionsSection: true } },
  })
  await flushPromises()
  const actions = wrapper.getComponent({ name: 'TaskFormActionsSection' }).props('actions') as { value: string, dailyLimit?: number }[]
  actions[0]!.value = 'https://elsewhere.test/private'
  expect(wrapper.vm.validateForSubmit()).toBe(false)
  actions[0]!.value = 't.me/+example'
  actions[0]!.dailyLimit = 6
  expect(wrapper.vm.validateForSubmit()).toBe(false)
  actions[0]!.dailyLimit = 2
  expect(wrapper.vm.validateForSubmit()).toBe(true)
  const updated = wrapper.vm.buildUpdatePatch()
  expect(updated.chats?.[0]?.actions).toEqual([{ action: 10, chat: 't.me/+example', daily_limit: 2 }])
  expect(updated.chats?.[1]).toEqual(joinTask.chats[1])
  wrapper.unmount()
})

it('validates JOIN_CHAT in non-active targets before switching to listener mode', async () => {
  const joinTask = {
    ...original,
    chats: [
      { chat_id: 1, name: 'one', action_interval: 1, actions: [{ action: 1, text: '/checkin' }] },
      { chat_id: 2, name: 'two', action_interval: 1, actions: [{ action: 10, chat: '@group_name' }] },
    ],
  } as unknown as SignTask
  const wrapper = mount(TaskForm, {
    props: { initialTask: joinTask, lockTaskName: true },
    global: { stubs: { CustomSelect: true, MultiSelect: true, TaskFormTargetSection: true, TaskFormListenSection: true, TaskFormActionsSection: true } },
  })
  await flushPromises()
  expect(wrapper.vm.validateForSubmit()).toBe(true)

  wrapper.findComponent({ name: 'TaskFormBasicSection' }).vm.$emit('update:scheduleMode', 'listen')
  await flushPromises()
  expect(wrapper.vm.validateForSubmit()).toBe(false)
  expect(wrapper.vm.validationSection).toBe('task-section-flow')
  wrapper.unmount()
})

it('reopens generated automatic joins and saves edits without touching a hand-written graph', async () => {
  const auto: TaskActionItem = {
    id: 1, type: 'join_chat', value: '', aiPrompt: '',
    joinReply: { enabled: true, command: '/join', senderId: '456', source: 'linksAndButtons' },
  }
  const graph = buildJoinChatFlowGraph([auto])!
  const { actions: _actions, ...firstChat } = original.chats[0]
  const task: SignTask = { ...original, chats: [{ ...firstChat, flow_graph: graph }, original.chats[1]] }
  const wrapper = mount(TaskForm, {
    props: { initialTask: task, lockTaskName: true },
    global: { stubs: { CustomSelect: true, MultiSelect: true, TaskFormTargetSection: true, TaskFormListenSection: true, TaskFormActionsSection: true } },
  })
  await flushPromises()
  expect(wrapper.find('[data-testid="preserved-flow-summary"]').exists()).toBe(false)
  expect(wrapper.vm.buildUpdatePatch()).toEqual({ revision: 'rev1', field_mask: [] })
  const items = wrapper.getComponent({ name: 'TaskFormActionsSection' }).props('actions') as TaskActionItem[]
  expect(items[0].joinReply).toEqual(auto.joinReply)
  items[0].joinReply!.command = ''
  expect(wrapper.vm.validateForSubmit()).toBe(false)
  items[0].joinReply!.command = '/groups'
  expect(wrapper.vm.validateForSubmit()).toBe(true)
  expect(wrapper.vm.buildUpdatePatch().chats).toEqual([
    { ...firstChat, flow_graph: buildJoinChatFlowGraph(items) },
    original.chats[1],
  ])

  items[0].joinReply!.enabled = false
  items[0].value = '@manual_group'
  expect(wrapper.vm.buildUpdatePatch().chats).toEqual([
    { ...firstChat, actions: [{ action: 10, chat: '@manual_group' }] },
    original.chats[1],
  ])
  items[0].joinReply!.enabled = true
  items[0].joinReply!.command = '/join'
  expect(wrapper.vm.buildUpdatePatch()).toEqual({ revision: 'rev1', field_mask: [] })
  wrapper.unmount()
})
