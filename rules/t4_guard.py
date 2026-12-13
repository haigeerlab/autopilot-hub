"""T4 anti-self-escalation CI guard (`rules/t4_guard.py`).

Spec: `spec/t4-guard.md`. Stdlib only; Python 3.9+ compatible.
Evaluates a PR snapshot (with base_sha governance config) and enforces fail-closed
T4 approval rules without checking out or running PR head code.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from checkup import yamlsub
from core.config import ConfigError, GOVERNANCE_FILES, load_governance, risk_config_from_governance
from risk.tiers import classify, load_templates, read_repo_config_at

WRITE_ROLES = frozenset({"write", "maintain", "admin"})
APPROVE_CMD_RE = re.compile(r"^\s*/t4-approve\s+([^\s:]+):([0-9a-fA-F]{12})\s*$", re.MULTILINE)
APPROVE_HINT_RE = re.compile(r"/t4-approve\s+([^\s:]+):([0-9a-fA-F]{12})(?![0-9a-fA-F])")
GH_USER_RE = re.compile(r"^[A-Za-z0-9-]+(\[bot\])?$")
ACTION_REQUIRED_REASONS = frozenset({"t4-approval-required"})


def _check_run_conclusion(result: dict[str, Any]) -> str:
    if result.get("ok"):
        return "success"
    if str(result.get("reason") or "") in ACTION_REQUIRED_REASONS:
        return "action_required"
    return "failure"


def _check_run_title(result: dict[str, Any]) -> str:
    reason = str(result.get("reason") or "")
    if reason == "t4-approval-required":
        match = APPROVE_HINT_RE.search(str(result.get("message") or ""))
        if match:
            return f"请评论 /t4-approve {match.group(1)}:{match.group(2)} 放行 [t4-approval-required]"
        return "待白名单审批人 Approve [t4-approval-required]"
    if reason == "t4-auto-merge-queued":
        return "请先取消 auto-merge 再人工审批 [t4-auto-merge-queued]"
    return f"t4-guard [{reason}]"


def _parse_iso(ts: Any) -> datetime.datetime | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(s)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt.astimezone(datetime.timezone.utc)


def _snapshot_meta(snapshot: dict[str, Any], approval_digest: str | None) -> dict[str, Any]:
    return {
        "repo": str(snapshot.get("repo") or ""),
        "pr_number": snapshot.get("pr_number"),
        "base_ref": str(snapshot.get("base_ref") or ""),
        "base_sha": str(snapshot.get("base_sha") or ""),
        "head_sha": str(snapshot.get("head_sha") or ""),
        "approval_digest": approval_digest,
    }


def _fail(snapshot: dict[str, Any], reason: str, message: str, *, t4: bool = True,
          approval_digest: str | None = None) -> dict[str, Any]:
    return {
        "ok": False,
        "t4": t4,
        "reason": reason,
        "message": message,
        "snapshot": _snapshot_meta(snapshot, approval_digest),
    }


def _check_write_permission(
    user: str,
    permissions: dict[str, Any],
    permission_errors: dict[str, Any],
    permission_fn: Callable[[str], Any] | None,
) -> tuple[bool, bool]:
    if not user:
        return False, False
    if permission_fn is not None:
        try:
            role = permission_fn(user)
        except Exception:
            return False, True
    elif user in permission_errors:
        return False, True
    else:
        role = permissions.get(user)
    if isinstance(role, bool):
        return role, False
    return (str(role or "").strip().lower() in WRITE_ROLES), False


def _load_base_config(base_checkout: Any) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Load governance and risk config strictly from the base_sha checkout."""
    if not base_checkout:
        return None, None
    root = Path(base_checkout)
    has_gov = any((root / rel).exists() for rel in GOVERNANCE_FILES.values())
    if has_gov:
        gov = load_governance(root)
        risk_cfg = risk_config_from_governance(gov) if gov is not None else None
        return gov, risk_cfg
    risk_cfg = read_repo_config_at(str(root))
    return None, risk_cfg


def _latest_base_ref_change(timeline_events: list[dict[str, Any]]) -> tuple[datetime.datetime | None, bool]:
    latest: datetime.datetime | None = None
    for ev in timeline_events:
        if not isinstance(ev, dict) or ev.get("event") != "base_ref_changed":
            continue
        dt = _parse_iso(ev.get("created_at"))
        if dt is None:
            return None, False
        if latest is None or dt > latest:
            latest = dt
    return latest, True


def _valid_approvals(
    snapshot: dict[str, Any],
    mode: str,
    allowed_approvers: set[str],
    latest_base_change: datetime.datetime | None,
    permission_fn: Callable[[str], Any] | None,
) -> tuple[list[tuple[str, str, str, str, str]], set[str]]:
    head_sha = str(snapshot.get("head_sha") or "")
    base_ref = str(snapshot.get("base_ref") or "")
    pr_author = str(snapshot.get("pr_author") or "")
    permissions = snapshot.get("permissions") or {}
    permission_errors = snapshot.get("permission_errors") or {}

    valid: list[tuple[str, str, str, str, str]] = []
    perm_failures: set[str] = set()

    # Track per-user latest state on head_sha so a subsequent CHANGES_REQUESTED revokes prior approval.
    reviews_by_user: dict[str, list[tuple[datetime.datetime, dict[str, Any]]]] = {}
    for rev in snapshot.get("reviews") or []:
        if not isinstance(rev, dict):
            continue
        if rev.get("commit_id") != head_sha:
            continue
        user = str(rev.get("user") or "")
        if not user:
            continue
        dt = _parse_iso(rev.get("submitted_at"))
        if dt is None:
            continue
        state = str(rev.get("state") or "").upper()
        if state in {"APPROVED", "DISMISSED", "CHANGES_REQUESTED"}:
            reviews_by_user.setdefault(user, []).append((dt, rev))

    for user, items in reviews_by_user.items():
        items.sort(key=lambda pair: pair[0])
        latest_dt, latest_rev = items[-1]
        if str(latest_rev.get("state") or "").upper() != "APPROVED":
            continue
        if latest_base_change is not None and latest_dt <= latest_base_change:
            continue
        if mode == "strict-separation":
            if user == pr_author or user not in allowed_approvers:
                continue
        has_perm, perm_err = _check_write_permission(user, permissions, permission_errors, permission_fn)
        if perm_err:
            perm_failures.add(user)
            continue
        if not has_perm:
            continue
        valid.append((
            "review",
            str(latest_rev.get("id") or ""),
            user,
            latest_dt.isoformat(),
            head_sha,
        ))

    if mode == "anti-mistake":
        head12 = head_sha[:12].lower()
        for cmt in snapshot.get("comments") or []:
            if not isinstance(cmt, dict):
                continue
            body = str(cmt.get("body") or "")
            user = str(cmt.get("user") or "")
            ts_dt = _parse_iso(cmt.get("updated_at") or cmt.get("created_at"))
            if ts_dt is None:
                continue
            if latest_base_change is not None and ts_dt <= latest_base_change:
                continue
            matched = False
            for m in APPROVE_CMD_RE.finditer(body):
                cmd_base, cmd_head12 = m.group(1), m.group(2).lower()
                if cmd_base == base_ref and cmd_head12 == head12:
                    matched = True
                    break
            if not matched:
                continue
            has_perm, perm_err = _check_write_permission(user, permissions, permission_errors, permission_fn)
            if perm_err:
                perm_failures.add(user)
                continue
            if not has_perm:
                continue
            valid.append((
                "comment",
                str(cmt.get("id") or ""),
                user,
                ts_dt.isoformat(),
                f"{base_ref}:{head12}",
            ))

    valid.sort()
    return valid, perm_failures


def _digest_approvals(approvals: list[tuple[str, str, str, str, str]]) -> str:
    payload = json.dumps(approvals, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:16]


def _verify_base_checkout(snapshot: dict[str, Any]) -> str | None:
    base_checkout = snapshot.get("base_checkout")
    base_sha = str(snapshot.get("base_sha") or "")
    explicit_sha = snapshot.get("base_checkout_sha")
    if explicit_sha and base_sha and explicit_sha != base_sha:
        return f"base checkout SHA ({explicit_sha}) != PR base_sha ({base_sha})"
    if base_checkout and (Path(base_checkout) / ".git").exists() and SHA40_RE.match(base_sha):
        proc = subprocess.run(
            ["git", "-C", str(base_checkout), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        head = (proc.stdout or "").strip()
        if proc.returncode != 0 or head != base_sha:
            return f"base checkout HEAD ({head or 'unknown'}) != PR base_sha ({base_sha})"
    return None


def evaluate_t4_guard(
    snapshot: dict[str, Any],
    *,
    templates: dict[str, Any] | None = None,
    permission_fn: Callable[[str], Any] | None = None,
    recheck_fn: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Evaluate a T4 guard snapshot fail-closed.

    Returns dict with keys: ok (bool), t4 (bool), reason (str), message (str), snapshot (dict).
    """
    files = snapshot.get("files") or []
    changed_count = snapshot.get("changed_files_count")
    if bool(snapshot.get("files_truncated")) or (
        changed_count is not None and len(files) < int(changed_count)
    ):
        return _fail(
            snapshot,
            "api-pagination-incomplete",
            "PR 文件列表分页不完整，按 fail-closed 阻断（无法确认是否触及 T4）。",
        )

    base_err = _verify_base_checkout(snapshot)
    if base_err:
        return _fail(snapshot, "base-config-invalid", f"base checkout 与 PR base_sha 不一致：{base_err}")

    try:
        gov, risk_cfg = _load_base_config(snapshot.get("base_checkout"))
    except (ConfigError, ValueError, yamlsub.YamlSubsetError, OSError) as exc:
        return _fail(snapshot, "base-config-invalid", f"base_sha 配置无法解析：{exc}")

    tpl = templates if templates is not None else load_templates()
    eval_files: list[dict[str, Any]] = []
    for f in files:
        eval_files.append(f)
        prev = f.get("previous_filename") if isinstance(f, dict) else None
        if isinstance(prev, str) and prev:
            eval_files.append({
                "filename": prev,
                "status": "removed",
                "additions": 0,
                "deletions": 0,
                "patch": None,
            })

    if isinstance(gov, dict) and gov.get("enabled") is False:
        final_res: dict[str, Any] = {
            "ok": True,
            "t4": False,
            "reason": "autopilot-disabled",
            "message": "base_sha 治理配置已显式关闭 autopilot（enabled: false），放行。",
            "snapshot": _snapshot_meta(snapshot, None),
        }
    else:
        result = classify(eval_files, tpl, config=risk_cfg, verified=())
        if result["tier"] != "T4":
            final_res = {
                "ok": True,
                "t4": False,
                "reason": "non-t4",
                "message": f"本次改动风险级别为 {result['tier']}（非 T4），T4 护栏放行。",
                "snapshot": _snapshot_meta(snapshot, None),
            }
        else:
            if snapshot.get("auto_merge") is not None:
                return _fail(
                    snapshot,
                    "t4-auto-merge-queued",
                    "命中 T4 改动且 PR 已挂载 auto-merge；请先取消 auto-merge 再人工审批合并。",
                )

            if bool(snapshot.get("timeline_incomplete")) or bool(snapshot.get("reviews_truncated")) or bool(snapshot.get("comments_truncated")):
                return _fail(
                    snapshot,
                    "timeline-incomplete",
                    "PR timeline / review / comment 分页不完整，按 fail-closed 阻断。",
                )

            timeline_events = snapshot.get("timeline_events") or []
            latest_base_change, timeline_valid = _latest_base_ref_change(timeline_events)
            if not timeline_valid:
                return _fail(
                    snapshot,
                    "timeline-incomplete",
                    "PR timeline 中 base_ref_changed 事件缺少有效时间戳，按 fail-closed 阻断。",
                )

            policy = (gov or {}).get("t4_policy") or {}
            mode = str(policy.get("mode") or "anti-mistake")
            allowed_approvers = {str(x) for x in (policy.get("allowed_approvers") or [])}

            approvals, perm_failures = _valid_approvals(snapshot, mode, allowed_approvers, latest_base_change, permission_fn)
            if not approvals:
                if perm_failures:
                    return _fail(
                        snapshot,
                        "permission-check-failed",
                        f"审批候选人权限校验失败（{', '.join(sorted(perm_failures))}），按 fail-closed 阻断。",
                    )
                head12 = str(snapshot.get("head_sha") or "")[:12]
                base_ref = str(snapshot.get("base_ref") or "")
                hint = (
                    f"请由白名单非作者审批人（{', '.join(sorted(allowed_approvers)) or '未配置'}）提交 APPROVED Review"
                    if mode == "strict-separation"
                    else f"请由具备 write/maintain/admin 权限的维护者提交 APPROVED Review，或评论 `/t4-approve {base_ref}:{head12}`"
                )
                final_res = _fail(snapshot, "t4-approval-required", f"命中 T4 高危改动且尚无有效人工放行确认：{hint}。")
            else:
                digest = _digest_approvals(approvals)
                final_res = {
                    "ok": True,
                    "t4": True,
                    "reason": "t4-approved",
                    "message": f"命中 T4，已通过 {mode} 人工确认（{len(approvals)} 条有效授权）。",
                    "snapshot": _snapshot_meta(snapshot, digest),
                }

    if recheck_fn is not None:
        meta = final_res["snapshot"]
        try:
            live = recheck_fn()
        except Exception as exc:
            return _fail(snapshot, "snapshot-drifted-before-publish", f"发布前复核失败：{exc}", approval_digest=meta.get("approval_digest"))
        live_res = evaluate_t4_guard(live, templates=tpl, permission_fn=permission_fn, recheck_fn=None)
        if (
            live_res.get("ok") != final_res["ok"]
            or live_res.get("reason") != final_res["reason"]
            or live_res.get("snapshot") != meta
            or live_res.get("t4") != final_res["t4"]
            or (final_res["t4"] and live.get("auto_merge") is not None)
        ):
            return _fail(
                snapshot,
                "snapshot-drifted-before-publish",
                f"发布前实时复核检测到快照漂移或已失效（live reason: {live_res.get('reason')}），按 fail-closed 阻断。",
                approval_digest=meta.get("approval_digest"),
            )

    return final_res


def _gh_api_json(endpoint: str, *, paginate: bool = False) -> Any:
    cmd = ["gh", "api", endpoint]
    if paginate:
        cmd.extend(["--paginate", "--slurp"])
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"gh api {endpoint} failed ({proc.returncode}): {proc.stderr.strip()}")
    data = json.loads(proc.stdout)
    if paginate and isinstance(data, list) and data and isinstance(data[0], list):
        flat: list[Any] = []
        for page in data:
            flat.extend(page)
        return flat
    return data


def _fetch_github_snapshot(repo: str, pr_number: int, base_checkout: str) -> dict[str, Any]:
    pr = _gh_api_json(f"repos/{repo}/pulls/{pr_number}")
    files_raw = _gh_api_json(f"repos/{repo}/pulls/{pr_number}/files?per_page=100", paginate=True)
    reviews_raw = _gh_api_json(f"repos/{repo}/pulls/{pr_number}/reviews?per_page=100", paginate=True)
    comments_raw = _gh_api_json(f"repos/{repo}/issues/{pr_number}/comments?per_page=100", paginate=True)
    timeline_raw = _gh_api_json(f"repos/{repo}/issues/{pr_number}/timeline?per_page=100", paginate=True)

    files = [
        {
            "filename": f.get("filename", ""),
            "previous_filename": f.get("previous_filename"),
            "status": f.get("status", ""),
            "additions": f.get("additions", 0),
            "deletions": f.get("deletions", 0),
            "patch": f.get("patch"),
        }
        for f in (files_raw or [])
    ]
    reviews = [
        {
            "id": r.get("id"),
            "user": (r.get("user") or {}).get("login", ""),
            "state": r.get("state", ""),
            "commit_id": r.get("commit_id", ""),
            "submitted_at": r.get("submitted_at", ""),
        }
        for r in (reviews_raw or [])
    ]
    comments = [
        {
            "id": c.get("id"),
            "user": (c.get("user") or {}).get("login", ""),
            "body": c.get("body", ""),
            "created_at": c.get("created_at", ""),
            "updated_at": c.get("updated_at", ""),
        }
        for c in (comments_raw or [])
    ]
    timeline = [
        {"event": ev.get("event", ""), "created_at": ev.get("created_at", "")}
        for ev in (timeline_raw or [])
    ]

    users = {r["user"] for r in reviews if r["user"]} | {c["user"] for c in comments if c["user"]}
    permissions: dict[str, str] = {}
    permission_errors: dict[str, str] = {}
    for user in sorted(users):
        if not GH_USER_RE.match(user):
            continue
        try:
            perm = _gh_api_json(f"repos/{repo}/collaborators/{user}/permission")
            permissions[user] = str(perm.get("permission") or "")
        except Exception as exc:
            err_msg = str(exc)
            if re.search(r"\bHTTP\s+404\b", err_msg):
                permissions[user] = ""
            else:
                permission_errors[user] = err_msg

    return {
        "repo": repo,
        "pr_number": pr_number,
        "base_ref": (pr.get("base") or {}).get("ref", ""),
        "base_sha": (pr.get("base") or {}).get("sha", ""),
        "head_sha": (pr.get("head") or {}).get("sha", ""),
        "head_repo_fork": bool(((pr.get("head") or {}).get("repo") or {}).get("fork")),
        "pr_author": (pr.get("user") or {}).get("login", ""),
        "changed_files_count": pr.get("changed_files"),
        "files_truncated": False,
        "files": files,
        "auto_merge": pr.get("auto_merge"),
        "base_checkout": base_checkout,
        "reviews": reviews,
        "comments": comments,
        "timeline_events": timeline,
        "timeline_incomplete": False,
        "permissions": permissions,
        "permission_errors": permission_errors,
    }


SHA40_RE = re.compile(r"^[0-9a-f]{40}$")


def _find_existing_check_run_id(repo: str, head_sha: str, name: str = "autopilot/t4-guard") -> int | None:
    try:
        data = _gh_api_json(f"repos/{repo}/commits/{head_sha}/check-runs?check_name={name}&per_page=20")
    except Exception:
        return None
    runs = (data or {}).get("check_runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        return None
    for cr in runs:
        if isinstance(cr, dict) and cr.get("name") == name and cr.get("id"):
            return int(cr["id"])
    return None


def publish_check_run(
    repo: str,
    head_sha: str,
    result: dict[str, Any],
    *,
    runner: Callable[[list[str], str], Any] | None = None,
    lookup_fn: Callable[[str, str], int | None] | None = None,
    allow_fork_readonly: bool = False,
) -> dict[str, Any]:
    """Publish or update existing `autopilot/t4-guard` check run on PR head_sha."""
    if not SHA40_RE.match(head_sha or ""):
        raise ValueError(f"invalid head_sha for check run: {head_sha!r}")
    conclusion = _check_run_conclusion(result)
    payload: dict[str, Any] = {
        "name": "autopilot/t4-guard",
        "head_sha": head_sha,
        "status": "completed",
        "conclusion": conclusion,
        "output": {
            "title": _check_run_title(result),
            "summary": str(result.get("message") or ""),
        },
    }
    if conclusion == "action_required":
        pr_num = (result.get("snapshot") or {}).get("pr_number")
        server_url = (os.environ.get("GITHUB_SERVER_URL") or "https://github.com").rstrip("/")
        if isinstance(pr_num, int) and not isinstance(pr_num, bool) and pr_num > 0:
            payload["details_url"] = f"{server_url}/{repo}/pull/{pr_num}"
    existing_id = lookup_fn(repo, head_sha) if lookup_fn is not None else (_find_existing_check_run_id(repo, head_sha) if runner is None else None)
    if existing_id:
        endpoint = f"repos/{repo}/check-runs/{existing_id}"
        method = "PATCH"
        payload.pop("head_sha", None)
    else:
        endpoint = f"repos/{repo}/check-runs"
        method = "POST"
    cmd = ["gh", "api", endpoint, "-X", method, "--input", "-"]
    raw_payload = json.dumps(payload, ensure_ascii=False)
    if runner is not None:
        runner(cmd, raw_payload)
        return payload
    proc = subprocess.run(cmd, input=raw_payload, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        err = proc.stderr.strip()
        if allow_fork_readonly and ("Resource not accessible by integration" in err or "403" in err):
            return {"skipped_fork_readonly": True, **payload}
        raise RuntimeError(f"gh api {method} check-runs failed ({proc.returncode}): {err}")
    return payload


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="T4 防自放权 CI 护栏")
    mode = p.add_mutually_exclusive_group(required=True)
    mode.add_argument("--snapshot", help="离线 JSON 快照文件路径")
    mode.add_argument("--github-live", action="store_true", help="从环境变量 REPO/PR_NUMBER/BASE_CHECKOUT 实时拉取 GitHub PR 快照")
    p.add_argument("--publish-check", action="store_true", help="在 --github-live 下把 autopilot/t4-guard Check Run 写回 head_sha")
    p.add_argument("--out-md", help="输出 Markdown 摘要文件")
    a = p.parse_args(argv)

    published_check_ok = False
    if a.snapshot:
        with open(a.snapshot, encoding="utf-8") as fh:
            snap = json.load(fh)
        res = evaluate_t4_guard(snap)
    else:
        repo = os.environ.get("REPO", "").strip()
        pr_str = os.environ.get("PR_NUMBER", "").strip()
        base_checkout = os.environ.get("BASE_CHECKOUT", "").strip()
        event_name = os.environ.get("EVENT_NAME", "").strip()
        if not repo or not pr_str.isdigit() or not base_checkout:
            print("t4-guard: 缺少 REPO / PR_NUMBER / BASE_CHECKOUT 环境变量", file=sys.stderr)
            return 2
        pr_num = int(pr_str)
        snap = _fetch_github_snapshot(repo, pr_num, base_checkout)
        res = evaluate_t4_guard(snap, recheck_fn=lambda: _fetch_github_snapshot(repo, pr_num, base_checkout))
        if a.publish_check:
            head_sha = str((res.get("snapshot") or {}).get("head_sha") or "")
            if SHA40_RE.match(head_sha):
                is_fork = bool(snap.get("head_repo_fork"))
                pub = publish_check_run(
                    repo,
                    head_sha,
                    res,
                    allow_fork_readonly=(is_fork and event_name in ("pull_request", "pull_request_review")),
                )
                if pub.get("skipped_fork_readonly"):
                    print("[fork PR readonly token: check-runs POST skipped; job exit status enforces t4-guard]")
                else:
                    published_check_ok = True

    conclusion = _check_run_conclusion(res)
    status_icon = "✅" if conclusion == "success" else ("⚠️" if conclusion == "action_required" else "❌")
    summary = f"{status_icon} t4-guard [{res['reason']}]: {res['message']}"
    print(summary)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    if a.out_md:
        Path(a.out_md).write_text(summary + "\n", encoding="utf-8")
    if res["ok"]:
        return 0
    if a.publish_check and published_check_ok and conclusion == "action_required":
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
