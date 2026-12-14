"""Shared audio upload path for Skelly Ultra file actions.

Uploading a file to the device has two halves:

1. Resolving the caller's input into a local audio file
   (async_resolve_audio_source).
2. Converting that file to the device's format and transferring it, with
   progress reporting and settings restore on overwrite (async_upload_audio).

The send_file action chains the two. Other callers that already have a local
file (for example, generated TTS audio) only need async_upload_audio.
"""

from __future__ import annotations

import asyncio
import logging
import os
import tempfile
from pathlib import Path
from typing import Any

import aiohttp

from homeassistant.components import media_source, tts
from homeassistant.components.media_player.browse_media import (
    async_process_play_media_url,
)
from homeassistant.components.media_source.const import (
    URI_SCHEME as MEDIA_SOURCE_URI_SCHEME,
    URI_SCHEME_REGEX as MEDIA_SOURCE_URI_SCHEME_REGEX,
)
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.util import raise_if_invalid_path, slugify

from .const import (
    CAPABILITY_JAW_DATA,
    DOMAIN,
    SHOW_MODE_MESSAGE,
    UPLOAD_FOLDER,
    max_play_order,
)
from .data import get_skelly_data, skelly_data
from .file_order import (
    async_write_file_order,
    enabled_files,
    find_files_again,
)
from .file_settings import (
    async_load_file_list_for_change,
    async_restore_file_settings,
    check_file_selector,
    file_lighting_state,
    find_file,
)
from .helpers import get_device_profile
from .skelly_ultra_pkg.audio_processor import AudioProcessor
from .skelly_ultra_pkg.constants import MAX_FILENAME_LENGTH
from .skelly_ultra_pkg.file_transfer import (
    FileTransferCancelled,
    FileTransferError,
    FileTransferManager,
)
from .skelly_ultra_pkg.jaw import (
    DEFAULT_JAW_SENSITIVITY,
    DEFAULT_JAW_STYLE,
    MAX_JAW_DATA_BYTES,
    jaw_bitmap_from_file,
)

_LOGGER = logging.getLogger(__name__)

# hass.data key for the active FileTransferManager of each entry, so that
# cancel_file_transfer can find it.
FILE_TRANSFERS_KEY = f"{DOMAIN}_file_transfers"

# Filename stem used when a TTS message has nothing to build a name from
DEFAULT_TTS_FILENAME_STEM = "tts"

# Bytes of a CD frame around the bitmap: AA CD, cluster u32, count u8, CRC
_JAW_FRAME_OVERHEAD = 8
# A write may be at most MTU - 3 bytes (the ATT header)
_ATT_HEADER = 3


def normalize_target_filename(target_filename: str) -> str:
    """Return the filename that will be stored on the device, or raise.

    AudioProcessor always converts the uploaded audio to MP3 (the device
    only plays MP3), so the name is normalized to `<stem>.mp3` regardless of
    what extension, if any, the caller provided. The length check runs on the
    normalized name, since that is what is actually sent to the device.

    Safe to call more than once on the same name.
    """
    target_filename = f"{Path(target_filename).stem}.mp3"

    # The device accepts an upload with a filename longer than this, acking
    # transfer/confirm with failed=0, but then silently never lists the file
    # afterward. Reject up front instead of failing silently.
    if len(target_filename) > MAX_FILENAME_LENGTH:
        raise HomeAssistantError(
            f'Target filename "{target_filename}" is {len(target_filename)} '
            f"characters, which exceeds the device's {MAX_FILENAME_LENGTH}-character "
            "limit. Shorten it and try again."
        )

    return target_filename


def _get_transfer_sensor(hass: HomeAssistant, entry_id: str) -> Any | None:
    """Return the transfer progress sensor for an entry, if it exists."""
    data = get_skelly_data(hass, entry_id)
    return data.transfer_sensor if data is not None else None


class DevicePlayingError(HomeAssistantError):
    """Something was refused because the device is playing a file."""


def check_not_playing(coordinator: Any, what: str) -> None:
    """Refuse `what` (e.g. "take boo.mp3") while the device plays a file.

    Querying or writing to the device mid-playback can stop the file, and
    uploads made then have left the device's file table wrong (a file
    count it couldn't list, junk in the play order). The file list can't
    be read then either, so jaw data could go to a stale cluster.
    """
    if coordinator.playback_active:
        raise DevicePlayingError(
            f"The device is playing a file, so it can't {what} now. "
            "Try again once playback has stopped."
        )


def transfer_failed(
    hass: HomeAssistant,
    entry_id: str,
    exc: Exception,
    own_transfer: FileTransferManager | None = None,
) -> HomeAssistantError:
    """Report an unexpected upload failure and return the error to raise.

    Call this from inside an `except` block (it logs the active traceback),
    then `raise transfer_failed(...) from exc`. Shows the error on the
    entry's transfer progress sensor, unless another upload is transferring
    (one other than `own_transfer`, the failing upload's own manager), so
    a failure before the transfer doesn't overwrite that upload's progress.
    """
    _LOGGER.exception("Unexpected error during file transfer")
    transfer_sensor = _get_transfer_sensor(hass, entry_id)
    active = hass.data.get(FILE_TRANSFERS_KEY, {}).get(entry_id)
    if transfer_sensor and (active is None or active is own_transfer):
        transfer_sensor.set_error(str(exc))
    return HomeAssistantError(f"File transfer failed: {exc}")


def remove_temp_files(temp_files: list[Path]) -> None:
    """Delete temp files, ignoring any that are already gone."""
    for temp_file in temp_files:
        try:
            temp_file.unlink(missing_ok=True)
        except OSError:
            _LOGGER.debug("Failed to cleanup temp file: %s", temp_file)


async def _async_download_to_temp_file(
    hass: HomeAssistant, url: str, temp_files: list[Path]
) -> Path:
    """Download a URL to a new temp file and return its path."""
    session = async_get_clientsession(hass)

    temp_fd, temp_name = tempfile.mkstemp()
    os.close(temp_fd)
    temp_path = Path(temp_name)
    temp_files.append(temp_path)

    try:
        async with session.get(url) as resp:
            if resp.status != 200:
                raise HomeAssistantError(f"Failed to download file: HTTP {resp.status}")
            data = await resp.read()
    except (aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(
            f"Failed to download file: {type(err).__name__} {err}".rstrip()
        ) from err

    # Use executor for file write to avoid blocking
    await hass.async_add_executor_job(temp_path.write_bytes, data)

    return temp_path


async def async_tts_to_temp_file(
    hass: HomeAssistant, media_id: str, engine: str, prefix: str = "skelly_tts_"
) -> Path:
    """Generate the audio for a TTS media source ID into a new temp file.

    The audio is fetched straight from the TTS manager, not over HTTP, so
    this works without a configured HA URL. The caller deletes the file. If
    the caller is cancelled while the file is written, it is deleted once
    it has been.
    """
    try:
        extension, data = await tts.async_get_media_source_audio(hass, media_id)
    except Exception as err:
        raise HomeAssistantError(f"Text-to-speech with {engine} failed: {err}") from err

    def write() -> Path:
        temp_fd, temp_name = tempfile.mkstemp(prefix=prefix, suffix=f".{extension}")
        try:
            with os.fdopen(temp_fd, "wb") as file:
                file.write(data)
        except BaseException:
            remove_temp_files([Path(temp_name)])
            raise
        return Path(temp_name)

    future = hass.async_add_executor_job(write)
    try:
        return await asyncio.shield(future)
    except asyncio.CancelledError:

        @callback
        def remove(done: asyncio.Future[Path]) -> None:
            if not done.cancelled() and done.exception() is None:
                hass.async_add_executor_job(remove_temp_files, [done.result()])

        future.add_done_callback(remove)
        raise


async def _async_tts_media_to_temp_file(
    hass: HomeAssistant, media_id: str, temp_files: list[Path], engine: str
) -> Path:
    """Like async_tts_to_temp_file, adding the file to temp_files."""
    temp_path = await async_tts_to_temp_file(hass, media_id, engine)
    temp_files.append(temp_path)
    return temp_path


async def _async_resolve_media_source_id(
    hass: HomeAssistant, source: str, temp_files: list[Path]
) -> Path:
    """Resolve a media-source:// ID to a local file.

    Local media (including files uploaded through the HA media browser)
    resolves to a filesystem path, which is used directly. Text-to-speech
    IDs are generated into a temp file. Any other media source resolves to
    a URL, which is signed and downloaded to a temp file.
    """
    match = MEDIA_SOURCE_URI_SCHEME_REGEX.match(source)
    if match and match["domain"] == "tts":
        engine = (match["identifier"] or "").partition("?")[0] or "text-to-speech"
        return await _async_tts_media_to_temp_file(hass, source, temp_files, engine)

    try:
        media = await media_source.async_resolve_media(hass, source, None)
    except media_source.MediaSourceError as err:
        raise HomeAssistantError(f"Could not resolve {source}: {err}") from err
    except AssertionError as err:
        # local_source asserts that it can guess a MIME type from the file
        # extension, so an unknown extension or a folder ends up here.
        raise HomeAssistantError(
            f"Could not resolve {source}: not a file, or unsupported file type"
        ) from err
    except (AttributeError, KeyError, ValueError) as err:
        # Malformed IDs such as "media-source://media_source" fail inside
        # media_source with raw exceptions.
        raise HomeAssistantError(f"Could not resolve {source}") from err

    # Only audio (or video, for its audio track) can be converted. This also
    # keeps out camera streams and other endless or non-audio sources.
    if not media.mime_type.startswith(("audio/", "video/")):
        raise HomeAssistantError(
            f"{source} is not audio (media type {media.mime_type})"
        )

    if media.path is not None:
        local_file = Path(media.path)
        if not await hass.async_add_executor_job(local_file.is_file):
            raise HomeAssistantError(f"Media file not found: {source}")
        return local_file

    # Sign the URL if it points at this HA instance, so it can be fetched
    # without an auth header, and make a relative URL absolute. This is the
    # same processing HA applies before handing media to a media player.
    url = async_process_play_media_url(hass, media.url)

    _LOGGER.debug("Downloading media source %s", source)
    return await _async_download_to_temp_file(hass, url, temp_files)


def _resolve_media_url_path(hass: HomeAssistant, source: str) -> Path:
    """Map a /media/<dir_id>/<path> URL to a filesystem path.

    HA serves local media at /media/<dir_id>/<path>, which corresponds to
    hass.config.media_dirs[dir_id]/<path>.
    """
    dir_id, _, location = source[7:].partition("/")  # Remove '/media/'
    if (base := hass.config.media_dirs.get(dir_id)) is None:
        media_dirs = ", ".join(hass.config.media_dirs) or "none"
        raise HomeAssistantError(
            f'Unknown media directory "{dir_id}" in {source}. Paths starting '
            "with /media/ must be /media/<media_dir>/<path>, for example "
            f"/media/local/sounds/boo.mp3 (configured media dirs: {media_dirs})."
        )

    # Same checks as HA's local media source: no "..", "~" or absolute paths.
    # Symlinks inside the media dir are allowed, as they are in HA.
    try:
        raise_if_invalid_path(location)
    except ValueError as err:
        raise HomeAssistantError(f"Invalid media path: {source}") from err
    if Path(location).is_absolute():
        raise HomeAssistantError(f"Invalid media path: {source}")
    local_file = Path(base, location)

    if not local_file.is_file():
        raise HomeAssistantError(f"Media file not found: {source}")
    return local_file


async def async_resolve_audio_source(
    hass: HomeAssistant, source: str, temp_files: list[Path]
) -> Path:
    """Resolve an audio source to a local file and return its path.

    The source can be:
    - Local file path
    - HTTP/HTTPS URL (downloaded to a temp file)
    - Home Assistant media URL (/media/<dir_id>/...)
    - Media source ID (media-source://...), including text-to-speech IDs

    Any temp file created here is appended to `temp_files`. The caller owns
    that list and must pass it to remove_temp_files once the upload is done,
    whether it succeeded or not.
    """
    _LOGGER.info("Processing file for upload: %s", source)

    if source.startswith(MEDIA_SOURCE_URI_SCHEME):
        return await _async_resolve_media_source_id(hass, source, temp_files)

    if source.startswith(("http://", "https://")):
        # Download from URL
        _LOGGER.debug("Downloading file from URL: %s", source)
        return await _async_download_to_temp_file(hass, source, temp_files)

    if source.startswith("/media/"):
        # HA media file - convert to filesystem path. This touches the
        # filesystem, so run it in the executor.
        return await hass.async_add_executor_job(_resolve_media_url_path, hass, source)

    return await async_resolve_local_file(hass, source)


def _resolve_local_file(hass: HomeAssistant, source: str) -> Path:
    """Return source as a Path if HA may read it (see async_resolve_local_file)."""
    if not hass.config.is_allowed_path(source):
        raise ServiceValidationError(
            f"Not allowed to read {source}: add its folder to "
            "allowlist_external_dirs in configuration.yaml, or use a "
            "media-source://media_source/local/... ID"
        )
    # Resolved, so a symlink swapped after the check can't lead elsewhere
    local_file = Path(source).resolve()
    if not local_file.is_file():
        raise HomeAssistantError(f"File not found: {source}")
    return local_file


async def async_resolve_local_file(hass: HomeAssistant, source: str) -> Path:
    """Return a local file path, if it is in a folder HA may read.

    Like HA's own integrations, only folders in allowlist_external_dirs
    (which include the media folders) may be read, since any user who can
    call an action could otherwise read any file HA can. Raises
    HomeAssistantError if the path isn't allowed or isn't a file.
    """
    # Both checks touch the filesystem
    return await hass.async_add_executor_job(_resolve_local_file, hass, source)


async def async_upload_audio(
    hass: HomeAssistant,
    adapter: Any,
    entry_id: str,
    local_file: Path,
    target_filename: str,
    *,
    jaw_style: str | None = None,
    jaw_sensitivity: int | None = None,
) -> str:
    """Convert a local audio file and upload it to the device.

    On firmware with jaw data, jaw data built with `jaw_style` and
    `jaw_sensitivity` (the defaults if None) is sent after the upload.

    Normalizes and validates `target_filename`, converts `local_file` to the
    device's 44.1 kHz mono MP3 format (honoring the bitrate override), and
    transfers it while updating the transfer progress sensor. If a file with
    the same name already exists on the device, its movement/eye/light
    settings are restored after the overwrite. Refreshes the file list on
    success.

    `local_file` itself is never deleted; temp files created during
    conversion are. Returns the filename stored on the device.

    Refused while the device plays a file (see check_not_playing).
    """
    target_filename = normalize_target_filename(target_filename)
    check_not_playing(
        skelly_data(hass, entry_id).coordinator, f"take {target_filename}"
    )

    # Get the transfer progress sensor for this entry
    transfer_sensor = _get_transfer_sensor(hass, entry_id)

    # Create file transfer manager. It is registered for cancellation only
    # once this upload holds the action lock (see below), so a second upload
    # waiting for the lock can't take the place of the one transferring.
    transfer_manager = FileTransferManager()
    transfers: dict[str, FileTransferManager] = hass.data.setdefault(
        FILE_TRANSFERS_KEY, {}
    )

    temp_files: list[Path] = []
    file_list_refreshed = False

    # Define progress callback for sensor updates
    def progress_callback(sent_chunks: int, total_chunks: int) -> None:
        """Update progress sensor."""
        if transfer_sensor:
            transfer_sensor.update_progress(sent_chunks, total_chunks, target_filename)

    try:
        # Get coordinator early to check for bitrate override
        coordinator = skelly_data(hass, entry_id).coordinator

        # If this upload overwrites an existing file, the device resets that
        # file's movement/eye/light settings to default. Capture them now so
        # they can be restored right after the new upload lands.
        existing_file = next(
            (f for f in coordinator.file_list if f.name == target_filename), None
        )
        config_entry = hass.config_entries.async_get_entry(entry_id)
        profile = get_device_profile(config_entry) if config_entry else None

        processed_file = await async_convert_audio(
            hass, coordinator, local_file, temp_files
        )

        # Read file data using executor to avoid blocking
        file_data = await hass.async_add_executor_job(processed_file.read_bytes)

        # Jaw data is built from the converted MP3, since that is what the
        # device plays (PROTOCOL.md section 13)
        jaw = (
            jaw_style or DEFAULT_JAW_STYLE,
            jaw_sensitivity or DEFAULT_JAW_SENSITIVITY,
        )
        jaw_bitmap = await _async_jaw_bitmap_for_upload(
            hass, coordinator, processed_file, target_filename, *jaw
        )

        # Acquire lock to prevent concurrent coordinator updates during file transfer
        _LOGGER.debug("Acquiring lock for file transfer")
        async with coordinator.action_lock:
            # A file may have started playing during the conversion, or
            # while this upload waited for the lock
            check_not_playing(coordinator, f"take {target_filename}")
            await _async_check_not_in_show_mode(adapter, coordinator)

            # Store in hass.data for potential cancellation
            transfers[entry_id] = transfer_manager
            if transfer_sensor:
                transfer_sensor.set_started(target_filename)

            # Upload to device
            _LOGGER.info(
                "Uploading file to entry %s as %s",
                entry_id,
                target_filename,
            )

            # Chunk size and chunk delay overrides, if they're on
            override_chunk_size = None
            override_chunk_delay = None
            overrides = coordinator.data or {}
            if overrides.get("override_chunk_size", False):
                override_chunk_size = overrides.get(
                    "chunk_size_override", FileTransferManager.DEFAULT_CHUNK_SIZE
                )
                _LOGGER.debug(
                    "Using chunk size override: %d bytes", override_chunk_size
                )
            if overrides.get("override_chunk_delay", False):
                override_chunk_delay = overrides.get(
                    "chunk_delay_override", FileTransferManager.DEFAULT_CHUNK_DELAY_MS
                )
                _LOGGER.debug("Using chunk delay override: %d ms", override_chunk_delay)

            # A new file makes the device rewrite its play order, and it
            # gets that wrong (it drops one entry and lists another twice).
            # Read the order now so it can be put right afterwards.
            previous_order: list[int] | None = None
            if existing_file is None:
                try:
                    previous_order = await coordinator.async_refresh_file_order()
                except Exception as err:  # noqa: BLE001
                    _LOGGER.warning(
                        "Couldn't read the play order before uploading %s, so "
                        "it can't be put right afterwards: %r",
                        target_filename,
                        err,
                    )
                if previous_order is not None and not coordinator.file_order_complete:
                    # Writing [new] + the part HA knows would disable the rest
                    _LOGGER.warning(
                        "Only the start of the play order is known, so it "
                        "won't be put right after uploading %s; set the play "
                        "order in HA afterwards",
                        target_filename,
                    )
                    previous_order = None

            # The upload can renumber the files already there (a new file
            # that lands in space freed by a delete takes a lower serial),
            # so remember which files the order enables, not just their
            # serials. A device with no files may not answer D0 at all, so
            # the list is only read when the order enables something.
            enabled_before: list[Any] = []
            if previous_order:
                await coordinator.async_refresh_file_list(lock_held=True)
                enabled_before = enabled_files(coordinator.file_list, previous_order)
                if any(f.name == target_filename for f in coordinator.file_list):
                    # An overwrite the cached file list didn't know about:
                    # the device leaves the order alone
                    previous_order = None
                elif not coordinator.file_list:
                    _LOGGER.warning(
                        "Couldn't read the file list before uploading %s, so "
                        "the play order can't be put right afterwards",
                        target_filename,
                    )
                    previous_order = None

            # A new file makes the device add an entry to its play order
            # itself, so a full order would grow past what the device takes.
            # Shorten it first: its last file is disabled.
            limit = max_play_order(coordinator.profile)
            if previous_order is not None and len(previous_order) >= limit:
                enabled_before = enabled_before[: limit - 1]
                dropped = [
                    f.name
                    for f in enabled_files(coordinator.file_list, previous_order)
                    if f not in enabled_before
                ]
                _LOGGER.warning(
                    "The play order is full (%d entries, the most this device "
                    "takes), so %s is disabled to make room for %s",
                    len(previous_order),
                    ", ".join(dropped) or "its last entry",
                    target_filename,
                )
                if enabled_before:
                    previous_order = await async_write_file_order(
                        adapter, coordinator, enabled_before
                    )
                else:
                    previous_order = None

            await transfer_manager.send_file(
                adapter.client,
                file_data,
                target_filename,
                progress_callback,
                override_chunk_size,
                override_chunk_delay,
            )

            # If this was an overwrite, restore the previous movement/eye/light
            # settings right away, using the pre-upload cluster - the device
            # resets them to default on upload, and delaying this (e.g. until
            # after a file-list refresh) risks the writes getting dropped.
            if existing_file and profile:
                try:
                    await async_restore_file_settings(
                        adapter.client,
                        profile,
                        existing_file.cluster,
                        target_filename,
                        existing_file,
                        file_lighting_state(coordinator, profile, existing_file),
                    )
                    _LOGGER.info(
                        "Restored previous settings for overwritten file %s",
                        target_filename,
                    )
                except Exception:
                    _LOGGER.exception(
                        "Failed to restore settings after overwriting %s",
                        target_filename,
                    )

            _LOGGER.info(
                "Successfully sent file %s to entry %s",
                target_filename,
                entry_id,
            )

            # The file list is refreshed below; mark it first, so that UIs
            # don't show the old list as current once the transfer is done
            coordinator.mark_file_list_loading()

            # Update sensor to show completion
            if transfer_sensor:
                transfer_sensor.set_complete()

            if previous_order is not None:
                # Reads the file list, so the refresh below isn't needed
                file_list_refreshed = await _async_put_new_file_first(
                    adapter, coordinator, target_filename, previous_order, enabled_before
                )

    except DevicePlayingError:
        raise
    except FileTransferCancelled:
        _LOGGER.warning("File transfer was cancelled: %s", target_filename)
        if transfer_sensor:
            transfer_sensor.set_cancelled()
        raise HomeAssistantError("File transfer was cancelled") from None
    except FileTransferError as exc:
        _LOGGER.error("File transfer failed: %s", exc)
        if transfer_sensor:
            transfer_sensor.set_error(str(exc))
        raise HomeAssistantError(f"File transfer failed: {exc}") from exc
    except Exception as exc:
        raise transfer_failed(hass, entry_id, exc, transfer_manager) from exc
    finally:
        remove_temp_files(temp_files)

        # Remove from tracking, unless another upload has taken over
        if transfers.get(entry_id) is transfer_manager:
            del transfers[entry_id]

    if not file_list_refreshed:
        _LOGGER.debug("Refreshing file list after successful upload")
        await coordinator.async_refresh_file_list()

    jaw_clips = skelly_data(hass, entry_id).jaw
    if jaw_bitmap is not None:
        await _async_send_upload_jaw_data(
            adapter,
            coordinator,
            jaw_clips,
            target_filename,
            existing_file.cluster if existing_file else None,
            jaw_bitmap,
            jaw,
        )
    if jaw_clips is not None:
        # A UI may have saved a copy of this file in the upload folder
        await jaw_clips.async_refresh_copies()

    return target_filename


async def async_convert_audio(
    hass: HomeAssistant, coordinator: Any, local_file: Path, temp_files: list[Path]
) -> Path:
    """Convert a local audio file to the device's MP3 format; return its path.

    Honors the bitrate override. A temp file created for the result is
    appended to `temp_files`.
    """
    bitrate = None
    if coordinator.data and coordinator.data.get("override_bitrate", False):
        bitrate = coordinator.data.get("bitrate_override")
        _LOGGER.debug("Using bitrate override: %s", bitrate)

    # Process audio to the device format (44.1 kHz mono MP3) in the executor
    _LOGGER.debug("Processing audio file: %s", local_file)
    processed_file = Path(
        await hass.async_add_executor_job(
            AudioProcessor.process_file, local_file, None, bitrate
        )
    )
    if processed_file != Path(local_file):
        temp_files.append(processed_file)
    return processed_file


def jaw_data_supported(coordinator: Any) -> bool:
    """Return whether the device's firmware takes jaw data (CD)."""
    return coordinator.has_capability(CAPABILITY_JAW_DATA)


async def async_build_jaw_bitmap(
    hass: HomeAssistant,
    mp3_file: Path,
    style: str = DEFAULT_JAW_STYLE,
    sensitivity: int = DEFAULT_JAW_SENSITIVITY,
) -> bytes:
    """Build the jaw bitmap for a converted MP3 (see skelly_ultra_pkg.jaw)."""
    return await hass.async_add_executor_job(
        jaw_bitmap_from_file, mp3_file, MAX_JAW_DATA_BYTES, style, sensitivity
    )


async def async_send_jaw_data(adapter: Any, cluster: int, bitmap: bytes) -> int:
    """Send a file's jaw data (CD); return the number of bitmap bytes sent.

    The device sends no reply. A CD frame must fit in one write, so with a
    small MTU the end of a long bitmap is dropped (the jaw then follows the
    audio there). The caller must hold coordinator.action_lock.
    """
    max_bytes = MAX_JAW_DATA_BYTES
    mtu = await adapter.client.get_mtu_size()
    if mtu and mtu > 0:
        max_bytes = max(0, min(max_bytes, mtu - _ATT_HEADER - _JAW_FRAME_OVERHEAD))
    if len(bitmap) > max_bytes:
        _LOGGER.warning(
            "Jaw data is %d bytes, but MTU %s fits only %d in one write; "
            "the last %.1f s of the file get none",
            len(bitmap),
            mtu,
            max_bytes,
            (len(bitmap) - max_bytes) * 8 * 0.06,
        )
        bitmap = bitmap[:max_bytes]
    await adapter.client.set_jaw_data(cluster, bitmap)
    return len(bitmap)


async def _async_jaw_bitmap_for_upload(
    hass: HomeAssistant,
    coordinator: Any,
    mp3_file: Path,
    filename: str,
    style: str,
    sensitivity: int,
) -> bytes | None:
    """Return the jaw bitmap to send after uploading a file, or None.

    None when the firmware doesn't take jaw data, the clip is too short to
    have any (under 480 ms), or the audio couldn't be decoded; the upload
    goes ahead without it.
    """
    if not jaw_data_supported(coordinator):
        return None
    try:
        bitmap = await async_build_jaw_bitmap(hass, mp3_file, style, sensitivity)
    except Exception:
        _LOGGER.exception(
            "Couldn't build jaw data for %s; uploading it without", filename
        )
        return None
    if not bitmap:
        _LOGGER.debug("%s is too short for jaw data", filename)
        return None
    return bitmap


async def _async_send_upload_jaw_data(
    adapter: Any,
    coordinator: Any,
    jaw_clips: Any,
    filename: str,
    known_cluster: int | None,
    bitmap: bytes,
    jaw: tuple[str, int],
) -> None:
    """Send jaw data for a file just uploaded, like the phone app does.

    The file's cluster comes from the refreshed file list, or for an
    overwrite from the list before the upload. The jaw settings `jaw` are
    remembered for the file. Errors are logged, not raised, since the
    upload itself succeeded. Skipped if a file started playing after the
    upload: the file list isn't refreshed then, so the cluster may be
    stale.
    """
    if coordinator.playback_active:
        _LOGGER.warning(
            "A file started playing after %s was uploaded, so no jaw data "
            "was sent; send it later with skelly_ultra.send_jaw_data",
            filename,
        )
        return
    new_file = next((f for f in coordinator.file_list if f.name == filename), None)
    cluster = new_file.cluster if new_file is not None else known_cluster
    if cluster is None:
        _LOGGER.warning(
            "Uploaded file %s isn't in the device's file list, so no jaw data "
            "was sent; send it later with skelly_ultra.send_jaw_data",
            filename,
        )
        return
    try:
        async with coordinator.action_lock:
            sent = await async_send_jaw_data(adapter, cluster, bitmap)
    except Exception:
        _LOGGER.exception("Failed to send jaw data for %s", filename)
        return
    _LOGGER.info(
        "Sent jaw data for %s (cluster %d, %d bytes, %s %d)",
        filename,
        cluster,
        sent,
        *jaw,
    )
    if jaw_clips is not None:
        await jaw_clips.async_set(cluster, filename, *jaw)


async def async_resend_jaw_data(
    hass: HomeAssistant, adapter: Any, entry_id: str, data: dict[str, Any]
) -> dict[str, Any]:
    """Build jaw data and send it for a file on the device.

    `data` has the file, by `filename` or by `file_index` and `cluster`;
    optionally `file_path`, the audio to build it from (any source
    send_file takes), and `jaw_style` and `jaw_sensitivity` (the defaults
    if left out). Without `file_path` the file's saved copy in the upload
    folder is used. The audio is converted as an upload would convert it,
    so the bitmap matches what the device plays if the source is the clip
    that was uploaded. The settings are remembered for the file. Returns
    the file's name, cluster, the number of bitmap bytes sent, and the
    style and sensitivity used.
    """
    skelly = skelly_data(hass, entry_id)
    coordinator = skelly.coordinator
    filename = data.get("filename")
    file_index = data.get("file_index")
    cluster = data.get("cluster")
    check_file_selector(filename, file_index, cluster)
    style = data.get("jaw_style") or DEFAULT_JAW_STYLE
    sensitivity = data.get("jaw_sensitivity") or DEFAULT_JAW_SENSITIVITY

    if not jaw_data_supported(coordinator):
        firmware = coordinator.firmware_version
        raise ServiceValidationError(
            "This device's firmware doesn't take jaw data"
            + (f" (firmware v{firmware})" if firmware is not None else "")
        )

    async with coordinator.action_lock:
        file_list = await async_load_file_list_for_change(adapter, coordinator)
        file_info = find_file(file_list, filename, file_index, cluster)

    temp_files: list[Path] = []
    try:
        if data.get("file_path"):
            local_file = await async_resolve_audio_source(
                hass, data["file_path"], temp_files
            )
        else:
            if skelly.jaw is not None:
                await skelly.jaw.async_refresh_copies()
            local_file = skelly.jaw.copy_of(file_info.name) if skelly.jaw else None
            if local_file is None:
                raise HomeAssistantError(
                    f"There's no saved copy of {file_info.name} in My media/"
                    f"{UPLOAD_FOLDER} to build jaw data from; give file_path, "
                    "or upload the file again"
                )
        processed_file = await async_convert_audio(
            hass, coordinator, local_file, temp_files
        )
        bitmap = await async_build_jaw_bitmap(
            hass, processed_file, style, sensitivity
        )
    finally:
        remove_temp_files(temp_files)
    if not bitmap:
        raise HomeAssistantError(
            "The audio is too short for jaw data (it needs at least 480 ms)"
        )

    async with coordinator.action_lock:
        # A file may have started playing while the bitmap was built
        check_not_playing(coordinator, f"take jaw data for {file_info.name}")
        sent = await async_send_jaw_data(adapter, file_info.cluster, bitmap)
    _LOGGER.info(
        "Sent jaw data for %s (cluster %d, %d bytes, %s %d)",
        file_info.name,
        file_info.cluster,
        sent,
        style,
        sensitivity,
    )
    if skelly.jaw is not None:
        await skelly.jaw.async_set(file_info.cluster, file_info.name, style, sensitivity)
    return {
        "filename": file_info.name,
        "cluster": file_info.cluster,
        "bytes": sent,
        "jaw_style": style,
        "jaw_sensitivity": sensitivity,
    }


async def _async_check_not_in_show_mode(adapter: Any, coordinator: Any) -> None:
    """Refuse an upload while the device is in show (demo) mode.

    The device ignores the upload then (no reply to C0), and a format turns
    show mode on. It is read fresh, since the user may have just left it.
    If it can't be read, the upload goes ahead.
    """
    try:
        params = await adapter.client.get_device_params(timeout=5.0)
    except Exception as err:  # noqa: BLE001 - don't block uploads on it
        _LOGGER.debug("Couldn't read show mode before the upload: %r", err)
        return
    coordinator.note_show_mode(params.show_mode)
    if params.show_mode == 1:
        raise HomeAssistantError(SHOW_MODE_MESSAGE)


async def _async_put_new_file_first(
    adapter: Any,
    coordinator: Any,
    filename: str,
    previous_order: list[int],
    enabled_before: list[Any],
) -> bool:
    """Make a newly uploaded file first in the play order.

    The other files keep the order and enabled state they had before the
    upload: `enabled_before` are the files `previous_order` enabled. They
    are found again by cluster and name, since the upload can renumber
    them (a new file in space freed by a delete takes a lower serial, and
    the files after it move up). The caller must hold coordinator.action_lock.
    Errors are logged, not raised, since the upload itself succeeded.
    Returns True if the file list was read from the device.
    """
    try:
        file_list = await async_load_file_list_for_change(adapter, coordinator)
    except Exception as err:  # noqa: BLE001
        _LOGGER.warning(
            "Couldn't read the file list after uploading %s, so the play order "
            "was left as the device set it: %r",
            filename,
            err,
        )
        return False

    try:
        new_file = next((f for f in file_list if f.name == filename), None)
        if new_file is None:
            _LOGGER.warning(
                "Uploaded file %s isn't in the device's file list, so the play "
                "order was left as the device set it",
                filename,
            )
            return True

        files = [new_file] + [
            f
            for f in find_files_again(file_list, enabled_before)
            if f.file_index != new_file.file_index
        ]
        limit = max_play_order(coordinator.profile)
        if len(files) > limit:
            _LOGGER.warning(
                "The device takes at most %d files in its play order, so %s "
                "were left out after uploading %s",
                limit,
                ", ".join(f.name for f in files[limit:]),
                filename,
            )
            files = files[:limit]

        wanted = [f.file_index for f in files]
        current = coordinator.data.get("file_order") if coordinator.data else None
        if current is None or current == wanted:
            return True
        if not previous_order and current == previous_order:
            # The device didn't touch an empty order, so the file was there
            # before (an overwrite the cached file list didn't know about)
            return True
        _LOGGER.info(
            "Device changed the play order from %s to %s on upload; setting %s",
            previous_order,
            current,
            wanted,
        )
        await async_write_file_order(adapter, coordinator, files)
    except Exception:
        _LOGGER.exception(
            "Failed to put the play order right after uploading %s", filename
        )
    return True


def tts_filename_from_message(message: str) -> str:
    """Build a device filename from a TTS message.

    The message is slugified (words joined by "_") and the stem is cut so
    that "<stem>.mp3" fits MAX_FILENAME_LENGTH. Falls back to "tts.mp3" if
    nothing is left.
    """
    max_stem = MAX_FILENAME_LENGTH - len(".mp3")
    slug = slugify(message, separator="_")
    # HA's slugify returns "unknown" when nothing in the text can be
    # transliterated (punctuation only, some scripts)
    if slug == "unknown" and "unknown" not in message.lower():
        slug = ""
    stem = slug[:max_stem].rstrip("_")
    return f"{stem or DEFAULT_TTS_FILENAME_STEM}.mp3"


async def async_upload_tts(
    hass: HomeAssistant,
    adapter: Any,
    entry_id: str,
    tts_entity: str,
    message: str,
    *,
    target_filename: str | None = None,
    language: str | None = None,
    options: dict[str, Any] | None = None,
    jaw_style: str | None = None,
    jaw_sensitivity: int | None = None,
) -> str:
    """Speak a message with a TTS entity and upload it as a device file.

    The audio is never cached by HA's TTS cache. Returns the filename stored
    on the device.
    """
    if target_filename:
        # Fail before generating any audio if the name is too long
        target_filename = normalize_target_filename(target_filename)
    else:
        target_filename = tts_filename_from_message(message)

    # Raises HomeAssistantError for an unknown engine or invalid language or
    # options, which is clear enough to pass through as is.
    media_id = tts.generate_media_source_id(
        hass,
        message,
        engine=tts_entity,
        language=language,
        options=options,
        cache=False,
    )

    temp_files: list[Path] = []
    try:
        try:
            local_file = await _async_tts_media_to_temp_file(
                hass, media_id, temp_files, tts_entity
            )
        except Exception as exc:
            raise transfer_failed(hass, entry_id, exc) from exc

        return await async_upload_audio(
            hass,
            adapter,
            entry_id,
            local_file,
            target_filename,
            jaw_style=jaw_style,
            jaw_sensitivity=jaw_sensitivity,
        )
    finally:
        remove_temp_files(temp_files)
