# TG-SignPulse Design System Specification (`DESIGN.md`)

> **项目专属视觉语言 —「TG-SignPulse 签到控制台（Check-in Pulse Console）」**
> 本规范基于 TG-SignPulse 的产品定位（Telegram 多账号自动化签到、定时/随机调度、关键词监听、AI 识图验证与 JEV 语义决策运维面板）独立建立，彻底替代此前借用的通用 IDE 主题，沉淀为本仓库单一权威设计契约。

---

## 1. 产品定位与视觉人格（Product Identity）

- **产品承诺与目标用户**：面向自托管运维者与高阶用户的 Telegram 多账号自动化调度与遥测控制台，日常高频场景为：巡检账号连通/会话失效状态、监控每日签到成功率与 JEV 语义熔断器、编排动作流与随机时间窗、排查 SSE 实时日志与失败分类。
- **使用语境与密度**：中高信息密度桌面运维控制台（`1440×900` / `1024×768`）+ 随时可查的 PWA 移动端（`390×844`），全天候支持明/暗双主题无缝切换。
- **视觉人格（4 项核心属性）**：
  1. **签到节拍感（Check-in Pulse & Live Visibility）**：把每日定时/随机签到节拍、执行趋势、待执行队列与 JEV 熔断状态提升为首屏核心读数，而非弱化在二级入口。
  2. **精密仪表几何（Instrument Precision）**：紧凑建筑圆角（`4px`–`10px`）、1px 细线分隔、等宽时间戳/ID 与 `tabular-nums` 对齐，提升扫读效率。
  3. **深海电报青 × 温润纸灰（Telegram Pulse Teal）**：以 Telegram 自动签到与运行脉动意象衍生出的深海青（亮 `#0C766A` / 暗 `#0D7A6E` + `#38D9C5`）搭配温润雪花石浅底（`#F3F5F5`）与深海石板暗底（`#0A0F11`），告别千篇一律的炭黑蓝（Onyx + Cobalt Blue）。
  4. **作业流优先（Workflow-First Hierarchy）**：打破“4 张孤立 KPI 卡 → 全宽折线图 → 4 张图标快捷卡”的通用模板，采用一体化遥测状态条与非对称调度看板。
- **明确的非目标（Patterns to Avoid）**：
  - 禁止复刻通用 IDE / Linear / Antigravity 风格的中性炭黑（`#070708`/`#111114`）+ 钴蓝（`#2F71E3`）。
  - 禁止消费级大圆角（`14px–24px`）、大面积毛玻璃堆叠、纯装饰性渐变或无信息价值的 Bento 拼贴。
  - 禁止为了视觉差异而破坏既有 Vue 路由、ARIA 语义、键盘导航、i18n 双语或现有单元测试契约。

---

## 2. 备选方案对比与选型理由（Direction Comparison）

| 方案 | 结构维度 | 视觉维度 | 结论与理由 |
| :--- | :--- | :--- | :--- |
| **A. Check-in Pulse Console（已采纳）** | 240px 分组运维侧栏（调度 / 运行监控 / 系统）+ 一体化状态摘要条 + `8:4` 趋势/诊断带 + `7:5` 实况/队列带 + 自动签到流水线分栏登录页 | 深海青 + 雪花石浅底 / 深海石板暗底 + `4–10px` 紧凑圆角 + 点阵底纹与脉冲波形徽标 | 最契合 Telegram 多账号自动签到与任务编排作业流；在保持 6 大模块与移动端抽屉易用性的同时，形成清晰独特的页面轮廓与视觉辨识度。 |
| **B. Top-Nav Minimalist Workbench（弃用）** | 取消左侧栏，改为单行顶部导航 + 次级子导航条 | 暖白纸面 + 高对比黑白墨水 + 橘红强调 | 6 个主路由叠加语言/主题/版本/GitHub/个人中心在 `1024px` 紧凑桌面端及中英文切换下易拥挤，且削弱移动端抽屉与既有肌肉记忆。 |
| **C. Dark-Only Broadcast NOC（弃用）** | 全暗三栏大屏 + 全局常驻右侧日志抽屉 | 纯黑 `#050708` + 荧光黄绿 `#E5FF54` + `2px` 锐角 | 违背 TG-SignPulse 亮/暗双主题一等支持要求，在 `1024px` 下压缩任务编排与日志表横向空间。 |

---

## 3. 外部设计参考、角色分工与复用边界（Reference Provenance）

本次设计综合检索并核验了 3 个独立产品家族的真实测量系统（通过 `emblematic` MCP、`inspo` MCP 与 `ui-ux-pro-max` Skill）：

1. **ClickHouse**（`https://clickhouse.com/` — Emblematic 实测）
   - **角色**：实时遥测与数据密度原则。
   - **借鉴原则**：1px 细线边框分层、紧凑几何圆角（4–8px）、单主强调色纪律与等宽数据排版。
   - **明确边界**：不复制其营销着陆页布局或 `#FAFF69` 荧光黄绿主色。
2. **Column**（`https://column.com/` — Emblematic 实测）
   - **角色**：精密基础设施控制台的明暗层次与等宽占比。
   - **借鉴原则**：浅色模式下“微灰画布 + 纯白卡片 + 凹槽输入”的清晰图底分层（Figure-Ground Separation），高频使用等宽字体呈现 ID/时间/数值，以及海沫青绿与深海石板的冷静气质。
   - **明确边界**：不复制其金融营销页结构或 `#111A4A` 深靛蓝主按钮。
3. **n8n**（`https://n8n.io/` — Emblematic + Inspo `n8n-io`）
   - **角色**：自动化编排产品的微元素与状态可读性。
   - **借鉴原则**：技术点阵底纹（`radial-gradient` dot-grid）、大写等宽分组标签与清晰工作流状态反馈。
   - **明确边界**：不复制其 `24px` 大圆角消费感卡片或粉色/珊瑚橙主色。
4. **GitButler**（`https://gitbutler.com` — Inspo `gitbutler-com`）
   - **角色**：青绿色系技术工具的差异化色彩验证。
   - **借鉴原则**：验证了信号青/绿松石色系在研发与运维工具中既具备高辨识度，又天然区别于通用钴蓝/黑白模板。

---

## 4. 颜色令牌系统与 WCAG 2.2 AA 实测（Color Tokens）

所有权威令牌定义于 [`frontend/src/styles/tokens.css`](file:///data/home/Projects/TG-SignPulse/frontend/src/styles/tokens.css)（`:root` 亮色 Alabaster Pulse / `.dark` 暗色 Abyssal Pulse），并保留全部 `--ag-*` 兼容别名。

### 4.1 亮色主题 — Alabaster Pulse（`:root`）

| 语义角色 | 令牌 | 色值 | 用途 |
| :--- | :--- | :--- | :--- |
| 画布 / 底色 | `--sp-canvas` / `--sp-bg` | `#F3F5F5` | 页面主画布，与纯白卡片形成清晰图底对比 |
| 外壳 / 侧栏 | `--sp-shell` | `#ECEFEF` | 固定左侧运维导轨表面 |
| 卡片 / 浮层 | `--sp-surface` | `#FFFFFF` | 遥测条、内容面板、弹窗与下拉菜单 |
| 凹槽 / 输入 | `--sp-surface-muted` | `#E8EDED` | 输入框、分段切换底槽、次要按钮 |
| 边框阶梯 | `--sp-border` / `-subtle` / `-strong` | `#D6DFE0` / `#E4EAEB` / `#BAC8CA` | 1px 细线结构分隔 |
| 文字阶梯 | `--sp-text-primary` / `-secondary` / `-muted` / `-disabled` | `#0F1C1E` / `#3B4E52` / `#5B6E72` / `#8CA0A4` | 四级冷静石板墨色 |
| 主强调（信号青） | `--sp-accent` / `-hover` / `-text` / `-fg` | `#0C766A` / `#095F55` / `#0B6B60` / `#FFFFFF` | 主操作按钮、激活态标识、品牌徽标 |
| 语义状态色 | `--sp-success-text` / `--sp-warning-text` / `--sp-danger-text` / `--sp-link` | `#166534` / `#92400E` / `#B91C1C` / `#0B6B8A` | 严格区分成功/警告/失败/信息 |

### 4.2 暗色主题 — Abyssal Pulse（`.dark`）

| 语义角色 | 令牌 | 色值 | 用途 |
| :--- | :--- | :--- | :--- |
| 画布 / 底色 | `--sp-canvas` / `--sp-bg` | `#0A0F11` | 深海石板底色（带克制青灰底调，区别于纯黑） |
| 外壳 / 侧栏 | `--sp-shell` | `#0F171A` | 侧栏与顶栏外壳表面 |
| 卡片 / 浮层 | `--sp-surface` / `-elevated` | `#131D21` / `#172328` | 面板与弹层表面 |
| 凹槽 / 输入 | `--sp-surface-muted` | `#182429` | 输入控件与次要按钮 |
| 边框阶梯 | `--sp-border` / `-subtle` / `-strong` | `#1F2F35` / `#18252A` / `#2D434B` | 1px 深海细线 |
| 文字阶梯 | `--sp-text-primary` / `-secondary` / `-muted` / `-disabled` | `#EDF4F5` / `#AFC2C7` / `#7F979D` / `#51686E` | 柔和冷白文字，降低夜间眩光 |
| 主强调（信号青） | `--sp-accent` / `-hover` / `-text` / `-fg` | `#0D7A6E` / `#0A645A` / `#38D9C5` / `#FFFFFF` | 实心按钮保持白字 ≥ 5.2:1，高亮文本/图标用 `#38D9C5` |
| 集成终端（全主题固定） | `--sp-terminal-bg` / `-surface` / `-border` | `#080D0F` / `#0E1619` / `#1E2E34` | 日志流与终端输出区在明/暗模式下稳定隔离 |

### 4.3 WCAG 2.2 AA 对比度脚本实测

| 组合 | 实测对比度 | 判定 |
| :--- | :--- | :--- |
| Light 主文字 `#0F1C1E` / 画布 `#F3F5F5`（卡片 `#FFFFFF`） | **15.92:1**（**17.43:1**） | AAA |
| Light 次文字 `#3B4E52` / 弱文字 `#5B6E72` on `#FFFFFF` | **8.76:1** / **5.36:1** | AAA / AA |
| Light 弱文字 `#5B6E72` on 外壳 `#ECEFEF` | **4.63:1** | AA |
| Light 主按钮 `#FFFFFF` on `#0C766A`（悬停 `#095F55`） | **5.50:1**（**7.55:1**） | AA / AAA |
| Dark 主文字 `#EDF4F5` / 画布 `#0A0F11`（卡片 `#131D21`） | **17.31:1**（**15.39:1**） | AAA |
| Dark 次文字 `#AFC2C7` / 弱文字 `#7F979D` on `#131D21` | **9.27:1** / **5.56:1** | AAA / AA |
| Dark 主按钮 `#FFFFFF` on `#0D7A6E`（悬停 `#0A645A`） | **5.22:1**（**7.01:1**） | AA / AAA |
| Dark 高亮青 `#38D9C5` / 链接 `#58C4DC` on `#131D21` | **9.71:1** / **8.44:1** | AAA |
| Dark 状态色 成功 `#4ADE80` / 警告 `#FBBF24` / 错误 `#F87171` on `#131D21` | **9.83:1 / 10.27:1 / 6.20:1** | 全部 ≥ 4.5:1 |

---

## 5. 字体、几何与动效规范（Typography, Geometry & Motion）

- **字体栈（本地字体优先、无外链依赖）**：
  - UI 无衬线：`--sp-font-sans`（`'IBM Plex Sans', 'Plus Jakarta Sans', 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', 'PingFang SC', 'Hiragino Sans GB', 'Microsoft YaHei', sans-serif`）
  - 等宽数据：`--sp-font-mono`（`'JetBrains Mono', 'IBM Plex Mono', 'SFMono-Regular', ui-monospace, Menlo, monospace`），配合 `.sp-tabular`（`font-variant-numeric: tabular-nums`）确保 KPI、日期时间与日志列严格对齐。
  - 为保障自托管/内网离线部署首屏零外链阻塞，项目不引入外部 WebFont CDN；本机未安装首选字体时自动回退至操作系统无衬线与等宽字体栈。
- **应用壳与几何阶梯**：
  - 侧栏宽 `--sp-sidebar-w: 15rem`（`240px`），顶栏高 `--sp-header-h: 3.25rem`（`52px`）。
  - 圆角阶梯：`sm 4px` / `base 6px` / `md 8px` / `lg & card 10px` / `pill 9999px`。
- **动效与无障碍**：
  - 标准缓动 `--sp-ease: cubic-bezier(0.2, 0, 0, 1)`，过渡时长 `120ms–160ms`；全局响应 `prefers-reduced-motion: reduce`；键盘 `:focus-visible` 统一 `2px solid var(--sp-border-focus)`。

---

## 6. 项目标志性特征（Signature Traits）

1. **一体化遥测状态条（`.sp-telemetry-strip` / `DashboardStatsCards.vue`）**：将 4 项核心运维指标收拢为单容器细线分割的横向仪表栏，配左侧语义刻线与等宽 `tabular-nums` 读数，取代通用模板中 4 张孤立 KPI 卡片。
2. **自定义脉冲波形徽标与自动签到流水线登录页（`SignPulseMark.vue` + `.sp-dot-grid` + `Login.vue`）**：以签到脉冲波形 + 终端光点 SVG 徽标替代通用文字方块；登录页桌面端采用 `5:7` 分栏结构（左：支持中英文 i18n 的 Telegram 自动签到动作流与 7 日签到节拍微预览；右：聚焦管理员登录表单），移动端（`390×844`）自动收拢为单栏认证卡。
3. **非对称调度看板与分组运维侧栏（`Dashboard.vue` + `Layout.vue`）**：侧栏按运维职能划分为调度、运行监控、系统三组，分组与顶栏页面标题随界面语言切换；仪表盘采用「遥测条 → `8:4` 趋势与 Runbook 诊断侧板 → `7:5` 实况与即将执行队列（1024px 紧凑屏自动切 `50/50` 防截断）→ 健康预警 → 实时日志流」层次。

---

## 7. 反同质化审查与浏览器验证记录（Anti-Homogenization & Verification）

- **模板收敛自检（单项目审查；未执行跨私有仓库对比）**：
  - **页面轮廓**：已消除“4 KPI 卡 → 全宽图 → 4 快捷卡 → 50/50 栅格”及居中单卡登录页的模板轮廓。
  - **色彩与几何**：从 Onyx 炭黑 + 钴蓝（`#2F71E3`）+ `14px` 圆角全面切换为深海信号青（`#0C766A`/`#0D7A6E`）+ 雪花石/深海石板 + `6–10px` 仪器圆角。
  - **保留的合理共性**：保留左侧抽屉式导航、标准表单控件语义、WCAG 对比度、Vue Router / Pinia / i18n 结构与全部 `.ui-*` 工程原语，遵循“复用组件行为，独立视觉表达”。
- **浏览器多视口实测（Playwright Chromium 无头实渲染 + 逐图人工核验）**：
  - 覆盖视口：`1440×900`（Login 明/暗、Dashboard 明/暗）、`1024×768`（Dashboard 暗）、`390×844`（Login 亮、Dashboard 亮）。
  - 实测结果：全部 7 组视口 `scrollWidth === clientWidth`（零横向溢出）、`0` 未捕获页面异常；并在首轮截图中实际检出并修复了 `1024×768` 下「即将执行签到」时间列与标签挤压问题及登录页桌面端左侧副标题重复问题。
