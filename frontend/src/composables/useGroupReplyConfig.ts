import { onMounted, shallowRef, ref, type InjectionKey } from 'vue'
import { getAIConfig, type AIConfig } from '../lib/api/settings'
import { getAuthToken } from '../lib/api/core'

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

export function groupReplyConsent(ai: AIConfig | undefined, chatId?: number) {
  if (!ai?.has_config || ai.api_key_decrypt_failed || !ai.provider || !ai.model || !ai.endpoint_fingerprint || !chatId) return
  return {
    confirmedProvider: ai.provider,
    confirmedModel: ai.model,
    confirmedEndpointFingerprint: ai.endpoint_fingerprint,
    confirmedChatId: chatId,
  }
}
