import { defineComponent, h, nextTick } from 'vue'
import { createMemoryHistory, createRouter, RouterView } from 'vue-router'
import { mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import i18n from '../i18n'
import PythonCodeEditor, {
  type PythonCodeEditorExpose,
} from '../components/plugins/PythonCodeEditor.vue'
import PluginsSettings from '../components/settings/PluginsSettings.vue'
import { useConfirm } from '../composables/useConfirm'
import * as pluginsApi from '../lib/api/plugins'
import * as settingsApi from '../lib/api/settings'

vi.mock('../lib/api/core', () => ({
  withToken: vi.fn((cb) => cb('mock-token')),
  getAuthToken: vi.fn(() => 'mock-token'),
}))

describe('PythonCodeEditor.vue 升级与交互能力', () => {
  it('支持 modelValue 双向同步（外部更新与用户输入）', async () => {
    const wrapper = mount(PythonCodeEditor, {
      props: {
        modelValue: 'print("hello")',
        placeholder: '输入 Python 代码',
      },
    })

    const textarea = wrapper.find('textarea').element as HTMLTextAreaElement
    expect(textarea.value).toBe('print("hello")')
    expect(textarea.placeholder).toBe('输入 Python 代码')

    // 模拟用户输入
    textarea.value = 'print("updated")'
    textarea.dispatchEvent(new Event('input'))
    await nextTick()

    expect(wrapper.emitted('update:modelValue')?.[0]).toEqual(['print("updated")'])

    // 外部更新 modelValue
    await wrapper.setProps({ modelValue: 'x = 42' })
    expect((wrapper.find('textarea').element as HTMLTextAreaElement).value).toBe('x = 42')

    wrapper.unmount()
  })

  it('支持 insertAtCursor 片段插入与 readonly 只读拦截', async () => {
    const wrapper = mount(PythonCodeEditor, {
      props: {
        modelValue: 'def run():\n    pass',
        readonly: false,
      },
    })

    const vm = wrapper.vm as unknown as PythonCodeEditorExpose
    const textarea = wrapper.find('textarea').element as HTMLTextAreaElement
    textarea.setSelectionRange(10, 10)

    vm.insertAtCursor('\n    x = 1')
    await nextTick()

    const emitted = wrapper.emitted('update:modelValue')
    expect(emitted).toBeDefined()
    expect(emitted![emitted!.length - 1][0]).toContain('x = 1')

    // 切换只读后，textarea 具有 readonly 属性且 insertAtCursor 不再触发变更
    await wrapper.setProps({ readonly: true })
    expect(textarea.readOnly).toBe(true)

    const countBefore = wrapper.emitted('update:modelValue')?.length ?? 0
    vm.insertAtCursor('should_not_insert')
    await nextTick()
    expect(wrapper.emitted('update:modelValue')?.length ?? 0).toBe(countBefore)

    wrapper.unmount()
  })

  it('按下 Ctrl+S / Cmd+S 触发 save 事件', async () => {
    const wrapper = mount(PythonCodeEditor, {
      props: {
        modelValue: 'a = 1',
      },
    })

    const textarea = wrapper.find('textarea')
    await textarea.trigger('keydown', { key: 's', ctrlKey: true })
    await textarea.trigger('keydown', { key: 's', metaKey: true })

    expect(wrapper.emitted('save')?.length).toBe(2)

    wrapper.unmount()
  })
})

describe('插件编辑器脏状态防丢保护（beforeunload 与路由离开拦截）', () => {
  const createTestRouter = () =>
    createRouter({
      history: createMemoryHistory(),
      routes: [
        { path: '/plugins', name: 'plugins', component: PluginsSettings },
        {
          path: '/other',
          name: 'other',
          component: defineComponent({
            name: 'OtherView',
            render: () => h('div', 'other-page'),
          }),
        },
      ],
    })

  beforeEach(() => {
    vi.clearAllMocks()
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([
      {
        name: 'dirty_guard_plug',
        mode: 'reactive',
        description: '脏状态防丢测试插件',
        version: '1.0.0',
        builtin: false,
        enabled: true,
      },
    ])
    vi.spyOn(pluginsApi, 'getPluginDiagnostics').mockResolvedValue({
      total_loaded: 1,
      total_errors: 0,
      load_errors: [],
    })
    vi.spyOn(pluginsApi, 'getPluginDependencies').mockResolvedValue({
      name: 'dirty_guard_plug',
      dependencies: [],
    })
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'dirty_guard_plug',
      version: '1.0.0',
      source: 'print("initial")',
    })
    vi.spyOn(settingsApi, 'getGlobalSettings').mockResolvedValue({
      allow_community_plugins: false,
      allow_community_plugins_source: 'default',
    })
  })

  let activeWrapper: ReturnType<typeof mount> | null = null

  afterEach(() => {
    activeWrapper?.unmount()
    activeWrapper = null
    document.body.innerHTML = ''
  })

  const mountWithRouter = async () => {
    const router = createTestRouter()
    await router.push('/plugins')
    await router.isReady()
    const wrapper = mount(RouterView, {
      global: { plugins: [i18n, router] },
    })
    activeWrapper = wrapper
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('dirty_guard_plug')
    })
    return { router, wrapper }
  }

  const openAndMakeDirty = async (wrapper: ReturnType<typeof mount>) => {
    const sourceBtn = wrapper.findAll('button').find((b) => b.text().includes('查看源码'))
    expect(sourceBtn).toBeDefined()
    await sourceBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('print("initial")')
    })

    const editBtn = Array.from(document.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('编辑源码'),
    )
    expect(editBtn).toBeDefined()
    editBtn!.click()

    await vi.waitFor(() => {
      expect(document.querySelector('textarea')).not.toBeNull()
    })

    const textarea = document.querySelector('textarea') as HTMLTextAreaElement
    textarea.value = 'print("dirty_unsaved")'
    textarea.dispatchEvent(new Event('input'))
    await nextTick()
  }

  it('编辑脏状态触发 beforeunload 拦截，保存源码后不再拦截', async () => {
    vi.spyOn(pluginsApi, 'updatePluginSource').mockResolvedValue({
      name: 'dirty_guard_plug',
      mode: 'reactive',
      description: '脏状态防丢测试插件',
      version: '1.0.0',
      builtin: false,
      enabled: true,
    })

    const { wrapper } = await mountWithRouter()

    // 未打开编辑前不拦截
    const cleanEvent = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(cleanEvent)
    expect(cleanEvent.defaultPrevented).toBe(false)

    await openAndMakeDirty(wrapper)

    // 脏状态下应拦截 beforeunload
    const dirtyEvent = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(dirtyEvent)
    expect(dirtyEvent.defaultPrevented).toBe(true)

    // 保存源码后脏状态清除，不再拦截
    const saveBtn = Array.from(document.querySelectorAll('button')).find((b) =>
      b.textContent?.includes('保存并热重载'),
    )
    expect(saveBtn).toBeDefined()
    saveBtn!.click()

    await vi.waitFor(() => {
      expect(pluginsApi.updatePluginSource).toHaveBeenCalledWith(
        'dirty_guard_plug',
        'print("dirty_unsaved")',
        'mock-token',
        false,
      )
    })

    const afterSaveEvent = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(afterSaveEvent)
    expect(afterSaveEvent.defaultPrevented).toBe(false)

    wrapper.unmount()
  })

  it('脏状态关闭弹窗放弃修改后，不再拦截 beforeunload', async () => {
    const { wrapper } = await mountWithRouter()
    await openAndMakeDirty(wrapper)

    const dirtyEvent = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(dirtyEvent)
    expect(dirtyEvent.defaultPrevented).toBe(true)

    const confirmCtl = useConfirm()
    const closeBtn = Array.from(document.querySelectorAll('button')).find(
      (b) => b.getAttribute('aria-label') === '关闭',
    )
    expect(closeBtn).toBeDefined()
    void closeBtn!.click()
    confirmCtl.accept()

    await vi.waitFor(() => {
      expect(document.querySelector('textarea')).toBeNull()
    })

    const afterCloseEvent = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(afterCloseEvent)
    expect(afterCloseEvent.defaultPrevented).toBe(false)

    wrapper.unmount()
  })

  it('脏状态下切换路由触发确认弹窗：取消留在当前页，确认则放行离开', async () => {
    const { router, wrapper } = await mountWithRouter()
    await openAndMakeDirty(wrapper)

    const confirmCtl = useConfirm()

    // 1. 尝试跳转并取消确认 -> 停留在 /plugins
    const navCancelPromise = router.push('/other')
    await nextTick()
    confirmCtl.cancel()
    await navCancelPromise
    expect(router.currentRoute.value.path).toBe('/plugins')

    // 2. 再次尝试跳转并确认放弃 -> 成功进入 /other 且不再拦截 beforeunload
    const navAcceptPromise = router.push('/other')
    await nextTick()
    confirmCtl.accept()
    await navAcceptPromise
    expect(router.currentRoute.value.path).toBe('/other')

    const afterLeaveEvent = new Event('beforeunload', { cancelable: true })
    window.dispatchEvent(afterLeaveEvent)
    expect(afterLeaveEvent.defaultPrevented).toBe(false)

    wrapper.unmount()
  })
})
