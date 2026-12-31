# TG-SignPulse 扩展插件目录 (Plugins)

本目录用于存放 TG-SignPulse 的自定义 Action 扩展插件（Action ID `99` / `CUSTOM_PLUGIN`）。

## 快速使用

1. **宿主机开发运行**：
   将插件目录或 `*.py` 单文件直接置于本目录（`./plugins`）或 `./data/plugins`。

2. **Docker 容器部署运行（推荐）**：
   由于官方 `docker-compose.yml` 默认将宿主机 `./data` 目录挂载至容器 `/data`，只需在宿主机创建 `./data/plugins/` 目录并将插件放入其中，**无需重新构建 Docker 镜像**，容器启动时会自动热加载！

3. **Web 端在线创建与管理**：
   在 Web 管理面板侧边栏「扩展插件」菜单中，支持一键「新建插件」自动生成脚手架、实时「查看源码」、免打卡「调试」以及自定义插件「安全删除」。

## 目录与文件规范

- **目录型插件**（推荐）：
  `plugins/<plugin_name>/main.py` 或 `plugins/<plugin_name>/__init__.py`
  插件目录已自动加入 `sys.path`，内部支持多文件拆分与相对模块导入。
- **单文件插件**：
  `plugins/<plugin_name>.py`

## 元数据与版本规范

系统支持声明版本、更新日期、作者与权限信息。除官方白名单内置插件外，所有自定义插件均通过安全门禁强制要求声明 Context v2 规范（未声明时版本缺省为 `1.0.0`，更新日期自动回退为文件最后修改时间 `mtime`）：

```python
VERSION = "1.0.0"
UPDATED_AT = "2026-09-11"
AUTHOR = "Developer"
PERMISSIONS = ["storage", "message_write"]

@PluginRegistry.register(
    name="my_plugin",
    mode="reactive",  # "reactive" 或 "active"
    description="插件描述",
    version=VERSION,
    updated_at=UPDATED_AT,
    author=AUTHOR,
    context_version=2,
    plugin_api="2.0",
    min_app_version="2.8.0",
    permissions=PERMISSIONS,
    params_schema=[...],
)
```

## 命名与文案守则（坚持通俗易懂的人类语言）

无论是内置插件还是开发者自定义的扩展插件，在命名、描述与文档撰写上均需遵守通俗易懂的人类语言规范：
- **名称言简意赅**：直接说明插件的功能（如 `纯文本计算题秒答`、`商店补货监控与自动抢购`、`关键词表情表态与快捷回复`），严禁使用“全景观察与清理卫士”等虚构造词。
- **描述贴近实际**：说明解决什么具体问题，不堆砌“原子聚合”、“深度赋能”等生硬空洞口号。
- **参数清晰明了**：前端展示的参数名称与说明需直白标注单位、格式与默认行为，降低使用理解门槛。

## 内置官方精选插件库

TG-SignPulse 随包提供了丰富的开箱即用官方插件，用户可在前端表单动作中选择「自定义插件」并直接填写插件名与参数：

- **[`math_solver`](./math_solver/main.py)**：
  纯文本数学算式（如 `2*31`、`15+28`）本地秒答插件。用于处理不需要大语言模型介入的确定性验证码场景，避免产生 AI 费用与调用延迟。
  - **模式**：`reactive`
  - **参数**：`reply_prefix`（可选，回复前缀如“答案是：”）。

- **[`regex_reply`](./regex_reply/main.py)**：
  通用正则表达式匹配提取与模板回复插件。支持通过正则捕获组提取验证码、动态口令，并配合模板安全秒回。
  - **模式**：`reactive`
  - **参数**：`pattern`（匹配正则），`template`（回复模板，如 `code:{1}`），`reply_to`（是否引用原消息回复，默认 `true`）。

- **[`keyword_reactor`](./keyword_reactor/main.py)**：
  关键词监听、自动表态反应（Reaction）与快捷回复插件。当 Bot 发送包含特定关键词（如“已签到”、“任务完成”）的消息时，自动为其点赞/点爱心并可选回复。
  - **模式**：`reactive`
  - **参数**：`keyword`（匹配关键词），`emoji`（表态 emoji，如 👍/❤️/🎉），`match_mode`（`contains` / `exact` / `regex`），`reply_text`（可选回复内容）。

- **[`daily_checkin_helper`](./daily_checkin_helper/main.py)**：
  通用日常签到与打卡辅助插件。配合前置发送签到口令的动作，智能识别并点击键盘内联打卡按钮，成功点击后通过插件存储后端持久化记录累计签到次数与最后签到时间。
  - **模式**：`reactive`
  - **参数**：`button_keywords`（打卡按钮模糊匹配词），`track_stats`（是否记录签到统计）。

- **[`reply_classifier`](./reply_classifier/main.py)**：
  读取触发回复的文本或描述，在本地输出 `success`、`already_handled`、`retry` 或 `unknown`。它使用 `reactive` 模式，无需参数或额外权限。
  - 在调试台选择「回复分类样例」，可看到 `outputs.reply_classification` 的校验结果。
  - 在 PulseFlow 中添加「自定义插件」动作后，条件节点可以用 `vars.reply_classification == 'success'` 分流，也可以通过 `steps.<节点 ID>.reply_classification` 读取指定步骤的结果。请给 `unknown` 配置默认分支。
  - 自定义分类插件可在注册时声明 `output_contract="reply_classification"`，按 `{"handled": true, "outputs": {"reply_classification": "success"}}` 格式返回。该契约适用于无权限的 v2 响应式插件。宿主会校验标签，再由工作流配置决定后续动作。

- **[`webhook_pusher`](./webhook_pusher/main.py)**：
  主动执行型 Webhook 通知插件。在打卡任务动作中主动向外部系统（如自建 Serverless、企业微信机器人、Discord 或个人通知中转站）推送 HTTP POST JSON 事件，支持 Bearer Token 鉴权与个性化消息定制。
  - **模式**：`active`
  - **参数**：`webhook_url`（必填，HTTP/HTTPS Webhook 目标地址），`auth_token`（可选，Bearer 鉴权令牌），`custom_message`（可选，附加通知附言）。

- **[`stock_sniper`](./stock_sniper/main.py)**：
  Telegram 商店机器人商品库存监控与补货秒杀助手。智能解析商店内联键盘菜单中的商品按钮，监控售罄标识（如 `Sold out`）；支持状态反转防骚扰告警（缺货变有货时才通知）、多渠道 Webhook / Bark 报警，以及可选的自动模拟点击抢购。
  - **模式**：`reactive`
  - **参数**：`target_keyword`（商品关键词，如 `31B Token`），`sold_out_tag`（售罄标识，如 `Sold out`），`notify_webhook`（可选告警通知 URL），`auto_checkout`（可选是否自动点击抢购）。

详细插件开发指南与 API 说明请查阅：[TG-SignPulse 官方文档 - 自定义 Action 插件扩展机制](../docs/guide/plugins.md)。
