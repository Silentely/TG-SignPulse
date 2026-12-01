import { describe, expect, it, vi } from 'vitest'
import { mount } from '@vue/test-utils'
import i18n from '../i18n'
import DashboardUpcomingScheduleCard from '../components/dashboard/DashboardUpcomingScheduleCard.vue'

vi.mock('vue-router', () => ({
  useRouter: () => ({ push: vi.fn() }),
}))

describe('DashboardUpcomingScheduleCard visibility states', () => {
  it('shows primary empty state when authoritative and no jobs', () => {
    const wrapper = mount(DashboardUpcomingScheduleCard, {
      global: { plugins: [i18n] },
      props: {
        upcomingJobs: [],
        scheduleMeta: {
          role: 'primary',
          authoritative: true,
          visibilityState: 'authoritative',
        },
      },
    })
    expect(wrapper.text()).toContain('主节点')
    expect(wrapper.text()).toContain('暂无待执行调度')
  })

  it('shows replica notice when replica cannot see primary scheduler queue', () => {
    const wrapper = mount(DashboardUpcomingScheduleCard, {
      global: { plugins: [i18n] },
      props: {
        upcomingJobs: [],
        scheduleMeta: {
          role: 'replica',
          authoritative: false,
          visibilityState: 'replica_unavailable',
        },
      },
    })
    expect(wrapper.text()).toContain('只读副本')
    expect(wrapper.text()).toContain('无法查看主节点的调度队列')
  })

  it('shows uninitialized notice when scheduler is not initialized', () => {
    const wrapper = mount(DashboardUpcomingScheduleCard, {
      global: { plugins: [i18n] },
      props: {
        upcomingJobs: [],
        scheduleMeta: {
          role: 'primary',
          authoritative: false,
          visibilityState: 'uninitialized',
        },
      },
    })
    expect(wrapper.text()).toContain('调度器尚未初始化')
  })

  it('falls back gracefully for legacy responses without scheduleMeta', () => {
    const wrapper = mount(DashboardUpcomingScheduleCard, {
      global: { plugins: [i18n] },
      props: {
        upcomingJobs: [],
      },
    })
    expect(wrapper.text()).toContain('暂无待执行调度')
    expect(wrapper.text()).not.toContain('只读副本')
  })
})
