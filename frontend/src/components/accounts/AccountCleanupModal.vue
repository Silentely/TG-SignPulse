<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import Modal from '../Modal.vue'
import { useI18n } from '../../composables/useI18n'
import { getAuthToken } from '../../lib/api/core'
import { sessionGet, sessionRemove, sessionSet } from '../../lib/safe-storage'
import { getLocalizedErrorMessage, type ApiError } from '../../lib/types'
import {
  executeAccountCleanup,
  getAccountCleanupReceipt,
  listAccountCleanupTargets,
  type AccountCleanupItem,
  type AccountCleanupReceipt,
  type AccountCleanupResult,
  type AccountCleanupTarget,
} from '../../lib/api/accounts'

const props = defineProps<{ isOpen: boolean; accountNames: string[] }>()
const emit = defineEmits<{ (e: 'close'): void }>()
const { t, te } = useI18n()
const phase = ref<'accounts' | 'targets' | 'confirm' | 'results'>('accounts')
const selectedAccounts = ref<string[]>([])
const groups = ref<{ accountName: string; targets: AccountCleanupTarget[]; error: string }[]>([])
const selectedKeys = ref<string[]>([])
const confirmed = ref(false)
const busy = ref(false)
const requestId = ref('')
const receipt = ref<AccountCleanupReceipt | null>(null)
const uncertain = ref(false)
const requestError = ref('')
const recoveryConfirmed = ref(false)
const queryingReceipt = ref(false)
const maxBatchItems = 100
const recoveryKey = 'tg-signer-account-cleanup-receipt'
const needsReview = computed(() => uncertain.value || receipt.value?.results.some(result => result.status === 'manual_review'))

const keyFor = (account: string, id: number) => `${account}:${id}`
const selection = computed(() => groups.value.flatMap(group => group.targets
  .filter(target => selectedKeys.value.includes(keyFor(group.accountName, target.id)))
  .map(target => ({ accountName: group.accountName, target }))))
const operationLabel = (operation: AccountCleanupTarget['operation']) => t(`accounts.cleanup.${operation}`)
const titleFor = (account: string, id: number) => groups.value
  .find(group => group.accountName === account)?.targets.find(target => target.id === id)?.title

function resultMessage(result: AccountCleanupResult): string {
  const code = result.code === 'OK' ? result.operation : result.code
  const key = `accounts.cleanup.resultMessages.${code}`
  if (te(key)) return t(key)
  const sharedKey = `apiErrors.${code}`
  return te(sharedKey) ? t(sharedKey) : result.message
}

async function loadTargets() {
  const token = getAuthToken()
  if (!token || busy.value || !selectedAccounts.value.length) return
  busy.value = true
  groups.value = []
  selectedKeys.value = []
  confirmed.value = false
  requestError.value = ''
  phase.value = 'targets'
  try {
    for (const accountName of selectedAccounts.value) {
      try {
        const response = await listAccountCleanupTargets(token, accountName)
        groups.value.push({ accountName, targets: response.targets, error: '' })
      } catch (error) {
        groups.value.push({
          accountName, targets: [],
          error: getLocalizedErrorMessage(error, t, t('accounts.cleanup.loadFailed')),
        })
      }
    }
  } finally {
    busy.value = false
  }
}

async function queryReceipt() {
  const token = getAuthToken()
  if (!token || !requestId.value) return
  busy.value = true
  queryingReceipt.value = true
  recoveryConfirmed.value = false
  try {
    receipt.value = await getAccountCleanupReceipt(token, requestId.value)
    uncertain.value = false
  } catch {
    uncertain.value = true
  } finally {
    queryingReceipt.value = false
    busy.value = false
  }
}

function clearRecoveryRecord() {
  if (sessionGet(recoveryKey) === requestId.value) sessionRemove(recoveryKey)
  requestId.value = ''
}

function createCleanupRequestId(): string {
  // getRandomValues also works on HTTP origins, where randomUUID is unavailable.
  const bytes = crypto.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6]! & 0x0f) | 0x40
  bytes[8] = (bytes[8]! & 0x3f) | 0x80
  const hex = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  return [hex.slice(0, 8), hex.slice(8, 12), hex.slice(12, 16), hex.slice(16, 20), hex.slice(20)].join('-')
}

async function execute() {
  const token = getAuthToken()
  if (!token || busy.value || !confirmed.value || !selection.value.length || selection.value.length > maxBatchItems || requestId.value) return
  const items: AccountCleanupItem[] = selection.value.map(({ accountName, target }) => ({
    account_name: accountName, target_id: target.id, operation: target.operation,
  }))
  requestId.value = createCleanupRequestId()
  sessionSet(recoveryKey, requestId.value)
  phase.value = 'results'
  busy.value = true
  try {
    receipt.value = await executeAccountCleanup(token, requestId.value, items)
  } catch (error) {
    const status = (error as Partial<ApiError> | null)?.status
    if (status === 400 || status === 422) {
      requestError.value = t('accounts.cleanup.requestRejected')
      clearRecoveryRecord()
      confirmed.value = false
      phase.value = 'targets'
    } else {
      uncertain.value = true
      await queryReceipt()
    }
  } finally {
    busy.value = false
  }
}

function startNewSelection() {
  phase.value = 'accounts'
  selectedAccounts.value = []
  groups.value = []
  selectedKeys.value = []
  confirmed.value = false
  clearRecoveryRecord()
  receipt.value = null
  uncertain.value = false
  recoveryConfirmed.value = false
  requestError.value = ''
}

watch(() => props.isOpen, (isOpen) => {
  if (!isOpen || requestId.value) return
  const storedId = sessionGet(recoveryKey)
  if (!storedId) return
  requestId.value = storedId
  phase.value = 'results'
  uncertain.value = true
  void queryReceipt()
}, { immediate: true })
</script>

<template>
  <Modal :is-open="props.isOpen" :title="t('accounts.cleanup.title')" size="xl" :busy="busy" @close="emit('close')">
    <div class="space-y-4 text-sm">
      <template v-if="phase === 'accounts'">
        <p class="text-[var(--sp-text-secondary)]">{{ t('accounts.cleanup.selectAccounts') }}</p>
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-2">
          <label v-for="account in props.accountNames" :key="account" class="flex items-center gap-2 min-w-0 p-2 rounded-[var(--sp-radius-sm)] hover:bg-[var(--sp-accent-soft)]">
            <input v-model="selectedAccounts" type="checkbox" class="ui-checkbox shrink-0" :value="account" :aria-label="account">
            <span class="break-all">{{ account }}</span>
          </label>
        </div>
      </template>
      <template v-else-if="phase === 'targets'">
        <p class="text-[var(--sp-text-secondary)]">{{ t('accounts.cleanup.selectTargets') }}</p>
        <p class="text-xs text-[var(--sp-text-muted)]">{{ t('accounts.cleanup.selectionCount', { count: selection.length, max: maxBatchItems }) }}</p>
        <p v-if="selection.length > maxBatchItems" class="ui-alert-error" role="alert">{{ t('accounts.cleanup.batchLimit', { max: maxBatchItems }) }}</p>
        <p v-if="requestError" class="ui-alert-error" role="alert">{{ requestError }}</p>
        <p v-if="busy" role="status">{{ t('common.loading') }}</p>
        <section v-for="group in groups" :key="group.accountName" class="space-y-2">
          <h3 class="font-semibold break-all">{{ group.accountName }}</h3>
          <p v-if="group.error" class="ui-alert-error" role="alert">{{ group.error }}</p>
          <p v-else-if="!group.targets.length" class="text-[var(--sp-text-muted)]">{{ t('accounts.cleanup.empty') }}</p>
          <label v-for="target in group.targets" :key="target.id" class="flex items-start gap-2 p-2 border-b border-[var(--sp-border)] min-w-0">
            <input v-model="selectedKeys" type="checkbox" class="ui-checkbox mt-1 shrink-0" :disabled="busy" :value="keyFor(group.accountName, target.id)" :aria-label="`${group.accountName} · ${target.title} (${target.id})`">
            <span class="min-w-0 flex-1 break-all">
              <span class="font-medium">{{ target.title }}</span>
              <span class="block text-xs font-mono text-[var(--sp-text-muted)]">{{ target.id }}</span>
            </span>
            <span class="text-xs text-[var(--sp-text-secondary)] shrink-0">{{ operationLabel(target.operation) }}</span>
          </label>
        </section>
      </template>
      <template v-else-if="phase === 'confirm'">
        <p class="ui-alert-info">{{ t('accounts.cleanup.warning') }}</p>
        <ul class="divide-y divide-[var(--sp-border)]">
          <li v-for="item in selection" :key="keyFor(item.accountName, item.target.id)" class="py-3 space-y-1 break-all">
            <p class="font-semibold">{{ item.accountName }} · {{ item.target.title }}</p>
            <p class="text-xs text-[var(--sp-text-secondary)]">{{ operationLabel(item.target.operation) }} · <span class="font-mono">{{ item.target.id }}</span></p>
          </li>
        </ul>
        <label class="flex items-start gap-2">
          <input v-model="confirmed" type="checkbox" class="ui-checkbox mt-1 shrink-0" data-testid="cleanup-confirm">
          <span>{{ t('accounts.cleanup.confirm') }}</span>
        </label>
      </template>
      <template v-else>
        <p v-if="busy" role="status">{{ t(queryingReceipt ? 'accounts.cleanup.queryingReceipt' : 'accounts.cleanup.executing') }}</p>
        <p v-if="requestId" class="text-xs text-[var(--sp-text-muted)] break-all">{{ t('accounts.cleanup.receiptId') }} {{ requestId }}</p>
        <p v-if="uncertain" class="ui-alert-error" role="alert">{{ t('accounts.cleanup.uncertain') }}</p>
        <ul v-if="receipt" class="divide-y divide-[var(--sp-border)]" aria-live="polite">
          <li v-for="(result, index) in receipt.results" :key="index" class="py-3 space-y-1 break-all">
            <p class="font-semibold">
              {{ result.account_name }}<span v-if="titleFor(result.account_name, result.target_id)"> · {{ titleFor(result.account_name, result.target_id) }}</span>
            </p>
            <p class="text-xs text-[var(--sp-text-muted)] font-mono">{{ result.target_id }}</p>
            <p>{{ operationLabel(result.operation) }} · {{ t(`accounts.cleanup.${result.status}`) }}</p>
            <p class="text-xs text-[var(--sp-text-secondary)]">{{ resultMessage(result) }} <span v-if="result.retry_after_seconds">{{ t('accounts.cleanup.retryAfter', { seconds: Math.ceil(result.retry_after_seconds) }) }}</span></p>
          </li>
        </ul>
        <div v-if="needsReview && !busy" class="ui-alert-info space-y-2">
          <p>{{ t('accounts.cleanup.clearRecoveryDescription') }}</p>
          <label class="flex items-start gap-2">
            <input v-model="recoveryConfirmed" type="checkbox" class="ui-checkbox mt-1 shrink-0" data-testid="cleanup-recovery-confirm">
            <span>{{ t('accounts.cleanup.clearRecoveryConfirm') }}</span>
          </label>
          <button type="button" class="ui-btn-secondary" :disabled="!recoveryConfirmed" @click="startNewSelection">{{ t('accounts.cleanup.clearRecovery') }}</button>
        </div>
      </template>
    </div>
    <template #footer>
      <div class="flex flex-wrap justify-end gap-2">
        <button type="button" class="ui-btn-secondary" :disabled="busy" @click="emit('close')">{{ t('common.close') }}</button>
        <button v-if="phase === 'accounts'" type="button" class="ui-btn-primary" :disabled="busy || !selectedAccounts.length" @click="loadTargets">{{ t('accounts.cleanup.loadTargets') }}</button>
        <template v-else-if="phase === 'targets'">
          <button type="button" class="ui-btn-secondary" :disabled="busy" @click="phase = 'accounts'">{{ t('accounts.cleanup.back') }}</button>
          <button type="button" class="ui-btn-primary" :disabled="busy || !selection.length || selection.length > maxBatchItems" @click="phase = 'confirm'">{{ t('accounts.cleanup.review') }}</button>
        </template>
        <template v-else-if="phase === 'confirm'">
          <button type="button" class="ui-btn-secondary" @click="confirmed = false; phase = 'targets'">{{ t('accounts.cleanup.back') }}</button>
          <button type="button" class="ui-btn-primary" :disabled="busy || !confirmed" @click="execute">{{ t('accounts.cleanup.execute') }}</button>
        </template>
        <template v-else>
          <button v-if="needsReview" type="button" class="ui-btn-secondary" :disabled="busy" @click="queryReceipt">{{ t('accounts.cleanup.queryReceipt') }}</button>
          <button v-if="receipt && !needsReview" type="button" class="ui-btn-secondary" :disabled="busy" @click="startNewSelection">{{ t('accounts.cleanup.newSelection') }}</button>
        </template>
      </div>
    </template>
  </Modal>
</template>
