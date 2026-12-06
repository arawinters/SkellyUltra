"""Jaw movement data (CD): building the bitmap and sending it after uploads."""

import shutil
import subprocess

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.skelly_ultra import file_order, file_settings
from custom_components.skelly_ultra.const import (
    CONF_DEVICE_TYPE,
    DEVICE_TYPE_SKELLY_12FT,
    DOMAIN,
)
from custom_components.skelly_ultra.skelly_ultra_pkg import commands
from custom_components.skelly_ultra.skelly_ultra_pkg.jaw import (
    JAW_STYLE_APP,
    JAW_STYLE_SYLLABLES,
    jaw_bitmap_from_file,
    jaw_bitmap_from_pcm,
)

needs_ffmpeg = pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="needs ffmpeg")

# At 1 kHz a sample is a millisecond, so a 60 ms window is 60 samples
RATE = 1000
LOUD = 20000
QUIET = 100


def pcm(*peaks: int, window: int = 60) -> list[int]:
    """PCM with one window per peak: the peak once, then near-silence."""
    samples: list[int] = []
    for peak in peaks:
        samples += [peak] + [1] * (window - 1)
    return samples


def bits_to_peaks(bits: str) -> list[int]:
    return [LOUD if b == "1" else QUIET for b in bits]


# ---- building the bitmap -----------------------------------------------------


def test_bits_are_packed_lsb_first():
    # Window 0 is bit 0 of byte 0
    bits = "10011000" + "01000001"
    bitmap = jaw_bitmap_from_pcm(pcm(*bits_to_peaks(bits)), RATE)
    assert bitmap == bytes([0b00011001, 0b10000010])


def test_negative_peaks_count():
    peaks = [QUIET] * 8
    samples = pcm(*peaks)
    samples[3 * 60 + 10] = -LOUD
    assert jaw_bitmap_from_pcm(samples, RATE) == bytes([0b00001000])


def test_open_means_above_the_mean_not_equal():
    # Every window at the mean: nothing is above it
    assert jaw_bitmap_from_pcm(pcm(*[5000] * 16), RATE) == b"\x00\x00"
    assert jaw_bitmap_from_pcm([0] * 960, RATE) == b"\x00\x00"


def test_last_partial_byte_is_dropped():
    # 17 windows: floor(17 / 8) = 2 bytes, the 17th window has no bit
    bitmap = jaw_bitmap_from_pcm(pcm(*bits_to_peaks("0" * 16 + "1")), RATE)
    assert len(bitmap) == 2


def test_dropped_windows_still_count_towards_the_mean():
    # Without the 9th window the mean is 150 and odd windows would be open;
    # its peak lifts the mean above all of them, as in the app.
    peaks = [100, 200] * 4 + [30000]
    bitmap = jaw_bitmap_from_pcm(pcm(*peaks), RATE)
    assert bitmap == b"\x00"


def test_window_count_rounds_the_duration_up():
    # 1000 ms: ceil(1000 / 60) = 17 windows of floor(1000 / 17) = 58 samples
    samples = [QUIET] * 1000
    samples[16 * 58] = LOUD  # first sample of window 16, which has no bit
    samples[15 * 58] = LOUD  # window 15: bit 7 of byte 1
    assert jaw_bitmap_from_pcm(samples, RATE) == b"\x00\x80"


def test_duration_uses_the_sample_rate():
    # 960 ms at 44.1 kHz is 16 windows of 2646 samples
    samples = [0] * (44100 * 960 // 1000)
    samples[2646 * 2 + 5] = LOUD
    assert jaw_bitmap_from_pcm(samples, 44100) == b"\x04\x00"


def test_bitmap_is_capped_at_255_bytes():
    # 2100 windows (2 min 6 s) would make 262 bytes
    peaks = bits_to_peaks("10" * 1050)
    bitmap = jaw_bitmap_from_pcm(pcm(*peaks), RATE)
    assert len(bitmap) == 255
    assert set(bitmap) == {0x55}
    assert len(jaw_bitmap_from_pcm(pcm(*peaks), RATE, max_bytes=10)) == 10


def test_short_audio_has_no_bitmap():
    # Under 8 windows (480 ms) there is no whole byte
    assert jaw_bitmap_from_pcm(pcm(LOUD, QUIET, LOUD), RATE) == b""
    assert jaw_bitmap_from_pcm([], RATE) == b""


def level(amplitude: int) -> list[int]:
    """A 60 ms window at this level whose peak is clipped at full scale,
    like speech through a limiter."""
    if amplitude == 0:
        return [0] * 60
    return [32000] + [amplitude, -amplitude] * 29 + [amplitude]


def test_syllables_close_in_the_dip_between_loud_syllables():
    # silence, "I", a quieter dip, "know him", silence; every speech window
    # peaks at full scale, so the app's rule keeps the jaw open throughout
    samples = []
    for amplitude in [0] * 4 + [20000] * 5 + [8000] * 3 + [20000] * 5 + [0] * 3:
        samples += level(amplitude)
    app = jaw_bitmap_from_pcm(samples, RATE, style=JAW_STYLE_APP)
    syllables = jaw_bitmap_from_pcm(samples, RATE, style=JAW_STYLE_SYLLABLES)
    assert app == bytes([0xF0, 0xFF])
    # windows 4-8 open, 9-11 (the dip) shut, 12-15 open
    assert syllables == bytes([0xF0, 0b11110001])


def test_syllables_drop_lone_open_windows():
    samples = []
    for amplitude in [0] * 4 + [20000] + [0] * 3:
        samples += level(amplitude)
    assert jaw_bitmap_from_pcm(samples, RATE, style=JAW_STYLE_APP) == b"\x10"
    assert jaw_bitmap_from_pcm(samples, RATE, style=JAW_STYLE_SYLLABLES) == b"\x00"
    samples = []
    for amplitude in [0] * 4 + [20000] * 2 + [0] * 2:
        samples += level(amplitude)
    assert jaw_bitmap_from_pcm(samples, RATE, style=JAW_STYLE_SYLLABLES) == b"\x30"


def test_syllables_keep_quiet_windows_shut():
    # Below a quarter of the clip's loudest level, windows stay shut even
    # where nothing louder is near
    quiet = [1000, -1000] * 30
    samples = quiet * 2 + [0] * 60 * 4 + level(20000) * 2
    bitmap = jaw_bitmap_from_pcm(samples, RATE, style=JAW_STYLE_SYLLABLES)
    assert bitmap == bytes([0b11000000])


def test_syllables_close_long_runs_at_the_quietest_window():
    # 8 loud windows with no real dip (one is a little quieter): more than
    # 6 open in a row, so the jaw closes at the quietest
    samples = []
    for amplitude in [0] * 2 + [20000] * 3 + [17000] + [20000] * 4 + [0] * 6:
        samples += level(amplitude)
    bitmap = jaw_bitmap_from_pcm(samples, RATE, style=JAW_STYLE_SYLLABLES)
    # windows 2-4 open, 5 shut, 6-9 open
    assert bitmap == bytes([0b11011100, 0b00000011])
    # The app's rule keeps it open
    assert jaw_bitmap_from_pcm(samples, RATE) == bytes([0b11111100, 0b00000011])


def test_syllables_never_open_more_than_360_ms():
    samples = []
    for _ in range(40):  # a 2.4 s held note
        samples += level(20000)
    bitmap = jaw_bitmap_from_pcm(samples, RATE, style=JAW_STYLE_SYLLABLES)
    bits = "".join(f"{byte:08b}"[::-1] for byte in bitmap)
    assert "1" * 7 not in bits
    assert "0" * 2 not in bits  # one window closed at a time


def test_unknown_style():
    with pytest.raises(ValueError, match="jaw style"):
        jaw_bitmap_from_pcm(pcm(*[LOUD] * 8), RATE, style="wobble")


def speech_like(path, *, seconds_on=1, seconds_off=1, rate=48000):
    """A tone, then silence, written by ffmpeg."""
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={seconds_on}:sample_rate={rate},"
            f"apad=pad_dur={seconds_off}",
            "-ac",
            "2",
            str(path),
        ],
        check=True,
    )
    return path


@needs_ffmpeg
def test_bitmap_from_an_mp3(tmp_path):
    path = speech_like(tmp_path / "boo.mp3")
    bitmap = jaw_bitmap_from_file(path)
    # 2 s: 34 windows, so 4 bytes. Open during the tone, shut in the silence
    # (the edges can shift a window with the encoder's padding)
    assert len(bitmap) == 4
    assert bitmap[:2] == b"\xff\xff"
    assert bitmap[3] == 0


def test_cd_command():
    frame = commands.set_jaw_data(0x01020304, bytes([0x19, 0x82]))
    # AA CD, cluster, byte count, bitmap, padded to 8 payload bytes, CRC
    assert frame[:-1] == bytes.fromhex("AACD01020304021982" + "00")
    assert frame[-1:].hex().upper() == commands.crc8(frame[:-1])
    long = commands.set_jaw_data(7, bytes(range(200)))
    assert long[6] == 200 and long[7:-1] == bytes(range(200))
    with pytest.raises(ValueError, match="255"):
        commands.set_jaw_data(7, bytes(256))
    with pytest.raises(ValueError, match="Cluster"):
        commands.set_jaw_data(-1, b"\x00")


# ---- sending it ------------------------------------------------------------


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
def firmware_v66(mock_ble):
    """An Ultra Skelly on v66, which has no jaw data. Ask for it before
    setup_integration."""
    mock_ble.firmware_version = 66
    mock_ble.has_scenes = False
    return mock_ble


async def action(hass: HomeAssistant, service: str, response: bool = False, **data):
    result = await hass.services.async_call(
        DOMAIN, service, data, blocking=True, return_response=response
    )
    await hass.async_block_till_done()
    return result


def mostly_open(bitmap: bytes) -> bool:
    """A held tone: open but for a close every 360 ms or so."""
    return sum(bin(byte).count("1") for byte in bitmap) >= len(bitmap) * 8 * 3 // 4


def cd_writes(device) -> list[bytes]:
    return [w for w in device.writes if w[:2] == b"\xaa\xcd"]


async def test_upload_sends_jaw_data_for_the_new_file(
    hass, setup_integration, device, speech
):
    await action(hass, "send_file", file_path=str(speech), target_filename="boo.mp3")
    new = device.file("boo.mp3")
    assert device.jaw_writes == [(new.cluster, new.jaw)]
    assert mostly_open(new.jaw[:2]) and new.jaw[3] == 0
    # After the upload is confirmed, as the app does
    tags = [w[:2] for w in device.writes]
    assert tags.index(b"\xaa\xcd") > tags.index(b"\xaa\xc3")


async def test_overwrite_sends_jaw_data_for_the_file(
    hass, setup_integration, device, speech
):
    laugh = device.file("laugh.mp3")
    await action(hass, "send_file", file_path=str(speech), target_filename="laugh.mp3")
    assert device.jaw_writes == [(laugh.cluster, laugh.jaw)]
    assert laugh.jaw


async def test_tts_upload_sends_jaw_data(hass, setup_integration, device, tts_entity):
    await action(
        hass, "send_file_from_tts", tts_entity="tts.fake_voice", message="Boo"
    )
    new = device.file("boo.mp3")
    assert [cluster for cluster, _ in device.jaw_writes] == [new.cluster]


async def test_no_jaw_data_on_v66(hass, firmware_v66, setup_integration, speech):
    device = firmware_v66
    await action(hass, "send_file", file_path=str(speech), target_filename="boo.mp3")
    assert device.file("boo.mp3").data
    assert device.jaw_writes == []
    assert cd_writes(device) == []


@pytest.mark.parametrize(("firmware", "sent"), [(14, True), (13, False)])
async def test_12ft_needs_v14(hass, mock_ble, speech, firmware, sent):
    mock_ble.firmware_version = firmware
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={"address": mock_ble.address, CONF_DEVICE_TYPE: DEVICE_TYPE_SKELLY_12FT},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    await action(hass, "send_file", file_path=str(speech), target_filename="boo.mp3")
    assert bool(mock_ble.jaw_writes) is sent


async def test_short_clip_sends_no_jaw_data(hass, setup_integration, device, tmp_path):
    if shutil.which("ffmpeg") is None:
        pytest.skip("needs ffmpeg")
    path = speech_like(tmp_path / "blip.wav", seconds_on=0.2, seconds_off=0.1)
    await action(hass, "send_file", file_path=str(path), target_filename="blip.mp3")
    assert device.file("blip.mp3").data
    assert device.jaw_writes == []


async def test_failed_jaw_data_doesnt_fail_the_upload(
    hass, setup_integration, device, speech, monkeypatch
):
    from custom_components.skelly_ultra import uploads

    def broken(*args):
        raise RuntimeError("no decoder")

    monkeypatch.setattr(uploads, "jaw_bitmap_from_file", broken)
    await action(hass, "send_file", file_path=str(speech), target_filename="boo.mp3")
    assert device.file("boo.mp3").data
    assert device.jaw_writes == []


async def test_upload_refused_while_playing(hass, setup_integration, device, speech):
    """Uploads during playback have left the device's file table wrong."""
    from .conftest import coordinator

    files_before = len(device.files)
    coordinator(hass, setup_integration).mark_playback_active(30)
    with pytest.raises(HomeAssistantError, match="playing a file"):
        await action(
            hass, "send_file", file_path=str(speech), target_filename="boo.mp3"
        )
    assert len(device.files) == files_before
    assert not [w for w in device.writes if w[:2] in (b"\xaa\xc0", b"\xaa\xcd")]
    coordinator(hass, setup_integration).mark_playback_inactive()


async def test_overwrite_refused_while_playing(
    hass, setup_integration, device, speech
):
    from .conftest import coordinator

    laugh = device.file("laugh.mp3")
    data_before = laugh.data
    coordinator(hass, setup_integration).mark_playback_active(30)
    with pytest.raises(HomeAssistantError, match="playing a file"):
        await action(
            hass, "send_file", file_path=str(speech), target_filename="laugh.mp3"
        )
    assert laugh.data == data_before
    assert device.jaw_writes == []
    coordinator(hass, setup_integration).mark_playback_inactive()


async def test_no_jaw_data_if_playback_starts_during_upload(
    hass, setup_integration, device, speech, monkeypatch, caplog
):
    """The file list isn't read during playback, so the cluster may be stale."""
    from .conftest import coordinator

    coord = coordinator(hass, setup_integration)
    mark_loading = coord.mark_file_list_loading

    def start_playing():
        # Called once the transfer is done, before the file list refresh
        coord.mark_playback_active(30)
        mark_loading()

    monkeypatch.setattr(coord, "mark_file_list_loading", start_playing)
    await action(hass, "send_file", file_path=str(speech), target_filename="boo.mp3")
    assert device.file("boo.mp3").data
    assert device.jaw_writes == []
    assert cd_writes(device) == []
    assert "started playing after boo.mp3 was uploaded" in caplog.text
    coord.mark_playback_inactive()


async def test_jaw_data_is_cut_to_fit_one_write(
    hass, setup_integration, device, tmp_path
):
    if shutil.which("ffmpeg") is None:
        pytest.skip("needs ffmpeg")
    # 6 s: 100 windows, 12 bytes; an MTU of 19 fits a CD with 8
    path = speech_like(tmp_path / "long.wav", seconds_on=3, seconds_off=3)
    device.mtu_size = 19
    result = await action(
        hass, "send_jaw_data", response=True, file_path=str(path), filename="hello.mp3"
    )
    assert result["bytes"] == 8
    assert device.oversized_writes == []
    assert len(device.file("hello.mp3").jaw) == 8


# ---- send_jaw_data ---------------------------------------------------------


async def test_send_jaw_data_by_name(hass, setup_integration, device, speech):
    hello = device.file("hello.mp3")
    result = await action(
        hass,
        "send_jaw_data",
        response=True,
        file_path=str(speech),
        filename="hello.mp3",
    )
    assert result == {
        "filename": "hello.mp3",
        "cluster": hello.cluster,
        "bytes": 4,
        "jaw_style": "syllables",
        "jaw_sensitivity": 5,
    }
    assert device.jaw_writes == [(hello.cluster, hello.jaw)]
    assert mostly_open(hello.jaw[:2]) and hello.jaw[3] == 0


async def test_send_jaw_data_refused_if_playback_starts(
    hass, setup_integration, device, speech, monkeypatch
):
    """A file may start playing while the bitmap is built."""
    from custom_components.skelly_ultra import uploads

    from .conftest import coordinator

    coord = coordinator(hass, setup_integration)
    build = uploads.async_build_jaw_bitmap

    async def build_then_play(*args):
        bitmap = await build(*args)
        coord.mark_playback_active(30)
        return bitmap

    monkeypatch.setattr(uploads, "async_build_jaw_bitmap", build_then_play)
    with pytest.raises(HomeAssistantError, match="playing a file"):
        await action(
            hass, "send_jaw_data", file_path=str(speech), filename="hello.mp3"
        )
    assert device.jaw_writes == []
    coord.mark_playback_inactive()


async def test_send_jaw_data_by_index_and_cluster(
    hass, setup_integration, device, speech
):
    laugh = device.file("laugh.mp3")
    await action(
        hass,
        "send_jaw_data",
        file_path=str(speech),
        file_index=laugh.index,
        cluster=laugh.cluster,
    )
    assert [c for c, _ in device.jaw_writes] == [laugh.cluster]
    # Sending again sends it again
    await action(
        hass,
        "send_jaw_data",
        file_path=str(speech),
        file_index=laugh.index,
        cluster=laugh.cluster,
    )
    assert [c for c, _ in device.jaw_writes] == [laugh.cluster] * 2


async def test_send_jaw_data_style(hass, setup_integration, device, speech):
    hello = device.file("hello.mp3")
    await action(
        hass,
        "send_jaw_data",
        file_path=str(speech),
        filename="hello.mp3",
        jaw_style="app",
    )
    assert hello.jaw[:2] == b"\xff\xff" and hello.jaw[3] == 0
    with pytest.raises(vol.Invalid):
        await action(
            hass,
            "send_jaw_data",
            file_path=str(speech),
            filename="hello.mp3",
            jaw_style="wobble",
        )
    assert len(device.jaw_writes) == 1


async def test_send_jaw_data_unknown_file(hass, setup_integration, device, speech):
    with pytest.raises(HomeAssistantError, match="not found"):
        await action(hass, "send_jaw_data", file_path=str(speech), filename="nope.mp3")
    hello = device.file("hello.mp3")
    with pytest.raises(HomeAssistantError, match="not found"):
        await action(
            hass,
            "send_jaw_data",
            file_path=str(speech),
            file_index=hello.index,
            cluster=hello.cluster + 1,
        )
    assert device.jaw_writes == []


async def test_send_jaw_data_needs_name_or_index_and_cluster(
    hass, setup_integration, device, speech
):
    with pytest.raises(HomeAssistantError, match="Must provide either"):
        await action(hass, "send_jaw_data", file_path=str(speech), file_index=1)
    with pytest.raises(HomeAssistantError, match="Cannot specify both"):
        await action(
            hass,
            "send_jaw_data",
            file_path=str(speech),
            filename="hello.mp3",
            file_index=1,
            cluster=1,
        )


async def test_send_jaw_data_refused_on_v66(
    hass, firmware_v66, setup_integration, speech
):
    with pytest.raises(ServiceValidationError, match="firmware v66"):
        await action(
            hass, "send_jaw_data", file_path=str(speech), filename="hello.mp3"
        )
    assert cd_writes(firmware_v66) == []


async def test_send_jaw_data_missing_source(hass, setup_integration, device, tmp_path):
    with pytest.raises(HomeAssistantError, match="not found|Not allowed"):
        await action(
            hass,
            "send_jaw_data",
            file_path=str(tmp_path / "missing.wav"),
            filename="hello.mp3",
        )
    assert device.jaw_writes == []
