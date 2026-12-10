"""Button platform: trigger a movement, push settings, clear perform history, format."""

from __future__ import annotations

import logging
import time

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo

from .coordinator import SkellyCoordinator
from .data import SkellyConfigEntry
from .entity import SkellyCoordinatorEntity, SkellyEntity, async_run_command
from .format_device import (
    FORMAT_CONFIRM_SECONDS,
    FORMAT_WARNING,
    async_format_device,
)
from .helpers import get_device_info
from .perform import PerformManager

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: SkellyConfigEntry, async_add_entities
):
    """Set up the Skelly buttons for the config entry."""
    data = entry.runtime_data
    coordinator: SkellyCoordinator = data.coordinator
    device_info = get_device_info(hass, entry)

    async_add_entities(
        [
            SkellyTriggerMovementButton(coordinator, entry.entry_id, device_info),
            SkellyPushSettingsButton(coordinator, entry.entry_id, device_info),
            SkellyClearPerformHistoryButton(
                data.perform, entry.entry_id, device_info
            ),
            SkellyFormatDeviceButton(coordinator, entry.entry_id, device_info),
        ]
    )


class SkellyTriggerMovementButton(SkellyCoordinatorEntity, ButtonEntity):
    """Button that triggers one movement using the enabled movement switches.

    The device performs a movement when the movement action bitfield is set,
    so pressing this resends the current bitfield (the same command a
    movement switch sends when it is turned on).
    """

    _attr_icon = "mdi:run"

    def __init__(
        self,
        coordinator: SkellyCoordinator,
        entry_id: str,
        device_info: DeviceInfo | None,
    ) -> None:
        """Initialize the trigger movement button."""
        super().__init__(
            coordinator, entry_id, device_info, "trigger_movement", "Trigger Movement"
        )

    async def async_press(self) -> None:
        """Resend the current movement action bitfield to the device."""
        async with self.coordinator.action_lock:
            action = self.coordinator_data.get("action") or 0
            if not action:
                raise ServiceValidationError(
                    "Turn on a movement switch to choose what moves"
                )
            await async_run_command(
                self.coordinator.adapter.client.set_movement_action(action),
                "Couldn't trigger the movement",
            )


class SkellyPushSettingsButton(SkellyCoordinatorEntity, ButtonEntity):
    """Button that sends HA's light, eye and volume settings to the device.

    The device can show a different look than it reports (e.g. after a
    power-up) until it gets a write; this sends every setting HA shows,
    never movement. Works whether or not the ha_controls_settings option,
    which does the same on every connect, is on.
    """

    _attr_icon = "mdi:upload"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: SkellyCoordinator,
        entry_id: str,
        device_info: DeviceInfo | None,
    ) -> None:
        """Initialize the push settings button."""
        super().__init__(
            coordinator,
            entry_id,
            device_info,
            "push_settings",
            "Push Settings to Skelly",
        )

    @property
    def available(self) -> bool:
        """Available while the device is connected and has been polled."""
        return super().available and self.coordinator.adapter.client.is_connected

    async def async_press(self) -> None:
        """Send the settings; raises HomeAssistantError if that isn't possible."""
        await self.coordinator.async_push_settings()


class SkellyClearPerformHistoryButton(SkellyEntity, ButtonEntity):
    """Button that forgets the AI lines skelly_ultra.perform told not to repeat."""

    _attr_icon = "mdi:history"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        manager: PerformManager,
        entry_id: str,
        device_info: DeviceInfo | None,
    ) -> None:
        """Initialize the clear perform history button."""
        super().__init__(
            entry_id, device_info, "clear_perform_history", "Clear Perform History"
        )
        self._manager = manager

    async def async_press(self) -> None:
        """Clear the perform line history."""
        await self._manager.async_clear()
        _LOGGER.info("Cleared perform history")


class SkellyFormatDeviceButton(SkellyCoordinatorEntity, ButtonEntity):
    """Button that erases every file on the device, after a second press.

    The first press formats nothing: it arms the button and raises a warning,
    which the UI shows. Only a second press within FORMAT_CONFIRM_SECONDS
    formats the device. After that the next press only warns again.
    """

    _attr_icon = "mdi:delete-forever"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: SkellyCoordinator,
        entry_id: str,
        device_info: DeviceInfo | None,
    ) -> None:
        """Initialize the format device button."""
        super().__init__(
            coordinator, entry_id, device_info, "format_device", "Format Device"
        )
        self._entry_id = entry_id
        # time.monotonic() of the press that armed the button, or None
        self._armed_at: float | None = None

    async def async_press(self) -> None:
        """Warn on the first press; format on a second press soon after."""
        now = time.monotonic()
        armed_at, self._armed_at = self._armed_at, None
        if armed_at is None or now - armed_at > FORMAT_CONFIRM_SECONDS:
            self._armed_at = now
            _LOGGER.warning("Format Device pressed once; waiting for confirmation")
            raise ServiceValidationError(FORMAT_WARNING)
        await async_format_device(self.hass, self._entry_id)
