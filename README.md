<div align="center">

<img src="docs/assets/chimey-logo.webp" width="180" alt="Chimey Logo" />

# Chimey

**A Telegram AI groupmate with long-term memory and social awareness — customizable personas & expressive voices, years of searchable group history, multimodal vision, and well-timed proactive engagement**

**🌐 English · [简体中文](README.zh-CN.md)**

[![Python](https://img.shields.io/badge/Python-3.12%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![aiogram](https://img.shields.io/badge/aiogram-3.17%2B-2CA5E0?logo=telegram&logoColor=white)](https://docs.aiogram.dev/)
[![PostgreSQL](https://img.shields.io/badge/PostgreSQL-18%20pgvector%20%2B%20BM25-4169E1?logo=postgresql&logoColor=white)](https://github.com/pgvector/pgvector)
[![Redis](https://img.shields.io/badge/Redis-7.2%2B%20Stream-DC382D?logo=redis&logoColor=white)](https://redis.io/)
[![License](https://img.shields.io/badge/License-AGPL--3.0-green.svg)](LICENSE)

[Preview](#-preview) · [Quick Start](#-quick-start--deployment) · [Features](#-key-features) · [Usage & Console](#-group-chat--admin-console) · [MCP Server](#-mcp-server--oauth-21) · [Architecture](#-architecture) · [Utilities](#-utilities--history-import)

</div>

---

**Chimey** is an AI groupmate built specifically for Telegram groups and supergroups, engineered to solve the classic pain points of chat bots: amnesia, hallucinated quotes, spammy interruptions, and painful configuration.

- Group members can mention `@bot`, run `/ask`, reply directly to any bot message, or send/quote images for grounded Q&A, clickable message deep links, and expressive voice replies, and manage their own per-group memories and privacy toggles privately via `/memory`.
- Group admins can switch preset personas (and their bound voices) directly inside any group via `/persona`, and maintain shared group knowledge via `/groupmemory`.
- Super Admins manage everything live in a **full Telegram inline DM console** — LLM providers & pricing, vector/BM25 retrieval, user & group memory, TTS voices, Credits rate limits, proactive engagement, multi-bot ownership, MCP OAuth 2.1 clients, and bilingual UI (`English` / `简体中文`) with zero restarts.

---

## 📸 Preview

### Group Chat Experience

| Group Memory Search & Message Deep Links | Multimodal Vision & Expressive Voice (TTS) |
| :---: | :---: |
| <img src="docs/assets/screenshots/chat-rag-deeplink.jpeg" width="420" alt="Group Memory Search and Deep Links" /> | <img src="docs/assets/screenshots/chat-vision-tts.jpeg" width="420" alt="Multimodal Vision and Expressive Voice" /> |

| Dual-Track Proactive Engagement | In-Group `/persona` Preset Switcher |
| :---: | :---: |
| <img src="docs/assets/screenshots/chat-proactive.jpeg" height="320" alt="Proactive Engagement" /> | <img src="docs/assets/screenshots/chat-persona-panel.jpeg" height="320" alt="In-Group Persona Switcher" /> |

### Super Admin DM Console

| Console Home & Global Config Center |
| :---: |
| <img src="docs/assets/screenshots/admin-root-global-config.jpeg" width="720" alt="Super Admin Console and Global Config" /> |

| Per-Group Fine-Grained Control Panel |
| :---: |
| <img src="docs/assets/screenshots/admin-group-panel.jpeg" width="720" alt="Per-Group Control Panel" /> |

---

## 🚀 Quick Start & Deployment

### ⚡ One-Click Interactive Deployment (Recommended)

> 💡 **Platform note**: **Linux / macOS** (and Windows WSL2) can run the one-click script below directly. For **native Windows** (PowerShell / CMD), expand the Manual Deployment Guide below.

Chimey includes a bilingual interactive installer [`deploy.sh`](deploy.sh) (supports `--lang en|zh` or auto-detects your terminal locale) that works both as a **remote one-liner** and **locally inside a cloned repo**, supporting **Docker Compose (bundled PG18 + Redis)** or **local `uv` source mode**:

```bash
# Option 1: Remote one-liner on a fresh server (clones repo and launches wizard)
curl -fsSL https://raw.githubusercontent.com/Code2qing/Chimey/main/deploy.sh | bash

# Option 2: Run directly from a cloned repository
git clone https://github.com/Code2qing/Chimey.git
cd Chimey
./deploy.sh
```

What the installer handles automatically:
- **Bilingual CLI & Language Seed**: Auto-detects locale (or accepts `--lang en|zh` / `CHIMEY_LANG`), lets you confirm/switch language at Step 1, and seeds `DEFAULT_LANGUAGE` into `.env`.
- **Dependency Checks & Guided Installs**: Checks `git`, `Docker`, `Docker Compose v2`, and `uv`, offering official one-step installation when missing.
- **Guided Setup & Secure Key Generation**: Prompts for `TELEGRAM_BOT_TOKEN` (supports comma-separated multi-bot tokens with soft `getMe` check), `SUPER_ADMIN_IDS`, and `EMBEDDING_DIMENSIONS`; auto-generates a valid Fernet `LLM_CONFIG_ENCRYPTION_KEY` and a URL-safe random PostgreSQL password, plus optional advanced settings (Telethon Userbot & pool tuning).
- **Safe Re-Entry**: Automatically backs up `.env.bak.<timestamp>` before changes, preserves existing encryption keys and DB passwords by default, and enforces `chmod 600` on `.env`.
- **Health Checks & Ops Subcommands**: Generates `docker-compose.yml` and verifies container health in Docker mode; runs PG extension & Redis preflight checks, Alembic migrations, and supports foreground / background daemon / Linux `systemd` in local `uv` mode.

Daily operations subcommands:

```bash
./deploy.sh status          # Check running service status
./deploy.sh logs            # Follow live logs (e.g. ./deploy.sh logs postgres in Docker mode)
./deploy.sh restart         # Restart the service
./deploy.sh update          # git pull, rebuild/sync deps, migrate, and restart
./deploy.sh stop            # Stop the service
./deploy.sh --reconfigure   # Re-run the setup wizard to edit .env
```

<details>
<summary>🛠️ <b>Manual Deployment Guide (Native Windows / Manual Docker Compose / External PostgreSQL 18)</b></summary>

### Prerequisites: Create a Telegram Bot & Prepare `.env`

1. **Clone the repository and copy `.env.example`**:
   ```bash
   git clone https://github.com/Code2qing/Chimey.git
   cd Chimey
   cp .env.example .env
   ```

2. **Gather the 3 required credentials**:
   - **Bot Token (`TELEGRAM_BOT_TOKEN`)**: Message `@BotFather` ➔ `/newbot` ➔ set display name and a username ending in `bot` ➔ copy the `HTTP API Token` (add comma-separated tokens to `TELEGRAM_BOT_TOKENS` for multi-bot clusters).
   - **Super Admin User ID (`SUPER_ADMIN_IDS`)**: Message `@userinfobot` or `@RawDataBot` and copy your numeric `Id`.
   - **Encryption Master Key (`LLM_CONFIG_ENCRYPTION_KEY`)**: Used for Fernet encryption of LLM/TTS/Search API keys in PostgreSQL:
     ```bash
     python3 -c "import os, base64; print(base64.urlsafe_b64encode(os.urandom(32)).decode())"
     ```

3. **Edit `.env` following [`.env.example`](.env.example)**:
   - Set `TELEGRAM_BOT_TOKEN`, `SUPER_ADMIN_IDS`, and `LLM_CONFIG_ENCRYPTION_KEY`.
   - For **Docker Compose**, `POSTGRES_HOST` and `REDIS_HOST` are overridden automatically in compose. For **local source**, point `POSTGRES_*` and `REDIS_*` to your PostgreSQL 18 and Redis 7.2+ instances.
   - Set `EMBEDDING_DIMENSIONS` (default `1024`, range `1–2000`; can be rebuilt later via `scripts/rebuild_embedding_dimension.py`).
   - Optionally configure `DEFAULT_LANGUAGE` (`en` / `zh-CN` / `auto`), MCP Streamable HTTP / OAuth 2.1, or Telethon Userbot.

---

### Option A: Manual Docker Compose (Recommended)

```bash
docker compose -f docker-compose.example.yml up -d
```

Includes:
- **PostgreSQL 18** built from `docker/postgres/Dockerfile` with `pgvector`, `pg_textsearch`, and `pg_bigm` pre-installed (upgrading from PG 16? See [PostgreSQL 16 → 18 Migration Guide](docs/pg18-migration-guide.md));
- **Redis 7.2** with AOF persistence;
- **Chimey App** with `tini`, automatic Alembic migrations in `docker/entrypoint.sh`, and rotating daily/50MB logs in `./logs` (30-day retention).

---

### Option B: Local Source Run / Self-Hosted PostgreSQL

Requires **PostgreSQL 17+ (18 recommended)** with these extensions and **Redis 7.2+**:

| Extension | Source / License | Purpose | Notes |
| :--- | :--- | :--- | :--- |
| **`vector`** (`pgvector`) | [pgvector](https://github.com/pgvector/pgvector) (PostgreSQL License) | HNSW semantic vector search on `dialogue_chunks` | ≥ 0.8 (HNSW + `hnsw.iterative_scan`) |
| **`pg_textsearch`** | [timescale/pg_textsearch](https://github.com/timescale/pg_textsearch) (PostgreSQL License) | BM25 full-text ranking on `dialogue_chunks` | **Must set `shared_preload_libraries = 'pg_textsearch'` in `postgresql.conf` and restart** |
| **`pg_bigm`** | [pgbigm/pg_bigm](https://github.com/pgbigm/pg_bigm) (PostgreSQL License) | Case-insensitive & 1–2 char CJK substring acceleration on `messages` | `v1.2+` for PG 18 |
| **`btree_gin`** | PostgreSQL built-in `contrib` | Composite GIN index combining `chat_id` and `pg_bigm` | Bundled with PG |

> **Managed PG note**: Most managed cloud PG services (RDS / Supabase / Neon) do not ship `pg_textsearch` or `pg_bigm`. If your managed database cannot install custom C extensions, use **Option A** (bundled [docker/postgres/Dockerfile](docker/postgres/Dockerfile)).

Verify your PostgreSQL instance:

```sql
SHOW shared_preload_libraries; -- must include pg_textsearch
CREATE EXTENSION IF NOT EXISTS vector;
CREATE EXTENSION IF NOT EXISTS btree_gin;
CREATE EXTENSION IF NOT EXISTS pg_textsearch;
CREATE EXTENSION IF NOT EXISTS pg_bigm;
```

Install `uv`, sync dependencies, migrate, and run:

```bash
# Install uv (macOS / Linux)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Sync dependencies, run migrations, and start
uv sync
uv run alembic upgrade head
uv run python -m src.main
```

</details>

---

### ⚙️ Post-Install Checklist (Required on First Run)

1. **Add the Bot to your Telegram group (Admin recommended)**:
   - Granting group **Admin** permission lets the bot read all group messages reliably without changing BotFather Privacy Mode (in multi-bot groups, Chimey automatically elects a single owner bot per group via Redis).
2. **If not an Admin, disable Privacy Mode**:
   - In `@BotFather`, run `/setprivacy` ➔ select your bot ➔ choose **`Disable`**, otherwise Telegram will withhold normal group messages.
3. **Initialize providers in the Super Admin DM Console**:
   - DM the bot from a `SUPER_ADMIN_IDS` account and send `/start` ➔ **⚙️ Global Config** (you can toggle **English / 简体中文** at the bottom of the console home anytime):
     - **🌐 Models & Providers**: Tap **➕ Add Provider** (presets for OpenAI, Anthropic, Google Gemini, DeepSeek, OpenRouter, SiliconFlow, Alibaba DashScope, Ollama, or custom), paste your API Key, fetch models via **📡 Fetch Models**, and bind a global default Main Model.
     - **🧠 Retrieval & Vectors**: Pure-text chunking + `pg_textsearch` BM25 works out of the box even with Embedding off. To enable hybrid vector + rerank search, use **🧭 Embedding Wizard** / **🧭 Rerank Wizard**, run **🔌 Test**, and toggle on (the background `EmbeddingWorker` backfills recent chunks automatically).
     - Optionally import built-in bilingual starter personas and sample voices in **🎭 Personas** and **🔊 Voice & TTS** (from `templates/`), and configure **🌐 Web Search** or **📣 Proactive Engine**.
4. **Activate your target group**:
   - Newly joined groups stay **inactive** by default to protect API credits.
   - Send `/activate <chat_id>` in Super Admin DM (or enable it under **📋 Groups**).
5. **(Optional) Import existing Telegram group history**:
   - Import years of past messages exported from Telegram Desktop (`result.json`) using [`import_history_json.py`](#1-telegram-desktop-history-import-import_history_jsonpy).

---

## ✨ Key Features

### 1. Deterministic Engineering for Group Chat Memory

| Group Chat Challenge | Classic RAG Limitation | Chimey's Engineering Solution |
| :--- | :--- | :--- |
| **Relative Time Queries** | Asking *"what did Alice say yesterday?"* fails with pure vector similarity | **Trusted Runtime Clock + Tool Calling**: Injects an isolated `<runtime_clock>` with group timezone so the LLM computes exact ISO-8601 windows for `search_chat_history`. |
| **Event & Action Counting** | *"How many times did Bob eat ramen this week?"* causes severe count hallucinations | **SQL Aggregation + Semantic Verification**: SQL aggregates candidates & samples first; the LLM distinguishes actual events from casual mentions. |
| **Noisy Fragmented Messages** | Per-message embeddings & LLM summarization explode token costs | **Rule-Based Chunking + Single Chunk Embedding**: `ChunkerWorker` batches by idle gap (5 min + ≥ 8 msgs) or max size (25 msgs) with **zero background LLM cost**. |
| **Deep Reply Chains** | Replying to a days-old message loses parent context | **PostgreSQL Recursive CTE**: Traverses up to 5 levels of `reply_to_message_id` in a single query. |
| **Fact Provenance** | Answers lack verifiable links to the original message | **Native Telegram Message Deep Links**: Tracks immutable `message_id` and converts `(msg:ID)` citations into clickable Telegram links. |
| **Frequent Renames** | Changing display names or `@username` breaks attribution | **Immutable `user_id` + Alias Pool**: Tracks historical aliases in `users` and filters chunks via `participant_user_ids` GIN indexes. |
| **Timezone Drift** | Mixing UTC and local dates shifts daily counts | **Timezone Guard**: All queries convert cleanly via per-group IANA timezones and display local timestamps consistently. |

### 2. Multimodal, User Memory, Multilingual, MCP-Ready & Production-Hardened

- **🪪 Group-Isolated User Memory & Group Shared Knowledge**: Strictly scoped per `(chat_id, user_id)` with zero cross-group profiling and zero vector-embedding dependency (works out of the box with Embedding off). Supports 4 per-group modes: `off` (default), `explicit_only` (Manual Only; saves only when members say "remember..."), `interactive` (Smart Chat, recommended; zero background LLM cost, combining explicit commands and opportunistic implicit capture across working memory and retrieved historical messages with `user_id + source_message_id` authorship checks, temporal guards, and secret/injection filters), and `auto_background` (Background Scan; opt-in incremental batch extraction via `UserMemoryWorker` with a dedicated `memory` LLM slot that defaults to Scorer → Main and is excluded from daily Q&A quotas). Members self-manage personal memories & privacy opt-outs in DM via `/memory`; group admins curate up to 5 normalized, row-locked shared facts per group via `/groupmemory` (300 chars each, admin write-only). Hot user memories and group facts are dynamically injected into both regular Q&A and proactive engagement without breaking Prompt Cache prefixes.
- **📊 Zero-Cost Scheduled Group Report Cards (Daily / Weekly / Monthly)**: Pure PostgreSQL aggregation + local `jieba` hot-keyword extraction + Pillow mobile-portrait Bento PNG rendering across 3 curated themes (warm paper Daily, indigo Weekly, obsidian-gold Monthly) with **zero LLM or external API cost**. Bundles a subsetted `SIL OFL 1.1` Noto Sans SC Regular/Bold font for pixel-identical rendering across macOS, Linux, Windows, and Docker. `ReportWorker` delivers silently at `00:00` in each group's local timezone (daily / Mondays / 1st of month) with Redis lock + DB cursor dedup, quiet-day skip thresholds, clickable hottest-thread deep links in captions, on-demand `/report`, and one-click Super Admin DM previews.
- **🌐 Native Bilingual i18n (`English` + `简体中文`)**: Full localization across Telegram group replies, bot command menus, Super Admin inline console, MCP OAuth web UI & OTP messages, built-in `templates/*.json`, and `deploy.sh`. Supports global default language + per-group overrides, while the AI automatically replies in the language the group is speaking.
- **🔌 Built-in MCP Server & OAuth 2.1**: Exposes 7 read-only group & user memory tools (`list_chats`, `search_chat_history`, `get_message_context`, `count_messages_or_events`, `search_episodic_memory`, `get_user_memory`, `get_group_memory`) over Streamable HTTP for Claude, Cursor, Gemini CLI, and other MCP clients, secured by either static Bearer Token or single-owner Telegram OTP OAuth 2.1 with console revocation.
- **👁️ Multimodal Vision**: Supports both **Direct** (native multimodal main model) and **Adapter** (dedicated vision transcription model) modes, with automatic image resizing, JPEG compression, and timeout guards.
- **🔊 Expressive Voice Replies (TTS)**: Extensible TTS architecture (Fish Audio S3 Pro & OpenAI-compatible `/audio/speech`); cleanly separates visible Markdown text from spoken `<tts>` scripts, supporting natural-language emotion cues, auto short-text & explicit voice thresholds, single-bubble voice + caption delivery, and live console voice previews.
- **📣 Dual-Track Proactive Engagement**: Asynchronous `ProactiveStreamEvaluator` decouples Stage 0+1 scanning from ingestion, combining **bilingual utility regex + optional Jev `/v1/systemone` semantic gate (compatible with official Jev or [`sidecars/vega`](sidecars/vega/README.md)) + hot-velocity banter radar**, followed by anti-sniping delay checks and a fast scorer LLM. Includes quiet hours and adaptive bilingual negative-feedback cooldowns.
- **🌐 Live Web Search**: Built-in `web_search` tool with **Tavily** and keyless **DuckDuckGo** fallback inside an untrusted sandbox block.
- **🎭 Persona Library & Group Admin Control**: Maintain global persona presets with optional bound voices, sync dynamically across groups or lock custom per-group prompts, and let group admins switch presets via `/persona`.
- **⚙️ Live Global Config & Credits Flow Control**: Keep `.env` minimal while hot-updating 8 categories of runtime config in DM. Track per-model 3-tier pricing (Input / Cached Input / Output) and TTS byte pricing, guarded by per-group concurrency semaphores, daily Credits & question caps, sliding-window user rate limits, and configurable max ReAct rounds.
- **🤖 Multi-Bot & Optional Userbot Sidecar**: Declare multiple bot tokens in `.env` with automatic atomic Redis owner election per group (overridable in console), plus optional **Telethon Userbot** passive listening.
- **🛡️ Security & Reliability**: Fernet (AES-128-CBC + HMAC) encrypted secrets at rest, automatic secret message deletion in admin DM, Telegram 429 flood-retry middleware, Prompt Cache-friendly static system prefixes, and prompt-injection context isolation.

---

## 💬 Group Chat & Admin Console

### 1. Everyday Group Interactions

| Scenario | How to Trigger | Behavior |
| :--- | :--- | :--- |
| **Memory Q&A & Search** | `@bot what did we decide yesterday?`<br>`/ask how many times did Bob eat ramen?` | Combines time-anchored SQL, hybrid episodic search, and reply trees with clickable deep links. |
| **Multi-Turn Follow-Ups** | Reply directly to any bot message | Inherits topic context and recursive reply chain without re-mentioning `@bot`. |
| **Image Q&A (Vision)** | Send an image captioned `@bot explain this`<br>or reply to an image with `@bot how to fix?` | Routes through Direct multimodal or Adapter vision model with auto-resize. |
| **Voice Replies (TTS)** | Short casual replies (auto) or<br>`@bot read this aloud warmly` (explicit) | Sends voice bubble + clean text when group TTS is enabled. |
| **Switch Group Persona** | `/persona` | Anyone can view; group owners and admins with "Change Group Info" can switch presets. |
| **Personal Memory & Privacy** | `/memory`<br>or *"Remember I prefer dark roast"* / *"Forget that"* | `/memory` opens a private DM panel (via deep link from groups) to browse, delete, clear, or toggle personal memory & auto-capture per group; explicit save/delete also works naturally in chat. |
| **Group Shared Knowledge** | `/groupmemory` (list / `add` / `del`) | Anyone can list group facts; group owners, admins with "Change Group Info", and Super Admins can add/delete up to 5 facts per group (300 chars max, normalized dedup). |
| **Zero-Cost Report Cards** | `/report` | Shows Daily / Weekly / Monthly buttons to generate the current-period mobile-portrait Bento analytics card locally (KPI deltas, activity bar chart, Top 5 speakers, hot keywords, community badges & hottest-thread deep link) with a 30s per-group-per-period cooldown. |
| **Anti-Spam & Silence** | Empty `@bot` / `/ask`<br>Reply *"shut up / be quiet / 闭嘴"* | Empty pings short-circuit at 0 tokens (30s cooldown); negative feedback pauses proactive replies for 4h (auto-disables after 3 strikes in 7 days). |

### 2. Super Admin DM Commands

| Command | Scope | Description |
| :--- | :--- | :--- |
| `/start` | Super Admin DM | Open the **Super Admin Console** (groups overview, online bots, language toggle). |
| `/activate <chat_id>` | Super Admin DM | Register and activate a group by numeric chat ID. |
| `/chat` | Super Admin DM | Enter **DM Proxy Chat Mode** to test/query a group's memory privately. |
| `/exit` | Super Admin DM | Exit DM Proxy Chat Mode. |
| `/cancel` | Super Admin DM | Cancel any pending input/FSM state. |
| `/start` | Normal User DM | Show usage guide and help. |

### 3. Inline Console Navigation

Send `/start` in Super Admin DM to access:

- **📋 Groups** (filterable by All / 🟢 Active / 🔴 Inactive):
  - **🟢 Status / 💬 Proxy Chat**: Toggle activation or jump into proxy Q&A.
  - **🎭 Persona**: Bind a global preset, set a custom prompt, or reset to default.
  - **🧠 LLM Slots**: Per-group overrides for Main, Vision, Scorer, and Memory extraction models + Reasoning Effort.
  - **🪪 User & Group Memory**: Pick among 4 modes (`Off` / `Manual Only` / `Smart Chat` / `Background Scan`, default `Off`), tune per-user item cap (`5–60`, default `30`) & daily background scan batch cap, inspect group memory stats, curate shared group facts (`5` max), or clear auto-captured items.
  - **📣 Proactive**: Enable/disable, track mode (`all` / `utility_only` / `banter_only`), cooldowns, delays, velocity thresholds, quiet hours, and live stats.
  - **🚦 Rate Limits**: Concurrency cap, daily Credits & question caps (reset at 00:00 group time; `0` disables Q&A while still recording), user sliding window, and per-group max tool rounds.
  - **🔊 Voice (TTS)**: Per-group TTS switch, voice override, and auto/explicit char thresholds.
  - **📊 Report Cards**: Per-group switches for midnight silent Daily / Weekly / Monthly cards, quiet-day minimum message threshold (default `10`), and instant DM preview buttons.
  - **⚙️ Basic Settings**: Group timezone, **group language override** (Global / 简体中文 / English), ingestion source (`bot` / `userbot`), and owner bot assignment.
- **💬 Proxy Chat**, **🤖 Bots**, **🎭 Personas**, **🔐 MCP Auth**, **🌐 Language Toggle**
- **⚙️ Global Config** (persisted to DB and hot-reloaded instantly):
  - **🌐 Models & Providers**, **🧠 Retrieval & Vectors**, **🪪 User Memory**, **🔊 Voice & TTS**, **🌐 Web Search**, **📣 Proactive Engine**, **🧩 General & Q&A** (including `default_language`), **🔧 Pipeline Ops**.

---

## 🔌 MCP Server & OAuth 2.1

Chimey embeds a stateless **Streamable HTTP MCP Server** (disabled by default) so external AI clients (Claude.ai, Claude Desktop, Cursor, ChatGPT, Gemini CLI, etc.) can query your Telegram group history safely in read-only mode.

- **7 Read-Only Tools**: `list_chats` (fast `pg_stats`/`reltuples` row estimates + latest timestamps), `search_chat_history`, `get_message_context`, `count_messages_or_events`, `search_episodic_memory`, `get_user_memory` (strictly per-group presence-checked & privacy-aware), and `get_group_memory`, plus an unauthenticated `GET /healthz` probe.
- **Standards-Compliant Metadata**: Exposes RFC 9728 `/.well-known/oauth-protected-resource/mcp` (`resource_name: "Chimey"`) and MCP `serverInfo` (`title`, `description`, package `version`).
- **Two Auth Modes**:

Mode 1: Static Bearer Token (great for local/self-hosted MCP clients):

```dotenv
# Enable embedded MCP Server (default listen: 0.0.0.0:8000/mcp)
# For Docker Compose, also uncomment the MCP port mapping in docker-compose.yml
MCP_ENABLED=true
# Optional: restrict accessible group IDs (empty = all ingested groups)
# MCP_ALLOWED_CHAT_IDS=-1001234567890,-1009876543210
# Generate: python3 -c "import secrets; print(secrets.token_urlsafe(32))"
MCP_AUTH_TOKEN=your-secret-token
```

Mode 2: Single-Owner OAuth 2.1 via Telegram OTP (for remote clients like Claude.ai / ChatGPT / Gemini). Requires a valid `LLM_CONFIG_ENCRYPTION_KEY`. Keep `MCP_AUTH_TOKEN` empty for OAuth-only mode — do not copy the placeholder from Mode 1, or it becomes a publicly known static token that bypasses the Telegram OTP:

```dotenv
MCP_ENABLED=true
MCP_AUTH_TOKEN=
MCP_OAUTH_ENABLED=true
MCP_PUBLIC_URL=https://mcp.example.com
# Optional: Telegram user ID to receive 6-digit OTPs (defaults to the sole SUPER_ADMIN_IDS entry)
# MCP_OAUTH_TELEGRAM_USER_ID=123456789
```

- **Built-in Security & UX**:
  - Bilingual consent & error web UI (`?lang=` / Cookie / `Accept-Language` with zero-JS switcher) and localized Telegram OTP DMs.
  - Application-layer sliding-window rate limiting (`OAuthProtectionMiddleware`), streaming request body caps, PostgreSQL advisory locks on token rotation/revocation, and extended `state` length support (up to 4,096 chars) for clients such as Gemini.
  - Manage and revoke active OAuth sessions/clients anytime in Super Admin DM ➔ **🔐 MCP Auth**.

---

## 🏗 Architecture

```text
                                     ┌────────────────────────┐
                                     │  Telegram Group Chat   │
                                     └────────────┬───────────┘
                                                  │
                      ┌───────────────────────────┴───────────────────────────┐
                      ▼ (Default Bot API · Atomic Multi-Bot Election)         ▼ (Optional MTProto)
    [ aiogram 3.x + 429 Flood Retry ]                            [ Telethon Userbot Listener ]
                      │                                                       │ (captures other bots)
     [ IngestionMiddleware (source=bot) ]                     [ UserbotListener (source=userbot) ]
                      │                                                       │
                      └───────────────────────────┬───────────────────────────┘
                                                  │ (per-group dedup routing)
                                                  ▼ (XADD <1ms, 3-day retention)
                                [ Redis Stream: tg:stream:messages ]
                                                  │
                                                  ▼ (XREADGROUP batch + pending recovery)
                                 [ IngestionWorker (background task) ]
                                                  │
                                                  ▼ (batch INSERT ON CONFLICT)
                               [ PostgreSQL 18 (messages / configs) ]
                                                  │
             ┌────────────────────────────────────┼─────────────────────────────────────────┐
             ▼                                    ▼                                         ▼
  [ Bounded ReAct Agent ]              [ ProactiveWorker ]                         [ ChunkerWorker ]
 (@mention / /ask / reply)             (Stream Radar + Delayed Gate)               (Rule Chunking + Embedding)
             │                                    │                                         │
             ├─ 1. Empty-query short-circuit      ├─ Stage 0+1: Stream consumer             ▼
             ├─ 2. Rate limits & Credits guard    │  ├─ Group snapshot & caches     [ dialogue_chunks ]
             ├─ 3. Global config + Persona        │  ├─ Bilingual regex + velocity   (BM25 + HNSW vector)
             ├─ 4. Vision (Direct / Adapter)      │  └─ Optional Jev System-One             ▲
             ├─ 5. Working memory + Reply CTE + Hot User/Group Memory
             ├─ 6. Bounded ReAct tool loop        ├─ Stage 2: Anti-sniping delay            │
             │  ├─ Time-anchored SQL history      ├─ Stage 3: Fast Scorer LLM               │
             │  ├─ Hybrid Vector + BM25 + Rerank ◄┴─ Stage 4: Personalized reply ───────────┘
             │  ├─ User Memory (read/save/delete)                                           ▼
             │  └─ Web Search (Tavily / DDG)                                     [ UserMemoryWorker ]
             ├─ 7. Deep-link resolution (msg:ID -> t.me/...) + Credits           (optional bg extract
             └─ 8. Safe Telegram HTML / <tts> single-bubble voice                 + TTL expiry cleanup)
```

### 🛠 Tech Stack

| Layer | Technology | Role |
| :--- | :--- | :--- |
| **Runtime** | Python 3.12+ · `uv` | Fast dependency management & full async runtime |
| **Bot & MTProto** | `aiogram 3.17+` · `Telethon 1.38+` (optional) | Multi-bot polling, 429 retry, optional userbot sidecar |
| **Storage & Search** | PostgreSQL 18 (`pgvector`, `pg_textsearch`, `pg_bigm`) + `jieba` | Structured messages, HNSW vectors, BM25 ranking, 2-gram substring indexes, recursive CTEs |
| **Cache & Bus** | Redis 7.2+ (AOF + Stream) | Sub-ms message buffer, blocking pool, multi-bot election, rate limiting |
| **Data Access** | SQLAlchemy 2.0 (AsyncIO) · `asyncpg` · Alembic | Async repositories and schema migrations |
| **AI & Multimodal** | Native `httpx` multi-protocol adapters · `Pillow` | OpenAI-compatible, native Anthropic (Prompt Cache), native Gemini, Embedding, multi-vendor Rerank, Vision & TTS |
| **Web Search** | `tavily-python` · `ddgs` | Tavily search with keyless DuckDuckGo fallback |
| **MCP Server** | `mcp` · `starlette` · `uvicorn` | Streamable HTTP read-only tools & Telegram OTP OAuth 2.1 |
| **Formatting & Security** | `markdown-it-py` · `cryptography` | Telegram HTML rendering/splitting, Fernet (AES-128 + HMAC) secret encryption |

---

## 📦 Utilities & History Import

### 1. Telegram Desktop History Import (`import_history_json.py`)

Import exported `result.json` from Telegram Desktop with checkpoint resume (`Ctrl+C` safe) and instant zero-cost local BM25 chunking:

1. In **Telegram Desktop**, open the target group ➔ **⋮** ➔ **Export chat history** ➔ choose **Format: `Machine-readable JSON`** (uncheck media downloads for fast, lightweight exports).
2. Copy `result.json` to `./data/result.json`.
3. Run the importer:

```bash
# Docker Compose (recommended)
docker compose -f docker-compose.example.yml --profile tools run --rm importer /app/data/result.json

# With immediate embeddings (requires Embedding configured in console)
docker compose -f docker-compose.example.yml --profile tools run --rm importer /app/data/result.json --with-embedding

# Local uv source
uv run python scripts/import_history_json.py data/result.json
```

Common flags: `--no-chunk`, `--only-chunk`, `--with-embedding`, `--chat-id <ID>`, `--start-time <ISO>`, `--max-chunks <N>`, `--no-activate`, `--fresh`.

### 2. Rebuild Vector Dimensions & HNSW Index (`rebuild_embedding_dimension.py`)

Switching to an embedding model with a different dimension (e.g. `1024` ➔ `1536`) without losing raw messages or BM25 chunks:

```bash
uv run python scripts/rebuild_embedding_dimension.py --dimensions 1536 --dry-run
uv run python scripts/rebuild_embedding_dimension.py --dimensions 1536 --yes
```

Then update `EMBEDDING_DIMENSIONS` in `.env` and restart Chimey.

### 3. Vega Stage 1 Offline Dataset Builder (`build_vega_stage1_dataset.py`)

Build training/calibration/evaluation datasets for [`sidecars/vega`](sidecars/vega/README.md):

```bash
uv run python scripts/build_vega_stage1_dataset.py --mode sample --target-total 2400
uv run python scripts/build_vega_stage1_dataset.py --mode label --concurrency 8
uv run python scripts/build_vega_stage1_dataset.py --mode split
```

---

## 🧪 Development & Testing

Chimey includes **650+ automated unit and integration tests** covering rate limiting & Credits, user & group memory, zero-cost report cards, vision, TTS parsing & delivery, timezone guards, ReAct tool execution, personas, proactive engagement, MCP OAuth 2.1, and i18n:

```bash
# Run full test suite
uv run pytest

# Lint & import checks
uv run ruff check .
```

---

## 🙏 Acknowledgements

Thanks to the [LINUX DO](https://linux.do/) community for the open, constructive discussions, feedback, and inspiration.

---

## 📄 License

Licensed under the [GNU Affero General Public License v3.0 (AGPL-3.0)](LICENSE).

Copyright (C) 2024-2026 Code2qing. All rights reserved.
