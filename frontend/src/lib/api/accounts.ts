/**
 * 账号管理 API：登录流程、CRUD、状态检测、设备、官方消息、账号日志。
 */
import {
  LONG_TIMEOUT_MS,
  MEDIUM_TIMEOUT_MS,
  createRequestAbort,
  fetchWithAuth,
  request,
  requestBlob,
  requestFormData,
} from "./core";
import { downloadBlob, normalizeNetworkError } from "../download";
import type { ApiSchema } from "./openapi-types";

/** 账号级 API 凭据：必须成对提交，留空表示继承全局配置 */
export interface AccountApiCredentialsInput {
  api_id?: number | string | null;
  api_hash?: string | null;
}

export interface LoginStartRequest extends AccountApiCredentialsInput {
  account_name: string;
  phone_number: string;
  proxy?: string;
}

export interface LoginStartResponse {
  phone_code_hash: string;
  phone_number: string;
  account_name: string;
  message: string;
  session_reset_notice?: string | null;
}

export interface AccountSessionResetResponse {
  ok: boolean;
  backed_up: boolean;
  backup_dir?: string | null;
  message: string;
}

export interface LoginVerifyRequest extends AccountApiCredentialsInput {
  account_name: string;
  phone_number: string;
  phone_code: string;
  phone_code_hash: string;
  password?: string;
  proxy?: string;
}

export interface LoginVerifyResponse {
  success: boolean;
  user_id?: number;
  first_name?: string;
  username?: string;
  message: string;
}

export interface QrLoginStartRequest extends AccountApiCredentialsInput {
  account_name: string;
  proxy?: string;
}

export interface QrLoginStartResponse {
  login_id: string;
  qr_uri: string;
  qr_image?: string | null;
  expires_at: string;
}

export interface QrLoginStatusResponse {
  status: string;
  expires_at?: string;
  message?: string;
  account?: AccountInfo | null;
  user_id?: number;
  first_name?: string;
  username?: string;
}

export interface QrLoginCancelResponse {
  success: boolean;
  message: string;
}

export interface QrLoginPasswordRequest {
  login_id: string;
  password: string;
}

export interface QrLoginPasswordResponse {
  success: boolean;
  message: string;
  account?: AccountInfo | null;
  user_id?: number;
  first_name?: string;
  username?: string;
}

export interface DeviceProfile {
  device_model?: string;
  system_version?: string;
  app_version?: string;
  lang_code?: string;
  system_lang_code?: string;
}

export interface AccountInfo {
  name: string;
  session_file: string;
  exists: boolean;
  size: number;
  remark?: string | null;
  proxy?: string | null;
  status?: "connected" | "invalid" | "checking" | "error" | string;
  status_message?: string | null;
  status_code?: string | null;
  status_checked_at?: string | null;
  needs_relogin?: boolean;
  /** 是否配置了账号级独立 API 凭据 */
  use_custom_api?: boolean;
  /** 账号级 API ID（不敏感） */
  api_id?: number | null;
  /** 是否已保存账号级 API Hash（永不回传明文） */
  has_api_hash?: boolean;
  /** 脱敏 Hash，例如 "d524****ac9c" */
  api_hash_masked?: string | null;
  api_credentials_source?: "custom" | "global";
  tags?: string[];
  device_family?: string | null;
  device_profile?: DeviceProfile | null;
}

export interface AccountStatusCheckRequest {
  account_names?: string[];
  timeout_seconds?: number;
}

export interface AccountStatusItem {
  account_name: string;
  ok: boolean;
  status: "connected" | "invalid" | "error" | "not_found" | string;
  message?: string;
  code?: string;
  checked_at?: string;
  needs_relogin?: boolean;
  user_id?: number;
}

export interface AccountStatusCheckResponse {
  results: AccountStatusItem[];
}

export interface AccountDeviceInfo {
  hash: string;
  current: boolean;
  official_app: boolean;
  password_pending: boolean;
  device_model: string;
  platform: string;
  system_version: string;
  app_name: string;
  app_version: string;
  date_created?: string | null;
  date_active?: string | null;
  ip: string;
  country: string;
  region: string;
}

export interface OfficialMessageInfo {
  id?: number | null;
  date?: string | null;
  text: string;
  outgoing: boolean;
}

export const startAccountLogin = (token: string, data: LoginStartRequest) =>
  request<LoginStartResponse>("/accounts/login/start", {
    method: "POST",
    body: JSON.stringify(data),
  }, token);

export const verifyAccountLogin = (token: string, data: LoginVerifyRequest) =>
  request<LoginVerifyResponse>("/accounts/login/verify", {
    method: "POST",
    body: JSON.stringify(data),
  }, token);

export const listAccounts = (token: string) =>
  request<{ accounts: AccountInfo[]; total: number }>("/accounts", {}, token);

export const checkAccountsStatus = (token: string, data: AccountStatusCheckRequest) =>
  request<AccountStatusCheckResponse>(
    "/accounts/status/check",
    { method: "POST", body: JSON.stringify(data) },
    token,
    MEDIUM_TIMEOUT_MS,
  );

/** 异步批量状态检测 Job */
export interface AccountStatusJob {
  job_id: string;
  kind: string;
  status: "running" | "canceling" | "canceled" | "completed" | "failed" | string;
  created_at?: string;
  updated_at?: string;
  finished_at?: string | null;
  progress?: { total?: number; done?: number; ok?: number; fail?: number };
  summary?: { total?: number; checked?: number; ok?: number; fail?: number };
  results?: AccountStatusItem[];
  logs?: Array<{ time?: string; level?: string; message?: string; ref?: string | null }>;
  error?: string | null;
  payload?: { account_names?: string[]; timeout_seconds?: number };
}

export const startAccountStatusCheckJob = (
  token: string,
  data: AccountStatusCheckRequest,
) =>
  request<AccountStatusJob>("/accounts/status/check-jobs", {
    method: "POST",
    body: JSON.stringify(data),
  }, token);

export const getAccountStatusCheckJob = (token: string, jobId: string) =>
  request<AccountStatusJob>(
    `/accounts/status/check-jobs/${encodeURIComponent(jobId)}`,
    {},
    token,
  );

export const listAccountStatusCheckJobs = (token: string, limit = 10) =>
  request<{ jobs: AccountStatusJob[] }>(
    `/accounts/status/check-jobs?limit=${encodeURIComponent(String(limit))}`,
    {},
    token,
  );

export const cancelAccountStatusCheckJob = (token: string, jobId: string) =>
  request<{ ok: boolean; job_id: string }>(
    `/accounts/status/check-jobs/${encodeURIComponent(jobId)}/cancel`,
    { method: "POST" },
    token,
  );

export const deleteAccount = (token: string, accountName: string) =>
  request<{ success: boolean; message: string }>(`/accounts/${encodeURIComponent(accountName)}`, {
    method: "DELETE",
  }, token);

export const resetAccountSession = (token: string, accountName: string) =>
  request<AccountSessionResetResponse>(
    `/accounts/${encodeURIComponent(accountName)}/session/reset`,
    {
      method: "POST",
    },
    token,
  );

export const listAccountDevices = (token: string, accountName: string) =>
  request<{ devices: AccountDeviceInfo[]; total: number }>(
    `/accounts/${encodeURIComponent(accountName)}/devices`,
    {},
    token,
    MEDIUM_TIMEOUT_MS,
  );

export const terminateAccountDevice = (token: string, accountName: string, authHash: string) =>
  request<{ success: boolean; message: string }>(`/accounts/${encodeURIComponent(accountName)}/devices/${encodeURIComponent(authHash)}`, {
    method: "DELETE",
  }, token);

export const resetOtherDevices = (token: string, accountName: string) =>
  request<{ success: boolean; message: string }>(
    `/accounts/${encodeURIComponent(accountName)}/devices/reset-others`,
    {
      method: "POST",
    },
    token,
    MEDIUM_TIMEOUT_MS,
  );


export interface StandaloneSessionExportRequest {
  device_model?: string;
  timeout_seconds?: number;
}

export interface StandaloneSessionExportResponse {
  success: boolean;
  session_string?: string | null;
  dc_id?: number | null;
  user_id?: number | null;
  message: string;
}

export const exportStandaloneSession = (
  token: string,
  accountName: string,
  data?: StandaloneSessionExportRequest,
) =>
  request<StandaloneSessionExportResponse>(
    `/accounts/${encodeURIComponent(accountName)}/session-exports`,
    {
      method: "POST",
      body: JSON.stringify(data || {}),
    },
    token,
    LONG_TIMEOUT_MS,
  );

export const listAccountOfficialMessages = (token: string, accountName: string, limit = 20) =>
  request<{ messages: OfficialMessageInfo[]; total: number }>(
    `/accounts/${encodeURIComponent(accountName)}/official-messages?limit=${encodeURIComponent(String(limit))}`,
    {},
    token,
    MEDIUM_TIMEOUT_MS,
  );

export const updateAccount = (
  token: string,
  accountName: string,
  data: AccountApiCredentialsInput & {
    new_account_name?: string | null;
    remark?: string | null;
    proxy?: string | null;
    tags?: string[];
    device_family?: string | null;
    device_profile?: DeviceProfile | null;
  }
) =>
  request<{ success: boolean; message: string; account?: AccountInfo | null }>(`/accounts/${encodeURIComponent(accountName)}`, {
    method: "PATCH",
    body: JSON.stringify(data),
  }, token);

export const startQrLogin = (token: string, data: QrLoginStartRequest) =>
  request<QrLoginStartResponse>("/accounts/qr/start", {
    method: "POST",
    body: JSON.stringify(data),
  }, token);

export const getQrLoginStatus = (token: string, loginId: string) =>
  request<QrLoginStatusResponse>(`/accounts/qr/status?login_id=${encodeURIComponent(loginId)}`, {}, token);

export const cancelQrLogin = (token: string, loginId: string) =>
  request<QrLoginCancelResponse>("/accounts/qr/cancel", {
    method: "POST",
    body: JSON.stringify({ login_id: loginId }),
  }, token);

export const submitQrPassword = (token: string, data: QrLoginPasswordRequest) =>
  request<QrLoginPasswordResponse>("/accounts/qr/password", {
    method: "POST",
    body: JSON.stringify(data),
  }, token);

// ─── 账号日志 ───

export interface AccountLog {
  id: number;
  account_name: string;
  task_name: string;
  message: string;
  summary?: string;
  bot_message?: string;
  success: boolean;
  created_at: string;
  failure_category?: string | null;
}

export const getRecentAccountLogs = (token: string, limit: number = 50) =>
  request<AccountLog[]>(`/accounts/logs/recent?limit=${limit}`, {}, token);

/**
 * 下载账号头像。复用 requestBlob 的鉴权与 401 跳转；失败时抛 ApiError，
 * 调用方按需 catch 回退到默认头像。
 */
export const fetchAccountAvatar = (token: string, accountName: string) =>
  requestBlob(`/accounts/${encodeURIComponent(accountName)}/avatar`, {}, token);

/**
 * 导出指定账号的历史运行日志（TXT）。
 * 服务端在 Content-Disposition 中给出已清洗的文件名，优先采用该名称，缺失时回退到账号名。
 */
export async function downloadAccountLogs(
  token: string,
  accountName: string,
): Promise<{ filename: string }> {
  const abort = createRequestAbort(LONG_TIMEOUT_MS, null);
  try {
    const res = await fetchWithAuth(
      `/accounts/${encodeURIComponent(accountName)}/logs/export`,
      {},
      { signal: abort.signal },
      token,
      null,
    );
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const match = /filename="?([^"]+)"?/.exec(cd);
    const filename = match?.[1] || `${accountName}_logs.txt`;
    downloadBlob(blob, filename);
    return { filename };
  } catch (e: unknown) {
    throw normalizeNetworkError(e, abort);
  } finally {
    abort.cleanup();
  }
}

// ─── 会话导入 ───

export interface ImportSessionRequest extends AccountApiCredentialsInput {
  account_name: string;
  session_type?: "auto" | "string" | "file";
  session_content?: string;
  force?: boolean;
  proxy?: string;
  tdata_password?: string;
}

export interface ImportSessionResponse {
  success: boolean;
  account_name: string;
  user_id?: number | null;
  first_name?: string | null;
  username?: string | null;
  message: string;
}

export const importAccountSession = (token: string, data: ImportSessionRequest) =>
  request<ImportSessionResponse>("/accounts/import-session", {
    method: "POST",
    body: JSON.stringify(data),
  }, token);

export const importAccountSessionFile = async (
  token: string,
  accountName: string,
  file: File | Blob,
  force = false,
  proxy?: string,
  tdataPassword?: string,
  apiId?: number | string | null,
  apiHash?: string | null,
): Promise<ImportSessionResponse> => {
  const formData = new FormData();
  formData.append("account_name", accountName);
  formData.append("session_type", "file");
  formData.append("force", String(force));
  if (proxy) formData.append("proxy", proxy);
  if (tdataPassword) formData.append("tdata_password", tdataPassword);
  if (apiId !== undefined && apiId !== null && String(apiId).trim() !== "") {
    formData.append("api_id", String(apiId));
  }
  if (apiHash) formData.append("api_hash", apiHash);
  formData.append("file", file);

  return requestFormData<ImportSessionResponse>(
    "/accounts/import-session",
    formData,
    token,
    LONG_TIMEOUT_MS,
  );
};

// ─── 对话文件夹与论坛话题 ───

export interface FolderItem {
  id: number | string;
  title: string;
  emoticon?: string | null;
  pinned_peers?: (number | string)[];
  include_peers?: (number | string)[];
  exclude_peers?: (number | string)[];
  contacts?: boolean;
  non_contacts?: boolean;
  groups?: boolean;
  broadcasts?: boolean;
  bots?: boolean;
  exclude_muted?: boolean;
  exclude_read?: boolean;
  exclude_archived?: boolean;
}

export interface FolderChatItem {
  id: number;
  title: string;
  username?: string | null;
  type: string;
  pinned?: boolean;
}

export interface TopicItem {
  id: number;
  title: string;
  icon_color?: number | null;
  icon_emoji_id?: number | string | null;
  top_message?: number | null;
  closed?: boolean;
  pinned?: boolean;
  hidden?: boolean;
}

export const listAccountFolders = (token: string, accountName: string) =>
  request<FolderItem[]>(
    `/accounts/${encodeURIComponent(accountName)}/folders`,
    {},
    token,
    MEDIUM_TIMEOUT_MS,
  );

export const listFolderChats = (
  token: string,
  accountName: string,
  folderId: number | string,
) =>
  request<FolderChatItem[]>(
    `/accounts/${encodeURIComponent(accountName)}/folders/${encodeURIComponent(String(folderId))}/chats`,
    {},
    token,
    MEDIUM_TIMEOUT_MS,
  );

export const listForumTopics = (
  token: string,
  accountName: string,
  chatId: number | string,
  limit: number = 100,
) =>
  request<TopicItem[]>(
    `/accounts/${encodeURIComponent(accountName)}/chats/${encodeURIComponent(String(chatId))}/topics?limit=${limit}`,
    {},
    token,
    MEDIUM_TIMEOUT_MS,
  );

export interface AccountChangePlan {
  operation: 'delete' | 'rename';
  old_name: string;
  new_name: string | null;
  affected_tasks: { name: string; path: string; owned: boolean }[];
  affected_jobs: string[];
  affected_monitors: string[];
  history_policy: 'retain' | 'delete';
  history_paths: string[];
  plugin_namespaces: string[];
  reversible_steps: string[];
  warnings: string[];
  revision: string;
}

export const previewAccountChange = (
  token: string,
  accountName: string,
  operation: 'delete' | 'rename',
  newName?: string,
  historyPolicy: 'retain' | 'delete' = 'retain',
) => request<AccountChangePlan>(
  `/accounts/${encodeURIComponent(accountName)}/lifecycle/preview`,
  { method: 'POST', body: JSON.stringify({ operation, new_name: newName, history_policy: historyPolicy }) },
  token,
);

export const applyAccountChange = (token: string, plan: AccountChangePlan) =>
  request<{ success: boolean; account_name: string; history_policy: string }>(
    `/accounts/${encodeURIComponent(plan.old_name)}/lifecycle/apply`,
    { method: 'POST', body: JSON.stringify({ plan }) },
    token,
  );

export type AccountCleanupTarget = ApiSchema<'CleanupTarget'>;
export type AccountCleanupItem = ApiSchema<'CleanupItem'>;
export type AccountCleanupResult = ApiSchema<'CleanupResult'>;
export type AccountCleanupReceipt = ApiSchema<'CleanupReceiptResponse'>;

export const listAccountCleanupTargets = (token: string, accountName: string) =>
  request<ApiSchema<'CleanupTargetsResponse'>>(
    `/accounts/${encodeURIComponent(accountName)}/cleanup/targets`, {}, token, MEDIUM_TIMEOUT_MS,
  );

export const executeAccountCleanup = (token: string, requestId: string, items: AccountCleanupItem[]) =>
  request<AccountCleanupReceipt>('/accounts/cleanup/execute', {
    method: 'POST',
    body: JSON.stringify({ request_id: requestId, confirmed: true, items }),
  }, token, LONG_TIMEOUT_MS);

export const getAccountCleanupReceipt = (token: string, requestId: string) =>
  request<AccountCleanupReceipt>(
    `/accounts/cleanup/receipts/${encodeURIComponent(requestId)}`, {}, token, MEDIUM_TIMEOUT_MS,
  );
