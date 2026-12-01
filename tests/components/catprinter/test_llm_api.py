"""The LLM API (Assist / MCP Server tools) through a real Home Assistant."""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import importlib
from io import BytesIO
from types import MappingProxyType
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

# Older Home Assistant releases import the conversation integration (and so need
# hassil) for the llm helper; without it the integration skips its LLM API.
pytest.importorskip("homeassistant.helpers.llm")

from bleak.backends.device import BLEDevice  # noqa: E402
from homeassistant.core import Context, HomeAssistant  # noqa: E402
from homeassistant.exceptions import HomeAssistantError  # noqa: E402
from homeassistant.helpers import area_registry as ar  # noqa: E402
from homeassistant.helpers import device_registry as dr  # noqa: E402
from homeassistant.helpers import llm  # noqa: E402
from PIL import Image  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.catprinter import llm_api  # noqa: E402
from custom_components.catprinter.catprinter_ble import CatPrinterDevice  # noqa: E402
from custom_components.catprinter.config_flow import (  # noqa: E402
    OPTIONS_SCHEMA,
    OptionsFlowHandler,
)
from custom_components.catprinter.const import (  # noqa: E402
    CONF_ALLOW_AI_PRINTING,
    DOMAIN,
)
from custom_components.catprinter.data import get_print_lock  # noqa: E402
from custom_components.catprinter.llm_api import _GUIDE_ELEMENTS, _PRINTS  # noqa: E402
from custom_components.catprinter.untrusted_render import POLICY  # noqa: E402

from .conftest import ADDRESS  # noqa: E402

ADDRESS_2 = "AA:BB:CC:DD:EE:02"
PAYLOAD = [{"type": "text", "value": "hi", "x": 0, "y": 0, "size": 20}]
WIDTH = 384  # the X6h printhead in the fixtures
REAL = {"payload": PAYLOAD, "height": 80, "preview": False}


@pytest.fixture(autouse=True)
def sockets(socket_enabled):
    """The sandbox's child process uses socket pairs."""


@pytest.fixture(autouse=True)
def no_preview_wait(monkeypatch):
    """Most tests run several previews in a row."""
    monkeypatch.setattr(llm_api, "MIN_PREVIEW_INTERVAL_S", 0.0)


@pytest.fixture(autouse=True)
def bluetooth_in_range(advertisement, transport):
    """The X6h of the fixtures is in range and its transport is the fake one."""


@pytest.fixture
def printed():
    """Replace the BLE transfer; each call is recorded."""
    calls: list[dict[str, Any]] = []

    async def fake_print(self, ble_device, image, **kwargs):
        kwargs.pop("on_progress", None)
        if (before_connect := kwargs.pop("before_connect", None)) is not None:
            before_connect()  # the real device calls it under its own lock
        calls.append({"size": image.size, **kwargs})
        return {"status": "ok", "duration": 1.5, "copies": kwargs["copies"]}

    with patch.object(CatPrinterDevice, "print_image", fake_print):
        yield calls


async def setup_printer(
    hass: HomeAssistant,
    *,
    address: str = ADDRESS,
    options: dict[str, Any] | None = None,
    data: dict[str, Any] | None = None,
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=address,
        title="X6h-0000",
        data={"address": address, "model": "X6h", "interval_ms": 0, **(data or {})},
        options=options or {},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def allowed_entry(hass: HomeAssistant, **kwargs: Any):
    return await setup_printer(hass, options={CONF_ALLOW_AI_PRINTING: True}, **kwargs)


def ctx(user=None) -> llm.LLMContext:
    return llm.LLMContext(
        platform="test",
        context=Context(user_id=user.id) if user else Context(),
        language="en",
        assistant="conversation",
        device_id=None,
    )


async def raw_call(hass, llm_context, tool: str, args: dict[str, Any]) -> Any:
    instance = await llm.async_get_api(hass, DOMAIN, llm_context)
    for candidate in instance.tools:
        if candidate.name == tool:
            return await candidate.async_call(
                hass, llm.ToolInput(tool_name=tool, tool_args=args), llm_context
            )
    raise AssertionError(tool)


async def call(hass: HomeAssistant, user, tool: str, **args: Any) -> dict[str, Any]:
    result = await raw_call(hass, ctx(user), tool, args)
    return result.data if hasattr(result, "data") else result


@dataclasses.dataclass
class FakeToolResult:
    data: dict[str, Any]
    error: bool = False


def decode(data_url: str) -> Image.Image:
    assert data_url.startswith("data:image/png;base64,")
    return Image.open(BytesIO(base64.b64decode(data_url.split(",", 1)[1])))


# -- registration, admin, feature detection ---------------------------------


async def test_api_is_registered_with_its_tools(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_printer(hass)
    apis = {api.id: api for api in llm.async_get_apis(hass)}
    assert apis[DOMAIN].name == "Cat Printer"
    instance = await llm.async_get_api(hass, DOMAIN, ctx(hass_admin_user))
    tools = {tool.name: tool for tool in instance.tools}
    # No feed, energy or speed tool: only these three.
    assert set(tools) == {"list_printers", "get_payload_guide", "print_label"}
    assert "list_printers" in instance.api_prompt
    assert all(tool.integration == DOMAIN for tool in tools.values())
    if hasattr(llm, "ToolAnnotations"):
        assert tools["list_printers"].annotations.read_only
        assert tools["get_payload_guide"].annotations.read_only
        assert tools["print_label"].annotations.destructive
        assert not tools["print_label"].annotations.read_only
    # Only the safe knobs are exposed; the width is the printhead's.
    knobs = {str(key) for key in tools["print_label"].parameters.schema}
    assert knobs == {
        "printer",
        "payload",
        "image",
        "height",
        "rotate",
        "density",
        "mode",
        "copies",
        "background",
        "preview",
        "wait",
    }


@pytest.mark.parametrize("tool", ["list_printers", "get_payload_guide", "print_label"])
async def test_non_admins_are_refused(
    hass: HomeAssistant, hass_read_only_user, tool: str
) -> None:
    await setup_printer(hass)
    args = {"printer": ADDRESS, "payload": PAYLOAD} if tool == "print_label" else {}
    for user in (None, hass_read_only_user):
        with pytest.raises(HomeAssistantError, match="administrators only"):
            await call(hass, user, tool, **args)


async def test_printer_names_reach_the_description_of_admins_only(
    hass: HomeAssistant, hass_admin_user, hass_read_only_user
) -> None:
    await setup_printer(hass)

    async def description(user) -> str:
        instance = await llm.async_get_api(hass, DOMAIN, ctx(user))
        return next(t for t in instance.tools if t.name == "print_label").description

    assert ADDRESS in await description(hass_admin_user)
    assert "preview only" in await description(hass_admin_user)
    assert ADDRESS not in await description(hass_read_only_user)


async def test_tools_return_tool_result_when_home_assistant_has_it(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    await setup_printer(hass)
    monkeypatch.setattr(llm_api, "_ToolResult", FakeToolResult)
    context = ctx(hass_admin_user)
    for tool, args in (
        ("list_printers", {}),
        ("get_payload_guide", {}),
        ("print_label", {"printer": ADDRESS, "payload": PAYLOAD, "height": 50}),
    ):
        result = await raw_call(hass, context, tool, args)
        assert isinstance(result, FakeToolResult)
        assert isinstance(result.data, dict)


async def test_older_home_assistant_without_tool_result_or_annotations(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    await setup_printer(hass)
    monkeypatch.setattr(llm_api, "_ToolResult", None)
    result = await raw_call(hass, ctx(hass_admin_user), "list_printers", {})
    assert isinstance(result, dict)
    assert len(result["printers"]) == 1
    # No ToolAnnotations: the module attributes are None and the tools declare none.
    monkeypatch.delattr(llm, "ToolAnnotations", raising=False)
    monkeypatch.delattr(llm, "selector_serializer", raising=False)
    module = importlib.reload(llm_api)
    try:
        assert module._READ_ONLY_ANNOTATIONS is None
        assert module._DESTRUCTIVE_ANNOTATIONS is None
        instance = await module.CatPrinterLLMAPI(
            hass=hass, id="x", name="x"
        ).async_get_api_instance(ctx(hass_admin_user))
        assert {tool.name for tool in instance.tools} == {
            "list_printers",
            "get_payload_guide",
            "print_label",
        }
    finally:
        monkeypatch.undo()
        importlib.reload(llm_api)


# -- list_printers ----------------------------------------------------------


async def test_list_printers_content(hass: HomeAssistant, hass_admin_user) -> None:
    entry = await allowed_entry(hass)
    other = await setup_printer(hass, address=ADDRESS_2)
    registry = dr.async_get(hass)
    device = llm_api._device_of(hass, entry)
    assert device is not None
    area = ar.async_get(hass).async_create("Pantry")
    registry.async_update_device(device.id, area_id=area.id, name_by_user="Pantry cat")

    result = await call(hass, hass_admin_user, "list_printers")
    by_address = {p["address"]: p for p in result["printers"]}
    assert set(by_address) == {ADDRESS, ADDRESS_2}
    printer = by_address[ADDRESS]
    assert printer["name"] == "Pantry cat"
    assert printer["device_id"] == device.id
    assert printer["area"] == "Pantry"
    assert printer["model"] == "X6h"
    assert printer["printhead_px"] == WIDTH
    assert printer["dpi"] in (200, 300)
    assert printer["px_per_mm"] == round(printer["dpi"] / 25.4, 1)
    assert printer["max_height_px"] == llm_api.max_height_px(printer["dpi"])
    assert printer["ai_printing_allowed"] is True
    assert printer["status"] == "ok"
    assert printer["battery"] is not None
    assert printer["available"] is True and printer["printing"] is False
    assert "last_error" not in printer
    assert by_address[ADDRESS_2]["ai_printing_allowed"] is False
    assert other.entry_id != entry.entry_id

    filtered = await call(hass, hass_admin_user, "list_printers", query="pantry")
    assert [p["address"] for p in filtered["printers"]] == [ADDRESS]


async def test_list_printers_reports_the_last_error(
    hass: HomeAssistant, hass_admin_user, transport
) -> None:
    entry = await setup_printer(hass)
    transport.silent = True
    await entry.runtime_data.coordinator.async_refresh()
    result = await call(hass, hass_admin_user, "list_printers")
    assert result["printers"][0]["last_error"]


# -- get_payload_guide ------------------------------------------------------


async def test_payload_guide(hass: HomeAssistant, hass_admin_user) -> None:
    await setup_printer(hass)
    guide = await call(hass, hass_admin_user, "get_payload_guide")
    assert guide["colors"] == ["black", "white"]
    assert guide["default_font"] == "ppb.ttf"
    assert {"ppb.ttf", "rbm.ttf"} <= set(guide["fonts"])
    assert "200 dpi" in guide["units"] and "300 dpi" in guide["units"]
    assert guide["printers"][0]["printhead_px"] == WIDTH
    assert guide["max_length_mm"] == llm_api.MAX_LENGTH_MM
    assert "plot" not in guide["all_types"]
    assert {"text", "qrcode", "barcode", "datamatrix", "dlimg"} <= set(
        guide["all_types"]
    )
    lines = {line.split(":")[0] for line in guide["elements"]}
    assert lines == set(_GUIDE_ELEMENTS)  # every guided key exists in imagespec's specs
    assert any("preview" in rule for rule in guide["rules"])
    assert any("1-bit" in rule for rule in guide["rules"])
    assert guide["example"]

    text = await call(hass, hass_admin_user, "get_payload_guide", element="text")
    assert text["type"] == "text"
    assert any(
        field["name"] == "value" and field.get("required") for field in text["fields"]
    )
    with pytest.raises(HomeAssistantError, match="disallowed"):
        await call(hass, hass_admin_user, "get_payload_guide", element="plot")


async def test_guide_example_is_a_valid_payload(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_printer(hass)
    guide = await call(hass, hass_admin_user, "get_payload_guide")
    result = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        payload=guide["example"],
        height=200,
    )
    assert result["status"] == "preview"
    assert "warnings" not in result


def test_guide_keys_are_real_fields() -> None:
    from imagespec.registry import get_spec

    for name, keys in _GUIDE_ELEMENTS.items():
        spec = get_spec(name)
        assert spec is not None, name
        for key in keys:
            assert spec.field(key) is not None, (name, key)


def test_policy_drops_only_plot() -> None:
    from imagespec.untrusted import ALLOWED_TYPES

    assert POLICY.user_agent == "HomeAssistant-catprinter"
    assert ALLOWED_TYPES - POLICY.allowed_types == {"plot"}


# -- print_label: preview ---------------------------------------------------


async def test_preview_renders_and_does_not_print(
    hass: HomeAssistant, hass_admin_user, printed, transport
) -> None:
    entry = await setup_printer(hass)  # AI printing off: preview still works
    writes = len(transport.writes)
    result = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        payload=PAYLOAD,
        height=80,
    )
    assert result["status"] == "preview"
    assert result["printer"] == ADDRESS
    assert result["canvas"] == {"width": WIDTH, "height": 80}
    assert result["output"] == {"width": WIDTH, "height": 80}
    assert result["length_mm"] > 0
    image = decode(result["image"])
    assert image.size == (WIDTH, 80)
    # 1-bit: only black and white pixels.
    assert {color for _, color in image.convert("RGB").getcolors()} <= {
        (0, 0, 0),
        (255, 255, 255),
    }
    assert printed == []
    assert len(transport.writes) == writes
    # The preview is on the printer's image entity too.
    image_data, _ = entry.runtime_data.image_coordinator.data
    assert image_data.content[:4] == b"\x89PNG"
    assert not hass.data.get(_PRINTS)


async def test_default_height_and_rotate_keep_the_printhead_width(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_printer(hass)
    result = await call(
        hass, hass_admin_user, "print_label", printer=ADDRESS, payload=PAYLOAD
    )
    assert result["output"] == {"width": WIDTH, "height": 240}
    # rotate 90: drawn on a height x width canvas, printed width x height.
    rotated = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        payload=PAYLOAD,
        height=100,
        rotate=90,
    )
    assert rotated["output"] == {"width": WIDTH, "height": 100}
    assert decode(rotated["image"]).size == (WIDTH, 100)


async def test_preview_returned_to_the_agent_is_small(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    await setup_printer(hass)
    args = {"printer": ADDRESS, "payload": PAYLOAD, "height": 80}
    result = await call(hass, hass_admin_user, "print_label", **args)
    assert decode(result["image"]).mode == "1"  # 1-bit PNG, not RGB
    # A preview too large for the model's context is left out (the entity has it).
    monkeypatch.setattr(llm_api, "MAX_PREVIEW_DATA_URL", 10)
    result = await call(hass, hass_admin_user, "print_label", **args)
    assert result["status"] == "preview"
    assert "image" not in result
    assert any("too large" in w for w in result["warnings"])


async def test_image_input_becomes_one_dlimg(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_printer(hass)
    buffer = BytesIO()
    Image.new("RGB", (20, 10), "black").save(buffer, "PNG")
    url = "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode()
    with patch.object(
        llm_api,
        "render_untrusted",
        AsyncMock(return_value=Image.new("RGB", (WIDTH, 50), "white")),
    ) as render:
        result = await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ADDRESS,
            image=url,
            height=50,
        )
    assert result["status"] == "preview"
    assert render.call_args.args[1] == [
        {
            "type": "dlimg",
            "x": 0,
            "y": 0,
            "xsize": WIDTH,
            "ysize": 50,
            "url": url,
            "mode": "fit",
        }
    ]
    assert any("black and white" in w for w in result["warnings"])
    with pytest.raises(HomeAssistantError, match="must be an image"):
        await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ADDRESS,
            image="data:text/plain;base64,aGk=",
        )
    with pytest.raises(HomeAssistantError, match="image"):
        await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ADDRESS,
            image="http://x/a.png",
        )


async def test_payload_xor_image(hass: HomeAssistant, hass_admin_user) -> None:
    await setup_printer(hass)
    for args in ({}, {"payload": PAYLOAD, "image": "https://example.com/a.png"}):
        with pytest.raises(HomeAssistantError, match="exactly one"):
            await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **args)
    with pytest.raises(HomeAssistantError, match="empty"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, payload=[])


async def test_invalid_payloads_are_refused_before_any_render_or_ble(
    hass: HomeAssistant, hass_admin_user, printed, transport
) -> None:
    await allowed_entry(hass)
    connections = transport.connections
    with patch.object(llm_api, "render_untrusted", AsyncMock()) as render:
        for payload, match in (
            ([{"type": "plot", "data": [{"entity": "sensor.x"}]}], "not allowed"),
            ([{"type": "shell"}], "not allowed"),
            ([{"type": "text", "x": 0}], "Invalid payload"),  # missing value
            (
                [
                    {
                        "type": "dlimg",
                        "x": 0,
                        "y": 0,
                        "xsize": 8,
                        "ysize": 8,
                        "url": "file:///etc/passwd",
                    }
                ],
                None,
            ),
        ):
            with pytest.raises(HomeAssistantError, match=match):
                await call(
                    hass,
                    hass_admin_user,
                    "print_label",
                    printer=ADDRESS,
                    payload=payload,
                    preview=False,
                )
    render.assert_not_called()
    assert printed == []
    assert transport.connections == connections
    assert _PRINTS not in hass.data or not hass.data[_PRINTS]


async def test_height_is_capped_by_the_paper_budget_before_any_work(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    entry = await allowed_entry(hass)
    ble = entry.runtime_data.device.ble_data
    limit = llm_api.max_height_px(ble.dpi)
    assert llm_api.MAX_LENGTH_MM == 150
    assert llm_api.max_height_px(200) == 1181
    assert llm_api.max_height_px(300) == 1771
    with patch.object(llm_api, "render_untrusted", AsyncMock()) as render:
        # Over this printer's limit but inside the schema's: refused in the tool.
        if limit < llm_api._SCHEMA_MAX_HEIGHT_PX:
            with pytest.raises(HomeAssistantError, match="150 mm"):
                await call(
                    hass,
                    hass_admin_user,
                    "print_label",
                    printer=ADDRESS,
                    payload=PAYLOAD,
                    height=limit + 1,
                    preview=False,
                )
        # The service's 4000 px is refused by the schema.
        with pytest.raises(HomeAssistantError, match="Invalid arguments"):
            await call(
                hass,
                hass_admin_user,
                "print_label",
                printer=ADDRESS,
                payload=PAYLOAD,
                height=4000,
            )
        # 90/270 do not get around it: the length along the paper is still `height`.
        with pytest.raises(HomeAssistantError):
            await call(
                hass,
                hass_admin_user,
                "print_label",
                printer=ADDRESS,
                payload=PAYLOAD,
                height=4000,
                rotate=90,
            )
    render.assert_not_called()
    assert printed == []
    assert not hass.data.get(_PRINTS)
    ok = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        payload=PAYLOAD,
        height=limit,
    )
    assert ok["output"] == {"width": WIDTH, "height": limit}


async def test_previews_are_rate_limited(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    monkeypatch.setattr(llm_api, "MIN_PREVIEW_INTERVAL_S", 5.0)
    await setup_printer(hass)
    args = {"printer": ADDRESS, "payload": PAYLOAD, "height": 30}
    await call(hass, hass_admin_user, "print_label", **args)
    with pytest.raises(HomeAssistantError, match="moments ago"):
        await call(hass, hass_admin_user, "print_label", **args)


async def test_unknown_printer_lists_the_candidates(
    hass: HomeAssistant, hass_admin_user
) -> None:
    await setup_printer(hass)
    with pytest.raises(HomeAssistantError, match="Available printers.*" + ADDRESS):
        await call(
            hass, hass_admin_user, "print_label", printer="nope", payload=PAYLOAD
        )


async def test_printer_resolves_by_device_id_and_name(
    hass: HomeAssistant, hass_admin_user
) -> None:
    entry = await setup_printer(hass)
    device = llm_api._device_of(hass, entry)
    assert device is not None
    for ref in (device.id, device.name, ADDRESS.replace(":", "").lower()):
        result = await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ref,
            payload=PAYLOAD,
            height=30,
        )
        assert result["printer"] == ADDRESS


# -- print_label: real printing ---------------------------------------------


async def test_real_print_needs_the_opt_in(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await setup_printer(hass)
    with pytest.raises(HomeAssistantError, match="Allow AI printing"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert printed == []
    assert not hass.data.get(_PRINTS)


async def test_the_opt_in_is_read_from_the_options_only(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    entry = await setup_printer(hass, data={CONF_ALLOW_AI_PRINTING: True})
    assert llm_api.ai_printing_allowed(entry) is False
    with pytest.raises(HomeAssistantError, match="Allow AI printing"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert printed == []


async def test_the_opt_in_is_checked_again_at_print_time(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    """Turned off while the label rendered: nothing is printed, the limit is refunded."""
    entry = await allowed_entry(hass)
    real_render = llm_api.render_untrusted

    async def render_then_revoke(*args, **kwargs):
        image = await real_render(*args, **kwargs)
        # Set directly: an options update would also reload (and so unload) the entry.
        object.__setattr__(
            entry,
            "options",
            MappingProxyType({**entry.options, CONF_ALLOW_AI_PRINTING: False}),
        )
        return image

    with patch.object(llm_api, "render_untrusted", render_then_revoke):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert "Allow AI printing" in result["error"]
    assert printed == []
    assert not hass.data[_PRINTS]


async def test_turning_the_opt_in_off_through_the_options_stops_a_running_label(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    """The real options update reloads the entry; either way nothing is printed."""
    entry = await allowed_entry(hass)
    real_render = llm_api.render_untrusted

    async def render_then_revoke(*args, **kwargs):
        image = await real_render(*args, **kwargs)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_ALLOW_AI_PRINTING: False}
        )
        return image

    with patch.object(llm_api, "render_untrusted", render_then_revoke):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert printed == []
    assert not hass.data[_PRINTS]
    await hass.async_block_till_done()


async def test_an_unloaded_printer_is_not_printed_on(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    entry = await allowed_entry(hass)
    real_render = llm_api.render_untrusted

    async def render_then_unload(*args, **kwargs):
        image = await real_render(*args, **kwargs)
        await hass.config_entries.async_unload(entry.entry_id)
        return image

    with patch.object(llm_api, "render_untrusted", render_then_unload):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert "not loaded" in result["error"]
    assert printed == []
    assert not hass.data[_PRINTS]


async def test_a_reloaded_printer_is_not_printed_on(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    """Reloaded (new runtime data) while the label rendered: the old one is not used."""
    entry = await allowed_entry(hass)
    real_render = llm_api.render_untrusted

    async def render_then_reload(*args, **kwargs):
        image = await real_render(*args, **kwargs)
        await hass.config_entries.async_reload(entry.entry_id)
        return image

    with patch.object(llm_api, "render_untrusted", render_then_reload):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert "reloaded" in result["error"]
    assert printed == []
    assert not hass.data[_PRINTS]


async def _wait_for_waiter(lock: asyncio.Lock) -> None:
    """Until a job queues on `lock` (the render runs in a child process first)."""
    for _ in range(500):
        if lock._waiters:
            return
        await asyncio.sleep(0.01)
    raise AssertionError("nothing queued on the lock")


async def test_the_opt_in_is_checked_again_after_waiting_for_the_print_lock(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    """Turned off (which reloads the entry) while the job waited for another
    printer's job: nothing is printed through the old device, the limit is refunded."""
    entry = await allowed_entry(hass)
    lock = get_print_lock(hass)
    await lock.acquire()
    try:
        task = asyncio.create_task(
            call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
        )
        await _wait_for_waiter(lock)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_ALLOW_AI_PRINTING: False}
        )
        await hass.async_block_till_done()
    finally:
        lock.release()
    result = await task
    assert result["status"] == "failed"
    assert printed == []
    assert not hass.data[_PRINTS]


async def test_the_opt_in_is_checked_again_under_the_printers_own_lock(
    hass: HomeAssistant, hass_admin_user, transport
) -> None:
    """A status poll held the printer while the opt-in was turned off: the queued
    job never connects or writes, and the limit is refunded."""
    entry = await allowed_entry(hass)
    device = entry.runtime_data.device
    before = len(transport.writes)
    await device.lock.acquire()
    try:
        task = asyncio.create_task(
            call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
        )
        await _wait_for_waiter(device.lock)
        # Set directly: an options update would also reload the entry.
        object.__setattr__(
            entry,
            "options",
            MappingProxyType({**entry.options, CONF_ALLOW_AI_PRINTING: False}),
        )
    finally:
        device.lock.release()
    result = await task
    assert result["status"] == "failed"
    assert "Allow AI printing" in result["error"]
    assert len(transport.writes) == before
    assert device.is_printing is False
    assert not hass.data[_PRINTS]


async def test_the_print_action_is_not_gated_by_the_opt_in(
    hass: HomeAssistant, entity_id
) -> None:
    """catprinter.print passes no refusal check down to the device."""
    await setup_printer(hass)
    with patch.object(
        CatPrinterDevice, "print_image", AsyncMock(return_value={"status": "ok"})
    ) as mock_print:
        await hass.services.async_call(
            DOMAIN,
            "print",
            {
                "payload": PAYLOAD,
                "height": 40,
                "entity_id": entity_id("last_print", "image"),
            },
            blocking=True,
            return_response=True,
        )
    mock_print.assert_awaited_once()
    assert "before_connect" not in mock_print.call_args.kwargs


async def test_real_print_with_the_opt_in(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    entry = await allowed_entry(hass)
    result = await call(
        hass,
        hass_admin_user,
        "print_label",
        printer=ADDRESS,
        density=5,
        mode="text",
        copies=2,
        **REAL,
    )
    assert result["status"] == "printed"
    assert result["copies"] == 2
    assert result["canvas"] == {"width": WIDTH, "height": 80}
    assert result["duration_s"] == 1.5
    assert "image" not in result
    # Energy, speed and feed are never passed: the model's own defaults apply.
    assert printed == [
        {
            "size": (WIDTH, 80),
            "mode": "text",
            "density": 5,
            "energy": None,
            "speed": None,
            "feed_dots": None,
            "copies": 2,
        }
    ]
    image_data, _ = entry.runtime_data.image_coordinator.data
    assert image_data.content[:4] == b"\x89PNG"


async def test_real_print_over_the_real_transport(
    hass: HomeAssistant, hass_admin_user, transport
) -> None:
    await allowed_entry(hass)
    before = len(transport.writes)
    result = await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert result["status"] == "printed"
    assert len(transport.writes) > before


async def test_copies_and_density_are_validated_before_connecting(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    for args, match in (
        ({"copies": 4}, "copies"),
        ({"copies": 0}, "copies"),
        ({"density": 8}, "density"),
        ({"mode": "fast"}, "mode"),
        ({"rotate": 45}, "rotate"),
    ):
        with pytest.raises(HomeAssistantError, match=match):
            await call(
                hass,
                hass_admin_user,
                "print_label",
                printer=ADDRESS,
                **{**REAL, **args},
            )
    assert printed == []
    assert not hass.data.get(_PRINTS)


async def test_real_prints_are_rate_limited_per_printer(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    await allowed_entry(hass, address=ADDRESS_2)
    in_range = BLEDevice(ADDRESS_2, "X6h-0001", {}, rssi=-50)
    with (
        patch.object(llm_api, "_require_ble", lambda hass, entry: None),
        patch(
            "custom_components.catprinter.services._ble_device_for",
            lambda hass, device: in_range,
        ),
    ):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
        with pytest.raises(HomeAssistantError, match="moments ago"):
            await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
        # A preview is not a print, and another printer has its own limit.
        await call(
            hass,
            hass_admin_user,
            "print_label",
            printer=ADDRESS,
            **{**REAL, "preview": True},
        )
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS_2, **REAL)
    assert len(printed) == 2


async def test_failures_before_the_printer_started_refund_the_rate_limit(
    hass: HomeAssistant, hass_admin_user, transport
) -> None:
    await allowed_entry(hass)
    transport.fail_connect = True  # nothing reaches the printer
    result = await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert result["status"] == "failed"
    assert "Failed to print" in result["error"]
    assert not hass.data[_PRINTS]  # refunded: no paper moved

    transport.fail_connect = False
    again = await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert again["status"] == "printed"


async def test_failures_after_the_raster_started_keep_the_rate_limit(
    hass: HomeAssistant, hass_admin_user
) -> None:
    entry = await allowed_entry(hass)

    async def fail_midway(self, ble_device, image, *, on_progress=None, **kwargs):
        on_progress(100, 1000)  # the raster is going out: paper may have moved
        raise ConnectionError("lost")

    with patch.object(CatPrinterDevice, "print_image", fail_midway):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert entry.entry_id in hass.data[_PRINTS]
    with pytest.raises(HomeAssistantError, match="moments ago"):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)


async def test_a_session_that_died_in_the_transfer_keeps_the_rate_limit(
    hass: HomeAssistant, hass_admin_user, transport
) -> None:
    """No progress reported, but the session report says the transfer failed."""
    entry = await allowed_entry(hass)

    async def fail_in_transfer(self, ble_device, image, **kwargs):
        self.reports.record(
            {"operation": "print", "success": False, "failed_stage": "transfer"}
        )
        raise ConnectionError("lost")

    with patch.object(CatPrinterDevice, "print_image", fail_in_transfer):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
    assert result["status"] == "failed"
    assert entry.entry_id in hass.data[_PRINTS]


async def test_a_failed_render_refunds_the_rate_limit(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)
    with (
        patch.object(
            llm_api,
            "render_untrusted",
            AsyncMock(side_effect=HomeAssistantError("boom")),
        ),
        pytest.raises(HomeAssistantError, match="boom"),
    ):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert not hass.data[_PRINTS]
    result = await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert result["status"] == "printed"


async def test_printer_out_of_range_is_refused_without_using_the_rate_limit(
    hass: HomeAssistant, hass_admin_user, printed
) -> None:
    await allowed_entry(hass)

    def out_of_range(hass, entry):
        raise HomeAssistantError("not in range")

    with (
        patch.object(llm_api, "_require_ble", out_of_range),
        pytest.raises(HomeAssistantError, match="not in range"),
    ):
        await call(hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL)
    assert printed == []
    assert not hass.data.get(_PRINTS)


async def test_wait_false_and_slow_prints_answer_in_progress(
    hass: HomeAssistant, hass_admin_user, monkeypatch
) -> None:
    await allowed_entry(hass)
    release = asyncio.Event()
    finished = []

    async def slow(self, ble_device, image, **kwargs):
        await release.wait()
        finished.append(1)
        return {"status": "ok", "duration": 1, "copies": 1}

    with patch.object(CatPrinterDevice, "print_image", slow):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, wait=False, **REAL
        )
        assert result["status"] == "in_progress"
        release.set()
        for _ in range(100):
            await hass.async_block_till_done()
            if finished:
                break
            await asyncio.sleep(0.02)
    assert finished

    # With wait, a transfer that outlasts the timeout is still answered.
    monkeypatch.setattr(llm_api, "WAIT_TIMEOUT_S", 0.05)
    monkeypatch.setattr(llm_api, "MIN_PRINT_INTERVAL_S", 0.0)
    hass.data[_PRINTS].clear()
    release.clear()
    with patch.object(CatPrinterDevice, "print_image", slow):
        result = await call(
            hass, hass_admin_user, "print_label", printer=ADDRESS, **REAL
        )
        assert result["status"] == "in_progress"
        release.set()
        await hass.async_block_till_done(wait_background_tasks=True)


# -- options flow -----------------------------------------------------------


async def test_options_flow_has_the_ai_printing_option_off_by_default(
    hass: HomeAssistant,
) -> None:
    entry = await setup_printer(hass)
    assert llm_api.ai_printing_allowed(entry) is False

    flow = await hass.config_entries.options.async_init(entry.entry_id)
    assert flow["type"] == "form"
    schema = flow["data_schema"].schema
    key = next(k for k in schema if k == CONF_ALLOW_AI_PRINTING)
    assert key.default() is False

    done = await hass.config_entries.options.async_configure(
        flow["flow_id"],
        {
            "poll_minutes": 15,
            "keep_connection": False,
            "interval_ms": 0,
            "packet_size_cap": 180,
            CONF_ALLOW_AI_PRINTING: True,
        },
    )
    assert done["type"] == "create_entry"
    await hass.async_block_till_done()
    assert entry.options[CONF_ALLOW_AI_PRINTING] is True
    assert llm_api.ai_printing_allowed(entry) is True


async def test_options_form_does_not_pre_tick_the_opt_in_from_entry_data(
    hass: HomeAssistant,
) -> None:
    entry = await setup_printer(hass, data={CONF_ALLOW_AI_PRINTING: True})
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    key = next(k for k in flow["data_schema"].schema if k == CONF_ALLOW_AI_PRINTING)
    assert (key.description or {}).get("suggested_value") is not True
    # The other settings are still suggested from entry.data.
    interval = next(k for k in flow["data_schema"].schema if k == "interval_ms")
    assert interval.description["suggested_value"] == 0


async def test_the_option_is_not_part_of_the_setup_flow() -> None:
    assert CONF_ALLOW_AI_PRINTING not in {str(k) for k in OPTIONS_SCHEMA}
    assert OptionsFlowHandler is not None
