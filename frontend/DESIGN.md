# TG-SignPulse Design System Specification (`DESIGN.md`)

> **权威视觉规范 — Google Antigravity IDE（Onyx Dark / Onyx Light）风格体系**
> 本规范将 Google Antigravity IDE（反重力 IDE）的桌面端智能体工作台审美转译为 TG-SignPulse Web 控制台的设计契约。
> 色板主值来源于第三方 VS Code 主题包对 Antigravity 2.29 的提取并与官方截图交叉核对（**非官方 token**，高可信），标注为 **`[查证·第三方主题包+官方截图核对]`**；其余衍生与工程补全项标注为 **`[推断]`**。

---

## 1. 核心设计原则（Design Principles）

1. **极致冷静的 Onyx 炭黑工作台（Calm Onyx Workbench）** `[查证·第三方主题包+官方截图核对]`
   - 暗色主参考采用高对比低杂色的中性炭黑阶梯：画布 `#070708` → 外壳 `#111114` → 卡片/弹层 `#131317` → 输入 `#15151A` → 边框 `#1C1C21`，杜绝偏紫或发灰的软绵中间色。
   - 亮色采用纯净白画布 `#FFFFFF` 与 `#FAFAFA` 外壳、`#E8E8EC` 细线分隔，保持同等克制与专业感。

2. **色调阶梯分层优先于重阴影（Tonal Elevation Over Heavy Shadows）** `[查证·第三方主题包+官方截图核对]`
   - 面板、侧栏、卡片与输入控件之间主要依靠紧凑的**明度阶梯**与 **1px 细边框**建立结构层级，仅弹窗、下拉菜单、日历浮层与 Toast 使用克制环境阴影。

3. **实心蓝主强调与严格状态语义分离（Solid Blue Accent & Semantic Clarity）** `[查证·第三方主题包+官方截图核对]`
   - 主交互强调色采用实心蓝（暗色 `#2F71E3`、亮色 `#2F75C3`，均配白色文字 `#FFFFFF`），与成功、警告、错误、链接语义严格分离。

4. **全量兼容既有 `--sp-*` 令牌与无障碍对比度（Token Continuity & WCAG AA）** `[推断]`
   - 所有 `--ag-*` 新令牌均完整映射到既有 `--sp-*` 变量，不删除任何既有变量名与 `.ui-*` 类名。
   - 正文对表面对比度及按钮文字对按钮底色对比度均经实测达标 **≥ 4.5:1**（WCAG AA）。

5. **集成终端领域隔离（Integrated Terminal Integrity）** `[推断]`
   - 运行日志与终端输出区（`.ui-terminal` / `.ui-terminal-block`）在明/暗模式下均保持统一的中性深黑终端表面，维持等宽日志扫描体验。

---

## 2. 颜色令牌系统（Color Tokens）

> **说明**：下表中标注 `[查证·第三方主题包+官方截图核对]` 的色值提取自第三方 VS Code 主题包（Antigravity 2.29）并与官方截图交叉核对，**属非官方 token**；其余衍生阶梯与柔底透明度标注为 `[推断]`。所有令牌定义于 `frontend/src/style.css` 的 `:root`（Onyx Light）与 `.dark`（Onyx Dark）作用域，并全量映射保留既有 `--sp-*` 变量。

### 2.1 暗色主题 — Onyx Dark（主参考）

| 语义角色 | `--ag-*` 令牌 | `--sp-*` 映射 | 色值 | 来源 |
| :--- | :--- | :--- | :--- | :--- |
| 画布 / 应用底色 | `--ag-canvas` / `--ag-bg` | `--sp-canvas` / `--sp-bg` | `#070708` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 外壳 / 侧栏 / 顶栏 | `--ag-shell` / `--ag-surface-subtle` | `--sp-surface-subtle` | `#111114` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 卡片 / 弹层表面 | `--ag-surface` / `--ag-surface-elevated` | `--sp-surface` / `--sp-surface-elevated` / `--sp-surface-raised` / `--sp-bg-elevated` / `--sp-bg-elevated-2` | `#131317` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 输入 / Composer / 静音层 | `--ag-surface-muted` / `--ag-surface-overlay` | `--sp-surface-muted` / `--sp-bg-muted` / `--sp-surface-overlay` | `#15151A` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 边框 / 分隔线 | `--ag-border` | `--sp-border` | `#1C1C21` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 微弱分割线 | `--ag-border-subtle` | `--sp-border-subtle` | `#18181D` | `[推断]` |
| 强调 / 悬停边框 | `--ag-border-strong` | `--sp-border-strong` | `#2A2A32` | `[推断]` |
| 主文字 | `--ag-text-primary` | `--sp-text-primary` / `--sp-text` / `--sp-fg` | `#FFFFFF` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 次级文字 | `--ag-text-secondary` | `--sp-text-secondary` / `--sp-fg-secondary` | `#BCBDC6` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 弱化 / 元信息文字 | `--ag-text-muted` | `--sp-text-muted` / `--sp-fg-muted` | `#87888F` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 禁用文字 | `--ag-text-disabled` | `--sp-text-disabled` / `--sp-fg-disabled` | `#56575E` | `[推断]` |
| 主强调色（实心蓝） | `--ag-accent` | `--sp-accent` | `#2F71E3` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 主强调悬停 | `--ag-accent-hover` | `--sp-accent-hover` | `#2560CC` | `[推断]`（加深以保证白字对比度 ≥ 4.5:1） |
| 主强调键上文字 | `--ag-accent-fg` | — | `#FFFFFF` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 主强调柔底 | `--ag-accent-soft` | `--sp-accent-soft` | `#2F71E333` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 链接 / 信息语义 | `--ag-link` | `--sp-info` | `#6A9FCB` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 信息柔底 | `--ag-info-soft` | `--sp-info-soft` | `rgba(106, 159, 203, 0.16)` | `[推断]` |
| 成功语义 | `--ag-success` | `--sp-success` | `#7AAE66` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 成功柔底 | `--ag-success-soft` | `--sp-success-soft` | `rgba(122, 174, 102, 0.16)` | `[推断]` |
| 警告语义 | `--ag-warning` | `--sp-warning` | `#F3C949` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 警告柔底 | `--ag-warning-soft` | `--sp-warning-soft` | `rgba(243, 201, 73, 0.16)` | `[推断]` |
| 错误 / 危险语义 | `--ag-danger` | `--sp-danger` | `#DE5555` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 错误柔底 | `--ag-danger-soft` | `--sp-danger-soft` | `rgba(222, 85, 85, 0.16)` | `[推断]` |
| 紫色兼容位 | `--ag-violet` | `--sp-violet` | `#8B7CE8` | `[推断]`（仅作既有 `--sp-violet` 兼容） |

### 2.2 亮色主题 — Onyx Light

| 语义角色 | `--ag-*` 令牌 | `--sp-*` 映射 | 色值 | 来源 |
| :--- | :--- | :--- | :--- | :--- |
| 画布 / 应用底色 | `--ag-canvas` / `--ag-bg` | `--sp-canvas` / `--sp-bg` | `#FFFFFF` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 外壳 / 侧栏 / 顶栏 | `--ag-shell` / `--ag-surface-subtle` | `--sp-surface-subtle` / `--sp-bg-elevated-2` | `#FAFAFA` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 卡片 / 弹层表面 | `--ag-surface` / `--ag-surface-elevated` | `--sp-surface` / `--sp-surface-elevated` / `--sp-surface-raised` / `--sp-surface-overlay` / `--sp-bg-elevated` | `#FFFFFF` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 输入 / 静音层 | `--ag-surface-muted` | `--sp-surface-muted` / `--sp-bg-muted` | `#F4F4F6` | `[推断]`（中性灰，无紫调） |
| 边框 / 分隔线 | `--ag-border` | `--sp-border` | `#E8E8EC` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 微弱分割线 | `--ag-border-subtle` | `--sp-border-subtle` | `#F0F0F3` | `[推断]` |
| 强调 / 悬停边框 | `--ag-border-strong` | `--sp-border-strong` | `#D4D4DC` | `[推断]` |
| 主文字 | `--ag-text-primary` | `--sp-text-primary` / `--sp-text` / `--sp-fg` | `#0A0A0C` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 次级文字 | `--ag-text-secondary` | `--sp-text-secondary` / `--sp-fg-secondary` | `#3F3F46` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 弱化 / 元信息文字 | `--ag-text-muted` | `--sp-text-muted` / `--sp-fg-muted` | `#71717A` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 禁用文字 | `--ag-text-disabled` | `--sp-text-disabled` / `--sp-fg-disabled` | `#A1A1AA` | `[推断]` |
| 主强调色（实心蓝） | `--ag-accent` | `--sp-accent` | `#2F75C3` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 主强调悬停 | `--ag-accent-hover` | `--sp-accent-hover` | `#2563A8` | `[推断]` |
| 主强调键上文字 | `--ag-accent-fg` | — | `#FFFFFF` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 主强调柔底 | `--ag-accent-soft` | `--sp-accent-soft` | `rgba(47, 117, 195, 0.12)` | `[推断]` |
| 链接 / 信息语义 | `--ag-link` | `--sp-info` | `#3E8ED1` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 信息柔底 | `--ag-info-soft` | `--sp-info-soft` | `rgba(62, 142, 209, 0.12)` | `[推断]` |
| 成功语义 | `--ag-success` | `--sp-success` | `#58983F` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 成功柔底 | `--ag-success-soft` | `--sp-success-soft` | `rgba(88, 152, 63, 0.12)` | `[推断]` |
| 警告语义 | `--ag-warning` | `--sp-warning` | `#AC830B` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 警告柔底 | `--ag-warning-soft` | `--sp-warning-soft` | `rgba(172, 131, 11, 0.12)` | `[推断]` |
| 错误 / 危险语义 | `--ag-danger` | `--sp-danger` | `#F05151` | `[查证·第三方主题包+官方截图核对]`（非官方 token） |
| 错误柔底 | `--ag-danger-soft` | `--sp-danger-soft` | `rgba(240, 81, 81, 0.12)` | `[推断]` |
| 紫色兼容位 | `--ag-violet` | `--sp-violet` | `#6D28D9` | `[推断]`（仅作既有 `--sp-violet` 兼容） |

### 2.3 集成终端表面（Terminal / Logs，全主题固定中性深黑） `[推断]`
- `--sp-terminal-bg`: `#070708`
- `--sp-terminal-surface`: `#111114`
- `--sp-terminal-border`: `#1C1C21`
- `--sp-terminal-text`: `#FFFFFF`
- `--sp-terminal-muted`: `#87888F`

### 2.4 对比度实测记录（WCAG 2.1） `[推断·脚本实测]`

| 组合 | 实测对比度 | 判定 |
| :--- | :--- | :--- |
| Dark 主文字 `#FFFFFF` / 画布 `#070708` | **20.14:1** | AAA (≥ 7:1) |
| Dark 主文字 `#FFFFFF` / 卡片 `#131317` | **18.53:1** | AAA (≥ 7:1) |
| Dark 次文字 `#BCBDC6` / 卡片 `#131317` | **9.91:1** | AAA (≥ 7:1) |
| Dark 弱文字 `#87888F` / 卡片 `#131317` | **5.25:1** | AA (≥ 4.5:1) |
| Dark 弱文字 `#87888F` / 外壳 `#111114` | **5.34:1** | AA (≥ 4.5:1) |
| Dark 按钮白字 `#FFFFFF` / 主强调 `#2F71E3` | **4.57:1** | AA (≥ 4.5:1) |
| Dark 按钮白字 `#FFFFFF` / 悬停 `#2560CC` | **5.80:1** | AA (≥ 4.5:1) |
| Dark 链接 `#6A9FCB` / 卡片 `#131317` | **6.56:1** | AA (≥ 4.5:1) |
| Dark 状态 成功 `#7AAE66` / 警告 `#F3C949` / 错误 `#DE5555` on `#131317` | **7.12:1 / 11.70:1 / 4.89:1** | 全部 ≥ 4.5:1 |
| Light 主文字 `#0A0A0C` / 画布 `#FFFFFF` | **19.78:1** | AAA (≥ 7:1) |
| Light 次文字 `#3F3F46` / 画布 `#FFFFFF`（外壳 `#FAFAFA`） | **10.44:1**（**10.01:1**） | AAA (≥ 7:1) |
| Light 弱文字 `#71717A` / 画布 `#FFFFFF`（外壳 `#FAFAFA`） | **4.83:1**（**4.63:1**） | AA (≥ 4.5:1) |
| Light 按钮白字 `#FFFFFF` / 主强调 `#2F75C3` | **4.72:1** | AA (≥ 4.5:1) |
| Light 按钮白字 `#FFFFFF` / 悬停 `#2563A8` | **6.12:1** | AA (≥ 4.5:1) |
| Light 状态色 `#58983F` / `#AC830B` / `#F05151` / `#3E8ED1` on `#FFFFFF` | **3.51:1 / 3.50:1 / 3.50:1 / 3.50:1** | 满足图标/徽章 UI 组件 ≥ 3:1；正文与按钮统一使用 ≥ 4.5:1 组合 |

> 注：暗色下 `#2F71E3` 作为文字直接落在 `#131317` 卡片上仅 4.05:1，因此暗色激活导航项（`.ui-nav-active`）与选中下拉项文字统一采用 `#FFFFFF`（对 `#2F71E333` 叠底对比度 > 14:1），链接文字采用 `#6A9FCB`（6.56:1），确保全界面文字对比度均 ≥ 4.5:1。

---

## 3. 字体与字号层级（Typography）

### 3.1 字体栈
- **UI 无衬线（`--ag-font-sans`）** `[推断]`:
  `'Google Sans Flex', 'Google Sans', 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif`
- **代码与等宽（`--ag-font-mono`）** `[推断]`:
  `'Google Sans Code', 'JetBrains Mono', 'Roboto Mono', ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace`

### 3.2 字号与字重层级 `[推断]`
| 层级 | 字号 / 行高 | 字重 | 字距 | 适用场景 |
| :--- | :--- | :--- | :--- | :--- |
| 页面标题 | `16px / 24px` (`1rem`) | `500`–`600` | `-0.01em` | 顶栏标题、登录主标题 (`18px`) |
| 区块标题 | `14px / 20px` (`0.875rem`) | `500`–`600` | `0` | 弹窗标题、卡片标题 |
| 正文与表单 | `14px / 20px` (`0.875rem`) | `400` | `0` | 表单输入、按钮、正文描述 |
| 导航与次级 | `13px / 18px` (`0.8125rem`) | `400`–`500` | `0.005em` | 侧栏导航项、工具栏标签 |
| 辅助与说明 | `12px / 18px` (`0.75rem`) | `400`–`500` | `0.01em` | 表单标签、提示文案、行内操作 |
| 微标与分区签 | `11px / 16px` (`0.6875rem`) | `600` | `0.06em` | `.ui-section-label`、徽章、表格列头 |

---

## 4. 间距与圆角（Spacing & Radii） `[推断]`

- **间距基准**: 严格遵循 4px 栅格（`4 / 8 / 12 / 16 / 20 / 24 / 32px`）。
- **应用壳尺寸**: 顶栏高度 `--sp-header-h: 3.5rem` (`56px`)，侧栏宽度 `--sp-sidebar-w: 16rem` (`256px`)。
- **圆角阶梯**:
  - `--sp-radius-sm`: `6px` (`0.375rem`) — 状态徽章、筛选 Chip、行内紧凑操作
  - `--sp-radius`: `8px` (`0.5rem`) — 按钮、输入框、下拉触发器、侧栏导航项
  - `--sp-radius-md`: `10px` (`0.625rem`) — 下拉菜单面板、日历弹出层、全局 Toast
  - `--sp-radius-lg`: `12px` (`0.75rem`) — 嵌套子面板、通用大容器
  - `--sp-radius-card`: `14px` (`0.875rem`) — 主内容卡片、弹窗面板、登录卡片
  - `--sp-radius-pill`: `9999px` — 开关、脉动点、FAB 按钮

---

## 5. 边框与阴影（Borders & Elevation） `[推断]`

- **边框**: 统一 `1px solid var(--sp-border)`（暗 `#1C1C21` / 亮 `#E8E8EC`）；悬停强调使用 `--sp-border-strong`；聚焦态使用 `--sp-accent` + `0 0 0 3px var(--sp-accent-soft)`。
- **阴影**:
  - Light: `--sp-shadow-sm: 0 1px 2px rgba(10, 10, 12, 0.04)`，`--sp-shadow-md: 0 6px 20px rgba(10, 10, 12, 0.07), 0 1px 3px rgba(10, 10, 12, 0.04)`，`--sp-shadow-lg: 0 16px 40px rgba(10, 10, 12, 0.12), 0 4px 12px rgba(10, 10, 12, 0.06)`。
  - Dark: `--sp-shadow-sm: 0 1px 2px rgba(0, 0, 0, 0.45)`，`--sp-shadow-md: 0 8px 24px rgba(0, 0, 0, 0.55), 0 0 0 1px rgba(255, 255, 255, 0.03)`，`--sp-shadow-lg: 0 20px 48px rgba(0, 0, 0, 0.70), 0 0 0 1px rgba(255, 255, 255, 0.04)`。

---

## 6. 组件规范（Component Specifications） `[推断]`

- **应用壳（`Layout.vue`）**: 侧栏与顶栏统一消费外壳色（暗 `#111114` / 亮 `#FAFAFA`）+ `1px` 分隔线；激活导航使用 `--sp-accent-soft` 柔底 + 左侧 3px 实心蓝条；顶栏右侧工具组采用紧凑描边胶囊。
- **按钮与表单**: 主按钮使用实心蓝 `--sp-accent` + 纯白字 `#FFFFFF`；输入框使用 `--sp-surface-muted`（暗 `#15151A` / 亮 `#F4F4F6`），聚焦切换至 `--sp-surface` + 蓝色描边柔环。
- **浮层与反馈**: `Modal` / `ConfirmDialog` / `CustomSelect` / `MultiSelect` / `DatePicker` / `GlobalToast` / `PageRetry` / `FilterChip` / `FilterEmptyState` / `ToneBadge` 全部消费语义令牌，完整保留原有 ARIA 与键盘交互。
- **登录页（`Login.vue`）**: 居中认证卡片（`max-w-[400px]`），搭配克制的顶部蓝调氛围光，移动端 `390×844` 下严格保证 `scrollWidth === clientWidth`。

---

## 7. 动效规范（Motion） `[推断]`

- 标准过渡 `150ms cubic-bezier(0.2, 0, 0, 1)`；浮层入场 `180ms cubic-bezier(0.16, 1, 0.3, 1)`，离场 `120ms ease-in`；全局响应 `prefers-reduced-motion: reduce`。

---

## 8. 可访问性规范（Accessibility） `[推断]`

- 正文与主按钮均通过 WCAG AA（≥ 4.5:1）实测；全局 `:focus-visible` 显示 `2px solid var(--sp-accent)`；抽屉、弹窗、下拉、日历与 Toast 保持完整键盘与读屏语义。

---

## 9. 响应式断点（Responsive） `[推断]`

- 移动端 `< 640px`（`390×844`）：抽屉侧栏、顶栏汉堡按钮、16px 水平内边距，零横向溢出。
- 平板端 `640px–1023px`：抽屉侧栏、24px 水平内边距。
- 桌面端 `≥ 1024px`（`1440×900`）：固定 256px 侧栏、32px 水平内边距，隐藏移动端菜单/关闭按钮。
