"""Apply hub-owned release caps independently of repository pipeline settings."""
import json
import re
from pathlib import Path

from pipeline.model import LEVELS

DEFAULT = Path(__file__).resolve().parents[1] / "release-limits.json"
V2_SCHEMA = "autopilot.release-limits/v2"
BUILTIN_RELEASE_REPOS = frozenset({
    "haigeerlab/spec-guard-plugin", "haigeerlab/module-crew", "haigeerlab/delegate-plugin",
    "haigeerlab/agent-relay", "haigeerlab/kb-plugin", "haigeerlab/autopilot-sandbox",
})


def load_limits(path=DEFAULT):
    """Return a validated policy, or None to select the conservative cap."""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if (not isinstance(data, dict) or data.get("schema") not in ("autopilot.release-limits/v1", V2_SCHEMA)
            or not isinstance(data.get("pipeline_own"), list)
            or any(not isinstance(repo, str) or not repo.strip() for repo in data["pipeline_own"])
            or not isinstance(data.get("repo_caps"), dict)
            or any(not isinstance(repo, str) or not repo.strip() or cap not in LEVELS
                   for repo, cap in data["repo_caps"].items())
            or not isinstance(data.get("sandbox_repos"), list)
            or any(not isinstance(repo, str) or not repo.strip() for repo in data["sandbox_repos"])):
        return None
    if data["schema"] == V2_SCHEMA:
        repos = data.get("release_repos")
        creators = data.get("release_creator", {})
        verified = data.get("verified_tag_rulesets", {})
        if (not isinstance(repos, list) or not repos
                or any(not isinstance(repo, str) or not repo.strip() for repo in repos)
                or ("authorized_cap" in data and data["authorized_cap"] != "auto-confirm")
                or not isinstance(creators, dict)
                or any(not re.fullmatch(r"[\w.-]+/[\w.-]+", repo) or not isinstance(creator, str)
                       for repo, creator in creators.items())
                or not isinstance(verified, dict)
                or any(not re.fullmatch(r"[\w.-]+/[\w.-]+", repo)
                       or not isinstance(ids, list) or not ids
                       or any(type(rid) is not int or rid <= 0 for rid in ids)
                       for repo, ids in verified.items())):
            return None
    return data


def release_repos(limits):
    """Return casefolded repository names from the v2 policy or built-in pilot list.

    Compare membership with a casefolded repository full name.
    """
    if limits is not None and limits.get("schema") == V2_SCHEMA:
        return frozenset(map(str.casefold, limits["release_repos"]))
    return BUILTIN_RELEASE_REPOS


def verified_tag_rulesets(repo, limits):
    """Return case-insensitively matched verified tag ruleset IDs from v2 limits."""
    if limits is None or limits.get("schema") != V2_SCHEMA:
        return frozenset()
    target = repo.casefold()
    return frozenset(
        rid
        for name, ids in (limits.get("verified_tag_rulesets") or {}).items()
        if name.casefold() == target
        for rid in ids
    )


def effective_level(repo, raw_level, pipeline, limits, *, authorized=False):
    """Apply the validated policy and explain any cap or authorized relaxation."""
    own = limits is not None and repo.casefold() in [name.casefold() for name in limits["pipeline_own"]]
    authorized_cap = (limits.get("authorized_cap")
                      if own and authorized is True and limits.get("schema") == V2_SCHEMA else None)
    if limits is None:
        cap = "prepare"
        reason = "release-limits.json 不存在或读不懂，发布最高到 prepare"
    elif own and authorized_cap is None:
        cap = "prepare"
        reason = "%s 是流水线自用插件，发布最高到 prepare" % repo.split("/")[-1]
    else:
        if authorized_cap is not None:
            cap = authorized_cap
            reason = f"本次发布已授权，按 release-limits.json 的 authorized_cap 放宽流水线自用插件上限到 {cap}"
        else:
            cap = "auto-confirm"
            reason = "模板类别不允许 auto、未声明 rollback: true 或缺少 rollback 开头的步骤，发布最高到 auto-confirm"
            category = pipeline.get("class")
            sandbox = repo.casefold() in [name.casefold() for name in limits["sandbox_repos"]]
            if category == "sandbox" and not sandbox:
                reason = "sandbox 模板只给沙盒仓库，发布最高到 auto-confirm"
            elif ((category == "site" or (category == "sandbox" and sandbox))
                  and pipeline.get("rollback") is True
                  and any(step["id"].startswith("rollback") for step in pipeline["steps"])):
                cap = "auto"
        repo_caps = [value for name, value in limits["repo_caps"].items()
                     if name.casefold() == repo.casefold()]
        if repo_caps:
            repo_cap = min(repo_caps, key=LEVELS.index)
            if LEVELS.index(repo_cap) <= LEVELS.index(cap):
                repo_reason = "%s 的仓库上限为 %s" % (repo, repo_cap)
                reason = repo_reason + "；" + reason if repo_cap == cap else repo_reason
                cap = repo_cap
    if LEVELS.index(raw_level) > LEVELS.index(cap):
        return cap, reason + "（你设的是 %s）" % raw_level
    if authorized_cap is not None and LEVELS.index(raw_level) > LEVELS.index("prepare"):
        return raw_level, reason
    return raw_level, None
