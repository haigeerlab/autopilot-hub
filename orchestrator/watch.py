"""Reconcile GitHub auto-merge and CI with the local watch state."""

from datetime import datetime, timedelta
from functools import lru_cache
import hashlib
import json
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlencode

from degrade import run as degrade
from orchestrator import classify, flow, token
from orchestrator.state import IDLE_RELEASE_STATES, RELEASE_STATE_WAIT, REPAIR_LIMIT, StateLockedError
from pipeline import limits, release_gate


REPO = re.compile(r"[\w.-]+/[\w.-]+")
PR_TARGET = re.compile(rf"({REPO.pattern})(?:#(\d+))?")
ACTIVE_PRS = ("automerge-requested", "automerge-on")
TIMEOUT = timedelta(minutes=60)
RELEASE_HUMAN_TIMEOUT = timedelta(hours=24)
RELEASE_DISPATCH_DELAYS = (5, 15, 60)
RECOVERY = "重新运行 autopilot run 并通过验证"
WATCH_ERRORS = (degrade.ApiError, flow.Stop, token.TokenError, OSError, subprocess.TimeoutExpired)
RELEASE_RECOVERY_ERRORS = (*WATCH_ERRORS, ValueError)
MAIN_WORKFLOWS_CACHE_SIZE = 128


def digest(value):
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def clean_detail(value):
    value = re.sub(r"\b(?:gh[pousr]_[\w]+|github_pat_[\w]+|eyJ[\w-]+\.[\w-]+\.[\w-]+)\b", "[redacted]", value)
    return flow.defang(" ".join(value.split())[:500])


def release_error_detail(error, io=None):
    if isinstance(error, subprocess.TimeoutExpired):
        return f"本机命令超时（{error.timeout} 秒）"
    detail = str(error)
    secret = getattr(io, "token", None)
    if isinstance(secret, str) and secret:
        detail = detail.replace(secret, "[redacted]")
    return clean_detail(detail)


def pause_intent(repo, number, record, reason, recovery, *, user=False, notify=None):
    return dict(action="watch-pause-pr", repo=repo, pr=number, head=record.get("validatedHeadOid"),
                since=record.get("since"), reason=reason, recovery=recovery, user=user, notify=notify)


def pr_phase(record):
    return record.get("resumeState") if record.get("state") == "paused" else record.get("state")


def release_issue_url(repo, issue):
    return f"https://github.com/{repo}/issues/{issue}" if type(issue) is int and issue > 0 else None


def release_evidence(state, repo, version, record, *, issue=None):
    parts = [f"tag v{version}"]
    if record.get("releaseUrl"):
        parts.append(f"Release {record['releaseUrl']}")
    if record.get("runId") is not None:
        attempt = f"（attempt {record['attempt']}）" if record.get("attempt") is not None else ""
        parts.append(f"发布运行 {record['runId']}{attempt} https://github.com/{repo}/actions/runs/{record['runId']}")
    elif record.get("ready") and "runId" in record:
        parts.append("发布运行无（本地创建 Release）")
    issue = record.get("issue") or issue
    if issue is None and record.get("target"):
        # Releases recorded before issue IDs were stored can use the original creation intent.
        key = f"{repo.casefold()}:release:{record['target']}:{version}:issue:open"
        intent = state.get_release_intent(key) or {}
        if intent.get("done") and intent.get("result"):
            issue = intent["result"][0]
    url = release_issue_url(repo, issue)
    if url:
        parts.append(f"发版 issue {url}")
    return "，".join(parts)


def enqueue_release_notice(state, repo, key, targets, body, *, issue=None, release_fields=None):
    queued = False
    for target in dict.fromkeys(targets):
        added = state.enqueue_notification(target, body, f"{key}:notice:{target}", repo=repo,
                                           number=issue if target == "user" else None, release=True,
                                           release_fields=release_fields)
        queued = queued or added
    return queued


def release_order_notice_key(repo, target):
    return f"{repo}:release:{target}:order"


def record_release_block(state, repo, target, reason, *, restore=None):
    """Record a divergence and return any unstarted claim to the idle slot."""
    fields = dict(restore or {})
    with state.lock(wait_seconds=RELEASE_STATE_WAIT):
        blocked = dict(target=target, reason=reason, at=state.now().isoformat())
        body = f"{repo} 目标提交 {target}：上次发版提交与目标分叉，需人工处理。"
        queued = enqueue_release_notice(state, repo, release_order_notice_key(repo, target), ["user"], body,
                                        release_fields=dict(fields, blocked=blocked))
        if not queued and fields:
            state.set_release(repo, **fields)


def record_dispatch_failure(state, repo, target, option, returncode, detail, **fields):
    with state.lock(wait_seconds=RELEASE_STATE_WAIT):
        previous = state.get_release(repo).get("dispatchFailure") or {}
        same = (previous.get("target"), previous.get("option")) == (target, option)
        count = previous["count"] + 1 if same else 1
        fields["dispatchFailure"] = dict(target=target, option=option, returncode=returncode, detail=detail,
                                         at=state.now().isoformat(), count=count)
        if count in (1, len(RELEASE_DISPATCH_DELAYS)):
            delay = RELEASE_DISPATCH_DELAYS[count - 1]
            key = f"{repo}:release:{target}:{option}:dispatch-failure:{count}"
            body = (f"{repo} 发版派发失败（第 {count} 次，目标 {target}）。"
                    f"{detail}。至少等待 {delay} 分钟再试。")
            if enqueue_release_notice(state, repo, key, ["user"], body, release_fields=fields):
                return
        state.set_release(repo, **fields)


def enqueue_release_pause(state, repo, record, pause, *, comment=False):
    version, target, issue = (record.get(field) for field in ("version", "target", "issue"))
    step, reason = pause.get("step") or "release", pause["reason"]
    label = f"{repo} v{version}" if version else repo
    body = f"{label} 发版已暂停。步骤 {step}。{clean_detail(reason)}。"
    released = state.released_get(repo, version) if step == "verify-install" and version else None
    evidence, url = None, release_issue_url(repo, issue)
    if released is not None:
        evidence = release_evidence(state, repo, version, released, issue=issue)
        body += f"涉及的已发版本 v{version}（{evidence}）。"
    elif url:
        body += f"发版 issue {url}。"
    identity = digest(json.dumps([body, pause.get("waitingSince") or record.get("since")], ensure_ascii=False))
    key = f"{repo}:release:{target}:{version or '-'}:{step}:pause:{identity}"
    enqueue_release_notice(state, repo, key, ["user", *(record.get("notify") or [])], body,
                           issue=issue if comment else None)
    return evidence


def report_failure(state, repo, number, stage, detail, ledger, *, version=None, ledger_events=None):
    detail = clean_detail(detail)
    if stage == "release":
        repo = release_gate.canonical_repo(repo)
        record = state.released_get(repo, version)
        key = f"{repo}:release:{(record or {}).get('target', '-')}:{version}:report-failure:{digest(detail)}"
        if state.is_done(key):
            return
        evidence = (release_evidence(state, repo, version, record) if record is not None else "没有这个版本的发版记录")
        enqueue_release_notice(state, repo, key, ["user"], f"{repo} v{version} 发版问题：{detail}。{evidence}。")
        added = state.intend(key, dict(action="report-release-failure", repo=repo, version=version))
        if added or (ledger_events is not None and not any(isinstance(row, dict) and row.get("key") == key
                                                          for row in ledger_events(strict=True))):
            ledger(dict(event="release_failure_reported", repo=repo, version=version, pr=number, key=key,
                        detail=detail, evidence=evidence, at=state.now().isoformat()))
        state.mark_done(key)
        return
    target = f"{repo}#{number}" if number else repo
    recovery = f"解决「{stage}」的问题后重试该步骤"
    record = state.get_pr(repo, number) or {}
    cycle = record.get("resumeCount", 0)
    head = record.get("validatedHeadOid") or "-"
    fingerprint = digest(json.dumps([stage, detail, record.get("since"), cycle]))
    key = f"{repo}:{number}:{head}:report-failure:{fingerprint}"
    if state.is_done(key):
        return
    if state.intend(key, dict(action="report-failure", repo=repo, pr=number)):
        ledger(dict(event="watch-intent", action="report-failure", repo=repo, pr=number, key=key,
                    at=state.now().isoformat()))
    resume_state = record.get("resumeState") if record.get("state") == "paused" else None
    if record.get("state") in ACTIVE_PRS:
        state.intend(key + ":close", pause_intent(repo, number, record, stage, recovery))
        resume_state = record["state"]
    state.enqueue_notification("user", f"{target} 已暂停。{stage} 失败：{detail}。{recovery}。",
                               key + ":user", repo=repo, number=number or None)
    state.pause_pr(repo, number, stage, recovery, detail=detail, resumeState=resume_state)
    state.mark_done(key)


def resume(state, repo, number):
    if number is None:
        state.resume(repo)
        return
    pr = state.get_pr(repo, number)
    if pr and pr.get("state") == "paused":
        # Restore local inspection only. Opening a new GitHub queue requires run to validate it again.
        state.set_pr(repo, number, state=pr.get("resumeState") or "handed-to-user", pause=None,
                     resumeState=None, resumeCount=pr.get("resumeCount", 0) + 1)


def pages(payload, field):
    """Flatten object pages returned by LocalIO.api(… --paginate)."""
    payload = payload if isinstance(payload, list) else [payload]
    if any(not isinstance(page, dict) or not isinstance(page.get(field), list) for page in payload):
        raise degrade.ApiError(f"GitHub 返回的 {field} 数据不完整")
    rows = [row for page in payload for row in page[field]]
    if any(not isinstance(row, dict) for row in rows):
        raise degrade.ApiError(f"GitHub 返回的 {field} 条目不完整")
    return rows


def checked_run(run):
    if (not isinstance(run, dict) or type(run.get("id")) is not int
            or type(run.get("run_attempt", 1)) is not int or run.get("run_attempt", 1) < 1
            or not isinstance(run.get("head_sha"), str) or not run["head_sha"] or not run.get("status")):
        raise degrade.ApiError("GitHub 返回的 CI 运行数据不完整")
    return run


def timestamp(stamp):
    try:
        when = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
        if when.utcoffset() is not None:
            return when
    except (AttributeError, ValueError):
        pass
    raise degrade.ApiError("GitHub 或 watch 状态缺少有效时间")


def main_run_records(repo, records):
    for key, record in records.items():
        name, run_id, attempt = key.rsplit(":", 2)
        if name.casefold() == repo and record.get("event") == "push":
            yield (int(run_id), int(attempt)), record


def main_run_blocks_release(record):
    return bool(record.get("pause")) or record.get("state") in ("paused", "red-classified", "rerun")


def main_run_recovery(io, repo, records, *, main_workflows_cache=None):
    """Match a failed attempt against later successful attempts in the same history."""
    successes = sorted(((key, row) for key, row in records if row.get("state") == "green"), reverse=True)

    @lru_cache(maxsize=None)
    def ancestor(older, newer):
        return older == newer or io.release_is_ancestor(repo, older, newer)

    @lru_cache(maxsize=None)
    def main_workflows(target):
        if main_workflows_cache is None:
            return io.release_main_workflows(repo, target)
        key = repo, target
        if key not in main_workflows_cache:
            names = io.release_main_workflows(repo, target)
            if len(main_workflows_cache) >= MAIN_WORKFLOWS_CACHE_SIZE:
                main_workflows_cache.pop(next(iter(main_workflows_cache)))
            main_workflows_cache[key] = names
        return main_workflows_cache[key]

    @lru_cache(maxsize=None)
    def workflow_name(run_id):
        return io.release_workflow_name(repo, run_id)

    def recovered(failed_key, failure):
        workflow_id = failure.get("workflow_id")
        for key, success in successes:
            if key[0] == failed_key[0]:
                later = key[1] > failed_key[1]
            elif failure.get("startedAt") and success.get("startedAt"):
                later = (timestamp(success["startedAt"]), key) > (timestamp(failure["startedAt"]), failed_key)
            else:
                later = key > failed_key
            if not later or (workflow_id is not None and success.get("workflow_id") != workflow_id):
                continue
            if not ancestor(failure["headSha"], success["headSha"]):
                continue
            if workflow_id is None:
                name = success.get("workflow_name") or workflow_name(key[0])
                if not name or name not in main_workflows(success["headSha"]):
                    continue
            return True
        return False

    return recovered


def release_guard(state, repo, io, *, main_workflows_cache=None, recovery_error=None):
    """Return the first active watch hold on a release, or None."""
    repo = release_gate.canonical_repo(repo)

    def snapshot():
        data = state.read()
        record = data["repos"].get(repo, {})
        return data["frozen"], record.get("narrowed"), record.get("pause"), list(main_run_records(repo, data["runs"]))

    inputs = snapshot()
    issues_checked = False
    while True:
        frozen, narrowed, paused, runs = inputs
        if frozen:
            return "冻结状态尚未解除"
        if narrowed:
            return "收紧状态尚未解除"
        if paused:
            return "巡检暂停：" + (paused.get("reason") or "仓库巡检出错")

        recovered = main_run_recovery(io, repo, runs, main_workflows_cache=main_workflows_cache)
        for (run_id, attempt), run in runs:
            if not main_run_blocks_release(run):
                continue
            try:
                if recovered((run_id, attempt), run):
                    continue
            except RELEASE_RECOVERY_ERRORS as error:
                if recovery_error is not None:
                    recovery_error(io, repo, run_id, attempt, error)
            workflow = run.get("workflow_id") or "主 CI（旧记录）"
            reason = (run.get("pause") or {}).get("reason") or run.get("reason") or "主干运行未通过"
            return f"工作流 {workflow} 的运行 {run_id}/{attempt} 尚无后继成功：{reason}"

        if not issues_checked:
            issues = flow.active_degrade_issues(io, repo)
            if issues:
                numbers = "、".join(f"#{issue['number']}" for issue in issues if type(issue["number"]) is int)
                return "降级 issue 尚未关闭" + (f"（{numbers}）" if numbers else "")
            issues_checked = True
        # Watch can record a new hold while a remote read is in flight.
        latest = snapshot()
        if latest == inputs:
            return None
        inputs = latest


class Watch:
    """Inspect PRs and CI under the watch lock, then dispatch releases outside it."""

    def __init__(self, state, config, io_for, *, followups, disable_automerge, narrow, ledger, ledger_events,
                 spawn_release, main_workflows_cache):
        self.state = state
        self.config = config
        self.io_for = io_for
        self.followups = followups
        self.disable_automerge = disable_automerge
        self.narrow = narrow
        self.ledger = ledger
        self.spawn_release = spawn_release
        self.main_workflows_cache = main_workflows_cache
        self.release_recovery_failed = set()
        self.logged = {row.get("key") for row in ledger_events() if isinstance(row, dict)}
        self.failed = False

    def event(self, key, event, **fields):
        if key not in self.logged:
            self.ledger(dict(key=key, event=event, at=self.state.now().isoformat(), **fields))
            self.logged.add(key)

    def intent(self, key, action, repo, **fields):
        self.state.intend(key, dict(action=action, repo=repo, **fields))
        self.event(key, "watch-intent", action=action, repo=repo, **fields)

    def effect(self, key, action, repo, perform, **fields):
        if not self.state.is_done(key):
            self.intent(key, action, repo, **fields)
            perform()
            self.state.mark_done(key)

    def notice(self, key, repo, number, target, body):
        if target:
            self.state.enqueue_notification(target, body, f"{key}:notice:{target}", repo=repo, number=number)

    def paused(self, reason, recovery):
        return dict(reason=reason, recovery=recovery, at=self.state.now().isoformat())

    def error(self, repo, stage, exc, *, io=None, number=None, subject=None):
        self.failed = True
        if isinstance(exc, subprocess.TimeoutExpired):
            detail = "本机命令超时"
        else:
            detail = str(exc)
            if io and getattr(io, "token", None):
                detail = detail.replace(io.token, "[redacted]")
        detail = clean_detail(detail)
        recovery = f"核对「{stage}」及其调用权限后重试"
        reason = f"{stage} 失败：{detail}"
        key = f"{repo}:{subject or number or 'repo'}:-:watch-error:{digest(reason)}"
        self.event(key, "watch-error", repo=repo, pr=number, detail=reason)
        label = f"{repo}#{number}" if number else repo
        self.notice(key, repo, number, "user", f"{label} 已暂停。{reason}。{recovery}。")
        return reason, recovery

    def prepare_pr_pause(self, repo, number, pr, key, reason, recovery, *, user=False, session=False):
        key = self.next_key(key)
        intent = pause_intent(repo, number, pr, reason, recovery, user=user, notify=pr.get("notify") if session else None)
        self.intent(key, **intent)
        return key, self.state.pending_intents()[key]

    def pr_pause(self, io, repo, number, pr, key, reason, recovery, *, user=False, session=False):
        self.finish_pr_pause(io, *self.prepare_pr_pause(repo, number, pr, key, reason, recovery,
                                                       user=user, session=session))

    def finish_pr_pause(self, io, key, intent):
        repo, number = intent["repo"], intent["pr"]
        pr = self.state.get_pr(repo, number) or {}
        if (pr.get("validatedHeadOid"), pr.get("since")) == (intent["head"], intent["since"]):
            self.event(key, "watch-intent", **intent)
            try:
                self.disable_automerge(io, repo, number)
            except WATCH_ERRORS as exc:
                reason, recovery = self.error(repo, "关闭自动合并", exc, io=io, number=number)
                self.state.pause_pr(repo, number, reason, recovery, resumeState=pr_phase(pr))
                return  # Keep the original intent for the next round.
            if pr.get("state") not in ("handed-to-user", "merged", "post-merge-done"):
                body = f"{repo}#{number} 已关闭自动合并并暂停。{intent['reason']}。恢复条件：{intent['recovery']}。"
                if intent["user"]:
                    self.notice(key, repo, number, "user", body)
                self.notice(key, repo, number, intent["notify"], body)
                self.state.pause_pr(repo, number, intent["reason"], intent["recovery"], resumeState=None)
                self.finish_enable(repo, number)
        self.state.mark_done(key)

    def pause_pr_error(self, io, repo, number, reason, recovery):
        record = self.state.get_pr(repo, number) or {}
        phase = pr_phase(record)
        close = None
        pending = any((intent.get("action"), intent.get("repo"), intent.get("pr")) == (
            "watch-pause-pr", repo, number) for intent in self.state.pending_intents().values())
        if not pending and phase != "merged" and record.get("validatedHeadOid"):
            key = f"{repo}:{number}:{record['validatedHeadOid']}:{record.get('since')}:watch-error"
            close = self.prepare_pr_pause(repo, number, record, key, reason, recovery)
        resume_state = phase if phase == "merged" else None
        if (close or pending) and phase in ACTIVE_PRS:
            resume_state = phase
        self.state.pause_pr(repo, number, reason, recovery, resumeState=resume_state)
        if close and io is not None:
            try:
                self.finish_pr_pause(io, *close)
            except WATCH_ERRORS:
                pass  # The pause intent remains until the queue can be checked.

    def finish_enable(self, repo, number):
        for key in flow.pending_automerge_intents(self.state, repo, number):
            self.state.mark_done(key)

    def next_key(self, prefix):
        key = prefix
        generation = 0
        while self.state.is_done(key):
            generation += 1
            key = f"{prefix}:{generation}"
        return key

    def close_queued(self, io, repo, group, reason):
        queued = io.api(f"repos/{repo}/pulls?state=open&per_page=100")
        if not isinstance(queued, list) or any(not isinstance(pr, dict) or type(pr.get("number")) is not int
                                                for pr in queued):
            raise degrade.ApiError("GitHub 返回的开放 PR 列表不完整")
        pending = {detail["pr"]: key for key, detail in self.state.pending_intents().items()
                   if detail.get("action") == "watch-disable" and detail.get("group") == group}
        live = {pr["number"]: pr for pr in queued if pr.get("auto_merge") is not None}
        errors = []
        for number in sorted(live.keys() | pending.keys()):
            pr = live.get(number, {})
            head = (pr.get("head") or {}).get("sha", "-")
            key = pending.get(number)
            if key is None:
                request = digest(json.dumps(pr["auto_merge"], sort_keys=True))[:16]
                prefix = f"{repo}:{number}:{head}:disable:{group}:{request}"
                # A fresh remote queue may be opened while the hold remains active.
                key = self.next_key(prefix)

            def close():
                self.disable_automerge(io, repo, number)
                record = self.state.get_pr(repo, number) or {}
                if record.get("state") in ACTIVE_PRS:
                    self.state.pause_pr(repo, number, reason, RECOVERY, resumeState=None)
                    self.finish_enable(repo, number)
                self.event(key + ":closed", "watch-automerge-closed", repo=repo, pr=number, reason=reason)

            try:
                self.effect(key, "watch-disable", repo, close, pr=number, group=group)
            except WATCH_ERRORS as exc:
                errors.append(exc)
        if errors:
            raise errors[0]

    def verified(self, io, repo, head):
        statuses = io.api(f"repos/{repo}/commits/{head}/statuses?per_page=100")
        if not isinstance(statuses, list) or any(not isinstance(row, dict) for row in statuses):
            raise degrade.ApiError("GitHub 返回的提交状态明细数据不完整")
        # GitHub returns statuses in reverse chronological order.
        status = next((row for row in statuses if row.get("context") == flow.VERIFIED), {})
        creator = status.get("creator")
        bot = io.bot_identity()
        if (not bot or not isinstance(creator, dict) or creator.get("type") != "Bot"
                or creator.get("id") != bot["id"]):
            return {}
        return status

    def inspect_pr(self, io, repo, number, record):
        pr = io.api(f"repos/{repo}/pulls/{number}")
        if not isinstance(pr, dict):
            raise degrade.ApiError("GitHub 返回的 PR 数据不完整")
        head = record.get("validatedHeadOid")
        key = f"{repo}:{number}:{head or '-'}:{record.get('since', '-')}"
        if record["state"] != "merged":
            live_head = (pr.get("head") or {}).get("sha")
            status = self.verified(io, repo, head) if head and live_head == head else {}
            if live_head != head or status.get("state") != "success":
                if live_head != head:
                    reason = f"PR 的 head 已变化，已验证提交 `{head or '未知'}`，新 head `{live_head or '未知'}`"
                else:
                    reason = f"{flow.VERIFIED} 未通过"
                self.pr_pause(io, repo, number, record, key + ":invalid", reason, RECOVERY, user=True, session=True)
                return
            if pr.get("merged"):
                self.state.set_pr(repo, number, state="merged", mergeCommitOid=pr.get("merge_commit_sha"),
                                  evidenceUrl=status.get("target_url"))
            else:
                queue = pr.get("auto_merge")
                since = record.get("since") or (queue or {}).get("enabled_at")
                if since and self.state.now() - timestamp(since) > TIMEOUT:
                    self.pr_pause(io, repo, number, record, key + ":queue-timeout", "自动合并已等待超过 60 分钟",
                                  RECOVERY, user=True, session=True)
                    return
                if queue is None:
                    if record["state"] == "automerge-requested":
                        # Run may still be between persisting its request and opening the queue.
                        return
                    self.pr_pause(io, repo, number, record, key + ":queue-missing", "GitHub 上已没有自动合并请求",
                                  RECOVERY, session=True)
                    return
                if record["state"] == "automerge-requested":
                    self.state.set_pr(repo, number, state="automerge-on")
                self.finish_enable(repo, number)
                self.inspect_pr_ci(io, repo, number, record)
                return

        self.finish_enable(repo, number)
        post_key = f"{repo}:{number}:{head}:post-merge"
        self.intent(post_key, "watch-post-merge", repo, pr=number)

        def label():
            if not any(label.get("name") == flow.AUTO_MERGED for label in pr.get("labels", [])):
                io.api(f"repos/{repo}/issues/{number}/labels", "POST", {"labels": [flow.AUTO_MERGED]})

        self.effect(post_key + ":label", "watch-label-merged", repo, label, pr=number)

        def follow():
            def issue_api(path, method="GET", body=None):
                if method == "GET":
                    return io.api(path)
                payload = digest(json.dumps([path, method, body], sort_keys=True))
                key = self.next_key(f"{post_key}:followup-write:{payload}")
                self.intent(key, "watch-write-followup", repo, pr=number, postMerge=post_key)
                result = io.api(path, method, body)
                self.state.mark_done(key)
                return result

            result = self.followups(io, repo, number, pr, head=head, issue_api=issue_api)
            if result["failed"]:
                raise degrade.ApiError("合并后的跟进 issue 有条目尚未写入")
            for key, intent in self.state.pending_intents().items():
                if intent.get("postMerge") == post_key:
                    self.state.mark_done(key)  # The followups reader found these writes on GitHub.

        self.effect(post_key + ":followups", "watch-open-followups", repo, follow, pr=number)
        self.event(post_key + ":done", "watch-post-merge-done", repo=repo, pr=number, head=head)
        self.state.set_pr(repo, number, state="post-merge-done", pause=None, resumeState=None)
        self.state.mark_done(post_key)

    def inspect_prs(self):
        # Reconcile a run killed between its intent write and the PR record write.
        for detail in self.state.pending_intents().values():
            if detail.get("action") == "enable-automerge":
                repo, number = detail["repo"], detail["pr"]
                record = self.state.get_pr(repo, number)
                if record is None or (detail.get("since") or "") > (record.get("since") or ""):
                    fields = {k: v for k, v in detail.items() if k not in ("action", "repo", "pr")}
                    self.state.set_pr(repo, number, state="automerge-requested", pause=None, **fields)

        pending = {(i["repo"], i["pr"]): (key, i) for key, i in self.state.pending_intents().items()
                   if i.get("action") == "watch-pause-pr"}
        for target, record in self.state.read()["prs"].items():
            repo, number = target.rsplit("#", 1)
            number = int(number)
            phase = record["state"]
            close = pending.get((repo, number))
            if not close and phase not in (*ACTIVE_PRS, "merged"):
                continue
            io = None
            try:
                io = self.io_for(repo)
                if close:
                    self.finish_pr_pause(io, *close)
                else:
                    self.inspect_pr(io, repo, number, record)
            except WATCH_ERRORS as exc:
                reason, recovery = self.error(repo, "PR 巡检", exc, io=io, number=number)
                self.pause_pr_error(io, repo, number, reason, recovery)

    def action_runs(self, io, repo, *, cursor=None, **filters):
        """Fetch newest-first pages until there are no runs newer than the cursor."""
        path = f"repos/{repo}/actions/runs"
        params = filters
        page, page_size = 1, 100
        fields = {"branch": "head_branch"}
        while True:
            query = urlencode(dict(params, per_page=page_size, page=page))
            result = io.api(f"{path}?{query}", paginate=False)
            if page == 1 and params and isinstance(result, dict) and result.get("total_count", 0) >= 1000:
                # GitHub caps filtered Actions searches at 1000 results.
                params = {}
                continue
            rows = pages(result, "workflow_runs")
            for run in rows:
                run = checked_run(run)
                if cursor is not None and run["id"] <= cursor:
                    return
                if all(run.get(fields.get(key, key)) == value for key, value in filters.items()):
                    yield run
            if len(rows) < page_size:
                return
            page += 1

    def list_runs(self, io, repo, **filters):
        return sorted(self.action_runs(io, repo, **filters),
                      key=lambda run: (run["id"], run.get("run_attempt", 1)))

    def reconcile_reruns(self, io, repo, event, number=None, head=None):
        for key, intent in self.state.pending_intents().items():
            if (intent.get("action"), intent.get("repo"), intent.get("trigger"), intent.get("pr")) != (
                    "watch-rerun", repo, event, number):
                continue
            if head is not None and head != intent["head"]:
                self.state.mark_done(key)
                continue
            run_id, attempt = intent["run_id"], intent["attempt"]
            live = checked_run(io.api(f"repos/{repo}/actions/runs/{run_id}"))
            if live.get("run_attempt", 1) > attempt or live["status"] != "completed":
                self.state.set_run(repo, run_id, attempt, **dict(intent["fields"], state="rerun"))
                self.state.mark_done(key)

    def inspect_pr_ci(self, io, repo, number, record):
        head = record["validatedHeadOid"]
        self.reconcile_reruns(io, repo, "pull_request", number, head)
        for run in self.list_runs(io, repo, event="pull_request", head_sha=head):
            linked = run.get("pull_requests") or []
            if linked and not any(item.get("number") == number for item in linked):
                continue
            if self.inspect_ci_run(io, repo, run, number=number, pr_record=record) == "paused":
                break

    def inspect_ci_run(self, io, repo, summary, *, number=None, pr_record=None, base=None, queue_release=False):
        run_id, attempt = summary["id"], summary.get("run_attempt", 1)
        old = self.state.get_run(repo, run_id, attempt) or {}
        if old.get("state") not in (None, "pending") and not old.get("retry"):
            return old["state"]

        fields = dict(event=summary["event"], headSha=summary["head_sha"], pr=number, reruns=attempt - 1)
        if summary.get("workflow_id") is not None:
            fields["workflow_id"] = summary["workflow_id"]
        try:
            run = checked_run(io.api(f"repos/{repo}/actions/runs/{run_id}"))
            if (run["id"], run.get("event"), run["head_sha"]) != (run_id, summary["event"], summary["head_sha"]):
                raise degrade.ApiError("CI 运行的标识、事件或提交已变化")
            attempt = run.get("run_attempt", 1)
            old = self.state.get_run(repo, run_id, attempt) or {}
            if old.get("state") not in (None, "pending") and not old.get("retry"):
                return old["state"]

            key = f"{repo}:{run_id}:{attempt}:{run['head_sha']}"
            fields.update(reruns=attempt - 1, retry=False, pause=None)
            if run.get("workflow_id") is not None:
                fields["workflow_id"] = run["workflow_id"]
            if base:
                fields.update(workflow_name=run.get("name"),
                              startedAt=run.get("run_started_at") or run.get("created_at"))
            result = self.classify_ci(io, repo, run, key, fields, number, pr_record, base)
            if queue_release and result == "green":
                # A pending run may already be behind the cursor. Persist its candidate before marking it terminal.
                self.state.enqueue_release_candidate(repo, run["head_sha"].lower())
            self.state.set_run(repo, run_id, attempt, **fields, state=result)
            return result
        except WATCH_ERRORS as exc:
            reason, recovery = self.pause_run_error(io, repo, run_id, attempt, fields, exc)
            # A PR pause requires an explicit resume or a new successful run. Main can safely catch up.
            if pr_record is not None:
                self.pause_pr_error(io, repo, number, reason, recovery)
                return "paused"
            return "retry"

    def pause_run_error(self, io, repo, run_id, attempt, fields, exc):
        record = self.state.get_run(repo, run_id, attempt) or {}
        thread = record.get("degradeIssue") or fields.get("pr")
        reason, recovery = self.error(repo, "CI 巡检", exc, io=io, number=thread, subject=f"{run_id}:{attempt}")
        self.state.set_run(repo, run_id, attempt, **dict(fields, state="paused", retry=True,
                                                         pause=self.paused(reason, recovery)))
        return reason, recovery

    def classify_ci(self, io, repo, run, key, fields, number, pr, base):
        run_id, head = run["id"], run["head_sha"]
        attempt = run.get("run_attempt", 1)
        conclusion = run.get("conclusion")
        notify = pr.get("notify") if pr else (self.repo_settings(repo).get("notify") if base else None)
        complete = run["status"] == "completed"
        started = run.get("run_started_at") or run.get("created_at")
        ended = run.get("updated_at") if complete else self.state.now().isoformat()
        if conclusion == "timed_out" or (ended and timestamp(ended) - timestamp(started) > TIMEOUT):
            if base:
                self.link_main_pr(io, repo, run["head_sha"], base, fields)
            return self.pause_ci(io, repo, fields["pr"], pr, key, fields, "CI 运行超过 60 分钟", RECOVERY if pr else
                                 "检查运行后重新触发主干 CI", notify=notify if pr else None)
        if not complete:
            return "pending"
        if conclusion == "success":
            rerun = classify.classify_rerun(run)
            if rerun:
                fields.update(classification=rerun[0], reason=rerun[1])
            if base:
                fields.update(self.main_evidence(io, repo, run, base))
            return "green"
        if conclusion in ("cancelled", "skipped", "neutral"):
            fields["conclusion"] = conclusion
            return "red-classified"

        jobs = []
        if conclusion != "startup_failure":
            # The attempt-specific endpoint avoids reading a different job set if a rerun starts concurrently.
            jobs = pages(io.api(f"repos/{repo}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"), "jobs")
        category, reason = classify.classify_failure(run, jobs)
        fields.update(classification=category, reason=reason)
        if category == "env" and attempt <= 2:
            rerun_key = key + ":rerun"
            self.intent(rerun_key, "watch-rerun", repo, trigger=run["event"], head=head,
                        pr=number, run_id=run_id, attempt=attempt, fields=dict(fields, reruns=attempt))
            if not self.state.is_done(rerun_key):
                live = checked_run(io.api(f"repos/{repo}/actions/runs/{run_id}"))
                if live.get("run_attempt", 1) == attempt and live["status"] == "completed":
                    io.api(f"repos/{repo}/actions/runs/{run_id}/rerun-failed-jobs", "POST")
                self.state.set_run(repo, run_id, attempt, **dict(fields, state="rerun", reruns=attempt))
                self.state.mark_done(rerun_key)
            fields["reruns"] = attempt
            return "rerun"
        if category in ("config", "env"):
            if base:
                self.link_main_pr(io, repo, head, base, fields)
            if category == "config":
                reason = f"CI 配置错误：{reason}"
                recovery = "由用户批准并合并 CI 配置修复后重新验证"
                if pr is None:
                    notify = notify or (self.state.get_pr(repo, fields.get("pr")) or {}).get("notify")
            else:
                reason = f"CI 已重跑两次仍失败：{reason}"
                recovery = RECOVERY if pr else "处理 CI 环境问题后重新触发主干 CI"
            return self.pause_ci(io, repo, fields["pr"], pr, key, fields, reason, recovery,
                                 notify=notify if category == "config" else None)

        if pr:
            repair_key = f"check:{run.get('name') or run.get('workflow_id') or 'CI'}"
            commits = self.state.record_failure(repo, number, repair_key, head)
            if len(commits) >= REPAIR_LIMIT:
                reason = (f"同一原因修了两次仍失败：{repair_key}。已试过 {'、'.join(commits)}。"
                          "可继续修复并重新验证、修订方案后重新确认，或交用户手工处理")
                return self.pause_ci(io, repo, number, pr, key, fields, reason, "用户决定")
            self.notice(key, repo, number, notify or "user",
                        f"{repo}#{number} 的 CI 测试失败。{reason}。请分析代码或用例。{run.get('html_url', '')}")
        else:
            incident = key + ":main-red"
            self.intent(incident, "watch-main-red", repo, run_id=run_id, attempt=attempt, base=base,
                        run_url=run.get("html_url"), fields=fields)
            fields.update(self.finish_main_red(io, incident, self.state.pending_intents()[incident]))
        return "red-classified"

    def pause_ci(self, io, repo, number, pr, key, fields, reason, recovery, *, notify=None):
        if pr:
            self.pr_pause(io, repo, number, pr, key + ":pause", reason, recovery, user=True, session=bool(notify))
        else:
            body = f"{repo} 的主干 CI 已暂停。{reason}。{recovery}。" + self.main_release_evidence(
                io, repo, fields["headSha"])
            self.notice(key, repo, number, "user", body)
            self.notice(key, repo, number, notify, body)
        fields["pause"] = self.paused(reason, recovery)
        return "paused"

    def repo_settings(self, repo):
        repos = self.config.get("repos")
        settings = repos.get(repo) if isinstance(repos, dict) else None
        return settings if isinstance(settings, dict) else {}

    def auto_release_enabled(self, repo):
        """Return whether green main pushes queue automatic release candidates for `repo`."""
        settings = self.repo_settings(repo)
        if "autoRelease" in settings:
            return settings.get("autoRelease") is not False
        repos = self.config.get("repos")
        if isinstance(repos, dict):
            key = release_gate.canonical_repo(repo)
            matched = next(
                (v for k, v in repos.items() if isinstance(v, dict) and release_gate.canonical_repo(k) == key),
                None,
            )
            if isinstance(matched, dict) and "autoRelease" in matched:
                return matched.get("autoRelease") is not False
        return self.config.get("autoRelease", True) is not False

    def main_pr(self, io, repo, head, base):
        candidates = io.api(f"repos/{repo}/commits/{head}/pulls?per_page=100") or []
        # Match the merge commit to avoid linking a PR that later picked up the same commit.
        return next((pr for pr in candidates if pr.get("merge_commit_sha") == head
                     and (pr.get("base") or {}).get("ref") == base), None)

    def link_main_pr(self, io, repo, head, base, fields):
        pr = self.main_pr(io, repo, head, base)
        if pr:
            fields.update(pr=pr["number"], prUrl=pr.get("html_url"))

    def main_evidence(self, io, repo, run, base):
        head = run["head_sha"]
        pr = self.main_pr(io, repo, head, base)
        if pr is None:
            return {}
        number = pr["number"]
        record = self.state.get_pr(repo, number) or {}
        pr_head = (pr.get("head") or {}).get("sha")
        validated_head = record.get("validatedHeadOid") or pr_head
        fields = dict(pr=number, prUrl=pr.get("html_url"))
        if not validated_head or validated_head != pr_head:
            return fields
        evidence = record.get("evidenceUrl") if record.get("mergeCommitOid") == head else None
        if not evidence:
            status = self.verified(io, repo, validated_head)
            if status.get("state") != "success":
                return fields
            evidence = status.get("target_url")
        fields.update(validatedHeadOid=validated_head, evidenceUrl=evidence)
        return fields

    def degrade_issue(self, io, repo, key, candidate, run_id, attempt):
        effect_key = key + ":issue"
        if self.state.is_done(effect_key):
            return self.state.get_run(repo, run_id, attempt)["degradeIssue"]
        pending = effect_key in self.state.pending_intents()
        self.intent(effect_key, "watch-open-degrade", repo, run_id=run_id, attempt=attempt)
        number = degrade.open_degrade_keys(io.api, repo).get(("main-red", candidate["ref"]))
        marker = flow.block("autopilot-watch-degrade", {"key": digest(effect_key)})
        if number is None and pending:
            closed = io.api(f"repos/{repo}/issues?labels={degrade.DEGRADE_LABEL}&state=all&per_page=100") or []
            bot = io.bot_identity()
            number = next((issue["number"] for issue in closed if flow.bot_issue(issue, bot)
                           and marker in (issue.get("body") or "")), None)
        if number is None:
            issue = io.api(f"repos/{repo}/issues", "POST", {
                "title": f"autopilot 降级：main-red（{candidate['ref'][:12]}）",
                "body": degrade.issue_body(repo, candidate) + "\n" + marker,
                "labels": [degrade.DEGRADE_LABEL],
            })
            number = (issue or {}).get("number")
            if type(number) is not int:
                raise degrade.ApiError("GitHub 未确认降级 issue 已创建")
        self.state.set_run(repo, run_id, attempt, degradeIssue=number)
        self.state.mark_done(effect_key)
        return number

    def main_release_evidence(self, io, repo, head):
        candidates = []
        for version, release in self.state.released_versions(repo).items():
            if release.get("ready") is True and release.get("target"):
                parsed = release_gate.parse_version_tag(f"v{version}")
                if parsed is not None:
                    candidates.append((parsed, version, release))
        for _, version, release in sorted(candidates, reverse=True):
            target = release["target"]
            if target == head or io.release_is_ancestor(repo, target, head):
                return f"涉及的已发版本 v{version}（{release_evidence(self.state, repo, version, release)}）。"
        return ""

    def finish_main_red(self, io, key, intent):
        repo, run_id, attempt, base = (intent[field] for field in ("repo", "run_id", "attempt", "base"))
        fields = dict(intent["fields"])
        head = fields["headSha"]
        source = f"{run_id}:{attempt}"
        self.effect(key + ":hold", "watch-narrow-repo", repo,
                    lambda: self.state.narrow_repo(repo, "main-red", source), run_id=run_id)
        self.close_queued(io, repo, key, "主干 CI 测试失败，仓库已收紧")
        self.link_main_pr(io, repo, head, base, fields)
        candidate = dict(reason="main-red", level="L2", ref=head, evidence=[fields.get("prUrl"), intent["run_url"]])
        number = self.degrade_issue(io, repo, key, candidate, run_id, attempt)
        self.effect(key + ":narrow", "watch-open-narrow-pr", repo,
                    lambda: self.narrow(io, repo, base, number, self.state), issue=number)
        self.notice(key, repo, number, "user",
                    f"{repo} 的主干 CI 测试失败，已收紧仓库并关闭排队的自动合并。"
                    f"请查看降级 issue https://github.com/{repo}/issues/{number}。"
                    + self.main_release_evidence(io, repo, head))
        self.state.set_run(repo, run_id, attempt, **fields, state="red-classified")
        self.state.mark_done(key)
        return fields

    def inspect_main(self, io, repo):
        canonical = release_gate.canonical_repo(repo)
        pilot = canonical in limits.release_repos(limits.load_limits())
        cursor = self.state.get_cursor(repo)
        if cursor is not None:
            for key, intent in self.state.pending_intents().items():
                if intent.get("action") == "watch-main-red" and intent.get("repo") == repo:
                    try:
                        self.finish_main_red(io, key, intent)
                    except WATCH_ERRORS as exc:
                        self.pause_run_error(io, repo, intent["run_id"], intent["attempt"], intent["fields"], exc)
                        return cursor
            self.reconcile_reruns(io, repo, "push")
        base = (io.api(f"repos/{repo}") or {}).get("default_branch")
        if not base:
            raise degrade.ApiError("GitHub 未返回默认分支")
        main_runs = self.action_runs(io, repo, cursor=cursor, event="push", branch=base)
        if cursor is None:
            latest = next(main_runs, None)
            # An empty history still establishes a starting point for the next push.
            cursor = latest["id"] if latest else 0
            self.event(f"{repo}:main-cursor:{cursor}", "watch-main-cursor", repo=repo, cursor=cursor,
                       detail="首次巡检，从此处开始")
            return cursor
        runs = list(main_runs)
        records = self.state.read()["runs"]
        known = {}
        for key, record in records.items():
            if key.startswith(repo + ":") and record.get("event") == "push":
                _, run_id, attempt = key.rsplit(":", 2)
                known[int(run_id)] = max(known.get(int(run_id), 0), int(attempt))
        # A run can still be in flight while newer IDs are observed.
        listed = {run["id"] for run in runs}
        recovery = None
        for run_id, attempt in known.items():
            record = records[f"{repo}:{run_id}:{attempt}"]
            if run_id in listed:
                continue
            pending = record.get("state") in ("pending", "rerun") or record.get("retry")
            if not pending:
                if not pilot or not main_run_blocks_release(record):
                    continue
                try:
                    if recovery is None:
                        recovery = main_run_recovery(io, canonical, list(main_run_records(canonical, records)),
                                                     main_workflows_cache=self.main_workflows_cache)
                    if recovery((run_id, attempt), record):
                        continue
                except RELEASE_RECOVERY_ERRORS as error:
                    self.release_recovery_error(io, canonical, run_id, attempt, error)
                    continue
            try:
                live = checked_run(io.api(f"repos/{repo}/actions/runs/{run_id}"))
            except degrade.NotFound:
                if pending:
                    raise
                continue
            if (live.get("event") == "push" and live.get("head_branch") == base
                    and (pending or live.get("run_attempt", 1) > attempt)):
                runs.append(live)

        for run in sorted(runs, key=lambda item: item["id"]):
            run_id = run["id"]
            if self.inspect_ci_run(io, repo, run, base=base,
                                   queue_release=pilot and self.auto_release_enabled(repo)) == "retry":
                break
            cursor = max(cursor, run_id)
        return cursor

    def release_recovery_error(self, io, repo, run_id, attempt, error):
        self.release_recovery_failed.add(repo)
        detail = release_error_detail(error, io)
        key = f"{repo}:{run_id}:{attempt}:{digest(detail)}:watch-release-recovery-error"
        self.event(key, "watch-release-recovery-error", repo=repo, run_id=run_id, attempt=attempt, detail=detail)

    def deliver(self, item):
        key, target, body = (item[field] for field in ("key", "target", "body"))
        if target != "user":
            relay = str(Path.home() / ".agent-relay" / "bin" / "agent-relay")
            repo = item.get("repo")
            output_box = []

            def send_relay():
                output_box.append(local_notice(
                    [relay, "send", "--from", "autopilot-watch", "--to", target,
                     "--idempotency-key", digest(key)], body))

            self.effect(key + ":relay", "watch-notify-session", repo, send_relay, target=target)
            fallback_key = key + ":desktop-fallback"
            if (output_box and relay_unwoken(output_box[0])) or fallback_key in self.state.pending_intents():
                fallback = actionable_fallback_body(item)
                script = 'on run argv\n display notification (item 1 of argv) with title "Autopilot"\n end run'
                self.effect(fallback_key, "watch-notify-desktop-fallback", repo,
                            lambda: local_notice(["osascript", "-e", script, fallback]), target=target)
        else:
            repo, number = item.get("repo"), item.get("number")
            if repo is None:
                match = re.match(rf"({REPO.pattern})#(\d+)\b", body)
                if match:
                    repo, number = match[1], int(match[2])
            script = 'on run argv\n display notification (item 1 of argv) with title "Autopilot"\n end run'
            self.effect(key + ":desktop", "watch-notify-desktop", repo,
                        lambda: local_notice(["osascript", "-e", script, body]))
            if repo and number:
                self.effect(key + ":comment", "watch-notify-comment", repo,
                            lambda: self.comment_notice(repo, number, key, body), issue=number)
        self.state.dequeue_notification(key)

    def comment_notice(self, repo, number, key, body):
        io = self.io_for(repo)
        marker = flow.block("autopilot-watch-notice", {"key": digest(key)})
        path = f"repos/{repo}/issues/{number}/comments"
        comments = io.api(path + "?per_page=100") or []
        bot = io.bot_identity()
        if not any(flow.bot_issue(comment, bot) and marker in (comment.get("body") or "") for comment in comments):
            io.api(path, "POST", {"body": flow.defang(body) + "\n\n" + marker})

    def deliver_notifications(self, *, releases_only=False):
        for item in self.state.pending_notifications():
            if releases_only and not item.get("release"):
                continue
            try:
                self.deliver(item)
            except WATCH_ERRORS as exc:
                self.failed = True
                # The original notice is already in the outbox. Do not generate another notice about its delivery.
                reason = "通知命令超时" if isinstance(exc, subprocess.TimeoutExpired) else clean_detail(str(exc))
                key = item["key"]
                self.state.pause_notification(key, reason, "下次 watch 重试通知")
                self.event(key + ":delivery-error", "watch-notification-error", detail=reason)

    def release_candidates(self, io, repo, record):
        candidates = record["candidates"]
        phase = record.get("state")
        baseline = self.state.get_repo(repo).get("lastReleasedSha")
        if phase == "done" or (phase == "covered" and not baseline):
            baseline = record.get("target")

        @lru_cache(maxsize=None)
        def ancestor(older, newer):
            return older == newer or io.release_is_ancestor(repo, older, newer)

        if baseline:
            covered = [candidate for candidate in candidates if ancestor(candidate, baseline)]
            for candidate in covered:
                if phase != "done" or candidate != baseline:
                    self.event(f"{repo}:{candidate}:{baseline}:watch-release-covered", "watch-release-covered",
                               repo=repo, target=candidate, coveredBy=baseline)
            self.state.remove_release_candidates(repo, covered)
            candidates = [candidate for candidate in candidates if candidate not in covered]
            blocked = record.get("blocked")
            if blocked and ancestor(blocked["target"], baseline):
                self.state.set_release(repo, blocked=None)
        blocked_target = (record.get("blocked") or {}).get("target")
        if candidates:
            # A candidate that already diverged remains in the queue until a release covers it.
            # Its durable notice identifies it even after a different target becomes blocked.
            snapshot = self.state.read()
            notices = set(snapshot["done"])
            notices.update(item["key"] for item in snapshot["outbox"])
            candidates = [candidate for candidate in candidates if candidate != blocked_target
                          and f"{release_order_notice_key(repo, candidate)}:notice:user" not in notices]
        if not candidates:
            return None

        target = next((candidate for candidate in reversed(candidates)
                       if all(ancestor(other, candidate) for other in candidates)), None)
        if target is None:
            conflicts = sorted(set(candidates))
            key = digest(json.dumps(conflicts))
            body = f"{repo} 发版候选互不包含，需人工处理。候选提交：{'、'.join(conflicts)}。"
            with self.state.lock(wait_seconds=RELEASE_STATE_WAIT):
                enqueue_release_notice(self.state, repo, f"{repo}:release:{key}:diverged", ["user"], body)
            self.event(f"{repo}:{key}:watch-release-diverged", "watch-release-diverged", repo=repo,
                       candidates=candidates, baseline=baseline,
                       reason="没有同时包含所有候选的提交，已留在队列")
            return None
        if baseline and not ancestor(baseline, target):
            reason = "上次发版提交与目标分叉，需人工处理"
            failure = record.get("dispatchFailure")
            restore = {"dispatchFailure": None} if failure and failure["target"] != target else None
            record_release_block(self.state, repo, target, reason, restore=restore)
            key = digest(json.dumps([baseline, target]))
            self.event(f"{repo}:{key}:watch-release-diverged", "watch-release-diverged", repo=repo,
                       candidates=candidates, baseline=baseline, reason=reason)
            return None
        return target

    def release_comment(self, io, repo, record, engine):
        issue = record["issue"]
        bot = io.bot_identity()
        pause = record.get("pause") or {}
        start = engine._start(io.release_issue(repo, issue), bot, allow_closed=pause.get("finishing") is True)
        target, version = record.get("target"), record.get("version")
        if (start.get("target"), start.get("version"), release_gate.canonical_repo(start.get("repo", ""))) != (
                target, version, repo):
            raise flow.Stop("issue", "发版 issue 的仓库、目标或版本与本机记录不一致")

        comments = io.api(f"repos/{repo}/issues/{issue}/comments?per_page=100")
        if not isinstance(comments, list) or any(not isinstance(c, dict) or type(c.get("id")) is not int
                                                  for c in comments):
            raise degrade.ApiError("GitHub 返回的发版评论列表不完整")
        comments = sorted(comments, key=lambda comment: comment["id"])
        checklist_id, checklist = engine._last_checklist(io, bot, comments)
        if checklist is None:
            return None
        identifiers = [step.get("id") for step in checklist["steps"]]
        if (checklist["target"], checklist["version"], identifiers) != (target, version, start["steps"]):
            raise flow.Stop("checklist", "最新发版清单与本机记录或开始块不一致")
        owner = (io.api(f"repos/{repo}") or {}).get("owner") or {}
        options = dict(owner_id=owner.get("id"), owner_type=owner.get("type"))
        step = record.get("step")
        if step not in identifiers and identifiers:
            # Eligibility and checklist failures can pause outside the numbered pipeline steps.
            steps = engine._records(comments, bot, identifiers)
            step = next((item for item in identifiers if steps.get(item, {}).get("status") != "done"),
                        identifiers[-1])
        intent = (self.state.get_release_intent(f"{repo}:release:{target}:{version}:{step}:execute")
                  if step in engine.LOCAL_RELEASE_STEPS else None)
        require_step = bool(pause.get("interrupted") or (intent and not intent["done"]))
        intent = intent or {}
        after = max(checklist_id, intent.get("afterCommentId") or 0, intent.get("resumeCommentId") or 0)
        confirmation = dict(options, checklist_comment_id=checklist_id, fingerprint=checklist["fingerprint"])
        resume_options = dict(options, checklist_comment_id=after, seq=checklist["seq"],
                              interrupted_step=step, step_ids=identifiers, require_step=require_step)
        consumed = max(record.get("consumedCommentIds", []), default=0)
        since = pause.get("waitingSince") or record.get("since")
        since = timestamp(since).replace(microsecond=0) if since else None

        def accepted(comment, edited_at):
            if (not require_step and checklist["route"] in ("confirm", "human")
                    and release_gate.parse_confirmation(comment, last_edited_at=edited_at,
                                                        **confirmation)["status"] == "accepted"):
                return True
            result = release_gate.parse_resume(comment, last_edited_at=edited_at, **resume_options)
            return result["status"] == "accepted" and (require_step or result["step"] == step)

        for comment in reversed(comments):
            identifier = comment["id"]
            if identifier <= max(checklist_id, consumed):
                break
            if since and comment.get("created_at") and timestamp(comment["created_at"]) < since:
                continue
            if accepted(comment, None) and accepted(comment, io.release_comment_edited_at(comment)):
                return identifier
        return None

    def release_round(self):
        """Dispatch releases outside the round's global watch state lock."""
        from pipeline import engine  # The engine uses the shared guard above.

        pilots = limits.release_repos(limits.load_limits())
        for repo in sorted(pilots & self.state.read().get("releases", {}).keys()):
            io = None
            try:
                with self.state.release_lock(repo):
                    record = self.state.get_release(repo)
                    if watch_worker_alive(record.get("watchPid"), engine._pid_alive) or engine._pid_alive(
                            record.get("pid")):
                        continue
                    record = engine._reconcile_untracked_order_pause(self.state, repo, record)
                    phase = record.get("state")
                    waiting = phase in ("waiting-human", "paused")
                    if not waiting and (phase not in IDLE_RELEASE_STATES or not record.get("candidates")):
                        continue
                    if (phase == "waiting-human" and record.get("since")
                            and self.state.now() - timestamp(record["since"]) > RELEASE_HUMAN_TIMEOUT):
                        reason = "等用户确认已超过 24 小时"
                        now = self.state.now().isoformat()
                        pause = dict(step=record.get("step"), reason=reason, at=now, waitingSince=record["since"])
                        with self.state.lock(wait_seconds=RELEASE_STATE_WAIT):
                            enqueue_release_pause(self.state, repo, record, pause, comment=True)
                            self.state.set_release(repo, state="paused", since=now, pause=pause)
                        self.event(f"{repo}:{record.get('issue')}:{record['since']}:watch-release-timeout",
                                   "watch-release-timeout", repo=repo, issue=record.get("issue"), reason=reason)
                        continue
                    issue = record.get("issue") if waiting else None
                    if waiting and not issue:
                        continue
                    io = self.io_for(repo)
                    target = record.get("target") if waiting else self.release_candidates(io, repo, record)
                    if target is None:
                        continue
                    option, value = ("--resume", issue) if waiting else ("--target", target)
                    failure = record.get("dispatchFailure")
                    if failure:
                        if (failure["target"], failure["option"]) != (target, option):
                            self.state.set_release(repo, dispatchFailure=None)
                        else:
                            index = min(failure["count"], len(RELEASE_DISPATCH_DELAYS)) - 1
                            delay = timedelta(minutes=RELEASE_DISPATCH_DELAYS[index])
                            if self.state.now() < timestamp(failure["at"]) + delay:
                                continue
                    if repo in self.release_recovery_failed:
                        continue
                    comment = self.release_comment(io, repo, record, engine) if waiting else None
                    if waiting and comment is None:
                        continue
                    reason = release_guard(self.state, repo, io, main_workflows_cache=self.main_workflows_cache,
                                           recovery_error=self.release_recovery_error)
                    if reason:
                        key = digest(json.dumps([target, issue, reason]))
                        self.event(f"{repo}:{key}:watch-release-blocked", "watch-release-blocked",
                                   repo=repo, target=target, issue=issue, reason=f"等守卫解除：{reason}")
                        continue
                    try:
                        pid = self.spawn_release(repo, option, value)
                    except OSError as error:
                        detail = clean_detail(error.strerror or str(error))
                        record_dispatch_failure(self.state, repo, target, option, None, detail)
                        raise
                    fields = {"watchPid": pid, "watchClaimed": None}
                    if comment is not None:
                        fields["consumedCommentIds"] = [*record.get("consumedCommentIds", []), comment]
                    self.state.set_release(repo, **fields)
            except (*WATCH_ERRORS, StateLockedError) as exc:
                self.failed = True
                detail = release_error_detail(exc, io)
                self.event(f"{repo}:{digest(detail)}:watch-release-error", "watch-release-error",
                           repo=repo, detail=detail)

    def round(self):
        snapshot = self.state.read()
        repos = set(snapshot["repos"])
        repos.update(key.rsplit("#", 1)[0] for key in snapshot["prs"])
        repos.update(detail.get("repo") for detail in snapshot.get("intents", {}).values())
        for field in ("repos", "checkouts"):
            entries = self.config.get(field)
            if isinstance(entries, dict):
                repos.update(entries)
        repos = sorted(repo for repo in repos if isinstance(repo, str) and REPO.fullmatch(repo))

        cursors = {}
        if snapshot["frozen"]:
            for repo in repos:
                io = None
                try:
                    io = self.io_for(repo)
                    self.close_queued(io, repo, f"{repo}:freeze", "watch 已冻结")
                except WATCH_ERRORS as exc:
                    reason, recovery = self.error(repo, "关闭已排队的自动合并", exc, io=io)
                    self.state.set_repo(repo, pause=self.paused(reason, recovery))
        else:
            self.inspect_prs()
            for repo in repos:
                enabled = self.repo_settings(repo).get("watchMainRed") is True
                previous = snapshot["repos"].get(repo, {})
                if previous.get("watchMainRed") != enabled:
                    self.state.set_repo(repo, watchMainRed=enabled)
                if not enabled:
                    continue
                io = None
                try:
                    io = self.io_for(repo)
                    cursors[repo] = self.inspect_main(io, repo)
                except WATCH_ERRORS as exc:
                    reason, recovery = self.error(repo, "主干巡检", exc, io=io)
                    self.state.set_repo(repo, pause=self.paused(reason, recovery))
        self.deliver_notifications(releases_only=snapshot["frozen"])

        for repo, cursor in cursors.items():
            if cursor is not None:
                self.state.set_cursor(repo, cursor)
        self.state.write_heartbeat()


def relay_unwoken(output):
    if not isinstance(output, str) or not output.strip():
        return False
    try:
        data = json.loads(output)
    except ValueError:
        return False
    if not isinstance(data, dict) or "wake" not in data:
        return False
    wake = data["wake"]
    if wake is None:
        return True
    return isinstance(wake, dict) and wake.get("state") in ("held", "failed", "expired", "skipped", "disabled")


def actionable_fallback_body(item):
    target, body, repo, number = item["target"], item["body"], item.get("repo"), item.get("number")
    hint = ""
    if repo and number and not item.get("release"):
        hint = f" 修复后可运行：python3 -B orchestrator/cli.py run --repo {repo} --pr {number}"
    elif repo and number and item.get("release"):
        hint = f" 可查发版 issue #{number} 或运行：python3 -B orchestrator/cli.py release --repo {repo} --resume {number}"
    return f"会话 {target} 未自动唤醒：{body}{hint}"


def local_notice(args, body=None):
    result = subprocess.run(args, input=body, text=True, capture_output=True, timeout=30)
    if result.returncode:
        raise OSError(f"{Path(args[0]).name} 发送失败（退出码 {result.returncode}）")
    return result.stdout


def watch_worker_alive(pid, pid_alive):
    if type(pid) is not int or pid <= 0:
        return False
    try:
        return os.waitpid(pid, os.WNOHANG)[0] == 0
    except ChildProcessError:
        return pid_alive(pid)


def reap_watch_workers():
    try:
        while os.waitpid(-1, os.WNOHANG)[0] > 0:
            pass
    except ChildProcessError:
        pass
