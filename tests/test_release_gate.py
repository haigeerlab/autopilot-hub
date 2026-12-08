"""Release scope, route, version and confirmation rules (R1–R4)."""
import json
import unittest

from pipeline import release_gate as gate
from risk import tiers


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
        self.assertEqual((result["status"], result["route"]), ("stop", None))
        self.assertEqual(result["other_unfinished"], [])
        self.assertEqual(result["reason"], "需求未做完，这次不发")
        self.assertIn("模块在能力图上的状态不是 done", result["modules"]["standalone"]["reasons"])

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


class RouteTest(unittest.TestCase):
    def setUp(self):
        self.modules = [{"id": name, "takeover": {"release": "auto-confirm", "releasePreauth": True}}
                        for name in ("one", "two")]
        self.pipeline = {"template": "plugin-auto", "steps": [
            {"id": "impact", "at": "post-merge", "by": "ai", "run": "entry.py impact"},
            {"id": "full-test", "at": "before-release", "by": "ai",
             "run": 'python3 -B "$AUTOPILOT_HUB/pipeline/entry.py" check'},
            {"id": "tag-and-release", "at": "release", "by": "ai", "run": "entry.py release_publish"},
            {"id": "install-local", "at": "release", "by": "ai", "run": "entry.py install_local"},
            {"id": "verify-install", "at": "after-release", "by": "ai", "run": "entry.py verify_install"},
            {"id": "record", "at": "after-release", "by": "ai", "run": "entry.py release_record"},
        ]}
        self.entries = {"check", "release_publish", "install_local", "verify_install", "release_record"}
        self.ruleset = {"name": "release tags", "target": "tag", "enforcement": "active",
                        "conditions": {"ref_name": {"include": ["refs/tags/v*"], "exclude": []}},
                        "rules": [{"type": "creation"}],
                        "bypass_actors": [{"actor_type": "Integration", "actor_id": 17, "bypass_mode": "always"},
                                          {"actor_type": "User", "actor_id": 21, "bypass_mode": "always"}]}

    def readiness(self, **changes):
        args = {"pipeline": self.pipeline, "replaced": (), "removed": (), "entries": self.entries,
                "has_release_tag_workflow": True, "release_creator": None, "tag_rulesets": [self.ruleset],
                "hub_app_id": 17, "owner_id": 21}
        return gate.entry_readiness(**dict(args, **changes))

    def route(self, **changes):
        args = {"target": TARGET, "scope_bases": {"one": PREVIOUS, "two": OLDER},
                "is_ancestor": subset({PREVIOUS, OLDER}), "classify_range": lambda base, target: {"tier": "T2"},
                "readiness": self.readiness(), "version": {"major_bump": False}}
        return gate.decide_route(self.modules, **dict(args, **changes))

    def assert_route(self, result, route, *reasons):
        self.assertEqual((result["status"], result["route"]), ("continue", route))
        for reason in reasons:
            self.assertIn(reason, "\n".join(result["reasons"]))

    def test_all_conditions_allow_auto_even_with_two_repairs(self):
        self.modules[1]["takeover"]["release"] = "auto"
        self.assertEqual(self.readiness(), {"route": None, "reasons": []})
        result = self.route(notes=["PR #8 中途修了两次"])
        self.assert_route(result, "auto")
        self.assertEqual(result["reasons"], [])
        self.assertEqual(result["notes"], ["PR #8 中途修了两次"])

    def test_human_takes_precedence_and_skips_preauth_checks(self):
        self.modules[0]["takeover"]["releasePreauth"] = False
        self.modules[1]["takeover"]["release"] = "human"

        def unexpected(*args):
            self.fail("人批路线无需读取授权基线和风险")

        result = self.route(is_ancestor=unexpected, classify_range=unexpected, version={"major_bump": True})
        self.assert_route(result, "human", "two", "human")
        self.assertNotIn("releasePreauth", "\n".join(result["reasons"]))

    def test_task_one_human_and_entry_human_keep_reasons(self):
        first_release = gate.last_release(TARGET, None, [], {})
        self.assert_route(self.route(task1=[first_release]), "human", "首次发版")
        unreadiness = self.readiness(entries=set())
        self.assert_route(self.route(readiness=unreadiness, task1=[first_release]), "human",
                          "首次发版", "interface.yml")
        self.assertTrue(set(unreadiness["reasons"]).issubset(self.route(readiness=unreadiness)["reasons"]))

    def test_narrowed_prepare_and_false_missing_or_nonboolean_preauth_require_confirm(self):
        self.modules[0]["takeover"]["release"] = "prepare"
        takeover = self.modules[1]["takeover"]
        takeover.pop("releasePreauth")
        self.assert_route(self.route(), "confirm", "one", "prepare", "two", "releasePreauth")
        self.modules[0]["takeover"]["release"] = "auto"
        for value in (False, 1, "true"):
            with self.subTest(value=value):
                takeover["releasePreauth"] = value
                self.assert_route(self.route(), "confirm", "two", "releasePreauth")

    def test_missing_and_nonancestor_scope_bases_invalidate_preauth(self):
        result = self.route(scope_bases={"two": OUTSIDE})
        self.assert_route(result, "confirm", "one：取不到 scope_base", "two：scope_base 不是")

    def test_t4_from_hub_risk_classifier_and_major_bump_invalidate_preauth(self):
        templates = tiers.load_templates()
        config = {"T4": ["release-settings.json"]}

        def classify_range(base, target):
            self.assertEqual(target, TARGET)
            files = [{"filename": "release-settings.json"}] if base == PREVIOUS else []
            return tiers.classify(files, templates, config)

        self.assert_route(self.route(classify_range=classify_range), "confirm", "one", "T4", "release-settings.json")
        version = gate.next_version("1.2.3", [pull(1, TARGET, title="feat!: 更改接口")])
        self.assert_route(self.route(version=version), "confirm", "主版本")

    def test_unassigned_task_one_and_version_confirmation_reasons_are_kept(self):
        version = gate.next_version("1.2.3", [pull(19, TARGET, title="描述不合规")])
        grouped = {"status": "continue", "route": "confirm", "reason": "没有总体方案"}
        result = self.route(unassigned_commits={OUTSIDE: "缺少可信 v2 证据"}, task1=[grouped], version=version)
        self.assert_route(result, "confirm", OUTSIDE, "缺少可信 v2 证据", "没有总体方案", "#19", "F1")

    def test_unfinished_group_and_version_mismatch_stop(self):
        group = {"status": "stop", "route": None, "reason": "需求未做完，这次不发"}
        result = self.route(task1=[group])
        self.assertEqual((result["status"], result["route"]), ("stop", None))
        self.assertIn(group["reason"], result["reasons"])
        version = gate.next_version("1.2.3", [pull(1, TARGET)], cli_version="9.0.0")
        result = self.route(version=version)
        self.assertEqual((result["status"], result["route"]), ("stop", None))
        self.assertIn("--version", "\n".join(result["reasons"]))

    def test_unregistered_entries_workflow_and_local_creator_all_make_human(self):
        result = self.readiness(entries=self.entries - {"check", "release_publish"},
                                has_release_tag_workflow=False, release_creator="local")
        self.assert_route(self.route(readiness=result), "human", "full-test", "check", "release_publish",
                          "release-tag.yml", "release_creator", "local")
        self.assertEqual(len(result["reasons"]), 4)

    def test_replaced_tag_removed_install_or_verify_make_human(self):
        self.pipeline["steps"] = [step for step in self.pipeline["steps"]
                                  if step["id"] not in {"install-local", "verify-install"}]
        result = self.readiness(replaced={"tag-and-release"}, removed={"install-local", "verify-install"})
        self.assert_route(self.route(readiness=result), "human", "tag-and-release", "replace",
                          "install-local", "verify-install", "remove")
        self.assertEqual(len(result["reasons"]), 3)

    def test_install_and_verify_can_use_replacement_commands(self):
        for step in self.pipeline["steps"]:
            if step["id"] in {"install-local", "verify-install"}:
                step["run"] = "./scripts/" + step["id"]
        result = self.readiness(replaced={"install-local", "verify-install"},
                                entries=self.entries - {"install_local", "verify_install"})
        self.assertEqual(result, {"route": None, "reasons": []})

    def test_only_ai_entry_calls_require_registration(self):
        self.pipeline["steps"].extend([
            {"id": "ship-manually", "at": "after-release", "by": "human", "run": "entry.py human_only"},
            {"id": "print-example", "at": "after-release", "by": "ai", "run": "echo entry.py example"},
            {"id": "audit-package", "at": "after-release", "by": "ai",
             "run": 'echo 开始&&python3 -B "$AUTOPILOT_HUB/pipeline/entry.py" audit_package'},
        ])
        self.assert_route(self.route(readiness=self.readiness()), "human", "audit_package")
        self.assertEqual(self.readiness(entries=self.entries | {"audit_package"}), {"route": None, "reasons": []})

    def test_tag_segment_and_tail_order_are_checked(self):
        steps = self.pipeline["steps"]
        tag = steps.pop(2)
        tag["at"] = "after-release"
        steps.append(tag)
        result = self.readiness()
        self.assert_route(self.route(readiness=result), "human", "at: release", "install-local",
                          "verify-install", "record", "await-release")

    def test_wrong_template_missing_tag_and_reserved_guard_ids_make_human(self):
        self.pipeline["template"] = "plugin"
        self.pipeline["steps"].pop(2)
        self.pipeline["steps"].append({"id": "push-tag", "at": "release", "by": "ai", "run": "echo fake"})
        result = self.readiness()
        self.assert_route(self.route(readiness=result), "human", "plugin-auto", "tag-and-release", "push-tag")

    def test_tag_ruleset_must_be_active_and_cover_version_tag_creation(self):
        for rulesets in ([], [None], [dict(self.ruleset, enforcement="evaluate")],
                         [dict(self.ruleset, target="branch")],
                         [dict(self.ruleset, rules=[{"type": "deletion"}])],
                         [dict(self.ruleset, conditions={"ref_name": {"include": ["refs/tags/v1.*"], "exclude": []}})],
                         [dict(self.ruleset, conditions={"ref_name": {"include": ["refs/tags/v*"],
                                                                      "exclude": ["refs/tags/v1.*"]}})]):
            with self.subTest(rulesets=rulesets):
                self.assert_route(self.route(readiness=self.readiness(tag_rulesets=rulesets)),
                                  "human", "规则集", "refs/tags/v*")

    def test_tag_ruleset_rejects_other_identities_and_requires_both_allowed_actors(self):
        expected = self.ruleset["bypass_actors"]
        for actors, reason in (
            (expected + [{"actor_type": "Team", "actor_id": 21}], "Team(21)"),
            (expected + [{"actor_type": "Integration", "actor_id": 99}], "Integration(99)"),
            ([expected[0], {"actor_type": "User", "actor_id": 99}], "User(99)"),
            (expected[:1], "User(21)"),
            ([dict(expected[0], bypass_mode="pull_request"), expected[1]], "Integration(17)"),
            (None, "绕过名单"),
        ):
            with self.subTest(actors=actors):
                ruleset = dict(self.ruleset, bypass_actors=actors)
                self.assert_route(self.route(readiness=self.readiness(tag_rulesets=[ruleset])), "human", reason)

    def test_tag_ruleset_with_partial_additional_creation_rule_checks_its_bypass(self):
        partial = dict(self.ruleset, name="older versions",
                       conditions={"ref_name": {"include": ["refs/tags/v1.*"], "exclude": []}},
                       bypass_actors=self.ruleset["bypass_actors"][:1])
        self.assert_route(self.route(readiness=self.readiness(tag_rulesets=[self.ruleset, partial])),
                          "human", "older versions", "User(21)")

    def test_tag_ruleset_excluding_version_tags_does_not_affect_readiness(self):
        other_tags = dict(self.ruleset,
                          conditions={"ref_name": {"include": ["~ALL"], "exclude": ["refs/tags/v*"]}},
                          bypass_actors=[{"actor_type": "Team", "actor_id": 24}])
        self.assertEqual(self.readiness(tag_rulesets=[self.ruleset, other_tags]), {"route": None, "reasons": []})

    def test_omitted_bypass_actors_passes_only_for_verified_ruleset_ids(self):
        omitted = dict(self.ruleset, id=28630640, bypass_actors=None)
        self.assertEqual(
            self.readiness(tag_rulesets=[omitted], verified_ruleset_ids={28630640}),
            {"route": None, "reasons": []},
        )
        self.assert_route(
            self.route(readiness=self.readiness(tag_rulesets=[omitted], verified_ruleset_ids={999})),
            "human", "绕过名单",
        )
        unauthorized = dict(self.ruleset, id=28630640,
                            bypass_actors=self.ruleset["bypass_actors"] + [{"actor_type": "Team", "actor_id": 21}])
        self.assert_route(
            self.route(readiness=self.readiness(tag_rulesets=[unauthorized], verified_ruleset_ids={28630640})),
            "human", "Team(21)",
        )

    def test_entry_readiness_accepts_plugin_solo_without_human_reload_steps(self):
        solo = dict(self.pipeline, template="plugin-solo", steps=[
            *self.pipeline["steps"],
            {"id": "reload-hosts", "at": "after-release", "by": "notice", "run": "reload"},
        ])
        self.assertEqual(self.readiness(pipeline=solo), {"route": None, "reasons": []})


class VersionTest(unittest.TestCase):
    def test_hyphenated_breaking_change_footer_bumps_major_version(self):
        pr = pull(1, TARGET, title="fix: 更改接口", body="说明\n\nBREAKING-CHANGE: 旧参数已删除")
        result = gate.next_version("v1.2.3", [pr])
        self.assertEqual((result["version"], result["major_bump"], result["route"]), ("2.0.0", True, None))

    def test_title_bang_body_breaking_change_feat_and_fix(self):
        for title, body, expected, major in (
            ("fix(core)!: 更改接口", "", "2.0.0", True),
            ("fix: 更改接口", "说明\n\nBREAKING CHANGE: 旧参数已删除", "2.0.0", True),
            ("feat(core: public): 新增功能", "", "1.3.0", False),
            ("fix: 修复缺陷", "", "1.2.4", False),
            ("docs: 更新文档", "", "1.2.4", False),
        ):
            with self.subTest(title=title, body=body):
                result = gate.next_version("v1.2.3", [pull(1, TARGET, title=title, body=body)])
                self.assertEqual((result["version"], result["major_bump"], result["route"]), (expected, major, None))

    def test_mixed_prs_take_highest_only_once(self):
        prs = [pull(n, TARGET, title=title) for n, title in enumerate(
            ("fix: 修复缺陷", "feat: 新增功能", "feat(ui): 改进布局", "refactor!: 改动接口",
             "feat!: 删除旧入口"), 1)]
        self.assertEqual(gate.next_version("1.2.3", prs)["version"], "2.0.0")
        self.assertEqual(gate.next_version("1.2.3", reversed(prs[:3]))["version"], "1.3.0")

    def test_bad_f1_titles_are_patch_even_with_breaking_body_and_are_reported(self):
        titles = ("feat：冒号全角", "feat: English only", "custom!: 类型不支持")
        prs = [pull(n, TARGET, title=title, body="BREAKING CHANGE: 改动") for n, title in enumerate(titles, 4)]
        result = gate.next_version("1.2.3", prs)
        self.assertEqual((result["version"], result["major_bump"], result["route"]), ("1.2.4", False, "confirm"))
        self.assertEqual(result["invalid_prs"], [{"number": n, "title": title} for n, title in enumerate(titles, 4)])
        self.assertEqual(gate.next_version("1.2.3", prs + [pull(7, TARGET)])["version"], "1.3.0")

    def test_nightly_tag_does_not_supply_the_version_baseline(self):
        last = gate.last_release(TARGET, None, [("v1-nightly", OLDER), ("v0.7.5", PREVIOUS)], {})
        self.assertEqual(last["tag"], "v0.7.5")
        self.assertEqual(gate.next_version(last["tag"], [pull(1, TARGET)])["version"], "0.8.0")

    def test_first_release_has_no_calculated_version(self):
        last = gate.last_release(TARGET, None, [("v1-nightly", OLDER)], {})
        result = gate.next_version(last["tag"], [pull(1, TARGET)], cli_version="1.0.0")
        self.assertEqual((result["status"], result["route"], result["version"], result["major_bump"]),
                         ("continue", "human", None, False))
        self.assertIn("首次发版", "\n".join(result["reasons"]))

    def test_malformed_baseline_stops_and_empty_pr_list_uses_patch(self):
        self.assertEqual(gate.next_version("invalid", [])["status"], "stop")
        self.assertEqual(gate.next_version("1.2.3", [])["version"], "1.2.4")

    def test_cli_version_must_agree_with_calculation(self):
        prs = [pull(1, TARGET)]
        result = gate.next_version("1.2.3", prs, cli_version="1.2.4")
        self.assertEqual((result["status"], result["version"]), ("stop", "1.3.0"))
        for value in ("--version", "1.2.4", "1.3.0"):
            self.assertIn(value, "\n".join(result["reasons"]))
        for version in ("1.3.0", "v1.3.0"):
            self.assertEqual(gate.next_version("v1.2.3", prs, cli_version=version)["status"], "continue")


class ConfirmParseTest(unittest.TestCase):
    fingerprint = "f1234567" + "0" * 56
    line = "确认发版 f1234567"

    def comment(self, body, **changes):
        return dict({"id": 101, "user": {"id": 21, "type": "User"}, "body": body}, **changes)

    def confirm(self, body=None, *, comment=None, **changes):
        args = {"owner_id": 21, "owner_type": "User", "checklist_comment_id": 100,
                "fingerprint": self.fingerprint, "last_edited_at": None}
        return gate.parse_confirmation(self.comment(body) if comment is None else comment, **dict(args, **changes))

    def resume(self, body=None, *, comment=None, **changes):
        args = {"owner_id": 21, "owner_type": "User", "checklist_comment_id": 100, "last_edited_at": None,
                "seq": 2, "interrupted_step": "install-local", "step_ids": ["await-release", "install-local",
                                                                          "verify-install", "record"]}
        return gate.parse_resume(self.comment(body) if comment is None else comment, **dict(args, **changes))

    def test_confirmation_accepts_one_exact_line_with_explanation(self):
        for body in (self.line, f"{self.line}\n接下来的说明", f"确认前的说明\r\n \r\n  {self.line}  \r\n附注"):
            with self.subTest(body=body):
                self.assertEqual(self.confirm(body), {"status": "accepted", "reason": None})

    def test_quoted_confirmation_including_lazy_continuation_is_ignored(self):
        for body in (f"> {self.line}", f"  > {self.line}", f"> 引用说明\n{self.line}",
                     f"> 引用说明\n>\n{self.line}", f"段落说明\n{self.line}"):
            with self.subTest(body=body):
                self.assertEqual(self.confirm(body)["status"], "ignored")
        self.assertEqual(self.confirm(f"> 先前的说明\n\n{self.line}")["status"], "accepted")

    def test_fenced_and_indented_confirmation_is_ignored(self):
        for body in (f"```text\n\n{self.line}\n```", f"  ~~~~\n\n{self.line}\n ~~~",
                     f"    {self.line}", f"\t{self.line}", f" \t{self.line}",
                     f"````\n```\n\n{self.line}\n````"):
            with self.subTest(body=body):
                self.assertEqual(self.confirm(body)["status"], "ignored")
        body = f"~~~\n\n{self.line}\n~~~~\n\n{self.line}\n\n    {self.line}"
        self.assertEqual(self.confirm(body)["status"], "accepted")

    def test_mismatched_fingerprint_duplicates_and_extra_text_are_ignored(self):
        for body in ("确认发版 01234567", f"{self.line}\n\n{self.line}", f"{self.line} 同意",
                     f"说明\u2028{self.line}", f"{self.line}0"):
            with self.subTest(body=body):
                self.assertEqual(self.confirm(body)["status"], "ignored")

    def test_edited_nonowner_or_bot_comment_is_ignored(self):
        self.assertIn("编辑", self.confirm(self.line, last_edited_at="2026-11-24T00:00:00Z")["reason"])
        for user in ({"id": 22, "type": "User"}, {"id": 21, "type": "Bot"}):
            result = self.confirm(comment=self.comment(self.line, user=user))
            self.assertEqual(result["status"], "ignored")
            self.assertIn("所有者", result["reason"])

    def test_confirmation_requires_a_numeric_owner_id_and_eight_fingerprint_digits(self):
        comment = self.comment(self.line, user={"id": True, "type": "User"})
        self.assertEqual(self.confirm(comment=comment, owner_id=1)["status"], "ignored")
        self.assertEqual(self.confirm("确认发版 f123", fingerprint="f123")["status"], "ignored")

    def test_organization_stops_confirmation_and_resume(self):
        for result in (self.confirm(self.line, owner_type="Organization"),
                       self.resume("继续发版 2", owner_type="Organization")):
            self.assertEqual(result["status"], "stop")
            self.assertIn("组织", result["reason"])

    def test_new_checklist_invalidates_old_confirmation_even_with_same_fingerprint(self):
        for comment_id in (101, 102):
            with self.subTest(comment_id=comment_id):
                result = self.confirm(comment=self.comment(self.line, id=comment_id), checklist_comment_id=102)
                self.assertEqual(result["status"], "ignored")
                self.assertIn("最新清单", result["reason"])
        self.assertEqual(self.confirm(self.line, fingerprint="0" * 64)["status"], "ignored")

    def test_resume_accepts_interrupted_step_immediate_successor_or_omitted_step(self):
        for body, step in (("继续发版 2 从 install-local", "install-local"),
                           ("说明\n\n继续发版 2 从 verify-install", "verify-install"),
                           ("继续发版 2", "install-local")):
            with self.subTest(body=body):
                self.assertEqual(self.resume(body), {"status": "accepted", "reason": None, "step": step})
        self.assertEqual(self.resume("继续发版 2", interrupted_step="record")["step"], "record")
        for body in ("继续发版 2 从 await-release", "继续发版 2 从 record", "继续发版 2 从 unknown",
                     "继续发版 1 从 install-local"):
            with self.subTest(body=body):
                self.assertEqual(self.resume(body)["status"], "ignored")

    def test_resume_applies_same_line_edit_author_and_checklist_rules(self):
        for body in ("> 继续发版 2", "> 引用说明\n继续发版 2", "    继续发版 2",
                     "```\n继续发版 2\n```", "继续发版 2\n\n继续发版 2 从 verify-install"):
            with self.subTest(body=body):
                self.assertEqual(self.resume(body)["status"], "ignored")
        self.assertEqual(self.resume("继续发版 2", last_edited_at="edited")["status"], "ignored")
        self.assertEqual(self.resume("继续发版 2", checklist_comment_id=102)["status"], "ignored")
        nonowner = self.comment("继续发版 2", user={"id": 22, "type": "User"})
        self.assertEqual(self.resume(comment=nonowner)["status"], "ignored")
