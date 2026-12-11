/* （接入页重做为 macOS 系统设置分组样式：标题 + 圆角卡片 + 一行一项；片段卡片左设置/右实时配置文本，防抖自动保存）。 */
/* （密钥区同一行：输入框 + 自动生成 + 显示/隐藏 + 复制；无手工设置弹框、自动生成无确认）。
 * P-04 接入：访问地址（复制）→ 访问密钥（输入框/自动生成/显示/复制）→ 配置片段（三页签 + 复制）。
 * 接口：地址、打码密钥与片段；取原文（仅点“显示”/“复制”时调用）；自动生成；手工设置。
 * 密钥原文只存在于本模块的内存变量 plain，隐藏或离开页面即清除；不进 console、URL、本地存储。 */
import { get, put, post } from "../api.js";
import { esc, toast, copyText, withBusy, $ } from "../ui.js";
import { ApiError } from "../api.js";
import { shell } from "../shell.js";

let data = null;      // （全是打码值）
let plain = null;     //  {key, snippets}，仅“显示”或刚自动生成后短暂存在
let shown = false;    // 用户是否点了“显示”（决定输入框明文/密码型，以及片段是否带原文）
let draft = null;     // 输入框里尚未保存的内容（轮询重绘时保留，保存成功/离开页面清除）
let keyErr = "";      // 密钥输入框的错误行（不含密钥原文）
let keyBusy = false;  // 正在保存，防重复提交
let plainTimer = null; // 自动生成后明文的限时清除定时器
const PLAIN_TTL = 20000; // 隐藏状态下明文在 DOM/内存中最多保留 20 秒
let tab = "claude_code";
// 自定义项表单草稿，键 = "页签/字段名"，值 = 输入框当前字符串。
// 根因（5-Why）：表单是纯服务端值渲染、没有草稿 → 3 秒刷新/切页签/延后刷新的整页重绘把未保存修改还原；
// 且 app.js 的 editing() 只护输入框焦点，用户改完点“保存自定义”时 mousedown 令输入框失焦、延后刷新立即重绘并替换按钮，
// mouseup 落在新节点上 click 不触发（保存被吞）。修复：草稿保存在模块变量；有未保存草稿或焦点在表单内时 hold() 返回 true，
// app.js 据此既不在 3 秒轮询里也不在失焦后补刷新（保存/恢复/离开页面时清草稿后才放行）。
let snipDraft = {};
// 自动保存所需状态——行内错误（键同草稿）、防抖计时器、保存中标志、说明展开。
let snipErr = {};
let saveTimer = null, saveTab = null, snipSaving = false, snipAgain = null;
let notesOpen = false;
const SAVE_DELAY = 600;   // 输入框停手 600 毫秒后自动保存
const TABS = [["claude_code", "Claude Code"], ["codex", "Codex"], ["opencode", "OpenCode"]];
// 各工具可自定义项（键名与后端 models.SNIPPET_FIELDS 一致）。
// 类型：service=大模型服务下拉；int=正整数；pct=1~100；bool=开关。留空/“自动”= 由路由里的模型推导。
const SERVICES = ["unione", "unione-max", "unione-mid", "unione-min"];
// 字段 = [键名, 标签, 类型, 说明]；说明显示在标签下方（小字）。
const FIELDS = {
  claude_code: [["model", "默认模型", "service"], ["subagent_model", "子代理模型", "service"], ["context_tokens", "上下文长", "int", "token"],
    ["max_output_tokens", "最大输出", "int", "token"], ["compact_pct", "压缩时机", "pct", "用到窗口的百分之几时压缩（1-100）"], ["auto_compact", "自动压缩", "bool"]],
  codex: [["model", "默认模型", "service"], ["context_tokens", "上下文长", "int", "token"], ["compact_token_limit", "压缩时机", "int", "累计多少 token 时压缩"]],
  opencode: [["model", "默认模型", "service"], ["subagent_model", "子代理模型", "service"], ["context_tokens", "上下文长", "int", "token，需与最大输出同时填"],
    ["max_output_tokens", "最大输出", "int", "token"], ["compact_auto", "自动压缩", "bool"], ["compact_buffer_pct", "压缩时机", "pct", "窗口预留百分比（1-100）"]],
};
// 右栏标明配置文本应放置的位置
const TARGETS = { claude_code: "~/.claude/settings.json 的 env 段", codex: "~/.codex/config.toml", opencode: "opencode.jsonc" };

/** 读取地址、打码密钥与打码片段。 */
export async function load() { data = await get("/api/access"); }
/** 离开页面：清除内存中的密钥原文。 */
export function leave() { plain = null; shown = false; draft = null; keyErr = ""; clearTimeout(plainTimer); snipDraft = {}; snipErr = {}; clearTimeout(saveTimer); saveTimer = null; notesOpen = false; }

/** app.js 刷新前询问——自定义表单有未保存草稿，或焦点正落在表单控件上时返回 true（暂缓刷新，避免按钮被替换吞掉点击）。 */
export function hold() {
  if (Object.keys(snipDraft).length) return true;
  const a = document.activeElement;
  return !!a && /^sf-/.test(a.id || "") || snipSaving || saveTimer !== null;
}

/** 已保存值转成输入框字符串（用于判断草稿是否真的改动）。 */
function savedStr(t, name, kind) {
  const v = data && data.custom ? data.custom.prefs[t][name] : null;
  return kind === "bool" ? String(!!v) : v == null ? "" : String(v);
}

/** 取原文：返回的对象只被本次调用使用，不缓存。 */
const reveal = () => get("/api/access/key/reveal");

/** 返回接入页内容 HTML。
 *  macOS 系统设置分组样式——每个区块是“标题 + 圆角卡片”，卡片里一行一项（左标签、右值/控件）。 */
export function view() {
  const dis = !shell.status.docker_running;
  const snip = shown && plain ? plain.snippets : data.snippets;   // 隐藏时片段一律是打码版
  const noKey = !data.key_masked;
  // 输入框内容 = 未保存草稿 > 明文（显示中/刚生成）> 空（占位符显示打码值）。
  const val = draft !== null ? draft : plain ? plain.key : "";
  return `<div class="acc">
  <section class="grp"><h3 class="grp-title">接入地址</h3><div class="grp-card">
    <div class="grp-item"><div class="grp-row addr"><div class="grp-k">Anthropic 地址<small>Messages 协议，不带路径</small></div><div class="grp-v mono" id="cp-a1">${esc(data.base_url_anthropic)}</div><div class="act"><button class="btn" data-act="copy-url" data-t="cp-a1">复制</button></div></div></div>
    <div class="grp-item"><div class="grp-row addr"><div class="grp-k">OpenAI 地址<small>Chat Completions 与 Responses 都可用</small></div><div class="grp-v mono" id="cp-a2">${esc(data.base_url_openai)}</div><div class="act"><button class="btn" data-act="copy-url" data-t="cp-a2">复制</button></div></div></div>
  </div></section>
  <section class="grp"><h3 class="grp-title">访问密钥</h3><div class="grp-card">
    <div class="grp-item"><div class="grp-row keyrow"><div class="grp-k">密钥</div>
      <input class="keyin mono" type="${shown ? "text" : "password"}" id="cp-key" name="value" autocomplete="off" spellcheck="false" aria-label="访问密钥" value="${esc(val)}" placeholder="${noKey ? "尚未设置，输入或自动生成" : esc(data.key_masked)}" ${dis || keyBusy ? "disabled" : ""} ${keyErr ? 'aria-invalid="true"' : ""}>
      <div class="act"><button class="btn" data-act="keygen" ${dis ? "disabled" : ""}>自动生成</button><button class="btn" data-act="keyshow" ${noKey ? "disabled" : ""}>${shown ? "隐藏" : "显示"}</button><button class="btn" data-act="copy-key" ${noKey ? "disabled" : ""}>复制</button></div></div>
      <div class="grp-err" id="key-err" role="alert" ${keyErr ? "" : "hidden"}>${esc(keyErr)}</div></div>
  </div><p class="grp-foot">直接输入密钥后回车或点别处即保存；须以 sk- 开头、不少于 16 位。自动生成会立即替换旧密钥，旧密钥马上失效。</p></section>
  <section class="grp"><h3 class="grp-title">配置片段</h3>${snippetView(snip)}</section></div>`;
}

/** 配置片段卡片：顶部分段选择；左栏设置项，右栏实时生成的配置文本（窄于约 760px 由 CSS 容器查询改为上下堆叠）。 */
function snippetView(snip) {
  const text = (snip && snip[tab]) || "";
  return `<div class="grp-card snip">
    <div class="snip-bar"><div class="seg" role="group" aria-label="工具">${TABS.map((t) => `<button data-act="snip" data-v="${t[0]}" aria-pressed="${tab === t[0]}">${t[1]}</button>`).join("")}</div></div>
    <div class="snip-body">
      <div class="snip-l">${customView()}</div>
      <div class="snip-r"><div class="snip-rh"><span class="mono" title="配置文本应放置的位置">${esc(TARGETS[tab])}</span><button class="btn" data-act="copy-snip" ${text ? "" : "disabled"}>复制</button></div>
        <pre class="code ${text ? "" : "ph"}" id="cp-snip" tabindex="0" aria-label="配置文本">${esc(text || "尚未设置访问密钥，设置后这里显示生成的配置文本")}</pre></div>
    </div></div>`;
}

/** 当前页签的“自定义项”：一行一项（左标签 + 说明，右控件），不支持项置灰，行内错误显示在该项下方。留空 = 自动。 */
function customView() {
  const c = data.custom;
  if (!c) return "";
  const saved = c.prefs[tab], eff = c.effective[tab];
  const rows = FIELDS[tab].map(([name, label, kind, sub0]) => {
    let sub = sub0;
    const id = `sf-${tab}-${name}`, auto = eff[name];
    const dk = `${tab}/${name}`, drafted = Object.prototype.hasOwnProperty.call(snipDraft, dk);
    // 草稿优先于已保存值（统一成字符串比较：service/int/pct 为 ""|值，bool 为 "true"|"false"）
    const cur = drafted ? (kind === "bool" ? snipDraft[dk] === "true" : snipDraft[dk] === "" ? null : snipDraft[dk]) : saved[name];
    let input;
    if (kind === "service") {
      input = `<select id="${id}" data-k="${name}" data-kind="${kind}"><option value="">默认（${esc(auto)}）</option>${SERVICES.map((n) => `<option value="${n}" ${String(cur) === n ? "selected" : ""}>${n}</option>`).join("")}</select>`;
    } else if (kind === "bool") {
      input = `<select id="${id}" data-k="${name}" data-kind="${kind}"><option value="true" ${cur ? "selected" : ""}>开启</option><option value="false" ${cur ? "" : "selected"}>关闭</option></select>`;
    } else if (name === "max_output_tokens" && c.computed && c.computed[tab] && c.computed[tab][name]) {
      // 最大输出能由所选服务的模型参数算出时只读显示，不允许手填
      input = `<input type="number" id="${id}" value="${esc(auto)}" readonly disabled title="按所选大模型服务下各模型的最大输出自动计算（取最小值）">`;
      sub = "按所选模型自动计算";
    } else {
      input = `<input type="number" min="1" ${kind === "pct" ? 'max="100"' : ""} id="${id}" data-k="${name}" data-kind="${kind}" value="${cur == null ? "" : esc(cur)}" placeholder="${auto == null ? "默认" : "默认（" + esc(auto) + "）"}" ${snipErr[dk] ? 'aria-invalid="true"' : ""}>`;
    }
    return `<div class="grp-item"><div class="grp-row"><label class="grp-k" for="${id}">${esc(label)}${sub ? `<small>${esc(sub)}</small>` : ""}</label><div class="grp-c">${input}</div></div>
      <div class="grp-err" id="se-${tab}-${name}" role="alert" ${snipErr[dk] ? "" : "hidden"}>${esc(snipErr[dk] || "")}</div></div>`;
  }).join("");
  const unsup = (c.unsupported[tab] || []).map((u) => `<div class="grp-item off"><div class="grp-row"><div class="grp-k">${esc(u.name)}<small>${esc(u.reason)}</small></div><div class="grp-c"><span class="na">不支持</span></div></div></div>`).join("");
  const notes = (c.notes[tab] || []).map((t) => `<li>${esc(t)}</li>`).join("");
  return `${rows}${unsup}
    <div class="grp-item"><div class="grp-row"><div class="grp-k"><button class="lnk" data-act="notes" aria-expanded="${notesOpen}">${notesOpen ? "收起说明" : "查看说明"}</button></div><div class="act"><button class="btn" data-act="snip-reset" title="清空本工具的全部自定义值；留空的项按路由里大模型的实际参数自动计算">全部恢复默认</button></div></div>
      ${notesOpen ? `<ul class="grp-notes">${notes}</ul>` : ""}</div>`;
}

/** 清掉某页签的自定义项草稿与行内错误（恢复自动/离开页面时调用）。 */
function clearSnipDraft(t) {
  for (const k of Object.keys(snipDraft)) if (k.startsWith(t + "/")) delete snipDraft[k];
  for (const k of Object.keys(snipErr)) if (k.startsWith(t + "/")) delete snipErr[k];
}

/** 原地显示/清除某一项的行内错误（不重绘，避免打断输入）。 */
function setSnipErr(t, name, msg) {
  const dk = `${t}/${name}`;
  if (msg) snipErr[dk] = msg; else delete snipErr[dk];
  const e = $(`#se-${t}-${name}`), i = $(`#sf-${t}-${name}`);
  if (e) { e.textContent = msg || ""; e.hidden = !msg; }
  if (i) { if (msg) i.setAttribute("aria-invalid", "true"); else i.removeAttribute("aria-invalid"); }
}

/** 记录自定义项输入框/下拉的当前值为草稿；与已保存值相同则不算草稿（避免改回原值后仍被 hold）。
 *  随后防抖自动保存（输入框 600ms，下拉 120ms），无需“保存”按钮。 */
function recordSnip(el, quick) {
  if (!el.id || !/^sf-/.test(el.id)) return;
  const name = el.dataset.k, kind = el.dataset.kind, dk = `${tab}/${name}`;
  if (el.value === savedStr(tab, name, kind)) delete snipDraft[dk]; else snipDraft[dk] = el.value;
  if (snipErr[dk]) setSnipErr(tab, name, "");
  scheduleSave(tab, quick ? 120 : SAVE_DELAY);
}

/** 排期自动保存某页签（重置计时器）。 */
function scheduleSave(t, ms) {
  clearTimeout(saveTimer); saveTimer = setTimeout(() => saveSnip(t), ms); saveTab = t;
}

/** 把某页签的未保存草稿校验后一次写入服务端（PUT /api/access/snippet），成功后原地刷新右栏文本。
 *  只提交本页签有草稿的字段；单项校验失败只在该项下方报错、不阻塞其余项；服务端 422 的字段名对应到该项，
 *  右栏保持上一次的有效文本；其它错误（冲突/断开）以 toast 提示，草稿保留。 */
async function saveSnip(t) {
  clearTimeout(saveTimer); saveTimer = null;
  if (snipSaving) { snipAgain = t; return; }
  const sent = {}, values = {};
  for (const [name, , kind] of FIELDS[t]) {
    const dk = `${t}/${name}`;
    if (!Object.prototype.hasOwnProperty.call(snipDraft, dk)) continue;
    const v = String(snipDraft[dk]).trim();
    if (kind === "bool") values[name] = v === "true";
    else if (v === "") values[name] = null;
    else if (kind === "service") values[name] = v;
    else if (!/^[0-9]+$/.test(v) || Number(v) < 1 || (kind === "pct" && Number(v) > 100)) {
      setSnipErr(t, name, kind === "pct" ? "必须是 1 到 100 的整数" : "必须是正整数"); continue;
    } else values[name] = Number(v);
    sent[dk] = snipDraft[dk];
  }
  if (!Object.keys(values).length) return;
  snipSaving = true;
  try {
    await put("/api/access/snippet", { [t]: values });
    for (const [dk, v] of Object.entries(sent)) if (snipDraft[dk] === v) delete snipDraft[dk];   // 保存期间又改过的不清
    await refreshPane();
  } catch (e) {
    if (!(e instanceof ApiError)) throw e;
    if (e.status === 0) return;
    const hit = Object.keys(values).find((n) => e.field && (e.field === n || e.field.endsWith("." + n))) || Object.keys(values)[0];
    if (e.status === 422) setSnipErr(t, hit, e.message); else toast(e.message);
  } finally {
    snipSaving = false;
    if (snipAgain) { const n = snipAgain; snipAgain = null; saveSnip(n); }
  }
}

/** 自动保存成功后只更新数据与右栏文本（不整页重绘，避免抢走正在编辑的输入框焦点）。
 *  明文正在内存里（显示中/刚生成）时同步重取，保证“复制”拿到的是最新文本。 */
async function refreshPane() {
  data = await get("/api/access");
  if (plain) plain = await reveal();
  const snip = shown && plain ? plain.snippets : data.snippets;
  const pre = $("#cp-snip"), text = (snip && snip[tab]) || "";
  if (pre) { pre.textContent = text || "尚未设置访问密钥，设置后这里显示生成的配置文本"; pre.classList.toggle("ph", !text); }
  const cb = $('[data-act="copy-snip"]'); if (cb) cb.disabled = !text;
}

/** 保存后重新取数；若密钥原文正在显示则同步刷新带原文的片段。 */
async function afterSave() {
  const showing = shown;
  plain = null; await shell.reload();
  if (showing) { plain = await reveal(); shell.repaint(); }
}

export const actions = {
  /** 复制访问地址（纯文本，不涉及密钥）；反馈在按钮上（蓝色粗体“已复制”）。 */
  "copy-url": (el) => copyText(el, $("#" + el.dataset.t).textContent),
  /** 显示/隐藏密钥：显示时才取原文，隐藏即清除内存与输入框里的明文（未保存草稿保留）。 */
  keyshow: (el) => withBusy(el, async () => {
    if (shown) { shown = false; plain = null; clearTimeout(plainTimer); }
    else { plain = await reveal(); shown = true; clearTimeout(plainTimer); }
    shell.repaint();
  }),
  /** 复制密钥原文：先取原文再写剪贴板，不改变当前显示状态（打码的仍打码）。 */
  // 取原文失败（503/401…）时 copyText 抛出 ApiError，withBusy 负责
  // toast 服务端原因并防连点；成功仍只变绿、不弹 toast。
  // 复制密钥时密钥框文字放大再还原闪一下，提示已复制的是这把密钥。
  "copy-key": (el) => withBusy(el, async () => {
    await copyText(el, plain ? plain.key : reveal().then((r) => r.key));
    const box = document.getElementById("cp-key");
    if (box) { box.classList.remove("flash"); void box.offsetWidth; box.classList.add("flash"); }
  }),
  /** 复制含原文的完整片段，不改变显示状态。 */
  "copy-snip": (el) => withBusy(el, () => copyText(el, plain ? plain.snippets[tab] : reveal().then((r) => r.snippets[tab]))),
  /** 把当前页签全部自定义项恢复为“自动”。 */
  "snip-reset": (el) => withBusy(el, async () => {
    const values = {};
    for (const [name, , kind] of FIELDS[tab]) values[name] = kind === "bool" ? true : null;
    await put("/api/access/snippet", { [tab]: values });
    clearSnipDraft(tab); clearTimeout(saveTimer); saveTimer = null;
    toast("已恢复默认：留空项按路由里的大模型自动计算"); await afterSave();
  }),
  /** 切工具：先把上一个工具还在排期的自动保存立即执行，再换页签。 */
  snip: (el) => { if (saveTimer !== null) saveSnip(saveTab); tab = el.dataset.v; shell.repaint(); },
  /** 展开/收起当前工具的说明。 */
  notes: () => { notesOpen = !notesOpen; shell.repaint(); },
  /** 自动生成：无确认直接生成并保存；随后取原文填入输入框（仍为密码型），明文限时清除。
   *  网关未就绪的 503 原因由 withBusy 以 toast 提示。*/
  keygen: (el) => withBusy(el, async () => {
    await post("/api/access/key/generate", undefined, { rev: false });
    draft = null; keyErr = ""; plain = null; shown = false; clearTimeout(plainTimer);
    toast("已生成并保存新密钥，旧密钥已立即失效");
    await shell.reload();
    plain = await reveal(); shell.repaint();
    armPlainTimer();
  }),
};

/** 隐藏状态下的明文限时清除：到点若用户正在输入框里编辑则顺延，否则清掉明文并重绘（输入框回到空 + 占位符）。 */
function armPlainTimer() {
  clearTimeout(plainTimer);
  plainTimer = setTimeout(() => {
    if (shown || !plain) return;
    if (document.activeElement && document.activeElement.id === "cp-key") { armPlainTimer(); return; }
    plain = null; shell.repaint();
  }, PLAIN_TTL);
}

/** 原地更新错误行（不重绘，避免点击“自动生成”等按钮时按钮被替换而丢失点击）。 */
function showKeyErr(msg) {
  keyErr = msg;
  const e = $("#key-err"), i = $("#cp-key");
  if (e) { e.textContent = msg; e.hidden = !msg; }
  if (i) { if (msg) i.setAttribute("aria-invalid", "true"); else i.removeAttribute("aria-invalid"); }
}

/** 保存输入框里的密钥：回车/失焦触发；空值或与当前明文相同视为未改动，不请求。
 *  前端先查 sk- 前缀与长度，其余字符集规则由后端校验，错误提示不含密钥原文，失败时已存密钥不变、输入保留。 */
async function saveKey() {
  const el = $("#cp-key");
  if (!el || keyBusy || el.disabled) return;
  const raw = el.value.trim();
  if (raw === "" || (plain && raw === plain.key)) { draft = null; showKeyErr(""); return; }
  draft = raw;
  if (!raw.startsWith("sk-")) return showKeyErr("必须以 sk- 开头");
  if (raw.length < 16) return showKeyErr("总长不少于 16 位");
  keyBusy = true; showKeyErr(""); el.disabled = true;
  try {
    await put("/api/access/key", { value: raw }, { rev: false });
    draft = null; toast("访问密钥已更新，旧密钥已失效");
    keyBusy = false; await afterSave();
  } catch (e) {
    keyBusy = false;
    if (e instanceof ApiError) { if (e.status) showKeyErr(e.message); } else throw e;
    if (el.isConnected) el.disabled = false;
  }
}

/** 页面事件：输入框草稿、回车保存、失焦保存。 */
export const events = {
  input(e) { if (e.target.id === "cp-key") { draft = e.target.value; if (keyErr) showKeyErr(""); } else recordSnip(e.target); },
  change(e) { recordSnip(e.target, e.target.tagName === "SELECT"); },
  keydown(e) { if (e.target.id === "cp-key" && e.key === "Enter") { e.preventDefault(); e.target.blur(); } },
  focusout(e) { if (e.target.id === "cp-key") saveKey(); },
};
