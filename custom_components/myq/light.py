import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Literal

from aiohttp import ClientError
from homeassistant.components.light import LightEntity
from homeassistant.components.light.const import ColorMode
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import MyQDataUpdateCoordinator
from .entity import myq_device_info
from .exceptions import MyQApiError, MyQError, MyQUnsupportedDeviceError
from .models import GarageDoor, MyQCamera, MyQLight
from .runtime import MyQConfigEntry
from .worklight import WorkLightCommand

PARALLEL_UPDATES = 1
SCAN_INTERVAL = timedelta(minutes=15)
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: MyQConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Register standalone lamps and cameras identified by myQ as Work Lights."""
    coordinator = entry.runtime_data.coordinator
    async_add_entities(MyQLightEntity(coordinator, light) for light in coordinator.lights.values())
    worklights = [
        MyQWorkLightEntity(coordinator, camera)
        for camera in coordinator.cameras.values()
        if camera.is_worklight
    ]
    registry = er.async_get(hass)
    for door in coordinator.data.values():
        camera = door.camera
        if camera is not None and camera.is_worklight:
            worklights.append(MyQWorkLightEntity(coordinator, camera, door))
        elif camera is not None and camera.device_type:
            old_id = registry.async_get_entity_id(
                "light", DOMAIN, f"{door.serial_number}_work_light"
            )
            old = registry.async_get(old_id) if old_id else None
            if (
                old
                and old.config_entry_id == entry.entry_id
                and old.translation_key == "work_light"
            ):
                registry.async_remove(old.entity_id)
    async_add_entities(worklights)


class MyQLightEntity(CoordinatorEntity[MyQDataUpdateCoordinator], LightEntity):
    """Expose a standalone light's reported state and on/off commands."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_color_mode = ColorMode.ONOFF

    def __init__(self, coordinator: MyQDataUpdateCoordinator, light: MyQLight) -> None:
        super().__init__(coordinator)
        self._attr_supported_color_modes = {ColorMode.ONOFF}
        self._serial_number = light.serial_number
        self._attr_unique_id = light.serial_number
        self._attr_device_info = myq_device_info(
            light.serial_number, name=light.name, model=light.device_model
        )

    @property
    def available(self) -> bool:
        """Require successful discovery and a light that is not reported offline."""
        light = self.coordinator.lights.get(self._serial_number)
        return super().available and light is not None and light.online is not False

    @property
    def is_on(self) -> bool | None:
        """Read power from the latest device report."""
        light = self.coordinator.lights.get(self._serial_number)
        return light.is_on if light is not None else None

    async def async_turn_on(self, **kwargs: object) -> None:
        """Request power on and poll for the reported result."""
        del kwargs
        await self._async_command(self.coordinator.client.async_turn_on_light, "on")

    async def async_turn_off(self, **kwargs: object) -> None:
        """Request power off and poll for the reported result."""
        del kwargs
        await self._async_command(self.coordinator.client.async_turn_off_light, "off")

    async def _async_command(
        self, command: Callable[[MyQLight], Awaitable[None]], target: Literal["on", "off"]
    ) -> None:
        try:
            light = self.coordinator.lights.get(self._serial_number)
            if light is None or not self.available:
                raise MyQApiError("The light control is unavailable")
            await command(light)
        except (ClientError, MyQError, TimeoutError) as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            ) from error
        self.coordinator.async_schedule_command_updates(light.serial_number, target)


class MyQWorkLightEntity(CoordinatorEntity[MyQDataUpdateCoordinator], LightEntity):
    """Read and switch the work light on the identified camera."""

    _attr_has_entity_name = True
    _attr_translation_key = "work_light"
    _attr_color_mode = ColorMode.ONOFF

    def __init__(
        self,
        coordinator: MyQDataUpdateCoordinator,
        camera: MyQCamera,
        door: GarageDoor | None = None,
    ) -> None:
        super().__init__(coordinator)
        self._camera_serial = camera.serial_number
        self._door_serial = door.serial_number if door else None
        device = door or camera
        self._attr_supported_color_modes = {ColorMode.ONOFF}
        self._attr_unique_id = f"{device.serial_number}_work_light"
        self._attr_device_info = myq_device_info(
            device.serial_number, name=device.name, model=device.device_model
        )

    @property
    def _camera(self) -> MyQCamera | None:
        if self._door_serial is None:
            camera = self.coordinator.cameras.get(self._camera_serial)
        else:
            door = self.coordinator.data.get(self._door_serial)
            camera = door.camera if door else None
        if camera and camera.is_worklight and camera.serial_number == self._camera_serial:
            return camera
        return None

    @property
    def available(self) -> bool:
        """Require a discovered, online Work Light camera with a video identifier."""
        camera = self._camera
        return (
            super().available
            and camera is not None
            and camera.online is not False
            and camera.tend_device_id.isdecimal()
        )

    @property
    def should_poll(self) -> bool:
        """Read camera settings independently of garage door inventory updates."""
        return True

    async def async_added_to_hass(self) -> None:
        """Read the initial state once Home Assistant enables this entity."""
        await super().async_added_to_hass()
        await self.async_update()

    async def async_update(self) -> None:
        """Read the switch when Home Assistant polls or completes a light command."""
        camera = self._camera
        if camera is None or not self.available:
            self._attr_is_on = None
            return
        try:
            self._attr_is_on = await self.coordinator.client.async_get_worklight_state(camera)
        except (ClientError, MyQError, TimeoutError) as error:
            self._attr_is_on = None
            _LOGGER.debug("Could not read the camera work light state: %s", error)

    async def async_turn_on(self, **kwargs: object) -> None:
        """Turn on the camera's work light."""
        del kwargs
        await self._async_set_power("on")

    async def async_turn_off(self, **kwargs: object) -> None:
        """Turn off the camera's work light."""
        del kwargs
        await self._async_set_power("off")

    async def async_toggle(self, **kwargs: object) -> None:
        """Toggle the camera's work light using its latest reported state."""
        del kwargs
        await self._async_set_power("toggle")

    async def _async_set_power(self, command: WorkLightCommand) -> None:
        camera = self._camera
        if camera is None or not self.available:
            raise HomeAssistantError(translation_domain=DOMAIN, translation_key="command_failed")
        try:
            await self.coordinator.client.async_set_worklight(camera, command=command)
        except MyQUnsupportedDeviceError as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="work_light_unsupported"
            ) from error
        except (ClientError, MyQError, TimeoutError) as error:
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="command_failed"
            ) from error
