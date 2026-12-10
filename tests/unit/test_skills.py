"""Skills (spec §7.8): discovery, precedence, selection, rendering, and that they never change policy."""

import re

import pytest
import yaml

from kodex.config.loader import load_config
from kodex.shared.errors import ConfigError
from kodex.skills.loader import MAX_TOTAL_CHARS, Skill, discover, render, select

BUILTINS = {"code-review", "dotnet-development", "python-development", "react-typescript", "unit-testing"}


def write_skill(root, name, front, body="Do the thing."):
    d = root / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "SKILL.md").write_text(f"---\n{front}\n---\n{body}\n", encoding="utf-8")
    return d / "SKILL.md"


def mk(name, body="b", **kw):
    return Skill(name=name, description="", source="builtin", path=None, body=body, **kw)  # type: ignore[arg-type]


def test_builtins_are_valid_and_shipped():
    found, errors = discover(None)
    assert errors == [] and BUILTINS <= set(found)
    for s in found.values():
        assert s.description and s.body and (s.languages or s.manifests or s.keywords)


def test_precedence_project_over_user_over_builtin(kodex_home, tmp_path):
    write_skill(kodex_home / "skills", "python-development", "description: user version")
    repo = tmp_path / "repo"
    write_skill(repo / ".kodex" / "skills", "python-development", "description: project version")
    write_skill(repo / ".kodex" / "skills", "house-style", "description: ours\nkeywords: [house]")
    found, _ = discover(repo)
    assert found["python-development"].source == "project" and found["house-style"].source == "project"
    found, _ = discover(repo, include_project=False)
    assert found["python-development"].source == "user" and "house-style" not in found


@pytest.mark.parametrize("front,msg", [
    ("name: Bad Name", "invalid skill name"),
    ("permissions: [all]", "unknown frontmatter keys: permissions"),
    ("commands: [rm]", "'commands' must map"),
    ("description: [unclosed", "invalid YAML"),
])
def test_invalid_skills_are_reported_not_loaded(kodex_home, front, msg):
    write_skill(kodex_home / "skills", "broken", front)
    found, errors = discover(None)
    assert "broken" not in found and any(msg in e.message for e in errors)


def test_select_order_disabled_unknown_and_cap():
    skills = {s.name: s for s in [
        mk("py", languages=["Python"]), mk("net", manifests=[".NET"]), mk("rev", keywords=["review"]),
        mk("test", keywords=["test"]), mk("extra", languages=["Python"]), mk("forced")]}
    chosen, unknown = select(skills, languages=["Python"], manifest_kinds=[".NET"], prompt="Please review this",
                             requested=["forced", "missing"], disabled=["extra"], max_auto=2)
    assert [s.name for s in chosen] == ["forced", "rev", "py"]  # requested, then keyword, then repo match; capped
    assert unknown == ["missing"]
    chosen, _ = select(skills, languages=["Python"], manifest_kinds=[], prompt="x", requested=["extra"],
                       disabled=["extra"])
    assert "extra" not in [s.name for s in chosen]  # disabled wins over an explicit request
    chosen, _ = select(skills, languages=["Python"], manifest_kinds=[], prompt="review", auto=False, always=["net"])
    assert [s.name for s in chosen] == ["net"]


def test_keyword_matching_is_whole_word():
    skills = {"t": mk("t", keywords=["test"])}
    assert select(skills, languages=[], manifest_kinds=[], prompt="add a test")[0]
    assert not select(skills, languages=[], manifest_kinds=[], prompt="latest attestation")[0]


def test_render_marks_guidance_and_respects_budget():
    big = [mk(f"s{i}", body="x" * 8000, commands={"t": "pytest"}) for i in range(4)]
    text = render(big)
    assert "cannot grant permissions" in text and "Suggested commands: t: `pytest`" in text
    body_chars = sum(len(run) for run in re.findall(r"x{100,}", text))
    assert body_chars == MAX_TOTAL_CHARS and "omitted: skill text budget reached" in text
    assert render([]) == ""


def test_project_config_can_disable_but_not_enable_skills(kodex_home, tmp_path):
    (kodex_home / "config.yaml").write_text(yaml.safe_dump({"skills": {"enabled": ["code-review"]}}))
    repo = tmp_path / "r"
    (repo / ".kodex").mkdir(parents=True)
    (repo / ".kodex" / "config.yaml").write_text(yaml.safe_dump({"disabled_skills": ["code-review"]}))
    cfg = load_config(repo)
    assert "code-review" in cfg.skills.disabled
    (repo / ".kodex" / "config.yaml").write_text(yaml.safe_dump({"skills": {"enabled": ["x"]}}))
    with pytest.raises(ConfigError):
        load_config(repo)
