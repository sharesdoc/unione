/* 标题栏右端的界面语言开关：中国国旗 / 美国国旗两枚内联 SVG，macOS 分段控件（药丸）样式。
 * 点击立即切换：先把选择写入配置（PUT /api/settings/ui-lang，菜单栏随概览轮询同步），再整页重载，
 * 让所有文案、<html lang>、Accept-Language 一并换成新语言。
 * 右键 = 恢复“跟随系统”，不占界面位置（提示放在控件的 aria-description 里）。 */
import { put, ApiError } from "./api.js";
import { lang, t } from "./i18n.js";
import { toast } from "./ui.js";

/** 正五角星多边形顶点串。cx,cy 中心；r 外接圆半径；rot 旋转角（度，0 = 一角朝上）。 */
function star(cx, cy, r, rot = 0) {
  const pts = [];
  for (let i = 0; i < 10; i++) {
    const a = ((rot - 90 + i * 36) * Math.PI) / 180, rr = i % 2 ? r * 0.382 : r;
    pts.push((cx + rr * Math.cos(a)).toFixed(2) + "," + (cy + rr * Math.sin(a)).toFixed(2));
  }
  return `<polygon points="${pts.join(" ")}"/>`;
}

/** 中华人民共和国国旗：3:2；大星中心 (5,5) 半径 3，四颗小星半径 1 且各有一角正对大星中心（30x20 网格）。 */
function flagCN() {
  const small = [[10, 2], [12, 4], [12, 7], [10, 9]].map(([x, y]) =>
    star(x, y, 1, (Math.atan2(5 - y, 5 - x) * 180) / Math.PI + 90)).join("");
  return `<svg viewBox="0 0 30 20" width="18" height="12" aria-hidden="true" focusable="false"><rect width="30" height="20" fill="#EE1C25"/>
    <g fill="#FFFF00">${star(5, 5, 3)}${small}</g></svg>`;
}

/** 美国国旗（简化）：19:10；13 道红白条，蓝色星区 7.6x5.385，用 5/4 交错的小圆点代替 50 颗星。 */
function flagUS() {
  const h = 10 / 13;
  let stripes = "";
  for (let i = 0; i < 13; i += 2) stripes += `<rect y="${(i * h).toFixed(3)}" width="19" height="${h.toFixed(3)}" fill="#B22234"/>`;
  let dots = "";
  for (let row = 0; row < 5; row++) {
    const n = row % 2 ? 4 : 5, x0 = row % 2 ? 1.5 : 0.8;
    for (let c = 0; c < n; c++) dots += `<circle cx="${(x0 + c * 1.4).toFixed(2)}" cy="${(0.8 + row).toFixed(2)}" r="0.34"/>`;
  }
  return `<svg viewBox="0 0 19 10" width="22.8" height="12" aria-hidden="true" focusable="false"><rect width="19" height="10" fill="#fff"/>${stripes}
    <rect width="7.6" height="${(7 * h).toFixed(3)}" fill="#3C3B6E"/><g fill="#fff">${dots}</g></svg>`;
}

const ITEMS = [["zh", "简体中文", flagCN], ["en", "English", flagUS]];

/**
 * 保存语言（null = 跟随系统）并重载页面；保存失败时只提示、不重载。
 * @param {string|null} value "zh" | "en" | null
 */
async function choose(value) {
  try {
    await put("/api/settings/ui-lang", { lang: value }, { rev: false });
  } catch (e) {
    if (e instanceof ApiError && e.status) toast(e.message);
    return;
  }
  // ?lang= 调试覆盖优先于已保存值：切换时去掉，否则重载后看不到变化
  const u = new URL(location.href);
  u.searchParams.delete("lang");
  const next = u.pathname + u.search + u.hash;
  if (next === location.pathname + location.search + location.hash) location.reload(); else location.replace(next);
}

/** 渲染开关并挂事件（启动时调用一次）。 */
export function initLangSwitch() {
  const box = document.getElementById("langsw");
  if (!box) return;
  box.setAttribute("aria-label", t("lang.aria"));
  box.setAttribute("aria-description", t("lang.hint"));
  box.innerHTML = ITEMS.map(([code, name, flag]) =>
    `<button type="button" role="radio" data-lang="${code}" title="${name}" aria-label="${name}" aria-checked="${code === lang}" tabindex="${code === lang ? 0 : -1}">${flag()}</button>`).join("");
  box.addEventListener("click", (e) => {
    const b = e.target.closest("button[data-lang]");
    if (b && b.dataset.lang !== lang) choose(b.dataset.lang);
  });
  box.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    const other = box.querySelector(`button[data-lang]:not([data-lang="${lang}"])`);
    if (other) choose(other.dataset.lang);
  });
  box.addEventListener("contextmenu", (e) => { e.preventDefault(); choose(null); });
}
