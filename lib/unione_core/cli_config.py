"""命令行 ``unione config``：交互式配置（选大模型服务 -> 选操作 -> 查看状态 / 置顶 / 切换全局策略）。

交互流程（一路选下去，``0`` 返回上一级，服务层 ``0`` 或 ``q`` 退出）::

    选择大模型服务：1 unione  2 unione-max  3 unione-mid  4 unione-min
      -> 选择操作：1 查看状态  2 置顶某个大模型  3 切换全局策略  0 返回
           1 输出该服务的树形状态（与 ``unione status`` 中该服务部分完全一致，复用 cli_render）
           2 再选名下第几个大模型 -> 移到第 1 位，重新输出该服务列表
           3 显示当前策略并切换为另一种（顺序 <-> 随机，四个服务共用）

设计要点：

* 只在交互式终端运行；``ctx.tty`` 为假时输出一行原因并返回退出码 2。
* 写操作与设置页同源：经 ``store.update`` 改配置真源（revision+1），语义等同于“置顶”（已在第 1 位则不写）与“切换策略”（同值不写）；
  写入时带 ``expected_revision``（取自刚读到的配置）。冲突（设置页同时改过）时重新读取并重试一次，
  仍冲突则提示并以退出码 1 结束；目标大模型已不在该服务下则提示并回到菜单（不算失败）。
* 写成功后调用 ``cli._try_reconcile`` 触发对账：网关未就绪则静默跳过，不等待就绪（保存后即触发对账）。
* 随机策略下置顶只改保存的顺序、不影响实际路由，写入后与查看状态时都会提示。
* 输入校验：非数字、越界一律提示后重新输入；连续 3 次空输入视为输入已结束（管道 EOF），干净退出码 0；
  Ctrl-C 干净退出（码 0，不打印堆栈）。
* 本模块不输出任何密钥：只用大模型名、供应商名与固定中文短语。

对外函数::

    run(args, ctx) -> int     cli.cmd_config 的分发入口
"""

from __future__ import annotations

from .i18n import t

from . import cli_render as render
from . import health, store

SERVICES = ("unione", "unione-max", "unione-mid", "unione-min")   # 与菜单序号 1~4 一一对应
EXIT_OK, EXIT_FAIL, EXIT_USAGE = 0, 1, 2
MAX_BLANK = 3                                                   # 连续空输入多少次视为输入结束
RANDOM_NOTE = "随机策略下顺序暂不生效（置顶只调整保存的顺序）"   # 使用处经 t() 翻译
POLICY_TEXT = render.POLICY_TEXT


class _Quit(Exception):
    """用户选择退出，或输入已结束；由 :func:`run` 转为退出码 0。"""


class _Failed(Exception):
    """写入失败（重试后仍冲突或写入出错）；由 :func:`run` 转为退出码 1。"""


def _ask(ctx, prompt: str, state: dict) -> str:
    """提问并返回去空白的输入；连续 :data:`MAX_BLANK` 次空输入视为输入结束，抛 :class:`_Quit`。"""
    answer = (ctx.ask(prompt) or "").strip()
    if answer:
        state["blank"] = 0
        return answer
    state["blank"] += 1
    if state["blank"] >= MAX_BLANK:
        ctx.say(t("输入已结束，退出。"))
        raise _Quit()
    return answer


def _pick(ctx, prompt: str, low: int, high: int, state: dict, quit_letters: tuple[str, ...] = ()) -> int | None:
    """读取 ``low..high`` 的整数；``0`` 返回 0，``quit_letters`` 中的字母返回 -1；非法输入提示后重问。

    Returns:
        所选整数；空输入（尚未到连续上限）时继续重问，不会返回 None（None 仅为类型兜底）。
    """
    while True:
        text = _ask(ctx, prompt, state)
        if not text:
            continue
        if text.lower() in quit_letters:
            return -1
        if text.isdigit() and (int(text) == 0 or low <= int(text) <= high):
            return int(text)
        ctx.say(t("无效输入：请输入 {low}~{high} 的序号，或 0 返回。", low=low, high=high))


def _show_service(ctx, name: str) -> dict:
    """读取最新配置与可用状态，输出该服务的树形块（同 status 中该服务部分）；返回读到的配置。"""
    config = store.read(ctx.home)
    view = render.build_view(config, health.read(ctx.home))
    for line in render.service_lines(view, ctx.color, name):
        ctx.say(line)
    if config["policy"]["mode"] == "random":
        ctx.say(t("提示：当前为随机策略，{note}。", note=t(RANDOM_NOTE)))
    return config


def _save(ctx, mutate, config: dict, still_valid) -> str:
    """带 revision 写入配置，冲突时重读并重试一次，成功后触发对账。

    Args:
        mutate: ``store.update`` 的变更函数。
        config: 本次操作所依据的配置（取其 revision 作为 expected_revision）。
        still_valid: 冲突后重读配置时的前置检查 ``f(新配置) -> bool``；为假说明依据已失效（如大模型已被移走），
            返回 ``"stale"`` 让调用方回到菜单，不重试。

    Returns:
        ``"ok"`` 已写入并已触发对账；``"stale"`` 依据已失效未写入。

    Raises:
        _Failed: 重试后仍冲突，或写入出错（已向用户输出原因）。
    """
    from . import cli  # 延迟导入：cli 在运行期已加载，避免循环导入

    expected = config["revision"]
    for attempt in (1, 2):
        try:
            store.update(mutate, expected_revision=expected, home=ctx.home)
            break
        except store.ConflictError:
            fresh = store.read(ctx.home)
            if not still_valid(fresh):
                ctx.say(t("配置已被其他地方（如设置页）修改，该大模型已不在此服务下，请重新选择。"))
                return "stale"
            if attempt == 2:
                ctx.warn(t("错误：配置被反复修改，写入未成功，请稍后重试。"))
                raise _Failed() from None
            ctx.say(t("配置刚被其他地方（如设置页）修改，已重新读取，正在重试……"))
            expected = fresh["revision"]
        except Exception as exc:  # noqa: BLE001 - 写入失败：一行原因（已脱敏），退出码 1
            ctx.warn(t("错误：配置写入失败：{exc}", exc=cli._one_line(exc, ctx)))
            raise _Failed() from None
    cli._try_reconcile(ctx)
    return "ok"


def _do_pin(ctx, name: str, state: dict) -> None:
    """置顶：选名下第 N 个大模型，移到第 1 位（等价）。"""
    config = _show_service(ctx, name)
    members = config["routes"][name]
    if not members:
        ctx.say(t("{name} 名下还没有大模型，无法置顶。", name=name))
        return
    choice = _pick(ctx, t("置顶第几个大模型？[1-{count}，0 返回]：", count=len(members)), 1, len(members), state)
    if choice == 0:
        return
    model_id = members[choice - 1]
    name_of = {m["id"]: m["name"] for m in config["models"]}
    label = name_of.get(model_id, model_id)
    if members[0] == model_id:
        ctx.say(t("{label} 已在第 1 位，无需改动。", label=label))
        return

    def mutate(cfg: dict) -> None:
        current = cfg["routes"][name]
        if model_id not in current:      # 持锁内再校验一次，防止读与写之间被移走
            raise ValueError(t("大模型已不在该服务下"))
        cfg["routes"][name] = [model_id] + [m for m in current if m != model_id]

    if _save(ctx, mutate, config, lambda fresh: model_id in fresh["routes"][name]) != "ok":
        return
    ctx.say(t("已置顶：{label}", label=label))
    _show_service(ctx, name)


def _do_policy(ctx, state: dict) -> None:
    """切换全局策略：显示当前策略并切到另一种（等价；四个服务共用）。"""
    config = store.read(ctx.home)
    current = config["policy"]["mode"]
    target = "random" if current == "sequential" else "sequential"
    ctx.say(t("当前全局策略：{policy}", policy=POLICY_TEXT[current]))

    def mutate(cfg: dict) -> None:
        cfg["policy"]["mode"] = target

    if _save(ctx, mutate, config, lambda fresh: True) != "ok":
        return
    ctx.say(t("全局策略已切换为：{policy}", policy=POLICY_TEXT[target]))
    if target == "random":
        ctx.say(t("提示：{note}。", note=t(RANDOM_NOTE)))


def _service_menu(ctx, name: str, state: dict) -> None:
    """某个服务的操作菜单；``0`` 返回服务选择。"""
    while True:
        ctx.say("")
        ctx.say(t("{name}：1 查看状态  2 置顶某个大模型  3 切换全局策略  0 返回", name=name))
        choice = _pick(ctx, t("选择操作："), 1, 3, state)
        if choice == 0:
            return
        if choice == 1:
            _show_service(ctx, name)
        elif choice == 2:
            _do_pin(ctx, name, state)
        else:
            _do_policy(ctx, state)


def _interact(ctx) -> int:
    """主循环：选服务 -> 服务菜单，直到退出。"""
    state = {"blank": 0}
    while True:
        config = store.read(ctx.home)
        view = {g["name"]: g for g in render.build_view(config, health.read(ctx.home))}
        ctx.say("")
        ctx.say(t("请选择大模型服务："))
        for number, name in enumerate(SERVICES, start=1):
            group = view[name]
            ctx.say(t("  {number}  {name}  {available}/{total} 可用", number=number, name=name, available=group['available'], total=group['total']))
        ctx.say(t("当前全局策略：{policy}", policy=POLICY_TEXT[config['policy']['mode']]))
        choice = _pick(ctx, t("选择服务 [1-4，0 或 q 退出]："), 1, 4, state, quit_letters=("q",))
        if choice <= 0:
            return EXIT_OK
        _service_menu(ctx, SERVICES[choice - 1], state)


def run(args: list[str], ctx) -> int:
    """``unione config`` 入口。

    Args:
        args: config 之后的参数；本命令无任何选项，出现即参数错误（退出码 2）。
        ctx: 命令行上下文（home / out / err / color / tty / say / ask）。

    Returns:
        0 正常退出（含中途退出、输入结束、Ctrl-C）；1 写入失败；2 非交互式终端或参数错误。
    """
    if args:
        ctx.warn(t("错误：config 不接受参数：{arg}（unione -h 查看帮助）", arg=args[0]))
        return EXIT_USAGE
    if not ctx.tty:
        ctx.warn(t("错误：config 需要交互式终端，请在终端中直接运行 unione config。"))
        return EXIT_USAGE
    try:
        return _interact(ctx)
    except _Quit:
        return EXIT_OK
    except _Failed:
        return EXIT_FAIL
    except (KeyboardInterrupt, EOFError):
        ctx.say("")
        ctx.say(t("已退出。"))
        return EXIT_OK
