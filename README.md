# telegram-bot

Telegram group chat bot backed by [OpenCode](https://opencode.ai/) via the Agent Client Protocol (ACP). Each chat gets its own AI agent subprocess with persistent memory, session management, and natural conversation flow.

## Features

- **ACP agent backend** — spawns one OpenCode subprocess per chat via stdio transport
- **Per-chat sessions** — isolated context per group/DM, with idle reaping and max-age rotation
- **Session continuity** — summarizes conversations before rotation and carries recent message history into new sessions
- **Triage** — lightweight agent (Haiku) watches all group messages and decides when to chime in unprompted
- **Meme triggers** — regex-matched image replies from randomized sets
- **Reply threading** — replies to specific messages when the conversation has moved on, sends plain messages when it hasn't
- **Group member context** — injects member info so the agent knows who's who
- **Persistent memory** — mem0 MCP server for cross-session recall

## Prerequisites

- Python 3.11+
- [uv](https://docs.astral.sh/uv/)
- [OpenCode](https://opencode.ai/) (`curl -fsSL https://opencode.ai/install | bash`)
- A Telegram bot token from [@BotFather](https://t.me/BotFather)
- An [Anthropic API key](https://console.anthropic.com/)
- (Optional) A [mem0 API key](https://mem0.ai/) for persistent memory

## Quick start

```bash
git clone git@github.com:imgaray/telegram-bot.git
cd telegram-bot
uv sync
```

Copy and fill in the environment file:

```bash
cp .env.example .env
# Edit .env with your tokens and config
```

Set up your OpenCode agents (these are not committed to the repo):

```bash
mkdir -p ~/.config/opencode/agents
# Place your agent markdown files here, e.g.:
#   chaboncito.md         — main agent (personality, model, tools)
#   chaboncito-triage.md  — triage agent (yes/no classification)
```

Run:

```bash
uv run telegram-bot
```

## Configuration

All configuration is via environment variables (or `.env` file). See [`.env.example`](.env.example) for the full list.

| Variable | Required | Description |
|---|---|---|
| `TELEGRAM_TOKEN` | Yes | Bot token from @BotFather |
| `ANTHROPIC_API_KEY` | Yes | Anthropic API key |
| `ACP_SERVER_CMD` | No | ACP command (default: `opencode acp`) |
| `ACP_SESSION_MODE` | No | OpenCode session/agent mode |
| `ALLOWED_CHATS` | No | Comma-separated chat IDs (empty = allow all) |
| `GROUP_MEMBERS_FILE` | No | Path to JSONL with member info |
| `TRIGGERS_FILE` | No | Path to JSONL with image trigger rules |
| `TRIAGE_ENABLED` | No | Enable autonomous response decisions (default: `false`) |
| `TRIAGE_ACP_SERVER_CMD` | No | ACP command for triage (defaults to main) |
| `SESSION_IDLE_TIMEOUT` | No | Idle session reap timeout in seconds (default: `1800`) |
| `SESSION_MAX_AGE` | No | Max session age in seconds (default: `7200`) |
| `SESSION_HISTORY_SIZE` | No | Messages carried across session rotations (default: `4`) |
| `MEM0_API_KEY` | No | mem0 API key for persistent memory |
| `MEM0_DEFAULT_USER_ID` | No | Namespace for memory isolation between bot instances |
| `DEBUG_ACP` | No | Log raw ACP traffic (default: `false`) |

## Data files

These are gitignored and provided at runtime:

- **`members.jsonl`** — one JSON object per line with group member info:
  ```json
  {"first_name": "Alice", "last_name": "Smith", "role": "team lead"}
  ```
- **`triggers.jsonl`** — regex-to-image triggers:
  ```json
  {"pattern": "asado", "images": ["memes/asado1.jpg", "memes/asado2.jpg"]}
  ```
- **`agents/`** — OpenCode agent markdown files (mounted into the container)

## Running with Docker Compose

Docker Compose mounts several runtime files as volumes. Before building, create any optional files that you don't need yet so the mount doesn't fail:

```bash
# Required: .env and agents
cp .env.example .env
# Edit .env with your tokens and config

mkdir -p agents
# Place your agent markdown files in agents/, e.g.:
#   agents/chaboncito.md
#   agents/chaboncito-triage.md

# Optional: create empty placeholders if you don't need these yet
touch members.jsonl
touch triggers.jsonl
mkdir -p memes
```

Build and run:

```bash
docker compose up --build

# Or detached
docker compose up -d --build

# View logs
docker compose logs -f

# Tear down
docker compose down
```

## Deploying to Digital Ocean

Create the infrastructure:

```bash
# Requires: brew install doctl && doctl auth init
bash deploy/create-droplet.sh
```

Copy runtime files to the droplet:

```bash
scp .env root@<IP>:/opt/telegram-bot/.env
scp members.jsonl root@<IP>:/opt/telegram-bot/
scp -r agents/ root@<IP>:/opt/telegram-bot/agents/
```

Deploy (or redeploy):

```bash
bash deploy/deploy.sh --host <IP>
bash deploy/deploy.sh --host <IP> --branch feature/something
```

View logs:

```bash
ssh root@<IP> 'cd /opt/telegram-bot && docker compose logs -f'
```

## Bot commands

| Command | Description |
|---|---|
| `/start` | Greeting |
| `/reset` | Kill and restart the ACP session for this chat |
| `/chatid` | Print the current chat ID (for building the allowlist) |

## Architecture

```
Telegram API
    │
    ▼
  bot.py ──── handle_triggers (group=-1, regex image replies)
    │
    ├──────── handle_triage   (group=1, autonomous response decisions)
    │              │
    │              ▼
    │         TriageSession (single shared Haiku subprocess)
    │
    └──────── handle_message  (group=0, @mention and reply handling)
                   │
                   ▼
              SessionPool
                   │
                   ▼
              ACPClient (one OpenCode subprocess per chat)
                   │
                   ▼
              OpenCode ACP (stdio transport)
                   │
                   ▼
              Claude API + mem0 MCP
```
