import { describe, expect, it } from 'vitest'
import automaticJoinFixture from './fixtures/automatic-join-flow.json'
import replyTextLinks from './fixtures/reply-text-links.json'
import { actionsToFlowSteps, buildActions, parseStepsToActions } from '../lib/task-form-utils'
import { buildJoinChatFlowGraph, parseJoinChatFlowGraph } from '../lib/task-join-chat-flow'
import type { TaskActionItem } from '../lib/types'

const auto: TaskActionItem = {
  id: 1, type: 'join_chat', value: '@manual_group', aiPrompt: '',
  dailyLimit: 2, minIntervalSeconds: 5,
  joinReply: { enabled: true, command: '/join', senderId: '456', source: 'linksAndButtons' },
}

describe('automatic join chat flow', () => {
  it('emits a linear graph with a scoped reply, required extraction and guarded JOIN_CHAT', () => {
    const graph = buildJoinChatFlowGraph([auto])!
    expect(graph.entry_node_id).toBe('step_0_join_send')
    expect(graph.nodes).toMatchObject({
      step_0_join_send: { action_type: 'SEND_TEXT', params: { text: '/join' }, next_node_id: 'step_0_join_reply' },
      step_0_join_reply: { node_type: 'wait_event', event_type: 'ANY', metadata: { sender_id: 456 }, next_node_id: 'step_0_join_extract' },
      step_0_join_extract: {
        node_type: 'extractor', source_field: 'prev.links', export_vars: { '1': 'join_target' },
        metadata: { required: true }, next_node_id: 'step_0',
      },
      step_0: {
        action_type: 'JOIN_CHAT',
        params: { chat: '{{ vars.join_target }}', daily_limit: 2, min_interval_seconds: 5 },
      },
    })
    expect(JSON.stringify(graph)).not.toContain('@manual_group')
  })

  it.each([
    ['linksAndButtons', 'prev.links'],
    ['visibleLinks', 'prev.output'],
    ['firstButton', 'prev.buttons.0.url'],
  ] as const)('round-trips %s alongside other actions and reply rules', (source, sourceField) => {
    const actions: TaskActionItem[] = [
      { id: 2, type: 'delay', value: '2.5', aiPrompt: '' },
      { ...auto, joinReply: { enabled: true, command: '/groups', senderId: '', source } },
      { id: 3, type: 'send_text', value: '/check', aiPrompt: '', wait_for_reply: true },
      auto,
    ]
    const graph = buildJoinChatFlowGraph(actions)!
    expect(graph.nodes).toMatchObject({
      step_0_delay: { next_node_id: 'step_0_join_send' },
      step_0_join_extract: { source_field: sourceField },
      step_1_wait: { next_node_id: 'step_2_join_send' },
    })
    expect((graph.nodes as Record<string, Record<string, unknown>>).step_0_join_reply).not.toHaveProperty('metadata')
    const parsed = parseJoinChatFlowGraph(JSON.parse(JSON.stringify(graph)))!
    expect(parsed.map(a => a.type)).toEqual(actions.map(a => a.type))
    expect(parsed[1].joinReply).toEqual(actions[1].joinReply)
    expect(buildJoinChatFlowGraph(parsed)).toEqual(graph)
  })

  it('rejects customized graphs so their extra fields and topology are preserved by the form', () => {
    const graph = buildJoinChatFlowGraph([auto])!
    const nodes = graph.nodes as Record<string, Record<string, unknown>>
    expect(parseJoinChatFlowGraph({ ...graph, nodes: {
      ...nodes, step_0_join_reply: { ...nodes.step_0_join_reply, timeout_seconds: 25 },
    } })).toBeNull()
    expect(parseJoinChatFlowGraph({ ...graph, error_handler_node_id: 'step_0' })).toBeNull()
    expect(buildJoinChatFlowGraph([{ ...auto, joinReply: { ...auto.joinReply!, enabled: false } }])).toBeUndefined()
  })
})

it('preserves a ranged delay and routes skipped or failed automatic joins to the next card', () => {
  const actions: TaskActionItem[] = [
    { id: 2, type: 'delay', value: '1-3', aiPrompt: '' },
    { ...auto, skip_if_matched: '已加入|already joined', continue_on_error: true, wait_for_reply: true },
    { id: 3, type: 'send_dice', value: '🎲', aiPrompt: '' },
  ]
  const graph = buildJoinChatFlowGraph(actions)!
  const nodes = graph.nodes as Record<string, Record<string, unknown>>
  expect(graph.entry_node_id).toBe('step_0_join_send')
  expect(nodes.step_0_join_send).toMatchObject({
    params: { text: '/join', delay: '1-3', skip_if_matched: '已加入|already joined' },
    on_skip_node_id: 'step_1',
    on_failure_node_id: 'step_1',
  })
  for (const id of ['step_0_join_reply', 'step_0_join_extract', 'step_0', 'step_0_wait']) {
    expect(nodes[id].on_failure_node_id).toBe('step_1')
  }
  expect(nodes.step_0).not.toHaveProperty('skip_if')
  expect(nodes.step_0.params).not.toHaveProperty('delay')
  const parsed = parseJoinChatFlowGraph(graph)!
  expect(parsed[0]).toMatchObject({ type: 'delay', value: '1-3' })
  expect(parsed[1]).toMatchObject({ skip_if_matched: '已加入|already joined', continue_on_error: true })
  expect(buildJoinChatFlowGraph(parsed)).toEqual(graph)
})

it.each([
  ['点击 t.me/xxx；请先验证', 't.me/xxx'],
  ['点击 t.me/xxx，继续', 't.me/xxx'],
  ['Click https://t.me/+sample,then verify', 'https://t.me/+sample'],
  ['Click (https://t.me/xxx). Then proceed.', 'https://t.me/xxx'],
  ['Click (https://t.me/xxx.) Then proceed.', 'https://t.me/xxx'],
  ['Click t.me/xxx;then verify', 't.me/xxx'],
  ['Click t.me/xxx? Then verify.', 't.me/xxx'],
  [`Contact ${['name', 't.me'].join('@')}/xxx`, undefined],
  ['Visit https://other.t.me/xxx', undefined],
  ['Visit https://t.me.example.com/xxx', undefined],
  ['Visit https://example.com/t.me/xxx', undefined],
  ['Visit t.me/xxx?foo=bar', undefined],
  ['Visit t.me/xxx.example', undefined],
])('extracts the expected visible link from %s', (text, expected) => {
  const graph = buildJoinChatFlowGraph([{ ...auto, joinReply: { ...auto.joinReply!, source: 'visibleLinks' } }])!
  const nodes = graph.nodes as Record<string, Record<string, unknown>>
  const pattern = nodes.step_0_join_extract.regex as string
  expect(nodes.step_0_join_reply.success_patterns).toEqual([pattern])
  expect(new RegExp(pattern.replace('(?i)', ''), 'i').exec(text)?.[1]).toBe(expected)
})


it('matches the graph exercised by the backend runner tests', () => {
  const aiTypes = ['vision_click', 'calc_send', 'vision_send', 'calc_click'] as const
  const cards: TaskActionItem[] = [
    { id: 0, type: 'delay', value: '1-3', aiPrompt: '' },
    {
      ...auto, dailyLimit: undefined, minIntervalSeconds: undefined,
      skip_if_matched: 'already joined', continue_on_error: true,
      joinReply: { ...auto.joinReply!, source: 'visibleLinks' },
    },
    { id: 2, type: 'send_dice', value: '🎲', aiPrompt: '', skip_if_matched: String.raw`done \d+` },
    ...aiTypes.map((type, index) => ({
      id: index + 3, type, value: '', aiPrompt: '{{ vars.prompt }}',
      skip_if_matched: index === 0 ? String.raw`done \d+` : undefined,
    })),
  ]
  expect(buildJoinChatFlowGraph(cards)).toEqual(automaticJoinFixture)
  expect(buildJoinChatFlowGraph(parseJoinChatFlowGraph(automaticJoinFixture)!)).toEqual(automaticJoinFixture)
})

it('reopens an earlier generated graph with its original regex and card options', () => {
  const pattern = String.raw`(?i)(?<![A-Za-z0-9_.:/@-])((?:https?://)?t\.me/(?:\+[A-Za-z0-9_-]+|joinchat/[A-Za-z0-9_-]+|[A-Za-z][A-Za-z0-9_]{0,31})/?)(?=[.,!\)\]\}，。！？、；]*(?:\s|$|[<>"']))`
  const graph = {
    entry_node_id: 'step_0_join_send',
    nodes: {
      step_0_join_send: { node_type: 'action', action_type: 'SEND_TEXT', params: { text: '/join' }, next_node_id: 'step_0_join_reply' },
      step_0_join_reply: {
        node_type: 'wait_event', event_type: 'ANY', success_patterns: [pattern],
        metadata: { sender_id: 456 }, next_node_id: 'step_0_join_extract',
      },
      step_0_join_extract: {
        node_type: 'extractor', source_field: 'prev.output', regex: pattern, export_vars: { '1': 'join_target' },
        metadata: { required: true }, next_node_id: 'step_0',
      },
      step_0: {
        node_type: 'action', action_type: 'JOIN_CHAT', params: { chat: '{{ vars.join_target }}', continue_on_error: true },
        skip_if: 'already joined', next_node_id: 'COMPLETE', on_failure_node_id: 'COMPLETE',
      },
    },
  }
  const parsed = parseJoinChatFlowGraph(graph)!
  expect(parsed[0]).toMatchObject({
    joinReply: { enabled: true, source: 'visibleLinks' }, skip_if_matched: 'already joined', continue_on_error: true,
  })
  expect(buildJoinChatFlowGraph(parsed)?.nodes).toMatchObject({
    step_0_join_send: { params: { text: '/join', skip_if_matched: 'already joined' }, on_skip_node_id: 'COMPLETE' },
  })
})


it('keeps a sibling action delay range on that action', () => {
  const actions: TaskActionItem[] = [
    auto,
    { id: 2, type: 'delay', value: '0.5-2.5', aiPrompt: '' },
    { id: 3, type: 'send_dice', value: '🎲', aiPrompt: '' },
  ]
  const graph = buildJoinChatFlowGraph(actions)!
  expect(graph.nodes).toMatchObject({
    step_0: { next_node_id: 'step_1' },
    step_1: { action_type: 'SEND_DICE', params: { delay: '0.5-2.5', dice: '🎲' } },
  })
  expect(buildJoinChatFlowGraph(parseJoinChatFlowGraph(graph)!)).toEqual(graph)
})


it.each(replyTextLinks)('applies the default extractor to the backend link candidates for $text', ({ links, target }) => {
  const graph = buildJoinChatFlowGraph([auto])!
  const nodes = graph.nodes as Record<string, Record<string, unknown>>
  const extractor = nodes.step_0_join_extract
  expect(extractor.source_field).toBe('prev.links')
  const pattern = new RegExp((extractor.regex as string).replace('(?i)', ''), 'i')
  const found = links.map(link => pattern.exec(link)?.[1]).find(Boolean)
  expect(found ?? null).toBe(target)
})

it('round-trips a sibling action skip matcher and bypasses the skipped action’s reply wait', () => {
  const action: TaskActionItem = {
    id: 2, type: 'send_dice', value: '🎲', aiPrompt: '', wait_for_reply: true,
    skip_if_matched: String.raw`done \d+`,
  }
  const steps = actionsToFlowSteps(buildActions([action]))
  expect(steps[0].params?.skip_if_matched).toBe(action.skip_if_matched)
  expect(steps[0]).not.toHaveProperty('skip_if')
  expect(parseStepsToActions(steps)?.[0].skip_if_matched).toBe(action.skip_if_matched)

  const graph = buildJoinChatFlowGraph([auto, action])!
  expect(graph.nodes).toMatchObject({
    step_1: {
      params: { skip_if_matched: action.skip_if_matched },
      next_node_id: 'step_1_wait',
      on_skip_node_id: 'COMPLETE',
    },
  })
  const parsed = parseJoinChatFlowGraph(graph)!
  expect(parsed[1]).toMatchObject({ skip_if_matched: action.skip_if_matched, wait_for_reply: true })
  expect(buildJoinChatFlowGraph(parsed)).toEqual(graph)
})

it('reopens previously generated sibling skip fields and saves them as action params', () => {
  const previous = structuredClone(automaticJoinFixture)
  const { step_1: dice, step_2: vision } = previous.nodes
  const nodes: Record<string, Record<string, unknown>> = { ...previous.nodes }
  for (const [id, node] of [['step_1', dice], ['step_2', vision]] as const) {
    const { on_skip_node_id: _skipTarget, params: { skip_if_matched, ...params }, ...step } = node
    nodes[id] = { ...step, params, skip_if: skip_if_matched }
  }
  const parsed = parseJoinChatFlowGraph({ ...previous, nodes })!
  expect(parsed.filter(action => action.type === 'send_dice' || action.type === 'vision_click')
    .map(action => action.skip_if_matched)).toEqual([String.raw`done \d+`, String.raw`done \d+`])
  expect(buildJoinChatFlowGraph(parsed)).toEqual(automaticJoinFixture)
})
