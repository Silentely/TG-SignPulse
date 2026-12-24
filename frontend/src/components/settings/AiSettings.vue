<script setup lang="ts">
/**
 * AI 配置区块：provider / base_url / model / api_key 与备用节点，测试连接按钮。
 * 任务执行策略与 AI 视觉参数已迁至独立卡片 TaskRuntimeSettings。
 */
import { ref } from 'vue'
import { Sparkles, Eye, EyeOff, Plus, X } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import CustomSelect from '../CustomSelect.vue'
import SettingsFieldHint from './SettingsFieldHint.vue'
import type { AiFormState } from '../../lib/settings-form'
import type { AIProviderType } from '../../lib/api/settings'

interface RevealSecrets {
  aiKey: boolean
}

const props = defineProps<{
  /** AI 配置（v-model） */
  aiModelValue: AiFormState
  /** 密钥显隐（仅 aiKey） */
  reveal: Pick<RevealSecrets, 'aiKey'>
  /** AI 保存中 */
  aiLoading?: boolean
  /** 服务端 Key 解密失败（需重填 Key，仍可改 model/base_url） */
  keyDecryptFailed?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:aiModelValue', value: AiFormState): void
  (e: 'save-ai'): void
  (e: 'test-ai'): void
  (e: 'toggle-reveal', key: 'aiKey'): void
}>()

const { t } = useI18n()
const baseUrlChangedNeedsKey = ref(false)

const DEFAULT_BASE_URL_BY_PROVIDER: Record<AIProviderType, string> = {
  openai: 'https://api.openai.com/v1',
  openai_responses: 'https://api.openai.com/v1',
  anthropic: 'https://api.anthropic.com/v1',
  gemini: 'https://generativelanguage.googleapis.com/v1beta',
  cloudflare: '',
}

const DEFAULT_MODEL_BY_PROVIDER: Record<AIProviderType, string> = {
  openai: 'gpt-5-nano',
  openai_responses: 'gpt-5-mini',
  anthropic: 'claude-sonnet-4-20250514',
  gemini: 'gemini-2.5-flash',
  cloudflare: '@cf/meta/llama-3.2-11b-vision-instruct',
}

const updateAi = <K extends keyof AiFormState>(key: K, value: AiFormState[K]) => {
  emit('update:aiModelValue', { ...props.aiModelValue, [key]: value })
}

const onAiInput = (key: keyof AiFormState, e: Event) => {
  const value = (e.target as HTMLInputElement).value
  if (key === 'base_url') {
    const hadMaskedKey = !!props.aiModelValue.api_key_masked
    if (hadMaskedKey && value.trim() !== (props.aiModelValue.base_url || '').trim()) {
      baseUrlChangedNeedsKey.value = true
      emit('update:aiModelValue', {
        ...props.aiModelValue,
        base_url: value,
        api_key: '',
        api_key_masked: null,
      })
      return
    }
  }
  if (key === 'api_key' && value.trim()) {
    baseUrlChangedNeedsKey.value = false
  }
  updateAi(key, value as never)
}

const onAllowPrivateChange = (e: Event) => {
  updateAi('allow_private_endpoints', (e.target as HTMLInputElement).checked)
}

const onProviderChange = (provider: AIProviderType) => {
  const prevProvider = (props.aiModelValue.provider || 'openai') as AIProviderType
  const currentModel = props.aiModelValue.model || ''
  const isDefaultOrCf =
    !currentModel ||
    currentModel.startsWith('@cf/') ||
    Object.values(DEFAULT_MODEL_BY_PROVIDER).includes(currentModel)
  const nextModel = isDefaultOrCf ? DEFAULT_MODEL_BY_PROVIDER[provider] : currentModel
  const nextBaseUrl =
    provider === 'cloudflare'
      ? ''
      : (props.aiModelValue.base_url?.includes('api.cloudflare.com') ? '' : props.aiModelValue.base_url)
  if (prevProvider !== provider && props.aiModelValue.api_key_masked) {
    baseUrlChangedNeedsKey.value = true
  }
  emit('update:aiModelValue', {
    ...props.aiModelValue,
    provider,
    model: nextModel,
    base_url: nextBaseUrl,
    ...(prevProvider !== provider ? { api_key: '', api_key_masked: null } : {}),
  })
}

type FallbackProvider = AiFormState['fallback_providers'][number]

const fallbackProviders = (): FallbackProvider[] =>
  props.aiModelValue.fallback_providers || []

const updateFallbackProvider = (
  index: number,
  key: keyof FallbackProvider,
  value: string,
) => {
  const next = fallbackProviders().map((p, i) => {
    if (i !== index) return p
    if (key === 'base_url' && p.api_key_masked && value.trim() !== (p.base_url || '').trim()) {
      return { ...p, base_url: value, api_key: '', api_key_masked: null }
    }
    return { ...p, [key]: value }
  })
  updateAi('fallback_providers', next)
}

const addFallbackProvider = () => {
  updateAi('fallback_providers', [
    ...fallbackProviders(),
    { provider: 'openai', base_url: '', model: '', api_key: '', api_key_masked: null },
  ])
}

const removeFallbackProvider = (index: number) => {
  updateAi(
    'fallback_providers',
    fallbackProviders().filter((_, i) => i !== index),
  )
}
</script>

<template>
  <section class="ui-card p-6">
    <div class="mb-5 border-b border-[var(--sp-border)] pb-3 flex items-start sm:items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <span class="ui-section-icon shrink-0" aria-hidden="true"><Sparkles class="w-3.5 h-3.5" /></span>
        <h2 class="text-base font-semibold text-[var(--sp-text)] break-words sm:truncate" :title="t('settings.aiConfig')">{{ t('settings.aiConfig') }}</h2>
      </div>
      <div class="flex items-center gap-2 shrink-0">
        <span id="ai-test-saved-note" class="text-[10px] text-[var(--sp-text-muted)] hidden sm:inline">{{ t('settings.testAiSavedNote') }}</span>
        <button
          type="button"
          class="ui-btn-secondary !px-3 !py-1 !text-xs shrink-0"
          :title="t('settings.testAiSavedNote')"
          aria-describedby="ai-test-saved-note"
          :disabled="aiLoading"
          @click="emit('test-ai')"
        >
          {{ t('settings.testConnection') }}
        </button>
      </div>
    </div>
    <div class="space-y-4">
      <!-- 提供商类型选择 -->
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-provider">{{ t('settings.aiProvider') }}</label>
        <CustomSelect
          id="ai-provider"
          :model-value="aiModelValue.provider || 'openai'"
          :aria-label="t('settings.aiProvider')"
          :options="[
            { label: t('settings.aiProviderOpenAI'), value: 'openai' },
            { label: t('settings.aiProviderOpenAIResponses'), value: 'openai_responses' },
            { label: t('settings.aiProviderAnthropic'), value: 'anthropic' },
            { label: t('settings.aiProviderGemini'), value: 'gemini' },
            { label: t('settings.aiProviderCloudflare'), value: 'cloudflare' },
          ]"
          @update:model-value="(val) => onProviderChange(String(val) as AIProviderType)"
        />
      </div>

      <!-- Cloudflare 账户 ID（仅在 cloudflare 时展示） -->
      <div v-if="aiModelValue.provider === 'cloudflare'" class="space-y-1.5">
        <label class="ui-label" for="ai-cf-account-id">{{ t('settings.cloudflareAccountId') }}</label>
        <input
          id="ai-cf-account-id"
          :value="aiModelValue.cloudflare_account_id"
          @input="onAiInput('cloudflare_account_id', $event)"
          type="text"
          :placeholder="aiModelValue.cloudflare_account_id_masked ? aiModelValue.cloudflare_account_id_masked : t('settings.cloudflareAccountIdPlaceholder')"
          class="ui-input font-mono"
        />
        <SettingsFieldHint :text="t('settings.cloudflareAccountIdHint')" />
      </div>

      <!-- Base URL（非 cloudflare 时展示，cloudflare 端点由 Account ID 自动拼接） -->
      <div v-else class="space-y-1.5">
        <label class="ui-label" for="ai-base-url">{{ t('settings.apiBaseUrl') }}</label>
        <input
          id="ai-base-url"
          :value="aiModelValue.base_url"
          @input="onAiInput('base_url', $event)"
          type="text"
          :placeholder="DEFAULT_BASE_URL_BY_PROVIDER[(aiModelValue.provider || 'openai') as AIProviderType]"
          class="ui-input"
        >
        <label class="inline-flex items-center gap-2 text-xs text-[var(--sp-text-secondary)] cursor-pointer select-none pt-1">
          <input
            id="ai-allow-private"
            type="checkbox"
            :checked="!!aiModelValue.allow_private_endpoints"
            @change="onAllowPrivateChange"
            class="rounded border-[var(--sp-border)]"
          >
          <span>{{ t('settings.aiAllowPrivateEndpoints') }}</span>
        </label>
      </div>

      <!-- 模型名称：按 provider 显示默认模型，但允许填写自定义模型 -->
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-model">
          {{ aiModelValue.provider === 'cloudflare' ? t('settings.aiModelCloudflare') : t('settings.aiModelOpenAI') }}
        </label>
        <input
          id="ai-model"
          :value="aiModelValue.model"
          @input="onAiInput('model', $event)"
          type="text"
          :placeholder="DEFAULT_MODEL_BY_PROVIDER[(aiModelValue.provider || 'openai') as AIProviderType]"
          class="ui-input"
        />
      </div>

      <!-- API Key / Token -->
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-api-key">{{ aiModelValue.provider === 'cloudflare' ? t('settings.cloudflareApiToken') : t('settings.apiKey') }}</label>
        <div class="relative">
          <input
            id="ai-api-key"
            :value="aiModelValue.api_key"
            @input="onAiInput('api_key', $event)"
            :type="reveal.aiKey ? 'text' : 'password'"
            :placeholder="aiModelValue.provider === 'cloudflare'
              ? (aiModelValue.api_key_masked
                ? `${t('settings.cloudflareApiTokenKeepHint')} (${aiModelValue.api_key_masked})`
                : t('settings.cloudflareApiTokenPlaceholder'))
              : (aiModelValue.api_key_masked ? aiModelValue.api_key_masked : 'sk-...')"
            class="ui-input pr-10"
          >
          <button type="button" class="absolute right-2 top-1/2 -translate-y-1/2 p-1 text-[var(--sp-text-muted)] hover:text-[var(--sp-text-secondary)]" :aria-label="reveal.aiKey ? t('settings.hideSecret') : t('settings.showSecret')" @click="emit('toggle-reveal', 'aiKey')">
            <EyeOff v-if="reveal.aiKey" class="w-4 h-4" /><Eye v-else class="w-4 h-4" />
          </button>
        </div>
        <p v-if="baseUrlChangedNeedsKey" class="text-[11px] text-[var(--sp-warning-text)] leading-snug">
          {{ t('settings.aiBaseUrlChangedReenterKey') }}
        </p>
        <SettingsFieldHint v-if="aiModelValue.provider === 'cloudflare'" :text="t('settings.cloudflareApiTokenHint')" />
        <p v-if="keyDecryptFailed" class="text-[11px] text-[var(--sp-warning-text)] leading-snug">
          {{ t('settings.aiKeyDecryptFailed') }}
        </p>
      </div>
      <!-- 备用 AI 节点（故障转移）：主节点失败后按顺序尝试 -->
      <div class="pt-4 border-t border-[var(--sp-border)] space-y-2.5">
        <h3 class="text-sm font-semibold text-[var(--sp-text)]" :title="t('settings.fallbackProvidersDesc')">{{ t('settings.fallbackProviders') }}</h3>
        <div v-for="(p, idx) in fallbackProviders()" :key="idx" class="p-3 bg-[var(--sp-surface-subtle)] border border-[var(--sp-border)] rounded-[var(--sp-radius)] space-y-2">
          <div class="grid grid-cols-1 sm:grid-cols-3 gap-2">
            <CustomSelect
              :model-value="p.provider || 'openai'"
              :aria-label="t('settings.aiProvider')"
              :options="[
                { label: t('settings.aiProviderOpenAI'), value: 'openai' },
                { label: t('settings.aiProviderOpenAIResponses'), value: 'openai_responses' },
                { label: t('settings.aiProviderAnthropic'), value: 'anthropic' },
                { label: t('settings.aiProviderGemini'), value: 'gemini' },
                { label: t('settings.aiProviderCloudflare'), value: 'cloudflare' },
              ]"
              @update:model-value="(val) => updateFallbackProvider(idx, 'provider', String(val))"
            />
            <input
              :value="p.base_url"
              @input="updateFallbackProvider(idx, 'base_url', ($event.target as HTMLInputElement).value)"
              type="text"
              :placeholder="t('settings.apiBaseUrl')"
              class="ui-input"
            />
            <input
              :value="p.model"
              @input="updateFallbackProvider(idx, 'model', ($event.target as HTMLInputElement).value)"
              type="text"
              :placeholder="t('settings.model')"
              class="ui-input"
            />
          </div>
          <div class="flex items-center gap-2">
            <div class="relative flex-1">
              <input
                :value="p.api_key"
                @input="updateFallbackProvider(idx, 'api_key', ($event.target as HTMLInputElement).value)"
                type="password"
                :placeholder="p.api_key_masked ? p.api_key_masked : (t('settings.fallbackApiKeyPlaceholder'))"
                class="ui-input pr-9"
              />
            </div>
            <button
              type="button"
              class="ui-icon-btn shrink-0 hover:!text-[var(--sp-danger-text)] hover:!bg-[var(--sp-danger-soft)] cursor-pointer"
              :aria-label="t('settings.removeFallbackProvider')"
              @click="removeFallbackProvider(idx)"
            >
              <X class="w-4 h-4" />
            </button>
          </div>
        </div>
        <button type="button" class="ui-btn-secondary w-full !px-3 !py-1.5 !text-xs flex items-center justify-center gap-1.5" @click="addFallbackProvider">
          <Plus class="w-3.5 h-3.5" />
          {{ t('settings.addFallbackProvider') }}
        </button>
      </div>
      <div class="pt-2">
        <button type="button" class="ui-btn-primary w-full py-2.5" :disabled="aiLoading" @click="emit('save-ai')">{{ aiLoading ? t('common.saving') : t('settings.saveAiConfig') }}</button>
      </div>
    </div>
  </section>
</template>
