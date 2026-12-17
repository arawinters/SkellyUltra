"""The firmware version: read on connect, shown as a sensor and on the device."""

from homeassistant.const import STATE_UNKNOWN
from homeassistant.helpers import device_registry as dr

from custom_components.skelly_ultra.helpers import device_info_fields, get_device_name

from .conftest import advance, entity_id


def firmware_state(hass, entry) -> str:
    return hass.states.get(entity_id(hass, entry, "sensor", "firmware_version")).state


def device_sw_version(hass, entry) -> str | None:
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    return device.sw_version


async def test_shows_firmware_version(hass, setup_integration, device):
    entry = setup_integration
    assert firmware_state(hass, entry) == "v68"
    assert device_sw_version(hass, entry) == "v68"


async def test_firmware_update_shows_after_reconnect(hass, setup_integration, device):
    """The device was updated with the phone app while HA was away."""
    entry = setup_integration
    device.drop_connection()
    await advance(hass, 0)
    device.firmware_version = 70
    await advance(hass, 3)  # background reconnect (first try after 2 s)

    assert device.is_connected
    assert firmware_state(hass, entry) == "v70"
    assert device_sw_version(hass, entry) == "v70"


async def test_device_without_version_reply_still_works(hass, mock_ble, config_entry):
    """A firmware that doesn't answer the version query is polled as usual."""
    mock_ble.firmware_version = None
    mock_ble.volume = 35
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    assert firmware_state(hass, config_entry) == STATE_UNKNOWN
    assert device_sw_version(hass, config_entry) is None
    assert (
        hass.states.get(entity_id(hass, config_entry, "sensor", "volume")).state == "35"
    )


class _DataclassDeviceInfo:
    """Stands in for the DeviceInfo dataclass of Home Assistant 2026.12+.

    Its dict-style access is deprecated there (and gone in 2027.12), so this
    one raises if anything reads it as a dict.
    """

    def __init__(self, **fields):
        self._fields = fields

    def as_dict(self):
        return dict(self._fields)

    def get(self, key, default=None):
        raise AssertionError("DeviceInfo read as a dict")

    def keys(self):
        raise AssertionError("DeviceInfo unpacked as a dict")


def test_device_info_fields_reads_dataclass_without_dict_access():
    info = _DataclassDeviceInfo(name="12ft Skelly", model="12ft")
    assert device_info_fields(info) == {"name": "12ft Skelly", "model": "12ft"}


def test_device_info_fields_copies_typeddict():
    info = dr.DeviceInfo(name="12ft Skelly", identifiers={("skelly_ultra", "AA")})
    fields = device_info_fields(info)
    assert fields == {"name": "12ft Skelly", "identifiers": {("skelly_ultra", "AA")}}
    fields["sw_version"] = "v68"
    assert "sw_version" not in info  # a copy, the original is untouched


def test_device_name_from_dataclass_device_info(config_entry):
    info = _DataclassDeviceInfo(name="Front Yard Skelly")
    assert get_device_name(config_entry, info) == "Front Yard Skelly"
