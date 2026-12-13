"""Deterministic single-user one-shot release runner (`solo-release`)."""
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from checkup import yamlsub

VERSION_RE = re.compile(
    r"^v?(\d+\.\d+\.\d+(?:-(?:[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+(?:[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?)$"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
CORE_ENTRIES = ("release_prepare", "release_publish", "install_local", "verify_install", "release_record")
RELOAD_NOTICE = (
    "请按需重启/重载桌面宿主以生效：ChatGPT/Codex（⌘Q 重开）、"
    "Claude Code（/reload-plugins）、Antigravity（AGY 重开会话）"
)


class SoloReleaseError(ValueError):
    """Raised when solo-release inputs or repository interface entries are invalid."""


def normalize_version(version):
    """Validate semantic version `X.Y.Z` (with optional `v` prefix) and return `(clean, tag)`."""
    if not isinstance(version, str):
        raise SoloReleaseError("版本号必须为字符串")
    match = VERSION_RE.fullmatch(version.strip())
    if not match:
        raise SoloReleaseError(f"版本号格式不合法（期望 X.Y.Z 或 vX.Y.Z）：{version!r}")
    clean = match.group(1)
    return clean, f"v{clean}"


def _resolve_target_sha(root):
    """Resolve current HEAD 40-char commit SHA for `AUTOPILOT_RELEASE_TARGET`."""
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        raise SoloReleaseError(f"无法读取 Git HEAD：{error}") from error
    sha = (proc.stdout or "").strip().lower()
    if proc.returncode != 0 or not SHA_RE.fullmatch(sha):
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise SoloReleaseError(f"无法解析目标仓库提交 SHA（需为含提交的 Git 仓库）：{detail}")
    return sha


def load_steps(repo_dir, *, skip_check=False):
    """Load required release step commands from `.github/autopr/interface.yml`."""
    iface_path = Path(repo_dir) / ".github" / "autopr" / "interface.yml"
    if not iface_path.is_file():
        raise SoloReleaseError(f"缺少发版契约文件：{iface_path}")
    try:
        config = yamlsub.load(str(iface_path))
    except (OSError, ValueError) as error:
        raise SoloReleaseError(f"无法解析 {iface_path}：{error}") from error
    entries = config.get("entries") if isinstance(config, dict) else None
    if not isinstance(entries, dict):
        raise SoloReleaseError("interface.yml 缺少 entries 段")
    names = CORE_ENTRIES if skip_check else ("check",) + CORE_ENTRIES
    steps, missing = [], []
    for name in names:
        item = entries.get(name)
        cmd = item.get("run") if isinstance(item, dict) else None
        if not isinstance(cmd, str) or not cmd.strip():
            missing.append(name)
        else:
            steps.append({"id": name, "command": cmd.strip()})
    if missing:
        raise SoloReleaseError("interface.yml 缺少必需入口：" + "、".join(missing))
    return steps


def _restore_default_signals():
    """Restore default SIGHUP disposition so non-interactive runner signal tests work cleanly."""
    if hasattr(signal, "SIGHUP"):
        signal.signal(signal.SIGHUP, signal.SIG_DFL)


def _has_origin_remote(root):
    origin = subprocess.run(
        ["git", "-C", str(root), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        stdin=subprocess.DEVNULL,
    )
    return origin.returncode == 0 and bool(origin.stdout.strip())


def _default_runner(cmd, cwd, env):
    kwargs = {"preexec_fn": _restore_default_signals} if os.name == "posix" else {}
    try:
        return subprocess.run(
            ["/bin/sh", "-c", cmd],
            cwd=str(cwd),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            **kwargs,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return SimpleNamespace(returncode=1, stdout="", stderr=str(error))


def _default_push_tag(root, tag, *, refspec=None):
    """Push `refs/tags/<tag>` (or pinned `oid:refs/tags/<tag>`) to `origin` when configured."""
    try:
        if not _has_origin_remote(root):
            return True, "no-origin-skipped"
        target_ref = refspec or f"refs/tags/{tag}"
        proc = subprocess.run(
            ["git", "-C", str(root), "push", "origin", target_ref],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)
    if proc.returncode != 0:
        return False, (proc.stderr or proc.stdout or f"推送 tag {tag} 失败").strip()
    return True, "tag-pushed"


def _default_wait_release(root, tag, timeout_sec):
    """Poll `gh release view <tag>` when origin is configured; skip cleanly if no origin remote."""
    try:
        if not _has_origin_remote(root):
            return True, "no-origin-skipped"
        deadline = time.monotonic() + max(0, timeout_sec)
        while True:
            view = subprocess.run(
                ["gh", "release", "view", tag],
                cwd=str(root),
                capture_output=True,
                text=True,
                stdin=subprocess.DEVNULL,
            )
            if view.returncode == 0:
                return True, "release-visible"
            if time.monotonic() >= deadline:
                return False, (view.stderr or view.stdout or f"等待 {tag} Release 超时").strip()
            time.sleep(min(5.0, max(0.2, deadline - time.monotonic())))
    except (OSError, subprocess.SubprocessError) as error:
        return False, str(error)


def _default_notifier(title, message):
    if sys.platform != "darwin":
        return
    try:
        script = "on run argv\ndisplay notification (item 2 of argv) with title (item 1 of argv)\nend run"
        subprocess.run(
            ["osascript", "-e", script, str(title), str(message)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def run_solo(
    repo_dir,
    version,
    *,
    repo_slug=None,
    execute=False,
    skip_check=False,
    wait_release_sec=600,
    confirm_file=None,
    resume=False,
    state_dir=None,
    codex_marketplace=None,
    runner=None,
    push_tag=None,
    wait_release=None,
    notifier=None,
):
    """Preview (`execute=False`) or execute the deterministic single-user release chain."""
    root = Path(repo_dir).resolve()
    if not root.is_dir():
        raise SoloReleaseError(f"仓库目录不存在：{root}")
    confirmed_target = None
    from core.config import ConfigError, GOVERNANCE_FILES, effective_takeover, load_governance
    if any((root / rel).exists() for rel in GOVERNANCE_FILES.values()):
        from pipeline.drivers.plugin_driver import (
            ReleaseDriverError,
            _verify_confirm_file,
            run_plugin_release,
        )
        try:
            gov = load_governance(root)
        except ConfigError as exc:
            raise SoloReleaseError(str(exc)) from exc
        if not isinstance(gov, dict) or gov.get("enabled") is False:
            raise SoloReleaseError("autopilot 已在治理配置中禁用（enabled: false）")
        rel_cfg = gov.get("release") or {}
        if rel_cfg.get("mode") == "none":
            raise SoloReleaseError("release.mode=none 已关闭 solo-release 自动发版链")
        if rel_cfg.get("mode") == "solo" and rel_cfg.get("driver", "plugin") == "plugin":
            push_adapter = (lambda _r, tag, _sha: push_tag(_r, tag)) if push_tag else None
            try:
                return run_plugin_release(
                    root,
                    version,
                    repo_slug=repo_slug,
                    execute=execute,
                    skip_check=skip_check,
                    wait_release_sec=wait_release_sec,
                    confirm_file=confirm_file,
                    resume=resume,
                    state_dir=state_dir,
                    codex_marketplace=codex_marketplace,
                    runner=runner,
                    push_tag=push_adapter,
                    wait_release=wait_release,
                    notifier=notifier,
                )
            except ReleaseDriverError as exc:
                raise SoloReleaseError(str(exc)) from exc
        # Legacy/custom fallback under governance YAML: still enforce effective strict-min permission
        takeover = effective_takeover(root)
        rel_perm = takeover.get("release", "human")
        if execute:
            if rel_perm in ("human", "prepare"):
                raise SoloReleaseError(f"有效 takeover.release={rel_perm} 禁止在兼容路径执行完整发版")
            if rel_perm == "auto-confirm":
                clean_ver, _ = normalize_version(version)
                confirmed_target = _resolve_target_sha(root)
                try:
                    _verify_confirm_file(confirm_file, root, repo_slug or root.name, clean_ver, confirmed_target)
                except ReleaseDriverError as exc:
                    raise SoloReleaseError(str(exc)) from exc
    clean, tag = normalize_version(version)
    steps = load_steps(root, skip_check=skip_check)
    target = _resolve_target_sha(root)
    if confirmed_target is not None and target != confirmed_target:
        raise SoloReleaseError(f"检出 HEAD（{target}）已偏离授权凭证绑定的目标提交（{confirmed_target}）")
    if not execute:
        return {
            "ok": True,
            "mode": "dry-run",
            "version": clean,
            "tag": tag,
            "target": target,
            "repo_dir": str(root),
            "steps": steps,
            "notice": RELOAD_NOTICE,
        }

    run_fn = runner or _default_runner
    push_fn = push_tag or _default_push_tag
    wait_fn = wait_release or _default_wait_release
    notify_fn = notifier or _default_notifier
    env = dict(
        os.environ,
        AUTOPILOT_RELEASE_VERSION=clean,
        AUTOPILOT_RELEASE_TARGET=target,
    )
    completed = []

    for step in steps:
        proc = run_fn(step["command"], root, env)
        if proc.returncode != 0:
            detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
            return {
                "ok": False,
                "mode": "execute",
                "version": clean,
                "tag": tag,
                "target": target,
                "repo_dir": str(root),
                "completed_steps": completed,
                "failed_step": step["id"],
                "returncode": proc.returncode,
                "detail": detail[:400],
            }
        completed.append(step["id"])
        if step["id"] == "release_publish":
            tag_oid = None
            tag_chk = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "-q", "--verify", f"refs/tags/{tag}^{{commit}}"],
                capture_output=True,
                text=True,
                check=False,
            )
            if confirmed_target is not None:
                deref = (tag_chk.stdout or "").strip() if tag_chk.returncode == 0 else ""
                oid_proc = subprocess.run(
                    ["git", "-C", str(root), "rev-parse", "-q", "--verify", f"refs/tags/{tag}"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                tag_oid = (oid_proc.stdout or "").strip() if oid_proc.returncode == 0 else ""
                if not (SHA_RE.fullmatch(deref) and deref == confirmed_target and SHA_RE.fullmatch(tag_oid)):
                    return {
                        "ok": False,
                        "mode": "execute",
                        "version": clean,
                        "tag": tag,
                        "target": target,
                        "repo_dir": str(root),
                        "completed_steps": completed,
                        "failed_step": "push_tag",
                        "returncode": 1,
                        "detail": f"tag {tag} 未解析为已确认提交 {confirmed_target}（实际为 {deref or 'unresolvable'}），拒绝推送",
                    }
            elif tag_chk.returncode == 0:
                deref = (tag_chk.stdout or "").strip()
                if SHA_RE.fullmatch(deref) and deref != target:
                    return {
                        "ok": False,
                        "mode": "execute",
                        "version": clean,
                        "tag": tag,
                        "target": target,
                        "repo_dir": str(root),
                        "completed_steps": completed,
                        "failed_step": "push_tag",
                        "returncode": 1,
                        "detail": f"tag {tag} 解引用提交 {deref} 与目标 {target} 不一致，拒绝推送",
                    }
            if tag_oid and push_fn is _default_push_tag:
                pushed, push_detail = _default_push_tag(root, tag, refspec=f"{tag_oid}:refs/tags/{tag}")
            else:
                pushed, push_detail = push_fn(root, tag)
            if not pushed:
                return {
                    "ok": False,
                    "mode": "execute",
                    "version": clean,
                    "tag": tag,
                    "target": target,
                    "repo_dir": str(root),
                    "completed_steps": completed,
                    "failed_step": "push_tag",
                    "returncode": 1,
                    "detail": str(push_detail)[:400],
                }
            completed.append("push_tag")
            if wait_release_sec > 0:
                ready, wait_detail = wait_fn(root, tag, wait_release_sec)
                if not ready:
                    return {
                        "ok": False,
                        "mode": "execute",
                        "version": clean,
                        "tag": tag,
                        "target": target,
                        "repo_dir": str(root),
                        "completed_steps": completed,
                        "failed_step": "wait_release",
                        "returncode": 1,
                        "detail": str(wait_detail)[:400],
                    }

    notify_fn(f"发版 {tag} 完成", RELOAD_NOTICE)
    return {
        "ok": True,
        "mode": "execute",
        "version": clean,
        "tag": tag,
        "target": target,
        "repo_dir": str(root),
        "completed_steps": completed,
        "notice": RELOAD_NOTICE,
    }
