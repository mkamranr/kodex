"""The desktop shell relies on `kodex serve --exit-with-stdin` never outliving it."""
from __future__ import annotations

import os
import socket
import subprocess
import sys
import time

import httpx


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_serve_exits_and_cleans_up_when_stdin_closes(kodex_home):
    port = _free_port()
    env = {**os.environ, "KODEX_API_TOKEN": "t0ken-for-test"}
    proc = subprocess.Popen([sys.executable, "-m", "kodex", "serve", "--port", str(port), "--exit-with-stdin"],
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env)
    try:
        deadline = time.time() + 20
        while time.time() < deadline:
            try:
                r = httpx.get(f"http://127.0.0.1:{port}/api/health", headers={"Authorization": "Bearer t0ken-for-test"})
                if r.status_code == 200:
                    break
            except httpx.HTTPError:
                time.sleep(0.1)
        else:
            raise AssertionError("runtime did not start")
        assert (kodex_home / "runtime.json").exists()
        proc.stdin.close()  # what happens when the shell exits or is killed
        assert proc.wait(timeout=10) == 0
        assert not (kodex_home / "runtime.json").exists()
    finally:
        if proc.poll() is None:
            proc.kill()
