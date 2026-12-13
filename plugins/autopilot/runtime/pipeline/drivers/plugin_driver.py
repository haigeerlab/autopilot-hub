"""Generic plugin release driver (`pipeline/drivers/plugin_driver.py`).

Spec: `spec/plugin-release-driver.md`. Stdlib only; Python 3.9+ compatible.
Replaces duplicated per-repo `scripts/autopilot_release.py` scripts with a single
governance-driven engine enforcing clean worktree preflight, strict-min permission
boundaries, Core-exclusive `tag`/`publish_wait`/`record` stages, local+remote
annotated tag dereferencing, and per-host resume state.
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
ALLOWED_HOOK_KEYS = frozenset({"impact", "pre_prepare", "post_install_verify"})
FORBIDDEN_HOOK_KEYS = frozenset({"tag", "publish_wait", "record"})
SUPPORTED_HOSTS = ("claude", "codex", "agy")
HOST_VERIFY_VERSION = 2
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


PLUGIN_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]*$")


def refresh_codex_marketplace(
    cfg: dict[str, Any],
    *,
    runner: Callable[[Any, Path, dict[str, str]], Any] | None = None,
) -> dict[str, Any]:
    """Refresh a Codex marketplace entry atomically for `local` directory or `git` sources."""
    source_type = str(cfg.get("source_type") or "git").strip().lower()
    raw_path = str(cfg.get("path") or "").strip()
    if not raw_path:
        raise ReleaseDriverError("Codex marketplace 缺少 path")
    mkt_path = Path(raw_path).expanduser().resolve()
    if not mkt_path.is_dir():
        raise ReleaseDriverError(f"Codex marketplace 路径不是有效目录：{mkt_path}")

    if source_type == "local":
        plugin_name = str(cfg.get("plugin_name") or "").strip()
        if not PLUGIN_NAME_RE.fullmatch(plugin_name):
            raise ReleaseDriverError(f"非法的插件名称（禁止路径穿越）：{plugin_name!r}")
        raw_src = str(cfg.get("plugin_src") or "").strip()
        if not raw_src:
            raise ReleaseDriverError("local Codex marketplace 缺少 plugin_src")
        plugin_src = Path(raw_src).expanduser().resolve()
        if not plugin_src.is_dir():
            raise ReleaseDriverError(f"local Codex marketplace plugin_src 不是目录：{plugin_src}")

        plugins_root = (mkt_path / "plugins").resolve()
        dest = (plugins_root / plugin_name).resolve()
        try:
            dest.relative_to(plugins_root)
        except ValueError as exc:
            raise ReleaseDriverError(f"目标路径越出 marketplace plugins 目录：{dest}") from exc
        if plugin_src == dest or plugin_src in dest.parents or dest in plugin_src.parents:
            raise ReleaseDriverError(f"禁止源目录与目标目录重叠：{plugin_src} vs {dest}")

        plugins_root.mkdir(parents=True, exist_ok=True)
        staging = plugins_root / f".staging-{plugin_name}-{os.getpid()}"
        backup = plugins_root / f".backup-{plugin_name}-{os.getpid()}"
        for d in (staging, backup):
            if d.exists():
                shutil.rmtree(d)
        try:
            shutil.copytree(plugin_src, staging)
            if dest.exists():
                os.replace(dest, backup)
            os.replace(staging, dest)
        except Exception as exc:
            if backup.exists() and not dest.exists():
                try:
                    os.replace(backup, dest)
                except OSError:
                    pass
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise ReleaseDriverError(f"local Codex marketplace 原子更新失败：{exc}") from exc
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        return {"ok": True, "method": "local", "target": str(dest)}

    if not (mkt_path / ".git").exists():
        raise ReleaseDriverError(f"git Codex marketplace 缺少 .git 目录：{mkt_path}")
    run_fn = runner or _default_runner
    proc = run_fn(["git", "-C", str(mkt_path), "pull", "--ff-only"], mkt_path, dict(os.environ))
    if proc.returncode != 0:
        detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
        raise ReleaseDriverError(f"git Codex marketplace 刷新失败：{detail}")
    return {"ok": True, "method": "git", "target": str(mkt_path)}


def _validate_codex_marketplace_preflight(mkt_cfg: Any, expected_version: str) -> None:
    if not isinstance(mkt_cfg, dict) or not str(mkt_cfg.get("path") or "").strip():
        raise ReleaseDriverError("默认 Codex 安装路径缺少有效 marketplace 配置（请传 --codex-marketplace 或设置 AUTOPILOT_CODEX_MARKETPLACE）")
    mkt_path = Path(str(mkt_cfg["path"])).expanduser().resolve()
    if not mkt_path.is_dir():
        raise ReleaseDriverError(f"Codex marketplace 路径不存在或不是目录：{mkt_path}")
    src_type = str(mkt_cfg.get("source_type") or "git").strip().lower()
    if src_type == "local":
        plugin_name = str(mkt_cfg.get("plugin_name") or "").strip()
        if not PLUGIN_NAME_RE.fullmatch(plugin_name):
            raise ReleaseDriverError(f"Codex marketplace 插件名非法：{plugin_name!r}")
        src = Path(str(mkt_cfg.get("plugin_src") or "")).expanduser().resolve()
        if not src.is_dir():
            raise ReleaseDriverError(f"Codex 本地插件源目录不存在：{src}")
        c_manifest = src / ".codex-plugin" / "plugin.json"
        if not c_manifest.is_file():
            raise ReleaseDriverError(f"Codex 本地插件源缺少 .codex-plugin/plugin.json：{c_manifest}")
    elif src_type == "git":
        if not (mkt_path / ".git").exists():
            raise ReleaseDriverError(f"git Codex marketplace 缺少 .git 目录：{mkt_path}")
    else:
        raise ReleaseDriverError(f"未知的 Codex marketplace source_type：{src_type!r}")


def _resolve_codex_marketplace(
    explicit: Any,
    root: Path,
    release_cfg: dict[str, Any],
) -> dict[str, Any] | None:
    raw = explicit
    if not raw:
        env_raw = os.environ.get("AUTOPILOT_CODEX_MARKETPLACE", "").strip()
        if env_raw:
            try:
                raw = json.loads(env_raw) if env_raw.startswith("{") else env_raw
            except json.JSONDecodeError:
                raw = env_raw
    if not raw:
        cfg_file = Path.home() / ".autopilot" / "config.json"
        if cfg_file.is_file():
            try:
                cfg_data = json.loads(cfg_file.read_text(encoding="utf-8"))
                if isinstance(cfg_data, dict):
                    raw = cfg_data.get("codex_marketplace")
            except (OSError, json.JSONDecodeError):
                raw = None
    if isinstance(raw, (str, Path)):
        p = Path(str(raw)).expanduser()
        source_type = "git" if (p / ".git").exists() else "local"
        plugin_name = str(release_cfg.get("pluginName") or root.name)
        plugin_src = str(root / str(release_cfg.get("pluginDir") or f"plugins/{plugin_name}"))
        return {
            "source_type": source_type,
            "path": str(p),
            "plugin_name": plugin_name,
            "plugin_src": plugin_src,
        }
    if isinstance(raw, dict):
        out = dict(raw)
        if not out.get("plugin_name"):
            out["plugin_name"] = str(release_cfg.get("pluginName") or root.name)
        if not out.get("plugin_src"):
            out["plugin_src"] = str(root / str(release_cfg.get("pluginDir") or f"plugins/{out['plugin_name']}"))
        return out
    return None


def _default_host_installer(host: str, **kwargs: Any) -> dict[str, Any]:
    """Verify/install plugin in the target host CLI fail-closed; never fabricates success."""
    root = Path(kwargs["repo_dir"])
    version = str(kwargs["version"])
    release_cfg = kwargs.get("release_cfg") or {}
    plugin_name = str(release_cfg.get("pluginName") or root.name)
    plugin_dir = root / str(release_cfg.get("pluginDir") or f"plugins/{plugin_name}")
    which = kwargs.get("which_fn") or shutil.which
    run_fn = kwargs.get("run_fn") or _default_runner
    env = dict(os.environ)

    if host == "claude":
        cli_bin = which("claude")
        if not cli_bin:
            return {"installed": False, "verified": False, "detail": "未找到 claude CLI，无法自动安装或验证 Claude 插件"}
        proc = run_fn([cli_bin, "plugin", "update", plugin_name], root, env)
        if proc.returncode != 0:
            detail = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "").strip()
            return {"installed": False, "verified": False, "detail": f"claude plugin update 失败：{detail}"}
        vproc = run_fn([cli_bin, "plugin", "list", "--json"], root, env)
        if vproc.returncode != 0:
            return {"installed": True, "verified": False, "detail": "claude plugin list --json 验证失败"}
        try:
            items = json.loads(getattr(vproc, "stdout", "[]") or "[]")
        except json.JSONDecodeError:
            return {"installed": True, "verified": False, "detail": "claude plugin list --json 输出不可解析"}
        matched = any(
            isinstance(it, dict) and str(it.get("name") or "").split("@")[0] == plugin_name and it.get("version") == version
            for it in (items if isinstance(items, list) else [])
        )
        return {
            "installed": True,
            "verified": matched,
            "method": "claude-cli",
            "detail": f"version={version} verified={matched}",
        }

    if host == "codex":
        mkt_cfg = kwargs.get("codex_marketplace") or release_cfg.get("codex_marketplace")
        if isinstance(mkt_cfg, dict) and mkt_cfg.get("path"):
            refresh_res = refresh_codex_marketplace(mkt_cfg, runner=run_fn)
            target_dir = Path(refresh_res["target"])
            if refresh_res["method"] == "git":
                target_dir = target_dir / "plugins" / str(mkt_cfg.get("plugin_name") or plugin_name)
            target_manifest = target_dir / ".codex-plugin" / "plugin.json"
            if not target_manifest.is_file():
                return {"installed": False, "verified": False, "detail": f"Codex 插件清单缺失：{target_manifest}"}
            data = json.loads(target_manifest.read_text(encoding="utf-8"))
            if data.get("version") != version:
                return {"installed": True, "verified": False, "method": refresh_res["method"], "detail": f"Codex 市场版本 {data.get('version')} != {version}"}
            codex_installed_dir = Path(kwargs.get("codex_plugins_dir") or (Path.home() / ".codex" / "plugins"))
            matched_manifests: list[Path] = []
            flat_manifest = codex_installed_dir / plugin_name / ".codex-plugin" / "plugin.json"
            if flat_manifest.is_file():
                matched_manifests.append(flat_manifest)
            elif codex_installed_dir.is_dir():
                for cand in sorted(codex_installed_dir.rglob("plugin.json")):
                    if cand.parent.name != ".codex-plugin":
                        continue
                    try:
                        cdata = json.loads(cand.read_text(encoding="utf-8"))
                    except (OSError, json.JSONDecodeError):
                        continue
                    if isinstance(cdata, dict) and cdata.get("name") == plugin_name:
                        matched_manifests.append(cand)
            if not matched_manifests:
                return {"installed": False, "verified": False, "method": refresh_res["method"], "detail": f"Codex 已安装目录缺少 {plugin_name} 清单：{codex_installed_dir}"}
            versions_found = []
            for mf in matched_manifests:
                idata = json.loads(mf.read_text(encoding="utf-8"))
                versions_found.append(str(idata.get("version") or ""))
            if version not in versions_found:
                return {"installed": True, "verified": False, "method": refresh_res["method"], "detail": f"Codex 已安装版本 {versions_found} 不含 {version}"}
            return {"installed": True, "verified": True, "method": refresh_res["method"], "detail": f"version={version}"}
        return {"installed": False, "verified": False, "detail": "未配置 Codex marketplace 刷新目标"}

    if host == "agy":
        cli_bin = which("agy")
        if not cli_bin:
            return {"installed": False, "verified": False, "detail": "未找到 agy CLI，无法自动安装或验证 AGY 插件"}
        manifest_path = plugin_dir / ".antigravity-plugin" / "plugin.json"
        if not manifest_path.is_file():
            return {"installed": False, "verified": False, "detail": f"AGY 插件清单缺失：{manifest_path}"}
        mdata = json.loads(manifest_path.read_text(encoding="utf-8"))
        if mdata.get("version") != version:
            return {"installed": False, "verified": False, "detail": f"AGY 源清单版本 {mdata.get('version')} != {version}"}
        vproc = run_fn([cli_bin, "plugin", "validate", "--json", str(plugin_dir)], root, env)
        if vproc.returncode != 0:
            return {"installed": False, "verified": False, "method": "agy-cli", "detail": (getattr(vproc, "stderr", "") or getattr(vproc, "stdout", "") or "").strip()[:200]}
        iproc = run_fn([cli_bin, "plugin", "install", str(plugin_dir)], root, env)
        if iproc.returncode != 0:
            return {"installed": False, "verified": False, "method": "agy-cli", "detail": (getattr(iproc, "stderr", "") or getattr(iproc, "stdout", "") or "").strip()[:200]}
        lproc = run_fn([cli_bin, "plugin", "list", "--json"], root, env)
        if lproc.returncode != 0:
            return {"installed": True, "verified": False, "method": "agy-cli", "detail": (getattr(lproc, "stderr", "") or getattr(lproc, "stdout", "") or "").strip()[:200]}
        try:
            items = json.loads(getattr(lproc, "stdout", "[]") or "[]")
        except json.JSONDecodeError:
            return {"installed": True, "verified": False, "method": "agy-cli", "detail": "agy plugin list --json 输出不可解析"}
        entry = next(
            (it for it in (items if isinstance(items, list) else []) if isinstance(it, dict) and it.get("name") == plugin_name),
            None,
        )
        if not entry or entry.get("version") != version:
            return {
                "installed": bool(entry),
                "verified": False,
                "method": "agy-cli",
                "detail": f"agy plugin list version={entry.get('version') if entry else None} != {version}",
            }
        return {
            "installed": True,
            "verified": True,
            "method": "agy-cli",
            "detail": f"installed_version={entry.get('version')} path={entry.get('path', '')}",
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
                f"授权凭证仓库 {repo_slug} 与本地 git origin 远端 ({origin_slug}) 不匹配"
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

    # Preflight 2: strict-min permission boundaries
    if release_mode == "human":
        raise ReleaseDriverError("有效 takeover.release=human 仅允许人工发版，禁止自动执行")
    resolved_codex_mkt = _resolve_codex_marketplace(codex_marketplace, root, release_cfg)
    if release_mode == "auto-confirm":
        _verify_confirm_file(confirm_file, root, slug, clean, target)
        if host_installer is None:
            _validate_codex_marketplace_preflight(resolved_codex_mkt, clean)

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
            "returncode": 1,
            "reason": "prepare-mode-refuses-tag-push",
            "detail": "有效 takeover.release=prepare 仅执行到准备阶段，拒绝推送 tag。",
            "state_file": str(state_path),
        }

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
        if resume and prev.get("installed") and prev.get("verified") and prev.get("verify_version") == HOST_VERIFY_VERSION:
            completed.append(f"install:{host}")
            continue
        res = install_fn(
            host,
            repo_dir=root,
            repo=slug,
            version=clean,
            tag=tag,
            release_cfg=release_cfg,
            codex_marketplace=resolved_codex_mkt,
        )
        entry_state = dict(res)
        if entry_state.get("installed") and entry_state.get("verified"):
            entry_state["verify_version"] = HOST_VERIFY_VERSION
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
