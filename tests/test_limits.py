"""Kernel release caps and conservative policy loading."""
import copy
import json
import os
from pathlib import Path
import tempfile
import unittest

from pipeline import limits
from pipeline.limits import effective_level, load_limits
from pipeline.model import LEVELS, resolve
from pipeline.release_gate import canonical_repo


OWN = ["haigeerlab/spec-guard-plugin", "haigeerlab/module-crew",
       "haigeerlab/delegate-plugin", "haigeerlab/agent-relay"]
POLICY = {"schema": "autopilot.release-limits/v1", "pipeline_own": OWN,
          "repo_caps": {"haigeerlab/kb-plugin": "auto-confirm"},
          "sandbox_repos": ["haigeerlab/autopilot-sandbox"]}


def pipeline(category="sandbox"):
    return {"template": "example", "class": category, "rollback": True,
            "steps": [{"id": "publish"}, {"id": "rollback"}]}


class ReleaseLimitsTest(unittest.TestCase):
    def test_hub_policy_and_default_path_do_not_depend_on_checkout(self):
        original = Path.cwd()
        with tempfile.TemporaryDirectory() as directory:
            try:
                os.chdir(directory)
                policy = load_limits()
                self.assertIsNotNone(policy)
                self.assertEqual(policy["schema"], limits.V2_SCHEMA)
                for key in ("pipeline_own", "repo_caps", "sandbox_repos"):
                    self.assertEqual(policy[key], POLICY[key])
                self.assertEqual(len(policy["release_repos"]), len(limits.BUILTIN_RELEASE_REPOS))
                self.assertEqual(limits.release_repos(policy), limits.BUILTIN_RELEASE_REPOS)
                self.assertEqual(policy["authorized_cap"], "auto-confirm")
                creators = policy["release_creator"]
                self.assertIsInstance(creators, dict)
                for repo, creator in creators.items():
                    self.assertRegex(repo, r"^[\w.-]+/[\w.-]+$")
                    self.assertIsInstance(creator, str)
                verified = policy["verified_tag_rulesets"]
                self.assertIsInstance(verified, dict)
                for repo, ids in verified.items():
                    self.assertTrue(ids and all(type(rid) is int and rid > 0 for rid in ids))
                    self.assertEqual(limits.verified_tag_rulesets(repo, policy), frozenset(ids))
            finally:
                os.chdir(original)

    def test_all_own_plugins_are_capped_regardless_of_template(self):
        for repo in OWN:
            for raw in LEVELS:
                with self.subTest(repo=repo, raw=raw):
                    level, reason = effective_level(repo, raw, pipeline(), POLICY)
                    self.assertEqual(level, raw if raw in ("human", "prepare") else "prepare")
                    if raw in ("human", "prepare"):
                        self.assertIsNone(reason)
                    else:
                        self.assertIn(repo.split("/")[1], reason)
                        self.assertIn("流水线自用插件", reason)
                        self.assertIn("prepare", reason)
                        self.assertIn(raw, reason)

    def test_repository_name_case_cannot_bypass_own_plugin_cap(self):
        level, reason = effective_level("Haigeerlab/Delegate-Plugin", "auto", pipeline(), POLICY)
        self.assertEqual(level, "prepare")
        self.assertIn("流水线自用插件", reason)

    def test_other_classes_cannot_auto_release(self):
        for category in ("plugin", "npm"):
            level, reason = effective_level("haigeerlab/other", "auto", pipeline(category), POLICY)
            self.assertEqual(level, "auto-confirm")
            self.assertIn("auto-confirm", reason)

    def test_kb_plugin_cannot_bypass_repo_cap_with_template(self):
        for category in ("sandbox", "site"):
            with self.subTest(category=category):
                value = resolve({"extends": "sandbox"}) if category == "sandbox" else pipeline(category)
                level, reason = effective_level("Haigeerlab/KB-Plugin", "auto", value, POLICY)
                self.assertEqual(level, "auto-confirm")
                self.assertIn("仓库上限", reason)
                if category == "sandbox":
                    self.assertIn("sandbox 模板只给沙盒仓库", reason)

    def test_sandbox_template_only_grants_auto_to_sandbox_repositories(self):
        value = resolve({"extends": "sandbox"})
        level, reason = effective_level("haigeerlab/other", "auto", value, POLICY)
        self.assertEqual(level, "auto-confirm")
        self.assertIn("sandbox 模板只给沙盒仓库", reason)
        self.assertEqual(effective_level("Haigeerlab/Autopilot-Sandbox", "auto", value, POLICY),
                         ("auto", None))

    def test_repo_caps_apply_the_stricter_level(self):
        repo = "haigeerlab/autopilot-sandbox"
        for category in ("site", "sandbox"):
            for cap in LEVELS:
                policy = dict(POLICY, repo_caps={repo: cap})
                for raw in LEVELS:
                    with self.subTest(category=category, cap=cap, raw=raw):
                        level, reason = effective_level(repo, raw, pipeline(category), policy)
                        self.assertEqual(level, min((raw, cap), key=LEVELS.index))
                        if LEVELS.index(raw) > LEVELS.index(cap):
                            self.assertIn("仓库上限", reason)
                        else:
                            self.assertIsNone(reason)

    def test_repo_cap_auto_does_not_bypass_auto_requirements(self):
        repo = "haigeerlab/other"
        policy = dict(POLICY, repo_caps={repo: "auto"})
        for value in (pipeline(), pipeline("plugin"), dict(pipeline("site"), rollback=False)):
            with self.subTest(value=value):
                self.assertEqual(effective_level(repo, "auto", value, policy)[0], "auto-confirm")

    def test_case_variant_repo_caps_take_the_stricter_cap(self):
        policy = dict(POLICY, repo_caps={"haigeerlab/kb-plugin": "prepare",
                                        "Haigeerlab/KB-Plugin": "auto"})
        self.assertEqual(effective_level("HAIGEERLAB/KB-PLUGIN", "auto", pipeline("site"),
                                         policy)[0], "prepare")

    def test_auto_needs_allowed_class_true_rollback_and_rollback_step(self):
        for category in ("site", "sandbox"):
            repo = "haigeerlab/autopilot-sandbox" if category == "sandbox" else "haigeerlab/other"
            for identifier in ("rollback", "rollback-check"):
                value = pipeline(category)
                value["steps"][-1]["id"] = identifier
                with self.subTest(category=category, identifier=identifier):
                    self.assertEqual(effective_level(repo, "auto", value, POLICY),
                                     ("auto", None))
            for change in ({"rollback": False}, {"rollback": None}, {"rollback": "true"},
                           {"steps": [{"id": "publish"}]}, {"steps": []}):
                value = dict(pipeline(category), **change)
                with self.subTest(category=category, change=change):
                    level, reason = effective_level(repo, "auto", value, POLICY)
                    self.assertEqual(level, "auto-confirm")
                    self.assertTrue(reason)
            value = pipeline(category)
            del value["rollback"]
            self.assertEqual(effective_level(repo, "auto", value, POLICY)[0],
                             "auto-confirm")

    def test_lower_levels_are_never_promoted(self):
        for category in ("plugin", "site", "sandbox"):
            for raw in LEVELS[:-1]:
                self.assertEqual(effective_level("haigeerlab/other", raw, pipeline(category), POLICY),
                                 (raw, None))

    def test_removed_rollback_steps_in_resolved_pipeline_prevent_auto(self):
        value = resolve({"extends": "sandbox", "remove": ["rollback", "rollback-check"]})
        self.assertEqual(effective_level("haigeerlab/autopilot-sandbox", "auto", value, POLICY)[0],
                         "auto-confirm")

    def test_policy_allowlist_is_used_and_inputs_are_not_mutated(self):
        policy = dict(POLICY, sandbox_repos=[])
        value = pipeline()
        before = copy.deepcopy((policy, value))
        self.assertEqual(effective_level("haigeerlab/autopilot-sandbox", "auto", value, policy)[0],
                         "auto-confirm")
        self.assertEqual((policy, value), before)

    def test_unreadable_policy_caps_at_prepare_with_explanation(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release-limits.json"
            for content in (None, b"{", b"\xff", b"[]", b"null",
                            b'{"schema": "unknown", "pipeline_own": [], "repo_caps": {}, "sandbox_repos": []}',
                            b'{"schema": "autopilot.release-limits/v1"}'):
                with self.subTest(content=content):
                    if content is not None:
                        path.write_bytes(content)
                    policy = load_limits(path)
                    for raw in LEVELS:
                        level, reason = effective_level("haigeerlab/other", raw, pipeline(), policy)
                        self.assertEqual(level, raw if raw in ("human", "prepare") else "prepare")
                        if raw in ("human", "prepare"):
                            self.assertIsNone(reason)
                        else:
                            self.assertIn("release-limits.json", reason)
                            self.assertIn("prepare", reason)
            self.assertIsNone(load_limits(directory))

    def test_unreadable_policy_with_human_level_has_no_explanation(self):
        self.assertEqual(effective_level("haigeerlab/other", "human", pipeline(), None),
                         ("human", None))

    def test_invalid_policy_lists_also_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release-limits.json"
            for changes in ({"pipeline_own": "haigeerlab/other"}, {"pipeline_own": [None]},
                            {"repo_caps": []}, {"repo_caps": None},
                            {"repo_caps": {"haigeerlab/other": "unknown"}},
                            {"repo_caps": {"haigeerlab/other": []}},
                            {"repo_caps": {"": "auto"}},
                            {"sandbox_repos": "haigeerlab/other"}, {"sandbox_repos": [None]},
                            {"sandbox_repos": [[]]}, {"sandbox_repos": [" "]}):
                with self.subTest(changes=changes):
                    path.write_text(json.dumps(dict(POLICY, **changes)), encoding="utf-8")
                    level, reason = effective_level("haigeerlab/other", "auto", pipeline(),
                                                    load_limits(path))
                    self.assertEqual(level, "prepare")
                    self.assertTrue(reason)

    def test_missing_new_policy_keys_fail_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release-limits.json"
            for key in ("repo_caps", "sandbox_repos"):
                policy = dict(POLICY)
                del policy[key]
                path.write_text(json.dumps(policy), encoding="utf-8")
                with self.subTest(key=key):
                    self.assertIsNone(load_limits(path))


class AuthorizedCapTest(unittest.TestCase):
    v2 = dict(POLICY, schema="autopilot.release-limits/v2",
              release_repos=["Haigeerlab/Delegate-Plugin", "haigeerlab/autopilot-sandbox"])

    def load_policy(self, policy):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "release-limits.json"
            path.write_text(json.dumps(policy), encoding="utf-8")
            return load_limits(path)

    def test_explicit_false_matches_default(self):
        v2 = dict(self.v2, authorized_cap="auto-confirm", repo_caps={OWN[0]: "human", **POLICY["repo_caps"]})
        for policy in (None, POLICY, v2):
            for repo, value in ((OWN[0], pipeline()), ("Haigeerlab/KB-Plugin", pipeline("site")),
                                ("haigeerlab/autopilot-sandbox", pipeline()), ("haigeerlab/other", pipeline())):
                for raw in LEVELS:
                    with self.subTest(policy=policy, repo=repo, raw=raw):
                        self.assertEqual(effective_level(repo, raw, value, policy, authorized=False),
                                         effective_level(repo, raw, value, policy))
        self.assertEqual(effective_level(OWN[0], "auto", pipeline(), v2),
                         effective_level(OWN[0], "auto", pipeline(), POLICY))

    def test_authorized_v2_uses_file_cap_and_explains_relaxation(self):
        policy = self.load_policy(dict(self.v2, authorized_cap="auto-confirm"))
        for raw in ("auto", "auto-confirm"):
            with self.subTest(raw=raw):
                level, reason = effective_level("HAIGEERLAB/DELEGATE-PLUGIN", raw, pipeline(), policy,
                                                authorized=True)
                self.assertEqual(level, "auto-confirm")
                self.assertIn("release-limits.json", reason)
                self.assertIn("authorized_cap", reason)
        self.assertEqual(effective_level(OWN[0], "human", pipeline(), policy, authorized=True), ("human", None))

    def test_relaxation_requires_v2_cap_and_boolean_authorization(self):
        for policy, authorized in ((self.v2, True), (dict(POLICY, authorized_cap="auto-confirm"), True),
                                   (dict(self.v2, authorized_cap="auto-confirm"), False),
                                   (dict(self.v2, authorized_cap="auto-confirm"), 1)):
            with self.subTest(policy=policy, authorized=authorized):
                self.assertEqual(effective_level(OWN[0], "auto", pipeline(), self.load_policy(policy),
                                                 authorized=authorized),
                                 effective_level(OWN[0], "auto", pipeline(), POLICY))

    def test_repo_caps_still_take_the_lower_level_after_relaxation(self):
        repo = OWN[0]
        policy = dict(self.v2, authorized_cap="auto-confirm", repo_caps={repo: "prepare", repo.upper(): "auto"})
        level, reason = effective_level(repo, "auto-confirm", pipeline(), policy, authorized=True)
        self.assertEqual(level, "prepare")
        self.assertIn("仓库上限", reason)

    def test_authorization_does_not_change_kb_cap(self):
        policy = dict(self.v2, authorized_cap="auto-confirm")
        for category in ("plugin", "sandbox", "site"):
            with self.subTest(category=category):
                self.assertEqual(effective_level("Haigeerlab/KB-Plugin", "auto", pipeline(category), policy,
                                                 authorized=True),
                                 effective_level("Haigeerlab/KB-Plugin", "auto", pipeline(category), POLICY))

    def test_loads_v2_with_optional_fields_omitted_or_present(self):
        self.assertEqual(self.load_policy(self.v2), self.v2)
        policy = dict(self.v2, authorized_cap="auto-confirm",
                      release_creator={"haigeerlab/spec-guard-plugin": "local",
                                       "haigeerlab/autopilot-sandbox": "workflow"})
        self.assertEqual(self.load_policy(policy), policy)

    def test_rejects_invalid_v2_policies(self):
        for key in ("release_repos", "pipeline_own", "repo_caps", "sandbox_repos"):
            with self.subTest(missing=key):
                policy = dict(self.v2)
                del policy[key]
                self.assertIsNone(self.load_policy(policy))
        for changes in ({"authorized_cap": "auto"}, {"authorized_cap": "prepare"}, {"authorized_cap": None},
                        {"release_repos": []}, {"release_repos": "haigeerlab/other"}, {"release_repos": [None]},
                        {"release_repos": [" "]}, {"release_creator": []}, {"release_creator": None},
                        {"release_creator": {"haigeerlab/other": True}}, {"release_creator": {"other": "local"}},
                        {"pipeline_own": [1]}, {"repo_caps": {"haigeerlab/other": "unknown"}},
                        {"sandbox_repos": "haigeerlab/other"}):
            with self.subTest(changes=changes):
                self.assertIsNone(self.load_policy(dict(self.v2, **changes)))

    def test_release_repos_selects_v2_or_built_in_and_matches_case_insensitively(self):
        broken_v2 = self.load_policy(dict(self.v2, authorized_cap="auto"))
        for policy in (None, POLICY, broken_v2):
            with self.subTest(policy=policy):
                repos = limits.release_repos(policy)
                self.assertEqual(repos, set(OWN) | {"haigeerlab/kb-plugin", "haigeerlab/autopilot-sandbox"})
                self.assertIn(canonical_repo("HAIGEERLAB/KB-PLUGIN"), repos)
        repos = limits.release_repos(self.load_policy(self.v2))
        self.assertEqual(repos, {"haigeerlab/delegate-plugin", "haigeerlab/autopilot-sandbox"})
        self.assertIn(canonical_repo("HAIGEERLAB/DELEGATE-PLUGIN"), repos)
        self.assertNotIn(canonical_repo("HAIGEERLAB/KB-PLUGIN"), repos)

    def test_verified_tag_rulesets_validation_and_lookup(self):
        policy = self.load_policy(dict(
            self.v2,
            verified_tag_rulesets={"Haigeerlab/Delegate-Plugin": [28630640, 29011923]},
        ))
        self.assertIsNotNone(policy)
        self.assertEqual(limits.verified_tag_rulesets("haigeerlab/delegate-plugin", policy),
                         frozenset({28630640, 29011923}))
        self.assertEqual(limits.verified_tag_rulesets("haigeerlab/other", policy), frozenset())
        self.assertEqual(limits.verified_tag_rulesets("haigeerlab/delegate-plugin", None), frozenset())
        self.assertEqual(limits.verified_tag_rulesets("haigeerlab/delegate-plugin", POLICY), frozenset())
        for bad in (
            {"verified_tag_rulesets": []},
            {"verified_tag_rulesets": {"bad": [1]}},
            {"verified_tag_rulesets": {"haigeerlab/delegate-plugin": []}},
            {"verified_tag_rulesets": {"haigeerlab/delegate-plugin": [0]}},
            {"verified_tag_rulesets": {"haigeerlab/delegate-plugin": [-1]}},
            {"verified_tag_rulesets": {"haigeerlab/delegate-plugin": [True]}},
            {"verified_tag_rulesets": {"haigeerlab/delegate-plugin": ["28630640"]}},
        ):
            with self.subTest(bad=bad):
                self.assertIsNone(self.load_policy(dict(self.v2, **bad)))


if __name__ == "__main__":
    unittest.main()
