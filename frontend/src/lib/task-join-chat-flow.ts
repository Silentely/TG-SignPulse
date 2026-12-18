import type { FlowGraph, FlowStep, JoinReplyDraft, JoinReplySource, TaskActionItem } from './types'
import { actionsToFlowSteps, buildActions, collectStandaloneDelays, parseStepsToActions } from './task-form-utils'

export const DEFAULT_JOIN_COMMAND = '/join'

const JOIN_TARGET = '{{ vars.join_target }}'
const LINK_PATTERN = String.raw`((?:https?://)?t\.me/(?:\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|[A-Za-z][A-Za-z0-9_]{0,31})/?)`
const LEGACY_VISIBLE_LINK_PATTERN = String.raw`(?i)(?<![A-Za-z0-9_.:/@-])${LINK_PATTERN}(?=[.,!\)\]\}，。！？、；]*(?:\s|$|[<>"']))`
// Treat prose punctuation as a separator without accepting a partial domain, path or query.
const VISIBLE_LINK_PATTERN = String.raw`(?i)(?<![A-Za-z0-9_.:/@-])${LINK_PATTERN}(?=[.?:]*(?:\s|$|[,;!\)\]\}<>"'，。！？、；：]))`
const SOURCES: Record<JoinReplySource, string> = {
  linksAndButtons: 'prev.links',
  visibleLinks: 'prev.output',
  firstButton: 'prev.buttons.0.url',
}

export function activeJoinReply(action: TaskActionItem): JoinReplyDraft | undefined {
  return action.type === 'join_chat' && action.joinReply?.enabled ? action.joinReply : undefined
}

export function joinReplyValidation(reply: JoinReplyDraft) {
  const senderId = reply.senderId.trim()
  return {
    command: !reply.command.trim(),
    senderId: senderId !== '' && (!/^[1-9][0-9]*$/.test(senderId) || !Number.isSafeInteger(Number(senderId))),
  }
}

/** Expand automatic JOIN_CHAT cards inline, keeping the existing step mapping for all other actions. */
export function buildJoinChatFlowGraph(actions: TaskActionItem[]): FlowGraph | undefined {
  return buildGraph(actions)
}

type GraphFormat = 'current' | 'previous' | 'initial'

function buildGraph(actions: TaskActionItem[], format: GraphFormat = 'current'): FlowGraph | undefined {
  const executable = actions.filter(action => action.type !== 'delay')
  const replies = new Map<string, JoinReplyDraft>()
  executable.forEach((action, index) => {
    const reply = activeJoinReply(action)
    if (reply) replies.set(`step_${index}`, reply)
  })
  if (!replies.size) return undefined

  const steps = actionsToFlowSteps(buildActions(actions), collectStandaloneDelays(actions))
  const nodes: Record<string, Record<string, unknown>> = {}
  const nextById = new Map(steps.map(step => [step.step_id, step.next_step_id]))
  const failureById = new Map<string, string>()
  const initial = format === 'initial'
  const visiblePattern = initial ? LEGACY_VISIBLE_LINK_PATTERN : VISIBLE_LINK_PATTERN
  const entryFor = (id?: string | null) => id && replies.has(id) ? `${id}_join_send` : id

  for (const step of steps) {
    const { step_id: id, next_step_id, on_failure_step_id, ...node } = step
    if (!id) continue
    const reply = replies.get(id)
    const skipPattern = node.params?.skip_if_matched
    const waitId = `${id}_wait`
    const nextCard = entryFor(next_step_id === waitId ? nextById.get(waitId) : next_step_id) ?? 'COMPLETE'
    if (skipPattern && node.params && (initial || (format === 'previous' && !reply))) {
      node.skip_if = skipPattern
      delete node.params.skip_if_matched
    }
    if (reply) {
      const senderId = reply.senderId.trim()
      const failureEdge = !initial && on_failure_step_id ? { on_failure_node_id: nextCard } : {}
      const sendParams: FlowStep['params'] = { text: reply.command.trim() }
      if (!initial) {
        if (skipPattern) sendParams.skip_if_matched = skipPattern
        if (node.params?.delay) sendParams.delay = node.params.delay
        if (on_failure_step_id) {
          failureById.set(id, nextCard)
          if (next_step_id === waitId) failureById.set(waitId, nextCard)
        }
      }
      nodes[`${id}_join_send`] = {
        node_type: 'action', action_type: 'SEND_TEXT', params: sendParams,
        ...(sendParams.skip_if_matched ? { on_skip_node_id: nextCard } : {}),
        ...failureEdge, next_node_id: `${id}_join_reply`,
      }
      nodes[`${id}_join_reply`] = {
        node_type: 'wait_event', event_type: 'ANY',
        ...(senderId ? { metadata: { sender_id: Number(senderId) } } : {}),
        // Require text to match before accepting the event so an empty reply cannot reuse prior output.
        ...(reply.source === 'visibleLinks' ? { success_patterns: [visiblePattern] } : {}),
        ...failureEdge, next_node_id: `${id}_join_extract`,
      }
      nodes[`${id}_join_extract`] = {
        node_type: 'extractor', source_field: SOURCES[reply.source],
        regex: reply.source === 'visibleLinks' ? visiblePattern : `(?i)^${LINK_PATTERN}$`,
        export_vars: { '1': 'join_target' }, metadata: { required: true }, ...failureEdge, next_node_id: id,
      }
      node.params = { ...node.params, chat: JOIN_TARGET }
      if (!initial) {
        delete node.params.skip_if_matched
        delete node.params.delay
      }
    }
    // A newly added plugin with no explicit mode is read back as reactive by the existing step parser.
    if (node.action_type === 'CUSTOM_PLUGIN' && node.params?.mode === undefined) {
      node.params = { ...node.params, mode: 'reactive' }
    }
    const failureTarget = failureById.get(id) ?? entryFor(on_failure_step_id)
    nodes[id] = {
      ...node,
      next_node_id: entryFor(next_step_id),
      ...(failureTarget ? { on_failure_node_id: failureTarget } : {}),
      ...(format === 'current' && !reply && skipPattern ? { on_skip_node_id: nextCard } : {}),
    }
  }

  return { entry_node_id: entryFor(steps[0]?.step_id), nodes }
}

function canonicalGraph(graph: FlowGraph | undefined): string | undefined {
  return JSON.stringify(graph, (_, value) => {
    if (!value || typeof value !== 'object' || Array.isArray(value)) return value
    return Object.fromEntries(Object.keys(value).sort().map(key => [key, value[key]]))
  })
}

/** Only open graphs that the form can regenerate exactly. Extra fields or edges stay preserved. */
export function parseJoinChatFlowGraph(graph: FlowGraph): TaskActionItem[] | null {
  const nodes = graph.nodes
  const entry = graph.entry_node_id
  if (!nodes || Array.isArray(nodes) || typeof entry !== 'string') return null

  let id = entry
  const steps: FlowStep[] = []
  const visited = new Set<string>()
  const replies = new Map<string, JoinReplyDraft>()
  while (id !== 'COMPLETE') {
    if (visited.has(id) || !Object.hasOwn(nodes, id)) return null
    visited.add(id)
    const node: Record<string, unknown> = nodes[id]
    if (!node || typeof node.next_node_id !== 'string') return null
    if (id.endsWith('_join_send')) {
      const joinId = id.slice(0, -'_join_send'.length)
      const command = (node.params as FlowStep['params'])?.text
      const senderId = (nodes[`${joinId}_join_reply`]?.metadata as { sender_id?: number })?.sender_id
      const sourceField = nodes[`${joinId}_join_extract`]?.source_field
      const source = (Object.keys(SOURCES) as JoinReplySource[]).find(key => SOURCES[key] === sourceField)
      if (typeof command !== 'string' || !source) return null
      replies.set(joinId, { enabled: true, command, senderId: String(senderId ?? ''), source })
    } else if (!id.endsWith('_join_reply') && !id.endsWith('_join_extract')) {
      const step: FlowStep = { ...node, step_id: id, on_failure_step_id: node.on_failure_node_id as string | undefined }
      if (replies.has(id)) {
        const sendParams = nodes[`${id}_join_send`]?.params as FlowStep['params']
        if (sendParams?.skip_if_matched !== undefined || sendParams?.delay !== undefined) {
          step.params = {
            ...step.params,
            ...(sendParams.skip_if_matched !== undefined ? { skip_if_matched: sendParams.skip_if_matched } : {}),
            ...(sendParams.delay !== undefined ? { delay: sendParams.delay } : {}),
          }
        }
      }
      steps.push(step)
    }
    id = node.next_node_id
  }
  if (!replies.size) return null

  try {
    const actions = parseStepsToActions(steps)
    if (!actions) return null
    actions.filter(action => action.type !== 'delay').forEach((action, index) => {
      const reply = replies.get(`step_${index}`)
      if (action.type === 'join_chat' && reply) {
        action.value = ''
        action.joinReply = reply
      }
    })
    const savedGraph = canonicalGraph(graph)
    // Accept the exact encodings emitted by older forms.
    const formats: GraphFormat[] = ['current', 'previous', 'initial']
    return formats.some(format => savedGraph === canonicalGraph(buildGraph(actions, format))) ? actions : null
  } catch {
    // Advanced graph params can have types that the linear action editor cannot read.
    return null
  }
}
