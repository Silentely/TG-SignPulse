/**
 * 系统设置 API：用户资料（密码/用户名/TOTP）、AI 配置、全局设置、
 * Telegram API 配置、设备保活。
 */
import { MEDIUM_TIMEOUT_MS, request, requestBlob } from "./core";
import type { ApiSchema } from "./openapi-types";

// ─── 用户设置 ───

export const changePassword = (oldPassword: string, newPassword: string, token?: string) =>
  request<{ success: boolean; message: string }>("/user/password", {
    method: "PUT",
    body: JSON.stringify({ old_password: oldPassword, new_password: newPassword }),
  }, token);

export type TOTPStatus = ApiSchema<'TOTPStatusResponse'>;

export type EnableTOTPResult = ApiSchema<'EnableTOTPResponse'>;

export type RegenerateRecoveryCodesResult = ApiSchema<'RegenerateRecoveryCodesResponse'>;

export const getTOTPStatus = (token?: string) =>
  request<TOTPStatus>("/user/totp/status", {}, token);

export const setupTOTP = (token?: string) =>
  request<{ enabled: boolean; secret: string; recovery_codes_remaining?: number }>("/user/totp/setup", {
    method: "POST",
  }, token);

export const fetchTOTPQRCode = async (token?: string) => {
  const blob = await requestBlob("/user/totp/qrcode", {}, token);
  return window.URL.createObjectURL(blob);
};

export const enableTOTP = (totpCode: string, token?: string) =>
  request<EnableTOTPResult>("/user/totp/enable", {
    method: "POST",
    body: JSON.stringify({ totp_code: totpCode }),
  }, token);

export const disableTOTP = (totpCode: string, token?: string) =>
  request<{ success: boolean; message: string }>("/user/totp/disable", {
    method: "POST",
    body: JSON.stringify({ totp_code: totpCode }),
  }, token);

export const regenerateRecoveryCodes = (password: string, token?: string) =>
  request<RegenerateRecoveryCodesResult>("/user/totp/recovery-codes/regenerate", {
    method: "POST",
    body: JSON.stringify({ password }),
  }, token);

export type ChangeUsernameResponse = ApiSchema<'ChangeUsernameResponse'>;

export const changeUsername = (newUsername: string, password: string, token?: string) =>
  request<ChangeUsernameResponse>("/user/username", {
    method: "PUT",
    body: JSON.stringify({ new_username: newUsername, password: password }),
  }, token);

// ─── AI 配置 ───

export interface AIFallbackProvider {
  id?: string;
  provider?: AIProviderType;
  base_url?: string | null;
  model?: string | null;
  api_key_masked?: string | null;
}

export type AIProviderType =
  | 'openai'
  | 'openai_responses'
  | 'anthropic'
  | 'gemini'
  | 'cloudflare';

export interface ReplyAIConfig {
  enabled: boolean;
  has_config: boolean;
  endpoint_fingerprint?: string;
  provider?: AIProviderType | null;
  cloudflare_account_id_masked?: string | null;
  base_url?: string | null;
  model?: string | null;
  api_key_masked?: string | null;
  api_key_decrypt_failed?: boolean;
  allow_private_endpoints?: boolean;
  error_code?: string | null;
}

export interface EffectiveReplyAIConfig {
  source: 'primary' | 'reply';
  has_config: boolean;
  endpoint_fingerprint?: string;
  provider?: AIProviderType | null;
  base_url?: string | null;
  model?: string | null;
  api_key_decrypt_failed?: boolean;
  error_code?: string | null;
}

export interface ReplyAIConfigPayload {
  enabled: boolean;
  provider?: AIProviderType;
  cloudflare_account_id?: string;
  api_key?: string;
  base_url?: string;
  model?: string;
  allow_private_endpoints?: boolean;
}

export interface AIConfig {
  has_config: boolean;
  primary_source?: 'env' | 'file' | 'none';
  endpoint_fingerprint?: string;
  provider?: AIProviderType;
  cloudflare_account_id_masked?: string | null;
  base_url?: string;
  model?: string;
  api_key_masked?: string;
  allow_private_endpoints?: boolean;
  /** 磁盘有配置但 APP_SECRET_KEY 不匹配，需重填 Key */
  api_key_decrypt_failed?: boolean;
  /** 备用 AI 节点（仅含 URL/模型与掩码后的密钥） */
  fallback_providers?: AIFallbackProvider[];
  /** 磁盘上的回复专用 AI 配置（脱敏） */
  reply_ai?: ReplyAIConfig | null;
  /** 当前权威生效的回复 AI 摘要（供群聊外发授权绑定） */
  effective_reply_ai?: EffectiveReplyAIConfig | null;
}

export type AITestResult = ApiSchema<'AITestResponse'>;

export const getAIConfig = (token?: string) =>
  request<AIConfig>("/config/ai", {}, token);

export const saveAIConfig = (
  token: string,
  config: {
    provider?: AIProviderType;
    cloudflare_account_id?: string;
    api_key?: string;
    base_url?: string;
    model?: string;
    allow_private_endpoints?: boolean;
    fallback_providers?: Array<{
      id?: string;
      provider?: AIProviderType;
      base_url?: string | null;
      model?: string | null;
      api_key?: string;
    }>;
    reply_ai?: ReplyAIConfigPayload;
  }
) =>
  request<{ success: boolean; message: string }>("/config/ai", {
    method: "POST",
    body: JSON.stringify(config),
  }, token);

export const testAIConnection = (token?: string, target?: 'primary' | 'reply') =>
  request<AITestResult>(
    "/config/ai/test",
    {
      method: "POST",
      ...(target === 'reply' ? { body: JSON.stringify({ target: 'reply' }) } : {}),
    },
    token,
  );

// ─── 全局设置 ───

/** 保留手写：前后端 GET/POST 复用同一可选结构，且表单需显式传 null 表示清除代理/推送等敏感项 */
export interface GlobalSettings {
  allow_community_plugins?: boolean;
  /** 开关取值来源：file=设置文件，env=环境变量，default=默认关闭 */
  allow_community_plugins_source?: 'file' | 'env' | 'default';
  sign_interval?: number | null;  // null 表示随机 1-120 秒
  log_retention_days?: number;    // 日志保留天数，默认 7
  data_dir?: string | null;
  /** 服务端不回传代理明文（可能含内嵌凭据），仅回传是否已配置；null 可显式清除 */
  global_proxy?: string | null;
  global_proxy_set?: boolean;
  /** 强制 Telegram 连接必须走代理（无代理时拒绝登录/运行） */
  require_proxy_for_telegram?: boolean;
  tg_global_concurrency?: number | null;
  device_keepalive_enabled?: boolean;
  device_keepalive_interval_days?: number;
  telegram_bot_notify_enabled?: boolean;
  telegram_bot_login_notify_enabled?: boolean;
  telegram_bot_task_failure_enabled?: boolean;
  telegram_bot_task_success_enabled?: boolean;
  telegram_bot_quiet_hours_enabled?: boolean;
  telegram_bot_quiet_hours_start?: string | null;
  telegram_bot_quiet_hours_end?: string | null;
  /** GET 不回传明文；写入时仅非空时更新 */
  telegram_bot_token?: string | null;
  telegram_bot_token_set?: boolean;
  telegram_bot_chat_id?: string | null;
  telegram_bot_message_thread_id?: number | null;
  /** ChatOps 指令开关（默认关闭） */
  telegram_bot_chatops_enabled?: boolean;
  /** ChatOps 管理员 user_id 白名单（逗号分隔） */
  telegram_bot_admin_user_ids?: string | null;
  /** Apprise 聚合推送多行 URL（GET 不回传明文；null 显式清除） */
  apprise_urls?: string | null;
  apprise_urls_set?: boolean;
  timezone?: string;
  execution_engine?: string;
  sign_task_execution_timeout?: number | null;
  sign_task_account_cooldown?: number | null;
  sign_task_flow_retry_attempts?: number | null;
  sign_task_history_max_age_days?: number | null;
  ai_vision_timeout?: number | null;
  ai_vision_retry_attempts?: number | null;
  ai_vision_reasoning_effort?: string | null;
  auto_backup_enabled?: boolean;
  auto_backup_interval_hours?: number | null;
  auto_backup_keep?: number | null;
  webdav_url?: string | null;
  webdav_username?: string | null;
  /** GET 永不返回明文；写入时仅在非空时更新 */
  webdav_password?: string | null;
  /** 服务端是否已保存 WebDAV 密码 */
  webdav_password_set?: boolean;
  webdav_remote_dir?: string | null;
  webdav_skip_ssl_verify?: boolean;
  webdav_allow_private?: boolean;
}

export const getGlobalSettings = (token?: string) =>
  request<GlobalSettings>("/config/settings", {}, token);

export const saveGlobalSettings = (token: string, settings: GlobalSettings) =>
  request<{ success: boolean; message: string }>("/config/settings", {
    method: "POST",
    body: JSON.stringify(settings),
  }, token);

export const testBotNotification = (token: string, message?: string) =>
  request<{ success: boolean; message: string }>("/config/bot/test", {
    method: "POST",
    body: JSON.stringify({ message: message || undefined }),
  }, token);

/** 保留手写：后端 DeviceKeepaliveResponse.results 在 OpenAPI 中为裸 dict[] */
export interface DeviceKeepaliveRunResult {
  success: boolean;
  enabled: boolean;
  checked: number;
  kept_alive: number;
  skipped: number;
  failed: number;
  interval_days?: number | null;
  results: Array<{ account_name: string; status: string; message?: string }>;
}

export const runDeviceKeepalive = (token?: string) =>
  request<DeviceKeepaliveRunResult>(
    "/config/settings/device-keepalive/run",
    { method: "POST" },
    token,
    // 多账号保活可能超过默认 30s
    MEDIUM_TIMEOUT_MS,
  );

// ─── Telegram API 配置 ───

export type TelegramConfig = ApiSchema<'TelegramConfigResponse'>;

export const getTelegramConfig = (token?: string) =>
  request<TelegramConfig>("/config/telegram", {}, token);

export const saveTelegramConfig = (
  token: string,
  config: { api_id: string; api_hash: string }
) =>
  request<{ success: boolean; message: string }>("/config/telegram", {
    method: "POST",
    body: JSON.stringify(config),
  }, token);

export const resetTelegramConfig = (token?: string) =>
  request<{ success: boolean; message: string }>("/config/telegram", {
    method: "DELETE",
  }, token);
