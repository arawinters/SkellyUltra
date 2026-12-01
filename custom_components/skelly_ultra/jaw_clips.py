"""Per-clip jaw settings, and the saved copies jaw data is rebuilt from.

The device can't report a file's jaw data, so HA remembers the jaw style
and sensitivity it last sent for each file, by cluster and name, to show
them when the file is edited. It also keeps the list of audio files in the
UI's upload folder (My media/skelly_ultra), where the panel saves what it
uploads: a file with a copy there can get new jaw data without uploading
it again.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOCAL_MEDIA_DIR, UPLOAD_FOLDER
from .helpers import files_updated_signal
from .skelly_ultra_pkg.jaw import JAW_SENSITIVITY_LEVELS, JAW_STYLES

_LOGGER = logging.getLogger(__name__)

JAW_STORAGE_VERSION = 1


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, Any]]:
    return Store(hass, JAW_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.jaw")


async def async_remove_jaw_clips(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the stored jaw settings of a removed config entry."""
    await _store(hass, entry_id).async_remove()


def _clip_key(cluster: int, name: str) -> str:
    return f"{cluster}/{name}"


def saved_copies(hass: HomeAssistant) -> dict[str, Path]:
    """Return the audio files in the UI's upload folder, by filename stem.

    Blocking. Empty if there's no folder. A stem with several files keeps
    the first by name.
    """
    media_dir = hass.config.media_dirs.get(LOCAL_MEDIA_DIR)
    if media_dir is None:
        return {}
    folder = Path(media_dir) / UPLOAD_FOLDER
    if not folder.is_dir():
        return {}
    copies: dict[str, Path] = {}
    for path in sorted(folder.iterdir()):
        if path.is_file() and not path.name.startswith("."):
            copies.setdefault(path.stem, path)
    return copies


class JawClips:
    """The jaw settings HA last sent per file, and the saved copies."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._store = _store(hass, entry_id)
        # "<cluster>/<name>" -> {"style": ..., "sensitivity": ...}
        self._clips: dict[str, dict[str, Any]] = {}
        self._copies: dict[str, Path] = {}

    async def async_load(self) -> None:
        """Load the stored settings and look for saved copies."""
        data = await self._store.async_load()
        clips = data.get("clips", {}) if isinstance(data, dict) else {}
        self._clips = {
            key: {"style": value["style"], "sensitivity": value["sensitivity"]}
            for key, value in clips.items()
            if isinstance(value, dict)
            and value.get("style") in JAW_STYLES
            and value.get("sensitivity") in JAW_SENSITIVITY_LEVELS
        }
        await self.async_refresh_copies(notify=False)

    def settings(self, cluster: int, name: str) -> dict[str, Any] | None:
        """Return the jaw settings HA last sent for a file, or None."""
        clip = self._clips.get(_clip_key(cluster, name))
        return dict(clip) if clip else None

    def copy_of(self, name: str) -> Path | None:
        """Return the saved copy of a file (same name before the extension)."""
        return self._copies.get(Path(name).stem)

    async def async_set(
        self, cluster: int, name: str, style: str, sensitivity: int
    ) -> None:
        """Remember the jaw settings just sent for a file."""
        key = _clip_key(cluster, name)
        clip = {"style": style, "sensitivity": sensitivity}
        if self._clips.get(key) == clip:
            return
        self._clips[key] = clip
        await self._async_save()

    async def async_forget(self, cluster: int, name: str) -> None:
        """Forget a deleted file's jaw settings."""
        if self._clips.pop(_clip_key(cluster, name), None) is not None:
            await self._async_save()

    async def async_refresh_copies(self, notify: bool = True) -> None:
        """Read the upload folder again; tell UIs if the copies changed."""
        try:
            copies = await self._hass.async_add_executor_job(saved_copies, self._hass)
        except OSError as err:
            _LOGGER.debug("Can't read the upload folder: %s", err)
            return
        if copies != self._copies:
            self._copies = copies
            if notify:
                self._notify()

    async def _async_save(self) -> None:
        await self._store.async_save({"clips": self._clips})
        self._notify()

    def _notify(self) -> None:
        async_dispatcher_send(self._hass, files_updated_signal(self._entry_id))
