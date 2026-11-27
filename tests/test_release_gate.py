"""Release scope, trusted module attribution, and requirement grouping (R1)."""
import json
import unittest

from pipeline import release_gate as gate


BOT = {"id": 42, "app_slug": "autopilot"}
TARGET = "a" * 40
PREVIOUS = "b" * 40
OLDER = "c" * 40
OUTSIDE = "d" * 40
DESIGN = "tasks/shared/design.md"
VERIFICATION = {"verdict": "pass", "report_sha256": "e" * 64, "regression_sha256": "f" * 64}


def pull(number, commit, *, base="main", **fields):
    return dict({"number": number, "merge_commit_sha": commit, "merged_at": "2026-11-24T00:00:00Z",
                 "head": {"sha": f"{number:040x}"}, "base": {"ref": base},
                 "title": "feat: 更新功能", "body": "PR 说明", "html_url": f"https://example.test/pull/{number}"},
                **fields)


def evidence(pr, module, *, comment_id=1, version=2, verification=VERIFICATION, head=None, **fields):
    payload = {"head_sha": head or pr["head"]["sha"], "module": module}
    if verification is not None:
        payload["verification"] = verification
    stamp = "2026-11-24T00:00:00Z"
    return dict({"id": comment_id, "body": f"<!-- autopilot-evidence:v{version} {json.dumps(payload)} -->",
                 "user": {"type": "Bot", "id": BOT["id"]}, "performed_via_github_app": {"slug": BOT["app_slug"]},
                 "created_at": stamp, "updated_at": stamp}, **fields)


def module(module_id, *, status="done", design=DESIGN, responsibility="实现功能"):
    return {"id": module_id, "status": status, "responsibility": responsibility,
            "overallDesign": {"path": design} if design else None}


def subset(shas):
    return lambda ancestor, descendant: ancestor in shas and descendant == TARGET


class ScopeAndGroupTest(unittest.TestCase):
    def scope(self, by_commit, comments):
        return gate.collect_scope(by_commit, by_commit.__getitem__, lambda n: comments.get(n, ()), BOT)

    def group(self, modules, scope, files, *, history=(), comments=None):
        return gate.group_requirements(
            modules, scope, files.__getitem__, target=TARGET, history_prs=history,
            is_ancestor=subset({PREVIOUS, OLDER}), read_comments=lambda n: (comments or {}).get(n, ()), bot=BOT)

    def test_scope_includes_squash_merge_and_integrated_inner_pr_once(self):
        squash = pull(1, "squash")
        merge = pull(2, "merge", merged=True, merged_at=None)
        inner = pull(3, "inner", base="integration")
        batch = pull(4, TARGET)
        older = pull(5, PREVIOUS)
        by_commit = {"squash": [squash], "merge": [merge], "topic": [merge, older],
                     "inner": [inner, batch], TARGET: [batch, inner]}
        comments = {1: [evidence(squash, "squash")], 2: [evidence(merge, "merge")],
                    3: [evidence(inner, "inner")], 4: [evidence(batch, "batch")]}
        seen = []

        def read_comments(number):
            seen.append(number)
            return comments[number]

        scope = gate.collect_scope(by_commit, by_commit.__getitem__, read_comments, BOT)
        self.assertEqual({p["number"]: p["module"] for p in scope["prs"]},
                         {1: "squash", 2: "merge", 3: "inner", 4: "batch"})
        self.assertEqual(next(p["base_ref"] for p in scope["prs"] if p["number"] == 3), "integration")
        self.assertEqual(scope["unassigned_commits"], {})
        self.assertCountEqual(seen, [1, 2, 3, 4])

    def test_scope_reports_commits_without_eligible_pr_or_evidence(self):
        no_evidence = pull(1, "no-evidence")
        unmerged = pull(2, "unmerged", merged=False, merged_at=None)
        outside = pull(3, OUTSIDE)
        scope = self.scope({"direct": [], "unmerged": [unmerged], "outside": [outside],
                            "no-evidence": [no_evidence]},
                           {1: [evidence(no_evidence, "module", version=1)],
                            2: [evidence(unmerged, "module")], 3: [evidence(outside, "module")]})
        self.assertEqual([p["number"] for p in scope["prs"]], [1])
        self.assertIsNone(scope["prs"][0]["module"])
        self.assertIn("v2", scope["prs"][0]["reason"])
        self.assertEqual(set(scope["unassigned_commits"]), {"direct", "unmerged", "outside", "no-evidence"})
        self.assertNotEqual(scope["unassigned_commits"]["direct"], scope["unassigned_commits"]["no-evidence"])

    def test_scope_uses_latest_trusted_unedited_v2_for_pr_head(self):
        pr = pull(1, TARGET)
        comments = [evidence(pr, "edited", comment_id=7, updated_at="edited"),
                    evidence(pr, "latest", comment_id=2),
                    evidence(pr, "wrong-head", comment_id=6, head=OUTSIDE),
                    evidence(pr, "old", comment_id=1),
                    evidence(pr, "wrong-app", comment_id=5, performed_via_github_app={"slug": "other"}),
                    evidence(pr, "wrong-bot", comment_id=4, user={"id": 10, "type": "Bot"}),
                    evidence(pr, "v1", comment_id=3, version=1)]
        scope = self.scope({TARGET: [pr]}, {1: comments})
        self.assertEqual(scope["prs"][0]["module"], "latest")
        self.assertEqual(scope["prs"][0]["head_sha"], pr["head"]["sha"])
        self.assertEqual(scope["prs"][0]["evidence"]["verification"], VERIFICATION)

    def test_scope_does_not_fall_back_from_latest_v2_without_module(self):
        pr = pull(1, TARGET)
        scope = self.scope({TARGET: [pr]}, {1: [evidence(pr, "old"), evidence(pr, "  ", comment_id=2)]})
        self.assertIsNone(scope["prs"][0]["module"])
        self.assertIn(TARGET, scope["unassigned_commits"])

    def test_group_blocks_when_done_member_has_only_spec_and_tasks_changes(self):
        code = pull(1, TARGET)
        docs = pull(2, "docs")
        scope = self.scope({TARGET: [code], "docs": [docs]},
                           {1: [evidence(code, "code")], 2: [evidence(docs, "docs")]})
        result = self.group([module("code"), module("docs")], scope,
                            {1: ["src/main.py", "tasks/code/todo.md"],
                             2: ["spec/docs.md", "tasks/docs/plan.md"]})
        self.assertEqual(result["status"], "stop")
        self.assertEqual(result["reason"], "需求未做完，这次不发")
        self.assertEqual(result["groups"][DESIGN]["blocked_members"], ["docs"])
        self.assertEqual(result["modules"]["code"]["landing_prs"], [1])
        self.assertEqual(result["modules"]["docs"]["scope_prs"], [2])
        self.assertEqual(result["modules"]["docs"]["landing_prs"], [])
        self.assertIn("spec/", result["prs"][2]["landing_reason"])

    def test_group_accepts_member_with_verified_code_already_in_target_history(self):
        release_pr = pull(1, TARGET)
        previous_pr = pull(2, PREVIOUS, base="integration")
        scope = self.scope({TARGET: [release_pr]}, {1: [evidence(release_pr, "current")]})

        def history():
            yield release_pr
            yield previous_pr
            self.fail("group already has landing evidence for every member")

        result = self.group([module("current"), module("previous")], scope,
                            {1: ["current.py"], 2: ["previous.py"]}, history=history(),
                            comments={2: [evidence(previous_pr, "previous")]})
        self.assertEqual(result["status"], "continue")
        self.assertEqual(result["groups"][DESIGN]["blocked_members"], [])
        self.assertEqual(result["modules"]["previous"]["scope_prs"], [])
        self.assertEqual(result["modules"]["previous"]["landing_prs"], [2])
        self.assertFalse(result["prs"][2]["in_scope"])

    def test_group_rejects_outside_history_unmerged_and_unverified_prs(self):
        release_pr = pull(1, TARGET)
        outside = pull(2, OUTSIDE)
        unmerged = pull(3, PREVIOUS, merged_at=None)
        unverified = pull(4, OLDER)
        scope = self.scope({TARGET: [release_pr]}, {1: [evidence(release_pr, "current")]})
        result = self.group([module("current"), module("missing")], scope, {1: ["src.py"]},
                            history=[outside, unmerged, unverified], comments={
                                2: [evidence(outside, "missing")], 3: [evidence(unmerged, "missing")],
                                4: [evidence(unverified, "missing", verification=None)]})
        self.assertEqual(result["groups"][DESIGN]["blocked_members"], ["missing"])
        self.assertEqual(result["modules"]["missing"]["landing_prs"], [])
        self.assertIn("verification", result["prs"][4]["landing_reason"])

    def test_group_requires_done_status_even_with_verified_code(self):
        pr = pull(1, TARGET)
        scope = self.scope({TARGET: [pr]}, {1: [evidence(pr, "building")]})
        result = self.group([module("building", status="in_progress")], scope, {1: ["code.py"]})
        self.assertEqual(result["status"], "stop")
        self.assertEqual(result["groups"][DESIGN]["blocked_members"], ["building"])
        self.assertEqual(result["modules"]["building"]["landing_prs"], [1])
        self.assertTrue(result["modules"]["building"]["reasons"])

    def test_no_overall_design_requires_confirm_and_lists_other_unfinished_modules(self):
        standalone = pull(1, TARGET)
        latest = pull(4, PREVIOUS, merged_at=None)
        older = pull(3, OLDER)
        scope = self.scope({TARGET: [standalone]}, {1: [evidence(standalone, "standalone")]})
        result = self.group([module("standalone", design=None),
                             module("building", status="in_progress", responsibility="添加入口"),
                             module("planned", status="not_ready", responsibility="补流水线"),
                             module("unrelated")], scope, {}, history=[latest, older],
                            comments={4: [evidence(latest, "building")], 3: [evidence(older, "building")]})
        self.assertEqual((result["status"], result["route"]), ("continue", "confirm"))
        self.assertEqual([(m["id"], m["responsibility"], m["status"], m["recent_pr"])
                          for m in result["other_unfinished"]],
                         [("building", "添加入口", "in_progress", 4), ("planned", "补流水线", "not_ready", None)])

    def test_no_overall_design_ignores_current_module_and_other_done_modules(self):
        pr = pull(1, TARGET)
        scope = self.scope({TARGET: [pr]}, {1: [evidence(pr, "standalone")]})
        result = self.group([module("standalone", design=None, status="in_progress"), module("unrelated")],
                            scope, {})
        self.assertIsNone(result["route"])
        self.assertEqual(result["other_unfinished"], [])

    def test_incomplete_group_stops_even_if_another_module_would_require_confirmation(self):
        grouped = pull(1, TARGET)
        standalone = pull(2, "standalone")
        scope = self.scope({TARGET: [grouped], "standalone": [standalone]},
                           {1: [evidence(grouped, "grouped")], 2: [evidence(standalone, "standalone")]})
        result = self.group([module("grouped"), module("unfinished", status="not_ready"),
                             module("standalone", design=None)], scope, {1: ["grouped.py"]})
        self.assertEqual((result["status"], result["route"]), ("stop", None))
        self.assertEqual(result["groups"][DESIGN]["blocked_members"], ["unfinished"])
        self.assertEqual([m["id"] for m in result["other_unfinished"]], ["unfinished"])

    def test_version_tags_are_strict_and_compared_numerically(self):
        self.assertEqual(gate.parse_version_tag("v0.10.2"), (0, 10, 2))
        for tag in ("v1-nightly", "v1.2.3-rc1", "v1.2.3+build", "v01.2.3", "v1.02.3", "v1.2.03",
                    "1.2.3", "V1.2.3", "v1.2.3\n", "v1.2.٣"):
            with self.subTest(tag=tag):
                self.assertIsNone(gate.parse_version_tag(tag))
        last = gate.last_release(TARGET, None, [("v1.9.9", OLDER), ("v1.10.0", PREVIOUS),
                                                ("v99-nightly", OLDER)], {})
        self.assertEqual((last["sha"], last["tag"], last["route"]), (PREVIOUS, "v1.10.0", None))

    def test_first_release_uses_human_route(self):
        last = gate.last_release(TARGET, None, [("v1-nightly", OLDER)], {})
        self.assertEqual((last["sha"], last["route"]), (None, "human"))
        self.assertIn("首次发版", last["reason"])
        self.assertEqual(gate.release_order(None, TARGET, subset(set()))["status"], "continue")

    def test_last_released_sha_takes_precedence_over_tag_fallback(self):
        last = gate.last_release(TARGET, PREVIOUS, [("v2.0.0", OLDER)], {})
        self.assertEqual(last["sha"], PREVIOUS)

    def test_target_tag_counts_only_with_matching_ready_release_record(self):
        tags = [("v1.0.0", PREVIOUS), ("v1.1.0", TARGET)]
        for released in ({}, {"1.1.0": {"target": PREVIOUS, "ready": True}},
                         {"1.1.0": {"target": TARGET, "pushedAt": "recorded"}}):
            with self.subTest(released=released):
                self.assertEqual(gate.last_release(TARGET, None, tags, released)["sha"], PREVIOUS)
        self.assertEqual(gate.last_release(TARGET, None, tags[1:], {})["route"], "human")
        last = gate.last_release(TARGET, None, tags, {"1.1.0": {"target": TARGET, "ready": True}})
        self.assertEqual((last["sha"], last["tag"]), (TARGET, "v1.1.0"))
        self.assertEqual(gate.release_order(last["sha"], TARGET, subset(set()))["status"], "covered")

    def test_order_continues_for_descendant_and_covers_older_or_equal_target(self):
        is_ancestor = subset({PREVIOUS})
        self.assertEqual(gate.release_order(PREVIOUS, TARGET, is_ancestor)["status"], "continue")
        self.assertEqual(gate.release_order(TARGET, PREVIOUS, is_ancestor)["status"], "covered")
        self.assertEqual(gate.release_order(TARGET, TARGET, is_ancestor)["status"], "covered")

    def test_order_stops_on_divergence(self):
        result = gate.release_order(PREVIOUS, OUTSIDE, subset({PREVIOUS}))
        self.assertEqual(result["status"], "stop")
        self.assertIn("分叉", result["reason"])

    def test_canonical_repo_casefolds_the_full_name(self):
        self.assertEqual(gate.canonical_repo("Owner/Mixed-Case"), "owner/mixed-case")
        self.assertEqual(gate.canonical_repo("OWNER/STRASSE"), gate.canonical_repo("owner/Straße"))
