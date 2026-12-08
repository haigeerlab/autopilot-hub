"""Lightweight drive-report generator aggregating spec-guard, watch state, and ledger."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unicodedata


REPO_PATTERN = re.compile(r"[\w.-]+/[\w.-]+")


def safe_slug(name):
    """Validate a single-segment report name without path traversal or control chars."""
    if not isinstance(name, str):
        raise ValueError("非法的报告名称：必须为字符串")
    cleaned = name.strip()
    if not cleaned or cleaned in (".", ".."):
        raise ValueError(f"非法的报告名称：{name!r}")
    if "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ValueError(f"非法的报告名称（不允许路径分隔符或 ..）：{name!r}")
    if any(ord(ch) < 32 or unicodedata.category(ch)[0] == "C" for ch in cleaned):
        raise ValueError(f"非法的报告名称（包含控制字符）：{name!r}")
    return cleaned


def default_report_path(repo, name, *, reports_dir=None):
    """Return the default report file path under ~/.autopilot/reports/<owner>__<repo>/."""
    if not isinstance(repo, str) or not REPO_PATTERN.fullmatch(repo):
        raise ValueError(f"非法的仓库名：{repo!r}")
    slug = safe_slug(name)
    base = Path(reports_dir) if reports_dir is not None else Path.home() / ".autopilot" / "reports"
    return base / repo.casefold().replace("/", "__") / f"{slug}.md"


def load_ledger(ledger_path, repo):
    """Load repo-scoped events from ledger.jsonl, skipping malformed lines."""
    target = repo.casefold()
    events = []
    skipped = 0
    try:
        lines = Path(ledger_path).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return {"events": [], "skippedLines": 0}
    except (OSError, UnicodeError):
        return {"events": [], "skippedLines": 0}

    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        try:
            row = json.loads(stripped)
        except ValueError:
            skipped += 1
            continue
        if not isinstance(row, dict):
            skipped += 1
            continue
        row_repo = row.get("repo")
        if isinstance(row_repo, str) and row_repo.casefold() == target:
            events.append(row)
    return {"events": events, "skippedLines": skipped}


def load_map_view(checkout, map_script):
    """Read spec-guard map_view JSON for a local checkout, or return (None, reason)."""
    if not checkout:
        return None, "未配置本地 checkout"
    checkout_path = Path(checkout).expanduser()
    if not checkout_path.is_dir():
        return None, f"本地 checkout 目录不存在：{checkout}"
    if not (checkout_path / "spec" / "CAPABILITY-MAP.md").is_file():
        return None, "仓库无 spec/CAPABILITY-MAP.md（非 spec-guard 多模块项目）"
    if not map_script or not Path(map_script).is_file():
        return None, "找不到 spec-guard 的 map_view.py"
    try:
        proc = subprocess.run(
            [sys.executable, "-B", str(map_script), "--json", "--project", str(checkout_path)],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, f"运行 map_view.py 失败：{exc}"
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        return None, f"map_view.py 退出非 0：{detail}"
    try:
        data = json.loads(proc.stdout)
    except ValueError as exc:
        return None, f"map_view.py 输出不是合法 JSON：{exc}"
    if not isinstance(data, dict):
        return None, "map_view.py 输出不是 JSON 对象"
    return data, None


def _summarize_prs(snapshot, canonical):
    repairs = snapshot.get("repairs") or {}
    rows = []
    for key, pr in (snapshot.get("prs") or {}).items():
        name, sep, num_str = key.rpartition("#")
        if not sep or name.casefold() != canonical or not isinstance(pr, dict):
            continue
        number = int(num_str) if num_str.isdigit() else num_str
        repair_map = repairs.get(key) or {}
        repair_count = sum(len(commits) for commits in repair_map.values() if isinstance(commits, list))
        rows.append({
            "number": number,
            "state": pr.get("state"),
            "route": pr.get("route"),
            "notify": pr.get("notify"),
            "pause": pr.get("pause"),
            "repairCount": repair_count,
        })
    rows.sort(key=lambda item: (0, item["number"]) if isinstance(item["number"], int) else (1, str(item["number"])))
    return rows


def _summarize_modules(map_view, requested_modules):
    if not isinstance(map_view, dict):
        return [], []
    raw_modules = [m for m in (map_view.get("modules") or []) if isinstance(m, dict) and isinstance(m.get("id"), str)]
    wanted = [m for m in (requested_modules or ()) if isinstance(m, str) and m.strip()]
    missing = []
    if wanted:
        wanted_set = set(wanted)
        found_ids = {m["id"] for m in raw_modules}
        missing = [m for m in wanted if m not in found_ids]
        raw_modules = [m for m in raw_modules if m["id"] in wanted_set]

    modules = []
    for mod in raw_modules:
        takeover = mod.get("takeover") if isinstance(mod.get("takeover"), dict) else {}
        modules.append({
            "id": mod["id"],
            "status": mod.get("status"),
            "step": mod.get("step"),
            "tier": mod.get("tier"),
            "responsibility": mod.get("responsibility"),
            "takeover": {
                "design": takeover.get("design"),
                "merge": takeover.get("merge"),
                "release": takeover.get("release"),
                "releasePreauth": takeover.get("releasePreauth"),
                "preset": takeover.get("preset"),
            },
            "requirementReview": mod.get("requirementReview"),
            "designApproval": mod.get("designApproval"),
            "review": mod.get("review"),
            "reviewApprovedBy": mod.get("reviewApprovedBy"),
            "verification": mod.get("verification"),
            "acceptance": mod.get("acceptance"),
            "skillLog": mod.get("skillLog"),
        })
    return modules, missing


def collect(repo, name, *, state, ledger_path, map_view=None, map_note=None, modules=None):
    """Aggregate local spec-guard, watch-state, and ledger facts for one report."""
    canonical = repo.casefold()
    snapshot = state.read()
    repo_record = (snapshot.get("repos") or {}).get(canonical, {})
    release_state = (snapshot.get("releases") or {}).get(canonical, {})
    released = (snapshot.get("released") or {}).get(canonical, {})
    ledger = load_ledger(ledger_path, repo)
    mod_list, missing_modules = _summarize_modules(map_view, modules)
    return {
        "repo": canonical,
        "name": safe_slug(name),
        "generatedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "overview": {
            "frozen": bool(snapshot.get("frozen")),
            "heartbeat": snapshot.get("heartbeat"),
            "lastReleasedSha": repo_record.get("lastReleasedSha"),
            "narrowed": repo_record.get("narrowed"),
            "mapStage": map_view.get("stage") if isinstance(map_view, dict) else None,
            "activeModule": map_view.get("activeModule") if isinstance(map_view, dict) else None,
            "mapNote": map_note,
            "missingModules": missing_modules,
        },
        "modules": mod_list,
        "prs": _summarize_prs(snapshot, canonical),
        "releaseState": release_state,
        "released": released,
        "ledger": ledger,
    }


def _format_skills(skill_log):
    if not skill_log:
        return "无记录"
    if isinstance(skill_log, list):
        items = []
        for entry in skill_log:
            if isinstance(entry, dict):
                gate = entry.get("gate") or entry.get("phase") or "-"
                skill = entry.get("skill") or entry.get("name") or json.dumps(entry, ensure_ascii=False)
                items.append(f"{gate}:{skill}")
            else:
                items.append(str(entry))
        return "、".join(items) if items else "无记录"
    if isinstance(skill_log, dict):
        items = [f"{k}:{v}" for k, v in skill_log.items()]
        return "、".join(items) if items else "无记录"
    return str(skill_log)


def _format_approvals(mod):
    parts = []
    req = mod.get("requirementReview")
    if isinstance(req, dict) and req.get("status"):
        parts.append(f"需求={req.get('status')}({req.get('by') or '-'})")
    design = mod.get("designApproval")
    if isinstance(design, dict) and design.get("status"):
        parts.append(f"设计={design.get('status')}({design.get('approvedBy') or '-'})")
    review = mod.get("review") or {}
    approved_by = mod.get("reviewApprovedBy") or {}
    for kind in ("spec", "plan"):
        if review.get(kind) and review.get(kind) != "none":
            parts.append(f"{kind}={review.get(kind)}({approved_by.get(kind) or '-'})")
    verification = mod.get("verification")
    if isinstance(verification, dict) and verification.get("verdict"):
        parts.append(f"合并前验证={verification.get('verdict')}")
    return "；".join(parts) if parts else "无"


def render_markdown(data):
    """Render collected drive-report facts as concise Markdown."""
    ov = data["overview"]
    lines = [
        f"# 行车记录：{data['name']}",
        "",
        f"- 仓库：`{data['repo']}`",
        f"- 生成时间：`{data['generatedAt']}`",
        "",
        "## 总览",
        "",
        f"- 全局冻结：`{'是' if ov['frozen'] else '否'}`",
        f"- 最近心跳：`{ov['heartbeat'] or '无'}`",
        f"- 上次发版提交：`{ov['lastReleasedSha'] or '无'}`",
        f"- 仓库收紧：`{(ov['narrowed'] or {}).get('reason') if isinstance(ov['narrowed'], dict) else '无'}`",
    ]
    if ov.get("mapStage") or ov.get("activeModule"):
        lines.append(f"- 当前阶段：`{ov.get('mapStage') or '未知'}`；活跃模块：`{ov.get('activeModule') or '无'}`")
    if ov.get("mapNote"):
        lines.append(f"- 能力图说明：{ov['mapNote']}")
    if ov.get("missingModules"):
        lines.append(f"- 未在能力图找到的筛选模块：{', '.join(ov['missingModules'])}")

    lines.extend(["", "## 模块与关卡", ""])
    if data["modules"]:
        for mod in data["modules"]:
            tk = mod["takeover"]
            takeover_text = (
                f"design={tk.get('design') or '-'}, merge={tk.get('merge') or '-'}, "
                f"release={tk.get('release') or '-'}, preauth={tk.get('releasePreauth')}"
            )
            lines.extend([
                f"### {mod['id']}",
                f"- 状态：`{mod.get('status') or '未知'}`（步骤：`{mod.get('step') or '-'}`，等级：`{mod.get('tier') or 'legacy'}`）",
                f"- 接管档位：{takeover_text}",
                f"- 审批与验证：{_format_approvals(mod)}",
                f"- 使用 Skill：{_format_skills(mod.get('skillLog'))}",
                "",
            ])
    else:
        lines.append("暂无模块数据（未提供或未筛选到模块）。")

    lines.extend(["", "## PR 合并与巡检", ""])
    if data["prs"]:
        for pr in data["prs"]:
            pause = pr.get("pause")
            pause_note = f"，暂停：{(pause or {}).get('reason')}" if isinstance(pause, dict) and pause.get("reason") else ""
            lines.append(
                f"- PR #{pr['number']}：状态 `{pr.get('state') or '未知'}`，路线 `{pr.get('route') or '-'}`，"
                f"修复提交次数 `{pr.get('repairCount', 0)}`{pause_note}"
            )
    else:
        lines.append("暂无 PR 巡检记录。")

    lines.extend(["", "## 发版与台账事件", ""])
    rel_state = data["releaseState"] or {}
    if rel_state:
        lines.append(
            f"- 当前发版槽：`state={rel_state.get('state') or 'idle'}`，"
            f"`version={rel_state.get('version') or '-'}`，`route={rel_state.get('route') or '-'}`，"
            f"`issue={rel_state.get('issue') or '-'}`，`step={rel_state.get('step') or '-'}`"
        )
    else:
        lines.append("- 当前发版槽：无记录")

    released = data["released"] or {}
    if released:
        for ver in sorted(released):
            item = released[ver] or {}
            lines.append(
                f"- 已发布 `v{ver}`：target=`{item.get('target') or '-'}`，"
                f"completed=`{item.get('completed')}`，url={item.get('releaseUrl') or '-'}"
            )
    else:
        lines.append("- 已发布版本：无记录")

    ledger = data["ledger"]
    if ledger["skippedLines"]:
        lines.append(f"- 台账警告：跳过 {ledger['skippedLines']} 行无法解析的记录")
    if ledger["events"]:
        lines.append("- 台账事件：")
        for event in ledger["events"]:
            lines.append(f"  - `{event.get('at') or '-'}` `{event.get('event') or 'unknown'}`")
    else:
        lines.append("- 台账事件：无记录")
    return "\n".join(lines).rstrip() + "\n"


def write_report(path, content):
    """Atomically write report content to `path`."""
    target = Path(path)
    target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=f".{target.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp_name, str(target))
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
