/**
 * API 请求核心：request<T> 与请求辅助。
 * 所有域文件从本模块导入 request / API_BASE。
 */
import { useAuthStore } from "../../stores/auth";
import type { ApiError, FastApiValidationError } from "../types";

export const API_BASE = import.meta.env.VITE_API_BASE || "/api";

export const toRecord = (headers?: HeadersInit): Record<string, string> => {
  if (!headers) return {};
  if (headers instanceof Headers) {
    return Object.fromEntries(headers.entries());
  }
  if (Array.isArray(headers)) {
    return Object.fromEntries(headers);
  }
  return headers as Record<string, string>;
};

/**
 * 默认请求超时（毫秒）。
 * request / requestBlob / requestText：覆盖「发起到 body 读完」的整段墙钟时间。
 * 直接使用 fetchWithAuth 时：仅约束到 Response headers（TTFB），body 由调用方负责。
 */
export const DEFAULT_TIMEOUT_MS = 30_000;

/** 长任务（备份/大导出/配置导入导出）与服务端 WebDAV 读写上限对齐。 */
export const LONG_TIMEOUT_MS = 600_000;

/** 中等耗时接口（WebDAV 探测、设备保活、会话检测等）。 */
export const MEDIUM_TIMEOUT_MS = 120_000;

/**
 * 读取当前登录令牌；未登录返回空串。
 * 收敛「const token = authStore.token || ''」样板（业务层无需再 import useAuthStore）。
 */
export function getAuthToken(): string {
  return useAuthStore().token || "";
}

/**
 * 绑定当前登录令牌执行请求回调：未登录直接短路返回 undefined，
 * 已登录时以 token 为参数调用 run。
 * 收敛「const token = authStore.token || ''; if (!token) return」样板。
 * run 返回 Promise 时（async 回调），本函数原样返回该 Promise。
 */
export function withToken<T>(run: (token: string) => T): T | undefined {
  const token = getAuthToken();
  if (!token) return undefined;
  return run(token);
}


/** 并发 401 时只跳转一次，避免头像批量拉取触发多次 location 赋值。 */
let authRedirectScheduled = false;

function redirectToLoginIfTokenMatches(token: string): void {
  if (typeof window === "undefined") return;
  if (authRedirectScheduled) return;
  const authStore = useAuthStore();
  if (authStore.token !== token) return;
  authRedirectScheduled = true;
  authStore.clearToken();
  window.location.href = "/";
}

/** 测试用：复位 401 跳转闸门。 */
export function resetAuthRedirectGateForTests(): void {
  authRedirectScheduled = false;
}

type AbortCode = "NETWORK_TIMEOUT" | "NETWORK_ABORTED" | "NETWORK_ERROR";
type AbortReason = "timeout" | "external";

/** 跨嵌套 AbortSignal 传播超时/取消原因（request 外层 → fetchWithAuth 内层） */
const abortReasonBySignal = new WeakMap<AbortSignal, AbortReason>();

export function toNetworkError(
  e: unknown,
  abortedByTimeout: boolean,
  abortedByExternal: boolean,
): ApiError {
  const isAbort =
    (e instanceof DOMException && e.name === "AbortError") ||
    (e instanceof Error && e.name === "AbortError");
  let code: AbortCode = "NETWORK_ERROR";
  if (isAbort) {
    code = abortedByExternal
      ? "NETWORK_ABORTED"
      : abortedByTimeout
        ? "NETWORK_TIMEOUT"
        : "NETWORK_ABORTED";
  }
  const err = new Error(code) as ApiError;
  err.status = 0;
  err.code = code;
  return err;
}

/**
 * 组合外部 AbortSignal 与可选超时，返回统一 signal 与 cleanup。
 * 超时在 cleanup 前一直有效，可覆盖 headers + body 整段操作。
 */
export function createRequestAbort(
  timeoutMs: number | null,
  externalSignal?: AbortSignal | null,
): {
  signal: AbortSignal;
  cleanup: () => void;
  wasAbortedByTimeout: () => boolean;
  wasAbortedByExternal: () => boolean;
} {
  const controller = new AbortController();
  let abortedByTimeout = false;
  let abortedByExternal = false;

  const markAndAbort = (reason: AbortReason) => {
    if (reason === "timeout") abortedByTimeout = true;
    else abortedByExternal = true;
    abortReasonBySignal.set(controller.signal, reason);
    controller.abort();
  };

  const onExternalAbort = () => {
    // 若外层 signal 本身因超时 abort，继承 timeout，避免被误标为用户取消
    const parentReason = externalSignal
      ? abortReasonBySignal.get(externalSignal)
      : undefined;
    markAndAbort(parentReason === "timeout" ? "timeout" : "external");
  };
  if (externalSignal) {
    if (externalSignal.aborted) {
      const parentReason = abortReasonBySignal.get(externalSignal);
      markAndAbort(parentReason === "timeout" ? "timeout" : "external");
    } else {
      externalSignal.addEventListener("abort", onExternalAbort, { once: true });
    }
  }
  const validTimeout =
    typeof timeoutMs === "number" && Number.isFinite(timeoutMs) && timeoutMs > 0
      ? Math.floor(timeoutMs)
      : null;
  const timeoutId =
    validTimeout === null
      ? null
      : setTimeout(() => {
          markAndAbort("timeout");
        }, validTimeout);

  const cleanup = () => {
    if (timeoutId !== null) clearTimeout(timeoutId);
    if (externalSignal) {
      externalSignal.removeEventListener("abort", onExternalAbort);
    }
  };

  return {
    signal: controller.signal,
    cleanup,
    wasAbortedByTimeout: () => abortedByTimeout,
    wasAbortedByExternal: () => abortedByExternal,
  };
}

/**
 * 把响应体接入同一套 abort 生命周期，返回可读取的等价 Response。
 *
 * cleanup 原先在 headers 到达时立即执行，会使超时定时器与外层 abort 监听在
 * body 读取前全部失效：读取期间既取消不了请求，逃逸出的 AbortError 也不再
 * 经过调用方的 normalizeNetworkError 归一化，整段墙钟超时因此形同虚设。
 * 这里把 cleanup 推迟到响应体读完（或被取消/出错），覆盖 headers + body 全程。
 */
function trackBodyAbortCleanup(res: Response, cleanup: () => void): Response {
  // Chromium 有时为 204 暴露响应体流，但 Response 构造器禁止给 204 传入正文。
  if (res.status === 204) {
    cleanup();
    return res;
  }
  const body = res.body;
  // 无响应体的请求没有读取阶段，立即收尾。
  if (!body) {
    cleanup();
    return res;
  }
  let finished = false;
  const finish = () => {
    if (finished) return;
    finished = true;
    cleanup();
  };
  // 用 TransformStream 透传以保留流式背压；flush 标记 body 正常读完。
  // 手动 pipeTo 而非 pipeThrough：后者不暴露 promise，源流出错时无法收尾
  // （部分运行时的 ReadableStream 也没有 closed 可供监听）。
  // pipeTo 的 promise 在正常结束、源流出错、下游取消时都会 settle，因此
  // 无论哪条路径 cleanup 都只执行一次。
  const transform = new TransformStream({
    flush: () => finish(),
  });
  void body.pipeTo(transform.writable).then(finish, finish);
  return new Response(transform.readable, {
    status: res.status,
    statusText: res.statusText,
    headers: res.headers,
  });
}

/**
 * 内部请求基元：鉴权 header、可选超时、abort 传播、!res.ok 错误解析与 401 跳转。
 * 成功时返回原始 Response，由调用方决定 JSON/Blob 解析方式。
 *
 * timeoutMs 语义（本函数内）：仅约束到 headers 到达；body 读取期间的取消由
 * 外层 abort 信号继续约束（见 trackBodyAbortCleanup），错误归一化由调用方负责。
 */
const PUBLIC_AUTH_PATHS = new Set([
  '/auth/login',
  '/auth/init',
  '/auth/status',
  '/auth/passkey/status',
  '/auth/passkey/options',
  '/auth/passkey/verify',
])

function resolveEffectiveToken(path: string, token?: string | null): string {
  // 显式传 null 表示跳过鉴权；显式传字符串优先使用（空串保持无鉴权语义）
  if (token === null) return ''
  if (typeof token === 'string') return token
  const pathname = path.split('?', 1)[0]
  if (PUBLIC_AUTH_PATHS.has(pathname)) return ''
  try {
    return getAuthToken()
  } catch {
    return ''
  }
}

export async function fetchWithAuth(
  path: string,
  headers: Record<string, string>,
  options: RequestInit,
  token?: string | null,
  timeoutMs: number | null = DEFAULT_TIMEOUT_MS,
): Promise<Response> {
  const requestHeaders: Record<string, string> = { ...headers }
  const effectiveToken = resolveEffectiveToken(path, token)
  if (effectiveToken) {
    requestHeaders["Authorization"] = `Bearer ${effectiveToken}`;
  } else if (token === null) {
    delete requestHeaders["Authorization"]
    delete requestHeaders["authorization"]
  }

  const abort = createRequestAbort(timeoutMs, options.signal ?? null);

  let res: Response;
  try {
    res = await fetch(`${API_BASE}${path}`, {
      ...options,
      headers: requestHeaders,
      cache: "no-store",
      signal: abort.signal,
    });
  } catch (e: unknown) {
    abort.cleanup();
    throw toNetworkError(
      e,
      abort.wasAbortedByTimeout(),
      abort.wasAbortedByExternal(),
    );
  }
  // headers 已到达：TTFB 阶段结束，cleanup 推迟到 body 读完再执行。
  // 原 body 已被管道锁定，后续一律读取包装后的等价 Response。
  res = trackBodyAbortCleanup(res, abort.cleanup);

  if (!res.ok) {
    let errorMessage = `Request failed (${res.status})`;
    let errorCode: string | undefined;
    let passkeyRejected = false;
    let responseText = "";
    try {
      responseText = (await res.text()).trim();
    } catch {
      // 响应状态已确定时，正文读取失败不应绕过统一错误封装。
    }
    if (responseText) {
      try {
        const errorData = JSON.parse(responseText);
        if (errorData && typeof errorData === "object") {
          const detail = errorData.detail;
          if (typeof detail === "string" && detail.trim()) {
            errorMessage = detail.trim();
            // 通行密钥复核和凭据验证失败也使用 401，用户可在当前会话重试。
            passkeyRejected = detail === "PASSKEY_INVALID" && /^\/user\/passkeys(?:[/?]|$)/.test(path);
          } else if (Array.isArray(detail)) {
            const msgs = (detail as FastApiValidationError[])
              .map((d) => {
                const loc = Array.isArray(d.loc) && d.loc.length > 0 ? String(d.loc[d.loc.length - 1]) : "";
                const prefix = loc ? (loc + ": ") : "";
                const msg = (d.msg || "").trim() || JSON.stringify(d);
                return prefix + msg;
              })
              .filter(Boolean);
            if (msgs.length) errorMessage = msgs.join("; ");
          } else if (detail && typeof detail === "object") {
            errorMessage = JSON.stringify(detail);
          } else if (
            typeof errorData.message === "string" &&
            errorData.message.trim()
          ) {
            errorMessage = errorData.message.trim();
          } else {
            errorMessage = JSON.stringify(errorData);
          }
          errorCode = errorData.code;
        } else if (errorData != null) {
          errorMessage = JSON.stringify(errorData);
        }
      } catch {
        errorMessage = responseText;
      }
    }

    if (res.status === 401 && effectiveToken && !passkeyRejected) {
      redirectToLoginIfTokenMatches(effectiveToken);
    }

    const err = new Error(errorMessage) as ApiError;
    err.status = res.status;
    if (errorCode) {
      err.code = errorCode;
    }
    throw err;
  }
  return res;
}

/**
 * 带整段墙钟超时的请求：headers + body 解析均在 timeoutMs 内。
 * 内部对 fetchWithAuth 关闭 TTFB 超时，改由外层 createRequestAbort 统一约束。
 */
async function requestWithTotalTimeout<T>(
  path: string,
  options: RequestInit,
  token: string | null | undefined,
  timeoutMs: number | null,
  parse: (res: Response) => Promise<T>,
  extraHeaders?: Record<string, string>,
): Promise<T> {
  const abort = createRequestAbort(timeoutMs, options.signal ?? null);
  const headers: Record<string, string> = {
    ...toRecord(options.headers),
    ...extraHeaders,
  };
  try {
    const res = await fetchWithAuth(
      path,
      headers,
      { ...options, signal: abort.signal },
      token,
      null,
    );
    return await parse(res);
  } catch (e: unknown) {
    // 外层总超时经 signal 传入 fetchWithAuth 时会被标成 NETWORK_ABORTED，
    // 这里按外层 flag 纠正为 TIMEOUT / ABORTED。
    if (abort.wasAbortedByTimeout()) {
      const err = new Error("NETWORK_TIMEOUT") as ApiError;
      err.status = 0;
      err.code = "NETWORK_TIMEOUT";
      throw err;
    }
    if (abort.wasAbortedByExternal()) {
      const err = new Error("NETWORK_ABORTED") as ApiError;
      err.status = 0;
      err.code = "NETWORK_ABORTED";
      throw err;
    }
    if (
      e &&
      typeof e === "object" &&
      "code" in e &&
      (e as ApiError).code &&
      String((e as ApiError).code).startsWith("NETWORK_")
    ) {
      throw e;
    }
    if (
      (e instanceof DOMException && e.name === "AbortError") ||
      (e instanceof Error && e.name === "AbortError")
    ) {
      throw toNetworkError(e, false, false);
    }
    throw e;
  } finally {
    abort.cleanup();
  }
}

export async function request<T>(
  path: string,
  options: RequestInit = {},
  token?: string | null,
  timeoutMs: number | null = DEFAULT_TIMEOUT_MS,
): Promise<T> {
  return requestWithTotalTimeout(
    path,
    options,
    token,
    timeoutMs,
    async (res) => {
      if (res.status === 204) return {} as T;
      return res.json() as Promise<T>;
    },
    { "Content-Type": "application/json" },
  );
}

/**
 * 下载二进制响应（如头像、CSV 导出）。
 * 超时覆盖发起到 blob() 完成。
 */
export async function requestBlob(
  path: string,
  options: RequestInit = {},
  token?: string | null,
  timeoutMs: number | null = DEFAULT_TIMEOUT_MS,
): Promise<Blob> {
  return requestWithTotalTimeout(
    path,
    options,
    token,
    timeoutMs,
    (res) => res.blob(),
  );
}

/**
 * 下载文本响应（如 JSON 导出、纯文本日志）。
 * 超时覆盖发起到 text() 完成。
 */
export async function requestText(
  path: string,
  options: RequestInit = {},
  token?: string | null,
  timeoutMs: number | null = DEFAULT_TIMEOUT_MS,
): Promise<string> {
  return requestWithTotalTimeout(
    path,
    options,
    token,
    timeoutMs,
    (res) => res.text(),
  );
}

/**
 * 提交 FormData 表单/文件上传（如 Session 导入、大附件等）。
 * 不主动设置 Content-Type，交由浏览器自动计算 multipart boundary。
 */
export async function requestFormData<T>(
  path: string,
  formData: FormData,
  token?: string | null,
  timeoutMs: number | null = LONG_TIMEOUT_MS,
  options: Omit<RequestInit, "body"> = {},
): Promise<T> {
  return requestWithTotalTimeout(
    path,
    {
      ...options,
      method: options.method || "POST",
      body: formData,
    },
    token,
    timeoutMs,
    async (res) => {
      if (res.status === 204) return {} as T;
      return res.json() as Promise<T>;
    },
  );
}
