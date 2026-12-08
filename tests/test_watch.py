"""Watch regression scenarios with local state and fake external interfaces."""

import base64
from contextlib import ExitStack, redirect_stderr, redirect_stdout
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import hashlib
import io as streams
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from urllib.parse import parse_qs, urlsplit

from degrade.run import ApiError, NotFound
from orchestrator import cli, flow
from orchestrator.state import StateLockedError, WatchState
from pipeline import engine, limits
from test_engine import COMMIT, PILOT, TargetIO


REPO = "example/widget"
HEAD = "a" * 40
BASE = "b" * 40
MAIN = "c" * 40
PATCH = "d" * 40
NOW = datetime(2026, 1, 1, 12, tzinfo=timezone.utc)
RECENT = "2026-01-01T11:55:00Z"
OLD = "2026-01-01T10:55:00Z"
BOT = {"login": "autopilot[bot]", "id": 123, "app_slug": "autopilot"}
BOT_USER = {"login": BOT["login"], "id": BOT["id"], "type": "Bot"}
LOCAL_IO = cli.LocalIO
WATCH_PERMISSIONS = {"contents": "read", "pull_requests": "write", "issues": "write",
                     "statuses": "read", "actions": "write"}
DISABLE_PERMISSIONS = {"contents": "write", "pull_requests": "write"}


def ci(run_id, event="pull_request", *, head=None, attempt=1, conclusion="failure", started=RECENT):
    return {
        "id": run_id, "run_attempt": attempt, "event": event,
        "head_sha": head or (HEAD if event == "pull_request" else MAIN),
        "head_branch": "feature" if event == "pull_request" else "main",
        "status": "completed" if conclusion else "in_progress", "conclusion": conclusion,
        "name": "CI", "run_started_at": started, "created_at": started,
        "html_url": f"https://github.com/{REPO}/actions/runs/{run_id}", "pull_requests": [],
    }


def jobs(failed_step):
    return [{"name": "CI", "conclusion": "failure", "steps": [
        {"number": 1, "name": "Setup", "conclusion": "failure" if failed_step == "setup" else "success"},
        {"number": 2, "name": "Run tests", "conclusion": "skipped" if failed_step == "setup" else "failure"},
    ]}]


def reject_disable(method, path):
    if (method, path) == ("POST", "graphql"):
        raise ApiError("Resource not accessible by integration")


class SimulatedCrash(BaseException):
    """Leave intents on disk as an abruptly terminated watch process would."""


class FakeGitHub:
    def __init__(self, state):
        self.state = state
        self.token = "watch-token"
        self.prs, self.runs, self.jobs, self.statuses = {}, {}, {}, {}
        self.issues, self.comments, self.narrow_prs = [], {}, {}
        self.narrow_refs, self.narrow_records, self.unlisted_runs = {}, [], set()
        self.effects, self.requests = [], []
        self.fail = None
        self.after_write = None
        self.report = b""

    def effect(self, *effect):
        self.effects.append(effect)
        if self.after_write:
            self.after_write(effect)

    def add_pr(self, number, *, head=HEAD, queued=True, merged=False):
        self.prs[number] = dict(number=number, node_id=f"node-{number}", head={"sha": head},
                                base={"ref": "main"}, state="closed" if merged else "open", merged=merged,
                                auto_merge={"enabled_at": RECENT} if queued else None, labels=[],
                                merge_commit_sha=MAIN if merged else None,
                                html_url=f"https://github.com/{REPO}/pull/{number}")
        self.statuses.setdefault(head, "success")

    def comment(self, number, body):
        comments = self.comments.setdefault(number, [])
        item = dict(id=len(comments) + 1, body=body, user=BOT_USER, created_at=RECENT, updated_at=RECENT,
                    performed_via_github_app={"slug": BOT["app_slug"]},
                    html_url=f"https://github.com/{REPO}/issues/{number}#issuecomment-{len(comments) + 1}")
        comments.append(item)
        return item

    def merge_evidence(self, number=7):
        self.report = json.dumps({"notes": [{"title": "Follow through on the finding"}]}).encode()
        payload = {"head_sha": HEAD, "module": "feature", "patch_id": PATCH,
                   "verification": {"report_sha256": hashlib.sha256(self.report).hexdigest()}}
        return self.comment(number, "<!-- autopilot-evidence:v2 " + json.dumps(payload) + " -->")["html_url"]

    @staticmethod
    def bot_identity():
        return BOT

    def api_optional(self, path):
        try:
            return self.api(path)
        except NotFound:
            return None

    def verification_paths(self, repo, patch_id):
        assert (repo, patch_id) == (REPO, PATCH)
        return ("report.json",)

    def read_bytes(self, path):
        assert path == "report.json"
        return self.report

    def open_narrow_pr(self, repo, base, module, issue, reason, **kwargs):
        if issue not in self.narrow_prs:
            self.narrow_prs[issue] = f"https://github.com/{repo}/pull/900"
            self.effect("narrow-pr", issue)
        return self.narrow_prs[issue]

    def api(self, path, method="GET", body=None, **kwargs):
        self.requests.append((method, path))
        if self.fail:
            self.fail(method, path)
        return deepcopy(self._api(path, method, body))

    def _api(self, path, method, body):
        if path == "graphql" and method == "POST":
            assert "disablePullRequestAutoMerge" in body["query"], body
            node_id = body["variables"]["pullRequestId"]
            number = int(node_id.split("-")[1])
            assert self.prs[number]["auto_merge"] is not None
            self.prs[number]["auto_merge"] = None
            self.effect("close", number, bool(self.state.get_narrowed(REPO)))
            return {"data": {"disablePullRequestAutoMerge": {"pullRequest": {"id": node_id}}}}

        url = urlsplit(path)
        prefix = f"repos/{REPO}"
        assert url.path.startswith(prefix), (method, path)
        endpoint = url.path[len(prefix):].strip("/")
        parts = endpoint.split("/")
        query = parse_qs(url.query)
        if endpoint == "" and method == "GET":
            return {"default_branch": "main"}
        if endpoint == "pulls" and method == "GET":
            if "head" in query:
                return [pr for pr in self.narrow_records if pr["head"]["ref"] == query["head"][0].split(":")[1]]
            return [pr for pr in self.prs.values() if pr["state"] == "open"]
        if endpoint == "pulls" and method == "POST":
            assert body["head"] in self.narrow_refs
            pr = dict(number=900, html_url=f"https://github.com/{REPO}/pull/900", user=BOT_USER,
                      head={"ref": body["head"], "repo": {"full_name": REPO}}, base={"ref": body["base"]})
            self.narrow_records.append(pr)
            self.effect("narrow-pr", pr["number"])
            return pr
        if endpoint.startswith("git/ref/heads/") and method == "GET":
            branch = endpoint.removeprefix("git/ref/heads/")
            if branch not in self.narrow_refs:
                raise NotFound(path)
            return {"object": {"sha": self.narrow_refs[branch]}}
        if parts[0] == "pulls" and len(parts) == 2 and method == "GET":
            return self.prs[int(parts[1])]
        if parts[0] == "commits" and parts[2] in ("status", "statuses"):
            status = self.statuses.get(parts[1], [])
            rows = status if isinstance(status, list) else [{
                "context": flow.VERIFIED, "state": status, "creator": BOT_USER,
                "target_url": f"https://github.com/{REPO}/issues/7#issuecomment-1",
            }]
            return {"statuses": [{k: v for k, v in row.items() if k != "creator"} for row in rows]} \
                if parts[2] == "status" else rows
        if parts[0] == "commits" and parts[2] == "pulls":
            return [pr for pr in self.prs.values() if pr["merge_commit_sha"] == parts[1]]
        if endpoint == "actions/runs" and method == "GET":
            matches = [run for run in self.runs.values() if run["id"] not in self.unlisted_runs
                       and all(run[field] in query[param] for param, field in
                              (("event", "event"), ("branch", "head_branch"), ("head_sha", "head_sha"))
                              if param in query)]
            if "page" in query:
                size, page = int(query["per_page"][0]), int(query["page"][0])
                ordered = sorted(matches, key=lambda run: run["id"], reverse=True)
                return {"total_count": len(matches), "workflow_runs": ordered[(page - 1) * size:page * size]}
            return [{"workflow_runs": list(reversed(matches[1:]))}, {"workflow_runs": matches[:1]}]
        if parts[:2] == ["actions", "runs"]:
            run_id = int(parts[2])
            run = self.runs[run_id]
            if len(parts) == 3 and method == "GET":
                return run
            if parts[-1] == "jobs" and method == "GET":
                return {"jobs": self.jobs.get(run_id, jobs("test"))}
            if parts[-1] == "rerun-failed-jobs" and method == "POST":
                run.update(run_attempt=run["run_attempt"] + 1, status="queued", conclusion=None)
                self.effect("rerun", run_id)
                return None
        if endpoint.startswith("contents/") and method == "GET":
            if endpoint == "contents/spec/CAPABILITY-MAP.md":
                return {"content": base64.b64encode(b"capability map").decode()}
            raise NotFound(path)
        if endpoint == "issues" and method == "GET":
            label = query["labels"][0]
            return [issue for issue in self.issues if label in issue["labels"]
                    and (query.get("state") == ["all"] or issue["state"] == "open")]
        if endpoint == "issues" and method == "POST":
            number = 100 + len(self.issues)
            created = dict(number=number, state="open", user=BOT_USER, **body,
                           html_url=f"https://github.com/{REPO}/issues/{number}")
            self.issues.append(created)
            self.effect("issue", body["labels"][0], number)
            return created
        if parts[0] == "issues" and len(parts) >= 2:
            number = int(parts[1])
            if len(parts) == 2 and method == "GET":
                return next(issue for issue in self.issues if issue["number"] == number)
            if parts[2] == "comments":
                if method == "GET":
                    return self.comments.get(number, [])
                if method == "POST":
                    item = self.comment(number, body["body"])
                    self.effect("comment", number)
                    return item
            if parts[2] == "labels" and method == "POST":
                self.prs[number]["labels"].extend({"name": label} for label in body["labels"])
                self.effect("label", number)
                return self.prs[number]["labels"]
        raise AssertionError((method, path, body))


class WatchTestCase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.temp = temporary.name
        self.directory = Path(self.temp)
        self.state = WatchState(self.directory, clock=lambda: NOW)
        self.github = FakeGitHub(self.state)
        self.config = {"repos": {REPO: {"watchMainRed": False}}}
        self.fail_desktop = False
        self.fail_relay = False
        self.relay_keys = set()
        self.relay_stdout = ""
        self.output = streams.StringIO()
        self.errors = streams.StringIO()
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(mock.patch.object(cli, "STATE", self.temp))
        stack.enter_context(mock.patch.object(cli, "WatchState", side_effect=lambda *_: self.state))
        self.mint = stack.enter_context(mock.patch.object(cli.tokens, "mint", return_value="watch-token"))
        self.revoke = stack.enter_context(mock.patch.object(cli.tokens, "revoke"))
        stack.enter_context(mock.patch.object(cli.LocalIO, "local_config", side_effect=lambda: self.config))
        self.local_io = stack.enter_context(mock.patch.object(cli, "LocalIO", wraps=cli.LocalIO, return_value=self.github))
        stack.enter_context(mock.patch.object(subprocess, "run", side_effect=self.fake_process))

    def trace_disable_credentials(self):
        trace = mock.Mock()
        write_io = mock.Mock(token="disable-token")
        write_io.api.side_effect = self.github.api
        self.mint.side_effect = lambda repo, permissions: (
            write_io.token if permissions == DISABLE_PERMISSIONS else self.github.token)
        self.local_io.side_effect = lambda token, _: write_io if token == write_io.token else self.github
        trace.attach_mock(self.mint, "mint")
        trace.attach_mock(write_io.api, "write_api")
        trace.attach_mock(self.revoke, "revoke")
        return trace

    @staticmethod
    def disable_credential_calls():
        return [mock.call.mint(REPO, DISABLE_PERMISSIONS), mock.call.write_api("graphql", "POST", mock.ANY),
                mock.call.revoke("disable-token")]

    def fake_process(self, args, **kwargs):
        if args[0] == "osascript":
            if self.fail_desktop:
                return subprocess.CompletedProcess(args, 1)
            self.github.effect("desktop", args[-1])
        elif Path(args[0]).name == "agent-relay":
            self.assertEqual(args[1:5], ["send", "--from", "autopilot-watch", "--to"])
            self.assertTrue(kwargs["input"])
            key = args[args.index("--idempotency-key") + 1]
            if self.fail_relay:
                return subprocess.CompletedProcess(args, 1)
            if key not in self.relay_keys:
                self.relay_keys.add(key)
                self.github.effect("relay", args[5], kwargs["input"])
            return subprocess.CompletedProcess(args, 0, stdout=self.relay_stdout, stderr="")
        else:
            self.fail(f"Unexpected subprocess: {args[0]}")
        return subprocess.CompletedProcess(args, 0, stdout="", stderr="")

    def command(self, *args):
        with redirect_stdout(self.output), redirect_stderr(self.errors):
            return cli.main(list(args))

    def once(self):
        return self.command("watch", "--once")

    def tracked_pr(self, number=7, *, since=RECENT, **fields):
        self.github.add_pr(number)
        self.state.set_pr(REPO, number, **dict(dict(
            state="automerge-on", validatedHeadOid=HEAD, validatedBaseOid=BASE,
            since=since, notify="author"), **fields))

    def effects(self, name):
        return [effect for effect in self.github.effects if effect[0] == name]

    def assert_paused(self, record):
        self.assertEqual(record["state"], "paused", record)
        self.assertTrue(record["pause"]["reason"])
        self.assertTrue(record["pause"]["at"])
        self.assertTrue(record["pause"]["recovery"])


class HeadChangedTest(WatchTestCase):
    def test_changed_head_closes_queue_and_notifies_session(self):
        self.tracked_pr()
        self.github.prs[7]["head"]["sha"] = MAIN
        self.fail_relay = True
        trace = self.trace_disable_credentials()

        self.once()

        self.assertIsNone(self.github.prs[7]["auto_merge"])
        self.assertEqual(self.effects("close"), [("close", 7, False)])
        self.assertEqual(trace.mock_calls, [mock.call.mint(REPO, WATCH_PERMISSIONS),
                                           *self.disable_credential_calls(), mock.call.revoke("watch-token")])
        record = self.state.get_pr(REPO, 7)
        self.assert_paused(record)
        self.assertIn("run", record["pause"]["recovery"])
        notices = self.state.pending_notifications()
        self.assertEqual([item["target"] for item in notices], ["author"])
        self.assertEqual(len(self.effects("desktop")), 1)
        for body in (notices[0]["body"], self.github.comments[7][0]["body"]):
            for detail in (HEAD, MAIN, "已关闭自动合并", "重新运行 autopilot run"):
                self.assertIn(detail, body)

    def test_disable_error_keeps_head_change_pending_and_retries_next_round(self):
        self.tracked_pr()
        self.github.prs[7]["head"]["sha"] = MAIN
        self.github.fail = reject_disable
        trace = self.trace_disable_credentials()

        self.assertEqual(self.once(), 1)

        record = self.state.get_pr(REPO, 7)
        self.assert_paused(record)
        self.assertEqual(record["resumeState"], "automerge-on")
        self.assertIn("Resource not accessible by integration", record["pause"]["reason"])
        self.assertTrue(any(event["event"] == "watch-error" for event in LOCAL_IO.ledger_events()))
        self.assertTrue(self.github.prs[7]["auto_merge"])
        self.assertFalse(self.effects("relay"))
        self.assertIn("Resource not accessible by integration", self.github.comments[7][0]["body"])
        self.assertEqual(trace.mock_calls, [mock.call.mint(REPO, WATCH_PERMISSIONS),
                                           *self.disable_credential_calls(), mock.call.revoke("watch-token")])

        self.github.fail = None
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.once(), 0)

        record = self.state.get_pr(REPO, 7)
        self.assert_paused(record)
        self.assertIsNone(record["resumeState"])
        self.assertIn("head 已变化", record["pause"]["reason"])
        self.assertIsNone(self.github.prs[7]["auto_merge"])
        self.assertEqual(self.effects("close"), [("close", 7, False)])
        self.assertEqual(len(self.effects("relay")), 1)
        self.assertEqual(self.effects("relay")[0][1], "author")
        self.assertIn(MAIN, self.effects("relay")[0][2])
        self.assertEqual(len(self.effects("desktop")), 2)
        self.assertEqual(self.state.pending_intents(), {})

    def test_already_disabled_queue_does_not_need_a_write_token(self):
        self.tracked_pr()
        self.github.add_pr(7, head=MAIN, queued=False)
        trace = self.trace_disable_credentials()

        self.assertEqual(self.once(), 0)

        self.assertEqual(trace.mock_calls, [mock.call.mint(REPO, WATCH_PERMISSIONS), mock.call.revoke("watch-token")])
        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertFalse(self.effects("close"))

    def test_verified_must_be_success_on_the_validated_head(self):
        self.tracked_pr()
        self.github.statuses[HEAD] = "failure"

        self.once()

        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertIsNone(self.github.prs[7]["auto_merge"])
        self.assertEqual(len(self.effects("relay")), 1)
        self.assertEqual(len(self.effects("desktop")), 1)

    def test_verified_requires_hub_creator_on_the_latest_status(self):
        trusted = {"context": flow.VERIFIED, "state": "success", "creator": BOT_USER}
        other_context = {"context": "CI", "state": "success", "creator": BOT_USER}
        for number, (creator, bot) in enumerate([
                (None, BOT), (dict(BOT_USER, id=456), BOT), (BOT_USER, None),
                (dict(BOT_USER, type="User"), BOT)], start=7):
            with self.subTest(creator=creator, bot=bot):
                self.tracked_pr(number)
                self.github.statuses[HEAD] = [other_context, dict(trusted, creator=creator), trusted]
                with mock.patch.object(self.github, "bot_identity", return_value=bot):
                    self.assertEqual(self.once(), 0)
                self.assert_paused(self.state.get_pr(REPO, number))
                self.assertIsNone(self.github.prs[number]["auto_merge"])

        self.tracked_pr(12)
        self.github.statuses[HEAD] = [other_context, trusted]
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_pr(REPO, 12)["state"], "automerge-on")
        paths = [urlsplit(path).path for method, path in self.github.requests if method == "GET"]
        self.assertIn(f"repos/{REPO}/commits/{HEAD}/statuses", paths)
        self.assertNotIn(f"repos/{REPO}/commits/{HEAD}/status", paths)


class PrCiFailureTest(WatchTestCase):
    def test_test_failure_without_session_notifies_user_once(self):
        self.tracked_pr(notify=None)
        self.github.runs[10] = ci(10)
        self.fail_desktop = True

        self.once()

        notices = self.state.pending_notifications()
        self.assertEqual([item["target"] for item in notices], ["user"])
        self.assertIn("CI 测试失败", notices[0]["body"])
        self.assertEqual(self.effects("relay"), [])
        self.fail_desktop = False
        self.once()
        self.once()
        self.assertEqual(self.state.pending_notifications(), [])
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(self.effects("comment"), [("comment", 7)])

    def test_environment_reruns_only_twice(self):
        self.tracked_pr()
        self.github.runs[10] = ci(10)
        self.github.jobs[10] = jobs("setup")

        for attempt in (1, 2, 3):
            self.github.runs[10].update(conclusion="failure", status="completed", run_attempt=attempt)
            self.once()
            self.assertEqual(self.state.get_run(REPO, 10, attempt)["classification"], "env")

        self.once()
        self.assertEqual(self.effects("rerun"), [("rerun", 10), ("rerun", 10)])
        self.assert_paused(self.state.get_run(REPO, 10, 3))
        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertEqual(len(self.effects("desktop")), 1)

    def test_config_pauses_and_notifies_user_and_session_without_narrowing(self):
        self.tracked_pr()
        self.github.runs[10] = ci(10, conclusion="startup_failure")

        self.once()

        self.assert_paused(self.state.get_run(REPO, 10, 1))
        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertEqual(self.state.get_run(REPO, 10, 1)["classification"], "config")
        self.assertIsNone(self.state.get_narrowed(REPO))
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(len(self.effects("relay")), 1)
        self.assertEqual(self.effects("issue"), [])

    def test_test_failure_notifies_session_once_and_ignores_other_heads(self):
        self.tracked_pr()
        self.github.runs.update({10: ci(10), 11: ci(11, head=MAIN)})
        self.once()
        self.once()

        self.assertEqual(self.state.get_run(REPO, 10, 1)["classification"], "test")
        self.assertIsNone(self.state.get_run(REPO, 11, 1))
        self.assertEqual(len(self.effects("relay")), 1)
        self.assertEqual(self.effects("desktop"), [])


class MainRedTest(WatchTestCase):
    def test_first_main_watch_sets_cursor_without_processing_history(self):
        self.config["repos"][REPO]["watchMainRed"] = True
        self.github.add_pr(7)
        self.github.runs = {
            18: ci(18, "push"),
            19: ci(19, "push", conclusion="startup_failure"),
            20: ci(20, "push"),
            21: ci(21, "push") | {"head_branch": "other"},
            22: ci(22),
        }
        self.github.jobs[20] = jobs("setup")

        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 20)
        self.assertEqual(self.state.read()["runs"], {})
        self.assertIsNone(self.state.get_narrowed(REPO))
        self.assertEqual(self.github.effects, [])
        self.assertFalse(any(path.startswith(f"repos/{REPO}/actions/runs/") for _, path in self.github.requests))
        events = [event for event in LOCAL_IO.ledger_events() if event.get("repo") == REPO]
        self.assertEqual(len(events), 1)
        self.assertIn("首次巡检，从此处开始", events[0]["detail"])

        self.github.runs[23] = ci(23, "push")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 23)
        self.assertEqual(set(self.state.read()["runs"]), {f"{REPO}:23:1"})
        self.assertIsNotNone(self.state.get_narrowed(REPO))
        self.assertEqual(len(self.effects("issue")), 1)

    def test_first_main_watch_with_no_runs_processes_the_next_push(self):
        self.config["repos"][REPO]["watchMainRed"] = True
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 0)

        self.github.runs[20] = ci(20, "push")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 20)
        self.assertIsNotNone(self.state.get_narrowed(REPO))

    def test_narrows_in_order_and_only_repository_resume_releases_hold(self):
        self.config["repos"][REPO]["watchMainRed"] = True
        self.state.set_cursor(REPO, 19)
        self.github.add_pr(7)
        self.github.add_pr(8)
        self.github.runs[20] = ci(20, "push")

        self.once()

        self.assertEqual(self.state.get_narrowed(REPO)["reason"], "main-red")
        self.assertEqual(self.github.effects[:4], [
            ("close", 7, True), ("close", 8, True), ("issue", "autopilot:degrade", 100), ("narrow-pr", 100),
        ])
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertGreater(self.github.effects.index(self.effects("desktop")[0]), 3)
        self.assertEqual(flow.degrade_payload(self.github.issues[0])["reason"], "main-red")
        self.assertEqual(self.state.get_cursor(REPO), 20)
        route, _ = flow.choose_route(self.github, REPO, "main", self.state, {}, BOT,
                                     direct=False, dependabot=False, flow_v2=True, decision=None, reasons=[])
        self.assertEqual(route, "manual")

        self.command("watch", "--resume", f"{REPO}#7")
        self.assertIsNotNone(self.state.get_narrowed(REPO))
        self.command("watch", "--resume", REPO)
        self.assertIsNone(self.state.get_narrowed(REPO))
        self.once()
        self.assertIsNone(self.state.get_narrowed(REPO))
        self.assertEqual(len(self.effects("issue")), 1)

    def test_default_off_leaves_main_red_to_degrade_workflow(self):
        self.github.runs[20] = ci(20, "push")

        self.once()

        self.assertIsNone(self.state.get_run(REPO, 20, 1))
        self.assertIsNone(self.state.get_narrowed(REPO))
        self.assertEqual(self.github.requests, [])

    def test_narrowing_and_queue_close_survive_evidence_api_failure(self):
        self.config["repos"][REPO]["watchMainRed"] = True
        self.state.set_cursor(REPO, 19)
        self.github.add_pr(7)
        self.github.runs[20] = ci(20, "push")

        def unavailable(method, path):
            if path.startswith(f"repos/{REPO}/commits/{MAIN}/pulls"):
                raise ApiError("cannot read associated PR")

        self.github.fail = unavailable
        self.assertEqual(self.once(), 1)

        self.assertTrue(self.state.get_narrowed(REPO))
        self.assertEqual(self.effects("close"), [("close", 7, True)])
        self.assert_paused(self.state.get_run(REPO, 20, 1))
        self.assertEqual(self.state.get_cursor(REPO), 19)
        self.github.fail = None
        self.once()
        self.assertEqual(self.state.get_cursor(REPO), 20)
        self.assertEqual(len(self.effects("issue")), 1)

    def test_main_config_pause_notifies_without_closing_the_repo_queue(self):
        self.config["repos"][REPO].update(watchMainRed=True, notify="repo-owner")
        self.state.set_cursor(REPO, 19)
        self.github.add_pr(7)
        self.github.runs[20] = ci(20, "push", conclusion="startup_failure")

        self.once()

        self.assert_paused(self.state.get_run(REPO, 20, 1))
        self.assertIsNone(self.state.get_narrowed(REPO))
        self.assertEqual(self.effects("close"), [])
        self.assertEqual(self.effects("issue"), [])
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual([notice[1] for notice in self.effects("relay")], ["repo-owner"])


class TimeoutAndFailureTest(WatchTestCase):
    def test_report_failure_lock_timeout_reports_unsaved_failure(self):
        with WatchState(self.directory).lock(), mock.patch("orchestrator.state.time.monotonic", side_effect=[0, 31]):
            result = self.command("report-failure", "--repo", REPO, "--pr", "7",
                                  "--stage", "open-pr", "--detail", "GitHub refused")

        self.assertNotEqual(result, 0)
        self.assertIn("失败未记录", self.errors.getvalue())
        self.assertIn("重试", self.errors.getvalue())
        self.assertIsNone(self.state.get_pr(REPO, 7))
        self.assertEqual(self.state.pending_notifications(), [])

    def test_report_failure_waits_for_lock_and_records_after_release(self):
        other = ExitStack()
        with other:
            other.enter_context(WatchState(self.directory).lock())
            with mock.patch("orchestrator.state.time.sleep", side_effect=lambda _: other.close()) as sleep:
                result = self.command("report-failure", "--repo", REPO, "--pr", "7",
                                      "--stage", "open-pr", "--detail", "GitHub refused")

        sleep.assert_called_once()
        self.assertEqual(result, 0)
        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertEqual(len(self.state.pending_notifications()), 1)

    def test_automerge_over_one_hour_is_closed_and_paused(self):
        self.tracked_pr(since=OLD)
        trace = self.trace_disable_credentials()

        self.once()

        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertEqual(len(self.effects("close")), 1)
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(len(self.effects("relay")), 1)
        self.assertEqual(trace.mock_calls, [mock.call.mint(REPO, WATCH_PERMISSIONS),
                                           *self.disable_credential_calls(), mock.call.revoke("watch-token")])

    def test_pr_running_ci_timeout_pauses_pr_and_attempt(self):
        self.tracked_pr()
        self.github.runs[10] = ci(10, conclusion=None, started=OLD)

        self.once()

        self.assert_paused(self.state.get_run(REPO, 10, 1))
        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertIsNone(self.github.prs[7]["auto_merge"])
        self.assertEqual(len(self.effects("relay")), 1)

    def test_main_running_ci_timeout_pauses_attempt_without_narrowing(self):
        self.config["repos"][REPO]["watchMainRed"] = True
        self.state.set_cursor(REPO, 9)
        self.github.runs[10] = ci(10, "push", conclusion=None, started=OLD)

        self.once()

        self.assert_paused(self.state.get_run(REPO, 10, 1))
        self.assertIsNone(self.state.get_narrowed(REPO))
        self.assertEqual(len(self.effects("desktop")), 1)

    def test_report_failure_records_pause_and_queues_delivery(self):
        self.github.add_pr(7)
        self.assertEqual(self.command("report-failure", "--repo", REPO, "--pr", "7",
                                      "--stage", "open-pr", "--detail", "GitHub refused"), 0)
        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertEqual(len(self.state.pending_notifications()), 1)
        self.mint.assert_not_called()

        self.once()

        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertIn("GitHub refused", self.github.comments[7][0]["body"])

    def test_api_error_records_pause_and_does_not_escape(self):
        self.tracked_pr()
        self.github.fail = lambda method, path: self.fail_status_read(path)
        self.fail_desktop = True

        self.once()

        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertEqual(len(self.state.pending_notifications()), 1)

    @staticmethod
    def fail_status_read(path):
        if path.split("?")[0].endswith(("/status", "/statuses")):
            raise ApiError("cannot read GitHub status")

    def test_comment_failure_retries_only_comment(self):
        self.tracked_pr(since=OLD)

        def fail_comment(method, path):
            if method == "POST" and path.endswith("/comments"):
                raise ApiError("temporarily unavailable")

        self.github.fail = fail_comment
        self.once()
        self.assertEqual(len(self.state.pending_notifications()), 1)
        self.assertEqual(len(self.effects("desktop")), 1)
        self.github.fail = None
        self.once()
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(len(self.effects("comment")), 1)
        self.assertEqual(self.state.pending_notifications(), [])

    def test_token_error_defers_queue_close_until_github_is_reachable(self):
        self.tracked_pr()
        self.mint.side_effect = cli.tokens.TokenError("could not mint")

        self.once()

        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertTrue(self.github.prs[7]["auto_merge"])
        self.assertFalse(self.effects("close"))
        self.mint.side_effect = None
        self.once()
        self.assertEqual(self.effects("close"), [("close", 7, False)])

    def test_open_pr_failure_without_a_pr_still_sends_a_desktop_notice(self):
        self.command("report-failure", "--repo", REPO, "--pr", "0",
                     "--stage", "open-pr", "--detail", "no PR was created")
        self.once()

        self.assert_paused(self.state.get_pr(REPO, 0))
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(self.github.requests, [])

    def test_report_failure_closes_a_tracked_queue(self):
        self.tracked_pr()
        self.command("report-failure", "--repo", REPO, "--pr", "7",
                     "--stage", "push", "--detail", "the session failed")
        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertEqual(self.github.requests, [])

        self.once()

        self.assertIsNone(self.github.prs[7]["auto_merge"])
        self.assertEqual(self.state.get_pr(REPO, 7)["pause"]["reason"], "push")
        self.assertEqual(len(self.effects("desktop")), 1)


class FreezeTest(WatchTestCase):
    def test_watch_controls_report_lock_timeout_without_changing_state(self):
        self.state.set_frozen(True)
        self.state.narrow_repo(REPO, "main-red", "20:1")
        for flags in [("--freeze",), ("--unfreeze",), ("--resume", REPO)]:
            with self.subTest(flags=flags), WatchState(self.directory).lock(), \
                    mock.patch("orchestrator.state.time.monotonic", side_effect=[0, 31]):
                self.errors.seek(0)
                self.errors.truncate()
                self.assertNotEqual(self.command("watch", *flags), 0)
                self.assertIn("未生效", self.errors.getvalue())
                self.assertIn(flags[0], self.errors.getvalue())
        self.assertTrue(self.state.is_frozen())
        self.assertIsNotNone(self.state.get_narrowed(REPO))
        self.mint.assert_not_called()

    def test_freeze_waits_for_lock_before_closing_queue(self):
        self.tracked_pr()
        other = ExitStack()
        with other:
            other.enter_context(WatchState(self.directory).lock())
            with mock.patch("orchestrator.state.time.sleep", side_effect=lambda _: other.close()) as sleep:
                result = self.command("watch", "--freeze")

        sleep.assert_called_once()
        self.assertEqual(result, 0)
        self.assertTrue(self.state.is_frozen())
        self.assertIsNone(self.github.prs[7]["auto_merge"])

    def test_interrupted_freeze_wait_reports_failure(self):
        with WatchState(self.directory).lock(), mock.patch("orchestrator.state.time.sleep", side_effect=KeyboardInterrupt):
            result = self.command("watch", "--freeze")

        self.assertNotEqual(result, 0)
        self.assertIn("中断", self.errors.getvalue())
        self.assertFalse(self.state.is_frozen())

    def test_frozen_watch_only_closes_queued_prs(self):
        self.tracked_pr()
        self.github.add_pr(8)
        self.config["repos"][REPO]["watchMainRed"] = True
        self.github.runs[20] = ci(20, "push")
        self.state.enqueue_notification("author", "pending notice", "notice-key")
        trace = self.trace_disable_credentials()

        self.command("watch", "--freeze")
        self.once()
        self.once()

        self.assertTrue(self.state.is_frozen())
        self.assertEqual(self.github.effects, [("close", 7, False), ("close", 8, False)])
        read = mock.call.mint(REPO, WATCH_PERMISSIONS)
        revoke = mock.call.revoke("watch-token")
        self.assertEqual(trace.mock_calls, [read, *self.disable_credential_calls(),
                                           *self.disable_credential_calls(), revoke, read, revoke, read, revoke])
        self.assertIsNone(self.state.get_cursor(REPO))
        self.assertEqual(len(self.state.pending_notifications()), 1)
        self.assertTrue(self.state.heartbeat_is_fresh(15))
        self.command("watch", "--unfreeze")
        self.assertFalse(self.state.is_frozen())

    def test_held_lock_exits_without_calls_or_state_changes(self):
        other = WatchState(self.directory)
        with other.lock():
            self.assertEqual(self.command("watch", "--once"), 0)

        self.assertEqual(self.state.read()["heartbeat"], None)
        self.mint.assert_not_called()

    def test_daemon_skips_locked_round_and_retries_after_poll_interval(self):
        with ExitStack() as other:
            other.enter_context(WatchState(self.directory).lock())

            def sleep(seconds):
                self.assertEqual(seconds, 300)
                if self.state.read()["heartbeat"] is not None:
                    raise KeyboardInterrupt
                self.mint.assert_not_called()
                other.close()

            with mock.patch.object(cli.time, "sleep", side_effect=sleep) as wait:
                self.assertEqual(self.command("watch"), 0)

        self.assertEqual(wait.call_args_list, [mock.call(300), mock.call(300)])
        self.assertTrue(self.state.heartbeat_is_fresh(15))

    def test_unfreeze_and_repository_resume_can_be_requested_together(self):
        self.state.set_frozen(True)
        self.state.narrow_repo(REPO, "main-red", "20:1")

        self.assertEqual(self.command("watch", "--unfreeze", "--resume", REPO), 0)

        self.assertFalse(self.state.is_frozen())
        self.assertIsNone(self.state.get_narrowed(REPO))

    def test_enabling_checks_hold_under_the_same_lock_as_watch(self):
        self.tracked_pr(state="automerge-requested")
        io = LOCAL_IO("watch-token", None, automerge_target=(self.state, REPO, 7))

        def enable(path, method, body, **kwargs):
            with self.assertRaises(StateLockedError), WatchState(self.directory).lock():
                self.fail("watch acquired the lock during the GitHub mutation")
            return {"data": {"enablePullRequestAutoMerge": {"pullRequest": {"id": "node-7"}}}}

        with mock.patch.object(io, "api", side_effect=enable) as api:
            self.assertIsNone(io.enable_automerge("node-7", HEAD, "squash"))
            self.state.set_frozen(True)
            with self.assertRaises(flow.Stop):
                io.enable_automerge("node-7", HEAD, "squash")
        api.assert_called_once()


class ResumeTest(WatchTestCase):
    def test_main_actions_paging_stops_at_cursor_and_processes_new_runs_in_order(self):
        self.config["repos"][REPO]["watchMainRed"] = True
        self.state.set_cursor(REPO, 120)
        self.github.runs = {number: ci(number, "push", conclusion="success") for number in range(1, 232)}
        api = self.github.api

        def one_page_at_a_time(path, method="GET", body=None, **kwargs):
            if urlsplit(path).path == f"repos/{REPO}/actions/runs":
                self.assertIs(kwargs.get("paginate"), False)
            return api(path, method, body, **kwargs)

        with mock.patch.object(self.github, "api", side_effect=one_page_at_a_time):
            self.assertEqual(self.once(), 0)

        queries = [parse_qs(urlsplit(path).query) for method, path in self.github.requests
                   if method == "GET" and urlsplit(path).path == f"repos/{REPO}/actions/runs"]
        self.assertEqual([query["page"] for query in queries], [["1"], ["2"]])
        detail = [int(path.rsplit("/", 1)[1]) for method, path in self.github.requests
                  if method == "GET" and path.startswith(f"repos/{REPO}/actions/runs/")]
        self.assertEqual(detail, list(range(121, 232)))
        self.assertEqual(self.state.get_cursor(REPO), 231)

    def test_processes_all_runs_beyond_cursor_and_finishes_merge_once(self):
        self.tracked_pr()
        self.github.add_pr(7, queued=False, merged=True)
        evidence_url = self.github.merge_evidence()
        self.config["repos"][REPO]["watchMainRed"] = True
        self.state.set_cursor(REPO, 20)
        self.github.runs.update({
            19: ci(19, "push"),
            21: ci(21, "push", conclusion="success"),
            22: ci(22, "push", attempt=2, conclusion="success"),
        })

        self.once()
        self.once()

        self.assertIsNone(self.state.get_run(REPO, 19, 1))
        self.assertEqual(self.state.get_cursor(REPO), 22)
        self.assertEqual(self.state.get_run(REPO, 21, 1)["validatedHeadOid"], HEAD)
        self.assertEqual(self.state.get_run(REPO, 21, 1)["evidenceUrl"], evidence_url)
        self.assertEqual(self.state.get_run(REPO, 22, 2)["classification"], "env")
        self.assertEqual(self.state.get_pr(REPO, 7)["state"], "post-merge-done")
        self.assertEqual([e[1] for e in self.effects("issue")], ["autopilot:followup"])
        self.assertEqual(len(self.effects("label")), 1)

    def test_reconciles_enable_intent_after_remote_queue_was_opened(self):
        self.tracked_pr(state="automerge-requested")
        key = f"{REPO}:7:{HEAD}:automerge"
        self.state.intend(key, dict(action="enable-automerge", repo=REPO, pr=7,
                                    validatedHeadOid=HEAD, validatedBaseOid=BASE, since=RECENT, notify="author"))

        self.once()

        self.assertTrue(self.state.is_done(key))
        self.assertEqual(self.state.get_pr(REPO, 7)["state"], "automerge-on")
        self.assertEqual(self.github.effects, [])
        self.assertFalse(any(path == "graphql" and method == "POST" for method, path in self.github.requests))

    def test_crash_after_issue_creation_resumes_narrowing_with_same_issue(self):
        self.config["repos"][REPO]["watchMainRed"] = True
        self.state.set_cursor(REPO, 19)
        self.github.add_pr(7)
        self.github.runs[20] = ci(20, "push")

        def crash(effect):
            if effect[0] == "issue":
                raise SimulatedCrash

        self.github.after_write = crash
        with self.assertRaises(SimulatedCrash):
            self.once()
        self.assertEqual(self.state.get_cursor(REPO), 19)
        self.assertTrue(self.state.get_narrowed(REPO))
        self.github.after_write = None
        self.once()
        self.once()

        self.assertEqual(self.state.get_cursor(REPO), 20)
        self.assertEqual(len(self.effects("close")), 1)
        self.assertEqual(len(self.effects("issue")), 1)
        self.assertEqual(len(self.effects("narrow-pr")), 1)
        self.assertEqual(len(self.effects("desktop")), 1)

    def test_rerun_intent_is_reconciled_when_attempt_advances_after_a_crash(self):
        self.tracked_pr()
        self.github.runs[10] = ci(10)
        self.github.jobs[10] = jobs("setup")

        def crash(effect):
            if effect[0] == "rerun":
                raise SimulatedCrash

        self.github.after_write = crash
        with self.assertRaises(SimulatedCrash):
            self.once()
        self.github.after_write = None
        self.github.runs[10].update(status="completed", conclusion="success")
        self.once()

        self.assertEqual(len(self.effects("rerun")), 1)
        self.assertEqual(self.state.get_run(REPO, 10, 1)["state"], "rerun")
        self.assertEqual(self.state.get_run(REPO, 10, 2)["state"], "green")
        self.assertEqual(self.state.get_run(REPO, 10, 2)["classification"], "env")

    def test_resume_pr_clears_pause_without_restoring_an_automerge_request(self):
        self.tracked_pr(since=OLD)
        self.once()
        self.assert_paused(self.state.get_pr(REPO, 7))

        self.command("watch", "--resume", f"{REPO}#7")

        self.assertIsNone(self.state.get_pr(REPO, 7)["pause"])
        self.assertIsNone(self.github.prs[7]["auto_merge"])

    def test_resume_pr_restores_pending_inspection_state_after_disable_error(self):
        self.tracked_pr(state="automerge-requested", since=OLD)
        self.github.fail = reject_disable
        self.assertEqual(self.once(), 1)
        self.assert_paused(self.state.get_pr(REPO, 7))

        self.assertEqual(self.command("watch", "--resume", f"{REPO}#7"), 0)

        record = self.state.get_pr(REPO, 7)
        self.assertEqual(record["state"], "automerge-requested")
        self.assertIsNone(record["pause"])
        self.assertIsNone(record["resumeState"])
        self.assertTrue(self.github.prs[7]["auto_merge"])

        self.github.fail = None
        self.assertEqual(self.once(), 0)
        self.assert_paused(self.state.get_pr(REPO, 7))
        self.assertIsNone(self.github.prs[7]["auto_merge"])

    def test_successful_direct_run_clears_an_earlier_pause(self):
        self.state.pause_pr(REPO, 7, "previous failure", "rerun")
        with mock.patch.object(flow, "run", return_value={"result": "merged", "route": "direct"}):
            self.assertEqual(self.command("run", "--repo", REPO, "--pr", "7", "--json"), 0)

        record = self.state.get_pr(REPO, 7)
        self.assertEqual(record["state"], "post-merge-done")
        self.assertIsNone(record["pause"])

    def test_interrupted_enable_supersedes_an_old_pause_only_with_a_new_validation(self):
        self.github.add_pr(7, queued=False)
        self.state.set_pr(REPO, 7, validatedHeadOid=BASE, since=OLD)
        self.state.pause_pr(REPO, 7, "previous failure", "rerun")
        key = f"{REPO}:7:{HEAD}:automerge"
        self.state.intend(key, dict(action="enable-automerge", repo=REPO, pr=7, validatedHeadOid=HEAD,
                                    validatedBaseOid=BASE, since=RECENT, notify="author"))

        self.once()

        self.assertIn(key, self.state.pending_intents())
        record = self.state.get_pr(REPO, 7)
        self.assertEqual(record["state"], "automerge-requested")
        self.assertEqual(record["validatedHeadOid"], HEAD)
        self.assertEqual(self.effects("close"), [])

    def test_followup_issue_written_before_crash_is_reconciled(self):
        self.tracked_pr()
        self.github.add_pr(7, queued=False, merged=True)
        self.github.merge_evidence()

        def crash(effect):
            if effect[0] == "issue":
                raise SimulatedCrash

        self.github.after_write = crash
        with self.assertRaises(SimulatedCrash):
            self.once()
        self.github.after_write = None
        self.once()

        self.assertEqual(self.state.get_pr(REPO, 7)["state"], "post-merge-done")
        self.assertEqual([e[1] for e in self.effects("issue")], ["autopilot:followup"])
        self.assertEqual(self.state.pending_intents(), {})

    def test_in_progress_run_revisited_after_cursor_passes_it(self):
        self.config["repos"][REPO]["watchMainRed"] = True
        self.state.set_cursor(REPO, 19)
        self.github.runs = {20: ci(20, "push", conclusion=None), 21: ci(21, "push", conclusion="success")}
        self.once()
        self.assertEqual(self.state.get_cursor(REPO), 21)
        self.assertEqual(self.state.get_run(REPO, 20, 1)["state"], "pending")

        self.github.runs[20].update(conclusion="failure", status="completed")
        self.github.unlisted_runs.add(20)
        self.once()

        self.assertEqual(self.state.get_cursor(REPO), 21)
        self.assertIsNotNone(self.state.get_narrowed(REPO))
        self.assertEqual(self.state.get_run(REPO, 20, 1)["state"], "red-classified")

    def test_crash_after_notifying_in_github_does_not_repeat_either_channel(self):
        self.tracked_pr(since=OLD)

        def crash(effect):
            if effect[0] == "comment":
                raise SimulatedCrash

        self.github.after_write = crash
        with self.assertRaises(SimulatedCrash):
            self.once()
        self.github.after_write = None
        self.once()

        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(len(self.effects("comment")), 1)
        self.assertEqual(self.state.pending_notifications(), [])

    def test_narrow_pr_recovers_both_branch_push_and_pr_creation(self):
        io = LOCAL_IO("watch-token", None)
        branch = "autopilot/narrow-100"

        def git(*args):
            if args[0] == "status":
                return " M .agent/config.json"
            if args[0] == "rev-parse":
                return PATCH
            if args[0] == "push":
                self.assertNotIn("--force", args)
                self.github.narrow_refs[branch] = PATCH
                self.github.effect("narrow-push", branch)
            return ""

        def process(args, **kwargs):
            if args[0] == "python3" and "narrow" in args:
                return subprocess.CompletedProcess(args, 0, stdout="", stderr="")
            return self.fake_process(args, **kwargs)

        def narrow():
            return io.open_narrow_pr(REPO, "main", None, 100, "reason", watch_state=self.state)

        with mock.patch.object(io, "api", side_effect=self.github.api), \
                mock.patch.object(io, "bot_identity", return_value=BOT), \
                mock.patch.object(cli, "find_project_config", return_value=__file__), \
                mock.patch.object(cli.Work, "git", side_effect=git), \
                mock.patch.object(subprocess, "run", side_effect=process):
            for effect in ("narrow-push", "narrow-pr"):
                def crash(event):
                    if event[0] == effect:
                        raise SimulatedCrash
                self.github.after_write = crash
                with self.state.lock(), self.assertRaises(SimulatedCrash):
                    narrow()
            self.github.after_write = None
            with self.state.lock():
                self.assertEqual(narrow(), f"https://github.com/{REPO}/pull/900")

        self.assertEqual(len(self.effects("narrow-push")), 1)
        self.assertEqual(len(self.effects("narrow-pr")), 1)
        self.assertEqual(self.state.pending_intents(), {})


class ReleaseGitHub(FakeGitHub):
    owner = {"id": 7, "type": "User"}

    def __init__(self, state):
        super().__init__(state)
        self.ancestors = set()
        self.edits = {}

    def _api(self, path, method, body):
        result = super()._api(path, method, body)
        return dict(result, full_name=REPO.upper(), owner=self.owner) if path == f"repos/{REPO}" else result

    def release_is_ancestor(self, repo, older, newer):
        assert repo == REPO
        return older == newer or (older, newer) in self.ancestors

    def release_main_workflows(self, repo, target):
        return {"CI"}

    def release_workflow_name(self, repo, run_id):
        assert repo == REPO
        return self.runs[run_id]["name"]

    def release_issue(self, repo, number):
        return self.api(f"repos/{repo}/issues/{number}")

    def release_comment_edited_at(self, comment):
        return self.edits.get(comment["id"])


class ReleaseWatchCase(WatchTestCase):
    def setUp(self):
        super().setUp()
        self.github = ReleaseGitHub(self.state)
        self.local_io.return_value = self.github
        self.config["repos"][REPO]["watchMainRed"] = True
        self.policy = dict(limits.load_limits(), schema=limits.V2_SCHEMA, release_repos=[REPO.upper()])
        policy = mock.patch.object(limits, "load_limits", return_value=self.policy)
        self.addCleanup(policy.stop)
        policy.start()
        self.launches = []
        self.real_spawn = cli.spawn_watch_release
        launcher = mock.patch.object(cli, "spawn_watch_release", side_effect=self.launch)
        self.launcher = launcher.start()
        self.addCleanup(launcher.stop)
        self.state.set_cursor(REPO, 0)

    def launch(self, repo, option, value):
        with WatchState(self.state.path.parent).lock():
            self.launches.append((repo, option, value))

    def successful_push(self, number, sha=MAIN, *, workflow_id=19, name="CI", attempt=1):
        self.github.runs[number] = dict(ci(number, "push", head=sha, conclusion="success", attempt=attempt),
                                        workflow_id=workflow_id, name=name)

    def events(self, event):
        return [row for row in LOCAL_IO.ledger_events() if row["event"] == event]


class ReleaseQueueTest(ReleaseWatchCase):
    def test_successful_default_push_enqueues_once_and_persists_workflow_id(self):
        self.successful_push(10)
        self.successful_push(11)
        self.successful_push(12, PATCH)
        self.github.runs[12]["head_branch"] = "feature"
        self.github.runs[13] = ci(13, conclusion="success")

        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO)["candidates"], [MAIN])
        self.assertEqual(self.state.get_run(REPO, 10, 1)["workflow_id"], 19)
        self.assertEqual(self.state.get_cursor(REPO), 11)
        self.assertEqual(self.launches, [(REPO, "--target", MAIN)])

    def test_candidate_is_durable_before_cursor_and_replays_without_duplicate(self):
        self.successful_push(10)
        with mock.patch.object(self.state, "set_cursor", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.once()
        reopened = WatchState(self.directory)
        self.assertEqual(reopened.get_release(REPO)["candidates"], [MAIN])
        self.assertEqual(reopened.get_cursor(REPO), 0)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.once(), 0)
        self.assertEqual(reopened.get_release(REPO)["candidates"], [MAIN])
        self.assertEqual(reopened.get_cursor(REPO), 10)

    def test_crash_before_enqueue_retries_success_after_pending_run_has_passed_cursor(self):
        self.github.runs[10] = ci(10, "push", conclusion=None)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 10)
        self.successful_push(10)
        with mock.patch.object(self.state, "enqueue_release_candidate", side_effect=SimulatedCrash):
            with self.assertRaises(SimulatedCrash):
                self.once()
        reopened = WatchState(self.directory)
        self.assertEqual(reopened.get_run(REPO, 10, 1)["state"], "pending")
        self.assertEqual(reopened.get_release(REPO), {})
        self.assertEqual(self.once(), 0)
        self.assertEqual(reopened.get_run(REPO, 10, 1)["state"], "green")
        self.assertEqual(reopened.get_release(REPO)["candidates"], [MAIN])
        self.assertEqual(self.launches, [(REPO, "--target", MAIN)])

    def test_first_main_watch_keeps_historical_successes_out_of_queue(self):
        self.state = self.github.state = WatchState(self.directory / "initial", clock=lambda: NOW)
        self.successful_push(10)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 10)
        self.assertEqual(self.state.get_release(REPO), {})
        self.successful_push(11, PATCH)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", PATCH)])

    def test_descendant_is_chosen_then_ancestors_are_covered_on_done(self):
        self.github.ancestors.add((HEAD, MAIN))
        # Arrival order alone cannot choose the head.
        self.successful_push(10, MAIN)
        self.successful_push(11, HEAD)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", MAIN)])

        self.state.set_release(REPO, state="done", target=MAIN, version="1.0.1")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO)["state"], "done")
        self.assertEqual(self.state.get_release(REPO)["candidates"], [])
        self.assertEqual([row["target"] for row in self.events("watch-release-covered")], [HEAD])
        self.assertEqual(self.launches, [(REPO, "--target", MAIN)])

    def test_incomparable_candidates_are_preserved_and_reported(self):
        self.successful_push(10, MAIN)
        self.successful_push(11, HEAD)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO)["candidates"], [MAIN, HEAD])
        self.assertEqual(self.launches, [])
        self.assertEqual(self.events("watch-release-diverged")[0]["candidates"], [MAIN, HEAD])

    def test_incomparable_candidates_notify_once_per_set(self):
        self.successful_push(10, MAIN)
        self.successful_push(11, HEAD)
        self.assertEqual(self.once(), 0)
        notice, = self.state.pending_notifications()
        self.assertTrue(notice["release"])
        self.assertIn("候选", notice["body"])
        self.assertIn(MAIN, notice["body"])
        self.assertIn(HEAD, notice["body"])
        self.state.set_release(REPO, candidates=[HEAD, MAIN])
        self.assertEqual(self.once(), 0)
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(self.state.pending_notifications(), [])
        self.assertEqual(self.launches, [])

    def test_blocked_candidate_does_not_prevent_dispatching_another_target(self):
        self.state.set_release(REPO, candidates=[MAIN], blocked={"target": MAIN, "reason": "分叉", "at": RECENT})
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.successful_push(10, PATCH)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", PATCH)])

    def test_each_divergent_target_is_kept_in_history_without_blocking_later_candidates(self):
        self.state.set_repo(REPO, lastReleasedSha=BASE)
        for run, target in ((10, MAIN), (11, HEAD)):
            self.successful_push(run, target)
            self.assertEqual(self.once(), 0)
            self.assertEqual(self.state.get_release(REPO)["blocked"]["target"], target)
        self.assertEqual(self.state.get_release(REPO)["candidates"], [MAIN, HEAD])

        self.github.ancestors.add((BASE, PATCH))
        self.successful_push(12, PATCH)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", PATCH)])
        self.assertEqual(len(self.effects("desktop")), 2)

    def test_legacy_preissue_order_pause_does_not_hold_new_candidate(self):
        self.state.set_release(REPO, state="paused", target=MAIN, issue=None, version=None, step="order",
                               pause={"step": "order", "reason": "分叉", "at": RECENT}, candidates=[MAIN, PATCH])
        self.assertEqual(self.once(), 0)
        current = self.state.get_release(REPO)
        self.assertIsNone(current["state"])
        self.assertEqual(current["blocked"]["target"], MAIN)

    def test_auto_release_false_skips_main_push_queue_while_keeping_watch_main_red(self):
        self.config["repos"][REPO]["autoRelease"] = False
        self.successful_push(10, MAIN)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO).get("candidates", []), [])
        self.assertEqual(self.launches, [])

        del self.config["repos"][REPO]["autoRelease"]
        self.config["autoRelease"] = False
        self.successful_push(11, PATCH)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO).get("candidates", []), [])
        self.assertEqual(self.launches, [])

        self.github.runs[12] = dict(ci(12, "push", head=HEAD, conclusion="failure"), workflow_id=19, name="CI")
        self.assertEqual(self.once(), 0)
        self.assertTrue(self.state.get_repo(REPO)["narrowed"])
        self.assertEqual(len(self.github.issues), 1)
        self.assertIn("autopilot:degrade", self.github.issues[0]["labels"])
        self.assertEqual(self.launches, [])

    def test_covered_cleanup_preserves_incomparable_candidate(self):
        self.github.ancestors.add((HEAD, MAIN))
        self.state.set_release(REPO, state="done", target=MAIN, candidates=[HEAD, MAIN, PATCH])
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO)["candidates"], [PATCH])
        self.assertEqual(self.state.get_release(REPO)["blocked"]["target"], PATCH)
        self.assertEqual(self.events("watch-release-diverged")[0]["candidates"], [PATCH])
        self.assertEqual(self.launches, [])

    def test_completed_release_covers_pending_ancestors_even_with_a_new_hold(self):
        self.github.ancestors.add((HEAD, MAIN))
        self.state.set_release(REPO, state="done", target=MAIN, candidates=[HEAD, MAIN])
        self.state.set_frozen(True)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO)["candidates"], [])
        self.assertEqual([row["target"] for row in self.events("watch-release-covered")], [HEAD])
        self.assertEqual(self.launches, [])

    def test_unfinished_candidate_stays_and_a_newer_one_takes_priority(self):
        self.successful_push(10, COMMIT)
        self.assertEqual(self.once(), 0)
        io = TargetIO()
        io.repo, io.full_name = REPO, REPO.upper()
        io.modules[0].update(overallDesign=None, status="in_progress")
        with mock.patch.object(io, "release_state", return_value=self.state), \
                mock.patch.object(engine, "load_limits", return_value=self.policy):
            outcome = engine.run(io, REPO, target=COMMIT)
        self.assertIn("需求未做完", outcome["reason"])
        self.assertEqual(io.writes(), [])
        self.assertEqual(self.state.get_release(REPO)["candidates"], [COMMIT])
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", COMMIT)] * 2)
        self.github.ancestors.add((COMMIT, PATCH))
        self.successful_push(11, PATCH)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches[-1], (REPO, "--target", PATCH))
        self.assertEqual(self.state.get_release(REPO)["candidates"], [COMMIT, PATCH])

    def test_active_release_keeps_new_successes_without_dispatch(self):
        self.successful_push(10, MAIN)
        for phase in ("running", "waiting-human", "paused", "finishing"):
            with self.subTest(phase=phase):
                self.state.set_release(REPO, state=phase, target=HEAD)
                self.assertEqual(self.once(), 0)
                self.assertEqual(self.state.get_release(REPO)["candidates"], [MAIN])
                self.assertEqual(self.state.get_release(REPO)["state"], phase)
                self.assertEqual(self.launches, [])

    def test_nonpilot_or_disabled_main_watch_does_not_enqueue(self):
        self.successful_push(10)
        self.config["repos"][REPO]["watchMainRed"] = False
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 0)
        self.policy["release_repos"] = ["other/widget"]
        self.config["repos"][REPO]["watchMainRed"] = True
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 10)
        self.assertEqual(self.state.get_release(REPO), {})
        self.assertEqual(self.launches, [])

    def test_supervisor_starts_detached_and_inherits_no_git_or_github_credentials(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "token", "GITHUB_ENTERPRISE_TOKEN": "token",
                                         "GIT_CONFIG_COUNT": "1"}), \
                mock.patch.object(subprocess, "Popen") as popen:
            popen.return_value.pid = 1234
            self.assertEqual(self.real_spawn(REPO, "--target", MAIN), 1234)
        command = popen.call_args.args[0]
        self.assertEqual(command[1:3], ["-B", "-c"])
        self.assertEqual(command[-3:], [REPO, "--target", MAIN])
        options = popen.call_args.kwargs
        self.assertEqual(options["cwd"], cli.HUB)
        self.assertTrue(options["start_new_session"])
        self.assertTrue(options["close_fds"])
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertTrue({"GH_TOKEN", "GITHUB_ENTERPRISE_TOKEN", "GIT_CONFIG_COUNT"}.isdisjoint(options["env"]))

    def test_supervisor_requires_persisted_dispatch_and_logs_child_result(self):
        with mock.patch.object(subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, "需求未做完，这次不发\n", "ghs_fake_token\n")
            cli.watch_release_process(REPO, "--target", MAIN)
            run.assert_not_called()
            self.state.set_release(REPO, candidates=[MAIN], watchPid=os.getpid())
            cli.watch_release_process(REPO, "--target", MAIN)
        self.assertEqual(run.call_args.args[0],
                         [sys.executable, "-B", "orchestrator/cli.py", "release", "--repo", REPO, "--target", MAIN])
        self.assertEqual(run.call_args.kwargs["cwd"], cli.HUB)
        self.assertTrue(run.call_args.kwargs["close_fds"])
        event, = self.events("watch-release-exit")
        self.assertEqual((event["target"], event["returncode"], event["stdout"], event["stderr"]),
                         (MAIN, 1, "需求未做完，这次不发", "[redacted]"))
        self.assertIsNone(self.state.get_release(REPO)["watchPid"])
        self.assertEqual(self.state.get_release(REPO)["candidates"], [MAIN])

    def test_release_child_uses_supervisor_python(self):
        self.state.set_release(REPO, candidates=[MAIN], watchPid=os.getpid())
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run, \
                mock.patch.object(sys, "executable", "current-interpreter"):
            cli.watch_release_process(REPO, "--target", MAIN)
        self.assertEqual(run.call_args.args[0][0], "current-interpreter")

    def test_watch_loop_reaps_completed_children_with_nonblocking_wait(self):
        with mock.patch.object(os, "waitpid", side_effect=[(42, 0), (43, 0), (0, 0), ChildProcessError]) as waitpid, \
                mock.patch.object(cli.time, "sleep", side_effect=[None, KeyboardInterrupt]):
            self.assertEqual(self.command("watch"), 0)
        self.assertEqual(waitpid.call_args_list, [mock.call(-1, os.WNOHANG)] * 4)


class ReleaseDispatchTest(ReleaseWatchCase):
    def setUp(self):
        super().setUp()
        self.now = NOW
        self.state = self.github.state = WatchState(self.directory, clock=lambda: self.now)
        self.state.set_release(REPO, candidates=[MAIN])

    def child_failure(self, result, *, option="--target", value=MAIN):
        self.state.set_release(REPO, watchPid=os.getpid())
        with mock.patch.object(subprocess, "run") as run:
            if isinstance(result, OSError):
                run.side_effect = result
            else:
                run.return_value = result
            cli.watch_release_process(REPO, option, value)

    def test_unclaimed_dispatch_failures_back_off_and_notify_at_first_and_cap(self):
        # Test both token setup failure and inability to spawn the child.
        nonzero = subprocess.CompletedProcess([], 2, "", "换不出机器人令牌 ghs_fake_token")
        missing = FileNotFoundError(2, "No such file or directory", "python3")
        for count, delay in enumerate((5, 15, 60, 60), 1):
            failure = nonzero if count == 1 else missing
            self.child_failure(failure)
            record = self.state.get_release(REPO)
            self.assertEqual(record.get("dispatchFailure"), {
                "target": MAIN, "option": "--target", "returncode": 2 if count == 1 else None,
                "detail": "换不出机器人令牌 [redacted]" if count == 1 else "No such file or directory",
                "at": self.now.isoformat(), "count": count,
            })
            self.assertIsNone(record["watchPid"])
            self.assertEqual(len(self.state.pending_notifications()), int(count in (1, 3)))
            self.now += timedelta(minutes=delay, seconds=-1)
            self.assertEqual(self.once(), 0)
            self.assertEqual(len(self.launches), count - 1)
            self.now += timedelta(seconds=1)
            self.assertEqual(self.once(), 0)
            self.assertEqual(len(self.launches), count)
        self.assertEqual(len(self.effects("desktop")), 2)

    def test_new_target_and_watch_resume_clear_dispatch_backoff(self):
        failure = subprocess.CompletedProcess([], 2, "", "令牌签发失败")
        self.child_failure(failure)
        self.github.ancestors.add((MAIN, PATCH))
        self.successful_push(10, PATCH)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", PATCH)])
        self.assertIsNone(self.state.get_release(REPO).get("dispatchFailure"))
        self.child_failure(failure, value=PATCH)
        self.assertIsNotNone(self.state.get_release(REPO).get("dispatchFailure"))
        self.assertEqual(self.command("watch", "--resume", REPO.upper()), 0)
        self.assertIsNone(self.state.get_release(REPO).get("dispatchFailure"))
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", PATCH)] * 2)

    def test_supervisor_spawn_error_is_subject_to_dispatch_backoff(self):
        self.launcher.side_effect = OSError("无法启动监督进程")
        self.once()
        failure = self.state.get_release(REPO).get("dispatchFailure")
        self.assertIsNotNone(failure)
        self.assertEqual((failure["target"], failure["returncode"], failure["count"]), (MAIN, None, 1))
        self.once()
        self.assertEqual(self.launcher.call_count, 1)

    def test_child_that_pauses_release_does_not_add_dispatch_failure(self):
        self.state.set_release(REPO, watchPid=os.getpid())

        def pause(*args, **kwargs):
            self.state.set_release(REPO, target=MAIN, state="paused", pause={"reason": "步骤失败"}, issue=100)
            return subprocess.CompletedProcess([], 1, "步骤失败", "")

        with mock.patch.object(subprocess, "run", side_effect=pause):
            cli.watch_release_process(REPO, "--target", MAIN)
        self.assertIsNone(self.state.get_release(REPO).get("dispatchFailure"))

    def test_child_that_claims_but_defers_candidate_is_not_a_dispatch_failure(self):
        io = TargetIO()
        io.modules[0].update(overallDesign=None, status="in_progress")
        self.state.set_release(PILOT, candidates=[COMMIT], watchPid=os.getpid())

        def defer(*args, **kwargs):
            result = engine.run(io, PILOT, target=COMMIT)
            self.assertIn("需求未做完", result["reason"])
            return subprocess.CompletedProcess([], result["code"], result["reason"], "")

        with mock.patch.object(subprocess, "run", side_effect=defer), \
                mock.patch.object(io, "release_state", return_value=self.state), \
                mock.patch.object(engine, "load_limits", return_value={"release_repos": [PILOT]}), \
                mock.patch.object(os, "getppid", return_value=os.getpid()):
            cli.watch_release_process(PILOT, "--target", COMMIT)
        self.assertIsNone(self.state.get_release(PILOT).get("dispatchFailure"))
        self.assertIsNone(self.state.get_release(PILOT)["state"])


GUARD_CASES = {
    "freeze": "冻结", "narrow": "收紧", "watch pause": "巡检暂停",
    "workflow pause": "工作流", "red": "工作流", "degrade": "降级 issue",
}


def set_release_guard(state, repo, kind, issues):
    if kind == "freeze":
        state.set_frozen(True)
    elif kind == "narrow":
        state.narrow_repo(repo, "main-red", "11:1")
    elif kind == "watch pause":
        state.set_repo(repo, pause={"reason": "API 失败"})
    elif kind == "degrade":
        issues.append(dict(number=100, state="open", labels=["autopilot:degrade"], body="降级待处理"))
    else:
        state.set_run(repo, 11, 1, event="push", headSha=HEAD, workflow_id=19,
                      state="paused" if kind == "workflow pause" else "red-classified",
                      pause={"reason": "配置错误"} if kind == "workflow pause" else None)
        state.set_run(repo, 12, 1, event="push", headSha=MAIN, state="green", workflow_id=20)


class ReleaseGuardTest(ReleaseWatchCase):
    def test_recovery_read_errors_do_not_pause_inspection_or_open_release_guard(self):
        failures = (("release_is_ancestor", ApiError("compare 失败")),
                    ("release_workflow_name", NotFound("workflow 未读到")),
                    ("release_main_workflows", flow.Stop("eligibility", "无法读取降级 caller")),
                    ("release_main_workflows", OSError("clone 失败")),
                    ("release_main_workflows", subprocess.TimeoutExpired("clone", 60)))
        for index, (method, error) in enumerate(failures):
            with self.subTest(method=method, error=error):
                self.state = self.github.state = WatchState(self.directory / str(index), clock=lambda: NOW)
                self.state.set_cursor(REPO, 12)
                self.state.set_run(REPO, 11, 1, event="push", headSha=HEAD, state="paused", pause={"reason": "红"})
                self.state.set_run(REPO, 12, 1, event="push", headSha=MAIN, state="green")
                self.github.runs.clear()
                self.github.runs[11] = ci(11, "push", head=HEAD, conclusion="startup_failure")
                self.successful_push(12)
                self.successful_push(13, PATCH)
                self.github.ancestors = {(HEAD, MAIN)}
                with mock.patch.object(self.github, method, side_effect=error):
                    self.assertEqual(self.once(), 0)
                    self.assertNotIn("pause", self.state.get_repo(REPO))
                    self.assertEqual(self.state.get_cursor(REPO), 13)
                    self.assertEqual(self.state.get_run(REPO, 11, 1)["state"], "paused")
                    self.assertIn("尚无后继成功", cli.watch.release_guard(self.state, REPO, self.github))
                self.assertEqual(self.launches, [])
                event = self.events("watch-release-recovery-error")[-1]
                self.assertEqual((event["run_id"], event["attempt"]), (11, 1))
                expected = "本机命令超时" if isinstance(error, subprocess.TimeoutExpired) else str(error)
                self.assertIn(expected, event["detail"])

    def test_legacy_workflow_names_by_target_are_cached_across_watch_rounds(self):
        self.state.set_cursor(REPO, 12)
        self.state.set_run(REPO, 11, 1, event="push", headSha=HEAD, state="paused")
        self.state.set_run(REPO, 12, 1, event="push", headSha=MAIN, state="green", workflow_name="Other")
        self.github.runs[11] = ci(11, "push", head=HEAD, conclusion="startup_failure")
        self.github.ancestors = {(HEAD, MAIN)}
        with mock.patch.object(self.github, "release_main_workflows", return_value={"CI"}) as workflows, \
                mock.patch.object(cli.time, "sleep", side_effect=[None, KeyboardInterrupt]):
            self.assertEqual(self.command("watch"), 0)
        workflows.assert_called_once_with(REPO, MAIN)

    def test_recovery_error_keeps_dispatch_guard_closed_until_next_watch_round(self):
        self.state.set_cursor(REPO, 12)
        self.state.set_run(REPO, 11, 1, event="push", headSha=HEAD, state="paused", workflow_id=19)
        self.state.set_run(REPO, 12, 1, event="push", headSha=MAIN, state="green", workflow_id=19)
        self.github.runs[11] = ci(11, "push", head=HEAD, conclusion="startup_failure")
        self.github.ancestors = {(HEAD, MAIN), (HEAD, PATCH)}
        self.successful_push(13, PATCH)
        with mock.patch.object(self.github, "release_is_ancestor", side_effect=[ApiError("临时失败"), True]):
            self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_cursor(REPO), 13)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", PATCH)])

    def test_watch_and_engine_leave_guarded_candidates_unclaimed(self):
        for kind, reason in GUARD_CASES.items():
            with self.subTest(guard=kind):
                watch_state = self.state
                path = self.directory / kind
                self.state = self.github.state = WatchState(path, clock=lambda: NOW)
                try:
                    self.state.set_release(REPO, candidates=[MAIN])
                    self.github.issues = []
                    self.github.ancestors.add((HEAD, MAIN))
                    set_release_guard(self.state, REPO, kind, self.github.issues)
                    self.assertEqual(self.once(), 0)
                    self.assertEqual(self.state.get_release(REPO), {"candidates": [MAIN]})
                    self.assertEqual(self.launches, [])
                    self.assertEqual(self.effects("issue"), [])
                    self.assertIn("等守卫解除：" + reason, self.events("watch-release-blocked")[-1]["reason"])
                finally:
                    self.state = self.github.state = watch_state

                io = TargetIO()
                state = io.release_state()
                state.set_release(PILOT, candidates=[COMMIT])
                set_release_guard(state, PILOT, kind, io.degrade_issues)
                result = engine.run(io, PILOT, target=COMMIT)
                self.assertIn("等守卫解除：" + reason, result["reason"])
                self.assertEqual(state.get_release(PILOT), {"candidates": [COMMIT]})
                self.assertEqual(io.writes(), [])

    def test_started_release_pauses_before_next_step_for_each_guard(self):
        for kind, reason in GUARD_CASES.items():
            with self.subTest(guard=kind):
                io = TargetIO()
                state = io.release_state()
                execute = engine._execute

                def trip_guard(*args, **kwargs):
                    result = execute(*args, **kwargs)
                    set_release_guard(state, PILOT, kind, io.degrade_issues)
                    return result

                with mock.patch.object(engine, "_execute", side_effect=trip_guard):
                    outcome = engine.run(io, PILOT, target=COMMIT)
                release = state.get_release(PILOT)
                self.assertEqual(outcome["result"], "stopped", outcome)
                self.assertEqual(release["state"], "paused")
                self.assertEqual(release["step"], "full-test")
                self.assertIn(reason, release["pause"]["reason"])
                self.assertEqual(len(io.ran), 1)

    def test_preflight_rechecks_local_holds_after_reading_github(self):
        io = TargetIO()
        state = io.release_state()
        state.set_release(PILOT, candidates=[COMMIT])
        api = io.api

        def freeze_on_read(path, *args, **kwargs):
            if "?labels=autopilot:degrade&state=open" in path:
                state.set_frozen(True)
            return api(path, *args, **kwargs)

        with mock.patch.object(io, "api", side_effect=freeze_on_read):
            result = engine.run(io, PILOT, target=COMMIT)
        self.assertIn("等守卫解除：冻结", result["reason"])
        self.assertEqual(state.get_release(PILOT), {"candidates": [COMMIT]})
        self.assertEqual(io.writes(), [])

    def test_other_workflow_and_older_success_do_not_clear_but_later_descendant_does(self):
        self.state.set_cursor(REPO, 12)
        self.state.set_release(REPO, candidates=[MAIN])
        self.github.ancestors.add((HEAD, MAIN))
        set_release_guard(self.state, REPO, "workflow pause", self.github.issues)
        self.github.runs[11] = dict(ci(11, "push", head=HEAD, conclusion="startup_failure"), workflow_id=19)
        self.state.set_run(REPO, 10, 1, event="push", headSha=MAIN, state="green", workflow_id=19)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.successful_push(13, PATCH, workflow_id=19)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.successful_push(14, MAIN, workflow_id=19)
        self.assertEqual(self.once(), 0)
        # The guard has cleared. PATCH and MAIN still lack a common descendant in the queue.
        self.assertEqual(self.events("watch-release-diverged")[-1]["candidates"], [MAIN, PATCH])
        self.successful_push(15, BASE, workflow_id=19)
        self.github.ancestors.update({(HEAD, BASE), (MAIN, BASE), (PATCH, BASE)})
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", BASE)])

    def test_each_failed_workflow_needs_its_own_recovery(self):
        self.state.set_cursor(REPO, 12)
        self.state.set_release(REPO, candidates=[MAIN])
        self.github.ancestors.add((HEAD, MAIN))
        for run, workflow_id in ((10, 19), (11, 20)):
            self.state.set_run(REPO, run, 1, event="push", headSha=HEAD, state="paused", workflow_id=workflow_id)
            self.github.runs[run] = dict(ci(run, "push", head=HEAD), workflow_id=workflow_id)
        self.successful_push(13, MAIN, workflow_id=19)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.successful_push(14, MAIN, workflow_id=20)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", MAIN)])

    def test_legacy_run_is_released_only_by_main_ci_on_a_descendant(self):
        self.state.set_cursor(REPO, 10)
        self.state.set_run(REPO, 10, 1, event="push", headSha=HEAD, state="paused", pause={"reason": "红"})
        self.github.runs[10] = ci(10, "push", head=HEAD, conclusion="startup_failure")
        self.github.ancestors.add((HEAD, MAIN))
        self.successful_push(11, MAIN, workflow_id=20, name="Other")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.successful_push(12, MAIN)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", MAIN)])
        self.assertNotIn("workflow_id", self.state.get_run(REPO, 10, 1))

    def test_existing_success_without_a_workflow_name_uses_the_read_only_actions_io(self):
        self.state.set_run(REPO, 10, 1, event="push", headSha=MAIN, state="paused")
        self.state.set_run(REPO, 11, 1, event="push", headSha=MAIN, state="green")
        io = LOCAL_IO("issues-write", None)
        reader = mock.Mock()
        reader.api_optional.return_value = {"name": "CI"}
        with mock.patch.object(io, "release_read_io") as read_io, \
                mock.patch.object(io, "release_main_workflows", return_value={"CI"}), \
                mock.patch.object(io, "api", return_value=[]):
            read_io.return_value.__enter__.return_value = reader
            self.assertIsNone(cli.watch.release_guard(self.state, REPO, io))
        read_io.assert_called_once_with(REPO)
        reader.api_optional.assert_called_once_with(f"repos/{REPO}/actions/runs/11")

    def test_successful_rerun_of_already_observed_failure_clears_same_sha(self):
        self.state.set_cursor(REPO, 10)
        self.state.set_run(REPO, 10, 1, event="push", headSha=MAIN, state="paused", workflow_id=19)
        self.successful_push(10, attempt=2)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_run(REPO, 10, 2)["state"], "green")
        self.assertEqual(self.state.get_cursor(REPO), 10)
        self.assertEqual(self.launches, [(REPO, "--target", MAIN)])

    def test_later_start_of_an_older_run_id_can_recover_the_workflow(self):
        self.state.set_cursor(REPO, 12)
        self.state.set_release(REPO, candidates=[MAIN])
        self.state.set_run(REPO, 11, 1, event="push", headSha=MAIN, state="paused", workflow_id=19,
                           startedAt=RECENT)
        self.github.runs[11] = dict(ci(11, "push", conclusion="startup_failure"), workflow_id=19)
        self.state.set_run(REPO, 10, 1, event="push", headSha=MAIN, state="green", workflow_id=19,
                           startedAt=OLD)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.state.set_run(REPO, 10, 2, event="push", headSha=MAIN, state="green", workflow_id=19,
                           startedAt=NOW.isoformat())
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--target", MAIN)])

    def test_compare_reads_only_the_status_and_rejects_unrecognised_responses(self):
        io = LOCAL_IO("watch-token", None)
        for status, expected in (("ahead", True), ("identical", True), ("behind", False), ("diverged", False)):
            with self.subTest(status=status), mock.patch.object(io, "api", return_value={"status": status}) as api:
                self.assertIs(io.release_is_ancestor(REPO, HEAD, MAIN), expected)
                api.assert_called_once_with(f"repos/{REPO}/compare/{HEAD}...{MAIN}?per_page=1", paginate=False)
        with mock.patch.object(io, "api", return_value={}), self.assertRaises(ApiError):
            io.release_is_ancestor(REPO, HEAD, MAIN)


class ReleaseResumeTest(ReleaseWatchCase):
    def track_release(self, phase, *, since=RECENT, step="approve", pause=None, route="confirm"):
        self.state.set_release(REPO, state=phase, issue=100, step=step, pause=pause, since=since,
                               target=MAIN, version="1.0.1", route=route, candidates=[MAIN])
        start = dict(repo=REPO, target=MAIN, commit=MAIN, template="plugin-auto", route=route,
                     version="1.0.1", level="prepare", pipeline_sha256="d" * 64,
                     steps=["approve", "install-local", "verify-install", "record"])
        if route == "human":
            start["tagObject"] = PATCH
            start["steps"][0] = "await-release"
        self.github.issues.append(dict(number=100, state="open", labels=["autopilot:release"],
                                       created_at=RECENT, updated_at=RECENT, user=BOT_USER,
                                       body=flow.block(engine.START, start)))
        self.checklist = dict(seq=3, target=MAIN, version="1.0.1", route=route, reasons=[], modules=[],
                              steps=[{"id": step} for step in start["steps"]])
        self.checklist["fingerprint"] = engine._checklist_fingerprint(self.checklist)
        self.github.comment(100, flow.block(engine.CHECKLIST, self.checklist))

    def reply(self, text, user=None):
        item = self.github.comment(100, text)
        item.update(user=user or self.github.owner, created_at="2026-01-01T11:59:00Z",
                    updated_at="2026-01-01T11:59:00Z")
        return item["id"]

    def test_paused_owner_resume_dispatches_only_once_across_watch_rounds(self):
        self.track_release("paused")
        comment = self.reply("继续发版 3")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])
        self.assertEqual(self.state.get_release(REPO)["consumedCommentIds"], [comment])

    def test_pause_during_eligibility_can_resume_the_first_unfinished_pipeline_step(self):
        self.track_release("paused", step="eligibility")
        self.reply("继续发版 3")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])

    def test_valid_directive_waits_for_guard_without_being_consumed(self):
        self.track_release("paused")
        comment = self.reply("继续发版 3")
        self.state.set_repo(REPO, pause={"reason": "巡检出错"})
        self.assertEqual(self.once(), 0)
        self.assertIn(("GET", f"repos/{REPO}/issues/100/comments?per_page=100"), self.github.requests)
        self.assertEqual(self.launches, [])
        self.assertNotIn("consumedCommentIds", self.state.get_release(REPO))
        self.assertEqual(self.command("watch", "--resume", REPO), 0)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])
        self.assertEqual(self.state.get_release(REPO)["consumedCommentIds"], [comment])

    def test_failed_process_spawn_leaves_comment_available_after_backoff(self):
        now = NOW
        self.state = self.github.state = WatchState(self.directory, clock=lambda: now)
        self.track_release("paused")
        comment = self.reply("继续发版 3")
        self.launcher.side_effect = OSError("无法创建进程")
        self.assertEqual(self.once(), 1)
        self.assertEqual(self.launches, [])
        self.assertNotIn("consumedCommentIds", self.state.get_release(REPO))
        self.launcher.side_effect = self.launch
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        now += timedelta(minutes=5)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])
        self.assertEqual(self.state.get_release(REPO)["consumedCommentIds"], [comment])

    def test_waiting_owner_checklist_confirmation_dispatches_resume(self):
        self.track_release("waiting-human")
        self.reply("确认发版 " + self.checklist["fingerprint"][:8])
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])

    def test_auto_release_false_still_resumes_existing_waiting_release(self):
        self.config["repos"][REPO]["autoRelease"] = False
        self.track_release("waiting-human")
        self.reply("确认发版 " + self.checklist["fingerprint"][:8])
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])

    def test_handoff_watch_accepts_owner_approval_and_rejects_other_comments(self):
        self.track_release("waiting-human", route="human")
        directive = "确认发版 " + self.checklist["fingerprint"][:8]
        self.reply(directive, {"id": 88, "type": "User"})
        self.github.edits[self.reply(directive)] = RECENT
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.reply(directive)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])

    def test_watch_can_resume_paused_finishing_after_issue_was_closed(self):
        self.track_release("paused", step="close-issue", pause={"finishing": True})
        self.github.issues[0]["state"] = "closed"
        self.reply("继续发版 3")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])

    def test_non_owner_edited_wrong_fingerprint_and_old_checklist_stay_waiting(self):
        self.track_release("waiting-human")
        approval = "确认发版 " + self.checklist["fingerprint"][:8]
        self.reply(approval, {"id": 88, "type": "User"})
        edited = self.reply(approval)
        self.github.edits[edited] = RECENT
        self.reply("确认发版 00000000")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.reply(approval)
        self.checklist["seq"] += 1
        self.github.comment(100, flow.block(engine.CHECKLIST, self.checklist))
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.assertEqual(self.state.get_release(REPO)["state"], "waiting-human")

    def test_interrupted_local_step_requires_explicit_restart_step(self):
        self.track_release("paused", step="install-local", pause={"interrupted": True})
        self.state.set_release_intent(f"{REPO}:release:{MAIN}:1.0.1:install-local:execute",
                                      done=False, afterCommentId=1)
        self.reply("继续发版 3")
        self.reply("继续发版 3 从 record")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [])
        self.reply("继续发版 3 从 verify-install")
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])

    def test_waiting_over_24_hours_becomes_paused_with_reason(self):
        self.track_release("waiting-human", since=(NOW - timedelta(hours=24)).isoformat())
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO)["state"], "waiting-human")
        self.state.set_release(REPO, since=(NOW - timedelta(hours=24, seconds=1)).isoformat())
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO)["state"], "paused")
        self.assertIn("24 小时", self.state.get_release(REPO)["pause"]["reason"])
        self.assertEqual(self.launches, [])

    def test_timeout_retains_unconsumed_confirmation_posted_during_wait(self):
        self.track_release("waiting-human", since=(NOW - timedelta(hours=25)).isoformat())
        self.reply("确认发版 " + self.checklist["fingerprint"][:8])
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.get_release(REPO)["state"], "paused")
        self.assertEqual(self.launches, [])
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])

    def test_watch_resume_repo_clears_watch_pause_and_hold_only(self):
        self.track_release("paused", pause={"reason": "发版暂停"})
        self.state.set_repo(REPO, narrowed={"reason": "收紧"}, pause={"reason": "巡检出错"})
        before = self.state.get_release(REPO)
        self.assertEqual(self.command("watch", "--resume", REPO.upper()), 0)
        self.assertEqual(self.state.get_repo(REPO), {"cursor": 0})
        self.assertEqual(self.state.get_release(REPO), before)
        self.assertEqual(self.launches, [])

    def test_unclaimed_resume_dispatch_retries_the_same_owner_comment_after_backoff(self):
        now = NOW
        self.state = self.github.state = WatchState(self.directory, clock=lambda: now)
        self.track_release("waiting-human")
        self.reply("确认发版 " + self.checklist["fingerprint"][:8])
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)])
        self.state.set_release(REPO, watchPid=os.getpid())
        with mock.patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 2, "", "令牌失败")):
            cli.watch_release_process(REPO, "--resume", "100")
        record = self.state.get_release(REPO)
        self.assertEqual(record.get("consumedCommentIds"), [])
        self.assertEqual((record["dispatchFailure"]["target"], record["dispatchFailure"]["option"]), (MAIN, "--resume"))
        self.assertEqual(record["state"], "waiting-human")
        self.assertEqual(self.once(), 0)
        self.assertEqual(len(self.launches), 1)
        now += timedelta(minutes=5)
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.launches, [(REPO, "--resume", 100)] * 2)


class ReleaseNoticeTest(ReleaseWatchCase):
    def record_release(self, version, target=BASE, *, ready=True, run_id=123):
        link = f"https://github.com/{REPO}/releases/tag/v{version}"
        self.state.released_put(REPO, version, dict(target=target, tagObject=PATCH, pushedBy=None,
                                                   ready=ready, runId=run_id, attempt=2,
                                                   releaseUrl=link, issue=55))
        return link

    def report(self, *args):
        return self.command("report-failure", "--repo", REPO.upper(), "--stage", "release",
                            "--detail", "安装后发现问题", *args)

    def test_main_red_selects_latest_ready_ancestor_and_ignores_unready_and_unrelated(self):
        self.github.ancestors = {(HEAD, MAIN), (BASE, MAIN)}
        self.record_release("1.9.0", HEAD)
        link = self.record_release("1.10.0", BASE)
        self.record_release("1.11.0", MAIN, ready=False)
        self.record_release("2.0.0", PATCH)
        self.github.runs[20] = ci(20, "push")
        self.assertEqual(self.once(), 0)
        desktop, = self.effects("desktop")
        for evidence in ("涉及的已发版本 v1.10.0", "tag v1.10.0", link, "运行 123",
                         f"https://github.com/{REPO}/issues/55"):
            self.assertIn(evidence, desktop[1])
        for excluded in ("v1.9.0", "v1.11.0", "v2.0.0"):
            self.assertNotIn(excluded, desktop[1])
        notices = [c["body"] for c in self.github.comments[100] if "autopilot-watch-notice" in c["body"]]
        self.assertEqual(len(notices), 1)
        self.assertIn("涉及的已发版本 v1.10.0", notices[0])
        self.assertFalse(any(method == "DELETE" for method, _ in self.github.requests))

    def test_main_red_accepts_equal_sha(self):
        self.github.ancestors = {(BASE, MAIN)}
        self.record_release("1.0.0")
        self.record_release("1.0.1", MAIN)
        self.github.runs[20] = ci(20, "push")
        self.assertEqual(self.once(), 0)
        self.assertIn("涉及的已发版本 v1.0.1", self.effects("desktop")[0][1])

    def test_main_red_leaves_version_out_if_no_ready_ancestor(self):
        self.record_release("1.1.0", MAIN, ready=False)
        self.record_release("2.0.0", PATCH)
        self.github.runs[20] = ci(20, "push")
        self.assertEqual(self.once(), 0)
        desktop, = self.effects("desktop")
        self.assertNotIn("涉及的已发版本", desktop[1])

    def test_release_report_without_pr_enqueues_evidence_only_once(self):
        link = self.record_release("1.3.0")
        initial_release = self.state.released_get(REPO, "1.3.0")
        for _ in range(2):
            self.assertEqual(self.report("--version", "v1.3.0"), 0)
        item, = self.state.pending_notifications()
        self.assertEqual((item["target"], item["repo"], item["number"]), ("user", REPO, None))
        for evidence in ("v1.3.0", "tag v1.3.0", "安装后发现问题", link, "运行 123",
                         f"https://github.com/{REPO}/issues/55"):
            self.assertIn(evidence, item["body"])
        self.assertEqual(self.state.read()["prs"], {})
        self.assertEqual(self.state.released_get(REPO, "1.3.0"), initial_release)
        self.assertEqual(self.github.effects, [])
        self.mint.assert_not_called()
        self.assertEqual(len(self.events("release_failure_reported")), 1)

    def test_release_report_unknown_version_still_notifies(self):
        self.assertEqual(self.report("--version", "v1.3.0"), 0)
        item, = self.state.pending_notifications()
        self.assertIn("v1.3.0", item["body"])
        self.assertIn("没有这个版本的发版记录", item["body"])

    def test_release_report_reads_issue_evidence_from_older_issue_intent(self):
        version = "1.3.0"
        self.state.released_put(REPO, version, dict(target=BASE, tagObject=PATCH, pushedBy=None, ready=True))
        key = f"{REPO}:release:{BASE}:{version}:issue:open"
        self.state.set_release_intent(key, done=True, result=[55, f"https://github.com/{REPO}/issues/55"])
        self.assertEqual(self.report("--version", f"v{version}"), 0)
        item, = self.state.pending_notifications()
        self.assertIn(f"https://github.com/{REPO}/issues/55", item["body"])

    def test_release_report_requires_version_and_nonrelease_still_requires_pr(self):
        self.assertEqual(self.report(), 2)
        self.assertIn("--version", self.errors.getvalue())
        self.assertEqual(self.report("--version", "1.3.0"), 2)
        self.assertEqual(self.command("report-failure", "--repo", REPO, "--stage", "push", "--detail", "oops"), 2)
        self.assertEqual(self.state.pending_notifications(), [])

    def test_delivery_failure_keeps_release_notice_and_next_round_retries(self):
        self.record_release("1.3.0")
        self.assertEqual(self.report("--version", "v1.3.0"), 0)
        item, = self.state.pending_notifications()
        self.fail_desktop = True
        self.assertEqual(self.once(), 1)
        pending, = self.state.pending_notifications()
        self.assertEqual(pending["key"], item["key"])
        self.assertIn("发送失败", pending["pause"]["reason"])
        self.assertEqual(self.effects("desktop"), [])
        self.fail_desktop = False
        self.assertEqual(self.once(), 0)
        self.assertEqual(self.state.pending_notifications(), [])
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(self.report("--version", "v1.3.0"), 0)
        self.assertEqual(self.state.pending_notifications(), [])

    def test_human_timeout_queues_desktop_issue_and_responsible_session(self):
        self.state.set_release(REPO, state="waiting-human", target=MAIN, version="1.3.0", issue=100,
                               step="install-local", since=(NOW - timedelta(hours=25)).isoformat(), notify=["author"])
        start = dict(repo=REPO, target=MAIN, commit=MAIN, version="1.3.0", route="auto", level="auto-confirm",
                     template="plugin-auto", steps=["install-local"], pipeline_sha256="0" * 64)
        self.github.issues.append(dict(number=100, state="open", labels=["autopilot:release"], user=BOT_USER,
                                       created_at=RECENT, updated_at=RECENT, body=flow.block(engine.START, start)))
        self.assertEqual(self.once(), 0)
        record = self.state.get_release(REPO)
        self.assertEqual(record["state"], "paused")
        items = self.state.pending_notifications()
        self.assertCountEqual([item["target"] for item in items], ["user", "author"])
        for item in items:
            for evidence in ("24 小时", "install-local", f"https://github.com/{REPO}/issues/100"):
                self.assertIn(evidence, item["body"])
        self.assertEqual(next(item for item in items if item["target"] == "user")["number"], 100)
        self.assertEqual(self.effects("desktop"), [])
        self.assertEqual(self.effects("relay"), [])

        from orchestrator import watch

        send = watch.local_notice

        def check_notification(args, body=None):
            if Path(args[0]).name == "agent-relay":
                self.assertNotIn("--expects-reply", args)
            return send(args, body)

        with mock.patch.object(watch, "local_notice", side_effect=check_notification):
            self.fail_relay = True
            self.assertEqual(self.once(), 1)
            pending, = self.state.pending_notifications()
            self.assertEqual(pending["target"], "author")
            self.assertEqual(len(self.effects("desktop")), 1)
            self.assertIn("24 小时", self.github.comments[100][0]["body"])
            self.fail_relay = False
            self.assertEqual(self.once(), 0)
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual(len(self.effects("relay")), 1)
        self.assertEqual(self.state.pending_notifications(), [])

    def test_frozen_watch_can_deliver_release_notices(self):
        self.state.set_frozen(True)
        self.state.enqueue_notification("old-author", "PR notice", "pr-notice")
        self.assertEqual(self.report("--version", "v1.3.0"), 0)
        self.assertEqual(self.once(), 0)
        self.assertEqual(len(self.effects("desktop")), 1)
        self.assertEqual([item["key"] for item in self.state.pending_notifications()], ["pr-notice"])

    def test_unwoken_relay_notice_triggers_actionable_desktop_fallback(self):
        from orchestrator import watch

        for output, expect_fallback in (
            ('{"wake": null}', True),
            ('{"wake": {"state": "held"}}', True),
            ('{"wake": {"state": "queued"}}', False),
            ("", False),
        ):
            with self.subTest(output=output):
                self.assertEqual(watch.relay_unwoken(output), expect_fallback)

        for idx, (output, expected) in enumerate((
            ('{"wake": null}', 1),
            ('{"wake": {"state": "held"}}', 2),
            ('{"wake": {"state": "queued"}}', 2),
        ), start=1):
            self.relay_stdout = output
            self.state.enqueue_notification("agy-author", f"PR #{idx} failed", f"pr-{idx}", repo=REPO, number=idx)
            self.assertEqual(self.once(), 0)
            self.assertEqual(len(self.effects("desktop")), expected)
        self.assertIn(f"orchestrator/cli.py run --repo {REPO} --pr 1", self.effects("desktop")[0][1])


if __name__ == "__main__":
    unittest.main()
