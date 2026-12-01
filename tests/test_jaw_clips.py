"""Per-clip jaw settings: sent with uploads, remembered, rebuilt from copies."""

import shutil

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.skelly_ultra import file_order, file_settings, uploads
from custom_components.skelly_ultra.const import DOMAIN, UPLOAD_FOLDER
from custom_components.skelly_ultra.skelly_ultra_pkg.jaw import (
    DEFAULT_JAW_SENSITIVITY,
    JAW_SENSITIVITY_LEVELS,
    JAW_STYLE_SYLLABLES,
    MAX_JAW_DATA_BYTES,
    jaw_bitmap_from_pcm,
)
from custom_components.skelly_ultra.websocket_api import build_files_payload

from .test_jaw import RATE, level, speech_like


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
    """Record the source, style and sensitivity of every jaw bitmap built."""
    calls: list[tuple[str, int]] = []
    build = uploads.jaw_bitmap_from_file

    def spy(path, max_bytes, style, sensitivity):
        assert max_bytes == MAX_JAW_DATA_BYTES
        calls.append((style, sensitivity))
        return build(path, max_bytes, style, sensitivity)

    monkeypatch.setattr(uploads, "jaw_bitmap_from_file", spy)
    return calls


async def action(hass: HomeAssistant, service: str, response: bool = False, **data):
    result = await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=response
    )
    await hass.async_block_till_done()
    return result


def files_payload(hass, entry) -> dict:
    return {f["name"]: f for f in build_files_payload(hass, entry)["files"]}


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


# ---- sent with uploads, and remembered ---------------------------------------


async def test_upload_uses_and_remembers_the_given_settings(
    hass, setup_integration, device, speech, built
):
    await action(
        hass,
        "send_file",
        file_path=str(speech),
        target_filename="boo.mp3",
        jaw_style="syllables",
        jaw_sensitivity=3,
    )
    assert built == [("syllables", 3)]
    assert files_payload(hass, setup_integration)["boo.mp3"]["jaw"] == {
        "style": "syllables",
        "sensitivity": 3,
    }


async def test_upload_defaults_to_syllables_5(
    hass, setup_integration, device, speech, built
):
    await action(hass, "send_file", file_path=str(speech), target_filename="boo.mp3")
    assert built == [("syllables", 5)]
    assert files_payload(hass, setup_integration)["boo.mp3"]["jaw"] == {
        "style": "syllables",
        "sensitivity": 5,
    }


async def test_tts_upload_takes_the_settings(
    hass, setup_integration, device, tts_entity, built
):
    await action(
        hass,
        "send_file_from_tts",
        tts_entity="tts.fake_voice",
        message="Boo",
        jaw_style="app",
    )
    assert built == [("app", 5)]


async def test_settings_are_out_of_range_refused(hass, setup_integration, speech):
    with pytest.raises(Exception, match="jaw_sensitivity"):
        await action(
            hass,
            "send_file",
            file_path=str(speech),
            target_filename="boo.mp3",
            jaw_sensitivity=11,
        )


async def test_no_settings_remembered_without_jaw_data(
    hass, mock_ble, config_entry, speech
):
    mock_ble.firmware_version = 66
    mock_ble.has_scenes = False
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    await action(hass, "send_file", file_path=str(speech), target_filename="boo.mp3")
    assert files_payload(hass, config_entry)["boo.mp3"]["jaw"] is None
    assert build_files_payload(hass, config_entry)["jaw"]["supported"] is False


async def test_settings_survive_a_reload(hass, setup_integration, device, speech):
    entry = setup_integration
    await action(
        hass,
        "send_file",
        file_path=str(speech),
        target_filename="boo.mp3",
        jaw_sensitivity=8,
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert files_payload(hass, entry)["boo.mp3"]["jaw"] == {
        "style": "syllables",
        "sensitivity": 8,
    }


async def test_delete_forgets_the_settings(hass, setup_integration, device, speech):
    await action(hass, "send_file", file_path=str(speech), target_filename="boo.mp3")
    jaw = setup_integration.runtime_data.jaw
    boo = device.file("boo.mp3")
    assert jaw.settings(boo.cluster, "boo.mp3") is not None
    await action(hass, "delete_file", filename="boo.mp3")
    assert jaw.settings(boo.cluster, "boo.mp3") is None


# ---- saved copies --------------------------------------------------------------


async def test_saved_copy_shows_in_the_file_list(
    hass, setup_integration, media_dir, speech
):
    entry = setup_integration
    assert files_payload(hass, entry)["hello.mp3"]["saved_copy"] is False
    shutil.copy(speech, media_dir / UPLOAD_FOLDER / "hello.wav")
    await entry.runtime_data.jaw.async_refresh_copies()
    files = files_payload(hass, entry)
    assert files["hello.mp3"]["saved_copy"] is True
    assert files["laugh.mp3"]["saved_copy"] is False


async def test_send_jaw_data_from_the_saved_copy(
    hass, setup_integration, device, media_dir, speech, built
):
    shutil.copy(speech, media_dir / UPLOAD_FOLDER / "hello.wav")
    result = await action(
        hass,
        "send_jaw_data",
        response=True,
        filename="hello.mp3",
        jaw_style="syllables",
        jaw_sensitivity=2,
    )
    hello = device.file("hello.mp3")
    assert result["cluster"] == hello.cluster and result["jaw_sensitivity"] == 2
    assert device.jaw_writes == [(hello.cluster, hello.jaw)]
    assert built == [("syllables", 2)]
    assert files_payload(hass, setup_integration)["hello.mp3"]["jaw"] == {
        "style": "syllables",
        "sensitivity": 2,
    }


async def test_send_jaw_data_without_a_copy(hass, setup_integration, device):
    with pytest.raises(HomeAssistantError, match="no saved copy of hello.mp3"):
        await action(hass, "send_jaw_data", filename="hello.mp3")
    assert device.jaw_writes == []


async def test_send_jaw_data_by_index_uses_the_copy_of_that_file(
    hass, setup_integration, device, media_dir, speech
):
    shutil.copy(speech, media_dir / UPLOAD_FOLDER / "laugh.mp3")
    laugh = device.file("laugh.mp3")
    await action(
        hass, "send_jaw_data", file_index=laugh.index, cluster=laugh.cluster
    )
    assert [c for c, _ in device.jaw_writes] == [laugh.cluster]
