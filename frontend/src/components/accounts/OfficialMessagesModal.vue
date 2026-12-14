<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RefreshCw, ShieldCheck } from '@lucide/vue'
import Modal from '../Modal.vue'
import { listAccountOfficialMessages, type OfficialMessageInfo } from '../../lib/api'
import { getAuthToken } from '../../lib/api/core'
import { useI18n } from '../../composables/useI18n'
import { formatDateTime } from '../../lib/datetime'
import { getLocalizedErrorMessage } from '../../lib/types'

const props = defineProps<{
  isOpen: boolean
  accountName: string
}>()

const emit = defineEmits<{
  close: []
}>()

const { t } = useI18n()
const loading = ref(false)
const error = ref('')
const messages = ref<OfficialMessageInfo[]>([])

const title = computed(() => `${t('accounts.officialMessages')} · ${props.accountName || '-'}`)

const formatTime = (value?: string | null) => formatDateTime(value)

const loadMessages = async () => {
  const token = getAuthToken()
  if (!token || !props.accountName) return

  loading.value = true
  error.value = ''
  try {
    const res = await listAccountOfficialMessages(token, props.accountName, 20)
    messages.value = res.messages || []
  } catch (e: unknown) {
    error.value = getLocalizedErrorMessage(e, t, t('accounts.officialMessagesFailed'))
  } finally {
    loading.value = false
  }
}

watch(
  () => props.isOpen,
  (open) => {
    if (open) {
      loadMessages()
    } else {
      // 关闭时清空数据：换账号重开不应闪现上一账号的消息（与 DeviceManagerModal 对齐）
      messages.value = []
      error.value = ''
    }
  }
)
</script>

<template>
  <Modal :isOpen="isOpen" :title="title" variant="drawer" size="xl" @close="emit('close')">
    <div class="space-y-4">
      <div class="flex items-start justify-between gap-3 p-3 rounded-[var(--sp-radius)] bg-[var(--sp-info-soft)] border border-[var(--sp-link)]/30">
        <div class="flex items-start gap-2 min-w-0">
          <ShieldCheck class="w-4 h-4 text-[var(--sp-link)] mt-0.5 shrink-0" />
          <div class="text-xs text-[var(--sp-text)] leading-relaxed">
            <div class="font-medium">{{ t('accounts.officialMessagesHintTitle') }}</div>
            <div class="mt-1 text-[var(--sp-text-secondary)]">{{ t('accounts.officialMessagesHint') }}</div>
          </div>
        </div>
      </div>

      <div v-if="error" class="ui-alert-error" role="alert">
        {{ error }}
      </div>

      <div v-if="loading && !messages.length" class="ui-page-loading !py-10">
        <div class="ui-spinner" />
      </div>

      <div v-else-if="!messages.length" class="ui-empty !py-10">
        <p class="ui-empty-desc">{{ t('accounts.noOfficialMessages') }}</p>
      </div>

      <div v-else class="space-y-3">
        <div
          v-for="message in messages"
          :key="message.id || `${message.date}-${message.text}`"
          class="ui-card p-3"
        >
          <div class="flex items-center justify-between gap-3 mb-2">
            <span class="text-xs font-medium text-[var(--sp-text-secondary)]">Telegram · 777000</span>
            <span class="text-[10px] text-[var(--sp-text-muted)] shrink-0">{{ formatTime(message.date) }}</span>
          </div>
          <pre class="whitespace-pre-wrap break-words text-sm leading-relaxed text-[var(--sp-text-secondary)] font-sans">{{ message.text || t('accounts.emptyMessage') }}</pre>
        </div>
      </div>
    </div>

    <template #footer>
      <button
        type="button"
        class="ui-btn-secondary !px-3 !py-1.5 !text-xs inline-flex items-center gap-1.5 cursor-pointer"
        :disabled="loading"
        @click="loadMessages"
      >
        <RefreshCw class="w-3.5 h-3.5" :class="loading ? 'animate-spin' : ''" />
        {{ t('common.refresh') }}
      </button>
      <button
        type="button"
        class="ui-btn-secondary !px-4 !py-1.5 !text-xs cursor-pointer"
        @click="emit('close')"
      >
        {{ t('common.close') }}
      </button>
    </template>
  </Modal>
</template>
