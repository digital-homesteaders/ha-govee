"""The mapping and scene functions, ported check by check from hubitat-govee's tests/MappingTest.groovy."""

from __future__ import annotations

import base64

import pytest

from custom_components.govee_connect import mapping, scenes

from .conftest import API_DEVICES, LIBRARY_H6072, fixture


def caps_for(sku: str) -> dict:
    return mapping.capability_summary(next(d for d in API_DEVICES if d["sku"] == sku)["capabilities"])


def test_client_id_matches_hubitat_and_is_its_own() -> None:
    # The Hubitat app's id for the same email, as its test pins it.
    assert mapping.client_id_for(" Owner@Example.com ", "hubitat-govee") == "218a537e3b005148bcdccfad4f4cc94c"
    # Home Assistant gets a different stable id, so the two don't clash on one account.
    ha = mapping.client_id_for("owner@example.com")
    assert ha == mapping.client_id_for(" OWNER@example.com") and ha != "218a537e3b005148bcdccfad4f4cc94c" and len(ha) == 32


def test_mqtt_state_from_a_real_h6052_report() -> None:
    s = mapping.normalize_iot({"brightness": 3, "color": {"b": 255, "g": 8, "r": 13}, "colorTemInKelvin": 0, "connected": "true", "mode": 4, "onOff": 0, "result": 1})
    assert s == {"onOff": 0, "brightness": 3, "color": {"r": 13, "g": 8, "b": 255}, "ct": 0, "mode": 4, "online": True}
    assert mapping.normalize_iot({"onOff": 1, "result": 1}) == {"onOff": 1}
    assert mapping.normalize_iot({"connected": "false"})["online"] is False


def test_api_state_capabilities() -> None:
    s = mapping.normalize_api([
        {"instance": "online", "state": {"value": True}}, {"instance": "powerSwitch", "state": {"value": 1}},
        {"instance": "brightness", "state": {"value": 40}}, {"instance": "colorRgb", "state": {"value": 0xFF8000}},
        {"instance": "colorTemperatureK", "state": {"value": ""}}, {"instance": "workMode", "state": {"value": {"workMode": 1, "modeValue": 3}}},
        {"instance": "oscillationToggle", "state": {"value": 0}},
    ])
    assert s == {"online": True, "onOff": 1, "brightness": 40, "color": {"r": 255, "g": 128, "b": 0}, "workMode": 1, "modeValue": 3, "oscillation": 0}


def test_capability_summary() -> None:
    f = caps_for("H7111")
    assert f["speedMode"] == 1 and f["speeds"] == [1, 2, 3, 4, 5, 6, 7, 8]
    assert [m[0] for m in f["modes"]] == ["FanSpeed", "Custom", "Auto", "Sleep", "Nature", "Storm"]
    assert "oscillationToggle" in f["instances"]
    light = caps_for("H6052")
    assert light["ct"] == [2000, 9000] and light["brightness"] == [1, 100] and "segmentedColorRgb" in light["instances"]
    # Segment range follows govee2mqtt: size gives the count (15 labels 1..15), elementRange.min gives the
    # first actual index, elementRange.max is ignored (Govee's payloads report a bogus value for it).
    assert light["segments"] == [0, 15] and light["segmentBrightness"] == [0, 100]


def test_light_view_rgb_and_ct() -> None:
    v = mapping.light_view({"onOff": 1, "brightness": 3, "color": {"r": 13, "g": 8, "b": 255}, "ct": 0})
    assert v.is_on and v.brightness_pct == 3 and v.color_mode == "hs"
    assert v.hs is not None and abs(v.hs[0] - 241.2) < 1 and abs(v.hs[1] - 96.9) < 0.5
    # Colour temperature wins over a stale colour.
    v = mapping.light_view({"onOff": 0, "brightness": 100, "color": {"r": 0, "g": 0, "b": 0}, "ct": 6500})
    assert v.is_on is False and v.color_mode == "ct" and v.kelvin == 6500 and v.hs is None


def test_light_view_scene() -> None:
    assert mapping.light_view({"scene": True, "effect": "Forest"}).effect == "Forest"
    assert mapping.light_view({"scene": True}).effect == "unknown"
    assert mapping.light_view({"scene": False, "effect": None}).effect is None


def test_fan_view() -> None:
    caps = caps_for("H7111")
    v = mapping.fan_view({"onOff": 1, "workMode": 1, "modeValue": 8, "oscillation": 1}, caps)
    assert v.percentage == 100 and v.preset is None and v.oscillating is True
    assert mapping.fan_view({"onOff": 1, "workMode": 1, "modeValue": 4}, caps).percentage == 50
    assert mapping.fan_view({"onOff": 0, "workMode": 1, "modeValue": 4}, caps).percentage == 0
    assert mapping.fan_view({"onOff": 1, "workMode": 3, "modeValue": 0}, caps).preset == "Auto"
    assert mapping.fan_view({"onOff": 1, "workMode": 7, "modeValue": 0}, caps).preset == "Turbo"
    assert mapping.preset_modes(caps) == ["Custom", "Auto", "Sleep", "Nature", "Turbo"]
    # Only MQTT power, no API key.
    v = mapping.fan_view({"onOff": 1}, {})
    assert v.is_on and v.percentage is None and v.preset is None


def test_plan_power() -> None:
    p = mapping.plan_power(True)
    assert p.send == [{"via": "iot", "cmd": "turn", "data": {"val": 1}, "api": {"type": "devices.capabilities.on_off", "instance": "powerSwitch", "value": 1}, "keys": ["onOff"]}]
    assert p.optimistic == {"onOff": 1}
    assert mapping.plan_power(False).send[0]["data"] == {"val": 0}
    assert mapping.plan_light_on({}, {}).send[0]["cmd"] == "turn"


def test_plan_brightness_turns_an_off_light_on() -> None:
    p = mapping.plan_light_on({"onOff": 0}, {}, brightness=40)
    assert [s["cmd"] for s in p.send] == ["turn", "brightness"] and p.send[1]["data"] == {"val": 40}
    assert p.optimistic == {"onOff": 1, "brightness": 40}
    assert [s["cmd"] for s in mapping.plan_light_on({"onOff": 1}, {}, brightness=40).send] == ["brightness"]
    assert [s["cmd"] for s in mapping.plan_light_on({"onOff": 1}, {}, brightness=0).send] == ["turn"]


def test_plan_colour() -> None:
    p = mapping.plan_light_on({"onOff": 0}, {}, hs=(0, 100), brightness=50)
    assert [s["cmd"] for s in p.send] == ["turn", "colorwc", "brightness"], "on first: some lights ignore colour while off"
    assert p.send[1]["data"] == {"color": {"r": 255, "g": 0, "b": 0}, "colorTemInKelvin": 0}
    assert p.send[1]["api"] == {"type": "devices.capabilities.color_setting", "instance": "colorRgb", "value": 0xFF0000}
    assert p.optimistic == {"onOff": 1, "color": {"r": 255, "g": 0, "b": 0}, "ct": 0, "effect": None, "scene": False, "brightness": 50}
    # A colour alone leaves brightness alone (Hubitat's "Set Color keeps the current brightness").
    assert [s["cmd"] for s in mapping.plan_light_on({"onOff": 1}, {}, hs=(120, 50)).send] == ["colorwc"]


def test_plan_colour_temperature() -> None:
    assert [s["cmd"] for s in mapping.plan_light_on({"onOff": 0}, {}, kelvin=3000).send] == ["turn", "colorwc"]
    p = mapping.plan_light_on({"onOff": 1}, {"ct": [2700, 6500]}, kelvin=12000)
    assert p.send[0]["data"] == {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 6500}
    assert p.optimistic == {"ct": 6500, "effect": None, "scene": False}
    assert mapping.plan_light_on({"onOff": 1}, {}, kelvin=1000).send[0]["data"]["colorTemInKelvin"] == 2000


def test_plan_scene() -> None:
    p = mapping.plan_light_on({"onOff": 0}, {}, scene=["Sunrise", "scene", {"paramId": 1681, "id": 1606}])
    assert p.send == [{"via": "api", "api": {"type": "devices.capabilities.dynamic_scene", "instance": "lightScene", "value": {"paramId": 1681, "id": 1606}}, "keys": ["effect", "scene", "onOff"]}]
    assert p.optimistic == {"effect": "Sunrise", "scene": True, "onOff": 1}
    assert mapping.plan_light_on({}, {}, scene=["DIY: Mine", "diy", 8455]).send[0]["api"]["instance"] == "diyScene"


def test_scene_names_and_lookup() -> None:
    lst = [["Forest", "scene", 1], ["Sunrise", "scene", 2], ["Forest", "scene", 3], ["DIY: Mine", "diy", 4]]
    assert mapping.scene_names(lst) == ["Forest", "Sunrise", "Forest (2)", "DIY: Mine"]
    assert mapping.find_scene(lst, "forest (2)") == 2
    assert mapping.find_scene(lst, "sun") == 1
    assert mapping.find_scene(lst, "mine") == 3
    assert mapping.find_scene(lst, "") == -1 and mapping.find_scene(lst, "nope") == -1
    assert mapping.combine_scene_lists({"scene": [["A", "scene", 1]], "diy": [["B", "diy", 2]]}) == [["A", "scene", 1], ["DIY: B", "diy", 2]]


def _hex_lines(frames: list[str]) -> list[str]:
    return [" ".join(f"{b:02x}" for b in base64.b64decode(f)) for f in frames]


def test_scene_frames_match_govee2mqtt() -> None:
    """Byte-identical to govee2mqtt's snapshot (Forest, code 212)."""
    param = "AyYAAQAKAgH/GQG0CgoCyBQF//8AAP//////AP//lP8AFAGWAAAAACMAAg8FAgH/FAH7AAAB+goEBP8AtP8AR///4/8AAAAAAAAAABoAAAABAgH/BQHIFBQC7hQBAP8AAAAAAAAAAA=="
    expected = """
a3 00 01 07 02 03 26 00 01 00 0a 02 01 ff 19 01 b4 0a 0a d9
a3 01 02 c8 14 05 ff ff 00 00 ff ff ff ff ff 00 ff ff 94 12
a3 02 ff 00 14 01 96 00 00 00 00 23 00 02 0f 05 02 01 ff 0a
a3 03 14 01 fb 00 00 01 fa 0a 04 04 ff 00 b4 ff 00 47 ff b3
a3 04 ff e3 ff 00 00 00 00 00 00 00 00 1a 00 00 00 01 02 5d
a3 05 01 ff 05 01 c8 14 14 02 ee 14 01 00 ff 00 00 00 00 92
a3 ff 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 5c
33 05 04 d4 00 00 00 00 00 00 00 00 00 00 00 00 00 00 00 e6
""".strip().splitlines()
    assert _hex_lines(scenes.scene_frames(212, param)) == expected


def test_scene_with_no_data_is_just_the_code_line() -> None:
    assert [base64.b64decode(f).hex() for f in scenes.scene_frames(0x0833, "")] == ["3305043308000000000000000000000000000009"]


@pytest.mark.parametrize("case", fixture("scene-rules.json"), ids=lambda c: f"{c['sku']}-{c['name']}")
def test_per_model_rules_match_algoclaw(case: dict) -> None:
    assert scenes.lan_scene_frames(case["sku"], [case["code"], case["param"], case["sceneType"]]) == case["expected"]


def test_scene_library_lookups() -> None:
    lib = scenes.scene_library(LIBRARY_H6072)
    assert len(lib["p"]) > 50
    assert lib["p"]["1681"][0] == 2099, "Sunrise: paramId 1681, code 2099"
    assert lib["s"]["1606"] == lib["p"]["1681"]
    assert scenes.library_scene(lib, {"paramId": 1681, "id": 1606}) == lib["p"]["1681"]
    assert scenes.library_scene(lib, {"paramId": 0, "id": 1606}) == lib["p"]["1681"]
    assert scenes.library_scene(lib, 8455) is None and scenes.library_scene(None, {"paramId": 1681}) is None


def test_plan_fan_speeds_and_modes() -> None:
    caps = caps_for("H7111")
    assert mapping.plan_fan_percentage(caps, 100).send == [
        {"via": "api", "api": {"type": "devices.capabilities.work_mode", "instance": "workMode", "value": {"workMode": 1, "modeValue": 8}}, "keys": ["onOff", "workMode", "modeValue", "lastSpeed"]}
    ]
    assert mapping.plan_fan_percentage(caps, 1).send[0]["api"]["value"]["modeValue"] == 1
    assert mapping.plan_fan_percentage(caps, 50).send[0]["api"]["value"]["modeValue"] == 4
    assert mapping.plan_fan_percentage(caps, 0).send[0]["cmd"] == "turn"
    # Every step reads back as the percentage that selects it.
    for step in range(1, 9):
        pct = mapping.level_for_step(step, 8)
        assert mapping.plan_fan_percentage(caps, pct).optimistic["modeValue"] == step
    assert mapping.plan_fan_mode({}, caps, "auto").send[0]["api"]["value"] == {"workMode": 3, "modeValue": 0}
    assert mapping.plan_fan_mode({}, caps, "nature").send[0]["api"]["value"] == {"workMode": 6, "modeValue": 0}
    assert mapping.plan_oscillation(True).send[0]["api"]["instance"] == "oscillationToggle"


def test_fan_modes() -> None:
    caps = caps_for("H7111")
    assert mapping.plan_fan_mode({"workMode": 6, "modeValue": 0, "lastSpeed": 3}, caps, "FanSpeed").send[0]["api"]["value"] == {"workMode": 1, "modeValue": 3}
    assert mapping.plan_fan_mode({"workMode": 6, "modeValue": 0}, caps, "FanSpeed").send[0]["api"]["value"] == {"workMode": 1, "modeValue": 4}
    assert mapping.plan_fan_mode({"lastSpeed": 3}, caps, "Fixed speed").send[0]["api"]["value"] == {"workMode": 1, "modeValue": 3}
    # Storm is Turbo in the Govee Home app; both names work.
    assert mapping.plan_fan_mode({}, caps, "Turbo").send[0]["api"]["value"] == {"workMode": 7, "modeValue": 0}
    assert mapping.plan_fan_mode({}, caps, "Storm").send[0]["api"]["value"] == {"workMode": 7, "modeValue": 0}
    no_turbo = {**caps, "modes": [m for m in caps["modes"] if m[0] != "Storm"]}
    with pytest.raises(ValueError, match="this fan has no mode 'Turbo'; it has Fixed speed, Custom, Auto, Sleep, Nature"):
        mapping.plan_fan_mode({}, no_turbo, "Turbo")
    assert mapping.plan_fan_percentage(caps, 75).optimistic["lastSpeed"] == 6


def test_plan_segment() -> None:
    caps = caps_for("H6052")
    # Single segment, colour: label 1 maps to actual index 0 (elementRange.min), RGB packed to 24-bit int.
    plan = mapping.plan_segment(caps, [1], rgb={"r": 255, "g": 0, "b": 0})
    assert plan.send == [
        {"via": "api", "api": {"type": "devices.capabilities.segment_color_setting", "instance": "segmentedColorRgb", "value": {"segment": [0], "rgb": 0xFF0000}}, "keys": []}
    ]
    assert plan.optimistic == {}
    # Several labels, dedup and sorted, translated to device indices.
    plan = mapping.plan_segment(caps, [3, 1, 3, 15], rgb={"r": 0, "g": 128, "b": 255})
    assert plan.send[0]["api"]["value"] == {"segment": [0, 2, 14], "rgb": 0x0080FF}
    # Brightness instead of colour.
    plan = mapping.plan_segment(caps, [5], brightness=50)
    assert plan.send == [
        {"via": "api", "api": {"type": "devices.capabilities.segment_color_setting", "instance": "segmentedBrightness", "value": {"segment": [4], "brightness": 50}}, "keys": []}
    ]
    # Both together: brightness first, then colour (matches how the Govee app stacks them).
    plan = mapping.plan_segment(caps, [2], rgb={"r": 1, "g": 2, "b": 3}, brightness=75)
    assert [i["api"]["instance"] for i in plan.send] == ["segmentedBrightness", "segmentedColorRgb"]
    # Brightness clamped to the API range.
    assert mapping.plan_segment(caps, [1], brightness=150).send[0]["api"]["value"]["brightness"] == 100
    # Out-of-range label is the user's mistake.
    with pytest.raises(ValueError, match="segment must be between 1 and 15"):
        mapping.plan_segment(caps, [16], rgb={"r": 1, "g": 1, "b": 1})
    with pytest.raises(ValueError, match="segment must be between 1 and 15"):
        mapping.plan_segment(caps, [0], rgb={"r": 1, "g": 1, "b": 1})
    with pytest.raises(ValueError, match="segments is empty"):
        mapping.plan_segment(caps, [], rgb={"r": 1, "g": 1, "b": 1})
    with pytest.raises(ValueError, match="pass exactly one"):
        mapping.plan_segment(caps, [1])
    # Neither rgb nor brightness given is the user's mistake; both together is allowed (see above).
    # A device without segmented caps raises cleanly (non-segmented models).
    with pytest.raises(ValueError, match="no segmented colour capability"):
        mapping.plan_segment({}, [1], rgb={"r": 1, "g": 1, "b": 1})


def test_fan_without_api_capabilities() -> None:
    with pytest.raises(ValueError, match="need the Govee API key"):
        mapping.plan_fan_percentage({}, 50)
    with pytest.raises(ValueError, match="fan modes need the Govee API key"):
        mapping.plan_fan_mode({}, {}, "Auto")
    assert mapping.plan_power(True).send[0]["cmd"] == "turn"


def test_speed_steps() -> None:
    assert mapping.step_for_level(1, 8) == 1 and mapping.step_for_level(100, 8) == 8 and mapping.level_for_step(4, 8) == 50


@pytest.mark.parametrize("rgb", [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (13, 8, 255), (255, 128, 0)])
def test_colour_round_trips(rgb: tuple[int, int, int]) -> None:
    h, s = mapping.rgb_to_hs(*rgb)
    out = mapping.hs_to_rgb(h, s)
    scale = 255 / max(rgb)
    for got, want in zip((out["r"], out["g"], out["b"]), rgb, strict=True):
        assert abs(got - want * scale) <= 3


def test_kind_from_sku() -> None:
    assert mapping.guess_kind("H6052") == "light" and mapping.guess_kind("H7111") == "fan" and mapping.guess_kind("H7101") == "fan"
    assert mapping.guess_kind("H7131") is None and mapping.guess_kind("H5179") is None and mapping.guess_kind("H605B") == "light"
    # Outdoor, curtain and Christmas lights are H70xx (review finding 4).
    assert mapping.guess_kind("H7021") == "light" and mapping.guess_kind("H70C1") == "light" and mapping.guess_kind("H70B1") == "light"
    assert mapping.guess_kind("H7121") is None and mapping.guess_kind("H7170") is None


def test_confirmation_matching() -> None:
    assert mapping.expect_for("turn", {"val": 1}) == {"onOff": 1}
    assert mapping.expect_for("colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 3000}) == {"colorTemInKelvin": 3000}
    assert mapping.expect_for("colorwc", {"color": {"r": 1, "g": 2, "b": 3}, "colorTemInKelvin": 0}) == {"color": {"r": 1, "g": 2, "b": 3}}
    assert mapping.report_matches({"brightness": 50}, {"brightness": 51})
    assert not mapping.report_matches({"brightness": 50}, {"brightness": 53})
    assert mapping.report_matches({"colorTemInKelvin": 3000}, {"colorTemInKelvin": 3040})
    assert mapping.report_matches({"color": {"r": 10, "g": 20, "b": 30}}, {"color": {"r": 12, "g": 18, "b": 33}})
    assert not mapping.report_matches({"onOff": 1}, {}) and not mapping.report_matches({}, {"onOff": 1})
    assert mapping.lan_data({"val": 1}) == {"value": 1}


def test_brightness_scale() -> None:
    assert mapping.pct_to_255(100) == 255 and mapping.pct_to_255(50) == 128
    assert mapping.from_255(255) == 100 and mapping.from_255(1) == 1 and mapping.from_255(128) == 50
