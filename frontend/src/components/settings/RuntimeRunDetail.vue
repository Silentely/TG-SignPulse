<script setup lang="ts">
import { onBeforeUnmount, ref, watch } from 'vue'
import Modal from '../Modal.vue'
import PageRetry from '../PageRetry.vue'
import { useI18n } from '../../composables/useI18n'
import { getAuthToken } from '../../lib/api/core'
import { CHECKPOINT_PAGE_SIZE, getRuntimeRun } from '../../lib/api/runtime'
import { formatDateTime } from '../../lib/datetime'

const props = defineProps<{ runId: string }>()
const emit = defineEmits<{ close: [] }>()
const { t, te } = useI18n()
const detail = ref<Awaited<ReturnType<typeof getRuntimeRun>>>()
const loading = ref(false)
const failed = ref(false)
const missing = ref(false)
const checkpointOffset = ref(0)
const operationOffset = ref(0)
let pending: AbortController | undefined

function statusText(status: string | null) {
  if (!status) return '—'
  const key = `runtime.status.${status.toLowerCase()}`
  return te(key) ? t(key) : status
}

async function load() {
  pending?.abort()
  const request = new AbortController()
  pending = request
  loading.value = true
  failed.value = false
  missing.value = false
  const { signal } = request
  try {
    const result = await getRuntimeRun(getAuthToken(), props.runId, checkpointOffset.value, operationOffset.value, signal)
    if (!signal.aborted) detail.value = result
  } catch (error: unknown) {
    if (!signal.aborted) {
      missing.value = error instanceof Error && 'status' in error && error.status === 404
      failed.value = !missing.value
    }
  } finally {
    if (!signal.aborted) loading.value = false
  }
}

watch([checkpointOffset, operationOffset], load, { immediate: true })
onBeforeUnmount(() => pending?.abort())
</script>

<template>
  <Modal :is-open="true" :title="t('runtime.runDetail')" max-width-class="max-w-3xl" @close="emit('close')">
    <div class="space-y-4">
      <button type="button" class="ui-btn-secondary" :disabled="loading" @click="load()">{{ t('common.refresh') }}</button>
      <p v-if="loading" role="status" class="text-sm text-[var(--sp-text-muted)]">{{ t('common.processing') }}</p>
      <p v-else-if="missing" role="status" class="text-sm text-[var(--sp-text-muted)]">{{ t('runtime.runMissing') }}</p>
      <PageRetry v-else-if="failed"  @retry="load" />
      <template v-else-if="detail">
        <div class="min-w-0 break-words">
          <p class="font-semibold">{{ detail.run.task_name }} · {{ detail.run.account_name }}</p>
          <p class="font-mono text-xs text-[var(--sp-text-muted)]">{{ detail.run.run_id }} · {{ formatDateTime(detail.run.updated_at) }}</p>
        </div>
        <dl class="grid grid-cols-1 sm:grid-cols-2 gap-2 text-sm">
          <div>
            <dt class="text-[var(--sp-text-muted)]">{{ t('runtime.runState') }}</dt>
            <dd class="font-semibold">{{ statusText(detail.run.execution_status) }}</dd>
          </div>
          <div>
            <dt class="text-[var(--sp-text-muted)]">{{ t('runtime.businessState') }}</dt>
            <dd>{{ statusText(detail.run.business_status) }}</dd>
          </div>
          <div v-if="detail.run.config_revision || detail.run.workflow_version" class="min-w-0 break-words">
            <dt class="text-[var(--sp-text-muted)]">{{ t('runtime.workflowRevision') }}</dt>
            <dd class="font-mono text-xs">{{ [detail.run.workflow_version, detail.run.config_revision].filter(Boolean).join(' · ') }}</dd>
          </div>
          <div v-if="detail.run.failure_code">
            <dt class="text-[var(--sp-text-muted)]">{{ t('runtime.failureCode') }}</dt>
            <dd class="font-mono text-xs break-words">{{ detail.run.failure_code }}</dd>
          </div>
        </dl>

        <div v-if="detail.run.execution_status === 'UNCERTAIN' || detail.uncertain_operations.items.length > 0 || operationOffset > 0" class="rounded-[var(--sp-radius-sm)] bg-[var(--sp-warning-soft)] p-3 space-y-2">
          <template v-if="detail.run.execution_status === 'UNCERTAIN'">
            <p class="font-semibold text-sm text-[var(--sp-warning-text)]">{{ t('runtime.manualReview') }}</p>
            <p class="text-sm">{{ t('runtime.uncertainHelp') }}</p>
          </template>
          <h3 v-if="detail.uncertain_operations.items.length" class="text-sm font-semibold">{{ t('runtime.unconfirmedOperations') }}</h3>
          <ul v-if="detail.uncertain_operations.items.length" class="space-y-1 text-xs break-words">
            <li v-for="operation in detail.uncertain_operations.items" :key="operation.operation_id">
              <span class="font-medium">{{ operation.node_id }} · {{ operation.kind }} · {{ statusText(operation.state) }}</span>
              <span class="block font-mono text-[var(--sp-text-muted)]">{{ operation.operation_id }} · {{ formatDateTime(operation.updated_at) }}</span>
            </li>
          </ul>
          <nav v-if="operationOffset > 0 || detail.uncertain_operations.has_more" class="flex gap-2" :aria-label="t('runtime.operationPagination')">
            <button type="button" class="ui-btn-secondary" :disabled="operationOffset === 0" @click="operationOffset -= CHECKPOINT_PAGE_SIZE">{{ t('runtime.previous') }}</button>
            <button type="button" class="ui-btn-secondary" :disabled="!detail.uncertain_operations.has_more" @click="operationOffset += CHECKPOINT_PAGE_SIZE">{{ t('runtime.next') }}</button>
          </nav>
        </div>

        <section class="space-y-2">
          <h3 class="font-semibold">{{ t('runtime.checkpoints') }}</h3>
          <p v-if="detail.latest_checkpoint" class="text-xs break-words">
            {{ t('runtime.latestCheckpoint', { step: detail.latest_checkpoint.step_index }) }}
            · {{ detail.latest_checkpoint.recoverable ? t('runtime.recoverable') : t('runtime.notRecoverable') }}
            <template v-if="detail.latest_checkpoint.wait_kind"> · {{ t('runtime.waitKind', { kind: detail.latest_checkpoint.wait_kind }) }}</template>
            <template v-if="detail.latest_checkpoint.resume_deadline != null">
              · {{ t('runtime.resumeDeadline', { date: formatDateTime(new Date(detail.latest_checkpoint.resume_deadline * 1000)) }) }}
            </template>
          </p>
          <p v-else class="text-xs text-[var(--sp-text-muted)]">{{ t('runtime.checkpointEmpty') }}</p>
          <ol v-if="detail.checkpoints.items.length" class="space-y-2">
            <li v-for="step in detail.checkpoints.items" :key="step.step_index" class="ui-list-row p-2 text-xs break-words">
              <p class="font-medium">
                {{ step.step_index }} · {{ step.current_node_id ?? '—' }}
                <template v-if="step.next_node_id"> → {{ step.next_node_id }}</template>
              </p>
              <p class="text-[var(--sp-text-muted)]">
                {{ formatDateTime(step.created_at) }} · {{ step.recoverable ? t('runtime.recoverable') : t('runtime.notRecoverable') }}
                <template v-if="step.non_recoverable_reason"> · {{ step.non_recoverable_reason }}</template>
              </p>
            </li>
          </ol>
          <nav v-if="checkpointOffset > 0 || detail.checkpoints.has_more" class="flex gap-2" :aria-label="t('runtime.checkpointPagination')">
            <button type="button" class="ui-btn-secondary" :disabled="checkpointOffset === 0" @click="checkpointOffset -= CHECKPOINT_PAGE_SIZE">{{ t('runtime.previous') }}</button>
            <button type="button" class="ui-btn-secondary" :disabled="!detail.checkpoints.has_more" @click="checkpointOffset += CHECKPOINT_PAGE_SIZE">{{ t('runtime.next') }}</button>
          </nav>
        </section>
      </template>
    </div>
  </Modal>
</template>
