import os

import pytest

from kodex.context.ignore import IgnoreRules
from kodex.context.scanner import RepoScanner
from kodex.context.search import search
from kodex.security.paths import Workspace
from kodex.security.redaction import Redactor
from kodex.shared.errors import WorkspaceError


def test_workspace_boundaries(tmp_path):
    root = tmp_path / "ws"
    root.mkdir()
    (tmp_path / "outside.txt").write_text("x")
    ws = Workspace(root)
    assert ws.resolve("a/b.txt") == root / "a" / "b.txt"
    with pytest.raises(WorkspaceError):
        ws.resolve("../outside.txt")
    with pytest.raises(WorkspaceError):
        ws.resolve(str(tmp_path / "outside.txt"))
    with pytest.raises(WorkspaceError):
        ws.resolve(".git/config", for_write=True)
    if hasattr(os, "symlink"):
        os.symlink(tmp_path, root / "link")
        with pytest.raises(WorkspaceError):
            ws.resolve("link/outside.txt")


def test_redaction():
    r = Redactor(["my-custom-secret-value"])
    text = ("token ghp_abcdefghijklmnopqrstuvwxyz0123456789 and AKIAABCDEFGHIJKLMNOP\n"
            "API_KEY=abcdef123456\nAuthorization: Bearer abc.def.ghi123456\n"
            "postgres://user:hunter22@db/x\nvalue=my-custom-secret-value\n"
            "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----")
    out = r(text)
    for secret in ("ghp_abc", "AKIAABCD", "abcdef123456", "hunter22", "my-custom-secret-value", "MIIabc", "abc.def"):
        assert secret not in out, secret
    assert "API_KEY=[REDACTED]" in out


def make_repo(tmp_path):
    root = tmp_path / "r"
    (root / "src").mkdir(parents=True)
    (root / "node_modules" / "x").mkdir(parents=True)
    (root / "src" / "app.py").write_text("def main():\n    print('hello world')\n")
    (root / "src" / "debug.log").write_text("hello world\n")
    (root / "node_modules" / "x" / "i.js").write_text("hello world")
    (root / ".env").write_text("SECRET=hello world")
    (root / "img.png").write_bytes(b"\x89PNG\x00\x00hello world")
    (root / ".gitignore").write_text("*.log\n")
    (root / "sub").mkdir()
    (root / "sub" / ".gitignore").write_text("gen/\n")
    (root / "sub" / "gen").mkdir()
    (root / "sub" / "gen" / "g.py").write_text("hello world")
    (root / "sub" / "keep.py").write_text("hello world")
    (root / ".kodexignore").write_text("sub/keep.py\n")
    (root / "tests").mkdir()
    (root / "tests" / "test_app.py").write_text("def test_x(): pass\n")
    (root / "pyproject.toml").write_text("[project]\nname='x'\n")
    return root


def test_scanner_respects_ignores(tmp_path):
    root = make_repo(tmp_path)
    rules = IgnoreRules(root)
    files = RepoScanner(root, rules).scan()
    assert "src/app.py" in files
    assert "src/debug.log" not in files
    assert not any(f.startswith("node_modules") for f in files)
    assert "sub/gen/g.py" not in files
    assert "sub/keep.py" not in files
    assert rules.exclusion_reason(root / ".env") == "sensitive"
    assert rules.exclusion_reason(root / "img.png") == "binary"


def test_repo_map(tmp_path):
    root = make_repo(tmp_path)
    m = RepoScanner(root, IgnoreRules(root)).repo_map()
    assert ("pyproject.toml", "Python") in m.manifests
    assert "tests/" in m.test_locations
    assert m.suggested_commands["test"] == "python -m pytest -q"
    assert "Python" in m.render()


@pytest.mark.parametrize("layout,expected", [
    ((".venv", "Scripts", "python.exe"), ".venv\\Scripts\\python.exe"),
    (("venv", "bin", "python"), "venv/bin/python"),
])
def test_test_command_uses_the_project_virtualenv(tmp_path, layout, expected):
    """A global interpreter can have broken site packages; the project's own virtualenv is what its tests need."""
    root = make_repo(tmp_path)
    exe = root.joinpath(*layout)
    exe.parent.mkdir(parents=True)
    exe.write_text("")
    m = RepoScanner(root, IgnoreRules(root)).repo_map()
    assert m.suggested_commands["test"] == f"{expected} -m pytest -q"


@pytest.mark.parametrize("use_rg", [True, False])
def test_search_excludes_ignored_and_secret(tmp_path, monkeypatch, use_rg):
    root = make_repo(tmp_path)
    if not use_rg:
        monkeypatch.setattr("shutil.which", lambda name: None)
    res = search(RepoScanner(root, IgnoreRules(root)), "hello world")
    paths = {h.path for h in res.hits}
    assert paths == {"src/app.py"}, (res.engine, paths)
