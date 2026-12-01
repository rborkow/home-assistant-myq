"""Standalone light discovery and account-scoped command contracts."""

import json
import logging
from dataclasses import replace
from typing import cast
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiohttp import ClientSession

from custom_components.myq.client import MyQClient
from custom_components.myq.discovery import parse_light
from custom_components.myq.exceptions import (
    MyQApiError,
    MyQAuthenticationError,
    MyQRateLimitError,
    MyQUnsupportedDeviceError,
)
from custom_components.myq.models import MyQCamera, MyQLight
from custom_components.myq.oauth import MyQAuth
from custom_components.myq.worklight import WorkLightCommand

from .http import FakeResponse, FakeSession

LIGHT = MyQLight("account-1", "lamp-1", "Porch", "myq-light", "off", True)


def _client(session: FakeSession) -> MyQClient:
    auth = MagicMock(spec=MyQAuth)
    auth.async_access_token = AsyncMock(return_value="access")
    return MyQClient(cast(ClientSession, session), auth)


def _item(**values: object) -> dict[str, object]:
    return {
        "device_family": "lamp",
        "serial_number": "lamp-1",
        "name": "Porch",
        "device_model": "myq-light",
        "state": {"lamp_state": "off", "online": True},
        **values,
    }


async def test_discovery_keeps_lights_in_their_owning_accounts() -> None:
    session = FakeSession(
        request_responses=[
            FakeResponse("", body='{"accounts":[{"id":"account-1"},{"id":"account-2"}]}'),
            FakeResponse("", body=json.dumps({"items": [_item()]})),
            FakeResponse(
                "",
                body=json.dumps(
                    {
                        "items": [
                            _item(serial_number="lamp-2", state={"lamp_state": "on"}),
                            {"device_family": "garagedoor", "serial_number": "door-1"},
                            {"device_family": "camera", "serial_number": "TC-0005-10000001"},
                            {"device_family": "gateway", "serial_number": "hub-1"},
                        ]
                    }
                ),
            ),
        ]
    )

    devices = await _client(session).async_get_devices()

    assert devices.lights == (
        LIGHT,
        replace(
            LIGHT, account_id="account-2", serial_number="lamp-2", lamp_state="on", online=None
        ),
    )
    assert devices.lights[0].is_on is False
    assert devices.lights[1].is_on is True
    assert devices.doors[0].account_id == "account-2"
    assert len(devices.doors) == len(devices.cameras) == 1
    assert len(session.calls) == 3
    assert session.calls[1].url.endswith("/Accounts/account-1/Devices")
    assert session.calls[2].url.endswith("/Accounts/account-2/Devices")


async def test_work_light_detection_uses_the_reported_device_type() -> None:
    items = [
        {"device_family": "camera", "serial_number": "TC-0017-1001", "device_type": "SGCWLCam1"},
        {"device_family": "camera", "serial_number": "TC-0017-1002", "device_model": "SGCWLCam1"},
        {"device_family": "camera", "serial_number": "TC-0015-1003", "device_type": "SmartFLCam1"},
        {"serial_number": "TC-0017-1004", "device_type": "sgcwlcam1"},
    ]
    session = FakeSession(
        request_responses=[
            FakeResponse("", body='{"accounts":[{"id":"account-1"}]}'),
            FakeResponse("", body=json.dumps({"items": items})),
        ]
    )
    devices = await _client(session).async_get_devices()
    assert [camera.is_worklight for camera in devices.cameras] == [True, False, False, True]
    assert len(session.calls) == 2


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ("on", True),
        ("off", False),
        ("ON", True),
        ("unknown", None),
        ("offline", None),
        ("unexpected", None),
        (None, None),
        (False, None),
        (1, None),
    ],
)
def test_light_power_preserves_unknown_values(state: object, expected: bool | None) -> None:
    light = parse_light("account-1", _item(state={"lamp_state": state}))

    assert light.is_on is expected
    assert light.online is None


@pytest.mark.parametrize("state", [None, {}, {"online": "true"}])
def test_light_without_reported_state_remains_unknown(state: object) -> None:
    light = parse_light("account-1", _item(state=state, name=None, device_model=None))

    assert light.is_on is None
    assert light.online is None
    assert light.name == "lamp-1"
    assert light.device_model is None


@pytest.mark.parametrize(
    "invalid",
    [
        {"serial_number": None},
        {"serial_number": ""},
        {"serial_number": 123},
        {"state": []},
        {"state": False},
        {"state": "on"},
    ],
)
def test_malformed_lights_are_rejected(invalid: dict[str, object]) -> None:
    with pytest.raises(MyQApiError):
        parse_light("account-1", _item(**invalid))


async def test_failed_account_does_not_return_partial_light_discovery() -> None:
    session = FakeSession(
        request_responses=[
            FakeResponse("", body='{"accounts":[{"id":"account-1"},{"id":"account-2"}]}'),
            FakeResponse("", body=json.dumps({"items": [_item()]})),
            FakeResponse("", status=500),
        ]
    )

    with pytest.raises(MyQApiError):
        await _client(session).async_get_devices()


async def test_light_commands_use_v6_put_without_a_request_body() -> None:
    session = FakeSession(request_responses=[FakeResponse("", status=204) for _ in range(2)])
    client = _client(session)

    await client.async_turn_on_light(LIGHT)
    await client.async_turn_off_light(
        replace(LIGHT, account_id="account-2", serial_number="lamp-2")
    )

    assert [(call.method, call.url) for call in session.calls] == [
        (
            "PUT",
            "https://account-devices-lamp.myq-cloud.com/api/v6.0/accounts/account-1/lamps/lamp-1/on",
        ),
        (
            "PUT",
            "https://account-devices-lamp.myq-cloud.com/api/v6.0/accounts/account-2/lamps/lamp-2/off",
        ),
    ]
    for call in session.calls:
        assert set(call.kwargs) == {"headers"}
        assert call.kwargs["headers"]["Authorization"] == "Bearer access"


async def test_light_identifiers_cannot_change_the_command_path() -> None:
    session = FakeSession(request_responses=[FakeResponse("", status=204)])

    await _client(session).async_turn_on_light(
        replace(LIGHT, account_id="account/2", serial_number="lamp?#3")
    )

    assert session.calls[0].url == (
        "https://account-devices-lamp.myq-cloud.com/api/v6.0/"
        "accounts/account%2F2/lamps/lamp%3F%233/on"
    )


@pytest.mark.parametrize(
    ("status", "expected"),
    [(401, MyQAuthenticationError), (403, MyQAuthenticationError), (500, MyQApiError)],
)
async def test_light_command_http_errors_are_propagated(
    status: int, expected: type[MyQApiError] | type[MyQAuthenticationError]
) -> None:
    session = FakeSession(request_responses=[FakeResponse("", status=status)])

    with pytest.raises(expected):
        await _client(session).async_turn_on_light(LIGHT)

    assert len(session.calls) == 1


async def test_light_commands_share_a_server_requested_cooldown() -> None:
    session = FakeSession(
        request_responses=[FakeResponse("", status=429, headers={"Retry-After": "300"})]
    )
    client = _client(session)

    with pytest.raises(MyQRateLimitError):
        await client.async_turn_on_light(LIGHT)
    with pytest.raises(MyQRateLimitError):
        await client.async_turn_off_light(LIGHT)

    assert len(session.calls) == 1


@pytest.mark.parametrize(
    ("before", "command", "after"),
    [
        ("off", "on", "on"),
        ("ON", "off", "OFF"),
        ("ON", "toggle", "OFF"),
        ("off", "toggle", "on"),
        ("PROGRAM", "toggle", "ON"),
    ],
)
async def test_work_light_updates_only_the_advertised_light(
    before: str, command: WorkLightCommand, after: str
) -> None:
    lights = [{"switchState": "on", "intensity": 100}, {"switchState": before, "preset": 2}]
    metadata = {
        "id": "10000001",
        "capabilities": {"lightList": [{"type": "floodlight"}, {"type": "worklight"}]},
        "settings": {"lightList": lights, "cam": {"enabled": False}},
    }
    session = FakeSession(
        request_responses=[FakeResponse("", body=json.dumps(metadata)), FakeResponse("", 204)]
    )

    await _client(session).async_set_worklight(MyQCamera("TC-0005-10000001"), command=command)

    get, put = session.calls
    assert get.method == "GET"
    assert get.url.endswith("/devices/10000001")
    assert put.method == "PUT"
    assert put.url == f"{get.url}/settings"
    assert put.kwargs["json"] == {"lightList": [lights[0], {**lights[1], "switchState": after}]}
    assert put.kwargs["allow_redirects"] is False


@pytest.mark.parametrize(("state", "expected"), [("ON", True), ("off", False), ("program", False)])
async def test_work_light_reads_its_switch_in_camera_order(state: str, expected: bool) -> None:
    metadata = {
        "id": "10000001",
        "capabilities": {"lightList": [{"type": "spotlight"}, {"type": "worklight"}]},
        "settings": {"lightList": [{"switchState": "on"}, {"switchState": state}]},
    }
    session = FakeSession(request_responses=[FakeResponse("", body=json.dumps(metadata))])
    assert (
        await _client(session).async_get_worklight_state(MyQCamera("TC-0017-10000001")) is expected
    )
    assert [call.method for call in session.calls] == ["GET"]


@pytest.mark.parametrize("capability", ["worklight", "floodlight"])
async def test_work_light_does_not_write_without_a_supported_change(capability: str) -> None:
    metadata = {
        "id": "10000001",
        "capabilities": {"lightList": [{"type": capability}]},
        "settings": {"lightList": [{"switchState": "on"}]},
    }
    session = FakeSession(request_responses=[FakeResponse("", body=json.dumps(metadata))])
    client = _client(session)
    camera = MyQCamera("TC-0005-10000001")

    if capability == "worklight":
        await client.async_set_worklight(camera, command="on")
    else:
        with pytest.raises(MyQUnsupportedDeviceError):
            await client.async_set_worklight(camera, command="on")

    assert [call.method for call in session.calls] == ["GET"]


async def test_work_light_does_not_write_with_misaligned_light_settings() -> None:
    metadata = {
        "id": "10000001",
        "capabilities": {"lightList": [{"type": "floodlight"}, {"type": "worklight"}]},
        "settings": {"lightList": [{"switchState": "off"}]},
    }
    session = FakeSession(request_responses=[FakeResponse("", body=json.dumps(metadata))])

    with pytest.raises(MyQApiError, match="inconsistent work light settings"):
        await _client(session).async_set_worklight(MyQCamera("TC-0005-10000001"), command="on")

    assert [call.method for call in session.calls] == ["GET"]


async def test_work_light_debug_log_reports_only_light_types_and_states(
    caplog: pytest.LogCaptureFixture,
) -> None:
    metadata = {
        "id": "10000001",
        "alias": "private-camera-alias",
        "capabilities": {"lightList": [{"type": "nightlight"}, {"type": "spotlight"}]},
        "settings": {"lightList": [{"switchState": "program"}, {"switchState": "off"}]},
    }
    session = FakeSession(request_responses=[FakeResponse("", body=json.dumps(metadata))])
    with (
        caplog.at_level(logging.DEBUG, logger="custom_components.myq"),
        pytest.raises(MyQUnsupportedDeviceError),
    ):
        await _client(session).async_set_worklight(MyQCamera("TC-0005-10000001"), command="on")

    assert "types=['nightlight', 'spotlight'], switch states=['program', 'off']" in caplog.text
    assert "private-camera-alias" not in caplog.text
    assert "10000001" not in caplog.text
    assert [call.method for call in session.calls] == ["GET"]
