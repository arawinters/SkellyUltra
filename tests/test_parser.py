"""Tests for parsing the device's notifications."""

from custom_components.skelly_ultra.skelly_ultra_pkg import parser
from custom_components.skelly_ultra.skelly_ultra_pkg.constants import LightScene

# A file info response (BBD0) as a real 12 ft Skelly sends it (from a debug
# log): db_pos takes two bytes, so the name's 5C55 marker is at byte 58
REAL_FILE_INFO = bytes.fromhex(
    "BBD0 0004 00000091 0006 0000 FF"
    " 01FF0000FF0000 01FF0000FF0000 01FF0000FF0000"
    " 01FF0000FF0000 01FF0000FF0000 01FF0000FF0000"
    " 08 0003 5C55"
    " 44006500660061007500 6C007400200053006F00"
    " 75006E0064002000 34002E006D0070003300 09"
)


def test_file_info_from_a_real_device() -> None:
    """The name, eye icon and position are read from a real response."""
    event = parser.parse_notification(None, REAL_FILE_INFO)
    assert isinstance(event, parser.FileInfoEvent)
    assert event.name == "Default Sound 4.mp3"
    assert event.file_index == 4
    assert event.cluster == 0x91
    assert event.total_files == 6
    assert event.eye_icon == 8
    assert event.db_pos == 3
    assert len(event.lights) == 6


def test_file_info_with_a_one_byte_position() -> None:
    """The older layout, with the marker at byte 57, still parses.

    It is the Ultra Skelly v66 layout, without a light scene.
    """
    data = REAL_FILE_INFO[:56] + b"\x03" + REAL_FILE_INFO[58:]
    event = parser.parse_notification(None, data)
    assert isinstance(event, parser.FileInfoEvent)
    assert event.name == "Default Sound 4.mp3"
    assert event.db_pos == 3
    assert event.scene is None


def test_file_info_without_a_name() -> None:
    """A response without the marker gives an empty name."""
    event = parser.parse_notification(None, REAL_FILE_INFO[:58] + b"\x00")
    assert isinstance(event, parser.FileInfoEvent)
    assert event.name == ""


def test_firmware_version() -> None:
    """BBEE carries the version number in its first payload byte."""
    # An Ultra Skelly on v68, padded to 8 bytes like every reply
    event = parser.parse_notification(None, bytes.fromhex("BBEE440000000000"))
    assert event == parser.VersionEvent(version=68)


def test_file_info_scene_comes_before_the_position() -> None:
    """Scene firmware: byte 56 is the light scene, byte 57 the position."""
    data = REAL_FILE_INFO[:56] + bytes([LightScene.CHRISTMAS, 3]) + REAL_FILE_INFO[58:]
    event = parser.parse_notification(None, data)
    assert event.scene is LightScene.CHRISTMAS
    assert event.db_pos == 3
    assert event.name == "Default Sound 4.mp3"


def _live_mode(tail: bytes) -> bytes:
    lights = bytes.fromhex("01FF0000FF0000") * 6
    return b"\xbb\xe1" + b"\x01" + lights + b"\x07" + tail


def test_live_mode_with_scene() -> None:
    """Scene firmware ends the live mode reply with the live scene."""
    event = parser.parse_notification(None, _live_mode(b"\x01\xaa"))  # + CRC
    assert event.eye_icon == 7
    assert event.scene is LightScene.HALLOWEEN


def test_live_mode_without_scene() -> None:
    """Older firmware: the eye icon and the CRC end the reply."""
    event = parser.parse_notification(None, _live_mode(b"\xaa"))  # CRC only
    assert event.eye_icon == 7
    assert event.scene is None


def test_unknown_scene_is_kept_as_a_number() -> None:
    """A scene newer firmware may add still comes through."""
    data = REAL_FILE_INFO[:56] + bytes([7, 3]) + REAL_FILE_INFO[58:]
    event = parser.parse_notification(None, data)
    assert event.scene == 7
    assert event.db_pos == 3


def test_capacity_keeps_the_raw_action_mode() -> None:
    """BBD2 byte 7 comes through as the number the device sent."""
    data = bytes.fromhex("BBD2 0001D7FC 5C 00")
    event = parser.parse_notification(None, data)
    assert event.capacity_kb == 120828
    assert event.file_count == 92
    assert event.action_mode == 0
    assert event.mode_str == "Transfer Mode"

    event = parser.parse_notification(None, bytes.fromhex("BBD2 00000FA0 03 01"))
    assert event.action_mode == 1
    assert event.mode_str == "Set Action"


# The play order reply (BBD1) a 12ft Skelly on firmware v14 sent for a
# 13-entry order: it stops after 11 serials and half of the 12th, then ends
# with the CRC (78) of what it sent.
REAL_CUT_SHORT_FILE_ORDER = bytes.fromhex(
    "BBD1 0D 0008 0009 000A 000B 000C 000D 0010 000E 000F 0011 0012 00 78"
)


def test_file_order_cut_short_by_the_device() -> None:
    """Only whole serials are kept; the CRC doesn't become a file."""
    event = parser.parse_notification(None, REAL_CUT_SHORT_FILE_ORDER)
    assert isinstance(event, parser.FileOrderEvent)
    assert event.file_indices == [8, 9, 10, 11, 12, 13, 16, 14, 15, 17, 18]
    assert event.count == 13
    assert not event.complete


def test_whole_file_order() -> None:
    serials = [8, 14, 13, 12, 11, 10, 9]
    frame = b"\xbb\xd1" + bytes([len(serials)])
    frame += b"".join(s.to_bytes(2, "big") for s in serials)
    frame += b"\x5a"  # CRC, not checked
    event = parser.parse_notification(None, frame)
    assert event.file_indices == serials
    assert event.count == 7
    assert event.complete


def test_eleven_entries_fit_in_the_reply() -> None:
    serials = list(range(1, 12))
    frame = b"\xbb\xd1" + bytes([11]) + b"".join(s.to_bytes(2, "big") for s in serials)
    frame += b"\x00"
    assert len(frame) == 26
    event = parser.parse_notification(None, frame)
    assert event.file_indices == serials
    assert event.complete


def test_empty_file_order() -> None:
    event = parser.parse_notification(None, bytes.fromhex("BBD1 00 3D"))
    assert event.file_indices == []
    assert event.count == 0
    assert event.complete
