/* 日志页（独立菜单项）：七列表格，最新在最下；停在底部时自动滚底；每 3 秒按游标增量拉取。
 * （日志从服务页剥离为独立页）；承接 （最新在下、按需滚底）。
 * 接口：日志首页、日志新行（每 3 秒游标轮询）。 */
import { get } from "../api.js";
import { esc, LOG_PROTO, fmtTs, $ } from "../ui.js";
import { t } from "../i18n.js";

let logs = [];            // 日志项，新到旧（最新在前）
let cursor = null;        //  after 游标
let atBottom = true;      // 日志框是否停在底部（用户上滚后为 false，新日志到达不强制拉回）
let lastTop = 0;          // 重绘前的日志框滚动位置（用户上滚时重绘后还原）
let gen = 0;              // 页面代：离开页面递增，在途请求的旧结果丢弃（的 gen 模式）

/** 读取日志首页（进入页面及状态变化时）。 */
export async function load() {
  const g = gen;
  const page = await get("/api/logs", { limit: 100 });
  const c = page.items.length ? page.items[0].id : (await get("/api/logs/new")).next_after;
  if (g !== gen) return;
  logs = page.items; cursor = c;
}

/** 离开页面：丢弃内存日志，使在途的增量请求结果作废。 */
export function leave() { gen++; logs = []; cursor = null; atBottom = true; lastTop = 0; }

const tok = (n) => (n == null ? "-" : Number(n).toLocaleString("en-US"));
const secs = (ms) => (ms == null ? "-" : (ms / 1000).toFixed(1) + "s");

/** 重绘前记录日志框滚动状态：距底部 8px 内视为“在底部”。 */
function snapScroll() {
  const lb = $("#logwrap .logbox");
  if (!lb) return;
  atBottom = lb.scrollHeight - lb.scrollTop - lb.clientHeight < 8;
  lastTop = lb.scrollTop;
}

/** 重绘后恢复日志框滚动：原本在底部（含首次进入）则滚到底，否则还原上滚位置。 */
function applyScroll() {
  const lb = $("#logwrap .logbox");
  if (lb) lb.scrollTop = atBottom ? lb.scrollHeight : lastTop;
}

/** 渲染后处理（app.js 调用）：日志滚动。 */
export function after() { applyScroll(); }

/** 日志表格（旧在上、最新在最下；内部 logs 仍是新到旧，渲染时反转，不改接口顺序）。七列：调用时间、大模型服务、大模型名称、协议类型、收发 Token、耗时、结果。 */
function logTable() {
  if (!logs.length) return `<div class="empty">${esc(t("logs.empty"))}</div>`;
  const rows = logs.slice().reverse().map((l) => `<tr class="${l.ok ? "" : "fail"}"><td class="m">${esc(fmtTs(l.ts))}</td><td class="m">${esc(l.service || "-")}</td><td class="m">${l.model ? esc(l.model.name) : "-"}</td>
    <td>${esc(LOG_PROTO[l.protocol] || l.protocol || "-")}</td><td class="n">${tok(l.tokens_in)} / ${tok(l.tokens_out)}</td><td class="n">${secs(l.ms)}</td>
    <td><span class="st ${l.ok ? "ok" : "err"}"><i class="dot ${l.ok ? "ok" : "err"}"></i>${esc(l.ok ? t("logs.ok") : t("logs.fail"))}</span></td></tr>`).join("");
  return `<div class="tbl-wrap logbox"><table class="log"><thead><tr><th>${esc(t("logs.h_time"))}</th><th>${esc(t("logs.h_service"))}</th><th>${esc(t("logs.h_model"))}</th><th>${esc(t("logs.h_proto"))}</th><th>${esc(t("logs.h_tokens"))}</th><th>${esc(t("logs.h_ms"))}</th><th>${esc(t("logs.h_result"))}</th></tr></thead><tbody>${rows}</tbody></table></div>`;
}

/** 返回日志页内容 HTML（沿用分组卡片：标题 + 圆角卡片）。 */
export function view() {
  snapScroll();
  return `<div class="acc"><section class="grp"><h3 class="grp-title">${esc(t("logs.title"))}</h3><div class="grp-card" id="logwrap">${logTable()}</div></section></div>`;
}

/** 无状态变化的轮询周期：只拉日志新行并就地追加（不重绘整页）。 */
export async function tick() {
  if (!cursor) return;
  const g = gen;
  let r;
  try { r = await get("/api/logs/new", { after: cursor, limit: 200 }); } catch (e) { return; }
  if (g !== gen) return;   // 请求在途期间已离开本页
  cursor = r.next_after;
  if (!r.items.length) return;
  logs = r.items.slice().reverse().concat(logs).slice(0, 300);
  const w = $("#logwrap");
  if (w) { snapScroll(); w.innerHTML = logTable(); applyScroll(); }
}
