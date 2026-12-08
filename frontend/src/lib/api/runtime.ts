import { request } from './core'
import type { ApiJsonResponse, ApiSchema } from './openapi-types'

export type RuntimeQueue = ApiJsonResponse<'/api/runtime/queue', 'get'>
export type RuntimeRuns = ApiJsonResponse<'/api/runtime/runs', 'get'>
export type RuntimeAccounts = ApiJsonResponse<'/api/runtime/accounts', 'get'>
export type RuntimeStorage = ApiJsonResponse<'/api/runtime/storage', 'get'>

export type ExecutionStatus = ApiSchema<'ExecutionStatus'>
export type QueueJobStatus = ApiSchema<'QueueJobStatus'>

export interface RuntimeDiagnostics {
  lifecycle: {
    state: string
    components: Record<string, string>
    supervised_tasks: number
    active_runs: number
  } | null
  queue: {
    available: boolean
    worker_active: boolean
    metrics: Record<
      'queued' | 'leased' | 'running' | 'succeeded' | 'failed' | 'cancelled' | 'expired' | 'oldest_ready_wait_seconds',
      number
    > | null
  }
  telegram: {
    connected_clients: number
    cooling_accounts: number
    max_cooldown_seconds: number
    connection_reuse_rate: number | null
  }
  telemetry: {
    counters: { sqlite_lock_errors: number; node_retries: number }
    latency: Record<'event_loop' | 'scheduler' | 'node' | 'jev' | 'ai', { avg_ms: number | null; count: number }>
    runs: { success_rate: number | null; failures_by_code: Record<string, number> }
  } | null
  events: { queue_backlog: number; dropped_events: number }
  plugins: { registered: number; disabled: number; latest_execution_failed: number }
  process: { rss_bytes: number; cpu_seconds: number }
}

export const RUNTIME_PAGE_SIZE = 20
export const CHECKPOINT_PAGE_SIZE = 50

export const getRuntimeDiagnostics = (token: string, signal?: AbortSignal) =>
  request<RuntimeDiagnostics>('/ops/runtime-diagnostics', { signal }, token)

function pageQuery(offset: number, status?: string) {
  const qs = new URLSearchParams({ limit: String(RUNTIME_PAGE_SIZE), offset: String(offset) })
  if (status) qs.set('status', status)
  return qs
}

export const listRuntimeQueue = (token: string, offset: number, status?: QueueJobStatus | '', signal?: AbortSignal) =>
  request<RuntimeQueue>(`/runtime/queue?${pageQuery(offset, status)}`, { signal }, token)

export const listRuntimeRuns = (token: string, offset: number, status?: ExecutionStatus | '', signal?: AbortSignal) =>
  request<RuntimeRuns>(`/runtime/runs?${pageQuery(offset, status)}`, { signal }, token)

export const getRuntimeRun = (
  token: string, runId: string, offset: number, operationOffset: number, signal?: AbortSignal,
) => request<ApiJsonResponse<'/api/runtime/runs/{run_id}', 'get'>>(
  `/runtime/runs/${encodeURIComponent(runId)}?limit=${CHECKPOINT_PAGE_SIZE}&offset=${offset}&operation_offset=${operationOffset}`,
  { signal }, token,
)

export const listRuntimeAccounts = (token: string, signal?: AbortSignal) =>
  request<RuntimeAccounts>('/runtime/accounts', { signal }, token)

export const getRuntimeStorage = (token: string, signal?: AbortSignal) =>
  request<RuntimeStorage>('/runtime/storage', { signal }, token)
