/* 界面语言（i18n）：zh / en 两种；取系统语言（navigator.languages[0]），以 zh 开头为中文，其余为英文。
 * 优先级：URL 参数 ?lang=en|zh（调试）> 已保存的界面语言（入口页 <meta name="unione-ui-lang">，由标题栏国旗开关写入配置）> 浏览器首选语言。
 * t(key, params)：按 {name} 占位符插值；params.n === 1 且存在 key_1 时（仅英文）取单数形式；缺英文回退中文再回退 key。
 * 词典放在 i18n-zh.js / i18n-en.js，两边键集必须一致。 */
import { ZH } from "./i18n-zh.js";
import { EN } from "./i18n-en.js";

/** 已保存的界面语言 "zh" | "en"；未设置（跟随系统）或非浏览器环境为 null。 */
function saved() {
  try {
    if (typeof document === "undefined") return null;
    const v = document.querySelector('meta[name="unione-ui-lang"]');
    const c = v && v.getAttribute("content");
    return c === "zh" || c === "en" ? c : null;
  } catch (e) { return null; }
}

/** 解析当前语言：URL 覆盖 > 已保存的界面语言 > 浏览器首选语言 > 中文（无 navigator 时，如 node 测试）。 */
function detect() {
  try {
    const q = typeof location !== "undefined" ? new URLSearchParams(location.search).get("lang") : null;
    if (q === "zh" || q === "en") return q;
  } catch (e) { /* 忽略 */ }
  const s = saved();
  if (s) return s;
  // 非浏览器环境（如 node 脚本/测试，无 document）没有“系统语言”信号：默认中文
  const l = typeof document !== "undefined" && typeof navigator !== "undefined" ? ((navigator.languages && navigator.languages[0]) || navigator.language || "") : "zh";
  return /^zh/i.test(l) ? "zh" : "en";
}

/** 当前语言 "zh" | "en"（页面加载时确定，运行期不变，模块级常量可直接用 t()）。 */
export const lang = detect();
const DICT = lang === "zh" ? ZH : EN;

/**
 * 取译文并插值。
 * @param {string} key 词典键
 * @param {Object<string, string|number>} [p] 占位符参数（调用方负责对要进 HTML 的值做 esc）
 * @returns {string}
 */
export function t(key, p) {
  let s = DICT[key];
  if (p && p.n === 1 && DICT[key + "_1"] !== undefined) s = DICT[key + "_1"];
  if (s === undefined) s = ZH[key];
  if (s === undefined) return key;
  return p ? s.replace(/\{(\w+)\}/g, (m, k) => (k in p ? String(p[k]) : m)) : s;
}

if (typeof document !== "undefined") {
  document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  document.title = t("app.title");
}
