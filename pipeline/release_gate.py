"""Scope, route, version and confirmation for a release at a fixed target."""
import re
import shlex

from admission.gate import current_evidence
from orchestrator.flow import rest_comment
from pipeline.model import LEVELS
from rules import commit_format


VERSION_TAG = re.compile(r"v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)")
AUTO_PLUGIN_TEMPLATES = ("plugin-auto", "plugin-solo")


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

    blocked_modules = [member for group in groups.values() for member in group["blocked_members"]]
    for module_id in sorted(ungrouped - missing):
        module = facts[module_id]
        if module["status"] != "done":
            module["reasons"].append("模块在能力图上的状态不是 done")
            blocked_modules.append(module_id)
    reason = None
    if blocked_modules:
        reason = "需求未做完，这次不发"
    elif other:
        reason = "没有总体方案的发布模块需要确认其余未完成模块是否属于本次需求"
    elif missing:
        reason = "发布范围内有模块未出现在目标提交的能力图上"
    return {"status": "stop" if blocked_modules else "continue", "reason": reason,
            "route": "confirm" if not blocked_modules and (other or missing) else None,
            "modules": facts, "groups": groups, "blocked_modules": blocked_modules,
            "other_unfinished": list(other.values()), "prs": prs}


_PYTHON = re.compile(r"python(?:[0-9]+(?:\.[0-9]+)?)?")
_SHELL_SEPARATORS = {";", "&", "&&", "|", "||"}
_AUTO_RELEASE_LEVELS = LEVELS[LEVELS.index("auto-confirm"):]
_TAG_PREFIX = "refs/tags/"
_ALL_VERSION_REFS = {"refs/tags/v*", "refs/tags/*", "~ALL"}
_GLOB_SPECIAL = re.compile(r"[*?\[\\]")


def _entry_names(command):
    """Recognize the literal entry.py calls used by templates and replacements."""
    if "entry.py" not in command:
        return
    lexer = shlex.shlex(command, posix=True, punctuation_chars=";&|")
    lexer.whitespace_split = True
    words = list(lexer)
    start = 0
    for index, word in enumerate(words):
        if word in _SHELL_SEPARATORS:
            start = index + 1
        elif word.rsplit("/", 1)[-1] == "entry.py":
            python_script = (_PYTHON.fullmatch(words[start].rsplit("/", 1)[-1])
                             and all(arg.startswith("-") and arg not in ("-c", "-m")
                                     for arg in words[start + 1:index]))
            if index == start or python_script:
                yield words[index + 1] if index + 1 < len(words) else ""


def _positive_id(value):
    return type(value) is int and value > 0


def _may_match_version_ref(pattern):
    if pattern == "~ALL":
        return True
    wildcard = _GLOB_SPECIAL.search(pattern)
    if wildcard:
        prefix = pattern[:wildcard.start()]
        version_prefix = _TAG_PREFIX + "v"
        return prefix.startswith(version_prefix) or version_prefix.startswith(prefix)
    return pattern.startswith(_TAG_PREFIX) and parse_version_tag(pattern[len(_TAG_PREFIX):]) is not None


def _tag_ruleset_reasons(rulesets, hub_app_id, owner_id, verified_ruleset_ids=()):
    """Check REST ruleset details, including any overlapping creation restrictions."""
    verified_ids = set(verified_ruleset_ids or ())
    reasons = []
    if not (_positive_id(hub_app_id) and _positive_id(owner_id)):
        reasons.append("缺少可核对的 hub App ID 或仓库所有者 ID")
    allowed = [("Integration", hub_app_id), ("User", owner_id)]
    covered = False
    for ruleset in rulesets or ():
        if not isinstance(ruleset, dict) or not {"target", "enforcement"} <= ruleset.keys():
            reasons.append("tag 规则集详情读不到")
            continue
        if ruleset["target"] != "tag" or ruleset["enforcement"] != "active":
            continue
        name = ruleset.get("name") or ruleset.get("id") or "未命名"
        rules = ruleset.get("rules")
        if not isinstance(rules, list):
            reasons.append(f"tag 规则集「{name}」的规则详情读不到")
            continue
        if not any(rule.get("type") == "creation" for rule in rules):
            continue
        refs = (ruleset.get("conditions") or {}).get("ref_name") or {}
        include, exclude = refs.get("include"), refs.get("exclude")
        if not all(isinstance(patterns, list) and all(isinstance(p, str) for p in patterns)
                   for patterns in (include, exclude)):
            reasons.append(f"tag 规则集「{name}」的 ref_name 条件读不到")
            continue
        if _ALL_VERSION_REFS.intersection(exclude) or not any(
                _may_match_version_ref(pattern) for pattern in include if pattern not in exclude):
            continue
        if _ALL_VERSION_REFS.intersection(include) and not any(map(_may_match_version_ref, exclude)):
            covered = True

        actors = ruleset.get("bypass_actors")
        if actors is None and _positive_id(ruleset.get("id")) and ruleset["id"] in verified_ids:
            continue
        if not isinstance(actors, list):
            reasons.append(f"tag 规则集「{name}」的绕过名单读不到")
            continue
        direct = []
        for actor in actors:
            actor_type, actor_id = actor.get("actor_type"), actor.get("actor_id")
            identity = (actor_type, actor_id)
            if not _positive_id(actor_id) or identity not in allowed:
                reasons.append(f"tag 规则集「{name}」放行了其他身份 {actor_type}({actor_id})")
            elif actor.get("bypass_mode", "always") == "always":
                direct.append(identity)
        for kind, actor_id in allowed:
            if (kind, actor_id) not in direct:
                reasons.append(f"tag 规则集「{name}」未放行 {kind}({actor_id}) 直接创建版本 tag")
    if not covered:
        reasons.append("没有生效的 tag 规则集覆盖 refs/tags/v* 的创建")
    return reasons


def entry_readiness(pipeline, *, replaced, removed, entries, has_release_tag_workflow,
                    release_creator, tag_rulesets, hub_app_id, owner_id, verified_ruleset_ids=()):
    """Use a resolved pipeline and its repository override IDs, before guard insertion.

    `entries` lists usable interface.yml entry names; `tag_rulesets` contains REST
    details (None for a detail that could not be read).
    """
    reasons = []
    if pipeline.get("template") not in AUTO_PLUGIN_TEMPLATES:
        reasons.append("发布流水线必须使用 plugin-auto 或 plugin-solo 模板")
    steps = pipeline["steps"]
    positions = {step["id"]: index for index, step in enumerate(steps)}
    removed = set(removed)
    tag = "tag-and-release"
    for step_id in (tag, "install-local", "verify-install"):
        if step_id in removed:
            reasons.append(f"流水线 remove 了必需步骤 {step_id}")
        elif step_id not in positions:
            reasons.append(f"流水线缺少必需步骤 {step_id}")
    if tag in replaced:
        reasons.append(f"流水线 replace 了模板步骤 {tag}")
    if tag in positions and steps[positions[tag]]["at"] != "release":
        reasons.append(f"{tag} 必须位于 at: release")
    for guard in ("push-tag", "await-release"):
        if guard in positions:
            reasons.append(f"流水线占用了引擎内置步骤 {guard}")
    if tag in positions:
        for step_id in ("install-local", "verify-install", "restart-codex", "reload-claude", "reload-agy", "record"):
            if step_id in positions and positions[step_id] < positions[tag]:
                reasons.append(f"{step_id} 必须排在 {tag} 后的 await-release 之后")
    if ("install-local" in positions and "verify-install" in positions
            and positions["verify-install"] < positions["install-local"]):
        reasons.append("verify-install 必须排在 install-local 之后")

    entries = set(entries)
    missing_entries = {}
    for step in steps:
        if step["by"] != "ai":
            continue
        try:
            for name in _entry_names(step["run"]):
                if name != "impact" and name not in entries:
                    missing_entries.setdefault(name, []).append(step["id"])
        except ValueError:
            reasons.append(f"无法解析步骤 {step['id']} 的命令")
    if "release_publish" not in entries and "release_publish" not in missing_entries:
        missing_entries["release_publish"] = [tag]
    for name, step_ids in missing_entries.items():
        reasons.append(f"{'、'.join(step_ids)}：interface.yml 未登记入口 {name or '（缺少入口名）'}")
    if not has_release_tag_workflow:
        reasons.append("缺少 .github/workflows/release-tag.yml")
    if release_creator == "local":
        reasons.append("release_creator 为 local，本地仍负责创建 Release")
    reasons.extend(_tag_ruleset_reasons(tag_rulesets, hub_app_id, owner_id,
                                        verified_ruleset_ids=verified_ruleset_ids))
    return {"route": "human" if reasons else None, "reasons": reasons}


def next_version(last_version, prs, cli_version=None):
    """Calculate a v-less version from the in-scope merged PRs.

    None means a first release, whose version is supplied by the human tag
    handoff. Other input versions may include the v prefix.
    """
    result = {"status": "continue", "version": None, "major_bump": False,
              "route": None, "reasons": [], "invalid_prs": []}
    if last_version is None:
        return dict(result, route="human", reasons=["首次发版，版本取自人批交接的 tag"])
    baseline = parse_version_tag(last_version if last_version.startswith("v") else "v" + last_version)
    if baseline is None:
        return dict(result, status="stop", reasons=[f"上次版本号 {last_version!r} 无法解析"])

    bump = 0
    for pr in prs:
        title = pr.get("title")
        subject = commit_format.subject(title)
        match = commit_format.SUBJECT.match(subject)
        if not match or commit_format.problem(title):
            result["invalid_prs"].append({"number": pr["number"], "title": title})
            result["reasons"].append(f"PR #{pr['number']} 标题不合 F1，按修订号计：{title!r}")
            continue
        header = match.group().rsplit(": ", 1)[0]
        if header.endswith("!") or re.search(r"BREAKING[ -]CHANGE:", pr.get("body") or ""):
            bump = 2
        elif header.split("(", 1)[0] == "feat":
            bump = max(bump, 1)

    major, minor, patch = baseline
    versions = ((major, minor, patch + 1), (major, minor + 1, 0), (major + 1, 0, 0))
    version = ".".join(map(str, versions[bump]))
    result.update(version=version, major_bump=bump == 2, route="confirm" if result["invalid_prs"] else None)
    if cli_version is not None and cli_version not in (version, "v" + version):
        result["status"] = "stop"
        result["reasons"].append(f"--version {cli_version!r} 与按 PR 算出的版本 {version} 不一致")
    return result


def _decision_reasons(fact, fallback):
    return fact.get("reasons") or [fact.get("reason") or fallback]


def decide_route(modules, *, target, scope_bases, is_ancestor, classify_range, readiness,
                 version, task1=(), unassigned_commits=None, notes=()):
    """Choose a route using Task 1 results and the calculated version.

    `modules` are the involved map records; `task1` contains the baseline and
    requirement-group results. `scope_bases` maps module IDs to start SHAs.
    `classify_range(base, target)` returns the existing hub risk classifier's
    result for base..target; injected readers raise if facts cannot be read.
    """
    task1 = tuple(task1)
    report = {"status": "continue", "route": None, "reasons": [], "notes": list(notes)}
    reasons = report["reasons"]
    for fact in (*task1, version):
        if fact.get("status") == "stop":
            reasons.extend(_decision_reasons(fact, "发布前置检查未通过"))
    if reasons:
        return dict(report, status="stop")

    takeovers = [(module["id"], module.get("takeover") or {}) for module in modules]
    for module_id, takeover in takeovers:
        if takeover.get("release") == "human":
            reasons.append(f"{module_id}：takeover.release 为 human")
    facts = (*task1, readiness, version)
    for fact in facts:
        if fact.get("route") == "human":
            reasons.extend(_decision_reasons(fact, "发布前置检查要求人批"))
    if reasons:
        return dict(report, route="human")

    for module_id, takeover in takeovers:
        level = takeover.get("release")
        if level not in _AUTO_RELEASE_LEVELS:
            reasons.append(f"{module_id}：takeover.release 为 {level!r}，低于 auto-confirm 或档位未知")
        if takeover.get("releasePreauth") is not True:
            reasons.append(f"{module_id}：releasePreauth 不为 true，缺少有效提前授权")
        base = scope_bases.get(module_id)
        if not base:
            reasons.append(f"{module_id}：取不到 scope_base，提前授权作废")
        elif base != target and not is_ancestor(base, target):
            reasons.append(f"{module_id}：scope_base 不是发版目标的祖先，提前授权作废")
        else:
            risk = classify_range(base, target)
            if risk["tier"] == "T4":
                detail = "；".join(risk.get("reasons") or ())
                reason = f"{module_id}：scope_base..target 含 T4，提前授权作废"
                reasons.append(f"{reason}（{detail}）" if detail else reason)
    if version["major_bump"]:
        reasons.append("本次升主版本，提前授权作废")
    for sha, reason in (unassigned_commits or {}).items():
        reasons.append(f"{sha} 未归属：{reason}")
    for fact in facts:
        if fact.get("route") == "confirm":
            reasons.extend(_decision_reasons(fact, "发布前置检查要求确认"))
    return dict(report, route="confirm" if reasons else "auto")


_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_INDENT = re.compile(r"^(?: {4}| {0,3}\t)")
_RESUME = re.compile(r"继续发版 ([0-9]+)(?: 从 ([a-z0-9]+(?:-[a-z0-9]+)*))?")


def _directive_match(body, pattern):
    """Find one matching directive outside quotes/code, at a paragraph start."""
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    fence, matches = None, []
    for index, line in enumerate(lines):
        marker = _FENCE.match(line)
        if fence:
            if (marker and marker[1][0] == fence[0] and len(marker[1]) >= len(fence)
                    and not marker[2].strip(" \t")):
                fence = None
            continue
        if marker and (marker[1][0] == "~" or "`" not in marker[2]):
            fence = marker[1]
            continue
        text = line.strip()
        if _INDENT.match(line) or text.startswith(">"):
            continue
        match = pattern.fullmatch(text)
        if match:
            matches.append((index, match))
    if len(matches) == 1:
        index, match = matches[0]
        if index == 0 or not lines[index - 1].strip(" \t"):
            return match
    return None


def _owner_comment(comment, owner_id, owner_type, checklist_comment_id, last_edited_at):
    """REST author/ID and GraphQL edit timestamp must refer to the same comment."""
    if owner_type != "User":
        return {"status": "stop", "reason": "仓库所有者不是 User，组织仓库需人工处理"}
    user = comment.get("user") or {}
    user_id = user.get("id")
    if not _positive_id(user_id) or not _positive_id(owner_id) or user.get("type") != "User" or user_id != owner_id:
        reason = "评论作者不是仓库所有者本人"
    elif last_edited_at not in (None, ""):
        reason = "评论已编辑"
    elif (not _positive_id(checklist_comment_id) or not _positive_id(comment.get("id"))
          or comment["id"] <= checklist_comment_id):
        reason = "评论必须晚于最新清单"
    else:
        return {"status": "accepted", "reason": None}
    return {"status": "ignored", "reason": reason}


def parse_confirmation(comment, *, owner_id, owner_type, checklist_comment_id, fingerprint, last_edited_at):
    """Accept a trusted approval of the latest checklist fingerprint."""
    result = _owner_comment(comment, owner_id, owner_type, checklist_comment_id, last_edited_at)
    if result["status"] != "accepted":
        return result
    prefix = fingerprint[:8] if isinstance(fingerprint, str) else ""
    if not re.fullmatch(r"[0-9a-fA-F]{8}", prefix):
        return {"status": "ignored", "reason": "清单没有可核对的 8 位指纹前缀"}
    pattern = re.compile(f"确认发版 {prefix}")
    if _directive_match(comment.get("body") or "", pattern) is None:
        return {"status": "ignored", "reason": "没有唯一且位于段首、与清单指纹一致的确认行"}
    return result


def parse_resume(comment, *, owner_id, owner_type, checklist_comment_id, last_edited_at,
                 seq, interrupted_step, step_ids, require_step=False):
    """Accept a trusted resume directive and resolve its starting step."""
    result = _owner_comment(comment, owner_id, owner_type, checklist_comment_id, last_edited_at)
    if result["status"] != "accepted":
        return result
    match = _directive_match(comment.get("body") or "", _RESUME)
    if not match or match[1] != str(seq):
        return {"status": "ignored", "reason": "没有唯一且位于段首、对应当前清单 seq 的继续指令"}
    if interrupted_step not in step_ids:
        return {"status": "ignored", "reason": "当前清单找不到中断步骤"}
    if require_step and match[2] is None:
        return {"status": "ignored", "reason": "本机步骤中断后须明确声明从哪一步继续"}
    step = match[2] or interrupted_step
    index = step_ids.index(interrupted_step)
    if step not in step_ids[index:index + 2]:
        return {"status": "ignored", "reason": "只能从中断步骤或紧接的一步继续"}
    return dict(result, step=step)
