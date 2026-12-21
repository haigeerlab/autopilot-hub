"""Unit and CLI tests for read-only optional `arch-harness` linkage (`core/harness.py`)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

PLUGIN_CLI = ROOT / "plugins" / "autopilot" / "scripts" / "cli.py"
OPS_MD = ROOT / "plugins" / "autopilot" / "references" / "maintainer-ops.md"
SHA_A = "a" * 40

BASE_GOV_YML = """version: 1
enabled: true
migration_mode: false
profile: lite
forge: github
template: service
takeover:
  design: reviewer
  merge: auto
  release: human
t4_policy:
  mode: anti-mistake
  allowed_approvers: []
checks:
  full: "python3 -c 'print(1)'"
  quick: "python3 -c 'print(0)'"
"""


def _write(root: Path, rel: str, content: str) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(content, encoding="utf-8")
    return p


def _init_repo(root: Path, gov_yml: str | None = None) -> None:
    from core.lifecycle import lifecycle_init

    root.mkdir(parents=True, exist_ok=True)
    lifecycle_init(root, forge="github", template="service", hub_sha=SHA_A)
    if gov_yml is not None:
        _write(root, ".github/autopilot.yml", gov_yml)
    else:
        _write(root, ".github/autopilot.yml", BASE_GOV_YML)


def _sample_manifest() -> str:
    return json.dumps(
        {
            "schemaVersion": 1,
            "gates": {
                "lint": {"status": "enabled", "command": ["echo", "lint"]},
                "e2e": {"status": "deferred", "stage": "milestone"},
                "final-smoke": {"status": "enabled", "stage": "final", "command": ["echo", "final"]},
                "unit": {"status": "deferred"},
            },
        },
        ensure_ascii=False,
    )


class ArchHarnessLinkageTest(unittest.TestCase):
    def test_01_absent_manifest_keeps_doctor_and_verify_unchanged(self):
        from core.harness import probe_arch_harness
        from core.lifecycle import lifecycle_doctor
        from core.verify import run_verify

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)
            self.assertIsNone(probe_arch_harness(root))

            doc = lifecycle_doctor(root, expected_hub_sha=SHA_A, codex_config_path=root / "no-codex.toml")
            self.assertTrue(doc["ok"], doc)
            self.assertNotIn("archHarness", doc)
            self.assertFalse(any(c["id"] == "harness:arch-harness" for c in doc["checks"]))

            res_dry, rc_dry = run_verify(root, execute=False)
            self.assertEqual(rc_dry, 0)
            self.assertNotIn("archHarness", res_dry)

            res_exec, rc_exec = run_verify(root, execute=True, capture_output=True)
            self.assertEqual(rc_exec, 0)
            self.assertNotIn("archHarness", res_exec)

    def test_02_valid_manifest_with_cli_available_and_missing(self):
        from core.harness import probe_arch_harness
        from core.lifecycle import lifecycle_doctor

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)
            _write(root, ".harness/manifest.json", _sample_manifest())
            _write(root, "docs/TEST-PLAN.md", "# Test Plan\n")

            with mock.patch("core.harness.shutil.which", return_value="/usr/local/bin/arch-harness"):
                info = probe_arch_harness(root)
                self.assertIsNotNone(info)
                self.assertTrue(info["present"])
                self.assertTrue(info["valid"])
                self.assertEqual(info["schemaVersion"], 1)
                self.assertTrue(info["cliAvailable"])
                self.assertTrue(info["testPlanPresent"])
                self.assertEqual(info["gateCount"], 4)
                self.assertEqual(info["deferredGates"], ["e2e", "unit"])
                self.assertEqual(info["stageCounts"], {"module": 2, "milestone": 1, "final": 1})
                self.assertEqual(
                    info["recommendedCommands"],
                    [
                        "arch-harness check --json",
                        "arch-harness check --stage milestone --json",
                        "arch-harness check --stage final --json",
                        "arch-harness evolve --json",
                    ],
                )
                doc_ok = lifecycle_doctor(root, expected_hub_sha=SHA_A, codex_config_path=root / "no-codex.toml")
                self.assertTrue(doc_ok["ok"])
                self.assertTrue(doc_ok["repo_ok"])
                self.assertTrue(doc_ok["host_ready"])
                self.assertEqual(doc_ok["archHarness"], info)
                hc = next(c for c in doc_ok["checks"] if c["id"] == "harness:arch-harness")
                self.assertEqual(hc["status"], "ok")
                self.assertIn("TEST-PLAN.md", hc["detail"])

            with mock.patch("core.harness.shutil.which", return_value=None):
                doc_miss = lifecycle_doctor(root, expected_hub_sha=SHA_A, codex_config_path=root / "no-codex.toml")
                self.assertTrue(doc_miss["ok"])
                self.assertTrue(doc_miss["repo_ok"])
                self.assertTrue(doc_miss["host_ready"])
                self.assertFalse(doc_miss["archHarness"]["cliAvailable"])
                hc_miss = next(c for c in doc_miss["checks"] if c["id"] == "harness:arch-harness")
                self.assertEqual(hc_miss["status"], "warn")
                self.assertIn("arch-harness", hc_miss["detail"])

    def test_03_verify_attaches_advisory_with_zero_extra_subprocesses(self):
        from core.verify import run_verify

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)
            _write(root, ".harness/manifest.json", _sample_manifest())

            with mock.patch("core.harness.shutil.which", return_value="/usr/local/bin/arch-harness"):
                with mock.patch("core.verify.subprocess.run") as m_run:
                    res_dry, rc_dry = run_verify(root, execute=False)
                self.assertEqual(rc_dry, 0)
                self.assertEqual(m_run.call_count, 0)
                self.assertIn("archHarness", res_dry)
                self.assertTrue(res_dry["archHarness"]["valid"])
                self.assertFalse(res_dry["archHarness"]["testPlanPresent"])

                fake_ok = subprocess.CompletedProcess(["/bin/sh", "-c", "x"], 0, b"", b"")
                with mock.patch("core.verify.subprocess.run", return_value=fake_ok) as m_run:
                    res_exec, rc_exec = run_verify(root, execute=True, capture_output=True)
                self.assertEqual(rc_exec, 0)
                self.assertEqual(m_run.call_count, 1)
                self.assertEqual(res_exec["archHarness"]["gateCount"], 4)

                fake_fail = subprocess.CompletedProcess(["/bin/sh", "-c", "x"], 3, b"", b"boom")
                with mock.patch("core.verify.subprocess.run", return_value=fake_fail) as m_run:
                    res_fail, rc_fail = run_verify(root, execute=True, capture_output=True)
                self.assertEqual(rc_fail, 1)
                self.assertEqual(m_run.call_count, 1)
                self.assertEqual(res_fail["archHarness"]["gateCount"], 4)

    def test_04_verify_short_circuit_exit_2_omits_harness(self):
        from core.verify import run_verify

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _write(root, ".harness/manifest.json", _sample_manifest())
            with mock.patch("core.verify.subprocess.run") as m_run:
                res_missing, rc_missing = run_verify(root, execute=True)
            self.assertEqual(rc_missing, 2)
            self.assertEqual(m_run.call_count, 0)
            self.assertNotIn("archHarness", res_missing)

            _init_repo(root, BASE_GOV_YML.replace("enabled: true", "enabled: false"))
            with mock.patch("core.verify.subprocess.run") as m_run:
                res_dis, rc_dis = run_verify(root, execute=False)
            self.assertEqual(rc_dis, 2)
            self.assertEqual(m_run.call_count, 0)
            self.assertNotIn("archHarness", res_dis)

    def test_05_malformed_oversized_and_symlink_guards(self):
        from core.harness import MAX_MANIFEST_BYTES, probe_arch_harness
        from core.lifecycle import lifecycle_doctor
        from core.verify import run_verify

        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp).resolve()
            outside = t / "outside.json"
            outside.write_text(_sample_manifest(), encoding="utf-8")

            cases = [
                ("bad-json", lambda r: _write(r, ".harness/manifest.json", "{broken")),
                ("non-dict", lambda r: _write(r, ".harness/manifest.json", "[1, 2]")),
                ("oversized", lambda r: _write(r, ".harness/manifest.json", " " * (MAX_MANIFEST_BYTES + 1))),
                ("manifest-dir", lambda r: (r / ".harness" / "manifest.json").mkdir(parents=True)),
                ("manifest-symlink", lambda r: ((r / ".harness").mkdir(), (r / ".harness" / "manifest.json").symlink_to(outside))),
                ("harness-dir-symlink", lambda r: (r / ".harness").symlink_to(t)),
            ]
            for label, setup in cases:
                with self.subTest(case=label):
                    repo = t / label
                    _init_repo(repo)
                    setup(repo)
                    info = probe_arch_harness(repo)
                    self.assertIsNotNone(info)
                    self.assertTrue(info["present"])
                    self.assertFalse(info["valid"])
                    self.assertEqual(info["recommendedCommands"], [])
                    doc = lifecycle_doctor(repo, expected_hub_sha=SHA_A, codex_config_path=t / "no-codex.toml")
                    self.assertTrue(doc["ok"], f"{label}: {doc}")
                    hc = next(c for c in doc["checks"] if c["id"] == "harness:arch-harness")
                    self.assertEqual(hc["status"], "warn")
                    res, rc = run_verify(repo, execute=False)
                    self.assertEqual(rc, 0)
                    self.assertFalse(res["archHarness"]["valid"])

            # Symlinked docs/TEST-PLAN.md must not be reported as present
            repo_tp = t / "tp-symlink"
            _init_repo(repo_tp)
            _write(repo_tp, ".harness/manifest.json", _sample_manifest())
            outside_md = t / "plan.md"
            outside_md.write_text("# external\n", encoding="utf-8")
            (repo_tp / "docs").mkdir()
            (repo_tp / "docs" / "TEST-PLAN.md").symlink_to(outside_md)
            self.assertFalse(probe_arch_harness(repo_tp)["testPlanPresent"])

            # Unhashable gate stage must not raise TypeError
            repo_stage = t / "bad-stage"
            _init_repo(repo_stage)
            _write(repo_stage, ".harness/manifest.json", json.dumps({"gates": {"a": {"stage": []}}}))
            stage_info = probe_arch_harness(repo_stage)
            self.assertTrue(stage_info["valid"])
            self.assertEqual(stage_info["stageCounts"], {"module": 0, "milestone": 0, "final": 0})

    def test_06_plugin_cli_end_to_end_runtime_parity_and_docs(self):
        rt = ROOT / "plugins" / "autopilot" / "runtime"
        for rel in ("core/harness.py", "core/lifecycle.py", "core/verify.py"):
            self.assertEqual((rt / rel).read_bytes(), (ROOT / rel).read_bytes(), f"runtime drift: {rel}")

        ops_text = OPS_MD.read_text(encoding="utf-8")
        self.assertIn(".harness/manifest.json", ops_text)
        self.assertIn("arch-harness evolve --json", ops_text)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            _init_repo(root)
            _write(root, ".harness/manifest.json", _sample_manifest())
            env = dict(os.environ)
            env.pop("AUTOPILOT_HUB_DIR", None)

            p_doc = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_CLI), "doctor", "--repo", str(root), "--json"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            self.assertIn(p_doc.returncode, (0, 1), p_doc.stderr)
            doc_json = json.loads(p_doc.stdout)
            self.assertTrue(doc_json["archHarness"]["valid"])

            p_ver = subprocess.run(
                [sys.executable, "-B", str(PLUGIN_CLI), "verify", "--repo", str(root), "--json"],
                capture_output=True,
                text=True,
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            )
            self.assertEqual(p_ver.returncode, 0, p_ver.stderr)
            ver_json = json.loads(p_ver.stdout)
            self.assertTrue(ver_json["dryRun"])
            self.assertEqual(ver_json["archHarness"]["gateCount"], 4)


if __name__ == "__main__":
    unittest.main()
