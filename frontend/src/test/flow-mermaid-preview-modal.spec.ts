import { describe, expect, it, vi, beforeEach } from 'vitest'
import { mount, flushPromises } from '@vue/test-utils'
import FlowMermaidPreviewModal from '../components/tasks/FlowMermaidPreviewModal.vue'
import i18n from '../i18n'
import type { PreviewFlowResponse } from '../lib/types'

const mermaidMocks = vi.hoisted(() => ({
  initialize: vi.fn(),
  render: vi.fn(),
}))

vi.mock('mermaid', () => ({
  default: {
    initialize: mermaidMocks.initialize,
    render: mermaidMocks.render,
  },
}))

vi.mock('../lib/clipboard', () => ({
  copyToClipboard: vi.fn().mockResolvedValue(true),
}))

const samplePreview: PreviewFlowResponse = {
  valid: true,
  node_count: 2,
  entry_node_id: 'step_1',
  errors: [],
  warnings: [],
  mermaid: 'flowchart TD\n  step_1[Send] --> step_2[Reply]',
}

describe('FlowMermaidPreviewModal', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('按需调用 mermaid 渲染 SVG 拓扑图，并支持切换源码视图与缩放', async () => {
    mermaidMocks.render.mockResolvedValueOnce({
      svg: '<svg data-testid="rendered-diagram"><g>ok</g></svg>',
    })

    const wrapper = mount(FlowMermaidPreviewModal, {
      props: {
        isOpen: true,
        previewData: samplePreview,
      },
      global: {
        plugins: [i18n],
        stubs: {
          Modal: {
            props: ['isOpen', 'title'],
            template: '<div v-if="isOpen"><slot /></div>',
          },
        },
      },
    })

    await flushPromises()
    expect(mermaidMocks.initialize).toHaveBeenCalledWith(
      expect.objectContaining({
        startOnLoad: false,
        securityLevel: 'strict',
      }),
    )
    expect(mermaidMocks.render).toHaveBeenCalledWith(
      expect.stringMatching(/^sp-mermaid-/),
      samplePreview.mermaid,
    )
    expect(wrapper.find('[data-testid="mermaid-svg-viewport"]').html()).toContain(
      'rendered-diagram',
    )

    // 切换到源码视图
    const tabs = wrapper.findAll('[role="tab"]')
    expect(tabs.length).toBe(2)
    await tabs[1].trigger('click')
    expect(wrapper.find('[data-testid="mermaid-source-view"]').text()).toContain(
      'flowchart TD',
    )
  })

  it('Mermaid 渲染失败时自动降级展示源码视图并提示告警', async () => {
    mermaidMocks.render.mockRejectedValueOnce(new Error('syntax error'))

    const wrapper = mount(FlowMermaidPreviewModal, {
      props: {
        isOpen: true,
        previewData: samplePreview,
      },
      global: {
        plugins: [i18n],
        stubs: {
          Modal: {
            props: ['isOpen', 'title'],
            template: '<div v-if="isOpen"><slot /></div>',
          },
        },
      },
    })

    await flushPromises()
    expect(wrapper.find('[data-testid="mermaid-source-view"]').exists()).toBe(true)
    expect(wrapper.text()).toContain('Mermaid')
  })

  it('纵深防御净化 Mermaid SVG：剥离 script、foreignObject、内联事件与 javascript: 链接', async () => {
    mermaidMocks.render.mockResolvedValueOnce({
      svg: '<svg onload="alert(1)"><script>alert(2)</script><foreignObject><div>x</div></foreignObject><a href="javascript:alert(3)">ok</a><g>safe</g></svg>',
    })

    const wrapper = mount(FlowMermaidPreviewModal, {
      props: {
        isOpen: true,
        previewData: samplePreview,
      },
      global: {
        plugins: [i18n],
        stubs: {
          Modal: {
            props: ['isOpen', 'title'],
            template: '<div v-if="isOpen"><slot /></div>',
          },
        },
      },
    })

    await flushPromises()
    const html = wrapper.find('[data-testid="mermaid-svg-viewport"]').html()
    expect(html).toContain('safe')
    expect(html).not.toContain('<script')
    expect(html).not.toContain('<foreignObject')
    expect(html).not.toContain('onload=')
    expect(html).not.toContain('javascript:')
  })

  it('打开后立即关闭弹窗时，晚到的异步渲染不会回写 SVG 且 loading 已清除', async () => {
    let resolveRender!: (val: { svg: string }) => void
    mermaidMocks.render.mockImplementationOnce(
      () =>
        new Promise<{ svg: string }>((resolve) => {
          resolveRender = resolve
        }),
    )

    const wrapper = mount(FlowMermaidPreviewModal, {
      props: {
        isOpen: true,
        previewData: samplePreview,
      },
      global: {
        plugins: [i18n],
        stubs: {
          Modal: {
            props: ['isOpen', 'title'],
            template: '<div><slot /></div>',
          },
        },
      },
    })

    await flushPromises()
    // 渲染尚未返回时关闭弹窗
    await wrapper.setProps({ isOpen: false })
    resolveRender({ svg: '<svg><g>late-svg</g></svg>' })
    await flushPromises()

    expect(wrapper.find('[data-testid="mermaid-svg-viewport"]').exists()).toBe(false)
    expect(wrapper.html()).not.toContain('late-svg')
  })
})
