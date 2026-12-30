"""Named, model-aware device settings, reusing Tasshack's own logic without Home Assistant.

- Which settings exist: parsed from Tasshack's HA entity files (select.py / switch.py / number.py) — the same list its
  HA integration exposes. Per-room (segment) settings are excluded; AI-camera settings are not supported yet.
- What values mean: a *headless* Tasshack DreameVacuumDevice is fed our property reads; it loads the model's
  capabilities and builds the per-model option lists (e.g. auto-empty mode 2 = high_frequency on V1 models but
  intelligent on V2 ones). It never connects — its own protocol stays unused.
- Writes go through our DreameDevice (preview, then verify by read-back), not Tasshack's set_* methods, which start
  update timers on the headless device.
"""

from __future__ import annotations

import ast
import json
import re
from types import SimpleNamespace
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

import dreame
import dreame.const as dreame_const
import dreame.types as dreame_types
from dreame.device import DreameVacuumDevice, DreameVacuumDeviceInfo
from dreame.types import DreameVacuumAutoSwitchProperty, DreameVacuumProperty, DreameVacuumPropertyMapping
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_fixed

from dreame_cli import app_names
from dreame_cli.cloud import DreameDevice, PropKey

HA_DIR = Path(dreame.__file__).parent.parent  # custom_components/dreame_vacuum
AUTO_SWITCH = DreameVacuumProperty.AUTO_SWITCH_SETTINGS
SWITCH_WORDS = {"on": 1, "off": 0, "true": 1, "false": 0, "1": 1, "0": 0}
SWITCH_OPTIONS = ["off", "on"]


@dataclass(frozen=True)
class SettingDef:
    name: str
    kind: str  # select | switch | number
    prop: DreameVacuumProperty | None = None  # direct MIoT property
    auto_switch: DreameVacuumAutoSwitchProperty | None = None  # key inside the 4.50 JSON list
    setter_props: frozenset[str] | None = None  # properties Tasshack's set_<name>() touches; None = no setter
    setter_calls: frozenset[str] = frozenset()  # other device methods that setter calls (= logic we don't replicate)
    exists_src: str | None = None  # HA entity's exists_fn lambda source (None = HA's default: "value is reported")
    value_src: str | None = None  # HA value_fn lambda source (number entities derive their value with it)
    min_src: str | None = None  # HA min_value_fn / max_value_fn lambda sources -> allowed range
    max_src: str | None = None
    unit: str | None = None
    status_backed: bool = False  # no property of its own: value comes from value_fn over Tasshack's status


@dataclass
class Setting:
    name: str
    kind: str
    value: Any  # human value: option name, bool, or number
    raw: Any
    options: list[str] | None
    source: str  # "siid.piid" or "4.50:<key>"
    writable: bool
    read_only_reason: str | None = None
    available: bool | None = True  # HA's exists_fn on this model; None = couldn't evaluate
    availability_note: str | None = None
    range: tuple[Any, Any] | None = None  # numbers: (min, max) allowed on this model
    unit: str | None = None


# ---- discovery ----


def _setter(device_src: str, name: str) -> tuple[int, tuple[str, ...], frozenset[str]] | None:
    """(value-arg count, properties referenced in first-use order, other methods called) for
    `DreameVacuumDevice.set_<name>`, or None if there is no such setter."""
    pattern = r"\n    def set_" + re.escape(name) + r"\(([^)]*)\)(.*?)(?=\n    def |\nclass )"
    if not (m := re.search(pattern, device_src, re.S)):
        return None
    args = [a for a in m.group(1).split(",") if a.strip() and a.strip() != "self"]
    props = tuple(dict.fromkeys(re.findall(r"DreameVacuumProperty\.(\w+)", m.group(2))))
    calls = frozenset(re.findall(r"self\.(\w+)\(", m.group(2))) - {"set_property", "get_property"}
    return len(args), props, calls


def _entity_descriptions(src: str) -> list[dict[str, Any]]:
    """Every `...EntityDescription(...)` call in an HA platform file, in source order, as
    {property_key: (EnumClass, NAME) | None, key: str | None, exists_src: str | None}."""
    entries = []
    for node in ast.walk(ast.parse(src)):
        func = node.func if isinstance(node, ast.Call) else None
        name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
        if not name.endswith("EntityDescription"):
            continue
        kw = {k.arg: k.value for k in node.keywords}
        pk = kw.get("property_key")
        key = kw.get("key")
        unit = kw.get("native_unit_of_measurement")

        def seg(arg: str) -> str | None:
            return ast.get_source_segment(src, kw[arg]) if arg in kw else None

        entries.append({
            "line": node.lineno,
            "property_key": (pk.value.id, pk.attr) if isinstance(pk, ast.Attribute) and isinstance(pk.value, ast.Name) else None,
            "key": key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else None,
            "exists_src": seg("exists_fn"),
            "value_src": seg("value_fn"),
            "min_src": seg("min_value_fn"),
            "max_src": seg("max_value_fn"),
            "unit": unit.id if isinstance(unit, ast.Name) else unit.value if isinstance(unit, ast.Constant) else None,
        })
    return sorted(entries, key=lambda e: e["line"])


def _ha_units() -> dict[str, str]:
    """UNIT_* string constants from the HA integration's const.py (read with ast: it imports Home Assistant)."""
    tree = ast.parse((HA_DIR / "const.py").read_text(encoding="utf-8"))
    return {
        node.target.id: node.value.value
        for node in tree.body
        if isinstance(node, ast.AnnAssign)
        and isinstance(node.target, ast.Name)
        and node.target.id.startswith("UNIT_")
        and isinstance(node.value, ast.Constant)
    }


def discover() -> list[SettingDef]:
    device_src = (HA_DIR / "dreame" / "device.py").read_text(encoding="utf-8")
    units = _ha_units()
    # Keyed by (name, kind): a setting can be a switch on some models and a select on others; `_model_defs` picks one.
    defs: dict[tuple[str, str], SettingDef] = {}
    for kind in ("select", "switch", "number"):
        for e in _entity_descriptions((HA_DIR / f"{kind}.py").read_text(encoding="utf-8")):
            extras = {
                "exists_src": e["exists_src"],
                "value_src": e["value_src"] if kind == "number" else None,
                "min_src": e["min_src"],
                "max_src": e["max_src"],
                "unit": units.get(e["unit"], e["unit"]),
            }
            match e["property_key"]:
                case ("DreameVacuumProperty", prop_name):
                    name = prop_name.lower()
                    setter = _setter(device_src, name)
                    defs.setdefault(
                        (name, kind),
                        SettingDef(
                            name,
                            kind,
                            prop=DreameVacuumProperty[prop_name],
                            setter_props=frozenset(setter[1]) if setter else None,
                            setter_calls=setter[2] if setter else frozenset(),
                            **extras,
                        ),
                    )
                case ("DreameVacuumAutoSwitchProperty", prop_name):
                    defs.setdefault(
                        (prop_name.lower(), kind),
                        SettingDef(
                            prop_name.lower(),
                            kind,
                            auto_switch=DreameVacuumAutoSwitchProperty[prop_name],
                            **extras,
                        ),
                    )
                case None if (key := e["key"]):
                    # key= entries have no property of their own: take it from the setter. Setters with extra
                    # arguments are per-room (segment) settings and are skipped.
                    if not (setter := _setter(device_src, key)) or setter[0] != 1:
                        continue
                    if setter[1]:
                        defs.setdefault(
                            (key, kind),
                            SettingDef(
                                key,
                                kind,
                                prop=DreameVacuumProperty[setter[1][0]],
                                setter_props=frozenset(setter[1]),
                                setter_calls=setter[2],
                                **extras,
                            ),
                        )
                    elif extras["value_src"]:
                        # Setter delegates to a helper (e.g. self_clean_area -> set_self_clean_value): read the
                        # value through HA's value_fn, never write it directly.
                        defs.setdefault(
                            (key, kind), SettingDef(key, kind, setter_calls=setter[2], status_backed=True, **extras)
                        )
    if len(defs) < 50:
        raise RuntimeError(f"only {len(defs)} settings discovered — Tasshack's HA entity files changed shape?")

    return sorted(defs.values(), key=lambda d: d.name)


# ---- headless Tasshack device ----


def _read_all(device: DreameDevice) -> list[dict[str, Any]]:
    # "did" = property enum value: the form Tasshack's _handle_properties expects back.
    params = [{"did": str(p.value), "siid": m["siid"], "piid": m["piid"]} for p, m in DreameVacuumPropertyMapping.items()]
    results: list[dict[str, Any]] = []
    for i in range(0, len(params), 15):
        results += device.send("get_properties", params[i : i + 15])
    return results


def headless(device: DreameDevice) -> DreameVacuumDevice:
    hd = DreameVacuumDevice("headless", "", "", account_type="dreame", device_id=device.did)
    hd.info = DreameVacuumDeviceInfo(device.device_info())
    hd._dirty_data, hd._dirty_auto_switch_data, hd._dirty_ai_data = {}, {}, {}  # as connect_device() does
    hd._handle_properties(_read_all(device))
    if not hd.capability.loaded:
        raise RuntimeError(f"Tasshack could not load capabilities for {hd.info.model}")

    return hd


# ---- reading ----


def _raw(hd: DreameVacuumDevice, d: SettingDef) -> Any:
    if d.auto_switch is not None:
        return (hd.auto_switch_data or {}).get(d.auto_switch.name)

    return hd.data.get(d.prop.value)


def _options(hd: DreameVacuumDevice, d: SettingDef) -> dict[str, Any] | None:
    """Option name -> raw value. Values are usually ints but some are strings (voice language codes)."""
    opts = getattr(hd.status, f"{d.name}_list", None)
    if not (isinstance(opts, dict) and opts):
        return None

    options = {str(k): v.value if isinstance(v, Enum) else v for k, v in opts.items()}
    if d.name == "suction_level":
        # Use this model's app labels; same raw levels 0-3.
        labels = app_names.suction_labels(hd.info.model)
        options = {labels[level]: level for level in sorted(options.values())}
    return options


def _source(d: SettingDef) -> str:
    if d.status_backed:
        return f"via {', '.join(sorted(d.setter_calls))}"
    if d.auto_switch is not None:
        return f"{PropKey(**_mapping(AUTO_SWITCH))}:{d.auto_switch.value}"

    return str(PropKey(**_mapping(d.prop)))


def _mapping(prop: DreameVacuumProperty) -> dict[str, int]:
    m = DreameVacuumPropertyMapping[prop]
    return {"siid": m["siid"], "piid": m["piid"]}


def _read_only_reason(d: SettingDef, raw: Any, options: dict[str, Any] | None) -> str | None:
    """Why writing this setting directly could be wrong on this model (None = safe to write)."""
    if d.setter_props and len(d.setter_props) > 1:
        return f"Tasshack's setter has model-specific logic across {sorted(d.setter_props)}"
    if d.setter_calls:
        return f"Tasshack's setter has extra logic ({', '.join(sorted(d.setter_calls))})"
    if d.kind == "switch" and not (isinstance(raw, bool) or raw in (0, 1)):
        return f"structured value {raw!r}, not a plain on/off"
    if options and raw not in options.values():
        return f"raw value {raw!r} is encoded (not one of the option values)"
    if not options and d.kind != "switch" and not isinstance(raw, int):
        return f"non-numeric value {raw!r}"

    return None


def describe(hd: DreameVacuumDevice, d: SettingDef, ns: dict[str, Any]) -> Setting | None:
    """None when this model doesn't report the setting."""
    entity = SimpleNamespace(device=hd)  # what HA's value_fn lambdas receive as `entity`
    if d.status_backed:
        raw = _eval_lambda(d.value_src, ns)(None, entity)
    elif (raw := _raw(hd, d)) is None:
        return None
    value_range = (_eval_lambda(d.min_src, ns)(hd), _eval_lambda(d.max_src, ns)(hd)) if d.min_src and d.max_src else None

    options = _options(hd, d)
    reason = _read_only_reason(d, raw, options)
    if d.kind == "switch":
        # Values are the same words `set` accepts, so value is always one of `options`.
        parsed = getattr(hd.status, d.name, None)
        state = parsed if isinstance(parsed, bool) else bool(raw) if isinstance(raw, (bool, int)) else None
        if reason is None and state is not None and state != bool(raw):
            reason = f"Tasshack reads raw {raw!r} as {state} — inverted/encoded, so on/off can't be written as 1/0"
        value: Any = raw if state is None else "on" if state else "off"
        option_names = SWITCH_OPTIONS
    else:
        if options and (named := [k for k, v in options.items() if v == raw]):
            value = named[0]
        elif isinstance(name := getattr(hd.status, f"{d.name}_name", None), str) and name != "unknown":
            value = name
        else:
            value = raw
        option_names = list(options) if options else None
    return Setting(
        d.name, d.kind, value, raw, option_names, _source(d), reason is None, reason, range=value_range, unit=d.unit
    )


def public(s: Setting, full: bool = False) -> dict[str, Any]:
    """The record `settings get` returns: what the setting is, what it can be, and whether we may change it.
    A setting the model doesn't have is just {"available": false}."""
    if s.available is False:
        return {"available": False} | ({"availability_note": s.availability_note} if full else {})

    record = {"value": s.value, "options": s.options, "writable": s.writable}
    if s.range is not None:
        record |= {"range": list(s.range), "unit": s.unit}
    if full:
        record |= {
            "kind": s.kind,
            "raw": s.raw,
            "source": s.source,
            "read_only_reason": s.read_only_reason,
            "availability_note": s.availability_note,
        }
    return record


def _resolve_shared(found: list[tuple[SettingDef, Setting]]) -> list[Setting]:
    """Several HA entities can map to one property (an old on/off switch and a newer mode select, say). Keep the one
    select with options on this model; if that's ambiguous, keep all of them read-only."""
    by_prop: dict[str, list[tuple[SettingDef, Setting]]] = {}
    out = [s for _, s in found if s.available is False]  # not on this model: no competition for the property
    for d, s in found:
        if s.available is not False:
            by_prop.setdefault(s.source, []).append((d, s))
    for group in by_prop.values():
        if len(group) == 1:
            out.append(group[0][1])
            continue
        selects = [s for d, s in group if d.kind == "select" and s.options]
        if len(selects) == 1:
            out.append(selects[0])
            continue
        for _, s in group:
            s.writable, s.read_only_reason = False, f"ambiguous: {[x.name for _, x in group]} share {s.source}"
            out.append(s)
    return sorted(out, key=lambda s: s.name)


class _EntityDescriptionStub:
    """Stands in for HA's DreameVacuumEntityDescription inside exists_fn lambdas, which call
    `DreameVacuumEntityDescription().exists_fn(description, device)` for the default check."""

    def __init__(self) -> None:
        self.exists_fn = _default_exists


def _default_exists(description: Any, device: DreameVacuumDevice) -> bool:
    """HA's default exists_fn (entity.py): the device reports the property."""
    pk = description.property_key
    if isinstance(pk, DreameVacuumProperty):
        return pk.value in device.data
    if isinstance(pk, DreameVacuumAutoSwitchProperty):
        return bool(device.auto_switch_data) and pk.name in device.auto_switch_data

    return pk is None


def _exists_namespace() -> dict[str, Any]:
    return {**vars(dreame_const), **vars(dreame_types), "DreameVacuumEntityDescription": _EntityDescriptionStub}


def _eval_lambda(src: str, ns: dict[str, Any]) -> Any:
    """Compile an HA entity lambda. eval is deliberate: the source is taken by ast from Tasshack's own HA files in the
    pinned git submodule — the same code we already import and run — never from user, device or network input.
    Parenthesized so multi-line lambdas keep their source indentation legally."""
    return eval("(\n" + src + "\n)", ns)


def _availability(hd: DreameVacuumDevice, d: SettingDef, ns: dict[str, Any]) -> tuple[bool | None, str | None]:
    """Run the HA entity's exists_fn (pinned Tasshack source) against the headless device."""
    if d.exists_src is None:
        return True, None
    desc = SimpleNamespace(property_key=d.auto_switch or d.prop, key=d.name, action_key=None)
    try:
        return bool(_eval_lambda(d.exists_src, ns)(desc, hd)), f"HA exists_fn: {' '.join(d.exists_src.split())}"
    except Exception as ex:  # an HA-only name in the lambda: report it rather than guess
        return None, f"exists_fn not evaluable ({type(ex).__name__}: {ex})"


def _model_defs(hd: DreameVacuumDevice, ns: dict[str, Any]) -> list[SettingDef]:
    """One definition per name: the first kind that exists on this model, else the first one listed."""
    by_name: dict[str, list[SettingDef]] = {}
    for d in discover():
        by_name.setdefault(d.name, []).append(d)
    return [
        next((d for d in variants if len(variants) > 1 and _availability(hd, d, ns)[0]), variants[0])
        for variants in by_name.values()
    ]


def read(device: DreameDevice) -> tuple[DreameVacuumDevice, list[Setting]]:
    hd = headless(device)
    ns = _exists_namespace()
    found = []
    for d in _model_defs(hd, ns):
        if (s := describe(hd, d, ns)) is None:
            continue
        s.available, s.availability_note = _availability(hd, d, ns)
        if s.available is False:
            s.writable, s.read_only_reason = False, "not available on this model"
        found.append((d, s))
    _mark_inactive_self_clean(hd, found)
    return hd, _resolve_shared(found)


def _mark_inactive_self_clean(hd: DreameVacuumDevice, found: list[tuple[SettingDef, Setting]]) -> None:
    """self_clean_area and self_clean_time are two views of one stored value (status.self_clean_value); only the one
    matching self_clean_frequency (by_area / by_time) is in effect. Blank the other instead of showing e.g. "20 min"."""
    active = "self_clean_time" if hd.status.self_clean_by_time else "self_clean_area"
    for _, s in found:
        if s.name in ("self_clean_area", "self_clean_time") and s.name != active:
            s.value, s.availability_note = None, f"not in use: mop washing frequency is set by {active.split('_')[-1]}"


# ---- writing ----


def find(settings: list[Setting], name: str) -> Setting:
    if not (matches := [s for s in settings if s.name == name.lower()]):
        close = [s.name for s in settings if name.lower() in s.name]
        raise ValueError(f"unknown or unsupported setting {name!r}" + (f"; did you mean {close}?" if close else ""))

    return matches[0]


def raw_value(hd: DreameVacuumDevice, setting: Setting, text: str) -> Any:
    """Translate a user value into the raw value to write, validated against this model's options."""
    if not setting.writable:
        raise ValueError(f"{setting.name} is read-only here: {setting.read_only_reason}")
    if setting.kind == "switch":
        if text.lower() not in SWITCH_WORDS:
            raise ValueError(f"{setting.name} is on/off")
        v = SWITCH_WORDS[text.lower()]
        return bool(v) if isinstance(setting.raw, bool) else v
    if setting.options:
        options = _options(hd, _def(setting))
        if text not in options:
            raise ValueError(f"{setting.name} must be one of {setting.options}")
        return options[text]
    if not re.fullmatch(r"-?\d+", text):
        raise ValueError(f"{setting.name} takes an integer")

    return int(text)


def _def(setting: Setting) -> SettingDef:
    return next(d for d in discover() if (d.name, d.kind) == (setting.name, setting.kind))


class SettingWriteUnconfirmed(RuntimeError):
    pass


def write(device: DreameDevice, setting: Setting, raw: Any) -> Any:
    d = _def(setting)
    if d.auto_switch is not None:
        payload = json.dumps({"k": d.auto_switch.value, "v": int(raw)}, separators=(",", ":"))
        result = device.set_props({PropKey(**_mapping(AUTO_SWITCH)): payload})
    else:
        result = device.set_props({PropKey(**_mapping(d.prop)): raw})
    if not result or result[0].get("code") != 0:
        raise SettingWriteUnconfirmed(f"robot rejected {setting.name}={raw!r}: {result}")

    return _confirm(device, d, raw)


def _read_back(device: DreameDevice, d: SettingDef) -> Any:
    if d.auto_switch is None:
        return device.get_props([PropKey(**_mapping(d.prop))])[str(PropKey(**_mapping(d.prop)))]

    key = PropKey(**_mapping(AUTO_SWITCH))
    entries = json.loads(device.get_props([key])[str(key)] or "[]")
    return next((e["v"] for e in entries if e.get("k") == d.auto_switch.value), None)


@retry(stop=stop_after_attempt(5), wait=wait_fixed(1.5), retry=retry_if_exception_type(SettingWriteUnconfirmed), reraise=True)
def _confirm(device: DreameDevice, d: SettingDef, expected: Any) -> Any:
    if (stored := _read_back(device, d)) != expected:
        raise SettingWriteUnconfirmed(f"{d.name}: wrote {expected!r}, robot reports {stored!r}")

    return stored


# ---- comparison across robots ----


@dataclass
class ComparedSetting:
    name: str
    robots: dict[str, dict[str, Any]]  # robot label -> its `public()` record ({"available": false} if it lacks it)
    group: str  # "all" | "only <labels>" — which robots have it
    differs: bool


def compare(records: dict[str, dict[str, dict[str, Any]]]) -> list[ComparedSetting]:
    """Merge each robot's `settings get` records (label -> name -> record). Settings no robot has are dropped."""
    labels = list(records)
    rows = []
    for name in sorted(set().union(*(r.keys() for r in records.values()))):
        per_robot = {label: records[label].get(name, {"available": False}) for label in labels}
        have = [label for label, rec in per_robot.items() if rec.get("available", True)]
        if not have:
            continue
        rows.append(
            ComparedSetting(
                name=name,
                robots=per_robot,
                group="all" if len(have) == len(labels) else "only " + ", ".join(have),
                differs=len({json.dumps(per_robot[label]["value"], default=str) for label in have}) > 1,
            )
        )
    return rows


def markdown(rows: list[ComparedSetting], labels: list[str]) -> str:
    """Tables grouped by which robots have each setting. 🔒 = read-only via `settings set`; ≠ = values differ."""

    def cell(row: ComparedSetting, label: str) -> str:
        rec = row.robots[label]
        if not rec.get("available", True):
            return "n/a"
        if rec["value"] is None:
            return "not in use"

        unit = f" {rec['unit']}" if rec.get("unit") else ""
        return f"{rec['value']}{unit}" + ("" if rec["writable"] else " 🔒")

    def options(row: ComparedSetting) -> str:
        ranges = {f"{r['range'][0]}–{r['range'][1]} {r['unit'] or ''}".strip() for r in row.robots.values() if r.get("range")}
        if ranges:
            return " / ".join(sorted(ranges))
        per_robot = {label: rec["options"] for label, rec in row.robots.items() if rec.get("options")}
        distinct = {tuple(o) for o in per_robot.values()}
        if not distinct or distinct == {tuple(SWITCH_OPTIONS)}:
            return ""
        if len(distinct) == 1:
            return ", ".join(next(iter(distinct)))

        return " / ".join(f"{label}: {', '.join(o)}" for label, o in per_robot.items())

    header = "| Setting | " + " | ".join(labels) + " | | Options |\n|-|" + "-|" * len(labels) + "-|-|"
    groups: dict[str, list[ComparedSetting]] = {}
    for row in rows:
        groups.setdefault(row.group, []).append(row)
    out = []
    for group in sorted(groups, key=lambda g: (g != "all", g)):
        title = "All robots" if group == "all" else group.replace("only ", "Only ")
        lines = [
            f"| {r.name} | " + " | ".join(cell(r, label) for label in labels) + f" | {'≠' if r.differs else ''} | {options(r)} |"
            for r in groups[group]
        ]
        out.append(f"### {title} ({len(lines)})\n\n{header}\n" + "\n".join(lines))
    legend = (
        "Legend: n/a = this model doesn't have the setting · 🔒 = the CLI won't change it (reason: "
        "`settings get --full`); options still list what the robot accepts · ≠ = values differ · "
        "names are Tasshack's except suction, which uses each robot's app labels"
    )
    return "\n\n".join([legend, *out])
