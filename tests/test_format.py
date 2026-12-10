"""Formatting the Skelly: the format_device action and the Format Device button."""

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.skelly_ultra import button
from custom_components.skelly_ultra.const import DOMAIN

from .conftest import coordinator, entity_id

FORMAT = b"\xaa\xc8"


def sensor(hass, entry, suffix) -> str:
    return hass.states.get(entity_id(hass, entry, "sensor", suffix)).state


def format_writes(device) -> list[bytes]:
    return [w for w in device.writes if w[:2] == FORMAT]


async def format_action(hass: HomeAssistant, **data) -> None:
    await hass.services.async_call(DOMAIN, "format_device", data, blocking=True)
    await hass.async_block_till_done()


async def press_format(hass: HomeAssistant, entry) -> None:
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": entity_id(hass, entry, "button", "format_device")},
        blocking=True,
    )
    await hass.async_block_till_done()


async def test_format_action_erases_every_file(hass, setup_integration, device):
    entry = setup_integration
    await format_action(hass, confirm=True)
    assert device.files == []
    assert len(format_writes(device)) == 1
    assert sensor(hass, entry, "file_count_reported") == "0"
    assert sensor(hass, entry, "file_count_received") == "0"
    coord = coordinator(hass, entry)
    assert coord.file_list == []
    assert coord.data["file_order"] == []
    assert coord.file_order_complete
    assert coord.order_memory.order == []


async def test_format_action_needs_confirm(hass, setup_integration, device):
    with pytest.raises(ServiceValidationError, match="confirm: true"):
        await format_action(hass, confirm=False)
    with pytest.raises(vol.Invalid):
        await format_action(hass)
    assert len(device.files) == 3
    assert format_writes(device) == []


async def test_format_refused_while_playing(hass, setup_integration, device):
    coord = coordinator(hass, setup_integration)
    coord.mark_playback_active(30)
    with pytest.raises(HomeAssistantError, match="playing a file"):
        await format_action(hass, confirm=True)
    coord.mark_playback_inactive()
    assert len(device.files) == 3
    assert format_writes(device) == []


async def test_format_button_warns_then_formats(hass, setup_integration, device):
    """The first press only warns; a second press soon after formats."""
    entry = setup_integration
    with pytest.raises(ServiceValidationError, match="Press Format Device again"):
        await press_format(hass, entry)
    assert len(device.files) == 3
    assert format_writes(device) == []

    await press_format(hass, entry)
    assert device.files == []
    assert len(format_writes(device)) == 1


async def test_format_button_confirmation_runs_out(
    hass, setup_integration, device, monkeypatch
):
    """A second press after the window only warns again."""
    entry = setup_integration
    now = [1000.0]
    monkeypatch.setattr(button.time, "monotonic", lambda: now[0])

    with pytest.raises(ServiceValidationError):
        await press_format(hass, entry)
    now[0] += button.FORMAT_CONFIRM_SECONDS + 1
    with pytest.raises(ServiceValidationError):
        await press_format(hass, entry)
    assert len(device.files) == 3
    assert format_writes(device) == []

    # That press armed it again
    now[0] += 1
    await press_format(hass, entry)
    assert device.files == []


async def test_format_button_formats_once(hass, setup_integration, device):
    """After a format, the next press warns again rather than formatting."""
    entry = setup_integration
    with pytest.raises(ServiceValidationError):
        await press_format(hass, entry)
    await press_format(hass, entry)
    device.add_file("new.mp3")
    with pytest.raises(ServiceValidationError):
        await press_format(hass, entry)
    assert [f.name for f in device.files] == ["new.mp3"]
    assert len(format_writes(device)) == 1
