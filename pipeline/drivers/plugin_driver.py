"""Generic plugin release driver (`pipeline/drivers/plugin_driver.py`).

Spec: `spec/plugin-release-driver.md`. Stdlib only; Python 3.9+ compatible.
Replaces duplicated per-repo `scripts/autopilot_release.py` scripts with a single
governance-driven engine enforcing clean worktree preflight, strict-min permission
boundaries, Core-exclusive `tag`/`publish_wait`/`record` stages, local+remote
annotated tag dereferencing, single explicit CLI host paths, and per-host resume state.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from core.config import ConfigError, effective_takeover, load_governance

VERSION_RE = re.compile(
    r"^v?(\d+\.\d+\.\d+(?:-(?:[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?(?:\+(?:[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*))?)$"
)
SHA_RE = re.compile(r"^[0-9a-f]{40}$")
PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")
MARKETPLACE_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
URL_TOKEN_RE = re.compile(r"(https?|ssh|file)://[^\s'\"`<>]+", re.IGNORECASE)
ALLOWED_HOOK_KEYS = frozenset({"impact", "pre_prepare", "post_install_verify"})
FORBIDDEN_HOOK_KEYS = frozenset({"tag", "publish_wait", "record"})
SUPPORTED_HOSTS = ("claude", "codex", "agy")
HOST_VERIFY_VERSION = 3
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


def _sanitize_url(raw: str) -> str:
    try:
        parsed = urlparse(raw)
        scheme = (parsed.scheme or "").lower()
        if scheme == "file":
            return f"file://{parsed.path}"
        host = parsed.hostname or ""
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        if scheme and host:
            return f"{scheme}://{host}{parsed.path}"
    except ValueError:
        pass
    return "<redacted-url>"


def _sanitize_diagnostic(text: Any) -> str:
    s = str(text or "").strip()
    if not s:
        return ""
    return URL_TOKEN_RE.sub(lambda m: _sanitize_url(m.group(0)), s)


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


def _extract_remote_slug(url: str) -> str | None:
    raw = url.strip()
    if not raw:
        return None
    if "://" in raw:
        parsed = urlparse(raw)
        path = (parsed.path or "").strip("/")
    elif ":" in raw:
        path = raw.split(":", 1)[1].strip("/")
    else:
        return None
    if path.endswith(".git"):
        path = path[:-4]
    parts = [p for p in path.split("/") if p]
    if len(parts) >= 2:
        return f"{parts[-2]}/{parts[-1]}"
    return None


def _get_origin_url(root: Path) -> str | None:
    proc = subprocess.run(
        ["git", "-C", str(root), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return None
    return (proc.stdout or "").strip() or None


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


def _default_local_tag_resolver(root: Path, tag: str) -> str | None:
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


def _default_remote_tag_resolver(root: Path, tag: str) -> tuple[bool, str | None]:
    """Return `(has_origin, remote_commit_sha)` using `git ls-remote`."""
    if not _get_origin_url(root):
        return False, None
    proc = subprocess.run(
        ["git", "-C", str(root), "ls-remote", "--tags", "origin", f"refs/tags/{tag}", f"refs/tags/{tag}^{{}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        return True, None
    direct_sha = None
    deref_sha = None
    for line in (proc.stdout or "").splitlines():
        parts = line.strip().split()
        if len(parts) != 2 or not SHA_RE.fullmatch(parts[0]):
            continue
        sha, ref = parts
        if ref == f"refs/tags/{tag}^{{}}":
            deref_sha = sha
        elif ref == f"refs/tags/{tag}":
            direct_sha = sha
    return True, deref_sha or direct_sha


def _default_push_tag(root: Path, tag: str, target_sha: str) -> tuple[bool, str]:
    local_commit = _default_local_tag_resolver(root, tag)
    if local_commit is not None and local_commit != target_sha:
        return False, f"本地 tag {tag} 已存在但指向 {local_commit}，与目标 {target_sha} 不一致"
    if local_commit is None:
        created = subprocess.run(
            ["git", "-C", str(root), "tag", "-a", tag, "-m", f"release {tag}", target_sha],
            capture_output=True,
            text=True,
            check=False,
        )
        if created.returncode != 0:
            return False, (created.stderr or created.stdout or "git tag failed").strip()
    if not _get_origin_url(root):
        return True, "no-origin-skipped"
    pushed = subprocess.run(
        ["git", "-C", str(root), "push", "origin", f"refs/tags/{tag}"],
        capture_output=True,
        text=True,
        check=False,
    )
    return pushed.returncode == 0, (pushed.stderr or pushed.stdout or "").strip()


def _default_wait_release(
    root: Path,
    tag: str,
    wait_sec: int,
    *,
    view_fn: Callable[[Path, str], tuple[bool, str]] | None = None,
    sleep_fn: Callable[[float], Any] = time.sleep,
) -> tuple[bool, str]:
    def _gh_view(r: Path, t: str) -> tuple[bool, str]:
        proc = subprocess.run(
            ["gh", "release", "view", t],
            cwd=str(r),
            capture_output=True,
            text=True,
            check=False,
        )
        return proc.returncode == 0, (proc.stderr or proc.stdout or "").strip()

    check = view_fn or _gh_view
    deadline = time.monotonic() + max(0, int(wait_sec))
    last_detail = ""
    while True:
        ok, detail = check(root, tag)
        if ok:
            return True, detail or "ready"
        last_detail = detail
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        sleep_fn(min(10.0, remaining))
    return False, last_detail or f"release {tag} not ready within {wait_sec}s"


def _validate_marketplace_name(name: Any, *, source: str = "marketplace") -> str:
    if not isinstance(name, str):
        raise ReleaseDriverError(f"{source} 的 marketplace 名称必须为字符串")
    val = name.strip()
    if not val or val in (".", "..") or not MARKETPLACE_NAME_RE.fullmatch(val):
        raise ReleaseDriverError(f"{source} 的 marketplace 名称非法（仅允许单路径段字母数字及 . _ -）")
    return val


def _read_marketplace_name(root: Path, release_cfg: dict[str, Any]) -> str:
    rel = str(release_cfg.get("marketplace") or "").strip()
    if not rel:
        raise ReleaseDriverError("release.marketplace 未配置，无法确定插件市场名称")
    resolved_root = root.resolve()
    cand = (resolved_root / rel).resolve()
    try:
        cand.relative_to(resolved_root)
    except ValueError as exc:
        raise ReleaseDriverError(f"release.marketplace 越出仓库根目录：{cand}") from exc
    if not cand.is_file():
        raise ReleaseDriverError(f"release.marketplace 文件不存在：{cand}")
    try:
        data = json.loads(cand.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseDriverError(f"无法解析 release.marketplace ({cand})：{exc}") from exc
    if not isinstance(data, dict):
        raise ReleaseDriverError(f"release.marketplace 必须是 JSON 对象：{cand}")
    return _validate_marketplace_name(data.get("name"), source="release.marketplace")


def _resolve_codex_marketplace_name(
    explicit: Any,
    root: Path,
    release_cfg: dict[str, Any],
) -> str:
    if explicit is not None:
        return _validate_marketplace_name(explicit, source="--codex-marketplace")
    env_raw = os.environ.get("AUTOPILOT_CODEX_MARKETPLACE")
    if env_raw is not None and env_raw.strip():
        return _validate_marketplace_name(env_raw, source="AUTOPILOT_CODEX_MARKETPLACE")
    cfg_val = release_cfg.get("codex_marketplace")
    if cfg_val is not None:
        return _validate_marketplace_name(cfg_val, source="release.codex_marketplace")
    return _read_marketplace_name(root, release_cfg)


def _query_claude_marketplace_exists(
    cli_bin: str,
    mkt_name: str,
    root: Path,
    env: dict[str, str],
    run_fn: Callable[[Any, Path, dict[str, str]], Any],
) -> None:
    proc = run_fn([cli_bin, "plugin", "marketplace", "list", "--json"], root, env)
    if proc.returncode != 0:
        detail = _sanitize_diagnostic(getattr(proc, "stderr", "") or getattr(proc, "stdout", ""))
        raise ReleaseDriverError(f"claude plugin marketplace list 失败（exit={proc.returncode}）：{detail[:200]}")
    try:
        entries = json.loads(getattr(proc, "stdout", "[]") or "[]")
    except json.JSONDecodeError as exc:
        raise ReleaseDriverError(f"claude plugin marketplace list 输出不可解析：{exc}") from exc
    if not isinstance(entries, list) or not any(
        isinstance(e, dict) and e.get("name") == mkt_name for e in entries
    ):
        raise ReleaseDriverError(f"Claude CLI 本机未注册 marketplace：{mkt_name}")


def _query_codex_marketplace_source_type(
    cli_bin: str,
    mkt_name: str,
    root: Path,
    env: dict[str, str],
    run_fn: Callable[[Any, Path, dict[str, str]], Any],
) -> str:
    proc = run_fn([cli_bin, "plugin", "marketplace", "list", "--json"], root, env)
    if proc.returncode != 0:
        detail = _sanitize_diagnostic(getattr(proc, "stderr", "") or getattr(proc, "stdout", ""))
        raise ReleaseDriverError(f"codex plugin marketplace list 失败（exit={proc.returncode}）：{detail[:200]}")
    try:
        data = json.loads(getattr(proc, "stdout", "{}") or "{}")
    except json.JSONDecodeError as exc:
        raise ReleaseDriverError(f"codex plugin marketplace list 输出不可解析：{exc}") from exc
    entries = data.get("marketplaces") if isinstance(data, dict) else None
    entry = next(
        (e for e in (entries if isinstance(entries, list) else []) if isinstance(e, dict) and e.get("name") == mkt_name),
        None,
    )
    if entry is None:
        raise ReleaseDriverError(f"Codex CLI 本机未注册 marketplace：{mkt_name}")
    src_obj = entry.get("marketplaceSource")
    src_type = str(src_obj.get("sourceType") or "").strip().lower() if isinstance(src_obj, dict) else ""
    if src_type not in ("local", "git"):
        raise ReleaseDriverError(f"Codex CLI marketplace（{mkt_name}）sourceType 无效或不受支持：{src_type!r}")
    return src_type


def _validate_agy_source_manifest(
    root: Path,
    release_cfg: dict[str, Any],
    expected_version: str,
) -> tuple[str, Path]:
    plugin_name = str(release_cfg.get("pluginName") or root.name).strip()
    if not PLUGIN_NAME_RE.fullmatch(plugin_name):
        raise ReleaseDriverError(f"非法的插件名：{plugin_name!r}")
    resolved_root = root.resolve()
    plugin_dir_cfg = str(release_cfg.get("pluginDir") or "").strip()
    plugin_dir = (resolved_root / plugin_dir_cfg).resolve() if plugin_dir_cfg else (resolved_root / "plugins" / plugin_name).resolve()
    try:
        plugin_dir.relative_to(resolved_root)
    except ValueError as exc:
        raise ReleaseDriverError(f"AGY 插件目录越出仓库根目录：{plugin_dir}") from exc
    manifest_path = plugin_dir / ".antigravity-plugin" / "plugin.json"
    if not manifest_path.is_file():
        raise ReleaseDriverError(f"AGY 插件清单缺失：{manifest_path}")
    try:
        mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReleaseDriverError(f"AGY 源清单不可解析：{exc}") from exc
    if not isinstance(mdata, dict):
        raise ReleaseDriverError(f"AGY 源清单必须是 JSON 对象：{manifest_path}")
    if mdata.get("name") != plugin_name:
        raise ReleaseDriverError(
            f"AGY 源清单插件名 {mdata.get('name')!r} 与 pluginName ({plugin_name!r}) 不一致"
        )
    if str(mdata.get("version") or "") != expected_version:
        raise ReleaseDriverError(
            f"AGY 源清单版本 {mdata.get('version')!r} != {expected_version}"
        )
    return plugin_name, plugin_dir


def _validate_hosts_preflight(
    root: Path,
    release_cfg: dict[str, Any],
    expected_version: str,
    codex_mkt_name: str,
    *,
    need_claude: bool,
    need_codex: bool,
    need_agy: bool,
    check_agy_manifest: bool = True,
    which_fn: Callable[[str], str | None] | None = None,
    run_fn: Callable[[Any, Path, dict[str, str]], Any] | None = None,
) -> None:
    which = which_fn or shutil.which
    exec_fn = run_fn or _default_runner
    env = dict(os.environ)
    if need_claude:
        claude_bin = which("claude")
        if not claude_bin:
            raise ReleaseDriverError("未找到 claude CLI，无法执行 Claude 插件安装或核验")
        claude_mkt = _read_marketplace_name(root, release_cfg)
        _query_claude_marketplace_exists(claude_bin, claude_mkt, root, env, exec_fn)
    if need_codex:
        codex_bin = which("codex")
        if not codex_bin:
            raise ReleaseDriverError("未找到 codex CLI，无法执行 Codex 插件安装或核验")
        _query_codex_marketplace_source_type(codex_bin, codex_mkt_name, root, env, exec_fn)
    if need_agy:
        if not which("agy"):
            raise ReleaseDriverError("未找到 agy CLI，无法执行 AGY 插件安装或核验")
        if check_agy_manifest:
            _validate_agy_source_manifest(root, release_cfg, expected_version)


def _default_host_installer(host: str, **kwargs: Any) -> dict[str, Any]:
    """Single explicit CLI install + verify per host; fail-fast on any mismatch."""
    root = Path(kwargs["repo_dir"]).resolve()
    version = str(kwargs["version"])
    release_cfg = kwargs.get("release_cfg") or {}
    plugin_name = str(release_cfg.get("pluginName") or root.name).strip()
    if not PLUGIN_NAME_RE.fullmatch(plugin_name):
        return {"installed": False, "verified": False, "detail": f"非法的插件名：{plugin_name!r}"}
    plugin_dir_cfg = str(release_cfg.get("pluginDir") or "").strip()
    plugin_dir = (root / plugin_dir_cfg).resolve() if plugin_dir_cfg else (root / "plugins" / plugin_name).resolve()
    which = kwargs.get("which_fn") or shutil.which
    run_fn = kwargs.get("run_fn") or _default_runner
    env = dict(os.environ)

    if host == "claude":
        cli_bin = which("claude")
        if not cli_bin:
            return {"installed": False, "verified": False, "detail": "未找到 claude CLI，无法自动安装或验证 Claude 插件"}
        try:
            mkt_name = _read_marketplace_name(root, release_cfg)
            _query_claude_marketplace_exists(cli_bin, mkt_name, root, env, run_fn)
        except ReleaseDriverError as exc:
            return {"installed": False, "verified": False, "method": "claude-cli", "detail": str(exc)}
        uproc = run_fn([cli_bin, "plugin", "marketplace", "update", mkt_name], root, env)
        if uproc.returncode != 0:
            detail = _sanitize_diagnostic(getattr(uproc, "stderr", "") or getattr(uproc, "stdout", ""))
            return {"installed": False, "verified": False, "method": "claude-cli", "detail": f"claude plugin marketplace update 失败（exit={uproc.returncode}）：{detail[:200]}"}
        pproc = run_fn([cli_bin, "plugin", "update", f"{plugin_name}@{mkt_name}"], root, env)
        if pproc.returncode != 0:
            detail = _sanitize_diagnostic(getattr(pproc, "stderr", "") or getattr(pproc, "stdout", ""))
            return {"installed": False, "verified": False, "method": "claude-cli", "detail": f"claude plugin update 失败（exit={pproc.returncode}）：{detail[:200]}"}
        lproc = run_fn([cli_bin, "plugin", "list", "--json"], root, env)
        if lproc.returncode != 0:
            detail = _sanitize_diagnostic(getattr(lproc, "stderr", "") or getattr(lproc, "stdout", ""))
            return {"installed": True, "verified": False, "method": "claude-cli", "detail": f"claude plugin list 失败（exit={lproc.returncode}）：{detail[:200]}"}
        try:
            entries = json.loads(getattr(lproc, "stdout", "[]") or "[]")
        except json.JSONDecodeError:
            return {"installed": True, "verified": False, "method": "claude-cli", "detail": "claude plugin list --json 输出不可解析"}
        expected_id = f"{plugin_name}@{mkt_name}"
        entry = next(
            (e for e in (entries if isinstance(entries, list) else []) if isinstance(e, dict) and e.get("id") == expected_id),
            None,
        )
        matched = bool(entry and str(entry.get("version") or "") == version and entry.get("enabled") is True)
        return {
            "installed": bool(entry),
            "verified": matched,
            "method": "claude-cli",
            "detail": (
                f"installed_version={entry.get('version')} enabled={entry.get('enabled')}"
                if entry else f"未在 claude plugin list 中找到 {expected_id}"
            ),
        }

    if host == "codex":
        cli_bin = which("codex")
        if not cli_bin:
            return {"installed": False, "verified": False, "detail": "未找到 codex CLI，无法自动安装或验证 Codex 插件"}
        try:
            mkt_name = _resolve_codex_marketplace_name(kwargs.get("codex_marketplace"), root, release_cfg)
            src_type = _query_codex_marketplace_source_type(cli_bin, mkt_name, root, env, run_fn)
        except ReleaseDriverError as exc:
            return {"installed": False, "verified": False, "method": "codex-cli", "detail": str(exc)}
        if src_type == "git":
            uproc = run_fn([cli_bin, "plugin", "marketplace", "upgrade", mkt_name], root, env)
            if uproc.returncode != 0:
                detail = _sanitize_diagnostic(getattr(uproc, "stderr", "") or getattr(uproc, "stdout", ""))
                return {"installed": False, "verified": False, "method": "codex-cli", "detail": f"codex plugin marketplace upgrade 失败（exit={uproc.returncode}）：{detail[:200]}"}
        aproc = run_fn([cli_bin, "plugin", "add", f"{plugin_name}@{mkt_name}", "--json"], root, env)
        if aproc.returncode != 0:
            detail = _sanitize_diagnostic(getattr(aproc, "stderr", "") or getattr(aproc, "stdout", ""))
            return {"installed": False, "verified": False, "method": "codex-cli", "detail": f"codex plugin add 失败（exit={aproc.returncode}）：{detail[:200]}"}
        lproc = run_fn([cli_bin, "plugin", "list", "--marketplace", mkt_name, "--json"], root, env)
        if lproc.returncode != 0:
            detail = _sanitize_diagnostic(getattr(lproc, "stderr", "") or getattr(lproc, "stdout", ""))
            return {"installed": True, "verified": False, "method": "codex-cli", "detail": f"codex plugin list 失败（exit={lproc.returncode}）：{detail[:200]}"}
        try:
            ldata = json.loads(getattr(lproc, "stdout", "{}") or "{}")
        except json.JSONDecodeError:
            return {"installed": True, "verified": False, "method": "codex-cli", "detail": "codex plugin list --json 输出不可解析"}
        installed_items = ldata.get("installed") if isinstance(ldata, dict) else None
        expected_id = f"{plugin_name}@{mkt_name}"
        entry = next(
            (
                it for it in (installed_items if isinstance(installed_items, list) else [])
                if isinstance(it, dict) and it.get("pluginId") == expected_id
            ),
            None,
        )
        matched = bool(
            entry
            and entry.get("marketplaceName") == mkt_name
            and entry.get("name") == plugin_name
            and str(entry.get("version") or "") == version
            and entry.get("installed") is True
            and entry.get("enabled") is True
        )
        return {
            "installed": bool(entry and entry.get("installed") is True),
            "verified": matched,
            "method": "codex-cli",
            "detail": (
                f"installed_version={entry.get('version')} enabled={entry.get('enabled')}"
                if entry else f"未在 codex plugin list 中找到 {expected_id}"
            ),
        }

    if host == "agy":
        cli_bin = which("agy")
        if not cli_bin:
            return {"installed": False, "verified": False, "detail": "未找到 agy CLI，无法自动安装或验证 AGY 插件"}
        try:
            plugin_name, plugin_dir = _validate_agy_source_manifest(root, release_cfg, version)
        except ReleaseDriverError as exc:
            return {"installed": False, "verified": False, "detail": str(exc)}
        vproc = run_fn([cli_bin, "plugin", "validate", "--json", str(plugin_dir)], root, env)
        if vproc.returncode != 0:
            detail = _sanitize_diagnostic(getattr(vproc, "stderr", "") or getattr(vproc, "stdout", ""))
            return {"installed": False, "verified": False, "method": "agy-cli", "detail": detail[:200]}
        iproc = run_fn([cli_bin, "plugin", "install", str(plugin_dir)], root, env)
        if iproc.returncode != 0:
            detail = _sanitize_diagnostic(getattr(iproc, "stderr", "") or getattr(iproc, "stdout", ""))
            return {"installed": False, "verified": False, "method": "agy-cli", "detail": detail[:200]}
        lproc = run_fn([cli_bin, "plugin", "list", "--json"], root, env)
        if lproc.returncode != 0:
            detail = _sanitize_diagnostic(getattr(lproc, "stderr", "") or getattr(lproc, "stdout", ""))
            return {"installed": True, "verified": False, "method": "agy-cli", "detail": detail[:200]}
        try:
            items = json.loads(getattr(lproc, "stdout", "[]") or "[]")
        except json.JSONDecodeError:
            return {"installed": True, "verified": False, "method": "agy-cli", "detail": "agy plugin list --json 输出不可解析"}
        entry = next(
            (it for it in (items if isinstance(items, list) else []) if isinstance(it, dict) and it.get("name") == plugin_name),
            None,
        )
        matched = bool(entry and str(entry.get("version") or "") == version and entry.get("enabled") is True)
        return {
            "installed": bool(entry),
            "verified": matched,
            "method": "agy-cli",
            "detail": (
                f"installed_version={entry.get('version')} enabled={entry.get('enabled')} path={entry.get('path', '')}"
                if entry else f"未在 agy plugin list 中找到 {plugin_name}"
            ),
        }

    return {"installed": False, "verified": False, "detail": f"未知宿主：{host}"}


def _default_notifier(title: str, message: str) -> None:
    if sys_platform_darwin():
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


def sys_platform_darwin() -> bool:
    import sys as _sys
    return _sys.platform == "darwin"


def _verify_confirm_file(
    confirm_file: str | Path | None,
    root: Path,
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
    confirmed_by = str(data.get("confirmed_by") or "").strip()
    confirmed_at = _parse_iso(data.get("confirmed_at"))

    if not confirmed_by or confirmed_at is None:
        raise ReleaseDriverError("授权凭证缺少有效的 confirmed_by 或 confirmed_at ISO 时间戳")
    if cf_repo != repo_slug or cf_ver != clean_version or cf_sha != target_sha:
        raise ReleaseDriverError(
            f"授权凭证与当前目标不匹配：期望 ({repo_slug}, {clean_version}, {target_sha})，"
            f"实际 ({cf_repo}, {cf_ver}, {cf_sha})"
        )
    origin_url = _get_origin_url(root)
    if origin_url:
        origin_slug = _extract_remote_slug(origin_url)
        if origin_slug and origin_slug.casefold() != repo_slug.casefold():
            raise ReleaseDriverError(
                f"授权凭证仓库 {repo_slug} 与本地 git origin 远端 ({_sanitize_diagnostic(origin_slug)}) 不匹配"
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
    codex_marketplace: Any = None,
    runner: Callable[[Any, Path, dict[str, str]], Any] | None = None,
    push_tag: Callable[[Path, str, str], tuple[bool, str]] | None = None,
    wait_release: Callable[[Path, str, int], tuple[bool, str]] | None = None,
    host_installer: Callable[..., dict[str, Any]] | None = None,
    notifier: Callable[[str, str], Any] | None = None,
    tag_resolver: Callable[[Path, str], str | None] | None = None,
    remote_tag_resolver: Callable[[Path, str], tuple[bool, str | None]] | None = None,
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

    release_cfg = gov.get("release") or {}
    if release_cfg.get("mode") != "solo" or release_cfg.get("driver", "plugin") != "plugin":
        raise ReleaseDriverError(
            f"当前仓库 release 配置（mode={release_cfg.get('mode')!r}, driver={release_cfg.get('driver')!r}）不适用 plugin 发版驱动"
        )

    takeover = effective_takeover(root)
    release_mode = str(takeover.get("release") or "human")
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

    # Preflight 2: strict-min permission boundaries & confirm-file
    if release_mode == "human":
        raise ReleaseDriverError("有效 takeover.release=human 仅允许人工发版，禁止自动执行")
    if release_mode == "auto-confirm":
        _verify_confirm_file(confirm_file, root, slug, clean, target)

    state_path = _state_file_path(state_dir, slug, clean)
    is_new_state = True
    if resume and state_path.is_file():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        if state.get("target") != target or state.get("version") != clean:
            raise ReleaseDriverError("resume 状态文件中的目标 SHA/版本与当前不一致，拒绝续跑")
        is_new_state = False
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

    expected_verifier = "default" if host_installer is None else "custom"
    codex_mkt_name: str | None = None
    if release_mode != "prepare" and host_installer is None:
        codex_mkt_name = _resolve_codex_marketplace_name(codex_marketplace, root, release_cfg)

    def _host_done(host_name: str) -> bool:
        prev = state["hosts"].get(host_name) or {}
        if not (
            resume
            and prev.get("installed")
            and prev.get("verified")
            and prev.get("verify_version") == HOST_VERIFY_VERSION
            and prev.get("verifier") == expected_verifier
        ):
            return False
        if host_name == "codex" and expected_verifier == "default":
            return prev.get("marketplace_name") == codex_mkt_name
        return True

    if release_mode != "prepare" and host_installer is None:
        assert codex_mkt_name is not None
        _validate_hosts_preflight(
            root,
            release_cfg,
            clean,
            codex_mkt_name,
            need_claude=not _host_done("claude"),
            need_codex=not _host_done("codex"),
            need_agy=not _host_done("agy"),
            check_agy_manifest=not bool(hooks.get("pre_prepare")),
            run_fn=runner,
        )

    if is_new_state:
        _save_state(state_path, state)

    run_fn = runner or _default_runner
    push_fn = push_tag or _default_push_tag
    wait_fn = wait_release or _default_wait_release
    install_fn = host_installer or _default_host_installer
    notify_fn = notifier or _default_notifier
    resolve_local_fn = tag_resolver or _default_local_tag_resolver
    resolve_remote_fn = remote_tag_resolver or _default_remote_tag_resolver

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
            detail = _sanitize_diagnostic(getattr(proc, "stderr", "") or getattr(proc, "stdout", ""))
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
            "returncode": 1,
            "reason": "prepare-mode-refuses-tag-push",
            "detail": "有效 takeover.release=prepare 仅执行到准备阶段，拒绝推送 tag。",
            "state_file": str(state_path),
        }

    if hooks.get("pre_prepare") and release_mode != "prepare" and host_installer is None and not _host_done("agy"):
        _validate_agy_source_manifest(root, release_cfg, clean)

    # Core-exclusive stage: tag (reconcile local and remote separately before marking published)
    if not (resume and state["stages"].get("tag")):
        local_commit = resolve_local_fn(root, tag)
        if local_commit is not None and local_commit != target:
            raise ReleaseDriverError(
                f"本地 tag {tag} 已存在但解引用 commit {local_commit} 与目标 {target} 不一致"
            )
        has_origin, remote_commit = resolve_remote_fn(root, tag)
        if has_origin:
            if remote_commit is not None:
                if remote_commit != target:
                    raise ReleaseDriverError(
                        f"远端 tag {tag} 已存在但解引用 commit {remote_commit} 与目标 {target} 不一致"
                    )
                already_published = True
            else:
                already_published = False
        else:
            already_published = local_commit == target

        if not already_published:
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
                    "detail": _sanitize_diagnostic(push_detail)[:400],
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
                "detail": _sanitize_diagnostic(wait_detail)[:400],
                "state_file": str(state_path),
            }
        state["stages"]["publish_wait"] = True
        _save_state(state_path, state)
    completed.append("publish_wait")

    # Core-exclusive per-host install + verify with resume
    for host in SUPPORTED_HOSTS:
        if _host_done(host):
            completed.append(f"install:{host}")
            continue
        state["hosts"][host] = {"installed": False, "verified": False}
        state["stages"].pop("post_install_verify", None)
        state["stages"].pop("record", None)
        state["recorded"] = False
        _save_state(state_path, state)
        install_kwargs: dict[str, Any] = {
            "repo_dir": root,
            "repo": slug,
            "version": clean,
            "tag": tag,
            "release_cfg": release_cfg,
            "codex_marketplace": codex_mkt_name if codex_mkt_name is not None else codex_marketplace,
        }
        if host_installer is None:
            install_kwargs["run_fn"] = run_fn
        res = install_fn(host, **install_kwargs)
        entry_state = dict(res)
        if "detail" in entry_state:
            entry_state["detail"] = _sanitize_diagnostic(entry_state.get("detail"))[:400]
        if entry_state.get("installed") and entry_state.get("verified"):
            entry_state["verify_version"] = HOST_VERIFY_VERSION
            entry_state["verifier"] = expected_verifier
            if host == "codex" and expected_verifier == "default" and codex_mkt_name is not None:
                entry_state["marketplace_name"] = codex_mkt_name
        state["hosts"][host] = entry_state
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
                "detail": _sanitize_diagnostic(res.get("detail") or f"{host} 安装或验证失败")[:400],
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
