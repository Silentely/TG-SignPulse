/**
 * 运维 Ops API：调度预览、备份导出、WebDAV 备份、内存统计、版本检查、运行时状态。
 */
import {
  API_BASE,
  createRequestAbort,
  fetchWithAuth,
  LONG_TIMEOUT_MS,
  MEDIUM_TIMEOUT_MS,
  request,
  requestFormData,
} from "./core";
import {
  downloadBlob,
  normalizeNetworkError,
  triggerUrlDownload,
} from "../download";
import type { SignTaskRunStatus } from "./sign-tasks";

export interface ScheduledJob {
  id: string;
  name: string;
  next_run_time?: string | null;
  trigger: string;
  kind: "sign" | "legacy_db" | "system" | "other" | string;
  execution_mode?: string | null;
  range_start?: string | null;
  range_end?: string | null;
  task_name?: string | null;
  account_name?: string | null;
}

export type ScheduledJobsVisibilityState =
  | "authoritative"
  | "replica_unavailable"
  | "uninitialized"
  | string;

export interface ScheduledJobsResponse {
  jobs: ScheduledJob[];
  total: number;
  timezone: string;
  scheduler_role?: "primary" | "replica" | string;
  scheduler_lock_held?: boolean;
  scheduler_initialized?: boolean;
  authoritative?: boolean;
  visibility_state?: ScheduledJobsVisibilityState;
}

export const listScheduledJobs = (token: string) =>
  request<ScheduledJobsResponse>("/ops/scheduled-jobs", {}, token);

export interface BackupStatus {
  data_dir: string;
  exists?: boolean;
  writable: boolean;
  size_bytes: number;
  size_human: string;
  timestamp?: string;
  sqlite_path?: string | null;
  entries?: Array<{
    path: string;
    exists: boolean;
    size_bytes: number;
    size_human: string;
  }>;
  recommended_paths: string[];
  notes?: string[];
  restore_hint?: string;
  webdav_configured?: boolean;
  backup_target?: 'auto' | 'webdav';
  auto_backup_enabled?: boolean;
  local_auto_backups?: Array<{
    name: string;
    size_bytes: number;
    size_human: string;
    mtime: string;
  }>;
}

export const getBackupStatus = (token: string) =>
  request<BackupStatus>("/ops/backup/status", {}, token);

/** 完整备份的可选归档参数 */
export interface BackupArchiveOptions {
  /** 归档格式：auto 交服务端按密钥决定；tar.gz 不加密；spbak 强制加密 */
  format?: 'auto' | 'tar.gz' | 'spbak';
  /** 自定义加密密码（仅 spbak 生效；经表单体提交，绝不放入 URL） */
  password?: string;
  /** 可选的外部取消信号 */
  signal?: AbortSignal | null;
}

/** 完整备份：配置 WebDAV 时上传至远端 WebDAV，未配置或指定 download 时交由浏览器原生流式下载 */
export async function exportBackupArchive(
  token: string,
  target?: 'auto' | 'webdav' | 'download',
  options?: BackupArchiveOptions,
): Promise<{
  mode: "webdav" | "download";
  message?: string;
  remote_url?: string;
  filename?: string;
  webdav_url?: string;
}> {
  // 整段墙钟超时：打包 + WebDAV 上传或签发一次性流式票据受 LONG_TIMEOUT 约束
  const abort = createRequestAbort(LONG_TIMEOUT_MS, options?.signal ?? null);
  try {
    const query = new URLSearchParams();
    if (target) query.set("target", target);
    const format = options?.format;
    if (format && format !== "auto") query.set("format", format);
    // 请求一次性流式下载票据，避免大归档整包读入浏览器内存（兼容旧后端直接返回二进制流）
    query.set("delivery", "ticket");
    const queryStr = query.toString();
    const url = queryStr ? `/ops/backup/export?${queryStr}` : "/ops/backup/export";

    // 密码通过 multipart 表单体提交，避免出现在 URL、访问日志或浏览器历史中
    const password = options?.password?.trim();
    const body = password ? new FormData() : undefined;
    if (body && password) body.append("password", password);

    const res = await fetchWithAuth(
      url,
      {},
      { method: "POST", body, signal: abort.signal },
      token,
      null,
    );
    const ct = (res.headers.get("Content-Type") || "").toLowerCase();
    if (ct.includes("application/json")) {
      const data = await res.json();
      if (data && data.success === false) {
        throw new Error(
          String(data.message || data.detail || "Backup upload failed"),
        );
      }
      if (
        data?.mode === "download" &&
        (typeof data.download_ticket === "string" ||
          typeof data.download_url === "string")
      ) {
        const fallbackExt = options?.format === "spbak" ? "spbak" : "tar.gz";
        const filename =
          String(data.filename || "").trim() ||
          `tg-signpulse-backup-${Date.now()}.${fallbackExt}`;
        const downloadUrl =
          typeof data.download_ticket === "string" && data.download_ticket
            ? `${API_BASE}/ops/backup/download/${encodeURIComponent(data.download_ticket)}`
            : String(data.download_url);
        triggerUrlDownload(downloadUrl, filename);
        return { mode: "download", filename };
      }
      return {
        mode: "webdav",
        message: data.message,
        remote_url: data.remote_url,
        filename: data.filename,
        webdav_url: data.webdav_url,
      };
    }
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const match = /filename="?([^"]+)"?/.exec(cd);
    const fallbackExt = options?.format === "spbak" ? "spbak" : "tar.gz";
    const filename = match?.[1] || `tg-signpulse-backup-${Date.now()}.${fallbackExt}`;
    downloadBlob(blob, filename);
    return { mode: "download", filename };
  } catch (e: unknown) {
    throw normalizeNetworkError(e, abort);
  } finally {
    abort.cleanup();
  }
}

/** 导入 .spbak/.tar.gz 备份归档并恢复到数据目录 */
export async function importBackupArchive(
  token: string,
  file: File,
  password?: string,
): Promise<{ success: boolean; message: string; extracted_files: number }> {
  const formData = new FormData();
  formData.append("file", file);
  const pwd = password?.trim();
  if (pwd) formData.append("password", pwd);
  return requestFormData<{
    success: boolean;
    message: string;
    extracted_files: number;
  }>("/ops/backup/import", formData, token);
}

export const testWebdavBackup = (token: string) =>
  request<{ success: boolean; message: string; status_code?: number }>(
    "/ops/backup/webdav/test",
    { method: "POST" },
    token,
    MEDIUM_TIMEOUT_MS,
  );

/** 远端备份包条目 */
export interface RemoteBackupFile {
  name: string;
  href?: string;
  size_bytes?: number | null;
  mtime?: string | null;
}

export const listWebdavBackupFiles = (token: string) =>
  request<{
    success: boolean;
    files: RemoteBackupFile[];
    message?: string;
    status_code?: number;
  }>("/ops/backup/webdav/files", {}, token, MEDIUM_TIMEOUT_MS);

/** 从 WebDAV 下载指定备份包到浏览器 */
export async function downloadWebdavBackup(
  token: string,
  name: string,
): Promise<{ filename: string }> {
  const qs = new URLSearchParams({ name });
  const abort = createRequestAbort(LONG_TIMEOUT_MS, null);
  try {
    const res = await fetchWithAuth(
      `/ops/backup/webdav/download?${qs.toString()}`,
      {},
      { signal: abort.signal },
      token,
      null,
    );
    const blob = await res.blob();
    const cd = res.headers.get("Content-Disposition") || "";
    const match = /filename="?([^"]+)"?/.exec(cd);
    const filename = match?.[1] || name;
    downloadBlob(blob, filename);
    return { filename };
  } catch (e: unknown) {
    throw normalizeNetworkError(e, abort);
  } finally {
    abort.cleanup();
  }
}

export interface MemoryStatsResponse {
  available: boolean;
  stats: Record<string, unknown>;
}

export const getMemoryStats = (token: string) =>
  request<MemoryStatsResponse>("/ops/memory", {}, token);

export interface RuntimeStatus {
  ready: boolean;
  scheduler_lock_held: boolean;
  legacy_tasks_writable: boolean;
  /** 旧 /api/tasks 路由已移除 */
  legacy_tasks_removed?: boolean;
  database_is_sqlite: boolean;
  monitor_shard: string;
  monitor_allowlist: string;
  scheduler_role?: string;
  uptime_seconds?: number;
  execution_engine?: string;
  execution_engine_name?: string;
  execution_engine_source?: string;
}

export const getRuntimeStatus = (token: string) =>
  request<RuntimeStatus>("/ops/runtime-status", {}, token);

export interface AppVersionInfo {
  version: string;
  git_sha: string;
  git_branch: string;
  build_time: string;
  app_name: string;
  os_platform?: string;
  python: string;
  update_check_enabled: boolean;
}

export interface UpdateCheckInfo {
  enabled: boolean;
  latest_version: string | null;
  latest_url: string | null;
  update_available: boolean;
  checked_at: string | null;
  error: string | null;
  source: string;
  cached: boolean;
}

export interface AppVersionCheckResult extends AppVersionInfo {
  update_check: UpdateCheckInfo;
}

export const getAppVersion = (token: string) =>
  request<AppVersionInfo>("/ops/version", {}, token);

export const checkAppVersion = (token: string, force = false) =>
  request<AppVersionCheckResult>(
    `/ops/version/check?force=${force ? "true" : "false"}`,
    { method: "POST" },
    token,
  );

export interface DailyTrendItem {
  date: string;
  total: number;
  success: number;
  failed: number;
  success_rate: number;
}

export interface TrendsResponse {
  days: number;
  total_runs: number;
  total_success: number;
  total_failed: number;
  overall_success_rate: number;
  trends: DailyTrendItem[];
  categories: Record<string, number>;
}

export const getHistoryTrends = (token: string, days = 7) =>
  request<TrendsResponse>(`/ops/trends?days=${days}`, {}, token);

export interface RunbookDiagnosis {
  account_name: string;
  task_name: string;
  status: SignTaskRunStatus;
  confidence: string;
  actions: string[];
}

export const getRunbookDiagnosis = (token: string, accountName: string, taskName: string) =>
  request<RunbookDiagnosis>(
    `/ops/runbooks/diagnosis?account_name=${encodeURIComponent(accountName)}&task_name=${encodeURIComponent(taskName)}`,
    {},
    token,
  );

export interface HealthAuditCheck {
  id: string;
  category: string;
  status: "ok" | "warn" | "error" | string;
  title: string;
  detail: string;
  action_hint: string;
}

export interface HealthAuditResponse {
  score: number;
  checks: HealthAuditCheck[];
}

export interface AIDiagnoseRequest {
  account_name?: string;
  task_name?: string;
  log_excerpt?: string;
  question?: string;
}

export interface AIDiagnoseResponse {
  root_cause: string;
  confidence: "high" | "medium" | "low" | string;
  suggestions: string[];
  sanitized_context_bytes: number;
}

export const getHealthAudit = (token: string) =>
  request<HealthAuditResponse>("/ops/health-audit", {}, token);

export const runAiDiagnose = (token: string, payload: AIDiagnoseRequest) =>
  request<AIDiagnoseResponse>(
    "/ops/ai-diagnose",
    {
      method: "POST",
      body: JSON.stringify(payload),
    },
    token,
    MEDIUM_TIMEOUT_MS,
  );
