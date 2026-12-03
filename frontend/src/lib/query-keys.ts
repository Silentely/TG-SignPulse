/**
 * 全站 Server State Query Keys 统一工厂。
 * 所有页面与 composable 均应通过此工厂声明与失效缓存键，避免硬编码字符串散落。
 */
export const queryKeys = {
  accounts: {
    all: ['accounts'] as const,
    list: () => [...queryKeys.accounts.all, 'list'] as const,
    devices: (name: string) => [...queryKeys.accounts.all, 'devices', name] as const,
    messages: (name: string) => [...queryKeys.accounts.all, 'messages', name] as const,
  },
  tasks: {
    all: ['tasks'] as const,
    list: () => [...queryKeys.tasks.all, 'list'] as const,
    history: (taskName: string, accountName?: string) =>
      [...queryKeys.tasks.all, 'history', taskName, accountName ?? ''] as const,
    hits: (taskName: string) => [...queryKeys.tasks.all, 'hits', taskName] as const,
  },
  dashboard: {
    all: ['dashboard'] as const,
    summary: () => [...queryKeys.dashboard.all, 'summary'] as const,
    trends: (days: number) => [...queryKeys.dashboard.all, 'trends', days] as const,
  },
  logs: {
    all: ['logs'] as const,
    list: (filters: Record<string, unknown>) => [...queryKeys.logs.all, 'list', filters] as const,
  },
  plugins: {
    all: ['plugins'] as const,
    installed: () => [...queryKeys.plugins.all, 'installed'] as const,
    diagnostics: () => [...queryKeys.plugins.all, 'diagnostics'] as const,
    market: () => [...queryKeys.plugins.all, 'market'] as const,
    source: (name: string) => [...queryKeys.plugins.all, 'source', name] as const,
  },
  settings: {
    all: ['settings'] as const,
    global: () => [...queryKeys.settings.all, 'global'] as const,
    version: () => [...queryKeys.settings.all, 'version'] as const,
  },
} as const
