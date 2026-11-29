# TG-SignPulse Design System Specification (`DESIGN.md`)

> **权威视觉规范 — Google Antigravity IDE 风格体系**
> 本规范将 Google Antigravity IDE（反重力 IDE）的桌面端智能体工作台审美转译为 TG-SignPulse Web 控制台的设计契约。
> 规范中每一项均明确标注来源：**[查证]**（基于公开资料检索确认）或 **[推断]**（结合 Material Design 3 与现代桌面 IDE 工程实践补全）。

---

## 1. 核心设计原则（Design Principles）

1. **沉静理性的智能体工作台（Calm Agentic Workbench）** `[查证]`
   - Antigravity IDE 以深邃低眩光的冷调炭黑（`#121317`）与高可读性纯白/浅灰双主题为核心，服务于长时间代码管理与多任务编排。
   - TG-SignPulse 作为 Telegram 自动化任务控制中心，延续同样的低干扰、高信息密度与清晰层级，不堆砌炫目霓虹或重度渐变。

2. **色调阶梯分层优先于重阴影（Tonal Surface Elevation Over Heavy Shadows）** `[查证]`
   - 面板、侧栏、卡片与输入控件之间主要依靠**色调明度阶梯（Tonal Stepping）**与 **1px 发丝边框（Hairline Borders）**建立层级，而非厚重的模糊投影。
   - 仅浮层（弹窗 Modal、下拉菜单 Dropdown、日历弹出层、全局 Toast）使用克制的环境阴影。

3. **Google Blue 交互语义与严格状态分离（Semantic Clarity）** `[查证]`
   - 交互主色采用 Google 体系蓝色（浅色 `#1a73e8`、深色 `#8ab4f8`），与成功（绿）、警告/人工复核（琥珀）、错误/危险（红）、中性（灰）严格分离，确保任务状态一眼可辨。

4. **双主题几何一致与向后兼容（Unified Geometry & Token Continuity）** `[推断]`
   - 明/暗两套主题共享完全一致的间距栅格（4px 基准）、圆角阶梯、字号层级与组件高度。
   - 所有 `--ag-*` 新令牌均完整映射到既有 `--sp-*` 变量，保证全部既有视图与测试零回归。

5. **控制台领域隔离（Integrated Terminal Integrity）** `[推断]`
   - 运行日志与终端输出区（`.ui-terminal` / `.ui-terminal-block`）在明/暗模式下均保持统一的深色集成终端表面，维持等宽日志扫描体验。

---

## 2. 颜色令牌系统（Color Tokens）

所有令牌定义于 `frontend/src/style.css` 的 `:root`（Light）与 `.dark`（Dark）作用域。新增 `--ag-*` 作为 Antigravity 语义源令牌，并保留全部既有 `--sp-*` 变量映射到对应语义。

### 2.1 浅色主题（Light Mode）

| 语义角色 | `--ag-*` 令牌 | `--sp-*` 映射 | 色值 | 来源 |
| :--- | :--- | :--- | :--- | :--- |
| 纯净画布 | `--ag-canvas` | `--sp-canvas` | `#ffffff` | `[查证]` |
| 应用底色 | `--ag-bg` | `--sp-bg` | `#f6f8fc` | `[推断]` |
| 卡片表面 | `--ag-surface` | `--sp-surface` / `--sp-bg-elevated` | `#ffffff` | `[查证]` |
| 微弱表面 | `--ag-surface-subtle` | `--sp-surface-subtle` / `--sp-bg-elevated-2` | `#f8f9fc` | `[推断]` |
| 静音填充（输入/悬停） | `--ag-surface-muted` | `--sp-surface-muted` / `--sp-bg-muted` | `#eef2f7` | `[推断]` |
| 浮层表面（弹窗/菜单） | `--ag-surface-elevated` | `--sp-surface-elevated` / `--sp-surface-raised` / `--sp-surface-overlay` | `#ffffff` | `[推断]` |
| 标准边框 | `--ag-border` | `--sp-border` | `#e1e5ed` | `[推断]` |
| 微弱分割线 | `--ag-border-subtle` | `--sp-border-subtle` | `#edf0f5` | `[推断]` |
| 强调/悬停边框 | `--ag-border-strong` | `--sp-border-strong` | `#c5ccd8` | `[推断]` |
| 主文字 | `--ag-text-primary` | `--sp-text-primary` / `--sp-text` / `--sp-fg` | `#121317` | `[查证]` |
| 次级文字 | `--ag-text-secondary` | `--sp-text-secondary` / `--sp-fg-secondary` | `#45474d` | `[查证]` |
| 辅助/元信息文字 | `--ag-text-muted` | `--sp-text-muted` / `--sp-fg-muted` | `#5f6368` | `[推断]` |
| 禁用文字 | `--ag-text-disabled` | `--sp-text-disabled` / `--sp-fg-disabled` | `#9aa0a6` | `[推断]` |
| 主交互强调色 | `--ag-accent` | `--sp-accent` / `--sp-info` | `#1a73e8` | `[查证]` |
| 主交互悬停 | `--ag-accent-hover` | `--sp-accent-hover` | `#1557b0` | `[推断]` |
| 主交互柔底 | `--ag-accent-soft` | `--sp-accent-soft` / `--sp-info-soft` | `rgba(26, 115, 232, 0.10)` | `[推断]` |
| 成功语义 | `--ag-success` | `--sp-success` | `#137333` | `[推断]` |
| 成功柔底 | `--ag-success-soft` | `--sp-success-soft` | `rgba(19, 115, 51, 0.10)` | `[推断]` |
| 警告语义 | `--ag-warning` | `--sp-warning` | `#b06000` | `[推断]` |
| 警告柔底 | `--ag-warning-soft` | `--sp-warning-soft` | `rgba(176, 96, 0, 0.11)` | `[推断]` |
| 危险/错误语义 | `--ag-danger` | `--sp-danger` | `#c5221f` | `[推断]` |
| 危险柔底 | `--ag-danger-soft` | `--sp-danger-soft` | `rgba(197, 34, 31, 0.10)` | `[推断]` |
| 紫色辅助 | `--ag-violet` | `--sp-violet` | `#7c3aed` | `[推断]` |

### 2.2 深色主题（Dark Mode，IDE 默认美学）

| 语义角色 | `--ag-*` 令牌 | `--sp-*` 映射 | 色值 | 来源 |
| :--- | :--- | :--- | :--- | :--- |
| 深色基准画布 | `--ag-canvas` | `--sp-canvas` / `--sp-bg` | `#121317` | `[查证]` |
| 卡片表面 (+1 阶) | `--ag-surface` | `--sp-surface` / `--sp-bg-elevated` | `#181a20` | `[推断]` |
| 微弱表面 | `--ag-surface-subtle` | `--sp-surface-subtle` | `#15171c` | `[推断]` |
| 静音填充（输入/槽位） | `--ag-surface-muted` | `--sp-surface-muted` / `--sp-bg-muted` | `#1f222a` | `[推断]` |
| 浮层表面 (+2 阶) | `--ag-surface-elevated` | `--sp-surface-elevated` / `--sp-surface-raised` / `--sp-bg-elevated-2` | `#232630` | `[推断]` |
| 最高浮层 | `--ag-surface-overlay` | `--sp-surface-overlay` | `#282c37` | `[推断]` |
| 标准边框 | `--ag-border` | `--sp-border` | `#2a2e39` | `[推断]` |
| 微弱分割线 | `--ag-border-subtle` | `--sp-border-subtle` | `#20232c` | `[推断]` |
| 强调/悬停边框 | `--ag-border-strong` | `--sp-border-strong` | `#3c4150` | `[推断]` |
| 主文字 | `--ag-text-primary` | `--sp-text-primary` / `--sp-text` / `--sp-fg` | `#f1f3f4` | `[推断]` |
| 次级文字 | `--ag-text-secondary` | `--sp-text-secondary` / `--sp-fg-secondary` | `#c4c7cf` | `[推断]` |
| 辅助/元信息文字 | `--ag-text-muted` | `--sp-text-muted` / `--sp-fg-muted` | `#8e93a0` | `[推断]` |
| 禁用文字 | `--ag-text-disabled` | `--sp-text-disabled` / `--sp-fg-disabled` | `#5c616e` | `[推断]` |
| 主交互强调色 | `--ag-accent` | `--sp-accent` / `--sp-info` | `#8ab4f8` | `[查证/推断]` |
| 主交互悬停 | `--ag-accent-hover` | `--sp-accent-hover` | `#aecbfa` | `[推断]` |
| 主交互柔底 | `--ag-accent-soft` | `--sp-accent-soft` / `--sp-info-soft` | `rgba(138, 180, 248, 0.14)` | `[推断]` |
| 成功语义 | `--ag-success` | `--sp-success` | `#81c995` | `[推断]` |
| 成功柔底 | `--ag-success-soft` | `--sp-success-soft` | `rgba(129, 201, 149, 0.14)` | `[推断]` |
| 警告语义 | `--ag-warning` | `--sp-warning` | `#fdd663` | `[推断]` |
| 警告柔底 | `--ag-warning-soft` | `--sp-warning-soft` | `rgba(253, 214, 99, 0.14)` | `[推断]` |
| 危险/错误语义 | `--ag-danger` | `--sp-danger` | `#f28b82` | `[推断]` |
| 危险柔底 | `--ag-danger-soft` | `--sp-danger-soft` | `rgba(242, 139, 130, 0.14)` | `[推断]` |
| 紫色辅助 | `--ag-violet` | `--sp-violet` | `#c58af9` | `[推断]` |

### 2.3 集成终端表面（Terminal / Logs，全主题固定深色） `[推断]`
- `--sp-terminal-bg`: `#0d0f13`
- `--sp-terminal-surface`: `#14171e`
- `--sp-terminal-border`: `#262a34`
- `--sp-terminal-text`: `#e8eaed`
- `--sp-terminal-muted`: `#8e93a0`

---

## 3. 字体与字号层级（Typography）

### 3.1 字体栈
- **UI 无衬线（`--ag-font-sans`）** `[查证]`:
  `'Google Sans Flex', 'Google Sans', 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif`
- **代码与等宽（`--ag-font-mono`）** `[查证]`:
  `'Google Sans Code', 'JetBrains Mono', 'Roboto Mono', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace`
- 不强制依赖外部字体 CDN 阻塞首屏，系统已安装对应字体时自动生效，否则平滑降级到几何无衬线 / 系统等宽栈 `[推断]`。

### 3.2 字号与字重层级 `[推断]`
| 层级 | 字号 / 行高 | 字重 | 字距 | 适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| 页面标题 | `16px / 24px` (`1rem`) | `500`–`600` | `-0.01em` | 顶栏标题、登录主标题 (`20px`) |
| 区块标题 | `14px / 20px` (`0.875rem`) | `500`–`600` | `0` | 弹窗标题、卡片标题 |
| 正文与表单 | `14px / 20px` (`0.875rem`) | `400` | `0` | 表单输入、按钮、正文描述 |
| 导航与次级 | `13px / 18px` (`0.8125rem`) | `400`–`500` | `0.005em` | 侧栏导航项、工具栏标签 |
| 辅助与说明 | `12px / 18px` (`0.75rem`) | `400`–`500` | `0.01em` | 表单标签、提示文案、行内操作 |
| 微标与分区签 | `11px / 16px` (`0.6875rem`) | `600` | `0.06em` | `.ui-section-label`、徽章、表格列头 |

---

## 4. 间距与圆角（Spacing & Radii） `[推断]`

- **间距基准**: 严格遵循 4px 栅格（`4 / 8 / 12 / 16 / 20 / 24 / 32px`）。
- **应用壳尺寸**:
  - 顶栏高度 `--sp-header-h`: `3.5rem` (`56px`)
  - 侧栏宽度 `--sp-sidebar-w`: `16rem` (`256px`)
- **圆角阶梯（偏几何圆润的现代 Google 桌面规范）**:
  - `--sp-radius-sm`: `6px` (`0.375rem`) — 状态徽章、筛选 Chip、行内紧凑操作
  - `--sp-radius`: `8px` (`0.5rem`) — 按钮、输入框、下拉触发器、侧栏导航项
  - `--sp-radius-md`: `10px` (`0.625rem`) — 下拉菜单面板、日历弹出层、全局 Toast
  - `--sp-radius-lg`: `12px` (`0.75rem`) — 嵌套子面板、通用大容器
  - `--sp-radius-card`: `14px` (`0.875rem`) — 主内容卡片、弹窗面板、登录卡片
  - `--sp-radius-pill`: `9999px` — 开关、脉动点、FAB 按钮

---

## 5. 边框与阴影（Borders & Elevation） `[查证/推断]`

- **边框**: 统一 `1px solid var(--sp-border)`；微弱内部分割用 `--sp-border-subtle`；悬停/强调边框用 `--sp-border-strong`；聚焦态用 `--sp-accent` + `0 0 0 3px var(--sp-accent-soft)`。
- **阴影**:
  - Light:
    - `--sp-shadow-sm`: `0 1px 2px rgba(18, 19, 23, 0.04)`
    - `--sp-shadow-md`: `0 6px 20px rgba(18, 19, 23, 0.07), 0 1px 3px rgba(18, 19, 23, 0.04)`
    - `--sp-shadow-lg`: `0 16px 40px rgba(18, 19, 23, 0.12), 0 4px 12px rgba(18, 19, 23, 0.06)`
  - Dark:
    - `--sp-shadow-sm`: `0 1px 2px rgba(0, 0, 0, 0.35)`
    - `--sp-shadow-md`: `0 8px 24px rgba(0, 0, 0, 0.45), 0 0 0 1px rgba(255, 255, 255, 0.03)`
    - `--sp-shadow-lg`: `0 20px 48px rgba(0, 0, 0, 0.60), 0 0 0 1px rgba(255, 255, 255, 0.04)`

---

## 6. 组件规范（Component Specifications） `[推断]`

### 6.1 应用壳（`Layout.vue`）
- **左侧导航轨（`.ui-sidebar`）**: 浅色为纯白半透 + 发丝右边框，深色为 `#15171c` 阶梯表面 + `#2a2e39` 边框，模拟 Antigravity Agent Rail 的安静分区感。
- **激活导航项（`.ui-nav-active`）**: 采用 `--sp-accent-soft` 柔色胶囊底 + 左侧 3px 圆角强调条 + `--sp-accent` 图标/高对比文字。
- **顶部命令栏（`.ui-header-glass`）**: 56px 粘性毛玻璃顶栏，左侧展示当前视图标题与移动端菜单按钮，右侧集中放置 GitHub / 语言 / 主题图标按钮。

### 6.2 按钮与表单控件
- **主按钮（`.ui-btn-primary`）**: 使用 `--sp-accent` 实心填充（浅色白字、深色 `#121317` 深墨字，保证高对比度），圆角 `8px`。
- **次要按钮（`.ui-btn-secondary`）**: `--sp-surface-muted` 底 + 1px `--sp-border`，悬停升阶至 `--sp-surface-elevated` + `--sp-border-strong`。
- **危险按钮（`.ui-btn-danger`）**: 透明底 + `--sp-danger` 文字与柔和危险描边，悬停切入 `--sp-danger-soft`。
- **输入框 / 选择器（`.ui-input` / `.ui-select-trigger`）**: 圆角 `8px`，高 `38px`，聚焦切入 `--sp-surface` 底色 + `--sp-accent` 边框与 3px 柔环。
- **下拉菜单（`.ui-dropdown`）**: `--sp-surface-elevated` 背景 + `4px` 内边距 + 圆角子项，选中项高亮 `--sp-accent-soft`。

### 6.3 浮层与反馈组件
- **弹窗（`Modal.vue` / `ConfirmDialog.vue`）**: 使用 `--sp-surface-elevated` 表面、`14px` 圆角、清晰 1px 顶底分割，支持嵌套弹窗栈、焦点陷阱与 Esc 顶层关闭。
- **全局提示（`GlobalToast.vue`）**: 圆角 `10px` 浮层卡片，按 `info / success / warning / error` 区分语义边框与图标，支持悬停/触摸暂停自动关闭。
- **筛选与空态（`FilterChip.vue` / `FilterEmptyState.vue` / `ToneBadge.vue` / `PageRetry.vue`）**: 全部消费语义令牌与 `.ui-*` 原语，杜绝硬编码无语义灰阶。

### 6.4 登录页（`Login.vue`）
- 居中工作台认证卡片（`max-w-[400px]`），背景叠加极克制的冷蓝径向氛围光，保留完整的用户名/密码、密码显隐、TOTP 两步验证与快捷工具栏。

---

## 7. 动效规范（Motion） `[推断]`

- **标准交互过渡**: `150ms cubic-bezier(0.2, 0, 0, 1)`（Material 3 Standard Easing）。
- **弹窗与浮层入场**: `180ms cubic-bezier(0.16, 1, 0.3, 1)`，伴随 `4px–6px` 纵向位移与 `0.98 → 1` 微缩放；离场 `120ms ease-in`。
- **路由切换**: `120ms` 淡入微上浮，不阻塞高频页面切换。
- **减少动效偏好**: 全局响应 `@media (prefers-reduced-motion: reduce)`，将动画/过渡压缩为瞬时并禁用脉动/骨架微光。

---

## 8. 可访问性规范（Accessibility） `[查证/推断]`

- **对比度**: 主文字与背景对比度 ≥ 7:1（AAA），次级文字与强调按钮对比度 ≥ 4.5:1（AA）。
- **键盘导航**: 全局 `:focus-visible` 显示 `2px solid var(--sp-accent)` 外轮廓；下拉与多选实现 `aria-controls` + `aria-activedescendant`；日历实现 roving `tabindex` 方向键导航；弹窗实现焦点陷阱与关闭焦点归还。
- **读屏语义**: 移动端抽屉关闭时自动 `aria-hidden` + `inert`；Toast 区分 `role="alert"` (`assertive`) 与 `role="status"` (`polite`) 且保持 `aria-atomic="true"`。

---

## 9. 响应式断点（Responsive） `[推断]`

- **移动端（`< 640px`，参考 `390×844`）**: 侧栏转为左侧滑出抽屉 + 遮罩；顶栏显示汉堡菜单；内容区水平内边距 `16px`；登录页自适应单列全宽卡片。
- **平板端（`640px–1023px`）**: 仍保持抽屉侧栏，内容区水平内边距 `24px`。
- **桌面端（`≥ 1024px`，参考 `1440×900`）**: 侧栏固定 `256px` 展示，主内容区自动左偏移 `256px`，水平内边距 `32px`。

---

## 10. 开发约束（Guardrails）

- 禁止删除或重命名任何既有 `--sp-*` CSS 变量与 `.ui-*` 类名。
- 新增页面与组件优先使用 `var(--sp-*)` / `var(--ag-*)` 语义令牌，避免新增硬编码 `gray-*` / `slate-*` / `zinc-*` 类。
- 提交前必须通过 `npm run typecheck && npm run build && npm run test`。
