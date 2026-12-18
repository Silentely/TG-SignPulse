import { computed, onUnmounted, ref } from 'vue'
import {
  cancelDebugSession,
  createDebugSession,
  editDebugActions,
  getDebugSession,
  resolveDebugStep,
  stepDebugSession,
  type DebugAction,
  type DebugDisposition,
  type DebugSession,
} from '../lib/api/debug-sessions'
import { buildDebugAction, MAX_DEBUG_ACTIONS, mergeDebugAction, parseDebugAction } from '../lib/task-debug-actions'
import { nextActionId } from '../lib/task-form-utils'
import { getLocalizedErrorMessage, type ApiError, type DebugButtonSource, type TaskActionItem } from '../lib/types'
import { useI18n } from './useI18n'

const isTerminal = (status: DebugSession['status']) => status === 'expired' || status === 'cancelled'

export function useTaskDebugSession(initialActions: TaskActionItem[]) {
  const { t } = useI18n()
  const session = ref<DebugSession>()
  const drafts = ref<TaskActionItem[]>(JSON.parse(JSON.stringify(initialActions)))
  const busy = ref('')
  const cancelling = ref(false)
  const stale = ref(false)
  const gone = ref(false)
  const error = ref('')
  const confirming = ref(false)
  const now = ref(Date.now())
  const clock = setInterval(() => { now.value = Date.now() }, 1000)
  let disposed = false
  let snapshot = JSON.stringify(drafts.value)
  const originals = new Map<number, { raw: DebugAction; initial: DebugAction }>()
  const dirty = computed(() => JSON.stringify(drafts.value) !== snapshot)
  const status = computed(() => {
    const current = session.value
    if (!current) return
    if (busy.value === 'step' && current.status === 'paused') return 'running'
    if (['paused', 'unknown'].includes(current.status) && current.expires_at * 1000 <= now.value) return 'expired'
    return current.status
  })
  const active = computed(() => Boolean(status.value && !isTerminal(status.value) && !gone.value))
  const lockedCount = computed(() => active.value ? (session.value?.next_index ?? 0) + Number(
    session.value?.next_step?.retry_observation_only || session.value?.status === 'unknown',
  ) : 0)
  const canEdit = computed(() => active.value && status.value === 'paused' && !stale.value && !busy.value && !cancelling.value)
  const canEditDrafts = computed(() => active.value ? canEdit.value : !busy.value && !cancelling.value)
  const canExecute = computed(() => canEdit.value && !dirty.value && Boolean(session.value?.next_step))
  const finished = computed(() => canEdit.value && !dirty.value && Boolean(
    session.value?.actions.length && session.value.next_index === session.value.actions.length,
  ))

  function loadDrafts(actions: DebugAction[]) {
    originals.clear()
    drafts.value = actions.map(raw => {
      const draft = parseDebugAction(raw)
      const initial = buildDebugAction(draft)
      if (initial) originals.set(draft.id, { raw, initial })
      return draft
    })
    snapshot = JSON.stringify(drafts.value)
  }

  function adopt(next: DebugSession, reloadDrafts = false) {
    const current = session.value
    if (disposed || (current?.id === next.id && next.version < current.version)) return
    const progressChanged = current?.next_index !== next.next_index
      || Boolean(current?.next_step?.retry_observation_only) !== Boolean(next.next_step?.retry_observation_only)
    if (reloadDrafts || current?.id !== next.id || (dirty.value && progressChanged)
        || JSON.stringify(current.actions) !== JSON.stringify(next.actions)) {
      loadDrafts(next.actions)
    }
    now.value = Date.now()
    session.value = next
    gone.value = false
    stale.value = false
    confirming.value = false
  }

  function serialize(items: TaskActionItem[], prefix: DebugAction[] = []): DebugAction[] | undefined {
    if (items.length > MAX_DEBUG_ACTIONS) {
      error.value = t('taskDebug.tooMany', { max: MAX_DEBUG_ACTIONS })
      return
    }
    const actions = [...prefix]
    for (let index = prefix.length; index < items.length; index++) {
      const draft = items[index]
      const edited = buildDebugAction(draft)
      if (!edited) {
        error.value = t('taskDebug.invalidAction', { step: index + 1 })
        return
      }
      const original = originals.get(draft.id)
      actions.push(original ? mergeDebugAction(original.raw, original.initial, edited) : edited)
    }
    return actions
  }

  async function read(id: string) {
    adopt(await getDebugSession(id))
  }

  async function reportError(cause: unknown, id?: string) {
    if (disposed) return
    const code = (cause as ApiError | undefined)?.status
    const detail = getLocalizedErrorMessage(cause, t)
    if (code === 404 || code === 410) {
      if (id) gone.value = true
      error.value = t(code === 410 ? 'taskDebug.expired' : id ? 'taskDebug.notFound' : 'taskDebug.accountNotFound')
    } else if (code === 409) {
      if (!id) {
        error.value = t('taskDebug.accountBusy')
        return
      }
      stale.value = true
      const hadEdits = dirty.value
      try {
        await read(id)
        error.value = t(hadEdits && !dirty.value ? 'taskDebug.conflictDiscarded' : 'taskDebug.conflict')
      } catch (refreshError) {
        const status = (refreshError as ApiError | undefined)?.status
        if (status === 404 || status === 410) await reportError(refreshError, id)
        else error.value = t('taskDebug.refreshRequired')
      }
    } else if (code === 422) {
      error.value = t('taskDebug.invalidRequest', { detail })
    } else {
      if (id) stale.value = true
      error.value = id ? t('taskDebug.refreshRequired') : detail
    }
  }

  async function run(label: string, operation: () => Promise<void>, id?: string) {
    if (busy.value || cancelling.value) return
    busy.value = label
    error.value = ''
    confirming.value = false
    try {
      await operation()
    } catch (cause) {
      await reportError(cause, id)
    } finally {
      busy.value = ''
    }
  }

  async function cancelCurrent(id: string, version?: number) {
    if (version !== undefined) return cancelDebugSession(id, { version })
    const current = await getDebugSession(id)
    if (isTerminal(current.status)) return current
    return cancelDebugSession(id, { version: current.version })
  }

  // 离开编辑器也释放账号的调试会话。运行中需先读取领取后的版本。
  async function release(id: string) {
    try {
      await cancelCurrent(id)
    } catch (cause) {
      if ((cause as ApiError | undefined)?.status === 409) await cancelCurrent(id).catch(() => {})
    }
  }

  function start(target: Omit<Parameters<typeof createDebugSession>[0], 'actions'>) {
    if (active.value) return
    return run('start', async () => {
      const actions = serialize(drafts.value)
      if (!actions) return
      const previous = session.value
      if (previous && (previous.account_name !== target.account_name || previous.chat_id !== target.chat_id)
        && actions.some(action => 'source_message_id' in action)) {
        error.value = t('taskDebug.boundTargetChanged')
        return
      }
      const next = await createDebugSession({ ...target, actions })
      if (disposed) await release(next.id)
      else adopt(next, true)
    })
  }

  function syncActions() {
    const current = session.value
    if (!current || !canEdit.value || !dirty.value) return
    return run('edit', async () => {
      const actions = serialize(drafts.value, current.actions.slice(0, lockedCount.value))
      if (actions) adopt(await editDebugActions(current.id, { actions, version: current.version }), true)
    }, current.id)
  }

  function step(confirmed = false) {
    const current = session.value
    if (!current?.next_step || !canExecute.value) return
    const required = current.next_step.requires_confirmation
    if (required && !(confirmed && confirming.value)) {
      confirming.value = true
      return
    }
    return run('step', async () => {
      adopt(await stepDebugSession(current.id, { version: current.version, confirm_side_effects: required }))
    }, current.id)
  }

  function resolve(disposition: DebugDisposition) {
    const current = session.value
    if (!current || !active.value || stale.value) return
    const observationFailed = current.next_step?.retry_observation_only && current.last_result?.status === 'failed'
    if (status.value !== 'unknown' && !(observationFailed && disposition === 'applied')) return
    return run('resolve', async () => {
      adopt(await resolveDebugStep(current.id, { version: current.version, disposition }))
    }, current.id)
  }

  function refresh() {
    const current = session.value
    if (current) return run('refresh', () => read(current.id), current.id)
  }

  async function cancel() {
    const current = session.value
    if (!current || !active.value || cancelling.value || (busy.value && busy.value !== 'step')) return
    cancelling.value = true
    error.value = ''
    confirming.value = false
    try {
      const version = busy.value === 'step' || stale.value ? undefined : current.version
      adopt(await cancelCurrent(current.id, version))
    } catch (cause) {
      await reportError(cause, current.id)
    } finally {
      cancelling.value = false
    }
  }

  function add(type: TaskActionItem['type'] = 'send_text', value = '', source?: DebugButtonSource) {
    if (!canEditDrafts.value || drafts.value.length >= MAX_DEBUG_ACTIONS) return
    confirming.value = false
    drafts.value.push({
      id: nextActionId(), type, value, aiPrompt: '',
      ...(type === 'click_text_button' ? {
        matchMode: 'exact',
        debugButtonSource: source,
        semantic_button: { mode: 'off' },
      } : {}),
    })
  }

  function remove(index: number) {
    if (canEditDrafts.value && index >= lockedCount.value) drafts.value.splice(index, 1)
  }

  function move(index: number, delta: number) {
    const destination = index + delta
    if (!canEditDrafts.value || index < lockedCount.value || destination < lockedCount.value || destination >= drafts.value.length) return
    const [item] = drafts.value.splice(index, 1)
    drafts.value.splice(destination, 0, item)
  }

  onUnmounted(() => {
    disposed = true
    clearInterval(clock)
    if (session.value && active.value && session.value.status !== 'cancelling') void release(session.value.id)
  })

  return {
    session, drafts, busy, cancelling, stale, gone, error, confirming, dirty, status, active,
    lockedCount, canEdit, canEditDrafts, canExecute, finished, start, syncActions, step, resolve, refresh, cancel, add, remove, move,
  }
}
