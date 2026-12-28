import { getAuthToken, LONG_TIMEOUT_MS, request } from './core'
import type { ApiSchema } from './openapi-types'

const path = '/sign-tasks/ai-group-reply'

export function previewGroupReply(body: ApiSchema<'AiGroupReplyPreviewRequest'>) {
  return request<ApiSchema<'AiGroupReplyPreviewResponse'>>(
    path + '/preview', { method: 'POST', body: JSON.stringify(body) }, getAuthToken(), LONG_TIMEOUT_MS,
  )
}

export function getGroupReplyStatus(account: string, chatId: number) {
  const query = new URLSearchParams({ account_name: account, chat_id: String(chatId) })
  return request<ApiSchema<'AiGroupReplyStatusResponse'>>(path + '/status?' + query, {}, getAuthToken())
}
