"""A tiny language server for tests (stdio, Content-Length framing).

``textDocument/references`` returns every whole-word occurrence of the identifier under the cursor in the
``.py`` files below the working directory, plus one location outside the workspace (a "library" file).
After ``initialized`` it sends a ``workspace/configuration`` request, as real servers do.
"""

import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse
from urllib.request import pathname2url


def read() -> dict | None:
    length = None
    while True:
        line = sys.stdin.buffer.readline()
        if not line:
            return None
        line = line.strip()
        if not line:
            break
        k, _, v = line.decode().partition(":")
        if k.lower() == "content-length":
            length = int(v)
    return json.loads(sys.stdin.buffer.read(length or 0))


def send(msg: dict) -> None:
    body = json.dumps(msg).encode()
    sys.stdout.buffer.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
    sys.stdout.buffer.flush()


def to_path(uri: str) -> Path:
    p = unquote(urlparse(uri).path)
    if os.name == "nt" and len(p) > 2 and p[0] == "/" and p[2] == ":":
        p = p[1:]
    return Path(p)


def main() -> None:
    docs: dict[str, str] = {}
    while True:
        msg = read()
        if msg is None:
            return
        method, rid, params = msg.get("method"), msg.get("id"), msg.get("params") or {}
        if method == "initialize":
            send({"jsonrpc": "2.0", "id": rid, "result": {"capabilities": {"referencesProvider": True}}})
        elif method == "initialized":
            send({"jsonrpc": "2.0", "id": "cfg-1", "method": "workspace/configuration",
                  "params": {"items": [{"section": "python"}]}})
        elif method in ("textDocument/didOpen", "textDocument/didChange"):
            td = params["textDocument"]
            docs[td["uri"]] = td.get("text") or params["contentChanges"][-1]["text"]
        elif method == "textDocument/references":
            uri, pos = params["textDocument"]["uri"], params["position"]
            text = docs.get(uri) or to_path(uri).read_text()
            line = text.splitlines()[pos["line"]]
            m = next(m for m in re.finditer(r"\w+", line) if m.start() <= pos["character"] <= m.end())
            word = re.compile(rf"\b{re.escape(m.group())}\b")
            locs = []
            for f in sorted(Path.cwd().rglob("*.py")):
                for i, l in enumerate(f.read_text().splitlines()):
                    for mm in word.finditer(l):
                        locs.append({"uri": "file:" + pathname2url(str(f.resolve())),
                                     "range": {"start": {"line": i, "character": mm.start()},
                                               "end": {"line": i, "character": mm.end()}}})
            locs.append({"uri": "file:" + pathname2url(str(Path(os.sep, "elsewhere", "lib.py"))),
                         "range": {"start": {"line": 0, "character": 0}, "end": {"line": 0, "character": 1}}})
            send({"jsonrpc": "2.0", "id": rid, "result": locs})
        elif method == "shutdown":
            send({"jsonrpc": "2.0", "id": rid, "result": None})
        elif method == "exit":
            return
        elif rid is not None and method:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "not supported"}})


if __name__ == "__main__":
    main()
