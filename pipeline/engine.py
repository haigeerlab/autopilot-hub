"""Release engine with hub-owned caps; remote and execution I/O use the caller."""
import contextlib
from datetime import timedelta
import hashlib
import json
import os
import re
from urllib.parse import quote

from admission.decide import trusted
from checkup import yamlsub
from degrade.run import ApiError, NotFound
from orchestrator.flow import (SG_CAPABILITY_MAP, VERIFIED, Stop, base_file, block, read_sg_config,
                               rest_comment, verified_requirements)
from orchestrator.state import IDLE_RELEASE_STATES, RELEASE_STATE_WAIT, StateLockedError
from orchestrator.watch import (clean_detail, enqueue_release_notice, enqueue_release_pause, release_guard,
                                release_issue_url, record_release_block, timestamp)
from pipeline import release_gate
from pipeline.limits import V2_SCHEMA, effective_level, load_limits, release_repos, verified_tag_rulesets
from pipeline.model import LEVELS, SEGMENTS

START = "autopilot-release"
STEP = "autopilot-release-step"
CHECKLIST = "autopilot-release-checklist"
CONFIRMED = "autopilot-release-confirmed"
EFFECT = "autopilot-release-effect"
HUB_REPO = "haigeerlab/autopilot-hub"
SHA = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", re.IGNORECASE | re.ASCII)
GUARDS = ("tag-and-release", "push-tag", "await-release")
RELEASE_APPROVAL_STEPS = ("approve", *GUARDS)
LOCAL_RELEASE_INSTRUCTIONS = {
    "install-local": ("release", "安装本次发布的版本"),
    "verify-install": ("after-release", "验证本机安装结果"),
    "record": ("after-release", "记录本次发布和本机验证结果"),
}
LOCAL_RELEASE_STEPS = tuple(LOCAL_RELEASE_INSTRUCTIONS)
RELEASE_SLOT_FIELDS = ("state", "target", "version", "route", "issue", "step", "since", "pause", "notify")
RELEASE_ERRORS = (Stop, ApiError, OSError, ValueError, StateLockedError)
RELEASE_POLL_INTERVAL = 30
RELEASE_AWAIT_TIMEOUT = 30 * 60
TAIL = 40


def read_release_level(io, repo, base_ref, notes):
    """Read only the project's raw release level; module overrides never apply."""
    if base_file(io, repo, SG_CAPABILITY_MAP, base_ref) is not None:
        config_notes = []
        config = read_sg_config(io, repo, base_ref, config_notes)
        if config_notes or not config:
            notes.append(".agent/config.json 缺省或读不懂，发布档位按 human")
        value = config.get("takeover", "none")
        if value in ("none", "plan", "design", "merge"):
            return "human"
        if isinstance(value, dict):
            value = value.get("release", "human")
            if value in LEVELS:
                return value
        notes.append(".agent/config.json 的项目级 takeover.release 读不懂，发布档位按 human")
        return "human"
    text = base_file(io, repo, ".github/autopr/takeover.yml", base_ref)
    if text is None:
        return "human"
    try:
        config = yamlsub.loads(text)
    except ValueError:
        config = None
    value = config.get("release") if isinstance(config, dict) else None
    if value in LEVELS:
        return value
    notes.append("takeover.yml 的 release 缺省、非法或读不懂，发布档位按 human")
    return "human"


def final_level(route, phase, confirmed, raw, pipeline, limits, *, repo):
    """Return the new release level and its reasons using a validated limits policy.

    For a human route, phase is "handoff" once the remote tag has been handed over.
    """
    if route in ("auto", "confirm") or (route == "human" and phase == "handoff"):
        if route == "auto" or confirmed is True:
            level, reason = effective_level(repo, "auto-confirm", pipeline, limits, authorized=True)
        else:
            level, reason = effective_level(repo, raw, pipeline, limits)
            level = min(level, "prepare", key=LEVELS.index)
    else:
        level, reason = "human", None
    reasons = [reason] if reason and limits is not None else []
    if limits is None or limits.get("schema") != V2_SCHEMA:
        level = min(level, "prepare", key=LEVELS.index)
        reasons.append("上限文件缺失、读不懂或不是 v2，发布最高到 prepare")
    return level, reasons


def decision(step, level):
    """Return execute/waiting and the human-facing reason for one validated step."""
    command = step["run"]
    if command.startswith("ask:"):
        return "waiting", "等 %s 确认" % command[4:].strip()
    if step["by"] == "notice":
        return "notify", command
    if step["by"] == "human":
        return "waiting", "这一步要你本人做：" + command
    if step["by"] == "external":
        return "waiting", "这一步由外部系统做：%s，做完告诉我" % command
    condition = step.get("auto_when")
    if condition is None:
        return "waiting", "这一步没有 auto_when，不写就永远等人：" + command
    needed = condition.split(": ", 1)[1]
    if LEVELS.index(level) >= LEVELS.index(needed):
        return "execute", None
    return "waiting", "当前发布档位 %s 低于这一步需要的 %s，要你确认后才做" % (level, needed)


def checklist_steps(steps, level, level_reasons=()):
    """Copy resolved steps with their waiting status and reason for the checklist."""
    annotated = []
    level_reason = "；".join(level_reasons)
    for step in steps:
        status, reason = decision(step, level)
        needs_user = status == "waiting"
        if needs_user and level_reason and decision(step, LEVELS[-1])[0] == "execute":
            reason = f"{reason}。{level_reason}"
        annotated.append(dict(step, needsUser=needs_user, reason=reason))
    return annotated


def payload(body, name):
    """Decode a terminal block; JSON strings may themselves contain comment delimiters.

    Only the final block is authoritative, so command output cannot inject step records.
    """
    marker = "<!-- %s:v1 " % name
    for match in re.finditer(re.escape(marker), body):
        try:
            data, end = json.JSONDecoder().raw_decode(body[match.end():])
        except ValueError:
            continue
        if body[match.end() + end:].strip() == "-->" and isinstance(data, dict):
            return data
    return None


def pipeline_sha256(pipeline):
    return hashlib.sha256(json.dumps(pipeline, sort_keys=True).encode("utf-8")).hexdigest()


def _trusted_issue(issue, bot):
    """Posted by the configured bot and never edited; issue timestamps are normalized by release_issue."""
    user = issue.get("user") or {}
    created = issue.get("created_at")
    app = issue.get("performed_via_github_app")
    # GitHub does not return performed_via_github_app on App-created issues; comments still require it.
    return (bot is not None and user.get("type") == "Bot" and user.get("id") == bot["id"]
            and (app is None or app.get("slug") == bot["app_slug"])
            and bool(created) and issue.get("updated_at") == created)


def _start(issue, bot, *, allow_closed=False):
    states = ("open", "closed") if allow_closed else ("open",)
    if not isinstance(issue, dict) or issue.get("state") not in states or "pull_request" in issue:
        raise Stop("issue", "跟踪 issue 不存在、不是 issue 或不是 open 状态")
    data = payload(issue.get("body") or "", START) if _trusted_issue(issue, bot) else None
    if (not data or any(not isinstance(data.get(k), str) or not data[k]
                        for k in ("version", "commit", "template", "level", "pipeline_sha256"))
            or data["level"] not in LEVELS or not re.fullmatch(r"(?:[0-9a-f]{40}|[0-9a-f]{64})", data["commit"])
            or not re.fullmatch(r"[0-9a-f]{64}", data["pipeline_sha256"])
            or not isinstance(data.get("steps"), list)
            or any(not isinstance(s, str) for s in data["steps"])
            or len(set(data["steps"])) != len(data["steps"])):
        raise Stop("issue", "不是可信的 autopilot 发布 issue（开始块缺失、非法、不是机器人发的或被编辑过）")
    if "target" in data and (data["target"] != data["commit"] or not isinstance(data.get("repo"), str)
                             or data.get("route") not in ("auto", "confirm", "human")):
        raise Stop("issue", "发布 issue 的目标、仓库或起始路线无法核对")
    if data.get("route") == "human":
        oid = data.get("tagObject")
        if ("target" not in data or not isinstance(oid, str) or not SHA.fullmatch(oid)
                or not release_gate.VERSION_TAG.fullmatch(f"v{data['version']}")):
            raise Stop("issue", "发版 issue 缺少可核对的交接 tag")
    return data


def _records(comments, bot, identifiers):
    """Reconstruct a sequential journal, ignoring untrusted and malformed records."""
    records = {}
    for comment in comments:
        if not trusted(rest_comment(comment), bot):
            continue
        data = payload(comment.get("body") or "", STEP)
        if (not data or not {"id", "status", "exit", "evidence", "reason", "confirmed_words"}.issubset(data)
                or data.get("id") not in identifiers or data.get("status") not in ("done", "stopped", "waiting")
                or not isinstance(data.get("evidence"), dict)
                or (data.get("exit") is not None and type(data["exit"]) is not int)
                or (data.get("reason") is not None and not isinstance(data["reason"], str))
                or (data.get("status") != "done" and not data.get("reason"))
                or (data.get("confirmed_words") is not None and not isinstance(data["confirmed_words"], str))):
            continue
        pending = next((s for s in identifiers if records.get(s, {}).get("status") != "done"), None)
        if data["id"] == pending:
            records[pending] = data
    return records


def _execute(work, step, repo, version, issue, *, target=None, optional_impact=False):
    options = {"target": target} if target is not None else {}
    result = work.run_release(step["run"], version, repo, issue, **options)
    output = result["output"]
    evidence = {"stdout": {"sha256": hashlib.sha256(output.encode("utf-8")).hexdigest(),
                           "tail": output.splitlines()[-TAIL:]}}
    link = re.search(r"https?://[^\s<>\"']+", output)
    if link:
        evidence["url"] = link.group()
    file_line = re.search(r"^FILE: (.+)$", output, re.MULTILINE)
    if file_line:
        artifact = work.file_evidence(file_line.group(1).strip())
        if artifact:
            evidence["file"] = artifact
    required = set(step["evidence"])
    if (step.get("stop_if") or "").startswith("missing: "):
        required.add(step["stop_if"].split(": ", 1)[1])
    missing = sorted(required - set(evidence))
    reason = None
    skipped_impact = optional_impact and step["id"] == "impact" and result["exit"] == 3
    if skipped_impact:
        reason = "未登记，跳过"
    elif result["exit"] != 0:
        reason = "命令退出码 %d，先修好再续跑" % result["exit"]
    elif missing:
        reason = "缺少证据 %s，先修好再续跑" % "、".join(missing)
    return {"id": step["id"], "status": "stopped" if reason and not skipped_impact else "done", "exit": result["exit"],
            "evidence": evidence, "reason": reason, "confirmed_words": None}


def _tag_refs(clone):
    refs = {}
    for line in clone.git("for-each-ref", "refs/tags", "--format=%(refname) %(objectname)").splitlines():
        ref, _, oid = line.partition(" ")
        if not ref.startswith("refs/tags/") or not SHA.fullmatch(oid) or ref in refs:
            raise Stop("tag-and-release", "隔离克隆的 tag 快照无法核对")
        refs[ref] = oid.lower()
    return refs


def _tag_local(clone, step, repo, version, issue, target):
    expected = f"refs/tags/v{version}"
    before = _tag_refs(clone)
    record = _execute(clone, step, repo, version, issue, target=target)
    after = _tag_refs(clone)
    if record["status"] != "done":
        return record, None
    added, deleted = after.keys() - before.keys(), before.keys() - after.keys()
    moved = {ref for ref in before.keys() & after.keys() if before[ref] != after[ref]}
    if added != {expected}:
        raise Stop("tag-and-release", f"发布命令必须新增且只新增 {expected}，实际新增："
                                      + ("、".join(sorted(added)) or "无"))
    if deleted or moved:
        changes = [f"删除 {ref}" for ref in sorted(deleted)] + [f"改动 {ref}" for ref in sorted(moved)]
        raise Stop("tag-and-release", "发布命令不能改动已有 tag：" + "、".join(changes))
    oid = after[expected]
    if clone.git("cat-file", "-t", oid).strip() != "tag":
        raise Stop("tag-and-release", f"{expected} 必须是附注 tag")
    try:
        commit = clone.git("rev-parse", "--verify", f"{oid}^{{commit}}").strip()
    except Stop as error:
        raise Stop("tag-and-release", f"{expected} 未指向可解引用的提交") from error
    if commit != target:
        raise Stop("tag-and-release", f"{expected} 指向 {commit}，预期 {target}")
    record["evidence"]["tagObject"] = oid
    return record, oid


def _remote_release_record(io, repo, version, target, remote, step, *, handoff=False):
    """Match a recorded or remote tag to the target and its exact push intent, if any."""
    recorded = io.released_get(repo, version)
    if remote is None:
        if recorded is not None:
            raise Stop(step, f"已记录的远端 tag v{version} 缺失")
        return None
    oid, commit = remote
    if commit != target:
        raise Stop(step, f"远端 tag v{version} 指向 {commit}，预期 {target}")
    if recorded is not None:
        if (recorded["target"], recorded["tagObject"]) != (target, oid):
            raise Stop(step, f"远端 tag v{version} 的对象与已记录的发布不一致")
        return recorded
    intent = None if handoff else io.release_intent_get(repo, version, target, oid)
    return {"target": target, "tagObject": oid, "pushedBy": "hub" if intent else None,
            "pushedAt": intent["pushedAt"] if intent else None}


def _reconcile_tag(io, repo, version, target, step, *, claim=None):
    remote = io.release_remote_tag(repo, version)
    record = _remote_release_record(io, repo, version, target, remote, step)
    with claim.owned() if claim is not None else contextlib.nullcontext():
        return io.released_put(repo, version, record) if record is not None else None


def _push_tag(io, repo, version, target, clone, oid, *, claim=None):
    pushed_at = None

    def write_intent():
        nonlocal pushed_at
        with claim.owned() if claim is not None else contextlib.nullcontext():
            pushed_at = io.now()
            io.release_intent_put(repo, version, {
                "target": target, "tagObject": oid, "pushedAt": pushed_at, "done": False,
            })

    remote = io.release_push_tag(repo, version, target, clone, oid, write_intent)
    if remote != (oid, target):
        raise Stop("push-tag", f"推送后读回的远端 tag v{version} 与对象 {oid} 或目标 {target} 不一致")
    with claim.owned() if claim is not None else contextlib.nullcontext():
        return io.released_put(repo, version, {
            "target": target, "tagObject": oid, "pushedBy": "hub", "pushedAt": pushed_at,
        })


def _latest_release_run(rows, version, target, pushed_at):
    earliest = pushed_at - timedelta(seconds=120) if pushed_at is not None else None
    matched = []
    invalid_created_at = False
    for run in rows:
        if (run.get("head_branch"), run.get("head_sha")) != (f"v{version}", target):
            continue
        try:
            created_at = timestamp(run.get("created_at"))
        except ApiError:
            invalid_created_at = True
            continue
        if earliest is not None and created_at < earliest:
            continue
        fields = (run.get("id"), run.get("run_number"), run.get("run_attempt"))
        if any(type(value) is not int or value < 1 for value in fields) or not run.get("status"):
            raise Stop("await-release", "GitHub 返回的 release-tag.yml 运行数据不完整")
        matched.append(run)
    latest = max(matched, key=lambda run: (run["run_number"], run["run_attempt"]), default=None)
    return latest, invalid_created_at


def await_release(io, repo, version, target, *, creator=None, handoff=False, claim=None, issue=None):
    """Verify the published tag and its Release. A local creator has no workflow run."""
    step = "await-release"
    deadline = io.monotonic() + RELEASE_AWAIT_TIMEOUT
    waiting = "release-tag.yml 运行未出现"
    skipped_invalid_created_at = False

    def remaining():
        seconds = deadline - io.monotonic()
        if seconds <= 0:
            details = "；已忽略 created_at 缺失或无法解析的运行" if skipped_invalid_created_at else ""
            raise Stop(step, f"等 Release 就绪超过 30 分钟：{waiting}{details}")
        return seconds

    with io.release_await_io(repo) as reader:
        remote = reader.release_remote_tag(repo, version, timeout=remaining())
        record = _remote_release_record(io, repo, version, target, remote, step, handoff=handoff)
        if record is None:
            raise Stop(step, f"远端 tag v{version} 缺失")
        local = creator == "local"
        pushed_at = timestamp(record["pushedAt"]) if record["pushedBy"] == "hub" and not (handoff or local) else None
        run_id, attempt = None, None
        while True:
            if local:
                release = reader.release_by_tag(repo, version, timeout=remaining())
                if release is None:
                    raise Stop(step, f"找不到本地流程创建的 Release v{version}")
                break
            rows = reader.release_workflow_runs(repo, timeout=remaining())
            run, invalid_created_at = _latest_release_run(rows, version, target, pushed_at)
            skipped_invalid_created_at |= invalid_created_at
            if run is None:
                waiting = "release-tag.yml 运行未出现"
            else:
                run_id, attempt = run["id"], run["run_attempt"]
                details = f"release-tag.yml 运行 {run_id}（attempt {attempt}）"
                if run["status"] != "completed":
                    waiting = details + "未完成"
                elif run.get("conclusion") != "success":
                    raise Stop(step, f"{details}失败：{run.get('conclusion')}")
                else:
                    release = reader.release_by_tag(repo, version, timeout=remaining())
                    if release is not None:
                        break
                    waiting = details + "已成功，但未出现 Release"
            io.sleep(min(RELEASE_POLL_INTERVAL, remaining()))
        if not isinstance(release, dict) or release.get("tag_name") != f"v{version}":
            raise Stop(step, f"Release 的 tag_name 与 v{version} 不一致")
        if not local and (not isinstance(release.get("name"), str) or version not in release["name"]):
            raise Stop(step, f"Release 名称缺少版本号 {version}")
        link = release.get("html_url")
        if not local and (not isinstance(link, str) or not link):
            raise Stop(step, f"Release v{version} 缺少可记录的链接")
        checked = reader.release_remote_tag(repo, version, timeout=remaining())
        if checked != remote:
            _remote_release_record(io, repo, version, target, checked, step)
            raise Stop(step, f"等 Release 期间远端 tag v{version} 的对象发生变化")
        remaining()
        ready = dict(record, runId=run_id, attempt=attempt, ready=True)
        if isinstance(link, str) and link:
            ready["releaseUrl"] = link
        elif local:
            ready["releaseUrl"] = f"https://github.com/{repo}/releases/tag/v{version}"
        if issue is not None:
            ready["issue"] = issue
        with claim.owned() if claim is not None else contextlib.nullcontext():
            return io.released_put(repo, version, ready)


def _guard_done(step, evidence, reason=None):
    return {"id": step, "status": "done", "exit": None, "evidence": evidence,
            "reason": reason, "confirmed_words": None}


def _step_comment(record):
    status = {"done": "已完成", "waiting": "等人", "stopped": "出问题了，已停下"}[record["status"]]
    text = "步骤 %s：%s。%s" % (record["id"], status, record["reason"] or "")
    if record["confirmed_words"] is not None:
        text += "已收到你的确认，原话记录在机器块中。"
    if record["evidence"].get("release"):
        text += "\n\n已发版本证据：" + record["evidence"]["release"]
    if record["status"] == "done" and "stdout" in record["evidence"]:
        tail = "\n".join(record["evidence"]["stdout"]["tail"])
        text += "\n\n<details><summary>输出最后 40 行</summary>\n\n````\n%s\n````\n</details>" % tail
    return text + "\n\n" + block(STEP, record)


def _comment(io, repo, issue, record):
    io.api(f"repos/{repo}/issues/{issue}/comments", "POST", {"body": _step_comment(record)})


def _run_steps(io, repo, issue, steps, records, decide_step, execute_step, *, confirmed_step=None, confirm=None,
               before_step=None, save_record=None, recover_step=None):
    for step in steps:
        identifier = step["id"]
        if records.get(identifier, {}).get("status") == "done":
            continue
        if before_step is not None:
            before_step(identifier)
        action, reason = decide_step(step)
        if identifier == confirmed_step:
            action, reason = "execute", None
        record = recover_step(identifier, action) if recover_step is not None else None
        if record is None:
            record = {"id": identifier, "status": "waiting", "exit": None, "evidence": {},
                      "reason": reason, "confirmed_words": None}
            if action == "notify":
                record = {"id": identifier, "status": "done", "exit": 0, "evidence": {},
                          "reason": reason, "confirmed_words": None}
            elif action == "execute":
                try:
                    record = execute_step(step)
                except _ReleaseBusy:
                    raise
                except Stop as error:
                    record.update(status="stopped", reason=error.reason)
            if identifier == confirmed_step:
                record["confirmed_words"] = confirm
        if save_record is None:
            _comment(io, repo, issue, record)
        else:
            save_record(record)
        records[identifier] = record
        if record["status"] != "done":
            return record
    return None


def _open_issue(io, repo, start):
    version, commit, level = start["version"], start["commit"], start["level"]
    cap = start["level_cap_reason"]
    if io.api_optional(f"repos/{repo}/labels/autopilot%3Arelease") is None:
        io.api(f"repos/{repo}/labels", "POST", {"name": "autopilot:release", "color": "0e8a16",
                                               "description": "autopilot 发布过程跟踪"})
    created = io.api(f"repos/{repo}/issues", "POST", {
        "title": f"autopilot 发布 {repo} v{version}", "labels": ["autopilot:release"],
        "body": (f"跟踪 {repo} 版本 {version} 的发布：合并后 → 发布前 → 发布 → 发布后 → 上线后。\n"
                 f"开始提交：`{commit}`，模板：{start['template']}，发布档位：{level}。\n"
                 + (f"档位说明：{cap}。\n" if cap else "") +
                 "每步在评论里留证据；等人时确认后续跑，出问题时先修好再重试。\n\n" + block(START, start))})
    issue = created["number"]
    return issue, created.get("html_url") or f"https://github.com/{repo}/issues/{issue}"


def check_arguments(version, target, tag, resume, confirm, dry_run, batch=False):
    entries = sum(value is not None for value in (target, tag, resume)) + (1 if batch else 0)
    if (entries > 1 or (entries == 0 and version is None)
            or (version is not None and (tag is not None or resume is not None))):
        raise Stop("arguments", "请提供 --version、--target、--tag、--resume、--batch 其中一项。"
                                "--version 仅可和 --target 或 --batch 同用，其余参数组合互斥")
    if ((confirm is not None and (resume is None or not isinstance(confirm, str) or not confirm.strip()))
            or (dry_run and resume is not None)
            or (resume is not None and (type(resume) is not int or resume < 1))
            or (version is not None and (not isinstance(version, str) or not version.strip()))):
        raise Stop("arguments", "--confirm 只用于续跑且不能为空，--resume 必须为正数，"
                                "--dry-run 只用于新发布，版本不能为空")
    if target is not None and (not isinstance(target, str) or not SHA.fullmatch(target)):
        raise Stop("arguments", "--target 必须是完整提交 SHA")
    if tag is not None and (not isinstance(tag, str) or not release_gate.VERSION_TAG.fullmatch(tag)):
        raise Stop("arguments", "--tag 必须是 vX.Y.Z 格式的版本 tag")


def _outcome(repo, notes, code, result, reason, *, issue, url, level, level_raw, level_cap_reason, **extra):
    resume_command = f"python3 -B orchestrator/cli.py release --repo {repo} --resume {issue}" if issue else None
    return dict({"code": code, "result": result, "reason": reason, "notes": notes,
                 "issue": issue, "url": url, "level": level, "level_raw": level_raw,
                 "level_cap_reason": level_cap_reason, "resume_command": resume_command}, **extra)


class _ReleaseBusy(Stop):
    """An invocation cannot take over or continue this repository's release."""


def _release_reason(io, error):
    if isinstance(error, Stop):
        return error.reason
    if isinstance(error, StateLockedError):
        return "等待本机发版状态锁超时，请续跑"
    if isinstance(error, OSError) and error.filename:
        detail = error.strerror or "本机发版读写失败"
    else:
        detail = str(error)
    token = getattr(io, "token", None)
    if isinstance(token, str) and token:
        detail = detail.replace(token, "[redacted]")
    return clean_detail(detail)


def _pid_alive(pid):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    return True


def _busy(record):
    suffix = f"（--resume {record['issue']}）" if record.get("issue") is not None else ""
    return _ReleaseBusy("release", f"本仓库有进行中的发版（{record['state']}），请续跑原发版{suffix}")


def _reconcile_untracked_order_pause(state, repo, record):
    pause = record.get("pause") or {}
    if (record.get("state") == "paused" and record.get("target") and pause.get("step") == "order"
            and record.get("issue") is None and record.get("version") is None and not _pid_alive(record.get("pid"))):
        # Older engines persisted a pause before an issue or version had been assigned.
        record_release_block(state, repo, record["target"], pause["reason"],
                             restore=dict.fromkeys((*RELEASE_SLOT_FIELDS, "pid")))
        return state.get_release(repo)
    return record


@contextlib.contextmanager
def _legacy_release(state, repo, dry_run):
    """Reserve the repository during an old invocation without holding its file lock."""
    pid = os.getpid()
    with state.release_lock(repo):
        record = state.get_release(repo)
        if record.get("state") not in IDLE_RELEASE_STATES:
            raise _busy(record)
        if _pid_alive(state.get_repo(repo).get("legacyReleasePid")):
            raise _ReleaseBusy("release", "本仓库已有旧入口进程正在发版")
        if not dry_run:
            with state.lock(wait_seconds=RELEASE_STATE_WAIT):
                state.set_repo(repo, legacyReleasePid=pid)

    def verify(_):
        with state.release_lock(repo):
            if (state.get_repo(repo).get("legacyReleasePid") != pid
                    or state.get_release(repo).get("state") not in IDLE_RELEASE_STATES):
                raise _ReleaseBusy("release", "已失去本仓库的发版认领")

    try:
        yield verify
    finally:
        if not dry_run:
            with state.release_lock(repo), state.lock(wait_seconds=RELEASE_STATE_WAIT):
                if state.get_repo(repo).get("legacyReleasePid") == pid:
                    state.set_repo(repo, legacyReleasePid=None)


class _ReleaseClaim:
    def __init__(self, state, repo, target):
        self.state, self.repo, self.target = state, repo, target
        self.pid = os.getpid()
        self.steps_started = False

    @contextlib.contextmanager
    def take(self, issue, preflight):
        with self.state.release_lock(self.repo):
            if _pid_alive(self.state.get_repo(self.repo).get("legacyReleasePid")):
                raise _ReleaseBusy("release", "本仓库已有旧入口进程正在发版")
            self.previous = record = self.state.get_release(self.repo)
            phase, tracked_issue = record.get("state"), record.get("issue")
            self.terminal = (phase if issue is not None and issue == tracked_issue and record.get("target") == self.target
                             and phase in ("done", "covered") else None)
            if self.terminal is None:
                if phase in IDLE_RELEASE_STATES:
                    preflight()
                self._acquire(record, issue)
        if self.terminal is not None:
            yield self
            return
        try:
            yield self
        finally:
            with self.state.release_lock(self.repo):
                current = self.state.get_release(self.repo)
                if self._owns(current):
                    self.state.set_release(self.repo, pid=None)

    def _acquire(self, record, issue):
        phase, tracked_issue = record.get("state"), record.get("issue")
        if _pid_alive(record.get("pid")):
            raise _ReleaseBusy("release", "本仓库已有进程正在发版")
        if phase in IDLE_RELEASE_STATES:
            fields = dict(state="running", target=self.target, version=None, route=None, issue=issue, step=None,
                          since=self.state.now().isoformat(), pid=self.pid, pause=None, notify=[])
        else:
            if (record.get("target") != self.target
                    or (issue is not None and tracked_issue is not None and issue != tracked_issue)
                    or phase not in ("running", "waiting-human", "paused", "finishing")
                    or (issue is None and tracked_issue is not None and phase in ("waiting-human", "paused"))):
                raise _busy(record)
            fields = {"pid": self.pid}
            if phase not in ("running", "finishing") and not (record.get("pause") or {}).get("finishing"):
                fields.update(state="running", since=self.state.now().isoformat())
        if record.get("watchPid") == os.getppid():
            # The supervisor must distinguish a returned preflight result from a dispatch failure.
            fields["watchClaimed"] = record["watchPid"]
        if (record.get("dispatchFailure") or {}).get("target") == self.target:
            fields["dispatchFailure"] = None
        self.state.set_release(self.repo, **fields)

    def _owns(self, record):
        return (record.get("pid"), record.get("target")) == (self.pid, self.target)

    @contextlib.contextmanager
    def owned(self):
        with self.state.release_lock(self.repo):
            record = self.state.get_release(self.repo)
            if not self._owns(record):
                raise _ReleaseBusy("release", "已失去本仓库的发版认领")
            yield record

    def update(self, **fields):
        with self.owned() as record:
            self._update_record(record, fields)

    def _update_record(self, record, fields):
        phase = fields.get("state")
        if phase and phase != record.get("state"):
            if (phase == self.previous.get("state") and fields.get("step") == self.previous.get("step")
                    and self.previous.get("since")):
                fields["since"] = self.previous["since"]
            else:
                fields["since"] = self.state.now().isoformat()
        if any(record.get(key) != value for key, value in fields.items()):
            self.state.set_release(self.repo, **fields)

    def pause(self, pause, *, comment=False):
        with self.owned() as record, self.state.lock(wait_seconds=RELEASE_STATE_WAIT):
            evidence = enqueue_release_pause(self.state, self.repo, record, pause, comment=comment)
            self._update_record(record, dict(state="paused", step=pause["step"], pause=pause))
            return evidence

    def before_step(self, io, step):
        self.steps_started = True
        self.update(step=step)
        reason = release_guard(self.state, self.repo, io)
        if reason:
            raise Stop(step, f"发版守卫：{reason}")

    def _idle_fields(self):
        previous = self.previous if self.previous.get("state") in IDLE_RELEASE_STATES else {}
        return {key: previous.get(key) for key in RELEASE_SLOT_FIELDS}

    def block_unstarted(self, reason):
        with self.owned():
            record_release_block(self.state, self.repo, self.target, reason, restore=dict(self._idle_fields(), pid=None))

    def release_unstarted(self):
        """Restore a waiting release or return an unstarted candidate to the queue."""
        with self.state.release_lock(self.repo):
            record = self.state.get_release(self.repo)
            if not self._owns(record) or record.get("state") != "running" or self.steps_started:
                return
            if self.previous.get("state") in ("paused", "waiting-human"):
                fields = {key: self.previous.get(key) for key in ("state", "step", "since", "pause")}
                self.state.set_release(self.repo, **fields)
            elif record.get("issue") is None and record.get("version") is None:
                fields = self._idle_fields()
                self.state.set_release(self.repo, **fields, pid=None)


def _body_hash(body):
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class _ReleaseJournal:
    """Durable intents for the side effects of one pinned release."""

    def __init__(self, io, claim, bot, version, issue=None):
        self.io, self.claim, self.bot = io, claim, bot
        self.repo, self.target, self.state = claim.repo, claim.target, claim.state
        self.version, self.issue = version, issue
        self.prefix = f"{self.repo}:release:{self.target}:{version}:"
        self.comments = []

    def key(self, step, action, object_id=None):
        return self.prefix + f"{step}:{action}" + (f":{object_id}" if object_id is not None else "")

    def put(self, key, **fields):
        with self.claim.owned():
            self.state.set_release_intent(key, **fields)

    def once(self, key, perform, **detail):
        with self.claim.owned():
            previous = self.state.get_release_intent(key)
            if previous is not None and previous["done"]:
                return previous.get("result")
            if previous is None:
                self.state.set_release_intent(key, done=False, at=self.io.now(), **detail)
        result = perform()
        self.put(key, done=True, result=result)
        return result

    @property
    def issue_path(self):
        return f"repos/{self.repo}/issues/{self.issue}"

    def find_issue(self):
        key = self.key("issue", "open")
        intent = self.state.get_release_intent(key)
        if intent is None:
            return None
        if intent["done"]:
            return intent["result"]
        path = f"repos/{self.repo}/issues?state=all&per_page=100"
        found = []
        for row in _list_response(self.io, path):
            start = payload(row.get("body") or "", START)
            # The exact issue is checked via release_issue before continuing.
            if (start and start.get("intentKey") == key and "pull_request" not in row
                    and _trusted_issue(dict(row, updated_at=row.get("created_at")), self.bot)):
                found.append((row["number"], row.get("html_url")))
        if len(found) > 1:
            raise Stop("issue", "发版意图已匹配到多个 issue，无法继续")
        if found:
            number, url = found[0]
            return [number, url or f"https://github.com/{self.repo}/issues/{number}"]
        return None

    def open_issue(self, start):
        key = self.key("issue", "open")
        # Reconciliation for an existing intent happened before recomputing the plan.
        self.issue, url = self.once(key, lambda: _open_issue(self.io, self.repo, dict(start, intentKey=key)))
        return self.issue, url

    def load_comments(self):
        self.comments = sorted(_list_response(self.io, self.issue_path + "/comments?per_page=100"),
                               key=lambda comment: comment["id"])
        pending = {intent["commentHash"]: key for key, intent in self.state.read().get("releaseIntents", {}).items()
                   if key.startswith(self.prefix) and not intent["done"] and "commentHash" in intent}
        if pending:
            for comment in self.comments:
                key = pending.get(_body_hash(comment.get("body") or ""))
                if key and trusted(rest_comment(comment), self.bot) and not self.io.release_comment_edited_at(comment):
                    self.put(key, done=True, result=comment["id"])
                    del pending[_body_hash(comment["body"])]

    def comment(self, step, body, *, after=None):
        fingerprint = _body_hash(body)
        key = self.key(step, "comment", f"{after}-{fingerprint}" if after is not None else fingerprint)
        intent = self.state.get_release_intent(key)
        if intent is not None and not intent["done"]:
            self.load_comments()
        first, sep, rest = body.partition("\n\n")
        marked = first + "\n\n" + block(EFFECT, {"key": key}) + sep + rest

        def post():
            comment = self.io.api(self.issue_path + "/comments", "POST", {"body": marked})
            self.comments.append(comment)
            return comment["id"]

        return self.once(key, post, commentHash=_body_hash(marked))

    def step_comment(self, record):
        identifier = record["id"]
        after = None
        for comment in reversed(self.comments):
            prior = payload(comment.get("body") or "", STEP)
            if prior and prior.get("id") == identifier and trusted(rest_comment(comment), self.bot):
                if prior == record:
                    return
                after = comment["id"]
                break
        self.comment(identifier, _step_comment(record), after=after)

    def ledger(self, step, event, *, object_id=None, result_fields=(), **fields):
        key = self.key(step, "ledger", object_id)
        ledger_key = key if object_id is not None else f"{event}:{self.repo}:{self.version}"

        def append():
            row = next((row for row in self.io.ledger_events(strict=True)
                        if isinstance(row, dict) and row.get("key") == ledger_key), None)
            if row is None:
                row = dict(event=event, key=ledger_key, repo=self.repo, target=self.target, version=self.version,
                           issue=self.issue, at=self.io.now(), **fields)
                self.io.ledger(row)
            return {name: row[name] for name in result_fields} if result_fields else None

        return self.once(key, append)


def run(io, repo, version=None, *, target=None, tag=None, resume=None, confirm=None, dry_run=False, batch=False,
        refresh_release_token=None):
    """Run or resume a release, returning a printable result with its CLI exit code."""
    notes, issue, url, level = [], resume, None, None
    level_raw, level_cap_reason = None, None

    def outcome(code, result, reason, **extra):
        return _outcome(repo, notes, code, result, reason, issue=issue, url=url, level=level,
                        level_raw=level_raw, level_cap_reason=level_cap_reason, **extra)

    try:
        check_arguments(version, target, tag, resume, confirm, dry_run, batch=batch)
        info = io.api(f"repos/{repo}")
        full_name = info.get("full_name") if isinstance(info, dict) else None
        if not isinstance(full_name, str) or not re.fullmatch(r"[\w.-]+/[\w.-]+", full_name):
            raise Stop("repo", "GitHub 没有返回可核对的仓库 full_name")
        canonical = release_gate.canonical_repo(full_name)
        limits = load_limits()
        pilot = canonical in release_repos(limits)
        if batch and target is None:
            if canonical == HUB_REPO:
                raise Stop("repo", "hub 仓库不适用发版新入口")
            if not pilot:
                raise Stop("repo", "发版新入口只适用于试点仓库")
            base_ref = info.get("default_branch")
            if not isinstance(base_ref, str) or not base_ref:
                raise Stop("repo", "GitHub 没有返回默认分支")
            head_info = io.api(f"repos/{canonical}/commits/{quote(base_ref, safe='')}")
            sha = head_info.get("sha") if isinstance(head_info, dict) else None
            if not isinstance(sha, str) or not SHA.fullmatch(sha):
                raise Stop("target", "无法读取默认分支最新提交 SHA")
            target = sha.lower()
        state = io.release_state()
        with state.release_lock(canonical):
            current = state.get_release(canonical)
            if not dry_run and (target is not None or tag is not None or resume is not None):
                current = _reconcile_untracked_order_pause(state, canonical, current)
        phase, tracked_issue = current.get("state"), current.get("issue")
        active = phase not in IDLE_RELEASE_STATES
        if active and (target is not None and current.get("target") != target.lower()
                       or resume is not None and tracked_issue is not None and resume != tracked_issue
                       or version is not None and target is None):
            raise _busy(current)
        if version is not None and target is None and not batch and pilot:
            raise Stop("repo", "试点仓库请使用 --target SHA 发起发布或 --tag vX.Y.Z 交接")
        bot = io.bot_identity()
        if bot is None:
            raise Stop("identity", "hub 没配机器人身份（bot-identity.json），不能发布")
        known_resume = resume is not None and resume == tracked_issue and current.get("target") is not None
        start = _start(io.release_issue(canonical, resume), bot) if resume is not None and not known_resume else None
        if batch or target is not None or tag is not None or known_resume or (start and "target" in start):
            if canonical == HUB_REPO:
                raise Stop("repo", "hub 仓库不适用发版新入口")
            if not pilot:
                raise Stop("repo", "发版新入口只适用于试点仓库")
            if known_resume:
                target = current["target"]
            elif start:
                target = start["target"]
            elif tag is not None:
                target = io.release_tag_target(canonical, tag)
                if target is None:
                    raise Stop("tag", f"找不到远端版本 tag {tag}")
                if not isinstance(target, str) or not SHA.fullmatch(target):
                    raise Stop("tag", f"无法把远端 tag {tag} 解引用为提交 SHA")
                target = target.lower()
            elif target is not None:
                target = target.lower()
            options = dict(start=start, issue=resume, target=target, tag=tag, cli_version=version,
                           confirm=confirm, dry_run=dry_run, batch=batch, notes=notes,
                           refresh_release_token=refresh_release_token)
            if dry_run:
                return _run_target(io, canonical, info, bot, limits, **options)
            def preflight():
                reason = release_guard(state, canonical, io)
                if reason:
                    detail = f"等守卫解除：{reason}"
                    io.ledger(dict(event="watch-release-blocked", repo=canonical, target=target,
                                   reason=detail, at=io.now()))
                    raise _ReleaseBusy("release", detail)

            with _ReleaseClaim(state, canonical, target).take(resume, preflight) as claim:
                record = claim.previous
                if claim.terminal is not None:
                    url = f"https://github.com/{canonical}/issues/{resume}"
                    if confirm is not None:
                        return outcome(1, "stopped", "当前发版已结束，不能使用 --confirm", allow_confirm=False)
                    reason = "发布全部完成" if claim.terminal == "done" else "目标提交已被上次发版覆盖"
                    return outcome(0, claim.terminal, reason, target=target, version=record.get("version"),
                                   route=record.get("route"))
                tracked = record.get("issue")
                if tracked is not None and record.get("state") not in IDLE_RELEASE_STATES:
                    options["issue"] = tracked
                return _run_target(io, canonical, info, bot, limits, claim=claim, **options)
        with _legacy_release(state, canonical, dry_run) as verify:
            return _run_legacy(io, repo, version, info, bot, limits, start, resume, confirm, dry_run, notes, verify)
    except _ReleaseBusy as error:
        return outcome(1, "stopped", error.reason, allow_confirm=False)
    except Stop as error:
        return outcome(2, "error", error.reason)
    except StateLockedError as error:
        return outcome(1, "stopped", _release_reason(io, error))


def _run_legacy(io, repo, version, info, bot, limits, start, resume, confirm, dry_run, notes, verify):
    issue, url, level = resume, None, None
    level_raw, level_cap_reason = None, None

    def outcome(code, result, reason, **extra):
        return _outcome(repo, notes, code, result, reason, issue=issue, url=url, level=level,
                        level_raw=level_raw, level_cap_reason=level_cap_reason, **extra)

    try:
        if start:
            issue = resume
            url = f"https://github.com/{repo}/issues/{issue}"
            version = start["version"]
        base_ref = info["default_branch"]
        current_commit = io.api(f"repos/{repo}/commits/{quote(base_ref, safe='')}")["sha"]
        pipeline = io.resolve_pipeline(repo, current_commit, notes)
        if pipeline["template"] in release_gate.AUTO_PLUGIN_TEMPLATES:
            raise Stop("pipeline", f"{pipeline['template']} 模板需要发版新入口")
        digest = pipeline_sha256(pipeline)
        steps = [step for step in pipeline["steps"] if step["at"] != "pre-merge"]
        identifiers = [step["id"] for step in steps]
        if start and (start["pipeline_sha256"] != digest or start["steps"] != identifiers
                      or start["template"] != pipeline["template"]):
            reason = "发布进行中流程文件变了，请重新发起"
            io.api(f"repos/{repo}/issues/{issue}/comments", "POST", {"body": reason})
            return outcome(1, "stopped", reason)
        level_raw = read_release_level(io, repo, current_commit, notes)
        level, level_cap_reason = effective_level(repo, level_raw, pipeline, limits)
        if level_cap_reason:
            notes.append(level_cap_reason)
        if dry_run:
            plan = [{"id": step["id"], "at": step["at"], "status": decision(step, level)[0],
                     "reason": decision(step, level)[1]} for step in steps]
            return outcome(0, "dry-run", "发布预演完成", plan=plan)
        confirmed_step = None
        if start:
            commit = start["commit"]
            comments = io.api(f"repos/{repo}/issues/{issue}/comments?per_page=100") or []
            records = _records(comments, bot, identifiers)
            pending = next((s for s in identifiers if records.get(s, {}).get("status") != "done"), None)
            last = records.get(pending)
            if last and last["status"] == "stopped" and confirm is not None:
                raise Stop("confirm", "stopped 不能靠确认跳过；请修好后不带 --confirm 续跑")
            if last and last["status"] == "waiting":
                if confirm is None:
                    return outcome(1, "waiting", "还在等：" + last["reason"])
                step = next(s for s in steps if s["id"] == pending)
                if step["by"] == "ai" and not step["run"].startswith("ask:"):
                    confirmed_step = pending
                else:
                    confirmed = dict(last, status="done", reason=None, confirmed_words=confirm)
                    _comment(io, repo, issue, confirmed)
                    records[pending] = confirmed
            elif confirm is not None:
                raise Stop("confirm", "当前没有 waiting 步骤，不能使用 --confirm")
        else:
            commit, records = current_commit, {}
            start = {"version": version, "commit": commit, "template": pipeline["template"], "level": level,
                     "level_raw": level_raw, "level_cap_reason": level_cap_reason,
                     "pipeline_sha256": digest, "steps": identifiers}
            issue, url = _open_issue(io, repo, start)
        with contextlib.ExitStack() as stack:
            work = None

            def execute(step):
                nonlocal work
                if work is None:
                    work = stack.enter_context(io.release_checkout(repo, base_ref, commit))
                return _execute(work, step, repo, version, issue)

            record = _run_steps(io, repo, issue, steps, records, lambda step: decision(step, level), execute,
                                confirmed_step=confirmed_step, confirm=confirm, before_step=verify)
            if record is not None:
                return outcome(1, record["status"], record["reason"])
        summary = "发布全部完成。\n\n" + "\n".join(f"{s}：{records[s]['status']}" for s in identifiers)
        io.api(f"repos/{repo}/issues/{issue}/comments", "POST", {"body": summary})
        io.api(f"repos/{repo}/issues/{issue}", "PATCH", {"state": "closed"})
        # Local completion record defined by docs/spec/slice-14.md; no code reads it yet.
        # Kept as the per-machine release history next to codex_unavailable.
        io.ledger({"event": "release_done", "repo": repo, "version": version, "issue": issue, "at": io.now()})
        return outcome(0, "done", "发布全部完成")
    except _ReleaseBusy:
        raise
    except Stop as error:
        return outcome(2, "error", error.reason)


def _list_response(io, path):
    rows = io.api(path)
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        raise ApiError(f"GitHub 返回的列表不完整：{path}")
    return rows


def _qualify_target(io, repo, base_ref, target, work, app_id):
    if not work.release_is_ancestor(target, work.base_tip):
        raise Stop("eligibility", "目标提交不在默认分支历史上")
    required_workflows = work.release_main_workflows()
    if not required_workflows:
        raise Stop("eligibility", "降级 caller 未列出主 CI，无法核对默认分支发布资格")
    latest = {}
    for run in io.release_push_runs(repo, base_ref, target):
        if (run.get("event"), run.get("head_branch"), run.get("head_sha")) != ("push", base_ref, target):
            continue
        workflow_id, run_id, number, attempt = (run.get(k) for k in ("workflow_id", "id", "run_number", "run_attempt"))
        if (not isinstance(run.get("name"), str) or not run["name"]
                or any(type(value) is not int or value < 1 for value in (workflow_id, run_id, number, attempt))):
            raise Stop("eligibility", "目标提交的 push 工作流运行数据不完整")
        key = (number, run_id, attempt)
        if workflow_id not in latest or key > latest[workflow_id][0]:
            latest[workflow_id] = key, run
    runs = [entry for _, entry in latest.values()]
    missing = sorted(required_workflows - {entry["name"] for entry in runs})
    if missing:
        raise Stop("eligibility", "目标提交缺少默认分支 push 主 CI：" + "、".join(missing))
    unsuccessful = [f"{run['name']}（run {run['id']}，attempt {run['run_attempt']}，"
                    f"{run.get('status')}/{run.get('conclusion')}）"
                    for run in runs if (run.get("status"), run.get("conclusion")) != ("completed", "success")]
    if unsuccessful:
        raise Stop("eligibility", "目标提交的 push 工作流未成功：" + "、".join(unsuccessful))
    _, _, _, checks = verified_requirements(io, repo, base_ref, app_id, all_checks=True)
    checks = {(name, source) for name, source in checks if name != VERIFIED}
    if checks:
        _qualify_checks(io, repo, target, checks)


def _qualify_checks(io, repo, target, checks):
    runs, statuses = io.commit_check_results(repo, target)
    apps = {}

    def status_app(status):
        app = (status.get("performed_via_github_app") or {}).get("id")
        if type(app) is int and app > 0:
            return app
        creator = status.get("creator") or {}
        match = re.fullmatch(r"([A-Za-z0-9-]+)\[bot\]", creator.get("login") or "")
        if creator.get("type") != "Bot" or match is None:
            return None
        slug = match[1].casefold()
        if slug not in apps:
            apps[slug] = io.release_app_id(slug)
        return apps[slug]

    for name, source in sorted(checks, key=lambda item: (item[0], item[1] or 0)):
        run_success = any(run.get("name") == name and run.get("status") == "completed"
                          and run.get("conclusion") == "success"
                          and (source is None or (run.get("app") or {}).get("id") == source)
                          for run in runs)
        status_success = run_success or any(status.get("context") == name and status.get("state") == "success"
                                           and (source is None or status_app(status) == source) for status in statuses)
        if not status_success:
            suffix = f"（要求来源 App {source}）" if source is not None else ""
            raise Stop("eligibility", f"目标提交缺少成功的必需检查 {name}{suffix}")


def _release_baseline(io, repo, target, work, *, resuming=False):
    # A ready tag covers a new request. The issue already tracking that target
    # still needs to finish installation and verification against its original range.
    previous_sha, released = io.release_history(repo)
    if resuming:
        released = {version: record for version, record in released.items() if record.get("target") != target}
    tags = work.release_tags() if not previous_sha else []
    reachable_tags = [(tag, sha) for tag, sha in tags if not sha or work.release_is_ancestor(sha, target)]
    baseline = release_gate.last_release(target, previous_sha, reachable_tags, released)
    if previous_sha:
        completed = [f"v{version}" for version, row in released.items()
                     if row.get("target") == previous_sha and row.get("completed") is True
                     and release_gate.parse_version_tag(f"v{version}") is not None]
        if completed:
            baseline["tag"] = max(completed, key=release_gate.parse_version_tag)
    return baseline


def _registered_entries(io, repo, target):
    path = ".github/autopr/interface.yml"
    text = base_file(io, repo, path, target)
    try:
        config = yamlsub.loads(text) if text is not None else None
    except ValueError:
        config = None
    entries = config.get("entries") if isinstance(config, dict) else None
    return {name for name, entry in (entries.items() if isinstance(entries, dict) else ())
            if isinstance(entry, dict) and isinstance(entry.get("run"), str) and entry["run"].strip()}


def _release_plan(io, repo, target, work, previous, bot, app_id, owner, limits, notes, *, cli_version=None,
                  handoff_version=None, batch=False):
    pipeline = io.resolve_pipeline(repo, target, notes, release_target=True)
    path = f"repos/{repo}"

    def pr_comments(number):
        return _list_response(io, f"{path}/issues/{number}/comments?per_page=100")

    def pr_files(number):
        return [row["filename"] for row in _list_response(io, f"{path}/pulls/{number}/files?per_page=100")]

    def history_prs():
        yield from _list_response(io, f"{path}/pulls?state=all&per_page=100")

    commits = work.release_commits(previous["sha"], target)
    scope = release_gate.collect_scope(
        commits, lambda sha: _list_response(io, f"{path}/commits/{sha}/pulls?per_page=100"), pr_comments, bot)
    view = work.module_view()
    modules = view.get("modules") if isinstance(view, dict) else None
    if (not isinstance(modules, list) or any(not isinstance(module, dict)
            or not isinstance(module.get("id"), str) or not module["id"] for module in modules)):
        if handoff_version is None:
            raise Stop("scope", "无法读取目标提交上的 spec-guard 模块视图")
        notes.append("无法读取目标提交上的 spec-guard 模块视图")
        modules = []
    groups = release_gate.group_requirements(
        modules, scope, pr_files, target=target, history_prs=history_prs(),
        is_ancestor=work.release_is_ancestor, read_comments=pr_comments, bot=bot)
    route_groups = groups
    if groups["status"] == "stop":
        blocked = [f"{member}（{'；'.join(groups['modules'][member]['reasons'])}）"
                   for member in groups["blocked_modules"]]
        if batch:
            notes.append("攒批发版忽略未完成模块阻断：" + "、".join(blocked))
            route_groups = dict(groups, status="continue", route="confirm")
        elif handoff_version is None:
            raise Stop("scope", f"{groups['reason']}：{'、'.join(blocked)}")
        else:
            notes.append("模块的自动发版范围核对未通过：" + "、".join(blocked))

    previous_tag = previous["tag"]
    if not previous_tag and previous["sha"]:
        # Backfill the version for a recorded SHA without a completed release record.
        on_baseline = [tag for tag, sha in work.release_tags()
                       if sha == previous["sha"] and release_gate.parse_version_tag(tag) is not None]
        if not on_baseline and handoff_version is None:
            raise Stop("version", "已记录的上次发布提交没有对应的版本 tag")
        previous_tag = max(on_baseline, key=release_gate.parse_version_tag, default=None)
    if handoff_version is not None:
        prior = release_gate.parse_version_tag(previous_tag) if previous_tag else None
        current = release_gate.parse_version_tag(f"v{handoff_version}")
        version = {"status": "continue", "version": handoff_version,
                   "major_bump": prior is not None and current[0] > prior[0]}
    else:
        version = release_gate.next_version(previous_tag, scope["prs"], cli_version=cli_version)
    if version["status"] == "stop":
        raise Stop("version", "；".join(version["reasons"]))

    entries = _registered_entries(io, repo, target)
    readiness = {}
    if handoff_version is None:
        readiness = release_gate.entry_readiness(
            pipeline, replaced=pipeline["replaced"], removed=pipeline["removed"], entries=entries,
            has_release_tag_workflow=base_file(io, repo, ".github/workflows/release-tag.yml", target) is not None,
            release_creator=io.release_creator(repo, limits), tag_rulesets=io.release_tag_rulesets(repo),
            hub_app_id=app_id, owner_id=owner["id"],
            verified_ruleset_ids=verified_tag_rulesets(repo, limits))
    involved = {module["id"] for module in groups["modules"].values() if module["scope_prs"]}
    involved.update(member for group in groups["groups"].values() for member in group["members"])
    scope_bases = work.release_scope_bases([module for module in sorted(involved)
                                           if groups["modules"][module]["status"] is not None])
    risks = {}

    def classify_range(base, head):
        interval = (base, head)
        if interval not in risks:
            risks[interval] = work.release_risk(base, head)
        return risks[interval]

    report = release_gate.decide_route(
        [groups["modules"][module] for module in sorted(involved)], target=target, scope_bases=scope_bases,
        is_ancestor=work.release_is_ancestor, classify_range=classify_range, readiness=readiness, version=version,
        task1=(previous, route_groups) if handoff_version is None else (previous,),
        unassigned_commits=scope["unassigned_commits"])
    if batch and report["status"] == "continue" and report["route"] == "auto":
        report["route"] = "confirm"
        report["reasons"].append("攒批发版模式：需仓库所有者确认清单后执行")
    if report["status"] == "stop":
        raise Stop("route", "；".join(report["reasons"]))
    if handoff_version is not None:
        report["route"] = "human"
        report["reasons"].insert(0, f"交接已推送的远端 tag v{handoff_version}，等所有者确认后继续发布")
    report["prs"] = sorted(pr["number"] for pr in scope["prs"])
    other_ids = {module["id"] for module in groups["other_unfinished"]}
    checklist_modules = []
    for module_id in sorted(involved | other_ids):
        fact = groups["modules"][module_id]
        module = {key: fact.get(key) for key in ("id", "status", "responsibility", "overallDesign", "takeover",
                                               "recent_pr", "scope_prs", "landing_prs")}
        if module_id in involved:
            base = scope_bases.get(module_id)
            risk = risks.get((base, target))
            module.update(scopeBase=base, risk=risk["tier"] if risk else None)
        checklist_modules.append(module)
    return pipeline, version["version"], report, checklist_modules, entries


def _release_guard_step(identifier, *, level="auto-confirm"):
    return {"id": identifier, "at": "release", "by": "ai", "run": f"hub 内置守卫 {identifier}",
            "auto_when": f"release: {level}", "stop_if": "exit != 0", "evidence": []}


def _target_steps(pipeline):
    steps = []
    for step in pipeline["steps"]:
        if step["at"] == "pre-merge":
            continue
        steps.append(step)
        if step["id"] == GUARDS[0]:
            steps.extend(_release_guard_step(identifier) for identifier in GUARDS[1:])
    return steps


def _handoff_steps(pipeline, entries):
    # The owner has already performed the publishing steps. The read-only check
    # still runs after approval even if the cap prevents automatic installation.
    steps = [_release_guard_step("await-release", level="human")]
    after_tag = next((i for i, step in enumerate(pipeline["steps"])
                      if step["id"] == "tag-and-release" and step["at"] == "release"), -1)
    steps.extend(step for step in pipeline["steps"][after_tag + 1:]
                 if step["at"] in SEGMENTS[3:] and step["id"] not in RELEASE_APPROVAL_STEPS)
    previous = 0
    for identifier in LOCAL_RELEASE_STEPS:
        index = next((i for i, step in enumerate(steps) if step["id"] == identifier), None)
        at, instruction = LOCAL_RELEASE_INSTRUCTIONS[identifier]
        if index is None:
            insert_at = SEGMENTS.index("after-live" if identifier == "record" else at)
            insert = next((i for i in range(previous + 1, len(steps))
                           if SEGMENTS.index(steps[i]["at"]) >= insert_at), len(steps))
            steps.insert(insert, dict(id=identifier, at=at, by="human", run=f"{instruction}（流水线未配置此步）",
                                      auto_when=None, stop_if=None, evidence=[]))
            index = insert
        elif index <= previous:
            raise Stop("checklist", "人批交接的 install-local、verify-install、record 必须依次执行")
        elif steps[index]["by"] == "ai":
            try:
                missing = sorted(set(release_gate._entry_names(steps[index]["run"])) - entries)
            except ValueError:
                reason = "流水线命令无法解析"
            else:
                reason = "未登记入口 " + "、".join(missing) if missing else None
            if reason:
                steps[index] = dict(steps[index], by="human", run=f"{instruction}（{reason}）",
                                    auto_when=None, stop_if=None, evidence=[])
        previous = index
    return steps


def _checklist_fingerprint(checklist):
    material = {key: checklist[key] for key in ("target", "version", "modules", "steps")}
    canonical = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _release_checklist(target, version, report, modules, steps, approved_level, level_reasons, approved_reasons):
    checklist = {"target": target, "version": version, "route": report["route"],
                 "reasons": list(dict.fromkeys([*report["reasons"], *level_reasons, *approved_reasons])),
                 "modules": modules, "steps": checklist_steps(steps, approved_level, approved_reasons)}
    checklist["fingerprint"] = _checklist_fingerprint(checklist)
    return checklist


def _bot_comment(comment, bot):
    data = rest_comment(comment)
    # Check authorship separately so an edited checklist cannot fall back to an earlier approval.
    return trusted(dict(data, updated_at=data["created_at"]), bot)


def _last_checklist(io, bot, comments):
    for comment in reversed(comments):
        body = comment.get("body") or ""
        if not _bot_comment(comment, bot):
            continue
        data = payload(body, CHECKLIST)
        if data is None and not body.startswith("发版清单 #"):
            continue
        if (not data or type(data.get("seq")) is not int or data["seq"] < 1
                or not {"target", "version", "modules", "steps", "route", "reasons"} <= data.keys()
                or not isinstance(data["steps"], list) or any(not isinstance(s, dict) for s in data["steps"])
                or data.get("fingerprint") != _checklist_fingerprint(data)
                or not trusted(rest_comment(comment), bot) or io.release_comment_edited_at(comment)):
            raise Stop("checklist", "最新机器人发版清单已编辑或无法核对，已停下")
        return comment["id"], data
    if any(_bot_comment(comment, bot) and payload(comment.get("body") or "", STEP) for comment in comments):
        raise Stop("checklist", "已有发版步骤记录，但找不到可信清单，已停下")
    return None, None


def _post_checklist(journal, checklist):
    seq, version, target, route = (checklist[k] for k in ("seq", "version", "target", "route"))
    lines = [f"发版清单 #{seq} · v{version} · {target} · 路线 {route}", ""]
    lines += [f"- {reason}" for reason in checklist["reasons"]]
    for module in checklist["modules"]:
        recent = f" · 最近 PR #{module['recent_pr']}" if module["recent_pr"] else ""
        lines.append(f"- 模块 {module['id']} · {module['status']} · {module['responsibility'] or ''}{recent}")
    lines.append("")
    for step in checklist["steps"]:
        evidence = "、".join(step["evidence"]) or "无"
        stop = step["stop_if"] or "默认"
        label = (" · 非阻塞提醒" if step["by"] == "notice"
                 else f" · 需人工（{step['reason']}）" if step["needsUser"] else "")
        lines += [f"- {step['id']} · {step['at']} · {step['by']}{label} · 证据 {evidence} · 停止条件 {stop}", ""]
        lines += ["    " + line for line in step["run"].splitlines()]
        lines.append("")
    if route in ("confirm", "human"):
        lines.append(f"请仓库所有者单独起一段回复：确认发版 {checklist['fingerprint'][:8]}")
    lines += ["", block(CHECKLIST, checklist)]
    return journal.comment("checklist", "\n".join(lines))


def _sync_checklist(journal, checklist):
    """Keep the confirmed commands fixed and give changed facts a fresh sequence."""
    def commands(snapshot):
        return [{key: value for key, value in step.items() if key not in ("needsUser", "reason")}
                for step in snapshot["steps"]]

    checklist_id, old = _last_checklist(journal.io, journal.bot, journal.comments)
    checklist["seq"] = old["seq"] if old else 1
    if old is not None:
        if (old["target"] != checklist["target"] or old["version"] != checklist["version"]
                or commands(old) != commands(checklist)):
            raise Stop("checklist", "当前命令、目标或版本与可信发版清单不一致，已停下")
        if old == checklist:
            return checklist_id
        checklist["seq"] += 1
    return _post_checklist(journal, checklist)


def _scope_activity(state, repo, numbers):
    snapshot = state.read()
    repairs = {str(number): set() for number in numbers}
    sessions = set()
    for key, record in snapshot["prs"].items():
        name, _, number = key.rpartition("#")
        notify = record.get("notify")
        if name.casefold() == repo and number in repairs and isinstance(notify, str) and notify:
            sessions.add(notify)
    for key, reasons in snapshot["repairs"].items():
        name, _, number = key.rpartition("#")
        if name.casefold() == repo and number in repairs:
            for commits in reasons.values():
                repairs[number].update(commits)
    return sorted(sessions), {number: len(commits) for number, commits in repairs.items()}


def _report_plan(journal, checklist, report, url):
    state, repo = journal.state, journal.repo
    notify, repairs = _scope_activity(state, repo, report["prs"])
    journal.claim.update(notify=notify)
    steps = [{"id": step["id"], "needsUser": step["needsUser"]} for step in checklist["steps"]]
    major_bump = "本次升主版本，提前授权作废"
    modules = []
    for item in checklist["modules"]:
        if "scopeBase" not in item:
            continue
        identifier, takeover = item["id"], item["takeover"] or {}
        reasons = [reason for reason in report["reasons"] if reason.startswith(f"{identifier}：") or reason == major_bump]
        modules.append(dict(id=identifier, release=takeover.get("release"),
                            releasePreauth=takeover.get("releasePreauth") is True,
                            scopeBase=item["scopeBase"], risk=item["risk"], reasons=reasons))
    seq, route = checklist["seq"], checklist["route"]
    evidence = journal.ledger("checklist", "release_plan", object_id=seq, result_fields=("notify", "issueUrl"),
                              summary="将要做什么", route=route, seq=seq, issueUrl=url, reasons=checklist["reasons"],
                              modules=modules, steps=steps, repairs=repairs, notify=notify)
    labels = "、".join(step["id"] + ("（需人工）" if step["needsUser"] else "") for step in steps)
    body = f"{repo} v{journal.version} 将要做什么（路线 {route}）。{labels}。发版 issue {evidence['issueUrl']}。"
    journal.claim.update(notify=evidence["notify"])
    with journal.claim.owned(), state.lock(wait_seconds=RELEASE_STATE_WAIT):
        enqueue_release_notice(state, repo, journal.key("checklist", "plan", seq), evidence["notify"] or ["user"], body)


def _owner_confirmation(journal, owner, checklist_id, checklist):
    io, bot, comments = journal.io, journal.bot, journal.comments
    fingerprint = checklist["fingerprint"]
    options = {"owner_id": owner["id"], "owner_type": owner["type"],
               "checklist_comment_id": checklist_id, "fingerprint": fingerprint}
    for comment in reversed(comments):
        if release_gate.parse_confirmation(comment, last_edited_at=None, **options)["status"] != "accepted":
            continue
        edited_at = io.release_comment_edited_at(comment)
        if release_gate.parse_confirmation(comment, last_edited_at=edited_at, **options)["status"] != "accepted":
            continue
        record = {"seq": checklist["seq"], "fingerprint": fingerprint, "commentId": comment["id"]}
        if not any(c["id"] > comment["id"] and trusted(rest_comment(c), bot)
                   and payload(c.get("body") or "", CONFIRMED) == record
                   and not io.release_comment_edited_at(c) for c in comments):
            journal.comment("approve", "已记录仓库所有者确认。\n\n" + block(CONFIRMED, record))
        return comment["id"]
    return None


def _owner_resume(journal, owner, after, seq, identifier, identifiers, *, require_step=False):
    options = dict(owner_id=owner["id"], owner_type=owner["type"], checklist_comment_id=after,
                   seq=seq, interrupted_step=identifier, step_ids=identifiers, require_step=require_step)
    for comment in reversed(journal.comments):
        if comment["id"] <= after:
            break
        if release_gate.parse_resume(comment, last_edited_at=None, **options)["status"] != "accepted":
            continue
        resume = release_gate.parse_resume(comment, last_edited_at=journal.io.release_comment_edited_at(comment),
                                           **options)
        if resume["status"] == "accepted" and (require_step or resume["step"] == identifier):
            return resume["step"], comment
    return None


def _owner_step_words(journal, owner, checklist_id, checklist, identifiers, waiting):
    for comment in reversed(journal.comments):
        if (payload(comment.get("body") or "", STEP) == waiting and trusted(rest_comment(comment), journal.bot)
                and not journal.io.release_comment_edited_at(comment)):
            after = max(checklist_id, comment["id"])
            reply = _owner_resume(journal, owner, after, checklist["seq"], waiting["id"], identifiers)
            if reply is not None:
                return reply[1]["body"]
            break
    return None


def _recover_local_record(journal, owner, checklist_id, checklist, identifiers, records, authorized, identifier, action):
    if identifier not in LOCAL_RELEASE_STEPS:
        return None
    key = journal.key(identifier, "execute")
    intent = journal.state.get_release_intent(key)
    if intent is None:
        return None
    if intent["done"]:
        record = intent["result"]
        return record if record["status"] == "done" else None

    after = max(checklist_id, intent.get("afterCommentId") or 0, intent.get("resumeCommentId") or 0)
    resume = _owner_resume(journal, owner, after, checklist["seq"], identifier, identifiers, require_step=True)
    if resume is not None:
        step, comment = resume
        if step != identifier:
            return dict(_guard_done(identifier, {"resumeCommentId": comment["id"]},
                                    "按仓库所有者的声明记为已完成"), confirmed_words=comment["body"])
        if action == "execute":
            authorized[identifier] = comment
            return None

    completed = [step for step in identifiers if records.get(step, {}).get("status") == "done"]
    allowed = identifiers[identifiers.index(identifier):identifiers.index(identifier) + 2]
    choices = " 或 ".join(f"继续发版 {checklist['seq']} 从 {step}" for step in allowed)
    reason = (f"本机步骤 {identifier} 执行中断。已完成 {'、'.join(completed) or '无'}。"
              f"请仓库所有者核对本机状态后在 issue 回复 {choices}")
    if resume is not None:
        reason = f"本机步骤 {identifier} 执行中断。已完成 {'、'.join(completed) or '无'}。"
        reason += "已收到继续指令，当前档位仍需人工执行该步"
    return dict(_guard_done(identifier, {"interrupted": True, "completedSteps": completed,
                                        "priorResumeCommentId": intent.get("resumeCommentId")}, reason),
                status="stopped")


def _execute_local_step(journal, identifier, perform, authorization, confirmed_words):
    key = journal.key(identifier, "execute")
    last_comment = max((comment["id"] for comment in journal.comments), default=0)
    fields = dict(done=False, at=journal.io.now(), result=None, afterCommentId=last_comment)
    if authorization is not None:
        fields["resumeCommentId"] = authorization["id"]
    journal.put(key, **fields)
    record = perform()
    if authorization is not None:
        record["confirmed_words"] = authorization["body"]
        record["evidence"]["resumeCommentId"] = authorization["id"]
    elif confirmed_words is not None:
        record["confirmed_words"] = confirmed_words
    journal.put(key, done=True, result=record)
    return record


def _finish_release(journal, notices=()):
    claim, io = journal.claim, journal.io
    repo, target, version = journal.repo, journal.target, journal.version
    if not journal.issue or not release_gate.VERSION_TAG.fullmatch(f"v{version}"):
        raise Stop("finishing", "发版状态缺少可核对的版本或 issue")
    release = io.released_get(repo, version)
    if release is None or release.get("target") != target or release.get("ready") is not True:
        raise Stop("finishing", "发版状态缺少此目标已就绪的 Release")

    def write_baseline():
        with claim.owned(), journal.state.lock(wait_seconds=RELEASE_STATE_WAIT):
            if journal.state.get_repo(repo).get("lastReleasedSha") != target:
                journal.state.set_repo(repo, lastReleasedSha=target)

    def mark_released():
        with claim.owned():
            if io.released_get(repo, version).get("completed") is not True:
                io.released_put(repo, version, dict(release, completed=True))

    def close_issue():
        issue = io.api(journal.issue_path)
        if not isinstance(issue, dict) or issue.get("state") not in ("open", "closed") or "pull_request" in issue:
            raise Stop("finishing", "无法核对待关闭的发版 issue")
        if issue["state"] == "open":
            io.api(journal.issue_path, "PATCH", {"state": "closed"})

    def enqueue_notices():
        with claim.owned(), journal.state.lock(wait_seconds=RELEASE_STATE_WAIT):
            enqueue_release_notice(
                journal.state,
                repo,
                journal.key("summary", "notice"),
                ["user"],
                f"{repo} v{version} 发布完成。{'；'.join(notices)}",
            )

    def effect(step, action, perform):
        def apply():
            claim.update(step=step)
            perform()

        journal.once(journal.key(step, action), apply)

    effect("last-released-sha", "write", write_baseline)
    effect("released", "complete", mark_released)
    claim.update(step="release-done")
    journal.ledger("release-done", "release_done")
    if notices:
        effect("summary-notice", "enqueue", enqueue_notices)
    claim.update(step="summary")
    summary_body = f"发布全部完成。v{version} 已完成安装与验证。\n\n目标提交 `{target}`。"
    if notices:
        summary_body += "\n\n**收尾提醒**：\n" + "\n".join(f"- {item}" for item in notices)
    journal.comment("summary", summary_body)
    effect("close-issue", "close", close_issue)
    claim.update(state="done", step=None, pause=None)


def _finish_or_pause(journal, notices=()):
    try:
        _finish_release(journal, notices=notices)
    except RELEASE_ERRORS as error:
        with journal.claim.owned() as current:
            step = current.get("step") or "finishing"
        pause = dict(step=step, reason=_release_reason(journal.io, error), at=journal.io.now(), finishing=True)
        journal.claim.pause(pause, comment=True)
        raise


def _recheck_push(io, repo, info, bot, issue, checklist_id, checklist, confirmation_id, *, batch=False):
    target, version, route = (checklist[key] for key in ("target", "version", "route"))
    policy = load_limits()
    fresh_repo = io.api(f"repos/{repo}")
    if not isinstance(fresh_repo, dict):
        raise Stop("push-tag", "推前复核读不到仓库信息")
    owner, base_ref = fresh_repo.get("owner") or {}, fresh_repo.get("default_branch")
    full_name = fresh_repo.get("full_name")
    if (repo not in release_repos(policy) or not isinstance(full_name, str)
            or release_gate.canonical_repo(full_name) != repo
            or (owner.get("id"), owner.get("type")) != (info["owner"]["id"], "User")
            or base_ref != info["default_branch"]):
        raise Stop("push-tag", "推前复核发现仓库、所有者、默认分支或试点资格已变化")
    notes = []
    # Preparation commands may have changed the first checkout. Derive the
    # current scope and permissions from a fresh copy of the pinned target.
    with io.release_checkout(repo, base_ref, target) as work, io.release_read_io(repo) as reader:
        app_id = bot.get("app_id") or reader.release_app_id(bot["app_slug"])
        previous = _release_baseline(io, repo, target, work, resuming=True)
        order = release_gate.release_order(previous["sha"], target, work.release_is_ancestor)
        if previous["sha"] is None or order["status"] != "continue":
            raise Stop("push-tag", "推前复核无法使用当前发布基线：" + (order["reason"] or previous["reason"]))
        pipeline, _, report, modules, _ = _release_plan(
            reader, repo, target, work, previous, bot, app_id, owner, policy, notes, cli_version=version, batch=batch)
        raw = read_release_level(reader, repo, target, notes)
    if report["route"] != route:
        raise Stop("push-tag", f"推前复核发现发版路线由 {route} 变为 {report['route']}："
                               + "；".join(report["reasons"]))
    steps = _target_steps(pipeline)
    _, before_reasons = final_level(route, "before", False, raw, pipeline, policy, repo=repo)
    approved_level, approved_reasons = final_level(
        route, "before", confirmation_id is not None, raw, pipeline, policy, repo=repo)
    push = next(step for step in steps if step["id"] == "push-tag")
    action, reason = decision(push, approved_level)
    if action != "execute":
        raise Stop("push-tag", "推前复核档位不足：" + "；".join([reason, *approved_reasons]))
    fresh_checklist = _release_checklist(target, version, report, modules, steps, approved_level,
                                         before_reasons, approved_reasons)
    if dict(fresh_checklist, seq=checklist["seq"]) != checklist:
        raise Stop("push-tag", "推前复核发现发版清单已变化，请续跑重新核对")
    if route != "confirm":
        return
    path = f"repos/{repo}/issues/{issue}/comments?per_page=100"
    comments = sorted(_list_response(io, path), key=lambda comment: comment["id"])
    latest_id, latest = _last_checklist(io, bot, comments)
    if (latest_id, latest) != (checklist_id, checklist):
        raise Stop("push-tag", "最新发版清单已变化，原确认失效")
    try:
        original = io.api(f"repos/{repo}/issues/comments/{confirmation_id}")
    except NotFound as error:
        raise Stop("push-tag", "找不到所有者确认原评论") from error
    if not isinstance(original, dict) or original.get("id") != confirmation_id:
        raise Stop("push-tag", "无法核对所有者确认原评论")
    result = release_gate.parse_confirmation(
        original, owner_id=owner["id"], owner_type=owner["type"], checklist_comment_id=latest_id,
        fingerprint=latest["fingerprint"], last_edited_at=io.release_comment_edited_at(original))
    if result["status"] != "accepted":
        raise Stop("push-tag", "推前复核发现发版确认失效：" + result["reason"])


def _run_target(io, repo, info, bot, limits, *, start, issue, target, tag, cli_version, confirm, dry_run, notes,
                refresh_release_token, batch=False, claim=None):
    target_only = tag is None and issue is None
    handoff_version = tag[1:] if tag is not None else None
    version, route, previous = handoff_version, "human" if tag is not None else None, None
    level, level_raw, cap_reason = None, None, None
    journal, issue_trusted = None, False
    url = release_issue_url(repo, issue)

    def outcome(code, result, reason, **extra):
        return _outcome(repo, notes, code, result, reason, issue=issue, url=url, level=level,
                        level_raw=level_raw, level_cap_reason=cap_reason, target=target, route=route,
                        version=version, previous=previous, **extra)

    base_ref, owner = info["default_branch"], info.get("owner") or {}
    if claim is not None and (claim.previous.get("state") == "finishing"
                              or (claim.previous.get("pause") or {}).get("finishing")):
        version, route = claim.previous.get("version"), claim.previous.get("route")
        if confirm is not None:
            return outcome(1, "stopped", "收尾阶段无需使用 --confirm", allow_confirm=False)
        if cli_version is not None and cli_version not in (version, f"v{version}"):
            return outcome(1, "stopped", f"--version {cli_version!r} 与收尾版本 {version} 不一致")
        try:
            claim.update(state="finishing", pause=None)
            _finish_or_pause(_ReleaseJournal(io, claim, bot, version, issue))
        except RELEASE_ERRORS as error:
            return outcome(1, "stopped", _release_reason(io, error))
        return outcome(0, "done", "发布全部完成")

    def save_record(record):
        identifier, status, reason = (record[k] for k in ("id", "status", "reason"))
        if status == "stopped":
            pause = {"step": identifier, "reason": reason, "at": io.now()}
            if record["evidence"].get("interrupted"):
                pause.update(interrupted=True, completedSteps=record["evidence"]["completedSteps"])
            evidence = claim.pause(pause)
            if evidence:
                record["evidence"]["release"] = evidence
        elif status == "waiting":
            if identifier in manual_steps:
                body = f"{repo} v{version} 需要你处理步骤 {identifier}。{reason}。发版 issue {url}。"
                with claim.owned(), claim.state.lock(wait_seconds=RELEASE_STATE_WAIT):
                    enqueue_release_notice(claim.state, repo,
                                           journal.key(identifier, "waiting", checklist["seq"]), ["user"], body)
            claim.update(state="waiting-human", step=identifier, pause=None)
        else:
            claim.update(pause=None)
            if identifier in LOCAL_RELEASE_STEPS:
                key = journal.key(identifier, "execute")
                intent = journal.state.get_release_intent(key)
                if intent is None or not intent["done"]:
                    journal.put(key, done=True, at=io.now(), result=record)
            if identifier == "record":
                journal.ledger("record", "release_record")
        if issue_trusted:
            journal.step_comment(record)

    def before_step(identifier):
        claim.before_step(io, identifier)
        if refresh_release_token is not None:
            refresh_release_token()

    try:
        if claim is not None:
            pinned_version = (start or {}).get("version")
            if claim.previous.get("state") not in IDLE_RELEASE_STATES:
                pinned_version = claim.previous.get("version") or pinned_version
                pinned_route = claim.previous.get("route")
                if handoff_version is not None and pinned_version and (
                        pinned_route != "human" or handoff_version != pinned_version):
                    raise _busy(claim.previous)
                if pinned_route == "human":
                    handoff_version = pinned_version
            if pinned_version:
                journal = _ReleaseJournal(io, claim, bot, pinned_version, issue)
                if issue is None:
                    recovered = journal.find_issue()
                    if recovered is not None:
                        issue, url = recovered
                        journal.issue = issue
        if issue is not None and start is None:
            start = _start(io.release_issue(repo, issue), bot)
        if start and (start.get("target") != target or release_gate.canonical_repo(start["repo"]) != repo):
            raise Stop("issue", "起始块的目标或仓库与记录的发版不一致")
        if start and start["route"] == "human":
            handoff_version = start["version"]
        batch = batch or bool(start and start.get("batch"))
        if handoff_version is not None:
            version, route = handoff_version, "human"
            if cli_version is not None and cli_version not in (version, f"v{version}"):
                raise _ReleaseBusy("version", f"--version {cli_version!r} 与交接版本 {version} 不一致")
        if claim is not None and target_only and claim.previous.get("state") in ("paused", "waiting-human"):
            raise _busy(claim.previous)
        handoff = handoff_version is not None
        if start and journal is not None:
            key = journal.key("issue", "open")
            intent = journal.state.get_release_intent(key)
            if intent is not None:
                if (start.get("intentKey") != key or start.get("version") != journal.version
                        or intent["done"] and intent["result"][0] != issue):
                    raise Stop("issue", "发版 issue 的起始块与创建意图不一致")
                if not intent["done"]:
                    journal.put(key, done=True, result=[issue, url])
            if claim.previous.get("state") in IDLE_RELEASE_STATES:
                claim.update(issue=issue, version=start["version"], route=start["route"])
            else:
                claim.update(issue=issue)
            issue_trusted = True
        if owner.get("type") != "User" or type(owner.get("id")) is not int or owner["id"] < 1:
            raise Stop("repo", "默认只为所有者是 User 的仓库发布，组织仓库需人工处理")
        with io.release_checkout(repo, base_ref, target) as work:
            with io.release_read_io(repo) as reader:
                app_id = bot.get("app_id") or reader.release_app_id(bot["app_slug"])
                _qualify_target(reader, repo, base_ref, target, work, app_id)
                previous = _release_baseline(io, repo, target, work, resuming=handoff or start is not None)
                order = release_gate.release_order(previous["sha"], target, work.release_is_ancestor)
                if order["status"] == "stop":
                    if issue is None and start is None:
                        if claim is not None:
                            claim.block_unstarted(order["reason"])
                        return outcome(1, "stopped", order["reason"])
                    raise Stop("order", order["reason"])
                if claim is not None and (claim.previous.get("blocked") or {}).get("target") == target:
                    claim.update(blocked=None)
                if order["status"] == "covered":
                    if claim is not None:
                        claim.update(state="covered", pause=None)
                    return outcome(0, "covered", order["reason"])
                if previous["sha"] is None and not handoff:
                    first = release_gate.next_version(None, [])
                    route = first["route"]
                    level, level_reasons = final_level(route, "before", False, "human", {}, limits, repo=repo)
                    notes.extend(level_reasons)
                    if issue is not None:
                        raise Stop("version", "续跑时未找到原发版的上次发布提交")
                    return outcome(1, "waiting", first["reasons"][0])
                pipeline, version, report, modules, entries = _release_plan(
                    reader, repo, target, work, previous, bot, app_id, owner, limits, notes,
                    cli_version=cli_version, handoff_version=handoff_version, batch=batch)
                level_raw = read_release_level(reader, repo, target, notes)
            route = report["route"]
            notes.extend(report["reasons"])
            steps = _handoff_steps(pipeline, entries) if handoff else _target_steps(pipeline)
            identifiers = [s["id"] for s in steps]
            digest = pipeline_sha256(pipeline)
            phase = "handoff" if handoff else "before"
            level, level_reasons = final_level(route, phase, False, level_raw, pipeline, limits, repo=repo)
            approved_level, approved_reasons = final_level(route, phase, True, level_raw, pipeline, limits, repo=repo)
            notes.extend(level_reasons)
            cap_reason = "；".join(level_reasons) or None
            if route == "human" and not handoff:
                reason = "本次发布需人批：" + "；".join(report["reasons"])
                if issue is not None or start is not None:
                    raise Stop("route", reason)
                return outcome(1, "waiting", reason)
            checklist = _release_checklist(target, version, report, modules, steps, approved_level,
                                           level_reasons, approved_reasons)
            manual_steps = {step["id"] for step in checklist["steps"] if step["needsUser"]} - set(RELEASE_APPROVAL_STEPS)

            def approval_reason():
                return f"等仓库所有者在 issue 回复 确认发版 {checklist['fingerprint'][:8]}"

            def decide_step(step):
                action, reason = decision(step, level)
                identifier = step["id"]
                if not release_confirmed and (handoff or (route == "confirm" and (
                        identifier in RELEASE_APPROVAL_STEPS or (action == "waiting" and identifier not in manual_steps)))):
                    return "waiting", approval_reason()
                if action == "waiting" and identifier in manual_steps and "seq" in checklist:
                    reason += f"。请仓库所有者在 issue 回复 继续发版 {checklist['seq']} 从 {identifier}，或使用 --confirm"
                return action, reason

            release_confirmed, confirmation_id = False, None
            if dry_run:
                plan = [{"id": step["id"], "at": step["at"], "status": status, "reason": reason}
                        for step in steps for status, reason in (decide_step(step),)]
                return outcome(0, "dry-run", "发布预演完成", plan=plan)

            if journal is not None and journal.version != version:
                raise Stop("version", f"重新计算的版本 {version} 与已记录的版本 {journal.version} 不一致")
            remote_record = None
            if handoff and start is None:
                remote = io.release_remote_tag(repo, version)
                remote_record = _remote_release_record(io, repo, version, target, remote, "handoff", handoff=True)
                if remote_record is None:
                    raise Stop("handoff", f"找不到远端版本 tag v{version}")
            journal = journal or _ReleaseJournal(io, claim, bot, version, issue)
            if start:
                if start["version"] != version:
                    raise Stop("version", f"重新计算的版本 {version} 与起始清单 {start['version']} 不一致")
                if (start["pipeline_sha256"], start["steps"], start["template"]) != (
                        digest, identifiers, pipeline["template"]):
                    raise Stop("checklist", "当前命令或流水线与起始发布清单不一致，已停下")
            else:
                start = {"repo": repo, "target": target, "route": route, "version": version, "commit": target,
                         "template": pipeline["template"], "level": level, "level_raw": level_raw,
                         "level_cap_reason": cap_reason, "pipeline_sha256": digest, "steps": identifiers}
                if handoff:
                    start["tagObject"] = remote_record["tagObject"]
                if batch:
                    start["batch"] = True
                claim.update(version=version, route=route, step="issue")
                issue, url = journal.open_issue(start)
                issue_trusted = True
            claim.update(issue=issue, version=version, route=route)
            if handoff:
                with claim.owned():
                    recorded = io.released_get(repo, version)
                    if recorded is None:
                        io.released_put(repo, version, dict(target=target, tagObject=start["tagObject"], pushedBy=None,
                                                            pushedAt=None, ready=False, issue=issue))
                    elif (recorded["target"], recorded["tagObject"]) != (target, start["tagObject"]):
                        raise Stop("handoff", "交接 tag 与已记录的发布不一致")
            journal.load_comments()
            checklist_id = _sync_checklist(journal, checklist)
            _report_plan(journal, checklist, report, url)

            records = _records(journal.comments, bot, identifiers)
            pending = next((step for step in steps if records.get(step["id"], {}).get("status") != "done"), None)
            local_intent = (journal.state.get_release_intent(journal.key(pending["id"], "execute"))
                            if pending and pending["id"] in LOCAL_RELEASE_STEPS else None)
            waiting = records.get(pending["id"]) if pending and pending["id"] in manual_steps else None
            can_confirm_step = (waiting and waiting["status"] == "waiting"
                                and (local_intent is None or (local_intent["done"]
                                                             and local_intent["result"]["status"] != "done")))
            if confirm is not None and not can_confirm_step:
                return outcome(1, "stopped", "当前步骤不能使用 --confirm，只能确认清单上正在等待的人工步骤",
                               allow_confirm=False)
            if route in ("confirm", "human"):
                confirmation_id = _owner_confirmation(journal, owner, checklist_id, checklist)
                release_confirmed = confirmation_id is not None
                if release_confirmed:
                    level, cap_reason = approved_level, "；".join(approved_reasons) or None
                    notes.extend(reason for reason in approved_reasons if reason not in notes)
                elif handoff:
                    claim.before_step(io, "approve")
                    claim.update(state="waiting-human", step="approve", pause=None)
                    return outcome(1, "waiting", approval_reason(), allow_confirm=False)

            confirmed_step = None
            step_words = confirm
            if step_words is None and can_confirm_step and (route == "auto" or release_confirmed):
                step_words = _owner_step_words(journal, owner, checklist_id, checklist, identifiers, waiting)
            if step_words is not None:
                if pending["by"] == "ai" and not pending["run"].startswith("ask:"):
                    confirmed_step = pending["id"]
                else:
                    record = dict(waiting, status="done", reason=None, confirmed_words=step_words)
                    claim.before_step(io, record["id"])
                    save_record(record)
                    records[pending["id"]] = record

            if records.get("record", {}).get("status") == "done":
                journal.ledger("record", "release_record")

            optional_impact = (pipeline["template"] in release_gate.AUTO_PLUGIN_TEMPLATES
                               and "impact" not in pipeline["replaced"] and "impact" not in entries)
            authorized = {}

            def recover_step(identifier, action):
                return _recover_local_record(journal, owner, checklist_id, checklist, identifiers, records,
                                             authorized, identifier, action)

            with contextlib.ExitStack() as stack:
                tag_clone, tag_object, remote_record = None, None, None

                def build_tag(step):
                    nonlocal tag_clone, tag_object
                    tag_clone = stack.enter_context(io.release_tag_checkout(repo, target))
                    local_record, tag_object = _tag_local(tag_clone, step, repo, version, issue, target)
                    return local_record

                def execute(step):
                    nonlocal remote_record
                    identifier = step["id"]
                    if identifier not in GUARDS:
                        if identifier in LOCAL_RELEASE_STEPS:
                            return _execute_local_step(
                                journal, identifier, lambda: _execute(work, step, repo, version, issue, target=target),
                                authorized.get(identifier), step_words if identifier == confirmed_step else None)
                        return _execute(work, step, repo, version, issue, target=target, optional_impact=optional_impact)
                    try:
                        if identifier == "await-release":
                            creator = io.release_creator(repo, limits) if handoff else None
                            return _guard_done(identifier, await_release(io, repo, version, target, creator=creator,
                                                                        handoff=handoff, claim=claim, issue=issue))
                        if remote_record is None:
                            remote_record = _reconcile_tag(io, repo, version, target, identifier, claim=claim)
                        if remote_record is not None:
                            return _guard_done(identifier, remote_record, "远端已有匹配的版本 tag，已对账")
                        if identifier == "tag-and-release":
                            return build_tag(step)
                        if tag_object is None:
                            # A resumed process cannot reuse clone A from the previous run.
                            rebuilt = build_tag(next(s for s in steps if s["id"] == "tag-and-release"))
                            if rebuilt["status"] != "done":
                                raise Stop(identifier, "重建本地 tag 失败：" + rebuilt["reason"])
                        _recheck_push(io, repo, info, bot, issue, checklist_id, checklist, confirmation_id, batch=batch)
                        return _guard_done(identifier, _push_tag(io, repo, version, target, tag_clone, tag_object,
                                                                 claim=claim))
                    except (ApiError, OSError, ValueError, StateLockedError) as error:
                        raise Stop(identifier, _release_reason(io, error)) from error

                record = _run_steps(io, repo, issue, steps, records, decide_step, execute,
                                    confirmed_step=confirmed_step, confirm=step_words, before_step=before_step,
                                    save_record=save_record, recover_step=recover_step)
            if record is not None:
                return outcome(1, record["status"], record["reason"], allow_confirm=record["id"] in manual_steps)
            claim.update(state="finishing", step=None, pause=None)
            notices = [step["run"] for step in steps if step["by"] == "notice"]
            _finish_or_pause(journal, notices=notices)
            return outcome(0, "done", "发布全部完成")
    except _ReleaseBusy as error:
        return outcome(1, "stopped", error.reason, allow_confirm=False)
    except RELEASE_ERRORS as error:
        reason = _release_reason(io, error)
        if claim is not None and (issue is not None or journal is not None):
            try:
                with claim.owned() as current:
                    phase = current["state"]
                    identifier = error.step if isinstance(error, Stop) else current.get("step") or "release"
                if phase == "paused":
                    recorded = current["pause"]["reason"]
                    if reason != recorded:
                        notes.append(f"无法完整记录发版暂停：{reason}")
                        reason = recorded
                elif phase != "finishing":
                    save_record(dict(_guard_done(identifier, {}, reason), status="stopped"))
            except RELEASE_ERRORS as report_error:
                notes.append("无法完整记录发版暂停：" + _release_reason(io, report_error))
        return outcome(1, "stopped", reason)
    finally:
        if claim is not None:
            claim.release_unstarted()
