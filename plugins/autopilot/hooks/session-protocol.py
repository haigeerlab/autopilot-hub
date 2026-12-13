"""SessionStart activation hook for the `autopilot` plugin (`plugins/autopilot/hooks/session-protocol.py`).

Activates ONLY when `.github/autopilot.yml` or `.gitlab/autopilot.yml` exists in the
project directory and `enabled != false`. Never reads or requires `.agent/config.json`
to activate. Stdlib only; Python 3.9+ compatible.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _add_hub_to_sys_path() -> None:
    env_hub = os.environ.get("AUTOPILOT_HUB_DIR", "").strip()
    candidates = []
    if env_hub:
        candidates.append(Path(env_hub))
    here = Path(__file__).resolve()
    if len(here.parents) >= 4:
        candidates.append(here.parents[3])
    candidates.append(Path.home() / "Documents" / "haigeerlab" / "autopilot-hub")
    for cand in candidates:
        if (cand / "core" / "config.py").is_file():
            sys.path.insert(0, str(cand))
            return


def build_session_context(project_dir: Path) -> str | None:
    _add_hub_to_sys_path()
    try:
        from core.config import ConfigError, GOVERNANCE_FILES, load_governance
    except ImportError:
        return None

    has_gov = any((project_dir / rel).is_file() for rel in GOVERNANCE_FILES.values())
    if not has_gov:
        return None
    try:
        gov = load_governance(project_dir)
    except ConfigError as exc:
        return (
            f"autopilot v2: 检测到治理配置文件但解析失败（{exc}）。"
            "请运行 autopilot doctor 排查；在修复前所有高危与自动合并动作按 fail-closed 停止。"
        )
    if not gov or gov.get("enabled") is False:
        return None

    t = gov["takeover"]
    t4 = gov["t4_policy"]
    rel = gov["release"]
    return (
        f"autopilot v2 已激活（forge={gov['forge']}, profile={gov['profile']}, template={gov['template']}）"
        f" | takeover(design={t['design']}, merge={t['merge']}, release={t['release']})"
        f" | t4_policy={t4['mode']}"
        f" | release={rel['mode']}/{rel['driver']}"
        " | 仅准按仓内治理契约推进；T4 严禁挂载 auto-merge，低风险 merge=auto 须先过全检与独立红线终检。"
    )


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
            ensure_ascii=False,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
