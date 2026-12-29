import { onMounted, shallowRef, ref, type InjectionKey } from 'vue'
import { getAIConfig, type AIConfig, type AIProviderType } from '../lib/api/settings'
import { getAuthToken } from '../lib/api/core'

export interface ResolvedGroupReplyConfig {
  source: 'primary' | 'reply'
  has_config: boolean
  endpoint_fingerprint: string
  provider?: AIProviderType | null
  base_url?: string | null
  model?: string | null
  api_key_decrypt_failed: boolean
  error_code?: string | null
}

// 同一份配置用于卡片确认、预览失败后的刷新和整个表单的保存校验。
export function useGroupReplyConfig() {
  const config = shallowRef<AIConfig>()
  const loading = ref(true)

  async function refresh() {
    loading.value = true
    config.value = undefined
    try {
      config.value = await getAIConfig(getAuthToken())
    } catch {
      // 未取得配置时禁止确认和保存，卡片提供重试入口。
      config.value = undefined
    } finally {
      loading.value = false
    }
  }
  onMounted(refresh)
  return { config, loading, refresh }
}

export const groupReplyConfigKey: InjectionKey<ReturnType<typeof useGroupReplyConfig>> = Symbol('groupReplyConfig')

/** 统一解析群聊回复实际生效的端点（优先消费服务端权威 effective_reply_ai）。 */
export function resolveEffectiveGroupReplyConfig(ai: AIConfig | undefined): ResolvedGroupReplyConfig | undefined {
  if (!ai) return undefined
  if (ai.effective_reply_ai) {
    return {
      source: ai.effective_reply_ai.source,
      has_config: !!ai.effective_reply_ai.has_config,
      endpoint_fingerprint: ai.effective_reply_ai.endpoint_fingerprint || '',
      provider: ai.effective_reply_ai.provider ?? undefined,
      base_url: ai.effective_reply_ai.base_url ?? null,
      model: ai.effective_reply_ai.model ?? null,
      api_key_decrypt_failed: !!ai.effective_reply_ai.api_key_decrypt_failed,
      error_code: ai.effective_reply_ai.error_code ?? null,
    }
  }
  return {
    source: 'primary',
    has_config: !!ai.has_config,
    endpoint_fingerprint: ai.endpoint_fingerprint || '',
    provider: ai.provider,
    base_url: ai.base_url ?? null,
    model: ai.model ?? null,
    api_key_decrypt_failed: !!ai.api_key_decrypt_failed,
    error_code: null,
  }
}

export function groupReplyConsent(ai: AIConfig | undefined, chatId?: number) {
  const effective = resolveEffectiveGroupReplyConfig(ai)
  if (!effective?.has_config || effective.api_key_decrypt_failed || !effective.provider || !effective.model || !effective.endpoint_fingerprint || !chatId) return
  return {
    confirmedProvider: effective.provider,
    confirmedModel: effective.model,
    confirmedEndpointFingerprint: effective.endpoint_fingerprint,
    confirmedChatId: chatId,
  }
}
