<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { Activity, ChevronDown, RefreshCw } from '@lucide/vue'
import PageRetry from '../PageRetry.vue'
import RuntimeRunDetail from './RuntimeRunDetail.vue'
import { useI18n } from '../../composables/useI18n'
import { listSemanticObservations, type SemanticObservation } from '../../lib/api/semantic'
import type { RuntimeStatus } from '../../lib/api/ops'
import { formatDateTime } from '../../lib/datetime'
import {
  getRuntimeDiagnostics, getRuntimeStorage, listRuntimeAccounts, listRuntimeQueue,
  listRuntimeRuns, RUNTIME_PAGE_SIZE,
  type ExecutionStatus, type QueueJobStatus, type RuntimeAccounts, type RuntimeDiagnostics,
  type RuntimeQueue, type RuntimeRuns, type RuntimeStorage,
} from '../../lib/api/runtime'

const props = defineProps<{ runtimeStatus?: RuntimeStatus | null }>()
const { t, te } = useI18n()
const views = ['summary', 'queue', 'runs', 'accounts', 'decisions', 'storage'] as const
type Snapshot =
  | { view: 'summary'; data: RuntimeDiagnostics }
  | { view: 'queue'; data: RuntimeQueue }
  | { view: 'runs'; data: RuntimeRuns }
  | { view: 'accounts'; data: RuntimeAccounts }
  | { view: 'decisions'; data: { items: SemanticObservation[]; has_more: boolean } }
  | { view: 'storage'; data: RuntimeStorage }

const open = ref(false)
const view = ref<typeof views[number]>('summary')
const offset = ref(0)
const runStatus = ref<ExecutionStatus | ''>('')
const queueStatus = ref<QueueJobStatus | ''>('')
const snapshot = ref<Snapshot>()
const updatedAt = ref<Date>()
const loading = ref(false)
const failed = ref(false)
const runId = ref('')
let pending: AbortController | undefined

type Metric = [string, string | number]
const summary = computed<Metric[]>(() => {
  if (snapshot.value?.view !== 'summary') return []
  const { lifecycle, queue, telegram, telemetry, events, plugins, process } = snapshot.value.data
  return [
    ...(lifecycle ? [
      ['lifecycle', statusText(lifecycle.state)],
      ['activeRuns', lifecycle.active_runs],
      ['supervisedTasks', lifecycle.supervised_tasks],
    ] as Metric[] : []),
    ['scheduler', props.runtimeStatus
      ? t(props.runtimeStatus.scheduler_lock_held ? 'settings.rolePrimary' : 'settings.roleReplica')
      : t('runtime.unavailable')],
    ['worker', t(!lifecycle ? 'runtime.unavailable' : queue.worker_active ? 'runtime.workerActive' : 'runtime.workerInactive')],
    ...(queue.available && queue.metrics ? Object.entries(queue.metrics) : []),
    ['connectedClients', telegram.connected_clients],
    ['coolingAccounts', telegram.cooling_accounts],
    ['maxCooldown', telegram.max_cooldown_seconds],
    ['reuseRate', telegram.connection_reuse_rate == null ? '—' : `${(telegram.connection_reuse_rate * 100).toFixed(1)}%`],
    ['eventBacklog', events.queue_backlog],
    ['droppedEvents', events.dropped_events],
    ...(telemetry ? [
      ['sqliteLocks', telemetry.counters.sqlite_lock_errors],
      ['nodeRetries', telemetry.counters.node_retries],
      ['successRate', telemetry.runs.success_rate == null ? '—' : `${(telemetry.runs.success_rate * 100).toFixed(1)}%`],
    ] as Metric[] : []),
    ['pluginsRegistered', plugins.registered],
    ['pluginsDisabled', plugins.disabled],
    ['pluginsFailed', plugins.latest_execution_failed],
    ['rss', (process.rss_bytes / 1024 ** 2).toFixed(1)],
    ['cpuSeconds', process.cpu_seconds],
  ]
})

const page = computed(() => snapshot.value?.view === 'runs' || snapshot.value?.view === 'queue' || snapshot.value?.view === 'decisions'
  ? snapshot.value.data : undefined)

function statusText(status: string) {
  const key = `runtime.status.${status.toLowerCase()}`
  return te(key) ? t(key) : status
}

const date = (value: string | number | Date) =>
  formatDateTime(typeof value === 'number' ? new Date(value * 1000) : value)

async function load() {
  pending?.abort()
  const request = new AbortController()
  pending = request
  loading.value = true
  failed.value = false
  snapshot.value = undefined
  const { signal } = request
  const start = offset.value
  let result: Snapshot
  try {
    switch (view.value) {
      case 'summary':
        result = { view: 'summary', data: await getRuntimeDiagnostics(signal) }
        break
      case 'queue':
        result = { view: 'queue', data: await listRuntimeQueue(start, queueStatus.value, signal) }
        break
      case 'runs':
        result = { view: 'runs', data: await listRuntimeRuns(start, runStatus.value, signal) }
        break
      case 'accounts':
        result = { view: 'accounts', data: await listRuntimeAccounts(signal) }
        break
      case 'decisions': {
        const { total, items } = await listSemanticObservations({ offset: start, limit: RUNTIME_PAGE_SIZE }, undefined, signal)
        result = { view: 'decisions', data: { items, has_more: start + items.length < total } }
        break
      }
      case 'storage':
        result = { view: 'storage', data: await getRuntimeStorage(signal) }
    }
    if (signal.aborted) return
    snapshot.value = result
    updatedAt.value = new Date()
  } catch {
    if (!signal.aborted) failed.value = true
  } finally {
    if (!signal.aborted) loading.value = false
  }
}

watch([view, runStatus, queueStatus], () => {
  offset.value = 0
})

watch([open, view, offset, runStatus, queueStatus], () => {
  if (open.value) void load()
  else pending?.abort()
})

onBeforeUnmount(() => pending?.abort())
</script>

<template>
  <details id="runtime-diagnostics" class="group ui-card p-6" @toggle="open = ($event.currentTarget as HTMLDetailsElement).open">
    <summary class="cursor-pointer list-none [&::-webkit-details-marker]:hidden flex items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <span class="ui-section-icon shrink-0" aria-hidden="true"><Activity class="w-3.5 h-3.5" /></span>
        <span class="text-base font-semibold text-[var(--sp-text)] break-words sm:truncate">{{ t('runtime.title') }}</span>
      </div>
      <ChevronDown class="w-4 h-4 shrink-0 text-[var(--sp-text-muted)] transition-transform duration-200 group-open:rotate-180" aria-hidden="true" />
    </summary>

    <div v-if="open" class="mt-4 pt-4 border-t border-[var(--sp-border)] space-y-4">
      <div class="flex flex-wrap items-end gap-3">
        <div>
          <label class="block text-xs text-[var(--sp-text-secondary)] mb-1" for="runtime-view">{{ t('runtime.viewLabel') }}</label>
          <select id="runtime-view" v-model="view" class="ui-select !h-9 !py-0 !text-xs !w-auto">
            <option v-for="key in views" :key="key" :value="key">{{ t(`runtime.views.${key}`) }}</option>
          </select>
        </div>
        <div v-if="view === 'runs'">
          <label class="block text-xs text-[var(--sp-text-secondary)] mb-1" for="runtime-run-status">{{ t('runtime.runState') }}</label>
          <select id="runtime-run-status" v-model="runStatus" class="ui-select !h-9 !py-0 !text-xs !w-auto">
            <option value="">{{ t('runtime.allStates') }}</option>
            <option v-for="state in ['UNCERTAIN', 'WAITING', 'RETRYING', 'RECOVERING', 'INTERRUPTED']" :key="state" :value="state">
              {{ statusText(state) }}
            </option>
          </select>
        </div>
        <div v-if="view === 'queue'">
          <label class="block text-xs text-[var(--sp-text-secondary)] mb-1" for="runtime-queue-status">{{ t('runtime.runState') }}</label>
          <select id="runtime-queue-status" v-model="queueStatus" class="ui-select !h-9 !py-0 !text-xs !w-auto">
            <option value="">{{ t('runtime.allStates') }}</option>
            <option v-for="state in ['queued', 'leased', 'running', 'failed', 'expired']" :key="state" :value="state">
              {{ statusText(state) }}
            </option>
          </select>
        </div>
        <button type="button" class="ui-btn-secondary !px-3 !py-1.5 !text-xs" :disabled="loading" @click="load()">
          <RefreshCw class="size-3.5" :class="{ 'animate-spin': loading }" aria-hidden="true" /> {{ t('common.refresh') }}
        </button>
      </div>

      <div v-if="loading" role="status" class="space-y-2.5">
        <p class="flex items-center gap-2 text-xs text-[var(--sp-text-muted)]">
          <span class="ui-spinner !w-3.5 !h-3.5 !border-2" aria-hidden="true" />
          <span>{{ t('common.processing') }}</span>
        </p>
        <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2">
          <div v-for="i in 6" :key="i" class="ui-skeleton h-14 w-full" />
        </div>
      </div>
      <PageRetry v-else-if="failed" @retry="load" />
      <template v-else-if="snapshot">
        <p v-if="updatedAt" class="text-xs font-mono sp-tabular text-[var(--sp-text-muted)]">{{ t('runtime.updatedAt', { date: date(updatedAt) }) }}</p>
        <template v-if="snapshot.view === 'summary'">
          <p v-if="!snapshot.data.queue.available" role="status" class="text-sm text-[var(--sp-warning-text)]">{{ t('runtime.queueUnavailable') }}</p>
          <dl class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2 text-xs">
            <div v-for="[key, value] in summary" :key="key" class="px-3 py-2.5 rounded-[var(--sp-radius)] border border-[var(--sp-border-subtle)] bg-[var(--sp-surface-subtle)]">
              <dt class="text-[var(--sp-text-muted)]">{{ te(`runtime.metrics.${key}`) ? t(`runtime.metrics.${key}`) : key }}</dt>
              <dd class="mt-1 font-mono sp-tabular font-semibold text-[var(--sp-text)]">{{ value }}</dd>
            </div>
          </dl>
          <section v-if="snapshot.data.telemetry" class="space-y-2 pt-2 border-t border-[var(--sp-border-subtle)]">
            <h3 class="text-sm font-medium text-[var(--sp-text)]">{{ t('runtime.latency') }}</h3>
            <dl class="flex flex-wrap gap-x-5 gap-y-2 text-xs">
              <div v-for="(value, key) in snapshot.data.telemetry.latency" :key="key">
                <dt class="text-[var(--sp-text-muted)]">{{ t(`runtime.latencies.${key}`) }}</dt>
                <dd class="font-mono sp-tabular text-[var(--sp-text)]">{{ value.avg_ms == null ? '—' : t('runtime.latencyValue', { ms: value.avg_ms, count: value.count }) }}</dd>
              </div>
            </dl>
            <dl v-if="Object.keys(snapshot.data.telemetry.runs.failures_by_code).length" class="flex flex-wrap gap-3 text-xs">
              <div v-for="(count, failure) in snapshot.data.telemetry.runs.failures_by_code" :key="failure">
                <dt class="inline font-mono break-all text-[var(--sp-text-muted)]">{{ failure }} · </dt>
                <dd class="inline font-mono sp-tabular text-[var(--sp-text)]">{{ count }}</dd>
              </div>
            </dl>
          </section>
          <dl v-if="snapshot.data.lifecycle" class="flex flex-wrap gap-3 text-xs pt-2 border-t border-[var(--sp-border-subtle)]">
            <div v-for="(state, key) in snapshot.data.lifecycle.components" :key="key">
              <dt class="inline text-[var(--sp-text-muted)]">{{ key }} · </dt>
              <dd class="inline font-medium text-[var(--sp-text)]">{{ statusText(state) }}</dd>
            </div>
          </dl>
        </template>

        <template v-else-if="snapshot.view === 'queue'">
          <p v-if="!snapshot.data.items.length" class="text-sm text-[var(--sp-text-muted)]">{{ t('runtime.queueEmpty') }}</p>
          <ul v-else class="space-y-2">
            <li v-for="job in snapshot.data.items" :key="job.job_id" class="ui-list-row flex flex-wrap items-center justify-between gap-2 p-3 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)]">
              <div class="min-w-0 break-words">
                <p class="text-sm font-medium text-[var(--sp-text)]">{{ job.task_name }} · {{ job.account_name }}</p>
                <p class="text-xs font-mono sp-tabular text-[var(--sp-text-muted)]">
                  {{ statusText(job.status) }} · {{ job.trigger_source }} · {{ t('runtime.attempt', { attempt: job.attempt, max: job.max_attempts }) }}
                </p>
                <p class="text-xs font-mono sp-tabular text-[var(--sp-text-muted)]">{{ t('runtime.availableAt', { date: date(job.available_at) }) }}</p>
                <p v-if="job.lease_expires_at != null" class="text-xs font-mono sp-tabular text-[var(--sp-text-muted)]">{{ t('runtime.leaseExpires', { date: date(job.lease_expires_at) }) }}</p>
              </div>
              <button v-if="job.run_id" type="button" class="ui-btn-secondary !px-3 !py-1.5 !text-xs" @click="runId = job.run_id">
                {{ t('runtime.runDetail') }}
              </button>
            </li>
          </ul>
        </template>

        <template v-else-if="snapshot.view === 'runs'">
          <p v-if="!snapshot.data.items.length" class="text-sm text-[var(--sp-text-muted)]">{{ t('runtime.runsEmpty') }}</p>
          <ul v-else class="space-y-2">
            <li v-for="run in snapshot.data.items" :key="run.run_id" class="ui-list-row flex flex-wrap items-center justify-between gap-2 p-3 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)]">
              <div class="min-w-0 break-words">
                <p class="text-sm font-medium text-[var(--sp-text)]">{{ run.task_name }} · {{ run.account_name }}</p>
                <p class="text-xs font-mono sp-tabular" :class="run.execution_status === 'UNCERTAIN' ? 'text-[var(--sp-warning-text)]' : 'text-[var(--sp-text-muted)]'">
                  {{ statusText(run.execution_status) }} · {{ date(run.updated_at) }}
                </p>
              </div>
              <button type="button" data-testid="runtime-run" class="ui-btn-secondary !px-3 !py-1.5 !text-xs" @click="runId = run.run_id">
                {{ t('runtime.runDetail') }}
              </button>
            </li>
          </ul>
        </template>

        <template v-else-if="snapshot.view === 'accounts'">
          <p v-if="!snapshot.data.items.length" class="text-sm text-[var(--sp-text-muted)]">{{ t('runtime.accountsEmpty') }}</p>
          <ul v-else class="space-y-2">
            <li v-for="account in snapshot.data.items" :key="account.account_name" class="ui-list-row p-3 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] break-words">
              <RouterLink class="text-sm font-medium text-[var(--sp-accent-text)] hover:underline" :to="{ path: '/accounts', query: { account: account.account_name } }">{{ account.account_name }}</RouterLink>
              <p class="text-xs font-mono sp-tabular text-[var(--sp-text-muted)]">{{ t('runtime.accountConnections', { count: account.connected_clients }) }}</p>
              <p v-if="account.cooldown_until != null && account.cooldown_seconds > 0" class="text-xs font-mono sp-tabular text-[var(--sp-warning-text)]">
                {{ t('runtime.cooldownUntil', { date: date(account.cooldown_until) }) }}
              </p>
            </li>
          </ul>
        </template>

        <template v-else-if="snapshot.view === 'decisions'">
          <p v-if="!snapshot.data.items.length" class="text-sm text-[var(--sp-text-muted)]">{{ t('runtime.decisionsEmpty') }}</p>
          <ul v-else class="space-y-2">
            <li v-for="entry in snapshot.data.items" :key="entry.id" class="ui-list-row p-3 rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] break-words">
              <p class="text-sm font-medium text-[var(--sp-text)]">{{ entry.scope }} · {{ entry.kind }}</p>
              <p class="text-xs font-mono sp-tabular text-[var(--sp-text-muted)]">
                {{ date(entry.observed_at) }} · {{ entry.model }} · {{ t(entry.accepted ? 'runtime.decisionAccepted' : 'runtime.decisionRejected') }}
              </p>
              <p class="text-xs font-mono sp-tabular text-[var(--sp-text-muted)]">
                {{ entry.reason_code }} · {{ t('runtime.decisionConfidence', { percent: (entry.confidence * 100).toFixed(1) }) }}
                · {{ entry.elapsed_ms }} ms
              </p>
              <button v-if="entry.run_id" type="button" class="ui-btn-secondary !px-3 !py-1.5 !text-xs mt-2" @click="runId = entry.run_id">
                {{ t('runtime.runDetail') }}
              </button>
            </li>
          </ul>
        </template>

        <template v-else>
          <div class="rounded-[var(--sp-radius)] border border-[var(--sp-border)] bg-[var(--sp-surface-subtle)] p-3.5 space-y-1.5 text-sm">
            <p>{{ t('runtime.taskStorage', { mode: snapshot.data.task_storage }) }}</p>
            <p>{{ t('runtime.migrationMode', { mode: snapshot.data.migration_mode }) }}</p>
            <p v-if="snapshot.data.latest_migration" class="break-words font-mono sp-tabular text-xs text-[var(--sp-text-secondary)]">
              {{ t('runtime.latestMigration', {
                status: statusText(snapshot.data.latest_migration.status),
                scanned: snapshot.data.latest_migration.scanned_count ?? '—',
                migrated: snapshot.data.latest_migration.migrated_count ?? '—',
                date: date(snapshot.data.latest_migration.created_at),
              }) }}
            </p>
            <p v-else class="text-xs text-[var(--sp-text-muted)]">{{ t('runtime.migrationEmpty') }}</p>
          </div>
        </template>

        <nav v-if="page && (offset > 0 || page.has_more)" class="flex gap-2" :aria-label="t('runtime.pagination')">
          <button type="button" class="ui-btn-secondary !px-3 !py-1.5 !text-xs" :disabled="offset === 0" @click="offset -= RUNTIME_PAGE_SIZE">{{ t('runtime.previous') }}</button>
          <button type="button" class="ui-btn-secondary !px-3 !py-1.5 !text-xs" :disabled="!page.has_more" @click="offset += RUNTIME_PAGE_SIZE">{{ t('runtime.next') }}</button>
        </nav>
      </template>
    </div>
  </details>
  <RuntimeRunDetail v-if="runId" :key="runId" :run-id="runId" @close="runId = ''" />
</template>
