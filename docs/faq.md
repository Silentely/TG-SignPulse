# 常见问题

## 首次登录密码在哪里

如果你没有设置 `ADMIN_PASSWORD`，系统会自动生成一个随机密码，并写到：

```text
data/.admin_bootstrap_password
```

用户名默认是 `admin`。

## 为什么看不到通行密钥登录或提示不支持？

- 访问同一个面板下的 `/api/auth/passkey/status`，检查是否返回 `{"enabled": true}`。启用后需重启服务。
- 使用固定域名和浏览器信任的 HTTPS 证书访问面板。本地开发可以使用 `http://localhost`，纯局域网 HTTP 部署保持关闭。
- 使用支持 WebAuthn 的浏览器，并确认设备、安全密钥或密码管理器可以创建和使用通行密钥。若浏览器提示站点验证失败，核对地址栏中的来源（含协议、主机及非默认端口）和 RP ID。详见 [Passkey 配置](reference/configuration.md#passkey)。

## 通行密钥丢失或面板换域名怎么办？

先使用密码登录。账号开启了两步验证时，再输入当前验证码或未用过的一次性恢复码。进入「个人中心 → 通行密钥」，撤销丢失设备的凭据并注册新凭据。需要一次性清除该用户的所有通行密钥时，管理员可按配置文档运行应急重置命令。撤销或重置后，该用户的现有面板会话需要重新登录。详见 [Passkey 配置](reference/configuration.md#passkey)。

通行密钥绑定到注册时的 RP ID。迁移到旧 RP ID 范围外的域名时，按新域名配置 RP ID 和允许的来源，用密码登录后重新注册通行密钥。

## 为什么任务开启了却没有执行

优先检查：

- 执行模式是不是 `listen`
- 定时表达式或时间段是否正确
- 任务是否启用
- 绑定账号是否仍然有效
- `/readyz` 是否正常（含 `scheduler_lock_held`）
- 多实例时是否误配 `APP_MONITOR_SHARD` 导致监听不在本机

## 旧 /api/tasks 接口为什么不可用

旧 ORM 任务 API（`/api/tasks`、`/api/batch/tasks`）已**完全移除**。  
新功能请使用 `/api/sign-tasks` 与 `/api/batch/sign-tasks`。

- 盘点残留 ORM 表（模型已删）：`python tools/check_legacy_tasks.py --json`
- `/readyz` 含 `legacy_tasks_removed: true`
- 旧 SSE `/api/events/logs` 已移除，请改用 `/api/events/sign-history`

## Dashboard 实时日志连不上

优先检查：

- 是否已登录且 token 未过期
- 反向代理是否关闭 SSE 缓冲（见 [Nginx 部署](deploy/nginx.md)）
- 浏览器控制台是否有 EventSource 错误；面板会指数退避重连

## 设置里「导出 JSON」和「完整备份」有什么区别？

| | 配置 JSON | 完整备份 .spbak / .tar.gz |
|--|-----------|-----------------|
| 含任务配置 | ✅ | ✅（在 `.signer`） |
| 含登录会话 | ❌ | ✅ |
| 含数据库 | ❌ | ✅（SQLite） |
| 面板可导入 | ✅ | 支持上传归档；整机迁移建议停机恢复 |
| AI 密钥 | 导出脱敏，导入不覆盖已有密钥 | 随配置文件原样打包 |

- 只想迁移任务流程与参数 → 用 **JSON**  
- 换服务器整机恢复 / 容灾 → 用 **完整备份**（支持 WebDAV 远端备份与本地归档下载）。手动停机解压仅适用于未加密的 `.tar.gz`；默认加密的 `.spbak` 不能直接用 `tar` 解压，恢复前需保留原实例密钥（见 [备份与恢复](guide/backup-webdav.md)、[运维手册](reference/ops.md)）。

## 如何配置 WebDAV 自动备份？

见 [备份与恢复](guide/backup-webdav.md)：进入 **设置** → **数据管理** → **WebDAV 远端备份** 填写 WebDAV 连接信息（或选择坚果云/Nextcloud/InfiniCLOUD/Alist 等快捷预设），点击 **测试连接**。随后在 **定时与保留策略** 中开启自动备份并设定执行间隔与保留份数，点击 **保存备份设置**。WebDAV 远端上传成功后清理本地临时副本并轮转远端旧包；上传失败会保留本地副本兜底并发送 Telegram Bot 告警通知。

## 是否已经改成 PostgreSQL、取消 SQLite？

**没有。** 默认数据库仍是 **SQLite**（数据目录下的 `db.sqlite`，WAL 模式）。

- 不设置 `APP_DATABASE_URL` / `DATABASE_URL` → 使用 SQLite  
- 设置 `APP_DATABASE_URL=postgresql+psycopg2://...` 并安装 `psycopg2-binary` → 可选使用 PostgreSQL  

项目**支持** Postgres，但**不强制**迁移，也未移除 SQLite 路径。

## 从 v2.11.0 升级到 v2.12.0（schema v7）后如何回滚？

先停服务，同时恢复升级前（v3）的数据库和应用数据，并保留原 `APP_SECRET_KEY`（或 `.app_secret_key`），再用固定的 `v2.11.0` 镜像或不可变 digest 启动。SQLite 需恢复整个数据目录（含 `db.sqlite`），外部 PostgreSQL 需单独从 `pg_dump` 或快照恢复到干净数据库。备份之后产生的变更会丢失，包括新注册的 Passkey。v2.11.0 与支持 v5、v6 的旧程序都会拒绝 v7 库，请使用与目标版本匹配的备份恢复。隔离验证与完整步骤见 [升级与回滚](reference/upgrade-rollback.md)。

## 为什么重启后数据丢了

Docker 部署时先检查是否挂载了 `/data`；挂载目录权限错误会使容器启动失败。本地直接运行时，若默认 `/data` 不可写，程序可能降级到非持久化的 `/tmp/tg-signpulse`。

## 为什么 AI 动作没有反应

优先检查：

- 是否已经配置 `.openai_config.json`
- API Key / Base URL / Model 是否正确
- 该动作是否需要自定义 `ai_prompt`
- 流程日志里是“没有答案”还是“有答案但没有匹配到按钮”

## 当前默认 AI 模型是什么

默认模型取决于所选 AI 提供商：

- OpenAI 兼容端点：`gpt-5-nano`
- Cloudflare Workers AI：`@cf/meta/llama-3.2-11b-vision-instruct`

在设置里指定了别的模型时，系统优先使用你填写的模型。

## 英文界面的 Bot 该选什么视觉模型

优先选以英文为主的视觉模型（如 `gpt-5-nano`、`gpt-4o`、Claude 系列，或 Cloudflare 的 `@cf/meta/llama-3.2-11b-vision-instruct`）。题面语言与模型主语言一致时，图片文字识别和选项匹配更稳，也能避开中文选项翻译成英文的额外延迟。中文界面的 Bot 则选 Qwen-VL、GLM-4V 等中文优化模型。完整说明见 [AI 动作 · 视觉模型的语言选择](guide/ai.md#视觉模型的语言选择)。

## 现在能不能自定义 AI 提示词

可以。任务编辑器和监听任务的后续动作编辑器都支持 `AI 提示词（可选）`。留空使用默认提示词，填写后只对当前动作生效。

## 测试镜像和正式镜像有什么区别

- `dev` / `dev-*`：dev 分支滚动构建，适合预发
- `main` / `main-<sha>`：main 分支滚动构建，稳定主干镜像
- `vX.Y.Z` + `latest`：仅在推送 Git 标签 `v*` 时一次生成（正式版）

不要长期把 `dev` 当正式版使用。`latest` 只跟随正式 tag；`main` 跟随 main 分支最新提交。

## 监听任务为什么没命中

检查：

- `chat_id` 是否正确
- `message_thread_id` 是否填错
- 匹配模式是 `contains`、`exact` 还是 `regex`
- 正则是否写对
- 账号是否开启 updates

## 什么时候用 `string` 会话模式

当你希望：

- 用 session string 统一迁移
- 更方便做容器化备份
- 避免分散的会话文件

否则默认 `file` 模式就足够用。


## 两步验证（TOTP / 2FA）遗失或无法登录怎么办？（应急容灾恢复）

若您开启了两步验证（TOTP），但手机更换、验证器丢失或时间偏移无法生成正确验证码时，系统提供两种应急恢复途径：

> 若开启 TOTP 时已保存一次性恢复码，可直接在登录页验证码输入框填写恢复码（`XXXX-XXXX`，每枚仅可使用一次）完成登录，随后在「个人中心 → 两步验证」中重新生成恢复码或先关闭再重新绑定。

### 途径一：容器内部/命令行一键重置（推荐）

通过命令行运行项目内置的安全重置工具：

- **Docker Compose 容器环境**：
  在宿主机仓库根目录执行；Compose 服务名为 `app`，官方镜像未包含 `scripts/`，因此通过标准输入传入脚本：
  ```bash
  docker compose exec -T app python - <用户名> < scripts/reset_user_totp.py
  ```
  例如重置 admin 用户的 2FA：
  ```bash
  docker compose exec -T app python - admin < scripts/reset_user_totp.py
  ```
- **纯 Python / 本地运行环境**：
  ```bash
  .venv/bin/python -m scripts.reset_user_totp <用户名>
  ```

该命令会直接清空指定用户的 `totp_secret` 与一次性恢复码，并清除会话中待验证状态。执行后即可使用原有密码直接登录，随后进入「用户设置」重新绑定 TOTP。

### 途径二：临时开启环境变量应急放行

出于安全防御考虑，Web 端默认禁止仅凭密码重置两步验证。若无法方便登录容器执行命令，可在环境变量中临时配置放行开关：

1. 在 `docker-compose.yml` 或 `.env` 中添加环境变量：
   ```env
   ALLOW_PASSWORD_ONLY_TOTP_RESET=true
   ```
2. 重启服务后，在登录页面点击「重置两步验证」，输入正确的账号密码即可一键重置。
3. **完成登录并重新配置验证器后，务必移除该环境变量**并重启容器，保持最高安全防护等级。

## 签到面板按钮状态残留（前一天签到后变成“返回主菜单”，第二天找不到“签到”按钮）

这是 Telegram 机器人签到中非常经典的状态机残留问题：很多 Bot 在用户点击「签到」后，会通过**编辑原消息（Edit Message）**将面板刷新为“已签到”状态，底部的内联按钮也随之变成「返回主菜单」或消失。

如果前一天签到完成后未返回主菜单，界面就会停留在已签到页。第二天定时任务触发时，当前消息中只有「返回主菜单」，找不到「签到」按钮，导致任务报错（`button_not_found`）。

### 推荐解决方式：前置/后置容错复位

利用任务高级设置中的 **【容错继续 (`continue_on_error`)】** 特性，在任务动作序列中编排如下流程：

1. **动作 1：发送文本**（刷新会话）
   - 内容：`/start`
2. **动作 2：点击文字按钮**（容错复位主菜单）
   - 目标文字：`返回主菜单`（根据机器人实际按钮文案填写，如 `返回主菜单` 或 `主菜单`）
   - **关键设置**：点击该动作右侧的高级配置图标（⚙️ 滑块），勾选 **【容错继续 (continue_on_error)】**。
   - *说明*：若当前卡在“已签到”二级页面，则点击返回主菜单；若已经在主菜单界面（没有该按钮），查找失败会自动跳过，绝不会中断后续任务。
3. **动作 3：点击文字按钮**（正式签到）
   - 目标文字：`签到`
4. **动作 4（可选）：点击文字按钮**（签到后闭环复位）
   - 目标文字：`返回主菜单`（同样勾选【容错继续】），将面板再次复位为主菜单，保持现场整洁。

> [!TIP]
> **动作间隔建议**：建议将该目标会话的「动作间隔 (`action_interval`)」设置为 `2 ~ 3` 秒，留出足够时间等待 Telegram 服务器和 Bot 完成消息编辑渲染，避免点击过快造成状态判断失准。

## 任务执行报错 button_not_found（按钮未找到）常见排查思路

如果任务日志中频繁出现 `button_not_found` 错误分类，可按以下清单逐一排查：

1. **按钮文字包含 Emoji 或特殊格式**：
   - 系统支持子串匹配与消除空白匹配，但如果按钮文本带有 emoji（如 `📅 每日签到`），建议直接复制完整按钮文本填入动作配置，或只填核心关键字（如 `签到`）。
2. **按钮属于“回复键盘 (Reply Keyboard)”而非“内联键盘 (Inline Keyboard)”**：
   - 内联按钮是消息气泡下方的按钮；底部输入框键盘是回复键盘。TG-SignPulse 均支持匹配并点击，但若 Bot 发送了新消息覆盖了键盘，需确认当前最新消息中是否存在该键盘。
3. **消息未及时推送或网络延迟**：
   - 尝试在目标聊天设置中适度增加「动作间隔」，并在点击动作前添加发送 `/start` 等唤醒命令。
4. **验证码或防脚本机制阻拦**：
   - 部分 Bot 在签到前会弹出数学计算题或图片验证码。此时单纯配置“点击文字按钮”会失败，应改用对应的 AI 动作（如动作 4「根据图片选择选项」或动作 7「AI 计算后点击按钮」）。

## 为什么频道签到报 CHANNEL_INVALID 或 PEER_ID_INVALID

在 Telegram MTProto 协议中，向未交互过的超级群或频道发消息需要获取对应的 `access_hash`。在内存会话或刚导入的会话中，本地若未缓存该频道的元数据，客户端就会抛出 `CHANNEL_INVALID` 或 `PEER_ID_INVALID`。

TG-SignPulse 已内置多级 Peer 解析机制：
1. **自动预热**：任务执行前，系统会自动通过 `get_dialogs` 预热会话缓存（受环境变量 `SIGN_TASK_PEER_DIALOG_LIMIT` 控制，默认 500 条）。
2. **多级查找**：支持按 ID、用户名、手机号以及缓存条目双向身份核对，自动补全目标 Peer。
3. **排查建议**：
   - 若频道较久未产生新消息，可在面板该账号详情中点击「刷新会话列表」，将所有频道拉取并增量合并至本地 `chats_cache.json`。
   - 任务配置中的「目标聊天」优先填入 `@username` 公开用户名，系统可通过用户名直接向 Telegram 解析 Peer。
