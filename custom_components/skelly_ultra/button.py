"""Button platform: trigger a movement, push settings, clear perform history."""

from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.device_registry import DeviceInfo

from .const import CAPABILITY_JAW_DATA, UPLOAD_FOLDER
from .coordinator import SkellyCoordinator
from .data import SkellyConfigEntry
from .entity import SkellyCoordinatorEntity, SkellyEntity, async_run_command
from .helpers import get_device_info, get_device_profile
from .perform import PerformManager
from .uploads import async_resend_all_jaw_data

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant, entry: SkellyConfigEntry, async_add_entities
):
    """Set up the Skelly buttons for the config entry."""
    data = entry.runtime_data
    coordinator: SkellyCoordinator = data.coordinator
    device_info = get_device_info(hass, entry)

    entities: list[ButtonEntity] = [
        SkellyTriggerMovementButton(coordinator, entry.entry_id, device_info),
        SkellyPushSettingsButton(coordinator, entry.entry_id, device_info),
        SkellyClearPerformHistoryButton(data.perform, entry.entry_id, device_info),
    ]
    if CAPABILITY_JAW_DATA in get_device_profile(entry)["capabilities"]:
        entities.append(
            SkellyResendJawDataButton(coordinator, entry.entry_id, device_info)
        )
    async_add_entities(entities)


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


class SkellyResendJawDataButton(SkellyCoordinatorEntity, ButtonEntity):
    """Button that sends jaw data again for the files on the device.

    Rebuilds each file's jaw data with the current Jaw Style and Jaw
    Sensitivity from its copy in the upload folder in My media, where the
    panel saves what it uploads, and sends it. Files without a copy are
    skipped (and logged). Available while connected on firmware that takes
    jaw data.
    """

    _attr_icon = "mdi:account-voice"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        coordinator: SkellyCoordinator,
        entry_id: str,
        device_info: DeviceInfo | None,
    ) -> None:
        """Initialize the resend jaw data button."""
        super().__init__(
            coordinator, entry_id, device_info, "resend_jaw_data", "Resend Jaw Data"
        )
        self._entry_id = entry_id

    @property
    def available(self) -> bool:
        """Available while connected on firmware that takes jaw data."""
        return (
            super().available
            and self.coordinator.adapter.client.is_connected
            and self.coordinator.has_capability(CAPABILITY_JAW_DATA)
        )

    async def async_press(self) -> None:
        """Resend; raises HomeAssistantError if no file could get jaw data."""
        result = await async_resend_all_jaw_data(
            self.hass, self.coordinator.adapter, self._entry_id
        )
        if not result["sent"]:
            raise HomeAssistantError(
                f"No file on the Skelly has a saved copy in My media/{UPLOAD_FOLDER} "
                "to build jaw data from"
            )
