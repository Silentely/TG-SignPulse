# auth.md

> TG-SignPulse 文档站与自托管面板的 Agent 认证说明。

## 受众

本页面向需要程序化访问 **自托管 TG-SignPulse 面板 API** 的 AI Agent / 自动化客户端。  
文档站 `https://tg.cosr.eu.org` 为公开静态站点，无需认证。

## 认证模型概览

| 组件 | 说明 |
|------|------|
| 方案 | JWT Bearer（HS256） |
| 登录 | `POST /api/auth/login`（JSON 请求体，见下方示例） |
| Token 用法 | `Authorization: Bearer <access_token>` |
| 可选二步验证 | 用户启用 TOTP 时，登录需附带 `totp_code`（6 位 TOTP 验证码或 `XXXX-XXXX` 一次性恢复码） |
| 发现元数据 | 见 `/.well-known/oauth-protected-resource` 与 `/.well-known/oauth-authorization-server` |

## 自托管面板注册 / 开通

面板采用 **本地管理员账号**，默认在首次启动时由环境变量创建：

1. 部署实例（Docker / 源码），设置 `ADMIN_PASSWORD`（或读取数据目录中的 `.admin_bootstrap_password`）。
2. 使用管理员账号登录 Web 面板或调用登录 API。
3. 在「用户设置」中可修改用户名、密码，并启用 TOTP。
4. Agent 侧：使用同一账号密码换取 JWT，再调用受保护 API。

没有公开的第三方 OAuth 客户端动态注册端点。Agent 注册 = 由管理员在面板创建/分配账号凭据。

## 登录示例

```http
POST /api/auth/login
Content-Type: application/json

{
  "username": "admin",
  "password": "<password>",
  "totp_code": "123456"
}
```

成功响应：

```json
{
  "access_token": "<jwt>",
  "token_type": "bearer"
}
```

如果账号已启用 TOTP，但请求未提供 `totp_code`，密码校验通过后会返回 HTTP `200`：

```json
{
  "requires_totp": true
}
```

此响应表示需要继续二步验证，不包含 `access_token`，不能用于访问受保护 API。收集 6 位验证码（或启用 TOTP 时保存的一次性恢复码）后，将账号、密码和 `totp_code` 一起重新提交到登录接口。恢复码可省略连字符并忽略大小写，每枚仅可使用一次。只有完整认证成功后才会返回 Token。

账号或密码错误返回 HTTP `401`；验证码或恢复码错误返回 HTTP `401`，响应中的 `detail` 为 `TOTP_INVALID`；尝试次数过多返回 HTTP `429`。

绑定二维码仅在调用 `POST /api/user/totp/setup` 后且绑定成功前可获取。升级或恢复数据库时请保留相同的 `APP_SECRET_KEY`（使用自动生成密钥时，须保留 `.app_secret_key`），否则已加密的 TOTP 密钥无法使用。当前 dev 使用 schema v6，新增 `passkey_credentials`。v2.11.0（v3）和支持 v5 的旧程序都会拒绝 v6 库。回滚时请同时恢复与旧版本匹配的数据库、设置及原密钥，再使用密码和适用的 TOTP 或恢复码登录。详见 [升级与回滚](https://tg.cosr.eu.org/reference/upgrade-rollback)。

升级到此响应格式时，请同步更新前后端。已经打开的旧版登录页需要刷新后才能识别 `requires_totp` 响应；新版页面仍兼容旧版后端的 `TOTP_REQUIRED_OR_INVALID` 错误响应。

后续请求：

```http
GET /api/sign-tasks
Authorization: Bearer <jwt>
```

## 受保护资源范围（逻辑 scope）

面板 API 使用统一 JWT，无细粒度 OAuth scope 拆分。逻辑能力包括：

| scope 名称（文档用） | 含义 |
|----------------------|------|
| `panel.read` | 读取账号、任务、日志、运维状态 |
| `panel.write` | 创建/修改任务、触发签到、导入配置 |
| `ops.read` | 运维只读接口（版本、调度、内存） |
| `ops.write` | 备份导出、设备保活触发等 |

实际授权以服务端 JWT 校验 + 管理员账号权限为准。

## 发现文档

- Protected Resource Metadata: `/.well-known/oauth-protected-resource`
- Authorization Server Metadata: `/.well-known/oauth-authorization-server`
- OpenAPI（自托管实例）: `{panel-origin}/openapi.json`（需设置 `ENABLE_API_DOCS=true`）
- 服务文档: https://tg.cosr.eu.org/reference/configuration

## Agent 接入建议

1. 向管理员确认自托管面板的实际地址 `{panel-origin}`。文档站 OAuth 元数据中的链接指向说明页面，不是可用于换取 token 的认证服务。
2. 使用管理员提供的账号，向 `{panel-origin}/api/auth/login` 发送 JSON 请求换取 token。
3. 将 token 放入 `Authorization: Bearer`，访问 `{panel-origin}/api/` 下的 API。
4. Token 过期后重新登录；不要在公共仓库提交密码或 JWT。
5. 文档站内容可用 `Accept: text/markdown` 获取 Markdown 正文。

## 联系与源码

- GitHub: https://github.com/Silentely/TG-SignPulse
- 文档: https://tg.cosr.eu.org/
