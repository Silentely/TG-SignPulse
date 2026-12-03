import { describe, expect, it, vi } from 'vitest'
import { flushPromises, mount } from '@vue/test-utils'
import { createMemoryHistory, createRouter } from 'vue-router'
import DashboardQuickActionsSection from '../components/dashboard/DashboardQuickActionsSection.vue'
import i18n from '../i18n'
import type { DashboardLog } from '../lib/types'
import { useAuthStore } from '../stores/auth'

async function diagnose(status: Record<string, unknown>, logs: DashboardLog[] = []) {
  useAuthStore().setToken('token')
  vi.mocked(fetch).mockResolvedValueOnce(Response.json({
    account_name: 'Bugde-NL',
    task_name: 'FlybitBot',
    status: { run_id: 'run-1', ...status },
    confidence: 'source_state',
    actions: ['refresh_task_cache'],
  }))
  const router = createRouter({
    history: createMemoryHistory(),
    routes: [{ path: '/', component: { template: '<div />' } }],
  })
  const wrapper = mount(DashboardQuickActionsSection, {
    props: {
      activeRuns: logs.length ? [] : [{ account_name: 'Bugde-NL', task_name: 'FlybitBot' }],
      logs,
      jevStatus: {
        enabled: false,
        hasApiKey: false,
        runtimeAvailable: false,
        stale: false,
        breakerState: 'unknown',
        consecutiveFailures: 0,
        totalCalls: 0,
        cacheHitRate: 0,
      },
    },
    global: { plugins: [i18n, router] },
  })
  const card = wrapper.get('[data-testid="runbook-card"]')
  await card.get('button').trigger('click')
  await flushPromises()
  return card.text()
}

describe('Dashboard run diagnosis', () => {
  it.each([
    [{ state: 'running', phase_detail: '正在等待机器人回复' }, '进行中', '正在等待机器人回复'],
    [{ state: 'finished', success: true }, '成功', ''],
    [{ state: 'finished', success: false, error: '机器人拒绝签到' }, '失败', '机器人拒绝签到'],
    [{ state: 'timeout', success: false, failure_category: 'reply_timeout' }, '超时', '等待回复超时'],
    [{ state: 'cancelled', success: false, error: '任务已取消' }, '已取消', ''],
    [{ state: 'idle' }, '空闲', ''],
  ])('shows the task state from the diagnosis (%j)', async (status, label, detail) => {
    const content = await diagnose(status)

    expect(content).toContain(`运行状态${label}`)
    expect(content).toContain('任务运行状态')
    if (detail) expect(content).toContain(detail)
    else expect(content).not.toContain('失败原因')
  })

  it('uses the selected recent log when there is no in-memory run status', async () => {
    const content = await diagnose({ run_id: '', state: 'idle' }, [{
      time: '12:00',
      account: 'Bugde-NL',
      task: 'FlybitBot',
      status: 'error',
      text: '欢迎使用机器人',
      error: '账号会话已失效',
    }])

    expect(content).toContain('运行状态失败')
    expect(content).toContain('最近执行日志')
    expect(content).toContain('账号会话已失效')
    expect(content).not.toContain('欢迎使用机器人')
  })

  it('lists cache refresh as available and performs only the diagnosis request', async () => {
    const content = await diagnose({ state: 'finished', success: true })

    expect(content).toContain('可用操作')
    expect(content).toContain('刷新任务列表缓存（本次诊断未执行）')
    expect(content).not.toMatch(/source_state|refresh_task_cache/)
    expect(fetch).toHaveBeenCalledTimes(1)
    expect(vi.mocked(fetch).mock.calls[0]?.[0]).toBe('/api/ops/runbooks/diagnosis?account_name=Bugde-NL&task_name=FlybitBot')
    expect(vi.mocked(fetch).mock.calls[0]?.[1]?.method ?? 'GET').toBe('GET')
  })
})
