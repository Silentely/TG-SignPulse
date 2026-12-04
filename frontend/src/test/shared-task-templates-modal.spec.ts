import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import SharedTaskTemplatesModal from '../components/tasks/SharedTaskTemplatesModal.vue'
import i18n from '../i18n'
import {
  duplicateTaskTemplate,
  listTaskTemplates,
  listTemplateTaskReferences,
  updateTaskTemplate,
} from '../lib/api/task-templates'

vi.mock('../lib/api/task-templates')

const source = {
  id: 'original',
  name: '每日签到',
  description: '',
  fields: { sign_at: '09:00' },
  created_at: '',
  updated_at: '',
}

enableAutoUnmount(afterEach)

function mountModal() {
  return mount(SharedTaskTemplatesModal, {
    props: { isOpen: true },
    global: { plugins: [i18n], stubs: { Teleport: true } },
  })
}

describe('共享任务模板', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.mocked(listTaskTemplates).mockResolvedValue([source])
  })

  it('引用清单加载后才展示编辑表单，并显示关联任务与账号', async () => {
    let resolveReferences!: (references: Awaited<ReturnType<typeof listTemplateTaskReferences>>) => void
    vi.mocked(listTemplateTaskReferences).mockReturnValue(new Promise((resolve) => {
      resolveReferences = resolve
    }))
    const wrapper = mountModal()
    await flushPromises()

    await wrapper.get('[aria-label="编辑 每日签到"]').trigger('click')
    expect(wrapper.find('#shared-template-name').exists()).toBe(false)

    resolveReferences([{ name: '早间签到', account_name: 'acc1', account_names: [], enabled: false }])
    await flushPromises()
    expect(wrapper.text()).toContain('影响 1 个任务')
    expect(wrapper.text()).toContain('早间签到')
    expect(wrapper.text()).toContain('acc1')
    expect(wrapper.get<HTMLInputElement>('#shared-template-name').element.value).toBe('每日签到')
  })

  it('引用加载失败后可以重试，失败时不显示零引用或编辑表单', async () => {
    vi.mocked(listTemplateTaskReferences)
      .mockRejectedValueOnce(new Error('offline'))
      .mockResolvedValueOnce([])
    const wrapper = mountModal()
    await flushPromises()

    await wrapper.get('[aria-label="编辑 每日签到"]').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toContain('无法加载引用任务')
    expect(wrapper.text()).not.toContain('影响 0 个任务')
    expect(wrapper.find('#shared-template-name').exists()).toBe(false)

    await wrapper.get('[role="alert"] button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('影响 0 个任务')
    expect(wrapper.find('#shared-template-name').exists()).toBe(true)
  })

  it('复制后打开零引用的副本编辑表单', async () => {
    vi.mocked(duplicateTaskTemplate).mockResolvedValue({ ...source, id: 'copy', name: '每日签到_copy' })
    vi.mocked(listTemplateTaskReferences).mockImplementation(async (id) => {
      if (id === 'copy') return []
      throw new Error('应查询副本的引用')
    })
    const wrapper = mountModal()
    await flushPromises()

    await wrapper.get('[aria-label="复制 每日签到"]').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('影响 0 个任务')
    expect(wrapper.get<HTMLInputElement>('#shared-template-name').element.value).toBe('每日签到_copy')
  })

  it('保存公共配置后显示任务同步警告', async () => {
    vi.mocked(listTemplateTaskReferences).mockResolvedValue([])
    vi.mocked(updateTaskTemplate).mockResolvedValue({
      template: { ...source, fields: { sign_at: '10:00' } },
      warnings: ['任务同步失败'],
    })
    const wrapper = mountModal()
    await flushPromises()

    await wrapper.get('[aria-label="编辑 每日签到"]').trigger('click')
    await flushPromises()
    await wrapper.get('#shared-template-fields').setValue('{"sign_at":"10:00"}')
    await wrapper.get('form').trigger('submit')
    await flushPromises()

    expect(updateTaskTemplate).toHaveBeenCalledWith('original', {
      name: '每日签到',
      description: '',
      fields: { sign_at: '10:00' },
    })
    expect(wrapper.get('[role="alert"]').text()).toContain('任务同步失败')
  })
})
