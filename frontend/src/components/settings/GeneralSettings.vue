<script setup lang="ts">
/**
 * 通用设置区块：日志保留、数据目录、代理、并发、签到间隔、设备保活、时区。
 * 父组件 Settings.vue 持有表单状态，本组件通过 v-model 双向同步并触发保存/立即保活事件。
 */
import { Settings2 } from '@lucide/vue'
import CustomSelect from '../CustomSelect.vue'
import { useI18n } from '../../composables/useI18n'
import { parseNumberInputValue, type SettingsFormState } from '../../lib/settings-form'

interface TimezoneOption {
  label: string
  value: string
}

const props = defineProps<{
  /** 表单状态（v-model） */
  modelValue: SettingsFormState
  /** 时区选项列表 */
  timezoneOptions: TimezoneOption[]
  /** 主保存中 */
  loading?: boolean
  /** 设备保活「立即执行」中 */
  keepaliveLoading?: boolean
  /** 全局代理是否已配置（服务端不回传代理明文） */
  proxySet?: boolean
}>()

const emit = defineEmits<{
  (e: 'update:modelValue', value: SettingsFormState): void
  (e: 'save'): void
  (e: 'run-keepalive'): void
}>()

const { t } = useI18n()

type NumberInputKey = 'logDays' | 'concurrency' | 'deviceKeepaliveIntervalDays'

/** 字段级更新：浅拷贝并覆盖单个字段，保证父组件 ref 收到新对象引用 */
const update = <K extends keyof SettingsFormState>(key: K, value: SettingsFormState[K]) => {
  emit('update:modelValue', { ...props.modelValue, [key]: value } as SettingsFormState)
}

const onNumberInput = (key: NumberInputKey, e: Event) => {
  const value = (e.target as HTMLInputElement).value
  update(key, parseNumberInputValue(value))
}

const onStringInput = (key: keyof SettingsFormState, e: Event) => {
  const value = (e.target as HTMLInputElement).value
  if (key === 'proxy') {
    emit('update:modelValue', {
      ...props.modelValue,
      proxy: value,
      proxyClearRequested: value.trim() === '' && !!props.proxySet,
    })
    return
  }
  update(key, value as never)
}
</script>

<template>
  <section class="ui-card p-6">
    <div class="mb-5 border-b border-[var(--sp-border)] pb-3 flex items-start sm:items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <span class="ui-section-icon shrink-0" aria-hidden="true"><Settings2 class="w-3.5 h-3.5" /></span>
        <h2 class="text-base font-semibold text-[var(--sp-text)] break-words sm:truncate" :title="t('settings.general')">{{ t('settings.general') }}</h2>
      </div>
      <span v-if="loading" class="text-xs text-[var(--sp-text-muted)] shrink-0">{{ t('common.saving') }}</span>
    </div>
    <div class="space-y-4">
      <div class="space-y-1.5">
        <label class="ui-label" for="settings-log-retention" :title="t('settings.logRetentionHint')">{{ t('settings.logRetention') }}</label>
        <input id="settings-log-retention" :value="modelValue.logDays" @input="onNumberInput('logDays', $event)" type="number" :placeholder="t('settings.logRetentionPlaceholder')" :title="t('settings.logRetentionHint')" class="ui-input">
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="settings-data-dir">{{ t('settings.dataDir') }}</label>
        <input id="settings-data-dir" :value="modelValue.dataDir" @input="onStringInput('dataDir', $event)" type="text" placeholder="/data" class="ui-input">
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="settings-proxy">{{ t('settings.proxy') }}</label>
        <input id="settings-proxy" :value="modelValue.proxy" @input="onStringInput('proxy', $event)" type="text" :placeholder="proxySet ? t('settings.proxyKeepHint') : 'socks5://127.0.0.1:1080'" class="ui-input">
      </div>
      <div class="flex items-center justify-between gap-3">
        <div>
          <label class="text-xs font-medium text-[var(--sp-text-secondary)] block" for="settings-require-proxy-for-telegram">{{ t('settings.requireProxyForTelegram') }}</label>
          <p class="text-[10px] text-[var(--sp-text-muted)] mt-1">{{ t('settings.requireProxyForTelegramHint') }}</p>
        </div>
        <button
          id="settings-require-proxy-for-telegram"
          type="button"
          class="ui-switch"
          role="switch"
          :aria-label="t('settings.requireProxyForTelegram')"
          :aria-checked="modelValue.requireProxyForTelegram"
          :class="modelValue.requireProxyForTelegram ? 'ui-switch-on' : ''"
          @click="update('requireProxyForTelegram', !modelValue.requireProxyForTelegram)"
        >
          <span class="ui-switch-knob" />
        </button>
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="settings-concurrency">{{ t('settings.concurrency') }}</label>
        <input id="settings-concurrency" :value="modelValue.concurrency" @input="onNumberInput('concurrency', $event)" type="number" min="1" max="10" :placeholder="t('settings.concurrencyPlaceholder')" class="ui-input">
      </div>
      <div class="space-y-1.5">
        <label class="ui-label" for="settings-sign-interval" :title="t('settings.signIntervalHint')">{{ t('settings.signInterval') }}</label>
        <input id="settings-sign-interval" :value="modelValue.checkInterval" @input="onStringInput('checkInterval', $event)" type="number" min="0" max="3600" :placeholder="t('settings.signIntervalPlaceholder')" :title="t('settings.signIntervalHint')" aria-describedby="settings-sign-interval-hint" class="ui-input">
        <span id="settings-sign-interval-hint" class="sr-only">{{ t('settings.signIntervalHint') }}</span>
      </div>
      <div class="p-3.5 bg-[var(--sp-surface-muted)] border border-[var(--sp-border)] rounded-[var(--sp-radius-sm)] space-y-3">
        <div class="flex items-center justify-between gap-3">
          <label class="text-xs font-medium text-[var(--sp-text-secondary)] block" for="settings-device-keepalive-days" :title="t('settings.deviceKeepaliveDesc')">{{ t('settings.deviceKeepalive') }}</label>
          <span id="settings-device-keepalive-desc" class="sr-only">{{ t('settings.deviceKeepaliveDesc') }}</span>
          <button
            type="button"
            class="ui-switch"
            role="switch"
            :aria-label="t('settings.deviceKeepalive')"
            :aria-checked="modelValue.deviceKeepaliveEnabled"
            aria-describedby="settings-device-keepalive-desc"
            :class="modelValue.deviceKeepaliveEnabled ? 'ui-switch-on' : ''"
            @click="update('deviceKeepaliveEnabled', !modelValue.deviceKeepaliveEnabled)"
          >
            <span class="ui-switch-knob" />
          </button>
        </div>
        <div class="grid grid-cols-1 sm:grid-cols-[1fr_auto] gap-2">
          <input id="settings-device-keepalive-days" :value="modelValue.deviceKeepaliveIntervalDays" @input="onNumberInput('deviceKeepaliveIntervalDays', $event)" type="number" min="1" max="170" :disabled="!modelValue.deviceKeepaliveEnabled" aria-describedby="settings-device-keepalive-hint" class="ui-input disabled:opacity-50">
          <button type="button" class="ui-btn-secondary !px-3 !py-2 !text-xs" :disabled="keepaliveLoading" @click="emit('run-keepalive')">
            {{ keepaliveLoading ? t('common.saving') : t('settings.keepaliveNow') }}
          </button>
        </div>
        <p id="settings-device-keepalive-hint" class="text-[10px] text-[var(--sp-text-muted)]">{{ t('settings.deviceKeepaliveIntervalHint') }}</p>
      </div>
      <div class="space-y-1.5">
        <label class="ui-label">{{ t('settings.timezone') }}</label>
        <CustomSelect
          :modelValue="modelValue.timezone"
          :aria-label="t('settings.timezone')"
          @update:modelValue="update('timezone', String($event ?? ''))"
          :options="timezoneOptions"
          className="w-full"
        />
      </div>
      <div class="pt-2">
        <button type="button" class="ui-btn-primary w-full py-2.5" :disabled="loading" @click="emit('save')">{{ loading ? t('common.saving') : t('settings.saveGeneral') }}</button>
      </div>
    </div>
  </section>
</template>
