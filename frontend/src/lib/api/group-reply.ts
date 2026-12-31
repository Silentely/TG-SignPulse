import { getAuthToken, LONG_TIMEOUT_MS, request } from './core'
import type { ApiSchema } from './openapi-types'

const path = '/sign-tasks/ai-group-reply'

// Pydantic v1 生成的契约未标记 nullable。显式传 null 表示关闭间隔，省略则由服务端默认 25 天。
type PreviewRequest = Omit<ApiSchema<'AiGroupReplyPreviewRequest'>, 'remind_after_days'> & {
  remind_after_days?: number | null
}

export function previewGroupReply(body: PreviewRequest) {
  return request<ApiSchema<'AiGroupReplyPreviewResponse'>>(
    path + '/preview', { method: 'POST', body: JSON.stringify(body) }, getAuthToken(), LONG_TIMEOUT_MS,
  )
}

export function confirmGroupReply(body: ApiSchema<'AiGroupReplyConfirmRequest'>) {
  return request<ApiSchema<'AiGroupReplyConfirmResponse'>>(
    path + '/confirm', { method: 'POST', body: JSON.stringify(body) }, getAuthToken(), LONG_TIMEOUT_MS,
  )
}

export function getGroupReplyStatus(account: string, chatId: number) {
  const query = new URLSearchParams({ account_name: account, chat_id: String(chatId) })
  return request<ApiSchema<'AiGroupReplyStatusResponse'>>(path + '/status?' + query, {}, getAuthToken())
}
