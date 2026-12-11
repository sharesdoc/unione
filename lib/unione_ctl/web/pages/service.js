/* 服务页（概览 + 服务合并）：应用状态 → 大模型服务（含测试）→ 依赖（Docker 与各容器）→ 设置（开机自启、端口）。
 * 沿用其他页的分组卡片样式（.grp*）。
 * 接口：概览（服务卡、容器明细）、读取与自启/端口保存、服务启停重启（app.js 的 svc 动作）、
 *       容器启停重启、启动 Docker、仅看是否已设置访问密钥、
 *       POST /api/services/{name}/test（服务名端到端测试，访问密钥只在后端使用，不返回页面）。
 * 卸载入口已从页面移除（命令行 unione uninstall 与后端接口保留）。 */
import { get, put, post, ApiError } from "../api.js";
import { esc, NAMES, toast, $ } from "../ui.js";
import { shell, svcView, svcButtons } from "../shell.js";

let ov = null;            // /api/overview 响应
let data = null;          // /api/service 响应
let hasKey = true;        // 是否已设置访问密钥（/api/access 的 key_masked 非空）
let portDraft = null;     // 端口输入框未保存的草稿（轮询刷新时保留）
let portErr = "";         // 端口错误行
let portBusy = false;     // 端口保存并重启中
let restarting = false;   // “重启服务”进行中
let asBusy = false;       // 开机自启保存中
let contBusy = "";        // 正在执行的容器动作 "服务名|动作"
let tests = {};           // 服务名 → {busy:bool, ok?:bool, text?:string}；测试状态只在内存，离开页面清空
// ：离开页面时旧的异步结果一律丢弃（同 models.js 的 gen/alive 模式）
let gen = 0;
let alive = false;

/** 读取概览、服务配置与访问密钥是否存在（进入页面及状态变化时）。 */
export async function load() {
  const g = gen;
  alive = true;
  const [o, s, a] = await Promise.all([get("/api/overview"), get("/api/service"), get("/api/access").catch(() => null)]);
  if (g !== gen) return;
  ov = o; data = s; hasKey = a ? !!a.key_masked : true;
}

/** 离开页面：丢弃草稿、错误与测试状态；递增 gen 使在途请求的结果作废。 */
export function leave() {
  gen++; alive = false; portDraft = null; portErr = ""; tests = {}; contBusy = ""; asBusy = false; restarting = false;
}

/** 的 hold 模式：有端口草稿、焦点在端口框、或有进行中的操作/测试时，app.js 暂缓整页刷新，避免吞掉点击与冲掉草稿。 */
export function hold() {
  const a = document.activeElement;
  return portDraft !== null || portBusy || restarting || asBusy || !!contBusy
    || Object.values(tests).some((t) => t.busy) || (!!a && a.id === "port");
}

// ---------------------------------------------------------------- 展示辅助
const CONT_STATE = {
  running: ["ok", "运行中"], starting: ["warn", "启动中"], restarting: ["warn", "重启中"], stopping: ["warn", "停止中"],
  stopped: ["err", "已停止"], error: ["err", "异常"], missing: ["unk", "未创建"], unknown: ["unk", "未知"],
};
// 每一项一行通俗说明（说明它提供什么、解决什么问题）。参照 compose/unione_proxy.py、docker-compose.unione.yml、sync.py、scanner.py 的实际职责。
const SVC_DESC = {
  unione: "不分档的通用服务，把所有已配置的大模型汇在一起，按顺序调用",
  "unione-max": "最强档，给复杂任务用（对应 Opus 级模型）",
  "unione-mid": "中档，日常编码够用（对应 Sonnet 级模型）",
  "unione-min": "轻量档，快速低成本的小任务（对应 Haiku 级模型）",
};
const CONT_DESC = {
  "unione-proxy": "对外入口：统一改写错误、隐藏上游细节，Claude Code 等工具连的就是它",
  litellm: "把四个服务名路由到真实大模型，失败自动换下一个",
  db: "数据库（Postgres）：保存网关的访问密钥与调用记录",
};
const HEALTH_TX = { healthy: "健康", unhealthy: "不健康", starting: "健康检查中" };

/** docker 原始状态文案（如 “Up 3 hours (healthy)”）→ 中文运行时长；不是 Up 开头的原样返回。 */
function uptime(status) {
  const m = /^Up (.+?)(?: \(.*\))?$/.exec(status || "");
  if (!m) return status || "";
  const t = m[1].replace(/^About an? hour/, "约 1 小时").replace(/^About an? minute/, "约 1 分钟").replace(/^Less than a second/, "不到 1 秒")
    .replace(/(\d+) seconds?/, "$1 秒").replace(/(\d+) minutes?/, "$1 分钟").replace(/(\d+) hours?/, "$1 小时")
    .replace(/(\d+) days?/, "$1 天").replace(/(\d+) weeks?/, "$1 周").replace(/(\d+) months?/, "$1 个月");
  return "已运行 " + t;
}

/** 供应商/模型显示串：按成员 model_id 或模型名在服务卡成员里找供应商。 */
function viaOf(served) {
  if (!served) return "";
  for (const c of ov.services) for (const m of c.models) if (m.name === served) return `${m.provider_name} / ${m.name}`;
  return served;
}

/** 测试按钮不可用的原因（空串 = 可测）：网关未运行或未设置访问密钥。 */
function blockReason() {
  const run = shell.status.docker_running && data.state === "running";
  if (!run) return "网关未运行，无法测试";
  if (!hasKey) return "尚未设置访问密钥，请先在接入页设置";
  return "";
}

/** 一个对外服务名一行：服务名 + 首选大模型 | 状态 | 测试按钮；下一行显示测试结果。 */
function svcRow(c, block) {
  const t = tests[c.name] || {};
  const eff = c.models.filter((m) => m.enabled_effective);
  const pref = eff.find((m) => m.health.state !== "unavailable");
  const bad = eff.filter((m) => m.health.state === "unavailable");
  const n = c.available_count, tot = c.enabled_count;
  const prefTx = pref ? "首选：" + pref.provider_name + " / " + pref.name : tot ? "首选：暂无可用大模型" : "首选：未配置大模型";
  let cls, txt;
  if (!tot) { cls = "unk"; txt = "无大模型"; }
  else if (n === tot) { cls = "ok"; txt = `可用 ${n}/${tot}`; }
  else if (n > 0) { cls = "warn"; txt = `部分可用 ${n}/${tot}`; }
  else { cls = "err"; txt = `不可用 0/${tot}`; }
  // 不可用成员的原因与供应商报错摘要（health.detail）作为悬停文字
  const tip = bad.map((m) => `${m.provider_name} / ${m.name}：${m.health.reason || "不可用"}${m.health.detail ? "\n" + m.health.detail : ""}`).join("\n\n");
  const res = t.busy ? '<span class="testing-tx" role="status">正在测试...</span>'
    : t.text ? `<span class="${t.ok ? "ok-t" : "err-t2"}" role="status">${esc(t.text)}</span>` : "";
  return `<div class="grp-item${t.busy ? " testing" : ""}"${t.busy ? ` style="--wd:-${Date.now() % 1600}ms"` : ""}><div class="grp-row svcrow" data-svc="${esc(c.name)}">
    <div class="grp-k"><span class="mono">${esc(c.name)}</span><small>${esc(SVC_DESC[c.name] || "")}</small></div>
    <div class="svc-st"><span class="st ${cls}"${tip ? ` title="${esc(tip)}"` : ""}><i class="dot ${cls}"></i>${txt}</span><small class="sub" title="${esc(prefTx)}">${esc(prefTx)}</small></div>
    <div class="act"><button class="btn ${t.busy ? "busy" : ""}" data-act="test-svc" data-v="${esc(c.name)}" ${block || t.busy ? "disabled" : ""} ${block ? `title="${esc(block)}"` : ""}>${t.busy ? "测试中" : "测试"}</button></div>
    ${res ? `<div class="svc-res">${res}</div>` : ""}</div></div>`;
}

/** 一个容器一行：真实容器名（+ 所属组/运行时长）| 状态与健康 | 启动/停止/重启。 */
function contRow(c, dockerOn) {
  const [cls, txt] = CONT_STATE[c.state] || CONT_STATE.unknown;
  const h = HEALTH_TX[c.health] ? `（${HEALTH_TX[c.health]}）` : "";
  const busy = (a) => contBusy === c.service + "|" + a;
  const btn = (act, label, on) => `<button class="btn ${busy(act) ? "busy" : ""}" data-act="cont" data-v="${esc(c.service)}|${act}" ${!dockerOn || !on || contBusy ? "disabled" : ""}>${label}</button>`;
  const stopped = c.state === "stopped" || c.state === "error" || c.state === "missing";
  return `<div class="grp-item"><div class="grp-row">
    <div class="grp-k"><span class="mono">${esc(c.name)}</span><small>${esc(CONT_DESC[c.service] || "")}</small></div>
    <div class="svc-st"><span class="st ${cls}"${c.status ? ` title="${esc(c.status)}"` : ""}><i class="dot ${cls}"></i>${txt}${h}</span>${c.status && uptime(c.status).startsWith("已运行") ? `<small class="sub">${esc(uptime(c.status))}</small>` : ""}</div>
    <div class="act svc-act">${btn("start", "启动", stopped && c.state !== "missing")}${btn("stop", "停止", c.state !== "stopped" && c.state !== "missing")}${btn("restart", "重启", c.state !== "stopped" && c.state !== "missing")}</div></div></div>`;
}

/** 返回服务页内容 HTML。 */
export function view() {
  const docker = shell.status.docker_running;
  const [cls, txt] = svcView(data.state, docker), b = svcButtons(data.state, docker);
  const op = data.last_op, opFail = op && !op.ok && ["install", "reinstall"].includes(op.op) ? op.message : "";
  const block = blockReason();
  const pv = portDraft !== null ? portDraft : data.port;
  const off = !docker;
  const details = ov.container_details || [];
  const conts = details.length ? details.map((c) => contRow(c, docker)).join("")
    : `<div class="grp-item"><div class="grp-row"><div class="grp-k" style="color:var(--tx3)">${docker ? "未发现容器（服务可能尚未安装）" : "Docker 未运行，无法读取容器"}</div></div></div>`;
  return `<div class="acc">
  <section class="grp"><h3 class="grp-title">应用状态</h3><div class="grp-card">
    <div class="grp-item"><div class="grp-row"><div class="grp-k">运行状态<small>${ov.app.sync.state === "pending" ? "配置变更待生效；" : ""}UniOne 网关是否在工作，启动、停止、重启都在这里</small></div>
      <div class="svc-st"><span class="st ${cls}"><i class="dot ${cls}"></i>${esc(txt)}</span></div>
      <div class="act svc-act"><button class="btn" data-act="svc" data-v="start" ${b.start ? "" : "disabled"}>启动</button><button class="btn" data-act="svc" data-v="stop" ${b.stop ? "" : "disabled"}>停止</button><button class="btn" data-act="svc" data-v="restart" ${b.restart ? "" : "disabled"}>重启</button></div></div>
      ${opFail ? `<div class="grp-err" role="alert">${esc(opFail)}</div>` : ""}</div>
  </div></section>
  <section class="grp"><div class="grp-head"><h3 class="grp-title">大模型服务</h3><button class="btn" data-act="test-all" ${block || Object.values(tests).some((t) => t.busy) ? "disabled" : ""} ${block ? `title="${esc(block)}"` : ""}>全部测试</button></div>
    <div class="grp-card">${ov.services.map((c) => svcRow(c, block)).join("")}</div>
    ${block ? `<p class="grp-foot" role="status">${esc(block)}。</p>` : '<p class="grp-foot">测试会用访问密钥经本机网关真实发送一条最小请求（max_tokens=1），会产生极少量的上游调用。</p>'}</section>
  <section class="grp"><h3 class="grp-title">依赖</h3><div class="grp-card">
    <div class="grp-item"><div class="grp-row"><div class="grp-k">Docker<small>运行下面三个容器的容器引擎，未运行时网关无法工作</small></div>
      <div class="svc-st"><span class="st ${docker ? "ok" : "err"}"><i class="dot ${docker ? "ok" : "err"}"></i>${docker ? "运行中" : "未运行"}</span></div>
      <div class="act svc-act">${docker ? "" : `<button class="btn pri ${shell.startingDocker ? "busy" : ""}" data-act="docker-up" ${shell.startingDocker ? "disabled" : ""}>${shell.startingDocker ? "正在启动…" : "启动 Docker"}</button>`}</div></div></div>
    ${conts}</div></section>
  <section class="grp"><h3 class="grp-title">设置</h3><div class="grp-card">
    <div class="grp-item"><div class="grp-row"><label class="grp-k" for="autostart">开机自启<small>登录系统后自动启动 UniOne，不用每次手动打开</small></label>
      <div class="grp-c"><label class="sw"><input type="checkbox" id="autostart" ${data.autostart ? "checked" : ""} ${asBusy ? "disabled" : ""} aria-label="开机自启"></label></div></div></div>
    <div class="grp-item"><div class="grp-row"><label class="grp-k" for="port">端口<small>Claude Code 等工具连接 UniOne 用的本机端口，修改后回车保存并重启网关</small></label>
      <div class="grp-c portc"><input type="text" inputmode="numeric" id="port" class="mono" value="${esc(pv)}" aria-label="端口" ${portErr ? 'aria-invalid="true"' : ""} ${off || portBusy || restarting ? "disabled" : ""}>
      <button class="btn ${restarting ? "busy" : ""}" data-act="restart-svc" ${off || portBusy || restarting || !b.restart ? "disabled" : ""}>${restarting ? "重启中…" : portBusy ? "保存中…" : "重启服务"}</button></div></div>
      ${portErr ? `<div class="grp-err" role="alert">${esc(portErr)}</div>` : ""}</div>
  </div></section></div>`;
}

/** 无状态变化的轮询周期：只静默同步开机自启与端口（命令行改动后开关自动变化），不重绘整页，不冲掉草稿。 */
export async function tick() {
  const g = gen;
  let s;
  try { s = await get("/api/service"); } catch (e) { return; }
  if (g !== gen || !data) return;
  data.autostart = s.autostart; data.port = s.port;
  const sw = $("#autostart");
  if (sw && !asBusy && sw.checked !== s.autostart) sw.checked = s.autostart;
  const p = $("#port");
  if (p && portDraft === null && document.activeElement !== p && !portBusy && p.value !== String(s.port)) p.value = s.port;
}

/** 单个服务名测试：置忙碌 → 调后端 → 离开页面则丢弃结果。 */
async function runTest(name) {
  const g = gen;
  tests[name] = { busy: true };
  shell.repaint();
  let r;
  try {
    r = await post(`/api/services/${encodeURIComponent(name)}/test`, undefined, { rev: false, timeout: 70000 });
  } catch (e) {
    if (g !== gen) return;
    tests[name] = { ok: false, text: e instanceof ApiError && e.status ? e.message : "测试请求失败" };
    if (alive) shell.repaint();
    return;
  }
  if (g !== gen) return;   // 已离开本页：不再更新
  if (r.ok) {
    const via = viaOf(r.served_model);
    tests[name] = { ok: true, text: `通过（耗时 ${r.ms} 毫秒${via ? "，实际由 " + via + " 响应" : ""}）` };
  } else tests[name] = { ok: false, text: r.error || "测试未通过" };
  if (alive) shell.repaint();
}

export const actions = {
  "test-svc": (el) => runTest(el.dataset.v),
  "test-all": async () => { await Promise.all(NAMES.map(runTest)); },
  /** 容器启动/停止/重启（，阻塞至稳定，最长约 90 秒）。 */
  cont: async (el) => {
    const g = gen;
    const [name, act] = el.dataset.v.split("|");
    contBusy = name + "|" + act; shell.repaint();
    try {
      const r = await post(`/api/dependencies/containers/${encodeURIComponent(name)}/actions/${act}`, undefined, { rev: false, timeout: 150000 });
      toast(`${name} ${{ start: "已启动", stop: "已停止", restart: "已重启" }[act]}${r && r.detail ? "。" + r.detail : ""}`);
    } catch (e) {
      if (e instanceof ApiError) { if (e.status) toast(e.message); } else throw e;
    } finally { contBusy = ""; }
    if (g === gen) await shell.reload();
  },
  /** 重启服务（restart）：按钮显示“重启中…”，完成后 toast 结果。 */
  "restart-svc": async () => {
    const g = gen;
    restarting = true; shell.repaint();
    try {
      await post("/api/service/actions/restart", undefined, { rev: false, timeout: 150000 });
      toast("服务已重启");
    } catch (e) {
      if (e instanceof ApiError) { if (e.status) toast("重启失败：" + e.message); } else throw e;
    } finally { restarting = false; }
    if (g === gen) await shell.reload();
  },
};

/** 保存端口（202 后台重启）：校验失败/被占用时输入框标红并显示原因，不自动换端口。 */
async function savePort() {
  const el = $("#port");
  if (!el || portBusy || el.disabled) return;
  const raw = el.value.trim();
  if (raw === String(data.port) && !portErr) { portDraft = null; return; }
  portDraft = raw;
  if (!/^\d+$/.test(raw) || +raw < 1024 || +raw > 65535) { portErr = "端口须为 1024-65535 的整数"; shell.repaint(); return; }
  if (raw === String(data.port)) { portErr = ""; portDraft = null; shell.repaint(); return; }
  const g = gen, n = +raw, started = Date.now() - 2000;
  portBusy = true; portErr = ""; shell.repaint();
  try {
    await put("/api/service", { port: n });
    // 202：后台重启中；轮询最近一次操作结果，最长约 90 秒
    let res = null;
    for (let i = 0; i < 60 && !res; i++) {
      await new Promise((r) => setTimeout(r, 1500));
      if (g !== gen) return;   // 离开页面：停止本页轮询
      const s = await get("/api/service");
      if (s.last_op && s.last_op.op === "set_port" && new Date(s.last_op.at).getTime() >= started) res = s.last_op;
    }
    if (res && res.ok) { toast(`端口已改为 ${n}，服务已重启`); portDraft = null; }
    else portErr = res ? res.message : "端口修改超时，请查看服务状态";
  } catch (e) {
    if (e instanceof ApiError) { if (e.status) portErr = e.message; } else throw e;
  } finally { if (g === gen) portBusy = false; }
  if (g === gen) await shell.reload();
}

/** 开机自启开关：点击即调用保存接口；失败时开关回到原位并提示原因。 */
async function toggleAutostart(t) {
  const g = gen, want = t.checked;
  asBusy = true; t.disabled = true;
  try {
    await put("/api/service", { autostart: want });
    data.autostart = want;
    toast("开机自启已" + (want ? "开启" : "关闭"));
  } catch (e) {
    t.checked = !want;   // 回到原位
    if (e instanceof ApiError) { if (e.status) toast(e.message); } else throw e;
  } finally { asBusy = false; if (t.isConnected) t.disabled = false; }
  if (g === gen) await shell.reload();
}

export const events = {
  change(e) { if (e.target.id === "autostart") toggleAutostart(e.target); },
  input(e) { if (e.target.id === "port") portDraft = e.target.value; },
  keydown(e) { if (e.target.id === "port" && e.key === "Enter") { e.preventDefault(); e.target.blur(); } },
  focusout(e) { if (e.target.id === "port") savePort(); },
};
