"""Serve-protocol bridge (protocol version 1), written for this harness.

The evaluator opens one WebSocket per task, sends a ``task`` frame,
and answers the requests the harness sends back (``exec``,
``read_file``, ``write_file``, ``http`` for MCP servers). One-way
``log`` / ``usage`` frames report progress; the task ends with a
``done`` frame carrying the final message, or an ``error`` frame if
the harness failed before producing one. On a ``cancel`` frame the
handler gets a short grace period to return its partial summary,
which is then sent as ``done`` so work already in the container is
still graded with a summary attached.

Binds ``0.0.0.0:$PORT`` (default 8765), 16 MiB frames, no keepalive
pings (a ping timeout must never kill a long exec).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import json
import os
import sys
import time

from websockets.asyncio.server import serve as _ws_serve
from websockets.exceptions import ConnectionClosed

MAX_FRAME = 16 << 20
WRITE_CHUNK = 4 << 20
MAX_FINAL_CHARS = 1_000_000


class Cancelled(Exception):
    """The evaluator cancelled the task or closed the connection."""


class TaskError(Exception):
    """The evaluator refused a request (``ok: false``) or it was invalid."""


class Session:
    """One task session; requests may run concurrently."""

    def __init__(self, ws, task: dict) -> None:
        self.ws = ws
        self.task = task
        self.session_id = str(task.get("session") or "")
        self.instruction: str = task["instruction"]
        self.workdir: str = task.get("workdir") or "/"
        limits = task.get("limits")
        self.limits: dict = limits if isinstance(limits, dict) else {}
        servers = task.get("mcp_servers")
        self.mcp_servers: list[dict] = (
            [s for s in servers if isinstance(s, dict)]
            if isinstance(servers, list) else [])
        budget = self.limits.get("agent_timeout_sec")
        self.deadline = (time.monotonic() + budget
                         if isinstance(budget, (int, float)) and budget > 0
                         else None)
        self.final_message = ""
        self.cancelled = asyncio.Event()
        self._ids = itertools.count(1)
        self._waiting: dict[str, asyncio.Future] = {}
        self._lock = asyncio.Lock()

    def time_left(self) -> float | None:
        return None if self.deadline is None else self.deadline - time.monotonic()

    async def send(self, message: dict) -> None:
        frame = json.dumps(message)
        if len(frame) > MAX_FRAME:
            raise TaskError(f"{message.get('type')} frame over 16 MiB")
        async with self._lock:
            await self.ws.send(frame)

    async def _reader(self) -> None:
        try:
            async for frame in self.ws:
                try:
                    msg = json.loads(frame)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("type") == "cancel":
                    break
                rid = msg.get("id")
                if msg.get("type") == "result" and rid in self._waiting:
                    future = self._waiting.pop(rid)
                    if not future.done():
                        future.set_result(msg)
        except ConnectionClosed:
            pass
        finally:
            self.cancelled.set()
            for future in self._waiting.values():
                if not future.done():
                    future.set_exception(Cancelled())
            self._waiting.clear()

    async def request(self, kind: str, **fields) -> dict:
        if self.cancelled.is_set():
            raise Cancelled()
        rid = str(next(self._ids))
        message = {"type": kind, "id": rid,
                   **{k: v for k, v in fields.items() if v is not None}}
        future = asyncio.get_running_loop().create_future()
        self._waiting[rid] = future
        try:
            try:
                await self.send(message)
            except ConnectionClosed:
                self.cancelled.set()
                if future.done() and not future.cancelled():
                    future.exception()  # retrieve, avoid asyncio warning
                raise Cancelled() from None
            return await future
        finally:
            self._waiting.pop(rid, None)

    async def exec(self, command: str, timeout_sec: int = 120) -> dict:
        if not command or "\x00" in command:
            raise TaskError("exec: command is empty or holds a NUL byte")
        result = await self.request(
            "exec", command=command,
            timeout_sec=min(max(1, int(timeout_sec)), 600))
        if not result.get("ok", True):
            raise TaskError(result.get("error") or "exec failed")
        return result

    async def read_file(self, path: str) -> bytes:
        result = await self.request("read_file", path=path)
        if not result.get("ok"):
            raise TaskError(result.get("error") or f"cannot read {path}")
        if result.get("truncated"):
            raise TaskError(f"{path} exceeds the 10 MB single-read limit")
        return base64.b64decode(result.get("content_b64") or "")

    async def write_file(self, path: str, data) -> int:
        raw = data.encode() if isinstance(data, str) else bytes(data)
        size = 0
        for start in range(0, max(len(raw), 1), WRITE_CHUNK):
            chunk = raw[start:start + WRITE_CHUNK]
            result = await self.request(
                "write_file", path=path, append=start > 0,
                content_b64=base64.b64encode(chunk).decode())
            if not result.get("ok"):
                raise TaskError(result.get("error") or f"cannot write {path}")
            size = result.get("size", size)
        return size

    async def http(self, url: str, method: str = "POST",
                   headers: dict | None = None, body: bytes = b"",
                   timeout_sec: int = 300) -> dict:
        """HTTP into the task container, restricted to its MCP servers."""
        allowed = any(url == str(s.get("url") or "")
                      or url.startswith(str(s.get("url") or "").rstrip("/") + "/")
                      for s in self.mcp_servers if s.get("url"))
        if not allowed:
            raise TaskError(f"http: {url} is not one of the task's MCP servers")
        result = await self.request(
            "http", url=url, method=method, headers=headers or {},
            timeout_sec=min(max(1, int(timeout_sec)), 600),
            body_b64=base64.b64encode(body).decode())
        if not result.get("ok", True):
            raise TaskError(result.get("error") or "http failed")
        return {"status": result.get("status"),
                "headers": result.get("headers") or {},
                "body": base64.b64decode(result.get("body_b64") or ""),
                "truncated": bool(result.get("truncated"))}

    async def log(self, text: str) -> None:
        with contextlib.suppress(ConnectionClosed, TaskError):
            await self.send({"type": "log", "text": str(text)[:20000]})

    async def usage(self, model: str, input_tokens: int = 0,
                    output_tokens: int = 0, cache_read_tokens: int = 0) -> None:
        with contextlib.suppress(ConnectionClosed, TaskError):
            await self.send({
                "type": "usage", "model": model,
                "input_tokens": max(0, int(input_tokens or 0)),
                "output_tokens": max(0, int(output_tokens or 0)),
                "cache_read_tokens": max(0, int(cache_read_tokens or 0))})


def _final(text: str) -> str:
    return text[:MAX_FINAL_CHARS]


async def _handle_connection(ws, handler) -> None:
    try:
        task = json.loads(await ws.recv())
    except (ConnectionClosed, ValueError):
        task = None
    if (not isinstance(task, dict) or task.get("type") != "task"
            or not isinstance(task.get("instruction"), str)):
        with contextlib.suppress(ConnectionClosed):
            await ws.send(json.dumps(
                {"type": "error", "message": "expected a task message first"}))
        return
    session = Session(ws, task)
    reader = asyncio.create_task(session._reader())
    work = asyncio.create_task(handler(session))
    stop = asyncio.create_task(session.cancelled.wait())
    try:
        done, _ = await asyncio.wait({work, stop},
                                     return_when=asyncio.FIRST_COMPLETED)
        if work in done and not work.cancelled() and work.exception() is None:
            answer = work.result()
            await session.send({"type": "done", "final_message": _final(
                answer if isinstance(answer, str) and answer
                else session.final_message)})
        elif work in done and not work.cancelled():
            exc = work.exception()
            print(f"harness error: {type(exc).__name__}: {exc}",
                  file=sys.stderr, flush=True)
            if session.final_message:
                await session.log(f"harness error after summary: {exc}"[:2000])
                await session.send({"type": "done",
                                    "final_message": _final(session.final_message)})
            else:
                await session.send({"type": "error",
                                    "message": f"{type(exc).__name__}: {exc}"[:2000]})
        else:
            # Cancelled by the evaluator: brief grace for a partial
            # summary, then done with whatever we have.
            await asyncio.wait({work}, timeout=8)
            if not work.done():
                work.cancel()
                await asyncio.wait({work}, timeout=2)
            answer = (work.result() if work.done() and not work.cancelled()
                      and work.exception() is None else None)
            final = (answer if isinstance(answer, str) and answer
                     else session.final_message)
            await session.send({"type": "done",
                                "final_message": _final(final or "(stopped: time is up)")})
    except ConnectionClosed:
        pass
    finally:
        for pending in (work, stop, reader):
            pending.cancel()


async def serve_forever(handler, port: int | None = None) -> None:
    port = int(port or os.environ.get("PORT", "8765"))

    async def on_connect(ws):
        await _handle_connection(ws, handler)

    async with _ws_serve(on_connect, "0.0.0.0", port,
                         max_size=MAX_FRAME, ping_interval=None):
        print(f"listening on 0.0.0.0:{port}", flush=True)
        await asyncio.Future()


def run(handler, port: int | None = None) -> None:
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(serve_forever(handler, port))
