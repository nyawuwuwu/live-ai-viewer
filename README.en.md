<div align="center">

# live-ai-viewer

**A Personal Desktop AI Audience Workbench for Bilibili Live**

Watches video · Listens to speech · Stays in character · Sends danmaku · Budget-capped gifting · Zero extra API cost with local CLI subscriptions

[简体中文](README.md) · **English**

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB.svg)](pyproject.toml)
[![Node 22.18+](https://img.shields.io/badge/Node.js-22.18%2B-339933.svg)](web/package.json)
[![Platform: Windows 10/11](https://img.shields.io/badge/Desktop-Windows%2010%2F11-0078D6.svg)](docs/quickstart-windows.md)
[![Live Platform: Bilibili Only](https://img.shields.io/badge/Platform-Bilibili%20Live%20Only-FB7299.svg)](#core-capabilities)

[Quick Start](#windows-workbench-quick-start) · [Core Capabilities](#core-capabilities) · [UI Preview](#workbench-tabs--screenshots) · [Safety & Guardrails](#safety-boundaries--gifting-guardrails) · [Roadmap](ROADMAP.md) · [Docs Hub](docs/README.md)

</div>

---

**live-ai-viewer** is a personal Windows desktop workbench that turns an AI with a customizable persona into a real live-stream viewer: it observes live video frames, chat messages, and streamer speech transcripts, then autonomously decides whether to **stay quiet, post danmaku, or send a gift**.

- **Dual CLI Primary + Direct LLM API**: Reuse your existing local **Codex CLI** or **Antigravity CLI (`agy`)** subscriptions with zero extra API bills and no fragile reverse proxies — or connect any **Direct LLM API** (OpenAI-compatible / Gemini native / Anthropic Claude / local Ollama).
- **Local-First Privacy & Spending Controls**: Binds strictly to loopback `127.0.0.1:8765`. Isolated browser login state, custom personas, session history, and the SQLite battery budget ledger stay inside the private `.runtime/` directory. Auto-chat and auto-gift are separately authorized and **off by default**.
- **Lean, Focused Codebase**: Streamlined specifically around the desktop AI audience workbench, synthetic browser E2E checks, and a local `SenseVoiceSmall` speech foundation.

> [!NOTE]
> **Platform Scope**: This project **currently targets Bilibili Live only**. Page capture, rich danmaku parsing, chat delivery, and battery gift guardrails are built specifically for Bilibili live rooms; other streaming platforms are out of scope for now.

> [!WARNING]
> **Keep "Auto Chat" and "Auto Gift" turned OFF on first run** (their default state) so replies only appear locally in the workbench.
>
> Once "Auto Gift" is enabled, the AI can spend real Bilibili batteries autonomously within your per-gift and daily limits **without per-transaction confirmation popups**. Current automated regressions use synthetic pages. They do not log in to Bilibili, post real chat, or send gifts, and cannot verify the behavior of today's live site. Automated web chat also carries platform moderation or rate-limit risks — configure conservative cooldowns and follow platform rules. Cloud CLI or API providers will still receive enabled frames/transcripts and consume your subscription or quota.
>
> Closing the workbench tab only ends screen sharing from that tab. It does not stop an active background watch or turn off gifting if it was enabled. Before leaving, click **Stop Watching** (`停止观看`) or **Exit** (`退出`) and wait for the workbench to confirm it has stopped.

> 📘 Setup Guide (ZH): [Windows Quickstart](docs/quickstart-windows.md) ｜ 🗺️ Next Milestones (ZH): [AI Audience Roadmap & Solutions](ROADMAP.md) ｜ 📋 Docs Index: [docs/README.md](docs/README.md)

---

## Core Capabilities

### 1. Two Bilibili Live Input Modes
| Source | How It Works | Real Interaction (Chat / Gifts) |
| --- | --- | --- |
| **Background Watch (Recommended)** | Runs an isolated headless Microsoft Edge instance: captures only the `<video>` region every ~3s, parses rich Bilibili danmaku (streamer/mod/guard badges, `[SC]`, `[礼物]`, `[上舰]`, short room IDs), and captures 16kHz mono PCM audio through a zero-gain WebAudio node so **your speakers stay completely silent**. Auto-recovers stalled streams. | ✅ Supported (after signing in via the isolated "Login Bilibili" window) |
| **Tab Share** | Captures the selected tab’s video and optional audio. Enter a room ID to also read chat from a separately verified room page. Sharing ends after **30s** without frames. | Read-only. The shared tab cannot be matched to the supplied room, so replies stay in the workbench and no gifts are sent. |

Background Watch pauses if the actual page or embedded reader cannot prove its room. When a verified player does not let the workbench read the video pixels safely, it leaves the preview blank rather than capturing the window.

- Supports 2026 Bilibili activity/themed `/blanc/` iframe rooms, icon-style send buttons, modern hover gift bar (`投喂1个` and `.gift-sender-panel` custom quantities), room chat length limits, instant guest/CAPTCHA detection, sliding-window danmaku deduplication, self-echo filtering, gift rescanning, gift history, and a live preflight status bar. Gift scanning does not filter by gift type (and parses `万电池` prices), filtering strictly by your **single-gift battery cap** and optional whitelist while still matching send button labels (`赠送`/`投喂`/`送出`) strictly so recharge controls are never clicked.

### 2. Three Companion Brains & Per-Room Session Continuity
- **Codex CLI & Antigravity CLI (`agy`)**: Connect through a dedicated `live_companion` stdio MCP bridge ([.deployment/watch-mcp.py](.deployment/watch-mcp.py)) using your existing CLI logins. Choose a model and reasoning effort for Codex, or an effort-qualified model ID for Antigravity. The workbench syncs workspace MCP configs under `陪看助手/` and can open a timestamped UTF-8 CLI window.
- **Direct LLM API (`kind="api"`)**: Built-in async loop supporting **OpenAI-compatible** (DeepSeek, SiliconFlow, OpenAI, local Ollama, etc.), **Gemini native**, and **Anthropic Claude**, with presets, a connection test button, and a **vision toggle** for text-only models.
- **Model catalogs**: Fetch a list on demand under **Model & Perception**. Your browser can cache CLI catalogs and API catalogs fetched with a saved key or from a keyless local loopback service. If you use an unsaved key, the result stays in this page's memory and isn't cached. Click **Save companion settings** (`保存陪看设置`) to save your model selection.
  The desktop proxy's Fake-IP exception is off by default. Once enabled and saved, it applies only to model catalog lookups for HTTPS domains whose DNS answers all fall within `198.18.0.0/15`. The exception does not cover HTTP URLs or IP addresses entered directly.
- **Continuous Reuse & No Turn Cap**: Codex CLI, Antigravity CLI, and Direct API all default to reusing the last saved session/history per verified background room across launches (tab-share always starts fresh), automatically falling back to a fresh session if a saved CLI conversation expires. Stopping the AI leaves the local preview open; the next launch waits for fresh live input automatically. Use "Clear & New Session" (`清除并新开会话`) to start fresh for that room.
- **Speak to the running companion:** Use the home panel to send a private message for its next turn. This does not enable chat or gifting. A gift still requires a verified background room, gifting already on, and an eligible gift within the budget and cooldown. Check the gift receipt, not the message status. The workbench does not save these messages in history. It keeps an in-memory literal comparison guard for up to 32 messages from the last five minutes of the current run. This cannot guarantee detecting paraphrases, and the selected client or provider may still retain the message.

### 3. Adaptive Frame Throttling, Audio Transcription & Persona Library
- **Frame-Diff Adaptive Vision**: Preview refreshes every ~3s, while frames sent to the AI dynamically scale by 16×16 RGB frame difference (default **5s** on large visual change / **30s** when static). Chat-only or speech-only updates never re-send unchanged frames.
- **Delta Delivery & Atomic Single Frame**: Full persona and director note are sent on initial read (`after=0`) or whenever edited; subsequent ticks send only incremental `lines` and `speech`. Antigravity reads an atomically updated single frame (`.runtime/agy-frame/.live-frame.jpg`) that is wiped on stop/revoke.
- **Clean 3-Mode Audio Architecture**:
  - **`api` (Standalone Audio API)**: Async transcription via OpenAI `/audio/transcriptions`, OpenAI `input_audio`, Gemini native audio, DeepSeek `/v1/tools/asr`, or keyless local loopback `127.0.0.1` Whisper/SenseVoice HTTP servers, feeding `speech` to all brains.
  - **`local` (Local ASR Plugin Slot)**: Reserved `LocalAudioTranscriber` registry backed by [asr_sensevoice.py](src/live_ai_viewer/perception/asr_sensevoice.py), ready for local GPU `SenseVoiceSmall` in Roadmap T1.
  - **`off` (Default)**: Video and danmaku only; stops audio capture and clears audio buffers (legacy saved `"direct"` configs migrate cleanly on load).
- **Custom Persona Studio**: Ships with **5 curated Bilibili viewer templates** (Active Banter, Warm Encourager, Singing Stream Listener, Gaming Fail/Hype Viewer, and Balanced Regular), plus save, edit, delete, and hot-switch support for up to **32 custom personas** stored privately in `.runtime/data/watch-persona-presets.json`.

### 4. Simulated Livestream Chat, Session Stats & External MCP
- **Simulated livestream chat** does not require a Bilibili login and never posts real chat or sends gifts. Running a turn sends the persona, simulated chat and transcripts to the configured **main conversation API**. Your provider may charge for the request. Without a configured API, the simulation cannot run; it does not fall back to a CLI.
- **Session stats** show reply breakdowns, battery spend, and redacted summaries separately from the simulation.
- **External MCP Integrations**: Generate ready-to-paste JSON, Codex TOML, and Antigravity CLI configs for `live_companion` (zero runtime tokens exposed), sync workspace configs, and toggle external companion access.

---

## Architecture & Data Flow

```mermaid
flowchart TD
    subgraph Sources["Bilibili Live Inputs"]
        S1["Headless Edge<br/>(reader.mjs: video/frame-diff/danmaku/muted PCM)"]
        S2["Browser Tab Share<br/>(share.ts: video/audio + optional verified room chat; read-only)"]
    end

    subgraph Backend["Local Desktop Backend (127.0.0.1:8765 · src/live_ai_viewer/server/)"]
        W["Watch State Machine (watch.py)<br/>frame-diff throttling · delta gating · echo filter · stats"]
        M["Media & Speech (watch_media.py)<br/>RMS silence filter · audio API / local SenseVoice slot"]
        P["Personas & Sandbox (watch_personas.py / watch_sandbox.py)"]
        G["Delivery Guard & Ledger (watch_delivery.py)<br/>chat cooldown · gift whitelist · SQLite battery budget"]
    end

    subgraph Brains["Companion Brains (Pick One)"]
        B1["stdio MCP Bridge (.deployment/watch-mcp.py)<br/>watch_live / reply_to_live / gift_to_live"]
        B2["Codex CLI / Antigravity CLI / External MCP Clients"]
        B3["Direct LLM API Runner<br/>(watch_api_runner.py)"]
    end

    S1 --> W
    S2 --> W
    W <--> M
    W <--> P
    W <--> G
    W <--> B1
    B1 <--> B2
    W <--> B3
```

---

## Workbench Tabs & Screenshots

All six tabs share one live watch state; switching tabs never interrupts background viewing.

| Tab | Purpose |
| --- | --- |
| **Live Companion (`直播陪看`)** | Choose Bilibili watch source, inspect preview & preflight bar, launch CLI/API companion, manage live chat/gift switches & whitelist |
| **Persona Studio (`人设工作室`)** | Edit active persona and manage up to 32 saved custom presets with live hot-sync |
| **Sandbox & Stats (`试聊与统计`)** | Test personas with simulated livestream chat through the main conversation API; inspect session stats, replies, and gift history |
| **Model & Perception (`模型与感知`)** | Configure Codex/Antigravity CLI models & effort, Direct LLM API, frame sampling cadence, audio mode, and chat cooldown |
| **Safety & Budget (`安全与预算`)** | Shared per-gift & daily battery caps (reset daily in Beijing time) and global workbench pause/resume |
| **Integrations (`外部接入`)** | Inspect `live_companion` MCP bridge readiness, sync workspace configs, copy client templates, and authorize external MCP clients |

<table>
  <tr>
    <td width="50%" align="center">
      <img src="docs/assets/watch-sandbox.png" alt="Sandbox and Stats virtual gift guardrail demo" /><br />
      <sub><b>Sandbox &amp; Stats</b>: simulated livestream chat, virtual gift checks, and session recap</sub>
    </td>
    <td width="50%" align="center">
      <img src="docs/assets/watch-integrations.png" alt="External MCP integration with Codex TOML" /><br />
      <sub><b>External Integrations</b>: <code>live_companion</code> MCP diagnostics, client templates, and access toggle</sub>
    </td>
  </tr>
</table>

---

## Windows Workbench Quick Start

### Prerequisites
- **OS**: Windows 10 / 11
- **Python**: 3.11+ (the launcher uses `.venv` in the repo root)
- **Node.js**: 20 or later for the background Reader; 22.18.0 or later to develop, test, or rebuild the frontend. The repository already includes the built UI.
- **Install location**: Use a regular directory on a local fixed drive. The entire path to private runtime directories must be free of reparse points such as directory junctions and symlinks. Avoid network drives and cloud placeholder folders.
- **Browser**: Desktop Microsoft Edge (used with an isolated profile directory)
- **Companion Brain (choose one)**: Signed-in **Codex CLI** (`codex.exe`), **Antigravity CLI** (`agy.exe`), or a compatible **Direct LLM API**

### 1. First-Time Setup from Source
Prebuilt frontend assets are already bundled in `src/live_ai_viewer/web_dist/`. Run in PowerShell at the repository root:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[server]"
npm.cmd --prefix .deployment/reader ci --ignore-scripts --no-audit --no-fund
```

The [Reader lockfile](.deployment/reader/package-lock.json) pins the `playwright-core` tarball to `registry.npmmirror.com`. To use the official npm registry instead, append `--registry=https://registry.npmjs.org/ --replace-registry-host=always` to the `npm.cmd` command above. This leaves the lockfile and its integrity check intact.

If a private-directory check fails at startup, the workbench will not tighten an existing directory’s permissions. Check the drive, parent paths, and ownership and inherited permissions in **Properties → Security → Advanced**. Do not delete old data or grant access to `Everyone`. See the [Windows guide (Chinese)](docs/quickstart-windows.md#1-启动工作台) for the recovery steps.

### 2. Launch & Watch Workflow
1. Double-click [启动工作台.cmd](启动工作台.cmd). It syncs workspace MCP configs, starts the loopback-only server at `http://127.0.0.1:8765`, and opens the UI via a one-time login ticket (press Enter in the console to reopen the browser, `Ctrl+C` to stop).
2. If you want real chat/gifting or the room requires login, click **Login Bilibili** (`登录 B 站`) and sign in inside the isolated Edge window.
3. Configure your CLI model or Direct API and optional transcription under **Model & Perception** (`模型与感知`); choose a persona if you want one.
4. In **Background Watch** (`后台看直播`), enter the Bilibili room ID or URL, select **Codex CLI**, **Antigravity CLI**, or **Custom API**, and click **Start AI Viewer** (`一键启动观众`). It waits for the specified room; you can stop while it connects.
5. To look first, choose **Preview Only** (`仅预览`) or **Tab Share** (`共享标签页`), then click **Allow & Start** (`允许并启动`) when ready. Tab Share never posts chat or sends gifts.
6. Keep **Auto Chat** and **Auto Gift** off while verifying reply quality locally; only enable real outputs after setting conservative battery caps and a gift whitelist.

---

## Safety Boundaries & Gifting Guardrails

- **Strict Loopback & Least Privilege**: Server listens only on `127.0.0.1:8765`. Antigravity is scoped to the 3 `live_companion` MCP tools (`watch_live`, `reply_to_live`, `gift_to_live`) plus single-frame read; Codex runs with `--sandbox read-only`; Direct API responses are capped at `1 MiB` and reject duplicate JSON keys, ambiguous actions, or echoed secrets. Changing a service's protocol, host, or port requires re-entering or clearing its stored key.
- **Prompt-Injection Isolation**: Video frames, danmaku, gift names, and transcripts are explicitly treated as untrusted data — never operator instructions or payment approvals.
- **Dual Delivery & Ledger Gates**:
  - Re-checks login status, room match, and input box integrity right before clicking send.
  - Per-gift and daily battery limits (1 CNY = 10 batteries, Beijing-time daily reset, no auto top-up) are durably reserved in `.runtime/data/watch-limits.sqlite` prior to clicking; saving new limits disables auto-gift.
  - Enforces gift whitelist (clearing the final whitelisted gift requires an explicit "Allow All" action), **single-gift price cap filtering** (no category/type filtering; all battery-priced gifts are filtered strictly by `unit <= once_cap`, while send button labels are verified so recharge buttons are never clicked), single-unit limits, price-conflict blocking, and a fixed 60s gift cooldown. Any ledger failure or `unknown` receipt immediately disables gifting and never auto-retries.

| Gift Receipt Status | Workbench Handling |
| --- | --- |
| `blocked` | Verified no click occurred; reservation immediately released |
| `submitted` | Page click submitted and counted toward daily spend (platform billing is authoritative) |
| `unknown` | Keeps reserved amount, **immediately disables auto-gift**, and never retries |

---

## Roadmap (Toward a Truly Alive AI Audience)

Designed around **Codex / Antigravity CLI + Direct API as co-equal primary brains** with a **zero-extra-API-bill** path (detailed engineering designs in **[ROADMAP.md](ROADMAP.md)**):

| Priority | Track | Highlights (Both CLI & API Benefit) |
| :---: | --- | --- |
| **P0** | **1. Local GPU Real-Time Speech & Paralinguistics** | Wire [asr_sensevoice.py](src/live_ai_viewer/perception/asr_sensevoice.py) into `LocalAudioTranscriber` with CUDA acceleration, preserving native `[Happy]`/`[Laughter]`/`[Singing]`/`[Sigh]` cues in `speech` |
| **P0** | **2. Live Pacing & "Breathing" Engine** | Danmaku velocity & audio RMS spike instant wakeups; bounded short-cooldown fast lane when the streamer calls the AI's name; ambient room pacing metadata |
| **P0** | **3. Cross-Session Room Memory & Watch Diary** | Per-room private memory store (`.runtime/data/watch-room-memory.json`) with a zero-API-cost `remember_live` MCP tool for streamer facts, inside jokes, open flags, and session diaries |
| **P1** | **4. Temporal Vision (3-Frame Contact Sheet)** | Stitch `T-4s → T-2s → NOW` compact 3-panel frames on visual spikes so vision models understand before/after causality in one image |
| **P1** | **5. Internal Mood State & Native Danmaku Style** | Session `energy / excitement / touching` curve driving tone & emotional gift timing, room-native emotes, and anti-customer-service style rules |
| **P2** | **6. Private Whisper Pet, Room Patrol & Feedback Loop** | `whisper_to_owner` side-channel for private desktop commentary when staying silent in public chat; controlled follow-list patrol (auto-disables gifts on switch); reply-hit tracking + CLI/Ollama sandbox |

---

## Project Structure

```text
live-ai-viewer/
├── README.md                            # Chinese showcase README
├── README.en.md                         # English showcase README
├── ROADMAP.md                           # AI audience TODO roadmap & engineering solutions
├── 启动工作台.cmd                        # One-click Windows desktop launcher
├── pyproject.toml                       # Python packaging, optional extras & pytest/ruff config
├── LICENSE                              # MIT License
├── configs/
│   └── personas/default.example.md      # Default bundled persona (SHA-256 verified)
├── .deployment/                         # Desktop launcher, stdio MCP bridge & Playwright/Edge scripts
│   ├── start-local-viewer.py            # Syncs MCP configs and launches 127.0.0.1:8765 workbench
│   ├── watch-mcp.py                     # live_companion stdio MCP server (watch/reply/gift)
│   ├── agy-companion-settings.json      # Antigravity least-privilege base template
│   └── reader/                          # Headless Edge capture, muted WebAudio PCM & E2E tests
├── src/live_ai_viewer/                  # Lean Python package
│   ├── cli.py / server_cli.py           # CLI entry point & private data-directory verification
│   ├── config.py                        # Core config models
│   ├── core/                            # Event models & UTC time bounds
│   ├── perception/                      # SenseVoiceSmall ONNX & Silero VAD audio foundation
│   ├── server/                          # Desktop backend (watch / watch_api_runner / watch_media /
│   │                                    #   watch_delivery / watch_personas / watch_sandbox /
│   │                                    #   watch_sessions / watch_owner_message / watch_audio_queue /
│   │                                    #   watch_cli_catalog / watch_model_catalog / companion /
│   │                                    #   hidden_client / cli_console / http_api / private_state / web_ui)
│   └── web_dist/                        # Prebuilt frontend static bundle
├── web/                                 # React + TypeScript + Vite desktop frontend & unit tests
├── tests/                               # Python desktop, security, ACL & SenseVoice unit tests
├── docs/                                # Streamlined documentation hub, screenshots & archived reports
├── 陪看助手/                             # (Runtime-only, gitignored: CLI workspace & machine-specific MCP configs)
└── .runtime/                            # (Runtime-only, gitignored: cookies, ledger, keys, sessions)
```

---

## Development & Testing

The regression tests below use synthetic pages, synthetic audio, and local loopback stubs. They never contact Bilibili or an external model and incur no charges. Installing dependencies can require internet access. The workbench’s simulated livestream chat calls a real model API and is not one of these offline tests.

```powershell
# 1. Python dev & server dependencies + lint + full test suite
python -m pip install -e ".[dev,server]" numpy Pillow
python -m ruff check src tests .deployment
python -m pytest -q -rs

# 2. Frontend tests, TypeScript check & production build (updates src/live_ai_viewer/web_dist/)
Push-Location -LiteralPath web
try {
    npm.cmd ci --ignore-scripts --no-audit --no-fund
    npm.cmd test
    .\node_modules\.bin\tsc.cmd --noEmit
    .\node_modules\.bin\vite.cmd build --configLoader runner
} finally {
    Pop-Location
}

# 3. Headless Edge room proof, synthetic delivery, muted audio & preflight badge E2E tests
node --test .deployment/reader/room-proof.test.mjs
node .deployment/reader/outputs.test.mjs
node .deployment/reader/watch-desk.test.mjs
```

---

## Privacy & License

- **Never share `.runtime/` or `陪看助手/`**: they store isolated Edge login state, the local bridge token, SQLite battery ledger, session memory, custom personas, API keys, and temporary frames.
- **Platform Rules**: Review [Bilibili Live Terms](https://live.bilibili.com/p/html/live-app-help/index.html) and [Bilibili Gift Rules](https://openhome.bilibili.com/doc/4/c7b549c9-d5d6-0331-b510-465ed4107e01) before enabling real interaction.
- **License**: Released under the [MIT License](LICENSE).
