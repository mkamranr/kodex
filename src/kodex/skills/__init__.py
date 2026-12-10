"""Skills: reusable instruction packages (spec §7.8). See ``kodex.skills.loader``."""

from kodex.skills.loader import Skill, SkillError, discover, render, select

__all__ = ["Skill", "SkillError", "discover", "render", "select"]
