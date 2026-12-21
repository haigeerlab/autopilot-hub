"""Tests for module `t4-guard` (`rules/t4_guard.py`)."""
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

evaluate_t4_guard = None
publish_status = None


def setUpModule():
    global evaluate_t4_guard, publish_status
    from rules.t4_guard import evaluate_t4_guard as _eval, publish_status as _pub
    evaluate_t4_guard = _eval
    publish_status = _pub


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

    def test_publish_status_targets_head_sha(self):
        import json as _json
        import os
        from unittest import mock

        captured = []

        def fake_runner(cmd, raw):
            captured.append((cmd, _json.loads(raw)))

        head = "9" * 40
        res_ok = {"ok": True, "t4": True, "reason": "t4-approved", "message": "ok", "snapshot": {"head_sha": head}}
        with mock.patch.dict(os.environ, {"GITHUB_SERVER_URL": "https://github.com"}, clear=False):
            publish_status("haigeerlab/demo", head, res_ok, runner=fake_runner)
        self.assertEqual(captured[0][0], ["gh", "api", f"repos/haigeerlab/demo/statuses/{head}", "-X", "POST", "--input", "-"])
        self.assertEqual(captured[0][1]["context"], "autopilot/t4-guard")
        self.assertEqual(captured[0][1]["state"], "success")
        self.assertNotIn("target_url", captured[0][1])

        res_wait = {"ok": False, "t4": True, "reason": "t4-approval-required", "message": "waiting human", "snapshot": {"pr_number": 42}}
        with mock.patch.dict(os.environ, {"GITHUB_SERVER_URL": "https://github.com"}, clear=False):
            publish_status("haigeerlab/demo", head, res_wait, runner=fake_runner)
        self.assertEqual(captured[1][1]["state"], "pending")
        self.assertEqual(captured[1][1]["target_url"], "https://github.com/haigeerlab/demo/pull/42")

        with mock.patch.dict(os.environ, {"GITHUB_SERVER_URL": "https://git.example.test/"}, clear=False):
            publish_status("haigeerlab/demo", head, res_wait, runner=fake_runner)
        self.assertEqual(captured[2][1]["target_url"], "https://git.example.test/haigeerlab/demo/pull/42")

        res_bad = {"ok": False, "t4": True, "reason": "t4-auto-merge-queued", "message": "blocked"}
        publish_status("haigeerlab/demo", head, res_bad, runner=fake_runner)
        self.assertEqual(captured[3][1]["state"], "failure")

        res_invalid = {"ok": False, "t4": True, "reason": "base-config-invalid", "message": "bad config"}
        publish_status("haigeerlab/demo", head, res_invalid, runner=fake_runner)
        self.assertEqual(captured[4][1]["state"], "failure")

        res_long_ref = {"ok": False, "t4": True, "reason": "t4-approval-required", "message": f"请评论 `/t4-approve {'release/' + 'a' * 160}:{head[:12]}` 放行", "snapshot": {"pr_number": 42}}
        publish_status("haigeerlab/demo", head, res_long_ref, runner=fake_runner)
        self.assertEqual(len(captured[5][1]["description"]), 140)
        self.assertTrue(captured[5][1]["description"].endswith("…"))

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

    def test_approval_deletion_supersedes_prior_status_with_pending(self):
        import json as _json
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            head = "9" * 40
            published = []

            def rec_runner(cmd, raw):
                published.append((cmd, _json.loads(raw)))

            snap1 = make_snapshot(
                base,
                head_sha=head,
                comments=[{"id": 1, "user": "maintainer", "body": f"/t4-approve main:{head[:12]}", "created_at": "2026-12-13T10:01:00Z", "updated_at": "2026-12-13T10:01:00Z"}],
            )
            r1 = evaluate_t4_guard(snap1)
            self.assertTrue(r1["ok"])
            publish_status("haigeerlab/demo", head, r1, runner=rec_runner)

            # Approval comment deleted -> POST a fresh pending status directly on head_sha (no GET lookup / PATCH)
            snap2 = make_snapshot(base, head_sha=head, comments=[])
            r2 = evaluate_t4_guard(snap2)
            self.assertFalse(r2["ok"])
            publish_status("haigeerlab/demo", head, r2, runner=rec_runner)

            self.assertEqual(len(published), 2)
            self.assertEqual(published[0][0], ["gh", "api", f"repos/haigeerlab/demo/statuses/{head}", "-X", "POST", "--input", "-"])
            self.assertEqual(published[1][0], ["gh", "api", f"repos/haigeerlab/demo/statuses/{head}", "-X", "POST", "--input", "-"])
            self.assertEqual(published[0][1]["context"], published[1][1]["context"])
            self.assertEqual(published[0][1]["state"], "success")
            self.assertEqual(published[1][1]["state"], "pending")

    def test_main_exit_codes_for_pending_fork_violation_and_snapshot(self):
        import json as _json
        import os
        import subprocess
        from unittest import mock
        from rules import t4_guard

        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            head = "8" * 40

            # 1) Offline --snapshot t4-approval-required -> exit 1
            snap_path = Path(tmp) / "snap.json"
            snap_path.write_text(_json.dumps(make_snapshot(base, head_sha=head)), encoding="utf-8")
            self.assertEqual(t4_guard.main(["--snapshot", str(snap_path)]), 1)

            # 2) Pre-publish live recheck drift on t4-approval-required -> failure reason, not pending
            wait_snap = make_snapshot(base, head_sha=head)
            drifted_snap = make_snapshot(base, head_sha=head, auto_merge={"enabled_by": {"login": "maintainer"}})
            drift_res = evaluate_t4_guard(wait_snap, recheck_fn=lambda: drifted_snap)
            self.assertFalse(drift_res["ok"])
            self.assertEqual(drift_res["reason"], "snapshot-drifted-before-publish")
            self.assertEqual(t4_guard._status_state(drift_res), "failure")

            # 3) Permission API failure on approval candidate fails closed (permission-check-failed -> failure),
            #    while an unrelated ordinary commenter with API error stays t4-approval-required
            cand_perm_err = make_snapshot(
                base,
                head_sha=head,
                reviews=[{"id": 1, "user": "maintainer", "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"}],
            )
            cand_perm_err["permission_errors"] = {"maintainer": "HTTP 502 Bad Gateway"}
            perm_res = evaluate_t4_guard(cand_perm_err)
            self.assertFalse(perm_res["ok"])
            self.assertEqual(perm_res["reason"], "permission-check-failed")
            self.assertEqual(t4_guard._status_state(perm_res), "failure")

            unrelated_err = make_snapshot(
                base,
                head_sha=head,
                comments=[{"id": 2, "user": "outsider", "body": "lgtm", "created_at": "2026-12-13T10:00:00Z", "updated_at": "2026-12-13T10:00:00Z"}],
            )
            unrelated_err["permission_errors"] = {"outsider": "HTTP 403 Forbidden"}
            self.assertEqual(evaluate_t4_guard(unrelated_err)["reason"], "t4-approval-required")

            # Also verify _fetch_github_snapshot only maps HTTP 404 to non-collaborator,
            # recording arbitrary "Not Found" text without HTTP 404 / HTTP 500 into permission_errors.
            def fake_api_perm(endpoint, **_kw):
                if endpoint.endswith("/pulls/42"):
                    return {
                        "base": {"ref": "main", "sha": "1" * 40},
                        "head": {"sha": head, "repo": {"fork": False}},
                        "user": {"login": "dev-bot"},
                        "changed_files": 1,
                        "auto_merge": None,
                    }
                if "/pulls/42/files" in endpoint:
                    return [{"filename": ".github/workflows/ci.yml", "status": "modified", "additions": 1, "deletions": 0}]
                if "/pulls/42/reviews" in endpoint:
                    return [
                        {"id": 1, "user": {"login": "non-collab"}, "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"},
                        {"id": 2, "user": {"login": "flaky-user"}, "state": "APPROVED", "commit_id": head, "submitted_at": "2026-12-13T10:00:00Z"},
                    ]
                if "/issues/42/comments" in endpoint or "/issues/42/timeline" in endpoint:
                    return []
                if "collaborators/non-collab/permission" in endpoint:
                    raise RuntimeError("gh api failed (1): gh: Not Found (HTTP 404)")
                if "collaborators/flaky-user/permission" in endpoint:
                    raise RuntimeError("gh api failed (1): upstream Not Found proxy (HTTP 500)")
                return {}

            with mock.patch("rules.t4_guard._gh_api_json", side_effect=fake_api_perm):
                fetched = t4_guard._fetch_github_snapshot("haigeerlab/demo", 42, str(base))
            self.assertEqual(fetched["permissions"].get("non-collab"), "")
            self.assertNotIn("non-collab", fetched["permission_errors"])
            self.assertIn("flaky-user", fetched["permission_errors"])
            self.assertEqual(evaluate_t4_guard(fetched)["reason"], "permission-check-failed")

            env_patch = {
                "REPO": "haigeerlab/demo",
                "PR_NUMBER": "42",
                "BASE_CHECKOUT": str(base),
                "EVENT_NAME": "pull_request",
                "GITHUB_SERVER_URL": "https://github.com",
            }
            live_wait = make_snapshot(base, head_sha=head)
            with mock.patch.dict(os.environ, env_patch, clear=False):
                # 4) Same-repo --github-live --publish-check exercises real publish_status -> exit 0 & pending
                with mock.patch("rules.t4_guard._fetch_github_snapshot", return_value=live_wait):
                    sent = []

                    def fake_subproc_ok(cmd, input="", **_kw):
                        sent.append((cmd, _json.loads(input)))
                        return subprocess.CompletedProcess(cmd, 0, "{}", "")

                    with mock.patch("rules.t4_guard.subprocess.run", side_effect=fake_subproc_ok):
                        rc_wait = t4_guard.main(["--github-live", "--publish-check"])
                self.assertEqual(rc_wait, 0)
                self.assertEqual(sent[0][0], ["gh", "api", f"repos/haigeerlab/demo/statuses/{head}", "-X", "POST", "--input", "-"])
                self.assertEqual(sent[0][1]["state"], "pending")

                # 5) Fork PR 403 readonly token through real publish_status -> skipped_fork_readonly & exit 1
                live_fork = dict(live_wait, head_repo_fork=True)
                with mock.patch("rules.t4_guard._fetch_github_snapshot", return_value=live_fork):
                    with mock.patch(
                        "rules.t4_guard.subprocess.run",
                        return_value=subprocess.CompletedProcess(["gh"], 1, "", "gh: Resource not accessible by integration (HTTP 403)"),
                    ):
                        rc_fork = t4_guard.main(["--github-live", "--publish-check"])
                self.assertEqual(rc_fork, 1)

                # 6) Same-repo 403 status publish error is NOT skipped -> raises RuntimeError
                with mock.patch("rules.t4_guard._fetch_github_snapshot", return_value=live_wait):
                    with mock.patch(
                        "rules.t4_guard.subprocess.run",
                        return_value=subprocess.CompletedProcess(["gh"], 1, "", "gh: Resource not accessible by integration (HTTP 403)"),
                    ):
                        with self.assertRaises(RuntimeError):
                            t4_guard.main(["--github-live", "--publish-check"])

                # 7) Hard violation (t4-auto-merge-queued -> failure) through real publish_status -> exit 1
                live_auto = make_snapshot(base, head_sha=head, auto_merge={"enabled_by": {"login": "maintainer"}})
                with mock.patch("rules.t4_guard._fetch_github_snapshot", return_value=live_auto):
                    sent_auto = []

                    def fake_subproc_auto(cmd, input="", **_kw):
                        sent_auto.append(_json.loads(input))
                        return subprocess.CompletedProcess(cmd, 0, "{}", "")

                    with mock.patch("rules.t4_guard.subprocess.run", side_effect=fake_subproc_auto):
                        rc_auto = t4_guard.main(["--github-live", "--publish-check"])
                self.assertEqual(rc_auto, 1)
                self.assertEqual(sent_auto[0]["state"], "failure")

    def test_publish_status_description_exposes_approve_command(self):
        import json as _json
        import os
        from unittest import mock

        captured = []

        def fake_runner(cmd, raw):
            captured.append((cmd, _json.loads(raw)))

        with tempfile.TemporaryDirectory() as tmp:
            strict_tmp = Path(tmp) / "strict"
            strict_tmp.mkdir()
            base = make_base_checkout(tmp)
            strict_base = make_base_checkout(strict_tmp, BASE_YML_STRICT)
            head = "60a4a0f0bb271c910c17353f5b21d727ae11c5af"
            res_anti = evaluate_t4_guard(make_snapshot(base, head_sha=head))
            res_strict = evaluate_t4_guard(make_snapshot(strict_base, head_sha=head))
            res_auto = evaluate_t4_guard(
                make_snapshot(base, head_sha=head, auto_merge={"enabled_by": {"login": "maintainer"}})
            )
            res_ok = evaluate_t4_guard(
                make_snapshot(
                    base,
                    head_sha=head,
                    comments=[{
                        "id": 1,
                        "user": "maintainer",
                        "body": f"/t4-approve main:{head[:12]}",
                        "created_at": "2026-12-13T10:01:00Z",
                        "updated_at": "2026-12-13T10:01:00Z",
                    }],
                )
            )
            res_non_t4 = evaluate_t4_guard(
                make_snapshot(base, head_sha=head, files=[{"filename": "README.md", "status": "modified"}])
            )

        with mock.patch.dict(os.environ, {"GITHUB_SERVER_URL": "https://github.com"}, clear=False):
            for res in (res_anti, res_strict, res_auto, res_ok, res_non_t4):
                publish_status("haigeerlab/demo", head, res, runner=fake_runner)

        self.assertEqual(
            captured[0][1]["description"],
            "请评论 /t4-approve main:60a4a0f0bb27 放行 [t4-approval-required]",
        )
        self.assertEqual(
            captured[1][1]["description"],
            "待白名单审批人 Approve [t4-approval-required]",
        )
        self.assertEqual(
            captured[2][1]["description"],
            "请先取消 auto-merge 再人工审批 [t4-auto-merge-queued]",
        )
        self.assertEqual(captured[3][1]["description"], "t4-guard [t4-approved]")
        self.assertEqual(captured[4][1]["description"], "t4-guard [non-t4]")

    def test_t3_with_large_docs_and_files_passes_t4_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            yml = BASE_YML_ANTI + "risk:\n  T3:\n    - 'plugins/spec-guard/hooks/**'\n"
            base = make_base_checkout(tmp, yml_text=yml)
            files = (
                [{"filename": "plugins/spec-guard/hooks/module_stage.py", "status": "modified",
                  "additions": 250, "deletions": 10, "patch": "@@ -1 +1 @@\n+x\n"}]
                + [{"filename": f"plugins/spec-guard/references/r{i}.md", "status": "modified",
                    "additions": 30, "deletions": 0, "patch": "@@ -1 +1 @@\n+x\n"} for i in range(5)]
                + [{"filename": f"spec/m{i}.md", "status": "added",
                    "additions": 60, "deletions": 0, "patch": "@@ -0,0 +1 @@\n+x\n"} for i in range(4)]
                + [{"filename": f"tasks/m/d{i}.md", "status": "added",
                    "additions": 60, "deletions": 0, "patch": "@@ -0,0 +1 @@\n+x\n"} for i in range(4)]
                + [{"filename": "docs/design.md", "status": "modified",
                    "additions": 5, "deletions": 0, "patch": "@@ -1 +1 @@\n+x\n"}]
                + [{"filename": f"tests/test_{i}.py", "status": "modified",
                    "additions": 30, "deletions": 0, "patch": "@@ -1 +1 @@\n+assert True\n"} for i in range(3)]
            )
            snap = make_snapshot(base, files=files, auto_merge={"enabled_by": {"login": "maintainer"}})
            res = evaluate_t4_guard(snap)
            self.assertTrue(res["ok"], res)
            self.assertFalse(res["t4"])
            self.assertEqual(res["reason"], "non-t4")

    def test_version_bump_only_and_releasing_doc_pass_t4_guard_with_auto_merge(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = make_base_checkout(tmp)
            plugin_patch = '@@ -2,3 +2,3 @@\n   "name": "demo",\n-  "version": "0.1.0",\n+  "version": "0.1.1",\n'
            pkg_patch = '@@ -2,3 +2,3 @@\n   "name": "demo",\n-  "version": "0.1.0",\n+  "version": "0.1.1",\n'
            ok_files = [
                {"filename": ".claude-plugin/plugin.json", "status": "modified", "additions": 1, "deletions": 1, "patch": plugin_patch},
                {"filename": "package.json", "status": "modified", "additions": 1, "deletions": 1, "patch": pkg_patch},
                {"filename": "CHANGELOG.md", "status": "modified", "additions": 2, "deletions": 0, "patch": "@@ -1 +1,3 @@\n+## 0.1.1\n+- fix: ok\n"},
                {"filename": "RELEASING.md", "status": "modified", "additions": 1, "deletions": 1, "patch": "@@ -1 +1 @@\n-a\n+b\n"},
            ]
            ok_res = evaluate_t4_guard(make_snapshot(base, files=ok_files, auto_merge={"enabled_by": {"login": "maintainer"}}))
            self.assertTrue(ok_res["ok"], ok_res)
            self.assertFalse(ok_res["t4"])
            self.assertEqual(ok_res["reason"], "non-t4")

            for bad_patch in (
                '@@ -2,3 +2,3 @@\n-    "version": "0.1.0",\n+    "version": "0.1.1",\n',
                '@@ -2,3 +2,3 @@\n-  "version": "0.2.0",\n+  "version": "0.1.9",\n',
            ):
                with self.subTest(bad_patch=bad_patch):
                    bad_files = [{"filename": "package.json", "status": "modified", "additions": 1, "deletions": 1, "patch": bad_patch}]
                    bad_res = evaluate_t4_guard(make_snapshot(base, files=bad_files, auto_merge={"enabled_by": {"login": "maintainer"}}))
                    self.assertFalse(bad_res["ok"])
                    self.assertTrue(bad_res["t4"])
                    self.assertEqual(bad_res["reason"], "t4-auto-merge-queued")


if __name__ == "__main__":
    unittest.main()
