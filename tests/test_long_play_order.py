"""Play orders longer than the 11 entries the device reports (issue #14).

The simulated device cuts its play order reply short like the real one
(PROTOCOL.md, BBD1), so HA has to fill in the rest from the order it wrote.
"""

import shutil
import subprocess

import pytest
from homeassistant.core import HomeAssistant

from custom_components.skelly_ultra import file_order, file_settings
from custom_components.skelly_ultra.const import DOMAIN
from custom_components.skelly_ultra.order_memory import resolve_file_order

from .conftest import ADDRESS, advance, entity_id
from .device_sim import FakeSkellyDevice

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

NAMES = [f"clip-{n:02d}.mp3" for n in range(1, 15)]  # 14 files


@pytest.fixture
def device() -> FakeSkellyDevice:
    """A simulated Skelly with 14 files, none enabled."""
    dev = FakeSkellyDevice(address=ADDRESS)
    for name in NAMES:
        dev.add_file(name, duration=3)
    dev.order = []
    return dev


@pytest.fixture(autouse=True)
def no_write_delays(monkeypatch):
    monkeypatch.setattr(file_settings, "FILE_SETTING_WRITE_DELAY", 0)
    monkeypatch.setattr(file_order, "FILE_ORDER_WRITE_DELAY", 0)


@pytest.fixture
def tone(tmp_path):
    """A one-second WAV file."""
    path = tmp_path / "tone.wav"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=1",
            str(path),
        ],
        check=True,
    )
    return path


async def action(hass: HomeAssistant, service: str, response: bool = False, **data):
    result = await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=response
    )
    await hass.async_block_till_done()
    return result


def coordinator_of(entry):
    return entry.runtime_data.coordinator


# ---- resolving a cut-short reply ------------------------------------------


def test_whole_reply_is_used_as_it_is() -> None:
    assert resolve_file_order([3, 1], 2, [9, 9, 9]) == ([3, 1], True)


def test_cut_short_reply_is_filled_in_from_the_remembered_order() -> None:
    remembered = list(range(1, 14))
    assert resolve_file_order(remembered[:11], 13, remembered) == (remembered, True)


@pytest.mark.parametrize(
    "remembered",
    [
        None,
        list(range(1, 13)),  # a different length
        [2, *range(2, 14)],  # a different start
    ],
)
def test_cut_short_reply_that_disagrees_is_partial(remembered) -> None:
    reported = list(range(1, 12))
    assert resolve_file_order(reported, 13, remembered) == (reported, False)


# ---- with the simulated device ----------------------------------------------


async def test_a_long_order_reads_back_in_full(hass, setup_integration, device):
    result = await action(hass, "set_file_order", response=True, filenames=NAMES[:13])

    assert device.file_names_in_order() == NAMES[:13]
    assert [x["filename"] for x in result["file_order"]] == NAMES[:13]
    coordinator = coordinator_of(setup_integration)
    assert coordinator.data["file_order"] == device.order
    assert coordinator.file_order_complete

    # The next poll reads the cut-short reply again and still has it all
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.data["file_order"] == device.order
    state = hass.states.get(entity_id(hass, setup_integration, "sensor", "file_order"))
    assert state.state == str(device.order)


async def test_the_long_order_is_remembered_across_a_restart(
    hass, setup_integration, device
):
    await action(hass, "set_file_order", filenames=NAMES[:13])
    await advance(hass, 2)  # let the delayed save run

    assert await hass.config_entries.async_reload(setup_integration.entry_id)
    await hass.async_block_till_done()

    coordinator = coordinator_of(setup_integration)
    assert coordinator.data["file_order"] == device.order
    assert coordinator.file_order_complete


async def test_an_order_set_elsewhere_is_only_partly_known(
    hass, setup_integration, device
):
    """The app set a long order: HA knows only its first 11 entries."""
    device.order = [device.file(n).index for n in NAMES[:13]]
    coordinator = coordinator_of(setup_integration)
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.data["file_order"] == device.order[:11]
    assert not coordinator.file_order_complete


@needs_ffmpeg
async def test_upload_keeps_a_long_order(hass, setup_integration, device, tone):
    """The new file goes first and none of the 13 enabled files drops out."""
    await action(hass, "set_file_order", filenames=NAMES[:13])
    await action(hass, "send_file", file_path=str(tone), target_filename="new.mp3")

    assert device.file_names_in_order() == ["new.mp3", *NAMES[:13]]
    coordinator = coordinator_of(setup_integration)
    assert coordinator.data["file_order"] == device.order
    assert coordinator.file_order_complete


@needs_ffmpeg
async def test_upload_leaves_a_partly_known_order_alone(
    hass, setup_integration, device, tone
):
    """Rewriting the order from its first 11 entries would disable the rest."""
    device.order = [device.file(n).index for n in NAMES[:13]]
    coordinator = coordinator_of(setup_integration)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    writes_before = len(device.order_writes)

    await action(hass, "send_file", file_path=str(tone), target_filename="new.mp3")

    assert len(device.order_writes) == writes_before, "no play order written"


async def test_delete_keeps_a_long_order(hass, setup_integration, device):
    await action(hass, "set_file_order", filenames=NAMES[:13])
    await action(hass, "delete_file", filename=NAMES[0])

    assert device.file_names_in_order() == NAMES[1:13]
    coordinator = coordinator_of(setup_integration)
    assert coordinator.data["file_order"] == device.order
