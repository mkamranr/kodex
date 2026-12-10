"""Symbol index (CTX-06/08) and the LSP client (TOOL-08)."""

import os
import sys
import time

import pytest

import kodex.testing.fake_lsp as fake_lsp
from kodex.config.models import LspServerConfig
from kodex.context.ignore import IgnoreRules
from kodex.context.lsp import LspManager, path_to_uri, uri_to_path
from kodex.context.scanner import RepoScanner
from kodex.context.symbols import SymbolIndex, extract, index_path

SAMPLES = {
    "svc.ts": ("export class UserService {\n  async getUser(id: string): Promise<User> {\n    if (id) { return x; }\n"
               "  }\n}\nexport interface User { id: string }\nexport const handler = async (req) => { go(); };\n"
               "foo(bar, () => { });\n",
               {("class", "UserService"), ("method", "UserService.getUser"), ("interface", "User"),
                ("function", "handler")}),
    "Order.cs": ("namespace App {\n  public class OrderController : Controller {\n"
                 "    public async Task<IActionResult> Get(int id) {\n      return Ok();\n    }\n  }\n"
                 "  public enum Color { Red }\n}\n",
                 {("class", "OrderController"), ("method", "OrderController.Get"), ("enum", "Color")}),
    "main.go": ("package main\ntype Server struct { a int }\nfunc (s *Server) Start() error { return nil }\n"
                "func main() {}\n", {("struct", "Server"), ("method", "Server.Start"), ("function", "main")}),
    "lib.rs": ("pub struct Foo;\nimpl Foo {\n    pub fn new() -> Self { Foo }\n}\nfn main() {}\n",
               {("struct", "Foo"), ("method", "Foo.new"), ("function", "main")}),
    "m.py": ("LIMIT = 3\nclass A:\n    def m(self):\n        pass\nasync def f():\n    pass\n",
             {("constant", "LIMIT"), ("class", "A"), ("method", "A.m"), ("function", "f")}),
}


@pytest.mark.parametrize("rel", sorted(SAMPLES))
def test_extractors(rel):
    text, expected = SAMPLES[rel]
    assert {(s.kind, s.qualname) for s in extract(rel, text)} == expected


def test_python_spans_and_columns():
    syms = {s.qualname: s for s in extract("m.py", SAMPLES["m.py"][0])}
    assert (syms["A"].line, syms["A"].end_line, syms["A"].col) == (2, 4, 6)
    assert syms["A.m"].col == 8 and extract("bad.py", "def (:") == []


def make_repo(tmp_path):
    root = tmp_path / "proj"
    (root / "pkg").mkdir(parents=True)
    (root / "tests").mkdir()
    (root / "node_modules" / "dep").mkdir(parents=True)
    (root / "pkg" / "core.py").write_text("class Engine:\n    def run(self):\n        return helper()\n\n"
                                          "def helper():\n    return 1\n")
    (root / "pkg" / "util.py").write_text("def helper_two():\n    pass\n")
    (root / "tests" / "test_core.py").write_text("def helper():\n    pass\n")
    (root / "node_modules" / "dep" / "index.js").write_text("function hidden() {}\n")
    return root


def new_index(root, db):
    return SymbolIndex(root, RepoScanner(root, IgnoreRules(root)), db_path=db)


def test_incremental_refresh_and_persistence(tmp_path):
    root = make_repo(tmp_path)
    db = tmp_path / "idx.db"
    idx = new_index(root, db)
    r = idx.refresh()
    assert r["updated"] == 3 and idx.stats()["files"] == 3  # node_modules is ignored
    assert not idx.find("hidden")
    assert idx.refresh(force_stat=True)["updated"] == 0

    core = root / "pkg" / "core.py"
    core.write_text(core.read_text() + "\ndef added_later():\n    pass\n")
    os.utime(core, (time.time() + 5, time.time() + 5))
    (root / "pkg" / "util.py").unlink()
    r = idx.refresh(rescan=True)
    assert (r["updated"], r["removed"]) == (1, 1)
    assert idx.find("added_later")[0].path == "pkg/core.py" and not idx.find("helper_two")
    idx.close()

    again = new_index(root, db)  # persisted: a new process starts warm
    assert again.stats()["symbols"] > 0 and again.refresh(rescan=True)["updated"] == 0
    again.close()


def test_find_ranking_container_and_outline(tmp_path):
    root = make_repo(tmp_path)
    idx = new_index(root, tmp_path / "idx.db")
    idx.refresh()
    hits = idx.find("helper")
    assert [(h.path, h.name) for h in hits[:3]] == [("pkg/core.py", "helper"), ("tests/test_core.py", "helper"),
                                                    ("pkg/util.py", "helper_two")]  # exact, non-test first
    assert [h.qualname for h in idx.find("Engine.run")] == ["Engine.run"]
    assert idx.find("run", kind="function") == []
    assert idx.find("helper", path="tests")[0].path == "tests/test_core.py"
    assert [s.name for s in idx.outline("pkg/core.py")] == ["Engine", "run", "helper"]
    assert [s.name for s in idx.top_symbols()] == ["Engine"]
    idx.close()


def test_index_location_is_per_repository(tmp_path, kodex_home):
    a, b = index_path(tmp_path / "a"), index_path(tmp_path / "b")
    assert a != b and str(a).startswith(str(kodex_home))


def test_uri_round_trip(tmp_path):
    p = tmp_path / "dir with space" / "x.py"
    assert uri_to_path(path_to_uri(p)) == p.resolve()
    assert uri_to_path("https://example.com/x") is None


async def test_lsp_references_and_missing_server(tmp_path):
    root = make_repo(tmp_path)
    server = LspServerConfig(id="py", command=sys.executable, args=["-u", fake_lsp.__file__], languages=["Python"])
    m = LspManager([server, LspServerConfig(id="ts", command="no-such-lsp-kodex", languages=["TypeScript"])], root)
    try:
        assert m.server_for("python").id == "py" and m.server_for("Go") is None
        c = await m.client_for("Python")
        assert c is not None and c.capabilities["referencesProvider"]
        locs = await c.references(root / "pkg" / "core.py", 5, 4)  # 'helper' definition
        rels = sorted((p.name, line) for p, line, _ in locs if root.resolve() in p.parents)
        assert ("core.py", 3) in rels and ("core.py", 5) in rels and ("test_core.py", 1) in rels
        assert any(root.resolve() not in p.parents for p, _, _ in locs)  # the "library" location
        assert await m.client_for("TypeScript") is None and "command not found" in m.errors["ts"]
        assert {s["id"]: s["running"] for s in m.status()} == {"py": True, "ts": False}
    finally:
        await m.aclose()
    assert not m.clients
