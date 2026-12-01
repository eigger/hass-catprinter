"""Constants for the cat printer BLE integration."""

from __future__ import annotations

import base64

from bleak.exc import BleakError
from blesession import BleSessionError
from homeassistant.components.image import Image

from .catprinter_ble import BLEData

DOMAIN = "catprinter"

#: Failures a service call or a poll reports as a Home Assistant error rather
#: than a traceback: session errors, bleak connection/GATT errors, a backend
#: timeout.
EXPECTED_ERRORS = (BleSessionError, BleakError, TimeoutError, RuntimeError)

#: ``hass.data`` key of the domain-wide print lock (see ``data.get_print_lock``).
PRINT_LOCK = f"{DOMAIN}_print_lock"

#: Model chosen by hand when a printer's advertised name matches no profile.
CONF_MODEL = "model"

CONF_POLL_MINUTES = "poll_minutes"
CONF_KEEP_CONNECTION = "keep_connection"
CONF_INTERVAL_MS = "interval_ms"
CONF_PACKET_SIZE_CAP = "packet_size_cap"

#: Options-only opt-in: lets AI agents (the LLM API) print real labels on this
#: printer. It is never part of ``entry.data``, so the setup flow cannot enable it.
CONF_ALLOW_AI_PRINTING = "allow_ai_printing"
DEFAULT_ALLOW_AI_PRINTING = False

#: The printer stays on and reachable for at least an hour while idle, so a
#: 15-minute status poll costs little battery and keeps the sensors fresh.
DEFAULT_POLL_MINUTES = 15
DEFAULT_KEEP_CONNECTION = False

#: 0 means "auto": the device profile value (2-6 ms for most models) on a
#: local adapter, 20 ms through an ESPHome Bluetooth proxy.
DEFAULT_INTERVAL_MS = 0

#: Hard ceiling on packet size regardless of what the printer's profile says.
#: The profile MTU (63-183) and the negotiated MTU are the other two limits;
#: whichever is smallest wins.
DEFAULT_PACKET_SIZE_CAP = 180

#: 384x40 white PNG shown by the image entity until something is printed.
EMPTY_PNG: bytes = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAYAAAAAoAQAAAADfhBAlAAAANklEQVR4nO3QoREAMAzDwFT779xS"
    "Q4X2/FgmPnd2WPbTgYGqQgcGqgodGKgqdGCgqtCB8cNLD9m5AU9GnP9FAAAAAElFTkSuQmCC"
)

ImageAndBLEData = tuple[Image, BLEData]
