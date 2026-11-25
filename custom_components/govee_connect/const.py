"""Constants of the Govee Connect integration (ported from hubitat-govee's app)."""

from __future__ import annotations

DOMAIN = "govee_connect"

CONF_API_KEY = "api_key"
CONF_POLL_MINUTES = "poll_minutes"
CONF_LAN = "lan"
CONF_BLE = "ble"
CONF_CLIENT_ID = "client_id"
CONF_TOKEN = "token"
CONF_ACCOUNT_ID = "account_id"
CONF_ACCOUNT_TOPIC = "account_topic"
CONF_IOT = "iot"

DEFAULT_POLL_MINUTES = 5
POLL_CHOICES = [2, 5, 10, 15, 30]

KIND_LIGHT = "light"
KIND_FAN = "fan"

# Govee device types (Platform API `type`) and the kind of device each becomes.
TYPE_KIND = {"devices.types.light": KIND_LIGHT, "devices.types.fan": KIND_FAN}

# How a device was last reached, as the transport sensor shows it.
TRANSPORTS = {"lan": "local", "ble": "local-ble", "iot": "cloud-live", "api": "cloud-api"}

STORAGE_VERSION = 1

# ---------------------------------------------------------------- timings (seconds)

# Rediscover the account's devices this often (needs a valid token).
DISCOVERY_MAX_AGE_S = 24 * 3600
# A device with no live message for this long is read over the Platform API instead.
QUIET_S = 10 * 60
# Ask every device for its status over MQTT this often (pushes normally arrive by themselves).
STATUS_QUERY_S = 5 * 60
# Unconfirmed MQTT commands in a row before a device's commands go to the API instead,
# and how long before MQTT is tried again for it.
IOT_MISSES_TO_API = 2
IOT_RETRY_S = 7 * 24 * 3600
# A LAN address not heard from in a scan for this long isn't used.
LAN_STALE_S = 16 * 60
LAN_SCAN_S = 5 * 60
# Health: a device silent for LAN_STALE_S is asked; no answer within PROBE_WAIT_S marks it offline
# where silence means something (see coordinator.probe_counts).
PROBE_WAIT_S = 30
STATUS_ANSWERS_TO_TRUST = 2
LAN_TRUST_S = 24 * 3600
# LAN commands a device didn't confirm, in a row, before LAN is paused for it, and for how long.
LAN_MISSES_OFF = 2
LAN_OFF_S = 3600
# Learning a light's mode numbers: a report this soon after a command may still show the old mode;
# later than the max, something else may have changed the light.
MODE_LEARN_MIN_S = 1.0
MODE_LEARN_MAX_S = 30.0
MODE_QUERY_S = 3
# Scene lists that failed to load are tried again after this long.
SCENES_RETRY_S = 30 * 60
# Fans report only power live: read speed and mode this long after power changes.
FAN_REFRESH_S = 2
# When BLE physically drove the fan the cloud is briefly stale, so the speed/mode re-read waits this
# much longer for the device to auto-report to the cloud first — an immediate read would revert the
# just-set power. BLE reads power back itself but not speed/mode, so the read is still needed.
FAN_REFRESH_BLE_S = 8

# MQTT command confirmation.
CONFIRM_QUERY_S = 1.5
CONFIRM_TIMEOUT_S = 6.0
# A report this long after our confirm query is its answer.
QUERY_ANSWER_S = 0.15
# LAN command confirmation: read devStatus after LAN_CONFIRM_S, again LAN_REREAD_S apart up to
# LAN_READS times (a light that fades), resend once, give up after LAN_TIMEOUT_S.
LAN_CONFIRM_S = 0.3
LAN_REREAD_S = 0.4
LAN_READS = 3
LAN_TIMEOUT_S = 2.5

# Flash: on/off this many times for "long" (once for "short"), this far apart.
FLASH_LONG_TIMES = 5
FLASH_S = 0.75
