"""Release engine tests with fake GitHub I/O and offline Git fixtures."""
import base64
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import contextlib
import copy
import hashlib
import io as text_io
import json
import os
from pathlib import Path
import shlex
import signal
import subprocess
import sys
import tempfile
from threading import Barrier, Event
import unittest
from unittest import mock
import weakref

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from admission import decide
from orchestrator.flow import block, rest_comment
from orchestrator.state import WatchState
from pipeline import engine, limits, model

REPO = "example/legacy-sandbox"
PILOT = "haigeerlab/autopilot-sandbox"
COMMIT = "a" * 40
NOW = "2026-11-22T01:00:00Z"
BOT = {"id": 123, "login": "autopilot[bot]", "app_slug": "autopilot"}
TAG_OBJECT = "f" * 40
VERSION = "1.3.0"
VERSION_REF = f"refs/tags/v{VERSION}"
RELEASE_URL = f"https://github.com/{PILOT}/releases/tag/v{VERSION}"


def authored(body, **changes):
    item = {"body": body, "user": {"id": BOT["id"], "type": "Bot"},
            "performed_via_github_app": {"slug": BOT["app_slug"]},
            "created_at": NOW, "updated_at": NOW}
    item.update(changes)
    return item


def step(identifier="publish", **changes):
    item = {"id": identifier, "at": "release", "run": "publish", "by": "ai",
            "auto_when": "release: auto-confirm", "stop_if": None, "evidence": ["stdout"]}
    item.update(changes)
    return item


class FakeWork:
    def __init__(self, io):
        self.io = io

    def run_release(self, command, version, repo, issue):
        self.io.ran.append((command, version, repo, issue))
        return copy.deepcopy(self.io.command_result)

    def file_evidence(self, path):
        content = self.io.files.get(path)
        if content is None:
            return None
        return {"path": path, "sha256": hashlib.sha256(content).hexdigest()}


class FakeIO:
    def __init__(self, steps=None):
        directory = tempfile.TemporaryDirectory()
        self.state_dir = directory.name
        weakref.finalize(self, directory.cleanup)
        self.repo = REPO
        self.pipeline = {"template": "sandbox", "class": "sandbox", "rollback": True,
                         "steps": steps if steps is not None else [step()]}
        self.contents = {".github/autopr/takeover.yml": "release: auto\n"}
        self.calls, self.comments, self.ran, self.clones, self.events = [], [], [], [], []
        self.issue = None
        self.command_result = {"exit": 0, "output": "ok\n"}
        self.files = {}
        self.commit = COMMIT
        self.label_exists = True

    def bot_identity(self):
        return BOT

    def release_state(self):
        return WatchState(self.state_dir)

    def api_optional(self, path):
        self.calls.append(("GET", path, None))
        if "/labels/" in path:
            return {"name": "autopilot:release"} if self.label_exists else None
        name = path.split("/contents/", 1)[1].split("?", 1)[0]
        text = self.contents.get(name)
        return {"content": base64.b64encode(text.encode()).decode()} if text is not None else None

    def api(self, path, method="GET", body=None):
        self.calls.append((method, path, body))
        if method == "GET":
            if path == "repos/" + self.repo:
                return {"default_branch": "main", "full_name": self.repo, "owner": {"type": "User", "id": 7}}
            if "/commits/" in path:
                return {"sha": self.commit}
            if "/comments" in path:
                return copy.deepcopy(self.comments)
            if path.endswith("/issues/9"):
                return copy.deepcopy(self.issue)
            if path.endswith("/issues?state=all&per_page=100"):
                return [copy.deepcopy(self.issue)] if self.issue else []
        if method == "POST" and path.endswith("/labels"):
            self.label_exists = True
            return body
        if method == "POST" and path.endswith("/issues"):
            self.issue = authored(body["body"], number=9, state="open",
                                  html_url="https://github.com/" + self.repo + "/issues/9")
            return copy.deepcopy(self.issue)
        if method == "POST" and path.endswith("/comments"):
            self.comments.append(authored(body["body"], id=len(self.comments) + 1))
            return self.comments[-1]
        if method == "PATCH":
            self.issue.update(body)
            return copy.deepcopy(self.issue)
        raise AssertionError((method, path, body))

    def release_issue(self, repo, number):
        return copy.deepcopy(self.issue)

    def resolve_pipeline(self, repo, ref, notes):
        self.calls.append(("GET", "pipeline@" + ref, None))
        return copy.deepcopy(self.pipeline)

    @contextlib.contextmanager
    def release_checkout(self, repo, base_ref, commit):
        self.clones.append((repo, base_ref, commit))
        yield FakeWork(self)

    def now(self):
        return NOW

    def ledger(self, event):
        self.events.append(event)

    def ledger_events(self, *, strict=False):
        return list(self.events)

    def writes(self):
        return [call for call in self.calls if call[0] != "GET"]

    def records(self):
        return [engine.payload(c["body"], "autopilot-release-step") for c in self.comments
                if engine.payload(c["body"], "autopilot-release-step") is not None]


def run(io, **kwargs):
    if "resume" not in kwargs:
        kwargs.setdefault("version", "1.2.3")
    return engine.run(io, io.repo, **kwargs)


class ReleaseLevelTest(unittest.TestCase):
    def level(self, files):
        io = FakeIO()
        io.contents = files
        notes = []
        return engine.read_release_level(io, REPO, COMMIT, notes), notes

    def test_spec_guard_uses_project_release_only(self):
        for level in model.LEVELS:
            config = {"takeover": {"release": level}, "moduleTakeover": {"m": {"release": "auto"}}}
            actual, notes = self.level({"spec/CAPABILITY-MAP.md": "", ".agent/config.json": json.dumps(config),
                                        ".github/autopr/takeover.yml": "release: auto"})
            self.assertEqual(actual, level)
            self.assertEqual(notes, [])

    def test_presets_and_defaults(self):
        for value in ("none", "plan", "merge", {}, {"release": "invalid"}, "invalid", "human", "prepare", "auto-confirm", "auto", None, []):
            with self.subTest(value=value):
                actual, notes = self.level({"spec/CAPABILITY-MAP.md": "", ".agent/config.json":
                                            json.dumps({"takeover": value})})
                self.assertEqual(actual, "human")
        self.assertEqual(self.level({})[0], "human")
        self.assertEqual(self.level({"spec/CAPABILITY-MAP.md": ""})[0], "human")

    def test_interface_1_22_presets_are_human_without_notes(self):
        for value in ("none", "design", "merge"):
            with self.subTest(value=value):
                actual, notes = self.level({"spec/CAPABILITY-MAP.md": "", ".agent/config.json":
                                            json.dumps({"takeover": value})})
                self.assertEqual((actual, notes), ("human", []))
        config = {"takeover": {"design": "reviewer", "merge": "auto", "release": "prepare"}}
        actual, notes = self.level({"spec/CAPABILITY-MAP.md": "", ".agent/config.json": json.dumps(config)})
        self.assertEqual((actual, notes), ("prepare", []))

    def test_invalid_spec_guard_root_has_a_chinese_note(self):
        for config in ("[]", "null", "42"):
            actual, notes = self.level({"spec/CAPABILITY-MAP.md": "", ".agent/config.json": config})
            self.assertEqual(actual, "human")
            self.assertTrue(notes)

    def test_yaml_levels_and_unreadable_notes(self):
        for level in model.LEVELS:
            self.assertEqual(self.level({".github/autopr/takeover.yml": "release: " + level})[0], level)
        for text in ("release: invalid", "[]", "release: [", "release: null"):
            actual, notes = self.level({".github/autopr/takeover.yml": text})
            self.assertEqual(actual, "human")
            self.assertTrue(notes)
        actual, notes = self.level({"spec/CAPABILITY-MAP.md": "", ".agent/config.json": "{"})
        self.assertEqual(actual, "human")
        self.assertTrue(notes)
        self.assertNotIn("合并", "".join(notes))


class DecisionTest(unittest.TestCase):
    def test_waiting_matrix(self):
        for changes, reason in (({"run": "ask: 测试人员", "by": "human"}, "等 测试人员 确认"),
                                ({"by": "human"}, "这一步要你本人做：publish"),
                                ({"by": "external"}, "这一步由外部系统做：publish，做完告诉我"),
                                ({"auto_when": None}, "不写就永远等人")):
            state, text = engine.decision(step(**changes), "auto")
            self.assertEqual(state, "waiting")
            self.assertIn(reason, text)

    def test_ai_level_matrix(self):
        for current in model.LEVELS:
            for needed in model.LEVELS:
                state, reason = engine.decision(step(auto_when="release: " + needed), current)
                enough = model.LEVELS.index(current) >= model.LEVELS.index(needed)
                self.assertEqual(state, "execute" if enough else "waiting")
                if not enough:
                    self.assertEqual(reason, f"当前发布档位 {current} 低于这一步需要的 {needed}，要你确认后才做")


class FinalLevelTest(unittest.TestCase):
    own = "haigeerlab/spec-guard-plugin"
    kb = "haigeerlab/kb-plugin"
    pipeline = {"class": "plugin", "steps": []}
    fallback_reason = "上限文件缺失、读不懂或不是 v2，发布最高到 prepare"

    def setUp(self):
        v1 = {"schema": "autopilot.release-limits/v1", "pipeline_own": [self.own],
              "repo_caps": {self.kb: "auto-confirm"}, "sandbox_repos": []}
        v2 = dict(v1, schema="autopilot.release-limits/v2", release_repos=[self.own, self.kb])
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release-limits.json"
            missing = limits.load_limits(path)
            path.write_text(json.dumps(dict(v2, authorized_cap="auto")), encoding="utf-8")
            invalid = limits.load_limits(path)
        self.assertIsNone(missing)
        self.assertIsNone(invalid)
        self.policies = {"v1": v1, "v2 with cap": dict(v2, authorized_cap="auto-confirm"),
                         "v2 without cap": v2, "missing": missing, "invalid": invalid}

    def assert_route_levels(self, route, phase, confirmed, *, own_with_cap, own_without_cap, kb,
                            fallback="prepare", raw="auto"):
        expected = {"v2 with cap": (own_with_cap, kb), "v2 without cap": (own_without_cap, kb),
                    "v1": (fallback, fallback), "missing": (fallback, fallback), "invalid": (fallback, fallback)}
        for name, policy in self.policies.items():
            for repo, expected_level in zip((self.own, self.kb), expected[name]):
                with self.subTest(policy=name, repo=repo, route=route, phase=phase, confirmed=confirmed, raw=raw):
                    level, reasons = engine.final_level(route, phase, confirmed, raw, self.pipeline, policy,
                                                        repo=repo)
                    self.assertEqual(level, expected_level)
                    if name.startswith("v2"):
                        self.assertNotIn(self.fallback_reason, reasons)
                    else:
                        self.assertIn(self.fallback_reason, reasons)

    def test_auto_route(self):
        self.assert_route_levels("auto", "before", False, own_with_cap="auto-confirm", own_without_cap="prepare",
                                 kb="auto-confirm")

    def test_confirm_route_before_confirmation(self):
        self.assert_route_levels("confirm", "before", False, own_with_cap="prepare", own_without_cap="prepare",
                                 kb="prepare")

    def test_confirm_route_after_confirmation(self):
        self.assert_route_levels("confirm", "before", True, own_with_cap="auto-confirm", own_without_cap="prepare",
                                 kb="auto-confirm")

    def test_human_route_before_handoff(self):
        for confirmed in (False, True):
            self.assert_route_levels("human", "before", confirmed, own_with_cap="human", own_without_cap="human",
                                     kb="human", fallback="human")

    def test_human_route_after_handoff_before_confirmation(self):
        self.assert_route_levels("human", "handoff", False, own_with_cap="prepare", own_without_cap="prepare",
                                 kb="prepare")

    def test_human_route_after_handoff_and_confirmation(self):
        self.assert_route_levels("human", "handoff", True, own_with_cap="auto-confirm", own_without_cap="prepare",
                                 kb="auto-confirm")

    def test_explicit_human_level_still_caps_unconfirmed_routes(self):
        for route, phase in (("confirm", "before"), ("human", "handoff")):
            self.assert_route_levels(route, phase, False, own_with_cap="human", own_without_cap="human",
                                     kb="human", fallback="human", raw="human")

    def test_authorized_route_still_respects_explicit_human_repo_cap(self):
        policy = dict(self.policies["v2 with cap"], repo_caps={self.own: "human", self.kb: "human"})
        for repo in (self.own, self.kb):
            with self.subTest(repo=repo):
                level, reasons = engine.final_level("auto", "before", False, "auto", self.pipeline, policy, repo=repo)
                self.assertEqual(level, "human")
                self.assertTrue(any("仓库上限为 human" in reason for reason in reasons))

    def test_authorized_route_requests_auto_confirm_even_for_auto_capable_pipeline(self):
        pipeline = {"class": "site", "rollback": True, "steps": [step("rollback")]}
        self.assertEqual(engine.final_level("auto", "before", False, "auto", pipeline, self.policies["v2 with cap"],
                                            repo="haigeerlab/other"),
                         ("auto-confirm", []))

    def test_checklist_marks_waiting_steps_and_explains_insufficient_level(self):
        level, reasons = engine.final_level("auto", "before", False, "auto", self.pipeline, None, repo=self.kb)
        steps = [step("prepare", auto_when="release: prepare"), step(),
                 step("ask", run="ask: 等用户", by="human"), step("human", by="human"),
                 step("external", by="external"), step("missing-condition", auto_when=None)]
        before = copy.deepcopy(steps)
        prepared, publish, *manual = engine.checklist_steps(steps, level, reasons)

        self.assertEqual(prepared, dict(steps[0], needsUser=False, reason=None))
        self.assertIs(publish["needsUser"], True)
        self.assertIn("当前发布档位 prepare 低于这一步需要的 auto-confirm", publish["reason"])
        self.assertIn(self.fallback_reason, publish["reason"])
        for original, annotated in zip(steps[2:], manual):
            with self.subTest(step=original["id"]):
                self.assertEqual(annotated, dict(original, needsUser=True, reason=engine.decision(original, level)[1]))
        self.assertEqual(steps, before)


class ExecutionTest(unittest.TestCase):
    def test_success_evidence_blocks_summary_close_and_ledger(self):
        io = FakeIO([step("before", at="pre-merge"), step(evidence=["stdout", "url", "file"])])
        output = "https://example.com/first\nhttps://example.com/second\nFILE: dist/a.zip\n" + "\n".join(map(str, range(50)))
        io.command_result["output"] = output
        io.files["dist/a.zip"] = b"artifact"
        result = run(io)
        self.assertEqual(result["code"], 0, result)
        record = io.records()[0]
        self.assertEqual(record["id"], "publish")
        self.assertEqual(record["status"], "done")
        self.assertEqual(record["exit"], 0)
        self.assertIsNone(record["confirmed_words"])
        self.assertIsNone(record["reason"])
        self.assertEqual(record["evidence"]["stdout"], {"sha256": hashlib.sha256(output.encode()).hexdigest(),
                                                       "tail": list(map(str, range(10, 50)))})
        self.assertEqual(record["evidence"]["url"], "https://example.com/first")
        self.assertEqual(record["evidence"]["file"], {"path": "dist/a.zip", "sha256": hashlib.sha256(b"artifact").hexdigest()})
        self.assertIn("<details>", io.comments[0]["body"])
        start = engine.payload(io.issue["body"], "autopilot-release")
        self.assertEqual(start, {"version": "1.2.3", "commit": COMMIT, "template": "sandbox", "level": "auto-confirm",
                                 "level_raw": "auto", "level_cap_reason": result["level_cap_reason"],
                                 "pipeline_sha256": hashlib.sha256(json.dumps(io.pipeline, sort_keys=True).encode()).hexdigest(),
                                 "steps": ["publish"]})
        opened = next(c[2] for c in io.writes() if c[1].endswith("/issues"))
        self.assertEqual(opened["title"], "autopilot 发布 " + REPO + " v1.2.3")
        self.assertEqual(opened["labels"], ["autopilot:release"])
        self.assertIn("publish：done", io.comments[-1]["body"])
        self.assertEqual(io.issue["state"], "closed")
        self.assertEqual(io.events, [{"event": "release_done", "repo": REPO, "version": "1.2.3", "issue": 9, "at": NOW}])
        self.assertEqual(io.clones, [(REPO, "main", COMMIT)])
        self.assertEqual(io.ran, [("publish", "1.2.3", REPO, 9)])

    def test_missing_release_label_is_created_before_opening_issue(self):
        io = FakeIO()
        io.label_exists = False
        result = run(io)
        self.assertEqual(result["code"], 0)
        self.assertEqual(io.writes()[0][1], "repos/" + REPO + "/labels")
        self.assertEqual(io.writes()[0][2]["name"], "autopilot:release")
        self.assertTrue(io.label_exists)

    def test_resolved_segment_order_and_pre_merge_skip(self):
        config = {"extends": "sandbox", "remove": [s["id"] for s in model.load_template("sandbox")["steps"]],
                  "add": [dict(step(segment, at=segment, run=segment), stop_if="exit != 0")
                          for segment in reversed(model.SEGMENTS)]}
        io = FakeIO()
        io.pipeline = model.resolve(config)
        self.assertEqual(run(io)["code"], 0)
        self.assertEqual([command[0] for command in io.ran], list(model.SEGMENTS[1:]))
        self.assertEqual(len(io.clones), 1)

    def test_nonzero_and_missing_evidence_stop(self):
        for exit_code, evidence, stop_if, missing in ((7, [], None, "退出码 7"),
                (0, ["url"], None, "url"), (0, ["file"], None, "file"),
                (0, [], "missing: url", "url"), (0, [], "missing: file", "file"),
                (124, ["stdout"], None, "退出码 124")):
            with self.subTest(exit_code=exit_code, evidence=evidence, stop_if=stop_if):
                io = FakeIO([step(evidence=evidence, stop_if=stop_if), step("later")])
                io.command_result["exit"] = exit_code
                result = run(io)
                self.assertEqual((result["code"], result["result"]), (1, "stopped"))
                self.assertIn(missing, result["reason"])
                self.assertEqual(io.records()[0]["status"], "stopped")
                self.assertEqual(len(io.ran), 1)
                self.assertEqual(io.events, [])
                self.assertEqual(io.issue["state"], "open")

    def test_file_uses_first_marker_only(self):
        io = FakeIO([step(evidence=["file"])])
        io.command_result["output"] = "FILE: missing\nFILE: valid\n"
        io.files["valid"] = b"ok"
        self.assertEqual(run(io)["result"], "stopped")

    def test_waiting_does_not_clone_or_run(self):
        io = FakeIO([step(run="ask: 你", by="human")])
        result = run(io)
        self.assertEqual((result["code"], result["result"]), (1, "waiting"))
        self.assertEqual(io.ran, [])
        self.assertEqual(io.clones, [])
        self.assertEqual(io.records()[0]["reason"], "等 你 确认")
        self.assertIsNone(io.records()[0]["exit"])
        self.assertIn("--resume 9", result["resume_command"])
        self.assertIn("issues/9", result["url"])

    def test_dry_run_is_read_only_and_lists_every_step(self):
        io = FakeIO([step(), step("confirm", run="ask: 你", by="human"), step("later")])
        result = run(io, dry_run=True)
        self.assertEqual((result["code"], result["result"]), (0, "dry-run"))
        self.assertEqual([p["status"] for p in result["plan"]], ["execute", "waiting", "execute"])
        self.assertEqual(result["level"], "auto-confirm")
        self.assertEqual((io.writes(), io.ran, io.clones, io.events), ([], [], [], []))


class ReleaseCapIntegrationTest(unittest.TestCase):
    def test_own_plugin_uses_cap_for_every_decision_and_start_block(self):
        for raw in ("auto-confirm", "auto"):
            with self.subTest(raw=raw):
                io = FakeIO()
                io.repo = "example/own-plugin"
                io.contents[".github/autopr/takeover.yml"] = "release: " + raw
                io.pipeline = model.resolve({"extends": "sandbox", "remove": ["impact", "confirm"]})
                policy = dict(limits.load_limits(), pipeline_own=[io.repo])
                with mock.patch.object(engine, "load_limits", return_value=policy):
                    result = run(io)
                self.assertEqual((result["level_raw"], result["level"]), (raw, "prepare"))
                self.assertEqual(result["result"], "waiting")
                self.assertIn("当前发布档位 prepare", result["reason"])
                self.assertEqual([record["id"] for record in io.records()], ["prepare", "publish"])
                self.assertEqual(len(io.ran), 1)
                start = engine.payload(io.issue["body"], engine.START)
                self.assertEqual(start["level_raw"], raw)
                self.assertEqual(start["level"], "prepare")
                self.assertEqual(start["level_cap_reason"], result["level_cap_reason"])
                self.assertIn(result["level_cap_reason"], io.issue["body"])
                self.assertIn(result["level_cap_reason"], result["notes"])

    def test_eligible_auto_start_records_no_cap_reason(self):
        io = FakeIO([step(), step("rollback", auto_when="release: auto")])
        policy = dict(limits.load_limits(), sandbox_repos=[REPO])
        with mock.patch.object(engine, "load_limits", return_value=policy):
            result = run(io)
        self.assertEqual((result["code"], result["level_raw"], result["level"]), (0, "auto", "auto"))
        start = engine.payload(io.issue["body"], engine.START)
        self.assertEqual(start["level_raw"], "auto")
        self.assertIsNone(start["level_cap_reason"])
        self.assertEqual(result["notes"], [])
        self.assertEqual(len(io.ran), 2)

    def test_resume_reloads_current_limits_and_current_raw_level(self):
        io = FakeIO([step("confirm", run="ask: 你", by="human"), step()])
        self.assertEqual(run(io)["result"], "waiting")
        policy = {"schema": "autopilot.release-limits/v1", "pipeline_own": [REPO],
                  "repo_caps": {}, "sandbox_repos": [REPO]}
        io.contents[".github/autopr/takeover.yml"] = "release: auto-confirm"
        with mock.patch.object(engine, "load_limits", return_value=policy):
            result = run(io, resume=9, confirm="确认完成")
        self.assertEqual((result["level_raw"], result["level"]), ("auto-confirm", "prepare"))
        self.assertEqual(result["result"], "waiting")
        self.assertIn("当前发布档位 prepare", result["reason"])
        self.assertIn(result["level_cap_reason"], result["notes"])
        self.assertEqual(io.ran, [])

    def test_resume_waiting_without_confirmation_also_reports_current_cap(self):
        io = FakeIO([step(run="ask: 你", by="human")])
        run(io)
        io.calls.clear()
        with mock.patch.object(engine, "load_limits", return_value=None):
            result = run(io, resume=9)
        self.assertEqual(result["level"], "prepare")
        self.assertIn("release-limits.json", "".join(result["notes"]))
        self.assertEqual(io.writes(), [])

    def test_stopped_retry_is_rechecked_against_current_cap(self):
        io = FakeIO()
        io.command_result["exit"] = 2
        self.assertEqual(run(io)["result"], "stopped")
        with mock.patch.object(engine, "load_limits", return_value=None):
            result = run(io, resume=9)
        self.assertEqual(result["result"], "waiting")
        self.assertIn("当前发布档位 prepare", result["reason"])
        self.assertEqual(len(io.ran), 1)


class ResumeTest(unittest.TestCase):
    def waiting(self):
        io = FakeIO([step("first"), step("confirm", run="ask: 你", by="human"), step("last")])
        self.assertEqual(run(io)["result"], "waiting")
        return io

    def test_bot_issue_without_app_can_resume(self):
        io = self.waiting()
        io.issue["performed_via_github_app"] = None
        result = run(io, resume=9, confirm="批准")
        self.assertEqual((result["code"], result["result"]), (0, "done"), result)
        self.assertEqual([r[0] for r in io.ran], ["publish", "publish"])
        self.assertEqual(io.issue["state"], "closed")

    def test_untrusted_issue_is_rejected_without_writes(self):
        for changes in ({"performed_via_github_app": {"slug": "other"}},
                        {"performed_via_github_app": {}},
                        {"user": {"type": "User", "id": BOT["id"]}},
                        {"user": {"type": "Bot", "id": BOT["id"] + 1}},
                        {"updated_at": "later"}, {"created_at": None, "updated_at": None}):
            for app in (None, {"slug": BOT["app_slug"]}):
                with self.subTest(changes=changes, app=app):
                    io = self.waiting()
                    io.issue.update(performed_via_github_app=app)
                    io.issue.update(changes)
                    io.calls.clear()
                    result = run(io, resume=9, confirm="批准")
                    self.assertEqual((result["code"], result["result"]), (2, "error"), result)
                    self.assertIn("不是可信的 autopilot 发布 issue", result["reason"])
                    self.assertEqual(io.writes(), [])
                    self.assertEqual(len(io.ran), 1)

    def test_waiting_without_confirm_reads_only(self):
        io = self.waiting()
        io.calls.clear()
        result = run(io, resume=9)
        self.assertEqual((result["code"], result["result"]), (1, "waiting"))
        self.assertIn("还在等：等 你 确认", result["reason"])
        self.assertEqual(io.writes(), [])
        self.assertEqual(len(io.ran), 1)

    def test_confirm_preserves_words_and_skips_done_on_original_commit(self):
        io = self.waiting()
        io.commit = "b" * 40
        words = ' 已核验，批准发布 "1.2.3"\n原样记录 --> '
        result = run(io, resume=9, confirm=words)
        self.assertEqual(result["code"], 0, result)
        self.assertEqual([r["status"] for r in io.records()], ["done", "waiting", "done", "done"])
        self.assertEqual(io.records()[2]["confirmed_words"], words)
        self.assertEqual([r[0] for r in io.ran], ["publish", "publish"])
        self.assertEqual(io.clones[-1][-1], COMMIT)

    def test_confirm_ai_executes_then_continues_in_one_original_checkout(self):
        for condition in ("release: auto-confirm", None):
            with self.subTest(auto_when=condition):
                io = FakeIO([step(auto_when=condition),
                             step("later", run="verify", auto_when="release: prepare")])
                io.contents[".github/autopr/takeover.yml"] = "release: prepare"
                self.assertEqual(run(io)["result"], "waiting")
                self.assertEqual((io.ran, io.clones), ([], []))
                io.commit = "b" * 40
                words = ' 可以执行发布 "1.2.3"\n原样记录 --> '
                result = run(io, resume=9, confirm=words)
                self.assertEqual((result["code"], result["result"]), (0, "done"))
                self.assertEqual(io.ran, [("publish", "1.2.3", REPO, 9),
                                          ("verify", "1.2.3", REPO, 9)])
                self.assertEqual(io.clones, [(REPO, "main", COMMIT)])
                records = io.records()
                self.assertEqual([r["status"] for r in records], ["waiting", "done", "done"])
                self.assertEqual(records[1]["confirmed_words"], words)
                self.assertEqual(records[1]["exit"], 0)
                self.assertIn("stdout", records[1]["evidence"])
                self.assertIsNone(records[2]["confirmed_words"])

    def test_confirm_ai_execution_failure_stops_before_next_step(self):
        io = FakeIO([step(), step("later", run="verify", auto_when="release: prepare")])
        io.contents[".github/autopr/takeover.yml"] = "release: prepare"
        self.assertEqual(run(io)["result"], "waiting")
        io.command_result = {"exit": 2, "output": "publish failed\n"}
        words = " 批准执行\n发布 "
        result = run(io, resume=9, confirm=words)
        self.assertEqual((result["code"], result["result"]), (1, "stopped"))
        self.assertEqual(io.ran, [("publish", "1.2.3", REPO, 9)])
        self.assertEqual(io.clones, [(REPO, "main", COMMIT)])
        record = io.records()[-1]
        self.assertEqual((record["id"], record["status"], record["exit"]), ("publish", "stopped", 2))
        self.assertEqual(record["confirmed_words"], words)
        self.assertEqual(record["evidence"]["stdout"]["tail"], ["publish failed"])
        self.assertEqual(io.issue["state"], "open")
        self.assertEqual(io.events, [])

    def test_confirm_ask_does_not_execute_any_command(self):
        for by in ("ai", "human", "external"):
            with self.subTest(by=by):
                io = FakeIO([step(run="ask: 你", by=by)])
                self.assertEqual(run(io)["result"], "waiting")
                result = run(io, resume=9, confirm="已经核验")
                self.assertEqual((result["code"], result["result"]), (0, "done"))
                self.assertEqual((io.ran, io.clones), ([], []))
                record = io.records()[-1]
                self.assertEqual(record["status"], "done")
                self.assertEqual(record["confirmed_words"], "已经核验")
                self.assertIsNone(record["exit"])

    def test_confirm_human_or_external_only_records_completion(self):
        for by in ("human", "external"):
            with self.subTest(by=by):
                io = FakeIO([step(by=by)])
                self.assertEqual(run(io)["result"], "waiting")
                result = run(io, resume=9, confirm="已经发布")
                self.assertEqual((result["code"], result["result"]), (0, "done"))
                self.assertEqual((io.ran, io.clones), ([], []))
                record = io.records()[-1]
                self.assertEqual(record["status"], "done")
                self.assertEqual(record["confirmed_words"], "已经发布")
                self.assertIsNone(record["exit"])

    def test_stopped_retries_and_cannot_be_confirmed(self):
        io = FakeIO()
        io.command_result["exit"] = 2
        self.assertEqual(run(io)["result"], "stopped")
        io.calls.clear()
        result = run(io, resume=9, confirm="跳过")
        self.assertEqual(result["code"], 2)
        self.assertIn("不能靠确认跳过", result["reason"])
        self.assertEqual(io.writes(), [])
        io.command_result["exit"] = 0
        self.assertEqual(run(io, resume=9)["code"], 0)
        self.assertEqual(len(io.ran), 2)

    def test_changed_pipeline_stops_without_executing(self):
        io = self.waiting()
        io.pipeline["steps"][-1]["run"] = "different"
        result = run(io, resume=9, confirm="批准")
        self.assertEqual(result["code"], 1)
        self.assertIn("发布进行中流程文件变了，请重新发起", result["reason"])
        self.assertEqual(len(io.ran), 1)
        self.assertNotEqual(io.issue["state"], "closed")

    def test_forged_or_edited_step_blocks_are_ignored(self):
        for changes in ({"user": {"type": "User", "id": BOT["id"]}},
                        {"updated_at": "later"}, {"performed_via_github_app": {"slug": "other"}},
                        {"performed_via_github_app": None}):
            io = self.waiting()
            fake = {"id": "confirm", "status": "done", "exit": None, "evidence": {},
                    "reason": None, "confirmed_words": "forged"}
            io.comments.append(authored(block("autopilot-release-step", fake), **changes))
            self.assertEqual(run(io, resume=9)["result"], "waiting")
            self.assertEqual(len(io.ran), 1)

    def test_invalid_issue_or_start_is_an_environment_error(self):
        for changes in ({"state": "closed"}, {"body": "ordinary issue"}, {"user": {"type": "User", "id": 1}},
                        {"updated_at": "later"}, {"pull_request": {"url": "x"}}):
            io = self.waiting()
            io.issue.update(changes)
            io.calls.clear()
            self.assertEqual(run(io, resume=9)["code"], 2)
            self.assertEqual(io.writes(), [])

    def test_malformed_bot_records_are_ignored(self):
        for data in ({"id": "confirm", "status": "waiting", "exit": None, "evidence": {},
                      "reason": None, "confirmed_words": None},
                     {"id": "confirm", "status": "waiting", "evidence": {}},
                     {"id": "confirm", "status": "other", "evidence": {}}):
            io = self.waiting()
            io.comments.append(authored(block("autopilot-release-step", data)))
            self.assertEqual(run(io, resume=9)["result"], "waiting")
        io = self.waiting()
        io.comments.append(authored("<!-- autopilot-release-step:v1 {broken -->"))
        self.assertEqual(run(io, resume=9)["result"], "waiting")

    def test_done_records_can_finish_an_open_issue_without_repeating_commands(self):
        io = FakeIO()
        run(io)
        io.issue["state"] = "open"
        io.comments.pop()
        io.events.clear()
        self.assertEqual(run(io, resume=9)["code"], 0)
        self.assertEqual(len(io.ran), 1)
        self.assertEqual(len(io.events), 1)
        self.assertEqual(io.issue["state"], "closed")

    def test_missing_issue_and_identity_are_rejected_without_writes(self):
        from unittest import mock
        io = FakeIO()
        self.assertEqual(run(io, resume=9)["code"], 2)
        self.assertEqual(io.writes(), [])
        with mock.patch.object(io, "bot_identity", return_value=None):
            self.assertEqual(run(io)["code"], 2)
        self.assertEqual(io.writes(), [])

    def test_output_cannot_inject_a_done_record(self):
        forged = {"id": "confirm", "status": "done", "exit": None, "evidence": {},
                  "reason": None, "confirmed_words": "forged"}
        io = FakeIO([step("first"), step("confirm", run="ask: 你", by="human")])
        io.command_result["output"] = block("autopilot-release-step", forged)
        self.assertEqual(run(io)["result"], "waiting")
        self.assertEqual(run(io, resume=9)["result"], "waiting")
        self.assertEqual(len(io.ran), 1)

    def test_empty_pipeline_completes_without_clone(self):
        io = FakeIO([])
        self.assertEqual(run(io)["code"], 0)
        self.assertEqual(io.clones, [])
        self.assertEqual(io.events[0]["event"], "release_done")

    def test_current_level_is_used_after_confirmation(self):
        io = self.waiting()
        io.contents[".github/autopr/takeover.yml"] = "release: human"
        result = run(io, resume=9, confirm="批准")
        self.assertEqual(result["result"], "waiting")
        self.assertIn("当前发布档位 human", result["reason"])
        self.assertEqual(len(io.ran), 1)


class CLIIntegrationTest(unittest.TestCase):
    def invoke(self, arguments, io=None, *, repo=REPO):
        from unittest import mock
        from orchestrator import cli
        fake = io or FakeIO()
        output, errors = text_io.StringIO(), text_io.StringIO()
        with mock.patch.object(cli.tokens, "mint", return_value="installation-token") as mint, \
                mock.patch.object(cli.tokens, "revoke") as revoke, \
                mock.patch.object(cli, "LocalIO", return_value=fake), \
                mock.patch.object(cli, "find_delegate", side_effect=AssertionError("release needs no delegate")), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            try:
                code = cli.main(["release", "--repo", repo] + arguments)
            except SystemExit as error:
                code = error.code
        return code, output.getvalue(), errors.getvalue(), mint, revoke

    def test_cli_permissions_and_dry_run_plan(self):
        policy = dict(limits.load_limits(), sandbox_repos=[REPO])
        with mock.patch.object(engine, "load_limits", return_value=policy):
            code, output, errors, mint, revoke = self.invoke(["--version", "1.2.3", "--dry-run"],
                    FakeIO([step(), step("ask", run="ask: 你", by="human")]))
        self.assertEqual(code, 0, errors)
        self.assertIn("原始发布档位：auto", output)
        self.assertIn("实际发布档位：auto-confirm", output)
        self.assertIn("缺少 rollback", output)
        self.assertIn("publish：会执行", output)
        self.assertIn("ask：会停下等人（等 你 确认）", output)
        mint.assert_called_once_with(REPO, {"contents": "read", "issues": "read"})
        revoke.assert_called_once_with("installation-token")

    def test_cli_dry_run_uses_prepare_when_limits_are_unreadable(self):
        with mock.patch.object(engine, "load_limits", return_value=None):
            code, output, errors, mint, revoke = self.invoke(["--version", "1.2.3", "--dry-run"])
        self.assertEqual(code, 0, errors)
        self.assertIn("原始发布档位：auto", output)
        self.assertIn("实际发布档位：prepare", output)
        self.assertIn("release-limits.json 不存在或读不懂", output)
        self.assertIn("publish：会停下等人（当前发布档位 prepare", output)
        revoke.assert_called_once()

    def test_cli_waiting_prints_link_and_resume_example(self):
        code, output, errors, mint, revoke = self.invoke(["--version", "1.2.3"],
                FakeIO([step(run="ask: 你", by="human")]))
        self.assertEqual(code, 1, errors)
        self.assertIn("等 你 确认", output)
        self.assertIn("https://github.com/" + REPO + "/issues/9", output)
        self.assertIn("--resume 9", output)
        self.assertIn('--confirm "用户原话"', output)
        mint.assert_called_once_with(REPO, {"contents": "read", "issues": "write"})
        revoke.assert_called_once()

    def test_cli_resume_and_confirm(self):
        fake = FakeIO([step(run="ask: 你", by="human")])
        run(fake)
        code, output, errors, mint, revoke = self.invoke(["--resume", "9", "--confirm", "核验完成"], fake)
        self.assertEqual(code, 0, errors)
        self.assertIn("发布全部完成", output)
        self.assertEqual(fake.records()[-1]["confirmed_words"], "核验完成")
        revoke.assert_called_once()

    def test_cli_errors_revoke_token_and_return_two(self):
        from unittest import mock
        from orchestrator import cli
        from degrade.run import ApiError
        for error in (ApiError("失败"), model.PipelineError(["流程错误"]), OSError("missing"), ValueError("invalid")):
            fake = FakeIO()
            with mock.patch.object(fake, "resolve_pipeline", side_effect=error):
                code, output, errors, mint, revoke = self.invoke(["--version", "1.2.3"], fake)
            self.assertEqual(code, 2, errors)
            revoke.assert_called_once()

    def test_cli_bad_combinations_do_not_mint(self):
        for arguments in (["--version", "1", "--confirm", "批准"], ["--resume", "0"],
                          ["--resume", "1", "--dry-run"], ["--version", " "],
                          ["--resume", "1", "--confirm", " "]):
            code, output, errors, mint, revoke = self.invoke(arguments)
            self.assertEqual(code, 2)
            mint.assert_not_called()
            revoke.assert_not_called()

    def test_cli_token_failure(self):
        from unittest import mock
        from orchestrator import cli
        with mock.patch.object(cli.tokens, "mint", side_effect=cli.tokens.TokenError("钥匙串不可用")), \
                mock.patch.object(cli.tokens, "revoke") as revoke, contextlib.redirect_stderr(text_io.StringIO()):
            self.assertEqual(cli.main(["release", "--repo", REPO, "--version", "1"]), 2)
        revoke.assert_not_called()

    def test_cli_target_and_tag_use_new_entry_and_print_results(self):
        with mock.patch.object(engine, "load_limits", return_value=dict(
                limits.load_limits(), schema=limits.V2_SCHEMA, release_repos=[PILOT])):
            code, output, errors, _, revoke = self.invoke(["--target", COMMIT, "--dry-run"], TargetIO(), repo=PILOT)
        self.assertEqual(code, 0, errors)
        self.assertIn("发布预演完成", output)
        self.assertIn("push-tag", output)
        revoke.assert_called_once()
        io = TargetIO()
        io.tags.append((f"v{VERSION}", COMMIT))
        io.remote_tag = TAG_OBJECT, COMMIT
        code, output, errors, mint, revoke = self.invoke(["--tag", f"v{VERSION}"], io, repo=PILOT)
        self.assertEqual(code, 1, errors)
        self.assertIn("确认发版", output)
        self.assertNotIn("--resume None", output)
        self.assertIn("--resume 9", output)
        self.assertTrue(any(method == "POST" and path.endswith("/issues") for method, path, _ in io.writes()))
        self.assertEqual(io.ran, [])
        mint.assert_called_with(PILOT, {"contents": "read", "issues": "write"})
        revoke.assert_called_once()

    def test_cli_rejects_mixed_entries_and_malformed_new_arguments(self):
        for options in (["--tag", "v1.2.3", "--version", "1"], ["--tag", "v1.2.3", "--resume", "9"],
                        ["--resume", "9", "--version", "1"],
                        ["--target", "main"], ["--tag", "1.2.3"]):
            with self.subTest(options=options):
                code, _, _, mint, revoke = self.invoke(options, TargetIO(), repo=PILOT)
                self.assertEqual(code, 2)
                mint.assert_not_called()
                revoke.assert_not_called()

    def test_cli_target_checks_optional_version_against_calculated_version(self):
        for supplied, expected in (("v1.3.0", 0), ("1.2.3", 1)):
            with self.subTest(version=supplied):
                io = TargetIO()
                code, output, errors, _, _ = self.invoke([
                    "--target", COMMIT, "--version", supplied, "--dry-run"], io, repo=PILOT)
                self.assertEqual(code, expected, errors)
                self.assertIn("发布预演完成" if expected == 0 else "算出的版本 1.3.0 不一致", output)
                self.assertEqual(io.writes(), [])


class LocalReleaseIOTest(unittest.TestCase):
    def test_run_command_environment_stdin_timeout_and_combined_output(self):
        import subprocess
        from unittest import mock
        from orchestrator import cli
        work = cli.Work.__new__(cli.Work)
        work.root = "/fake/clone"
        environment = {"PATH": "/bin", "HOME": "/home/test", "GH_TOKEN": "secret", "GITHUB_TOKEN": "secret",
                       "GH_ENTERPRISE_TOKEN": "secret", "CUSTOM": "kept", "AUTOPILOT_HUB": "/wrong/hub"}
        completed = subprocess.CompletedProcess([], 0, "output\n", None)
        with mock.patch.dict(os.environ, environment, clear=True), \
                mock.patch.object(cli.subprocess, "run", return_value=completed) as process:
            result = work.run_release("publish", "1.2.3", REPO, 9)
        self.assertEqual(result, {"exit": 0, "output": "output\n"})
        args, options = process.call_args
        self.assertEqual(args[0], ["/bin/sh", "-c", "publish"])
        self.assertEqual(options["cwd"], "/fake/clone")
        self.assertEqual(options["env"], {"PATH": "/bin", "HOME": "/home/test", "CUSTOM": "kept",
                                          "AUTOPILOT_VERSION": "1.2.3", "AUTOPILOT_REPO": REPO,
                                          "AUTOPILOT_RELEASE_ISSUE": "9", "AUTOPILOT_HUB": cli.HUB})
        self.assertTrue(os.path.isabs(options["env"]["AUTOPILOT_HUB"]))
        self.assertEqual(options["stdin"], subprocess.DEVNULL)
        self.assertEqual(options["stderr"], subprocess.STDOUT)
        self.assertEqual(options["timeout"], 1800)
        self.assertNotIn("git_env", options)

    def test_timeout_is_failure_with_partial_output(self):
        import subprocess
        from unittest import mock
        from orchestrator import cli
        work = cli.Work.__new__(cli.Work)
        work.root = "/fake/clone"
        with mock.patch.object(cli.subprocess, "run", side_effect=subprocess.TimeoutExpired("publish", 1800, output=b"partial\n")):
            result = work.run_release("publish", "1", REPO, 9)
        self.assertEqual(result["exit"], 124)
        self.assertIn("partial", result["output"])
        self.assertIn("30 分钟", result["output"])

    def test_artifact_evidence_rejects_escape_and_accepts_relative_and_absolute_inside(self):
        import tempfile
        from pathlib import Path
        from orchestrator import cli
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory) / "clone"
            root.mkdir()
            artifact = root / "dist.zip"
            artifact.write_bytes(b"zip")
            outside = Path(directory) / "secret"
            outside.write_bytes(b"secret")
            (root / "link").symlink_to(outside)
            work = cli.Work.__new__(cli.Work)
            work.root = str(root)
            expected = {"path": "dist.zip", "sha256": hashlib.sha256(b"zip").hexdigest()}
            self.assertEqual(work.file_evidence("dist.zip"), expected)
            self.assertEqual(work.file_evidence(str(artifact)), expected)
            for path in ("../secret", str(outside), "link", "missing", "."):
                self.assertIsNone(work.file_evidence(path))

    def test_checkout_detaches_at_original_commit(self):
        from unittest import mock
        from orchestrator import cli
        io = cli.LocalIO("token", None)
        with mock.patch.object(cli, "Work") as work_class:
            with io.release_checkout(REPO, "main", COMMIT) as work:
                self.assertIs(work, work_class.return_value)
        self.assertEqual(work_class.call_args.args[2], {"base": {"ref": "main"}, "head": {"sha": COMMIT}})
        work_class.return_value.git.assert_any_call("checkout", "-q", "--detach", COMMIT)

    def test_resolve_reads_base_pipeline_and_category_fallback(self):
        from unittest import mock
        from orchestrator import cli
        io = cli.LocalIO("token", None)
        fake = FakeIO()
        fake.contents[".github/autopr/pipeline.yml"] = "extends: sandbox"
        notes = []
        with mock.patch.object(io, "api_optional", side_effect=fake.api_optional):
            pipeline = io.resolve_pipeline(REPO, COMMIT, notes)
        self.assertEqual(pipeline, model.resolve({"extends": "sandbox"}))
        self.assertTrue(all("ref=" + COMMIT in c[1] for c in fake.calls))
        fake.contents.pop(".github/autopr/pipeline.yml")
        fake.contents[".github/autopr/risk-tiers.yml"] = "extends: plugin"
        with mock.patch.object(io, "api_optional", side_effect=fake.api_optional), \
                mock.patch.object(model, "resolve", return_value={"steps": []}) as resolve:
            io.resolve_pipeline(REPO, COMMIT, notes)
        resolve.assert_called_once_with({"extends": "plugin"})
        self.assertIn("按类别 plugin 套模板", notes[-1])

    def test_issue_metadata_uses_body_edit_time_for_trust(self):
        from unittest import mock
        from orchestrator import cli
        io = cli.LocalIO("token", None)
        issue = authored("body", number=9, state="open", updated_at="later")
        for edited_at, expected in ((None, True), ("later", False)):
            result = {"data": {"repository": {"issue": {"lastEditedAt": edited_at}}}}
            with mock.patch.object(io, "api", side_effect=[issue, result]):
                loaded = io.release_issue(REPO, 9)
            self.assertEqual(decide.trusted(rest_comment(loaded), BOT), expected)

    def test_target_pipeline_keeps_user_step_overrides_with_the_new_template(self):
        from orchestrator import cli
        io, fake = cli.LocalIO("token", None), FakeIO()
        config = {"extends": "plugin", "remove": ["impact"],
                  "replace": [{"id": "install-local", "run": "install from disk", "by": "human"}]}
        fake.contents[".github/autopr/pipeline.yml"] = "\n".join(
            f"{key}: {json.dumps(value)}" for key, value in config.items())
        with mock.patch.object(io, "api_optional", side_effect=fake.api_optional):
            new = io.resolve_pipeline(PILOT, COMMIT, [], release_target=True)
            old = io.resolve_pipeline(PILOT, COMMIT, [])
        self.assertEqual((new["template"], old["template"]), ("plugin-auto", "plugin"))
        self.assertEqual((new["replaced"], new["removed"]), (["install-local"], ["impact"]))
        self.assertEqual(next(s["run"] for s in new["steps"] if s["id"] == "install-local"), "install from disk")
        self.assertNotIn("impact", {s["id"] for s in new["steps"]})
        self.assertTrue(all("ref=" + COMMIT in c[1] for c in fake.calls))
        fake.contents.pop(".github/autopr/pipeline.yml")
        fake.contents[".github/autopr/risk-tiers.yml"] = "extends: frontend"
        with mock.patch.object(io, "api_optional", side_effect=fake.api_optional):
            self.assertEqual(io.resolve_pipeline(REPO, COMMIT, [])["template"], "site")

    def test_release_tag_reads_exact_ref_and_peels_annotated_objects_to_commit(self):
        from orchestrator import cli
        io = cli.LocalIO("token", None)
        tag = "v1.2.3"
        obj = "e" * 40
        ref = {"ref": "refs/tags/" + tag, "object": {"type": "tag", "sha": obj}}
        data = {"sha": obj, "object": {"type": "commit", "sha": COMMIT}}
        with mock.patch.object(io, "api_optional", return_value=ref) as read_ref, \
                mock.patch.object(io, "api", return_value=data) as read_object:
            self.assertEqual(io.release_tag_target(PILOT, tag), COMMIT)
        read_ref.assert_called_once_with(f"repos/{PILOT}/git/ref/tags/{tag}")
        read_object.assert_called_once_with(f"repos/{PILOT}/git/tags/{obj}")
        with mock.patch.object(io, "api_optional", return_value=None):
            self.assertIsNone(io.release_tag_target(PILOT, tag))

    def test_release_comment_graphql_requires_readable_edit_time_for_the_same_node(self):
        from degrade.run import ApiError
        from orchestrator import cli
        io = cli.LocalIO("token", None)
        for value in (None, NOW):
            data = {"data": {"node": {"id": "IC_123", "lastEditedAt": value}}}
            with mock.patch.object(io, "api", return_value=data) as api:
                self.assertEqual(io.release_comment_edited_at({"node_id": "IC_123"}), value)
            self.assertIn("... on IssueComment", api.call_args.args[2]["query"])
            self.assertEqual(api.call_args.args[2]["variables"], {"id": "IC_123"})
        for data in ({"data": {"node": {"id": "IC_456", "lastEditedAt": None}}},
                     {"data": {"node": {"id": "IC_123"}}}):
            with mock.patch.object(io, "api", return_value=data), self.assertRaises(ApiError):
                io.release_comment_edited_at({"node_id": "IC_123"})

    def test_release_repository_steps_receive_fixed_target_and_version(self):
        from orchestrator import cli
        work = cli.Work.__new__(cli.Work)
        work.root = "/fake/clone"
        with mock.patch.object(cli.subprocess, "Popen") as run, \
                mock.patch.object(cli, "_stop_delegate_group", return_value=True):
            run.return_value.wait.return_value = 0
            work.run_release("prepare", "1.2.3", PILOT, 9, target=COMMIT)
        env = run.call_args.kwargs["env"]
        self.assertEqual((env["AUTOPILOT_VERSION"], env["AUTOPILOT_RELEASE_VERSION"],
                          env["AUTOPILOT_RELEASE_TARGET"]), ("1.2.3", "1.2.3", COMMIT))

    def test_release_fact_reads_use_pinned_git_history_and_spec_guard_scope_base(self):
        from orchestrator import cli
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = cli.Work.__new__(cli.Work)
            work.root, work.base_ref, work.git_env = str(root), "release/stable", cli._clean_env()
            work.git("init", "-q")
            work.git("symbolic-ref", "HEAD", "refs/heads/history")
            work.git("config", "user.name", "Test")
            work.git("config", "user.email", "test@example.com")
            workflows = root / ".github" / "workflows"
            workflows.mkdir(parents=True)
            caller = workflows / "custom-caller.yaml"
            caller.write_text(
                "on:\n  workflow_run:\n    workflows: [CI, Other CI]\njobs:\n  guard:\n"
                "    uses: haigeerlab/autopilot-hub/.github/workflows/degrade.yml@pinned\n",
                encoding="utf-8")
            work.git("add", ".")
            work.git("commit", "-qm", "baseline")
            base = work.git("rev-parse", "HEAD").strip()
            work.git("tag", "-a", "v1.2.3", "-m", "baseline")
            protected = workflows / "protected.yml"
            protected.write_text("name: touched\n", encoding="utf-8")
            work.git("add", ".")
            work.git("commit", "-qm", "touch a T4 path")
            touched = work.git("rev-parse", "HEAD").strip()
            work.git("rm", str(protected))
            work.git("commit", "-qm", "revert the T4 change")
            work.head = work.git("rev-parse", "HEAD").strip()
            work.git("tag", "v1.2.4")
            work.git("tag", "nightly")
            work.git("rm", str(caller))
            work.git("commit", "-qm", "advance main and remove the caller")
            work.base_tip = work.git("rev-parse", "HEAD").strip()
            work.git("update-ref", "refs/remotes/base", work.base_tip)
            work.git("update-ref", "refs/remotes/origin/release/stable", work.base_tip)
            work.git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/base")

            self.assertEqual(work.release_main_workflows(), {"CI", "Other CI"})
            self.assertEqual(dict(work.release_tags()), {"v1.2.3": base, "v1.2.4": work.head})
            self.assertEqual(work.release_commits(base, work.head), [work.head, touched])
            self.assertTrue(work.release_is_ancestor(work.head, work.base_tip))
            self.assertFalse(work.release_is_ancestor(work.base_tip, work.head))
            self.assertEqual(work.release_risk(base, work.head)["tier"], "T4")

            hooks = root / "fake-spec-guard" / "hooks"
            hooks.mkdir(parents=True)
            (hooks / "module_scope.py").write_text(
                "import subprocess\n"
                "def scope_base(root, module):\n"
                "    def git(*args):\n"
                "        return subprocess.check_output(['git', '-C', root, *args], text=True).strip()\n"
                "    assert git('symbolic-ref', 'HEAD') == 'refs/heads/release/stable'\n"
                "    assert git('symbolic-ref', 'refs/remotes/origin/HEAD') == 'refs/remotes/origin/release/stable'\n"
                f"    assert git('rev-parse', 'HEAD') == {work.head!r}\n"
                f"    return {base!r}\n", encoding="utf-8")
            with mock.patch.object(cli, "find_spec_guard_root", return_value=str(hooks.parent)):
                self.assertEqual(work.release_scope_bases(["one"]), {"one": base})
            self.assertEqual(work.git("rev-parse", "HEAD").strip(), work.head)
            self.assertEqual(work.git("branch", "--show-current").strip(), "")
            self.assertEqual(work.git("symbolic-ref", "refs/remotes/origin/HEAD").strip(), "refs/remotes/base")

    def test_release_risk_treats_pure_manifest_version_bump_as_T2_unless_intermediately_altered(self):
        from orchestrator import cli
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            work = cli.Work.__new__(cli.Work)
            work.root, work.base_ref, work.git_env = str(root), "main", cli._clean_env()
            work.git("init", "-q")
            work.git("config", "user.name", "Test")
            work.git("config", "user.email", "test@example.com")
            plugin_dir = root / ".claude-plugin"
            plugin_dir.mkdir(parents=True)
            manifest = plugin_dir / "plugin.json"
            manifest.write_text('{\n  "name": "demo",\n  "version": "0.1.0"\n}\n', encoding="utf-8")
            work.git("add", ".")
            work.git("commit", "-qm", "baseline")
            base = work.git("rev-parse", "HEAD").strip()

            manifest.write_text('{\n  "name": "demo",\n  "version": "0.2.0"\n}\n', encoding="utf-8")
            work.git("add", ".")
            work.git("commit", "-qm", "chore: bump version to 0.2.0")
            bumped = work.git("rev-parse", "HEAD").strip()
            self.assertEqual(work.release_risk(base, bumped)["tier"], "T2")

            # An intermediate commit that edits a non-version field still forces T4 even if later reverted.
            manifest.write_text('{\n  "name": "demo-altered",\n  "version": "0.2.0"\n}\n', encoding="utf-8")
            work.git("add", ".")
            work.git("commit", "-qm", "alter name")
            manifest.write_text('{\n  "name": "demo",\n  "version": "0.3.0"\n}\n', encoding="utf-8")
            work.git("add", ".")
            work.git("commit", "-qm", "restore name and bump to 0.3.0")
            restored = work.git("rev-parse", "HEAD").strip()
            self.assertEqual(work.release_risk(base, restored)["tier"], "T4")

    def test_release_reads_actions_pages_and_tag_ruleset_details(self):
        from degrade.run import ApiError
        from orchestrator import cli
        io = cli.LocalIO("token", None)
        rows = [TargetIO.workflow_run(id=11), TargetIO.workflow_run(id=12)]
        with mock.patch.object(io, "api", return_value=[{"workflow_runs": [row]} for row in rows]) as api:
            self.assertEqual(io.release_push_runs(PILOT, "release/stable", COMMIT), rows)
        api.assert_called_once_with(
            f"repos/{PILOT}/actions/runs?event=push&branch=release%2Fstable&head_sha={COMMIT}&per_page=100")
        detail = {"id": 11, "target": "tag"}
        with mock.patch.object(io, "api", side_effect=[[{"id": 11}, {"id": 12}], detail, ApiError("不可读")]) as api:
            self.assertEqual(io.release_tag_rulesets(PILOT), [detail, None])
        self.assertEqual(api.call_args_list, [mock.call(f"repos/{PILOT}/rulesets?targets=tag&per_page=100"),
                                              mock.call(f"repos/{PILOT}/rulesets/11"),
                                              mock.call(f"repos/{PILOT}/rulesets/12")])

    def test_release_read_token_is_revoked_when_preflight_fails(self):
        from orchestrator import cli
        io = cli.LocalIO("outer", None)
        with mock.patch.object(cli.tokens, "mint", return_value="read") as mint, \
                mock.patch.object(cli.tokens, "revoke") as revoke, self.assertRaises(ValueError):
            with io.release_read_io(PILOT) as reader:
                self.assertEqual(reader.token, "read")
                raise ValueError("读取失败")
        mint.assert_called_once_with(PILOT, {"contents": "read", "issues": "read", "pull_requests": "read",
                                             "actions": "read", "statuses": "read"})
        revoke.assert_called_once_with("read")


class TargetWork(FakeWork):
    def __init__(self, io, target):
        super().__init__(io)
        self.head = target
        self.base_tip = io.commit

    def release_is_ancestor(self, older, newer):
        return older == newer or (older, newer) in self.io.ancestors

    def release_tags(self):
        return self.io.tags

    def release_main_workflows(self):
        self.io.fact_targets.append(self.head)
        return self.io.main_workflows

    def release_commits(self, previous, target):
        self.io.ranges.append((previous, target))
        self.io.fact_targets.append(target)
        return [target]

    def module_view(self):
        self.io.fact_targets.append(self.head)
        return {"modules": copy.deepcopy(self.io.modules)}

    def release_scope_bases(self, modules):
        self.io.fact_targets.append(self.head)
        return dict.fromkeys(modules, self.io.scope_base)

    def release_risk(self, base, target):
        self.io.fact_targets.append(target)
        return {"tier": self.io.risk}

    def run_release(self, command, version, repo, issue, *, target):
        self.io.fact_targets.append(target)
        return super().run_release(command, version, repo, issue)


class FakeTagClone(FakeWork):
    def __init__(self, io):
        super().__init__(io)
        self.built = False

    def run_release(self, command, version, repo, issue, *, target):
        self.io.isolated_commands.append((command, version, repo, issue, target))
        self.built = self.io.valid_tag
        self.io.on_tag()
        return {"exit": 0, "output": "published locally\n"}

    def git(self, *args):
        if args[0] == "for-each-ref":
            return f"{VERSION_REF} {TAG_OBJECT}\n" if self.built else ""
        if args == ("cat-file", "-t", TAG_OBJECT):
            return "tag\n"
        if args == ("rev-parse", "--verify", f"{TAG_OBJECT}^{{commit}}"):
            return COMMIT + "\n"
        raise AssertionError(args)


class TargetIO(FakeIO):
    def __init__(self):
        super().__init__()
        self.repo = PILOT
        self.degrade_issues = []
        self.full_name = "HaigeerLab/Autopilot-Sandbox"
        self.owner = {"type": "User", "id": 7}
        self.previous = "b" * 40
        self.commit = "c" * 40
        self.tags = [("v1.2.3", self.previous)]
        self.ancestors = {(COMMIT, self.commit), (self.previous, COMMIT)}
        self.history = (None, {})
        self.main_workflows = {"CI"}
        self.push_runs = [self.workflow_run()]
        self.requirements = [{"type": "required_status_checks", "parameters": {"required_status_checks": [
            {"context": "check", "integration_id": 88}, {"context": "autopilot/verified", "integration_id": 42}]}}]
        self.checks = [{"name": "check", "status": "completed", "conclusion": "success", "app": {"id": 88}}]
        self.statuses = []
        self.pipeline = model.resolve({"extends": "plugin-auto"})
        self.overrides = {"replaced": [], "removed": []}
        self.pr = {"number": 12, "title": "feat: 增加发布入口", "head": {"sha": "e" * 40},
                   "merge_commit_sha": COMMIT, "merged_at": NOW, "base": {"ref": "integrate"}}
        self.pr_comments = [authored('<!-- autopilot-evidence:v2 ' + json.dumps({
            "head_sha": self.pr["head"]["sha"], "module": "one", "verification": {"verdict": "pass"}}) + ' -->', id=1)]
        self.modules = [{"id": "one", "responsibility": "发布", "status": "done",
                         "overallDesign": {"path": "tasks/shared/design.md"},
                         "takeover": {"release": "auto-confirm", "releasePreauth": True}}]
        self.scope_base, self.risk = self.previous, "T2"
        self.contents.update({
            ".github/autopr/interface.yml": "entries: " + json.dumps({name: {"run": "true"} for name in
                ("check", "release_prepare", "release_publish", "install_local", "verify_install", "release_record")}),
            ".github/workflows/release-tag.yml": "name: Release\n",
        })
        self.rulesets = [{"target": "tag", "enforcement": "active",
                          "rules": [{"type": "creation"}],
                          "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
                          "bypass_actors": [{"actor_type": "Integration", "actor_id": 42},
                                            {"actor_type": "User", "actor_id": 7}]}]
        self.ranges, self.fact_targets, self.edits_read, self.edits = [], [], [], {}
        self.valid_tag, self.on_tag = False, lambda: None
        self.tag_clones, self.isolated_commands, self.tag_pushes = [], [], []
        self.remote_tag, self.push_error, self.push_readback = None, None, None
        self.push_intents, self.releases = {}, {}
        self.release_runs, self.run_queries = [], []
        self.release_details = {"tag_name": f"v{VERSION}", "name": f"Release v{VERSION}", "html_url": RELEASE_URL}
        self.sleeps, self.elapsed = [], 0

    @staticmethod
    def workflow_run(**updates):
        return dict({"id": 11, "name": "CI", "workflow_id": 21, "run_number": 3, "run_attempt": 1,
                     "event": "push", "head_branch": "main", "head_sha": COMMIT,
                     "status": "completed", "conclusion": "success"}, **updates)

    @contextlib.contextmanager
    def release_read_io(self, repo):
        yield self

    def release_history(self, repo):
        self.calls.append(("GET", "history@" + repo, None))
        return self.history

    def release_tag_target(self, repo, tag):
        return dict(self.tags).get(tag)

    def release_remote_tag(self, repo, version, *, timeout=None):
        return self.remote_tag

    @contextlib.contextmanager
    def release_tag_checkout(self, repo, target):
        clone = FakeTagClone(self)
        self.tag_clones.append(clone)
        yield clone

    def release_push_tag(self, repo, version, target, clone, tag_object, before_push):
        self.assert_built_tag(clone)
        before_push()
        intent = self.release_intent_get(repo, version, target, tag_object)
        self.tag_pushes.append((clone, tag_object, copy.deepcopy(intent)))
        if self.push_error:
            raise self.push_error
        self.remote_tag = tag_object, target
        return self.push_readback or self.remote_tag

    @staticmethod
    def assert_built_tag(clone):
        if not clone.built:
            raise AssertionError("push must receive a clone containing a validated tag")

    def release_intent_get(self, repo, version, target, tag_object):
        return copy.deepcopy(self.push_intents.get((repo, version, target, tag_object)))

    def release_intent_put(self, repo, version, record):
        self.push_intents[(repo, version, record["target"], record["tagObject"])] = copy.deepcopy(record)

    def released_get(self, repo, version):
        return copy.deepcopy(self.releases.get((repo, version)))

    def released_put(self, repo, version, record):
        self.releases.setdefault((repo, version), {}).update(record)
        if record["pushedBy"] == "hub":
            self.push_intents[(repo, version, record["target"], record["tagObject"])]["done"] = True
        return self.released_get(repo, version)

    @contextlib.contextmanager
    def release_await_io(self, repo):
        yield self

    def release_workflow_runs(self, repo, *, timeout):
        self.run_queries.append((repo, timeout))
        return self.release_runs

    def release_by_tag(self, repo, version, *, timeout):
        return self.release_details

    def monotonic(self):
        return self.elapsed

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.elapsed += seconds

    def release_app_id(self, slug):
        return {"autopilot": 42, "source": 88}.get(slug)

    def release_push_runs(self, repo, base_ref, target):
        self.fact_targets.append(target)
        return self.push_runs

    def legacy_status_checks(self, repo, branch, **options):
        return None

    def commit_check_results(self, repo, target):
        self.fact_targets.append(target)
        return self.checks, self.statuses

    def release_tag_rulesets(self, repo):
        return self.rulesets

    @staticmethod
    def release_creator(repo, policy):
        from orchestrator.cli import LocalIO
        return LocalIO.release_creator(repo, policy)

    def release_comment_edited_at(self, comment):
        self.edits_read.append(comment["id"])
        return self.edits.get(comment["id"])

    def api_optional(self, path):
        if "/rules/branches/" in path:
            return self.requirements
        return super().api_optional(path)

    def api(self, path, method="GET", body=None):
        if method == "GET":
            if path.casefold() == "repos/" + self.repo:
                return {"full_name": self.full_name, "default_branch": "main", "owner": self.owner}
            if path.endswith("/issues?labels=autopilot:degrade&state=open&per_page=100"):
                return self.degrade_issues
            if path.endswith("/pulls?per_page=100") and "/commits/" in path:
                return [self.pr]
            if path.endswith("/issues/12/comments?per_page=100"):
                return self.pr_comments
            if "/issues/comments/" in path:
                self.calls.append((method, path, body))
                return copy.deepcopy(next(c for c in self.comments if c["id"] == int(path.rsplit("/", 1)[1])))
            if path.endswith("/pulls/12/files?per_page=100"):
                return [{"filename": "src/file.py"}]
            if path.endswith("/pulls?state=all&per_page=100"):
                return []
            if path.endswith("/commits/main"):
                raise AssertionError("the target entry must not resolve main to a release SHA")
        return super().api(path, method, body)

    def resolve_pipeline(self, repo, ref, notes, *, release_target=False):
        self.fact_targets.append(ref)
        return dict(copy.deepcopy(self.pipeline), **copy.deepcopy(self.overrides))

    @contextlib.contextmanager
    def release_checkout(self, repo, base_ref, commit):
        self.clones.append((repo, base_ref, commit))
        yield TargetWork(self, commit)

    def blocks(self, name):
        return [(c["id"], engine.payload(c["body"], name)) for c in self.comments
                if engine.payload(c["body"], name) is not None]

    def approve(self, fingerprint=None, **changes):
        fingerprint = fingerprint or self.blocks("autopilot-release-checklist")[-1][1]["fingerprint"]
        comment = dict({"id": len(self.comments) + 1, "user": self.owner,
                        "body": "确认发版 " + fingerprint[:8]}, **changes)
        self.comments.append(comment)
        return comment["id"]


class TargetOrderTest(unittest.TestCase):
    def setUp(self):
        self.policy = dict(limits.load_limits(), schema=limits.V2_SCHEMA,
                           release_repos=[PILOT.upper()], authorized_cap="auto-confirm")
        patch = mock.patch.object(engine, "load_limits", return_value=self.policy)
        self.load_limits = patch.start()
        self.addCleanup(patch.stop)
        self.io = TargetIO()

    def start(self, **options):
        return engine.run(self.io, self.io.repo, **dict({"target": COMMIT}, **options))

    def resume(self, **options):
        return engine.run(self.io, self.io.repo, resume=9, **options)

    def checklist(self):
        return self.io.blocks("autopilot-release-checklist")[-1][1]

    def test_start_and_resume_pin_all_reads_and_execution_when_main_advances(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.assertEqual(self.start()["result"], "waiting")
        start = engine.payload(self.io.issue["body"], engine.START)
        self.assertEqual((start["repo"], start["target"], start["commit"], start["route"]),
                         (PILOT, COMMIT, COMMIT, "confirm"))
        self.io.commit = "d" * 40
        self.io.ancestors.add((COMMIT, self.io.commit))
        self.io.approve()
        self.assertEqual(self.resume()["result"], "stopped")
        self.assertEqual(set(self.io.fact_targets), {COMMIT})
        self.assertEqual(set(self.io.clones), {(PILOT, "main", COMMIT)})
        self.assertEqual(set(self.io.ranges), {(self.io.previous, COMMIT)})
        self.assertTrue(self.io.ran)

    def test_ancestor_or_equal_is_covered_and_diverged_stops(self):
        for baseline, expected in ((self.io.commit, "covered"), (COMMIT, "covered"), ("d" * 40, "stopped")):
            with self.subTest(baseline=baseline):
                self.io.history = (baseline, {})
                result = self.start()
                self.assertEqual(result["result"], expected, result)
                if expected == "stopped":
                    self.assertIn("分叉", result["reason"])
                current = self.io.release_state().get_release(PILOT)
                self.assertEqual(current["state"], "covered")
                if expected == "stopped":
                    self.assertEqual(current["blocked"]["target"], COMMIT)
                self.assertEqual(self.io.writes(), [])

    def test_untracked_divergence_releases_slot_and_notifies_once_per_target(self):
        state = self.io.release_state()
        self.io.history = ("d" * 40, {})
        state.set_release(PILOT, state="done", target=self.io.previous, version="1.2.3", since=NOW,
                          candidates=[COMMIT])
        before = state.get_release(PILOT)
        for _ in range(2):
            result = self.start()
            self.assertIn("分叉", result["reason"])
            current = state.get_release(PILOT)
            for field in ("state", "target", "version", "since"):
                self.assertEqual(current[field], before[field], field)
            self.assertEqual(current["blocked"]["target"], COMMIT)
        notice, = state.pending_notifications()
        self.assertTrue(notice["release"])
        self.assertIn("上次发版提交与目标分叉，需人工处理", notice["body"])
        state.dequeue_notification(notice["key"])

        newer = "e" * 40
        self.io.ancestors.add((newer, self.io.commit))
        self.io.push_runs.append(self.io.workflow_run(head_sha=newer))
        newer_result = self.start(target=newer)
        self.assertIn("分叉", newer_result["reason"])
        self.assertEqual(state.get_release(PILOT)["blocked"]["target"], newer)

        self.assertIn("分叉", self.start()["reason"])
        self.assertEqual(len(state.pending_notifications()), 1)
        self.assertEqual(state.get_release(PILOT)["blocked"]["target"], newer)

    def test_divergence_with_issue_still_pauses_release(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.assertEqual(self.start()["result"], "waiting")
        self.io.history = ("d" * 40, {})
        result = self.resume()
        current = self.io.release_state().get_release(PILOT)
        self.assertEqual((result["result"], current["state"], current["step"], current["issue"]),
                         ("stopped", "paused", "order", 9))
        self.assertIsNone(current.get("blocked"))

    def test_legacy_preissue_order_pause_releases_slot_for_explicit_new_target(self):
        state = self.io.release_state()
        state.set_release(PILOT, state="paused", target=self.io.previous, issue=None, version=None, step="order",
                          pause={"step": "order", "reason": "分叉", "at": NOW})
        self.assertEqual(self.start()["issue"], 9)
        self.assertEqual(state.get_release(PILOT)["blocked"]["target"], self.io.previous)

    def test_tracked_release_pauses_when_recomputed_route_requires_human(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.assertEqual(self.start()["result"], "waiting")
        self.io.modules[0]["takeover"]["release"] = "human"
        result = self.resume()
        state = self.io.release_state()
        current = state.get_release(PILOT)
        self.assertEqual((result["result"], current["state"], current["step"], current["issue"]),
                         ("stopped", "paused", "route", 9))
        self.assertIn("本次发布需人批", current["pause"]["reason"])
        self.assertTrue(any("本次发布需人批" in item["body"] for item in state.pending_notifications()))

    def test_human_route_pause_retains_pinned_version_when_resuming_from_start_block(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.assertEqual(self.start()["result"], "waiting")
        self.io.modules[0]["takeover"]["release"] = "human"
        with tempfile.TemporaryDirectory() as directory:
            state = WatchState(directory)
            with mock.patch.object(self.io, "release_state", return_value=state):
                self.assertEqual(self.resume()["result"], "stopped")
            current = state.get_release(PILOT)
        self.assertEqual((current["state"], current["issue"], current["version"], current["route"]),
                         ("paused", 9, VERSION, "confirm"))

    def test_last_released_sha_uses_the_completed_record_version(self):
        self.io.history = (self.io.previous, {"1.2.3": {"target": self.io.previous, "ready": True, "completed": True}})
        self.io.tags = [("v9.0.0", self.io.previous)]
        result = self.start(dry_run=True)
        self.assertEqual(result["version"], VERSION, result)
        self.assertEqual(result["previous"]["sha"], self.io.previous)
        self.assertEqual(result["previous"]["tag"], "v1.2.3")

    def test_first_release_is_human(self):
        self.io.tags = [("non-version", self.io.previous)]
        result = self.start()
        self.assertEqual(result["route"], "human", result)
        self.assertIn("首次发版", result["reason"])
        self.assertEqual(self.io.writes(), [])
        self.assertEqual(self.io.ran, [])

    def test_unfinished_standalone_module_is_named_in_stop_reason(self):
        self.io.modules[0].update(overallDesign=None, status="in_progress")
        result = self.start()
        self.assertEqual(result["result"], "stopped")
        self.assertIn("需求未做完，这次不发：one（模块在能力图上的状态不是 done）", result["reason"])
        self.assertEqual(self.io.writes(), [])

    def test_release_tag_does_not_count_itself_as_previous(self):
        self.io.tags.append(("v8.0.0", COMMIT))
        self.io.remote_tag = TAG_OBJECT, COMMIT
        result = self.start(target=None, tag="v8.0.0")
        self.assertEqual(result["target"], COMMIT, result)
        self.assertEqual(result["previous"]["tag"], "v1.2.3")
        self.assertIn("确认发版", result["reason"])
        self.io = TargetIO()
        self.io.tags = [("v8.0.0", COMMIT)]
        self.io.remote_tag = TAG_OBJECT, COMMIT
        result = self.start(target=None, tag="v8.0.0")
        self.assertEqual(result["previous"]["route"], "human")
        self.assertEqual((result["issue"], result["result"], self.io.ran), (9, "waiting", []))

    def test_release_tag_validation_and_exclusive_arguments(self):
        for options, reason in (({"target": None, "tag": "v1.02.3"}, "vX.Y.Z"),
                                ({"target": None, "tag": "v8.0.0"}, "找不到"),
                                ({"tag": "v1.2.3"}, "互斥"),
                                ({"target": "main"}, "SHA"),
                                ({"target": None, "tag": "v1.2.3", "version": "1.2.3"}, "互斥"),
                                ({"confirm": "应该执行"}, "只用于续跑")):
            with self.subTest(options=options):
                result = self.start(**options)
                self.assertEqual(result["code"], 2, result)
                self.assertIn(reason, result["reason"])
                self.assertEqual(self.io.writes(), [])

    def test_canonical_name_for_different_spellings(self):
        for entered in (PILOT.upper(), "Haigeerlab/Autopilot-Sandbox"):
            with self.subTest(entered=entered):
                self.io = TargetIO()
                result = engine.run(self.io, entered, target=COMMIT)
                self.assertEqual(result["result"], "stopped", result)
                self.assertEqual(self.io.clones, [(PILOT, "main", COMMIT)])
                self.assertIn(("GET", "history@" + PILOT, None), self.io.calls)
                self.assertEqual(engine.payload(self.io.issue["body"], engine.START)["repo"], PILOT)

    def test_blocks_pilot_old_start_and_nonpilot_new_start(self):
        result = engine.run(self.io, PILOT, version="1.2.3")
        self.assertIn("--target", result["reason"])
        self.assertEqual(self.io.writes(), [])
        other = FakeIO()
        result = engine.run(other, other.repo, target=COMMIT)
        self.assertIn("试点", result["reason"])
        self.assertEqual(other.writes(), [])

    def test_eligibility_stops_without_issue(self):
        invalid = (
            ("主 CI 缺失", {"push_runs": []}, "缺少"),
            ("降级 caller 缺少主 CI", {"main_workflows": set()}, "降级 caller"),
            ("主 CI 红", {"push_runs": [self.io.workflow_run(conclusion="failure")]}, "未成功"),
            ("主 CI 最新 attempt 红", {"push_runs": [self.io.workflow_run(),
                self.io.workflow_run(run_attempt=2, conclusion="failure")]}, "attempt 2"),
            ("其他 push 红", {"push_runs": [self.io.workflow_run(),
                self.io.workflow_run(name="Lint", id=12, workflow_id=22, conclusion="failure")]}, "Lint"),
            ("检查缺失", {"checks": []}, "必需检查 check"),
            ("检查失败", {"checks": [dict(self.io.checks[0], conclusion="failure")]}, "必需检查 check"),
            ("来源不符", {"checks": [dict(self.io.checks[0], app={"id": 99})]}, "来源"),
            ("组织仓库", {"owner": {"type": "Organization", "id": 7}}, "User"),
            ("目标不在主干", {"ancestors": set()}, "默认分支"),
            ("hub", {"full_name": "HaigeerLab/Autopilot-Hub"}, "hub"),
        )
        self.policy["release_repos"].append("haigeerlab/autopilot-hub")
        for case, changes, expected in invalid:
            with self.subTest(case=case):
                self.io = TargetIO()
                self.io.__dict__.update(changes)
                result = self.start()
                self.assertNotEqual(result["code"], 0, result)
                self.assertIn(expected, result["reason"])
                self.assertEqual(self.io.writes(), [])
                self.assertEqual(self.io.ran, [])

    def test_latest_push_run_attempt_and_status_source_match(self):
        self.io.push_runs = [
            self.io.workflow_run(id=10, run_number=2, run_attempt=10, conclusion="failure"),
            self.io.workflow_run(conclusion="failure"),
            self.io.workflow_run(run_attempt=2),
            self.io.workflow_run(event="pull_request", id=100, conclusion="failure"),
            self.io.workflow_run(head_sha=self.io.commit, id=101, conclusion="failure"),
            self.io.workflow_run(head_branch="test", id=102, conclusion="failure"),
        ]
        self.io.checks = []
        self.io.statuses = [{"context": "check", "state": "success",
                             "creator": {"login": "source[bot]", "type": "Bot"}}]
        result = self.start()
        self.assertEqual(result["route"], "auto", result)
        self.assertIsNotNone(self.io.issue)

    def test_checklist_contains_actual_steps_modules_and_canonical_fingerprint(self):
        self.io.modules[0]["overallDesign"] = None
        self.io.modules.append({"id": "other", "status": "open", "responsibility": "另一个需求"})
        self.assertEqual(self.start()["result"], "waiting")
        checklist = self.checklist()
        self.assertEqual(set(checklist), {"seq", "target", "version", "route", "reasons", "modules", "steps", "fingerprint"})
        self.assertEqual((checklist["seq"], checklist["target"], checklist["version"], checklist["route"]),
                         (1, COMMIT, "1.3.0", "confirm"))
        self.assertEqual({m["id"] for m in checklist["modules"]}, {"one", "other"})
        steps = {s["id"]: s for s in checklist["steps"]}
        self.assertEqual(steps["tag-and-release"]["evidence"], ["stdout"])
        self.assertIn("entry.py", steps["tag-and-release"]["run"])
        self.assertFalse(steps["tag-and-release"]["needsUser"])
        self.assertTrue(steps["restart-codex"]["needsUser"])
        subset = {k: checklist[k] for k in ("target", "version", "modules", "steps")}
        canonical = json.dumps(subset, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        self.assertEqual(checklist["fingerprint"], hashlib.sha256(canonical.encode()).hexdigest())
        ids = list(steps)
        self.assertEqual(ids[ids.index("tag-and-release") + 1:ids.index("install-local")],
                         ["push-tag", "await-release"])

    def test_only_owners_unedited_confirmation_is_recorded_and_used_once(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.assertEqual(self.start()["result"], "waiting")
        self.io.approve(user={"type": "User", "id": 99})
        edited = self.io.approve()
        self.io.edits[edited] = "edited"
        self.assertEqual(self.resume()["result"], "waiting")
        accepted = self.io.approve()
        self.assertEqual(self.resume()["result"], "stopped")
        expected = {"seq": 1, "fingerprint": self.checklist()["fingerprint"], "commentId": accepted}
        blocks = self.io.blocks("autopilot-release-confirmed")
        self.assertEqual([block for _, block in blocks], [expected])
        self.assertIn(edited, self.io.edits_read)
        self.assertEqual(self.resume()["result"], "stopped")
        self.assertEqual(self.io.blocks("autopilot-release-confirmed"), blocks)

    def test_checklist_change_increments_seq_and_invalidates_prior_confirmation(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.start()
        old = self.checklist()
        self.io.approve()
        self.resume()
        self.policy["repo_caps"] = {PILOT: "prepare"}
        result = self.resume()
        self.assertEqual(result["result"], "waiting", result)
        new = self.checklist()
        self.assertEqual(new["seq"], 2)
        self.assertNotEqual(new["fingerprint"], old["fingerprint"])
        self.assertEqual(len(self.io.blocks("autopilot-release-confirmed")), 1)
        self.io.approve(old["fingerprint"])
        self.assertEqual(self.resume()["result"], "waiting")
        self.assertEqual(len(self.io.blocks("autopilot-release-confirmed")), 1)

    def test_resume_stops_if_commands_differ_from_trusted_checklist(self):
        self.start()
        self.io.pipeline["steps"][0]["run"] = "different-command"
        ran = list(self.io.ran)
        result = self.resume()
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("清单", result["reason"])
        self.assertEqual(self.io.ran, ran)

    def test_resume_checks_trusted_comment_commands_even_when_pipeline_digest_matches(self):
        self.start()
        latest_id, checklist = self.io.blocks(engine.CHECKLIST)[-1]
        checklist["steps"][0]["run"] = "different-command"
        checklist["fingerprint"] = engine._checklist_fingerprint(checklist)
        original = next(comment for comment in self.io.comments if comment["id"] == latest_id)
        original["body"] = block(engine.CHECKLIST, checklist)
        ran = list(self.io.ran)
        result = self.resume()
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("与可信发版清单不一致", result["reason"])
        self.assertEqual(self.io.ran, ran)

    def test_ignores_forged_checklist_and_stops_on_edited_bot_checklist(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.start()
        checklist_id, checklist = self.io.blocks("autopilot-release-checklist")[-1]
        self.io.approve()
        forged = dict(checklist, seq=2)
        self.io.approve(body=block("autopilot-release-checklist", forged))
        self.assertEqual(self.resume()["result"], "stopped")
        self.assertEqual(self.io.blocks("autopilot-release-confirmed")[0][1]["seq"], 1)
        self.io.edits[checklist_id] = "later"
        ran = list(self.io.ran)
        result = self.resume()
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("清单", result["reason"])
        self.assertEqual(self.io.ran, ran)

    def test_approve_and_guard_cannot_be_unblocked_by_cli_confirmation(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.start()
        ran = list(self.io.ran)
        result = self.resume(confirm="我的原话")
        self.assertIn("不能使用 --confirm", result["reason"])
        self.assertEqual(self.io.ran, ran)
        self.io.approve()
        self.assertEqual(self.resume()["result"], "stopped")
        self.assertNotIn("release_publish", " ".join(r[0] for r in self.io.ran))

    def test_tag_guard_runs_the_publish_command_in_its_own_checkout(self):
        result = self.start()
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("必须新增", result["reason"])
        self.assertEqual(self.io.records()[-1]["id"], "tag-and-release")
        self.assertEqual([r["id"] for r in self.io.records() if r["status"] == "done"],
                         ["impact", "full-test", "prepare", "approve"])
        self.assertEqual([r[0] for r in self.io.ran], [s["run"] for s in self.io.pipeline["steps"][:4]])
        self.assertEqual(self.io.isolated_commands, [(self.io.pipeline["steps"][4]["run"], VERSION, PILOT, 9, COMMIT)])

    def test_cli_renews_token_before_step_after_fifty_minutes(self):
        from orchestrator import cli

        issued, revoked, used = [], [], {}
        commands = {s["run"]: s["id"] for s in self.io.pipeline["steps"]}
        run_release = TargetWork.run_release

        def mint(repo, permissions):
            self.assertEqual((repo, permissions), (PILOT, {"contents": "read", "issues": "write"}))
            token = f"installation-{len(issued) + 1}"
            issued.append(token)
            return token

        def local_io(token, delegate):
            self.io.token = token
            return self.io

        def run_step(work, command, *args, **kwargs):
            identifier = commands[command]
            used[identifier] = (self.io.elapsed, self.io.token, tuple(revoked))
            if identifier in ("full-test", "prepare"):
                self.io.elapsed += 26 * 60
            return run_release(work, command, *args, **kwargs)

        with mock.patch.object(cli.tokens, "mint", side_effect=mint), \
                mock.patch.object(cli.tokens, "revoke", side_effect=revoked.append), \
                mock.patch.object(cli, "LocalIO", side_effect=local_io), \
                mock.patch.object(TargetWork, "run_release", new=run_step), \
                contextlib.redirect_stdout(text_io.StringIO()), contextlib.redirect_stderr(text_io.StringIO()):
            code = cli.main(["release", "--repo", PILOT, "--target", COMMIT])
        self.assertEqual(code, 1)  # The fake publish command does not create a tag.
        elapsed, current, revoked_before_approve = used["approve"]
        previous = used["prepare"][1]
        self.assertEqual(elapsed, 52 * 60)
        self.assertNotEqual(current, previous)
        self.assertIn(previous, revoked_before_approve)
        self.assertNotIn(current, revoked_before_approve)
        self.assertCountEqual(revoked, issued)

    def test_internal_push_and_await_guards_never_execute_pipeline_shell_commands(self):
        self.io.valid_tag = True
        self.io.release_runs = [self.io.workflow_run(head_branch=f"v{VERSION}", created_at=NOW, conclusion="failure")]
        self.start()
        self.assertEqual([(r["id"], r["status"]) for r in self.io.records()[-2:]],
                         [("push-tag", "done"), ("await-release", "stopped")])
        self.assertIn("failure", self.io.records()[-1]["reason"])
        self.assertEqual([r[0] for r in self.io.ran], [s["run"] for s in self.io.pipeline["steps"][:4]])
        self.assertEqual(len(self.io.isolated_commands), 1)
        self.assertEqual(len(self.io.tag_pushes), 1)
        self.assertEqual(len(self.io.run_queries), 1)

    def test_route_wait_before_approve_does_not_offer_step_confirmation(self):
        self.io.contents[".github/autopr/takeover.yml"] = "release: human"
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        result = self.start()
        self.assertEqual(self.io.records()[-1]["id"], "full-test")
        self.assertEqual(result["result"], "waiting")
        self.assertFalse(result["allow_confirm"])
        self.assertIn("确认发版 " + self.checklist()["fingerprint"][:8], result["reason"])
        self.io.approve()
        self.assertEqual(self.resume()["result"], "stopped")

    def test_only_unregistered_impact_code_three_is_skipped(self):
        for registered, code, expected in ((False, 3, "done"), (True, 3, "stopped"), (True, 7, "stopped")):
            with self.subTest(registered=registered, code=code):
                self.io = TargetIO()
                if registered:
                    entries = json.loads(self.io.contents[".github/autopr/interface.yml"].split(": ", 1)[1])
                    entries["impact"] = {"run": "exit 3"}
                    self.io.contents[".github/autopr/interface.yml"] = "entries: " + json.dumps(entries)
                self.io.command_result["exit"] = code
                self.start()
                impact = self.io.records()[0]
                self.assertEqual((impact["id"], impact["status"], impact["exit"]), ("impact", expected, code))
                if expected == "done":
                    self.assertIn("未登记，跳过", impact["reason"])

    def test_ready_requirements_and_policy_are_wired_to_human_route(self):
        for changes, reason in (({"rulesets": []}, "tag 规则集"),
                                ({"overrides": {"replaced": ["tag-and-release"], "removed": []}}, "replace"),
                                ({"overrides": {"replaced": [], "removed": ["verify-install"]}}, "remove")):
            with self.subTest(changes=changes):
                self.io = TargetIO()
                self.io.__dict__.update(changes)
                result = self.start()
                self.assertEqual(result["route"], "human", result)
                self.assertIn(reason, result["reason"])
                self.assertEqual(self.io.writes(), [])
        self.io = TargetIO()
        self.policy["release_creator"] = {PILOT.upper(): "local"}
        result = self.start()
        self.assertEqual(result["route"], "human", result)
        self.assertIn("release_creator", result["reason"])

    def test_incomplete_group_stops_before_opening_an_issue(self):
        self.io.modules.append(dict(self.io.modules[0], id="unfinished", status="open"))
        result = self.start()
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("需求未做完", result["reason"])
        self.assertIn("unfinished", result["reason"])
        self.assertEqual(self.io.writes(), [])

    def test_range_risk_and_major_version_invalidate_advance_authorization(self):
        self.io.risk = "T4"
        self.io.pr["title"] = "feat!: 不兼容修改"
        result = self.start()
        self.assertEqual((result["route"], result["version"]), ("confirm", "2.0.0"))
        self.assertIn("T4", "".join(self.checklist()["reasons"]))
        self.assertIn("升主版本", "".join(self.checklist()["reasons"]))

    def test_v1_policy_falls_back_to_built_in_pilot_and_caps_at_prepare(self):
        self.load_limits.return_value = {
            "schema": "autopilot.release-limits/v1",
            "pipeline_own": [],
            "repo_caps": {},
            "sandbox_repos": [PILOT],
        }
        result = self.start()
        self.assertEqual((result["route"], result["level"], result["result"]), ("auto", "prepare", "waiting"))
        self.assertTrue(next(s for s in self.checklist()["steps"] if s["id"] == "tag-and-release")["needsUser"])
        self.assertIn("不是 v2", "".join(result["notes"]))


class OfflineReleaseGit:
    def __init__(self, case):
        from orchestrator import cli

        temporary = tempfile.TemporaryDirectory(prefix="release-git-")
        case.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.source = self.root / "source"
        self.remote = self.root / "remote.git"
        self.source.mkdir()
        self.remote.mkdir()
        self.git(self.source, "init", "-q", "--template=")
        self.git(self.remote, "init", "--bare", "-q", "--template=")
        self.git(self.source, "symbolic-ref", "HEAD", "refs/heads/main")
        self.git(self.source, "commit", "-q", "--allow-empty", "-m", "Previous commit")
        self.previous = self.git(self.source, "rev-parse", "HEAD")
        self.git(self.source, "tag", "v1.2.3")
        self.io = cli.LocalIO("outer-read-token", None)
        patch = mock.patch.object(self.io, "_release_origin", return_value=str(self.remote))
        patch.start()
        case.addCleanup(patch.stop)

    @staticmethod
    def git(root, *args):
        command = ["git", "-C", str(root), "-c", "user.name=Release Test", "-c", "user.email=test@example.com"]
        env = {"PATH": os.environ["PATH"], "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        return subprocess.run(command + list(args), check=True, env=env, capture_output=True, text=True).stdout.strip()

    def publish_source(self, command):
        interface = self.source / ".github" / "autopr" / "interface.yml"
        interface.parent.mkdir(parents=True, exist_ok=True)
        interface.write_text("entries: " + json.dumps({"release_publish": {"run": command}}), encoding="utf-8")
        self.git(self.source, "add", ".")
        self.git(self.source, "commit", "-q", "-m", "Pinned release input")
        self.git(self.source, "push", "-q", str(self.remote), "refs/heads/main", "refs/tags/v1.2.3")
        return self.git(self.source, "rev-parse", "HEAD")


class TagLocalTest(unittest.TestCase):
    ANNOTATE = 'git -c user.name=Test -c user.email=test@example.com tag -a "v$AUTOPILOT_RELEASE_VERSION" -m Release'
    VALID = ANNOTATE + ' "$AUTOPILOT_RELEASE_TARGET"'

    def setUp(self):
        self.git = OfflineReleaseGit(self)
        self.step = next(s for s in model.resolve({"extends": "plugin-auto"})["steps"] if s["id"] == "tag-and-release")

    def build(self, clone, target):
        return engine._tag_local(clone, self.step, PILOT, VERSION, 9, target)

    def test_accepts_one_annotated_tag_at_target_in_a_fresh_checkout(self):
        target = self.git.publish_source(self.VALID)
        with self.git.io.release_tag_checkout(PILOT, target) as clone:
            self.assertNotEqual(Path(clone.root), self.git.source)
            self.assertEqual(clone.git("rev-parse", "HEAD").strip(), target)
            record, oid = self.build(clone, target)
            self.assertEqual(record["status"], "done")
            self.assertEqual(record["evidence"]["tagObject"], oid)
            self.assertEqual(clone.git("cat-file", "-t", oid).strip(), "tag")
            self.assertEqual(clone.git("rev-parse", f"{oid}^{{commit}}").strip(), target)
        self.assertIsNone(self.git.io.release_remote_tag(PILOT, VERSION))

    def test_publish_cleans_up_background_process_on_exit_and_timeout(self):
        from orchestrator import cli

        for background_output, command, exit_code in ((">/dev/null 2>&1", self.VALID, 0),
                                                       ("", self.VALID, 0),
                                                       ("", "printf 'partial\\n'; wait", 124)):
            with self.subTest(background_output=background_output, exit_code=exit_code):
                background = f"/bin/sleep 60 {background_output} & echo $! > background.pid; "
                target = self.git.publish_source(background + command)
                with self.git.io.release_tag_checkout(PILOT, target) as clone, \
                        mock.patch.object(cli, "RELEASE_TIMEOUT", 2):
                    pid_file = Path(clone.root) / "background.pid"
                    try:
                        record, _ = self.build(clone, target)
                        self.assertEqual(record["exit"], exit_code)
                        if exit_code == 124:
                            self.assertIn("partial", record["evidence"]["stdout"]["tail"])
                            self.assertIn("命令超过 30 分钟，已停止", record["evidence"]["stdout"]["tail"])
                        with self.assertRaises(ProcessLookupError):
                            os.kill(int(pid_file.read_text()), 0)
                    finally:
                        if pid_file.exists():
                            with contextlib.suppress(ProcessLookupError):
                                os.kill(int(pid_file.read_text()), signal.SIGKILL)

    def test_rejects_extra_moved_deleted_lightweight_and_wrong_target_tags(self):
        from orchestrator.flow import Stop

        for mutation, command, reason in (
                ("extra", self.VALID + " && git tag extra", "新增"),
                ("moved", self.VALID + " && git tag -f v1.2.3 HEAD", "改动"),
                ("deleted", self.VALID + " && git tag -d v1.2.3", "删除"),
                ("lightweight", 'git tag "v$AUTOPILOT_RELEASE_VERSION"', "附注"),
                ("different commit", self.ANNOTATE + " HEAD^", "指向")):
            with self.subTest(mutation=mutation):
                target = self.git.publish_source(command)
                with self.git.io.release_tag_checkout(PILOT, target) as clone:
                    with self.assertRaisesRegex(Stop, reason):
                        self.build(clone, target)

    def test_publish_environment_uses_temporary_home_and_no_inherited_git_config(self):
        from orchestrator import cli

        home = self.git.root / "original-home"
        home.mkdir()
        marker = "[autopilot-test]\n  leaked = true\n"
        (home / ".gitconfig").write_text(marker, encoding="utf-8")
        system_config = self.git.root / "system-gitconfig"
        system_config.write_text(marker, encoding="utf-8")
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "GH_TOKEN": "secret", "GH_CONFIG_DIR": str(home),
               "GITHUB_TOKEN": "secret", "GITHUB_APP_KEY": "secret", "GIT_TRACE": "1", "GIT_DIR": "wrong",
               "GIT_CONFIG_SYSTEM": str(system_config), "GIT_CONFIG_GLOBAL": str(home / ".gitconfig"),
               "GIT_CONFIG_COUNT": "1", "GIT_CONFIG_KEY_0": "autopilot-test.leaked",
               "GIT_CONFIG_VALUE_0": "true", "SSH_AUTH_SOCK": "agent", "XDG_CONFIG_HOME": str(home)}
        source = (
            "import json, os, subprocess; "
            "result = subprocess.run(['git', 'config', '--get', 'autopilot-test.leaked'], capture_output=True); "
            "print(json.dumps([dict(os.environ), os.path.isdir(os.environ['HOME']), result.returncode]))"
        )
        command = shlex.quote(sys.executable) + " -B -c " + shlex.quote(source)
        target = self.git.publish_source(command + " && " + self.VALID)
        with mock.patch.dict(os.environ, env, clear=True):
            original = dict(os.environ)
            with self.git.io.release_tag_checkout(PILOT, target) as clone:
                record, _ = self.build(clone, target)
                child, home_existed, config_status = json.loads(record["evidence"]["stdout"]["tail"][0])
                isolated = cli._isolated_release_env(original, child["HOME"])
                expected = cli._release_command_env(isolated, VERSION, PILOT, 9, target)
                self.assertEqual({key: child[key] for key in expected}, expected)
                self.assertEqual(dict(os.environ), original)
                self.assertTrue(home_existed)
                self.assertNotEqual(child["HOME"], str(home))
                self.assertEqual(config_status, 1)
            self.assertFalse(Path(child["HOME"]).exists())
        settings = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_TERMINAL_PROMPT": "0",
                    "GIT_ASKPASS": "/bin/false", "SSH_ASKPASS": "/bin/false"}
        self.assertEqual({key: child[key] for key in settings}, settings)
        self.assertEqual({key for key in child if key.startswith(("GIT_", "GH_", "GITHUB_"))},
                         {key for key in settings if key.startswith("GIT_")})
        self.assertNotIn("SSH_AUTH_SOCK", child)
        self.assertEqual((child["AUTOPILOT_VERSION"], child["AUTOPILOT_RELEASE_VERSION"],
                          child["AUTOPILOT_RELEASE_TARGET"]), (VERSION, VERSION, target))


def release_run(**updates):
    return TargetIO.workflow_run(**dict({"head_branch": f"v{VERSION}", "created_at": NOW}, **updates))


class PushTagTest(unittest.TestCase):
    def setUp(self):
        self.io = TargetIO()
        self.io.valid_tag = True
        self.io.release_runs = [release_run()]
        policy = dict(limits.load_limits(), schema=limits.V2_SCHEMA, release_repos=[PILOT], authorized_cap="auto-confirm")
        self.policy = policy
        patch = mock.patch.object(engine, "load_limits", return_value=policy)
        patch.start()
        self.addCleanup(patch.stop)

    def start(self):
        return engine.run(self.io, PILOT, target=COMMIT)

    def resume(self):
        return engine.run(self.io, PILOT, resume=9)

    def test_auto_rechecks_rulesets_at_target_before_minting_or_pushing(self):
        self.io.on_tag = lambda: self.io.rulesets[0].update(enforcement="disabled")
        result = self.start()
        self.assertEqual(result["result"], "stopped")
        self.assertIn("tag 规则集", result["reason"])
        self.assertEqual(self.io.records()[-1]["id"], "push-tag")
        self.assertEqual(self.io.ranges, [(self.io.previous, COMMIT)] * 2)
        self.assertEqual(self.io.clones, [(PILOT, "main", COMMIT)] * 2)
        self.assertEqual(self.io.tag_pushes, [])
        self.assertEqual(self.io.push_intents, {})

    def test_rechecks_current_limits_before_pushing(self):
        self.io.on_tag = lambda: self.policy.update(repo_caps={PILOT: "prepare"})
        result = self.start()
        self.assertEqual(result["result"], "stopped")
        self.assertIn("prepare", result["reason"])
        self.assertEqual(self.io.tag_pushes, [])
        self.assertEqual(self.io.push_intents, {})

    def test_confirm_rechecks_original_comment_and_rejects_edit_even_with_new_confirmation(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.assertEqual(self.start()["result"], "waiting")
        approval = self.io.approve()

        def edit():
            self.io.edits[approval] = NOW
            self.io.approve()

        self.io.on_tag = edit
        result = self.resume()
        self.assertEqual(result["result"], "stopped")
        self.assertIn("评论已编辑", result["reason"])
        self.assertGreaterEqual(self.io.edits_read.count(approval), 2)
        self.assertIn(("GET", f"repos/{PILOT}/issues/comments/{approval}", None), self.io.calls)
        self.assertEqual(self.io.tag_pushes, [])
        self.assertEqual(self.io.push_intents, {})

    def test_confirm_rechecks_latest_checklist_before_pushing(self):
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.assertEqual(self.start()["result"], "waiting")
        self.io.approve()
        checklist_id = self.io.blocks(engine.CHECKLIST)[-1][0]
        self.io.on_tag = lambda: self.io.edits.update({checklist_id: NOW})
        result = self.resume()
        self.assertEqual(result["result"], "stopped")
        self.assertIn("清单", result["reason"])
        self.assertEqual(self.io.tag_pushes, [])

    def test_auto_and_unchanged_owner_confirmation_push_with_intent_before_side_effect(self):
        for confirmed in (False, True):
            with self.subTest(confirmed=confirmed):
                self.io = TargetIO()
                self.io.valid_tag = True
                self.io.release_runs = [release_run()]
                if confirmed:
                    self.io.modules[0]["takeover"]["releasePreauth"] = False
                    self.assertEqual(self.start()["result"], "waiting")
                    self.io.approve()
                    result = self.resume()
                else:
                    result = self.start()
                self.assertEqual(result["result"], "waiting")
                self.assertEqual(self.io.records()[-1]["id"], "restart-codex")
                [(clone, oid, at_push)] = self.io.tag_pushes
                self.assertIs(clone, self.io.tag_clones[0])
                self.assertEqual(oid, TAG_OBJECT)
                self.assertEqual(at_push, {"target": COMMIT, "tagObject": TAG_OBJECT, "pushedAt": NOW, "done": False})
                self.assertEqual(self.io.released_get(PILOT, VERSION)["pushedAt"], NOW)
                self.assertTrue(self.io.release_intent_get(PILOT, VERSION, COMMIT, oid)["done"])

    def test_matching_remote_tag_reconciles_without_build_or_push(self):
        self.io.remote_tag = TAG_OBJECT, COMMIT
        self.assertEqual(self.start()["result"], "waiting")
        self.assertEqual(self.io.isolated_commands, [])
        self.assertEqual(self.io.tag_pushes, [])
        self.assertEqual(self.io.push_intents, {})
        record = self.io.released_get(PILOT, VERSION)
        self.assertEqual((record["target"], record["tagObject"], record["pushedBy"], record["pushedAt"]),
                         (COMMIT, TAG_OBJECT, None, None))
        self.assertTrue(record["ready"])

    def test_remote_tag_pointing_elsewhere_stops_without_build_or_push(self):
        self.io.remote_tag = TAG_OBJECT, self.io.previous
        result = self.start()
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("指向", result["reason"])
        self.assertEqual(self.io.tag_clones, [])
        self.assertEqual(self.io.tag_pushes, [])
        self.assertIsNone(self.io.released_get(PILOT, VERSION))

    def test_interrupted_push_with_lost_clone_rebuilds_during_resume(self):
        from orchestrator.flow import Stop

        self.io.push_error = Stop("push-tag", "push interrupted")
        self.assertEqual(self.start()["reason"], "push interrupted")
        first_clone, _, first_intent = self.io.tag_pushes[0]
        self.assertFalse(first_intent["done"])
        self.assertIsNone(self.io.remote_tag)
        self.assertIsNone(self.io.released_get(PILOT, VERSION))
        self.io.push_error = None
        self.io.tag_clones.clear()
        later = "2026-11-22T01:00:05Z"
        self.io.release_runs = [release_run(created_at=later)]
        with mock.patch.object(self.io, "now", return_value=later):
            result = self.resume()
        self.assertEqual(result["result"], "waiting", result)
        self.assertEqual(len(self.io.isolated_commands), 2)
        self.assertIsNot(first_clone, self.io.tag_clones[0])
        self.assertEqual(self.io.released_get(PILOT, VERSION)["pushedAt"], later)

    def test_interruption_after_push_recovers_target_and_intent_time_from_remote(self):
        from orchestrator.flow import Stop

        self.io.push_error = Stop("push-tag", "connection was lost after push")
        self.assertEqual(self.start()["reason"], "connection was lost after push")
        self.io.remote_tag = TAG_OBJECT, COMMIT
        with mock.patch.object(self.io, "now", return_value="2026-11-22T01:01:00Z"):
            self.assertEqual(self.resume()["result"], "waiting")
        self.assertEqual(len(self.io.isolated_commands), 1)
        self.assertEqual(len(self.io.tag_pushes), 1)
        record = self.io.released_get(PILOT, VERSION)
        self.assertEqual((record["pushedBy"], record["pushedAt"], record["ready"]), ("hub", NOW, True))

    def test_push_readback_must_match_object_and_target_before_recording_release(self):
        self.io.push_readback = self.io.previous, COMMIT
        result = self.start()
        self.assertEqual(result["result"], "stopped")
        self.assertIn("推送后读回", result["reason"])
        self.assertIsNone(self.io.released_get(PILOT, VERSION))
        self.assertFalse(self.io.release_intent_get(PILOT, VERSION, COMMIT, TAG_OBJECT)["done"])
        self.assertEqual(self.io.run_queries, [])

    def test_ready_tag_covers_a_new_request_but_does_not_end_tracked_resume(self):
        self.assertEqual(self.start()["result"], "waiting")
        ready = self.io.released_get(PILOT, VERSION)
        self.assertTrue(ready["ready"])
        self.io.history = (None, {VERSION: ready})
        self.io.tags.append((f"v{VERSION}", COMMIT))
        # A ready tag can cover an untracked target, including state from before
        # claims were introduced. The active issue still owns its own state.
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(self.io, "release_state", return_value=WatchState(directory)):
                self.assertEqual(self.start()["result"], "covered")
        self.assertEqual(self.start()["result"], "stopped")
        self.assertEqual(self.io.release_state().get_release(PILOT)["state"], "waiting-human")
        self.assertEqual(engine.run(self.io, PILOT, resume=9, confirm="已重启")["result"], "waiting")
        self.assertEqual(self.io.records()[-1]["id"], "reload-claude")
        self.assertEqual(len(self.io.tag_pushes), 1)

    def test_git_push_uses_only_object_in_fresh_clone_and_revokes_write_token_on_both_paths(self):
        from orchestrator import cli
        from orchestrator.flow import Stop

        fixture = OfflineReleaseGit(self)
        target = fixture.publish_source(TagLocalTest.VALID)
        with fixture.io.release_tag_checkout(PILOT, target) as clone:
            clone.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                      "tag", "-a", f"v{VERSION}", "-m", "Release")
            oid = clone.git("rev-parse", VERSION_REF).strip()
            clone.git("tag", "unrelated")
            with mock.patch.object(cli.tokens, "mint", return_value="short-lived"), \
                    mock.patch.object(cli.tokens, "revoke") as revoke, self.assertRaisesRegex(OSError, "intent write"):
                fixture.io.release_push_tag(PILOT, VERSION, target, clone, oid,
                                            mock.Mock(side_effect=OSError("intent write failed")))
            revoke.assert_called_once_with("short-lived")
            self.assertIsNone(fixture.io.release_remote_tag(PILOT, VERSION))
            with mock.patch.object(cli.tokens, "mint", return_value="short-lived") as mint, \
                    mock.patch.object(cli.tokens, "revoke") as revoke, \
                    mock.patch.object(cli.subprocess, "run", wraps=subprocess.run) as run_git:
                before = mock.Mock()
                self.assertEqual(fixture.io.release_push_tag(PILOT, VERSION, target, clone, oid, before), (oid, target))
                before.assert_called_once_with()
                mint.assert_called_once_with(PILOT, {"contents": "write"})
                revoke.assert_called_once_with("short-lived")
                args_list = [call.args[0] for call in run_git.call_args_list]
                push, = [args for args in args_list if "push" in args]
                sender = push[2]
                self.assertNotEqual(sender, str(clone.root))
                self.assertTrue(any("init" in args and "--bare" in args and args[2] == sender for args in args_list))
                self.assertEqual(push[push.index("push") - 2:],
                                 ["-c", "core.hooksPath=/dev/null", "push", "--no-verify", "origin", f"{oid}:{VERSION_REF}"])
                fetch, = [args for args in args_list if "fetch" in args]
                self.assertEqual((fetch[2], fetch[-2:]), (sender, [str(clone.root), oid]))
                self.assertFalse(any("checkout" in args for args in args_list))
                self.assertTrue(all("short-lived" not in " ".join(args) for args in args_list))
                calls_with_auth = [call.args[0] for call in run_git.call_args_list
                                   if "GIT_CONFIG_VALUE_0" in call.kwargs["env"]]
                self.assertEqual(len(calls_with_auth), 2)
                self.assertEqual(calls_with_auth[0], push)
                self.assertIn("ls-remote", calls_with_auth[1])
            self.assertEqual(fixture.git(fixture.remote, "tag").splitlines(), ["v1.2.3", f"v{VERSION}"])
            clone.git("-c", "user.name=Test", "-c", "user.email=test@example.com",
                      "tag", "-f", "-a", f"v{VERSION}", "-m", "Different object")
            other = clone.git("rev-parse", VERSION_REF).strip()
            with mock.patch.object(cli.tokens, "mint", return_value="short-lived") as mint, \
                    mock.patch.object(cli.tokens, "revoke") as revoke, self.assertRaisesRegex(Stop, "git push"):
                fixture.io.release_push_tag(PILOT, VERSION, target, clone, other, mock.Mock())
            mint.assert_called_once_with(PILOT, {"contents": "write"})
            revoke.assert_called_once_with("short-lived")
            self.assertEqual(fixture.io.release_remote_tag(PILOT, VERSION), (oid, target))


class AwaitReleaseTest(unittest.TestCase):
    def setUp(self):
        self.io = TargetIO()
        self.io.remote_tag = TAG_OBJECT, COMMIT
        self.io.release_runs = [release_run()]

    def await_release(self, **options):
        return engine.await_release(self.io, PILOT, VERSION, COMMIT, **options)

    def intent(self):
        self.io.release_intent_put(PILOT, VERSION, {
            "target": COMMIT, "tagObject": TAG_OBJECT, "pushedAt": NOW, "done": False,
        })

    def test_hub_push_accepts_run_with_thirty_seconds_clock_skew(self):
        self.intent()
        self.io.release_runs = [release_run(created_at="2026-11-22T00:59:30Z")]
        self.assertTrue(self.await_release()["ready"])
        self.assertEqual(self.io.sleeps, [])

    def test_runs_without_parseable_creation_time_are_skipped_until_timeout(self):
        from orchestrator.flow import Stop

        self.intent()
        self.io.release_runs = [TargetIO.workflow_run(head_branch=f"v{VERSION}"),
                                release_run(id=12, created_at="unreadable")]
        with self.assertRaisesRegex(Stop, "30 分钟.*运行未出现.*created_at"):
            self.await_release()
        self.assertEqual(self.io.elapsed, 1800)
        self.assertIsNone(self.io.released_get(PILOT, VERSION))

    def test_uses_latest_matching_run_and_attempt_and_records_readiness(self):
        self.intent()
        self.io.release_runs += [
            release_run(id=12, run_number=2, run_attempt=9, conclusion="failure"),
            release_run(id=13, run_number=4, run_attempt=1, conclusion="failure"),
            release_run(id=13, run_number=4, run_attempt=2),
            release_run(id=14, run_number=5, head_branch="main", conclusion="failure"),
            release_run(id=15, run_number=6, head_sha=self.io.previous, conclusion="failure"),
            release_run(id=16, run_number=7, created_at="2026-11-22T00:57:59Z", conclusion="failure"),
        ]
        result = self.await_release()
        self.assertEqual(result, self.io.released_get(PILOT, VERSION))
        self.assertEqual((result["runId"], result["attempt"], result["releaseUrl"], result["ready"]),
                         (13, 2, RELEASE_URL, True))
        self.assertEqual(result["pushedAt"], NOW)
        self.assertEqual(self.io.sleeps, [])

    def test_failed_latest_run_stops_even_when_release_exists(self):
        from orchestrator.flow import Stop

        self.io.release_runs.append(release_run(run_attempt=2, conclusion="failure"))
        with self.assertRaisesRegex(Stop, "failure"):
            self.await_release()
        self.assertIsNone(self.io.released_get(PILOT, VERSION))
        self.assertEqual(self.io.sleeps, [])

    def test_no_run_and_in_progress_run_time_out_at_thirty_minutes(self):
        from orchestrator.flow import Stop

        for available, reason in (([], "未出现"), ([release_run(status="in_progress", conclusion=None)], "未完成"),
                                  ([release_run()], "未出现 Release")):
            with self.subTest(available=available, reason=reason):
                self.io.sleeps, self.io.elapsed, self.io.run_queries = [], 0, []
                self.io.release_details = None
                self.io.release_runs = available
                with self.assertRaisesRegex(Stop, "30 分钟.*" + reason):
                    self.await_release()
                self.assertEqual(self.io.elapsed, 1800)
                self.assertEqual(self.io.sleeps, [30] * 60)
                self.assertEqual([query[-1] for query in self.io.run_queries], list(range(1800, 0, -30)))
                self.assertIsNone(self.io.released_get(PILOT, VERSION))

    def test_polls_when_release_is_not_visible_yet(self):
        with mock.patch.object(self.io, "release_by_tag", side_effect=[None, self.io.release_details]):
            self.assertTrue(self.await_release()["ready"])
        self.assertEqual(self.io.sleeps, [30])

    def test_rejects_release_name_without_version_or_wrong_tag_and_wrong_remote_target(self):
        from orchestrator.flow import Stop

        for field, value, reason in (("name", "unversioned", "名称"),
                                     ("tag_name", "v8.0.0", "tag_name")):
            with self.subTest(field=field):
                with mock.patch.dict(self.io.release_details, {field: value}), self.assertRaisesRegex(Stop, reason):
                    self.await_release()
                self.assertIsNone(self.io.released_get(PILOT, VERSION))
        self.io.remote_tag = TAG_OBJECT, self.io.previous
        with self.assertRaisesRegex(Stop, "指向"):
            self.await_release()
        self.assertIsNone(self.io.released_get(PILOT, VERSION))

    def test_rechecks_remote_tag_after_successful_run_before_marking_ready(self):
        from orchestrator.flow import Stop

        with mock.patch.object(self.io, "release_remote_tag",
                               side_effect=[(TAG_OBJECT, COMMIT), (self.io.previous, COMMIT)]):
            with self.assertRaisesRegex(Stop, "对象发生变化"):
                self.await_release()
        self.assertIsNone(self.io.released_get(PILOT, VERSION))

    def test_handoff_and_remote_without_intent_ignore_run_creation_time(self):
        for handoff in (False, True):
            with self.subTest(handoff=handoff):
                self.io.releases.clear()
                if handoff:
                    self.intent()
                self.io.release_runs = [release_run(created_at="2026-11-22T00:59:59Z")]
                self.assertTrue(self.await_release(handoff=handoff)["ready"])
        self.assertEqual(self.io.sleeps, [])

    def test_local_creator_checks_only_release_and_tag_without_workflow_or_version_name(self):
        from orchestrator.flow import Stop

        self.io.release_details["name"] = "locally published"
        with mock.patch.object(self.io, "release_by_tag", return_value=None), self.assertRaisesRegex(Stop, "Release"):
            self.await_release(creator="local", handoff=True)
        self.assertIsNone(self.io.released_get(PILOT, VERSION))
        result = self.await_release(creator="local", handoff=True)
        self.assertEqual((result["runId"], result["attempt"], result["releaseUrl"], result["ready"]),
                         (None, None, RELEASE_URL, True))
        with mock.patch.object(self.io, "release_by_tag", return_value={"tag_name": f"v{VERSION}"}):
            self.assertTrue(self.await_release(creator="local", handoff=True)["ready"])
        self.assertEqual(self.io.run_queries, [])
        self.assertEqual(self.io.sleeps, [])

    def test_await_io_mints_read_only_revokes_and_uses_release_endpoints(self):
        from orchestrator import cli
        from degrade.run import NotFound

        io = cli.LocalIO("outer", None)
        with mock.patch.object(cli.tokens, "mint", return_value="release-read") as mint, \
                mock.patch.object(cli.tokens, "revoke") as revoke, self.assertRaisesRegex(ValueError, "after use"):
            with io.release_await_io(PILOT) as reader:
                self.assertEqual(reader.token, "release-read")
                with mock.patch.object(reader, "api", side_effect=[
                        [{"workflow_runs": [release_run()]}, {"workflow_runs": []}],
                        self.io.release_details, NotFound("missing"),
                ]) as api:
                    self.assertEqual(reader.release_workflow_runs(PILOT, timeout=30), [release_run()])
                    self.assertEqual(reader.release_by_tag(PILOT, VERSION, timeout=20), self.io.release_details)
                    self.assertIsNone(reader.release_by_tag(PILOT, VERSION, timeout=10))
                    self.assertEqual(api.call_args_list, [mock.call(
                        f"repos/{PILOT}/actions/workflows/release-tag.yml/runs?event=push&per_page=100", timeout=30),
                        mock.call(f"repos/{PILOT}/releases/tags/v{VERSION}", paginate=False, timeout=20),
                        mock.call(f"repos/{PILOT}/releases/tags/v{VERSION}", paginate=False, timeout=10)])
                raise ValueError("after use")
        mint.assert_called_once_with(PILOT, {"actions": "read", "contents": "read"})
        revoke.assert_called_once_with("release-read")


class LegacyReleaseTest(unittest.TestCase):
    def test_nonpilot_plugin_start_and_resume_keep_plugin_template(self):
        io = FakeIO()
        io.pipeline = model.resolve({"extends": "plugin"})
        io.command_result["output"] = "https://example.com/release\n"
        self.assertEqual(run(io)["result"], "waiting")
        start = engine.payload(io.issue["body"], engine.START)
        self.assertEqual(start["template"], "plugin")
        self.assertNotIn("target", start)
        self.assertEqual(run(io, resume=9, confirm="已重开")["result"], "waiting")
        self.assertEqual(io.records()[-1]["id"], "reload-claude")
        self.assertEqual(run(io, resume=9, confirm="已重载")["result"], "done")
        self.assertEqual(io.events[-1]["event"], "release_done")

    def test_nonpilot_site_start_and_resume_keep_rollback_and_live_verification(self):
        io = FakeIO()
        io.pipeline = model.resolve({"extends": "site"})
        io.contents[".github/autopr/takeover.yml"] = "release: auto-confirm"
        io.command_result["output"] = "https://example.com/preview\n"
        self.assertEqual(run(io)["result"], "waiting")
        self.assertEqual(io.records()[-1]["id"], "promote")
        io.contents[".github/autopr/takeover.yml"] = "release: auto"
        result = run(io, resume=9, confirm="同意上线")
        self.assertEqual(result["result"], "done", result)
        self.assertEqual(io.records()[-1]["id"], "verify-live")

    def test_pilot_can_resume_a_preexisting_issue_without_target(self):
        io = FakeIO()
        io.pipeline = model.resolve({"extends": "plugin"})
        io.command_result["output"] = "https://example.com/release\n"
        self.assertEqual(run(io)["result"], "waiting")
        io.repo = PILOT
        self.assertEqual(run(io, resume=9, confirm="已重开")["result"], "waiting")
        start = engine.payload(io.issue["body"], engine.START)
        self.assertNotIn("target", start)
        self.assertEqual(io.records()[-1]["id"], "reload-claude")
        self.assertEqual(io.ran[-1][2], REPO)


class ReleaseLockTest(unittest.TestCase):
    def setUp(self):
        self.policy = dict(limits.load_limits(), schema=limits.V2_SCHEMA,
                           release_repos=[PILOT], authorized_cap="auto-confirm")
        patch = mock.patch.object(engine, "load_limits", return_value=self.policy)
        patch.start()
        self.addCleanup(patch.stop)
        self.io = TargetIO()
        self.state = self.io.release_state()

    def test_simultaneous_claims_share_a_lock_and_allow_only_one_publisher(self):
        start = Barrier(2)
        entered, proceed = Event(), Event()
        other = TargetIO()
        other.state_dir = self.io.state_dir

        def compete(io, spelling):
            @contextlib.contextmanager
            def checkout(*args):
                entered.set()
                if not proceed.wait(10):
                    raise AssertionError("the other contender must return before the long step ends")
                with TargetIO.release_checkout(io, *args) as work:
                    yield work

            io.release_checkout = checkout
            start.wait(timeout=5)
            return engine.run(io, spelling, target=COMMIT)

        with ThreadPoolExecutor(max_workers=2) as pool:
            both = [pool.submit(compete, io, spelling) for io, spelling in ((self.io, PILOT), (other, PILOT.upper()))]
            try:
                self.assertTrue(entered.wait(5))
                finished, running = wait(both, timeout=5, return_when=FIRST_COMPLETED)
                contender, = finished
                owner, = running
                result = contender.result()
                self.assertEqual(result["result"], "stopped", result)
                self.assertIn("正在", result["reason"])
            finally:
                proceed.set()
            self.assertEqual(owner.result(timeout=15)["issue"], 9)
        self.assertEqual(sum(io.issue is not None for io in (self.io, other)), 1)
        self.assertEqual(self.state.get_release(PILOT.upper())["target"], COMMIT)
        lock_files = list(Path(self.io.state_dir).glob("release-*.lock"))
        self.assertEqual([p.name for p in lock_files], ["release-haigeerlab%2Fautopilot-sandbox.lock"])

    def test_dead_running_claim_allows_only_original_target_to_resume(self):
        child = subprocess.Popen([sys.executable, "-B", "-c", "pass"])
        self.assertEqual(child.wait(timeout=5), 0)
        self.state.set_release(PILOT, state="running", target=COMMIT, pid=child.pid, candidates=[self.io.commit])
        blocked = engine.run(self.io, PILOT, target=self.io.commit)
        self.assertEqual(blocked["result"], "stopped", blocked)
        self.assertIsNone(self.io.issue)
        resumed = engine.run(self.io, PILOT, target=COMMIT)
        self.assertEqual(resumed["issue"], 9, resumed)
        self.assertEqual(self.state.get_release(PILOT)["candidates"], [self.io.commit])

    def test_new_target_never_replaces_waiting_paused_or_finishing(self):
        for phase in ("waiting-human", "paused", "finishing"):
            with self.subTest(phase=phase):
                self.state.set_release(PILOT, state=phase, target=COMMIT, issue=9, candidates=[self.io.commit])
                before = self.state.get_release(PILOT)
                result = engine.run(self.io, PILOT.upper(), target=self.io.commit)
                self.assertEqual(result["result"], "stopped", result)
                self.assertEqual(self.state.get_release(PILOT), before)
                self.assertEqual(self.io.ran, [])
                self.assertEqual(self.io.writes(), [])

    def test_old_entry_rejects_active_release_from_an_old_case_key(self):
        start = {"version": VERSION, "commit": COMMIT, "template": "plugin", "level": "prepare",
                 "pipeline_sha256": "b" * 64, "steps": ["impact"]}
        self.io.issue = authored(block(engine.START, start), number=9, state="open")
        self.state.path.write_text(json.dumps({
            "releases": {self.io.full_name: {"state": "waiting-human", "target": COMMIT, "issue": 12}},
        }), encoding="utf-8")
        for options in ({"version": VERSION}, {"resume": 9}):
            with self.subTest(options=options):
                result = engine.run(self.io, PILOT.upper(), **options)
                self.assertEqual(result["result"], "stopped", result)
                self.assertIn("进行中", result["reason"])
                self.assertEqual(self.io.writes(), [])
                self.assertEqual(self.io.clones, [])

    def test_live_legacy_invocation_prevents_a_new_claim_without_holding_the_file_lock(self):
        legacy = FakeIO()
        legacy.repo, legacy.state_dir = PILOT, self.io.state_dir
        self.policy["release_repos"] = [REPO]
        executing, proceed = Event(), Event()
        run_release = FakeWork.run_release

        def legacy_step(work, *args, **kwargs):
            executing.set()
            if not proceed.wait(10):
                raise AssertionError("the new entry must return while the old command runs")
            return run_release(work, *args, **kwargs)

        with mock.patch.object(FakeWork, "run_release", new=legacy_step), ThreadPoolExecutor(max_workers=2) as pool:
            old = pool.submit(run, legacy)
            try:
                self.assertTrue(executing.wait(5))
                self.policy["release_repos"] = [PILOT]
                new = pool.submit(engine.run, self.io, PILOT, target=COMMIT)
                result = new.result(timeout=5)
                self.assertEqual(result["result"], "stopped", result)
                self.assertIn("旧入口", result["reason"])
                self.assertIsNone(self.io.issue)
            finally:
                proceed.set()
            self.assertEqual(old.result(timeout=10)["result"], "done")
        self.assertIsNone(self.state.get_repo(PILOT)["legacyReleasePid"])

    def test_lost_claim_stops_before_starting_the_next_step(self):
        original = TargetWork.run_release

        def take_over(work, command, *args, **kwargs):
            result = original(work, command, *args, **kwargs)
            self.state.set_release(PILOT, pid=os.getpid() + 1, target=self.io.commit)
            return result

        with mock.patch.object(TargetWork, "run_release", new=take_over):
            result = engine.run(self.io, PILOT, target=COMMIT)
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("认领", result["reason"])
        self.assertEqual([r[0] for r in self.io.ran], [self.io.pipeline["steps"][0]["run"]])
        self.assertEqual(self.state.get_release(PILOT)["target"], self.io.commit)

    def test_resume_observes_completion_between_entry_check_and_claim(self):
        self.state.set_release(PILOT, state="finishing", target=COMMIT, issue=9, version=VERSION, route="auto")
        read_release = self.state.get_release

        def read_before_completion(repo):
            record = read_release(repo)
            if record["state"] == "finishing":
                self.state.set_release(repo, state="done")
            return record

        with mock.patch.object(self.io, "release_state", return_value=self.state), \
                mock.patch.object(self.state, "get_release", side_effect=read_before_completion), \
                mock.patch.object(self.io, "release_issue", side_effect=AssertionError("issue has already closed")):
            result = engine.run(self.io, PILOT, resume=9)
        self.assertEqual(result["result"], "done", result)
        self.assertEqual(self.state.get_release(PILOT)["state"], "done")
        self.assertEqual(self.io.writes(), [])


class _InterruptedRelease(BaseException):
    """Abort at a durable boundary as if the worker had exited."""


class RecoveryIO(TargetIO):
    def __init__(self):
        super().__init__()
        self.valid_tag = True
        self.release_runs = [release_run()]
        self.pipeline["steps"] = [s for s in self.pipeline["steps"]
                                  if s["id"] not in ("restart-codex", "reload-claude", "reload-agy")]
        self.pipeline["steps"].append(step("after-record", at="after-release", run="after-record"))
        self.commands = {s["id"]: s["run"] for s in self.pipeline["steps"]}

    def release_history(self, repo):
        return self.release_state().release_history(repo)

    def release_intent_get(self, repo, version, target, tag_object):
        return self.release_state().release_intent_get(repo, version, target, tag_object)

    def release_intent_put(self, repo, version, record):
        self.release_state().release_intent_put(repo, version, record)

    def released_get(self, repo, version):
        return self.release_state().released_get(repo, version)

    def released_put(self, repo, version, record):
        return self.release_state().released_put(repo, version, record)

    def reply(self, body, **changes):
        comment = dict({"id": len(self.comments) + 1, "user": self.owner, "body": body}, **changes)
        self.comments.append(comment)
        return comment["id"]


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        policy = dict(limits.load_limits(), schema=limits.V2_SCHEMA,
                      release_repos=[PILOT], authorized_cap="auto-confirm")
        patch = mock.patch.object(engine, "load_limits", return_value=policy)
        patch.start()
        self.addCleanup(patch.stop)
        self.io = RecoveryIO()

    def start(self):
        return engine.run(self.io, PILOT, target=COMMIT)

    def resume(self, **options):
        return engine.run(self.io, PILOT, resume=9, **options)

    def current(self):
        return self.io.release_state().get_release(PILOT)

    def attempts(self, step_id):
        return sum(r[0] == self.io.commands[step_id] for r in self.io.ran)

    @contextlib.contextmanager
    def interrupt_step(self, step_id):
        original = TargetWork.run_release

        def run_step(work, command, *args, **kwargs):
            result = original(work, command, *args, **kwargs)
            if command == self.io.commands[step_id]:
                raise _InterruptedRelease(step_id)
            return result

        with mock.patch.object(TargetWork, "run_release", new=run_step), self.assertRaises(_InterruptedRelease):
            yield

    def test_failed_and_timed_out_steps_pause_with_issue_evidence(self):
        for failed, exit_code in (("full-test", 7), ("prepare", 124), ("install-local", 7),
                                  ("verify-install", 7), ("record", 7), ("after-record", 7)):
            with self.subTest(step=failed):
                self.io = RecoveryIO()
                original = TargetWork.run_release

                def run_step(work, command, *args, **kwargs):
                    result = original(work, command, *args, **kwargs)
                    return dict(result, exit=exit_code) if command == self.io.commands[failed] else result

                with mock.patch.object(TargetWork, "run_release", new=run_step):
                    outcome = self.start()
                self.assertEqual(outcome["result"], "stopped", outcome)
                self.assertIn(f"退出码 {exit_code}", outcome["reason"])
                record = self.current()
                self.assertEqual((record["state"], record["step"], record["issue"]), ("paused", failed, 9))
                self.assertEqual((record["pause"]["reason"], record["pause"]["step"]), (outcome["reason"], failed))
                self.assertEqual(self.io.records()[-1]["status"], "stopped")
                self.assertIn(outcome["reason"], self.io.comments[-1]["body"])
                self.assertEqual(self.io.issue["state"], "open")
                self.assertEqual(self.resume()["result"], "done")
                self.assertEqual(self.attempts(failed), 2)

    def test_release_workflow_timeout_pauses_await_release(self):
        self.io.release_runs = []
        result = self.start()
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("30 分钟", result["reason"])
        self.assertEqual((self.current()["state"], self.current()["step"]), ("paused", "await-release"))
        self.assertIn(result["reason"], self.io.comments[-1]["body"])
        self.assertEqual(self.attempts("install-local"), 0)

    def test_interrupted_local_steps_only_resume_from_that_step_or_the_next(self):
        next_steps = {"install-local": "verify-install", "verify-install": "record", "record": "after-record"}
        for interrupted, after in next_steps.items():
            for restart in (interrupted, after):
                with self.subTest(interrupted=interrupted, restart=restart):
                    self.io = RecoveryIO()
                    with self.interrupt_step(interrupted):
                        self.start()
                    pause = self.resume()
                    self.assertEqual(pause["result"], "stopped", pause)
                    self.assertEqual((self.current()["state"], self.current()["step"]), ("paused", interrupted))
                    self.assertTrue(self.current()["pause"]["interrupted"])
                    self.assertIn(interrupted, self.io.comments[-1]["body"])
                    self.assertIn("await-release", self.io.comments[-1]["body"])
                    self.assertEqual(self.attempts(interrupted), 1)
                    self.assertEqual(self.attempts(after), 0)
                    self.io.reply("继续发版 1")
                    self.io.reply("继续发版 1 从 full-test")
                    if interrupted != "record":
                        self.io.reply("继续发版 1 从 after-record")
                    self.io.reply(f"继续发版 2 从 {restart}")
                    self.io.reply(f"继续发版 1 从 {restart}", user={"type": "User", "id": 999})
                    self.io.edits[self.io.reply(f"继续发版 1 从 {restart}")] = NOW
                    self.assertEqual(self.resume()["result"], "stopped")
                    self.assertEqual(self.attempts(interrupted), 1)
                    self.assertEqual(sum("中断" in c["body"] for c in self.io.comments), 1)

                    words = f"已检查本机状态。\n\n继续发版 1 从 {restart}"
                    self.io.reply(f"继续发版 1 从 {after if restart == interrupted else interrupted}")
                    self.io.reply(words)
                    self.io.reply("继续发版 1 从 prepare")
                    result = self.resume()
                    self.assertEqual(result["result"], "done", result)
                    self.assertEqual(self.attempts(interrupted), 2 if restart == interrupted else 1)
                    self.assertEqual(self.attempts(after), 1)
                    completed = [r for r in self.io.records() if r["id"] == interrupted and r["status"] == "done"]
                    self.assertEqual([r["confirmed_words"] for r in completed], [words])
                    record_key = f"release_record:{PILOT}:{VERSION}"
                    self.assertEqual([e["key"] for e in self.io.events if e["event"] == "release_record"], [record_key])

    def test_resume_directive_cannot_authorize_a_second_interrupted_attempt(self):
        with self.interrupt_step("install-local"):
            self.start()
        self.assertEqual(self.resume()["result"], "stopped")
        self.io.reply("继续发版 1 从 install-local")
        with self.interrupt_step("install-local"):
            self.resume()
        self.assertEqual(self.resume()["result"], "stopped")
        self.assertEqual(self.attempts("install-local"), 2)
        self.io.reply("继续发版 1 从 verify-install")
        self.assertEqual(self.resume()["result"], "done")
        self.assertEqual(self.attempts("install-local"), 2)

    def test_recovers_an_issue_created_before_its_number_was_committed(self):
        for entry in (self.start, self.resume):
            with self.subTest(entry=entry.__name__):
                self.io = RecoveryIO()
                api = self.io.api

                def interrupt_after_create(path, method="GET", body=None):
                    result = api(path, method, body)
                    if method == "POST" and path.endswith("/issues"):
                        raise _InterruptedRelease("opened issue")
                    return result

                with mock.patch.object(self.io, "api", side_effect=interrupt_after_create), \
                        self.assertRaises(_InterruptedRelease):
                    self.start()
                key = f"{PILOT}:release:{COMMIT}:{VERSION}:issue:open"
                state = self.io.release_state()
                self.assertEqual(self.current()["state"], "running")
                self.assertIsNone(self.current()["issue"])
                self.assertFalse(state.get_release_intent(key)["done"])
                self.assertEqual(entry()["result"], "done")
                self.assertTrue(state.get_release_intent(key)["done"])
                self.assertEqual(sum(m == "POST" and p.endswith("/issues") for m, p, _ in self.io.calls), 1)

    def test_manual_ai_step_can_wait_for_a_fresh_confirmation_after_a_known_failure(self):
        install = next(s for s in self.io.pipeline["steps"] if s["id"] == "install-local")
        install["auto_when"] = None
        self.assertEqual(self.start()["result"], "waiting")
        self.assertEqual(self.current()["step"], "install-local")
        self.io.command_result["exit"] = 7
        self.assertEqual(self.resume(confirm="执行安装")["result"], "stopped")
        self.assertEqual(self.current()["state"], "paused")
        self.io.command_result["exit"] = 0
        self.assertEqual(self.resume()["result"], "waiting")
        self.assertEqual(self.io.records()[-1]["status"], "waiting")
        self.assertEqual(self.resume(confirm="重试安装")["result"], "done")
        self.assertEqual(self.attempts("install-local"), 2)
        record = next(r for r in self.io.records() if r["id"] == "install-local" and r["status"] == "done")
        self.assertEqual(record["confirmed_words"], "重试安装")

    def test_local_step_with_durable_result_is_not_repeated_if_its_comment_is_lost(self):
        api = self.io.api

        def interrupt_before_comment(path, method="GET", body=None):
            record = engine.payload((body or {}).get("body", ""), engine.STEP)
            if method == "POST" and record and record.get("id") == "verify-install":
                raise _InterruptedRelease("verify comment")
            return api(path, method, body)

        with mock.patch.object(self.io, "api", side_effect=interrupt_before_comment), self.assertRaises(_InterruptedRelease):
            self.start()
        self.assertEqual(self.attempts("verify-install"), 1)
        self.assertEqual(self.resume()["result"], "done")
        self.assertEqual(self.attempts("verify-install"), 1)

    def test_finishing_reconciles_last_sha_before_doing_the_remaining_effects(self):
        set_repo = WatchState.set_repo

        def interrupt_after_baseline(state, repo, **fields):
            set_repo(state, repo, **fields)
            if "lastReleasedSha" in fields:
                raise _InterruptedRelease("lastReleasedSha")

        with mock.patch.object(WatchState, "set_repo", new=interrupt_after_baseline), self.assertRaises(_InterruptedRelease):
            self.start()
        self.assertEqual(self.current()["state"], "finishing")
        self.assertEqual(self.io.release_history(PILOT)[0], COMMIT)
        self.assertIsNot(self.io.released_get(PILOT, VERSION).get("completed"), True)
        # The start report is covered by ReportTest; the remaining events are the finishing journal.
        self.assertEqual(self.io.events.pop(0)["event"], "release_plan")
        self.assertEqual([e["event"] for e in self.io.events], ["release_record"])
        self.assertEqual(self.io.issue["state"], "open")

        with mock.patch.object(WatchState, "set_repo", new=interrupt_after_baseline), \
                mock.patch.object(self.io, "release_issue", side_effect=AssertionError("no start block")), \
                mock.patch.object(self.io, "release_checkout", side_effect=AssertionError("no checkout")):
            self.assertEqual(self.resume()["result"], "done")
        self.assertEqual(self.current()["state"], "done")
        self.assertTrue(self.io.released_get(PILOT, VERSION)["completed"])
        self.assertEqual([e["event"] for e in self.io.events], ["release_record", "release_done"])
        self.assertEqual(self.io.issue["state"], "closed")
        self.assertEqual(self.attempts("record"), 1)

    def test_finishing_after_ledger_summary_or_close_interruption_is_idempotent(self):
        for interrupted in ("ledger", "summary", "close"):
            with self.subTest(interrupted=interrupted):
                self.io = RecoveryIO()
                api, ledger = self.io.api, self.io.ledger

                def interrupt_after_api(path, method="GET", body=None):
                    result = api(path, method, body)
                    if (interrupted == "summary" and method == "POST"
                            and (body or {}).get("body", "").startswith("发布全部完成")):
                        raise _InterruptedRelease("summary")
                    if interrupted == "close" and method == "PATCH":
                        raise _InterruptedRelease("closed issue")
                    return result

                def interrupt_after_ledger(event):
                    ledger(event)
                    if interrupted == "ledger" and event["event"] == "release_done":
                        raise _InterruptedRelease("ledger")

                with mock.patch.object(self.io, "api", side_effect=interrupt_after_api), \
                        mock.patch.object(self.io, "ledger", side_effect=interrupt_after_ledger), \
                        self.assertRaises(_InterruptedRelease):
                    self.start()
                self.assertEqual(self.current()["state"], "finishing")
                self.assertEqual(self.io.issue["state"], "closed" if interrupted == "close" else "open")
                self.io.issue["body"] = "已经编辑：起始块不可用"

                def only_unfinished_calls(path, method="GET", body=None):
                    if interrupted == "close" and "/comments" in path:
                        raise AssertionError("summary was already committed")
                    return api(path, method, body)

                with mock.patch.object(self.io, "release_issue", side_effect=AssertionError("no start block")), \
                        mock.patch.object(self.io, "api", side_effect=only_unfinished_calls):
                    self.assertEqual(self.resume()["result"], "done")
                    self.assertEqual(self.resume()["result"], "done")
                self.assertEqual(sum(e["event"] == "release_done" for e in self.io.events), 1)
                self.assertEqual(sum(c["body"].startswith("发布全部完成") for c in self.io.comments), 1)
                self.assertEqual(sum(m == "PATCH" for m, _, _ in self.io.calls), 1)
                self.assertEqual(self.current()["state"], "done")


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.io = RecoveryIO()
        self.io.tags.append((f"v{VERSION}", COMMIT))
        self.io.remote_tag = TAG_OBJECT, COMMIT
        self.policy = dict(limits.load_limits(), schema=limits.V2_SCHEMA,
                           release_repos=[PILOT], authorized_cap="auto-confirm")
        policy = mock.patch.object(engine, "load_limits", return_value=self.policy)
        policy.start()
        self.addCleanup(policy.stop)

    def handoff(self, **options):
        return engine.run(self.io, PILOT, tag=f"v{VERSION}", **options)

    def resume(self, **options):
        return engine.run(self.io, PILOT, resume=9, **options)

    def checklist(self):
        return self.io.blocks(engine.CHECKLIST)[-1][1]

    def test_mismatched_handoff_version_keeps_pause_and_target_cannot_resume_it(self):
        self.assertEqual(self.handoff()["result"], "waiting")
        state = self.io.release_state()
        pause = {"step": "await-release", "reason": "临时失败", "at": NOW}
        state.set_release(PILOT, state="paused", issue=None, step=pause["step"], since=NOW, pause=pause)
        before = state.get_release(PILOT)

        rejected = engine.run(self.io, PILOT, target=COMMIT, version="8.0.0")
        self.assertIn("与交接版本", rejected["reason"])
        self.assertEqual(state.get_release(PILOT), before)

        self.io.approve()
        rejected = engine.run(self.io, PILOT, target=COMMIT)
        self.assertIn("进行中的发版", rejected["reason"])
        self.assertEqual(state.get_release(PILOT), before)
        self.assertEqual(self.io.ran, [])

    def test_mismatched_handoff_tag_keeps_waiting_state(self):
        self.assertEqual(self.handoff()["result"], "waiting")
        state = self.io.release_state()
        state.set_release(PILOT, issue=None)
        before = state.get_release(PILOT)
        self.io.tags.append(("v8.0.0", COMMIT))
        rejected = engine.run(self.io, PILOT, tag="v8.0.0")
        self.assertIn("进行中的发版", rejected["reason"])
        self.assertEqual(state.get_release(PILOT), before)

    def test_handoff_waits_for_owner_then_starts_at_await_release(self):
        self.io.modules[0]["takeover"] = {"release": "human"}
        waiting = self.handoff()
        self.assertEqual((waiting["result"], waiting["route"], waiting["version"], waiting["target"]),
                         ("waiting", "human", VERSION, COMMIT), waiting)
        self.assertEqual(waiting["previous"]["tag"], "v1.2.3")
        checklist = self.checklist()
        self.assertEqual([s["id"] for s in checklist["steps"]],
                         ["await-release", "install-local", "verify-install", "record", "after-record"])
        self.assertFalse(any(s["needsUser"] for s in checklist["steps"]))
        self.assertIn("确认发版 " + checklist["fingerprint"][:8], self.io.comments[0]["body"])
        self.io.approve(user={"id": 99, "type": "User"})
        edited = self.io.approve()
        self.io.edits[edited] = NOW
        self.assertEqual(self.resume()["result"], "waiting")
        self.assertFalse(self.resume(confirm="同意发版")["allow_confirm"])
        self.assertEqual((self.io.run_queries, self.io.ran, self.io.tag_clones, self.io.tag_pushes), ([], [], [], []))

        approved = self.io.approve()
        result = self.resume()
        self.assertEqual((result["result"], result["route"], result["level"]), ("done", "human", "auto-confirm"), result)
        self.assertEqual(self.io.records()[0]["id"], "await-release")
        self.assertEqual(self.io.blocks(engine.CONFIRMED)[0][1]["commentId"], approved)
        self.assertEqual([command for command, *_ in self.io.ran],
                         [self.io.commands[s] for s in ("install-local", "verify-install", "record", "after-record")])
        released = self.io.released_get(PILOT, VERSION)
        self.assertEqual((released["tagObject"], released["pushedBy"], released["runId"], released["issue"],
                          released["ready"], released["completed"]), (TAG_OBJECT, None, 11, 9, True, True))
        self.assertEqual(self.io.release_history(PILOT)[0], COMMIT)
        self.assertEqual(self.io.issue["state"], "closed")
        self.assertEqual((self.io.tag_clones, self.io.tag_pushes), ([], []))

    def test_missing_install_verify_and_record_entries_require_manual_completion(self):
        self.io.contents[".github/autopr/interface.yml"] = "entries: {}"
        self.assertEqual(self.handoff()["result"], "waiting")
        self.assertEqual({s["id"] for s in self.checklist()["steps"] if s["needsUser"]},
                         {"install-local", "verify-install", "record"})
        self.io.approve()
        self.assertEqual(self.resume()["result"], "waiting")
        self.assertEqual(self.io.records()[-1]["id"], "install-local")
        self.io.reply("继续发版 1", user={"id": 99, "type": "User"})
        self.assertEqual(self.resume()["result"], "waiting")
        self.assertEqual(self.io.records()[-1]["id"], "install-local")
        words = "已安装。\n\n继续发版 1 从 install-local"
        self.io.reply(words)
        self.assertEqual(self.resume()["result"], "waiting")
        self.assertEqual(self.io.records()[-2]["confirmed_words"], words)
        self.assertEqual(self.io.records()[-1]["id"], "verify-install")
        self.assertEqual(self.resume(confirm="已验证")["result"], "waiting")
        self.assertEqual(self.io.records()[-1]["id"], "record")
        self.assertEqual(self.resume(confirm="记录已保存")["result"], "done")
        self.assertEqual([command for command, *_ in self.io.ran], ["after-record"])
        self.assertEqual(sum(e["event"] == "release_record" for e in self.io.events), 1)

    def test_local_creator_checks_release_identity_without_workflow(self):
        self.policy["release_creator"] = {PILOT.upper(): "local"}
        del self.io.contents[".github/workflows/release-tag.yml"]
        self.io.release_runs = []
        self.io.release_details = {"tag_name": "v9.0.0", "html_url": RELEASE_URL}
        self.assertEqual(self.handoff()["result"], "waiting")
        self.io.approve()
        stopped = self.resume()
        self.assertIn("tag_name", stopped["reason"])
        self.assertEqual((self.io.run_queries, self.io.ran), ([], []))
        self.io.release_details["tag_name"] = f"v{VERSION}"
        self.assertEqual(self.resume()["result"], "done")
        released = self.io.released_get(PILOT, VERSION)
        self.assertEqual((released["pushedBy"], released["runId"], released["ready"]), (None, None, True))
        self.assertEqual((self.io.run_queries, self.io.tag_pushes), ([], []))

    def test_missing_off_main_or_unqualified_tag_stops_before_issue(self):
        for case, reason in (("missing", "找不到远端"), ("off-main", "不在默认分支"), ("ci", "未成功")):
            with self.subTest(case=case):
                self.io = RecoveryIO()
                if case != "missing":
                    self.io.tags.append((f"v{VERSION}", COMMIT))
                    self.io.remote_tag = TAG_OBJECT, COMMIT
                if case == "off-main":
                    self.io.ancestors.remove((COMMIT, self.io.commit))
                if case == "ci":
                    self.io.push_runs = [self.io.workflow_run(conclusion="failure")]
                result = self.handoff()
                self.assertIn(reason, result["reason"])
                self.assertEqual((self.io.writes(), self.io.ran), ([], []))

    def test_first_and_recorded_baselines_accept_the_tag_version(self):
        for recorded in (False, True):
            with self.subTest(recorded=recorded):
                self.io = RecoveryIO()
                self.io.tags = [("v8.0.0", COMMIT)]
                self.io.remote_tag = TAG_OBJECT, COMMIT
                if recorded:
                    self.io.release_state().set_repo(PILOT, lastReleasedSha=self.io.previous)
                result = engine.run(self.io, PILOT, tag="v8.0.0")
                expected = self.io.previous if recorded else None
                self.assertEqual((result["result"], result["version"], result["previous"]["sha"]),
                                 ("waiting", "8.0.0", expected), result)
                self.assertEqual(self.io.ranges, [(expected, COMMIT)])
                self.assertEqual(self.io.ran, [])

    def test_tag_object_change_after_checklist_stops_before_installation(self):
        self.assertEqual(self.handoff()["result"], "waiting")
        pending = self.io.released_get(PILOT, VERSION)
        self.assertEqual((pending["tagObject"], pending["pushedBy"], pending["ready"]), (TAG_OBJECT, None, False))
        self.io.approve()
        self.io.remote_tag = "0" * 40, COMMIT
        result = self.resume()
        self.assertIn("tag", result["reason"])
        self.assertEqual(result["result"], "stopped", result)
        self.assertEqual(self.io.ran, [])
        self.assertEqual(self.io.released_get(PILOT, VERSION), pending)

    def test_handoff_respects_cap_but_always_checks_release_after_owner_approval(self):
        self.policy["repo_caps"] = {PILOT: "prepare"}
        self.assertEqual(self.handoff()["result"], "waiting")
        self.io.approve()
        result = self.resume()
        self.assertEqual((result["result"], result["level"], result["allow_confirm"]),
                         ("waiting", "prepare", True), result)
        self.assertEqual([(r["id"], r["status"]) for r in self.io.records()],
                         [("await-release", "done"), ("install-local", "waiting")])
        self.assertEqual(self.io.ran, [])


class ReportTest(unittest.TestCase):
    def setUp(self):
        self.io = RecoveryIO()
        self.state = self.io.release_state()
        policy = dict(limits.load_limits(), schema=limits.V2_SCHEMA,
                      release_repos=[PILOT], authorized_cap="auto-confirm")
        patch = mock.patch.object(engine, "load_limits", return_value=policy)
        patch.start()
        self.addCleanup(patch.stop)

    def start(self):
        with mock.patch("orchestrator.watch.local_notice", side_effect=AssertionError("only watch delivers")):
            return engine.run(self.io, PILOT, target=COMMIT)

    def test_auto_plan_is_logged_and_notified_before_running_steps(self):
        self.io.modules.append(dict(self.io.modules[0], id="two"))
        second = dict(self.io.pr, number=13)
        third = dict(self.io.pr, number=14)
        second_comment = authored('<!-- autopilot-evidence:v2 ' + json.dumps({
            "head_sha": second["head"]["sha"], "module": "two", "verification": {"verdict": "pass"}}) + ' -->', id=1)
        api = self.io.api

        def scoped_prs(path, method="GET", body=None):
            if "/commits/" in path and path.endswith("/pulls?per_page=100"):
                return [self.io.pr, second, third]
            if path.endswith(("/issues/13/comments?per_page=100", "/issues/14/comments?per_page=100")):
                return [second_comment]
            if path.endswith(("/pulls/13/files?per_page=100", "/pulls/14/files?per_page=100")):
                return [{"filename": "src/file.py"}]
            return api(path, method, body)

        self.state.set_pr(PILOT.upper(), 12, notify="release-author")
        self.state.set_pr(PILOT, 13, notify="release-author")
        self.state.set_pr(PILOT, 14, notify="another-author")
        self.state.set_pr(PILOT, 15, notify="out-of-scope")
        self.state.record_repair(PILOT, 12, "check", "1" * 40)
        self.state.record_repair(PILOT.upper(), 12, "verify", "1" * 40)
        self.state.record_repair(PILOT, 12, "check", "2" * 40)
        original = TargetWork.run_release

        def observe_first_step(work, command, *args, **kwargs):
            if not self.io.ran:
                event, = self.io.events
                self.assertEqual((event["event"], event["summary"], event["repo"], event["target"], event["version"],
                                  event["route"], event["issue"]), ("release_plan", "将要做什么", PILOT, COMMIT, VERSION, "auto", 9))
                checklist = self.io.blocks(engine.CHECKLIST)[0][1]
                self.assertEqual(event["steps"], [{"id": s["id"], "needsUser": s["needsUser"]} for s in checklist["steps"]])
                self.assertEqual(event["repairs"], {"12": 2, "13": 0, "14": 0})
                self.assertEqual([(m["id"], m["releasePreauth"], m["scopeBase"], m["risk"], m["reasons"])
                                  for m in event["modules"]], [(name, True, self.io.previous, "T2", []) for name in ("one", "two")])
                notices = self.state.pending_notifications()
                self.assertCountEqual([notice["target"] for notice in notices], ["release-author", "another-author"])
                for notice in notices:
                    self.assertIn("将要做什么", notice["body"])
                    self.assertIn(self.io.issue["html_url"], notice["body"])
            return original(work, command, *args, **kwargs)

        with mock.patch.object(self.io, "api", side_effect=scoped_prs), \
                mock.patch.object(TargetWork, "run_release", new=observe_first_step):
            self.assertEqual(self.start()["result"], "done")

    def test_without_session_only_user_is_notified_and_plan_records_invalidation(self):
        self.io.risk = "T4"
        self.io.modules[0]["takeover"]["releasePreauth"] = False
        self.io.pr["title"] = "feat!: 修改接口"
        result = self.start()
        self.assertEqual((result["route"], result["result"]), ("confirm", "waiting"), result)
        notice, = self.state.pending_notifications()
        self.assertEqual(notice["target"], "user")
        event, = self.io.events
        module, = event["modules"]
        self.assertIs(module["releasePreauth"], False)
        self.assertIn("T4", " ".join(module["reasons"]))
        self.assertIn("缺少有效提前授权", " ".join(module["reasons"]))
        self.assertIn("升主版本", " ".join(module["reasons"]))
        self.assertEqual(engine.run(self.io, PILOT, resume=9)["result"], "waiting")
        self.assertEqual(self.io.events, [event])
        self.assertEqual(self.state.pending_notifications(), [notice])

    def test_paused_verify_install_notifies_with_release_evidence_and_never_retracts(self):
        self.state.set_pr(PILOT, 12, notify="release-author")
        original = TargetWork.run_release

        def fail_verify(work, command, *args, **kwargs):
            result = original(work, command, *args, **kwargs)
            return dict(result, exit=1) if command == self.io.commands["verify-install"] else result

        with mock.patch.object(TargetWork, "run_release", new=fail_verify):
            result = self.start()
        self.assertEqual(result["result"], "stopped", result)
        self.assertEqual(self.state.get_release(PILOT)["state"], "paused")
        notices = [item for item in self.state.pending_notifications() if "暂停" in item["body"]]
        self.assertCountEqual([item["target"] for item in notices], ["user", "release-author"])
        for notice in notices:
            for evidence in ("verify-install", "退出码 1", f"v{VERSION}", RELEASE_URL, "运行 11",
                             self.io.issue["html_url"]):
                self.assertIn(evidence, notice["body"])
        self.assertIn("verify-install", self.io.comments[-1]["body"])
        self.assertEqual([method for method, _, _ in self.io.writes() if method == "DELETE"], [])
        self.assertEqual(len(self.io.tag_pushes), 1)
        self.assertEqual(self.io.remote_tag, (TAG_OBJECT, COMMIT))
        self.assertTrue(self.io.released_get(PILOT, VERSION)["ready"])
        self.assertEqual(self.io.issue["state"], "open")

    def test_restart_codex_wait_is_queued_for_user(self):
        self.state.set_pr(PILOT, 12, notify="release-author")
        self.io.pipeline = model.resolve({"extends": "plugin-auto"})
        result = self.start()
        self.assertEqual((result["result"], self.state.get_release(PILOT)["step"]), ("waiting", "restart-codex"))
        notice, = [item for item in self.state.pending_notifications() if item["target"] == "user"]
        self.assertIn("restart-codex", notice["body"])
        self.assertIn("ChatGPT／Codex", notice["body"])
        self.assertEqual(engine.run(self.io, PILOT, resume=9)["result"], "waiting")
        self.assertEqual([item for item in self.state.pending_notifications() if item["target"] == "user"], [notice])

    def test_resume_after_interruption_between_report_and_queue_reuses_report_and_recipient(self):
        self.state.set_pr(PILOT, 12, notify="original-author")
        with mock.patch.object(WatchState, "enqueue_notification", side_effect=_InterruptedRelease), \
                self.assertRaises(_InterruptedRelease):
            self.start()
        report, = self.io.events
        self.assertEqual(report["event"], "release_plan")
        self.assertEqual(self.io.ran, [])
        self.assertEqual(self.state.pending_notifications(), [])
        self.state.set_pr(PILOT, 12, notify="new-author")
        self.assertEqual(engine.run(self.io, PILOT, resume=9)["result"], "done")
        self.assertEqual([event for event in self.io.events if event["event"] == "release_plan"], [report])
        notice, = self.state.pending_notifications()
        self.assertEqual(notice["target"], "original-author")

    def test_guard_step_timeout_and_interrupted_installation_all_queue_a_pause(self):
        original = TargetWork.run_release
        for cause, step_id, text in (("guard", "full-test", "发版守卫"), ("timeout", "full-test", "退出码 124"),
                                     ("interruption", "install-local", "中断")):
            with self.subTest(cause=cause):
                self.io = RecoveryIO()
                self.state = self.io.release_state()
                self.state.set_pr(PILOT, 12, notify="release-author")

                def stop_step(work, command, *args, **kwargs):
                    if cause == "guard" and command == self.io.commands["impact"]:
                        self.state.set_frozen(True)
                    if command == self.io.commands[step_id]:
                        if cause == "timeout":
                            return {"exit": 124, "output": "timeout"}
                        if cause == "interruption":
                            raise _InterruptedRelease(step_id)
                    return original(work, command, *args, **kwargs)

                with mock.patch.object(TargetWork, "run_release", new=stop_step):
                    if cause == "interruption":
                        with self.assertRaises(_InterruptedRelease):
                            self.start()
                        outcome = engine.run(self.io, PILOT, resume=9)
                    else:
                        outcome = self.start()
                self.assertIn(text, outcome["reason"])
                record = self.state.get_release(PILOT)
                self.assertEqual((record["state"], record["step"]), ("paused", step_id))
                pauses = [item for item in self.state.pending_notifications() if "发版已暂停" in item["body"]]
                self.assertCountEqual([item["target"] for item in pauses], ["release-author", "user"])
                self.assertTrue(all(text in item["body"] and step_id in item["body"] for item in pauses))

    def test_finishing_error_notifies_and_resumes_only_the_remaining_effects(self):
        from degrade.run import ApiError

        self.state.set_pr(PILOT, 12, notify="release-author")
        api = self.io.api

        def lose_close_response(path, method="GET", body=None):
            result = api(path, method, body)
            if method == "PATCH" and path.endswith("/issues/9"):
                raise ApiError("没有收到关闭 issue 的响应")
            return result

        with mock.patch.object(self.io, "api", side_effect=lose_close_response):
            result = self.start()
        self.assertEqual(result["result"], "stopped", result)
        record = self.state.get_release(PILOT)
        self.assertEqual((record["state"], record["step"], self.io.issue["state"]), ("paused", "close-issue", "closed"))
        pauses = [item for item in self.state.pending_notifications() if "发版已暂停" in item["body"]]
        self.assertCountEqual([item["target"] for item in pauses], ["user", "release-author"])
        self.assertTrue(all("关闭 issue" in item["body"] and "/issues/9" in item["body"] for item in pauses))
        self.assertEqual(next(item for item in pauses if item["target"] == "user")["number"], 9)
        wrong = engine.run(self.io, PILOT, resume=9, confirm="已完成")
        self.assertEqual((wrong["result"], self.state.get_release(PILOT)["state"]), ("stopped", "paused"))
        with mock.patch.object(self.io, "release_checkout", side_effect=AssertionError("no checkout")):
            self.assertEqual(engine.run(self.io, PILOT, resume=9)["result"], "done")
        self.assertEqual(sum(method == "PATCH" for method, _, _ in self.io.writes()), 1)
        self.assertEqual(sum(event["event"] == "release_done" for event in self.io.events), 1)


class BatchTargetIO(TargetIO):
    def api(self, path, method="GET", body=None):
        if method == "GET" and path.endswith("/commits/main"):
            return {"sha": self.commit}
        return super().api(path, method, body)


class BatchReleaseTest(unittest.TestCase):
    def setUp(self):
        self.policy = dict(limits.load_limits(), schema=limits.V2_SCHEMA,
                           release_repos=[PILOT.upper()], authorized_cap="auto-confirm")
        patch = mock.patch.object(engine, "load_limits", return_value=self.policy)
        patch.start()
        self.addCleanup(patch.stop)
        self.io = BatchTargetIO()
        self.io.commit = COMMIT
        self.io.ancestors = {(self.io.previous, COMMIT)}

    def test_check_arguments_accepts_batch_and_rejects_conflicting_flags(self):
        engine.check_arguments(None, None, None, None, None, False, batch=True)
        engine.check_arguments("1.3.0", None, None, None, None, True, batch=True)
        for bad in (
            dict(target=COMMIT, batch=True),
            dict(tag="v1.3.0", batch=True),
            dict(resume=9, batch=True),
            dict(confirm="ok", batch=True),
        ):
            with self.subTest(bad=bad), self.assertRaises(engine.Stop):
                engine.check_arguments(
                    bad.get("version"), bad.get("target"), bad.get("tag"),
                    bad.get("resume"), bad.get("confirm"), False, batch=bad.get("batch", False),
                )

    def test_batch_dry_run_ignores_unfinished_module_and_requires_owner_confirmation(self):
        self.io.modules.append({"id": "unfinished", "responsibility": "进行中模块", "status": "in_progress",
                                "overallDesign": {"path": "tasks/shared/design.md"},
                                "takeover": {"release": "auto-confirm", "releasePreauth": True}})
        result = engine.run(self.io, PILOT, batch=True, dry_run=True)
        self.assertEqual(result["result"], "dry-run", result)
        self.assertEqual(result["route"], "confirm")
        self.assertEqual(result["target"], COMMIT)
        self.assertEqual(result["version"], VERSION)
        self.assertTrue(any("unfinished" in note for note in result["notes"]))
        approve_step = next(step for step in result["plan"] if step["id"] == "approve")
        self.assertEqual(approve_step["status"], "waiting")
        self.assertIn("确认发版", approve_step["reason"])

    def test_batch_forces_confirm_on_auto_ready_repo_and_passes_recheck_on_resume(self):
        self.io.valid_tag = True
        self.io.release_runs = [
            {"id": 91, "run_number": 1, "run_attempt": 1, "head_branch": f"v{VERSION}", "head_sha": COMMIT,
             "status": "completed", "conclusion": "success", "created_at": "2026-11-22T01:00:05Z",
             "html_url": f"https://github.com/{PILOT}/actions/runs/91"}
        ]
        self.io.command_result["output"] = f"ok\n{RELEASE_URL}\n"
        first = engine.run(self.io, PILOT, batch=True)
        self.assertEqual((first["result"], first["route"]), ("waiting", "confirm"), first)
        start = engine.payload(self.io.issue["body"], engine.START)
        self.assertTrue(start["batch"])
        self.io.approve()
        resumed = engine.run(self.io, PILOT, resume=9)
        self.assertEqual(resumed["result"], "waiting", resumed)
        self.assertEqual(len(self.io.tag_pushes), 1)

    def test_batch_still_falls_back_to_human_when_entry_readiness_fails(self):
        self.io.contents.pop(".github/workflows/release-tag.yml")
        result = engine.run(self.io, PILOT, batch=True, dry_run=True)
        self.assertEqual((result["result"], result["route"]), ("waiting", "human"))
        self.assertIn("release-tag.yml", result["reason"])

    def test_cli_release_batch_passes_flag_to_engine(self):
        from orchestrator import cli

        with mock.patch.object(cli.tokens, "mint", return_value="tok"), \
                mock.patch.object(cli.tokens, "revoke"), \
                mock.patch.object(cli, "LocalIO", return_value=self.io), \
                mock.patch.object(cli.engine, "run", return_value={
                    "code": 0, "result": "dry-run", "reason": "ok", "notes": [],
                    "level_raw": "prepare", "level": "prepare", "level_cap_reason": None,
                    "plan": [], "url": None, "issue": None,
                }) as run_mock:
            code = cli.main(["release", "--repo", PILOT, "--batch", "--dry-run"])
        self.assertEqual(code, 0)
        self.assertTrue(run_mock.call_args.kwargs["batch"])
        self.assertTrue(run_mock.call_args.kwargs["dry_run"])

    def test_plugin_solo_notice_step_finishes_without_blocking_and_enqueues_desktop_notice(self):
        self.io.pipeline = model.resolve({"extends": "plugin-solo"})
        self.io.valid_tag = True
        self.io.release_runs = [
            {"id": 91, "run_number": 1, "run_attempt": 1, "head_branch": f"v{VERSION}", "head_sha": COMMIT,
             "status": "completed", "conclusion": "success", "created_at": "2026-11-22T01:00:05Z",
             "html_url": f"https://github.com/{PILOT}/actions/runs/91"}
        ]
        self.io.command_result["output"] = f"ok\n{RELEASE_URL}\n"
        first = engine.run(self.io, PILOT, batch=True)
        self.assertEqual((first["result"], first["route"]), ("waiting", "confirm"), first)
        self.io.approve()
        resumed = engine.run(self.io, PILOT, resume=9)
        self.assertEqual(resumed["result"], "done", resumed)
        self.assertEqual(self.io.issue["state"], "closed")
        self.assertFalse(any("ChatGPT/Codex" in cmd for cmd, *_ in self.io.ran))
        self.assertIn("**收尾提醒**", self.io.comments[-1]["body"])
        self.assertIn("ChatGPT/Codex", self.io.comments[-1]["body"])
        notices = [n for n in self.io.release_state().pending_notifications()
                   if n["target"] == "user" and "发布完成" in n["body"]]
        self.assertEqual(len(notices), 1)
        self.assertIsNone(notices[0]["number"])
        self.assertTrue(notices[0]["release"])
        self.assertIn("ChatGPT/Codex", notices[0]["body"])

    def test_local_io_release_template_for_reads_repo_and_top_level_config_with_safe_default(self):
        from orchestrator import cli

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(cli, "STATE", tmp):
                self.assertEqual(cli.LocalIO.release_template_for(PILOT), "plugin-auto")
                Path(tmp, "config.json").write_text(json.dumps({"releaseTemplate": "unknown"}), encoding="utf-8")
                self.assertEqual(cli.LocalIO.release_template_for(PILOT), "plugin-auto")
                Path(tmp, "config.json").write_text(json.dumps({"releaseTemplate": "plugin-solo"}), encoding="utf-8")
                self.assertEqual(cli.LocalIO.release_template_for(PILOT), "plugin-solo")
                Path(tmp, "config.json").write_text(json.dumps({
                    "releaseTemplate": "plugin-solo",
                    "repos": {PILOT.upper(): {"releaseTemplate": "plugin-auto"}},
                }), encoding="utf-8")
                self.assertEqual(cli.LocalIO.release_template_for(PILOT), "plugin-auto")

            fake = FakeIO()
            fake.contents[".github/autopr/risk-tiers.yml"] = "extends: plugin"
            io = cli.LocalIO("token", None, release_template="plugin-solo")
            with mock.patch.object(io, "api_optional", side_effect=fake.api_optional):
                resolved = io.resolve_pipeline(PILOT, COMMIT, [], release_target=True)
            self.assertEqual(resolved["template"], "plugin-solo")


if __name__ == "__main__":
    unittest.main()
