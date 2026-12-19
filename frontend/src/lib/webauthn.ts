type DescriptorJSON = Omit<PublicKeyCredentialDescriptor, 'id'> & { id: string }

export type CreationOptionsJSON = Omit<PublicKeyCredentialCreationOptions, 'challenge' | 'user' | 'excludeCredentials'> & {
  challenge: string
  user: Omit<PublicKeyCredentialUserEntity, 'id'> & { id: string }
  excludeCredentials?: DescriptorJSON[]
}

export type RequestOptionsJSON = Omit<PublicKeyCredentialRequestOptions, 'challenge' | 'allowCredentials'> & {
  challenge: string
  allowCredentials?: DescriptorJSON[]
}

interface CredentialJSON {
  id: string
  rawId: string
  type: string
}

export interface RegistrationCredentialJSON extends CredentialJSON {
  response: {
    clientDataJSON: string
    attestationObject: string
    transports?: string[]
  }
}

export interface AssertionCredentialJSON extends CredentialJSON {
  response: {
    clientDataJSON: string
    authenticatorData: string
    signature: string
    userHandle: string | null
  }
}

export function base64urlToBytes(value: string): Uint8Array<ArrayBuffer> {
  return Uint8Array.from(atob(value.replace(/-/g, '+').replace(/_/g, '/')), char => char.charCodeAt(0))
}

export function bytesToBase64url(value: ArrayBuffer | Uint8Array): string {
  const bytes = value instanceof Uint8Array ? value : new Uint8Array(value)
  const binary = Array.from(bytes, byte => String.fromCharCode(byte)).join('')
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

function decodeDescriptor(descriptor: DescriptorJSON): PublicKeyCredentialDescriptor {
  return { ...descriptor, id: base64urlToBytes(descriptor.id).buffer }
}

export function decodeCreationOptions(options: CreationOptionsJSON): PublicKeyCredentialCreationOptions {
  return {
    ...options,
    challenge: base64urlToBytes(options.challenge).buffer,
    user: { ...options.user, id: base64urlToBytes(options.user.id).buffer },
    excludeCredentials: options.excludeCredentials?.map(decodeDescriptor),
  }
}

export function decodeRequestOptions(options: RequestOptionsJSON): PublicKeyCredentialRequestOptions {
  return {
    ...options,
    challenge: base64urlToBytes(options.challenge).buffer,
    allowCredentials: options.allowCredentials?.map(decodeDescriptor),
  }
}

export function serializeRegistrationCredential(credential: PublicKeyCredential): RegistrationCredentialJSON {
  const response = credential.response as AuthenticatorAttestationResponse
  return {
    id: credential.id,
    rawId: bytesToBase64url(credential.rawId),
    type: credential.type,
    response: {
      clientDataJSON: bytesToBase64url(response.clientDataJSON),
      attestationObject: bytesToBase64url(response.attestationObject),
      transports: response.getTransports?.(),
    },
  }
}

export function serializeAssertionCredential(credential: PublicKeyCredential): AssertionCredentialJSON {
  const response = credential.response as AuthenticatorAssertionResponse
  return {
    id: credential.id,
    rawId: bytesToBase64url(credential.rawId),
    type: credential.type,
    response: {
      clientDataJSON: bytesToBase64url(response.clientDataJSON),
      authenticatorData: bytesToBase64url(response.authenticatorData),
      signature: bytesToBase64url(response.signature),
      userHandle: response.userHandle === null ? null : bytesToBase64url(response.userHandle),
    },
  }
}

export function isWebAuthnSupported(): boolean {
  return typeof window !== 'undefined'
    && window.isSecureContext === true
    && typeof window.PublicKeyCredential === 'function'
    && typeof window.navigator.credentials?.create === 'function'
    && typeof window.navigator.credentials?.get === 'function'
}

export function getWebAuthnErrorKey(error: unknown): string | undefined {
  if (!(error instanceof DOMException)) return undefined
  switch (error.name) {
    case 'NotAllowedError':
    case 'AbortError':
      return 'passkey.errors.cancelled'
    case 'InvalidStateError':
      return 'passkey.errors.alreadyRegistered'
    case 'SecurityError':
      return 'passkey.errors.security'
    case 'NotSupportedError':
      return 'passkey.errors.unsupported'
    case 'ConstraintError':
      return 'passkey.errors.constraint'
    default:
      return undefined
  }
}
