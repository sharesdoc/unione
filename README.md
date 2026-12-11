# UniOne

[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue)](LICENSE)
![Platform: macOS](https://img.shields.io/badge/platform-macOS-lightgrey)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
![Docker Compose v2](https://img.shields.io/badge/docker-compose%20v2-2496ED)

**UniOne 是一个本机常驻的大模型网关：把多个供应商的大模型汇成四个固定的“大模型服务”，Claude Code、Codex、OpenCode 等工具只认这四个名字，背后用哪些模型、按什么顺序，在设置页里改完即生效。**

![UniOne 设置页：路由](assets/screenshots/routes.png)

> English summary: UniOne is a local LLM gateway for macOS. It puts any number of upstream providers behind four stable service names (`unione`, `unione-max`, `unione-mid`, `unione-min`) served from `127.0.0.1:4321` (Anthropic and OpenAI compatible). Routing order, failover and health checks are managed from a menu bar app and a local settings page, so client tools never need to change their model names. Provider keys stay in a local data directory; nothing is uploaded and there is no telemetry. Source-available under the PolyForm Noncommercial License 1.0.0 (non-commercial use only; not an OSI open-source license; contact the author for commercial licensing). Screenshots are taken from a real UniOne instance with provider names anonymized.

## 目录

- [它解决什么问题](#它解决什么问题)
- [功能特性](#功能特性)
- [架构](#架构)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
- [使用方配置示例](#使用方配置示例)
- [命令行参考](#命令行参考)
- [配置与数据目录](#配置与数据目录)
- [安全与隐私](#安全与隐私)
- [常见问题](#常见问题)
- [许可证](#许可证)

## 它解决什么问题

- 同时用着好几家供应商（不同地址、不同密钥、不同协议），每个工具里都要各配一遍，换模型就得改工具配置。
- 某个模型临时不可用或上下文放不下时，工具直接报错，只能手动换模型。
- 供应商密钥散落在各个工具的配置文件里。

UniOne 的做法：工具只连本机 `127.0.0.1:4321`，使用四个固定服务名之一；供应商、模型、顺序都集中在 UniOne 里管理，密钥只放在 UniOne 的数据目录里。

## 功能特性

- 四个固定服务：`unione`（总服务）、`unione-max`、`unione-mid`、`unione-min`（对应高、中、低三档）。
- 同时提供 Anthropic（`/v1/messages`）与 OpenAI（`/v1/chat/completions`、`/v1/responses`）两种入口协议，由网关按上游协议互通。
- 路由策略：按顺序使用或随机；排在前面的模型不可用时自动改投后面的。
- 健康监测：根据请求日志与定时探测标记模型“可用 / 不可用”，不可用的模型暂时摘出路由并按递增间隔复查。
- 扫描导入：从 `~/.claude/` 下的 `settings.json.<后缀>` 以及 Claude Code、Codex、OpenCode、千问代码助手的默认配置里，自动发现供应商与模型。
- 上下文超限提示：所有成员都放不下输入时，返回固定的“上下文超限”提示，并在菜单栏发通知。
- 设置页（服务、模型、路由、接入、日志）与命令行 `unione` 读写同一份配置。
- 错误与日志脱敏：对使用方只返回统一的错误文字，不暴露上游网关、厂商或密钥信息。

下面的截图来自真实运行中的 UniOne（深色模式），供应商名称已做匿名处理。

### 服务：运行状态、端到端测试、依赖容器

查看网关与 Docker 容器是否正常，一键启动 / 停止 / 重启。每个大模型服务都有“测试”按钮：用访问密钥经本机网关发一条最小请求，并显示**实际由哪个供应商 / 模型响应**。同时支持深色模式。

![服务页](assets/screenshots/service.png)

### 模型：供应商、协议支持、上下文与最大输出

按供应商分组列出全部大模型：各自支持 Anthropic / OpenAI Chat / Responses 哪些协议、上下文长度、最大输出（可手动设置，也可由上游元数据或实测得出）、当前可用状态。点“测试”后卡头出现光波动画并逐个探测。


### 扫描导入：自动发现已有配置

指定目录后一键扫描，实时输出日志：读了哪些文件、发现了哪些供应商与大模型。密钥只写入本机密钥文件，不出现在日志与页面里。


### 路由：四个服务各自的模型顺序

每个服务有自己的有序成员列表：可拖动排序、一键置顶、增删成员；全局策略可选“顺序”或“随机”。状态为“不可用”的成员会被暂时跳过。

![路由页](assets/screenshots/routes.png)

### 接入：复制即用的配置片段

页面直接给出两个入口地址、访问密钥（默认打码），以及 Claude Code / Codex / OpenCode 的配置片段，并可自定义默认模型、上下文长度、最大输出、压缩时机等。

![接入页](assets/screenshots/access.png)

### 日志：每次调用实际用了哪个模型

只展示每次调用的结果行：时间、服务名、实际应答的大模型、协议、收发 Token、耗时、成败。不记录请求与回复正文。


## 架构

```mermaid
flowchart LR
    subgraph clients[使用方工具]
        cc[Claude Code]
        cx[Codex]
        oc[OpenCode]
    end
    subgraph local[本机 127.0.0.1]
        proxy["unione-proxy :4321<br/>前置代理：鉴权、错误改写与脱敏"]
        lite["LiteLLM（容器内部）<br/>路由、重试、改投"]
        db[("Postgres")]
        ctl["控制服务 :4390<br/>FastAPI + 设置页"]
        app["菜单栏应用<br/>Swift，设置窗口"]
    end
    cc --> proxy
    cx --> proxy
    oc --> proxy
    proxy --> lite
    lite --> db
    lite --> v1[供应商 A]
    lite --> v2[供应商 B]
    lite --> v3[供应商 N]
    app --> ctl
    ctl -. 同步部署与密钥 .-> lite
```

- 容器：前置代理 `unione-proxy`（唯一对外发布的端口，仅监听 `127.0.0.1:4321`）、LiteLLM（不发布端口）、Postgres。镜像版本锁定在 `compose/docker-compose.unione.yml`。
- 控制服务（Python / FastAPI）监听 `127.0.0.1:4390`，提供设置页与接口；命令行不依赖它在线。
- 菜单栏应用（Swift）负责常驻图标、状态颜色、系统通知和设置窗口（窗口里就是上面的设置页）。

## 环境要求

- macOS（菜单栏应用、开机自启、`unione open` 仅 macOS 可用）。
- Docker Desktop（需要 Compose v2）。
- Python 3.11 及以上，依赖见 `requirements.txt`（FastAPI、Uvicorn）。
- Swift 命令行工具（`xcode-select --install` 即可，需要 `swiftc` 与 `codesign`），用于构建菜单栏应用；应用为 ad-hoc 签名，不公证。
- 命令行与控制服务理论上可在其他类 Unix 系统运行，但只在 macOS 上验证过。

## 快速开始

### 正式安装

```bash
git clone <本仓库地址> unione && cd unione
python3 -m pip install -r requirements.txt

# 把命令放进 PATH（bin/unione 会自动解开软链找到仓库）
mkdir -p "$HOME/bin" && ln -s "$PWD/bin/unione" "$HOME/bin/unione"

# 确认 Docker Desktop 已启动，然后安装
unione install
```

`unione install` 依次完成：预置网关文件、检查 4321 端口是否被占用（占用时报进程名与 pid，不会自动结束进程）、调用 `scripts/install-litellm.sh` 拉起容器、构建并安装菜单栏应用到 `$HOME/Applications/UniOne.app`、写登录项、首次扫描已有配置。

安装完成后：

```bash
unione status     # 查看运行状态和各服务下模型的可用情况
unione open       # 打开设置窗口（也可点菜单栏图标）
unione key        # 显示访问密钥
```

### 试用安装（不动正式环境）

想先试一下、不写登录项也不装到 `~/Applications`：

```bash
./install -bi     # 编译菜单栏应用到 dist/，并在试用数据目录拉起网关
./install -s      # 查看试用安装状态
./install -U      # 拆掉试用版（正式安装前先执行，避免 4321 端口冲突）
```

试用版的日常启停用 `./run-unione`（会让菜单栏应用读取试用数据目录）：

```bash
./run-unione start     # 启动试用网关，并从 dist/ 启动菜单栏应用
./run-unione stop      # 退出菜单栏应用并停止试用网关
./run-unione status    # 查看状态
```

> **注意：不要直接双击 `dist/UniOne.app`。** 那样它会使用正式数据目录 `$HOME/.unione`，看不到试用网关。请始终用 `./run-unione start` 启动试用版。

试用数据放在 `$HOME/.unione-trial`（`-e dev` 等环境选项使用 `$HOME/.unione-trial-<环境>`，`-d <目录>` 可自选），不使用正式的 `$HOME/.unione`。默认值可在 `build-configuration` 中修改。`./run-unione` 另有 `open`、`logs`、`test`、`restart` 子命令，`./run-unione -h` 查看。

同一台机器同一时间只能运行一套 UniOne（4321 端口只能被一套网关占用）：安装正式版前先 `./install -U` 拆掉试用版。

## 使用方配置示例

先在设置页“模型”里添加供应商与模型（或执行 `unione scan` 导入已有配置），再到“接入”页查看访问密钥。网关地址：Anthropic 协议用 `http://127.0.0.1:4321`，OpenAI 协议用 `http://127.0.0.1:4321/v1`。下面以密钥 `<访问密钥>` 为例。

**Claude Code**（`~/.claude/settings.json` 的 `env` 段）：

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:4321",
    "ANTHROPIC_AUTH_TOKEN": "<访问密钥>",
    "ANTHROPIC_MODEL": "unione",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "unione-max",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "unione-mid",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "unione-min"
  }
}
```

**Codex**（`~/.codex/config.toml`）：

```toml
model = "unione"
model_provider = "unione"

[model_providers.unione]
name = "UniOne"
base_url = "http://127.0.0.1:4321/v1"
wire_api = "responses"
experimental_bearer_token = "<访问密钥>"
```

**OpenCode**：OpenAI 兼容地址 `http://127.0.0.1:4321/v1`，密钥为访问密钥，模型名用上面四个服务名之一。完整的配置片段（含上下文、最大输出等可选项）可在设置页“接入”页直接复制，格式随 OpenCode 版本而变，以页面生成的为准。

## 命令行参考

```
用法：unione [-h]
      unione <命令> [选项]
```

| 命令 | 说明 |
|---|---|
| `unione start` | 启动服务（容器），最长等待 90 秒就绪，并拉起菜单栏应用 |
| `unione stop` | 停止服务（容器），并退出菜单栏应用 |
| `unione restart` | 重启服务 |
| `unione status` | 打印运行状态、端口、全局策略，以及各服务下模型的可用状态 |
| `unione config` | 交互式配置：查看状态、置顶模型、切换全局策略（需要终端） |
| `unione scan` | 按记住的路径扫描 `settings.json.*`，导入供应商与模型 |
| `unione install` / `uninstall` / `reinstall` | 安装 / 卸载 / 卸载后重装（保留配置与密钥）；卸载时有终端会询问是否删除数据 |
| `unione open` | 打开设置窗口（仅 macOS，需已安装应用） |
| `unione test` | 对所有模型各探测一次，更新可用状态并逐行输出结果 |
| `unione logs` | 查看请求日志；`--container` 看容器输出，`-f` 持续跟随 |
| `unione key` | 显示当前访问密钥；`--new` 生成新密钥，`--set <密钥>` 手工设置 |
| `unione autostart on` / `off` | 开启或关闭开机自启（仅 macOS） |

退出码：`0` 成功（`status` 表示服务运行中，`test` 表示全部可用）；`1` 服务未就绪或操作失败（含 Docker 未运行）；`2` 参数错误。`unione -h` 给出完整说明。

## 配置与数据目录

环境变量（全部可选，示例见 `.env.example`）：

| 变量 | 作用 | 默认 |
|---|---|---|
| `UNIONE_HOME` | 数据目录 | `$HOME/.unione`（权限 0700） |
| `UNIONE_PYTHON` | Python 解释器 | `PATH` 中的 `python3` |
| `UNIONE_CTL_PORT` | 控制服务端口 | `4390` |
| `UNIONE_SCAN_DEFAULT` | 默认扫描路径 | `~/.claude/` |
| `UNIONE_TOOLS_HOME` | 查找 Codex、OpenCode 等工具默认配置时使用的“主目录” | 用户主目录 |
| `UNIONE_CATALOG_URLS` | 公开模型资料目录（models.dev、OpenRouter）的查询地址，逗号分隔；设为空串则完全不联网查询 | 内置公开地址 |
| `UNIONE_INSTALL_SCRIPT` | LiteLLM 安装脚本 | 仓库内 `scripts/install-litellm.sh` |
| `UNIONE_LEGACY_SETTINGS` | 迁移时要改写的使用方配置文件；不设置则不改任何文件 | 无 |
| `UNIONE_REPO` | 菜单栏应用使用的仓库根目录 | 构建时写入 |
| `UNIONE_NO_APP` | 非空时跳过菜单栏应用相关动作 | 无 |
| `NO_COLOR` | 非空时用文字代替彩色标记 | 无 |

网关端口默认 `4321`，可在设置页“服务”页修改。

`$UNIONE_HOME` 下的内容：

```
config.json、secrets.json     配置结构与密钥（权限 0600）
backups/                      扫描前快照，保留最近 5 份
run/                          令牌、端口、锁、同步状态、可用状态
logs/ctl.log                  控制服务日志（已脱敏）
gateway/                      网关目录：.env（主密钥、数据库口令，0600）、
                              docker-compose 与 config.yaml、回调与前置代理脚本、
                              logs/requests-YYYYMMDD.jsonl（请求日志，保留 14 天）
```

## 安全与隐私

- 所有服务只监听本机回环地址（`127.0.0.1`），不对局域网或公网开放。
- 供应商密钥与访问密钥保存在 `$UNIONE_HOME/secrets.json`（权限 0600）；网关主密钥、`LITELLM_SALT_KEY` 与数据库口令由安装脚本随机生成，保存在 `$UNIONE_HOME/gateway/.env`（权限 0600）。重装必须保留该文件，否则库内已存的凭据不可读。
- 控制服务的设置页用本机随机令牌与会话 Cookie 保护，并校验 Host / Origin。
- 日志与错误信息统一脱敏：密钥、令牌、带口令的 URL 都会被遮蔽；返回给使用方的上游错误只保留通用文字。
- 数据不上传：除了你配置的上游供应商（以及可选的公开模型资料目录查询），UniOne 不向任何第三方发送数据，也没有遥测。
- `unione key --set <密钥>` 会进入 shell 历史，使用时请自行留意。
- 请勿把 `$UNIONE_HOME` 提交进版本库。

## 从旧网关迁移（可选）

如果你之前有一个跑在 `127.0.0.1:4000` 的旧 LiteLLM 网关，`unione install` 末尾（在终端中）会询问是否停用它。设置环境变量 `UNIONE_LEGACY_SETTINGS=<使用方配置文件>` 后，还可以让 UniOne 备份并把该文件里的地址、密钥与模型名改成指向新网关；不设置则不会改动任何使用方配置文件。停旧网关只执行 `docker compose stop`，不删除容器与数据卷，可随时 `docker compose -p <旧项目名> start` 回滚；改过的文件会先在同目录生成带时间戳的 `.bak-` 备份。

## 常见问题

**`unione install` 提示端口被占用（4321）？** 4321 被其他进程占用时会报出进程名与 pid，请自行结束后重试，UniOne 不会替你结束进程。如果占用者是之前的试用版，先执行 `./install -U`。同一时间只能有一套 UniOne 在运行。

**试用版和正式版能同时装吗？** 不能。两者都要用 4321 端口，请先拆掉一个再装另一个。

**Docker 未运行？** 先启动 Docker Desktop（设置页“服务”页也有“启动 Docker”按钮），命令行会输出“Docker 未运行”并以退出码 1 结束。

**提示找不到 Python 解释器？** 需要 Python 3.11 及以上；用 `UNIONE_PYTHON=/path/to/python3` 指定，并确认已安装 `requirements.txt` 中的依赖。

**模型显示“不可用”？** 先在设置页点“测试”或执行 `unione test`，错误原因（已脱敏）会显示在模型行；恢复后监测器会自动把它放回路由。

**如何换一个访问密钥？** `unione key --new`，旧密钥立即失效，随后到使用方配置里更新。

**双击 `dist/UniOne.app` 看不到试用网关？** 正常现象，参见上文，请用 `./run-unione start`。

## 第三方内容

`scripts/install-litellm.sh` 来自 [LiteLLM](https://github.com/BerriAI/litellm) 的 quickstart 脚本，沿用其原有许可（MIT）。容器镜像为 LiteLLM 官方镜像。

## 许可证

本项目采用 [PolyForm Noncommercial License 1.0.0](LICENSE)：可以自由用于个人学习、研究、爱好以及其他非商业目的，**仅限非商业使用，商业使用需另行取得授权，请联系作者洽谈商业许可**。

请注意：该许可限制了商业使用，因此**不属于** OSI（开放源代码促进会）定义的开源许可证，严格说是“源码可见（source-available）”。
