"""Consume the Rust `ts-feed` daemon (newline-delimited JSON on stdout).

Bridges the low-latency Rust feed to Python. Falls back cleanly if the binary
isn't built yet (build: `cd rust && cargo build --release -p tokenscope-feed`).
"""
from __future__ import annotations

import json
import shutil
import subprocess


def default_binary() -> str | None:
    import os
    for cand in ("ts-feed", "rust/target/release/ts-feed", "rust/target/release/ts-feed.exe"):
        p = shutil.which(cand) or (cand if os.path.exists(cand) else None)
        if p:
            return p
    return None


def stream_pool_rust(pool: str, on_event, binary: str | None = None, ws_url: str | None = None):
    """Spawn ts-feed for a pool and call on_event(dict) per JSON line. Blocks."""
    bin_ = binary or default_binary()
    if not bin_:
        raise RuntimeError("ts-feed binary not found — build it: "
                           "cd rust && cargo build --release -p tokenscope-feed")
    args = [bin_, pool] + ([ws_url] if ws_url else [])
    proc = subprocess.Popen(args, stdout=subprocess.PIPE, text=True, bufsize=1)
    try:
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                on_event(json.loads(line))
            except json.JSONDecodeError:
                pass
    finally:
        proc.terminate()
