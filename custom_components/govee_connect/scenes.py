"""Scenes over the LAN: Govee's per-model scene library and the ptReal frames that start a scene.

Frame layout from govee2mqtt (SetSceneCode) and AlgoClaw's decoding of the Govee app; the
per-model rules are protocol facts from AlgoClaw (github.com/AlgoClaw/Govee,
model_specific_parameters.json), re-implemented here as in hubitat-govee. No HA imports.
"""

from __future__ import annotations

import base64
from typing import Any

# Each rule is [hex to strip from the start of the data, hex to put in its place, hex after the
# scene code]; the first rule whose prefix matches is used. Models not listed use the default rule,
# but only for scene types 0-4, the family it's verified on: newer families (e.g. the H60B0's
# type 6) need a rule nobody has published, so those scenes use the API.
SCENE_RULES: dict[str, list[list[str]]] = {
    "H6022": [["41", "585a", ""], ["00", "04", ""]],
    "H6052": [["0111", "07", ""]],
    "H6065": [["12000c000f", "04", "0247"], ["1200000000", "04", "0047"]],
    "H6066": [["1200000000", "04", ""], ["1d", "", ""]],
    "H6092": [["21", "560b", ""]],
    "H610A": [],
    "H6079": [],
}
DEFAULT_SCENE_RULE = ["", "02", ""]
DEFAULT_RULE_MAX_TYPE = 4

# A library scene: [code, base64 param, sceneType].
LibraryScene = list[Any]


def scene_library(categories: list[dict[str, Any]]) -> dict[str, dict[str, LibraryScene]]:
    """Library categories -> lookups by the API's scene value: paramId ("p"), and sceneId ("s") as a fallback."""
    by_param: dict[str, LibraryScene] = {}
    by_scene: dict[str, LibraryScene] = {}
    for c in categories:
        for sc in c.get("scenes") or []:
            for e in sc.get("lightEffects") or []:
                code = int(e.get("sceneCode") or 0)
                if not code:
                    continue
                entry = [code, str(e.get("scenceParam") or ""), int(e.get("sceneType") or sc.get("sceneType") or 0)]
                if e.get("scenceParamId") is not None:
                    by_param[str(e["scenceParamId"])] = entry
                if sc.get("sceneId") is not None and str(sc["sceneId"]) not in by_scene:
                    by_scene[str(sc["sceneId"])] = entry
    return {"p": by_param, "s": by_scene}


def library_scene(lib: dict[str, dict[str, LibraryScene]] | None, value: Any) -> LibraryScene | None:
    """[code, param, type] for an API scene value {id, paramId}, if the model's library has it."""
    if not lib or not isinstance(value, dict):
        return None
    return lib["p"].get(str(value.get("paramId"))) or lib["s"].get(str(value.get("id")))


def lan_scene_frames(sku: str, scene: LibraryScene) -> list[str] | None:
    """The ptReal frames for a library scene on this model, or None when it should go through the API."""
    code = int(scene[0])
    param = str(scene[1] or "")
    if not param:
        # No parameter data: the scene code alone switches the scene.
        return scene_frames(code, "", None)
    hexdata = base64.b64decode(param).hex()
    rules = SCENE_RULES.get(sku)
    if rules is None:
        stype = int((scene[2] if len(scene) > 2 else 0) or 0)
        if stype > DEFAULT_RULE_MAX_TYPE:
            return None
        rules = [DEFAULT_SCENE_RULE]
    rule = next((r for r in rules if hexdata.startswith(r[0])), None)
    # A model with rules but none matching: the data goes as it is.
    return scene_frames(code, param, rule or ["", "", ""])


def scene_frames(code: int, param_b64: str, rule: list[str] | None = DEFAULT_SCENE_RULE) -> list[str]:
    """The ptReal frames that start a scene (base64, 20 bytes each): the scene's parameter data in
    numbered a3 lines, then 33 05 04 <code>. Each line is padded to 19 bytes and ends with an XOR
    checksum. `rule` None sends only the code line."""
    frames: list[str] = []
    if rule is not None and param_b64:
        hexdata = base64.b64decode(param_b64).hex()
        strip = rule[0] or ""
        if strip and hexdata.startswith(strip):
            hexdata = hexdata[len(strip) :]
        frames.extend(data_frames(list(bytes.fromhex(rule[1] or "")) + list(bytes.fromhex(hexdata))))
    tail = list(bytes.fromhex(rule[2] or "")) if rule else []
    frames.append(_finish([0x33, 0x05, 0x04, code & 0xFF, (code >> 8) & 0xFF, *tail]))
    return frames


def data_frames(payload: list[int]) -> list[str]:
    """The numbered a3 lines carrying arbitrary command data (the header line holds the line count).
    Used for scene parameters and for the H60B0 ripple colour palette (`ble_codec.ripple_palette`)."""
    data = [0xA3, 0x00, 0x01, 0x00]
    lines = 0
    last_marker = 1
    for b in payload:
        if len(data) % 19 == 0:
            lines += 1
            data.append(0xA3)
            last_marker = len(data)
            data.append(lines)
        data.append(b)
    # The last line is marked 0xff instead of its number; the header carries the line count.
    data[last_marker] = 0xFF
    data[3] = lines + 1
    return [_finish(data[i : i + 19]) for i in range(0, len(data), 19)]


def _finish(chunk: list[int]) -> str:
    out = bytearray(20)
    x = 0
    for i, b in enumerate(chunk):
        out[i] = b & 0xFF
        x ^= b & 0xFF
    out[19] = x
    return base64.b64encode(bytes(out)).decode()
