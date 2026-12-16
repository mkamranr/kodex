import pytest

from kodex.config.models import ExecutionConfig, PermissionProfile
from kodex.security.commands import Risk, assess_command, matches_prefix
from kodex.security.policy import Action, ActionKind, Decision, PolicyEngine


@pytest.mark.parametrize("cmd,risk", [
    ("ls -la", Risk.READ),
    ("git status", Risk.READ),
    ("git diff HEAD~1 -- src", Risk.READ),
    ("rg foo src | head -20", Risk.READ),
    ("python -m pytest -q", Risk.PROJECT),
    ("npm test", Risk.PROJECT),
    ("dotnet test MySln.sln", Risk.PROJECT),
    ("go test ./...", Risk.PROJECT),
    ("mkdir -p build/x", Risk.WRITE),
    ("echo hi > out.txt", Risk.WRITE),
    ("echo hi 2>/dev/null", Risk.READ),
    ("rm -rf build", Risk.DESTRUCTIVE),
    ("Remove-Item -Recurse foo", Risk.DESTRUCTIVE),
    ("del /s foo", Risk.DESTRUCTIVE),
    ("find . -name '*.pyc' -delete", Risk.DESTRUCTIVE),
    ("git reset --hard HEAD", Risk.DESTRUCTIVE),
    ("git clean -fd", Risk.DESTRUCTIVE),
    ("git checkout -- .", Risk.DESTRUCTIVE),
    ("git commit -m x", Risk.GIT_MUTATION),
    ("git checkout -b feature", Risk.GIT_MUTATION),
    ("git push origin main", Risk.NETWORK),
    ("curl https://example.com", Risk.NETWORK),
    ("Invoke-WebRequest https://x", Risk.NETWORK),
    ("pip install requests", Risk.PACKAGE_INSTALL),
    ("python -m pip install requests", Risk.PACKAGE_INSTALL),
    ("npm install left-pad", Risk.PACKAGE_INSTALL),
    ("dotnet add package Newtonsoft.Json", Risk.PACKAGE_INSTALL),
    ("sudo rm -rf /tmp/x", Risk.PRIVILEGE),
    ("systemctl restart nginx", Risk.SYSTEM),
    ("npm test && rm -rf node_modules", Risk.DESTRUCTIVE),
    ("echo $(rm -rf x)", Risk.DESTRUCTIVE),
    ("bash -c 'rm -rf x'", Risk.DESTRUCTIVE),
    ("pwsh -Command Remove-Item foo", Risk.DESTRUCTIVE),
    ("cmd /c del foo", Risk.DESTRUCTIVE),
    ("FOO=1 timeout 10 pytest", Risk.PROJECT),
    ("python -c 'import os'", Risk.UNKNOWN),
    ("frobnicate --all", Risk.UNKNOWN),
    ("ls | xargs rm", Risk.DESTRUCTIVE),
])
def test_classification(cmd, risk):
    assert assess_command(cmd).risk == risk, assess_command(cmd)


def test_trusted_prefix_matching():
    assert matches_prefix("npm test", ["npm test"])
    assert matches_prefix("npm test -- --watch=false", ["npm test"])
    assert not matches_prefix("npm testx", ["npm test"])
    assert not matches_prefix("npm test && rm -rf /", ["npm test"])
    assert not matches_prefix("npm test $(rm x)", ["npm test"])


def shell(cmd):
    return Action(ActionKind.SHELL, "run_command", cmd, command=cmd)


def engine(profile, **kw):
    return PolicyEngine(ExecutionConfig(permission_profile=profile, allow_root=True, **kw))


def test_read_only_profile():
    p = engine(PermissionProfile.READ_ONLY)
    assert p.evaluate(shell("ls")).decision == Decision.ALLOW
    assert p.evaluate(shell("pytest")).decision == Decision.DENY
    assert p.evaluate(Action(ActionKind.WRITE, "edit_file", "edit", target="a")).decision == Decision.DENY


def test_ask_profile():
    p = engine(PermissionProfile.ASK, trusted_commands=["npm test"])
    assert p.evaluate(shell("git diff")).decision == Decision.ALLOW
    assert p.evaluate(shell("npm test")).decision == Decision.ALLOW
    assert p.evaluate(shell("pytest")).decision == Decision.ASK
    assert p.evaluate(Action(ActionKind.WRITE, "edit_file", "edit", target="a")).decision == Decision.ASK


def test_auto_profile():
    p = engine(PermissionProfile.AUTO)
    assert p.evaluate(shell("pytest -q")).decision == Decision.ALLOW
    assert p.evaluate(Action(ActionKind.WRITE, "edit_file", "edit", target="a")).decision == Decision.ALLOW
    for cmd in ("rm -rf x", "git commit -m x", "curl http://x", "pip install x", "sudo ls", "frob"):
        assert p.evaluate(shell(cmd)).decision == Decision.ASK, cmd
    assert p.evaluate(Action(ActionKind.DELETE, "delete_file", "del", target="a")).decision == Decision.ASK


def test_always_denied_and_configured_denials():
    p = engine(PermissionProfile.AUTO, denied_commands=["make deploy"])
    assert p.evaluate(shell("rm -rf /")).decision == Decision.DENY
    assert p.evaluate(shell("make deploy")).decision == Decision.DENY
    assert p.evaluate(shell("echo ok && make deploy prod")).decision == Decision.DENY


def test_root_disables_shell():
    p = PolicyEngine(ExecutionConfig(permission_profile=PermissionProfile.AUTO), is_root=True)
    assert p.evaluate(shell("pytest")).decision == Decision.DENY


def test_session_grant():
    p = engine(PermissionProfile.ASK)
    a = shell("pytest -q")
    assert p.evaluate(a).decision == Decision.ASK
    p.grant_for_session(a)
    assert p.evaluate(shell("pytest -q")).decision == Decision.ALLOW
    assert p.evaluate(shell("pytest -x")).decision == Decision.ASK


@pytest.mark.parametrize("cmd,risk", [
    (r"C:\Projects\app\.venv\Scripts\python.exe -m pytest -q", Risk.PROJECT),
    (r"C:\tools\rm.exe -rf build", Risk.DESTRUCTIVE),
    (r"\rm -rf build", Risk.DESTRUCTIVE),
])
def test_windows_paths_keep_their_separators(cmd, risk):
    assert assess_command(cmd).risk == risk
