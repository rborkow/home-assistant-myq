"""Explicit keypad controls; no background camera status polling."""

from aiohttp import ClientError
from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import DOMAIN
from .exceptions import MyQError
from .keypad_entity import MyQKeypadEntity
from .recording_entity import KeypadRecordingEntity
from .runtime import MyQConfigEntry


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyQConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Add power-refresh and local-recording controls for each Video Keypad."""
    del hass
    coordinator = entry.runtime_data.coordinator
    async_add_entities(
        MyQKeypadButton(coordinator, keypad, "refresh_power") for keypad in coordinator.keypads
    )
    async_add_entities(
        KeypadRecordingButton(coordinator, camera, key)
        for camera in coordinator.cameras.values()
        if camera.device_model == "vkp-camera"
        for key in ("record", "cancel_recording")
    )


class MyQKeypadButton(MyQKeypadEntity, ButtonEntity):
    """Request battery and power metadata only when pressed."""

    async def async_press(self) -> None:
        """Refresh cached power metadata and translate request failures."""
        try:
            await self.coordinator.keypad_diagnostics.async_refresh_power(self._serial)
        except (MyQError, ClientError, TimeoutError) as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="keypad_power_refresh_failed"
            ) from error


class KeypadRecordingButton(KeypadRecordingEntity, ButtonEntity):
    """Start or cancel a bounded local recording through the camera service."""

    async def async_press(self) -> None:
        """Forward the press to the keypad camera's recording service."""
        target = er.async_get(self.hass).async_get_entity_id(
            "camera", DOMAIN, f"{self._serial}_camera"
        )
        if target is None:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="keypad_camera_unavailable"
            )
        service = (
            "record_keypad"
            if self.translation_key == "keypad_record"
            else "cancel_keypad_recording"
        )
        await self.hass.services.async_call(
            DOMAIN, service, {"entity_id": target}, blocking=True, context=self._context
        )
