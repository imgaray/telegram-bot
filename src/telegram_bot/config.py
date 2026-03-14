import json
import re
import random
from pathlib import Path

from pydantic import BaseModel
from pydantic_settings import BaseSettings, SettingsConfigDict


class GroupMember(BaseModel):
    id: int | None = None
    first_name: str | None = None
    last_name: str | None = None
    username: str | None = None
    is_bot: bool | None = None
    language_code: str | None = None
    role: str | None = None


class Trigger(BaseModel):
    pattern: str
    images: list[str]

    def matches(self, text: str) -> bool:
        return bool(re.search(self.pattern, text, re.IGNORECASE))

    def pick_image(self) -> str:
        return random.choice(self.images)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8")

    # Required
    telegram_token: str

    # Allowlist: comma-separated chat IDs the bot will respond in.
    # Use /chatid in any chat to get its ID (groups are negative numbers).
    # Leave empty to respond in all chats (dev only).
    allowed_chats: str = ""

    # ACP server command (space-separated, will be split into argv)
    acp_server_cmd: str = "opencode acp"

    # ACP session mode to set after session creation (e.g. "code", "chat").
    # Leave empty to use the agent's default mode.
    acp_session_mode: str = ""

    # Path to a JSONL file with group member info (one JSON object per line).
    # All fields are optional. Example line: {"first_name": "Alice", "role": "team lead"}
    group_members_file: str = ""

    # Path to a JSONL file with image triggers.
    # Each line: {"pattern": "regex", "images": ["path/to/img1.jpg", "path/to/img2.png"]}
    triggers_file: str = ""

    # Kill sessions idle longer than this many seconds (default: 30 min)
    session_idle_timeout: int = 1800

    # Max session age in seconds — rotate even active sessions (default: 2 hours)
    session_max_age: int = 7200

    # Number of recent messages to carry over across session rotations
    session_history_size: int = 4

    # Enable triage: bot sees all group messages and decides whether to chime in
    triage_enabled: bool = False

    # ACP command for triage (defaults to main acp_server_cmd if empty)
    triage_acp_server_cmd: str = ""

    # ACP session mode for triage (defaults to main acp_session_mode if empty)
    triage_acp_session_mode: str = ""

    # Reset the triage session after this many calls to keep context small
    triage_reset_interval: int = 50

    # Log raw ACP ndjson messages — helps debug protocol mismatches
    debug_acp: bool = False

    @property
    def triggers(self) -> list[Trigger]:
        path = self.triggers_file.strip()
        if not path:
            return []
        triggers = []
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if line:
                triggers.append(Trigger.model_validate(json.loads(line)))
        return triggers

    @property
    def group_members(self) -> list[GroupMember]:
        path = self.group_members_file.strip()
        if not path:
            return []
        members = []
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if line:
                members.append(GroupMember.model_validate(json.loads(line)))
        return members

    @property
    def allowed_chat_ids(self) -> set[int]:
        if not self.allowed_chats.strip():
            return set()
        return {int(cid.strip()) for cid in self.allowed_chats.split(",") if cid.strip()}

    @property
    def acp_server_argv(self) -> list[str]:
        return self.acp_server_cmd.split()

    @property
    def triage_acp_server_argv(self) -> list[str]:
        cmd = self.triage_acp_server_cmd.strip() or self.acp_server_cmd
        return cmd.split()

    @property
    def triage_session_mode(self) -> str:
        return self.triage_acp_session_mode.strip() or self.acp_session_mode


settings = Settings()
