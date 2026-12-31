import { mount } from '@vue/test-utils'
import { useConfirm } from '../composables/useConfirm'
import { describe, expect, it, vi, beforeEach } from 'vitest'
import i18n from '../i18n'
import PluginsSettings from '../components/settings/PluginsSettings.vue'
import * as pluginsApi from '../lib/api/plugins'
import * as settingsApi from '../lib/api/settings'

vi.mock('../lib/api/core', () => ({
  withToken: vi.fn((cb) => cb('mock-token')),
  getAuthToken: vi.fn(() => 'mock-token'),
}))

vi.mock('vue-router', () => ({
  useRoute: () => ({
    query: {},
  }),
  useRouter: () => ({
    replace: vi.fn(),
    push: vi.fn(),
  }),
}))

describe('PluginsSettings.vue 插件管理组件', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('展示插件列表及启用/停用软开关状态与元数据徽章', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'math_solver',
        mode: 'reactive',
        description: '数学验证码自动计算',
        version: '1.2.0',
        updated_at: '2026-09-11',
        author: 'TG-SignPulse Team',
        source_path: '/data/plugins/math_solver.py',
        enabled: true,
        builtin: true,
      },
      {
        name: 'disabled_helper',
        mode: 'active',
        description: '已停用的辅助插件',
        version: '1.0.0',
        updated_at: '2026-09-10',
        author: 'Custom Dev',
        source_path: '/data/plugins/disabled_helper.py',
        enabled: false,
        builtin: false,
      },
      {
        name: 'dice_roller',
        mode: 'reactive',
        description: '仓库社区目录加载的插件',
        version: '1.0.0',
        source_path: '/app/community_plugins/dice_roller/main.py',
        enabled: true,
        builtin: false,
        community: true,
      },
    ])

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('math_solver')
      expect(wrapper.text()).toContain('disabled_helper')
    })

    // 检查软开关、来源标签与版本徽章
    expect(wrapper.text()).toContain('已启用')
    expect(wrapper.text()).toContain('已停用')
    expect(wrapper.text()).toContain('官方内置')
    expect(wrapper.text()).toContain('自定义')
    expect(wrapper.text()).toContain('社区目录')
    expect(wrapper.text()).toContain('v1.2.0')
    expect(wrapper.text()).toContain('TG-SignPulse Team')
    expect(wrapper.text()).toContain('2026-09-11')
  })

  it('点击软开关按钮触发 togglePlugin 并更新界面状态', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'math_solver',
        mode: 'reactive',
        description: '数学计算',
        enabled: true,
      },
    ])
    const toggleSpy = vi.spyOn(pluginsApi, 'togglePlugin').mockResolvedValueOnce({
      name: 'math_solver',
      mode: 'reactive',
      description: '数学计算',
      enabled: false,
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('math_solver')
    })

    const toggleBtn = wrapper.findAll('button').find((btn) => btn.text().includes('已启用'))
    expect(toggleBtn).toBeDefined()
    await toggleBtn!.trigger('click')

    expect(toggleSpy).toHaveBeenCalledWith('math_solver', 'mock-token')
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('已停用')
    })
  })

  it('点击查看源码按钮调用 getPluginSource 并打开源码弹窗', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'math_solver',
        mode: 'reactive',
        description: '数学计算',
        version: '1.0.0',
        enabled: true,
      },
    ])
    const sourceSpy = vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValueOnce({
      name: 'math_solver',
      version: '1.0.0',
      source: 'def math_solver_handler(): pass',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('math_solver')
    })

    const sourceBtn = wrapper.findAll('button').find((btn) => btn.text().includes('查看源码'))
    expect(sourceBtn).toBeDefined()
    await sourceBtn!.trigger('click')

    expect(sourceSpy).toHaveBeenCalledWith('math_solver', 'mock-token')
    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('def math_solver_handler(): pass')
    })
  })

  it('对于自定义插件展示删除按钮并支持删除', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'custom_plugin',
        mode: 'reactive',
        description: '自定义插件',
        builtin: false,
        enabled: true,
      },
    ])
    vi.spyOn(pluginsApi, 'deletePlugin').mockResolvedValueOnce({
      success: true,
      name: 'custom_plugin',
      message: '已删除',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('custom_plugin')
    })

    const deleteBtn = wrapper.findAll('button').find((btn) => btn.text().includes('删除'))
    expect(deleteBtn).toBeDefined()

    // 点击删除后经过确认对话框，最终调用 deletePlugin
    const deleteSpy = vi.mocked(pluginsApi.deletePlugin)
    const { accept } = useConfirm()
    void deleteBtn!.trigger('click')
    accept()
    await vi.waitFor(() => {
      expect(deleteSpy).toHaveBeenCalledWith('custom_plugin', 'mock-token')
    })
  })

  it('编辑源码存在未保存改动时关闭弹窗需确认，取消则弹窗保持打开', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([
      {
        name: 'guard_plug',
        mode: 'reactive' as const,
        description: '守卫插件',
        builtin: false,
        enabled: true,
      },
    ])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'guard_plug',
      version: '1.0.0',
      source: 'print("v1")',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('guard_plug')
    })

    // 打开源码弹窗并进入编辑态
    const sourceBtn = wrapper.findAll('button').find((btn) => btn.text().includes('查看源码'))
    await sourceBtn!.trigger('click')
    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('print("v1")')
    })

    const editBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('编辑源码'))
    expect(editBtn).toBeDefined()
    editBtn!.click()
    await vi.waitFor(() => {
      expect(document.querySelector('textarea')).not.toBeNull()
    })

    // 修改编辑内容，制造未保存改动
    const textarea = document.querySelector('textarea')!
    textarea.value = 'print("modified")'
    textarea.dispatchEvent(new Event('input'))

    // 尝试关闭弹窗：应弹出确认对话框，取消后弹窗保持打开（编辑内容仍在）
    const confirmCtl = useConfirm()
    const closeBtn = Array.from(document.querySelectorAll('button')).find((b) => b.getAttribute('aria-label') === '关闭')
    expect(closeBtn).toBeDefined()
    void closeBtn!.click()
    confirmCtl.cancel()
    await new Promise((r) => setTimeout(r, 10))
    expect(document.querySelector('textarea')).not.toBeNull()
    expect((document.querySelector('textarea') as HTMLTextAreaElement).value).toBe('print("modified")')

    // 确认放弃后弹窗关闭（编辑入口随弹窗卸载消失）
    void closeBtn!.click()
    confirmCtl.accept()
    await vi.waitFor(() => {
      expect(Array.from(document.querySelectorAll('button')).some((b) => b.textContent?.includes('编辑源码'))).toBe(false)
    })
  })

  it('编辑态点击前往调试存在未保存改动时需先确认', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([
      {
        name: 'guard_plug2',
        mode: 'reactive' as const,
        description: '守卫插件二',
        builtin: false,
        enabled: true,
      },
    ])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'guard_plug2',
      version: '1.0.0',
      source: 'print("v1")',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('guard_plug2')
    })

    await wrapper.findAll('button').find((btn) => btn.text().includes('查看源码'))!.trigger('click')
    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('print("v1")')
    })
    Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('编辑源码'))!.click()
    await vi.waitFor(() => {
      expect(document.querySelector('textarea')).not.toBeNull()
    })
    const textarea = document.querySelector('textarea')!
    textarea.value = 'print("dirty")'
    textarea.dispatchEvent(new Event('input'))

    // 未保存改动时点击“前往调试”：确认被取消 → 弹窗保持打开（仍处于编辑态，内容保留）
    const confirmCtl = useConfirm()
    const openTestBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('前往调试'))
    expect(openTestBtn).toBeDefined()
    void openTestBtn!.click()
    confirmCtl.cancel()
    await new Promise((r) => setTimeout(r, 10))
    const textareaAfterCancel = document.querySelector('textarea') as HTMLTextAreaElement | null
    expect(textareaAfterCancel).not.toBeNull()
    expect(textareaAfterCancel!.value).toBe('print("dirty")')

    // 确认放弃后切换到调试台（源码弹窗关闭，编辑内容被丢弃）
    void openTestBtn!.click()
    confirmCtl.accept()
    await vi.waitFor(() => {
      expect(Array.from(document.querySelectorAll('button')).some((b) => b.textContent?.includes('编辑源码'))).toBe(false)
    })
  })

  it('源码弹窗的慢响应不得覆盖当前插件内容（时序保护）', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([
      {
        name: 'slow_plug',
        mode: 'reactive' as const,
        description: '慢插件',
        builtin: false,
        enabled: true,
      },
      {
        name: 'fast_plug',
        mode: 'reactive' as const,
        description: '快插件',
        builtin: false,
        enabled: true,
      },
    ])
    let resolveSlow: (v: { name: string; version: string; source: string }) => void = () => {}
    vi.spyOn(pluginsApi, 'getPluginSource').mockImplementation(((name: string) => {
      if (name === 'slow_plug') {
        return new Promise((resolve) => {
          resolveSlow = resolve
        })
      }
      return Promise.resolve({ name: 'fast_plug', version: '1.0.0', source: 'print("fast")' })
    }) as any)

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('fast_plug')
    })

    // 两个插件的“查看源码”按钮按列表顺序排列：0 → slow_plug，1 → fast_plug
    const sourceBtns = wrapper.findAll('button').filter((btn) => btn.text().includes('查看源码'))
    expect(sourceBtns.length).toBe(2)
    await sourceBtns[0]!.trigger('click')
    await sourceBtns[1]!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('print("fast")')
    })

    // 慢插件的过期响应此时才到达：不得覆盖 fast_plug 的内容
    resolveSlow({ name: 'slow_plug', version: '1.0.0', source: 'print("SLOW-STALE")' })
    await new Promise((r) => setTimeout(r, 20))
    expect(document.body.textContent).toContain('print("fast")')
    expect(document.body.textContent).not.toContain('SLOW-STALE')
  })

  it('格式化接口报告有损降级时结果仍回填并可见', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([
      {
        name: 'fmt_plug',
        mode: 'reactive' as const,
        description: '格式化插件',
        builtin: false,
        enabled: true,
      },
    ])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'fmt_plug',
      version: '1.0.0',
      source: 'x=1  # 注释\n',
    })
    const formatSpy = vi.spyOn(pluginsApi, 'formatPluginSource').mockResolvedValueOnce({
      formatted: 'x = 1\n',
      changed: true,
      formatter: 'ast',
      lossy: true,
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('fmt_plug')
    })

    await wrapper.findAll('button').find((btn) => btn.text().includes('查看源码'))!.trigger('click')
    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('x=1  # 注释')
    })
    Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('编辑源码'))!.click()
    await vi.waitFor(() => {
      expect((document.querySelector('textarea') as HTMLTextAreaElement).value).toContain('x=1')
    })

    const formatBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('格式化'))
    expect(formatBtn).toBeDefined()
    formatBtn!.click()

    await vi.waitFor(() => {
      expect(formatSpy).toHaveBeenCalled()
      expect((document.querySelector('textarea') as HTMLTextAreaElement).value).toBe('x = 1\n')
    })
  })

  it('支持通过搜索框过滤插件列表', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'math_solver',
        mode: 'reactive',
        description: '数学计算',
        builtin: true,
        enabled: true,
      },
      {
        name: 'webhook_pusher',
        mode: 'active',
        description: 'Webhook推送',
        builtin: true,
        enabled: true,
      },
    ])

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('math_solver')
      expect(wrapper.text()).toContain('webhook_pusher')
    })

    const searchInput = wrapper.find('input[type="text"]')
    expect(searchInput.exists()).toBe(true)
    await searchInput.setValue('webhook')

    expect(wrapper.text()).toContain('webhook_pusher')
    expect(wrapper.text()).not.toContain('math_solver')
  })

  it('在源码弹窗中提供前往调试按钮并能切换至调试弹窗', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'math_solver',
        mode: 'reactive',
        description: '数学计算',
        builtin: true,
        enabled: true,
      },
    ])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValueOnce({
      name: 'math_solver',
      version: '1.0.0',
      source: 'def math_solver_handler(): pass',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('math_solver')
    })

    const sourceBtn = wrapper.findAll('button').find((btn) => btn.text().includes('查看源码'))
    await sourceBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('def math_solver_handler(): pass')
      expect(document.body.textContent).toContain('前往调试')
    })
  })

  it('当存在加载错误时展示诊断告警条并支持展开查看详情', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'math_solver',
        mode: 'reactive',
        description: '数学计算',
        builtin: true,
        enabled: true,
      },
    ])
    vi.spyOn(pluginsApi, 'getPluginDiagnostics').mockResolvedValueOnce({
      total_loaded: 1,
      total_errors: 1,
      load_errors: [
        {
          file_path: 'plugins/broken.py',
          plugin_name: 'broken',
          error_type: 'missing_dependency',
          error_message: '缺少依赖模块 requests',
          missing_module: 'requests',
          suggested_command: 'pip install requests',
        },
      ],
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('缺少依赖或语法错误')
    })

    // 点击展开详情
    const toggleDiagBtn = wrapper.findAll('button').find((btn) => btn.text().includes('查看详情'))
    expect(toggleDiagBtn).toBeDefined()
    await toggleDiagBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('pip install requests')
      expect(wrapper.text()).toContain('缺少依赖')
    })
  })

  it('当插件包含运行指标 metrics 时展示调用次数与成功率', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'math_solver',
        mode: 'reactive',
        description: '数学计算',
        enabled: true,
        metrics: {
          run_count: 42,
          success_count: 40,
          failure_count: 2,
          last_run_at: '2026-09-11 12:00:00',
          last_duration_ms: 15.2,
          avg_duration_ms: 18.5,
          success_rate: 95.2,
          last_error: null,
        },
      },
    ])
    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('math_solver')
      expect(wrapper.text()).toContain('42')
      expect(wrapper.text()).toContain('95.2%')
      expect(wrapper.text()).toContain('18.5ms')
    })
  })

  it('卡片中存在导出源码按钮，且顶部工具栏包含上传插件按钮', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValueOnce([
      {
        name: 'math_solver',
        mode: 'reactive',
        description: '数学计算',
        enabled: true,
      },
    ])
    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('math_solver')
    })
    expect(wrapper.text()).toContain('导出源码')
    expect(wrapper.text()).toContain('上传插件')
  })



  it('展示插件权限标签和运行指标重置按钮并支持重置', async () => {
    const mockPlugins = [
      {
        name: 'perm_plugin',
        mode: 'reactive' as const,
        description: '有权限的插件',
        permissions: ['send_message', 'network'],
        enabled: true,
        metrics: {
          run_count: 10,
          success_count: 9,
          failure_count: 1,
          success_rate: 90.0,
          avg_duration_ms: 15.2,
          last_duration_ms: 12.0,
          last_run_at: '2026-09-11T12:00:00Z',
          last_error: 'TimeoutError: plugin timed out',
        },
      },
    ]
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue(mockPlugins)
    const resetSpy = vi.spyOn(pluginsApi, 'resetPluginMetrics').mockResolvedValueOnce({
      success: true,
      name: 'perm_plugin',
      message: 'ok',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('perm_plugin')
      expect(wrapper.text()).toContain('权限: send_message, network')
    })

    const resetBtn = wrapper.find('button[title="重置指标"]')
    expect(resetBtn.exists()).toBe(true)
    // 单插件重置指标与全量重置一致，需通过确认对话框
    const { accept } = useConfirm()
    void resetBtn.trigger('click')
    accept()
    await vi.waitFor(() => {
      expect(resetSpy).toHaveBeenCalledWith('perm_plugin', 'mock-token')
    })
  })

  it('自定义插件源码弹窗支持切换编辑模式并保存更新', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([
      {
        name: 'custom_edit_plug',
        mode: 'reactive' as const,
        description: '可编辑插件',
        builtin: false,
        enabled: true,
      },
    ])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValueOnce({
      name: 'custom_edit_plug',
      version: '1.0.0',
      source: 'print("original")',
    })
    const updateSpy = vi.spyOn(pluginsApi, 'updatePluginSource').mockResolvedValueOnce({
      name: 'custom_edit_plug',
      mode: 'reactive' as const,
      description: '可编辑插件',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('custom_edit_plug')
    })

    const sourceBtn = wrapper.findAll('button').find((btn) => btn.text().includes('查看源码'))
    await sourceBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('print("original")')
    })

    // 点击“编辑源码”
    const editBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('编辑源码'))
    expect(editBtn).toBeDefined()
    editBtn!.click()

    await vi.waitFor(() => {
      expect(document.querySelector('textarea')).not.toBeNull()
    })

    // 输入新内容并点击“保存并热重载”
    const textarea = document.querySelector('textarea')!
    textarea.value = 'print("modified")'
    textarea.dispatchEvent(new Event('input'))

    const saveBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('保存并热重载'))
    expect(saveBtn).toBeDefined()
    saveBtn!.click()

    expect(updateSpy).toHaveBeenCalledWith('custom_edit_plug', 'print("modified")', 'mock-token', false)
  })

  it('支持批量启用自定义插件与清空全部运行指标，并展示最近执行异常', async () => {
    const mockPlugins = [
      {
        name: 'custom_err_plug',
        mode: 'reactive' as const,
        description: '异常插件',
        builtin: false,
        enabled: false,
        metrics: {
          run_count: 5,
          success_count: 4,
          failure_count: 1,
          success_rate: 80.0,
          avg_duration_ms: 22.0,
          last_duration_ms: 15.0,
          last_run_at: '2026-09-11T12:00:00Z',
          last_error: 'ConnectionRefusedError: 无法连接目标主机',
        },
      },
    ]
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue(mockPlugins)
    const batchSpy = vi.spyOn(pluginsApi, 'batchTogglePlugins').mockResolvedValueOnce({
      success: true,
      count: 1,
      enabled: true,
    })
    const resetAllSpy = vi.spyOn(pluginsApi, 'resetAllPluginMetrics').mockResolvedValueOnce({
      success: true,
      message: 'ok',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('custom_err_plug')
      expect(wrapper.text()).toContain('最近执行异常: ConnectionRefusedError: 无法连接目标主机')
    })

    const batchEnableBtn = wrapper.findAll('button').find((b) => b.text().includes('全部启用自定义'))
    expect(batchEnableBtn).toBeDefined()
    await batchEnableBtn!.trigger('click')
    expect(batchSpy).toHaveBeenCalledWith(true, 'mock-token')

    const resetAllBtn = wrapper.find('button[title="清空全部指标"]')
    expect(resetAllBtn.exists()).toBe(true)
    const { accept } = useConfirm()
    void resetAllBtn.trigger('click')
    accept()
    await vi.waitFor(() => {
      expect(resetAllSpy).toHaveBeenCalledWith('mock-token')
    })
  })

  it('支持查看插件调用历史与克隆插件', async () => {
    const mockPlugins = [
      {
        name: 'plug_alpha',
        mode: 'reactive' as const,
        description: 'Alpha插件',
        builtin: false,
        enabled: true,
        metrics: {
          run_count: 10,
          success_count: 9,
          failure_count: 1,
          success_rate: 90.0,
          avg_duration_ms: 15.0,
          last_duration_ms: 12.0,
          last_run_at: '2026-09-11T12:00:00Z',
          last_error: null,
        },
      },
    ]
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue(mockPlugins)
    const historySpy = vi.spyOn(pluginsApi, 'getPluginHistory').mockResolvedValueOnce({
      name: 'plug_alpha',
      history: [
        {
          timestamp: '2026-09-11 12:00:00',
          duration_ms: 12.0,
          success: true,
          trigger_type: 'manual_test',
          log_summary: '执行成功',
        },
      ],
    })
    const cloneSpy = vi.spyOn(pluginsApi, 'clonePlugin').mockResolvedValueOnce({
      name: 'plug_alpha_copy',
      mode: 'reactive',
      description: 'Alpha插件',
      builtin: false,
      enabled: true,
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('plug_alpha')
    })

    // 1. 打开历史
    const historyBtn = wrapper.findAll('button').find((b) => b.attributes('title') === '调用历史')
    expect(historyBtn).toBeDefined()
    await historyBtn!.trigger('click')
    expect(historySpy).toHaveBeenCalledWith('plug_alpha', 'mock-token')

    // 2. 打开克隆
    const cloneBtn = wrapper.findAll('button').find((b) => b.attributes('title') === '克隆')
    expect(cloneBtn).toBeDefined()
    await cloneBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('克隆插件')
    })

    const allButtons = Array.from(document.body.querySelectorAll('button'))
    const cloneSubmitBtn = allButtons.find((b) => b.textContent?.includes('确认'))
    expect(cloneSubmitBtn).toBeDefined()
    cloneSubmitBtn!.click()
    expect(cloneSpy).toHaveBeenCalledWith(
      'plug_alpha',
      {
        new_name: 'plug_alpha_copy',
        description: 'Alpha插件',
      },
      'mock-token',
    )
  })

  it('源码弹窗展示三方依赖检测且调试台支持快捷填入预设与参数重置默认', async () => {
    const mockPlugin = {
      name: 'smart_assistant',
      mode: 'reactive' as const,
      description: '智能助手',
      builtin: true,
      enabled: true,
      params_schema: [
        { name: 'threshold', label: '阈值', type: 'number' as const, default: 10 },
      ],
    }
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin as unknown as pluginsApi.PluginInfo])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'smart_assistant',
      source: 'import requests\ndef smart_assistant_handler(): pass',
    })
    vi.spyOn(pluginsApi, 'getPluginDependencies').mockResolvedValue({
      name: 'smart_assistant',
      dependencies: [
        { module: 'requests', installed: true, version: '2.31.0' },
        { module: 'bs4', installed: false, install_command: 'pip install bs4' },
      ],
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('smart_assistant')
    })

    // 1. 打开查看源码弹窗，验证依赖展示
    const sourceBtn = wrapper.findAll('button').find((b) => b.text().includes('查看源码'))
    expect(sourceBtn).toBeDefined()
    await sourceBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('requests@2.31.0')
      expect(document.body.textContent).toContain('bs4')
      expect(document.body.textContent).toContain('未安装')
    })

    // 2. 打开调试弹窗，验证快捷填入与重置默认参数
    const testBtn = wrapper.findAll('button').find((b) => b.text().includes('调试'))
    expect(testBtn).toBeDefined()
    await testBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('快捷填入')
    })

    const allButtons = Array.from(document.body.querySelectorAll('button'))
    const mathPreset = allButtons.find((b) => b.textContent?.includes('数学算式'))
    expect(mathPreset).toBeDefined()
    mathPreset!.dispatchEvent(new MouseEvent('click', { bubbles: true }))

    await vi.waitFor(() => {
      const textarea = document.body.querySelector('textarea') as HTMLTextAreaElement
      expect(textarea.value).toBe('12 + 34 = ?')
    })

    const resetParamsBtn = allButtons.find((b) => b.textContent?.includes('恢复默认参数'))
    expect(resetParamsBtn).toBeDefined()
    resetParamsBtn!.click()
  })

  it('支持一键导出全部插件ZIP归档以及按异常筛选插件', async () => {
    const normalPlugin = {
      name: 'healthy_plugin',
      mode: 'reactive' as const,
      description: '健康插件',
      builtin: false,
      enabled: true,
      metrics: {
        run_count: 5,
        success_count: 5,
        failure_count: 0,
        last_run_at: '2026-09-11T20:00:00Z',
        last_duration_ms: 10,
        avg_duration_ms: 10,
        success_rate: 1.0,
        last_error: null,
      },
    }
    const issuePlugin = {
      name: 'broken_plugin',
      mode: 'reactive' as const,
      description: '异常插件',
      builtin: false,
      enabled: true,
      metrics: {
        run_count: 3,
        success_count: 1,
        failure_count: 2,
        last_run_at: '2026-09-11T20:00:00Z',
        last_duration_ms: 10,
        avg_duration_ms: 10,
        success_rate: 0.33,
        last_error: 'TimeoutError',
      },
    }

    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([normalPlugin, issuePlugin])
    const exportSpy = vi.spyOn(pluginsApi, 'exportAllPlugins').mockResolvedValue(
      new Blob(['fake zip'], { type: 'application/zip' }),
    )

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('healthy_plugin')
      expect(wrapper.text()).toContain('broken_plugin')
    })

    // 1. 点击导出全部 (ZIP)
    const exportAllBtn = wrapper.findAll('button').find((b) => b.text().includes('导出全部'))
    expect(exportAllBtn).toBeDefined()
    await exportAllBtn!.trigger('click')
    expect(exportSpy).toHaveBeenCalled()

    // 2. 点击筛选「异常/告警」
    const issueFilterBtn = wrapper.findAll('button').find((b) => b.text().includes('异常/告警'))
    expect(issueFilterBtn).toBeDefined()
    await issueFilterBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('broken_plugin')
      expect(wrapper.text()).not.toContain('healthy_plugin')
    })
  })

  it('自定义插件编辑模式下支持点击语法检查并展示通过状态', async () => {
    const mockPlugin = {
      name: 'syntax_test_p',
      mode: 'reactive' as const,
      description: '语法测试插件',
      builtin: false,
      enabled: true,
    }

    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'syntax_test_p',
      source: 'print("hello")',
    })
    const checkSyntaxSpy = vi.spyOn(pluginsApi, 'checkPluginSyntax').mockResolvedValue({
      valid: true,
      error: null,
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('syntax_test_p')
    })

    // 打开源码弹窗
    const sourceBtn = wrapper.findAll('button').find((btn) => btn.text().includes('查看源码'))
    expect(sourceBtn).toBeDefined()
    await sourceBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('print("hello")')
    })

    // 进入编辑模式
    const editBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('编辑源码'))
    expect(editBtn).toBeDefined()
    editBtn!.click()

    await vi.waitFor(() => {
      const syntaxBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('语法检查'))
      expect(syntaxBtn).toBeDefined()
    })

    // 点击语法检查
    const syntaxBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('语法检查'))
    syntaxBtn!.click()

    expect(checkSyntaxSpy).toHaveBeenCalledWith('print("hello")', 'mock-token')
  })

  it('调用历史弹窗中支持点击清空调用历史', async () => {
    const mockPlugin = {
      name: 'history_clear_p',
      mode: 'reactive' as const,
      description: '历史测试插件',
      builtin: true,
      enabled: true,
      metrics: {
        run_count: 3,
        success_count: 3,
        failure_count: 0,
        success_rate: 100,
        avg_duration_ms: 10,
        last_duration_ms: 10,
        last_run_at: null,
        last_error: null,
      },
    }

    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])
    vi.spyOn(pluginsApi, 'getPluginHistory').mockResolvedValue({
      name: 'history_clear_p',
      history: [
        {
          timestamp: '2026-03-31 10:00:00',
          duration_ms: 12.0,
          success: true,
          trigger_type: 'manual_test',
          error: null,
          log_summary: 'ok',
        },
      ],
    })
    const clearSpy = vi.spyOn(pluginsApi, 'clearPluginHistory').mockResolvedValue({
      status: 'ok',
      name: 'history_clear_p',
      cleared_count: 1,
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('history_clear_p')
    })

    // 打开历史弹窗
    const histBtn = wrapper.findAll('button').find((b) => b.attributes('title')?.includes('调用历史'))
    expect(histBtn).toBeDefined()
    await histBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('2026-03-31 10:00:00')
    })

    // 点击清空历史按钮
    const clearBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('清空历史'))
    expect(clearBtn).toBeDefined()
    clearBtn!.click()
    const { accept } = await import('../composables/useConfirm').then(m => m.useConfirm())
    accept()

    await vi.waitFor(() => {
      expect(clearSpy).toHaveBeenCalledWith('history_clear_p', 'mock-token')
    })
  })

  it('当插件存在 doc 时展示文档按钮并能打开说明文档弹窗', async () => {
    const mockPlugin = {
      name: 'doc_demo_plugin',
      mode: 'reactive' as const,
      description: '带文档的演示插件',
      doc: '## 配置指南\n这是详细的插件文档说明。',
      builtin: true,
      enabled: true,
    }

    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('doc_demo_plugin')
    })

    // 找到文档按钮
    const docBtn = wrapper.findAll('button').find((b) => b.attributes('title')?.includes('文档') || b.text().includes('文档'))
    expect(docBtn).toBeDefined()
    await docBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('配置指南')
      expect(document.body.textContent).toContain('这是详细的插件文档说明。')
    })
  })

  it('点击批量重置指标时展示确认对话框并在确认后调用 resetAllPluginMetrics', async () => {
    const mockPlugin: any = {
      name: 'metrics_p',
      mode: 'reactive' as const,
      description: '演示插件',
      enabled: true,
      metrics: { run_count: 5, success_count: 5, failure_count: 0, success_rate: 100 },
    }
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])
    const resetSpy = vi.spyOn(pluginsApi, 'resetAllPluginMetrics').mockResolvedValue({ success: true, message: 'ok' })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('metrics_p')
    })

    const resetAllBtn = wrapper.find('button[title*="清空全部指标"]')
    expect(resetAllBtn).toBeDefined()

    const { accept } = useConfirm()
    void resetAllBtn.trigger('click')
    accept()

    await vi.waitFor(() => {
      expect(resetSpy).toHaveBeenCalled()
    })
  })

  it('自定义插件编辑源码时支持切换Diff差异对比视图', async () => {
    const mockPlugin: any = {
      name: 'custom_diff_plug',
      mode: 'reactive' as const,
      description: 'Diff测试插件',
      enabled: true,
      builtin: false,
    }
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'custom_diff_plug',
      source: 'def run():\n    return 1',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('custom_diff_plug')
    })

    const sourceBtn = wrapper.findAll('button').find((btn) => btn.text().includes('查看源码'))
    expect(sourceBtn).toBeDefined()
    await sourceBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('def run():')
    })

    const editBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('编辑源码'))
    expect(editBtn).toBeDefined()
    editBtn!.click()

    await vi.waitFor(() => {
      expect(document.querySelector('textarea')).not.toBeNull()
    })

    const diffBtn = Array.from(document.querySelectorAll('button')).find((b) => b.textContent?.includes('改动对比') || b.textContent?.includes('Diff'))
    expect(diffBtn).toBeDefined()
    diffBtn!.click()

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('返回编辑')
    })
  })
  it('点击开发参考能成功打开开发者指南弹窗且正常渲染包含@注册器文案', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([])

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    const guideBtn = wrapper.findAll('button').find((b) => b.text().includes('开发参考'))
    expect(guideBtn).toBeDefined()
    await guideBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('开发参考')
      expect(document.body.textContent).toContain('PluginRegistry.register')
    })
  })

  it('工具条搜索框与排序选择器位于同一行容器中且对齐', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([])

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    const searchInput = wrapper.find('input[placeholder*="搜索插件名称"]')
    expect(searchInput.exists()).toBe(true)

    const sortSelect = wrapper.find('select[aria-label="排序方式"]')
    expect(sortSelect.exists()).toBe(true)

    // 搜索框和排序选择器同属于上层同一行 flex 容器
    const rowContainer = searchInput.element.closest('.flex.items-center.justify-between')
    expect(rowContainer).not.toBeNull()
    expect(rowContainer?.contains(sortSelect.element)).toBe(true)
  })

  it('展示插件分类与标签，并支持按分类过滤', async () => {
    const mockPlugins = [
      {
        name: 'math_calc',
        mode: 'reactive' as const,
        description: '数学工具',
        category: 'utility',
        tags: ['math', 'calculator'],
        homepage: 'https://example.com/math',
        enabled: true,
      },
      {
        name: 'telegram_notify',
        mode: 'active' as const,
        description: '推送通知',
        category: 'notification',
        tags: ['alert', 'webhook'],
        enabled: true,
      },
    ]
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue(mockPlugins as any)

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('math_calc')
      expect(wrapper.text()).toContain('telegram_notify')
      expect(wrapper.text()).toContain('#math')
      expect(wrapper.text()).toContain('#alert')
      expect(wrapper.text()).toContain('主页链接')
    })

    // 点击通知推送分类按钮
    const notifyTab = wrapper.findAll('button').find((b) => b.text().includes('通知推送'))
    expect(notifyTab).toBeDefined()
    await notifyTab!.trigger('click')

    await vi.waitFor(() => {
      expect(wrapper.text()).not.toContain('math_calc')
      expect(wrapper.text()).toContain('telegram_notify')
    })
  })

  it('点击数据存储按钮打开持久化存储管理弹窗并支持删除单键', async () => {
    const mockPlugins = [
      {
        name: 'store_demo_plugin',
        mode: 'reactive' as const,
        description: '持久化插件',
        enabled: true,
      },
    ]
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue(mockPlugins as any)
    const storageResp = {
      plugin_name: 'store_demo_plugin',
      total_records: 1,
      namespaces: [
        {
          namespace: '12345:store_demo_plugin',
          is_test: false,
          records: [
            {
              key: 'user_count',
              value: 42,
              expires_at: null,
              ttl_remaining: null,
            },
          ],
        },
      ],
    }
    const getStorageSpy = vi.spyOn(pluginsApi, 'getPluginStorage').mockResolvedValue(storageResp)
    const clearStorageSpy = vi.spyOn(pluginsApi, 'clearPluginStorage').mockResolvedValue({
      success: true,
      plugin_name: 'store_demo_plugin',
      message: 'deleted',
      deleted_count: 1,
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('store_demo_plugin')
    })

    const storeBtn = wrapper.findAll('button').find((b) => b.attributes('title')?.includes('数据存储') || b.text().includes('数据存储'))
    expect(storeBtn).toBeDefined()
    await storeBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(getStorageSpy).toHaveBeenCalledWith('store_demo_plugin', 'mock-token')
      expect(document.body.textContent).toContain('user_count')
      expect(document.body.textContent).toContain('42')
      expect(document.body.textContent).toContain('永久有效')
    })

    // 点击删除该键
    const delKeyBtn = Array.from(document.body.querySelectorAll('button')).find((b) => b.getAttribute('title')?.includes('删除该键'))
    expect(delKeyBtn).toBeDefined()
    delKeyBtn!.click()

    const { accept } = useConfirm()
    accept()

    await vi.waitFor(() => {
      expect(clearStorageSpy).toHaveBeenCalledWith('store_demo_plugin', 'mock-token', {
        namespace: '12345:store_demo_plugin',
        key: 'user_count',
      })
    })
  })

  it('自定义插件卡片更多操作下拉支持展开交互', async () => {
    const mockPlugin: any = {
      name: 'opt_demo_plugin',
      mode: 'reactive' as const,
      description: '优化演示插件',
      enabled: true,
      builtin: false,
    }
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('opt_demo_plugin')
    })

    const moreBtn = wrapper.find('button[title*="更多操作"]')
    expect(moreBtn.exists()).toBe(true)
    await moreBtn.trigger('click')

    // 下拉菜单应可见并包含克隆、导出源码、调用历史
    expect(wrapper.text()).toContain('克隆')
    expect(wrapper.text()).toContain('导出源码')
    expect(wrapper.text()).toContain('调用历史')
  })

  it('源码编辑器支持SDK快捷代码片段插入与全屏切换，新建插件模版库扩展', async () => {
    const mockPlugin: any = {
      name: 'sdk_snippet_plug',
      mode: 'reactive' as const,
      description: '代码片段插件',
      enabled: true,
      builtin: false,
    }
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'sdk_snippet_plug',
      source: 'async def handler(ctx): pass',
      source_path: '/path/plug.py',
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('sdk_snippet_plug')
    })

    // 1. 打开源码弹窗并进入编辑模式
    const srcBtn = wrapper.findAll('button').find((b) => b.text().includes('查看源码'))
    await srcBtn!.trigger('click')

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('async def handler(ctx): pass')
    })

    const editBtn = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('编辑源码'))
    expect(editBtn).toBeDefined()
    editBtn!.click()

    await vi.waitFor(() => {
      expect(document.body.querySelector('textarea')).not.toBeNull()
    })

    // 2. 全屏模式切换
    const fullscreenBtn = Array.from(document.body.querySelectorAll('button')).find((b) => b.getAttribute('title')?.includes('全屏'))
    expect(fullscreenBtn).toBeDefined()
    fullscreenBtn!.click()

    // 3. 点击插入 SDK 代码片段下拉
    const snippetBtn = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('插入 SDK 代码片段'))
    expect(snippetBtn).toBeDefined()
    snippetBtn!.click()

    await vi.waitFor(() => {
      const getParamBtn = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('ctx.get_param'))
      expect(getParamBtn).toBeDefined()
      getParamBtn!.click()
    })

    const textarea = document.body.querySelector('textarea') as HTMLTextAreaElement
    expect(textarea.value).toContain('target_param = ctx.get_param("param_key"')

    // 4. 新建模版下拉包含新模版
    const createBtn = wrapper.findAll('button').find((b) => b.text().includes('新建插件'))
    expect(createBtn).toBeDefined()
    await createBtn!.trigger('click')

    await vi.waitFor(() => {
      const select = document.body.querySelector('select')
      expect(select).not.toBeNull()
      const optionsText = Array.from(select!.querySelectorAll('option')).map((o) => o.textContent)
      expect(optionsText.some((t) => t?.includes('HTTP API'))).toBe(true)
      expect(optionsText.some((t) => t?.includes('斜杠命令路由'))).toBe(true)
      expect(optionsText.some((t) => t?.includes('关键词智能匹配'))).toBe(true)
    })
  })

  it('试验场回显支持参数警告展示与异常调用栈精准定位', async () => {
    const mockPlugin: any = {
      name: 'tb_demo_plugin',
      mode: 'reactive' as const,
      description: 'Traceback演示插件',
      enabled: true,
      builtin: false,
    }
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])
    vi.spyOn(pluginsApi, 'testPlugin').mockResolvedValue({
      name: 'tb_demo_plugin',
      mode: 'reactive',
      success: false,
      handled: false,
      duration_ms: 12.5,
      error: 'ZeroDivisionError: division by zero',
      traceback: 'Traceback (most recent call last):\n  File "demo.py", line 42, in handler\n    1/0',
      error_line: 42,
      param_warnings: ['必填参数 密钥 (api_key) 未配置'],
      logs: ['[error] 插件执行异常'],
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('tb_demo_plugin')
    })

    const playBtn = wrapper.findAll('button').find((b) => b.text().includes('调试'))
    expect(playBtn).toBeDefined()
    await playBtn!.trigger('click')

    await vi.waitFor(() => {
      const runBtn = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('执行测试'))
      expect(runBtn).toBeDefined()
      runBtn!.click()
    })

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('必填参数 密钥 (api_key) 未配置')
      expect(document.body.textContent).toContain('第 42 行')
      expect(document.body.textContent).toContain('ZeroDivisionError: division by zero')
      expect(document.body.textContent).toContain('File "demo.py", line 42')
    })
  })

  it('回复分类预设可输入样本并显示宿主校验后的标签', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([{
      name: 'reply_classifier', mode: 'reactive', description: '回复分类', enabled: true, builtin: true,
    }])
    const testPlugin = vi.spyOn(pluginsApi, 'testPlugin').mockResolvedValue({
      name: 'reply_classifier', success: true, handled: true, duration_ms: 10,
      outputs: { reply_classification: 'already_handled' },
    })
    const wrapper = mount(PluginsSettings, { global: { plugins: [i18n] } })
    const button = (label: string) => Array.from(document.body.querySelectorAll('button'))
      .find((item) => item.textContent?.trim() === label)
    await vi.waitFor(() => expect(wrapper.text()).toContain('reply_classifier'))
    await wrapper.findAll('button').find((item) => item.text().includes('调试'))!.trigger('click')
    await vi.waitFor(() => expect(button('回复分类样例')).toBeDefined())
    button('回复分类样例')!.click()
    button('执行测试')!.click()
    await vi.waitFor(() => {
      expect(testPlugin).toHaveBeenCalledWith('reply_classifier', expect.objectContaining({
        text: '今日已经签到，无需重复操作。',
      }), 'mock-token')
      expect(document.body.textContent).toContain('已校验的结构化输出')
      expect(document.body.textContent).toContain('already_handled')
    })
    wrapper.unmount()
  })

  it('源码编辑器安全体检展示安全评分、风险等级与权限越界提示', async () => {
    const mockPlugin: any = {
      name: 'audit_test_plug',
      mode: 'reactive' as const,
      description: '审计测试插件',
      enabled: true,
      builtin: false,
    }
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([mockPlugin])
    vi.spyOn(pluginsApi, 'getPluginSource').mockResolvedValue({
      name: 'audit_test_plug',
      source: 'import os\ndef run(): os.system("id")',
    })
    vi.spyOn(pluginsApi, 'auditPluginSource').mockResolvedValue({
      passed: false,
      score: 40,
      risk_level: 'critical',
      warnings: [
        {
          line: 2,
          column: 15,
          severity: 'critical',
          rule: 'dangerous-system-call:os.system',
          message: '检测到调用高危系统命令 os.system',
        },
      ],
      detected_capabilities: ['network'],
      declared_permissions: [],
      undeclared_capabilities: ['network'],
      can_save_safely: false,
    })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('audit_test_plug')
    })

    const viewBtn = wrapper.findAll('button').find((b) => b.text().includes('查看源码'))
    expect(viewBtn).toBeDefined()
    await viewBtn!.trigger('click')

    await vi.waitFor(() => {
      const editBtn = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('编辑源码'))
      expect(editBtn).toBeDefined()
      editBtn!.click()
    })

    await vi.waitFor(() => {
      const auditBtn = Array.from(document.body.querySelectorAll('button')).find((b) => b.textContent?.includes('安全审计'))
      expect(auditBtn).toBeDefined()
      auditBtn!.click()
    })

    await vi.waitFor(() => {
      expect(document.body.textContent).toContain('40 分')
      expect(document.body.textContent).toContain('高危')
      expect(document.body.textContent).toContain('权限越界告警')
      expect(document.body.textContent).toContain('network')
      expect(document.body.textContent).toContain('检测到调用高危系统命令 os.system')
    })
  })

  it('读取并切换允许加载社区插件开关，保存后自动重载插件', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([])
    vi.spyOn(pluginsApi, 'getPluginDiagnostics').mockResolvedValue({
      total_loaded: 0,
      total_errors: 0,
      load_errors: [],
    })
    // 模拟服务端记忆：保存后回读返回新值，与真实接口行为一致
    let gateValue = false
    const gateReadMock = vi
      .spyOn(settingsApi, 'getGlobalSettings')
      .mockImplementation(async () => ({
        allow_community_plugins: gateValue,
        allow_community_plugins_source: gateValue ? 'file' : 'default',
      }))
    const saveSpy = vi
      .spyOn(settingsApi, 'saveGlobalSettings')
      .mockImplementation(async (_token, payload) => {
        if (typeof payload.allow_community_plugins === 'boolean') {
          gateValue = payload.allow_community_plugins
        }
        return { success: true, message: 'ok' }
      })
    const reloadSpy = vi
      .spyOn(pluginsApi, 'reloadPlugins')
      .mockResolvedValue({ count: 0, plugins: [] })

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    const toggle = await vi.waitFor(() => {
      const el = wrapper.get('[role="switch"][aria-label="允许加载社区插件"]')
      expect(el.attributes('aria-checked')).toBe('false')
      return el
    })

    // 来源展示：默认关闭时应显示「默认」来源文案
    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('来源：默认关闭')
    })

    await toggle.trigger('click')

    await vi.waitFor(() => {
      expect(saveSpy).toHaveBeenCalledWith('mock-token', {
        allow_community_plugins: true,
      })
      expect(reloadSpy).toHaveBeenCalled()
      expect(toggle.attributes('aria-checked')).toBe('true')
    })
    // 保存后来源切换为设置文件
    expect(gateReadMock).toHaveBeenCalled()
    expect(wrapper.text()).toContain('来源：设置文件')
  })

  it('社区插件开关读取失败时提示，不臆断开关值', async () => {
    vi.spyOn(pluginsApi, 'getPlugins').mockResolvedValue([])
    vi.spyOn(pluginsApi, 'getPluginDiagnostics').mockResolvedValue({
      total_loaded: 0,
      total_errors: 0,
      load_errors: [],
    })
    vi.spyOn(settingsApi, 'getGlobalSettings').mockRejectedValue(new Error('boom'))

    const wrapper = mount(PluginsSettings, {
      global: { plugins: [i18n] },
    })

    await vi.waitFor(() => {
      expect(wrapper.text()).toContain('读取社区插件开关失败，当前状态未知')
    })
    // 状态未知时开关不可操作，避免基于默认值反推出错误的保存值
    const toggle = wrapper.get('[role="switch"][aria-label="允许加载社区插件"]')
    expect(toggle.attributes('disabled')).toBeDefined()
  })
})
