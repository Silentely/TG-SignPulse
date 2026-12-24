import { request } from './core'
import type { ApiSchema } from './openapi-types'

export type TaskTemplate = Omit<ApiSchema<'TemplateOut'>, 'fields'> & {
  fields?: Record<string, unknown>
}
export type TemplateTaskReference = ApiSchema<'TemplateTaskReference'>
type TemplateUpdate = Omit<ApiSchema<'TemplateUpdate'>, 'fields'> & {
  fields?: Record<string, unknown>
}
type TemplateSyncResult = Omit<ApiSchema<'TemplateSyncResult'>, 'template'> & {
  template: TaskTemplate
}

const templatesPath = '/task-templates'

export function createTaskTemplate(payload: Omit<ApiSchema<'TemplateCreate'>, 'fields'> & {
  fields: Record<string, unknown>
}) {
  return request<TaskTemplate>(templatesPath, { method: 'POST', body: JSON.stringify(payload) })
}

export function listTaskTemplates() {
  return request<TaskTemplate[]>(templatesPath, { cache: 'no-store' })
}

export function listTemplateTaskReferences(id: string) {
  return request<TemplateTaskReference[]>(`${templatesPath}/${encodeURIComponent(id)}/tasks`, {
    cache: 'no-store',
  })
}

export function duplicateTaskTemplate(id: string) {
  return request<TaskTemplate>(`${templatesPath}/${encodeURIComponent(id)}/duplicate`, {
    method: 'POST',
  })
}

export function updateTaskTemplate(id: string, payload: TemplateUpdate) {
  return request<TemplateSyncResult>(`${templatesPath}/${encodeURIComponent(id)}`, {
    method: 'PUT',
    body: JSON.stringify(payload),
  })
}

export interface TemplateSharePayload {
  schema_version: number
  kind: string
  name: string
  description: string
  fields: Record<string, unknown>
}

export function exportTaskTemplate(id: string) {
  return request<TemplateSharePayload>(`${templatesPath}/${encodeURIComponent(id)}/export`, {
    cache: 'no-store',
  })
}

export function importTaskTemplate(payload: Record<string, unknown>) {
  return request<TaskTemplate>(`${templatesPath}/import`, {
    method: 'POST',
    body: JSON.stringify(payload),
  })
}
