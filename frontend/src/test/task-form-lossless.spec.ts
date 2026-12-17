import { describe, expect, it, vi } from 'vitest'
import { defineComponent } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import { buildTaskMetadataPatch, buildTargetFlowPatch } from '../lib/task-form-payload'
import type { SignTask } from '../lib/api'
import type { TaskActionItem } from '../lib/types'
import { buildJoinChatFlowGraph } from '../lib/task-join-chat-flow'
import TaskForm from '../components/tasks/TaskForm.vue'
import EditTaskModal from '../components/tasks/EditTaskModal.vue'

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
