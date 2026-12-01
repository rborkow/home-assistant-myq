from __future__ import annotations

from dataclasses import dataclass
from typing import TypedDict

WORKLIGHT_CAMERA_TYPE = "sgcwlcam1"


class StoredTokens(TypedDict):
    """Serializable OAuth credentials retained in an account configuration entry."""

    access_token: str
    refresh_token: str
    expires_at: float


@dataclass(frozen=True, slots=True)
class OAuthTokens:
    """An immutable access token, refresh token and absolute expiry."""

    access_token: str
    refresh_token: str
    expires_at: float


@dataclass(frozen=True, slots=True)
class MyQAccount:
    """The account identity required to discover and control its devices."""

    account_id: str
    name: str


@dataclass(frozen=True, slots=True)
class MyQCamera:
    """A discovered camera identity and its optional availability metadata."""

    serial_number: str
    online: bool | None = None
    device_model: str | None = None
    name: str | None = None
    device_type: str | None = None

    @property
    def is_worklight(self) -> bool:
        """Identify a camera registered as a Work Light in the myQ inventory."""
        return self.device_type is not None and self.device_type.lower() == WORKLIGHT_CAMERA_TYPE

    @property
    def is_video_keypad(self) -> bool:
        """Identify Video Keypads by their reported device model."""
        return self.device_model == "vkp-camera"

    @property
    def serial_prefix(self) -> str | None:
        """Return only the non-identifying camera serial prefix, when present."""
        prefix, separator, _ = self.serial_number.partition("-")
        if separator and prefix.isascii() and prefix.isalpha() and len(prefix) <= 4:
            return prefix
        return None

    @property
    def tend_device_id(self) -> str:
        """Return the camera's ID in the Tend video cloud, the numeric tail of its serial."""
        return self.serial_number.rsplit("-", 1)[-1]


@dataclass(frozen=True, slots=True)
class GarageDoor:
    """A discovered opener state and the optional diagnostics reported for it."""

    account_id: str
    serial_number: str
    name: str
    device_model: str | None
    door_state: str | None
    online: bool | None
    battery_backup_state: str | None = None
    in_vacation_mode: bool | None = None
    attached_worklight_on: bool | None = None
    active_fault_codes: tuple[str, ...] = ()
    absolute_cycle_count: int | None = None
    service_cycle_count: int | None = None
    last_device_activation_source: str | None = None
    camera: MyQCamera | None = None

    @property
    def is_closed(self) -> bool | None:
        """Return whether the door is closed, or None when its state is unknown."""
        match self.door_state:
            case "closed":
                return True
            case "open" | "opening" | "closing" | "moving" | "stopped":
                return False
            case None | "unknown":
                return None
            case _:
                return None

    @property
    def is_open(self) -> bool | None:
        """Return whether the door is open, or None when its state is unknown."""
        is_closed = self.is_closed
        if is_closed is None:
            return None
        return not is_closed

    @property
    def is_opening(self) -> bool:
        """Return whether the door is opening."""
        return self.door_state == "opening"

    @property
    def is_closing(self) -> bool:
        """Return whether the door is closing."""
        return self.door_state == "closing"


@dataclass(frozen=True, slots=True)
class MyQLight:
    """A standalone light control and its reported power state."""

    account_id: str
    serial_number: str
    name: str
    device_model: str | None
    lamp_state: str | None
    online: bool | None

    @property
    def is_on(self) -> bool | None:
        """Return the reported power state without treating unknown as off."""
        match self.lamp_state:
            case "on":
                return True
            case "off":
                return False
            case _:
                return None


@dataclass(frozen=True, slots=True)
class MyQDevices:
    """One discovery result containing supported devices from all accounts."""

    doors: tuple[GarageDoor, ...] = ()
    cameras: tuple[MyQCamera, ...] = ()
    lights: tuple[MyQLight, ...] = ()

    @property
    def standalone_cameras(self) -> tuple[MyQCamera, ...]:
        """Return cameras that are not already represented by a door."""
        attached = {door.camera.serial_number for door in self.doors if door.camera is not None}
        return tuple(camera for camera in self.cameras if camera.serial_number not in attached)
