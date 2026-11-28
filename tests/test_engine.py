"""Release engine tests: all GitHub, clone and command I/O is fake."""
import base64
import contextlib
import copy
import hashlib
import io as text_io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from admission import decide
from orchestrator.flow import block, rest_comment
from pipeline import engine, limits, model

REPO = "example/legacy-sandbox"
PILOT = "haigeerlab/autopilot-sandbox"
COMMIT = "a" * 40
NOW = "2026-11-22T01:00:00Z"
BOT = {"id": 123, "login": "autopilot[bot]", "app_slug": "autopilot"}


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
        code, output, errors, _, revoke = self.invoke(["--tag", "v1.2.3"], io, repo=PILOT)
        self.assertEqual(code, 1, errors)
        self.assertIn("Task 8", output)
        self.assertNotIn("--resume None", output)
        self.assertEqual(io.writes(), [])
        revoke.assert_called_once()

    def test_cli_rejects_mixed_entries_and_malformed_new_arguments(self):
        for options in (["--target", COMMIT, "--version", "1"], ["--tag", "v1.2.3", "--resume", "9"],
                        ["--target", "main"], ["--tag", "1.2.3"]):
            with self.subTest(options=options):
                code, _, _, mint, revoke = self.invoke(options, TargetIO(), repo=PILOT)
                self.assertEqual(code, 2)
                mint.assert_not_called()
                revoke.assert_not_called()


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
        import subprocess
        from orchestrator import cli
        work = cli.Work.__new__(cli.Work)
        work.root = "/fake/clone"
        with mock.patch.object(cli.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as run:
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


class TargetIO(FakeIO):
    def __init__(self):
        super().__init__()
        self.repo = PILOT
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
            if path.endswith("/pulls?per_page=100") and "/commits/" in path:
                return [self.pr]
            if path.endswith("/issues/12/comments?per_page=100"):
                return self.pr_comments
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
                self.assertEqual(self.io.writes(), [])

    def test_first_release_is_human(self):
        self.io.tags = [("non-version", self.io.previous)]
        result = self.start()
        self.assertEqual(result["route"], "human", result)
        self.assertIn("首次发版", result["reason"])
        self.assertEqual(self.io.writes(), [])
        self.assertEqual(self.io.ran, [])

    def test_release_tag_does_not_count_itself_as_previous(self):
        self.io.tags.append(("v8.0.0", COMMIT))
        result = self.start(target=None, tag="v8.0.0")
        self.assertEqual(result["target"], COMMIT, result)
        self.assertEqual(result["previous"]["tag"], "v1.2.3")
        self.assertIn("Task 8", result["reason"])
        self.io.tags = [("v8.0.0", COMMIT)]
        result = self.start(target=None, tag="v8.0.0")
        self.assertEqual(result["previous"]["route"], "human")
        self.assertEqual(self.io.writes(), [])

    def test_release_tag_validation_and_exclusive_arguments(self):
        for options, reason in (({"target": None, "tag": "v1.02.3"}, "vX.Y.Z"),
                                ({"target": None, "tag": "v8.0.0"}, "找不到"),
                                ({"tag": "v1.2.3"}, "互斥"),
                                ({"target": "main"}, "SHA"),
                                ({"version": "1.2.3"}, "互斥"),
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

    def test_tag_placeholder_calls_no_repository_command_for_that_step(self):
        result = self.start()
        self.assertEqual(result["result"], "stopped", result)
        self.assertIn("守卫步骤尚未接入", result["reason"])
        self.assertEqual(self.io.records()[-1]["id"], "tag-and-release")
        self.assertEqual([r["id"] for r in self.io.records() if r["status"] == "done"],
                         ["impact", "full-test", "prepare", "approve"])
        self.assertEqual([r[0] for r in self.io.ran], [s["run"] for s in self.io.pipeline["steps"][:4]])

    def test_internal_push_and_await_placeholders_never_execute_shell_commands(self):
        self.start()
        ran = list(self.io.ran)
        for guard in ("push-tag", "await-release"):
            with self.subTest(guard=guard):
                done = dict(self.io.records()[-1], status="done", reason=None)
                self.io.comments.append(authored(block(engine.STEP, done), id=len(self.io.comments) + 1))
                result = self.resume()
                self.assertIn("守卫步骤尚未接入", result["reason"])
                self.assertEqual(self.io.records()[-1]["id"], guard)
                self.assertEqual(self.io.ran, ran)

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
        self.load_limits.return_value = limits.load_limits()
        result = self.start()
        self.assertEqual((result["route"], result["level"], result["result"]), ("auto", "prepare", "waiting"))
        self.assertTrue(next(s for s in self.checklist()["steps"] if s["id"] == "tag-and-release")["needsUser"])
        self.assertIn("不是 v2", "".join(result["notes"]))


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


if __name__ == "__main__":
    unittest.main()
