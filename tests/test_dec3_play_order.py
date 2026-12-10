"""Replays the play orders the 12ft Skelly read back on Dec 3 (issue #14).

On 2026-12-03 HA logged three play orders that ended in a file that
wasn't there: [..., 18, 120], [..., 19, 2] and [..., 19, 175]. The device
had cut its reply (BBD1) short after 11 serials, and the old parser read
half a serial plus the reply's CRC as a 12th: 0x0078, 0x0002 and 0x00AF.
In the second case the CRC happened to be the serial of a real file,
Default Sound 2, and HA then wrote the order [..., 19, 2, 20] to the device.

The simulated device has the same 20 files at the same serials as the real
one, and cuts its reply short and ends it with a CRC like the real one, so
these orders give the same replies the device sent that day.
"""

import pytest

from custom_components.skelly_ultra import file_order, file_settings
from custom_components.skelly_ultra.const import DOMAIN

from .conftest import ADDRESS, entity_id
from .device_sim import FakeSkellyDevice

# The real device's files, serials 1-20 in this order
NAMES = [
    *(f"Default Sound {n}.mp3" for n in range(1, 7)),
    "hey-you-down-the.mp3",
    "elf-i-know-him.mp3",
    "keep-walking.mp3",
    "humbug-you-there.mp3",
    "elf-christmas-cheer.mp3",
    "merry-christmas.mp3",
    "scrooge-pudding.mp3",
    "brrr-so-cold.mp3",
    "cold-tonight.mp3",
    "marley-louder.mp3",
    "hey-you-there.mp3",
    "jingle-dashing.mp3",
    "naughty-list.mp3",
    "no-lungs.mp3",
]

# (the order on the device, the 12th "file" the old parser read from its reply)
DEC_3_ORDERS = [
    ([8, 9, 10, 11, 12, 13, 16, 14, 15, 17, 18, 19, 20], 120),
    ([8, 9, 10, 11, 12, 16, 14, 15, 17, 18, 19, 20], 2),
    ([8, 9, 10, 11, 12, 16, 14, 15, 17, 18, 19, 2, 20], 175),
]


@pytest.fixture
def device() -> FakeSkellyDevice:
    """A simulated 12ft Skelly with the real device's 20 files, none enabled."""
    dev = FakeSkellyDevice(address=ADDRESS)
    for name in NAMES:
        dev.add_file(name, duration=3)
    dev.order = []
    return dev


@pytest.fixture(autouse=True)
def no_write_delays(monkeypatch):
    monkeypatch.setattr(file_settings, "FILE_SETTING_WRITE_DELAY", 0)
    monkeypatch.setattr(file_order, "FILE_ORDER_WRITE_DELAY", 0)


async def read_order_set_elsewhere(hass, entry, device, order: list[int]):
    """Put an order on the device behind HA's back and let HA read it.

    On Dec 3 HA had no remembered order to fill a cut-short reply in from.
    """
    device.order = order
    coordinator = entry.runtime_data.coordinator
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    return coordinator


def test_the_simulator_sends_the_dec_3_replies(device) -> None:
    """Each order gives a reply whose CRC is the bogus serial from the log."""
    for order, bogus in DEC_3_ORDERS:
        device.order = order
        sent: list[bytes] = []
        device._notify = sent.append
        device._cmd_AAD1(b"")
        reply = sent[0]
        assert len(reply) == 27
        # The old parser's 12th serial: the half serial before the CRC, and
        # the CRC itself
        assert int.from_bytes(reply[-2:], "big") == bogus


@pytest.mark.parametrize(("order", "bogus"), DEC_3_ORDERS)
async def test_a_cut_short_reply_never_shows_a_bogus_file(
    hass, setup_integration, device, order, bogus
):
    entry = setup_integration
    coordinator = await read_order_set_elsewhere(hass, entry, device, order)

    assert coordinator.data["file_order"] == order[:11]
    assert not coordinator.file_order_complete
    shown = hass.states.get(entity_id(hass, entry, "sensor", "file_order")).state
    assert shown == str(order[:11])
    assert bogus not in coordinator.data["file_order"]


async def test_setting_the_order_from_what_ha_shows_writes_no_bogus_file(
    hass, setup_integration, device
):
    """The Dec 3 sequence: read [..., 19, 2], then set it again plus file 20.

    With the old parser HA showed Default Sound 2 (serial 2) as the 12th
    entry, and setting the order from that wrote [..., 19, 2, 20].
    """
    entry = setup_integration
    order, bogus = DEC_3_ORDERS[1]
    coordinator = await read_order_set_elsewhere(hass, entry, device, order)
    new_order = [*coordinator.data["file_order"], 20]
    writes_before = len(device.order_writes)

    await hass.services.async_call(
        DOMAIN, "set_file_order", {"file_indices": new_order}, blocking=True
    )
    await hass.async_block_till_done()

    written = [serial for _total, _index, serial in device.order_writes[writes_before:]]
    assert bogus not in written
    assert written == order
    assert device.order == order
    assert "Default Sound 2.mp3" not in device.file_names_in_order()
    assert coordinator.data["file_order"] == order
    assert coordinator.file_order_complete
