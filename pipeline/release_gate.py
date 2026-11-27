"""Scope and requirement facts for a release at a fixed target commit."""
import re

from admission.gate import current_evidence
from orchestrator.flow import rest_comment


VERSION_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")


def canonical_repo(full_name):
    return full_name.casefold()


def parse_version_tag(tag):
    """Return the numeric version tuple for an exact vMAJOR.MINOR.PATCH tag."""
    match = VERSION_TAG.fullmatch(tag)
    return tuple(map(int, match.groups())) if match else None


def last_release(target, last_released_sha, tags, released):
    """Choose the baseline. Tags are (name, peeled SHA) from strict ancestors or target.

    `released` is this repository's v-less version map. A ready record for the
    exact target tag proves coverage even when the final baseline is missing.
    """
    if last_released_sha:
        return {"sha": last_released_sha, "tag": None, "route": None, "reason": None}

    prior, at_target = None, None
    for tag, sha in tags:
        version = parse_version_tag(tag)
        if version is None:
            continue
        if not sha:
            raise ValueError(f"版本 tag {tag} 缺少解引用提交")
        candidate = (version, tag, sha)
        if sha == target:
            record = released.get(tag[1:]) or {}
            if record.get("target") == target and record.get("ready") is True:
                if at_target is None or version > at_target[0]:
                    at_target = candidate
        elif prior is None or version > prior[0]:
            prior = candidate

    chosen = at_target or prior
    if chosen is None:
        return {"sha": None, "tag": None, "route": "human", "reason": "首次发版，按人批处理"}
    _, tag, sha = chosen
    return {"sha": sha, "tag": tag, "route": None, "reason": None}


def release_order(last_released_sha, target, is_ancestor):
    """Compare the pinned target to the baseline with is_ancestor(older, newer)."""
    if last_released_sha is None:
        return {"status": "continue", "reason": None}
    if target == last_released_sha or is_ancestor(target, last_released_sha):
        return {"status": "covered", "reason": "目标提交已被上次发版覆盖"}
    if is_ancestor(last_released_sha, target):
        return {"status": "continue", "reason": None}
    return {"status": "stop", "reason": "目标提交与上次发版提交分叉，需人工处理"}


def _merged(pr):
    if "merged" in pr:
        return pr["merged"] is True
    return bool(pr.get("merged_at"))


def _pr_fact(pr, read_comments, bot, *, in_scope, in_target):
    number = pr["number"]
    head = (pr.get("head") or {}).get("sha")
    latest = None
    if bot and head:
        comments = sorted(read_comments(number), key=lambda c: c.get("id", 0))
        v2 = [p for p in current_evidence([rest_comment(c) for c in comments], bot, head) if p["_v"] == 2]
        if v2:
            latest = v2[-1]
    module = (latest or {}).get("module")
    if latest is None:
        reason = "没有绑定 PR head 的可信 v2 证据"
    elif not isinstance(module, str) or not module.strip():
        module = None
        reason = "最新可信 v2 证据没有模块"
    else:
        reason = None
    return {"number": number, "head_sha": head, "merge_commit_sha": pr.get("merge_commit_sha"),
            "merged": _merged(pr), "base_ref": (pr.get("base") or {}).get("ref"), "title": pr.get("title"),
            "body": pr.get("body"), "url": pr.get("html_url"), "module": module, "evidence": latest,
            "reason": reason, "in_scope": in_scope, "in_target": in_target}


def collect_scope(commits, read_pulls, read_comments, bot):
    """Attribute commits in last..target using injected REST PR and comment readers.

    Readers return complete iterables and raise on failure. `prs` includes
    every eligible merged PR once, even if it has no module attribution.
    """
    commits = dict.fromkeys(commits)
    prs, unassigned = {}, {}
    for sha in commits:
        associated = []
        for pr in read_pulls(sha):
            if not _merged(pr) or pr.get("merge_commit_sha") not in commits:
                continue
            number = pr["number"]
            if number not in prs:
                prs[number] = _pr_fact(pr, read_comments, bot, in_scope=True, in_target=True)
            associated.append(prs[number])
        if not associated:
            unassigned[sha] = "未归属：没有合并提交在发布范围内的关联 PR"
        elif not any(pr["module"] for pr in associated):
            unassigned[sha] = "未归属：关联 PR 没有可信的 v2 模块归属证据"
    return {"prs": list(prs.values()), "unassigned_commits": unassigned}


def _record_landing(pr, module, read_files):
    verification = pr["evidence"].get("verification")
    if not isinstance(verification, dict) or not verification:
        pr["landing_reason"] = "可信 v2 证据没有合并前验证记录（verification）"
        return
    paths = list(read_files(pr["number"]))
    if not paths:
        pr["landing_reason"] = "PR 没有改动文件"
    elif all(path.startswith(("spec/", "tasks/")) for path in paths):
        pr["landing_reason"] = "PR 只改动 spec/、tasks/ 下的文件"
    else:
        pr["landing_reason"] = None
        module["landing_prs"].append(pr["number"])


def _design_path(module):
    return (module.get("overallDesign") or {}).get("path")


def _module_fact(module):
    return dict(module, scope_prs=[], landing_prs=[], recent_pr=None, reasons=[])


def group_requirements(modules, scope, read_files, *, target, history_prs, is_ancestor, read_comments, bot):
    """Check the groups touched in `scope` against the module map at `target`.

    `history_prs` supplies additional REST PR candidates, including any open
    PRs to show in the checklist. Landing requires a merge in target's
    ancestry. `read_files(number)` yields repository-relative paths.
    Result module records reference PR numbers in `prs`.
    """
    facts = {m["id"]: _module_fact(m) for m in modules}
    prs = {p["number"]: dict(p) for p in scope["prs"]}
    ungrouped, missing, groups = set(), set(), {}
    for pr in prs.values():
        module_id = pr["module"]
        if module_id is None:
            continue
        if module_id not in facts:
            missing.add(module_id)
            facts[module_id] = _module_fact({"id": module_id, "status": None, "responsibility": ""})
            facts[module_id]["reasons"].append("能力图没有该模块")
        module = facts[module_id]
        module["scope_prs"].append(pr["number"])
        path = _design_path(module)
        if path:
            groups.setdefault(path, {"members": [], "blocked_members": []})
        else:
            ungrouped.add(module_id)

    members, other = set(), {}
    for module_id, module in facts.items():
        path = _design_path(module)
        if path in groups:
            members.add(module_id)
            groups[path]["members"].append(module_id)
        if module_id not in missing and module["status"] != "done" and ungrouped - {module_id}:
            other[module_id] = module

    for pr in prs.values():
        if pr["module"] in members:
            _record_landing(pr, facts[pr["module"]], read_files)

    pending = {module_id for module_id in members if not facts[module_id]["landing_prs"]}
    if other or pending:
        seen = set(prs)
        for candidate in history_prs:
            number = candidate["number"]
            if number in seen:
                continue
            seen.add(number)
            sha = candidate.get("merge_commit_sha")
            in_target = bool(_merged(candidate) and sha and (sha == target or is_ancestor(sha, target)))
            if not (in_target or other):
                continue
            pr = _pr_fact(candidate, read_comments, bot, in_scope=False, in_target=in_target)
            module_id = pr["module"]
            if in_target and module_id in pending:
                module = facts[module_id]
                _record_landing(pr, module, read_files)
                prs[number] = pr
                if module["landing_prs"]:
                    pending.remove(module_id)
            elif module_id in other:
                prs[number] = pr
            if not (other or pending):
                break

    for number, pr in prs.items():
        if pr["module"] in other:
            module = other[pr["module"]]
            # PR numbers are increasing in creation order within the repository.
            if module["recent_pr"] is None or number > module["recent_pr"]:
                module["recent_pr"] = number

    for group in groups.values():
        for module_id in group["members"]:
            module = facts[module_id]
            if module["status"] != "done":
                module["reasons"].append("模块在能力图上的状态不是 done")
            if not module["landing_prs"]:
                module["reasons"].append("目标历史中缺少带合并前验证且含实现改动的已合并 PR")
            if module["reasons"]:
                group["blocked_members"].append(module_id)

    blocked = any(group["blocked_members"] for group in groups.values())
    reason = None
    if blocked:
        reason = "需求未做完，这次不发"
    elif other:
        reason = "没有总体方案的发布模块需要确认其余未完成模块是否属于本次需求"
    elif missing:
        reason = "发布范围内有模块未出现在目标提交的能力图上"
    return {"status": "stop" if blocked else "continue", "reason": reason,
            "route": "confirm" if not blocked and (other or missing) else None,
            "modules": facts, "groups": groups, "other_unfinished": list(other.values()), "prs": prs}
