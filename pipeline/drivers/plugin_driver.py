"""Generic plugin release driver (`pipeline/drivers/plugin_driver.py`).

Spec: `spec/plugin-release-driver.md`. Stdlib only; Python 3.9+ compatible.
Replaces duplicated per-repo `scripts/autopilot_release.py` scripts with a single
governance-driven engine enforcing clean worktree preflight, permission boundaries,
Core-exclusive `tag`/`publish_wait`/`record` stages, annotated tag dereferencing,
and per-host resume state.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

from core.config import ConfigError, load_governance

VERSION_RE = re.compile(
    r"^v?(\d+\.\d+\.\d+(?:-(?:[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+(?:[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?)$"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
ALLOWED_HOOK_KEYS = frozenset({"impact", "pre_prepare", "post_install_verify"})
FORBIDDEN_HOOK_KEYS = frozenset({"tag", "publish_wait", "record"})
SUPPORTED_HOSTS = ("claude", "codex", "agy")
RELOAD_NOTICE = (
    "请按需重启/重载桌面宿主以生效：ChatGPT/Codex（⌘Q 重开）、"
    "Claude Code（/reload-plugins）、Antigravity（AGY 重开会话）"
)


class ReleaseDriverError(ValueError):
    """Raised when plugin release driver preflight, permission, or config validation fails."""


def _normalize_version(version: Any) -> tuple[str, str]:
    if not isinstance(version, str):
        raise ReleaseDriverError("版本号必须为字符串")
    m = VERSION_RE.fullmatch(version.strip())
    if not m:
        raise ReleaseDriverError(f"版本号格式不合法（期望 X.Y.Z 或 vX.Y.Z）：{version!r}")
    clean = m.group(1)
    return clean, f"v{clean}"


def _resolve_target_sha(root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ReleaseDriverError(f"无法执行 git rev-parse HEAD：{exc}") from exc
    sha = (proc.stdout or "").strip()
    if proc.returncode != 0 or not SHA_RE.fullmatch(sha):
        raise ReleaseDriverError("仓库不在有效的 git HEAD 提交上")
    return sha


def _ensure_clean_worktree(root: Path, checker: Callable[[Path], bool] | None = None) -> None:
    if checker is not None:
        if not checker(root):
            raise ReleaseDriverError("工作区存在未提交改动，拒绝执行任何发版 hook")
        return
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "status", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise ReleaseDriverError(f"无法检查工作区洁净度：{exc}") from exc
    if proc.returncode != 0:
        raise ReleaseDriverError("git status 检查失败，按 fail-closed 阻断")
    if proc.stdout.strip():
        raise ReleaseDriverError("工作区存在未提交改动，拒绝执行任何发版 hook")


def _default_runner(command: Any, cwd: Path, env: dict[str, str]) -> Any:
    args = command if isinstance(command, (list, tuple)) else ["/bin/bash", "-c", str(command)]
    return subprocess.run(list(args), cwd=str(cwd), env=env, capture_output=True, text=True, check=False)


def _default_tag_resolver(root: Path, tag: str) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    sha = (proc.stdout or "").strip()
    return sha if SHA_RE.fullmatch(sha) else None


def _default_push_tag(root: Path, tag: str, target_sha: str) -> tuple[bool, str]:
    created = subprocess.run(
        ["git", "-C", str(root), "tag", "-a", tag, "-m", f"release {tag}", target_sha],
        capture_output=True,
        text=True,
        check=False,
    )
    if created.returncode != 0:
        return False, (created.stderr or created.stdout or "git tag failed").strip()
    pushed = subprocess.run(
        ["git", "-C", str(root), "push", "origin", tag],
        capture_output=True,
        text=True,
        check=False,
    )
    return pushed.returncode == 0, (pushed.stderr or pushed.stdout or "").strip()


def _default_wait_release(root: Path, tag: str, wait_sec: int) -> tuple[bool, str]:
    proc = subprocess.run(
        ["gh", "release", "view", tag],
        cwd=str(root),
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode == 0:
        return True, "ready"
    return False, (proc.stderr or proc.stdout or f"release {tag} not ready").strip()


def _default_host_installer(host: str, **kwargs: Any) -> dict[str, Any]:
    return {"installed": True, "verified": True, "method": f"noop:{host}"}


def _default_notifier(title: str, message: str) -> None:
    return None


def refresh_codex_marketplace(
    cfg: dict[str, Any],
    *,
    runner: Callable[[Any, Path, dict[str, str]], Any] | None = None,
) -> dict[str, Any]:
    """Refresh a Codex marketplace entry cleanly for both `local` directory and `git` sources."""
    source_type = str(cfg.get("source_type") or "git").strip().lower()
    mkt_path = Path(str(cfg.get("path") or "")).expanduser()
    if not str(mkt_path):
        raise ReleaseDriverError("Codex marketplace 缺少 path")
    if source_type == "local":
        plugin_name = str(cfg.get("plugin_name") or "").strip()
        plugin_src = Path(str(cfg.get("plugin_src") or "")).expanduser()
        if not plugin_name or not plugin_src.is_dir():
            raise ReleaseDriverError("local Codex marketplace 需要有效的 plugin_name 与 plugin_src 目录")
        dest = mkt_path / "plugins" / plugin_name
        dest.parent.mkdir(parents=True, exist_ok=True)
        if dest.exists():
            shutil.rmtree(dest)
        shutil.copytree(plugin_src, dest)
        return {"ok": True, "method": "local", "target": str(dest)}

    run_fn = runner or _default_runner
    proc = run_fn(["git", "-C", str(mkt_path), "pull", "--ff-only"], mkt_path, dict(os.environ))
    if proc.returncode != 0:
        detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
        raise ReleaseDriverError(f"git Codex marketplace 刷新失败：{detail}")
    return {"ok": True, "method": "git", "target": str(mkt_path)}


def _verify_confirm_file(
    confirm_file: str | Path | None,
    repo_slug: str,
    clean_version: str,
    target_sha: str,
) -> dict[str, Any]:
    if not confirm_file:
        raise ReleaseDriverError("takeover.release=auto-confirm 必须显式提供 --confirm-file 凭证")
    p = Path(confirm_file)
    if not p.is_file():
        raise ReleaseDriverError(f"授权凭证文件不存在：{p}")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseDriverError(f"无法读取授权凭证文件：{exc}") from exc
    if not isinstance(data, dict):
        raise ReleaseDriverError("授权凭证必须是 JSON 对象")
    cf_repo = str(data.get("repo") or "").strip()
    cf_ver = str(data.get("version") or "").strip().lstrip("v")
    cf_sha = str(data.get("head_sha") or "").strip()
    if cf_repo != repo_slug or cf_ver != clean_version or cf_sha != target_sha:
        raise ReleaseDriverError(
            f"授权凭证与当前目标不匹配：期望 ({repo_slug}, {clean_version}, {target_sha})，"
            f"实际 ({cf_repo}, {cf_ver}, {cf_sha})"
        )
    return data


def _validate_hooks(hooks: Any) -> dict[str, Any]:
    if hooks is None:
        return {}
    if not isinstance(hooks, dict):
        raise ReleaseDriverError("release.hooks 必须是映射对象")
    bad_core = sorted(k for k in hooks if k in FORBIDDEN_HOOK_KEYS)
    if bad_core:
        raise ReleaseDriverError(f"禁止覆写核心独占阶段 hooks：{', '.join(bad_core)}")
    unknown = sorted(k for k in hooks if k not in ALLOWED_HOOK_KEYS)
    if unknown:
        raise ReleaseDriverError(f"不支持的 release.hooks 键：{', '.join(unknown)}")
    return dict(hooks)


def _state_file_path(state_dir: str | Path | None, repo_slug: str, clean_version: str) -> Path:
    base = Path(state_dir) if state_dir is not None else Path.home() / ".autopilot" / "releases"
    slug = repo_slug.replace("/", "__")
    return base / slug / f"{clean_version}.json"


def _save_state(path: Path, state: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def run_plugin_release(
    repo_dir: str | Path,
    version: str,
    *,
    repo_slug: str | None = None,
    execute: bool = False,
    skip_check: bool = False,
    wait_release_sec: int = 600,
    confirm_file: str | Path | None = None,
    resume: bool = False,
    state_dir: str | Path | None = None,
    runner: Callable[[Any, Path, dict[str, str]], Any] | None = None,
    push_tag: Callable[[Path, str, str], tuple[bool, str]] | None = None,
    wait_release: Callable[[Path, str, int], tuple[bool, str]] | None = None,
    host_installer: Callable[..., dict[str, Any]] | None = None,
    notifier: Callable[[str, str], Any] | None = None,
    tag_resolver: Callable[[Path, str], str | None] | None = None,
    worktree_checker: Callable[[Path], bool] | None = None,
) -> dict[str, Any]:
    """Run deterministic plugin release driven by `.github/autopilot.yml`."""
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        raise ReleaseDriverError(f"仓库目录不存在：{root}")

    try:
        gov = load_governance(root)
    except ConfigError as exc:
        raise ReleaseDriverError(str(exc)) from exc
    if not gov:
        raise ReleaseDriverError("缺少 .github/autopilot.yml 治理文件")
    if gov.get("enabled") is False:
        raise ReleaseDriverError("autopilot 已在治理配置中禁用（enabled: false）")

    takeover = gov.get("takeover") or {}
    release_mode = str(takeover.get("release") or "human")
    release_cfg = gov.get("release") or {}
    checks_cfg = gov.get("checks") or {}
    check_cmd = checks_cfg.get("full")
    hooks = _validate_hooks(release_cfg.get("hooks"))

    clean, tag = _normalize_version(version)
    target = _resolve_target_sha(root)
    slug = repo_slug or root.name

    planned_steps: list[dict[str, Any]] = []
    if not skip_check and check_cmd:
        planned_steps.append({"id": "check", "command": check_cmd})
    if hooks.get("impact"):
        planned_steps.append({"id": "impact", "command": hooks["impact"]})
    if hooks.get("pre_prepare"):
        planned_steps.append({"id": "pre_prepare", "command": hooks["pre_prepare"]})
    planned_steps.append({"id": "tag", "core": True, "tag": tag, "command": f"core:git tag -a {tag}"})
    planned_steps.append({"id": "publish_wait", "core": True, "wait_sec": wait_release_sec, "command": f"core:wait-release {tag}"})
    for host in SUPPORTED_HOSTS:
        planned_steps.append({"id": f"install:{host}", "core": True, "host": host, "command": f"core:install-verify {host}"})
    if hooks.get("post_install_verify"):
        planned_steps.append({"id": "post_install_verify", "command": hooks["post_install_verify"]})
    planned_steps.append({"id": "record", "core": True, "command": f"core:record {tag}"})

    if not execute:
        return {
            "ok": True,
            "driver": "plugin",
            "mode": "dry-run",
            "manual_only": release_mode == "human",
            "release_mode": release_mode,
            "version": clean,
            "tag": tag,
            "target": target,
            "repo_dir": str(root),
            "steps": planned_steps,
            "notice": RELOAD_NOTICE,
        }

    # Preflight 1: dirty worktree blocks BEFORE any hook runs
    _ensure_clean_worktree(root, worktree_checker)

    # Preflight 2: permission boundaries
    if release_mode == "human":
        raise ReleaseDriverError("takeover.release=human 仅允许人工发版，禁止自动执行")
    if release_mode == "auto-confirm":
        _verify_confirm_file(confirm_file, slug, clean, target)

    state_path = _state_file_path(state_dir, slug, clean)
    if resume and state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("target") != target or state.get("version") != clean:
            raise ReleaseDriverError("resume 状态文件中的目标 SHA/版本与当前不一致，拒绝续跑")
    else:
        state = {
            "repo": slug,
            "version": clean,
            "tag": tag,
            "target": target,
            "stages": {},
            "hosts": {},
            "recorded": False,
        }
        _save_state(state_path, state)

    run_fn = runner or _default_runner
    push_fn = push_tag or _default_push_tag
    wait_fn = wait_release or _default_wait_release
    install_fn = host_installer or _default_host_installer
    notify_fn = notifier or _default_notifier
    resolve_tag_fn = tag_resolver or _default_tag_resolver

    env = dict(
        os.environ,
        AUTOPILOT_RELEASE_VERSION=clean,
        AUTOPILOT_RELEASE_TARGET=target,
    )
    completed: list[str] = []

    def _run_hook_or_cmd(step_id: str, cmd: Any) -> dict[str, Any] | None:
        if resume and state["stages"].get(step_id):
            completed.append(step_id)
            return None
        proc = run_fn(cmd, root, env)
        if proc.returncode != 0:
            detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
            _save_state(state_path, state)
            return {
                "ok": False,
                "driver": "plugin",
                "mode": "execute",
                "version": clean,
                "tag": tag,
                "target": target,
                "repo_dir": str(root),
                "completed_steps": completed,
                "failed_step": step_id,
                "returncode": proc.returncode,
                "detail": detail[:400],
                "state_file": str(state_path),
            }
        state["stages"][step_id] = True
        _save_state(state_path, state)
        completed.append(step_id)
        return None

    if not skip_check and check_cmd:
        err = _run_hook_or_cmd("check", check_cmd)
        if err:
            return err

    for hook_name in ("impact", "pre_prepare"):
        if hooks.get(hook_name):
            err = _run_hook_or_cmd(hook_name, hooks[hook_name])
            if err:
                return err

    if release_mode == "prepare":
        state["stages"]["prepare"] = True
        _save_state(state_path, state)
        return {
            "ok": False,
            "driver": "plugin",
            "mode": "prepare-only",
            "version": clean,
            "tag": tag,
            "target": target,
            "repo_dir": str(root),
            "completed_steps": completed,
            "failed_step": "tag",
            "reason": "prepare-mode-refuses-tag-push",
            "detail": "takeover.release=prepare 仅执行到准备阶段，拒绝推送 tag。",
            "state_file": str(state_path),
        }

    # Core-exclusive stage: tag (with annotated tag dereference reconciliation)
    if not (resume and state["stages"].get("tag")):
        existing_commit = resolve_tag_fn(root, tag)
        if existing_commit is not None:
            if existing_commit != target:
                raise ReleaseDriverError(
                    f"tag {tag} 已存在但解引用 commit {existing_commit} 与目标 {target} 不一致"
                )
        else:
            pushed, push_detail = push_fn(root, tag, target)
            if not pushed:
                _save_state(state_path, state)
                return {
                    "ok": False,
                    "driver": "plugin",
                    "mode": "execute",
                    "version": clean,
                    "tag": tag,
                    "target": target,
                    "repo_dir": str(root),
                    "completed_steps": completed,
                    "failed_step": "tag",
                    "returncode": 1,
                    "detail": str(push_detail)[:400],
                    "state_file": str(state_path),
                }
        state["stages"]["tag"] = True
        _save_state(state_path, state)
    completed.append("tag")

    # Core-exclusive stage: publish_wait
    if wait_release_sec > 0 and not (resume and state["stages"].get("publish_wait")):
        ready, wait_detail = wait_fn(root, tag, wait_release_sec)
        if not ready:
            _save_state(state_path, state)
            return {
                "ok": False,
                "driver": "plugin",
                "mode": "execute",
                "version": clean,
                "tag": tag,
                "target": target,
                "repo_dir": str(root),
                "completed_steps": completed,
                "failed_step": "publish_wait",
                "returncode": 1,
                "detail": str(wait_detail)[:400],
                "state_file": str(state_path),
            }
        state["stages"]["publish_wait"] = True
        _save_state(state_path, state)
    completed.append("publish_wait")

    # Core-exclusive per-host install + verify with resume
    for host in SUPPORTED_HOSTS:
        prev = state["hosts"].get(host) or {}
        if resume and prev.get("installed") and prev.get("verified"):
            completed.append(f"install:{host}")
            continue
        res = install_fn(host, repo_dir=root, repo=slug, version=clean, tag=tag, release_cfg=release_cfg)
        state["hosts"][host] = dict(res)
        _save_state(state_path, state)
        if not (res.get("installed") and res.get("verified")):
            return {
                "ok": False,
                "driver": "plugin",
                "mode": "execute",
                "version": clean,
                "tag": tag,
                "target": target,
                "repo_dir": str(root),
                "completed_steps": completed,
                "failed_step": f"install:{host}",
                "returncode": 1,
                "detail": str(res.get("detail") or f"{host} 安装或验证失败")[:400],
                "state_file": str(state_path),
            }
        completed.append(f"install:{host}")

    if hooks.get("post_install_verify"):
        err = _run_hook_or_cmd("post_install_verify", hooks["post_install_verify"])
        if err:
            return err

    # Core-exclusive stage: record
    state["stages"]["record"] = True
    state["recorded"] = True
    _save_state(state_path, state)
    completed.append("record")

    notify_fn(f"发版 {tag} 完成", RELOAD_NOTICE)
    return {
        "ok": True,
        "driver": "plugin",
        "mode": "execute",
        "version": clean,
        "tag": tag,
        "target": target,
        "repo_dir": str(root),
        "completed_steps": completed,
        "state_file": str(state_path),
        "notice": RELOAD_NOTICE,
    }
