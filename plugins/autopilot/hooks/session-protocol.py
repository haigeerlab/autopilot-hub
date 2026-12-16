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
import sys
from pathlib import Path

FIXED_PREFIX_MAX_BYTES = 220
TOTAL_CONTEXT_MAX_BYTES = 320
SKILLS_OVERFLOW_FALLBACK = "skills: custom (run autopilot status --json)"
CONSTRAINTS_GATE_SUFFIX = " | gates: CONSTRAINTS.md"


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
    full = f"{prefix} | {skills_part}{gates_part}"
    if len(full.encode("ascii")) <= TOTAL_CONTEXT_MAX_BYTES:
        return full
    fb1 = f"{prefix} | {SKILLS_OVERFLOW_FALLBACK}{gates_part}"
    if len(fb1.encode("ascii")) <= TOTAL_CONTEXT_MAX_BYTES:
        return fb1
    fb2 = f"{prefix} | {SKILLS_OVERFLOW_FALLBACK}"
    if len(fb2.encode("ascii")) <= TOTAL_CONTEXT_MAX_BYTES:
        return fb2
    return fb2[:TOTAL_CONTEXT_MAX_BYTES]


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
