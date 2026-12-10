from __future__ import annotations

import hashlib
import os
import secrets
import time


def new_id(prefix: str = "") -> str:
    # Sortable-ish: millisecond timestamp + random suffix.
    return f"{prefix}{int(time.time() * 1000):x}{secrets.token_hex(4)}"


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def estimate_tokens(text: str) -> int:
    """Conservative token estimate without a tokenizer (~3.2 chars/token for code)."""
    if not text:
        return 0
    return int(len(text) / 3.2) + 1


def truncate_middle(text: str, limit: int, marker: str = "\n... [{n} characters omitted] ...\n") -> str:
    """Keep the head and tail of long output, which is where errors usually are."""
    if len(text) <= limit:
        return text
    keep_head = int(limit * 0.4)
    keep_tail = limit - keep_head
    omitted = len(text) - keep_head - keep_tail
    return text[:keep_head] + marker.format(n=omitted) + text[-keep_tail:]


def kodex_home() -> str:
    return os.environ.get("KODEX_HOME") or os.path.join(os.path.expanduser("~"), ".kodex")


def is_windows() -> bool:
    return os.name == "nt"
