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
import time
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
    from core.config import ConfigError, resolve_status
    from core.lifecycle import (
        LifecycleError,
        lifecycle_doctor,
        lifecycle_init,
        lifecycle_sync_pin,
        lifecycle_teardown,
        lifecycle_upgrade,
    )
    from core.metrics import record_metric
    from core.verify import run_verify
    from pipeline.solo import SoloReleaseError, run_solo

    p = argparse.ArgumentParser(description="autopilot plugin CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    sp_init = sub.add_parser("init", help="在仓库写入治理 YAML 与 caller workflows")
    sp_init.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_init.add_argument("--forge", choices=("github", "gitlab", "local"))
    sp_init.add_argument("--template", choices=("plugin", "frontend", "service"))
    sp_init.add_argument("--profile", choices=("lite", "managed"), default="lite")
    sp_init.add_argument("--hub-sha")
    sp_init.add_argument("--force", action="store_true")
    sp_init.add_argument("--with-constraints", action="store_true", help="按模板生成初始 CONSTRAINTS.md 种子（已存在时不覆盖）")
    sp_init.add_argument("--confirm", action="store_true", help="显式确认写盘")
    sp_init.add_argument("--json", action="store_true")

    sp_doc = sub.add_parser("doctor", help="检查仓库 autopilot v2 配置与 workflow 钉刺状态")
    sp_doc.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_doc.add_argument("--expected-hub-sha")
    sp_doc.add_argument("--json", action="store_true")

    sp_up = sub.add_parser("upgrade", help="检查或升级 caller workflows 的 hub SHA 钉刺")
    sp_up.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_up.add_argument("--hub-sha")
    sp_up.add_argument("--confirm", "--apply", dest="confirm", action="store_true", help="实际写盘（默认仅 dry-run）")
    sp_up.add_argument("--json", action="store_true")

    sp_pin = sub.add_parser("sync-pin", help="将仓内 caller workflows 统一钉到指定 40 位 SHA")
    sp_pin.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_pin.add_argument("--hub-sha", required=True)
    sp_pin.add_argument("--execute", action="store_true", help="显式确认执行写盘")
    sp_pin.add_argument("--json", action="store_true")

    sp_td = sub.add_parser("teardown", help="移除 autopilot 治理配置与 caller workflows（默认保留 .agent/config.json）")
    sp_td.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_td.add_argument("--keep-workflows", action="store_true")
    sp_td.add_argument("--purge-agent-config", action="store_true")
    sp_td.add_argument("--confirm", action="store_true", help="显式确认清理")
    sp_td.add_argument("--json", action="store_true")

    sp_ver = sub.add_parser("verify", help="预览或串行执行仓库本地 checks 校验")
    sp_ver.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_ver.add_argument("--quick", action="store_true", help="仅运行 checks.quick（无则回退 checks.full）")
    ver_mode = sp_ver.add_mutually_exclusive_group()
    ver_mode.add_argument("--dry-run", action="store_true", help="只读输出计划清单（默认）")
    ver_mode.add_argument("--execute", action="store_true", help="在受信任工作区实际串行执行")
    sp_ver.add_argument("--json", action="store_true")

    sp_rel = sub.add_parser("solo-release", aliases=["release"], help="按仓内治理契约预演或执行插件发版链")
    sp_rel.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_rel.add_argument("--repo-slug", help="owner/name（auto-confirm 凭证校验用）")
    sp_rel.add_argument("--version", required=True, help="语义版本号 X.Y.Z 或 vX.Y.Z")
    sp_rel.add_argument("--execute", action="store_true")
    sp_rel.add_argument("--skip-check", action="store_true")
    sp_rel.add_argument("--wait-sec", type=int, default=600)
    sp_rel.add_argument("--confirm-file", help="auto-confirm 模式授权凭证文件")
    sp_rel.add_argument("--resume", action="store_true")
    sp_rel.add_argument("--codex-marketplace", help="Codex marketplace 名称（不含路径分隔符）")
    sp_rel.add_argument("--json", action="store_true")

    sp_st = sub.add_parser("status", help="查看当前仓库 effective takeover、skills 与策略摘要")
    sp_st.add_argument("--repo", default=".", help="目标仓库根目录")
    sp_st.add_argument("--module", help="指定 spec-guard 模块 ID 以刷新模块权限")
    sp_st.add_argument("--json", action="store_true")

    a = p.parse_args(argv)
    t0 = time.monotonic()

    confirm_guards = {
        "init": ("confirm", "autopilot init: 写入配置与 workflow 需显式传入 --confirm"),
        "sync-pin": ("execute", "autopilot sync-pin: 修改 workflow 钉刺需显式传入 --execute"),
        "teardown": ("confirm", "autopilot teardown: 移除治理配置与 workflow 需显式传入 --confirm"),
    }
    guard = confirm_guards.get(a.cmd)
    if guard is not None and not getattr(a, guard[0]):
        print(guard[1], file=sys.stderr)
        return 2

    if a.cmd == "verify":
        res, rc = run_verify(a.repo, quick=a.quick, execute=a.execute, capture_output=a.json)
        if a.execute and rc in (0, 1):
            record_metric("verify", rc, int((time.monotonic() - t0) * 1000))
        if a.json:
            print(json.dumps(res, ensure_ascii=False, indent=2))
        elif rc == 2 and res.get("error"):
            print(f"autopilot verify: {res['error']}", file=sys.stderr)
        else:
            print(res.get("summary") or f"autopilot verify: {'ok' if res.get('ok') else 'failed'}")
        return rc

    try:
        if a.cmd == "init":
            res = lifecycle_init(
                a.repo,
                forge=a.forge,
                template=a.template,
                profile=a.profile,
                hub_sha=a.hub_sha,
                force=a.force,
                with_constraints=a.with_constraints,
            )
            metric_cmd: str | None = "init"
        elif a.cmd == "doctor":
            res = lifecycle_doctor(a.repo, expected_hub_sha=a.expected_hub_sha)
            metric_cmd = None
        elif a.cmd == "upgrade":
            res = lifecycle_upgrade(a.repo, hub_sha=a.hub_sha, dry_run=not a.confirm)
            metric_cmd = "upgrade" if a.confirm else None
        elif a.cmd == "sync-pin":
            res = lifecycle_sync_pin(a.repo, hub_sha=a.hub_sha)
            metric_cmd = "sync-pin"
        elif a.cmd == "teardown":
            res = lifecycle_teardown(a.repo, remove_workflows=not a.keep_workflows, purge_agent_config=a.purge_agent_config)
            metric_cmd = "teardown"
        elif a.cmd in ("solo-release", "release"):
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
            metric_cmd = "solo-release" if a.execute else None
        else:
            res = resolve_status(a.repo, module=a.module)
            metric_cmd = None
    except (LifecycleError, SoloReleaseError, ConfigError) as exc:
        print(f"autopilot: {exc}", file=sys.stderr)
        return 2

    rc = 0 if res.get("ok") else 1
    if metric_cmd is not None:
        record_metric(metric_cmd, rc, int((time.monotonic() - t0) * 1000))

    if getattr(a, "json", False):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res.get("summary") or f"autopilot {a.cmd}: {'ok' if res.get('ok') else 'failed'}")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
