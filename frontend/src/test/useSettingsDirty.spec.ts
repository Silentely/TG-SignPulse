import { describe, it, expect, vi, beforeEach } from 'vitest'
import { defineComponent, ref } from 'vue'
import { mount } from '@vue/test-utils'
import { createPinia, setActivePinia } from 'pinia'
import { useAuthStore } from '../stores/auth'
import {
  createDefaultSettingsFormState,
  dirtySectionEntries,
  maskSecret,
  snapAllSections,
  type AiFormState,
  type TgFormState,
} from '../lib/settings-form'
import { useSettingsAction } from '../composables/useSettingsAction'
import { useSettingsDirty } from '../composables/useSettingsDirty'

const mockToastSuccess = vi.fn()
const mockToastError = vi.fn()
const mockConfirm = vi.fn()

vi.mock('vue-router', () => ({
  onBeforeRouteLeave: vi.fn(),
}))

vi.mock('../composables/useToast', () => ({
  useToast: () => ({
    success: mockToastSuccess,
    error: mockToastError,
    warning: vi.fn(),
    info: vi.fn(),
  }),
}))

vi.mock('../composables/useConfirm', () => ({
  useConfirm: () => ({
    confirm: mockConfirm,
  }),
}))

vi.mock('../composables/useI18n', () => ({
  useI18n: () => ({
    t: (key: string) => key,
  }),
}))

describe('settings-form 新增元数据与 maskSecret', () => {
  it('maskSecret 正确脱敏长密钥与短密钥', () => {
    expect(maskSecret('sk-1234567890abcdef')).toBe('sk-1***********cdef')
    expect(maskSecret('short')).toBe('****')
    expect(maskSecret('  12345678  ')).toBe('****')
  })

  it('dirtySectionEntries 按段元数据映射 sectionId 与标签', () => {
    const s = createDefaultSettingsFormState()
    const tg: TgFormState = { api_id: '', api_hash: '' }
    const ai: AiFormState = {
      provider: 'openai',
      cloudflare_account_id: '',
      cloudflare_account_id_masked: null,
      base_url: '',
      model: 'gpt-5-nano',
      api_key: '',
      api_key_masked: null,
      fallback_providers: [],
    }
    const base = snapAllSections(s, tg, ai)
    s.webdavUrl = 'https://dav.example.com'
    s.botChatId = '12345'
    const cur = snapAllSections(s, tg, ai)
    const entries = dirtySectionEntries(base, cur, {
      general: 'G',
      tg: 'TG',
      advanced: 'DATA',
      ai: 'AI',
      bot: 'BOT',
      runtime: 'RT',
    })
    expect(entries).toEqual([
      { section: 'data', label: 'DATA' },
      { section: 'notify', label: 'BOT' },
    ])
  })
})

describe('useSettingsAction', () => {
  beforeEach(() => {
    setActivePinia(createPinia())
    vi.clearAllMocks()
  })

  it('管理 loading 状态并统一捕获错误提示', async () => {
    const auth = useAuthStore()
    auth.setToken('tok-action')
    const loading = ref(false)
    const { runSettingAction } = useSettingsAction()

    const ok = await runSettingAction(
      { loading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      async (token) => {
        expect(loading.value).toBe(true)
        expect(token).toBe('tok-action')
        return 'done'
      },
    )
    expect(ok).toBe('done')
    expect(loading.value).toBe(false)

    const onError = vi.fn()
    const fail = await runSettingAction(
      { loading, fallbackErrorKey: 'settings.saveFailed', requireToken: true, onError },
      async () => {
        throw new Error('boom')
      },
    )
    expect(fail).toBeUndefined()
    expect(loading.value).toBe(false)
    expect(onError).toHaveBeenCalledTimes(1)
    expect(mockToastError).toHaveBeenCalledWith('boom')
  })

  it('requireToken 为 true 且未登录时直接短路', async () => {
    const loading = ref(false)
    const fn = vi.fn()
    const { runSettingAction } = useSettingsAction()

    const res = await runSettingAction(
      { loading, fallbackErrorKey: 'settings.saveFailed', requireToken: true },
      fn,
    )
    expect(res).toBeUndefined()
    expect(fn).not.toHaveBeenCalled()
    expect(loading.value).toBe(false)
  })
})

describe('useSettingsDirty', () => {
  beforeEach(() => {
    vi.clearAllMocks()
  })

  it('追踪分段脏状态并支持单段清理与全量放弃', async () => {
    const reloadAll = vi.fn().mockResolvedValue(undefined)
    mockConfirm.mockResolvedValue(true)

    let exposed!: ReturnType<typeof useSettingsDirty>
    const settings = ref(createDefaultSettingsFormState())
    const tgConfig = ref<TgFormState>({ api_id: '', api_hash: '' })
    const aiConfig = ref<AiFormState>({
      provider: 'openai',
      cloudflare_account_id: '',
      cloudflare_account_id_masked: null,
      base_url: '',
      model: 'gpt-5-nano',
      api_key: '',
      api_key_masked: null,
      fallback_providers: [],
    })

    const Host = defineComponent({
      setup() {
        exposed = useSettingsDirty({ settings, tgConfig, aiConfig, reloadAll })
        return () => null
      },
    })
    const wrapper = mount(Host)

    exposed.markAllClean()
    expect(exposed.isDirty.value).toBe(false)

    settings.value.logDays = 14
    exposed.setJevDirty(true)
    expect(exposed.isDirty.value).toBe(true)
    expect(exposed.dirtySectionItems.value).toEqual([
      { section: 'general', label: 'settings.general' },
      { section: 'jev', label: 'settings.jevConfig' },
    ])

    exposed.markSectionClean('general')
    expect(exposed.dirtySectionItems.value).toEqual([
      { section: 'jev', label: 'settings.jevConfig' },
    ])

    await exposed.discardAllChanges()
    expect(exposed.jevDirty.value).toBe(false)
    expect(reloadAll).toHaveBeenCalledTimes(1)

    wrapper.unmount()
  })
})
