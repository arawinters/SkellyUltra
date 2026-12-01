"""Jaw movement data (CD) for uploaded files.

On firmware with jaw data, the phone app sends CD after each upload: a
bitmap with one bit per ~60 ms of the file, 1 where the jaw should open
(PROTOCOL.md section 13). Every style here shares the app's framing:

- The audio is decoded to 16-bit PCM and split into
  n = ceil(duration_ms / 60) windows of floor(samples / n) samples each.
- The bits are packed LSB first, 8 windows per byte, and floor(n / 8)
  bytes are kept (the app drops the last partial byte). CD's byte count
  is one byte, so at most 255 bytes (about 2 min 2 s) are kept.

They differ in which windows are open:

- "app", the app's MP3MouthDetectionUtil: a window is open if its peak
  absolute sample is above the mean of all window peaks. On loud,
  limited audio nearly every speech window peaks near full scale, so the
  jaw opens at the start of a phrase and stays open to its end.
- "syllables": a window is open if its level (RMS) is at least
  JAW_SYLLABLE_DEPTH of the loudest window around it
  (JAW_SYLLABLE_NEIGHBORS on each side) and above JAW_SYLLABLE_FLOOR of
  the loudest window in the clip. The jaw then opens on each syllable and
  closes in the dips between them, however loud the clip is mastered.
  Open windows with no open neighbor are dropped, since the jaw can't
  follow a 60 ms flick. Speech with no dip between words would still
  hold the jaw open, so an open run longer than JAW_SYLLABLE_MAX_OPEN
  windows is closed at its quietest window, until none is that long.
"""

from __future__ import annotations

from array import array
from collections.abc import Sequence
import math
from pathlib import Path
import sys

# Milliseconds of audio per bit
JAW_WINDOW_MS = 60
# CD's byte count is a u8
MAX_JAW_DATA_BYTES = 255

JAW_STYLE_APP = "app"
JAW_STYLE_SYLLABLES = "syllables"
JAW_STYLES = (JAW_STYLE_APP, JAW_STYLE_SYLLABLES)
DEFAULT_JAW_STYLE = JAW_STYLE_SYLLABLES

# "syllables": windows on each side whose loudest sets the local level
JAW_SYLLABLE_NEIGHBORS = 3
# "syllables": open at this share of the local level or more
JAW_SYLLABLE_DEPTH = 0.75
# "syllables": windows quieter than this share of the loudest stay shut
JAW_SYLLABLE_FLOOR = 0.25
# "syllables": the most windows the jaw stays open in a row (360 ms)
JAW_SYLLABLE_MAX_OPEN = 6


def _windows(samples: Sequence[int], sample_rate: int) -> list[Sequence[int]]:
    """Split samples into the app's ~60 ms windows."""
    if sample_rate <= 0:
        raise ValueError(f"Sample rate must be positive, got {sample_rate}")
    total = len(samples)
    duration_ms = total * 1000 // sample_rate
    count = -(-duration_ms // JAW_WINDOW_MS)  # ceil
    if count == 0:
        return []
    size = total // count
    return [samples[i * size : (i + 1) * size] for i in range(count)]


def _app_bits(windows: list[Sequence[int]]) -> list[bool]:
    """Open where a window's peak is above the mean of the window peaks."""
    peaks = [max(max(w), -min(w)) if w else 0 for w in windows]
    mean = sum(peaks) / len(peaks)
    return [peak > mean for peak in peaks]


def _syllable_bits(windows: list[Sequence[int]]) -> list[bool]:
    """Open on syllables: near the local loudest level, above a floor."""
    levels = [math.sqrt(math.sumprod(w, w) / len(w)) if w else 0.0 for w in windows]
    floor = JAW_SYLLABLE_FLOOR * max(levels)
    count = len(levels)
    bits = []
    for i, level in enumerate(levels):
        nearby = levels[
            max(0, i - JAW_SYLLABLE_NEIGHBORS) : i + JAW_SYLLABLE_NEIGHBORS + 1
        ]
        bits.append(level > floor and level >= JAW_SYLLABLE_DEPTH * max(nearby))
    # Drop lone open windows: too short for the jaw to follow
    bits = [
        bit and ((i > 0 and bits[i - 1]) or (i + 1 < count and bits[i + 1]))
        for i, bit in enumerate(bits)
    ]
    _split_long_runs(bits, levels)
    return bits


def _split_long_runs(bits: list[bool], levels: list[float]) -> None:
    """Close open runs longer than JAW_SYLLABLE_MAX_OPEN at their quietest.

    The closed window is at least 2 windows from either end of the run, so
    no lone open window is left behind. Repeats until no run is too long.
    """
    i = 0
    while i < len(bits):
        if not bits[i]:
            i += 1
            continue
        end = i
        while end < len(bits) and bits[end]:
            end += 1
        if end - i > JAW_SYLLABLE_MAX_OPEN:
            quietest = min(range(i + 2, end - 2), key=levels.__getitem__)
            bits[quietest] = False
            continue  # look at the same run again, now split
        i = end


def jaw_bitmap_from_pcm(
    samples: Sequence[int],
    sample_rate: int,
    max_bytes: int = MAX_JAW_DATA_BYTES,
    style: str = JAW_STYLE_APP,
) -> bytes:
    """Return the jaw bitmap for mono 16-bit PCM samples.

    `style` is one of JAW_STYLES (see the module docstring). `max_bytes`
    caps the result (at most MAX_JAW_DATA_BYTES); the windows past it are
    dropped, but still count towards the averages, as in the app.
    """
    if style not in JAW_STYLES:
        raise ValueError(f"Unknown jaw style {style!r}, expected one of {JAW_STYLES}")
    windows = _windows(samples, sample_rate)
    if not windows:
        return b""
    bits = _app_bits(windows) if style == JAW_STYLE_APP else _syllable_bits(windows)

    byte_count = min(len(bits) // 8, max_bytes, MAX_JAW_DATA_BYTES)
    bitmap = bytearray(byte_count)
    for i in range(byte_count * 8):
        if bits[i]:
            bitmap[i // 8] |= 1 << (i % 8)
    return bytes(bitmap)


def decode_pcm(path: str | Path) -> tuple[array, int]:
    """Decode an audio file to mono 16-bit samples; return (samples, rate).

    Blocking (runs ffmpeg through pydub).
    """
    # pydub is slow to import and needs ffmpeg only at call time
    from pydub import AudioSegment  # noqa: PLC0415

    audio = AudioSegment.from_file(str(path))
    audio = audio.set_channels(1).set_sample_width(2)
    samples = array("h")
    samples.frombytes(audio.raw_data)
    if sys.byteorder == "big":
        samples.byteswap()  # raw_data is little-endian PCM
    return samples, audio.frame_rate


def jaw_bitmap_from_file(
    path: str | Path,
    max_bytes: int = MAX_JAW_DATA_BYTES,
    style: str = JAW_STYLE_APP,
) -> bytes:
    """Return the jaw bitmap for an audio file (blocking, needs ffmpeg).

    Pass the file exactly as it is uploaded (the converted MP3), since
    that is what the device plays.
    """
    samples, rate = decode_pcm(path)
    return jaw_bitmap_from_pcm(samples, rate, max_bytes, style)
