import type { MarketSourceConfig } from '../lib/api'

export type MarketSourceType = MarketSourceConfig['source_type']
export type MarketStatusFilter = 'all' | 'not_installed' | 'loaded' | 'installed' | 'upgradable'
export type MarketSortBy = 'default' | 'updated' | 'name' | 'status'
export type PluginFilterMode = 'all' | 'reactive' | 'active'
export type PluginFilterType = 'all' | 'builtin' | 'custom' | 'issue'
export type PluginSortBy = 'default' | 'runs' | 'success_rate' | 'duration' | 'name'
export type PluginsCenterTab = 'installed' | 'market'

export interface TestSnapshot {
  text: string
  params: Record<string, unknown>
}

export interface SdkSnippet {
  labelKey: string
  code: string
}

export const SDK_SNIPPETS: SdkSnippet[] = [
  {
    labelKey: 'settings.pluginsSnippetParam',
    code: 'target_param = ctx.get_param("param_key", default="default_value")',
  },
  {
    labelKey: 'settings.pluginsSnippetStorageGet',
    code: 'val = await ctx.storage.get("key", default=None)',
  },
  {
    labelKey: 'settings.pluginsSnippetStorageSet',
    code: 'await ctx.storage.set("key", "stored_value")',
  },
  {
    labelKey: 'settings.pluginsSnippetGlobalStorage',
    code: 'await ctx.global_storage.set("global_cache_key", "cached_value")',
  },
  {
    labelKey: 'settings.pluginsSnippetSendMsg',
    code: 'await ctx.send_message("主动推送消息内容")',
  },
  {
    labelKey: 'settings.pluginsSnippetReply',
    code: 'await ctx.reply("已接收并处理您的指令")',
  },
  {
    labelKey: 'settings.pluginsSnippetEditMsg',
    code: 'await ctx.edit_message("已更新处理状态")',
  },
  {
    labelKey: 'settings.pluginsSnippetDeleteMsg',
    code: 'await ctx.delete_message()',
  },
  {
    labelKey: 'settings.pluginsSnippetLog',
    code: 'ctx.log("[自定义日志] 处理完毕")',
  },
]

const VALID_MARKET_SOURCE_TYPES: ReadonlySet<MarketSourceType> = new Set([
  'github',
  'jsdelivr',
  'ghproxy',
  'local',
  'custom',
])

export function isMarketSourceType(value: string): value is MarketSourceType {
  return VALID_MARKET_SOURCE_TYPES.has(value as MarketSourceType)
}

export function normalizeMarketSourceType(value: string): MarketSourceType {
  return isMarketSourceType(value) ? value : 'github'
}

export function isValidHttpUrl(url?: string | null): boolean {
  if (!url) return false
  try {
    const parsed = new URL(url)
    return parsed.protocol === 'http:' || parsed.protocol === 'https:'
  } catch {
    return false
  }
}

export function extractPluginAuditError(err: unknown): { code: string; message: string } {
  if (typeof err !== 'object' || err === null) {
    return { code: '', message: String(err) }
  }
  const record = err as Record<string, unknown>
  const detail = record.detail
  const detailRecord =
    typeof detail === 'object' && detail !== null ? (detail as Record<string, unknown>) : null

  const code =
    (typeof record.code === 'string' && record.code) ||
    (typeof detailRecord?.code === 'string' && detailRecord.code) ||
    ''

  const message =
    (typeof record.message === 'string' && record.message) ||
    (typeof detail === 'string' && detail) ||
    (typeof detailRecord?.message === 'string' && detailRecord.message) ||
    String(err)

  return { code, message }
}

export function downloadBlob(blob: Blob, filename: string): void {
  const url = URL.createObjectURL(blob)
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  document.body.appendChild(a)
  a.click()
  document.body.removeChild(a)
  URL.revokeObjectURL(url)
}
