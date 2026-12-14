"""Set which files on the device are enabled for playback, and their order."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .const import MAX_PLAY_ORDER, max_play_order
from .data import skelly_data
from .file_settings import async_load_file_list_for_change
from .skelly_ultra_pkg import parser

_LOGGER = logging.getLogger(__name__)

# Delay between the per-file order writes, which the device doesn't acknowledge.
FILE_ORDER_WRITE_DELAY = 0.05

# The count of enabled files is sent as a single byte. A device profile can
# set a lower limit (const.max_play_order).
MAX_ENABLED_FILES = MAX_PLAY_ORDER


def _resolve_files(
    file_list: list[parser.FileInfoEvent],
    filenames: list[str] | None,
    file_indices: list[int] | None,
) -> list[parser.FileInfoEvent]:
    """Look up the requested files in order, by name or by file index."""
    if filenames is not None:
        # First match per name, like edit_file's lookup
        by_name: dict[str, parser.FileInfoEvent] = {}
        for f in file_list:
            by_name.setdefault(f.name, f)
        missing = [name for name in filenames if name not in by_name]
        if missing:
            raise HomeAssistantError(
                f"Files not found in device file list: {', '.join(missing)}"
            )
        return [by_name[name] for name in filenames]

    assert file_indices is not None
    by_index = {f.file_index: f for f in file_list}
    missing_indices = [i for i in file_indices if i not in by_index]
    if missing_indices:
        raise HomeAssistantError(
            "File indices not found in device file list: "
            + ", ".join(str(i) for i in missing_indices)
        )
    return [by_index[i] for i in file_indices]


async def async_set_file_order(
    hass: HomeAssistant, adapter: Any, entry_id: str, data: dict[str, Any]
) -> list[dict[str, Any]]:
    """Enable the given files for playback in the given order.

    `data` holds either `filenames` or `file_indices`. Files left out are
    disabled. Returns the play order the device reports afterwards, as
    {"file_index", "filename"} entries (filename None if it isn't in the
    file list).
    """
    # An empty field counts as left out (the UI sends [] for a cleared one)
    filenames: list[str] | None = data.get("filenames") or None
    file_indices: list[int] | None = data.get("file_indices") or None
    if filenames is not None and file_indices is not None:
        raise HomeAssistantError("Provide either filenames or file_indices, not both")
    wanted: list[Any] = filenames or file_indices or []
    if not wanted:
        raise HomeAssistantError("At least one file must be enabled")
    duplicates = sorted({str(x) for x in wanted if wanted.count(x) > 1})
    if duplicates:
        raise HomeAssistantError(
            f"Files listed more than once: {', '.join(duplicates)}"
        )

    coordinator = skelly_data(hass, entry_id).coordinator
    _check_order_length(coordinator, len(wanted))

    # Holding the lock keeps coordinator polling and other writes out while
    # the files are looked up and the order is written and read back.
    async with coordinator.action_lock:
        file_list = await async_load_file_list_for_change(adapter, coordinator)
        files = _resolve_files(file_list, filenames, file_indices)
        file_order = await async_write_file_order(adapter, coordinator, files)

    names = {f.file_index: f.name for f in file_list}
    return [{"file_index": i, "filename": names.get(i)} for i in file_order]


def _check_order_length(coordinator: Any, length: int) -> None:
    """Refuse a play order longer than the device takes."""
    limit = max_play_order(coordinator.profile)
    if length > limit:
        raise HomeAssistantError(
            f"At most {limit} files can be enabled on this device, got {length}"
        )


async def async_write_file_order(
    adapter: Any, coordinator: Any, files: list[parser.FileInfoEvent]
) -> list[int]:
    """Write `files` as the play order and return the order read back.

    The caller must hold coordinator.action_lock. Files left out are
    disabled. Raises HomeAssistantError if the order is longer than the
    device takes, a file has no name or the order can't be read back;
    errors from the writes are passed on.
    """
    # Every play order write comes here, so the device's limit holds for
    # uploads and deletes too
    _check_order_length(coordinator, len(files))
    # The device addresses files by name too (the web controller refuses
    # nameless files as well)
    nameless = [str(f.file_index) for f in files if not f.name.strip()]
    if nameless:
        raise HomeAssistantError(
            "Files without a name can't be ordered (file indices: "
            f"{', '.join(nameless)})"
        )

    total = len(files)
    requested = [f.file_index for f in files]
    # The device reports at most 11 entries; the read-back below fills in
    # the rest from this when the device's reply agrees with it
    coordinator.order_memory.remember(requested)
    try:
        for position, file_info in enumerate(files, start=1):
            await adapter.client.set_file_order(
                total, position, file_info.file_index, file_info.name
            )
            await asyncio.sleep(FILE_ORDER_WRITE_DELAY)
    finally:
        # Read the order back even after a failed write, since some
        # writes may have landed. Don't let a failed read hide the
        # write error.
        read_error: Exception | None = None
        try:
            file_order = await coordinator.async_refresh_file_order()
        except Exception as err:  # noqa: BLE001
            read_error = err
            _LOGGER.warning(
                "Failed to read back the file order: %r", err, exc_info=True
            )

    if read_error is not None:
        raise HomeAssistantError(
            "The file order was sent, but reading it back from the device "
            f"failed: {read_error!r}"
        ) from read_error

    if file_order != requested:
        _LOGGER.warning(
            "Device reports file order %s after setting %s", file_order, requested
        )
    else:
        _LOGGER.info("Set file order to %s", requested)
    return file_order


def enabled_files(
    file_list: list[parser.FileInfoEvent], file_order: list[int]
) -> list[parser.FileInfoEvent]:
    """Return the files the play order enables, in play order.

    A file listed twice keeps its first place only, and serials no file has
    are skipped (the device can leave both behind, see PROTOCOL.md).
    """
    by_index = {f.file_index: f for f in file_list}
    files: list[parser.FileInfoEvent] = []
    seen: set[int] = set()
    for file_index in file_order:
        file_info = by_index.get(file_index)
        if file_info is not None and file_index not in seen:
            seen.add(file_index)
            files.append(file_info)
    return files


def find_files_again(
    file_list: list[parser.FileInfoEvent], files: list[parser.FileInfoEvent]
) -> list[parser.FileInfoEvent]:
    """Find `files` in a newer file list, where their serials may differ.

    A delete renumbers the files after the deleted one, so a file is found
    by its cluster (where it sits in flash) and name rather than its old
    serial. If the cluster doesn't match, a name only one file has will do.
    Files that can't be found are left out.
    """
    by_cluster = {(f.cluster, f.name): f for f in file_list}
    name_counts: dict[str, int] = {}
    for f in file_list:
        name_counts[f.name] = name_counts.get(f.name, 0) + 1
    by_name = {f.name: f for f in file_list if name_counts[f.name] == 1}

    found: list[parser.FileInfoEvent] = []
    for old in files:
        new = by_cluster.get((old.cluster, old.name)) or by_name.get(old.name)
        if new is None:
            _LOGGER.warning(
                "File '%s' (cluster %d) is no longer in the file list, so it "
                "was left out of the play order",
                old.name,
                old.cluster,
            )
        elif new not in found:
            found.append(new)
    return found


async def async_fix_file_order_after_delete(
    adapter: Any,
    coordinator: Any,
    enabled_before: list[parser.FileInfoEvent],
    deleted: parser.FileInfoEvent,
    order_known: bool = True,
) -> None:
    """Put the play order right after a file was deleted.

    The device moves the files after the deleted one down a serial, but
    leaves the deleted file's entry in the play order with its old serial,
    which now belongs to another file or to none. So the order is written
    again as the files that were enabled before (`enabled_before`), minus
    the deleted one, at their new serials.

    The caller must hold coordinator.action_lock and have refreshed the file
    list and order since the delete. Errors from the write are passed on.
    `order_known` is False when only the start of the order was known
    before the delete (order_memory.py): writing `enabled_before` would then
    disable the files it doesn't list, so the order is left alone.
    """
    if not order_known:
        _LOGGER.warning(
            "Only the start of the play order was known before deleting "
            "'%s', so it wasn't put right; set the play order in HA to fix it",
            deleted.name,
        )
        return
    remaining = [
        f
        for f in enabled_before
        if (f.file_index, f.cluster) != (deleted.file_index, deleted.cluster)
    ]
    files = find_files_again(coordinator.file_list, remaining)
    wanted = [f.file_index for f in files]
    current = coordinator.data.get("file_order") if coordinator.data else None
    if current == wanted:
        return
    if not files:
        # The device refuses nothing here, but what an empty order does is
        # untested, and set_file_order doesn't allow one either
        _LOGGER.warning(
            "No enabled files are left after deleting '%s'; the device "
            "reports the play order %s",
            deleted.name,
            current,
        )
        return
    _LOGGER.info(
        "Device reports the play order %s after deleting '%s'; setting %s",
        current,
        deleted.name,
        wanted,
    )
    await async_write_file_order(adapter, coordinator, files)
