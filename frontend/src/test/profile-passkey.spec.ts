import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils'
import { createPinia } from 'pinia'
import { defineComponent } from 'vue'
import i18n from '../i18n'
import UserProfileModal from '../components/settings/UserProfileModal.vue'
import { useAuthStore } from '../stores/auth'
import * as api from '../lib/api'
import { isWebAuthnSupported } from '../lib/webauthn'
import { resetPasskeyStatusCacheForTests } from '../lib/passkey-status'

const mocks = vi.hoisted(() => ({
  push: vi.fn(),
  create: vi.fn(),
  confirm: vi.fn(),
  success: vi.fn(),
}))

vi.mock('vue-router', () => ({ useRouter: () => ({ push: mocks.push }) }))
vi.mock('../composables/useConfirm', () => ({ useConfirm: () => ({ confirm: mocks.confirm }) }))
vi.mock('../composables/useToast', () => ({ useToast: () => ({ success: mocks.success }) }))
vi.mock('../lib/webauthn', async (importOriginal) => ({
  ...await importOriginal<typeof import('../lib/webauthn')>(),
  isWebAuthnSupported: vi.fn(),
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
  getPasskeyStatus: vi.fn(),
  listPasskeys: vi.fn(),
  registerPasskeyOptions: vi.fn(),
  registerPasskey: vi.fn(),
  renamePasskey: vi.fn(),
  revokePasskey: vi.fn(),
}))

const modalStub = defineComponent({
  props: { isOpen: Boolean },
  emits: ['close'],
  template: `
    <div v-if="isOpen">
      <button type="button" data-testid="close-modal" @click="$emit('close')">close</button>
      <slot />
    </div>
  `,
})
const passkey: api.PasskeyOut = {
  id: 4,
  name: 'Personal phone',
  aaguid: '00000000-0000-0000-0000-000000000000',
  transports: ['internal'],
  backup_eligible: true,
  backup_state: true,
  created_at: '2026-12-18T12:00:00',
  last_used_at: null,
}
const select = {
  tab: '[data-testid="profile-passkey-tab"]',
  totpTab: 'button[role="tab"]',
  add: '[data-testid="add-passkey"]',
  rename: '[data-testid="rename-passkey"]',
  revoke: '[data-testid="revoke-passkey"]',
  list: '[data-testid="passkey-list"]',
  submit: '[data-testid="submit-passkey-action"]',
  form: '#profile-passkey-panel form',
  name: '#profile-passkey-name',
  password: '#profile-passkey-password',
  code: '#profile-passkey-code',
}
const wrappers: VueWrapper[] = []
const credentialsDescriptor = Object.getOwnPropertyDescriptor(navigator, 'credentials')
const sessionToken = 'profile-test-session'
const currentPassword = 'profile-test-password'
const recoveryCode = 'ABCD-EFGH'

function render(isOpen = true) {
  const pinia = createPinia()
  const auth = useAuthStore(pinia)
  auth.setToken(sessionToken)
  const wrapper = mount(UserProfileModal, {
    props: { isOpen },
    global: { plugins: [i18n, pinia], stubs: { Modal: modalStub } },
  })
  wrappers.push(wrapper)
  return { wrapper, auth }
}

async function openPasskeys() {
  const mounted = render()
  await flushPromises()
  await mounted.wrapper.get(select.tab).trigger('click')
  await flushPromises()
  return mounted
}

async function openTotp(wrapper: VueWrapper) {
  const tab = wrapper.findAll(select.totpTab).find(item => item.text() === i18n.global.t('profile.totp'))
  await tab!.trigger('click')
  await flushPromises()
}

beforeEach(() => {
  vi.resetAllMocks()
  resetPasskeyStatusCacheForTests()
  Object.defineProperty(navigator, 'credentials', {
    configurable: true,
    value: { create: mocks.create },
  })
  vi.mocked(isWebAuthnSupported).mockReturnValue(true)
  vi.mocked(api.getPasskeyStatus).mockResolvedValue({ enabled: true })
  vi.mocked(api.getTOTPStatus).mockResolvedValue({ enabled: true, recovery_codes_remaining: 8 })
  vi.mocked(api.setupTOTP).mockResolvedValue({ enabled: false, secret: '' })
  vi.mocked(api.fetchTOTPQRCode).mockResolvedValue('blob:profile-passkey-test')
  vi.mocked(api.listPasskeys).mockResolvedValue([])
  vi.mocked(api.registerPasskeyOptions).mockResolvedValue({
    ceremony_id: 'registration',
    options: {
      rp: { id: 'localhost', name: 'TG SignPulse' },
      challenge: 'AQ',
      user: { id: 'Ag', name: 'admin', displayName: 'admin' },
      pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
    },
  })
  mocks.create.mockResolvedValue({
    type: 'public-key',
    id: 'Aw',
    rawId: new Uint8Array([3]).buffer,
    response: {
      clientDataJSON: new Uint8Array([4]).buffer,
      attestationObject: new Uint8Array([5]).buffer,
      getTransports: () => ['internal'],
    },
  })
})

afterEach(() => {
  wrappers.splice(0).forEach(wrapper => wrapper.unmount())
  if (credentialsDescriptor) Object.defineProperty(navigator, 'credentials', credentialsDescriptor)
  else Reflect.deleteProperty(navigator, 'credentials')
})

describe('profile passkeys', () => {
  it('always shows the passkey tab and explains how to enable it when disabled or unsupported', async () => {
    const { wrapper } = render()
    await flushPromises()
    expect(wrapper.find(select.tab).exists()).toBe(true)
    expect(api.listPasskeys).not.toHaveBeenCalled()
    expect(api.getTOTPStatus).not.toHaveBeenCalled()

    await wrapper.setProps({ isOpen: false })
    vi.mocked(api.getPasskeyStatus).mockResolvedValueOnce({ enabled: false })
    await wrapper.setProps({ isOpen: true })
    await flushPromises()
    expect(wrapper.find(select.tab).exists()).toBe(true)
    await wrapper.get(select.tab).trigger('click')
    await flushPromises()
    const disabledNotice = wrapper.get('[data-testid="passkey-disabled-notice"]')
    expect(disabledNotice.text()).toContain('APP_PASSKEY_ENABLED=1')
    expect(disabledNotice.text()).toContain('APP_PASSKEY_RP_ID')
    expect(disabledNotice.text()).toContain('APP_PASSKEY_ORIGINS')
    expect(api.listPasskeys).not.toHaveBeenCalled()

    await wrapper.setProps({ isOpen: false })
    vi.mocked(isWebAuthnSupported).mockReturnValue(false)
    vi.mocked(api.getPasskeyStatus).mockClear()
    await wrapper.setProps({ isOpen: true })
    await flushPromises()
    expect(wrapper.find(select.tab).exists()).toBe(true)
    await wrapper.get(select.tab).trigger('click')
    await flushPromises()
    expect(wrapper.get('[data-testid="passkey-unsupported-notice"]').text())
      .toBe(i18n.global.t('profile.passkeys.unsupported'))
    expect(api.getPasskeyStatus).not.toHaveBeenCalled()
  })

  it('shows a retryable status error if the public status request fails', async () => {
    vi.mocked(api.getPasskeyStatus).mockRejectedValueOnce(new Error('network'))
    const { wrapper } = render()
    await flushPromises()
    await wrapper.get(select.tab).trigger('click')
    await flushPromises()
    const alert = wrapper.get('[role="alert"]')
    expect(alert.text()).toContain(i18n.global.t('profile.passkeys.statusFailed'))
    expect(api.listPasskeys).not.toHaveBeenCalled()

    vi.mocked(api.getPasskeyStatus).mockResolvedValueOnce({ enabled: true })
    await alert.get('button').trigger('click')
    await flushPromises()
    expect(wrapper.find(select.add).exists()).toBe(true)
  })

  it('renders the cached passkey panel immediately on reopen while refreshing in the background', async () => {
    const { wrapper } = render()
    await flushPromises()
    expect(wrapper.find(select.tab).exists()).toBe(true)

    await wrapper.setProps({ isOpen: false })
    let resolveStatus!: (result: Awaited<ReturnType<typeof api.getPasskeyStatus>>) => void
    vi.mocked(api.getPasskeyStatus).mockReturnValueOnce(
      new Promise((resolve) => { resolveStatus = resolve }),
    )
    await wrapper.setProps({ isOpen: true })
    // 刷新请求尚未返回时，通行密钥面板已凭缓存即时挂载
    expect(wrapper.find(select.add).exists()).toBe(true)
    expect(api.getPasskeyStatus).toHaveBeenCalledTimes(2)

    resolveStatus({ enabled: false })
    await flushPromises()
    expect(wrapper.find(select.add).exists()).toBe(false)
    await wrapper.get(select.tab).trigger('click')
    await flushPromises()
    expect(wrapper.find('[data-testid="passkey-disabled-notice"]').exists()).toBe(true)
  })

  it('lists the name, dates and backup status when the tab is opened', async () => {
    vi.mocked(api.listPasskeys).mockResolvedValueOnce([passkey])
    const { wrapper } = await openPasskeys()
    expect(api.listPasskeys).toHaveBeenCalledWith(sessionToken)
    const list = wrapper.get(select.list)
    expect(list.text()).toContain(passkey.name)
    expect(list.get('time').attributes('datetime')).toBe('2026-12-18T12:00:00Z')
    expect(list.text()).toContain('从未使用')
    expect(list.text()).toContain('已备份')
  })

  it('refreshes an empty list after adding a named passkey with password and recovery code', async () => {
    vi.mocked(api.listPasskeys).mockResolvedValueOnce([]).mockResolvedValueOnce([passkey])
    vi.mocked(api.registerPasskey).mockResolvedValueOnce(passkey)
    const { wrapper } = await openPasskeys()
    expect(wrapper.text()).toContain('尚未添加通行密钥')
    await wrapper.get(select.add).trigger('click')
    expect(wrapper.text()).toContain('两分钟内无法重复使用')
    expect(wrapper.get(select.submit).attributes('disabled')).toBeDefined()

    await wrapper.get(select.name).setValue(passkey.name)
    await wrapper.get(select.password).setValue(currentPassword)
    expect(wrapper.get(select.submit).attributes('disabled')).toBeDefined()
    await wrapper.get(select.code).setValue('12345')
    expect(wrapper.get(select.code).attributes('aria-invalid')).toBe('true')
    expect(wrapper.get(select.submit).attributes('disabled')).toBeDefined()
    await wrapper.get(select.form).trigger('submit')
    expect(api.registerPasskeyOptions).not.toHaveBeenCalled()
    await wrapper.get(select.code).setValue(recoveryCode)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    expect(api.registerPasskeyOptions).toHaveBeenCalledWith(
      { password: currentPassword, totp_code: recoveryCode }, sessionToken,
    )
    expect(mocks.create).toHaveBeenCalledWith(expect.objectContaining({
      publicKey: expect.objectContaining({ challenge: new Uint8Array([1]).buffer }),
    }))
    expect(api.registerPasskey).toHaveBeenCalledWith({
      ceremony_id: 'registration',
      name: passkey.name,
      credential: {
        type: 'public-key',
        id: 'Aw',
        rawId: 'Aw',
        response: { clientDataJSON: 'BA', attestationObject: 'BQ', transports: ['internal'] },
      },
    }, sessionToken)
    expect(api.listPasskeys).toHaveBeenCalledTimes(2)
    expect(wrapper.get(select.list).text()).toContain(passkey.name)
    expect(wrapper.find(select.password).exists()).toBe(false)
  })

  it('allows a default name and omits the second factor when it is disabled', async () => {
    vi.mocked(api.getTOTPStatus).mockResolvedValue({ enabled: false, recovery_codes_remaining: 0 })
    vi.mocked(api.registerPasskey).mockResolvedValueOnce(passkey)
    const { wrapper } = await openPasskeys()
    await wrapper.get(select.add).trigger('click')
    await wrapper.get(select.password).setValue(currentPassword)
    expect(wrapper.find(select.code).exists()).toBe(false)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    expect(api.registerPasskeyOptions).toHaveBeenCalledWith({ password: currentPassword }, sessionToken)
    expect(api.getTOTPStatus).toHaveBeenCalledTimes(1)
    expect(vi.mocked(api.registerPasskey).mock.calls[0]?.[0]).not.toHaveProperty('name')
  })

  it('keeps the name and asks for fresh verification when another session enables TOTP', async () => {
    const status = vi.mocked(api.getTOTPStatus)
    status.mockResolvedValueOnce({ enabled: false, recovery_codes_remaining: 0 })
    let resolveStatus!: (result: Awaited<ReturnType<typeof api.getTOTPStatus>>) => void
    status.mockReturnValueOnce(new Promise(resolve => { resolveStatus = resolve }))
    vi.mocked(api.registerPasskeyOptions)
      .mockRejectedValueOnce(Object.assign(new Error('PASSKEY_INVALID'), { status: 401 }))
    vi.mocked(api.registerPasskey).mockResolvedValueOnce(passkey)
    const { wrapper } = await openPasskeys()
    await wrapper.get(select.add).trigger('click')
    await wrapper.get(select.name).setValue(passkey.name)
    await wrapper.get(select.password).setValue(currentPassword)
    expect(wrapper.find(select.code).exists()).toBe(false)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    expect(api.registerPasskeyOptions).toHaveBeenNthCalledWith(1, { password: currentPassword }, sessionToken)
    expect(status).toHaveBeenCalledTimes(2)
    expect(wrapper.get('[role="status"]').text()).toBe(i18n.global.t('common.loading'))
    expect(wrapper.get(select.submit).attributes('disabled')).toBeDefined()
    expect(mocks.create).not.toHaveBeenCalled()

    resolveStatus({ enabled: true, recovery_codes_remaining: 8 })
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toBe(i18n.global.t('profile.passkeys.totpStatusChanged'))
    expect((wrapper.get(select.password).element as HTMLInputElement).value).toBe('')
    expect((wrapper.get(select.name).element as HTMLInputElement).value).toBe(passkey.name)
    expect(wrapper.get(select.submit).attributes('disabled')).toBeDefined()
    expect(api.setupTOTP).not.toHaveBeenCalled()
    expect(api.fetchTOTPQRCode).not.toHaveBeenCalled()

    await wrapper.get(select.password).setValue(currentPassword)
    await wrapper.get(select.code).setValue(recoveryCode)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()
    expect(api.registerPasskeyOptions).toHaveBeenNthCalledWith(2,
      { password: currentPassword, totp_code: recoveryCode }, sessionToken,
    )
    expect(api.registerPasskey).toHaveBeenCalledWith(expect.objectContaining({ name: passkey.name }), sessionToken)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
  })

  it('retries a failed status refresh and resumes revocation with the newly required TOTP', async () => {
    const status = vi.mocked(api.getTOTPStatus)
    status.mockResolvedValueOnce({ enabled: false, recovery_codes_remaining: 0 })
      .mockRejectedValueOnce(new Error('network'))
      .mockResolvedValueOnce({ enabled: true, recovery_codes_remaining: 8 })
    vi.mocked(api.listPasskeys).mockResolvedValueOnce([passkey])
    vi.mocked(api.revokePasskey)
      .mockRejectedValueOnce(Object.assign(new Error('PASSKEY_INVALID'), { status: 401 }))
      .mockResolvedValueOnce()
    const { wrapper, auth } = await openPasskeys()
    await wrapper.get(select.revoke).trigger('click')
    await wrapper.get(select.password).setValue(currentPassword)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    expect(api.revokePasskey).toHaveBeenNthCalledWith(1, passkey.id, { password: currentPassword }, sessionToken)
    const statusError = wrapper.get('[role="alert"]')
    expect(statusError.text()).toContain('无法获取两步验证状态')
    expect(wrapper.get(select.submit).attributes('disabled')).toBeDefined()
    expect(auth.token).toBe(sessionToken)

    await statusError.get('button').trigger('click')
    await flushPromises()
    expect(status).toHaveBeenCalledTimes(3)
    expect(status).toHaveBeenLastCalledWith(sessionToken)
    expect(api.setupTOTP).not.toHaveBeenCalled()
    expect(api.fetchTOTPQRCode).not.toHaveBeenCalled()
    expect(wrapper.get('[role="alert"]').text()).toBe(i18n.global.t('profile.passkeys.totpStatusChanged'))
    expect((wrapper.get(select.password).element as HTMLInputElement).value).toBe('')

    await wrapper.get(select.password).setValue(currentPassword)
    await wrapper.get(select.code).setValue('123\u00a0456')
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()
    expect(api.revokePasskey).toHaveBeenNthCalledWith(2, passkey.id,
      { password: currentPassword, totp_code: '123456' }, sessionToken,
    )
    expect(auth.token).toBeNull()
    expect(mocks.push).toHaveBeenCalledWith('/login')
  })

  it('prepares a QR code when another session disables TOTP', async () => {
    vi.mocked(api.getTOTPStatus)
      .mockResolvedValueOnce({ enabled: true, recovery_codes_remaining: 8 })
      .mockResolvedValue({ enabled: false, recovery_codes_remaining: 0 })
    vi.mocked(api.registerPasskeyOptions)
      .mockRejectedValueOnce(Object.assign(new Error('PASSKEY_INVALID'), { status: 401 }))
    const { wrapper } = await openPasskeys()
    await wrapper.get(select.add).trigger('click')
    await wrapper.get(select.password).setValue(currentPassword)
    await wrapper.get(select.code).setValue('123456')
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()
    expect(wrapper.find(select.code).exists()).toBe(false)
    expect(api.setupTOTP).not.toHaveBeenCalled()

    await openTotp(wrapper)
    expect(wrapper.get('img').attributes('src')).toBe('blob:profile-passkey-test')
  })

  it('refreshes the recovery code count after cancelling browser registration', async () => {
    vi.mocked(api.getTOTPStatus)
      .mockResolvedValueOnce({ enabled: true, recovery_codes_remaining: 8 })
      .mockResolvedValue({ enabled: true, recovery_codes_remaining: 7 })
    mocks.create.mockResolvedValueOnce(null)
    const { wrapper } = await openPasskeys()
    await wrapper.get(select.add).trigger('click')
    await wrapper.get(select.password).setValue(currentPassword)
    await wrapper.get(select.code).setValue(recoveryCode)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    await openTotp(wrapper)
    expect(wrapper.get('[data-testid="recovery-codes-remaining"]').text()).toBe('7')
  })

  it('renames a passkey and refreshes the list', async () => {
    const renamed = { ...passkey, name: 'Office laptop' }
    vi.mocked(api.listPasskeys).mockResolvedValueOnce([passkey]).mockResolvedValueOnce([renamed])
    vi.mocked(api.renamePasskey).mockResolvedValueOnce(renamed)
    const { wrapper } = await openPasskeys()
    await wrapper.get(select.rename).trigger('click')
    await wrapper.get(select.name).setValue(renamed.name)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    expect(api.renamePasskey).toHaveBeenCalledWith(passkey.id, renamed.name, sessionToken)
    expect(api.listPasskeys).toHaveBeenCalledTimes(2)
    expect(wrapper.get(select.list).text()).toContain(renamed.name)
  })

  it('clears the token and returns to login only after revocation succeeds', async () => {
    vi.mocked(api.listPasskeys).mockResolvedValueOnce([passkey])
    vi.mocked(api.revokePasskey).mockRejectedValueOnce(new Error('PASSKEY_INVALID')).mockResolvedValueOnce()
    const { wrapper, auth } = await openPasskeys()
    await wrapper.get(select.revoke).trigger('click')
    expect(wrapper.text()).toContain('所有设备上的当前会话都会失效')
    await wrapper.get(select.password).setValue(currentPassword)
    await wrapper.get(select.code).setValue('123456')
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    expect(wrapper.get('[role="alert"]').text()).toContain('验证失败')
    expect(auth.token).toBe(sessionToken)
    expect(mocks.push).not.toHaveBeenCalled()

    await wrapper.get(select.password).setValue(currentPassword)
    await wrapper.get(select.code).setValue(recoveryCode)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    expect(api.revokePasskey).toHaveBeenLastCalledWith(
      passkey.id, { password: currentPassword, totp_code: recoveryCode }, sessionToken,
    )
    expect(auth.token).toBeNull()
    expect(mocks.success).toHaveBeenCalledWith('通行密钥已撤销，请重新登录。')
    expect(mocks.push).toHaveBeenCalledWith('/login')
  })

  it('reports a registration cancellation and clears the submitted step-up fields', async () => {
    mocks.create.mockRejectedValueOnce(new DOMException('cancelled', 'NotAllowedError'))
    const { wrapper } = await openPasskeys()
    await wrapper.get(select.add).trigger('click')
    await wrapper.get(select.password).setValue(currentPassword)
    await wrapper.get(select.code).setValue(recoveryCode)
    await wrapper.get(select.form).trigger('submit')
    await flushPromises()

    expect(wrapper.get('[role="status"]').text()).toContain('已取消或超时')
    expect((wrapper.get(select.password).element as HTMLInputElement).value).toBe('')
    expect((wrapper.get(select.code).element as HTMLInputElement).value).toBe('')
    expect(api.registerPasskey).not.toHaveBeenCalled()
  })

  it('uses the profile dirty guard for unsaved passkey changes', async () => {
    const { wrapper } = await openPasskeys()
    await wrapper.get(select.add).trigger('click')
    await wrapper.get(select.name).setValue('Draft')
    mocks.confirm.mockResolvedValueOnce(false)
    await wrapper.get('[data-testid="close-modal"]').trigger('click')
    await flushPromises()
    expect(mocks.confirm).toHaveBeenCalledTimes(1)
    expect(wrapper.emitted('close')).toBeUndefined()

    mocks.confirm.mockResolvedValueOnce(true)
    await wrapper.get('[data-testid="close-modal"]').trigger('click')
    await flushPromises()
    expect(wrapper.emitted('close')).toHaveLength(1)
  })
})
