[根目录](../CLAUDE.md) > **frontend**

# Frontend 模块

> Vue 3 + TypeScript + Vite 构建的 TG-SignPulse Web 管理面板。

## 变更记录 (Changelog)

> 完整变更记录已拆分至 [`CHANGELOG.md`](./CHANGELOG.md)，避免 CLAUDE.md 过长影响上下文。

## 模块职责

提供完整 Web 管理界面：

- Dashboard 数据概览
- Telegram 账号管理（添加/编辑/删除/登录/设备/官方消息）
- 签到任务管理（CRUD/克隆/执行/历史/命中）
- 日志查看（登录审计 + 任务历史）
- 系统设置（全局/AI/Bot/Telegram API/数据管理/关于/用户资料）

## 入口与启动

| 文件 | 职责 |
|------|------|
| `index.html` | HTML 入口 |
| `src/main.ts` | `createApp` + Pinia + Router + i18n |
| `src/App.vue` | 根组件：`<router-view>` + 全局 Toast/Confirm 等 |
| `src/router/index.ts` | 路由 + `resolveAuthRedirect` 导航守卫 |
| `src/i18n/index.ts` | vue-i18n 实例 |

### 开发命令

```bash
pnpm run dev          # Vite 开发服务器（端口 3000）
pnpm run build       # vue-tsc -b + vite build
pnpm run preview     # 预览构建产物
pnpm run lint        # ESLint 静态检查（Flat Config + eslint-plugin-vue）
pnpm run lint:fix    # ESLint 自动修复
pnpm run api:types   # 从 FastAPI 离线导出 OpenAPI Schema 并生成 src/lib/api/openapi.generated.d.ts
pnpm run typecheck   # 仅类型检查
pnpm test            # vitest run
pnpm run test:watch  # vitest 监听
```

### Vite 要点（`vite.config.ts`）

- 代理 `/api` → `http://127.0.0.1:8080`（含 WebSocket）
- `vite-plugin-pwa` 仅保留 manifest/图标安装能力，使用自毁 Service Worker 退场旧离线缓存；`main.ts` 主动注销旧 SW 并清理 workbox/precache/API 缓存（首帧主题脚本位于 `public/theme-init.js` 以满足 CSP）

Node：`engines` 要求 `>=22.23.1 <23`（与根 `.nvmrc` 一致）。

## 对外接口（页面路由）

| 路径 | 名称 | 组件 | 职责 |
|------|------|------|------|
| `/` | — | Layout | 重定向 `/dashboard` |
| `/dashboard` | dashboard | Dashboard.vue | 概览 |
| `/accounts` | accounts | Accounts.vue | 账号 |
| `/tasks` | tasks | Tasks.vue | 签到任务 |
| `/plugins` | plugins | Plugins.vue | 插件中心（已安装 + 市场 + 在线编辑器） |
| `/logs` | logs | Logs.vue | 日志 |
| `/settings` | settings | Settings.vue | 设置（多子面板，重型子面板异步按需加载） |
| `/login` | login | Login.vue | 登录 |

### 导航守卫

- 无 token 访问业务页 → `/login`
- 有 token 访问登录页 → `/dashboard`
- JWT `exp` 过期 → 清 token（逻辑在 `lib/auth-guard.ts` + `stores/auth`）

## 关键依赖与配置

| 依赖 | 用途 |
|------|------|
| vue ^3.5 | 框架 |
| vue-router ^5 | 路由 |
| pinia ^3 | 状态 |
| vue-i18n ^11 | 国际化（`en-US` 懒加载，英文首屏异步 bootstrap） |
| @lucide/vue | 图标（品牌图标 `GithubIcon.vue` 本地内联） |
| @tanstack/vue-query | Server State 缓存基座（`lib/query-client.ts` + `lib/query-keys.ts`） |
| openapi-typescript | 前后端 OpenAPI 契约类型生成（`scripts/sync-openapi.mjs`） |
| tailwindcss ^4 | 样式（`src/style.css` 汇总 `src/styles/{tokens,base,primitives,terminal}.css`） |
| mermaid ^12 | 工作流拓扑图渲染（仅预览弹窗动态按需加载） |
| @codemirror/* ^6 | 插件 Python 代码编辑器（仅编辑弹窗动态按需加载） |
| vite ^8 + vite-plugin-pwa | 构建与可安装 PWA（`selfDestroying` 退场旧 Service Worker，不再预缓存入口/运行缓存） |
| eslint ^10 + eslint-plugin-vue | 前端静态检查门禁（CI `frontend-test` 强制执行） |
| vitest + @vue/test-utils | 单元测试 |

### 状态管理（`src/stores/`）

| Store | 职责 |
|-------|------|
| `auth.ts` | JWT（localStorage）、过期判断、logout |
| `accounts.ts` | 账号列表缓存与刷新 |
| `activeRuns.ts` | 进行中的签到运行状态 |

### API 层

- 入口：`src/lib/api.ts` → re-export `lib/api/index.ts`
- 域文件：`auth` / `accounts` / `sign-tasks` / `task-templates` / `keyword-hits` / `config` / `settings` / `logs` / `ops` / `plugins` / `data-dict` / `semantic` / `stream-tickets`
- 核心：`lib/api/core.ts`（`request`、Bearer、401 跳转；**不**从 barrel 对外暴露工具函数）
- 类型：`lib/types.ts`（`SignTask` 为主；ORM 风格 `Task`/`TaskLog` 已 deprecated）

### Composables（23）

| 文件 | 职责 |
|------|------|
| `useI18n.ts` | i18n 包装（引用最多） |
| `useTheme.ts` | 明暗主题 + View Transitions |
| `useToast.ts` | 全局提示 |
| `useConfirm.ts` | 确认对话框 |
| `useTaskListRuntime.ts` / `useTaskListActions.ts` | Tasks 列表运行时与批量动作 |
| `useTaskRunStream.ts` / `useTaskHits.ts` | 运行流 / 关键词命中 |
| `useDashboardData.ts` | Dashboard 数据 |
| `useLogsPage.ts` | 日志页 |
| `useSettingsPage.ts` / `Save` / `Backup` / `VersionCheck` | 设置页拆分 |
| `useAccountBatchCheck.ts` | 账号批量状态检查 |
| `useEscClose.ts` | Esc 关闭的窗口监听生命周期：active 判定 + canClose 守卫 |
| `useFormDirtyGuard.ts` | 通用表单脏状态防丢保护（关闭确认 + `beforeunload` + `onBeforeRouteLeave`） |

## 组件结构（87 个）

```
src/components/
├── 基础：Modal, ConfirmDialog, CustomSelect, MultiSelect, DatePicker,
│         GlobalToast, FlowLogViewer, PageRetry,
│         FilterChip（可清除筛选 chip，走 ui-chip-* 色板）,
│         ToneBadge（运行状态徽章，tone 由 lib/run-status 推导）
├── accounts/：AddAccountModal, EditAccountModal, DeviceManagerModal, OfficialMessagesModal
├── dashboard/：DashboardStatsCards, DashboardQuickActionsSection, DashboardRecentRunsCard,
│               DashboardUpcomingScheduleCard, DashboardHealthAlertsCard, DashboardRecentLogsCard, DashboardTrendsChart
├── plugins/：PluginsCenter, PluginsInstalledTab, PluginInstalledCard, PluginsMarketTab,
│             PluginEditorModal(+PythonCodeEditor), PluginTestModal, PluginCreate/Clone/Doc/
│             History/Storage/DevGuide/MarketReadmeModal（状态在 `composables/usePlugins*.ts`）
├── tasks/：Add/Edit/CloneTaskModal（含未保存关闭拦截）, TaskForm(+Actions/StepCard/PluginConfig/
│          PluginDebugModal/ReplyRules/Listen/Target), TaskScheduleFields, FlowMermaidPreviewModal,
│          SharedTaskTemplatesModal, TaskListCard, TaskListToolbar,
│          TaskLogsModal(+History/Hits/Calendar), TaskSignCalendar
└── settings/：UserProfileModal, General/Ai/Jev/BotNotify/TelegramApi/
               DataManagement/DataDict/TaskRuntime/AboutSettings, SettingsFieldHint（`PluginsSettings.vue` 保留薄转发层）
```

### 跨组件约定

1. **Token**：业务请求用 `useAuthStore().token`，勿散落读 localStorage
2. **错误提示**：列表/表单主路径 `useToast` / `notifyApiError`；弹窗可局部 `error` ref
3. **TaskForm payload**：`lib/task-form-payload.ts` 纯函数构造
4. **主任务 API**：只走 `/api/sign-tasks` 与 `/api/batch/sign-tasks`

## Views 要点

| 视图 | 要点 |
|------|------|
| Accounts | 见「Accounts 全链路」 |
| Tasks | 见「Tasks 全链路」 |
| Logs | 见「Logs / Dashboard / Settings」 |
| Settings | 见「Logs / Dashboard / Settings」 |
| Dashboard | 见「Logs / Dashboard / Settings」 |
| Login | TOTP 错误由后端语义驱动，避免脆弱文案匹配 |

## Accounts 全链路（`views/Accounts.vue`）

```text
Accounts.vue
  ├─ accountsStore.refreshAccounts（本页为单一事实来源，强制刷新）
  ├─ mapAccountInfoToUiItem + filterAccountsByQuery
  ├─ AvatarUrlCache + mapPool 并发拉头像（卸载 disposed 防 blob 泄漏）
  ├─ useAccountBatchCheck → 批量/单账号状态 Job 轮询
  └─ Add/Edit/Device/OfficialMessages Modal
```

### `useAccountBatchCheck`

| 能力 | 实现要点 |
|------|----------|
| 批量检测 | `startAccountStatusCheckJob` + `getAccountStatusCheckJob` 链式轮询 |
| 单账号 | `checkAccountsStatus` / 重检失败名单 |
| 进度 | `batchProgressPct`；结果写入 `batchResultMap` 并回写 UI `status` / `needs_relogin` |
| 取消 | `cancelAccountStatusCheckJob`；`onUnmounted` 停 poll |

其它：`deleteAccount` 确认删除；跳转 Tasks 可带 `?account=`；重登延时句柄卸载清理。

## Tasks 全链路（`views/Tasks.vue`）

页面本身偏薄：列表状态 + 深链 + 弹窗编排；重逻辑下沉 composable / 纯函数。

```text
Tasks.vue
  ├─ listSignTasks → mapSignTaskToListFields / withModeIcon
  ├─ useLatestResponseGuard（账号筛选竞态：丢弃过期响应）
  ├─ useTaskListRuntime  → activeRuns / 命中角标 / 头像 blob / 取消
  ├─ useTaskListActions  → 批量 / 克隆 / 启停 / 删除 / 单次 run
  ├─ TaskListToolbar + TaskListCard
  └─ Add/Edit/Clone/TaskLogs Modal
```

### `useTaskListRuntime`

| 能力 | 实现要点 |
|------|----------|
| 活跃 run | `useActiveRunsStore`：从任务 `active_run` seed + `refresh` 轮询；`ensurePolling` |
| 倒计时 | 有活跃 run 时 1s `nowTick`；用于冷却/等待文案 |
| 命中角标 | 监听模式任务 → `listKeywordHitGroups(group_by=task)` 链式轮询 |
| 头像 | `fetchChatAvatar` + 并发池；**blob URL 注册表**，列表替换/卸载统一 `revoke` |
| 取消 | `cancelSignTaskRun`；`cancelBusyKey` 防重复点 |
| 账号状态 | `listAccounts` 映射 invalid / needsRelogin 角标 |

### `useTaskListActions`

| 能力 | 实现要点 |
|------|----------|
| 账号解析 | 统一 `resolveTaskAccountName` / `resolveTaskRealAccounts`（跳过 `*` 通配） |
| 批量 | `batchSignTasks`：enable / disable / delete / run；delete 走 `useConfirm` |
| 克隆 | `cloneSignTask` + `CloneTaskModal`；**禁止把 `*` 当账号名提交** |
| 单次运行 | `startSignTaskRun`；多账号弹出 run 菜单；成功后 `openLogsAfterRun` |
| 启停/删除 | `toggleSignTaskEnabled` / `deleteSignTask` |

### 深链与筛选

| Query | 行为 |
|-------|------|
| `?account=` | 列表按账号过滤；`loadTasks` 带参；chip 可清除 |
| `?task=` | 写入搜索框 |
| `?tab=hits&task=` | 自动打开 `TaskLogsModal` 命中 Tab；关弹窗时去掉 `tab` 防反复弹出 |

筛选组合：`filterTasksByModeAndQuery`（全部 / 仅监听 / 仅定时 + 搜索）。

## Logs / Dashboard / Settings

### Logs（`useLogsPage` + 薄 `Logs.vue`）

| 能力 | 要点 |
|------|------|
| Tab | `tasks` 任务历史 / `login` 登录审计 |
| 任务筛选 | 账号、日期、成功/失败、`failure_category`；部分在前端再滤 |
| 竞态 | `useLatestResponseGuard` 分管列表 / 登录日志 / 详情 |
| 详情 | `getTaskHistoryLogDetail` → `FlowLogViewer` |
| 清空 | `clearTaskHistoryLogs` / `clearLoginAuditLogs` + `useConfirm` |
| 深链 | 可接 Dashboard 跳转的 `account` / `task` / `at` / `category` |

### Dashboard（`useDashboardData` + 薄 `Dashboard.vue`）

| 能力 | 要点 |
|------|------|
| 统计 | 活跃账号、任务总数、近成功/失败（多 API **隔离失败**，单项失败不拖垮整页） |
| 数据源 | `listSignTasks`、`getRecentAccountLogs`、`listScheduledJobs`、`listKeywordHits`、状态 Job |
| 实时 | 签到历史 **SSE**（`EventSource`）；先用 Bearer JWT 调 `issueStreamTicket` 换一次性票据再建流（URL 不放长效 JWT）；断线指数退避重连（上限 30s）；`disposed` 停写 store |
| 活跃 run | 共享 `useActiveRunsStore` |
| 导航 | 日志条目 → Logs 页 query（账号/任务/时间/失败分类） |

### Settings（`useSettingsPage` + 子面板组件）

`Settings.vue` 只接线；逻辑在 composable + `lib/settings-form`。

| 子模块 | 职责 |
|--------|------|
| `useSettingsPage` | 表单状态、脏检查、分节 snap、加载全局/TG/AI/运行时/内存 |
| `useSettingsSave` | 分节/全部保存、Bot 测试、保活手动执行 |
| `useSettingsBackup` | 导出/导入、WebDAV 测连/列表/下载、完整备份归档 |
| `useSettingsVersionCheck` | 关于页版本与检查更新 |
| 子组件 | General / TelegramApi / Ai / BotNotify / DataManagement / About |

脏状态：sticky 未保存横幅 + `dirtySectionLabels`；`onBeforeRouteLeave` 可拦截离开。

### 备份落点（WebDAV 远端与本地归档）

`DataManagementSettings` 围绕 WebDAV 远端备份、定时与保留策略、数据迁移与归档三大 Tab 组织，去除 S3 冗余实现。

| 约定 | 说明 |
|-------|------|
| 密钥不回显 | `webdavPasswordSet` 由 `applyGlobalSettingsToForm` 从 `*_set` 标记填充；输入框留空表示沿用已保存值，保存后清空输入并置位 |
| 保存前置 | 测连 / 列表 / 完整备份前都先 `saveGlobalSettings(token, buildBackupPayload())`，保证服务端读到本次填写的连接信息 |
| 归档与下载 | 支持直接下载当前系统 `.tar.gz` 备份包（`target=download`），以及将备份上传至 WebDAV 远端（`target=webdav`） |

## 测试与质量

- `frontend/src/test/*.spec.ts`（约 40 个）：auth、api、composables、task-form、locales 一致性等
- `pnpm run typecheck` / `pnpm run build` 为发布前基线

## 常见问题 (FAQ)

**Q: 如何与后端通信？**  
A: `/api` REST + 部分 WebSocket；开发期 Vite 代理到 `127.0.0.1:8080`。

**Q: 登录态？**  
A: localStorage 中 JWT（如 `tg-signer-token`），`Authorization: Bearer`。

**Q: 旧 Task API？**  
A: 前端不得再调用 `/api/tasks`；类型上优先 `SignTask`。

## 相关文件清单

- `package.json` / `vite.config.ts` / `tailwind.config.js` / `tsconfig*.json`
- `src/main.ts`、`App.vue`、`router/index.ts`
- `src/stores/*`、`src/composables/*`、`src/components/**`、`src/views/*`
- `src/lib/api.ts`、`src/lib/api/*`、`src/lib/types.ts` 及各类纯函数工具
- `src/test/*` — vitest 用例
