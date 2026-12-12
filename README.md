# UniOne

**A local, always-on LLM gateway for macOS: many providers behind four stable model names.**

English | [简体中文](README.zh-CN.md)

[![License: PolyForm Noncommercial 1.0.0](https://img.shields.io/badge/license-PolyForm%20Noncommercial%201.0.0-blue)](LICENSE)
![Platform: macOS](https://img.shields.io/badge/platform-macOS-lightgrey)
![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-3776AB)

![UniOne settings page: Routing](assets/screenshots/routes-en.png)

UniOne merges the models of several providers into four fixed "model services". Tools such as Claude Code, Codex and OpenCode only need to know those four names. Which models sit behind them, and in what order, is changed in the settings page and takes effect immediately.

> The UI follows the system language (English or Simplified Chinese). Screenshots come from a real instance in dark mode; provider names are anonymized.

## Contents

- [Why UniOne](#why-unione)
- [Features](#features)
- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Installation](#installation)
- [Quick start: connect your tools](#quick-start-connect-your-tools)
- [Command-line reference](#command-line-reference)
- [Configuration](#configuration)
- [Language](#language)
- [Security and privacy](#security-and-privacy)
- [Migrating from an old LiteLLM gateway](#migrating-from-an-old-litellm-gateway)
- [Troubleshooting / FAQ](#troubleshooting--faq)
- [Contributing](#contributing)
- [Third-party notices](#third-party-notices)
- [License](#license)

## Why UniOne

- You use several providers at once (different endpoints, keys and protocols), and every tool needs its own copy of that setup. Switching models means editing tool configs.
- When a model is temporarily unavailable or the context does not fit, the tool just fails and you have to switch by hand.
- Provider keys end up scattered across the configuration files of various tools.

With UniOne, tools only connect to `127.0.0.1:4321` and use one of four service names. Providers, models and ordering are managed in one place, and keys live only in UniOne's data directory.

## Features

- **Four fixed services:** `unione` (all models), `unione-max`, `unione-mid` and `unione-min` (high, medium and low tiers).
- **Two entry protocols:** Anthropic (`/v1/messages`) and OpenAI (`/v1/chat/completions`, `/v1/responses`); the gateway translates to whatever the upstream speaks.
- **Routing with failover:** sequential or random policy; when an earlier model is unavailable, requests fall through to the next one.
- **Health monitoring:** models are marked available or unavailable from request logs and periodic probes. Unavailable models are taken out of routing and rechecked at increasing intervals.
- **Scan and import:** providers and models are discovered from `settings.json.<suffix>` files under `~/.claude/` and from the default configs of Claude Code, Codex, OpenCode and Qwen Code.
- **Context-exceeded notice:** when no member can fit the input, a fixed "context exceeded" message is returned and a notification is sent from the menu bar.
- **One configuration, two front ends:** the settings page (Service, Models, Routing, Access, Logs) and the `unione` command line read and write the same data.
- **Sanitized errors and logs:** clients only get generic error text; upstream gateway, vendor and key details are never exposed.

### Service: status, end-to-end tests, dependent containers

Check that the gateway and its containers are healthy and start, stop or restart them. Each model service has a Test button that sends a minimal request through the local gateway with the access key and shows which provider and model actually responded.

![Service page](assets/screenshots/service-en.png)

### Routing: model order for each service

Each service has its own ordered member list: drag to reorder, pin to top, add or remove members. The global policy is Sequential or Random. Members marked unavailable are skipped for now.

### Access: ready-to-copy configuration snippets

The page shows both endpoint URLs, the access key (masked by default) and configuration snippets for Claude Code, Codex and OpenCode, with optional tuning of default model, context length, max output and compaction.

![Access page](assets/screenshots/access-en.png)

### Also in the settings page

- **Models:** all models grouped by provider, with supported protocols, context length, max output and availability.
- **Scan:** point it at a directory and watch which files were read and which providers and models were found. Keys go only to the local secrets file.
- **Logs:** one result line per call (time, service, model that answered, protocol, tokens, latency, success). Request and response bodies are not recorded.

## How it works

![UniOne architecture](assets/architecture.svg)

- **Request path:** client tool -> `unione-proxy` -> LiteLLM -> upstream provider. LiteLLM keeps deployments and access keys in Postgres and writes one result line per call to the request log.
- **Management path:** the menu bar app supervises the control service and opens the settings window. The control service reads and writes configuration and keys in `~/.unione`, syncs deployments to the LiteLLM admin API through the front proxy, and sends health probes and test requests directly to the upstream providers.
- **Containers:** the front proxy `unione-proxy` (the only published port, bound to `127.0.0.1:4321`), LiteLLM (no published port) and Postgres. Image versions are pinned in `compose/docker-compose.unione.yml`.
- **Control service and app:** the control service (Python / FastAPI) listens on `127.0.0.1:4390` and serves the settings page; the command line does not need it to be online. The menu bar app (Swift) provides the status icon, notifications and the settings window.

## Requirements

- macOS (the menu bar app, start at login and `unione open` are macOS only).
- Docker Desktop with Compose v2.
- Python 3.11 or later; dependencies are in `requirements.txt` (FastAPI, Uvicorn).
- Swift command line tools (`xcode-select --install`; `swiftc` and `codesign` are needed) to build the menu bar app. The app is ad-hoc signed and not notarized.
- The command line and control service may work on other Unix-like systems, but have only been verified on macOS.

## Installation

### Standard installation

```bash
git clone <this repository URL> unione && cd unione
python3 -m pip install -r requirements.txt

# Put the command on PATH (bin/unione resolves the symlink to find the repository)
mkdir -p "$HOME/bin" && ln -s "$PWD/bin/unione" "$HOME/bin/unione"

# Make sure Docker Desktop is running, then install
unione install
```

`unione install` presets the gateway files, checks whether port 4321 is in use (it reports the process name and pid and never kills anything), runs `scripts/install-litellm.sh` to bring up the containers, builds and installs the menu bar app to `$HOME/Applications/UniOne.app`, adds the login item and runs a first scan of existing configuration.

Afterwards:

```bash
unione status     # running state and model availability under each service
unione open       # open the settings window (or click the menu bar icon)
unione key        # show the access key
```

### Trial mode (leaves your regular setup untouched)

To try UniOne without a login item or an app in `~/Applications`:

```bash
./install -bi         # build the app into dist/ and start the gateway with trial data
./run-unione start    # start the trial gateway and launch the app from dist/
./run-unione stop     # quit the app and stop the trial gateway
./install -s          # show the trial installation status
./install -U          # remove the trial (required before a standard install)
```

> **Do not double-click `dist/UniOne.app`.** It would use the regular data directory `$HOME/.unione` and would not see the trial gateway. Always start the trial with `./run-unione start`.

Trial data lives in `$HOME/.unione-trial` (`-e dev` and similar use `$HOME/.unione-trial-<env>`, and `-d <dir>` picks any directory). Defaults can be changed in `build-configuration`. `./run-unione` also supports `restart`, `status`, `open`, `logs` and `test`; run `./run-unione -h` and `./install -h` for details.

Only one UniOne can run on a machine at a time, because port 4321 can be held by one gateway only.

## Quick start: connect your tools

Add providers and models in the Models page (or run `unione scan` to import existing configuration), then copy the access key from the Access page. Endpoints:

- Anthropic protocol: `http://127.0.0.1:4321`
- OpenAI protocol: `http://127.0.0.1:4321/v1`

The snippets below match what the Access page generates by default (the port follows your saved setting; replace `<access key>` with your key). The page also adds optional entries such as context size, max output and compaction settings.

**Claude Code** (the `env` section of `~/.claude/settings.json`):

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "http://127.0.0.1:4321",
    "ANTHROPIC_AUTH_TOKEN": "<access key>",
    "ANTHROPIC_MODEL": "unione-mid",
    "ANTHROPIC_DEFAULT_OPUS_MODEL": "unione-max",
    "ANTHROPIC_DEFAULT_SONNET_MODEL": "unione-mid",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "unione-min",
    "CLAUDE_CODE_SUBAGENT_MODEL": "unione-mid"
  }
}
```

**Codex** (`~/.codex/config.toml`):

```toml
model_provider = "unione"
model = "unione-mid"

[model_providers.unione]
name = "UniOne"
base_url = "http://127.0.0.1:4321/v1"
wire_api = "responses"
experimental_bearer_token = "<access key>"
```

**OpenCode** (save as `opencode.jsonc`):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "unione": {
      "package": "@opencode/ai/providers/openai-compatible",
      "name": "UniOne",
      "settings": {
        "baseURL": "http://127.0.0.1:4321/v1",
        "apiKey": "<access key>"
      },
      "models": {
        "unione-max": {"name": "unione-max"},
        "unione-mid": {"name": "unione-mid"},
        "unione-min": {"name": "unione-min"}
      }
    }
  },
  "model": "unione/unione-mid"
}
```

The OpenCode configuration format changes between versions; treat the snippet generated by the Access page as authoritative.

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
| `unione status` | Print run state, port, global policy and model availability under each service |
| `unione config` | Interactive configuration: view status, pin a model, switch the global policy (needs a terminal) |
| `unione scan` | Scan the remembered paths for `settings.json.*` and import providers and models |
| `unione install` / `uninstall` / `reinstall` | Install, uninstall, or uninstall and install again (keeps configuration and keys); uninstall asks whether to delete data when a terminal is present |
| `unione open` | Open the settings window (macOS only, requires the app to be installed) |
| `unione test` | Probe every model once, update availability and print one result per line |
| `unione logs` | Show the request log; `--container` shows container output, `-f` keeps following |
| `unione key` | Show the current access key; `--new` generates a new key, `--set <key>` sets one manually |
| `unione autostart on` / `off` | Turn start at login on or off (macOS only) |

`-h` / `--help` works with any command. Exit status: `0` success (for `status`, the service is running; for `test`, all models are available); `1` service not ready or operation failed (including Docker not running); `2` usage error.

## Configuration

Environment variables (all optional; see `.env.example`):

| Variable | Purpose | Default |
|---|---|---|
| `UNIONE_HOME` | Data directory | `$HOME/.unione` (mode 0700) |
| `UNIONE_PYTHON` | Python interpreter | `python3` on `PATH` |
| `UNIONE_LANG` | Force the command line language (`zh` or `en`) | See [Language](#language) |
| `UNIONE_CTL_PORT` | Control service port | `4390` |
| `UNIONE_SCAN_DEFAULT` | Default scan path | `~/.claude/` |
| `UNIONE_TOOLS_HOME` | "Home directory" used to find default configs of Codex, OpenCode and similar tools | The user's home directory |
| `UNIONE_CATALOG_URLS` | Lookup URLs of public model catalogs (models.dev, OpenRouter), comma-separated; an empty string disables network lookups | Built-in public URLs |
| `UNIONE_INSTALL_SCRIPT` | LiteLLM install script | `scripts/install-litellm.sh` in the repository |
| `UNIONE_LEGACY_SETTINGS` | Client config file to rewrite during migration; if unset, no file is modified | Unset |
| `UNIONE_REPO` | Repository root used by the menu bar app | Written at build time |
| `UNIONE_NO_APP` | If non-empty, skip actions related to the menu bar app | Unset |
| `NO_COLOR` | If non-empty, print words instead of colored markers | Unset |

The gateway port defaults to `4321` and can be changed in the Service page of the settings.

Contents of `$UNIONE_HOME`:

```
config.json, secrets.json     configuration and keys (mode 0600)
backups/                      snapshots taken before scans, the latest 5 are kept
run/                          token, port, lock, sync state, availability state
logs/ctl.log                  control service log (sanitized)
gateway/                      .env (master key, database password, mode 0600),
                              docker-compose and config.yaml, callback and front proxy scripts,
                              logs/requests-YYYYMMDD.jsonl (request log, kept for 14 days)
```

## Language

The menu bar app and settings page follow the system language: English, or Simplified Chinese on a Chinese system. The command line and install scripts pick their language in this order: `UNIONE_LANG` (`zh` or `en`), then `LC_ALL`, `LC_MESSAGES`, `LANG`; if none decides, the default is Chinese. For English output set, for example, `UNIONE_LANG=en`.

## Security and privacy

- All services listen on the loopback address (`127.0.0.1`) only; nothing is exposed to the LAN or the internet.
- Provider keys and the access key are stored in `$UNIONE_HOME/secrets.json` (mode 0600). The gateway master key, `LITELLM_SALT_KEY` and the database password are generated randomly by the install script and stored in `$UNIONE_HOME/gateway/.env` (mode 0600). Keep this file when reinstalling, otherwise credentials already stored in the database become unreadable.
- The settings page is protected by a random local token and a session cookie, and validates Host and Origin.
- Logs and error messages are sanitized: keys, tokens and URLs containing passwords are masked, and upstream errors returned to clients keep only generic text.
- Nothing leaves your machine except calls to the upstream providers you configure (and the optional public model catalog lookups). There is no telemetry.
- `unione key --set <key>` ends up in your shell history.
- Do not commit `$UNIONE_HOME` to version control.

## Migrating from an old LiteLLM gateway

If you previously ran a LiteLLM gateway on `127.0.0.1:4000`, `unione install` asks at the end (in a terminal) whether to deactivate it. If you set `UNIONE_LEGACY_SETTINGS=<client config file>`, UniOne can also back up that file and point its address, key and model names at the new gateway; without it, no client configuration file is touched. Stopping the old gateway only runs `docker compose stop`: containers and volumes are not deleted, and you can roll back with `docker compose -p <old project name> start`. A modified file first gets a timestamped `.bak-` backup in the same directory.

## Troubleshooting / FAQ

**`unione install` says port 4321 is in use.** The process name and pid are reported. End that process yourself and retry; UniOne never does it for you. If the holder is an earlier trial installation, run `./install -U` first.

**Can the trial and regular versions be installed together?** No. Both need port 4321, and only one UniOne can run at a time. Remove one before installing the other.

**Docker is not running.** Start Docker Desktop (the Service page also has a button for it). The command line prints "Docker is not running" and exits with status 1.

**The settings window shows "starting".** The gateway is not ready yet. Wait a moment, check `unione status`, and make sure Docker is running. In trial mode, make sure you started the app with `./run-unione start` and not by double-clicking it.

**Python interpreter not found.** Python 3.11 or later is required. Point to it with `UNIONE_PYTHON=/path/to/python3` and make sure the packages in `requirements.txt` are installed.

**A model shows "unavailable".** Click Test in the settings or run `unione test`. The sanitized error is shown on the model row; once it recovers, the monitor puts the model back into routing.

**How do I change the access key?** Run `unione key --new`. The old key stops working immediately; update your client configurations afterwards.

## Contributing

Issues and pull requests are welcome. Please note that automated tests are not included in this repository, so describe how you verified a change.

## Third-party notices

`scripts/install-litellm.sh` comes from the quickstart script of [LiteLLM](https://github.com/BerriAI/litellm) and keeps its original license (MIT). The gateway runs the official LiteLLM and Postgres container images, which are subject to their own licenses.

## License

UniOne is licensed under the [PolyForm Noncommercial License 1.0.0](LICENSE). It is free for personal, research and other non-commercial use. Commercial use requires a separate license from the author.

Because it restricts commercial use, this license is not an OSI-approved open source license; the project is source-available.
