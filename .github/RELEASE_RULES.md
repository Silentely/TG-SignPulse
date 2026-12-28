# TG-SignPulse 发布规则

> 本文档定义 Agent 在执行版本发布时必须遵循的规则与流程。

## 版本号规范

采用 [语义化版本 (SemVer)](https://semver.org/lang/zh-CN/)：`MAJOR.MINOR.PATCH`

| 类型 | 升级位 | 触发条件 | 示例 |
|------|--------|----------|------|
| **主版本** (MAJOR) | v**X**.0.0 | 破坏性变更、不向后兼容的架构重构 | v2.0.0 → v3.0.0 |
| **次版本** (MINOR) | v0.**X**.0 | 新功能、新模块、显著改进 | v2.2.0 → v2.3.0 |
| **补丁版本** (PATCH) | v0.0.**X** | Bug 修复、文档修正、CI 调整 | v2.2.2 → v2.2.3 |

### 预发布标识（暂不使用）

项目当前不使用 `-alpha` / `-beta` / `-rc` 后缀。如需引入，须在本文件中新增规则。

## 发布前置条件

在执行发布操作前，Agent **必须确认**以下所有条件均满足：

### 轻量化源码发布

开发提交已完成相应测试。仅更新版本元数据和发布记录时，沿用开发阶段的验证结果，免除重复的提交前质量检查。功能开发和热修复提交仍按原有开发门禁执行。

- 不主动运行 Python 或前端测试（含冒烟检查）、Ruff、Lint、类型检查、格式化、编译或打包，不安装测试依赖。
- 保留 GitHub Actions 自动触发机制。无需等待、查询或轮询非强制 CI、Docker Image 工作流，无需验证 GHCR、镜像标签、拉取、容器、版本 API 或部署状态。
- 仅核实 GitHub 分支保护和规则集要求的必要条件。强制检查未满足、必须走 PR 且无法快进或正常推送被拒时，停止并报告，禁止绕过保护、修改规则或强推。
- 允许核对 Git 历史、发布文件差异、版本与变更记录、标签和 GitHub Release。未执行的检查如实标记为跳过。

### 变更审查

- [ ] 自上个版本以来的变更已整理为 CHANGELOG 条目
- [ ] 所有关联 Issue 已关闭或标注为已解决
- [ ] 无未完成的 TODO / FIXME 标记影响发布功能

### 版本号同步

以下位置的版本号**必须保持一致**，Agent 需逐一检查并更新：

| 位置 | 文件路径 | 说明 |
|------|----------|------|
| Python 包版本 | `tg_signer/version.py` → `__version__` | **唯一真实来源**，`tg_signer/__init__.py` 再导出，pyproject.toml 动态读取 |
| pyproject.toml | `pyproject.toml` → `[project]` | `dynamic = ["version"]`，无需手动改 |
| Docker 标签 | `.github/workflows/docker.yml` | 自动从 tag 派生，无需手动改 |
| CHANGELOG | 根目录 `CHANGELOG.md`（如存在）或 CLAUDE.md 变更记录 | 新增版本条目 |

## 发布流程

### Step 1：确认版本号

直接读取 `tg_signer/version.py` 的 `__version__`。核对最近正式 Release、正式标签对应的提交及其与 dev 的祖先关系。确认发布范围、SemVer 级别和版本号后再改文件。恢复时复用已确认且范围一致的发布提交、标签和 Release。

### Step 2：更新版本号

仅将 `tg_signer/version.py` 中的 `__version__` 更新为 `X.Y.Z`，保持动态版本机制和前端包版本不变。

### Step 3：更新 CHANGELOG

合并 `CHANGELOG.md` 的未发布内容，按 `## YYYY-MM-DD (vX.Y.Z)` 记录实际发布日期。同步根目录 `CLAUDE.md` 的日期、版本、摘要和当前版本，按需更新固定版本文档。

### 每次推送前必须检查本地 pre-push 钩子

适用于首次推送 dev、推送 main、推送标签、回同步 dev、热修复、断点续跑及每次重试。每条 `git push` 前都要重新检查，不能用第一次推送来探测钩子。

1. 从仓库根目录执行 `git config --show-origin --get core.hooksPath` 和 `git rev-parse --git-path hooks/pre-push`。未配置自定义路径时使用 Git 默认路径。核对实际文件、执行权限、符号链接目标及其调用的脚本，只读检查，禁止试运行。
2. 没有生效的钩子时正常推送。若实际钩子只执行本次已取消的检查，且确认支持仓库提供的 `SKIP_PUSH_HOOK=1`，仅对该次推送设置此变量。示例命令均以此为前提，每行执行前须独立复核。
3. 自定义钩子需确认其支持的跳过方式和影响范围。若无法跳过已取消的检查同时保留其他必要步骤，暂停并报告。禁止使用 `--no-verify`、修改钩子、持久设置跳过变量或改写 `core.hooksPath`。本地跳过选项仅用于本地检查，GitHub 强制保护始终生效。

### Step 4：提交 dev、快进 main、创建附注标签

精确暂存发布文件，检查 `git diff --cached --check` 和完整暂存差异。提交前后核对远端基准，发现未经确认的变更时停止。以下步骤逐条执行，先完成上一步的远端核验再继续。

1. 在 dev 创建中文提交 `🔖 发布 vX.Y.Z`，记录完整提交 SHA。按上节检查钩子后执行 `SKIP_PUSH_HOOK=1 git push origin dev`，确认远端 dev 指向发布 SHA。
2. 刷新远端引用，确认 main 可快进且本地 main 与远端一致。切到 main，执行 `git merge --ff-only <发布SHA>`，核对 HEAD。重新检查钩子后执行 `SKIP_PUSH_HOOK=1 git push origin main`，确认远端 main 包含发布提交。
3. 核对本地及远端同名标签。标签不存在时执行 `git tag -a vX.Y.Z <发布SHA> -m vX.Y.Z`。重新检查钩子后执行 `SKIP_PUSH_HOOK=1 git push origin refs/tags/vX.Y.Z`。核对远端附注标签解引用后的提交 SHA。已有标签仅在类型和目标一致时复用。

### Step 5：创建 GitHub Release

确认同名 Release 不存在后，沿用最近正式版的中文格式，根据 CHANGELOG 整理正文，使用 `gh release create vX.Y.Z --verify-tag --title "<沿用历史格式的标题>" --notes-file <正文文件>` 发布。查询失败时先区分不存在、权限不足及网络异常。已有 Release 仅核验，冲突时停止。

## 发布完成条件

- [ ] 远端 main 包含发布提交，远端附注标签解引用后指向该提交，标签中的源码版本和发布记录一致。
- [ ] GitHub Release 标签、标题、非空正文及 URL 已核验，已正式发布且非预发布。
- [ ] 单独报告 dev 是否包含发布提交。已包含时无需再次推送，否则仅允许安全快进，推送前重新检查钩子。切回 dev，核对工作区并保留用户文件。

## 禁止事项

- ❌ 禁止手动覆盖已发布的 tag（应发布新的 patch 版本）
- ❌ 禁止在发布 commit 中混入功能代码
- ❌ 禁止发布包含 `Claude` / `Co-Authored-By` 字样的 commit

## 紧急热修复流程

当生产环境出现严重 Bug 需要紧急修复时：

1. 从最新 release tag 创建 hotfix 分支：`git checkout -b hotfix/vX.Y.Z vX.Y.Z`
2. 仅修复目标 Bug，不混入其他变更
3. 开发阶段验证目标修复，发版阶段沿用已有结果
4. 按正常流程升级 PATCH 版本号并发布
5. 按上述快进策略同步分支，无法快进时停止

## 版本回退

如果发布后发现严重问题：

1. **不删除已发布的 tag**
2. 立即修复并发布新的 patch 版本
3. 如有必要，在 GitHub Release 页面标注问题版本
