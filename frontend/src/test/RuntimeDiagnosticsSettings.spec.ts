import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import RuntimeDiagnosticsSettings from '../components/settings/RuntimeDiagnosticsSettings.vue'

const mocks = vi.hoisted(() => ({
  getRuntimeDiagnostics: vi.fn(),
  listRuntimeRuns: vi.fn(),
  getRuntimeRun: vi.fn(),
  RUNTIME_PAGE_SIZE: 20,
  CHECKPOINT_PAGE_SIZE: 50,
}))

vi.mock('../lib/api/runtime', () => mocks)
vi.mock('../lib/api/core', () => ({ getAuthToken: () => 'test-session' }))
vi.mock('../composables/useI18n', () => ({
  useI18n: () => ({ t: (key: string) => key, te: () => false }),
}))

const diagnosticSnapshot = {
  lifecycle: { state: 'running', components: {}, active_runs: 0, supervised_tasks: 0 },
  queue: { available: false, worker_active: false, metrics: null },
  telegram: { connected_clients: 0, cooling_accounts: 0, max_cooldown_seconds: 0 },
  telemetry: null,
  events: { queue_backlog: 0, dropped_events: 0 },
  plugins: { registered: 0, latest_execution_failed: 0 },
  process: { rss_bytes: 1048576, cpu_seconds: 0 },
}

describe('RuntimeDiagnosticsSettings', () => {
  beforeEach(() => vi.resetAllMocks())

  it('loads only when expanded and distinguishes unavailable metrics from zero', async () => {
    mocks.getRuntimeDiagnostics.mockResolvedValue(diagnosticSnapshot)
    const view = mount(RuntimeDiagnosticsSettings, { global: { stubs: { RouterLink: RouterLinkStub } } })
    expect(mocks.getRuntimeDiagnostics).not.toHaveBeenCalled()
    const details = view.get('details')
    const element = details.element as HTMLDetailsElement
    element.open = true
    await details.trigger('toggle')
    await flushPromises()
    expect(mocks.getRuntimeDiagnostics).toHaveBeenCalledTimes(1)
    expect(view.text()).toContain('runtime.workerInactive')
    expect(view.text()).toContain('runtime.queueUnavailable')
    expect(view.text()).not.toContain('runtime.metrics.queued')
  })

  it('filters uncertain runs and shows manual verification on their detail', async () => {
    const run = {
      run_id: 'run-1',
      task_name: 'daily-task',
      account_name: 'example',
      execution_status: 'UNCERTAIN',
      business_status: 'UNKNOWN',
      updated_at: '2026-12-07T12:00:00Z',
    }
    mocks.getRuntimeDiagnostics.mockResolvedValue(diagnosticSnapshot)
    mocks.listRuntimeRuns.mockResolvedValue({ items: [run], has_more: false })
    mocks.getRuntimeRun.mockResolvedValue({
      run,
      checkpoints: { items: [], has_more: false },
      latest_checkpoint: null,
      uncertain_operations: { items: [], has_more: false },
    })
    const view = mount(RuntimeDiagnosticsSettings, { global: { stubs: {
      RouterLink: RouterLinkStub,
      Modal: { props: ['isOpen'], template: '<div v-if="isOpen"><slot /></div>' },
    } } })
    const details = view.get('details')
    const element = details.element as HTMLDetailsElement
    element.open = true
    await details.trigger('toggle')
    await view.get('#runtime-view').setValue('runs')
    await view.get('#runtime-run-status').setValue('UNCERTAIN')
    await flushPromises()
    expect(mocks.listRuntimeRuns.mock.lastCall?.slice(0, 3)).toEqual(['test-session', 0, 'UNCERTAIN'])
    await view.get('[data-testid="runtime-run"]').trigger('click')
    await flushPromises()
    expect(view.text()).toContain('runtime.uncertainHelp')
  })
})
