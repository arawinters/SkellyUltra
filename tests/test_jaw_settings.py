"""Jaw settings in HA: style, sensitivity, and resending jaw data."""

import shutil

import pytest
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant_custom_component.common import mock_restore_cache

from custom_components.skelly_ultra import file_order, file_settings, uploads
from custom_components.skelly_ultra.const import DOMAIN, UPLOAD_FOLDER
from custom_components.skelly_ultra.skelly_ultra_pkg.jaw import (
    DEFAULT_JAW_SENSITIVITY,
    JAW_SENSITIVITY_LEVELS,
    JAW_STYLE_SYLLABLES,
    MAX_JAW_DATA_BYTES,
    jaw_bitmap_from_pcm,
)

from .conftest import entity_id
from .test_jaw import RATE, level, speech_like

STYLE_ENTITY = "select.ultra_skelly_v2_jaw_style"
SENSITIVITY_ENTITY = "number.ultra_skelly_v2_jaw_sensitivity"


@pytest.fixture(autouse=True)
def no_write_delays(monkeypatch):
    monkeypatch.setattr(file_settings, "FILE_SETTING_WRITE_DELAY", 0)
    monkeypatch.setattr(file_order, "FILE_ORDER_WRITE_DELAY", 0)


@pytest.fixture
def speech(tmp_path):
    if shutil.which("ffmpeg") is None:
        pytest.skip("needs ffmpeg")
    return speech_like(tmp_path / "speech.wav")


@pytest.fixture
def built(monkeypatch):
    """Record the style and sensitivity of every jaw bitmap built."""
    calls: list[tuple[str, int]] = []
    build = uploads.jaw_bitmap_from_file

    def spy(path, max_bytes, style, sensitivity):
        assert max_bytes == MAX_JAW_DATA_BYTES
        calls.append((style, sensitivity))
        return build(path, max_bytes, style, sensitivity)

    monkeypatch.setattr(uploads, "jaw_bitmap_from_file", spy)
    return calls


async def call(hass: HomeAssistant, domain: str, service: str, **data):
    await hass.services.async_call(domain, service, data, blocking=True)
    await hass.async_block_till_done()


# ---- sensitivity -------------------------------------------------------------


def test_sensitivity_levels_go_from_fewer_to_more_closes():
    depths = [JAW_SENSITIVITY_LEVELS[s][0] for s in sorted(JAW_SENSITIVITY_LEVELS)]
    runs = [JAW_SENSITIVITY_LEVELS[s][1] for s in sorted(JAW_SENSITIVITY_LEVELS)]
    assert depths == sorted(depths)
    assert runs == sorted(runs, reverse=True)
    assert min(runs) >= 4  # a run that's too long has a window to close
    assert JAW_SENSITIVITY_LEVELS[DEFAULT_JAW_SENSITIVITY] == (0.75, 6)


def test_lower_sensitivity_keeps_a_shallow_dip_open():
    # A dip to about 70% of the syllables around it
    samples = []
    for amplitude in [0] * 2 + [20000] * 2 + [14000] + [20000] * 2 + [0] * 9:
        samples += level(amplitude)

    def bitmap(sensitivity):
        return jaw_bitmap_from_pcm(
            samples, RATE, style=JAW_STYLE_SYLLABLES, sensitivity=sensitivity
        )

    assert bitmap(5) == bytes([0b01101100, 0])  # closes in the dip
    assert bitmap(1) == bytes([0b01111100, 0])  # stays open through it


def test_unknown_sensitivity():
    with pytest.raises(ValueError, match="sensitivity"):
        jaw_bitmap_from_pcm(level(20000) * 8, RATE, sensitivity=11)


# ---- the settings entities -------------------------------------------------


async def test_settings_default_to_syllables_and_5(hass, setup_integration):
    assert hass.states.get(STYLE_ENTITY).state == "syllables"
    assert hass.states.get(SENSITIVITY_ENTITY).state == "5"
    assert hass.states.get(SENSITIVITY_ENTITY).attributes["applies"] is True


async def test_uploads_use_the_settings(
    hass, setup_integration, device, speech, built
):
    await call(hass, "number", "set_value", entity_id=SENSITIVITY_ENTITY, value=2)
    await call(
        hass, DOMAIN, "send_file", file_path=str(speech), target_filename="boo.mp3"
    )
    await call(hass, "select", "select_option", entity_id=STYLE_ENTITY, option="app")
    assert hass.states.get(SENSITIVITY_ENTITY).attributes["applies"] is False
    await call(
        hass, DOMAIN, "send_file", file_path=str(speech), target_filename="boo.mp3"
    )
    assert built == [("syllables", 2), ("app", 2)]
    assert len(device.jaw_writes) == 2


async def test_send_jaw_data_uses_the_settings_unless_given(
    hass, setup_integration, device, speech, built
):
    await call(hass, "number", "set_value", entity_id=SENSITIVITY_ENTITY, value=8)
    await call(
        hass, DOMAIN, "send_jaw_data", file_path=str(speech), filename="hello.mp3"
    )
    await call(
        hass,
        DOMAIN,
        "send_jaw_data",
        file_path=str(speech),
        filename="hello.mp3",
        jaw_style="app",
        jaw_sensitivity=3,
    )
    assert built == [("syllables", 8), ("app", 3)]


async def test_settings_are_restored_after_a_restart(hass, config_entry, mock_ble):
    mock_restore_cache(
        hass, [State(STYLE_ENTITY, "app"), State(SENSITIVITY_ENTITY, "3.0")]
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(STYLE_ENTITY).state == "app"
    assert hass.states.get(SENSITIVITY_ENTITY).state == "3"
    coordinator = config_entry.runtime_data.coordinator
    assert uploads.jaw_settings(coordinator) == ("app", 3)


async def test_settings_ignore_bad_restored_values(hass, config_entry, mock_ble):
    mock_restore_cache(
        hass, [State(STYLE_ENTITY, "wobble"), State(SENSITIVITY_ENTITY, "unknown")]
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(STYLE_ENTITY).state == "syllables"
    assert hass.states.get(SENSITIVITY_ENTITY).state == "5"


async def test_settings_unavailable_on_v66(hass, mock_ble, config_entry):
    mock_ble.firmware_version = 66
    mock_ble.has_scenes = False
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    for eid in (
        STYLE_ENTITY,
        SENSITIVITY_ENTITY,
        entity_id(hass, config_entry, "button", "resend_jaw_data"),
    ):
        assert hass.states.get(eid).state == "unavailable"


# ---- resend jaw data -------------------------------------------------------


async def test_resend_button_uses_saved_copies(
    hass, setup_integration, device, speech, media_dir, built
):
    folder = media_dir / UPLOAD_FOLDER
    shutil.copy(speech, folder / "hello.wav")
    shutil.copy(speech, folder / "laugh.mp3")
    shutil.copy(speech, folder / "not-on-the-skelly.wav")
    await call(hass, "number", "set_value", entity_id=SENSITIVITY_ENTITY, value=7)

    button = entity_id(hass, setup_integration, "button", "resend_jaw_data")
    await call(hass, "button", "press", entity_id=button)

    hello, laugh = device.file("hello.mp3"), device.file("laugh.mp3")
    assert sorted(c for c, _ in device.jaw_writes) == sorted(
        [hello.cluster, laugh.cluster]
    )
    assert hello.jaw and laugh.jaw
    assert device.file("scream.mp3").jaw is None  # no saved copy
    assert built == [("syllables", 7)] * 2


async def test_resend_button_without_copies(hass, setup_integration, device):
    button = entity_id(hass, setup_integration, "button", "resend_jaw_data")
    with pytest.raises(HomeAssistantError, match="saved copy"):
        await call(hass, "button", "press", entity_id=button)
    assert device.jaw_writes == []


async def test_resend_skips_a_copy_that_wont_convert(
    hass, setup_integration, device, speech, media_dir
):
    folder = media_dir / UPLOAD_FOLDER
    shutil.copy(speech, folder / "hello.wav")
    (folder / "laugh.wav").write_bytes(b"not audio")
    adapter = setup_integration.runtime_data.adapter
    result = await uploads.async_resend_all_jaw_data(
        hass, adapter, setup_integration.entry_id
    )
    assert result == {
        "sent": ["hello.mp3"],
        "skipped": ["scream.mp3"],
        "failed": ["laugh.mp3"],
    }
