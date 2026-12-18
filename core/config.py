"""Configuration parser and takeover resolver for autopilot v2.

Stdlib only; supports Python 3.9+.
Parses `.github/autopilot.yml` (or `.gitlab/autopilot.yml`) exclusively through
`checkup.yamlsub` (fail-loud on duplicate keys, anchors, tabs, or invalid syntax),
enforces `enabled: false` precedence, supports single-file governance cold start when
`.agent/config.json` is absent while preserving strict-min takeover merging when `.agent/config.json`
exists, `migration_mode` equivalence verification, and legacy `.github/autopr/*` fallback.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from checkup import yamlsub

GOVERNANCE_FILES = {"github": ".github/autopilot.yml", "gitlab": ".gitlab/autopilot.yml"}
LEGACY_RISK_FILES = (".github/autopr/risk-tiers.yml", ".github/autopr/risk-tiers.json")
LEGACY_INTERFACE_FILE = ".github/autopr/interface.yml"

VALID_PROFILES = ("lite", "managed")
VALID_FORGES = ("github", "gitlab", "local")
VALID_TEMPLATES = ("plugin", "frontend", "service", "content", "contract", "generic")
VALID_T4_MODES = ("anti-mistake", "strict-separation")
VALID_RELEASE_MODES = ("solo", "none")
VALID_RELEASE_DRIVERS = ("plugin", "custom")
ALLOWED_RELEASE_HOOKS = ("impact", "pre_prepare", "post_install_verify")

DESIGN_ORDER = ("human", "reviewer")
MERGE_ORDER = ("human", "auto")
RELEASE_ORDER = ("human", "prepare", "auto-confirm", "auto")
GOV_RELEASE_ALLOWED = ("human", "prepare", "auto-confirm")

PRESETS = {
    "none": {"design": "human", "merge": "human", "release": "human"},
    "plan": {"design": "human", "merge": "human", "release": "human"},
    "design": {"design": "reviewer", "merge": "human", "release": "human"},
    "merge": {"design": "reviewer", "merge": "auto", "release": "human"},
    "autopilot": {"design": "reviewer", "merge": "auto", "release": "auto-confirm"},
}

TOP_KEYS = {
    "version", "enabled", "migration_mode", "profile", "forge", "template",
    "takeover", "t4_policy", "checks", "risk", "release", "skills",
}
TAKEOVER_KEYS = {"design", "merge", "release"}
T4_POLICY_KEYS = {"mode", "allowed_approvers"}
CHECKS_KEYS = {"full", "quick", "extra_verify"}
RISK_KEYS = {"T0", "T1", "T2", "T3", "T4"}
RELEASE_KEYS = {
    "mode", "driver", "pluginDir", "pluginName", "marketplace",
    "manifests", "interfaceJson", "hooks",
}

SKILL_SLOTS = ("intake", "plan_heavy", "verify_review", "deliver_report", "retrospect")
SKILL_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._:-]{0,47}\Z")
MAX_SKILLS_PER_SLOT = 3
MAX_EXTRA_VERIFY = 10
MAX_EXTRA_VERIFY_LEN = 256
VALID_WORKTREE_MODES = ("on-conflict", "always", "off")
DEFAULT_WORKTREE_MODE = "on-conflict"
WORKTREE_KEYS = {"mode", "root"}
CONSTRAINTS_FILENAME = "CONSTRAINTS.md"

_BASE_DEFAULT_SKILLS = {
    "intake": ["kb:ask"],
    "plan_heavy": ["spec-guard"],
    "verify_review": ["delegate:review"],
    "deliver_report": [],
    "retrospect": ["kb:save"],
}
DEFAULT_SKILLS_BY_TEMPLATE = {
    "plugin": {**_BASE_DEFAULT_SKILLS, "deliver_report": ["oil-diff"]},
    "frontend": {**_BASE_DEFAULT_SKILLS, "deliver_report": ["oil-diff"]},
    "service": dict(_BASE_DEFAULT_SKILLS),
    "content": dict(_BASE_DEFAULT_SKILLS),
    "contract": dict(_BASE_DEFAULT_SKILLS),
}
DEFAULT_SKILLS_FALLBACK = dict(_BASE_DEFAULT_SKILLS)


def empty_skills() -> dict[str, list[str]]:
    """Return all 5 skill slots initialized to empty lists."""
    return {slot: [] for slot in SKILL_SLOTS}


def default_skills_for_template(template: str) -> dict[str, list[str]]:
    """Return a fresh copy of the default skills pointer table for `template`."""
    base = DEFAULT_SKILLS_BY_TEMPLATE.get(template, DEFAULT_SKILLS_FALLBACK)
    return {slot: list(base[slot]) for slot in SKILL_SLOTS}


class ConfigError(ValueError):
    """Raised when governance or local configuration is invalid or conflicting."""


def _human_takeover() -> dict[str, str]:
    return {"design": "human", "merge": "human", "release": "human"}


def _min_dim(a: str, b: str, order: tuple[str, ...]) -> str:
    ia = order.index(a) if a in order else 0
    ib = order.index(b) if b in order else 0
    return order[min(ia, ib)]


def _expand_takeover_value(value: Any, *, allow_release_auto: bool = True) -> dict[str, str] | None:
    if isinstance(value, str):
        if value in PRESETS:
            return dict(PRESETS[value])
        return None
    if not isinstance(value, dict):
        return None
    out = _human_takeover()
    if "preset" in value:
        pval = value["preset"]
        if isinstance(pval, str) and pval in PRESETS:
            out.update(PRESETS[pval])
        else:
            return None
    for key, val in value.items():
        if key == "preset":
            continue
        if key == "design":
            if val not in DESIGN_ORDER:
                return None
            out["design"] = val
        elif key == "merge":
            if val not in MERGE_ORDER:
                return None
            out["merge"] = val
        elif key == "release":
            allowed = RELEASE_ORDER if allow_release_auto else GOV_RELEASE_ALLOWED
            if val not in allowed:
                return None
            out["release"] = val
        elif key in ("spec", "plan"):
            # Legacy v1 keys ignored on flow v2 per spec-guard contract
            continue
        else:
            return None
    return out


def load_local_agent_config(root: str | Path) -> tuple[dict[str, Any], bool]:
    """Read `.agent/config.json`; return `(data, valid)` without raising on absent/corrupt."""
    cfg_path = Path(root) / ".agent" / "config.json"
    if not cfg_path.is_file():
        return {}, True
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}, False
    if not isinstance(data, dict):
        return {}, False
    return data, True


def resolve_spec_guard_takeover(root: str | Path, module: str | None = None) -> tuple[dict[str, str], str]:
    """Compute spec-guard side takeover `SG(m)` aligned with `project_config.py`."""
    data, valid = load_local_agent_config(root)
    if not valid:
        return _human_takeover(), "default (config invalid)"

    base_raw = data.get("takeover")
    if base_raw is None:
        base = _human_takeover()
        base_src = "default"
    else:
        parsed = _expand_takeover_value(base_raw, allow_release_auto=True)
        if parsed is None:
            return _human_takeover(), "default (takeover invalid)"
        base = parsed
        base_src = "takeover"

    if module:
        mod_map = data.get("moduleTakeover")
        if mod_map is not None:
            if not isinstance(mod_map, dict):
                return _human_takeover(), "default (moduleTakeover invalid)"
            if module in mod_map:
                mod_parsed = _expand_takeover_value(mod_map[module], allow_release_auto=True)
                if mod_parsed is None:
                    return base, f"{base_src} (moduleTakeover invalid)"
                return mod_parsed, "moduleTakeover"

    return base, base_src


def _require_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} 必须为非空字符串")
    return value.strip()


def _require_str_list(value: Any, label: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(x, str) and x.strip() for x in value):
        raise ConfigError(f"{label} 必须为非空字符串列表")
    return [x.strip() for x in value]


def _check_keys(mapping: dict[str, Any], allowed: set[str], label: str) -> None:
    unknown = sorted(set(mapping.keys()) - allowed)
    if unknown:
        raise ConfigError(f"{label} 存在未知字段：{', '.join(unknown)}")


def _validate_governance_schema(raw: Any, forge_from_path: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ConfigError("治理配置文件根对象必须为 YAML 映射")
    _check_keys(raw, TOP_KEYS, "治理配置")

    if raw.get("version") != 1:
        raise ConfigError("治理配置 version 必须为 1")

    enabled = raw.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError("enabled 必须为布尔值")

    migration_mode = raw.get("migration_mode", False)
    if not isinstance(migration_mode, bool):
        raise ConfigError("migration_mode 必须为布尔值")

    profile = raw.get("profile", "lite")
    if profile not in VALID_PROFILES:
        raise ConfigError(f"profile 非法：{profile!r}，仅支持 {VALID_PROFILES}")

    forge = raw.get("forge", forge_from_path)
    if forge not in VALID_FORGES:
        raise ConfigError(f"forge 非法：{forge!r}，仅支持 {VALID_FORGES}")
    if forge != forge_from_path and not (forge == "local" and forge_from_path == "github"):
        raise ConfigError(f"配置文件路径对应 {forge_from_path}，但 forge 声明为 {forge}")

    template = raw.get("template", "plugin")
    if template not in VALID_TEMPLATES:
        raise ConfigError(f"template 非法：{template!r}，仅支持 {VALID_TEMPLATES}")

    # takeover
    tk_raw = raw.get("takeover") or {}
    if not isinstance(tk_raw, dict):
        raise ConfigError("takeover 必须为映射")
    _check_keys(tk_raw, TAKEOVER_KEYS, "takeover")
    design = tk_raw.get("design", "human")
    merge = tk_raw.get("merge", "human")
    release = tk_raw.get("release", "human")
    if design not in DESIGN_ORDER:
        raise ConfigError(f"takeover.design 非法：{design!r}")
    if merge not in MERGE_ORDER:
        raise ConfigError(f"takeover.merge 非法：{merge!r}")
    if release == "auto":
        raise ConfigError("v2.0 治理配置禁止设置 takeover.release: auto（保留枚举）")
    if release not in GOV_RELEASE_ALLOWED:
        raise ConfigError(f"takeover.release 非法：{release!r}")
    if forge == "gitlab" and merge != "human":
        raise ConfigError("v2.0 下 forge: gitlab 强制仅支持 manual-only（takeover.merge 必须为 human）")
    if forge == "local" and merge != "human":
        raise ConfigError("v2.0 下 forge: local 强制仅支持 manual-only（takeover.merge 必须为 human）")

    # t4_policy
    t4_raw = raw.get("t4_policy") or {}
    if not isinstance(t4_raw, dict):
        raise ConfigError("t4_policy 必须为映射")
    _check_keys(t4_raw, T4_POLICY_KEYS, "t4_policy")
    t4_mode = t4_raw.get("mode", "anti-mistake")
    if t4_mode not in VALID_T4_MODES:
        raise ConfigError(f"t4_policy.mode 非法：{t4_mode!r}")
    approvers_raw = t4_raw.get("allowed_approvers", [])
    approvers = _require_str_list(approvers_raw, "t4_policy.allowed_approvers") if approvers_raw else []
    if not isinstance(approvers_raw, list):
        raise ConfigError("t4_policy.allowed_approvers 必须为列表")
    if t4_mode == "strict-separation" and not approvers:
        raise ConfigError("strict-separation 模式必须配置非空的 t4_policy.allowed_approvers")

    # checks
    chk_raw = raw.get("checks") or {}
    if not isinstance(chk_raw, dict):
        raise ConfigError("checks 必须为映射")
    _check_keys(chk_raw, CHECKS_KEYS, "checks")
    checks: dict[str, Any] = {}
    if "full" in chk_raw:
        checks["full"] = _require_str(chk_raw["full"], "checks.full")
    if "quick" in chk_raw:
        checks["quick"] = _require_str(chk_raw["quick"], "checks.quick")
    extra_verify: list[str] = []
    if "extra_verify" in chk_raw:
        ev_raw = chk_raw["extra_verify"]
        if not isinstance(ev_raw, list):
            raise ConfigError("checks.extra_verify 必须为字符串列表")
        if len(ev_raw) > MAX_EXTRA_VERIFY:
            raise ConfigError(f"checks.extra_verify 最多 {MAX_EXTRA_VERIFY} 条")
        for idx, item in enumerate(ev_raw):
            if not isinstance(item, str):
                raise ConfigError(f"checks.extra_verify[{idx}] 必须为字符串")
            if "\n" in item or "\r" in item:
                raise ConfigError(f"checks.extra_verify[{idx}] 不能包含换行符")
            cleaned = item.strip()
            if not cleaned:
                raise ConfigError(f"checks.extra_verify[{idx}] 不能为空")
            if len(cleaned) > MAX_EXTRA_VERIFY_LEN:
                raise ConfigError(f"checks.extra_verify[{idx}] 超过 {MAX_EXTRA_VERIFY_LEN} 字符限制")
            extra_verify.append(cleaned)
    checks["extra_verify"] = extra_verify

    # skills
    skills_raw = raw.get("skills")
    skills = default_skills_for_template(template)
    if skills_raw is not None:
        if not isinstance(skills_raw, dict):
            raise ConfigError("skills 必须为映射")
        _check_keys(skills_raw, set(SKILL_SLOTS), "skills")
        for slot, items_raw in skills_raw.items():
            if not isinstance(items_raw, list):
                raise ConfigError(f"skills.{slot} 必须为字符串列表")
            if len(items_raw) > MAX_SKILLS_PER_SLOT:
                raise ConfigError(f"skills.{slot} 最多允许 {MAX_SKILLS_PER_SLOT} 项")
            validated_items: list[str] = []
            for item in items_raw:
                if not isinstance(item, str) or not SKILL_NAME_RE.fullmatch(item):
                    raise ConfigError(f"skills.{slot} 包含非法 Skill 标识符：{item!r}")
                validated_items.append(item)
            skills[slot] = validated_items

    # risk
    risk_raw = raw.get("risk") or {}
    if not isinstance(risk_raw, dict):
        raise ConfigError("risk 必须为映射")
    _check_keys(risk_raw, RISK_KEYS, "risk")
    risk: dict[str, list[str]] = {}
    for tier in RISK_KEYS:
        if tier in risk_raw:
            risk[tier] = _require_str_list(risk_raw[tier], f"risk.{tier}") if risk_raw[tier] else []
            if not isinstance(risk_raw[tier], list):
                raise ConfigError(f"risk.{tier} 必须为列表")

    # release
    rel_raw = raw.get("release") or {}
    if not isinstance(rel_raw, dict):
        raise ConfigError("release 必须为映射")
    _check_keys(rel_raw, RELEASE_KEYS, "release")
    rel_mode = rel_raw.get("mode", "none")
    if rel_mode not in VALID_RELEASE_MODES:
        raise ConfigError(f"release.mode 非法：{rel_mode!r}")
    rel_driver = rel_raw.get("driver", "plugin" if rel_mode == "solo" else "custom")
    if rel_driver not in VALID_RELEASE_DRIVERS:
        raise ConfigError(f"release.driver 非法：{rel_driver!r}")

    hooks_raw = rel_raw.get("hooks") or {}
    if not isinstance(hooks_raw, dict):
        raise ConfigError("release.hooks 必须为映射")
    _check_keys(hooks_raw, set(ALLOWED_RELEASE_HOOKS), "release.hooks")
    hooks = {}
    for hk, hv in hooks_raw.items():
        if not isinstance(hv, str):
            raise ConfigError(f"release.hooks.{hk} 必须为字符串")
        if hv.strip():
            hooks[hk] = hv.strip()

    release_out: dict[str, Any] = {
        "mode": rel_mode,
        "driver": rel_driver,
        "hooks": hooks,
    }
    if rel_mode == "solo" and rel_driver == "plugin":
        plugin_dir = _require_str(rel_raw.get("pluginDir"), "release.pluginDir")
        release_out["pluginDir"] = plugin_dir
        release_out["pluginName"] = (
            _require_str(rel_raw["pluginName"], "release.pluginName")
            if rel_raw.get("pluginName")
            else Path(plugin_dir).name
        )
        if rel_raw.get("marketplace"):
            release_out["marketplace"] = _require_str(rel_raw["marketplace"], "release.marketplace")
        manifests_raw = rel_raw.get("manifests")
        release_out["manifests"] = _require_str_list(manifests_raw, "release.manifests")
        if rel_raw.get("interfaceJson"):
            release_out["interfaceJson"] = _require_str(rel_raw["interfaceJson"], "release.interfaceJson")

    return {
        "version": 1,
        "enabled": enabled,
        "migration_mode": migration_mode,
        "profile": profile,
        "forge": forge,
        "template": template,
        "takeover": {"design": design, "merge": merge, "release": release},
        "t4_policy": {"mode": t4_mode, "allowed_approvers": approvers},
        "checks": checks,
        "risk": risk,
        "release": release_out,
        "skills": skills,
    }


def _read_legacy_risk(root: Path) -> dict[str, Any] | None:
    yml = root / LEGACY_RISK_FILES[0]
    js = root / LEGACY_RISK_FILES[1]
    if yml.is_file():
        data = yamlsub.load(yml)
        if not isinstance(data, dict):
            raise ConfigError("旧 risk-tiers.yml 必须为映射")
        return data
    if js.is_file():
        data = json.loads(js.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ConfigError("旧 risk-tiers.json 必须为 JSON 对象")
        return data
    return None


def _read_legacy_interface(root: Path) -> dict[str, Any] | None:
    iface = root / LEGACY_INTERFACE_FILE
    if not iface.is_file():
        return None
    data = yamlsub.load(iface)
    if not isinstance(data, dict):
        raise ConfigError("旧 interface.yml 必须为映射")
    return data


def _normalize_legacy_risk_tiers(legacy_risk: dict[str, Any]) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for key, val in legacy_risk.items():
        tier = key[:-6] if key.endswith("_paths") else key
        if tier in RISK_KEYS and isinstance(val, list):
            out.setdefault(tier, []).extend(str(x).strip() for x in val)
    return out


def verify_migration_equivalence(
    gov: dict[str, Any],
    legacy_risk: dict[str, Any] | None,
    legacy_iface: dict[str, Any] | None,
) -> None:
    """Assert 100% equivalence between new governance YAML and legacy `.github/autopr/*`."""
    if legacy_risk is not None:
        from risk import tiers as rt
        tpl = rt.load_templates()
        new_cfg = risk_config_from_governance(gov)
        old_layer_list, old_cat, old_default = rt.layers(tpl, legacy_risk, [])
        new_layer_list, new_cat, new_default = rt.layers(tpl, new_cfg, [])
        if old_cat != new_cat or old_default != new_default:
            raise ConfigError(
                f"migration_mode 等价校验失败：有效风险类别/默认档位变化 ({old_cat}/{old_default} -> {new_cat}/{new_default})"
            )
        old_paths = rt.risk_paths(tpl, legacy_risk)
        new_paths = rt.risk_paths(tpl, new_cfg)
        for t in ("T3", "T4"):
            if old_paths.get(t, []) != new_paths.get(t, []):
                raise ConfigError(
                    f"migration_mode 等价校验失败：有效 {t} 路径与旧配置不一致 ({new_paths.get(t)} != {old_paths.get(t)})"
                )
        old_cat_rules = tpl.get("categories", {}).get(old_cat) or {}
        new_cat_rules = tpl.get("categories", {}).get(new_cat) or {}
        if old_cat_rules != new_cat_rules:
            raise ConfigError("migration_mode 等价校验失败：模板类别规则变化")
        old_tiers = _normalize_legacy_risk_tiers(legacy_risk)
        for tier in RISK_KEYS:
            if old_tiers.get(tier, []) != gov["risk"].get(tier, []):
                raise ConfigError(
                    f"migration_mode 等价校验失败：risk.{tier} 与旧配置不一致 "
                    f"({gov['risk'].get(tier, [])} != {old_tiers.get(tier, [])})"
                )

    if legacy_iface is not None:
        entries = legacy_iface.get("entries") or {}
        if isinstance(entries, dict) and isinstance(entries.get("check"), dict):
            old_check = (entries["check"].get("run") or "").strip()
            new_check = (gov["checks"].get("full") or "").strip()
            if old_check != new_check:
                raise ConfigError(
                    f"migration_mode 等价校验失败：checks.full={new_check!r} != 旧 check={old_check!r}"
                )
        if gov["release"].get("mode") == "solo" and gov["release"].get("driver") == "plugin":
            needed = ("release_prepare", "release_publish", "install_local", "verify_install", "release_record")
            missing = [k for k in needed if k not in entries or not isinstance(entries.get(k), dict) or not str(entries[k].get("run") or "").strip()]
            if missing:
                raise ConfigError(
                    f"migration_mode 等价校验失败：旧 interface.yml 缺少有效入口 {', '.join(missing)}"
                )


def load_governance(root: str | Path) -> dict[str, Any] | None:
    """Load and validate `.github/autopilot.yml` or `.gitlab/autopilot.yml`, or return None."""
    base = Path(root)
    gh_path = base / GOVERNANCE_FILES["github"]
    gl_path = base / GOVERNANCE_FILES["gitlab"]
    has_gh = gh_path.is_file()
    has_gl = gl_path.is_file()
    if has_gh and has_gl:
        raise ConfigError("冲突：仓库不能同时存在 .github/autopilot.yml 与 .gitlab/autopilot.yml")
    if not has_gh and not has_gl:
        return None

    target_path, forge_from_path = (gh_path, "github") if has_gh else (gl_path, "gitlab")
    try:
        raw = yamlsub.load(target_path)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"解析 {target_path} 失败：{exc}") from exc

    gov = _validate_governance_schema(raw, forge_from_path)
    gov["_path"] = str(target_path)

    try:
        legacy_risk = _read_legacy_risk(base)
        legacy_iface = _read_legacy_interface(base)
    except (OSError, ValueError) as exc:
        raise ConfigError(f"解析旧 .github/autopr/* 配置失败：{exc}") from exc
    if legacy_risk is not None or legacy_iface is not None:
        if not gov["migration_mode"]:
            raise ConfigError(
                "双源冲突：新治理文件与旧 .github/autopr/* 同时存在且 migration_mode 为 false"
            )
        verify_migration_equivalence(gov, legacy_risk, legacy_iface)

    return gov


def risk_config_from_governance(gov: dict[str, Any]) -> dict[str, Any]:
    """Convert validated governance dict to the structure `risk/tiers.py` consumes."""
    out: dict[str, Any] = {}
    if gov["template"] != "generic":
        out["extends"] = gov["template"]
    for tier in RISK_KEYS:
        if tier in gov["risk"]:
            out[tier] = list(gov["risk"][tier])
    return out


def _hub_repo_cap(repo_slug: str | None, limits_path: Path | None) -> str | None:
    if not repo_slug or not limits_path or not limits_path.is_file():
        return None
    try:
        data = json.loads(limits_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return "prepare"
    caps = data.get("repo_caps") or {}
    if repo_slug in caps:
        return caps[repo_slug]
    if repo_slug in (data.get("pipeline_own") or []):
        return data.get("authorized_cap") or "prepare"
    return data.get("authorized_cap")


def _has_local_agent_config(root: str | Path) -> bool:
    return (Path(root) / ".agent" / "config.json").is_file()


def effective_takeover(
    root: str | Path,
    module: str | None = None,
    *,
    repo_slug: str | None = None,
    hub_limits_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compute effective takeover dimensions (`governance` directly if no `.agent/config.json`, else strict `min`)."""
    try:
        gov = load_governance(root)
    except ConfigError as exc:
        out = _human_takeover()
        out.update(enabled=False, source="governance-invalid", error=str(exc))
        return out

    if gov is not None:
        if not gov["enabled"]:
            out = _human_takeover()
            out.update(enabled=False, source="governance-disabled", forge=gov["forge"])
            return out
        gtk = gov["takeover"]
        if not _has_local_agent_config(root):
            return {
                "enabled": True,
                "source": "governance",
                "forge": gov["forge"],
                "design": gtk["design"],
                "merge": gtk["merge"],
                "release": gtk["release"],
            }
        sg, sg_source = resolve_spec_guard_takeover(root, module=module)
        return {
            "enabled": True,
            "source": f"min({sg_source}, governance)",
            "forge": gov["forge"],
            "design": _min_dim(sg["design"], gtk["design"], DESIGN_ORDER),
            "merge": _min_dim(sg["merge"], gtk["merge"], MERGE_ORDER),
            "release": _min_dim(sg["release"], gtk["release"], RELEASE_ORDER),
        }

    # Legacy fallback when no governance YAML exists
    sg, sg_source = resolve_spec_guard_takeover(root, module=module)
    limits_file = (
        Path(hub_limits_path)
        if hub_limits_path
        else Path(__file__).resolve().parent.parent / "release-limits.json"
    )
    cap = _hub_repo_cap(repo_slug, limits_file)
    release = _min_dim(sg["release"], cap, RELEASE_ORDER) if cap else sg["release"]
    return {
        "enabled": True,
        "source": f"legacy({sg_source})",
        "forge": "github",
        "design": sg["design"],
        "merge": sg["merge"],
        "release": release,
    }


def _resolve_state_dir(state_dir: str | Path | None = None) -> Path:
    if state_dir is not None:
        return Path(state_dir).expanduser()
    env_dir = os.environ.get("AUTOPILOT_STATE_DIR", "").strip()
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".autopilot"


def normalize_repo_url(url: str) -> str | None:
    """Normalize git remote URL or slug to `host[:port]/owner/repo` (or resolved `file://` path)."""
    if not isinstance(url, str):
        return None
    s = url.strip()
    if not s or any(ch.isspace() for ch in s) or "?" in s or "#" in s:
        return None

    local_path: str | None = None
    if s.startswith("file://"):
        try:
            parsed = urlparse(s)
        except ValueError:
            return None
        local_path = parsed.path
    elif s.startswith("/") or (len(s) >= 3 and s[1] == ":" and s[2] in ("/", "\\")):
        local_path = s
    if local_path is not None:
        if ".." in Path(local_path).parts:
            return None
        resolved = str(Path(local_path).resolve()).rstrip("/")
        if not resolved:
            return None
        return f"file://{resolved}"

    host = ""
    port: int | None = None
    raw_path = ""
    if "://" in s:
        try:
            parsed = urlparse(s)
            host = (parsed.hostname or "").lower()
            port = parsed.port
        except ValueError:
            return None
        raw_path = parsed.path.lstrip("/")
    elif ":" in s and not s.startswith(":"):
        left, right = s.split(":", 1)
        host_part = left.split("@", 1)[1] if "@" in left else left
        host = host_part.lower()
        raw_path = right.lstrip("/")
    elif "/" in s:
        first, rest = s.split("/", 1)
        if "." not in first and first.lower() != "localhost":
            return None
        host = first.lower()
        raw_path = rest
    else:
        return None

    if not host or "@" in host or ".." in host or "/" in host:
        return None
    segs = [seg for seg in raw_path.split("/") if seg]
    if len(segs) < 2 or any(seg in (".", "..") for seg in segs):
        return None
    if segs[-1].endswith(".git") and len(segs[-1]) > 4:
        segs[-1] = segs[-1][:-4]
    host_key = f"{host}:{port}" if port is not None else host
    return f"{host_key}/{'/'.join(segs).lower()}"


def _git_cmd(root: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return None


def _git_cmd_bytes(root: Path, *args: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            check=False,
        )
    except OSError:
        return None


def _load_trusted_repos(state_dir: str | Path | None = None) -> set[str]:
    cfg_path = _resolve_state_dir(state_dir) / "config.json"
    if not cfg_path.is_file():
        return set()
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return set()
    if not isinstance(data, dict):
        return set()
    repos = data.get("trustedRepos")
    if not isinstance(repos, list):
        return set()
    out: set[str] = set()
    for item in repos:
        if isinstance(item, str):
            norm = normalize_repo_url(item)
            if norm:
                out.add(norm)
    return out


def _load_governance_at_commit(root: Path, commit_sha: str) -> dict[str, Any] | None:
    found: list[tuple[str, str]] = []
    for forge, rel in GOVERNANCE_FILES.items():
        p_exists = _git_cmd(root, "cat-file", "-e", f"{commit_sha}:{rel}")
        if p_exists is not None and p_exists.returncode == 0:
            found.append((forge, rel))
    if len(found) != 1:
        return None
    forge, rel = found[0]
    p_show = _git_cmd(root, "show", f"{commit_sha}:{rel}")
    if p_show is None or p_show.returncode != 0:
        return None
    try:
        raw = yamlsub.loads(p_show.stdout)
        return _validate_governance_schema(raw, forge)
    except (ConfigError, yamlsub.YamlSubsetError, ValueError):
        return None


def resolve_trusted_skills(
    root: str | Path,
    gov: dict[str, Any],
    *,
    state_dir: str | Path | None = None,
) -> tuple[dict[str, list[str]], bool]:
    """Resolve effective soft-routing `skills` and `skillsTrusted` via the 3-tier baseline rules."""
    base = Path(root).resolve()
    trusted_repos = _load_trusted_repos(state_dir)
    if not trusted_repos:
        return empty_skills(), False

    p_origin = _git_cmd(base, "remote", "get-url", "origin")
    if p_origin is None or p_origin.returncode != 0:
        return empty_skills(), False
    origin_norm = normalize_repo_url(p_origin.stdout.strip())
    if not origin_norm or origin_norm not in trusted_repos:
        return empty_skills(), False

    p_shallow = _git_cmd(base, "rev-parse", "--is-shallow-repository")
    if p_shallow is None or p_shallow.returncode != 0 or p_shallow.stdout.strip().lower() != "false":
        return empty_skills(), False

    p_sym = _git_cmd(base, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if p_sym is None or p_sym.returncode != 0 or not p_sym.stdout.strip():
        return empty_skills(), False
    sym_ref = p_sym.stdout.strip()

    p_base_sha = _git_cmd(base, "rev-parse", "--verify", f"{sym_ref}^{{commit}}")
    if p_base_sha is None or p_base_sha.returncode != 0:
        return empty_skills(), False
    base_sha = p_base_sha.stdout.strip()
    if not re.fullmatch(r"[0-9a-f]{40}", base_sha):
        return empty_skills(), False

    base_gov = _load_governance_at_commit(base, base_sha)
    if base_gov is None or base_gov.get("enabled") is False:
        return empty_skills(), False

    p_dirty = _git_cmd(base, "status", "--porcelain", "--", *GOVERNANCE_FILES.values())
    if p_dirty is None or p_dirty.returncode != 0 or p_dirty.stdout.strip():
        return {slot: list(base_gov["skills"][slot]) for slot in SKILL_SLOTS}, False

    p_anc = _git_cmd(base, "merge-base", "--is-ancestor", "HEAD", base_sha)
    if p_anc is None or p_anc.returncode != 0:
        return {slot: list(base_gov["skills"][slot]) for slot in SKILL_SLOTS}, False

    head_gov = _load_governance_at_commit(base, "HEAD")
    try:
        gov_rel = Path(gov["_path"]).resolve().relative_to(base).as_posix()
        ws_bytes = (base / gov_rel).read_bytes()
    except (ValueError, OSError):
        return {slot: list(base_gov["skills"][slot]) for slot in SKILL_SLOTS}, False
    p_head_blob = _git_cmd_bytes(base, "cat-file", "blob", f"HEAD:{gov_rel}")
    if (
        head_gov is None
        or p_head_blob is None
        or p_head_blob.returncode != 0
        or p_head_blob.stdout != ws_bytes
    ):
        return {slot: list(base_gov["skills"][slot]) for slot in SKILL_SLOTS}, False

    return {slot: list(head_gov["skills"][slot]) for slot in SKILL_SLOTS}, True


def _resolve_main_repo_root(base: Path) -> Path | None:
    is_linked = (base / ".git").is_file()
    p_common = _git_cmd(base, "rev-parse", "--git-common-dir")
    if p_common is not None and p_common.returncode == 0 and p_common.stdout.strip():
        raw_common = Path(p_common.stdout.strip())
        common_path = raw_common.resolve() if raw_common.is_absolute() else (base / raw_common).resolve()
        if common_path.name == ".git":
            return common_path.parent
    if is_linked:
        return None
    p_top = _git_cmd(base, "rev-parse", "--show-toplevel")
    if p_top is not None and p_top.returncode == 0 and p_top.stdout.strip():
        return Path(p_top.stdout.strip()).resolve()
    return base


def _is_same_or_subpath(child: Path, parent: Path) -> bool:
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        pass
    if parent.exists():
        for anc in (child, *child.parents):
            try:
                if anc.exists() and os.path.samefile(anc, parent):
                    return True
            except OSError:
                return True
    return False


def _worktree_fail_closed(msg: str) -> dict[str, Any]:
    return {"worktreeMode": "off", "worktreeRoot": None, "worktreeError": msg}


def _detect_constraints_file(base: Path) -> str | None:
    """Return `CONSTRAINTS.md` only when a regular non-symlink file exists at repo root."""
    p = base / CONSTRAINTS_FILENAME
    if not p.is_symlink() and p.is_file():
        return CONSTRAINTS_FILENAME
    return None


def resolve_worktree_config(
    repo_dir: str | Path,
    *,
    state_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Read host-local `worktree.{mode,root}` from `<state_dir>/config.json` fail-closed."""
    try:
        base = Path(repo_dir).resolve()
        main_root = _resolve_main_repo_root(base)
        if main_root is None:
            return _worktree_fail_closed("无法从 linked worktree 解析主仓根目录")
        default_root = (main_root.parent / ".worktrees").resolve()
    except (OSError, ValueError, RuntimeError) as exc:
        return _worktree_fail_closed(f"解析仓库路径失败：{exc}")

    cfg_path = _resolve_state_dir(state_dir) / "config.json"
    if not cfg_path.is_file():
        try:
            if _is_same_or_subpath(default_root, main_root) or _is_same_or_subpath(default_root, base):
                return _worktree_fail_closed("推导的默认 worktreeRoot 落在仓库内部")
        except (OSError, ValueError, RuntimeError) as exc:
            return _worktree_fail_closed(f"校验默认 worktreeRoot 失败：{exc}")
        return {"worktreeMode": DEFAULT_WORKTREE_MODE, "worktreeRoot": str(default_root)}

    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return _worktree_fail_closed(f"读取或解析 config.json 失败：{exc}")
    if not isinstance(data, dict):
        return _worktree_fail_closed("config.json 根对象必须为 JSON 对象")

    wt_raw = data.get("worktree")
    if wt_raw is None:
        try:
            if _is_same_or_subpath(default_root, main_root) or _is_same_or_subpath(default_root, base):
                return _worktree_fail_closed("推导的默认 worktreeRoot 落在仓库内部")
        except (OSError, ValueError, RuntimeError) as exc:
            return _worktree_fail_closed(f"校验默认 worktreeRoot 失败：{exc}")
        return {"worktreeMode": DEFAULT_WORKTREE_MODE, "worktreeRoot": str(default_root)}
    if not isinstance(wt_raw, dict):
        return _worktree_fail_closed("worktree 配置必须为 JSON 对象")
    unknown = sorted(set(wt_raw.keys()) - WORKTREE_KEYS)
    if unknown:
        return _worktree_fail_closed(f"worktree 存在未知字段：{', '.join(unknown)}")

    mode = wt_raw.get("mode", DEFAULT_WORKTREE_MODE)
    if not isinstance(mode, str) or mode not in VALID_WORKTREE_MODES:
        return _worktree_fail_closed(f"worktree.mode 非法：{mode!r}，仅支持 {VALID_WORKTREE_MODES}")

    root_raw = wt_raw.get("root")
    if root_raw is None:
        resolved_root = default_root
    else:
        if (
            not isinstance(root_raw, str)
            or not root_raw.strip()
            or "\n" in root_raw
            or "\r" in root_raw
            or "\x00" in root_raw
        ):
            return _worktree_fail_closed("worktree.root 必须为非空单行有效路径字符串")
        s_root = root_raw.strip()
        if s_root.startswith("~") and s_root != "~" and not s_root.startswith("~/"):
            return _worktree_fail_closed("worktree.root 不支持指定其他用户主目录（仅支持 ~/ 或绝对路径）")
        try:
            expanded = Path(s_root).expanduser()
            if not expanded.is_absolute():
                return _worktree_fail_closed("worktree.root 必须为绝对路径或以 ~/ 开头")
            resolved_root = expanded.resolve()
        except (OSError, ValueError, RuntimeError) as exc:
            return _worktree_fail_closed(f"解析 worktree.root 失败：{exc}")

    try:
        if _is_same_or_subpath(resolved_root, main_root) or _is_same_or_subpath(resolved_root, base):
            return _worktree_fail_closed("worktree.root 严禁指向仓库本身或仓库内部路径")
    except (OSError, ValueError, RuntimeError) as exc:
        return _worktree_fail_closed(f"校验 worktree.root 失败：{exc}")

    return {"worktreeMode": mode, "worktreeRoot": str(resolved_root)}


def resolve_status(
    root: str | Path,
    module: str | None = None,
    *,
    state_dir: str | Path | None = None,
    repo_slug: str | None = None,
    hub_limits_path: str | Path | None = None,
) -> dict[str, Any]:
    """Compute unified `autopilot status` response obeying strict 5-tier precedence."""
    base = Path(root).resolve()
    if not base.is_dir():
        raise ConfigError(f"仓库目录不存在：{base}")

    wt_cfg = resolve_worktree_config(base, state_dir=state_dir)
    constraints_file = _detect_constraints_file(base)
    agent_data, agent_valid = load_local_agent_config(base)
    mod_map = agent_data.get("moduleTakeover") if agent_valid else None
    has_module_takeover = isinstance(mod_map, dict) and len(mod_map) > 0

    try:
        gov = load_governance(base)
    except ConfigError as exc:
        tk = _human_takeover()
        forge_hint = "gitlab" if (base / GOVERNANCE_FILES["gitlab"]).is_file() else "github"
        tk.update(enabled=False, source="governance-invalid", forge=forge_hint, error=str(exc))
        return {
            "ok": False,
            "command": "status",
            "enabled": False,
            "legacyCompat": False,
            "skillsTrusted": False,
            "constraintsFile": constraints_file,
            **wt_cfg,
            "takeover": tk,
            "skills": {},
            "error": str(exc),
            "summary": f"autopilot status: invalid ({exc})",
        }

    if gov is not None:
        if gov.get("enabled") is False:
            tk = _human_takeover()
            tk.update(enabled=False, source="governance-disabled", forge=gov["forge"])
            return {
                "ok": True,
                "command": "status",
                "enabled": False,
                "legacyCompat": False,
                "skillsTrusted": False,
                "constraintsFile": constraints_file,
                **wt_cfg,
                "forge": gov["forge"],
                "template": gov["template"],
                "profile": gov["profile"],
                "takeover": tk,
                "skills": {},
                "summary": "autopilot status: disabled (enabled: false)",
            }

        skills, skills_trusted = resolve_trusted_skills(base, gov, state_dir=state_dir)
        if has_module_takeover and not module:
            tk = _human_takeover()
            tk.update(enabled=True, source="module-unspecified-conservative", forge=gov["forge"])
        else:
            tk = effective_takeover(
                base, module=module, repo_slug=repo_slug, hub_limits_path=hub_limits_path
            )
        return {
            "ok": True,
            "command": "status",
            "enabled": True,
            "legacyCompat": False,
            "skillsTrusted": skills_trusted,
            "constraintsFile": constraints_file,
            **wt_cfg,
            "forge": gov["forge"],
            "template": gov["template"],
            "profile": gov["profile"],
            "t4_policy": gov["t4_policy"],
            "release": gov["release"],
            "takeover": tk,
            "skills": skills,
            "summary": (
                f"autopilot status: active ({gov['forge']}/{gov['profile']}/{gov['template']}), "
                f"effective={tk['design']}/{tk['merge']}/{tk['release']}, "
                f"skillsTrusted={skills_trusted}"
            ),
        }

    has_legacy = any((base / rel).is_file() for rel in (*LEGACY_RISK_FILES, LEGACY_INTERFACE_FILE))
    if not has_legacy:
        tk = _human_takeover()
        tk.update(enabled=False, source="unconfigured", forge="github")
        return {
            "ok": True,
            "command": "status",
            "enabled": False,
            "legacyCompat": False,
            "skillsTrusted": False,
            "constraintsFile": constraints_file,
            **wt_cfg,
            "takeover": tk,
            "skills": {},
            "summary": "autopilot status: unconfigured",
        }

    if has_module_takeover and not module:
        tk = _human_takeover()
        tk.update(enabled=False, source="legacy-module-unspecified-conservative", forge="github")
    else:
        tk = effective_takeover(
            base, module=module, repo_slug=repo_slug, hub_limits_path=hub_limits_path
        )
        tk["enabled"] = False
    return {
        "ok": True,
        "command": "status",
        "enabled": False,
        "legacyCompat": True,
        "skillsTrusted": False,
        "constraintsFile": constraints_file,
        **wt_cfg,
        "takeover": tk,
        "skills": {},
        "summary": (
            f"autopilot status: legacy-compat, "
            f"effective={tk['design']}/{tk['merge']}/{tk['release']}"
        ),
    }
