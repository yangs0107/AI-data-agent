"""Bundled skills share the same package format and parser as user-authored skills."""

from pathlib import Path

from backend.extensions.skill_package import parse

ROOT = Path(__file__).resolve().parents[1] / "skills"
BUILTINS = {}
PLAYBOOKS = {}
for kind in ("document", "image", "video"):
    folder = ROOT / (kind + "-masking")
    skill = parse((folder / "SKILL.md").read_text(encoding="utf-8"))
    if skill.name != folder.name:
        raise ValueError("内置技能标识与目录名不匹配")
    BUILTINS[skill.name] = skill
    PLAYBOOKS[kind] = {
        "name": skill.summary()["title"],
        "steps": [line[2:] for line in skill.instructions.splitlines() if line.startswith("- ")],
    }


def guidance(kind):
    return BUILTINS[kind + "-masking"].instructions
