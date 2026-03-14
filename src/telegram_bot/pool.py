"""
Session pool: one opencode ACP subprocess per chat.

ACP uses stdio transport — one process = one session. We can't multiplex
multiple chats over a single process without interference, so we maintain
a dict of {chat_id -> ACPClient} and spawn/reap as needed.

When a session is recycled (reset or reaped) the pool asks the agent to
summarize the conversation so far. The summary is injected as context
when the next session for that chat starts.
"""

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field

from telegram_bot.client import ACPClient

logger = logging.getLogger(__name__)

_SUMMARY_PROMPT = (
    "Summarize this conversation so far in a few concise bullet points. "
    "Focus on key topics discussed, decisions made, and any pending questions. "
    "This summary will be used as context for a new session."
)


@dataclass
class _Entry:
    client: ACPClient
    created_at: float = field(default_factory=time.monotonic)
    last_active: float = field(default_factory=time.monotonic)
    is_new: bool = True

    def touch(self):
        self.last_active = time.monotonic()

    def idle_seconds(self) -> float:
        return time.monotonic() - self.last_active

    def age_seconds(self) -> float:
        return time.monotonic() - self.created_at


class SessionPool:
    def __init__(
        self,
        cmd: list[str],
        session_mode: str = "",
        idle_timeout: int = 1800,
        max_age: int = 7200,
        history_size: int = 20,
        debug: bool = False,
    ):
        self._cmd = cmd
        self._session_mode = session_mode
        self._idle_timeout = idle_timeout
        self._max_age = max_age
        self._history_size = history_size
        self._debug = debug
        self._sessions: dict[int, _Entry] = {}
        self._summaries: dict[int, str] = {}
        self._histories: dict[int, deque[str]] = {}
        self._lock = asyncio.Lock()

    async def get(self, chat_id: int) -> ACPClient:
        """Return the live ACPClient for chat_id, spawning one if needed."""
        async with self._lock:
            entry = self._sessions.get(chat_id)
            if entry and entry.client.is_alive():
                entry.touch()
                return entry.client

            # Stale or missing — (re)spawn
            if entry:
                await entry.client.stop()

            client = ACPClient(self._cmd, session_mode=self._session_mode, debug=self._debug)
            await client.start()
            self._sessions[chat_id] = _Entry(client=client)
            logger.info("Spawned ACP session for chat %d (session %s)", chat_id, client.session_id)
            return client

    def is_new_session(self, chat_id: int) -> bool:
        """True if the session for chat_id hasn't received a message yet."""
        entry = self._sessions.get(chat_id)
        return entry is not None and entry.is_new

    def mark_started(self, chat_id: int) -> None:
        """Mark the session as having received its first message."""
        entry = self._sessions.get(chat_id)
        if entry:
            entry.is_new = False

    def get_summary(self, chat_id: int) -> str | None:
        """Return the previous session summary for chat_id, if any."""
        return self._summaries.get(chat_id)

    def record_message(self, chat_id: int, display_name: str, text: str) -> None:
        """Record a user message in the chat history."""
        buf = self._histories.setdefault(chat_id, deque(maxlen=self._history_size))
        buf.append((time.monotonic(), f"[{display_name}]: {text}"))

    def record_response(self, chat_id: int, text: str) -> None:
        """Record a bot response in the chat history."""
        buf = self._histories.setdefault(chat_id, deque(maxlen=self._history_size))
        buf.append((time.monotonic(), f"[Assistant]: {text}"))

    def get_history(self, chat_id: int) -> list[str]:
        """Return the recent message texts for chat_id."""
        buf = self._histories.get(chat_id)
        return [msg for _, msg in buf] if buf else []

    def get_bot_recency(self, chat_id: int) -> tuple[int, int] | None:
        """Return (messages_since_last_bot_response, seconds_since) or None if bot never responded."""
        buf = self._histories.get(chat_id)
        if not buf:
            return None
        now = time.monotonic()
        entries = list(buf)
        for i in range(len(entries) - 1, -1, -1):
            ts, msg = entries[i]
            if msg.startswith("[Assistant]:"):
                messages_since = len(entries) - 1 - i
                seconds_since = int(now - ts)
                return messages_since, seconds_since
        return None

    async def _summarize(self, chat_id: int, client: ACPClient) -> None:
        """Ask the agent to summarize before we kill the session."""
        if not client.is_alive():
            return
        try:
            summary = ""
            async for chunk in client.prompt(_SUMMARY_PROMPT):
                summary += chunk
            summary = summary.strip()
            if summary:
                self._summaries[chat_id] = summary
                logger.info("Saved summary for chat %d (%d chars)", chat_id, len(summary))
        except Exception:
            logger.debug("Could not summarize chat %d", chat_id, exc_info=True)

    async def reset(self, chat_id: int):
        """Summarize, then kill and remove the session for chat_id."""
        async with self._lock:
            entry = self._sessions.pop(chat_id, None)
            if entry:
                await self._summarize(chat_id, entry.client)
                await entry.client.stop()
                logger.info("Reset session for chat %d", chat_id)

    async def reap_idle(self):
        """Kill sessions that are idle or have exceeded max age."""
        async with self._lock:
            stale = [
                cid
                for cid, e in self._sessions.items()
                if e.idle_seconds() > self._idle_timeout
                or e.age_seconds() > self._max_age
            ]
            for cid in stale:
                entry = self._sessions.pop(cid)
                await self._summarize(cid, entry.client)
                await entry.client.stop()
                reason = "age" if entry.age_seconds() > self._max_age else "idle"
                logger.info("Reaped session for chat %d (reason: %s)", cid, reason)

    async def shutdown(self):
        """Stop all sessions (called on bot shutdown)."""
        async with self._lock:
            for cid, entry in self._sessions.items():
                await self._summarize(cid, entry.client)
                await entry.client.stop()
            self._sessions.clear()
            logger.info("Session pool shut down")


class TriageSession:
    """Single shared ACP session for "should I respond?" classification."""

    def __init__(
        self,
        cmd: list[str],
        session_mode: str = "",
        reset_interval: int = 50,
        debug: bool = False,
    ):
        self._cmd = cmd
        self._session_mode = session_mode
        self._reset_interval = reset_interval
        self._debug = debug
        self._client: ACPClient | None = None
        self._call_count = 0
        self._lock = asyncio.Lock()

    async def _ensure_client(self) -> ACPClient:
        if self._client and self._client.is_alive():
            return self._client
        if self._client:
            await self._client.stop()
        self._client = ACPClient(self._cmd, session_mode=self._session_mode, debug=self._debug)
        await self._client.start()
        self._call_count = 0
        logger.info("Triage session started (session %s)", self._client.session_id)
        return self._client

    async def should_respond(
        self,
        recent_messages: list[str],
        members_context: str,
        bot_recency: tuple[int, int] | None,
    ) -> bool:
        """Ask the agent whether it should chime in given recent chat messages."""
        async with self._lock:
            client = await self._ensure_client()

            prompt = (
                "You are watching a group chat. Based on the recent messages below, "
                "decide if you should chime in with a response. "
                "Answer ONLY with the word \"yes\" or \"no\", nothing else.\n\n"
            )
            if members_context:
                prompt += members_context + "\n"
            if bot_recency:
                msgs_since, secs_since = bot_recency
                prompt += (
                    f"[Your last response was {msgs_since} message(s) ago, "
                    f"{secs_since} second(s) ago.]\n"
                )
            else:
                prompt += "[You have not responded in this chat recently.]\n"
            prompt += "[Recent messages:\n" + "\n".join(recent_messages) + "\n]"

            response = ""
            try:
                async for chunk in client.prompt(prompt):
                    response += chunk
            except Exception:
                logger.debug("Triage prompt failed", exc_info=True)
                return False

            self._call_count += 1
            if self._call_count >= self._reset_interval:
                await client.stop()
                self._client = None

            answer = response.strip().lower()
            logger.debug("Triage answer: %r", answer)
            return answer.startswith("yes")

    async def shutdown(self):
        async with self._lock:
            if self._client:
                await self._client.stop()
                self._client = None
