"""Plugin CLI entrypoint (`plugins/autopilot/scripts/cli.py`).

Uses bundled runtime inside `plugins/autopilot/runtime` so standalone installations
across Claude Code, Codex, and Antigravity work with zero external checkouts.
Stdlib only; Python 3.9+ compatible.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _ensure_runtime_path() -> None:
    plugin_root = Path(__file__).resolve().parents[1]
    candidates = []
    env_hub = os.environ.get("AUTOPILOT_HUB_DIR", "").strip()
    if env_hub:
        candidates.append(Path(env_hub))
    candidates.append(plugin_root / "runtime")
    if len(plugin_root.parents) >= 2:
        candidates.append(plugin_root.parents[1])
    for cand in candidates:
        if (cand / "core" / "lifecycle.py").is_file():
            if str(cand) not in sys.path:
                sys.path.insert(0, str(cand))
            return
    raise RuntimeError("找不到 autopilot runtime（请检查插件安装包内 runtime/ 目录或设置 AUTOPILOT_HUB_DIR）")


def main(argv: list[str] | None = None) -> int:
    _ensure_runtime_path()
    from core.config import effective_takeover
    from core.lifecycle import (
        LifecycleError,
        lifecycle_doctor,
        lifecycle_init,
        lifecycle_sync_pin,
        lifecycle_teardown,
        lifecycle_upgrade,
    )
    from pipeline.solo import SoloReleaseError, run_solo

    p = argparse.ArgumentParser(description="autopilot plugin CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_init = sub.add_parser("init", help="在仓库写入治理 YAML 与 caller workflows")
    sp_init.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_init.add_argument("--forge", choices=("github", "gitlab"))
    sp_init.add_argument("--template", choices=("plugin", "frontend", "service"))
    sp_init.add_argument("--profile", choices=("lite", "managed"), default="lite")
    sp_init.add_argument("--hub-sha")
    sp_init.add_argument("--force", action="store_true")
    sp_init.add_argument("--json", action="store_true")

    sp_doc = sub.add_parser("doctor", help="检查仓库 autopilot v2 配置与 workflow 钉刺状态")
    sp_doc.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_doc.add_argument("--expected-hub-sha")
    sp_doc.add_argument("--json", action="store_true")

    sp_up = sub.add_parser("upgrade", help="检查或升级 caller workflows 的 hub SHA 钉刺")
    sp_up.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_up.add_argument("--hub-sha")
    sp_up.add_argument("--apply", action="store_true", help="实际写盘（默认仅 dry-run）")
    sp_up.add_argument("--json", action="store_true")

    sp_pin = sub.add_parser("sync-pin", help="将仓内 caller workflows 统一钉到指定 40 位 SHA")
    sp_pin.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_pin.add_argument("--hub-sha", required=True)
    sp_pin.add_argument("--json", action="store_true")

    sp_td = sub.add_parser("teardown", help="移除 autopilot 治理配置与 caller workflows（默认保留 .agent/config.json）")
    sp_td.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_td.add_argument("--keep-workflows", action="store_true")
    sp_td.add_argument("--purge-agent-config", action="store_true")
    sp_td.add_argument("--json", action="store_true")

    sp_rel = sub.add_parser("release", help="按仓内治理契约预演或执行插件发版链")
    sp_rel.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_rel.add_argument("--repo-slug", help="owner/name（auto-confirm 凭证校验用）")
    sp_rel.add_argument("--version", required=True, help="语义版本号 X.Y.Z 或 vX.Y.Z")
    sp_rel.add_argument("--execute", action="store_true")
    sp_rel.add_argument("--skip-check", action="store_true")
    sp_rel.add_argument("--wait-sec", type=int, default=600)
    sp_rel.add_argument("--confirm-file", help="auto-confirm 模式授权凭证文件")
    sp_rel.add_argument("--resume", action="store_true")
    sp_rel.add_argument("--codex-marketplace", help="Codex 本地或 git marketplace 目录路径")
    sp_rel.add_argument("--json", action="store_true")

    sp_st = sub.add_parser("status", help="查看当前仓库 effective takeover 与策略摘要")
    sp_st.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_st.add_argument("--json", action="store_true")

    a = p.parse_args(argv)
    try:
        if a.cmd == "init":
            res = lifecycle_init(a.repo, forge=a.forge, template=a.template, profile=a.profile, hub_sha=a.hub_sha, force=a.force)
        elif a.cmd == "doctor":
            res = lifecycle_doctor(a.repo, expected_hub_sha=a.expected_hub_sha)
        elif a.cmd == "upgrade":
            res = lifecycle_upgrade(a.repo, hub_sha=a.hub_sha, dry_run=not a.apply)
        elif a.cmd == "sync-pin":
            res = lifecycle_sync_pin(a.repo, hub_sha=a.hub_sha)
        elif a.cmd == "teardown":
            res = lifecycle_teardown(a.repo, remove_workflows=not a.keep_workflows, purge_agent_config=a.purge_agent_config)
        elif a.cmd == "release":
            res = run_solo(
                a.repo,
                a.version,
                repo_slug=a.repo_slug,
                execute=a.execute,
                skip_check=a.skip_check,
                wait_release_sec=a.wait_sec,
                confirm_file=a.confirm_file,
                resume=a.resume,
                codex_marketplace=a.codex_marketplace,
            )
        else:
            res = {"ok": True, "command": "status", "takeover": effective_takeover(a.repo)}
    except (LifecycleError, SoloReleaseError) as exc:
        print(f"autopilot: {exc}", file=sys.stderr)
        return 2

    if getattr(a, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res.get("summary") or f"autopilot {a.cmd}: {'ok' if res.get('ok') else 'failed'}")
    return 0 if res.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
