<script setup lang="ts">
/**
 * Telegram Bot 通知区块：botToken / chatId / threadId / 通知开关 / 免打扰时段。
 * 父组件 Settings.vue 持有 settings 状态与 revealSecrets，通过 v-model 同步并触发保存/测试。
 */
import { Bot, Eye, EyeOff } from '@lucide/vue'
import { useI18n } from '../../composables/useI18n'
import type { SettingsFormState } from '../../lib/settings-form'

interface RevealSecrets {
  botToken: boolean
}

const props = defineProps<{
  /** 全局表单状态（v-model） */
  modelValue: SettingsFormState
  /** 服务端是否已保存 Bot Token */
  botTokenSet?: boolean
  /** 服务端是否已保存 Apprise URL 列表 */
  appriseUrlsSet?: boolean
  /** 密钥显隐（仅 botToken） */
  reveal: Pick<RevealSecrets, 'botToken'>
  /** 保存中 */
  botLoading?: boolean
  /** 测试 Bot 中 */
  botTestLoading?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: SettingsFormState): void
  (e: 'save'): void
  (e: 'test'): void
  (e: 'toggle-reveal', key: 'botToken'): void
}>()

const { t } = useI18n()

const update = <K extends keyof SettingsFormState>(key: K, value: SettingsFormState[K]) => {
  emit('update:modelValue', { ...props.modelValue, [key]: value } as SettingsFormState)
}

const onStringInput = (key: keyof SettingsFormState, e: Event) => {
  update(key, (e.target as HTMLInputElement).value as never)
}

const onCheckbox = (key: keyof SettingsFormState, e: Event) => {
  update(key, (e.target as HTMLInputElement).checked as never)
}

const onAppriseInput = (e: Event) => {
  const val = (e.target as HTMLTextAreaElement).value
  emit('update:modelValue', {
    ...props.modelValue,
    appriseUrls: val,
    appriseUrlsClearRequested: false,
  })
}

const toggleClearApprise = () => {
  const next = !props.modelValue.appriseUrlsClearRequested
  emit('update:modelValue', {
    ...props.modelValue,
    appriseUrls: next ? '' : props.modelValue.appriseUrls || '',
    appriseUrlsClearRequested: next,
  })
}
</script>

<template>
  <section class="ui-card p-6">
    <div class="mb-5 border-b border-[var(--sp-border)] pb-3 flex items-start sm:items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <span class="ui-section-icon shrink-0" aria-hidden="true"><Bot class="w-3.5 h-3.5" /></span>
        <h2 class="text-base font-semibold text-[var(--sp-text)] break-words sm:truncate" :title="t('settings.botNotify')">{{ t('settings.botNotify') }}</h2>
      </div>
      <button
        type="button"
        class="ui-switch shrink-0"
        role="switch"
        :aria-label="t('settings.botNotify')"
        :aria-checked="modelValue.botEnabled"
        :class="modelValue.botEnabled ? 'ui-switch-on' : ''"
        @click="update('botEnabled', !modelValue.botEnabled)"
      >
        <span class="ui-switch-knob" />
      </button>
    </div>

    <div class="space-y-4">
      <div class="space-y-1.5">
        <label class="ui-label" for="bot-token">{{ t('settings.botToken') }}</label>
        <div class="relative">
          <input
            id="bot-token"
            :value="modelValue.botToken"
            @input="onStringInput('botToken', $event)"
            :type="reveal.botToken ? 'text' : 'password'"
            :placeholder="botTokenSet ? t('settings.botTokenSavedHint') : '123456:ABC-DEF...'"
            class="ui-input pr-10"
          >
          <button type="button" class="absolute right-2 top-1/2 -translate-y-1/2 p-1 text-[var(--sp-text-muted)] hover:text-[var(--sp-text-secondary)]" :aria-label="reveal.botToken ? t('settings.hideSecret') : t('settings.showSecret')" @click="emit('toggle-reveal', 'botToken')">
            <EyeOff v-if="reveal.botToken" class="w-4 h-4" /><Eye v-else class="w-4 h-4" />
          </button>
        </div>
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="bot-chat-id">{{ t('settings.targetChatId') }}</label>
        <input id="bot-chat-id" :value="modelValue.botChatId" @input="onStringInput('botChatId', $event)" type="text" placeholder="-1001234567890" class="ui-input">
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="bot-thread-id">{{ t('settings.threadId') }}</label>
        <input id="bot-thread-id" :value="modelValue.botThreadId" @input="onStringInput('botThreadId', $event)" type="text" :placeholder="t('settings.threadIdPlaceholder')" class="ui-input">
      </div>
      <div class="flex flex-wrap gap-x-6 gap-y-3 pt-2">
        <label class="flex items-center gap-2 cursor-pointer group">
          <input :checked="modelValue.botLoginNotify" @change="onCheckbox('botLoginNotify', $event)" type="checkbox" class="ui-checkbox">
          <span class="text-sm text-[var(--sp-text-secondary)] group-hover:text-[var(--sp-text)] transition-colors">{{ t('settings.loginFailNotify') }}</span>
        </label>
        <label class="flex items-center gap-2 cursor-pointer group">
          <input :checked="modelValue.botTaskFailure" @change="onCheckbox('botTaskFailure', $event)" type="checkbox" class="ui-checkbox">
          <span class="text-sm text-[var(--sp-text-secondary)] group-hover:text-[var(--sp-text)] transition-colors">{{ t('settings.taskFailNotify') }}</span>
        </label>
        <label class="flex items-center gap-2 cursor-pointer group">
          <input :checked="modelValue.botTaskSuccess" @change="onCheckbox('botTaskSuccess', $event)" type="checkbox" class="ui-checkbox">
          <span class="text-sm text-[var(--sp-text-secondary)] group-hover:text-[var(--sp-text)] transition-colors">{{ t('settings.taskSuccessNotify') }}</span>
        </label>
      </div>
      <div class="p-3.5 bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius-sm)] space-y-3">
        <div class="flex items-center justify-between gap-3">
          <label class="text-xs font-medium text-[var(--sp-text-secondary)] block" for="bot-quiet-enabled" :title="t('settings.quietHoursDesc')">{{ t('settings.quietHours') }}</label>
          <span id="bot-quiet-hours-desc" class="sr-only">{{ t('settings.quietHoursDesc') }}</span>
          <button
            id="bot-quiet-enabled"
            type="button"
            class="ui-switch shrink-0"
            role="switch"
            :aria-label="t('settings.quietHours')"
            :aria-checked="modelValue.quietEnabled"
            aria-describedby="bot-quiet-hours-desc"
            :class="modelValue.quietEnabled ? 'ui-switch-on' : ''"
            @click="update('quietEnabled', !modelValue.quietEnabled)"
          >
            <span class="ui-switch-knob" />
          </button>
        </div>
        <div class="grid grid-cols-2 gap-2" v-if="modelValue.quietEnabled">
          <div class="space-y-1">
            <label class="text-[10px] text-[var(--sp-text-muted)]" for="bot-quiet-start">{{ t('settings.quietStart') }}</label>
            <input id="bot-quiet-start" :value="modelValue.quietStart" @input="onStringInput('quietStart', $event)" type="text" placeholder="23:00" class="ui-input" />
          </div>
          <div class="space-y-1">
            <label class="text-[10px] text-[var(--sp-text-muted)]" for="bot-quiet-end">{{ t('settings.quietEnd') }}</label>
            <input id="bot-quiet-end" :value="modelValue.quietEnd" @input="onStringInput('quietEnd', $event)" type="text" placeholder="07:00" class="ui-input" />
          </div>
        </div>
      </div>
      <div class="p-3.5 bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius-sm)] space-y-3">
        <div class="flex items-center justify-between gap-3">
          <div>
            <label class="text-xs font-medium text-[var(--sp-text-secondary)] block" for="bot-chatops-enabled">{{ t('settings.chatops') }}</label>
            <p class="text-[10px] text-[var(--sp-text-muted)] mt-1">{{ t('settings.chatopsDesc') }}</p>
          </div>
          <button
            id="bot-chatops-enabled"
            type="button"
            class="ui-switch"
            role="switch"
            :aria-label="t('settings.chatops')"
            :aria-checked="modelValue.chatopsEnabled"
            :class="modelValue.chatopsEnabled ? 'ui-switch-on' : ''"
            @click="update('chatopsEnabled', !modelValue.chatopsEnabled)"
          >
            <span class="ui-switch-knob" />
          </button>
        </div>
        <div class="space-y-1" v-if="modelValue.chatopsEnabled">
          <label class="text-[10px] text-[var(--sp-text-muted)]" for="bot-chatops-admin-ids">{{ t('settings.chatopsAdminIds') }}</label>
          <input id="bot-chatops-admin-ids" :value="modelValue.chatopsAdminIds" @input="onStringInput('chatopsAdminIds', $event)" type="text" :placeholder="t('settings.chatopsAdminIdsPlaceholder')" class="ui-input" />
          <p class="text-[10px] text-[var(--sp-text-muted)]">{{ t('settings.chatopsAdminIdsHint') }}</p>
        </div>
      </div>
      <div class="p-3.5 bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius-sm)] space-y-2.5">
        <div class="flex items-center justify-between gap-3">
          <div>
            <label class="text-xs font-medium text-[var(--sp-text-secondary)] block" for="bot-apprise-urls">{{ t('settings.appriseUrls') }}</label>
            <p class="text-[10px] text-[var(--sp-text-muted)] mt-1">{{ t('settings.appriseUrlsDesc') }}</p>
          </div>
          <div class="flex items-center gap-2 shrink-0" v-if="appriseUrlsSet">
            <span class="text-[10px] px-1.5 py-0.5 rounded bg-[var(--sp-surface)] border border-[var(--sp-border)] text-[var(--sp-text-secondary)]">
              {{ modelValue.appriseUrlsClearRequested ? t('settings.appriseUrlsClearPending') : t('settings.appriseUrlsConfigured') }}
            </span>
            <button
              type="button"
              class="text-[10px] text-[var(--sp-danger)] hover:underline cursor-pointer"
              @click="toggleClearApprise"
            >
              {{ modelValue.appriseUrlsClearRequested ? t('common.cancel') : t('settings.appriseUrlsClear') }}
            </button>
          </div>
        </div>
        <textarea
          id="bot-apprise-urls"
          rows="3"
          :value="modelValue.appriseUrls || ''"
          :disabled="!!modelValue.appriseUrlsClearRequested"
          @input="onAppriseInput"
          :placeholder="appriseUrlsSet ? t('settings.appriseUrlsSavedHint') : t('settings.appriseUrlsPlaceholder')"
          class="ui-input font-mono text-xs resize-y min-h-[72px]"
        />
      </div>
      <div class="pt-2 flex flex-col sm:flex-row gap-2">
        <button type="button" class="ui-btn-primary flex-1 py-2.5" :disabled="botLoading" @click="emit('save')">{{ botLoading ? t('common.saving') : t('settings.saveChanges') }}</button>
        <button type="button" class="ui-btn-secondary flex-1 py-2.5" :disabled="botTestLoading" @click="emit('test')">{{ botTestLoading ? t('settings.testing') : t('settings.testBot') }}</button>
      </div>
    </div>
  </section>
</template>
