"""LLM API: lets an AI agent (Assist, or Home Assistant's MCP Server) see the cat
printers, preview a label and, when the printer's owner allowed it, print one.

Printing uses paper and cannot be undone, so the tools are stricter than the
`catprinter.print` action: a preview is the default, real printing needs the
per-printer "Allow AI printing" option, copies are capped, the length of paper
one call may use is capped (the roll is continuous) and each printer takes one
real print per 30 s. Every payload is rendered in the sandbox of
`imagespec.untrusted` (see untrusted_render): what an agent writes may have been
steered by text it read elsewhere, so it gets no local files and only public
https images.

This module needs `homeassistant.helpers.llm`, which older Home Assistant
releases cannot always import; `__init__` imports it lazily and skips it on failure.
"""

from __future__ import annotations

import asyncio
import base64
import logging
import time
from collections.abc import Awaitable, Callable
from functools import wraps
from io import BytesIO
from pathlib import Path
from typing import Any, Concatenate

import voluptuous as vol
from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import area_registry as ar
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import llm
from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH
from homeassistant.util.hass_dict import HassKey
from homeassistant.util.json import JsonObjectType
from imagespec.registry import get_spec, known_types
from imagespec.spec import COMMON_FIELDS, UNSET
from imagespec.untrusted import validate_dlimg_url, validate_untrusted_payload
from imagespec.validate import validate
from PIL import Image

from .catprinter_ble import DEFAULT_DENSITY, DENSITY_MAX, DENSITY_MIN, PrintMode
from .const import CONF_ALLOW_AI_PRINTING, DEFAULT_ALLOW_AI_PRINTING, DOMAIN
from .data import CatPrinterConfigEntry
from .render import DEFAULT_FONT, DEFAULT_HEIGHT
from .services import encode_png, publish_png, send_print
from .session_report import redact_addresses
from .untrusted_render import (
    BACKGROUNDS,
    POLICY,
    canvas_of,
    font_dirs,
    render_untrusted,
)

_LOGGER = logging.getLogger(__name__)

# Home Assistant 2026.10 describes tools to MCP clients, and a tool that declares
# nothing counts as writing. The MCP Server's read-only mode keeps only read-only tools.
# Older releases have no ToolAnnotations, so the attribute is left off there.
_READ_ONLY_ANNOTATIONS = (
    llm.ToolAnnotations(
        read_only=True, destructive=False, idempotent=True, open_world=False
    )
    if hasattr(llm, "ToolAnnotations")
    else None
)
_DESTRUCTIVE_ANNOTATIONS = (
    llm.ToolAnnotations(
        read_only=False, destructive=True, idempotent=False, open_world=False
    )
    if hasattr(llm, "ToolAnnotations")
    else None
)

# A tool should return an `llm.ToolResult` (a bare JSON object is deprecated), but that
# class does not exist in the older releases this integration supports, so wrap only
# when it is there and return the plain dict otherwise. Failures stay
# HomeAssistantError exceptions, which every version understands.
_ToolResult: Any = getattr(llm, "ToolResult", None)


def _tool_result(data: JsonObjectType) -> Any:
    """The tool's answer in the form this Home Assistant expects."""
    return data if _ToolResult is None else _ToolResult(data=data)


def _returns_tool_result[T: llm.Tool, **P](
    call: Callable[Concatenate[T, P], Awaitable[JsonObjectType]],
) -> Callable[Concatenate[T, P], Awaitable[Any]]:
    """Wrap a tool's async_call, which builds a plain dict, into a ToolResult."""

    @wraps(call)
    async def wrapper(self: T, *args: P.args, **kwargs: P.kwargs) -> Any:
        return _tool_result(await call(self, *args, **kwargs))

    return wrapper


API_ID = DOMAIN
API_NAME = "Cat Printer"

MIN_PREVIEW_INTERVAL_S = 5.0
"""Least time between two previews of the same printer (each renders in a child process)."""
MIN_PRINT_INTERVAL_S = 30.0
"""Least time between two LLM prints on the same printer (paper cannot be taken back)."""
WAIT_TIMEOUT_S = 60.0
"""How long print_label waits for the transfer before answering `in_progress`."""
MAX_COPIES = 3
"""Most copies one LLM call may print (the catprinter.print action allows 20)."""
MAX_LENGTH_MM = 150
"""Most paper one LLM call may use per copy, in mm.

The roll is continuous, so nothing but this bounds a print: a model asking for the
service's 4000 px would feed half a metre of paper per copy. 150 mm (15 cm) is a
long shopping or to-do list; it is 1181 px at the 200 dpi models and 1771 px at the
300 dpi ones, and keeps the canvas under the 2000 px side the sandbox accepts."""
MAX_PREVIEW_DATA_URL = 256 * 1024
"""Longest preview data URL returned to the agent (it lands in the model's context)."""
MAX_SUMMARY_PRINTERS = 20
"""Printers named in print_label's description; the rest are left to list_printers."""

_PRINTS: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_llm_prints")
"""entry_id -> time.monotonic() of the last LLM print on that printer."""
_PREVIEWS: HassKey[dict[str, float]] = HassKey(f"{DOMAIN}_llm_previews")
"""entry_id -> time.monotonic() of the last preview of that printer."""

API_PROMPT = (
    "Cat thermal printers (continuous paper roll): call list_printers for the printers, "
    "their printhead width and dpi, get_payload_guide before writing a payload, then "
    "print_label. print_label previews by default (nothing is printed): check the "
    "preview, and only then repeat with preview=false. Printing uses paper and cannot be "
    'undone, and works only on printers whose owner enabled "Allow AI printing"; each '
    f"printer takes one print per {int(MIN_PRINT_INTERVAL_S)} s and at most "
    f"{MAX_LENGTH_MM} mm of paper per copy."
)


def max_height_px(dpi: int | float | None) -> int:
    """Longest canvas (px along the paper) an agent may use at this dpi."""
    return int(MAX_LENGTH_MM * (dpi or 200) / 25.4)


_SCHEMA_MAX_HEIGHT_PX = max_height_px(300)
"""The schema bound is that of the sharpest model; each printer's own is checked after."""


def async_setup_llm_api(hass: HomeAssistant) -> None:
    """Register the API once per Home Assistant instance."""
    llm.async_register_api(hass, CatPrinterLLMAPI(hass=hass, id=API_ID, name=API_NAME))


class CatPrinterLLMAPI(llm.API):
    """The cat printer tools, offered to LLM agents."""

    async def async_get_api_instance(
        self, llm_context: llm.LLMContext
    ) -> llm.APIInstance:
        # MCP clients mostly see tool descriptions only (not the prompt), so the
        # printers go in print_label's description (and not in the prompt, which an Assist
        # agent would then get twice). The shared /api/mcp endpoint is open to every user:
        # names and addresses are listed for administrators only.
        summary = ""
        if await _is_admin(self.hass, llm_context):
            summary = _printer_summary(self.hass)
        extra: dict[str, Any] = {}
        if hasattr(llm, "selector_serializer"):
            # The serializer Home Assistant's own Assist API uses: it returns the
            # "unsupported" marker of whichever schema converter the MCP Server has.
            extra["custom_serializer"] = llm.selector_serializer
        return llm.APIInstance(
            api=self,
            api_prompt=API_PROMPT,
            llm_context=llm_context,
            tools=[ListPrintersTool(), PayloadGuideTool(), PrintLabelTool(summary)],
            **extra,
        )


async def _is_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> bool:
    """Whether the caller is an active administrator."""
    context = llm_context.context
    user = None
    if context is not None and context.user_id:
        user = await hass.auth.async_get_user(context.user_id)
    return user is not None and user.is_active and user.is_admin


async def _require_admin(hass: HomeAssistant, llm_context: llm.LLMContext) -> None:
    """Only an administrator may use the tools.

    Home Assistant checks admin only for the API-specific MCP endpoint, not the
    generic one, and these tools make the integration fetch images and spend paper,
    so they check for themselves.
    """
    if not await _is_admin(hass, llm_context):
        raise HomeAssistantError(
            "The Cat Printer tools are available to administrators only."
        )


# ── Printers ─────────────────────────────────────────────────────────────


def _loaded_entries(hass: HomeAssistant) -> list[CatPrinterConfigEntry]:
    return list(hass.config_entries.async_loaded_entries(DOMAIN))


def _address(entry: CatPrinterConfigEntry) -> str:
    return entry.runtime_data.device.address


def _device_of(
    hass: HomeAssistant, entry: CatPrinterConfigEntry
) -> dr.DeviceEntry | None:
    registry = dr.async_get(hass)
    connection = (CONNECTION_BLUETOOTH, _address(entry))
    # Home Assistant 2026.x deprecates the lookup without a config entry (connections
    # are no longer unique across entries); older releases only have that one.
    if hasattr(registry, "async_get_device_by_connection"):
        return registry.async_get_device_by_connection(connection, entry.entry_id)
    return registry.async_get_device(connections={connection})


def _device_name(hass: HomeAssistant, entry: CatPrinterConfigEntry) -> str:
    device = _device_of(hass, entry)
    return (device and (device.name_by_user or device.name)) or entry.title


def _area_name(hass: HomeAssistant, device: dr.DeviceEntry | None) -> str | None:
    if device is None or device.area_id is None:
        return None
    area = ar.async_get(hass).async_get_area(device.area_id)
    return area.name if area else None


def ai_printing_allowed(entry: CatPrinterConfigEntry) -> bool:
    """Whether the printer's owner let AI agents print real labels on it.

    Only the options count: the setup flow never offers the opt-in, so nothing in
    `entry.data` can turn it on.
    """
    return entry.options.get(CONF_ALLOW_AI_PRINTING, DEFAULT_ALLOW_AI_PRINTING) is True


def _clean(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None}


def printer_info(hass: HomeAssistant, entry: CatPrinterConfigEntry) -> dict[str, Any]:
    """What an agent needs to know about one printer."""
    data = entry.runtime_data
    device = data.device
    ble = data.coordinator.data or device.ble_data
    sensors = ble.sensors
    registry_device = _device_of(hass, entry)
    dpi = ble.dpi or None
    failure = device.reports.last_failure or {}
    last_error = failure.get("error")
    return _clean(
        {
            "name": _device_name(hass, entry),
            "device_id": registry_device.id if registry_device else None,
            "address": _address(entry),
            "model": ble.model_id or None,
            "area": _area_name(hass, registry_device),
            "available": bool(data.coordinator.last_update_success),
            "printing": bool(device.is_printing),
            "dpi": dpi,
            "px_per_mm": round(dpi / 25.4, 1) if dpi else None,
            "printhead_px": ble.printhead_px,
            "max_height_px": max_height_px(dpi),
            "battery": sensors.get("battery"),
            "status": sensors.get("status"),
            "conditions": sensors.get("conditions"),
            "last_error": redact_addresses(str(last_error)) if last_error else None,
            "ai_printing_allowed": ai_printing_allowed(entry),
        }
    )


def _printer_summary(hass: HomeAssistant) -> str:
    """One line per printer for print_label's description (administrators only)."""
    entries = sorted(
        _loaded_entries(hass), key=lambda entry: _device_name(hass, entry).lower()
    )
    lines = []
    for entry in entries[:MAX_SUMMARY_PRINTERS]:
        info = printer_info(hass, entry)
        lines.append(
            f"- {info['name']} (address {info['address']}, printhead "
            f"{info['printhead_px']} px, up to {info['max_height_px']} px long"
            + (", AI printing on" if info["ai_printing_allowed"] else ", preview only")
            + ")"
        )
    if len(entries) > MAX_SUMMARY_PRINTERS:
        lines.append(
            f"- and {len(entries) - MAX_SUMMARY_PRINTERS} more (see list_printers)"
        )
    return "Printers:\n" + "\n".join(lines) if lines else ""


def _compact(address: str) -> str:
    return address.replace(":", "").replace("-", "").strip().upper()


def resolve_printer(hass: HomeAssistant, printer: str) -> CatPrinterConfigEntry:
    """The one loaded printer that `printer` names: address, device id or device name.

    An exact match wins; failing that, a name that contains the text. Several
    matches or none is an error that lists the candidates.
    """
    entries = _loaded_entries(hass)
    wanted = printer.strip()
    lowered = wanted.lower()

    def exact(entry: CatPrinterConfigEntry) -> bool:
        device = _device_of(hass, entry)
        return (
            _compact(_address(entry)) == _compact(wanted)
            or (device is not None and device.id == wanted)
            or _device_name(hass, entry).lower() == lowered
        )

    found = [entry for entry in entries if exact(entry)]
    if not found and lowered:
        found = [
            entry for entry in entries if lowered in _device_name(hass, entry).lower()
        ]
    if len(found) == 1:
        return found[0]

    def describe(entry: CatPrinterConfigEntry) -> str:
        return f"{_device_name(hass, entry)} (address {_address(entry)})"

    if found:
        raise HomeAssistantError(
            f"{wanted!r} matches several printers; use an address: "
            + "; ".join(describe(entry) for entry in found)
        )
    available = "; ".join(describe(entry) for entry in entries) or "none loaded"
    raise HomeAssistantError(
        f"No printer matches {wanted!r}. Available printers: {available}"
    )


def _validated(schema: vol.Schema, value: Any) -> dict[str, Any]:
    """The tool's arguments, or a HomeAssistantError that says what is wrong."""
    try:
        return schema(value)
    except vol.Invalid as err:
        raise HomeAssistantError(f"Invalid arguments: {err}") from err


# ── Tools ────────────────────────────────────────────────────────────────


class ListPrintersTool(llm.Tool):
    """List the printers."""

    name = "list_printers"
    integration = DOMAIN
    if _READ_ONLY_ANNOTATIONS is not None:
        annotations = _READ_ONLY_ANNOTATIONS
    description = (
        "List the cat thermal printers (continuous paper roll): name, device_id, address, "
        "model, area, availability, dpi, printhead width in px (the fixed width of every "
        "label), the longest label print_label accepts (max_height_px), battery, status "
        "(for example out_of_paper), last error and whether AI printing is allowed "
        "(otherwise print_label can only preview)."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "query",
                description="Only printers whose name, area or address contains this",
            ): cv.string
        }
    )

    @_returns_tool_result
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = _validated(self.parameters, tool_input.tool_args)
        query = args.get("query", "").strip().lower()
        printers = [printer_info(hass, entry) for entry in _loaded_entries(hass)]
        if query:
            printers = [
                info
                for info in printers
                if query
                in " ".join(
                    str(info.get(key, "")) for key in ("name", "area", "address")
                ).lower()
            ]
        printers.sort(key=lambda info: str(info["name"]).lower())
        return {"printers": printers}


# Element types worth a line in the guide, with the keys most used (checked
# against imagespec's own specs at run time, so nothing here can drift).
_GUIDE_ELEMENTS: dict[str, tuple[str, ...]] = {
    "text": (
        "x",
        "y",
        "value",
        "size",
        "font",
        "color",
        "anchor",
        "align",
        "max_width",
        "rotation",
    ),
    "text_fit": (
        "x",
        "y",
        "width",
        "height",
        "value",
        "fit",
        "size",
        "min_size",
        "max_lines",
    ),
    "multiline": ("x", "value", "delimiter", "offset_y", "start_y", "size", "color"),
    "text_box": ("x", "y", "value", "size", "padding", "fill", "color", "outline"),
    "rectangle": (
        "x_start",
        "y_start",
        "x_end",
        "y_end",
        "fill",
        "outline",
        "width",
        "radius",
    ),
    "circle": ("x", "y", "radius", "fill", "outline", "width"),
    "line": ("x_start", "x_end", "y_start", "y_end", "fill", "width", "dash"),
    "icon": ("x", "y", "value", "size", "color"),
    "dlimg": ("x", "y", "url", "xsize", "ysize", "mode", "rotate"),
    "qrcode": ("x", "y", "data", "boxsize", "border", "eclevel"),
    "barcode": (
        "x",
        "y",
        "data",
        "code",
        "width",
        "height",
        "module_width",
        "write_text",
    ),
    "datamatrix": ("x", "y", "data", "boxsize"),
    "table": ("x", "y", "columns", "rows", "font_size"),
}
_GUIDE_RULES = (
    "payload = JSON list of elements, drawn in order (later ones on top). Every element has "
    "`type`; x and y are pixels from the top-left of the canvas. The canvas is the printer's "
    "printhead width (fixed, list_printers: printhead_px) x `height` (print_label's argument, "
    f"default {DEFAULT_HEIGHT}). There is no width argument.",
    "The paper is a continuous roll: `height` is how much paper is used, along the paper, "
    f"and is limited to {MAX_LENGTH_MM} mm per call (list_printers: max_height_px). Make the "
    "label only as long as its content needs; leave a few px of margin below the last element.",
    "Units are pixels at the printer's dpi (list_printers: dpi, px_per_mm; 200 dpi is about "
    "7.9 px per mm, 300 dpi about 11.8). Convert millimetres yourself. Elements wider than "
    "the printhead are clipped.",
    "The print is 1-bit: black ink on white paper. Use only `black` and `white` (anything "
    "else is snapped to the nearest of the two; there is no gray, no dithering and no color). "
    "`background` white (default) or black sets the paper color; a black background burns "
    "much more heat, so avoid large black areas.",
    f"Text: the default font is {DEFAULT_FONT}; `font` takes a file name from `fonts`. `size` is "
    "px (about 24+ is readable); anchor like `lt` (left-top), `mm` (center), `rt`. "
    "Long text is not wrapped unless `max_width` is set and is clipped at the canvas edge; "
    "use text_fit to shrink or wrap into a box.",
    "Codes: qrcode, barcode (code128 by default) and datamatrix; keep modules at 2 px or more "
    "and leave a quiet zone, or they will not scan. Preview, then check.",
    "Icons: `icon` value `mdi:name` (Material Design Icons) or `fa:name` (Font Awesome Free).",
    "Images: dlimg `url` must be https:// or a data: URL; xsize/ysize resize it, mode fit "
    "(letterbox), fill (crop) or stretch. Local files and http are refused. Images become "
    "pure black and white without dithering, so use flat black-on-white artwork, not photos.",
    "Containers: `group` / `stack` (also `row`, `column`) hold child `elements`. An element can "
    "take `visible: false`.",
    "rotate 90 or 270 turns the drawing: you draw on a `height` x printhead_px canvas (width "
    "along the paper) and it comes out printhead_px wide and `height` long.",
    "Always preview first (print_label's default), look at the returned image and fix what is "
    "off. Only then print with preview=false: it uses paper, needs the printer's Allow AI "
    f"printing option, prints at most {MAX_COPIES} copies and one job per "
    f"{int(MIN_PRINT_INTERVAL_S)} s per printer.",
)


def _field_label(field: Any) -> str:
    label = field.name + ("*" if field.required else "")
    if field.enum:
        label += "=" + "|".join(str(value) for value in field.enum)
    elif field.default is not UNSET and field.default is not None:
        label += f"={field.default}"
    return label


def _guide_lines() -> list[str]:
    """One line per common element type, built from the installed imagespec."""
    lines = []
    for name, keys in _GUIDE_ELEMENTS.items():
        spec = get_spec(name)
        if spec is None or name not in POLICY.allowed_types:
            continue
        fields = [spec.field(key) for key in keys]
        lines.append(
            f"{name}: " + ", ".join(_field_label(f) for f in fields if f is not None)
        )
    return lines


def _allowed_types() -> list[str]:
    return sorted(POLICY.allowed_types & set(known_types()))


def _element_reference(name: str) -> dict[str, Any]:
    """The full field list of one element type."""
    spec = get_spec(name)
    if spec is None or name not in POLICY.allowed_types:
        raise HomeAssistantError(
            f"Unknown or disallowed element type {name!r}. Allowed: "
            + ", ".join(_allowed_types())
        )
    fields = []
    for field in (
        *spec.fields,
        *(f for f in COMMON_FIELDS if f.name in ("visible", "dither")),
    ):
        item: dict[str, Any] = {"name": field.name, "kind": field.kind}
        if field.required:
            item["required"] = True
        if field.enum:
            item["values"] = list(field.enum)
        if field.default is not UNSET:
            item["default"] = field.default
        if field.doc:
            item["doc"] = field.doc
        fields.append(item)
    return {
        "type": spec.name,
        "aliases": list(spec.names[1:]),
        "doc": spec.doc,
        "fields": fields,
    }


def _list_fonts(hass: HomeAssistant) -> list[str]:
    """Font file names an agent may use (blocking: run in an executor)."""
    names: set[str] = set()
    for directory in font_dirs(hass):
        try:
            names.update(
                path.name
                for path in Path(directory).iterdir()
                if path.suffix.lower() in (".ttf", ".otf")
            )
        except OSError:
            continue
    return sorted(names)


class PayloadGuideTool(llm.Tool):
    """How to write a payload."""

    name = "get_payload_guide"
    integration = DOMAIN
    if _READ_ONLY_ANNOTATIONS is not None:
        annotations = _READ_ONLY_ANNOTATIONS
    description = (
        "Rules and the main elements of a print_label payload (1-bit black and white, pixels "
        "at the printer's dpi, fixed printhead width, limited length). Pass `element` for the "
        "full options of one type."
    )
    parameters = vol.Schema(
        {
            vol.Optional(
                "element", description="Element type, for example text"
            ): cv.string
        }
    )

    @_returns_tool_result
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = _validated(self.parameters, tool_input.tool_args)
        if element := args.get("element", "").strip():
            return _element_reference(element)
        printers = [
            {
                key: info.get(key)
                for key in (
                    "name",
                    "address",
                    "dpi",
                    "px_per_mm",
                    "printhead_px",
                    "max_height_px",
                )
            }
            for info in (printer_info(hass, entry) for entry in _loaded_entries(hass))
        ]
        return {
            "rules": list(_GUIDE_RULES),
            "units": (
                "px at the printer's dpi (200 dpi = 7.9 px/mm, 300 dpi = 11.8 px/mm); "
                "see `printers` and list_printers"
            ),
            "printers": printers,
            "max_length_mm": MAX_LENGTH_MM,
            "colors": ["black", "white"],
            "default_font": DEFAULT_FONT,
            "fonts": await hass.async_add_executor_job(_list_fonts, hass),
            "elements": _guide_lines(),
            "legend": "* required; =value is the default or the allowed values",
            "all_types": _allowed_types(),
            "example": [
                {
                    "type": "text",
                    "x": 8,
                    "y": 8,
                    "value": "Flour",
                    "size": 40,
                    "color": "black",
                },
                {
                    "type": "line",
                    "x_start": 8,
                    "x_end": 300,
                    "y_start": 60,
                    "fill": "black",
                    "width": 2,
                },
                {
                    "type": "qrcode",
                    "x": 8,
                    "y": 72,
                    "data": "https://example.com/flour",
                    "boxsize": 3,
                },
            ],
        }


def _payload_issues(payload: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(errors, warnings) from imagespec's own validation of the payload."""
    errors, warnings = [], []
    for issue in validate(payload):
        # A key no element reads is ignored by the renderer: tell, do not refuse.
        (warnings if "unknown key" in issue.message else errors).append(str(issue))
    return errors, warnings


def _check_image(image: str) -> None:
    """`image` is an https URL or an inline image."""
    lowered = image.strip().lower()
    if lowered.startswith("data:") and not lowered.startswith("data:image/"):
        raise HomeAssistantError(
            "image: a data: URL must be an image (data:image/...;base64,...)"
        )
    try:
        validate_dlimg_url(image, decode=True, policy=POLICY)
    except ValueError as err:
        raise HomeAssistantError(f"image: {err}") from err


def _has_dlimg(elements: Any) -> bool:
    """Whether a payload holds a dlimg, nested containers included."""
    if not isinstance(elements, list):
        return False
    return any(
        isinstance(element, dict)
        and (element.get("type") == "dlimg" or _has_dlimg(element.get("elements")))
        for element in elements
    )


class PrintLabelTool(llm.Tool):
    """Preview or print a label."""

    name = "print_label"
    integration = DOMAIN
    if _DESTRUCTIVE_ANNOTATIONS is not None:
        annotations = _DESTRUCTIVE_ANNOTATIONS
    description = (
        "Preview or print a label on a cat thermal printer (continuous paper roll). Black and "
        "white only. First get the printer's printhead width and dpi (list_printers) and the "
        "element reference (get_payload_guide). Give exactly one of `payload` (a list of "
        "drawing elements; preferred for text, shapes and codes) or `image` (https URL or "
        "data:image/...;base64 URL, fitted into the canvas and converted to black and white "
        "without dithering). The canvas is the printhead width (fixed) x `height` px along "
        f"the paper (default {DEFAULT_HEIGHT}; at most {MAX_LENGTH_MM} mm, see max_height_px "
        "in list_printers): use only as much paper as the content needs. `preview` (default "
        "true) only renders and returns the picture as a data URL: look at it, then call "
        "again with preview=false to print. Printing uses paper and cannot be undone; it "
        "works only on printers whose owner enabled Allow AI printing, prints at most "
        f"{MAX_COPIES} copies and one job per printer per {int(MIN_PRINT_INTERVAL_S)} s. "
        "Statuses: preview, printed, failed, in_progress (the print continues; check "
        "list_printers). Read the result's `warnings`."
    )
    parameters = vol.Schema(
        {
            vol.Required(
                "printer",
                description="Address, device_id or device name from list_printers",
            ): cv.string,
            vol.Optional(
                "payload",
                description="Drawing elements (see get_payload_guide), black and white, "
                "within printhead width x height",
            ): [dict],
            vol.Optional(
                "image",
                description="https URL or data:image/...;base64 URL; fitted into the canvas",
            ): cv.string,
            vol.Optional(
                "height",
                description="Canvas length in px along the paper (the width is the "
                f"printhead's). Default {DEFAULT_HEIGHT}; at most {MAX_LENGTH_MM} mm: "
                "1181 px at 200 dpi, 1771 px at 300 dpi (the printer's max_height_px)",
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=_SCHEMA_MAX_HEIGHT_PX)),
            vol.Optional(
                "rotate",
                default=0,
                description="Degrees 0/90/180/270; 90 and 270 turn the whole drawing: you "
                "draw on a height x printhead canvas and it prints printhead wide",
            ): vol.All(vol.Coerce(int), vol.In([0, 90, 180, 270])),
            vol.Optional(
                "density",
                default=DEFAULT_DENSITY,
                description=f"Print darkness {DENSITY_MIN}-{DENSITY_MAX} (default "
                f"{DEFAULT_DENSITY})",
            ): vol.All(vol.Coerce(int), vol.Range(min=DENSITY_MIN, max=DENSITY_MAX)),
            vol.Optional(
                "mode",
                default="image",
                description="image (default; graphics, codes, mixed) or text (sharper "
                "for text-only labels)",
            ): vol.In(["image", "text"]),
            vol.Optional(
                "copies",
                default=1,
                description=f"Copies of the label (1-{MAX_COPIES})",
            ): vol.All(vol.Coerce(int), vol.Range(min=1, max=MAX_COPIES)),
            vol.Optional("background", default="white"): vol.In(list(BACKGROUNDS)),
            vol.Optional(
                "preview",
                default=True,
                description="true (default): render only and return the picture, nothing is "
                "printed. false: print for real (needs Allow AI printing on the printer)",
            ): cv.boolean,
            vol.Optional(
                "wait", default=True, description="Wait for the print to finish"
            ): cv.boolean,
        }
    )

    def __init__(self, printer_summary: str = "") -> None:
        """`printer_summary` (see _printer_summary) is appended to the description."""
        if printer_summary:
            self.description = f"{type(self).description}\n{printer_summary}"

    @_returns_tool_result
    async def async_call(
        self,
        hass: HomeAssistant,
        tool_input: llm.ToolInput,
        llm_context: llm.LLMContext,
    ) -> JsonObjectType:
        await _require_admin(hass, llm_context)
        args = _validated(self.parameters, tool_input.tool_args)
        entry = resolve_printer(hass, args["printer"])
        data = entry.runtime_data
        ble = data.device.ble_data
        # The entry may be unloaded while the label renders: keep what is needed.
        address = data.device.address

        has_payload, has_image = "payload" in args, "image" in args
        if has_payload == has_image:
            raise HomeAssistantError("Give exactly one of `payload` or `image`.")

        preview = args["preview"]
        if not preview:
            _require_ai_printing(hass, entry)

        rotate = args["rotate"]
        warnings: list[str] = []
        # The width is the printhead's: the wire protocol has no width field.
        width = ble.printhead_px
        height = args.get("height", DEFAULT_HEIGHT)
        limit = max_height_px(ble.dpi)
        if height > limit:
            raise HomeAssistantError(
                f"height {height}px is longer than {MAX_LENGTH_MM} mm of paper "
                f"({limit}px at this printer's {ble.dpi} dpi); shorten the label."
            )

        if has_image:
            await hass.async_add_executor_job(_check_image, args["image"])
            # With rotate 90/270 the canvas the payload is drawn on is swapped.
            draw_width, draw_height = canvas_of(width, height, rotate)
            payload: list[dict[str, Any]] = [
                {
                    "type": "dlimg",
                    "x": 0,
                    "y": 0,
                    "xsize": draw_width,
                    "ysize": draw_height,
                    "url": args["image"].strip(),
                    "mode": "fit",
                }
            ]
        else:
            payload = args["payload"]
            if not payload:
                raise HomeAssistantError("payload is empty; add at least one element.")
        try:
            # Decodes inline images: not on the event loop.
            await hass.async_add_executor_job(
                validate_untrusted_payload,
                payload,
                True,
                canvas_of(width, height, rotate),
                POLICY,
            )
        except ValueError as err:
            raise HomeAssistantError(str(err)) from err
        if has_payload:
            errors, warnings_found = _payload_issues(payload)
            if errors:
                raise HomeAssistantError(
                    "Invalid payload: "
                    + "; ".join(errors[:10])
                    + " (see get_payload_guide)"
                )
            warnings += warnings_found
        if _has_dlimg(payload):
            warnings.append(
                "Images are printed in pure black and white without dithering: gray, color and "
                "photos come out as solid black or white blobs. Use flat black-on-white artwork."
            )

        # Everything that can be refused without Bluetooth is checked by now.
        if not preview:
            _require_ble(hass, entry)

        previous, mine = _take_slot(hass, entry, preview)
        try:
            image = await render_untrusted(
                hass,
                payload,
                width,
                height,
                rotate=rotate,
                background=args["background"],
            )
            if image.size != (width, height):
                raise HomeAssistantError(
                    f"The label came out {image.width}x{image.height}px, not the "
                    f"{width}x{height}px requested; nothing was printed."
                )
            png = await hass.async_add_executor_job(encode_png, image)
            publish_png(data, png)
            image_data = (
                await hass.async_add_executor_job(_preview_data_url, image)
                if preview
                else None
            )
        except BaseException:
            if not preview:  # a preview's render was spent either way
                _refund(hass, entry, mine, previous)
            raise

        size = {"width": width, "height": height}
        length_mm = round(height * 25.4 / ble.dpi, 1) if ble.dpi else None
        if preview:
            answer: dict[str, Any] = {
                "status": "preview",
                "printer": address,
                "canvas": size,
                "output": size,
            }
            if length_mm is not None:
                answer["length_mm"] = length_mm
            if image_data is not None and len(image_data) <= MAX_PREVIEW_DATA_URL:
                answer["image"] = image_data
            else:
                warnings.append(
                    "The preview image is too large to return; it is shown on the printer's "
                    "image entity. Simplify the label (flat areas, no noisy images)."
                )
            answer["note"] = (
                "Preview only: nothing was printed. Call again with preview=false to print."
            )
            return {**answer, **_warnings(warnings)}

        copies = args["copies"]
        base = {
            "printer": address,
            "canvas": size,
            "output": size,
            "copies": copies,
            **_warnings(warnings),
        }
        if length_mm is not None:
            base["length_mm"] = length_mm
        task = hass.async_create_background_task(
            self._print(
                hass,
                entry,
                data,
                image,
                args["density"],
                args["mode"],
                copies,
                (mine, previous),
                base,
            ),
            name=f"catprinter llm print {address}",
        )
        task.add_done_callback(_log_task_failure)
        if not args["wait"]:
            return {"status": "in_progress", **base}

        # asyncio.wait leaves the task running when it times out or when this
        # call is cancelled, so the print continues either way.
        await asyncio.wait({task}, timeout=WAIT_TIMEOUT_S)
        if not task.done():
            return {
                "status": "in_progress",
                "note": "Still printing; check list_printers for the result.",
                **base,
            }
        return task.result()

    async def _print(
        self,
        hass: HomeAssistant,
        entry: CatPrinterConfigEntry,
        data: Any,
        image: Any,
        density: int,
        mode: PrintMode,
        copies: int,
        stamps: tuple[float | None, float | None],
        base: dict[str, Any],
    ) -> dict[str, Any]:
        """Run the print; the answer is always a dict (`failed` status for a failure).

        `data` is the runtime data the label was rendered for: the entry may have
        been unloaded (and its runtime data dropped) since.
        """
        earlier_report = data.device.reports.of("print")

        def still_allowed() -> None:
            # The owner may have turned the opt-in off (or removed or reloaded the
            # printer) while the label rendered or while this job waited for the
            # Bluetooth locks: send_print checks again once it holds the domain
            # lock and right before the printer is contacted.
            try:
                _require_ai_printing(hass, entry)
            except HomeAssistantError as err:
                raise _PrintRefused(str(err)) from err
            if getattr(entry, "runtime_data", None) is not data:
                raise _PrintRefused(f"{entry.title} was reloaded; nothing was printed.")

        # Paper may have moved once the raster is going out: a progress report means
        # the transfer started.
        transferring = False

        def on_progress(_sent: int, _total: int) -> None:
            nonlocal transferring
            transferring = True

        try:
            still_allowed()
            # energy, speed and feed are left to the model's own defaults.
            result = await send_print(
                hass,
                entry,
                image,
                mode=mode,
                density=density,
                copies=copies,
                on_progress=on_progress,
                before_send=still_allowed,
            )
        except _PrintRefused as err:
            _refund(hass, entry, *stamps)
            _LOGGER.warning("LLM print on %s was refused: %s", entry.title, err)
            return {"status": "failed", "error": str(err), **base}
        except HomeAssistantError as err:
            error = str(err)
        except Exception as err:
            _LOGGER.exception("LLM print on %s failed unexpectedly", entry.title)
            error = f"{type(err).__name__}: {err}"
        else:
            if result.get("status") == "ok":
                answer = {"status": "printed", **base}
                if (duration := result.get("duration")) is not None:
                    answer["duration_s"] = duration
                return answer
            error = f"The print ended with status {result.get('status')!r}."
        # Failed. When the job never reached the raster stage (no printer, no link,
        # a fault found before sending) nothing came out, so the rate limit is
        # given back; otherwise paper may have been spent.
        if not transferring and not _failed_in_transfer(data, earlier_report):
            _refund(hass, entry, *stamps)
        _LOGGER.warning(
            "LLM print on %s failed: %s", entry.title, redact_addresses(error)
        )
        return {"status": "failed", "error": redact_addresses(error), **base}


class _PrintRefused(HomeAssistantError):
    """A queued LLM print that may no longer run; nothing was sent to the printer."""


def _failed_in_transfer(data: Any, earlier_report: Any) -> bool:
    """Whether this print's session died while sending the raster (or later).

    `earlier_report` is the print report from before the job: a report that is
    still that one means this job never got as far as filing one.
    """
    report = data.device.reports.of("print")
    if report is None or report is earlier_report:
        return False
    return report.get("failed_stage") == "transfer"


def _require_ble(hass: HomeAssistant, entry: CatPrinterConfigEntry) -> None:
    """Refuse a real print while the printer is not in Bluetooth range."""
    if bluetooth.async_ble_device_from_address(hass, _address(entry)) is None:
        raise HomeAssistantError(
            f"Could not find printer {_address(entry)} on your Bluetooth network"
        )


def _require_ai_printing(hass: HomeAssistant, entry: CatPrinterConfigEntry) -> None:
    """Refuse a real print unless the printer is loaded and its owner opted in."""
    if entry.state is not ConfigEntryState.LOADED:
        raise HomeAssistantError(f"{entry.title} is not loaded; nothing was printed.")
    if not ai_printing_allowed(entry):
        raise HomeAssistantError(
            f"AI printing is not enabled for {_device_name(hass, entry)}. A person has to "
            'turn on "Allow AI printing" in the printer\'s options (Settings > Devices & '
            "services > Cat Printer > Configure). Until then print_label can only preview "
            "(preview=true)."
        )


def _preview_data_url(image: Image.Image) -> str:
    """The preview as a compact 1-bit PNG data URL (blocking: run in an executor)."""
    buffer = BytesIO()
    image.convert("L").convert("1", dither=Image.Dither.NONE).save(
        buffer, format="PNG", optimize=True
    )
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode(
        "ascii"
    )


def _take_slot(
    hass: HomeAssistant, entry: CatPrinterConfigEntry, preview: bool
) -> tuple[float | None, float | None]:
    """Count this call against the printer's rate limit, or refuse (HomeAssistantError).

    Returns (previous, mine): the printer's earlier stamp and this call's own,
    for `_refund`.
    """
    stamps = hass.data.setdefault(_PREVIEWS if preview else _PRINTS, {})
    interval = MIN_PREVIEW_INTERVAL_S if preview else MIN_PRINT_INTERVAL_S
    previous = stamps.get(entry.entry_id)
    if previous is not None:
        wait_s = previous + interval - time.monotonic()
        if wait_s > 0:
            what = "previewed" if preview else "printed on"
            raise HomeAssistantError(
                f"Printer {_address(entry)} was {what} moments ago; "
                f"retry after {int(wait_s) + 1} seconds."
            )
    mine = stamps[entry.entry_id] = time.monotonic()
    return previous, mine


def _refund(
    hass: HomeAssistant,
    entry: CatPrinterConfigEntry,
    mine: float | None,
    previous: float | None,
) -> None:
    """Nothing was printed: give back the rate limit this call took.

    Only while the printer still holds this call's own timestamp; a newer call's is
    left alone.
    """
    prints = hass.data.setdefault(_PRINTS, {})
    if mine is None or prints.get(entry.entry_id) != mine:
        return
    if previous is None:
        del prints[entry.entry_id]
    else:
        prints[entry.entry_id] = previous


def _warnings(warnings: list[str]) -> dict[str, Any]:
    return {"warnings": warnings[:10]} if warnings else {}


def _log_task_failure(task: asyncio.Task[Any]) -> None:
    """Retrieve a background print's exception so it is logged, not left unretrieved."""
    if not task.cancelled() and (err := task.exception()) is not None:
        _LOGGER.error("LLM print failed unexpectedly", exc_info=err)
