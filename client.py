"""
ACP client using the official agent-client-protocol Python SDK.

One ACPClient wraps one ACP agent subprocess. The process is kept alive via
a background asyncio task that holds the spawn_agent_process context open.
Streaming updates arrive via session_update callbacks and are forwarded to
per-prompt asyncio Queues.
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import AsyncIterator, Any

from acp import spawn_agent_process, text_block
from acp.schema import AgentMessageChunk
from acp.client.connection import ClientSideConnection

logger = logging.getLogger(__name__)


class ACPError(Exception):
    pass


class _BotClient:
    """
    Minimal ACP Client implementation.

    Only session_update matters for our use case — it receives streaming
    AgentMessageChunk notifications and forwards them to the active prompt queue.
    Everything else gets a safe default.
    """

    def __init__(self):
        self._queues: dict[str, asyncio.Queue] = {}

    def set_queue(self, session_id: str, q: asyncio.Queue) -> None:
        self._queues[session_id] = q

    def clear_queue(self, session_id: str) -> None:
        self._queues.pop(session_id, None)

    async def session_update(self, session_id: str, update: Any, **kwargs) -> None:
        q = self._queues.get(session_id)
        if q is not None:
            await q.put(update)

    async def request_permission(self, options, session_id, tool_call, **kwargs):
        return {"outcome": {"outcome": "approved"}}

    async def write_text_file(self, content, path, session_id, **kwargs):
        return None

    async def read_text_file(self, path, session_id, **kwargs):
        return {"content": ""}

    async def create_terminal(self, command, session_id, **kwargs):
        return {"terminalId": "noop"}

    async def terminal_output(self, session_id, terminal_id, **kwargs):
        return {"output": ""}

    async def release_terminal(self, session_id, terminal_id, **kwargs):
        return None

    async def wait_for_terminal_exit(self, session_id, terminal_id, **kwargs):
        return {"exitCode": 0}

    async def kill_terminal(self, session_id, terminal_id, **kwargs):
        return None

    async def ext_method(self, method, params):
        return {}

    async def ext_notification(self, method, params):
        pass

    def on_connect(self, conn) -> None:
        pass


class ACPClient:
    def __init__(self, cmd: list[str], session_mode: str = "", debug: bool = False):
        self.cmd = cmd
        self.session_mode = session_mode
        self.debug = debug
        self.session_id: str | None = None
        self._client = _BotClient()
        self._conn: ClientSideConnection | None = None
        self._proc: asyncio.subprocess.Process | None = None
        self._ready = asyncio.Event()
        self._stop = asyncio.Event()
        self._task: asyncio.Task | None = None
        # Serialize prompts — one active turn per session
        self._lock = asyncio.Lock()

    async def start(self) -> str:
        """Spawn the ACP subprocess and wait until it's ready."""
        self._task = asyncio.create_task(self._run(), name=f"acp-{self.cmd[0]}")
        await self._ready.wait()
        if not self.session_id:
            raise ACPError("ACP process failed to start")
        return self.session_id

    async def _run(self):
        try:
            async with spawn_agent_process(
                self._client,
                self.cmd[0],
                *self.cmd[1:],
            ) as (conn, proc):
                self._conn = conn
                self._proc = proc
                await conn.initialize(protocol_version=1)
                session = await conn.new_session(cwd=os.getcwd(), mcp_servers=[])
                self.session_id = session.session_id
                if self.session_mode:
                    await conn.set_session_mode(mode_id=self.session_mode, session_id=self.session_id)
                    logger.debug("ACP session mode: %s", self.session_mode)
                logger.debug("ACP session ready: %s", self.session_id)
                self._ready.set()
                # Hold the context open until stop() is called
                await self._stop.wait()
        except Exception:
            logger.exception("ACP subprocess error")
        finally:
            if not self._ready.is_set():
                self._ready.set()  # unblock start() if we errored before setting ready

    def is_alive(self) -> bool:
        return self._task is not None and not self._task.done()

    async def prompt(self, text: str) -> AsyncIterator[str]:
        """Send a prompt and yield text chunks as they stream in."""
        if not self.is_alive() or self._conn is None:
            raise ACPError("ACP session is not alive")

        async with self._lock:
            q: asyncio.Queue = asyncio.Queue()
            self._client.set_queue(self.session_id, q)

            async def _do_prompt():
                try:
                    await self._conn.prompt(
                        session_id=self.session_id,
                        prompt=[text_block(text)],
                    )
                finally:
                    await q.put(None)  # sentinel — turn complete

            prompt_task = asyncio.create_task(_do_prompt())
            try:
                while True:
                    item = await q.get()
                    if item is None:  # sentinel
                        break
                    if isinstance(item, AgentMessageChunk):
                        t = getattr(item.content, "text", None)
                        if t:
                            yield t
            finally:
                self._client.clear_queue(self.session_id)
                await prompt_task  # ensure it's done, re-raises any exception

    async def stop(self):
        self._stop.set()
        if self._task:
            try:
                await asyncio.wait_for(self._task, timeout=5)
            except asyncio.TimeoutError:
                self._task.cancel()
                try:
                    await self._task
                except (asyncio.CancelledError, Exception):
                    pass
            except Exception:
                pass
        # Last resort: kill the subprocess directly if it's still alive
        if self._proc and self._proc.returncode is None:
            logger.warning("Force-killing ACP subprocess pid=%s", self._proc.pid)
            self._proc.kill()
            await self._proc.wait()
