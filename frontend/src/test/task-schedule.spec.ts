import { describe, expect, it } from 'vitest'
import { buildScheduleCron, parseTaskSchedule, scheduleFields } from '../lib/task-schedule'

describe('task schedule', () => {
  it.each([
    ['weekdays', '30 8 * * mon-fri'],
    ['weekends', '30 8 * * sat,sun'],
  ] as const)('generates APScheduler weekday names for %s', (frequency, cron) => {
    expect(buildScheduleCron({ frequency, time: '08:30', days: [] })).toBe(cron)
    expect(parseTaskSchedule(cron)).toEqual({ frequency, time: '08:30', days: [] })
  })

  it('generates and reloads a weekly schedule in calendar order', () => {
    const cron = buildScheduleCron({ frequency: 'weekly', time: '07:05', days: ['sun', 'wed', 'mon', 'wed'] })
    expect(cron).toBe('5 7 * * mon,wed,sun')
    expect(parseTaskSchedule(cron!)).toEqual({
      frequency: 'weekly', time: '07:05', days: ['mon', 'wed', 'sun'],
    })
  })

  it('generates and reloads selected month days in numeric order', () => {
    const cron = buildScheduleCron({ frequency: 'monthly', time: '21:00', days: ['31', '2', '1', '2'] })
    expect(cron).toBe('0 21 1,2,31 * *')
    expect(parseTaskSchedule(cron!)).toEqual({
      frequency: 'monthly', time: '21:00', days: ['1', '2', '31'],
    })
  })

  it.each([
    '  0  8 * * 1-5  ',
    '15 0 9 * jan-mar mon-fri',
    '00 08 * * mon-fri',
    '0 8 * * sun,mon',
  ])('preserves custom expressions verbatim through hydration and save (%j)', (cron) => {
    const draft = parseTaskSchedule(cron)
    expect(draft.frequency).toBe('custom')
    expect(buildScheduleCron(draft)).toBe(cron)
    expect(scheduleFields('scheduled', buildScheduleCron(draft)!)).toEqual({
      execution_mode: 'fixed', sign_at: cron, range_start: '', range_end: '',
    })
  })

  it('keeps fixed clocks, daily windows and listening mode', () => {
    expect(scheduleFields('scheduled', '08:00:15').sign_at).toBe('08:00:15')
    expect(scheduleFields('scheduled', '08:00 - 19:00')).toEqual({
      execution_mode: 'range', sign_at: '08:00', range_start: '08:00', range_end: '19:00',
    })
    expect(scheduleFields('listen', '0 8 * * mon-fri').execution_mode).toBe('listen')
  })

  it('rejects incomplete and invalid preset selections', () => {
    expect(buildScheduleCron({ frequency: 'weekdays', time: '25:00', days: [] })).toBeNull()
    expect(buildScheduleCron({ frequency: 'weekly', time: '08:30', days: [] })).toBeNull()
    expect(buildScheduleCron({ frequency: 'weekly', time: '08:30', days: ['1'] })).toBeNull()
    expect(buildScheduleCron({ frequency: 'monthly', time: '08:30', days: ['32'] })).toBeNull()
  })
})
