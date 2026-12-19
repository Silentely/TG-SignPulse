import { afterEach, describe, expect, it, vi } from 'vitest'
import {
  base64urlToBytes, bytesToBase64url, decodeCreationOptions, decodeRequestOptions,
  getWebAuthnErrorKey, isWebAuthnSupported, serializeAssertionCredential, serializeRegistrationCredential,
} from '../lib/webauthn'

const buffer = (...bytes: number[]) => new Uint8Array(bytes).buffer
const credentialsDescriptor = Object.getOwnPropertyDescriptor(navigator, 'credentials')

afterEach(() => {
  if (credentialsDescriptor) Object.defineProperty(navigator, 'credentials', credentialsDescriptor)
  else Reflect.deleteProperty(navigator, 'credentials')
  vi.unstubAllGlobals()
})

describe('WebAuthn', () => {
  it('round-trips unpadded base64url and subarrays', () => {
    const allBytes = Uint8Array.from({ length: 256 }, (_, i) => i)
    expect(base64urlToBytes(bytesToBase64url(allBytes))).toEqual(allBytes)
    expect(bytesToBase64url(new Uint8Array([0, 251, 255, 0]).subarray(1, 3))).toBe('-_8')
    expect(base64urlToBytes('-_8')).toEqual(new Uint8Array([251, 255]))
    expect(bytesToBase64url(buffer())).toBe('')
  })

  it('converts registration options and preserves authenticator settings', () => {
    expect(decodeCreationOptions({
      challenge: 'AQ',
      rp: { id: 'example.test', name: 'Example' },
      user: { id: 'Ag', name: 'admin', displayName: 'Admin' },
      pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
      excludeCredentials: [{ id: 'Aw', type: 'public-key', transports: ['usb'] }],
      authenticatorSelection: { residentKey: 'required', userVerification: 'required' },
    })).toEqual({
      challenge: buffer(1),
      rp: { id: 'example.test', name: 'Example' },
      user: { id: buffer(2), name: 'admin', displayName: 'Admin' },
      pubKeyCredParams: [{ type: 'public-key', alg: -7 }],
      excludeCredentials: [{ id: buffer(3), type: 'public-key', transports: ['usb'] }],
      authenticatorSelection: { residentKey: 'required', userVerification: 'required' },
    })
  })

  it('converts assertion options including an empty allowCredentials list', () => {
    expect(decodeRequestOptions({
      challenge: 'AQ', rpId: 'example.test', allowCredentials: [], userVerification: 'required',
    })).toEqual({ challenge: buffer(1), rpId: 'example.test', allowCredentials: [], userVerification: 'required' })
    expect(decodeRequestOptions({
      challenge: 'AQ', allowCredentials: [{ id: 'Ag', type: 'public-key' }],
    }).allowCredentials).toEqual([{ id: buffer(2), type: 'public-key' }])
  })

  it('serializes attestation and reads transports when the browser supplies them', () => {
    const response = { clientDataJSON: buffer(2), attestationObject: buffer(3) }
    const credential = { id: 'AQ', rawId: buffer(1), type: 'public-key' }
    expect(serializeRegistrationCredential({
      ...credential, response: { ...response, getTransports: () => ['internal', 'hybrid'] },
    } as unknown as PublicKeyCredential)).toEqual({
      id: 'AQ', rawId: 'AQ', type: 'public-key',
      response: { clientDataJSON: 'Ag', attestationObject: 'Aw', transports: ['internal', 'hybrid'] },
    })
    expect(serializeRegistrationCredential({
      ...credential, response,
    } as unknown as PublicKeyCredential).response.transports).toBeUndefined()
  })

  it.each([[buffer(5), 'BQ'], [null, null]])('serializes assertions including the optional user handle', (userHandle, encoded) => {
    expect(serializeAssertionCredential({
      id: 'AQ', rawId: buffer(1), type: 'public-key',
      response: { clientDataJSON: buffer(2), authenticatorData: buffer(3), signature: buffer(4), userHandle },
    } as unknown as PublicKeyCredential)).toEqual({
      id: 'AQ', rawId: 'AQ', type: 'public-key',
      response: { clientDataJSON: 'Ag', authenticatorData: 'Aw', signature: 'BA', userHandle: encoded },
    })
  })

  it('requires a secure context, the constructor and credential methods', () => {
    vi.stubGlobal('PublicKeyCredential', class {})
    vi.stubGlobal('isSecureContext', true)
    Object.defineProperty(navigator, 'credentials', {
      configurable: true,
      value: { create: vi.fn(), get: vi.fn() },
    })
    expect(isWebAuthnSupported()).toBe(true)
    vi.stubGlobal('isSecureContext', false)
    expect(isWebAuthnSupported()).toBe(false)
    vi.stubGlobal('isSecureContext', true)
    Object.defineProperty(navigator, 'credentials', {
      configurable: true,
      value: { get: vi.fn() },
    })
    expect(isWebAuthnSupported()).toBe(false)
    vi.stubGlobal('PublicKeyCredential', undefined)
    expect(isWebAuthnSupported()).toBe(false)
  })

  it.each([
    ['NotAllowedError', 'cancelled'],
    ['AbortError', 'cancelled'],
    ['InvalidStateError', 'alreadyRegistered'],
    ['SecurityError', 'security'],
    ['NotSupportedError', 'unsupported'],
    ['ConstraintError', 'constraint'],
  ])('maps %s to a localized message', (name, key) => {
    expect(getWebAuthnErrorKey(new DOMException('', name))).toBe(`passkey.errors.${key}`)
    expect(getWebAuthnErrorKey(new Error(name))).toBeUndefined()
  })
})
