<script setup lang="ts">
/**
 * 任务执行策略区块：执行超时、账号冷却、流程重试、历史保留、AI 视觉参数。
 * 从 AI 卡中抽出，独立保存（saveAiRuntime 提交 buildAiRuntimePayload）。
 */
import { Settings2 } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import CustomSelect from '../CustomSelect.vue'
import SettingsFieldHint from './SettingsFieldHint.vue'
import {
  parseNumberInputValue,
  type SettingsFormState,
} from '../../lib/settings-form'

const props = defineProps<{
  /** 全局表单状态（v-model） */
  modelValue: SettingsFormState
  /** 保存中 */
  loading?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: SettingsFormState): void
  (e: 'save'): void
}>()

const { t } = useI18n()

const update = <K extends keyof SettingsFormState>(key: K, value: SettingsFormState[K]) => {
  emit('update:modelValue', { ...props.modelValue, [key]: value } as SettingsFormState)
}

type NumberKey = 'execTimeout' | 'accountCooldown' | 'flowRetry' | 'historyMaxAge' | 'aiVisionTimeout' | 'aiVisionRetry'

const onNumberInput = (key: NumberKey, e: Event) => {
  update(key, parseNumberInputValue((e.target as HTMLInputElement).value) as never)
}
</script>

<template>
  <section class="ui-card p-6">
    <div class="mb-5 border-b border-[var(--sp-border)] pb-3 flex items-start sm:items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <span class="ui-section-icon shrink-0" aria-hidden="true"><Settings2 class="w-3.5 h-3.5" /></span>
        <h2 class="text-base font-semibold text-[var(--sp-text)] break-words sm:truncate" :title="t('settings.taskRuntime')">{{ t('settings.taskRuntime') }}</h2>
      </div>
      <span v-if="loading" class="text-xs text-[var(--sp-text-muted)] shrink-0">{{ t('common.saving') }}</span>
    </div>
    <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-exectimeout" :title="t('settings.execTimeoutHint')">{{ t('settings.execTimeout') }}</label>
        <input id="ai-exectimeout" :value="modelValue.execTimeout" @input="onNumberInput('execTimeout', $event)" type="number" min="30" max="3600" :placeholder="t('settings.execTimeoutPlaceholder')" :title="t('settings.execTimeoutHint')" class="ui-input" />
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-accountcooldown" :title="t('settings.accountCooldownHint')">{{ t('settings.accountCooldown') }}</label>
        <input id="ai-accountcooldown" :value="modelValue.accountCooldown" @input="onNumberInput('accountCooldown', $event)" type="number" min="0" max="600" :placeholder="t('settings.accountCooldownPlaceholder')" :title="t('settings.accountCooldownHint')" class="ui-input" />
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-flowretry">{{ t('settings.flowRetry') }}</label>
        <input id="ai-flowretry" :value="modelValue.flowRetry" @input="onNumberInput('flowRetry', $event)" type="number" min="1" max="10" :placeholder="t('settings.flowRetryPlaceholder')" aria-describedby="ai-flowretry-hint" class="ui-input" />
        <SettingsFieldHint id="ai-flowretry-hint" :text="t('settings.flowRetryHint')" />
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-historymaxage" :title="t('settings.historyMaxAgeHint')">{{ t('settings.historyMaxAge') }}</label>
        <input id="ai-historymaxage" :value="modelValue.historyMaxAge" @input="onNumberInput('historyMaxAge', $event)" type="number" min="1" max="90" :placeholder="t('settings.historyMaxAgePlaceholder')" :title="t('settings.historyMaxAgeHint')" class="ui-input" />
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-aivisiontimeout" :title="t('settings.aiVisionTimeoutHint')">{{ t('settings.aiVisionTimeout') }}</label>
        <input id="ai-aivisiontimeout" :value="modelValue.aiVisionTimeout" @input="onNumberInput('aiVisionTimeout', $event)" type="number" min="3" max="120" :placeholder="t('settings.aiVisionTimeoutPlaceholder')" :title="t('settings.aiVisionTimeoutHint')" class="ui-input" />
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="ai-aivisionretry" :title="t('settings.aiVisionRetryHint')">{{ t('settings.aiVisionRetry') }}</label>
        <input id="ai-aivisionretry" :value="modelValue.aiVisionRetry" @input="onNumberInput('aiVisionRetry', $event)" type="number" min="1" max="8" :placeholder="t('settings.aiVisionRetryPlaceholder')" :title="t('settings.aiVisionRetryHint')" class="ui-input" />
      </div>
      <div class="space-y-1.5 sm:col-span-2">
        <label class="ui-label" for="ai-aivisionreasoning">{{ t('settings.aiVisionReasoningEffort') }}</label>
        <CustomSelect
          id="ai-aivisionreasoning"
          :model-value="modelValue.aiVisionReasoningEffort || ''"
          :aria-label="t('settings.aiVisionReasoningEffort')"
          aria-describedby="ai-aivisionreasoning-hint"
          :options="[
            { label: t('settings.aiVisionReasoningEffortDefault'), value: '' },
            { label: 'low', value: 'low' },
            { label: 'medium', value: 'medium' },
            { label: 'high', value: 'high' },
            { label: t('settings.aiVisionReasoningEffortNone'), value: 'none' },
          ]"
          @update:model-value="(val) => update('aiVisionReasoningEffort', String(val))"
        />
        <SettingsFieldHint id="ai-aivisionreasoning-hint" :text="t('settings.aiVisionReasoningEffortHint')" />
      </div>
    </div>
    <div class="pt-5">
      <button type="button" class="ui-btn-primary w-full py-2.5" :disabled="loading" @click="emit('save')">{{ loading ? t('common.saving') : t('settings.saveTaskRuntime') }}</button>
    </div>
  </section>
</template>
