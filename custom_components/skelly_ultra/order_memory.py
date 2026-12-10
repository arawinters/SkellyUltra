"""The play order HA last knew in full, for when the device can't report it.

The device reports at most 11 entries of its play order (PROTOCOL.md,
BBD1). Its reply still says how many entries there are, so HA remembers the
last whole order it wrote or read, and uses it when a cut-short reply
agrees with it: same entry count, and the same entries as far as the reply
goes. Otherwise the order is only partly known, and code that rewrites the
order from it leaves the order alone rather than drop the entries it can't
see.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN

ORDER_STORAGE_VERSION = 1
# Seconds to wait before writing a changed order to storage
ORDER_SAVE_DELAY = 1


def _store(hass: HomeAssistant, entry_id: str) -> Store[dict[str, list[int]]]:
    return Store(hass, ORDER_STORAGE_VERSION, f"{DOMAIN}.{entry_id}.file_order")


async def async_remove_order_memory(hass: HomeAssistant, entry_id: str) -> None:
    """Delete the stored play order of a removed config entry."""
    await _store(hass, entry_id).async_remove()


def resolve_file_order(
    reported: list[int], count: int, remembered: list[int] | None
) -> tuple[list[int], bool]:
    """Return the play order, and whether it is known in full.

    `reported` is the list the device sent and `count` the entry count it
    gave; `remembered` is the last whole order HA knew, if any.
    """
    if len(reported) >= count:
        return list(reported), True
    if (
        remembered is not None
        and len(remembered) == count
        and remembered[: len(reported)] == reported
    ):
        return list(remembered), True
    return list(reported), False


class OrderMemory:
    """The last play order HA knew in full, kept across restarts."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self._store = _store(hass, entry_id)
        self._order: list[int] | None = None

    async def async_load(self) -> None:
        """Load the stored order."""
        data = await self._store.async_load()
        order = data.get("order") if isinstance(data, dict) else None
        if isinstance(order, list) and all(isinstance(i, int) for i in order):
            self._order = order

    @property
    def order(self) -> list[int] | None:
        """Return the remembered order, or None if there is none."""
        return self._order

    def remember(self, order: list[int]) -> None:
        """Remember a whole play order, and save it if it changed."""
        if order == self._order:
            return
        self._order = list(order)
        self._store.async_delay_save(self._data_to_save, ORDER_SAVE_DELAY)

    def _data_to_save(self) -> dict[str, list[int]]:
        return {"order": self._order or []}
