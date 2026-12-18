import { request } from './core'
import type { ApiSchema } from './openapi-types'
import type { FlowStep, RawTaskAction } from '../types'

export type DebugAction = (RawTaskAction & {
  source_message_id?: number
  source_message_revision?: string
  source_button_index?: number
}) | { action: 'DELAY'; delay_seconds: number | string }
export type DebugNextStep = Omit<ApiSchema<'DebugNextStep'>, 'action'> & { action: DebugAction }
export type DebugResult = ApiSchema<'DebugStepResult'>
export type DebugMessage = ApiSchema<'DebugMessage'>
export type DebugButton = ApiSchema<'DebugButton'>
export type DebugSession = Omit<ApiSchema<'DebugSessionOut'>, 'actions' | 'next_step' | 'last_result'> & {
  actions: DebugAction[]
  next_step?: DebugNextStep | null
  last_result?: DebugResult | null
}
export type DebugDisposition = ApiSchema<'DebugResolve'>['disposition']
type DebugCreate = Omit<ApiSchema<'DebugCreate'>, 'actions'> & { actions?: DebugAction[] }
type DebugEdit = Omit<ApiSchema<'DebugEdit'>, 'actions'> & { actions: DebugAction[] }
type DebugExport = Omit<ApiSchema<'DebugExport'>, 'actions' | 'steps'> & {
  actions?: RawTaskAction[]
  steps?: FlowStep[]
}

const base = '/sign-tasks/debug/sessions'
const sessionPath = (id: string) => `${base}/${encodeURIComponent(id)}`
// 一张卡可能包含 3600 秒回复等待、300 秒延时和动作执行预算。
const STEP_TIMEOUT_MS = 75 * 60_000

export const createDebugSession = (payload: DebugCreate) =>
  request<DebugSession>(base, { method: 'POST', body: JSON.stringify(payload) })

export const getDebugSession = (id: string) =>
  request<DebugSession>(sessionPath(id), { cache: 'no-store' })

export const editDebugActions = (id: string, payload: DebugEdit) =>
  request<DebugSession>(`${sessionPath(id)}/actions`, { method: 'PUT', body: JSON.stringify(payload) })

export const stepDebugSession = (id: string, payload: ApiSchema<'DebugExecute'>) =>
  request<DebugSession>(
    `${sessionPath(id)}/step`, { method: 'POST', body: JSON.stringify(payload) }, undefined, STEP_TIMEOUT_MS,
  )

export const resolveDebugStep = (id: string, payload: ApiSchema<'DebugResolve'>) =>
  request<DebugSession>(`${sessionPath(id)}/resolve`, { method: 'POST', body: JSON.stringify(payload) })

export const cancelDebugSession = (id: string, payload: ApiSchema<'DebugVersion'>) =>
  request<DebugSession>(`${sessionPath(id)}/cancel`, { method: 'POST', body: JSON.stringify(payload) })

export const exportDebugSession = (id: string) =>
  request<DebugExport>(`${sessionPath(id)}/export`, { cache: 'no-store' })
