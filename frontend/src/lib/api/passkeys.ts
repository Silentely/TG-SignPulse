import type { TokenResponse } from '../types'
import type {
  AssertionCredentialJSON, CreationOptionsJSON, RegistrationCredentialJSON, RequestOptionsJSON,
} from '../webauthn'
import { request } from './core'
import type { ApiSchema } from './openapi-types'

export type PasskeyOut = Omit<ApiSchema<'PasskeyOut'>, 'last_used_at'> & {
  last_used_at: string | null
}

export type PasskeyStepUp = ApiSchema<'StepUp'>

interface PasskeyOptions<Options> {
  ceremony_id: string
  options: Options
}

interface PasskeyResponse<Credential> {
  ceremony_id: string
  credential: Credential
}

const USER_PASSKEYS = '/user/passkeys'
const AUTH_PASSKEY = '/auth/passkey'

export const getPasskeyStatus = () =>
  request<ApiSchema<'PasskeyStatusResponse'>>(`${AUTH_PASSKEY}/status`)

export const registerPasskeyOptions = (payload: PasskeyStepUp, token?: string) =>
  request<PasskeyOptions<CreationOptionsJSON>>(`${USER_PASSKEYS}/options`, {
    method: 'POST',
    body: JSON.stringify(payload),
  }, token)

export const registerPasskey = (payload: PasskeyResponse<RegistrationCredentialJSON> & { name?: string }, token?: string) =>
  request<PasskeyOut>(USER_PASSKEYS, {
    method: 'POST',
    body: JSON.stringify(payload),
  }, token)

export const listPasskeys = (token?: string) =>
  request<PasskeyOut[]>(USER_PASSKEYS, {}, token)

export const renamePasskey = (id: number, name: string, token?: string) =>
  request<PasskeyOut>(`${USER_PASSKEYS}/${id}`, {
    method: 'PATCH',
    body: JSON.stringify({ name }),
  }, token)

export const revokePasskey = async (id: number, payload: PasskeyStepUp, token?: string): Promise<void> => {
  await request<void>(`${USER_PASSKEYS}/${id}`, {
    method: 'DELETE',
    body: JSON.stringify(payload),
  }, token)
}

export const loginPasskeyOptions = (signal?: AbortSignal) =>
  request<PasskeyOptions<RequestOptionsJSON>>(`${AUTH_PASSKEY}/options`, { method: 'POST', signal })

export const verifyPasskeyLogin = (payload: PasskeyResponse<AssertionCredentialJSON>, signal?: AbortSignal) =>
  request<TokenResponse>(`${AUTH_PASSKEY}/verify`, {
    method: 'POST',
    body: JSON.stringify(payload),
    signal,
  })
