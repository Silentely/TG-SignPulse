import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { enableAutoUnmount, flushPromises, mount } from '@vue/test-utils'
import { createI18n } from 'vue-i18n'
import { getSignTaskCalendar, getTaskHistoryLogDetail } from '../lib/api'
import type { ApiSchema } from '../lib/api'
import TaskSignCalendar from '../components/tasks/TaskSignCalendar.vue'
import messages from '../locales/en-US.json'

vi.mock('../lib/api', async (importOriginal) => ({
  ...await importOriginal<typeof import('../lib/api')>(),
  getSignTaskCalendar: vi.fn(),
  getTaskHistoryLogDetail: vi.fn(),
}))

vi.mock('../lib/api/core', async (importOriginal) => ({
  ...await importOriginal<typeof import('../lib/api/core')>(),
  getAuthToken: () => 'test-token',
}))

enableAutoUnmount(afterEach)

const calendarRequest = vi.mocked(getSignTaskCalendar)
const detailRequest = vi.mocked(getTaskHistoryLogDetail)
const taskName = 'daily-checkin'
const runTime = '2026-11-30T16:01:00Z'
const december: ApiSchema<'SignTaskCalendar'> = {
  month: '2026-12-01',
  timezone: 'Asia/Hong_Kong',
  days: [
    {
      date: '2026-12-01',
      status: 'confirmed',
      runs: [{ time: runTime, local_time: '00:01:00', status: 'confirmed' }],
    },
    {
      date: '2026-12-02',
      status: 'failed',
      runs: [{ time: '2026-12-02T01:00:00Z', local_time: '09:00:00', status: 'failed' }],
    },
    {
      date: '2026-12-03',
      status: 'pending',
      runs: [{ time: '2026-12-03T01:00:00Z', local_time: '09:00:00', status: 'pending' }],
    },
    { date: '2026-12-04', status: 'no_record', runs: [] },
  ],
}

function mountCalendar(accounts = ['alice', 'bob']) {
  return mount(TaskSignCalendar, {
    props: { taskName, accounts, preferredAccount: 'bob' },
    global: {
      plugins: [createI18n({ legacy: false, locale: 'en-US', messages: { 'en-US': messages } })],
      stubs: { FlowLogViewer: true },
    },
  })
}

describe('TaskSignCalendar', () => {
  beforeEach(() => {
    calendarRequest.mockReset().mockResolvedValue(december)
    detailRequest.mockReset()
  })

  it('renders four distinct day statuses', async () => {
    const wrapper = mountCalendar()
    await flushPromises()

    const confirmed = wrapper.get('button[aria-label="2026-12-01 · Confirmed"]')
    const failed = wrapper.get('button[aria-label="2026-12-02 · Failed"]')
    const pending = wrapper.get('button[aria-label="2026-12-03 · Partial or awaiting confirmation"]')
    const noRecord = wrapper.get('button[aria-label="2026-12-04 · No record"]')
    expect(confirmed.classes()).toContain('ui-badge-success')
    expect(failed.classes()).toContain('ui-badge-error')
    expect(pending.classes()).toContain('ui-badge-warn')
    expect(noRecord.classes()).not.toContain('ui-badge-success')
    expect(noRecord.classes()).not.toContain('ui-badge-error')
    expect(noRecord.classes()).not.toContain('ui-badge-warn')
    expect(wrapper.text()).not.toContain(messages.signCalendar.emptyMonth)
  })

  it('shows the empty-month message after a successful response with no runs', async () => {
    calendarRequest.mockResolvedValueOnce({
      ...december,
      days: Array.from({ length: 31 }, (_, index) => ({
        date: `2026-12-${String(index + 1).padStart(2, '0')}`,
        status: 'no_record',
        runs: [],
      })),
    })
    const wrapper = mountCalendar()
    await flushPromises()

    expect(wrapper.text()).toContain(messages.signCalendar.emptyMonth)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.findAll('button[aria-label$=" · No record"]')).toHaveLength(31)
  })

  it('keeps loading and request failure separate from an empty month, and retries', async () => {
    calendarRequest.mockRejectedValueOnce(new Error('Calendar unavailable'))
    const wrapper = mountCalendar()
    expect(wrapper.get('[role="status"]').text()).toBe(messages.common.loading)
    expect(wrapper.text()).not.toContain(messages.signCalendar.emptyMonth)
    await flushPromises()

    const alert = wrapper.get('[role="alert"]')
    expect(alert.text()).toContain(messages.signCalendar.loadFailed)
    expect(wrapper.text()).not.toContain(messages.signCalendar.emptyMonth)
    expect(wrapper.find('button[aria-label^="2026-12-"]').exists()).toBe(false)
    await alert.get('button').trigger('click')
    await flushPromises()

    expect(calendarRequest).toHaveBeenCalledTimes(2)
    expect(calendarRequest).toHaveBeenLastCalledWith('test-token', taskName, 'bob', undefined)
    expect(wrapper.find('[role="alert"]').exists()).toBe(false)
    expect(wrapper.find('button[aria-label="2026-12-01 · Confirmed"]').exists()).toBe(true)
  })

  it('shows the no-account message without requesting a calendar', () => {
    const wrapper = mountCalendar([])

    expect(wrapper.text()).toContain(messages.signCalendar.noAccount)
    expect(wrapper.find('[role="status"], [role="alert"]').exists()).toBe(false)
    expect(calendarRequest).not.toHaveBeenCalled()
  })

  it('queries run details for the selected account, task and run timestamp', async () => {
    detailRequest.mockResolvedValueOnce({
      id: 1,
      account_name: 'alice',
      task_name: taskName,
      created_at: runTime,
      success: true,
      message: 'Already signed in',
      flow_line_count: 1,
      flow_logs: ['Already signed in'],
      flow_truncated: false,
    })
    const scrollIntoView = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollIntoView')
    Object.defineProperty(Element.prototype, 'scrollIntoView', { configurable: true, value: vi.fn() })
    try {
      const wrapper = mountCalendar()
      await flushPromises()
      await wrapper.get('button[aria-label="Account"]').trigger('click')
      const aliceOption = Array.from(document.body.querySelectorAll<HTMLElement>('[role="option"]'))
        .find(item => item.textContent?.trim() === 'alice')
      expect(aliceOption).toBeTruthy()
      aliceOption!.click()
      await flushPromises()
      await wrapper.get('button[aria-label="2026-12-01 · Confirmed"]').trigger('click')

      const day = wrapper.get('section[aria-label="2026-12-01"]')
      expect(day.get('time').text()).toBe('00:01:00')
      expect(detailRequest).not.toHaveBeenCalled()
      await day.get('button').trigger('click')
      expect(detailRequest).toHaveBeenCalledExactlyOnceWith('test-token', {
        account_name: 'alice',
        task_name: taskName,
        created_at: runTime,
      })
      await flushPromises()
      expect(day.getComponent({ name: 'FlowLogViewer' }).props('lines')).toEqual(['Already signed in'])
    } finally {
      if (scrollIntoView) Object.defineProperty(Element.prototype, 'scrollIntoView', scrollIntoView)
      else Reflect.deleteProperty(Element.prototype, 'scrollIntoView')
    }
  })

  it('requests the selected month when paging to the next or previous month', async () => {
    calendarRequest.mockResolvedValueOnce(december).mockResolvedValueOnce({
      month: '2027-01-01',
      timezone: december.timezone,
      days: [{ date: '2027-01-01', status: 'no_record', runs: [] }],
    })
    const wrapper = mountCalendar()
    await flushPromises()

    await wrapper.get('button[aria-label="Next month"]').trigger('click')
    await flushPromises()
    expect(calendarRequest).toHaveBeenNthCalledWith(2, 'test-token', taskName, 'bob', '2027-01-01')
    expect(wrapper.find('button[aria-label="2027-01-01 · No record"]').exists()).toBe(true)

    await wrapper.get('button[aria-label="Previous month"]').trigger('click')
    await flushPromises()
    expect(calendarRequest).toHaveBeenNthCalledWith(3, 'test-token', taskName, 'bob', '2026-12-01')
    expect(wrapper.find('button[aria-label="2026-12-01 · Confirmed"]').exists()).toBe(true)
  })
})
