"""Jaw movement data (CD) for uploaded files.

On firmware with jaw data, the phone app sends CD after each upload: a
bitmap with one bit per ~60 ms of the file, 1 where the jaw should open.
This builds it the way the app's MP3MouthDetectionUtil does (PROTOCOL.md
section 13):

1. Decode the MP3 to 16-bit PCM.
2. Split it into n = ceil(duration_ms / 60) windows of floor(samples / n)
   samples each.
3. Take each window's peak absolute sample.
4. A window's bit is 1 if its peak is above the mean of all window peaks.
5. Pack the bits LSB first, 8 windows per byte, and keep floor(n / 8)
   bytes (the app drops the last partial byte). CD's byte count is one
   byte, so at most 255 bytes (about 2 min 2 s) are kept.
"""

from __future__ import annotations

from array import array
from collections.abc import Sequence
from pathlib import Path
import sys

# Milliseconds of audio per bit
JAW_WINDOW_MS = 60
# CD's byte count is a u8
MAX_JAW_DATA_BYTES = 255


def jaw_bitmap_from_pcm(
    samples: Sequence[int],
    sample_rate: int,
    max_bytes: int = MAX_JAW_DATA_BYTES,
) -> bytes:
    """Return the jaw bitmap for mono 16-bit PCM samples.

    `max_bytes` caps the result (at most MAX_JAW_DATA_BYTES); the windows
    past it are dropped, but still count towards the mean, as in the app.
    """
    if sample_rate <= 0:
        raise ValueError(f"Sample rate must be positive, got {sample_rate}")
    total = len(samples)
    duration_ms = total * 1000 // sample_rate
    windows = -(-duration_ms // JAW_WINDOW_MS)  # ceil
    if windows == 0:
        return b""
    size = total // windows

    peaks = []
    for i in range(windows):
        window = samples[i * size : (i + 1) * size]
        if not window:
            peaks.append(0)
            continue
        peaks.append(max(max(window), -min(window)))
    mean = sum(peaks) / windows

    byte_count = min(windows // 8, max_bytes, MAX_JAW_DATA_BYTES)
    bitmap = bytearray(byte_count)
    for i in range(byte_count * 8):
        if peaks[i] > mean:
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
    path: str | Path, max_bytes: int = MAX_JAW_DATA_BYTES
) -> bytes:
    """Return the jaw bitmap for an audio file (blocking, needs ffmpeg).

    Pass the file exactly as it is uploaded (the converted MP3), since
    that is what the device plays.
    """
    samples, rate = decode_pcm(path)
    return jaw_bitmap_from_pcm(samples, rate, max_bytes)
