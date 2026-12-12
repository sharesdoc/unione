/* 壳层：左栏导航（hash 路由）、标题栏服务菜单、横幅、断开/失效覆盖层、3 秒状态轮询、事件分发。
 * 页面模块约定：export load()（读接口）、view()（返回 HTML 串）、actions（data-act 处理表）、
 * 可选 after(main)（渲染后处理）、tick()（每次轮询无变化时的附带工作）、leave()（离开页面清理内存）、events（change/keydown 等）。 */
import { get, post, session, bus, ApiError } from "./api.js";
import { $, $$, esc, toast, withBusy } from "./ui.js";
import { shell } from "./shell.js";
import { t } from "./i18n.js";
import { initLangSwitch } from "./langswitch.js";
import * as models from "./pages/models.js";
import * as routes from "./pages/routes.js";
import * as access from "./pages/access.js";
import * as service from "./pages/service.js";
import * as logs from "./pages/logs.js";

/** 分类顺序固定：服务、模型、路由、接入、日志 (概览并入服务、日志独立）。图标为线条 SVG 路径。 */
const PAGES = [
  ["service", t("nav.service"), "#af52de", '<circle cx="12" cy="12" r="3"/><path d="M12 3v3M12 18v3M3 12h3M18 12h3M5.6 5.6l2.1 2.1M16.3 16.3l2.1 2.1M18.4 5.6l-2.1 2.1M7.7 16.3l-2.1 2.1"/>', service],
  ["models", t("nav.models"), "#0a84ff", '<path d="M12 3l8 4.5v9L12 21l-8-4.5v-9L12 3zM4 7.5l8 4.5 8-4.5M12 12v9"/>', models],
  ["routes", t("nav.routes"), "#ff9f0a", '<path d="M3 7h12M3 17h12M17 4l4 3-4 3M17 14l4 3-4 3"/>', routes],
  ["access", t("nav.access"), "#30b050", '<path d="M9 12a3 3 0 1 0 0-.01M12 12h9M18 12v3M21 12v2"/>', access],
  ["logs", t("nav.logs"), "#8e8e93", '<path d="M6 3h9l4 4v14H6zM9 12h7M9 16h7M9 8h3"/>', logs],
];
const BY_NAME = Object.fromEntries(PAGES.map((p) => [p[0], p]));

let current = "service";   // 当前页名
let navSeq = 0;             // 导航序号：丢弃过期的异步结果
let banner = "";            // 端口被占用横幅文本（空表示不显示）
let lastChanges = null;     // 上一次轮询结果
let deferred = false;       // 因输入框正在编辑而延后的刷新
let polling = false;

const mod = () => BY_NAME[current][4];

// ---------------------------------------------------------------- 渲染
function renderSide() {
  $("#side").innerHTML = PAGES.map((p) => `<button data-act="goto" data-v="${p[0]}" ${current === p[0] ? 'aria-current="page"' : ""}>
    <span class="ico" style="background:${p[2]}"><svg viewBox="0 0 24 24">${p[3]}</svg></span><span class="lb">${p[1]}</span></button>`).join("");
}

/** 端口占用横幅：只在服务未运行且最近一次操作失败原因含“占用”时出现，文字取服务端已脱敏的原因。 */
function bannerHtml() {
  if (!banner) return "";
  return `<div class="banner err" role="alert"><span class="dot err"></span><div class="grow"><strong>${esc(banner)}</strong></div>${
    current === "service" ? "" : `<button class="btn sm" data-act="goto" data-v="service">${esc(t("banner.goto_service"))}</button>`}</div>`;
}

function paint() {
  const main = $("#main"), top = main.scrollTop, p = BY_NAME[current];
  main.innerHTML = `<h2>${p[1]}</h2>${bannerHtml()}${p[4].view()}`;
  main.scrollTop = top;
  if (p[4].after) p[4].after(main);
}

function showSkeleton() {
  $("#main").innerHTML = `<h2>${BY_NAME[current][1]}</h2><div class="card"><div class="row"><div class="skel" style="width:60%"></div></div><div class="row"><div class="skel" style="width:80%"></div></div><div class="row"><div class="skel" style="width:40%"></div></div></div>`;
}

function showError(e) {
  $("#main").innerHTML = `<h2>${BY_NAME[current][1]}</h2><div class="card"><div class="empty"><b>${esc(t("err.load_failed"))}</b>${esc(e.message || "")}<div style="margin-top:10px"><button class="btn" data-act="retry">${esc(t("retry"))}</button></div></div></div>`;
}

/**
 * 读取并渲染当前页。
 * @param {boolean} first true 表示切换页面（先显示骨架）；false 为轮询/写操作后的就地刷新（保留滚动位置）
 */
async function show(first) {
  const my = ++navSeq;
  if (first) { showSkeleton(); renderSide(); }
  try {
    await Promise.all([mod().load(), refreshBanner()]);
  } catch (e) {
    if (my !== navSeq) return;
    if (e instanceof ApiError && e.status === 0) return;   // 断开由覆盖层处理
    if (first || !$("#main .card")) showError(e); else if (e instanceof ApiError) toast(e.message);
    return;
  }
  if (my !== navSeq) return;
  paint();
}

/** 服务未运行时读服务配置判断是否因端口被占用而未启动，决定横幅。 */
async function refreshBanner() {
  const st = shell.status;
  if (st.docker_running && ["stopped", "error"].includes(st.service_state)) {
    try {
      const s = await get("/api/service");
      // 端口占用判断依赖后端 detail 文案（中文含“占用”，英文含 in use / occupied）；结尾由前端按语言补
      banner = /占用|in use|occupied/i.test(s.detail || "") ? s.detail.replace(/[,，]?\s*(服务未启动|service (is )?not (started|running))\.?$/i, "") + t("banner.not_started") : "";
    } catch (e) { banner = ""; }
  } else banner = "";
}

// ---------------------------------------------------------------- 轮询（每 3 秒）
async function tick() {
  if (document.hidden || polling) return;
  polling = true;
  const seq = session.writeSeq;
  try {
    const ch = await get("/api/changes");
    if (seq !== session.writeSeq) return;          // 请求期间发生过写操作：结果可能过期，丢弃
    session.rev = ch.revision;
    const changed = !lastChanges || ["revision", "health_rev", "service_state", "docker_running"].some((k) => lastChanges[k] !== ch[k]);
    const first = lastChanges === null;
    lastChanges = ch;
    shell.status = ch;
    if (ch.docker_running) shell.startingDocker = false;
    if (changed && !first) {
      if (editing() || (mod().hold && mod().hold())) deferred = true; else await show(false);
    } else if (mod().tick) await mod().tick();
    // 延后的刷新在 hold 解除（草稿保存/清除）后由轮询补做
    if (deferred && !changed && !editing() && !(mod().hold && mod().hold())) { deferred = false; await show(false); }
  } catch (e) {
    /* 网络错误已由 api.js 发出 down 事件；其余忽略，下个周期重试 */
  } finally { polling = false; }
}

/** 焦点在内容区文本输入框里（含未保存输入）时不刷新，避免丢失输入；失焦后补刷新。 */
function editing() {
  const a = document.activeElement;
  return !!a && $("#main").contains(a) && (a.tagName === "INPUT" && a.type !== "checkbox" || a.tagName === "TEXTAREA");
}

/** 公共：写操作之后重读当前页与壳层状态。 */
async function reload() {
  await tick0();
  await show(false);
}
async function tick0() {
  try {
    const ch = await get("/api/changes");
    session.rev = ch.revision; lastChanges = ch; shell.status = ch;
    if (ch.docker_running) shell.startingDocker = false;
  } catch (e) { /* 忽略 */ }
}

// ---------------------------------------------------------------- 导航
async function go(name, opt = {}) {
  if (!BY_NAME[name]) name = "service";
  if (mod().leave && name !== current) mod().leave();
  current = name;
  if (opt.focus && BY_NAME[name][4].focusModel) BY_NAME[name][4].focusModel(opt.focus);
  if (location.hash !== "#/" + name) history.replaceState(null, "", "#/" + name);
  await show(true);
}

// ---------------------------------------------------------------- 全局动作
const globalActions = {
  goto: (el) => go(el.dataset.v),
  retry: () => show(true),
  /** 红色标记跳转：先确认大模型仍存在，再跳模型页并高亮（服务、路由页使用）。 */
  gomodel: async (el) => {
    const id = el.dataset.v;
    try { await get("/api/models/" + encodeURIComponent(id)); } catch (e) { if (e instanceof ApiError && e.status === 404) { toast(t("toast.model_gone")); await show(false); return; } }
    await go("models", { focus: id });
  },
  /** 启动/停止/重启服务（菜单与服务页共用，阻塞至稳定）。 */
  svc: (el) => withBusy(el, async () => {
    const act = el.dataset.v;
    await post("/api/service/actions/" + act, undefined, { rev: false, timeout: 150000 });
    toast(t("toast.svc_" + act));
    await reload();
  }),
  "docker-up": () => shell.startDocker(),
};

shell.reload = reload;
shell.repaint = paint;
shell.go = go;
/** 启动 Docker：按钮显示“正在启动…”，直到轮询看到 Docker 运行（最长 90 秒）。 */
shell.startDocker = async () => {
  shell.startingDocker = true;
  if (current === "service") paint();
  try {
    await post("/api/dependencies/docker/start", undefined, { rev: false });
    setTimeout(() => { if (shell.startingDocker) { shell.startingDocker = false; if (current === "service") paint(); } }, 90000);
  } catch (e) {
    shell.startingDocker = false;
    if (e instanceof ApiError && e.status) toast(e.message);
    if (current === "service") paint();
  }
};

document.addEventListener("click", async (e) => {
  const t = e.target.closest("[data-act]");
  if (!t) return;
  if (t.tagName === "INPUT") return;   // 开关等输入控件走 change 事件
  const fn = (mod().actions || {})[t.dataset.act] || globalActions[t.dataset.act];
  if (fn) await fn(t, e);
});

// 事件转发给当前页（change、keydown、focusout、拖动等）
for (const type of ["change", "input", "keydown", "focusout", "dragstart", "dragover", "drop", "dragend"]) {
  document.addEventListener(type, (e) => {
    const h = mod().events && mod().events[type];
    if (h) h(e);
    // 页面声明 hold（如接入页自定义表单有未保存草稿）时，失焦后也不补刷新，避免点击保存的按钮被替换
    if ((type === "focusout" || type === "dragend") && deferred) setTimeout(() => { if (!editing() && !(mod().hold && mod().hold())) { deferred = false; show(false); } }, 0);
  });
}

// ---------------------------------------------------------------- 断开 / 失效覆盖层
let down = false;
bus.addEventListener("down", () => {
  if (down) return;
  down = true;
  const o = $("#overlay");
  o.innerHTML = `<div><div class="big">${esc(t("overlay.down"))}</div><button class="btn pri" id="retryconn">${esc(t("overlay.retry"))}</button></div>`;
  o.hidden = false;
  $("#retryconn").onclick = () => tick();
});
bus.addEventListener("up", () => {
  if (!down) return;
  down = false;
  $("#overlay").hidden = true;
  lastChanges = null; show(false);
});
bus.addEventListener("expired", () => {
  const o = $("#overlay");
  o.innerHTML = `<div><div class="big">${esc(t("overlay.expired"))}</div></div>`;
  o.hidden = false;
});

// ---------------------------------------------------------------- 启动
window.addEventListener("hashchange", () => { const n = location.hash.replace(/^#\//, ""); if (n !== current) go(n); });
document.addEventListener("visibilitychange", () => { if (!document.hidden) tick(); });
(async function start() {
  $("#side").setAttribute("aria-label", t("nav.aria"));
  initLangSwitch();
  const n = location.hash.replace(/^#\//, "");
  current = BY_NAME[n] ? n : "service";
  renderSide();
  await tick0();
  await show(true);
  setInterval(tick, 3000);
})();
