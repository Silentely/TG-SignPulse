export const scheduleFrequencies = ['daily', 'weekdays', 'weekends', 'weekly', 'monthly', 'custom'] as const
export const weekdays = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'] as const
export const monthDays = Array.from({ length: 31 }, (_, index) => String(index + 1))

export type TaskSchedule = {
  frequency: (typeof scheduleFrequencies)[number]
  time: string
  days: string[]
  dailyTime?: string
  expression?: string
}

const clock = '(?:[01]?\\d|2[0-3]):[0-5]\\d(?::[0-5]\\d)?'
const clockPattern = new RegExp(`^${clock}$`)
const windowPattern = new RegExp(`^(${clock})\\s*-\\s*(${clock})$`)
const presetTimePattern = /^(?:[01]\d|2[0-3]):[0-5]\d$/

export function buildScheduleCron(schedule: TaskSchedule): string | null {
  const { frequency, time, days, expression = '' } = schedule
  if (frequency === 'daily') {
    const value = (schedule.dailyTime ?? time).trim()
    return clockPattern.test(value) || windowPattern.test(value) ? value : null
  }
  if (frequency === 'custom') {
    const count = expression.trim().split(/\s+/).length
    return count === 5 || count === 6 ? expression : null
  }
  if (!presetTimePattern.test(time)) return null

  const [hour, minute] = time.split(':').map(Number)
  if (frequency === 'weekdays') return `${minute} ${hour} * * mon-fri`
  if (frequency === 'weekends') return `${minute} ${hour} * * sat,sun`

  const options: readonly string[] = frequency === 'weekly' ? weekdays : monthDays
  if (days.length === 0 || days.some(day => !options.includes(day))) return null
  const selectedDays = options.filter(day => days.includes(day)).join(',')
  return frequency === 'weekly'
    ? `${minute} ${hour} * * ${selectedDays}`
    : `${minute} ${hour} ${selectedDays} * *`
}

export function parseTaskSchedule(value: string): TaskSchedule {
  if (clockPattern.test(value.trim()) || windowPattern.test(value.trim())) {
    const [hour, minute] = value.trim().split(/[-:]/)
    return {
      frequency: 'daily', time: `${hour.padStart(2, '0')}:${minute.trim()}`, days: [], dailyTime: value,
    }
  }

  // Recognize only expressions that round-trip byte for byte through a preset.
  const fields = value.split(' ')
  if (fields.length === 5 && fields[3] === '*') {
    const [minute, hour, day, , weekday] = fields
    const time = `${hour.padStart(2, '0')}:${minute.padStart(2, '0')}`
    const preset: TaskSchedule = { frequency: 'weekly', time, days: weekday.split(',') }
    if (weekday === '*' && day !== '*') {
      preset.frequency = 'monthly'
      preset.days = day.split(',')
    } else if (weekday === 'mon-fri' || weekday === 'sat,sun') {
      preset.frequency = weekday === 'mon-fri' ? 'weekdays' : 'weekends'
      preset.days = []
    }
    if (buildScheduleCron(preset) === value) return preset
  }

  return { frequency: 'custom', time: '08:00', days: [], expression: value }
}

export function scheduleFields(mode: 'scheduled' | 'listen', value: string) {
  const trimmed = value.trim()
  const window = mode === 'scheduled' ? trimmed.match(windowPattern) : null
  const execution_mode = mode === 'listen' ? 'listen' : window ? 'range' : 'fixed'
  const fixed = clockPattern.test(trimmed) ? trimmed : value
  return {
    execution_mode,
    sign_at: mode === 'listen' || !trimmed ? '08:00' : (window?.[1] ?? fixed),
    range_start: window?.[1] ?? '',
    range_end: window?.[2] ?? '',
  } as const
}
