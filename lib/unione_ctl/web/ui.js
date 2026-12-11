/* 通用界面件：转义、toast、对话框、统一复制、可用状态标记、时间与数字格式化。
 * */
import { ApiError } from "./api.js";
import { t } from "./i18n.js";

export const $ = (s, r = document) => r.querySelector(s);
export const $$ = (s, r = document) => [...r.querySelectorAll(s)];
/** HTML 转义（所有来自接口或用户输入的文本进入模板前都必须经过）。 */
export const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

export const NAMES = ["unione", "unione-max", "unione-mid", "unione-min"];
// 三种具体协议；旧值 openai 视同 Chat
export const PROTO = { anthropic: "Anthropic", "openai-chat": "OpenAI Chat Completions", "openai-responses": "OpenAI Responses", openai: "OpenAI Chat Completions" };
/**
 * 两列协议展示（Anthropic / OpenAI）：支持显示对勾并在悬停给出地址；不支持显示 —；未检测显示 ?（悬停“尚未检测”）。
 * OpenAI 列额外标出 Chat Completions 与 Responses 各自是否可用。所有来自接口的文本一律经 esc 转义。
 * @param {object|undefined} protocols 接口返回的 protocols（{anthropic:{supported,base_url}, openai:{supported,base_url,chat,responses}}）
 * @param {string} current 供应商当前选定的转发协议（用于标出“使用中”的一列；转发路径不受本展示影响）
 * @param {boolean} head 是否在每列上方带列头（模型页与路由页都由独立表头承担，一般传 false）
 * @param {boolean} [inferred] 协议并非该模型自己探测所得而是按供应商推断：加弱化样式，悬停提示“按供应商推断”
 * @returns {string} HTML
 */
export function protoColsHtml(protocols, current, head, inferred = false) {
  const pr = protocols || {}, a = pr.anthropic || {}, o = pr.openai || {};
  const inUse = current === "anthropic" ? "anthropic" : "openai";
  const mark = (v, addr) => (v === true ? `<span class="pk y" title="${esc(t("proto.yes", { addr: addr || "" }))}">✓</span>`
    : v === false ? `<span class="pk n" title="${esc(t("proto.no"))}">—</span>` : `<span class="pk u" title="${esc(t("proto.unchecked"))}">?</span>`);
  const sub = (label, v, addr) => `<i class="c ${v === true ? "y" : v === false ? "n" : "u"}" title="${esc(v === true ? t("proto.sub_yes", { label, addr: addr || "" }) : v === false ? t("proto.sub_no", { label }) : t("proto.sub_unchecked", { label }))}">${esc(label)} ${v === true ? "✓" : v === false ? "—" : "?"}</i>`;
  const cell = (key, title, body) => `<span class="pc ${inUse === key ? "cur" : ""}"${inUse === key ? ` title="${esc(t("proto.current"))}"` : ""}>${head ? `<b class="pch">${title}</b>` : ""}<span class="pb">${body}</span></span>`;
  return `<span class="pcs${inferred ? " inf" : ""}"${inferred ? ` title="${esc(t("proto.inferred"))}"` : ""}>${cell("anthropic", "Anthropic", mark(a.supported, a.base_url))}${cell("openai", "OpenAI",
    mark(o.supported, o.base_url) + (o.supported === true ? sub("Chat", o.chat, o.base_url) + sub("Responses", o.responses, o.base_url) : ""))}</span>`;
}

/** 内联 SVG 图标（16px，描边随 currentColor，深浅色都清晰）。键为动作语义。 */
const ICONS = {
  test: '<path d="M13 2 4 14h7l-1 8 9-12h-7z"/>',
  edit: '<path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4z"/>',
  pause: '<circle cx="12" cy="12" r="9"/><path d="M10 9v6M14 9v6"/>',
  play: '<circle cx="12" cy="12" r="9"/><path d="m10 8.5 6 3.5-6 3.5z"/>',
  del: '<path d="M3 6h18"/><path d="M8 6V4h8v2"/><path d="M6 6l1 14h10l1-14"/><path d="M10 10v6M14 10v6"/>',
  pin: '<path d="M5 3h14"/><path d="m12 21V8"/><path d="m6 14 6-6 6 6"/>',
  measure: '<path d="M3 17 17 3l4 4L7 21z"/><path d="m7 13 2 2M10 10l2 2M13 7l2 2"/>',   // 深度测量（尺子）
  rm: '<circle cx="12" cy="12" r="9"/><path d="M8 12h8"/>',
};
/**
 * 图标按钮（可键盘操作；中文提示同时写 title 与 aria-label）。
 * @param {string} icon ICONS 的键
 * @param {string} label 中文提示（经 esc 转义）
 * @param {string} act data-act 动作名
 * @param {Object<string,string>} [data] 额外 data-* 属性（值经 esc 转义）
 * @param {{cls?:string, disabled?:boolean}} [o] cls 追加样式类（如 dan 红色、busy 忙碌）
 * @returns {string} HTML
 */
export function iconBtn(icon, label, act, data = {}, o = {}) {
  const ds = Object.entries(data).map(([k, v]) => ` data-${k}="${esc(v)}"`).join("");
  return `<button class="ib ${o.cls || ""}" data-act="${esc(act)}"${ds} title="${esc(label)}" aria-label="${esc(label)}"${o.disabled ? " disabled" : ""}><svg viewBox="0 0 24 24" aria-hidden="true">${ICONS[icon] || ""}</svg></button>`;
}

/** 日志“协议类型”：调用方所用的入口协议。 */
export const LOG_PROTO = { anthropic: "Anthropic", openai_chat: "OpenAI", openai_responses: "Responses" };
export const HEALTH = { available: ["ok", t("health.available")], unavailable: ["err", t("health.unavailable")], unknown: ["unk", t("health.unknown")] };

/** 上下文上限显示：>=1,000,000 显示 1M，否则 K，没有显示 —。 */
export const fmtCtx = (n) => (n ? (n >= 1e6 ? Math.round(n / 1e5) / 10 + "M" : Math.round(n / 1000) + "K") : "—");
/** UTC ISO 时间 → 本地 HH:MM（模型页原因附时间）。 */
export const hhmm = (iso) => { const d = new Date(iso); return isNaN(d) ? "" : d.toTimeString().slice(0, 5); };
const p2 = (n) => String(n).padStart(2, "0");
/** UTC ISO 时间 → 本地 MM-DD HH:MM:SS（日志调用时间）。 */
export const fmtTs = (iso) => { const d = new Date(iso); return isNaN(d) ? "" : `${p2(d.getMonth() + 1)}-${p2(d.getDate())} ${p2(d.getHours())}:${p2(d.getMinutes())}:${p2(d.getSeconds())}`; };

/**
 * 可用状态标记（全局唯一一份：点 + 文字，不只靠颜色）。
 * @param {{state:string, reason?:string, since?:string, detail?:string}} health 接口返回的 health 对象（detail：供应商报错摘要，悬停可见；
 *   一律经 esc 转义后进 title 属性）
 * @param {string|null} jumpId 非空且状态为不可用时渲染为可点击按钮，点击跳到模型页对应大模型（概览、路由页）
 */
export function markHtml(health, jumpId) {
  const [cls, text] = HEALTH[health.state] || HEALTH.unknown;
  const base = health.reason ? health.reason + (health.since ? " " + hhmm(health.since) : "") : "";
  const tip = esc(health.detail ? (base ? base + "\n" : "") + health.detail : base);
  if (jumpId && cls === "err") {
    return `<button class="st err" data-act="gomodel" data-v="${esc(jumpId)}" title="${tip}"><i class="dot err"></i>${text}</button>`;
  }
  return `<span class="st ${cls}"${tip ? ` title="${tip}"` : ""}><i class="dot ${cls}"></i>${text}</span>`;
}

/** 保存成功提示：约 2 秒，唯一的 toast 出口（复制不使用）。 */
export function toast(text, ms = 2200) {   // ms：显示时长（毫秒）；长文案（如导入结果）可传更长，
  const e = $("#toast");
  e.textContent = text; e.hidden = false;
  clearTimeout(toast.h);
  toast.h = setTimeout(() => (e.hidden = true), ms);
}

/**
 * 统一复制：写剪贴板，复制按钮变为蓝色粗体“已复制”约 2 秒，不弹任何消息。
 * 兼容 WKWebView/Safari：优先用 ClipboardItem 接收 Promise，使“先异步取原文再复制”不丢用户手势；
 * 不支持则退回 writeText，再退回 execCommand。仅在写入成功时反馈。
 * @param {Element|null} el 被复制内容的元素
 * @param {string|Promise<string>} text 文本或解析为文本的 Promise
 * @returns {Promise<boolean>} 是否复制成功
 * @throws {ApiError} text 为取原文 Promise 且被拒绝（如 503 网关未就绪）时原样抛出，由调用方经 withBusy 反馈
 */
export async function copyText(el, text) {
  let ok = false;
  try {
    if (window.ClipboardItem && navigator.clipboard && navigator.clipboard.write) {
      const blob = Promise.resolve(text).then((t) => new Blob([t], { type: "text/plain" }));
      await navigator.clipboard.write([new ClipboardItem({ "text/plain": blob })]);
      ok = true;
    }
  } catch (e) { ok = false; }
  if (!ok) {
    const t = await text;
    try { await navigator.clipboard.writeText(t); ok = true; } catch (e) { ok = legacyCopy(t); }
  }
  if (ok && el) {
    // 复制反馈改为蓝色粗体“已复制”约 2 秒（不再变绿）。
    // 按钮：文字换成“已复制”并锁定原宽度避免抖动；非按钮元素只加样式。
    if (el.tagName === "BUTTON") {
      if (el._ct === undefined || el._ct === null) { el._orig = el.textContent; el.style.minWidth = el.offsetWidth + "px"; }
      el.textContent = t("copied");
    }
    el.classList.add("copied");
    clearTimeout(el._ct);
    el._ct = setTimeout(() => {
      el.classList.remove("copied");
      if (el._orig !== undefined) { el.textContent = el._orig; el.style.minWidth = ""; el._orig = undefined; }
      el._ct = null;
    }, 2000);
  }
  return ok;
}
/** 老式复制兜底（临时 textarea，用后即删）。 */
function legacyCopy(t) {
  const ta = document.createElement("textarea");
  ta.value = t; ta.style.cssText = "position:fixed;left:-9999px;top:0";
  document.body.appendChild(ta); ta.select();
  let ok = false;
  try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
  ta.remove();
  return ok;
}

/**
 * 通用对话框（原生 <dialog>，Esc 关闭，默认焦点在“取消”，错误显示在对话框内）。
 * @param {{title:string, body?:string, okText:string, danger?:boolean, onOpen?:Function,
 *          onSubmit:(fd:FormData)=>Promise<string|void>}} o
 *   onSubmit 返回字符串或抛 ApiError 表示错误（显示在对话框内，不关闭）；正常返回则关闭。
 */
export function openDlg(o) {
  const d = $("#dlg");
  d.innerHTML = `<form><h3>${esc(o.title)}</h3>${o.body || ""}<div class="err-t dlg-err" id="dlgerr" role="alert"></div>
    <div class="btns"><button type="button" class="btn" id="dlgcancel" autofocus>${esc(t("cancel"))}</button>
    <button type="submit" class="btn ${o.danger ? "dan fill" : "pri"}" id="dlgok">${esc(o.okText)}</button></div></form>`;
  $("#dlgcancel").onclick = () => d.close();
  const form = $("form", d);
  form.onsubmit = async (e) => {
    e.preventDefault();
    const ok = $("#dlgok"), err = $("#dlgerr");
    ok.disabled = true; ok.classList.add("busy"); err.textContent = "";
    $$("[aria-invalid]", d).forEach((x) => x.removeAttribute("aria-invalid"));
    try {
      const r = await o.onSubmit(new FormData(form));
      if (typeof r === "string" && r) { err.textContent = r; return; }
      d.close();
    } catch (ex) {
      err.textContent = ex instanceof ApiError ? ex.message : t("op_failed");
      if (ex instanceof ApiError && ex.field) { const f = form.elements[ex.field]; if (f) f.setAttribute("aria-invalid", "true"); }
    } finally { ok.disabled = false; ok.classList.remove("busy"); }
  };
  if (o.onOpen) o.onOpen(d);
  if (!d.open) d.showModal();
  return d;
}
export const closeDlg = () => { const d = $("#dlg"); if (d.open) d.close(); };

/** 危险操作二次确认（默认焦点在“取消”）。 */
export function confirmDlg(title, okText, onOk, body = "", danger = true) {
  openDlg({ title, body, okText, danger, onSubmit: async () => { await onOk(); } });
}

/**
 * 给按钮套上忙碌态后执行异步动作；ApiError 以 toast 显示服务端原因（写操作反馈）。
 * @returns {Promise<boolean>} 是否成功
 */
export async function withBusy(btn, fn) {
  if (btn) { btn.disabled = true; btn.classList.add("busy"); }
  try { await fn(); return true; }
  catch (e) { if (e instanceof ApiError) { if (e.status !== 0) toast(e.message); } else throw e; return false; }
  finally { if (btn && btn.isConnected) { btn.disabled = false; btn.classList.remove("busy"); } }
}
