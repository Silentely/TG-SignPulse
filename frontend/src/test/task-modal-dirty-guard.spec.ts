import { describe, expect, it, vi, beforeEach } from 'vitest'
import { defineComponent } from 'vue'
import { mount, flushPromises } from '@vue/test-utils'
import i18n from '../i18n'
import TaskForm from '../components/tasks/TaskForm.vue'
import AddTaskModal from '../components/tasks/AddTaskModal.vue'
import EditTaskModal from '../components/tasks/EditTaskModal.vue'
import CloneTaskModal from '../components/tasks/CloneTaskModal.vue'
import type { SignTask } from '../lib/api'

const confirmMock = vi.hoisted(() => vi.fn(async () => false))
const apiMock = vi.hoisted(() => ({
  listAccounts: vi.fn(async () => ({ accounts: [{ name: 'acc1' }] })),
  getAccountChats: vi.fn(async () => []),
  searchAccountChats: vi.fn(async () => ({ items: [], total: 0, limit: 50, offset: 0 })),
  createSignTask: vi.fn(async () => ({})),
  updateSignTask: vi.fn(async () => ({})),
}))

vi.mock('../lib/api', () => apiMock)
vi.mock('../lib/api/core', () => ({ getAuthToken: () => 'token' }))
vi.mock('../composables/useConfirm', () => ({
  useConfirm: () => ({
    confirm: confirmMock,
  }),
}))
vi.mock('../composables/useToast', () => ({
  useToast: () => ({
    success: vi.fn(),
    error: vi.fn(),
    warning: vi.fn(),
  }),
}))

const ModalStub = defineComponent({
  name: 'Modal',
  props: {
    isOpen: { type: Boolean, default: false },
    title: { type: String, default: '' },
  },
  emits: ['close'],
  template: `
    <div v-if="isOpen" data-testid="modal-stub">
      <button type="button" data-testid="modal-close-trigger" @click="$emit('close')">close</button>
      <slot name="header-extra" />
      <slot />
      <slot name="footer" />
    </div>
  `,
})

const sampleTask: SignTask = {
  name: 'daily_sign',
  account_name: 'acc1',
  account_names: ['acc1'],
  revision: 'rev1',
  sign_at: '08:00',
  random_seconds: 0,
  sign_interval: 1,
  enabled: true,
  notify_on_failure: true,
  notify_on_success: true,
  chats: [
    {
      chat_id: 1001,
      name: 'Sign Bot',
      action_interval: 1,
      actions: [{ action: 1, text: '/checkin' }],
    },
  ],
}

describe('任务表单未保存关闭防丢保护', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    confirmMock.mockResolvedValue(false)
  })

  it('TaskForm 初始化完成后为干净状态，编辑后变为脏状态且 markClean 可复位', async () => {
    const wrapper = mount(TaskForm, {
      global: {
        plugins: [i18n],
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

    expect(wrapper.vm.isDirty).toBe(false)

    await wrapper.get('#task-form-name').setValue('new_task_name')
    await flushPromises()

    expect(wrapper.vm.isDirty).toBe(true)
    const dirtyEvents = wrapper.emitted('dirty-change')
    expect(dirtyEvents).toBeTruthy()
    expect(dirtyEvents![dirtyEvents!.length - 1]).toEqual([true])

    wrapper.vm.markClean()
    await flushPromises()
    expect(wrapper.vm.isDirty).toBe(false)
    wrapper.unmount()
  })

  it('AddTaskModal 未修改时直接关闭，修改后触发关闭二次确认（取消停留，确认关闭）', async () => {
    const wrapper = mount(AddTaskModal, {
      props: { isOpen: true },
      global: {
        plugins: [i18n],
        stubs: {
          Modal: ModalStub,
          CustomSelect: true,
          MultiSelect: true,
          TaskFormTargetSection: true,
          TaskFormListenSection: true,
          TaskFormActionsSection: true,
        },
      },
    })
    await flushPromises()

    // 干净状态直接关闭
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).not.toHaveBeenCalled()
    expect(wrapper.emitted('close')).toHaveLength(1)

    // 修改任务名后变为脏状态：取消确认 -> 拦截关闭
    await wrapper.get('#task-form-name').setValue('unsaved_task')
    await flushPromises()

    confirmMock.mockResolvedValueOnce(false)
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('close')).toHaveLength(1)

    // 再次尝试关闭并点击确认 -> 允许关闭
    confirmMock.mockResolvedValueOnce(true)
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledTimes(2)
    expect(wrapper.emitted('close')).toHaveLength(2)
    wrapper.unmount()
  })

  it('EditTaskModal 在表单修改后拦截关闭，取消时留在表单，确认后关闭', async () => {
    const wrapper = mount(EditTaskModal, {
      props: { isOpen: true, task: sampleTask },
      global: {
        plugins: [i18n],
        stubs: {
          Modal: ModalStub,
          CustomSelect: true,
          MultiSelect: true,
          TaskFormTargetSection: true,
          TaskFormListenSection: true,
          TaskFormActionsSection: true,
        },
      },
    })
    await flushPromises()

    // 未修改直接关闭
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).not.toHaveBeenCalled()
    expect(wrapper.emitted('close')).toHaveLength(1)

    // 修改时间字段触发脏状态
    await wrapper.get('#task-form-time-range').setValue('09:30')
    await flushPromises()

    confirmMock.mockResolvedValueOnce(false)
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('close')).toHaveLength(1)

    confirmMock.mockResolvedValueOnce(true)
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledTimes(2)
    expect(wrapper.emitted('close')).toHaveLength(2)
    wrapper.unmount()
  })

  it('CloneTaskModal 在名称被编辑后拦截关闭，未编辑时直接关闭', async () => {
    const wrapper = mount(CloneTaskModal, {
      props: { isOpen: true, sourceName: 'daily_sign' },
      global: {
        plugins: [i18n],
        stubs: { Modal: ModalStub },
      },
    })
    await flushPromises()

    // 初始名称未改 -> 直接关闭
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).not.toHaveBeenCalled()
    expect(wrapper.emitted('close')).toHaveLength(1)

    // 编辑克隆名称 -> 拦截关闭
    await wrapper.get('#clone-task-name').setValue('daily_sign_v2')
    await flushPromises()

    confirmMock.mockResolvedValueOnce(false)
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('close')).toHaveLength(1)

    confirmMock.mockResolvedValueOnce(true)
    await wrapper.get('[data-testid="modal-close-trigger"]').trigger('click')
    await flushPromises()
    expect(confirmMock).toHaveBeenCalledTimes(2)
    expect(wrapper.emitted('close')).toHaveLength(2)
    wrapper.unmount()
  })
})
