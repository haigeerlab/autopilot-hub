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
from pathlib import Path
from typing import Any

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

MAX_EXTRA_VERIFY = 10
MAX_EXTRA_VERIFY_LEN = 256
CONSTRAINTS_FILENAME = "CONSTRAINTS.md"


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

    # Legacy `skills` key stays in TOP_KEYS and is ignored silently for backwards compatibility.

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


def _detect_constraints_file(base: Path) -> str | None:
    """Return `CONSTRAINTS.md` only when a regular non-symlink file exists at repo root."""
    p = base / CONSTRAINTS_FILENAME
    if not p.is_symlink() and p.is_file():
        return CONSTRAINTS_FILENAME
    return None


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

    status = {
        "ok": True,
        "command": "status",
        "enabled": False,
        "legacyCompat": False,
        "constraintsFile": _detect_constraints_file(base),
    }
    agent_data, agent_valid = load_local_agent_config(base)
    mod_map = agent_data.get("moduleTakeover") if agent_valid else None
    has_module_takeover = isinstance(mod_map, dict) and len(mod_map) > 0

    try:
        gov = load_governance(base)
    except ConfigError as exc:
        tk = _human_takeover()
        forge_hint = "gitlab" if (base / GOVERNANCE_FILES["gitlab"]).is_file() else "github"
        tk.update(enabled=False, source="governance-invalid", forge=forge_hint, error=str(exc))
        return status | {
            "ok": False,
            "takeover": tk,
            "error": str(exc),
            "summary": f"autopilot status: invalid ({exc})",
        }

    if gov is not None:
        status.update(forge=gov["forge"], template=gov["template"], profile=gov["profile"])
        if gov.get("enabled") is False:
            tk = _human_takeover()
            tk.update(enabled=False, source="governance-disabled", forge=gov["forge"])
            return status | {
                "takeover": tk,
                "summary": "autopilot status: disabled (enabled: false)",
            }

        if has_module_takeover and not module:
            tk = _human_takeover()
            tk.update(enabled=True, source="module-unspecified-conservative", forge=gov["forge"])
        else:
            tk = effective_takeover(
                base, module=module, repo_slug=repo_slug, hub_limits_path=hub_limits_path
            )
        summary = (
            f"autopilot status: active ({gov['forge']}/{gov['profile']}/{gov['template']}), "
            f"effective={tk['design']}/{tk['merge']}/{tk['release']}"
        )
        changes = "，".join(
            f"{key} {declared}→{tk[key]}" for key, declared in gov["takeover"].items()
            if declared != tk[key]
        )
        if changes:
            reason = {
                "module-unspecified-conservative": "已配置 moduleTakeover 但未指定 --module，保守采用 human",
                "min(default, governance)": ".agent/config.json 未设置 takeover，默认 human，与治理声明逐项取严",
                "min(takeover, governance)": "本地 takeover 与治理声明逐项取严",
                "min(moduleTakeover, governance)": "本地 moduleTakeover 与治理声明逐项取严",
                "min(default (config invalid), governance)": ".agent/config.json 无效，回退到 human",
                "min(default (takeover invalid), governance)": "本地 takeover 无效，回退到 human",
                "min(default (moduleTakeover invalid), governance)": "本地 moduleTakeover 无效，回退到 human",
                "min(takeover (moduleTakeover invalid), governance)": "moduleTakeover 无效，改用本地 takeover 与治理声明取严",
            }.get(tk["source"], tk["source"])
            summary += f"\n{changes}（{reason}）"
        return status | {
            "enabled": True,
            "t4_policy": gov["t4_policy"],
            "release": gov["release"],
            "takeover": tk,
            "summary": summary,
        }

    has_legacy = any((base / rel).is_file() for rel in (*LEGACY_RISK_FILES, LEGACY_INTERFACE_FILE))
    if not has_legacy:
        tk = _human_takeover()
        tk.update(enabled=False, source="unconfigured", forge="github")
        return status | {
            "takeover": tk,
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
    return status | {
        "legacyCompat": True,
        "takeover": tk,
        "summary": (
            f"autopilot status: legacy-compat, "
            f"effective={tk['design']}/{tk['merge']}/{tk['release']}"
        ),
    }
