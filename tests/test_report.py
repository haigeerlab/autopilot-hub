"""Tests for lightweight drive-report generation (orchestrator/report.py and cli.py report)."""
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from orchestrator import cli, report
from orchestrator.state import WatchState


REPO = "Haigeerlab/Delegate-Plugin"
CANONICAL = REPO.casefold()


def _sample_map_view():
    return {
        "schemaVersion": 1,
        "stage": "BUILD",
        "activeModule": "beta-feature",
        "modules": [
            {
                "id": "alpha-core",
                "position": 1,
                "status": "done",
                "tier": "flow-v2",
                "responsibility": "Core entry",
                "takeover": {
                    "design": "reviewer",
                    "merge": "auto",
                    "release": "auto-confirm",
                    "releasePreauth": True,
                    "preset": "autopilot",
                },
                "requirementReview": {"status": "confirmed", "by": "user"},
                "designApproval": {
                    "status": "approved",
                    "approvedBy": "reviewer",
                    "reviewerVendor": "openai",
                    "reportSha256": "a" * 64,
                },
                "review": {"spec": "approved", "plan": "approved"},
                "reviewApprovedBy": {"spec": "user", "plan": "auto"},
                "verification": {"verdict": "pass"},
                "skillLog": [
                    {"gate": "spec", "skill": "spec-driven-development"},
                    {"gate": "build", "skill": "test-driven-development"},
                ],
            },
            {
                "id": "beta-feature",
                "position": 2,
                "status": "in_progress",
                "tier": "flow-v2",
                "responsibility": "Secondary entry",
                "takeover": {
                    "design": "human",
                    "merge": "human",
                    "release": "human",
                    "releasePreauth": False,
                    "preset": "manual",
                },
                "requirementReview": None,
                "designApproval": None,
                "review": {"spec": "pending", "plan": "none"},
                "reviewApprovedBy": {"spec": None, "plan": None},
                "verification": None,
                "skillLog": None,
            },
        ],
    }


def _populate_state_and_ledger(state_dir):
    state = WatchState(state_dir)
    state.write_heartbeat()
    state.set_repo(REPO, lastReleasedSha="1" * 40, narrowed={"reason": "ci-red", "at": "2026-12-08T10:00:00Z"})
    state.set_pr(REPO, 85, state="automerge-on", route="automerge")
    state.set_pr("haigeerlab/other-repo", 12, state="paused", route="manual")
    state.record_repair(REPO, 85, "check:validate", "2" * 40)
    state.set_release(REPO, state="waiting-human", version="0.16.0", route="confirm", issue=90, step="approve")
    with state.lock():
        data = state.read()
        data.setdefault("released", {})[CANONICAL] = {
            "0.15.0": {
                "target": "1" * 40,
                "releaseUrl": "https://github.com/haigeerlab/delegate-plugin/releases/tag/v0.15.0",
                "completed": True,
            }
        }
        state._write(data)

    ledger_path = state_dir / "ledger.jsonl"
    lines = [
        json.dumps({"event": "automerge_enabled", "repo": "haigeerlab/delegate-plugin", "pr": 85,
                    "at": "2026-12-08T11:00:00Z"}),
        "{not-valid-json",
        json.dumps({"event": "release_done", "repo": "haigeerlab/other-repo", "version": "1.0.0",
                    "at": "2026-12-08T11:05:00Z"}),
        json.dumps({"event": "release_plan", "repo": "HAIGEERLAB/DELEGATE-PLUGIN", "version": "0.16.0",
                    "route": "confirm", "issue": 90, "at": "2026-12-08T12:00:00Z"}),
    ]
    ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return state, ledger_path


class SafeSlugAndPathTest(unittest.TestCase):
    def test_rejects_empty_traversal_slashes_and_control_chars(self):
        for bad in ("", "   ", ".", "..", "a/b", "a\\b", "../x", "line\nbreak", "null\x00byte"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    report.safe_slug(bad)

    def test_default_report_path_uses_owner_double_underscore_repo(self):
        with tempfile.TemporaryDirectory() as directory:
            target = report.default_report_path(REPO, "阶段2验收", reports_dir=Path(directory))
            self.assertEqual(
                target,
                Path(directory) / "haigeerlab__delegate-plugin" / "阶段2验收.md",
            )


class CollectAndRenderTest(unittest.TestCase):
    def test_collect_and_render_aggregates_map_state_and_ledger(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            state, ledger_path = _populate_state_and_ledger(state_dir)

            data = report.collect(
                REPO,
                "autopilot-v1",
                state=state,
                ledger_path=ledger_path,
                map_view=_sample_map_view(),
            )
            md = report.render_markdown(data)

            self.assertEqual(data["repo"], CANONICAL)
            self.assertEqual(len(data["modules"]), 2)
            self.assertEqual(data["ledger"]["skippedLines"], 1)
            self.assertEqual([e["event"] for e in data["ledger"]["events"]], ["automerge_enabled", "release_plan"])
            self.assertEqual(data["prs"][0]["number"], 85)
            self.assertEqual(data["prs"][0]["repairCount"], 1)

            self.assertIn("# 行车记录：autopilot-v1", md)
            self.assertIn("## 总览", md)
            self.assertIn("## 模块与关卡", md)
            self.assertIn("## PR 合并与巡检", md)
            self.assertIn("## 发版与台账事件", md)
            self.assertIn("alpha-core", md)
            self.assertIn("spec-driven-development", md)
            self.assertIn("beta-feature", md)
            self.assertIn("无记录", md)
            self.assertIn("跳过 1 行", md)
            self.assertIn("https://github.com/haigeerlab/delegate-plugin/releases/tag/v0.15.0", md)

    def test_filters_requested_modules_and_handles_missing_map_gracefully(self):
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            state, ledger_path = _populate_state_and_ledger(state_dir)

            filtered = report.collect(
                REPO,
                "filtered",
                state=state,
                ledger_path=ledger_path,
                map_view=_sample_map_view(),
                modules=["alpha-core"],
            )
            self.assertEqual([m["id"] for m in filtered["modules"]], ["alpha-core"])

            degraded = report.collect(
                REPO,
                "no-map",
                state=state,
                ledger_path=ledger_path,
                map_view=None,
                map_note="未配置本地 checkout",
            )
            md = report.render_markdown(degraded)
            self.assertEqual(degraded["modules"], [])
            self.assertIn("未配置本地 checkout", md)

    def test_write_report_is_atomic_and_leaves_no_temp_files(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "nested" / "drive.md"
            report.write_report(dest, "# first\n")
            report.write_report(dest, "# second\n")
            self.assertEqual(dest.read_text(encoding="utf-8"), "# second\n")
            self.assertEqual([p.name for p in dest.parent.iterdir()], ["drive.md"])


class ReportCliTest(unittest.TestCase):
    def test_cli_report_writes_default_and_explicit_outputs_with_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            state_dir = root / "state"
            state_dir.mkdir()
            _populate_state_and_ledger(state_dir)

            checkout = root / "checkout"
            (checkout / "spec").mkdir(parents=True)
            (checkout / "spec" / "CAPABILITY-MAP.md").write_text("# map\n", encoding="utf-8")

            fake_map = root / "fake_map_view.py"
            fake_map.write_text(
                f"print({json.dumps(_sample_map_view())!r})\n",
                encoding="utf-8",
            )

            with mock.patch.object(cli, "STATE", str(state_dir)), \
                 mock.patch.object(cli, "find_map_view", return_value=str(fake_map)):
                proc_json_out = root / "custom" / "report.md"
                with mock.patch("sys.stdout", new_callable=lambda: __import__("io").StringIO()) as stdout:
                    code = cli.main([
                        "report",
                        "--repo", REPO,
                        "--name", "stage3-demo",
                        "--module", "alpha-core",
                        "--checkout", str(checkout),
                        "--out", str(proc_json_out),
                        "--json",
                    ])
                self.assertEqual(code, 0)
                payload = json.loads(stdout.getvalue())
                self.assertEqual(payload["path"], str(proc_json_out))
                self.assertEqual(payload["repo"], CANONICAL)
                self.assertEqual(payload["name"], "stage3-demo")
                self.assertEqual([m["id"] for m in payload["summary"]["modules"]], ["alpha-core"])
                self.assertTrue(proc_json_out.is_file())
                self.assertIn("alpha-core", proc_json_out.read_text(encoding="utf-8"))

                # Default path when --out is omitted
                with mock.patch("sys.stdout", new_callable=lambda: __import__("io").StringIO()) as stdout:
                    code_default = cli.main(["report", "--repo", REPO, "--name", "auto-default"])
                self.assertEqual(code_default, 0)
                expected_default = state_dir / "reports" / "haigeerlab__delegate-plugin" / "auto-default.md"
                self.assertTrue(expected_default.is_file())

    def test_cli_report_rejects_invalid_name(self):
        with tempfile.TemporaryDirectory() as directory:
            with mock.patch.object(cli, "STATE", directory), \
                 mock.patch("sys.stderr", new_callable=lambda: __import__("io").StringIO()) as stderr:
                code = cli.main(["report", "--repo", REPO, "--name", "../bad"])
            self.assertEqual(code, 2)
            self.assertIn("非法", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
