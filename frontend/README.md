# TG-SignPulse Frontend (Vue 3 + TypeScript + Vite)

Web UI for TG-SignPulse, styled with Tailwind CSS v4 and the project-specific **Check-in Pulse Console** design system.

## Design System & UI 规范

- [DESIGN.md](./DESIGN.md): 单一权威设计契约，定义了「TG-SignPulse 签到控制台（Check-in Pulse Console）」视觉语言、全局语义颜色令牌（`--sp-*`）、WCAG 2.2 AA 实测、紧凑几何圆角、深海集成终端与核心 UI Primitives。

> **组件与页面开发强制约束**：
> 后续新增任何视图、设置子选项卡（如 `Settings.vue` 中的新 Tab）、弹窗或子组件时，**必须统一沿用 `.ui-card`、`.ui-btn-*`、`.ui-input`、`<CustomSelect>`、`.ui-badge` 以及 `--sp-*` 变量**，严禁使用硬编码非语义 Tailwind 类（如 `border-gray-200 dark:border-gray-800`、`bg-gray-100`、`text-indigo-*` 等），以保证在浅色与深色主题下的渲染一致性。详见 [DESIGN.md](./DESIGN.md)。

## Development

本仓库使用 pnpm workspace（根目录 `pnpm-workspace.yaml`）。首次先在仓库根目录执行 `pnpm install`。

```bash
# Install dependencies (仓库根目录)
pnpm install

# Start development server
pnpm --dir frontend run dev

# Run type checks
pnpm --dir frontend run typecheck

# Run test suite
pnpm --dir frontend test

# Build production bundle
pnpm --dir frontend run build
```
