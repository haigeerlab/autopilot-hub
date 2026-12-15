# autopilot-hub

[中文](README.md)

Central repository for haigeerlab's `autopilot v2` automated governance system, following the **Policy in Plugin, Config in Repo, Guard in GitHub/GitLab** architecture. It maintains the three-host plugin bundle, orthogonal config kernel, T4 anti-self-escalation CI guard, deterministic plugin release driver, and shared plugin-standard checks, all pinned by downstream repositories via 40-character commit SHAs.

- Plugin development standard: [docs/plugin-standard.md](docs/plugin-standard.md) (in Chinese)
- Authorization & responsibility boundaries: [docs/boundaries-and-auth.md](docs/boundaries-and-auth.md) (in Chinese)
- Legacy & retirement boundaries: [docs/legacy-boundaries.md](docs/legacy-boundaries.md) (in Chinese)

## Core Architecture & Capabilities

### 1. Single-File Governance & `strict-min` Merging (`core/config.py`)
- **Single-file cold start**: Repositories activate simply by having `.github/autopilot.yml` (or `.gitlab/autopilot.yml`, which locks `merge: human` in v2) with `enabled != false`, without requiring `.agent/config.json`. [Spec](spec/autopilot-config-v2.md)
- **`strict-min` tightening**: When `.agent/config.json` (`takeover` / `moduleTakeover`) is also present, effective permissions take the stricter bound of both sources and fail closed to human approval on invalid config or unspecified modules.
- **v2.1 minimal extensions**: Adds a 5-slot `skills` soft-routing table (guarded by `trustedRepos` + `origin/HEAD` three-tier trust verification), `checks.extra_verify[]`, and linked-worktree isolation policy reporting. [Spec](spec/autopilot-extensible-v21.md)

### 2. Three-Host Plugin & Lifecycle CLI (`plugins/autopilot/`)
[`plugins/autopilot/`](plugins/autopilot/.claude-plugin/plugin.json) packages the standalone plugin for Claude Code, Codex, and Antigravity (AGY) with an embedded `runtime/` requiring zero external checkouts:
- **`SessionStart` context injection**: Activates only when governance config exists and `enabled != false`, emitting a `<= 320`-byte pure-ASCII context pointing to the single-source discipline rules [`plugins/autopilot/rules/AGENTS.md`](plugins/autopilot/rules/AGENTS.md).
- **Plugin skills**: Cover day-to-day governance operations such as initialization, environment diagnostics, and teardown.
- **Plugin CLI (`plugins/autopilot/scripts/cli.py`)** ([Spec](spec/autopilot-plugin-cli.md)):
  - `init`: Writes governance YAML and caller workflows for `plugin` / `frontend` / `service` templates;
  - `doctor`: Audits governance config, 40-char Hub SHA pins across caller workflows, and host hook state;
  - `upgrade` / `sync-pin`: Previews or atomically updates 40-char Hub SHA pins across caller workflows against [standard-target.json](standard-target.json);
  - `teardown`: Removes managed governance config and workflows while preserving `.agent/config.json` by default;
  - `verify`: Read-only `--dry-run` plan by default; explicit `--execute` runs `checks.full` -> `extra_verify` sequentially;
  - `status`: Reports effective `takeover`, `skills`, and `worktree` summary;
  - `solo-release` (alias `release`): Runs the deterministic single-user plugin release pipeline.

### 3. GitHub Hard Gate & Shared Rules (`rules/` & `.github/workflows/`)
- **T4 anti-self-escalation guard (`t4-guard`)**: [`rules/t4_guard.py`](rules/t4_guard.py) and reusable workflow [`.github/workflows/t4-guard.yml`](.github/workflows/t4-guard.yml) ([caller example](examples/caller-t4-guard.yml)) evaluate `base_sha` governance config without running PR code, blocking unapproved T4 PRs or T4 PRs with `auto-merge` queued under `anti-mistake` (`/t4-approve <base_ref>:<head_sha12>` or maintainer `APPROVED` review) and `strict-separation` modes. [Spec](spec/t4-guard.md)
- **Shared rules & standard cards (`rules.yml`)**: [`.github/workflows/rules.yml`](.github/workflows/rules.yml) ([caller example](examples/caller-autopilot-rules.yml)) runs `local_paths.py`, `no_secrets.py`, `version_consistency.py`, `commit_format.py`, `chinese_commit.py`, `suppression_budget.py`, `workflow_audit.py`, and `zizmor`; companion scripts include `release_tag.py` ([caller example](examples/caller-release-tag.yml)), `frontmatter.py`, `check_bash32.py`, and [examples/caller-ci-standard.yml](examples/caller-ci-standard.yml).
- **Risk tiers, admission & degrade**: Retains [`risk/tiers.py`](risk/tiers.py) ([Slice 4](docs/spec/slice-4.md)), [`admission/`](admission/decide.py) ([Slice 7](docs/spec/slice-7.md)), [`degrade/`](degrade/run.py) ([Slice 2](docs/spec/slice-2.md)), and [`correction/cli.py`](correction/cli.py) ([Slice 6](docs/spec/slice-6.md)).

### 4. Deterministic `solo-release` & `WORKFLOW-LITE`
- **Generic plugin release driver**: `plugins/autopilot/scripts/cli.py solo-release` delegates to [`pipeline/drivers/plugin_driver.py`](pipeline/drivers/plugin_driver.py) ([Spec](spec/plugin-release-driver.md)) for preflight, preparation, annotated tag push, Release wait, and explicit CLI installation verification across all three hosts, with fallback to legacy `.github/autopr/interface.yml` 5+1 entries in [`pipeline/solo.py`](pipeline/solo.py). See [plugins/autopilot/references/maintainer-ops.md](plugins/autopilot/references/maintainer-ops.md) for maintainer operations.
- **`WORKFLOW-LITE` merge flow**: Low-risk PRs passing full local checks and independent Slot 3 read-only review (0 blocking) merge via native `gh pr merge <PR#> --auto --squash --delete-branch`; T4 changes touching `.github/workflows/`, release/versioning, permissions/tokens, or `risk.T4` paths are gated by `t4-guard` and require human approval.

## Quick Start

Initialize and inspect a target repository using the plugin CLI (`--confirm` is required to write files):

```sh
python3 -B <plugin-root>/scripts/cli.py init --repo . --confirm --json
python3 -B <plugin-root>/scripts/cli.py doctor --repo . --json
python3 -B <plugin-root>/scripts/cli.py status --repo . --json
```

Run validation suites locally:

```sh
bash scripts/validate.sh --quick   # Quick test selection for active changes
bash scripts/validate.sh           # Full suite before merge
```

## Constraints & Compatibility

- Python 3.9+ standard library only (compatible with macOS `/usr/bin/python3`) and Bash 3.2; zero runtime third-party dependencies.
- Public repository: never commit machine-local paths, usernames, or plaintext credentials; downstream callers pin this repository by 40-char commit SHA.
- Legacy v1 local orchestration and standalone checkup engines have been retired in the v2 convergence (see [docs/legacy-boundaries.md](docs/legacy-boundaries.md) and [CHANGELOG.md](CHANGELOG.md)); see [spec/CAPABILITY-MAP.md](spec/CAPABILITY-MAP.md) for the active capability map.

## License

[MIT](LICENSE)
