import { describe, expect, it, vi, beforeEach } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import i18n from '../i18n'
import TaskDictTextInput from '../components/tasks/TaskDictTextInput.vue'
import { useAuthStore } from '../stores/auth'
import { listBuiltinDataDicts, listDataDicts } from '../lib/api/data-dict'

vi.mock('../lib/api/data-dict', () => ({ listBuiltinDataDicts: vi.fn(), listDataDicts: vi.fn() }))

function render(modelValue = '', attachTo?: HTMLElement) {
  return mount(TaskDictTextInput, {
    attachTo,
    props: { modelValue },
    global: { plugins: [i18n], stubs: { teleport: true } },
  })
}

beforeEach(() => {
  setActivePinia(createPinia())
  useAuthStore().setToken('token')
  vi.mocked(listBuiltinDataDicts).mockResolvedValue([
    { name: 'checkin', count: 2, entries: ['A', 'B'], exists: false },
  ])
  vi.mocked(listDataDicts).mockResolvedValue([{ name: 'chat', remark: '群聊', count: 2 }])
})

describe('字典选择器', () => {
  it.each([
    ['', 0, 0, 'random', '{dict:chat}'],
    ['前后', 1, 1, 'round_robin', '前{dict:chat:round_robin}后'],
    ['前旧后', 1, 2, 'random', '前{dict:chat}后'],
  ] as const)('插入到 %s', async (text, start, end, mode, expected) => {
    const wrapper = render(text)
    wrapper.get('input').element.setSelectionRange(start, end)
    await wrapper.get('button').trigger('click')
    await flushPromises()
    await wrapper.get('input[type=search]').setValue('群聊')
    await wrapper.get('input[value=chat]').setValue()
    await wrapper.get('input[value=' + mode + ']').setValue()
    await wrapper.get('.ui-btn-primary').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([[expected]])
    wrapper.unmount()
  })

  it('按顺序回显重复、显式随机与已删除的引用', async () => {
    const wrapper = render('{dict:chat}{dict:chat:random}{dict:gone:round_robin}')
    await flushPromises()
    expect(wrapper.findAll('span').map(tag => tag.text())).toEqual([
      'chat · 随机', 'chat · 随机', 'gone · 轮询 · 已删除，请重新选择',
    ])
    expect(wrapper.get('.ui-badge-error').text()).toContain('gone')
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it('旧任务引用未导入的内置预设仍有效', async () => {
    vi.mocked(listDataDicts).mockResolvedValue([])
    const wrapper = render('{dict:checkin:round_robin}')
    await flushPromises()
    expect(wrapper.get('span').text()).toBe('checkin · 轮询')
    expect(wrapper.find('.ui-badge-error').exists()).toBe(false)
    expect(wrapper.emitted('update:modelValue')).toBeUndefined()
    wrapper.unmount()
  })

  it.each(['取消', 'Escape'])('%s 关闭后焦点回到插入字典按钮', async (method) => {
    const wrapper = render('', document.body)
    try {
      const trigger = wrapper.get('button')
      await trigger.trigger('click')
      await flushPromises()
      wrapper.get<HTMLInputElement>('input[type=search]').element.focus()
      if (method === 'Escape') {
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }))
      } else {
        await wrapper.get('[role=dialog] .ui-btn-secondary').trigger('click')
      }
      await flushPromises()
      expect(wrapper.find('[role=dialog]').exists()).toBe(false)
      expect(document.activeElement).toBe(trigger.element)
    } finally {
      wrapper.unmount()
    }
  })

  it('空列表提供创建入口且可直接选择内置预设', async () => {
    vi.mocked(listDataDicts).mockResolvedValue([])
    const wrapper = render()
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.text()).toContain('前往设置创建字典')
    expect(wrapper.text()).toContain('内置预设（免配置可用）')
    await wrapper.get('input[value=checkin]').setValue()
    await wrapper.get('.ui-btn-primary').trigger('click')
    expect(wrapper.emitted('update:modelValue')).toEqual([['{dict:checkin}']])
    wrapper.unmount()
  })

  it('无备注字典不显示多余中点，全空态隐藏插入按钮', async () => {
    vi.mocked(listDataDicts).mockResolvedValue([{ name: 'plain_dict', count: 3 }])
    vi.mocked(listBuiltinDataDicts).mockResolvedValue([])
    let wrapper = render()
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role=dialog]').text()).toContain('plain_dict')
    expect(wrapper.get('[role=dialog]').text()).not.toContain('plain_dict ·')
    wrapper.unmount()

    vi.mocked(listDataDicts).mockResolvedValue([])
    vi.mocked(listBuiltinDataDicts).mockResolvedValue([])
    wrapper = render()
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role=dialog]').text()).toContain('暂无自定义字典')
    expect(wrapper.get('[role=dialog] a').attributes('target')).toBe('_blank')
    expect(wrapper.find('[role=dialog] button.ui-btn-primary').exists()).toBe(false)
    wrapper.unmount()
  })

  it('加载失败时展示错误提示并支持重试恢复', async () => {
    vi.mocked(listDataDicts).mockRejectedValueOnce(new Error('network'))
    const wrapper = render()
    await wrapper.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.get('[role=alert]').text()).toContain('无法加载字典，请重试')
    const retryBtn = wrapper.findAll('[role=dialog] button').find(btn => btn.text() === '重试')!
    await retryBtn.trigger('click')
    await flushPromises()
    expect(wrapper.find('[role=alert]').exists()).toBe(false)
    expect(wrapper.get('[role=dialog]').text()).toContain('chat')
    wrapper.unmount()
  })
})
