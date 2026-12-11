# UniOne

English | [简体中文](README.zh-CN.md)

[![License: PolyForm Noncommercial](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue)](LICENSE)
![Platform: macOS](https://img.shields.io/badge/platform-macOS-lightgrey)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)
![Docker Compose v2](https://img.shields.io/badge/docker-compose%20v2-2496ED)

**UniOne is a local, always-on LLM gateway for macOS. It merges models from multiple providers into four fixed "model services". Tools such as Claude Code, Codex and OpenCode only need to know those four names; which models sit behind them, and in what order, is changed in the settings page and takes effect immediately.**

![UniOne settings page: Routes](assets/screenshots/routes.png)

*The UI follows the system language: Chinese on a Chinese system, English otherwise. Screenshots show the Chinese UI; the app switches to English automatically on an English system. Screenshots were taken from a real UniOne instance (dark mode) with provider names anonymized.*

## Contents

- [What problem it solves](#what-problem-it-solves)
- [Features](#features)
- [Architecture](#architecture)
- [Requirements](#requirements)
- [Quick start](#quick-start)
- [Client configuration examples](#client-configuration-examples)
- [Command-line reference](#command-line-reference)
- [Configuration and data directory](#configuration-and-data-directory)
- [Security and privacy](#security-and-privacy)
- [Migrating from an old gateway (optional)](#migrating-from-an-old-gateway-optional)
- [FAQ](#faq)
- [Third-party content](#third-party-content)
- [License](#license)

## What problem it solves

- You use several providers at once (different endpoints, keys and protocols), and every tool needs its own copy of that setup. Switching models means editing tool configs.
- When a model is temporarily unavailable or the context does not fit, the tool just fails and you have to switch models by hand.
- Provider keys end up scattered across the configuration files of various tools.

UniOne's approach: tools only connect to `127.0.0.1:4321` and use one of four fixed service names. Providers, models and ordering are managed in one place, and keys live only in UniOne's data directory.

## Features

- Four fixed services: `unione` (the general service), `unione-max`, `unione-mid` and `unione-min` (high, medium and low tiers).
- Both Anthropic (`/v1/messages`) and OpenAI (`/v1/chat/completions`, `/v1/responses`) entry protocols are served; the gateway translates between them and the upstream protocol.
- Routing policy: sequential or random. When an earlier model is unavailable, requests fall through to the next one.
- Health monitoring: models are marked "available / unavailable" from request logs and periodic probes. Unavailable models are taken out of routing temporarily and rechecked at increasing intervals.
- Scan and import: providers and models are discovered automatically from `settings.json.<suffix>` files under `~/.claude/` and from the default configs of Claude Code, Codex, OpenCode and Qwen Code.
- Context-exceeded notice: when no member can fit the input, a fixed "context exceeded" message is returned and a notification is sent from the menu bar.
- The settings page (Service, Models, Routes, Access, Logs) and the `unione` command line read and write the same configuration.
- Sanitized errors and logs: clients only get generic error text; upstream gateway, vendor and key details are never exposed.
- Bilingual UI: the menu bar app, settings page and command line follow the system language (Chinese or English).

### Service: status, end-to-end tests, dependent containers

Check whether the gateway and Docker containers are healthy, and start / stop / restart with one click. Each model service has a "Test" button: it sends a minimal request through the local gateway using the access key and shows **which provider / model actually responded**. Dark mode is supported.

![Service page](assets/screenshots/service.png)

### Models: providers, protocol support, context and max output

All models are listed grouped by provider: which protocols each supports (Anthropic / OpenAI Chat / Responses), context length, max output (set manually, or derived from upstream metadata or measurement), and current availability. Clicking "Test" starts a wave animation on the card header while models are probed one by one.

### Scan and import: discover existing configuration

Point it at a directory and scan with one click, with live log output: which files were read, which providers and models were found. Keys are written only to the local secrets file and never appear in logs or on the page.

### Routes: model order for each of the four services

Each service has its own ordered member list: drag to reorder, pin to top, add or remove members. The global policy can be "Sequential" or "Random". Members marked "unavailable" are skipped for now.

![Routes page](assets/screenshots/routes.png)

### Access: ready-to-copy configuration snippets

The page shows both endpoint URLs, the access key (masked by default), and configuration snippets for Claude Code / Codex / OpenCode. You can also customize the default model, context length, max output, compaction timing and more.

![Access page](assets/screenshots/access.png)

### Logs: which model each call actually used

Only the result line of each call is shown: time, service name, the model that actually answered, protocol, tokens in/out, latency, success or failure. Request and response bodies are not recorded.

## Architecture

![UniOne system architecture](assets/architecture.svg)

- Request path (solid green line): client tool -> `unione-proxy` -> LiteLLM -> upstream provider. LiteLLM stores deployments and access keys in Postgres and writes the result of every call to the request log.
- Management path: the menu bar app supervises the control service and opens the settings page. The control service reads and writes the configuration and keys in `~/.unione`, syncs deployments through the front proxy to the LiteLLM admin API, and sends health probes and test requests directly to upstream providers.

- Containers: the front proxy `unione-proxy` (the only published port, listening on `127.0.0.1:4321` only), LiteLLM (no published port) and Postgres. Image versions are pinned in `compose/docker-compose.unione.yml`.
- The control service (Python / FastAPI) listens on `127.0.0.1:4390` and serves the settings page and its API. The command line does not need it to be online.
- The menu bar app (Swift) provides the resident icon, status colors, system notifications and the settings window (which hosts the settings page above).

## Requirements

- macOS (the menu bar app, start-at-login and `unione open` are macOS only).
- Docker Desktop (with Compose v2).
- Python 3.11 or later; dependencies are listed in `requirements.txt` (FastAPI, Uvicorn).
- Swift command line tools (`xcode-select --install`; `swiftc` and `codesign` are required) to build the menu bar app. The app is ad-hoc signed and not notarized.
- The command line and control service should work on other Unix-like systems in theory, but have only been verified on macOS.

## Quick start

### Regular installation

```bash
git clone <this repository URL> unione && cd unione
python3 -m pip install -r requirements.txt

# Put the command on PATH (bin/unione resolves the symlink to find the repository)
mkdir -p "$HOME/bin" && ln -s "$PWD/bin/unione" "$HOME/bin/unione"

# Make sure Docker Desktop is running, then install
unione install
```

`unione install` does the following in order: preset the gateway files, check whether port 4321 is in use (if so it reports the process name and pid, and never kills processes), run `scripts/install-litellm.sh` to bring up the containers, build and install the menu bar app to `$HOME/Applications/UniOne.app`, add the login item, and run a first scan of existing configuration.

After installation:

```bash
unione status     # show running state and model availability under each service
unione open       # open the settings window (or click the menu bar icon)
unione key        # show the access key
```

### Trial installation (leaves the regular setup untouched)

To try it out without adding a login item or installing into `~/Applications`:

```bash
./install -bi     # build the menu bar app into dist/ and bring up the gateway with a trial data directory
./install -s      # show the trial installation status
./install -U      # tear down the trial (run this before a regular installation to avoid a port 4321 conflict)
```

Use `./run-unione` for day-to-day start and stop of the trial (it makes the menu bar app read the trial data directory):

```bash
./run-unione start     # start the trial gateway and launch the menu bar app from dist/
./run-unione stop      # quit the menu bar app and stop the trial gateway
./run-unione status    # show status
```

> **Note: do not double-click `dist/UniOne.app` directly.** It would then use the regular data directory `$HOME/.unione` and would not see the trial gateway. Always start the trial with `./run-unione start`.

Trial data lives in `$HOME/.unione-trial` (environment options such as `-e dev` use `$HOME/.unione-trial-<environment>`, and `-d <dir>` lets you choose any directory); the regular `$HOME/.unione` is not used. Defaults can be changed in `build-configuration`. `./run-unione` also has the subcommands `open`, `logs`, `test` and `restart`; run `./run-unione -h` for details.

Only one UniOne can run on a machine at a time (port 4321 can only be held by one gateway). Before installing the regular version, tear down the trial with `./install -U`.

## Client configuration examples

First add providers and models in the "Models" page of the settings (or run `unione scan` to import existing configuration), then get the access key from the "Access" page. Gateway URL: `http://127.0.0.1:4321` for the Anthropic protocol, `http://127.0.0.1:4321/v1` for the OpenAI protocol. The examples below use `<access key>` as the key.

**Claude Code** (the `env` section of `~/.claude/settings.json`):

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:4321",
    "ANTHROPIC_AUTH_TOKEN": "<access key>",
    "ANTHROPIC_MODEL": "unione",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "unione-max",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "unione-mid",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "unione-min"
  }
}
```

**Codex** (`~/.codex/config.toml`):

```toml
model = "unione"
model_provider = "unione"

[model_providers.unione]
name = "UniOne"
base_url = "http://127.0.0.1:4321/v1"
wire_api = "responses"
experimental_bearer_token = "<access key>"
```

**OpenCode**: use the OpenAI-compatible URL `http://127.0.0.1:4321/v1`, the access key as the key, and one of the four service names above as the model name. The complete snippet (including optional settings such as context and max output) can be copied from the "Access" page of the settings; the format changes with the OpenCode version, so treat what the page generates as authoritative.

## Command-line reference

```
Usage: unione [-h]
       unione <command> [options]
```

| Command | Description |
|---|---|
| `unione start` | Start the service (containers), wait up to 90 seconds for readiness, and launch the menu bar app |
| `unione stop` | Stop the service (containers) and quit the menu bar app |
| `unione restart` | Restart the service |
| `unione status` | Print running state, port, global policy, and model availability under each service |
| `unione config` | Interactive configuration: view status, pin models, switch the global policy (needs a terminal) |
| `unione scan` | Scan `settings.json.*` along the remembered paths and import providers and models |
| `unione install` / `uninstall` / `reinstall` | Install / uninstall / reinstall after uninstalling (keeps configuration and keys); on uninstall, with a terminal, it asks whether to delete data |
| `unione open` | Open the settings window (macOS only, requires the app to be installed) |
| `unione test` | Probe every model once, update availability and print results line by line |
| `unione logs` | View the request log; `--container` shows container output, `-f` keeps following |
| `unione key` | Show the current access key; `--new` generates a new key, `--set <key>` sets one manually |
| `unione autostart on` / `off` | Enable or disable start at login (macOS only) |

Exit codes: `0` success (for `status`, the service is running; for `test`, all models are available); `1` service not ready or the operation failed (including Docker not running); `2` invalid arguments. `unione -h` prints the full help. The command line language follows `LC_ALL` / `LC_MESSAGES` / `LANG`, and `UNIONE_LANG=zh|en` forces one.

## Configuration and data directory

Environment variables (all optional; see `.env.example` for examples):

| Variable | Purpose | Default |
|---|---|---|
| `UNIONE_HOME` | Data directory | `$HOME/.unione` (mode 0700) |
| `UNIONE_PYTHON` | Python interpreter | `python3` on `PATH` |
| `UNIONE_CTL_PORT` | Control service port | `4390` |
| `UNIONE_SCAN_DEFAULT` | Default scan path | `~/.claude/` |
| `UNIONE_TOOLS_HOME` | The "home directory" used to find default configs of Codex, OpenCode and similar tools | The user's home directory |
| `UNIONE_CATALOG_URLS` | Lookup URLs of public model catalogs (models.dev, OpenRouter), comma-separated; set to an empty string to disable network lookups entirely | Built-in public URLs |
| `UNIONE_INSTALL_SCRIPT` | LiteLLM install script | `scripts/install-litellm.sh` in the repository |
| `UNIONE_LEGACY_SETTINGS` | Client configuration file to rewrite during migration; if unset, no file is modified | None |
| `UNIONE_REPO` | Repository root used by the menu bar app | Written at build time |
| `UNIONE_NO_APP` | If non-empty, skip actions related to the menu bar app | None |
| `NO_COLOR` | If non-empty, use text instead of colored markers | None |
| `UNIONE_LANG` | Force the command line language (`zh` or `en`) | Follows `LC_ALL` / `LC_MESSAGES` / `LANG` |

The gateway port defaults to `4321` and can be changed in the "Service" page of the settings.

Contents of `$UNIONE_HOME`:

```
config.json, secrets.json     configuration structure and keys (mode 0600)
backups/                      snapshots taken before scans, the latest 5 are kept
run/                          token, port, lock, sync state, availability state
logs/ctl.log                  control service log (sanitized)
gateway/                      gateway directory: .env (master key, database password, 0600),
                              docker-compose and config.yaml, callback and front proxy scripts,
                              logs/requests-YYYYMMDD.jsonl (request log, kept for 14 days)
```

## Security and privacy

- All services listen on the loopback address (`127.0.0.1`) only; nothing is exposed to the LAN or the internet.
- Provider keys and the access key are stored in `$UNIONE_HOME/secrets.json` (mode 0600). The gateway master key, `LITELLM_SALT_KEY` and the database password are generated randomly by the install script and stored in `$UNIONE_HOME/gateway/.env` (mode 0600). Keep this file when reinstalling, otherwise credentials already stored in the database become unreadable.
- The control service's settings page is protected by a random local token and a session cookie, and validates Host / Origin.
- Logs and error messages are sanitized: keys, tokens and URLs containing passwords are masked; upstream errors returned to clients keep only generic text.
- No data leaves your machine: apart from the upstream providers you configure (and the optional public model catalog lookups), UniOne sends nothing to any third party and has no telemetry.
- `unione key --set <key>` ends up in your shell history; keep that in mind when using it.
- Do not commit `$UNIONE_HOME` to version control.

## Migrating from an old gateway (optional)

If you previously ran an old LiteLLM gateway on `127.0.0.1:4000`, `unione install` asks at the end (in a terminal) whether to deactivate it. If you set the environment variable `UNIONE_LEGACY_SETTINGS=<client config file>`, UniOne can also back up that file and change the address, key and model names in it to point at the new gateway; without it, no client configuration file is touched. Stopping the old gateway only runs `docker compose stop`; containers and volumes are not deleted, so you can roll back at any time with `docker compose -p <old project name> start`. Any modified file first gets a timestamped `.bak-` backup in the same directory.

## FAQ

**`unione install` says the port (4321) is in use?** When another process holds 4321, the process name and pid are reported. End it yourself and retry; UniOne will not end processes for you. If the holder is an earlier trial installation, run `./install -U` first. Only one UniOne can run at a time.

**Can the trial and regular versions be installed together?** No. Both need port 4321; tear one down before installing the other.

**Docker is not running?** Start Docker Desktop first (the "Service" page of the settings also has a "Start Docker" button). The command line prints "Docker is not running" and exits with code 1.

**Cannot find a Python interpreter?** Python 3.11 or later is required. Point to it with `UNIONE_PYTHON=/path/to/python3` and make sure the dependencies in `requirements.txt` are installed.

**A model shows "unavailable"?** Click "Test" in the settings or run `unione test`. The (sanitized) error cause is shown on the model row; once it recovers, the monitor puts it back into routing automatically.

**How do I change the access key?** `unione key --new`. The old key stops working immediately; then update your client configurations.

**Double-clicking `dist/UniOne.app` does not show the trial gateway?** That is expected; see above and use `./run-unione start`.

## Third-party content

`scripts/install-litellm.sh` comes from the quickstart script of [LiteLLM](https://github.com/BerriAI/litellm) and keeps its original license (MIT). The container images are the official LiteLLM images.

## License

This project is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE): you may use it freely for personal study, research, hobby and other non-commercial purposes. **Non-commercial use only; commercial use requires a separate license, so please contact the author to discuss commercial licensing.**

Note that this license restricts commercial use, so it is **not** an open-source license as defined by the OSI (Open Source Initiative); strictly speaking the project is "source-available".
