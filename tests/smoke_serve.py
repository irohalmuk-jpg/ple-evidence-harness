"""Protocol smoke test without Docker or a model.

Spawns serve.py with HARNESS_SMOKE=1 on a free port, then checks:
  1. a valid task frame gets log + done frames (final_message set);
  2. a malformed first frame gets an error frame.
Run: .venv/bin/python tests/smoke_serve.py
"""

import asyncio
import json
import os
import socket
import subprocess
import sys

import websockets

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def main() -> int:
    port = free_port()
    env = {**os.environ, "PORT": str(port), "HARNESS_SMOKE": "1"}
    proc = subprocess.Popen(
        [sys.executable, os.path.join(ROOT, "serve.py")],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True)
    try:
        # Wait for the bind line.
        line = await asyncio.to_thread(proc.stdout.readline)
        assert "listening" in line, f"unexpected serve output: {line!r}"
        print(f"bind ok: {line.strip()}")

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(json.dumps({
                "type": "task", "protocol": 1, "session": "smoke-1",
                "instruction": "smoke task", "workdir": "/app",
                "limits": {"agent_timeout_sec": 600},
                "mcp_servers": []}))
            frames = []
            while True:
                frame = json.loads(await asyncio.wait_for(ws.recv(), 10))
                frames.append(frame)
                if frame["type"] in ("done", "error"):
                    break
            types = [f["type"] for f in frames]
            assert types[-1] == "done", f"expected done, got {frames}"
            assert "smoke ok" in frames[-1]["final_message"]
            print(f"task frame ok: frames={types} "
                  f"final_message={frames[-1]['final_message']!r}")

        async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
            await ws.send(json.dumps({"type": "nonsense"}))
            frame = json.loads(await asyncio.wait_for(ws.recv(), 10))
            assert frame["type"] == "error", f"expected error, got {frame}"
            print(f"malformed frame ok: {frame}")
        print("SMOKE PASS")
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
