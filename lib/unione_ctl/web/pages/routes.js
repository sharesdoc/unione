/* P-03 路由：全局策略 → 四张大模型服务卡（拖动排序 + 置顶 + 添加/移除；没有上移/下移按钮）。
 * 接口：读取、策略、整体保存顺序（批量添加也走它）、置顶、移除。 */
import { get, put, post, del, ApiError } from "../api.js";
import { esc, protoColsHtml, iconBtn, markHtml, toast, withBusy, openDlg, $$ } from "../ui.js";
import { shell } from "../shell.js";
import { t } from "../i18n.js";

let data = null;        // 
let drag = null;        // 正在拖动的行 {n, i}
let refocus = null;     // 渲染后需要恢复焦点的手柄 "服务|大模型id"
let queue = Promise.resolve();   // 顺序化保存：避免连续 Alt+↑/↓ 时并发请求撞 expected_revision

/** 读取策略、四张服务卡成员与可添加目录。 */
export async function load() { data = await get("/api/routes"); }

/** 返回路由页内容 HTML。 */
export function view() {
  const rand = data.policy.mode === "random";
  const cards = data.services.map((s) => {
    const rows = s.members.map((m, i) => `<div class="rrow" draggable="true" data-n="${esc(s.name)}" data-i="${i}" data-mid="${esc(m.model_id)}">
      <button class="grip" data-grip="${esc(s.name)}|${esc(m.model_id)}" aria-label="${esc(t("routes.grip_aria", { name: m.name }))}" title="${esc(t("routes.grip"))}">⋮⋮</button><span class="idx">${i + 1}</span>
      <span class="nm" title="${esc(m.name)}">${esc(m.name)}</span><span class="pvd">${esc(m.provider_name)}</span><span class="pr">${protoColsHtml(m.protocols, m.protocol, false, m.protocols_source === "provider")}</span>${markHtml(m.health, m.model_id)}
      <span class="act">${iconBtn("pin", t("routes.pin", { name: m.name }), "pin", { n: s.name, v: m.model_id }, { disabled: i === 0 })}${iconBtn("rm", t("routes.rm", { name: m.name }), "rm", { n: s.name, v: m.model_id }, { cls: "dan" })}</span></div>`).join("");
    return `<div class="card ${rand ? "rand" : ""}"><div class="card-h"><span class="t mono">${esc(s.name)}</span><span class="badge">${s.members.length}</span><span class="grow"></span>
      <button class="btn sm" data-act="addmem" data-v="${esc(s.name)}">${esc(t("routes.add"))}</button></div>
      ${s.members.length ? `<div class="rhd"><span></span><span></span><span>${esc(t("routes.h_model"))}</span><span>${esc(t("routes.h_provider"))}</span><span class="pr"><span class="pcs"><span class="pc"><b class="pch">Anthropic</b></span><span class="pc"><b class="pch">OpenAI</b></span></span></span><span>${esc(t("routes.h_status"))}</span><span></span></div><div data-list="${esc(s.name)}">${rows}</div>` : `<div class="mrow empty-r">${esc(t("empty_models"))}</div>`}</div>`;
  }).join("");
  return `<div class="card"><div class="row"><div class="k">${esc(t("routes.policy"))}</div><div class="v"></div>
    <div class="seg" role="group" aria-label="${esc(t("routes.policy"))}"><button data-act="policy" data-v="sequential" aria-pressed="${!rand}">${esc(t("routes.sequential"))}</button><button data-act="policy" data-v="random" aria-pressed="${rand}">${esc(t("routes.random"))}</button></div></div></div>
    <div class="gh" style="margin-top:18px">${esc(t("routes.services"))}</div>${cards}`;
}

/** 渲染后恢复键盘移动后的手柄焦点。 */
export function after(main) {
  if (!refocus) return;
  const g = $$("[data-grip]", main).find((x) => x.dataset.grip === refocus);
  if (g) g.focus();
  refocus = null;
}

const svc = (n) => data.services.find((s) => s.name === n);

/** 把某服务的顺序改为 ids：先本地乐观重绘，再整体保存；失败回滚到服务端数据并提示。 */
function saveOrder(n, ids) {
  const s = svc(n), by = Object.fromEntries(s.members.map((m) => [m.model_id, m]));
  s.members = ids.map((id, i) => ({ ...by[id], index: i + 1 }));
  shell.repaint();
  queue = queue.then(async () => {
    try { await put(`/api/routes/${encodeURIComponent(n)}/members`, { members: ids }); toast(t("routes.order_saved")); }
    catch (e) { if (e instanceof ApiError) { if (e.status) toast(e.message); } else throw e; await shell.reload(); }
  });
  return queue;
}

export const actions = {
  /** 切换全局策略，立即保存。 */
  policy: (el) => withBusy(el, async () => {
    if (el.dataset.v === data.policy.mode) return;
    await put("/api/routes/policy", { mode: el.dataset.v });
    toast(t(el.dataset.v === "random" ? "routes.policy_random" : "routes.policy_sequential"));
    await shell.reload();
  }),
  /** 置顶。 */
  pin: (el) => withBusy(el, async () => {
    await post(`/api/routes/${encodeURIComponent(el.dataset.n)}/members/${encodeURIComponent(el.dataset.v)}/pin`);
    toast(t("routes.pinned")); await shell.reload();
  }),
  /** 移除。 */
  rm: (el) => withBusy(el, async () => {
    await del(`/api/routes/${encodeURIComponent(el.dataset.n)}/members/${encodeURIComponent(el.dataset.v)}`);
    toast(t("routes.removed")); await shell.reload();
  }),
  /** 添加：候选 = 已启用供应商下已启用且不在该服务名下的大模型，排成卡片矩阵，可多选，一次追加到末尾。
   * 不可用的灰色不可选；完全没有候选时不弹框，直接跳转模型页。
   * 卡片矩阵随弹框宽度自动换列，点卡片高亮选中；每张卡是 label 包隐藏复选框，
   * 选中态与键盘（Tab 聚焦、空格切换）由原生复选框提供。提交时整体保存“原成员 + 所选（按矩阵顺序）”，
   * 提交前重取最新成员再拼接，只发一个保存请求。 */
  addmem: (el) => {
    const n = el.dataset.v, have = new Set(svc(n).members.map((m) => m.model_id));
    const cand = data.catalog.filter((m) => !have.has(m.model_id));
    if (!cand.length) { shell.go("models"); return; }
    const bad = (m) => (m.health || {}).state === "unavailable";
    const card = (m) => `<label class="pick ${bad(m) ? "dis" : ""}"${bad(m) ? ` title="${esc(t("routes.pick_bad"))}"` : ""}><input type="checkbox" name="model_id" value="${esc(m.model_id)}" ${bad(m) ? "disabled" : ""}><i class="pk-sel" aria-hidden="true"></i>
      <span class="pk-nm" title="${esc(m.name)}">${esc(m.name)}</span><span class="pk-pv">${esc(m.provider_name)}</span>${markHtml(m.health || { state: "unknown" }, null)}</label>`;
    openDlg({
      title: t("routes.add_title", { name: n }),
      body: `<p>${esc(t("routes.add_hint"))}</p><div class="picks" role="group" aria-label="${esc(t("routes.candidates"))}">${cand.map(card).join("")}</div>`,
      okText: t("add"),
      onOpen: (d) => { d.classList.add("wide"); d.addEventListener("close", () => d.classList.remove("wide"), { once: true }); },
      onSubmit: async (fd) => {
        const picked = fd.getAll("model_id");
        if (!picked.length) return t("routes.pick_none");
        // 提交前重取最新成员与候选：弹框打开期间别处可能改过该服务（轮询会把 expected_revision 刷到最新，
        // 用打开时的旧成员整体保存会把别处的改动静默覆盖）。已在服务里的跳过，已不在候选里（被停用/删除）的跳过。
        const fresh = await get("/api/routes");
        const now = fresh.services.find((s) => s.name === n).members.map((m) => m.model_id);
        const ok = new Set(fresh.catalog.map((m) => m.model_id)), cur = new Set(now);
        const ids = picked.filter((id) => ok.has(id) && !cur.has(id));
        if (!ids.length) { await shell.reload(); return t("routes.pick_stale"); }
        await put(`/api/routes/${encodeURIComponent(n)}/members`, { members: [...now, ...ids] });
        toast(t("routes.added", { n: ids.length })); await shell.reload();
      },
    });
  },
};

/** 拖动排序（原生 HTML5 DnD）：落下后一次性提交完整顺序；键盘用 Alt+↑/↓ 作等价操作。 */
export const events = {
  dragstart(e) {
    const r = e.target.closest && e.target.closest(".rrow"); if (!r) return;
    drag = { n: r.dataset.n, i: +r.dataset.i };
    r.classList.add("dragging"); e.dataTransfer.effectAllowed = "move"; e.dataTransfer.setData("text/plain", r.dataset.mid);
  },
  dragover(e) {
    const r = e.target.closest && e.target.closest(".rrow");
    if (!drag || !r || r.dataset.n !== drag.n) return;
    e.preventDefault();
    $$(".rrow.over").forEach((x) => x.classList.remove("over")); r.classList.add("over");
  },
  drop(e) {
    const r = e.target.closest && e.target.closest(".rrow");
    if (!drag || !r || r.dataset.n !== drag.n) return;
    e.preventDefault();
    const to = +r.dataset.i, from = drag.i, n = drag.n; drag = null;
    if (to === from) { shell.repaint(); return; }
    const ids = svc(n).members.map((m) => m.model_id);
    ids.splice(to, 0, ids.splice(from, 1)[0]);
    saveOrder(n, ids);
  },
  dragend() { drag = null; $$(".rrow.dragging,.rrow.over").forEach((x) => x.classList.remove("dragging", "over")); },
  keydown(e) {
    const g = e.target.closest && e.target.closest("[data-grip]");
    if (!g || !e.altKey || (e.key !== "ArrowUp" && e.key !== "ArrowDown")) return;
    e.preventDefault();
    const [n, id] = g.dataset.grip.split("|"), ids = svc(n).members.map((m) => m.model_id);
    const i = ids.indexOf(id), j = i + (e.key === "ArrowUp" ? -1 : 1);
    if (j < 0 || j >= ids.length) return;
    ids.splice(j, 0, ids.splice(i, 1)[0]);
    refocus = g.dataset.grip;
    saveOrder(n, ids);
  },
};

/** 拖动进行中不被轮询刷新打断（app.js 通过 hold 查询）。 */
export const hold = () => drag !== null;
