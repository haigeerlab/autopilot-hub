"""SessionStart activation hook for the `autopilot` plugin (`plugins/autopilot/hooks/session-protocol.py`).

Activates ONLY when `.github/autopilot.yml` or `.gitlab/autopilot.yml` exists in the
project directory and `enabled != false`. Emits compact pure-ASCII additionalContext
(fixed prefix <=220 bytes, total <=320 bytes with deterministic short-pointer fallback).
Stdlib only; Python 3.9+ compatible.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path

FIXED_PREFIX_MAX_BYTES = 220
TOTAL_CONTEXT_MAX_BYTES = 320
SKILLS_OVERFLOW_FALLBACK = "skills: custom (run autopilot status --json)"
CONSTRAINTS_GATE_SUFFIX = " | gates: CONSTRAINTS.md"
MEMO_MAX_READ_BYTES = 65536
PENDING_MEMO_RE = re.compile(r"^\s*-\s+\[\s\]\s+\S")


def _resolve_project_name(project_dir: Path) -> str | None:
    resolved = project_dir.resolve()
    name = resolved.name
    dot_git = resolved / ".git"
    if not dot_git.is_symlink() and dot_git.is_file():
        with dot_git.open("rb") as fh:
            lines = fh.read(4096).decode("utf-8", errors="ignore").splitlines()
        if lines and lines[0].startswith("gitdir:"):
            raw = lines[0][7:].strip()
            if raw:
                gd = Path(raw)
                gd = (resolved / gd).resolve() if not gd.is_absolute() else gd.resolve()
                if (
                    len(gd.parts) >= 4
                    and gd.parent.name == "worktrees"
                    and gd.parents[1].name == ".git"
                ):
                    name = gd.parents[2].name
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\x00" in name:
        return None
    return name


def _count_pending_memos(project_dir: Path) -> int:
    try:
        name = _resolve_project_name(project_dir)
        if not name:
            return 0
        env_dir = os.environ.get("AGENT_MEMOS_DIR", "").strip()
        memos_dir = Path(env_dir).expanduser() if env_dir else (Path.home() / ".agent-memos")
        if not memos_dir.is_dir():
            return 0
        memo_file = memos_dir / f"{name}.md"
        if memo_file.is_symlink() or not memo_file.is_file():
            return 0
        with memo_file.open("rb") as fh:
            raw = fh.read(MEMO_MAX_READ_BYTES)
        text = raw.decode("utf-8", errors="ignore")
        return sum(1 for line in text.splitlines() if PENDING_MEMO_RE.match(line))
    except (OSError, ValueError, RuntimeError):
        return 0


def _add_runtime_to_sys_path() -> None:
    plugin_root = Path(__file__).resolve().parents[1]
    candidates = []
    env_hub = os.environ.get("AUTOPILOT_HUB_DIR", "").strip()
    if env_hub:
        candidates.append(Path(env_hub))
    candidates.append(plugin_root / "runtime")
    if len(plugin_root.parents) >= 2:
        candidates.append(plugin_root.parents[1])
    for cand in candidates:
        if (cand / "core" / "config.py").is_file() and str(cand) not in sys.path:
            sys.path.insert(0, str(cand))
            return


def build_session_context(project_dir: Path) -> str | None:
    project_dir = project_dir.resolve()
    _add_runtime_to_sys_path()
    try:
        from core.config import GOVERNANCE_FILES, load_governance, resolve_status
    except ImportError:
        return None

    has_gov = any((project_dir / rel).is_file() for rel in GOVERNANCE_FILES.values())
    if not has_gov:
        return None

    st = resolve_status(project_dir)
    if not st.get("ok"):
        return (
            "autopilot v2: governance invalid; run autopilot doctor. "
            "All high-risk/auto-merge halted (fail-closed)."
        )
    if not st.get("enabled"):
        return None

    gov = load_governance(project_dir)
    assert gov is not None
    cap = gov["takeover"]
    tk = st["takeover"]
    t4_mode = gov["t4_policy"]["mode"]
    rel = gov["release"]

    if tk.get("source") == "module-unspecified-conservative":
        mod_note = ",mod-human"
    elif (tk["design"], tk["merge"], tk["release"]) != (cap["design"], cap["merge"], cap["release"]):
        mod_note = ",tightened"
    else:
        mod_note = ""

    prefix = (
        f"autopilot-protocol: v2 | active({gov['forge']}/{gov['profile']}/{gov['template']})"
        f" | design={tk['design']},merge={tk['merge']},release={tk['release']}{mod_note}"
        f" | t4={t4_mode} | rel={rel['mode']}/{rel['driver']}"
        " | rules: read ${PLUGIN_ROOT}/rules/AGENTS.md"
    )
    skills_map = st.get("skills") or {}
    non_empty = [f"{slot}={','.join(items)}" for slot, items in skills_map.items() if items]
    skills_part = ("skills: " + ";".join(non_empty)) if non_empty else "skills: none"
    gates_part = CONSTRAINTS_GATE_SUFFIX if st.get("constraintsFile") == "CONSTRAINTS.md" else ""
    pending_memos = _count_pending_memos(project_dir)
    memos_part = f" | memos: {pending_memos}" if pending_memos > 0 else ""
    candidates = [
        f"{prefix} | {skills_part}{gates_part}{memos_part}",
        f"{prefix} | {skills_part}{gates_part}",
        f"{prefix} | {SKILLS_OVERFLOW_FALLBACK}{gates_part}{memos_part}",
        f"{prefix} | {SKILLS_OVERFLOW_FALLBACK}{gates_part}",
        f"{prefix} | {SKILLS_OVERFLOW_FALLBACK}",
    ]
    for cand in candidates:
        if len(cand.encode("ascii")) <= TOTAL_CONTEXT_MAX_BYTES:
            return cand
    return candidates[-1][:TOTAL_CONTEXT_MAX_BYTES]


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="autopilot SessionStart hook")
    p.add_argument("--project-dir", help="项目根目录（默认读取 CLAUDE_PROJECT_DIR 或当前目录）")
    a = p.parse_args(argv)
    proj = Path(a.project_dir or os.environ.get("CLAUDE_PROJECT_DIR") or os.getcwd()).resolve()
    ctx = build_session_context(proj)
    if not ctx:
        return 0
    print(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": ctx,
                }
            },
            ensure_ascii=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
