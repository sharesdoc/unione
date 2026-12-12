/* （路径可勾选启用、添加即扫描、扫描不弹框、动态日志与一行总结）。
 * P-02 模型：自动扫描卡 → 供应商卡片（名下大模型行带可用状态）→ 添加供应商；按协议给大模型参数字段。
 * 页面不放说明文字。
 * 模型行与供应商卡头各有“测试”按钮（后台任务，POST 触发、GET /api/tests/status 轮询）；测试中卡头显示光波动画与“正在测试...”；模型行显示“最大输出”。
 * 接口：扫描（后台任务，进度走 GET /api/scan/status）、供应商树、显示密钥原文、供应商增删改、
 *       POST /api/models/{id}/test、POST /api/providers/{id}/test、GET /api/tests/status（测试）、
 *       大模型增删改、确认、红色标记跳转（经 app.js）。
 * 模型行“深度测量”图标（仅最大输出未知且可用时可点）→ 确认框（估算 token/耗时/费用）→ 行下进度条（每秒刷新）与取消；POST /api/models/{id}/measure、GET /api/measure/status、POST /api/measure/cancel。
 * 供应商卡只显示名称与地址（不再显示密钥，密钥只在编辑弹框输入）；名下大模型为表格，协议按模型分列，操作为图标按钮。 */
import { get, put, post, del, ApiError } from "../api.js";
import { esc, PROTO, protoColsHtml, iconBtn, markHtml, fmtCtx, hhmm, toast, openDlg, confirmDlg, withBusy, $, $$ } from "../ui.js";
import { shell } from "../shell.js";
import { t } from "../i18n.js";

let providers = [];       // 
let scan = null;          // 
let scanning = false;     // 扫描进行中（扫描卡按钮显示“扫描中…”）
let focusId = null;       // 从概览/路由页红色标记跳转来的大模型 id（渲染后定位高亮约 2 秒）
let newPath = "";         // 扫描卡“新增路径”输入框草稿
// 扫描日志状态放在模块变量里，页面每 3 秒整体重绘也不会丢（展开/收起同理）
let scanJob = null;       // 当前/最近一次扫描任务 id（服务端给出）
let scanSince = 0;        // 已取走的事件条数（增量轮询的偏移）
let scanEvents = [];      // 已收到的扫描事件（按顺序）
let scanSummary = null;   // 完成后的统计 {dirs, files, providers, models}
let scanError = null;     // 失败原因文字
let logOpen = false;      // 日志详情是否展开（扫描中固定展开，完成后默认收起）
let scanTimer = null;     // 轮询定时器（约 300 毫秒）
// 测试进度同样放在模块变量里，页面每 3 秒整体重绘也不会丢状态或打断动画
let testModels = new Set();   // 测试中的大模型 id（服务端给出）
let testProvs = new Set();    // 有测试进行的供应商 id（卡头显示动画）
let testWatch = new Set();    // 本页面发起、尚未收到结果摘要的任务 id（完成时提示一次）
let testTimer = null;         // 轮询定时器（约 500 毫秒）
// 页面“代”计数与在途保护。
// 根因（5-Why）：离开页面时 leave() 只清定时器，但此刻可能有一个轮询请求在途 → 响应回来后回调仍认为“在模型页”，
// 又重建 300/500ms 定时器 → paintLog 找不到 #scanlog 就 shell.repaint()，每 300ms 重绘别的页面（丢输入/焦点）。
// 修复：leave() 递增 gen，所有异步回调在 await 之后核对 gen，不一致即丢弃；pollScan/pollTest 各加在途保护，避免重叠请求。
// 深度测量状态同样放在模块变量里（整页每 3 秒重绘不丢），每秒轮询一次
let meas = null;              // 最近一次 GET /api/measure/status 的结果（running/done）
let measNote = null;          // 结束后留在模型行下的结果提示 {mid, text, bad}（下次测量开始或离开本页清除）
let measTimer = null;         // 轮询定时器（约 1 秒）
let measFlight = -1;          // 测量状态请求在途时记下发起时的 gen
let gen = 0;                  // 页面代：每次 leave() 加 1，旧代的异步结果一律丢弃
let alive = false;            // 当前是否在模型页（load 置 true，leave 置 false）
let scanFlight = -1;          // 扫描状态请求在途时记下发起时的 gen（-1 表示无在途）
let testFlight = -1;          // 测试状态请求在途时记下发起时的 gen

/** 读取供应商树与扫描路径/最近一次扫描结果。 */
export async function load() {
  const g = gen;
  alive = true;
  const [p, s] = await Promise.all([get("/api/providers"), get("/api/scan/paths")]);
  if (g !== gen) return;   // 读取期间已离开本页：不再接轮询（回来时 load 会重新接上）
  providers = p.providers; scan = s;
  if (!scanTimer) await pollScan();   // 刷新页面/重新进入时接上进行中或刚结束的任务
  if (!testTimer) await pollTest();   // 同理接上进行中的测试
  if (!measTimer) await pollMeasure();   // 接上进行中的深度测量
}
/** 离开页面：停止扫描轮询（回来时 load 会重新接上）。 */
export function leave() { gen++; alive = false; stopPoll(); stopTestPoll(); stopMeasPoll(); measNote = null; maxEdit = null; }   //
/** 由壳层在跳转前调用：记录要定位的大模型。 */
export function focusModel(id) { focusId = id; }

const param = (m, k) => (m.params ? m.params[k] : null);
/** 最大输出显示：有值显示 K/M 缩写，为空显示“未知”（测试时会自动测出并填入）。 */
const fmtMax = (n) => (n ? fmtCtx(n) : t("m.unknown"));

// ------------------------------------------------------------------ 最大输出就地编辑
/** 数值来源键 -> 页面文字（来源键由后端 max_output_source 给出；没有记录显示“来源未记录”）。 */
const SRC_TXT = { upstream: t("m.src_upstream"), litellm: t("m.src_litellm"), "models.dev": t("m.src_modelsdev"), openrouter: t("m.src_openrouter"), manual: t("m.src_manual"), measure: t("m.src_measure") };
let maxEdit = null;   // 正在就地输入的单元格草稿 {mid, text, err, saving}；放模块变量里，3 秒刷新/整页重绘后由 after() 恢复输入框与焦点
/** 最大输出单元格：可点击进入输入模式；悬停给精确值与来源。编辑中的行显示输入框。 */
function maxCell(m) {
  const n = param(m, "max_output_tokens");
  if (maxEdit && maxEdit.mid === m.id) {
    return `<span class="num maxc editing"><input id="maxinp" class="maxinp ${maxEdit.err ? "bad" : ""}" type="text" inputmode="numeric" autocomplete="off" aria-label="${esc(t("m.max_aria"))}" placeholder="tokens" value="${esc(maxEdit.text)}">${maxEdit.err ? `<span class="maxerr" role="alert">${esc(maxEdit.err)}</span>` : ""}</span>`;
  }
  const tip = n ? t("m.max_tip", { n: n.toLocaleString("en-US"), src: SRC_TXT[m.max_output_source] || t("m.src_none") }) : t("m.max_tip_unknown");
  return `<span class="num maxc ${n ? "" : "unk"}" data-act="max-edit" data-v="${esc(m.id)}" role="button" tabindex="0" title="${esc(tip)}">${fmtMax(n)}</span>`;
}
/** 页面刷新钩子：有未保存的输入草稿时，app.js 暂缓每 3 秒的轮询刷新。 */
export function hold() { return maxEdit !== null; }
/** 进入输入模式：已有值时带入原值并全选。 */
function startMaxEdit(mid) {
  if (maxEdit && maxEdit.mid === mid) return;
  const [, m] = findModel(mid);
  if (!m) return;
  const n = param(m, "max_output_tokens");
  maxEdit = { mid, text: n ? String(n) : "", orig: n ? String(n) : "", err: "", saving: false, sel: "all" };
  shell.repaint();
}
/** 取消输入模式（不保存）。 */
function cancelMaxEdit() { if (maxEdit && !maxEdit.saving) { maxEdit = null; shell.repaint(); } }
/** 回车：校验为正整数后经模型编辑接口保存（params.max_output_tokens）；非法/被服务端拒绝时在单元格内提示并保持输入。 */
async function saveMaxEdit() {
  const ed = maxEdit;
  if (!ed || ed.saving) return;
  const text = ed.text.trim();
  if (!/^[0-9]+$/.test(text) || !(Number(text) >= 1) || !Number.isSafeInteger(Number(text))) { ed.err = t("m.err_posint"); shell.repaint(); return; }
  ed.saving = true;
  const g = gen;
  try {
    await put(`/api/models/${encodeURIComponent(ed.mid)}`, { params: { max_output_tokens: Number(text) } });
  } catch (e) {
    ed.saving = false;
    if (e instanceof ApiError) { if (e.status && maxEdit === ed && g === gen) { ed.err = e.message; shell.repaint(); } return; }
    throw e;
  }
  if (maxEdit === ed) maxEdit = null;
  toast(t("m.max_saved"));
  if (g === gen) await shell.reload();
}

const isOff = (p) => (scan.disabled_paths || []).includes(p);
/** 一行扫描路径：勾选框“启用”+ 路径 + 删除（默认工具配置条目不可删，只能取消勾选）。 */
function pathRow(p, label, canDel, idx) {
  return `<div class="prow"><label class="chk"><input type="checkbox" data-path="${esc(p)}" ${isOff(p) ? "" : "checked"} aria-label="${esc(t("m.path_enable_aria", { path: p }))}"> ${esc(t("m.path_enable"))}</label><span class="mono">${esc(p)}</span>${label ? `<span class="tag">${esc(label)}</span>` : ""}${canDel ? `<button class="btn sm dan" data-act="path-del" data-v="${idx}" ${scan.paths.length < 2 ? "disabled" : ""}>${esc(t("delete"))}</button>` : ""}</div>`;
}
const SUMMARY = (s) => t("m.scan_summary", { dirs: s.dirs, files: s.files, providers: s.providers, models: s.models });
const KIND_TXT = { parsed: t("m.k_parsed"), skipped: t("m.k_skipped"), read: t("m.k_read") };
/** 事件 -> 一行日志（按 目录→文件→供应商→大模型 缩进；事件本身不含密钥）。 */
function logLine(e) {
  const lv = { dir: 0, file: 1, note: 2, provider: 2, model: 3 }[e.kind] ?? 0;
  const txt = e.kind === "dir" ? t(e.exists ? "m.log_dir" : "m.log_dir_missing", { path: e.path, files: e.files })
    : e.kind === "file" ? t("m.log_file", { path: e.path, status: KIND_TXT[e.status] || e.status })
    : e.kind === "note" ? t("m.log_note", { text: e.text })
    : e.kind === "provider" ? t("m.log_provider", { name: e.name }) : t("m.log_model", { name: e.name });
  return `<div class="lv${lv}">${esc(txt)}</div>`;
}
const logHtml = () => (scanEvents.length ? scanEvents.map(logLine).join("") : `<div class="lv0">${esc(t("m.scanning_log"))}</div>`);
/** 日志区：扫描中逐行展示；完成后收起成一行总结，点击展开/收起详情。 */
function scanLog() {
  if (scanning) return `<div class="sk-list scanlog" id="scanlog">${logHtml()}</div>`;
  const last = scan.last_report && scan.last_report.stats;
  const sum = scanSummary || (scanJob === null && last) || null;   // 没有本次会话的任务时，退回上次扫描的统计（仅一行，无明细）
  if (!sum && !scanError) return "";
  const has = scanEvents.length > 0;
  const head = scanError ? t("m.scan_failed", { msg: scanError }) : SUMMARY(sum);
  return `<div class="sk-list"><div class="${scanError ? "bad " : ""}${has ? "sum" : ""}" ${has ? 'data-act="scan-log" role="button" tabindex="0"' : ""}>${has ? (logOpen ? "▾ " : "▸ ") : ""}${esc(head)}</div>${has && logOpen ? `<div class="scanlog" id="scanlog">${logHtml()}</div>` : ""}</div>`;
}
/** 就地刷新日志区（不重绘整页，避免打断输入框焦点）；原本在底部则跟随滚动。 */
function paintLog() {
  const el = $("#scanlog");
  if (!el) { if (alive) shell.repaint(); return; }   // 不在模型页绝不整页重绘
  const stick = el.scrollTop + el.clientHeight >= el.scrollHeight - 8;
  el.innerHTML = logHtml();
  if (stick) el.scrollTop = el.scrollHeight;
}

function scanCard() {
  const tools = scan.tool_paths || [];
  return `<div class="card"><div class="card-h"><span class="t">${esc(t("m.autoscan"))}</span><span class="grow"></span><button class="btn pri ${scanning ? "busy" : ""}" data-act="scan" ${scanning ? "disabled" : ""}>${esc(scanning ? t("m.scanning") : t("m.scan"))}</button><button class="btn" data-act="export-models" title="${esc(t("m.export_tip"))}">${esc(t("m.export"))}</button><button class="btn" data-act="import-models" title="${esc(t("m.import_tip"))}">${esc(t("m.import"))}</button></div>
    <div class="paths">${scan.paths.map((p, i) => pathRow(p, "", true, i)).join("")}${tools.map((tp) => pathRow(tp.path, t("m.default_cfg", { label: tp.label }), false, 0)).join("")}
      <div class="prow"><input class="w mono" type="text" id="newpath" value="${esc(newPath)}" placeholder="${esc(t("m.newpath_ph"))}" aria-label="${esc(t("m.newpath_aria"))}" autocomplete="off"><button class="btn sm" data-act="path-add">${esc(t("add"))}</button></div></div>${scanLog()}</div>`;
}

/** 模型表列头（与 .mod-row 同一栅格，参照路由页 .rhd）。 */
const MOD_HEAD = `<div class="mod-row mod-hd"><span>${esc(t("m.h_model"))}</span><span class="pr"><span class="pcs"><span class="pc"><b class="pch">Anthropic</b></span><span class="pc"><b class="pch">OpenAI</b></span></span></span><span>${esc(t("m.h_status"))}</span><span class="num">${esc(t("m.h_context"))}</span><span class="num">${esc(t("m.h_maxout"))}</span><span></span></div>`;

/** 停用标记。被健康探测自动停用的项显示“已自动停用：原因”并提示可手动重新启用；普通停用仍为“已停用”。 */
function offBadge(item) {
  if (item.enabled) return "";
  const a = item.auto_disabled;
  if (!a) return `<span class="badge">${esc(t("m.disabled"))}</span>`;
  const why = t(a.reason === "model_missing" ? "m.ad_model" : "m.ad_auth");
  return `<span class="badge warn" title="${esc(t("m.ad_hint"))}">${esc(t("m.ad_prefix", { why }))}</span>`;
}

/**
 * 一行大模型。协议优先用模型自己的 protocols；缺失或 protocols_source 为 provider 时用供应商级兜底并标“按供应商推断”。
 * 状态悬停（markHtml 的 title）给出原因与供应商报错 detail。
 */
function modelRow(m, p) {
  const h = m.health || { state: "unknown" };
  const own = m.protocols && m.protocols_source !== "provider";
  const testing = testModels.has(m.id);
  const measuring = meas && meas.state === "running";
  const mv = measureBtn(m, measuring);
  return `<div class="mod-row ${m.enabled ? "" : "off"} ${focusId === m.id ? "flash" : ""}" data-mid="${esc(m.id)}"><span class="nm" title="${esc(m.name)}"><span class="nmt">${esc(m.name)}</span>${offBadge(m)}</span>
    <span class="pr">${protoColsHtml(m.protocols || p.protocols, p.protocol, false, !own)}</span><span class="stc">${markHtml(h, null)}</span>
    <span class="num">${fmtCtx(param(m, "context_tokens"))}</span>${maxCell(m)}
    <span class="act">${iconBtn("test", testing ? t("m.testing") : t("m.test"), "test-model", { v: m.id }, { cls: testing ? "busy" : "", disabled: testing })}${mv}${iconBtn("edit", t("m.edit"), "edit-model", { v: m.id })}${iconBtn(m.enabled ? "pause" : "play", m.enabled ? t("m.disable") : t("m.enable"), "toggle-model", { v: m.id })}${iconBtn("del", t("delete"), "del-model", { v: m.id }, { cls: "dan" })}</span></div>${measRow(m.id)}`;
}

// ------------------------------------------------------------------ 深度测量
/** 深度测量图标：仅“最大输出未知 + 当前可用 + 没有别的测量在进行”时可点；置灰时悬停说明原因。 */
function measureBtn(m, measuring) {
  const known = param(m, "max_output_tokens"), state = (m.health || {}).state;
  const mine = measuring && meas.model_id === m.id;
  let why = "";
  if (mine) why = t("m.meas_running");
  else if (known) why = t("m.meas_known");
  else if (state !== "available") why = t("m.meas_unavail");
  else if (measuring) why = t("m.meas_busy");
  return iconBtn("measure", why || t("m.meas_tip"), "measure-model", { v: m.id }, { cls: mine ? "busy" : "", disabled: !!why });
}
const MEAS_RATE = 50, MEAS_FALLBACK = 128000;   // 估算用：每秒约 50 token；没有任何参考值时按 128K
/** 秒数 -> “X 秒 / X 分钟 / X 小时 Y 分钟”（按语言格式化）。 */
function fmtDur(sec) {
  sec = Math.max(1, Math.round(sec));
  if (sec < 60) return t("dur.s", { n: sec });
  if (sec < 3600) return t("dur.m", { n: Math.round(sec / 60) });
  const h = Math.floor(sec / 3600), mi = Math.round((sec % 3600) / 60);
  return mi ? t("dur.hm", { h, m: mi }) : t("dur.h", { h });
}
/** 已用时间 mm:ss / h:mm:ss。 */
const fmtClock = (s) => { const h = Math.floor(s / 3600), mi = Math.floor((s % 3600) / 60), se = s % 60; return `${h ? h + ":" + String(mi).padStart(2, "0") : mi}:${String(se).padStart(2, "0")}`; };
/** 估算最多 token（上界）：优先该模型的上下文长；没有就取同供应商已知最大输出的最大值；都没有按 128K；并按 2 小时时限封顶。 */
function measureBound(p, m) {
  const ctx = param(m, "context_tokens");
  const peer = Math.max(0, ...p.models.map((x) => param(x, "max_output_tokens") || 0));
  const base = ctx || peer || MEAS_FALLBACK;
  const basis = ctx ? t("m.basis_ctx", { n: ctx.toLocaleString("en-US") }) : peer ? t("m.basis_peer", { n: peer.toLocaleString("en-US") }) : t("m.basis_none");
  const cap = MEAS_RATE * 7200;
  return { tokens: Math.min(base, cap), basis, capped: base > cap };
}
/** 模型行下的进度/结果行：进行中显示“已输出 约 N token · 已用 mm:ss”与取消按钮；结束后显示结果提示。 */
function measRow(mid) {
  if (meas && meas.state === "running" && meas.model_id === mid) {
    return `<div class="mod-prog" data-mid="${esc(mid)}" role="status"><span class="spin" aria-hidden="true"></span><span class="mp-tx" id="mprog">${esc(measText())}</span><button class="btn sm dan" data-act="measure-cancel">${esc(t("m.meas_cancel"))}</button></div>`;
  }
  if (measNote && measNote.mid === mid) return `<div class="mod-prog note ${measNote.bad ? "bad" : ""}" data-mid="${esc(mid)}" role="status"><span class="mp-tx">${esc(measNote.text)}</span><button class="btn sm" data-act="measure-dismiss">${esc(t("m.dismiss"))}</button></div>`;
  return "";
}
/** 进度文字（服务端每次给出的 tokens 在拿到上游 usage 前是按输出字数估的，标“约”）。 */
const measText = () => t(meas.estimated ? "m.meas_prog_est" : "m.meas_prog", { n: (meas.tokens || 0).toLocaleString("en-US"), clock: fmtClock(meas.elapsed || 0), max: fmtDur(meas.max_seconds || 7200) });
/** 停止深度测量轮询。 */
function stopMeasPoll() { if (measTimer) { clearInterval(measTimer); measTimer = null; } }
/** 取一次深度测量状态：进行中就地刷新进度文字；由进行转为结束时提示结果并刷新页面数据。 */
async function pollMeasure() {
  const g = gen;
  if (measFlight === g) return;
  measFlight = g;
  let r;
  try { r = await get("/api/measure/status"); } catch (e) { return; } finally { if (measFlight === g) measFlight = -1; }
  if (g !== gen) return;
  const was = meas && meas.state === "running" ? meas : null;
  meas = r;
  if (r.state === "running") {
    if (!measTimer) measTimer = setInterval(pollMeasure, 1000);
    const el = $("#mprog");
    if (was && was.job === r.job && el) el.textContent = measText(); else shell.repaint();
    return;
  }
  stopMeasPoll();
  if (was) {
    const ok = r.outcome === "filled" && r.filled;
    const text = ok ? t("m.meas_done", { n: r.value.toLocaleString("en-US") })
      : r.outcome === "not_measured" ? t("m.meas_not", { msg: r.message }) : r.outcome === "cancelled" ? t("m.meas_cancelled") : t("m.meas_fail", { msg: r.message });
    measNote = { mid: r.model_id, text, bad: !ok };
    toast(ok ? t("m.meas_toast_ok") : t("m.meas_toast_no"));
    await shell.reload();
  }
}
/** 点“深度测量”：先弹确认框（写明会真实生成长输出、估算 token 与耗时、可随时取消），点“开始测量”才发起。 */
function startMeasure(mid) {
  const [p, m] = findModel(mid);
  if (!m) return;
  const b = measureBound(p, m);
  const body = `<p>${t("m.meas_dlg_p1", { name: esc(m.name) })}</p>
    <div class="f"><span class="l">${esc(t("m.meas_dlg_est"))}</span><span>${t("m.meas_dlg_est_v", { n: b.tokens.toLocaleString("en-US"), basis: esc(b.basis), cap: b.capped ? esc(t("m.meas_dlg_cap")) : "" })}</span>
    <span class="l">${esc(t("m.meas_dlg_time"))}</span><span>${esc(t("m.meas_dlg_time_v", { d: fmtDur(b.tokens / MEAS_RATE), rate: MEAS_RATE }))}</span>
    <span class="l">${esc(t("m.meas_dlg_cost"))}</span><span>${esc(t("m.meas_dlg_cost_v"))}</span></div>
    <p>${esc(t("m.meas_dlg_p2"))}</p>`;
  openDlg({ title: t("m.meas_dlg_title"), body, okText: t("m.meas_dlg_ok"),
    onSubmit: async () => {
      const g = gen;
      const r = await post(`/api/models/${encodeURIComponent(mid)}/measure`, undefined, { rev: false });
      meas = r; measNote = null;
      if (g !== gen) return;
      shell.repaint();
      if (!measTimer) measTimer = setInterval(pollMeasure, 1000);
    } });
}

function providerCard(p) {
  const testing = testProvs.has(p.id);   // 卡头光波动画（--wd 用当前时间相位，整页重绘后动画不跳回起点）
  const inferred = p.models.some((m) => !m.protocols || m.protocols_source === "provider");
  return `<div class="card pcard" data-pid="${esc(p.id)}"><div class="card-h ${testing ? "testing" : ""}" ${testing ? `style="--wd:-${Date.now() % 1600}ms"` : ""}><span class="t pn" title="${esc(p.name)}">${esc(p.name)}</span><span class="pa mono" title="${esc(p.base_url)}">${esc(p.base_url)}</span>${offBadge(p)}${testing ? `<span class="testing-tx" role="status">${esc(t("testing_dots"))}</span>` : ""}
      <span class="act">${iconBtn("test", testing ? t("m.testing") : t("m.test_prov"), "test-prov", { v: p.id }, { cls: testing ? "busy" : "", disabled: testing })}${iconBtn("edit", t("m.edit_prov"), "edit-prov", { v: p.id })}${iconBtn(p.enabled ? "pause" : "play", p.enabled ? t("m.disable_prov") : t("m.enable_prov"), "toggle-prov", { v: p.id })}${iconBtn("del", t("m.del_prov"), "del-prov", { v: p.id }, { cls: "dan" })}</span></div>
    ${p.models.length ? `${MOD_HEAD}${p.models.map((m) => modelRow(m, p)).join("")}` : `<div class="mrow empty-r">${esc(t("empty_models"))}</div>`}
    <div class="row pfoot"><button class="btn sm" data-act="add-model" data-v="${esc(p.id)}">${esc(t("routes.add"))}</button>${inferred && p.models.length ? `<span class="pnote">${esc(t("m.inferred_note"))}</span>` : ""}</div></div>`;
}

/** 返回模型页内容 HTML。 */
export function view() {
  return `${scanCard()}
  <div class="gh" style="margin-top:18px"><span>${esc(t("m.providers"))}</span><span class="grow"></span><button class="btn sm pri" data-act="add-prov">${esc(t("m.add_prov"))}</button></div>
  ${providers.length ? providers.map(providerCard).join("") : `<div class="card"><div class="empty"><b>${esc(t("m.no_providers"))}</b></div></div>`}`;
}

/** 渲染后：从红色标记跳来时滚动到该大模型行并高亮约 2 秒（用滚动容器 scrollTop 计算，不用 scrollIntoView）。 */
export function after(main) {
  const log = $("#scanlog");
  const inp = $("#maxinp", main);   // 整页重绘后恢复就地输入框的焦点与光标（草稿在 maxEdit.text）
  if (inp && maxEdit && !maxEdit.saving) { inp.focus(); const n = inp.value.length; inp.setSelectionRange(maxEdit.sel === "all" ? 0 : n, n); maxEdit.sel = ""; }
  if (scanning && log) log.scrollTop = log.scrollHeight;   // 扫描中整页重绘后日志仍停在最新一行
  if (!focusId) return;
  const el = $(`.mod-row[data-mid="${CSS.escape(focusId)}"]`, main);
  if (el) main.scrollTop += el.getBoundingClientRect().top - main.getBoundingClientRect().top - 90;
  const id = focusId;
  setTimeout(() => { if (focusId === id) focusId = null; }, 2100);
}

// ------------------------------------------------------------------ 对话框字段
const isChat = (proto) => proto === "openai-chat" || proto === "openai";   // （含旧值 openai）
/** 按协议给大模型参数字段（Chat 协议多一个 use_chat_completions_api，其余协议不带）。 */
function modelFields(proto, m) {
  const p = (m && m.params) || {}, v = (x) => (x == null ? "" : x);
  return `<div class="f"><label class="l" for="mn">${esc(t("m.f_name"))}</label><input class="w" type="text" id="mn" name="name" value="${esc(m ? m.name : "")}" autocomplete="off">
    <label class="l" for="mc">${esc(t("m.f_ctx"))}</label><input class="w" type="number" id="mc" name="context_tokens" min="1" value="${esc(v(p.context_tokens))}" placeholder="tokens">
    <label class="l" for="mo">${esc(t("acc.f_maxout"))}</label><input class="w" type="number" id="mo" name="max_output_tokens" min="1" value="${esc(v(p.max_output_tokens))}" placeholder="tokens">
    <label class="l" for="mt">${esc(t("m.f_timeout"))}</label><input class="w" type="number" id="mt" name="timeout_seconds" min="1" max="3600" value="${esc(v(p.timeout_seconds))}">
    ${isChat(proto) ? `<label class="l">Chat Completions</label><label><input type="checkbox" name="use_chat_completions_api" ${p.use_chat_completions_api ? "checked" : ""}> ${esc(t("m.f_chatapi"))}</label>` : ""}</div>`;
}
const intOrNull = (x) => (x === "" || x == null ? null : Number(x));
/** 把表单读成  name + params。 */
function readModel(fd, proto) {
  const params = { context_tokens: intOrNull(fd.get("context_tokens")), max_output_tokens: intOrNull(fd.get("max_output_tokens")), timeout_seconds: intOrNull(fd.get("timeout_seconds")) };
  if (isChat(proto)) params.use_chat_completions_api = fd.get("use_chat_completions_api") === "on";
  return { name: (fd.get("name") || "").trim(), params };
}
/** 供应商字段；协议下拉：新增默认“自动发现”，编辑默认当前协议（旧值 openai 显示为 Chat）。 */
function provFields(p) {
  const cur = p ? (p.protocol === "openai" ? "openai-chat" : p.protocol) : "auto";
  const sel = (v) => (cur === v ? "selected" : "");
  return `<div class="f"><label class="l" for="pn">${esc(t("m.f_pname"))}</label><input class="w" type="text" id="pn" name="name" value="${esc(p ? p.name : "")}" autocomplete="off">
    <label class="l" for="pu">${esc(t("m.f_url"))}</label><input class="w mono" type="text" id="pu" name="base_url" value="${esc(p ? p.base_url : "")}" autocomplete="off" spellcheck="false">
    <label class="l" for="pk">${esc(t("acc.key_label"))}</label><input class="w mono" type="password" id="pk" name="api_key" ${p ? `placeholder="${esc(t("m.f_key_keep"))}"` : ""} autocomplete="new-password">
    <label class="l" for="pp">${esc(t("m.f_proto"))}</label><select class="w" id="pp" name="protocol"><option value="auto" ${sel("auto")}>${esc(t("m.proto_auto"))}</option><option value="anthropic" ${sel("anthropic")}>Anthropic</option><option value="openai-chat" ${sel("openai-chat")}>OpenAI Chat Completions</option><option value="openai-responses" ${sel("openai-responses")}>OpenAI Responses</option></select></div>`;
}
const findModel = (id) => { for (const p of providers) { const m = p.models.find((x) => x.id === id); if (m) return [p, m]; } return [null, null]; };

/** 打开“添加大模型”对话框（添加供应商后自动衔接也用它）。 */
function addModelDlg(p) {
  openDlg({ title: t("m.dlg_add_model", { prov: p.name, proto: PROTO[p.protocol] }), body: modelFields(p.protocol), okText: t("add"),
    onSubmit: async (fd) => {
      const m = readModel(fd, p.protocol);
      if (!m.name) return t("m.req_model");
      await post("/api/models", { provider_id: p.id, name: m.name, params: m.params });
      toast(t("added")); await shell.reload();
    } });
}

/** 停止扫描轮询。 */
function stopPoll() { if (scanTimer) { clearInterval(scanTimer); scanTimer = null; } }

/** 取一次扫描进度（GET /api/scan/status）：合并新事件；任务结束时收起日志并刷新页面数据。 */
async function pollScan() {
  const g = gen;
  if (scanFlight === g) return;   // 上一个请求未返回不再发新的（同时避免同一 since 重复取事件）
  scanFlight = g;
  let r;
  try { r = await get("/api/scan/status", { job: scanJob || "", since: scanSince }); } catch (e) { return; } finally { if (scanFlight === g) scanFlight = -1; }
  if (g !== gen) return;   // 请求在途期间离开了本页：丢弃，不建定时器、不重绘
  if (r.state === "idle") return;
  if (r.from === 0) scanEvents = r.events.slice(); else scanEvents.push(...r.events);
  scanJob = r.job; scanSince = r.next;
  if (r.state === "running") {
    if (!scanning) { scanning = true; logOpen = true; shell.repaint(); }
    if (!scanTimer) scanTimer = setInterval(pollScan, 300);
    else paintLog();
    return;
  }
  const was = scanning;
  stopPoll();
  scanning = false;
  scanSummary = r.summary; scanError = r.error ? r.error.message : null;
  if (was) { logOpen = false; await shell.reload(); } else shell.repaint();   // 完成：收起为一行总结（上面 gen 已确认仍在本页）
}

/** 停止测试轮询。 */
function stopTestPoll() { if (testTimer) { clearInterval(testTimer); testTimer = null; } }

/** 取一次测试进度（GET /api/tests/status）：更新“测试中”集合；有任务结束时提示结果并刷新页面数据。 */
async function pollTest() {
  const g = gen;
  if (testFlight === g) return;   // 在途保护
  testFlight = g;
  let r;
  try { r = await get("/api/tests/status"); } catch (e) { return; } finally { if (testFlight === g) testFlight = -1; }
  if (g !== gen) return;   // 离开本页后返回的结果丢弃（测试集合由回到本页时的 load 重新接上）
  const before = testModels.size + testProvs.size;
  testModels = new Set(r.running.flatMap((j) => j.model_ids));
  testProvs = new Set(r.running.map((j) => j.provider_id));
  const done = [...testWatch].filter((id) => r.finished[id]);
  done.forEach((id) => {
    testWatch.delete(id);
    const f = r.finished[id];
    toast(t(f.filled ? "m.test_done_fill" : "m.test_done", { ok: f.ok, failed: f.failed, filled: f.filled }));
  });
  if (r.running.length) {
    if (!testTimer) testTimer = setInterval(pollTest, 500);
    if (before === 0) shell.repaint();   // 刚接上进行中的测试（如刷新页面后）：立即显示动画
    return;
  }
  stopTestPoll();
  if (before > 0 || done.length) await shell.reload();   // 全部结束：刷新状态与最大输出
}

/** 发起测试（单模型或整个供应商）：POST 立即返回任务 id，随后轮询；不使用 30 秒请求超时等待结果。 */
async function startTest(path) {
  const g = gen;
  const r = await post(path, undefined, { rev: false });
  if (r.started === false) { toast(t("m.prov_empty")); return; }
  testWatch.add(r.job);
  r.model_ids.forEach((id) => testModels.add(id));
  testProvs.add(r.provider_id);
  if (g !== gen) return;   // POST 期间已切页：不重绘不建定时器，回来时 load 接上
  shell.repaint();
  if (!testTimer) testTimer = setInterval(pollTest, 500);
}

/** 开始扫描：不弹框，直接扫描全部已勾选启用的路径；没有启用的路径只给提示。 */
async function startScan() {
  const g = gen;
  try {
    const r = await post("/api/scan");
    if (!r.started) { toast(r.message || t("m.no_paths")); return; }
    scanJob = r.job; scanSince = 0; scanEvents = []; scanSummary = null; scanError = null;
    if (g !== gen) return;   // POST 期间已切页：回来时 load 经 pollScan 接上
    scanning = true; logOpen = true; shell.repaint();
    stopPoll(); scanTimer = setInterval(pollScan, 300);
  } catch (e) { if (e instanceof ApiError) { if (e.status) toast(e.message); } else throw e; }
}

/** 整体保存扫描路径与“未启用”集合；不存在的路径只警告，仍然保存。 */
async function savePaths(paths, disabled) {
  const r = await put("/api/scan/paths", disabled === undefined ? { paths } : { paths, disabled_paths: disabled });
  if (r.missing && r.missing.length) toast(t("m.path_missing", { list: r.missing.join(t("punct.list")) }));
  return r;
}

export const actions = {
  /** 导出：走附件下载；应用设置窗口据 Content-Disposition 弹出“存储”对话框。文件含密钥明文。 */
  "export-models": () => {
    const a = document.createElement("a");
    a.href = "/api/models/export"; a.download = ""; a.style.display = "none";
    document.body.appendChild(a); a.click(); a.remove();
  },
  /** 导入：临时文件框选文件（不放进页面 HTML，避免轮询重绘把它替换掉），
   * 读成 JSON 后提交，完成后 toast 统计；文件不是 JSON 或格式不对时提示原因，不改任何配置。 */
  "import-models": (el) => {
    document.querySelectorAll("input.import-file").forEach((x) => x.remove());   // 上次取消选择留下的
    const inp = document.createElement("input");
    inp.type = "file"; inp.accept = ".json,application/json"; inp.style.display = "none"; inp.className = "import-file";
    inp.addEventListener("cancel", () => inp.remove(), { once: true });
    inp.addEventListener("change", () => {
      const file = inp.files && inp.files[0];
      inp.remove();
      if (!file) return;
      withBusy(el, async () => {
        let doc;
        try { doc = JSON.parse(await file.text()); } catch (e) { toast(t("m.import_badjson")); return; }
        const r = (await post("/api/models/import", doc)).report;
        const why = r.skipped.length ? t("m.import_skipped", { n: r.skipped.length, list: r.skipped.slice(0, 3).map((x) => `${x.item} (${x.reason})`).join(t("punct.list")), more: r.skipped.length > 3 ? t("m.more") : "" }) : "";
        toast(t("m.import_done", { p: r.providers_added, m: r.models_added, u: r.models_updated }) + why, why ? 8000 : 4000);
        await shell.reload();
      });
    }, { once: true });
    document.body.appendChild(inp); inp.click();
  },
  /** 点模型行“测试”：只测该模型。 */
  "test-model": (el) => withBusy(el, () => startTest(`/api/models/${encodeURIComponent(el.dataset.v)}/test`)),
  /** 点最大输出单元格：进入就地输入（已有值也可改，便于纠正）。*/
  "max-edit": (el) => startMaxEdit(el.dataset.v),
  /** 点“深度测量”：弹确认框。*/
  "measure-model": (el) => startMeasure(el.dataset.v),
  /** 取消进行中的深度测量（立即断开连接，不回填）。 */
  "measure-cancel": (el) => withBusy(el, async () => { await post("/api/measure/cancel", undefined, { rev: false }); await pollMeasure(); }),
  /** 关闭结果提示。 */
  "measure-dismiss": () => { measNote = null; shell.repaint(); },
  /** 点卡头“测试”：测该供应商名下全部模型。 */
  "test-prov": (el) => withBusy(el, () => startTest(`/api/providers/${encodeURIComponent(el.dataset.v)}/test`)),
  /** 点“扫描大模型”：不再弹路径确认框，直接扫描已勾选的路径。 */
  scan: () => startScan(),
  /** 点总结行：展开/收起扫描明细。 */
  "scan-log": () => { logOpen = !logOpen; shell.repaint(); },
  /** 添加路径：保存后立即扫描全部已勾选启用的路径（可重复执行）。 */
  "path-add": (el) => withBusy(el, async () => {
    const v = ($("#newpath").value || "").trim();
    if (!v) return;
    if (!scan.paths.includes(v)) await savePaths([...scan.paths, v]);
    newPath = "";
    await shell.reload();
    await startScan();
  }),
  "path-del": (el) => withBusy(el, async () => {
    await savePaths(scan.paths.filter((_, i) => i !== +el.dataset.v)); await shell.reload();
  }),
  "toggle-prov": (el) => withBusy(el, async () => {
    const p = providers.find((x) => x.id === el.dataset.v);
    await put(`/api/providers/${encodeURIComponent(p.id)}`, { enabled: !p.enabled }); toast(t(p.enabled ? "m.t_disabled" : "m.t_enabled")); await shell.reload();
  }),
  "toggle-model": (el) => withBusy(el, async () => {
    const [, m] = findModel(el.dataset.v);
    await put(`/api/models/${encodeURIComponent(m.id)}`, { enabled: !m.enabled }); toast(t(m.enabled ? "m.t_disabled" : "m.t_enabled")); await shell.reload();
  }),
  "del-prov": (el) => {
    const p = providers.find((x) => x.id === el.dataset.v);
    confirmDlg(t("m.del_prov_q", { name: p.name }), t("delete"), async () => {
      await del(`/api/providers/${encodeURIComponent(p.id)}`); toast(t("m.deleted")); await shell.reload();
    });
  },
  /** 删除大模型：二次确认；同时从所有大模型服务移除。 */
  "del-model": (el) => {
    const [, m] = findModel(el.dataset.v);
    confirmDlg(t("m.del_model_q", { name: m.name }), t("delete"), async () => {
      await del(`/api/models/${encodeURIComponent(m.id)}`); toast(t("m.deleted_model")); await shell.reload();
    });
  },
  /** 添加大模型供应商：名字 → 地址 → 密钥 → 协议（默认自动发现）。
   *  保存后后端自动列出上游模型并生成卡片（直接启用）；上游不支持列举时给提示并保持原行为（进入手动添加大模型表单）。 */
  "add-prov": () => openDlg({
    title: t("m.add_prov"), body: provFields(null), okText: t("add"),
    onSubmit: async (fd) => {
      const b = { name: (fd.get("name") || "").trim(), base_url: (fd.get("base_url") || "").trim(), api_key: (fd.get("api_key") || "").trim(), protocol: fd.get("protocol") };
      if (!b.name) return t("m.req_pname");
      if (!b.base_url) return t("m.req_url");
      if (!b.api_key) return t("m.req_key");
      const r = await post("/api/providers", b);
      const l = r.listing || {};
      toast(l.message || t("added"));
      await shell.reload();
      if (l.state !== "ok") setTimeout(() => addModelDlg(r.provider), 50);
    },
  }),
  /** 编辑供应商：名字、地址、密钥（留空不修改）、协议。 */
  "edit-prov": (el) => {
    const p = providers.find((x) => x.id === el.dataset.v);
    openDlg({ title: t("m.edit_prov"), body: provFields(p), okText: t("save"),
      onSubmit: async (fd) => {
        const b = { name: (fd.get("name") || "").trim(), base_url: (fd.get("base_url") || "").trim(), protocol: fd.get("protocol") };
        const k = (fd.get("api_key") || "").trim(); if (k) b.api_key = k;
        if (!b.name) return t("m.req_pname");
        if (!b.base_url) return t("m.req_url");
        await put(`/api/providers/${encodeURIComponent(p.id)}`, b); toast(t("saved")); await shell.reload();
      } });
  },
  "add-model": (el) => addModelDlg(providers.find((x) => x.id === el.dataset.v)),
  "edit-model": (el) => {
    const [p, m] = findModel(el.dataset.v);
    openDlg({ title: t("m.dlg_edit_model", { prov: p.name, proto: PROTO[p.protocol] }), body: modelFields(p.protocol, m), okText: t("save"),
      onSubmit: async (fd) => {
        const r = readModel(fd, p.protocol);
        if (!r.name) return t("m.req_model");
        await put(`/api/models/${encodeURIComponent(m.id)}`, r); toast(t("saved")); await shell.reload();
      } });
  },
};

export const events = {
  /** 路径行的“启用”勾选：变化即保存（未启用集合写进配置，不触发扫描）。 */
  async change(e) {
    const p = e.target.dataset && e.target.dataset.path;
    if (p === undefined) return;
    const off = new Set(scan.disabled_paths || []);
    if (e.target.checked) off.delete(p); else off.add(p);
    try { await savePaths(scan.paths, [...off]); } catch (err) { if (err instanceof ApiError) { if (err.status) toast(err.message); } else throw err; }
    await shell.reload();
  },
  input(e) {
    if (e.target.id === "newpath") newPath = e.target.value;
    if (e.target.id === "maxinp" && maxEdit) { maxEdit.text = e.target.value; if (maxEdit.err) { maxEdit.err = ""; e.target.classList.remove("bad"); const x = $(".maxerr"); if (x) x.remove(); } }
  },
  keydown(e) {
    if (e.target.id === "newpath" && e.key === "Enter") { e.preventDefault(); const b = $('[data-act="path-add"]'); if (b) b.click(); }
    if (e.target.id === "maxinp") {
      if (e.key === "Enter") { e.preventDefault(); saveMaxEdit(); }
      else if (e.key === "Escape") { e.preventDefault(); cancelMaxEdit(); }
    }
    if (e.target.classList && e.target.classList.contains("maxc") && (e.key === "Enter" || e.key === " ") && e.target.dataset.v) { e.preventDefault(); e.target.click(); }
  },
  /** 失焦且未修改：取消输入（已修改则保留草稿，不会被轮询刷新冲掉）。延后判断：整页重绘会让旧输入框先失焦，随后焦点被恢复到新输入框。 */
  focusout(e) {
    if (e.target.id !== "maxinp") return;
    setTimeout(() => {
      const a = document.activeElement;
      if (!maxEdit || maxEdit.saving || (a && a.id === "maxinp")) return;
      if (maxEdit.text.trim() === maxEdit.orig) cancelMaxEdit();
    }, 0);
  },
};
