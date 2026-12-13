"""Tests for module `t4-guard` (`rules/t4_guard.py`)."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

evaluate_t4_guard = None
publish_check_run = None


def setUpModule():
    global evaluate_t4_guard, publish_check_run
    from rules.t4_guard import evaluate_t4_guard as _eval, publish_check_run as _pub
    evaluate_t4_guard = _eval
    publish_check_run = _pub


BASE_YML_ANTI = """version: 1
enabled: true
profile: lite
forge: github
template: plugin
takeover:
  design: reviewer
  merge: auto
  release: auto-confirm
t4_policy:
  mode: anti-mistake
  allowed_approvers: []
"""

BASE_YML_STRICT = """version: 1
enabled: true
profile: lite
forge: github
template: plugin
takeover:
  design: reviewer
  merge: auto
  release: auto-confirm
t4_policy:
  mode: strict-separation
  allowed_approvers:
    - "alice-reviewer"
"""


def make_base_checkout(tmp_dir, yml_text=BASE_YML_ANTI):
    p = Path(tmp_dir) / "base"
    (p / ".github").mkdir(parents=True, exist_ok=True)
    (p / ".github" / "autopilot.yml").write_text(yml_text, encoding="utf-8")
    return p


def make_snapshot(base_checkout, *, files=None, reviews=None, comments=None, timeline=None,
                  auto_merge=None, permissions=None, pr_author="dev-bot",
                  base_ref="main", base_sha="1" * 40, head_sha="a" * 40,
                  changed_files_count=None, files_truncated=False, timeline_incomplete=False):
    files = files if files is not None else [
        {"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0, "patch": "@@ -1 +1 @@\n+x\n"}
    ]
    return {
        "repo": "haigeerlab/demo",
        "pr_number": 42,
        "base_ref": base_ref,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "pr_author": pr_author,
        "changed_files_count": len(files) if changed_files_count is None else changed_files_count,
        "files_truncated": files_truncated,
        "files": files,
        "auto_merge": auto_merge,
        "base_checkout": str(base_checkout),
        "reviews": reviews or [],
        "comments": comments or [],
        "timeline_events": timeline or [],
        "timeline_incomplete": timeline_incomplete,
        "permissions": permissions if permissions is not None else {"maintainer": "admin", "alice-reviewer": "write", "outsider": "read"},
    }


class T4GuardTest(unittest.TestCase):
    def test_non_t4_passes_immediately(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            snap = make_snapshot(base, files=[
                {"filename": "docs/guide.md", "status": "modified", "additions": 2, "deletions": 1, "patch": "@@ -1 +1 @@\n+hi\n"}
            ])
            res = evaluate_t4_guard(snap)
            self.assertTrue(res["ok"])
            self.assertFalse(res["t4"])

    def test_t4_without_approval_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            snap = make_snapshot(base)
            res = evaluate_t4_guard(snap)
            self.assertFalse(res["ok"])
            self.assertTrue(res["t4"])
            self.assertEqual(res["reason"], "t4-approval-required")

    def test_anti_mistake_review_and_comment_with_write_perm_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            head = "b" * 40
            snap = make_snapshot(
                base,
                head_sha=head,
                reviews=[{"id": 1, "user": "maintainer", "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            res = evaluate_t4_guard(snap)
            self.assertTrue(res["ok"])
            self.assertEqual(res["snapshot"]["head_sha"], head)

            snap_c = make_snapshot(
                base,
                head_sha=head,
                comments=[{"id": 9, "user": "maintainer", "body": f"/t4-approve main:{head[:12]}", "created_at": "2026-12-13T10:01:00Z", "updated_at": "2026-12-13T10:01:00Z"}],
            )
            self.assertTrue(evaluate_t4_guard(snap_c)["ok"])

    def test_anti_mistake_rejects_unprivileged_comment_or_review(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            head = "b" * 40
            snap = make_snapshot(
                base,
                head_sha=head,
                comments=[{"id": 9, "user": "outsider", "body": f"/t4-approve main:{head[:12]}", "created_at": "2026-12-13T10:01:00Z", "updated_at": "2026-12-13T10:01:00Z"}],
            )
            res = evaluate_t4_guard(snap)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "t4-approval-required")

    def test_auto_merge_queued_blocks_even_with_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            head = "c" * 40
            snap = make_snapshot(
                base,
                head_sha=head,
                auto_merge={"enabled_by": {"login": "maintainer"}},
                reviews=[{"id": 1, "user": "maintainer", "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            res = evaluate_t4_guard(snap)
            self.assertFalse(res["ok"])
            self.assertEqual(res["reason"], "t4-auto-merge-queued")

    def test_base_ref_changed_switch_and_switch_back_invalidates_prior_approval(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            head = "d" * 40
            # Approved at 10:00 on main; base changed at 10:05 and switched back to main at 10:06
            snap = make_snapshot(
                base,
                base_ref="main",
                head_sha=head,
                reviews=[{"id": 1, "user": "maintainer", "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"}],
                comments=[{"id": 2, "user": "maintainer", "body": f"/t4-approve main:{head[:12]}", "created_at": "2026-12-13T10:00:00Z", "updated_at": "2026-12-13T10:00:00Z"}],
                timeline=[
                    {"event": "base_ref_changed", "created_at": "2026-12-13T10:05:00Z"},
                    {"event": "base_ref_changed", "created_at": "2026-12-13T10:06:00Z"},
                ],
            )
            res = evaluate_t4_guard(snap)
            self.assertFalse(res["ok"])

            # New approval AFTER latest base_ref_changed succeeds
            snap["comments"].append({
                "id": 3, "user": "maintainer",
                "body": f"/t4-approve main:{head[:12]}",
                "created_at": "2026-12-13T10:07:00Z",
                "updated_at": "2026-12-13T10:07:00Z",
            })
            self.assertTrue(evaluate_t4_guard(snap)["ok"])

    def test_synchronize_dismissed_and_edited_comment_invalidate(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            old_head = "e" * 40
            new_head = "f" * 40
            # synchronize pushes new_head -> old commit_id no longer matches
            snap_sync = make_snapshot(
                base,
                head_sha=new_head,
                reviews=[{"id": 1, "user": "maintainer", "state": "APPROVED", "commit_id": old_head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            self.assertFalse(evaluate_t4_guard(snap_sync)["ok"])

            # dismissed review
            snap_dismiss = make_snapshot(
                base,
                head_sha=new_head,
                reviews=[{"id": 1, "user": "maintainer", "state": "DISMISSED", "commit_id": new_head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            self.assertFalse(evaluate_t4_guard(snap_dismiss)["ok"])

            # edited comment removing command
            snap_edit = make_snapshot(
                base,
                head_sha=new_head,
                comments=[{"id": 9, "user": "maintainer", "body": "lgtm (edited away)", "created_at": "2026-12-13T10:01:00Z", "updated_at": "2026-12-13T10:02:00Z"}],
            )
            self.assertFalse(evaluate_t4_guard(snap_edit)["ok"])

    def test_strict_separation_enforces_whitelist_non_author_and_rejects_comments(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp, BASE_YML_STRICT)
            head = "1" * 40
            # Comment rejected in strict-separation
            snap_cmt = make_snapshot(
                base,
                head_sha=head,
                comments=[{"id": 1, "user": "alice-reviewer", "body": f"/t4-approve main:{head[:12]}", "created_at": "2026-12-13T10:01:00Z", "updated_at": "2026-12-13T10:01:00Z"}],
            )
            self.assertFalse(evaluate_t4_guard(snap_cmt)["ok"])

            # Same author rejected even if in whitelist
            snap_self = make_snapshot(
                base,
                pr_author="alice-reviewer",
                head_sha=head,
                reviews=[{"id": 1, "user": "alice-reviewer", "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            self.assertFalse(evaluate_t4_guard(snap_self)["ok"])

            # Non-whitelisted maintainer rejected
            snap_other = make_snapshot(
                base,
                pr_author="dev-bot",
                head_sha=head,
                reviews=[{"id": 1, "user": "maintainer", "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            self.assertFalse(evaluate_t4_guard(snap_other)["ok"])

            # Whitelisted non-author with write perm passes
            snap_ok = make_snapshot(
                base,
                pr_author="dev-bot",
                head_sha=head,
                reviews=[{"id": 1, "user": "alice-reviewer", "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            self.assertTrue(evaluate_t4_guard(snap_ok)["ok"])

    def test_pagination_incomplete_and_recheck_drift_fail_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            head = "2" * 40
            snap_trunc = make_snapshot(base, head_sha=head, changed_files_count=5)
            res_trunc = evaluate_t4_guard(snap_trunc)
            self.assertFalse(res_trunc["ok"])
            self.assertEqual(res_trunc["reason"], "api-pagination-incomplete")

            # Live snapshot drift before publish fails
            snap_ok = make_snapshot(
                base,
                head_sha=head,
                reviews=[{"id": 1, "user": "maintainer", "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            drifted = dict(snap_ok, reviews=[])  # approval dismissed mid-flight
            res_drift = evaluate_t4_guard(snap_ok, recheck_fn=lambda: drifted)
            self.assertFalse(res_drift["ok"])
            self.assertEqual(res_drift["reason"], "snapshot-drifted-before-publish")

    def test_publish_check_run_targets_head_sha(self):
        import json as _json
        captured = []

        def fake_runner(cmd, raw):
            captured.append((cmd, _json.loads(raw)))

        head = "9" * 40
        res_ok = {"ok": True, "t4": True, "reason": "t4-approved", "message": "ok", "snapshot": {"head_sha": head}}
        publish_check_run("haigeerlab/demo", head, res_ok, runner=fake_runner)
        self.assertEqual(captured[0][0], ["gh", "api", "repos/haigeerlab/demo/check-runs", "-X", "POST", "--input", "-"])
        self.assertEqual(captured[0][1]["name"], "autopilot/t4-guard")
        self.assertEqual(captured[0][1]["head_sha"], head)
        self.assertEqual(captured[0][1]["conclusion"], "success")

        res_fail = {"ok": False, "t4": True, "reason": "t4-approval-required", "message": "blocked"}
        publish_check_run("haigeerlab/demo", head, res_fail, runner=fake_runner)
        self.assertEqual(captured[1][1]["conclusion"], "failure")

    def test_rename_protects_previous_filename_and_base_sha_mismatch_blocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            # Renaming a T4 workflow file to a plain doc must trigger T4 via previous_filename
            snap_rename = make_snapshot(
                base,
                files=[{
                    "filename": "docs/moved.md",
                    "previous_filename": ".github/workflows/ci.yml",
                    "status": "renamed",
                    "additions": 0,
                    "deletions": 0,
                    "patch": None,
                }],
            )
            res_rename = evaluate_t4_guard(snap_rename)
            self.assertFalse(res_rename["ok"])
            self.assertTrue(res_rename["t4"])
            self.assertEqual(res_rename["reason"], "t4-approval-required")

            # Mismatched base_checkout_sha must fail closed
            snap_bad_base = make_snapshot(base, files=[{"filename": "docs/a.md", "status": "modified", "additions": 1, "deletions": 0, "patch": "+x"}])
            snap_bad_base["base_checkout_sha"] = "f" * 40
            res_bad_base = evaluate_t4_guard(snap_bad_base)
            self.assertFalse(res_bad_base["ok"])
            self.assertEqual(res_bad_base["reason"], "base-config-invalid")

            # Non-T4 pass still fails if live recheck drifts to T4
            snap_non_t4 = make_snapshot(base, files=[{"filename": "docs/a.md", "status": "modified", "additions": 1, "deletions": 0, "patch": "+x"}])
            drifted_to_t4 = make_snapshot(base)
            res_drift = evaluate_t4_guard(snap_non_t4, recheck_fn=lambda: drifted_to_t4)
            self.assertFalse(res_drift["ok"])
            self.assertEqual(res_drift["reason"], "snapshot-drifted-before-publish")

    def test_approval_deletion_supersedes_prior_check_run_with_failure(self):
        import json as _json
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            head = "9" * 40
            published = []

            def rec_runner(cmd, raw):
                published.append(_json.loads(raw))

            snap1 = make_snapshot(
                base,
                head_sha=head,
                comments=[{"id": 1, "user": "maintainer", "body": f"/t4-approve main:{head[:12]}", "created_at": "2026-12-13T10:01:00Z", "updated_at": "2026-12-13T10:01:00Z"}],
            )
            r1 = evaluate_t4_guard(snap1)
            self.assertTrue(r1["ok"])
            publish_check_run("haigeerlab/demo", head, r1, runner=rec_runner)

            # Approval comment deleted -> PATCH existing check run ID in place with failure
            snap2 = make_snapshot(base, head_sha=head, comments=[])
            r2 = evaluate_t4_guard(snap2)
            self.assertFalse(r2["ok"])
            patched_cmds = []
            publish_check_run(
                "haigeerlab/demo",
                head,
                r2,
                lookup_fn=lambda _r, _h: 777,
                runner=lambda cmd, raw: patched_cmds.append((cmd, _json.loads(raw))),
            )

            self.assertEqual(published[0]["name"], patched_cmds[0][1]["name"])
            self.assertEqual(published[0]["conclusion"], "success")
            self.assertIn("check-runs/777", patched_cmds[0][0][2])
            self.assertEqual(patched_cmds[0][0][4], "PATCH")
            self.assertEqual(patched_cmds[0][1]["conclusion"], "failure")


if __name__ == "__main__":
    unittest.main()
