# Per-segment control for RGBIC strips

RGBIC strips (H612B and most H61xx / H70xx strip-like models) are segmented: each
addressable pixel can be a different colour. The integration's main light entity
paints one colour across the whole strip; this adds per-segment control through
the Platform API, as a service.

## What the Platform API gives us

Two capabilities on segmented models:

- `devices.capabilities.segment_color_setting` / instance `segmentedColorRgb`:
  write one RGB value to a set of segment indices.
- `devices.capabilities.segment_color_setting` / instance `segmentedBrightness`:
  write a brightness percent to a set of segment indices.

The segment set is discovered from the `segmentedColorRgb` capability's `segment`
field: an array with `size: {min, max}` (display labels, 1-based) and
`elementRange: {min, max}` (actual indices, 0-based). Following govee2mqtt's
`platform_api.rs::supports_segmented_rgb`, we trust `size` for the count and
`elementRange.min` for the start, and **ignore `elementRange.max`** — Govee's
developer forum confirms it is often wrong.

Brightness is an integer range `{min, max}` on `segmentedBrightness`.

Capability write body (`control_device`):

```json
{
  "type":     "devices.capabilities.segment_color_setting",
  "instance": "segmentedColorRgb",
  "value":    {"segment": [0, 1, 2], "rgb": 16711680}
}
```

```json
{
  "type":     "devices.capabilities.segment_color_setting",
  "instance": "segmentedBrightness",
  "value":    {"segment": [0], "brightness": 50}
}
```

## HA surface

One entity service on each segment-capable light:

```yaml
service: govee_connect.set_segment
target:
  entity_id: light.living_room_strip
data:
  segments: [1, 2, 3]       # 1-based labels, matching the Govee app
  rgb_color: [255, 0, 0]    # optional: paint these segments red
  brightness: 50            # optional: or set their brightness
```

Rules:

- `segments` is required; each value must be in the device's label range.
- Exactly one of `rgb_color` or `brightness` is given per call. Both in one
  call runs as brightness first, then colour, to match how the Govee app
  sends them (brightness is a state separate from colour on these strips).
- The service raises `HomeAssistantError` if the device has no
  `segmentedColorRgb` capability, no API key is configured, or any value is
  out of range.
- The service is registered only on the main `GoveeLight`; multi-zone
  sub-entities (H60B0 side / ripple) don't get it, since they have their own
  per-zone commands with different encoding.

## No optimistic state

Govee doesn't report per-segment state back (neither Platform API state nor
IoT reports include it), so there's nothing to mirror in HA. The service
sends the write and returns; a failure raises, there's no rollback.

## Rate limit

Writes go through the Platform API only (there's no IoT or LAN form for these
capabilities). Painting a long strip one segment at a time is wasteful, so
`segments` takes a list and batches per RGB value — the Platform API accepts a
list and applies one write. The same 4-way gate as other API commands
(commands ahead of reads) throttles traffic; a 429 pauses reads but lets
commands through, same as every other control path.

## What's not in scope

- No per-segment HA entities. A 30-segment strip as 30 lights clutters the
  UI; a service keeps scripting simple without flooding.
- No BLE/LAN path. The 20-byte frame format has a per-segment RGBIC command
  (`33 05 0b R G B LEFT RIGHT`, documented in `ble_codec.py`), but LEFT/RIGHT
  encoding varies by model and is unverified on any hardware we own. A model
  pinned later (captures + replay) can wire BLE into the same service.
- No DIY-segment effects. The Govee app's DIY scenes include per-segment
  animations; those go through the scene list (`light.turn_on effect:`), not
  this service.

## Port to hubitat-govee

Mirrors in the Hubitat app:

- `capabilitySummary` reads the same two capabilities and stores
  `segments` (count) and `segmentBrightness` (min/max).
- `govee-light` driver exposes `setSegmentColor(segments, color)` and
  `setSegmentLevel(segments, level)` commands, routed through the normal
  Platform API dispatcher in `govee-connect.groovy`.
