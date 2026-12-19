import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { defineComponent, h, nextTick } from 'vue'
import { createPinia, setActivePinia } from 'pinia'
import i18n from '../i18n'
import UserProfileModal from '../components/settings/UserProfileModal.vue'
import { useAuthStore } from '../stores/auth'
import * as api from '../lib/api'
import { copyToClipboard } from '../lib/clipboard'
import { downloadBlob } from '../lib/download'

const toastMocks = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }))

vi.mock('../components/Modal.vue', () => ({
  default: defineComponent({
    name: 'ModalStub',
    props: { isOpen: Boolean },
    emits: ['close', 'shortcut-submit'],
    setup(props, { slots }) {
      return () =>
        props.isOpen
          ? h('div', { 'data-testid': 'modal-stub' }, [slots.default?.(), slots.footer?.()])
          : null
    },
  }),
}))

vi.mock('../lib/api', () => ({
  changePassword: vi.fn(),
  changeUsername: vi.fn(),
  getTOTPStatus: vi.fn(),
  setupTOTP: vi.fn(),
  fetchTOTPQRCode: vi.fn(),
  enableTOTP: vi.fn(),
  disableTOTP: vi.fn(),
  regenerateRecoveryCodes: vi.fn(),
  getPasskeyStatus: vi.fn().mockResolvedValue({ enabled: false }),
}))

vi.mock('../lib/clipboard', () => ({ copyToClipboard: vi.fn() }))
vi.mock('../lib/download', () => ({ downloadBlob: vi.fn() }))
vi.mock('../composables/useToast', () => ({
  useToast: () => ({
    success: toastMocks.success,
    error: toastMocks.error,
    info: vi.fn(),
    dismiss: vi.fn(),
    clear: vi.fn(),
  }),
}))

const RECOVERY_CODES = [
  'ABCD-EFGH',
  'JKLM-NPQR',
  'STUV-WXYZ',
  '2345-6789',
  'ABCD-2345',
  'EFGH-6789',
  'JKLM-2345',
  'NPQR-6789',
]

const wrappers: VueWrapper[] = []

async function settle() {
  await flushPromises()
  await nextTick()
}

function mountModal(isOpen = false) {
  const pinia = createPinia()
  setActivePinia(pinia)
  useAuthStore().setToken('test-token')
  const wrapper = mount(UserProfileModal, {
    props: { isOpen },
    global: { plugins: [i18n, pinia] },
  })
  wrappers.push(wrapper)
  return wrapper
}

async function switchToTotp(wrapper: VueWrapper) {
  const tab = wrapper.findAll('button[role="tab"]').find((item) => item.text().includes('两步验证'))
  expect(tab).toBeTruthy()
  await tab!.trigger('click')
  await settle()
}

async function openTotpTab(wrapper: VueWrapper) {
  await wrapper.setProps({ isOpen: true })
  await settle()
  await switchToTotp(wrapper)
}

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(api.getTOTPStatus).mockResolvedValue({
    enabled: true,
    recovery_codes_remaining: 5,
  })
  vi.mocked(copyToClipboard).mockResolvedValue(true)
})

afterEach(() => {
  wrappers.splice(0).forEach((wrapper) => wrapper.unmount())
  document.body.innerHTML = ''
})

describe('UserProfileModal TOTP recovery codes', () => {
  it('shows remaining count and regenerates codes after password confirmation', async () => {
    const wrapper = mountModal()
    await openTotpTab(wrapper)

    expect(wrapper.get('[data-testid="recovery-codes-remaining"]').text()).toBe('5')
    expect(wrapper.find('[data-testid="recovery-codes-panel"]').exists()).toBe(false)

    await wrapper.get('[data-testid="regenerate-recovery-toggle"]').trigger('click')
    const confirm = wrapper.get('[data-testid="regenerate-recovery-confirm"]')
    expect((confirm.element as HTMLButtonElement).disabled).toBe(true)

    vi.mocked(api.getTOTPStatus).mockResolvedValue({
      enabled: true,
      recovery_codes_remaining: 8,
    })
    vi.mocked(api.regenerateRecoveryCodes).mockResolvedValue({
      success: true,
      message: 'ok',
      recovery_codes: RECOVERY_CODES,
      recovery_codes_remaining: 8,
    })

    await wrapper.get('#profile-regenerate-password').setValue('current-password')
    await confirm.trigger('click')
    await settle()

    expect(api.regenerateRecoveryCodes).toHaveBeenCalledWith('test-token', 'current-password')
    expect(wrapper.find('[data-testid="recovery-codes-panel"]').exists()).toBe(true)
    const codeNodes = wrapper.findAll('[data-testid="recovery-codes-panel"] code')
    expect(codeNodes.map((node) => node.text())).toEqual(RECOVERY_CODES)
    expect(wrapper.get('[data-testid="recovery-codes-remaining"]').text()).toBe('8')

    await wrapper.get('[data-testid="copy-recovery-codes"]').trigger('click')
    await settle()
    expect(copyToClipboard).toHaveBeenCalledWith(RECOVERY_CODES.join('\n'))
    expect(toastMocks.success).toHaveBeenCalled()

    await wrapper.get('[data-testid="download-recovery-codes"]').trigger('click')
    expect(downloadBlob).toHaveBeenCalledTimes(1)
    expect(vi.mocked(downloadBlob).mock.calls[0][1]).toBe('tg-signpulse-recovery-codes.txt')

    await wrapper.get('[data-testid="recovery-codes-dismiss"]').trigger('click')
    expect(wrapper.find('[data-testid="recovery-codes-panel"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="recovery-codes-remaining"]').text()).toBe('8')
  })

  it('keeps recovery codes hidden when regeneration finishes after closing', async () => {
    const wrapper = mountModal()
    await openTotpTab(wrapper)

    let complete!: (result: Awaited<ReturnType<typeof api.regenerateRecoveryCodes>>) => void
    vi.mocked(api.regenerateRecoveryCodes).mockReturnValueOnce(
      new Promise((resolve) => { complete = resolve }),
    )
    await wrapper.get('[data-testid="regenerate-recovery-toggle"]').trigger('click')
    await wrapper.get('#profile-regenerate-password').setValue('current-password')
    await wrapper.get('[data-testid="regenerate-recovery-confirm"]').trigger('click')
    await wrapper.setProps({ isOpen: false })
    complete({
      success: true,
      message: 'ok',
      recovery_codes: RECOVERY_CODES,
      recovery_codes_remaining: 8,
    })
    await settle()

    await openTotpTab(wrapper)
    expect(wrapper.find('[data-testid="recovery-codes-panel"]').exists()).toBe(false)
  })

  it('displays recovery codes once after enabling and clears them when closed', async () => {
    vi.mocked(api.getTOTPStatus)
      .mockResolvedValueOnce({ enabled: false, recovery_codes_remaining: 0 })
      .mockResolvedValue({ enabled: true, recovery_codes_remaining: 8 })
    vi.mocked(api.setupTOTP).mockResolvedValue({ enabled: false, secret: 'JBSWY3DPEHPK3PXP' })
    vi.mocked(api.fetchTOTPQRCode).mockResolvedValue('blob:mock-qr')
    vi.mocked(api.enableTOTP).mockResolvedValue({
      success: true,
      message: 'ok',
      recovery_codes: RECOVERY_CODES,
    })

    const wrapper = mountModal()
    await openTotpTab(wrapper)

    expect(wrapper.find('#profile-totp-code-enable').exists()).toBe(true)
    await wrapper.get('#profile-totp-code-enable').setValue('123456')
    await wrapper.get('[data-testid="enable-totp-button"]').trigger('click')
    await settle()

    expect(api.enableTOTP).toHaveBeenCalledWith('test-token', '123456')
    expect(wrapper.find('[data-testid="recovery-codes-panel"]').exists()).toBe(true)
    expect(wrapper.findAll('[data-testid="recovery-codes-panel"] code')).toHaveLength(8)

    // 关闭弹窗后恢复码状态清空；重新打开时只显示剩余数量，不再展示明文
    await wrapper.setProps({ isOpen: false })
    await settle()
    await wrapper.setProps({ isOpen: true })
    await settle()
    await switchToTotp(wrapper)
    expect(wrapper.find('[data-testid="recovery-codes-panel"]').exists()).toBe(false)
    expect(wrapper.get('[data-testid="recovery-codes-remaining"]').text()).toBe('8')
  })
})
