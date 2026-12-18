import type { SignTaskChat } from './api/sign-tasks'
import type { DebugAction } from './api/debug-sessions'
import { ACTION_DELAY_RANGE, buildSingleAction, nextActionId, parseSingleAction } from './task-form-utils'
import { activeJoinReply } from './task-join-chat-flow'
import type { TaskActionItem } from './types'

export const MAX_DEBUG_ACTIONS = 100

const supportedActions = new Set([
  '1', '2', '3', '4', '5', '6', '7', '10',
  'SEND_TEXT', 'SEND_DICE', 'CLICK_KEYBOARD_BY_TEXT', 'CHOOSE_OPTION_BY_IMAGE',
  'REPLY_BY_CALCULATION_PROBLEM', 'REPLY_BY_IMAGE_RECOGNITION',
  'CLICK_BUTTON_BY_CALCULATION_PROBLEM', 'JOIN_CHAT',
])

export function isLinearDebugTarget(chat?: SignTaskChat): boolean {
  if (!chat) return true
  if (chat.flow_graph || chat.delete_after != null) return false
  const steps = chat.steps
  if (!steps?.length) return (chat.actions ?? []).every(action => supportedActions.has(String(action.action)))

  const ids = steps.map(step => step?.step_id)
  if (ids.some(id => !id) || new Set(ids).size !== ids.length
      || (chat.initial_step_id != null && chat.initial_step_id !== ids[0])) return false
  const terminalFailures = [null, undefined, 'FAIL', '_TERMINAL_FAIL']
  return steps.every((step, index) => {
    const nextId = ids[index + 1] ?? 'COMPLETE'
    const kind = (step.node_type ?? 'action').toLowerCase()
    if (step.type && step.type.toLowerCase() !== kind) return false
    const next = step.next_step_id
    if (next != null && next !== nextId && !(nextId === 'COMPLETE' && next === '_TERMINAL_COMPLETE')) return false
    if (step.run_if || step.skip_if || step.retry_policy || step.loop_policy || step.terminal_branch_target) return false
    if (kind === 'action') {
      const terminal = step.terminal_policy || 'ignore'
      return supportedActions.has(String(step.action_type ?? step.action).toUpperCase())
        && ['ignore', 'stop_flow'].includes(terminal)
        && [...terminalFailures, nextId].includes(step.on_failure_step_id)
    }
    if (!terminalFailures.includes(step.on_failure_step_id)) return false
    if (kind === 'delay') return true
    const previous = steps[index - 1]
    return kind === 'wait_event' && Boolean(previous)
      && (previous.node_type ?? 'action').toLowerCase() === 'action'
      && (step.action_node_id == null || step.action_node_id === previous.step_id)
      && ['NEW_MESSAGE', 'ANY'].includes(step.event_type ?? 'NEW_MESSAGE')
  })
}

export function buildDebugAction(draft: TaskActionItem): DebugAction | null {
  if (draft.type === 'delay') {
    const value = draft.value.trim()
    if (ACTION_DELAY_RANGE.test(value)) {
      const bounds = value.split('-').map(bound => bound.trim())
      return bounds.every(bound => Number(bound) >= 0 && Number(bound) <= 300)
        ? { action: 'DELAY', delay_seconds: bounds.join('-') }
        : null
    }
    const seconds = /^\d+(?:\.\d+)?$|^\.\d+$/.test(value) ? Number(value) : NaN
    return seconds >= 0 && seconds <= 300 ? { action: 'DELAY', delay_seconds: seconds } : null
  }
  if (draft.type === 'custom_plugin' || draft.type === 'bot_cmd' || activeJoinReply(draft)) return null
  if (['send_text', 'click_text_button', 'join_chat'].includes(draft.type) && !draft.value.trim()) return null
  const action = buildSingleAction(draft)
  if (action) delete action.timeout_exact
  const source = draft.debugButtonSource
  if (action?.action === 3 && draft.matchMode === 'exact' && source) {
    return {
      ...action,
      source_message_id: source.messageId,
      source_message_revision: source.messageRevision,
      source_button_index: source.buttonIndex,
    }
  }
  return action
}

export function parseDebugAction(action: DebugAction): TaskActionItem {
  if (action.action === 'DELAY') {
    return { id: nextActionId(), type: 'delay', value: String(action.delay_seconds), aiPrompt: '' }
  }
  // API 支持卡片自身的 delay。编辑器把 delay 显示为独立卡片，调试会话须维持原来的卡片索引。
  const {
    delay: _delay,
    source_message_id: messageId,
    source_message_revision: messageRevision,
    source_button_index: buttonIndex,
    ...raw
  } = action
  const draft = parseSingleAction(raw)[0]
  if (draft.matchMode === 'exact' && messageId != null && messageRevision && buttonIndex != null) {
    draft.debugButtonSource = { messageId, messageRevision, buttonIndex }
  }
  return draft
}

export function mergeDebugAction(
  original: DebugAction,
  initial: DebugAction,
  edited: DebugAction,
): DebugAction {
  if (initial.action !== edited.action) return edited
  // 仅替换用户编辑的字段，保留服务端返回的默认值、显式 false、timeout 等配置。
  const merged = { ...original }
  const before = new Map(Object.entries(initial))
  const after = new Map(Object.entries(edited))
  for (const key of new Set([...before.keys(), ...after.keys()])) {
    if (JSON.stringify(before.get(key)) === JSON.stringify(after.get(key))) continue
    if (after.has(key)) Object.assign(merged, { [key]: after.get(key) })
    else delete (merged as unknown as Record<string, unknown>)[key]
  }
  return merged
}
