import { t } from "./i18n.js";

/* 壳层共享状态与跨页小工具（页面模块与 app.js 之间的中转，避免循环依赖）。
 * （壳层）。 */

/** 壳层状态：由 app.js 每 3 秒轮询 刷新；页面只读。 */
export const shell = {
  /** 最近一次 /api/changes 结果：{revision, health_rev, service_state, docker_running} */
  status: { service_state: "", docker_running: true },
  /** 点“启动 Docker”后到 Docker 起来之前为 true（概览按钮显示“正在启动…”） */
  startingDocker: false,
  /** 以下三项由 app.js 在启动时注入 */
  reload: async () => {},
  /** 不重新读接口，仅用页面当前内存数据重绘（拖动乐观更新用） */
  repaint: () => {},
  go: (page, opt) => {},
  startDocker: async () => {},
};

/**
 * 服务运行状态 → [圆点样式, 文字]。Docker 未运行优先。
 * @param {string} state  service.state
 * @param {boolean} docker Docker 是否运行
 */
export function svcView(state, docker) {
  if (!docker) return ["warn", t("st.docker_off")];
  const map = {
    running: ["ok", t("st.running")], starting: ["warn", t("st.starting")], stopping: ["warn", t("st.stopping")],
    installing: ["warn", t("st.installing")], uninstalling: ["warn", t("st.uninstalling")], reinstalling: ["warn", t("st.reinstalling")],
    stopped: ["err", t("st.stopped")], not_installed: ["err", t("st.not_installed")], error: ["err", t("st.error")],
  };
  return map[state] || ["unk", state || t("st.unknown")];
}

/** 当前状态下启动/停止/重启三个按钮是否可点（过渡态全部禁用，Docker 未运行全部禁用）。 */
export function svcButtons(state, docker) {
  if (!docker) return { start: false, stop: false, restart: false };
  return {
    start: state === "stopped" || state === "error",
    stop: state === "running" || state === "starting" || state === "error",
    restart: state === "running" || state === "starting" || state === "error",
  };
}
