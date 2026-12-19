import { flushPromises, mount } from '@vue/test-utils'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ref } from 'vue'
import Login from '../views/Login.vue'
import { mockI18nPassthrough } from './composable-test-utils'
import { resetPasskeyStatusCacheForTests } from '../lib/passkey-status'

const mocks = vi.hoisted(() => ({
  login: vi.fn(), getPasskeyStatus: vi.fn(), loginPasskeyOptions: vi.fn(), verifyPasskeyLogin: vi.fn(),
  setToken: vi.fn(), replace: vi.fn().mockResolvedValue(undefined),
}))
vi.mock('../lib/api', () => mocks)
vi.mock('vue-router', () => ({ useRouter: () => ({ replace: mocks.replace }) }))
vi.mock('../stores/auth', () => ({ useAuthStore: () => ({
  isAuthenticated: false, isTokenExpired: () => true, setToken: mocks.setToken,
}) }))
vi.mock('../composables/useI18n', () => ({ useI18n: () => mockI18nPassthrough() }))
vi.mock('../composables/useTheme', () => ({ useTheme: () => ({ isDark: ref(false), toggleTheme: vi.fn() }) }))

const credentialGet = vi.fn()
const credentialsDescriptor = Object.getOwnPropertyDescriptor(navigator, 'credentials')
const mounted: ReturnType<typeof mount>[] = []
const selector = '[data-testid="login-passkey"]'

async function render() {
  const wrapper = mount(Login)
  mounted.push(wrapper)
  await flushPromises()
  return wrapper
}

beforeEach(() => {
  vi.clearAllMocks()
  resetPasskeyStatusCacheForTests()
  vi.stubGlobal('isSecureContext', true)
  vi.stubGlobal('PublicKeyCredential', class {})
  Object.defineProperty(navigator, 'credentials', {
    configurable: true,
    value: { get: credentialGet, create: vi.fn() },
  })
  credentialGet.mockReset()
  mocks.getPasskeyStatus.mockReset().mockResolvedValue({ enabled: true })
  mocks.loginPasskeyOptions.mockReset().mockResolvedValue({
    ceremony_id: 'login-id',
    options: { challenge: 'AQ', rpId: 'example.test', allowCredentials: [], userVerification: 'required' },
  })
  mocks.verifyPasskeyLogin.mockReset().mockResolvedValue({ access_token: 'passkey-token', token_type: 'bearer' })
})

afterEach(() => {
  mounted.splice(0).forEach(wrapper => wrapper.unmount())
  if (credentialsDescriptor) Object.defineProperty(navigator, 'credentials', credentialsDescriptor)
  else Reflect.deleteProperty(navigator, 'credentials')
  vi.restoreAllMocks()
  vi.unstubAllGlobals()
})

describe('Passkey login', () => {
  it('shows the optional action without requesting a challenge ahead of time', async () => {
    const wrapper = await render()
    expect(wrapper.get(selector).text()).toBe('login.passkey.action')
    expect(mocks.loginPasskeyOptions).not.toHaveBeenCalled()
  })

  it('hides the action when disabled or status fails', async () => {
    mocks.getPasskeyStatus.mockResolvedValueOnce({ enabled: false }).mockRejectedValueOnce(new Error('offline'))
    expect((await render()).find(selector).exists()).toBe(false)
    const offline = await render()
    expect(offline.find(selector).exists()).toBe(false)
    expect(offline.find('[role="alert"]').exists()).toBe(false)
  })

  it.each(['isSecureContext', 'PublicKeyCredential'])('hides the action without %s', async capability => {
    vi.stubGlobal(capability, undefined)
    expect((await render()).find(selector).exists()).toBe(false)
    expect(mocks.getPasskeyStatus).not.toHaveBeenCalled()
  })

  it('verifies an assertion, stores the token and redirects to the dashboard', async () => {
    const byte = new Uint8Array([1]).buffer
    credentialGet.mockResolvedValue({
      id: 'AQ', rawId: byte, type: 'public-key',
      response: { clientDataJSON: byte, authenticatorData: byte, signature: byte, userHandle: byte },
    })
    const wrapper = await render()
    await wrapper.get(selector).trigger('click')
    await flushPromises()
    expect(credentialGet).toHaveBeenCalledWith({
      publicKey: { challenge: byte, rpId: 'example.test', allowCredentials: [], userVerification: 'required' },
      signal: expect.any(AbortSignal),
    })
    expect(mocks.verifyPasskeyLogin).toHaveBeenCalledWith({
      ceremony_id: 'login-id',
      credential: {
        id: 'AQ', rawId: 'AQ', type: 'public-key',
        response: { clientDataJSON: 'AQ', authenticatorData: 'AQ', signature: 'AQ', userHandle: 'AQ' },
      },
    }, expect.any(AbortSignal))
    expect(mocks.setToken).toHaveBeenCalledWith('passkey-token')
    expect(mocks.replace).toHaveBeenCalledWith('/dashboard')
    expect(mocks.login).not.toHaveBeenCalled()
  })

  it('shows a cancellation status and blocks duplicate requests while waiting', async () => {
    let cancel!: (reason: unknown) => void
    credentialGet.mockReturnValue(new Promise((_, reject) => { cancel = reject }))
    const wrapper = await render()
    await wrapper.get(selector).trigger('click')
    expect(wrapper.get(selector).attributes('disabled')).toBeDefined()
    await wrapper.get(selector).trigger('click')
    expect(mocks.loginPasskeyOptions).toHaveBeenCalledOnce()
    cancel(new DOMException('', 'NotAllowedError'))
    await flushPromises()
    expect(wrapper.get('[role="status"]').text()).toBe('passkey.errors.cancelled')
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(mocks.verifyPasskeyLogin).not.toHaveBeenCalled()
    expect(wrapper.get(selector).attributes('disabled')).toBeUndefined()
  })

  it('aborts the browser request on unmount', async () => {
    credentialGet.mockImplementationOnce(({ signal }: CredentialRequestOptions) =>
      new Promise((_, reject) => signal?.addEventListener('abort', () => {
        reject(new DOMException('', 'AbortError'))
      }, { once: true })),
    )
    const wrapper = await render()
    await wrapper.get(selector).trigger('click')
    const signal = credentialGet.mock.calls[0]?.[0]?.signal as AbortSignal
    expect(signal.aborted).toBe(false)
    mounted.pop()
    wrapper.unmount()
    await flushPromises()
    expect(signal.aborted).toBe(true)
    expect(mocks.verifyPasskeyLogin).not.toHaveBeenCalled()
  })

  it.each([
    [Object.assign(new Error('PASSKEY_INVALID'), { status: 401 }), 'login.passkey.invalid'],
    [Object.assign(new Error('Too many attempts'), { status: 429 }), 'passkey.errors.rateLimited'],
    [new DOMException('', 'SecurityError'), 'passkey.errors.security'],
  ])('presents a friendly failure for %s', async (error, message) => {
    mocks.loginPasskeyOptions.mockRejectedValueOnce(error)
    const wrapper = await render()
    await wrapper.get(selector).trigger('click')
    await flushPromises()
    expect(wrapper.get('[role="alert"]').text()).toBe(message)
    expect(mocks.setToken).not.toHaveBeenCalled()
  })

  it('allows password login and hides the action during second-factor verification', async () => {
    mocks.login.mockResolvedValueOnce({ requires_totp: true })
    const wrapper = await render()
    await wrapper.get('#login-username').setValue('admin')
    await wrapper.get('#login-password').setValue('test-password')
    await wrapper.get('form').trigger('submit')
    await flushPromises()
    expect(wrapper.find(selector).exists()).toBe(false)
    expect(wrapper.find('#login-totp').exists()).toBe(true)
    expect(mocks.loginPasskeyOptions).not.toHaveBeenCalled()
  })
})
