import { describe, expect, it } from 'vitest'
import type { OpenApiPaths, OpenApiSchemas } from '../lib/api'

/**
 * 编译期 OpenAPI 契约守卫：
 * 确保前后端核心接口路径与模型在 `openapi.generated.d.ts` 中持续存在。
 */
type AssertKey<T, K extends keyof T> = K

describe('OpenAPI 契约类型守卫', () => {
  it('核心与新增后端接口路径在 OpenAPI 契约中均有定义', () => {
    const corePaths: Array<
      AssertKey<
        OpenApiPaths,
        | '/api/accounts'
        | '/api/accounts/{account_name}/session/reset'
        | '/api/accounts/{account_name}/folders/{folder_id}/chats'
        | '/api/ops/health-audit'
        | '/api/ops/ai-diagnose'
        | '/api/sign-tasks'
        | '/api/events/ticket'
        | '/api/plugins'
      >
    > = [
      '/api/accounts',
      '/api/accounts/{account_name}/session/reset',
      '/api/accounts/{account_name}/folders/{folder_id}/chats',
      '/api/ops/health-audit',
      '/api/ops/ai-diagnose',
      '/api/sign-tasks',
      '/api/events/ticket',
      '/api/plugins',
    ]
    expect(corePaths).toHaveLength(8)
  })

  it('新增端点请求与响应 Schema 字段与 OpenAPI 契约对齐', () => {
    const resetRes: OpenApiSchemas['AccountSessionResetResponse'] = {
      ok: true,
      backed_up: true,
      backup_dir: '/data/backups/demo',
      message: 'reset ok',
    }
    const auditRes: OpenApiSchemas['HealthAuditResponse'] = {
      score: 95,
      checks: [
        {
          id: 'session_health',
          category: 'accounts',
          status: 'ok',
          title: '账号会话正常',
          detail: '0 异常',
          action_hint: '',
        },
      ],
    }
    const diagReq: OpenApiSchemas['AIDiagnoseRequest'] = {
      account_name: 'demo',
      task_name: 'daily',
      question: '为什么失败',
    }
    const diagRes: OpenApiSchemas['AIDiagnoseResponse'] = {
      root_cause: 'timeout',
      confidence: 'high',
      suggestions: ['检查代理'],
      sanitized_context_bytes: 128,
    }
    expect(resetRes.ok).toBe(true)
    expect(auditRes.score).toBe(95)
    expect(diagReq.account_name).toBe('demo')
    expect(diagRes.sanitized_context_bytes).toBe(128)
  })

  it('OpenApiSchemas 类型工具可正常引用', () => {
    const schemaKeys: Array<keyof OpenApiSchemas> = []
    expect(Array.isArray(schemaKeys)).toBe(true)
  })
})

describe('单步调试 OpenAPI 契约', () => {
  it('执行请求携带版本和副作用确认，响应提供下一步边界', () => {
    type Step = OpenApiPaths['/api/debug-sessions/{session_id}/step']['post']
    const payload: Step['requestBody']['content']['application/json'] = {
      version: 1,
      confirm_side_effects: true,
    }
    const effects: OpenApiSchemas['DebugNextStep']['side_effects'] = ['click_button']
    const status: Step['responses'][200]['content']['application/json']['status'] = 'paused'
    expect(payload.version).toBe(1)
    expect(effects).toEqual(['click_button'])
    expect(status).toBe('paused')
  })

  it('按钮回复返回选取时的修订与从零开始的实际位置', () => {
    const reply: OpenApiSchemas['DebugMessage'] = {
      message_id: 10,
      text: '请选择',
      revision: 'a'.repeat(64),
      buttons: [{ text: '签到', index: 0 } satisfies OpenApiSchemas['DebugButton']],
    }
    expect(reply.revision).toHaveLength(64)
    expect(reply.buttons?.[0].index).toBe(0)
  })
})
