/**
 * PulseFlow 工作流与语义判定共享类型定义。
 */

export type SemanticPolicyMode = 'off' | 'observe' | 'assist' | 'auto' | (string & {})

export interface SemanticPolicy {
  mode?: SemanticPolicyMode
  goal?: string
  min_probability?: number
  min_margin?: number
  [key: string]: unknown
}

export interface SemanticSuggestionPatch {
  op: string
  path: string
  old?: unknown
  value: unknown
}

export interface FlowValidationIssue {
  level: 'error' | 'warning'
  node_id?: string | null
  message: string
}

export interface PreviewFlowResponse {
  valid: boolean
  node_count: number
  entry_node_id?: string | null
  mermaid: string
  errors: FlowValidationIssue[]
  warnings: FlowValidationIssue[]
}

export interface GroupReplyFields {
  reply_requirement?: string
  remind_after_days?: number
  confirmed_provider?: string
  confirmed_model?: string
  confirmed_endpoint_fingerprint?: string
  confirmed_chat_id?: number
}

export interface FlowActionParams extends GroupReplyFields {
  delay?: string
  skip_if_matched?: string
  text?: string
  dice?: string
  ai_prompt?: string
  reply_mode?: 'auto' | 'text' | 'button'
  bot_username?: string
  command_prefix?: string
  chat?: string | number
  daily_limit?: number
  min_interval_seconds?: number
  plugin_name?: string
  params?: Record<string, unknown>
  mode?: 'reactive' | 'active'
  semantic_button?: SemanticPolicy
  match_mode?: 'exact'
  button_index?: number
  semantic_triage?: SemanticPolicy
  continue_on_error?: boolean
  [key: string]: unknown
}

export interface FlowGraph {
  version?: number
  entry_node_id?: string | null
  nodes?: Record<string, Record<string, unknown>> | Array<Record<string, unknown>>
  edges?: Array<Record<string, unknown>>
  [key: string]: unknown
}

export interface FlowStep {
  step_id?: string
  id?: string
  node_type?: 'action' | 'delay' | 'wait_event' | (string & {})
  type?: string
  action_type?: string | number
  action?: string | number
  params?: FlowActionParams
  config?: FlowActionParams
  next_step_id?: string | null
  on_failure_step_id?: string | null
  skip_if?: string
  terminal_policy?: string
  delay_seconds?: number | string
  seconds?: number | string
  event_type?: string
  success_patterns?: string[]
  failure_patterns?: string[]
  filter_patterns?: string[]
  retry_keywords?: string[]
  retry_interval?: number
  max_retries?: number
  semantic_result?: SemanticPolicy
  cases?: Record<string, string>
  default_target?: string | null
  match_target?: string | null
  mismatch_target?: string | null
  variable_name?: string
  regex?: string
  source?: string
  subflow_graph?: FlowGraph
  branches?: Array<Record<string, unknown>>
  timeout_seconds?: number
  timeout_exact?: boolean
  [key: string]: unknown
}

export type FlowStepConfig = FlowStep

export interface FlowChatConfig {
  steps?: FlowStep[]
  flow_graph?: FlowGraph
  initial_step_id?: string
}
