import { t, lang } from "./i18n.js";

/* API 层：fetch 封装，统一处理 401/403/409/422/503 与超时。
 * 同源调用控制服务 /api/*，会话 Cookie 由浏览器自动携带，页面代码不接触会话令牌。 */

/** 接口错误：携带 HTTP 状态、短码与服务端已脱敏的中文原因。 */
export class ApiError extends Error {
  /**
   * @param {number} status HTTP 状态码（0 表示网络层失败，即控制服务断开）
   * @param {string} code 短码，如 invalid / conflict / docker_down
   * @param {string} message 中文原因（服务端已脱敏，直接展示）
   * @param {string|undefined} field 出错字段名
   */
  constructor(status, code, message, field) {
    super(message);
    this.status = status;
    this.code = code;
    this.field = field;
  }
}

/** 会话内共享的版本号：rev 用作写请求的 expected_revision；writeSeq 用于丢弃写之前发出的过期轮询结果。 */
export const session = { rev: null, writeSeq: 0 };

/** 事件出口：app.js 订阅，用于“控制服务已断开”与“会话已失效”覆盖层。 */
export const bus = new EventTarget();

/**
 * 发起请求并解析 JSON。
 * @param {string} method HTTP 方法
 * @param {string} path 以 /api/ 开头的路径
 * @param {{body?: object, query?: object, rev?: boolean, timeout?: number}} [opt]
 *   rev：写操作是否携带 expected_revision（/服务动作不使用）；timeout：毫秒。
 * @returns {Promise<any>} 响应体（空体返回 null）
 * @throws {ApiError} 业务错误或网络失败
 */
export async function call(method, path, opt = {}) {
  const query = new URLSearchParams(opt.query || {});
  const write = method !== "GET";
  if (write && opt.rev !== false && session.rev != null) query.set("expected_revision", String(session.rev));
  const url = path + (query.toString() ? "?" + query : "");
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), opt.timeout || 30000);
  if (write) session.writeSeq++;
  let res;
  try {
    res = await fetch(url, {
      method,
      headers: opt.body ? { "Content-Type": "application/json", "Accept-Language": lang } : { "Accept-Language": lang },   // 后端按它决定返回文案的语言
      body: opt.body ? JSON.stringify(opt.body) : undefined,
      cache: "no-store",
      signal: ctrl.signal,
    });
  } catch (e) {
    bus.dispatchEvent(new Event("down"));
    throw new ApiError(0, "down", t("api.down"));
  } finally {
    clearTimeout(timer);
  }
  bus.dispatchEvent(new Event("up"));
  let data = null;
  const text = await res.text();
  if (text) { try { data = JSON.parse(text); } catch (e) { data = null; } }
  if (!res.ok) {
    const err = (data && data.error) || {};
    if (res.status === 401) bus.dispatchEvent(new Event("expired"));
    throw new ApiError(res.status, err.code || "error", err.message || t("api.failed", { status: res.status }), err.field);
  }
  if (write && data && Number.isInteger(data.revision)) { session.rev = data.revision; }
  if (write) session.writeSeq++;
  return data;
}

export const get = (path, query) => call("GET", path, { query });
export const post = (path, body, opt = {}) => call("POST", path, { body, ...opt });
export const put = (path, body, opt = {}) => call("PUT", path, { body, ...opt });
export const del = (path, opt = {}) => call("DELETE", path, opt);
