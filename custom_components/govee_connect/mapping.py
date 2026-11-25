"""Govee mapping as pure functions: the port of hubitat-govee's apps/govee-connect.groovy.

State keys (the "app's state keys", shared by MQTT, LAN and API reports):
onOff (0/1), brightness (0-100), color {r,g,b}, ct (Kelvin, 0 = colour), mode (raw Govee
mode number), online, workMode, modeValue, oscillation, lastSpeed, scene (bool), effect (name).

A command becomes a Plan: `send` items in the order they go out, and the optimistic state.
Each item is {"via": "iot", "cmd", "data", "api"} (MQTT or LAN first, the API capability as
the fallback) or {"via": "api", "api"}. A command that can't be sent raises ValueError.

No Home Assistant imports here.
"""

from __future__ import annotations

import math
import re
import uuid
from dataclasses import dataclass, field
from typing import Any

from .const import KIND_FAN, KIND_LIGHT

# Colour temperature range when the Platform API doesn't give one.
CT_RANGE = (2000, 9000)
# Govee fan mode names shown differently (either name is accepted). The Platform API calls
# workMode 7 "Storm"; the Govee Home app shows it as Turbo.
MODE_LABELS = {"FanSpeed": "Fixed speed", "Storm": "Turbo"}

API_KEY_NEEDED = "fan speeds need the Govee API key"


@dataclass
class Plan:
    send: list[dict[str, Any]] = field(default_factory=list)
    optimistic: dict[str, Any] = field(default_factory=dict)


# ---------------------------------------------------------------- small helpers


def round_half_up(v: float) -> int:
    """Half-up rounding, as Groovy's Math.round (Python's round() goes to the even number)."""
    return int(math.floor(v + 0.5))


def clamp(v: int, lo: int, hi: int) -> int:
    return max(lo, min(hi, v))


def client_id_for(email: str, prefix: str = "ha-govee") -> str:
    """Stable per account, so Govee sees the same "phone" each time: uuid5(DNS, prefix + ':' + email), as hex.

    The prefix keeps it apart from the Hubitat app (and other integrations) on the same account.
    """
    return uuid.uuid5(uuid.NAMESPACE_DNS, f"{prefix}:{(email or '').strip().lower()}").hex


def guess_kind(sku: str | None) -> str | None:
    """Light or fan from the SKU, when there's no API key: fans are H710x/H711x; H70xx are outdoor,
    curtain and string lights; other H7xxx are appliances (purifiers, heaters, humidifiers, kettles);
    H5xxx are sensors."""
    if not sku:
        return None
    if re.fullmatch(r"(?i)H71[0-1]\w*", sku):
        return KIND_FAN
    if re.fullmatch(r"(?i)H70\w*", sku):
        return KIND_LIGHT
    if re.fullmatch(r"(?i)H[57]\w*", sku):
        return None
    return KIND_LIGHT


def is_rgbic(caps: dict[str, Any]) -> bool:
    """RGBIC (segmented) models expose a segment colour/brightness capability; plain-RGB models don't.
    Gates BLE: plain-RGB (ic=0) gets colour/CT-as-RGB over BLE; RGBIC (ic>0) gets native CT only."""
    return any("segment" in str(i).lower() for i in (caps.get("instances") or []))


def capability_summary(capabilities: list[dict[str, Any]]) -> dict[str, Any]:
    """The parts of a Platform API capability list the entities need: ranges, fan speeds and
    modes, and which instances exist."""
    out: dict[str, Any] = {"instances": [c["instance"] for c in capabilities if c.get("instance")]}
    for c in capabilities:
        p = c.get("parameters") or {}
        inst = c.get("instance")
        rng = p.get("range")
        if inst == "brightness" and rng:
            out["brightness"] = [rng.get("min") or 0, rng.get("max") or 100]
        elif inst == "colorTemperatureK" and rng:
            out["ct"] = [rng.get("min") or CT_RANGE[0], rng.get("max") or CT_RANGE[1]]
        elif inst == "segmentedColorRgb":
            seg = _segment_range(p)
            if seg is not None:
                out["segments"] = seg  # [first index, count]
        elif inst == "segmentedBrightness":
            fields = {f.get("fieldName"): f for f in (p.get("fields") or [])}
            r = (fields.get("brightness") or {}).get("range") or {}
            out["segmentBrightness"] = [int(r.get("min") or 0), int(r.get("max") or 100)]
        elif inst == "workMode":
            fields = {f.get("fieldName"): f for f in (p.get("fields") or [])}
            modes = [[o.get("name"), o.get("value")] for o in ((fields.get("workMode") or {}).get("options") or [])]
            out["modes"] = modes
            # The speed mode is the one whose modeValue lists its own options.
            speed_opt = next((o for o in ((fields.get("modeValue") or {}).get("options") or []) if o.get("options")), None)
            if speed_opt:
                m = next((m for m in modes if m[0] == speed_opt.get("name")), None)
                if m:
                    out["speedMode"] = m[1]
                    out["speeds"] = sorted(o["value"] for o in speed_opt["options"] if o.get("value") is not None)
    return out


def _segment_range(parameters: dict[str, Any]) -> list[int] | None:
    """The addressable segment range on a segment_color_setting / segmentedColorRgb capability, as
    `[first index, count]`. The `size` array bounds are 1-based display labels (so count is
    size.max - size.min + 1); the first actual index is elementRange.min. elementRange.max is often
    wrong in Govee's payloads and is ignored, matching govee2mqtt's supports_segmented_rgb."""
    fields = {f.get("fieldName"): f for f in (parameters.get("fields") or [])}
    seg = fields.get("segment") or {}
    size = seg.get("size") or {}
    elem = seg.get("elementRange") or {}
    try:
        label_min = int(size["min"])
        label_max = int(size["max"])
        index_min = int(elem["min"])
    except (KeyError, TypeError, ValueError):
        return None
    count = label_max - label_min + 1
    if count <= 0:
        return None
    return [index_min, count]


# ---------------------------------------------------------------- reports -> state


def normalize_iot(st: dict[str, Any]) -> dict[str, Any]:
    """MQTT or LAN devStatus state -> the state keys."""
    out: dict[str, Any] = {}
    if st.get("onOff") is not None:
        out["onOff"] = int(st["onOff"])
    if st.get("brightness") is not None:
        out["brightness"] = int(st["brightness"])
    color = st.get("color")
    if isinstance(color, dict):
        out["color"] = {k: int(color.get(k) or 0) for k in ("r", "g", "b")}
    if st.get("colorTemInKelvin") is not None:
        out["ct"] = int(st["colorTemInKelvin"])
    if st.get("mode") is not None:
        out["mode"] = st["mode"]
    if st.get("connected") is not None:
        out["online"] = str(st["connected"]).lower() == "true"
    return out


def normalize_api(caps: list[dict[str, Any]]) -> dict[str, Any]:
    """Platform API state capabilities -> the state keys."""
    out: dict[str, Any] = {}
    for c in caps:
        v = (c.get("state") or {}).get("value")
        if v is None or v == "":
            continue
        inst = c.get("instance")
        if inst == "online":
            out["online"] = str(v).lower() == "true"
        elif inst == "powerSwitch":
            out["onOff"] = int(v)
        elif inst == "brightness":
            out["brightness"] = int(v)
        elif inst == "colorRgb":
            rgb = int(v)
            out["color"] = {"r": (rgb >> 16) & 0xFF, "g": (rgb >> 8) & 0xFF, "b": rgb & 0xFF}
        elif inst == "colorTemperatureK":
            out["ct"] = int(v)
        elif inst == "oscillationToggle":
            out["oscillation"] = int(v)
        elif inst == "workMode" and isinstance(v, dict):
            out["workMode"] = v.get("workMode")
            out["modeValue"] = v.get("modeValue")
    return out


# ---------------------------------------------------------------- colour


def rgb_to_hs(r: int, g: int, b: int) -> tuple[float, float]:
    """(hue in degrees, saturation in percent) from RGB."""
    rf, gf, bf = r / 255, g / 255, b / 255
    mx, mn = max(rf, gf, bf), min(rf, gf, bf)
    d = mx - mn
    h = 0.0
    if d > 0:
        if mx == rf:
            h = math.fmod((gf - bf) / d, 6)
        elif mx == gf:
            h = (bf - rf) / d + 2
        else:
            h = (rf - gf) / d + 4
        h *= 60
        if h < 0:
            h += 360
    s = 0.0 if mx == 0 else d / mx
    return round(h, 1), round(s * 100, 1)


def hs_to_rgb(hue: float, sat: float) -> dict[str, int]:
    """RGB at full value from hue (degrees) and saturation (percent)."""
    h = math.fmod(math.fmod(hue, 360) + 360, 360)
    s = max(0.0, min(100.0, sat)) / 100
    c = s
    x = c * (1 - abs(math.fmod(h / 60, 2) - 1))
    m = 1 - c
    r = g = b = 0.0
    if h < 60:
        r, g = c, x
    elif h < 120:
        r, g = x, c
    elif h < 180:
        g, b = c, x
    elif h < 240:
        g, b = x, c
    elif h < 300:
        r, b = x, c
    else:
        r, b = c, x
    return {"r": round_half_up((r + m) * 255), "g": round_half_up((g + m) * 255), "b": round_half_up((b + m) * 255)}


def pct_to_255(pct: int) -> int:
    return round_half_up(clamp(int(pct), 0, 100) * 255 / 100)


def from_255(value: int) -> int:
    """HA brightness (1-255) -> Govee percent, never 0 for a light that's meant to be on."""
    return clamp(round_half_up(value * 100 / 255), 1, 100)


# ---------------------------------------------------------------- fan speeds


def level_for_step(step: int, n: int) -> int:
    """Percent for step `step` of `n`, rounded down as Home Assistant's fan helpers do, so that
    step_for_level gives the same step back (half-up would show step 1 of 8 as 13%, which is step 2)."""
    return step * 100 // n if n else 0


def step_for_level(level: int, n: int) -> int:
    return clamp(math.ceil(level * n / 100), 1, n) if n else 0


def mode_label(name: Any) -> str:
    """A Govee fan mode's name as shown (FanSpeed is "Fixed speed", Storm is "Turbo")."""
    return MODE_LABELS.get(str(name), str(name))


# ---------------------------------------------------------------- state -> Home Assistant values


@dataclass
class LightView:
    is_on: bool | None
    brightness_pct: int | None
    color_mode: str | None  # "ct", "hs", or None while unknown
    hs: tuple[float, float] | None
    kelvin: int | None
    scene: bool
    effect: str | None  # scene name while one runs ("unknown" if started elsewhere), else None


def light_view(s: dict[str, Any]) -> LightView:
    on = None if s.get("onOff") is None else bool(s["onOff"])
    bri = None if s.get("brightness") is None else clamp(int(s["brightness"]), 0, 100)
    ct = int(s.get("ct") or 0)
    c = s.get("color")
    mode = hs = kelvin = None
    if ct > 0:
        mode, kelvin = "ct", ct
    elif c and (c.get("r") or c.get("g") or c.get("b")):
        mode, hs = "hs", rgb_to_hs(c["r"], c["g"], c["b"])
    scene = s.get("scene") is True
    effect = (s.get("effect") or "unknown") if scene else None
    return LightView(on, bri, mode, hs, kelvin, scene, effect)


@dataclass
class FanView:
    is_on: bool | None
    percentage: int | None
    preset: str | None
    oscillating: bool | None


def fan_view(s: dict[str, Any], caps: dict[str, Any]) -> FanView:
    speeds: list[Any] = caps.get("speeds") or []
    modes: list[list[Any]] = caps.get("modes") or []
    on = None if s.get("onOff") is None else bool(s["onOff"])
    pct = preset = None
    wm = s.get("workMode")
    if s.get("onOff") == 0:
        pct = 0
    elif wm is not None and caps.get("speedMode") is not None and wm == caps["speedMode"] and speeds:
        if s.get("modeValue") in speeds:
            pct = level_for_step(speeds.index(s["modeValue"]) + 1, len(speeds))
    elif wm is not None:
        m = next((m for m in modes if m[1] == wm), None)
        preset = mode_label(m[0]) if m else str(wm)
    osc = None if s.get("oscillation") is None else bool(s["oscillation"])
    return FanView(on, pct, preset, osc)


def preset_modes(caps: dict[str, Any]) -> list[str]:
    """The fan's modes other than the speed mode (that one is the percentage)."""
    return [mode_label(m[0]) for m in (caps.get("modes") or []) if m[1] != caps.get("speedMode")]


# ---------------------------------------------------------------- commands


# Each send item carries `keys`: the optimistic-state keys it alone is responsible for. The coordinator
# uses this to know which keys a given item set, so that on a partial failure (e.g. one item driven over
# BLE while a sibling falls back to the API and fails) it rolls back only the keys of the item that
# failed, not ones another transport already applied.


def power(v: int) -> dict[str, Any]:
    return {
        "via": "iot",
        "cmd": "turn",
        "data": {"val": v},
        "api": {"type": "devices.capabilities.on_off", "instance": "powerSwitch", "value": v},
        "keys": ["onOff"],
    }


def brightness_send(level: int) -> dict[str, Any]:
    return {
        "via": "iot",
        "cmd": "brightness",
        "data": {"val": level},
        "api": {"type": "devices.capabilities.range", "instance": "brightness", "value": level},
        "keys": ["brightness"],
    }


def color_send(rgb: dict[str, int]) -> dict[str, Any]:
    return {
        "via": "iot",
        "cmd": "colorwc",
        "data": {"color": dict(rgb), "colorTemInKelvin": 0},
        "api": {
            "type": "devices.capabilities.color_setting",
            "instance": "colorRgb",
            "value": (rgb["r"] << 16) + (rgb["g"] << 8) + rgb["b"],
        },
        "keys": ["color", "ct", "effect", "scene"],  # a colour also clears CT and any scene/effect
    }


def ct_send(k: int) -> dict[str, Any]:
    return {
        "via": "iot",
        "cmd": "colorwc",
        "data": {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": k},
        "api": {"type": "devices.capabilities.color_setting", "instance": "colorTemperatureK", "value": k},
        "keys": ["ct", "effect", "scene"],  # a CT set also clears any scene/effect
    }


def _power_on_first(s: dict[str, Any], plan: Plan) -> None:
    """Turn the light on before what depends on it: some lights ignore brightness and colour while off."""
    if s.get("onOff") == 1 or plan.optimistic.get("onOff") == 1:
        return
    plan.send.append(power(1))
    plan.optimistic["onOff"] = 1


def plan_power(on: bool) -> Plan:
    v = 1 if on else 0
    return Plan([power(v)], {"onOff": v})


def plan_light_on(
    s: dict[str, Any],
    caps: dict[str, Any],
    *,
    brightness: int | None = None,
    hs: tuple[float, float] | None = None,
    kelvin: int | None = None,
    scene: list[Any] | None = None,
) -> Plan:
    """light.turn_on: brightness (percent), a colour (hue degrees, saturation percent), a colour
    temperature, or a scene entry [name, "scene"|"diy", API value]; nothing = just on."""
    plan = Plan()
    if scene is not None:
        plan.send.append(
            {
                "via": "api",
                "api": {
                    "type": "devices.capabilities.dynamic_scene",
                    "instance": "diyScene" if scene[1] == "diy" else "lightScene",
                    "value": scene[2],
                },
                "keys": ["effect", "scene", "onOff"],
            }
        )
        plan.optimistic.update(effect=scene[0], scene=True, onOff=1)
        if brightness is not None:
            plan.send.append(brightness_send(clamp(brightness, 1, 100)))
            plan.optimistic["brightness"] = clamp(brightness, 1, 100)
        return plan
    if hs is not None:
        rgb = hs_to_rgb(hs[0], hs[1])
        _power_on_first(s, plan)
        plan.send.append(color_send(rgb))
        plan.optimistic.update(color=rgb, ct=0, effect=None, scene=False)
    elif kelvin is not None:
        lo, hi = caps.get("ct") or CT_RANGE
        k = clamp(int(kelvin), int(lo), int(hi))
        _power_on_first(s, plan)
        plan.send.append(ct_send(k))
        plan.optimistic.update(ct=k, effect=None, scene=False)
    if brightness is not None:
        if brightness <= 0:
            return plan_power(False)
        level = clamp(brightness, 1, 100)
        _power_on_first(s, plan)
        plan.send.append(brightness_send(level))
        plan.optimistic["brightness"] = level
    if not plan.send:
        return plan_power(True)
    return plan


def _require_speeds(caps: dict[str, Any]) -> list[Any]:
    speeds = caps.get("speeds") or []
    if not speeds or caps.get("speedMode") is None:
        raise ValueError(API_KEY_NEEDED)
    return speeds


def plan_fan_step(caps: dict[str, Any], step: int) -> Plan:
    if step <= 0:
        return plan_power(False)
    speeds = _require_speeds(caps)
    step = clamp(step, 1, len(speeds))
    value = speeds[step - 1]
    send = {
        "via": "api",
        "api": {
            "type": "devices.capabilities.work_mode",
            "instance": "workMode",
            "value": {"workMode": caps["speedMode"], "modeValue": value},
        },
        "keys": ["onOff", "workMode", "modeValue", "lastSpeed"],
    }
    return Plan([send], {"onOff": 1, "workMode": caps["speedMode"], "modeValue": value, "lastSpeed": value})


def plan_fan_percentage(caps: dict[str, Any], pct: int) -> Plan:
    pct = clamp(int(pct), 0, 100)
    if pct == 0:
        return plan_power(False)
    return plan_fan_step(caps, step_for_level(pct, len(_require_speeds(caps))))


def plan_fan_mode(s: dict[str, Any], caps: dict[str, Any], name: str) -> Plan:
    modes = caps.get("modes") or []
    if not modes:
        raise ValueError("fan modes need the Govee API key (if it's set, reload the integration)")
    m = next((m for m in modes if str(m[0]).lower() == name.lower() or mode_label(m[0]).lower() == name.lower()), None)
    if m is None:
        raise ValueError(f"this fan has no mode '{name}'; it has {', '.join(mode_label(x[0]) for x in modes)}")
    if m[1] == caps.get("speedMode"):
        # The speed mode needs a step: go back to the last one used.
        speeds = caps.get("speeds") or []
        step = speeds.index(s["lastSpeed"]) + 1 if s.get("lastSpeed") in speeds else 0
        if step < 1 and s.get("modeValue") in speeds:
            step = speeds.index(s["modeValue"]) + 1
        if step < 1:
            step = max(1, math.ceil(len(speeds) / 2))
        return plan_fan_step(caps, step)
    send = {
        "via": "api",
        "api": {"type": "devices.capabilities.work_mode", "instance": "workMode", "value": {"workMode": m[1], "modeValue": 0}},
        "keys": ["onOff", "workMode", "modeValue"],
    }
    return Plan([send], {"onOff": 1, "workMode": m[1], "modeValue": 0})


def plan_segment(
    caps: dict[str, Any],
    labels: list[int],
    *,
    rgb: dict[str, int] | None = None,
    brightness: int | None = None,
) -> Plan:
    """Paint or dim a set of segments. `labels` are 1-based display indices (as the Govee app
    shows them); they're translated to the device's actual indices from `caps["segments"]`.
    Exactly one of rgb or brightness must be given; both together run as two writes (brightness
    first, then colour, matching the Govee app). Raises ValueError for anything out of range or
    a device without segmented capabilities."""
    seg = caps.get("segments")
    if not seg:
        raise ValueError("this device has no segmented colour capability")
    first, count = int(seg[0]), int(seg[1])
    if not labels:
        raise ValueError("segments is empty")
    deduped = sorted({int(n) for n in labels})
    if any(n < 1 or n > count for n in deduped):
        raise ValueError(f"segment must be between 1 and {count}")
    indices = [first + n - 1 for n in deduped]  # 1-based label -> device index
    if rgb is None and brightness is None:
        raise ValueError("pass exactly one of rgb_color or brightness")
    plan = Plan()
    if brightness is not None:
        lo, hi = caps.get("segmentBrightness") or [0, 100]
        level = clamp(int(brightness), int(lo), int(hi))
        plan.send.append(
            {
                "via": "api",
                "api": {
                    "type": "devices.capabilities.segment_color_setting",
                    "instance": "segmentedBrightness",
                    "value": {"segment": indices, "brightness": level},
                },
                "keys": [],
            }
        )
    if rgb is not None:
        value = (int(rgb.get("r", 0)) << 16) + (int(rgb.get("g", 0)) << 8) + int(rgb.get("b", 0))
        plan.send.append(
            {
                "via": "api",
                "api": {
                    "type": "devices.capabilities.segment_color_setting",
                    "instance": "segmentedColorRgb",
                    "value": {"segment": indices, "rgb": value},
                },
                "keys": [],
            }
        )
    return plan


def plan_oscillation(on: bool) -> Plan:
    v = 1 if on else 0
    send = {
        "via": "api",
        "api": {"type": "devices.capabilities.toggle", "instance": "oscillationToggle", "value": v},
        "keys": ["oscillation"],
    }
    return Plan([send], {"oscillation": v})


# ---------------------------------------------------------------- confirmation


def expect_for(cmd: str, data: dict[str, Any]) -> dict[str, Any]:
    """What a device should report once an MQTT or LAN command has worked (MQTT state keys)."""
    if cmd == "turn":
        return {"onOff": data["val"]}
    if cmd == "brightness":
        return {"brightness": data["val"]}
    if cmd == "colorwc":
        k = int(data.get("colorTemInKelvin") or 0)
        return {"colorTemInKelvin": k} if k > 0 else {"color": data["color"]}
    return {}


def report_matches(expect: dict[str, Any], st: dict[str, Any]) -> bool:
    """True when a report shows every value in `expect` (small differences allowed)."""
    if not expect:
        return False
    for k, v in expect.items():
        got = st.get(k)
        if got is None:
            return False
        try:
            if k == "brightness":
                ok = abs(int(got) - int(v)) <= 1
            elif k == "colorTemInKelvin":
                ok = abs(int(got) - int(v)) <= 50
            elif k == "color":
                ok = isinstance(got, dict) and isinstance(v, dict)
                ok = ok and all(abs(int(got.get(c) or 0) - int(v.get(c) or 0)) <= 3 for c in ("r", "g", "b"))
            else:
                ok = str(got) == str(v)
        except (TypeError, ValueError):
            ok = False
        if not ok:
            return False
    return True


def lan_data(data: dict[str, Any]) -> dict[str, Any]:
    """The LAN API spells the value "value" where MQTT uses "val"."""
    return {"value": data["val"]} if "val" in data else data


# ---------------------------------------------------------------- scenes as effects


def scene_names(scenes: list[list[Any]]) -> list[str]:
    """Unique names for a light's scene list; a repeated name gets " (2)", " (3)"..."""
    out: list[str] = []
    seen: set[str] = set()
    for e in scenes:
        name = str(e[0])
        key, n = name, 2
        while key in seen:
            key = f"{name} ({n})"
            n += 1
        seen.add(key)
        out.append(key)
    return out


def find_scene(scenes: list[list[Any]], query: str) -> int:
    """Index of a scene by unique name (exact, ignoring case), else the first containing it; -1 if none."""
    q = (query or "").strip().lower()
    if not q:
        return -1
    names = scene_names(scenes)
    for i, n in enumerate(names):
        if n.lower() == q:
            return i
    for i, e in enumerate(scenes):
        if q in str(e[0]).lower():
            return i
    return -1


def combine_scene_lists(lists: dict[str, list[list[Any]]]) -> list[list[Any]]:
    """Govee scenes first, then DIY scenes named "DIY: ..."."""
    return [list(e) for e in lists.get("scene") or []] + [
        [f"DIY: {e[0]}", e[1], e[2]] for e in lists.get("diy") or []
    ]


def parse_scene_options(payload: dict[str, Any] | None, kind: str) -> list[list[Any]] | None:
    """A /device/scenes or /device/diy-scenes answer -> [[name, kind, value], ...], or None if unreadable."""
    caps = (payload or {}).get("capabilities")
    if not isinstance(caps, list):
        return None
    out: list[list[Any]] = []
    for c in caps:
        if c.get("type") != "devices.capabilities.dynamic_scene":
            continue
        for o in ((c.get("parameters") or {}).get("options") or []):
            if o.get("name") and o.get("value") is not None:
                out.append([o["name"], kind, o["value"]])
    return out

