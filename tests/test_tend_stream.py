"""Exercise the local HTTP stream with real loopback connections."""

import asyncio
import contextlib
from collections.abc import AsyncGenerator, Generator
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

import pytest
from aiohttp import ClientSession

from custom_components.myq.tend_protocol import TendCameraTarget, TendStreamError
from custom_components.myq.tend_stream import TendLiveStream, _Viewer

SPS = b"\x00\x00\x00\x01\x67s"
PPS = b"\x00\x00\x00\x01\x68p"
IDR = b"\x00\x00\x00\x01\x65i"
PFRAME = b"\x00\x00\x00\x01\x61p"


@pytest.fixture
def open_session() -> Generator[AsyncMock]:
    with patch(
        "custom_components.myq.tend_stream.TendSession.open", new_callable=AsyncMock
    ) as opened:
        opened.return_value = MagicMock(ended=False, close=AsyncMock())
        yield opened


@pytest.fixture
async def live(socket_enabled: None, open_session: AsyncMock) -> AsyncGenerator[TendLiveStream]:
    del socket_enabled, open_session
    stream = TendLiveStream(
        AsyncMock(return_value=TendCameraTarget(opener_serial="door-1")),
        AsyncMock(return_value="token"),
    )
    try:
        yield stream
    finally:
        await asyncio.wait_for(stream.close(), 2)


@pytest.mark.parametrize("error_type", [OSError, asyncio.CancelledError])
async def test_failed_server_start_releases_runner_and_can_retry(
    live: TendLiveStream, error_type: type[OSError] | type[asyncio.CancelledError]
) -> None:
    with patch(
        "custom_components.myq.tend_stream.web.TCPSite.start",
        autospec=True,
        side_effect=error_type,
    ) as start:
        with pytest.raises(error_type):
            await live.source_url()
        assert start.call_args.args[0]._runner.server is None
        assert live._runner is None
    assert (await live.source_url()).startswith("http://127.0.0.1:")


async def test_consumers_share_session_and_disconnect_independently(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    url = await live.source_url()
    async with ClientSession() as client:
        first = await client.get(url)
        second = await client.get(url)
        assert first.status == second.status == 200
        assert len(live._viewers) == 2
        open_session.assert_awaited_once()
        live._on_frame(PFRAME)
        live._on_frame(SPS)
        live._on_frame(PPS)
        live._on_frame(IDR)
        expected = SPS + PPS + IDR
        assert await asyncio.wait_for(first.content.readexactly(len(expected)), 1) == expected
        assert await asyncio.wait_for(second.content.readexactly(len(expected)), 1) == expected
        first.close()
        for _ in range(100):
            if len(live._viewers) == 1:
                break
            await asyncio.sleep(0.001)
        assert len(live._viewers) == 1
        live._on_frame(PFRAME)
        assert await asyncio.wait_for(second.content.readexactly(len(PFRAME)), 1) == PFRAME
        open_session.return_value.close.assert_not_awaited()
        second.close()


async def test_idle_session_is_closed(live: TendLiveStream, open_session: AsyncMock) -> None:
    with patch.object(live, "_idle_seconds", 0.01):
        async with ClientSession() as client:
            response = await client.get(await live.source_url())
            response.close()
        for _ in range(100):
            if open_session.return_value.close.await_count:
                break
            await asyncio.sleep(0.005)
    open_session.return_value.close.assert_awaited_once()
    assert live._session is None


async def test_signaling_loss_allows_fresh_connection(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    async with ClientSession() as client:
        url = await live.source_url()
        response = await client.get(url)
        open_session.return_value.ended = True
        live._on_frame(b"")
        assert await asyncio.wait_for(response.read(), 1) == b""
        previous = open_session.return_value
        open_session.return_value = MagicMock(ended=False, close=AsyncMock())
        response = await client.get(url)
        assert response.status == 200
        assert open_session.await_count == 2
        previous.close.assert_awaited_once()
        response.close()


async def test_no_frames_discards_stalled_session(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    with patch("custom_components.myq.tend_stream._FRAME_TIMEOUT", 0.01):
        async with ClientSession() as client:
            response = await client.get(await live.source_url())
            assert await asyncio.wait_for(response.read(), 1) == b""
            previous = open_session.return_value
            open_session.return_value = MagicMock(ended=False, close=AsyncMock())
            response = await client.get(await live.source_url())
            assert response.status == 200
            assert open_session.await_count == 2
            previous.close.assert_awaited_once()
            response.close()


async def test_failed_setup_returns_http_error(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    open_session.side_effect = TendStreamError("Camera unavailable")
    async with ClientSession() as client:
        response = await client.get(await live.source_url())
        assert response.status == 503
    assert not live._viewers


async def test_unknown_path_never_connects_camera(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    url = urlsplit(await live.source_url())
    assert url.hostname == "127.0.0.1"
    async with ClientSession() as client:
        response = await client.get(f"http://{url.netloc}/unknown")
        assert response.status == 404
    open_session.assert_not_awaited()


async def test_close_releases_nonreading_consumer(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    url = urlsplit(await live.source_url())
    reader, writer = await asyncio.open_connection(url.hostname, url.port, limit=1024)
    try:
        writer.write(f"GET {url.path} HTTP/1.0\r\nHost: localhost\r\n\r\n".encode())
        await writer.drain()
        await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1)
        live._on_frame(SPS)
        live._on_frame(PPS)
        for _ in range(60):
            live._on_frame(IDR + bytes(256 * 1024))
        await asyncio.sleep(0.1)
        await asyncio.wait_for(live.close(), 1)
        open_session.return_value.close.assert_awaited_once()
        assert not live._viewers
    finally:
        writer.transport.abort()
        with contextlib.suppress(ConnectionError):
            await writer.wait_closed()


async def test_close_cancels_hung_setup(live: TendLiveStream, open_session: AsyncMock) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def hang(*args: object, **kwargs: object) -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    open_session.side_effect = hang
    url = urlsplit(await live.source_url())
    reader, writer = await asyncio.open_connection(url.hostname, url.port)
    writer.write(f"GET {url.path} HTTP/1.0\r\n\r\n".encode())
    await writer.drain()
    await asyncio.wait_for(started.wait(), 1)
    await asyncio.wait_for(live.close(), 1)
    assert cancelled.is_set()
    await asyncio.wait_for(reader.read(), 1)
    writer.close()
    await writer.wait_closed()


async def test_cancelled_close_finishes_cleanup(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def finish_close() -> None:
        started.set()
        await release.wait()

    open_session.return_value.close.side_effect = finish_close
    async with ClientSession() as client:
        await client.get(await live.source_url())
        task = asyncio.create_task(live.close())
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await live.close()
    assert live._session is None
    open_session.return_value.close.assert_awaited_once()


def test_queue_end_survives_backpressure() -> None:
    viewer = _Viewer()
    for _ in range(viewer.frames.maxsize):
        viewer.put(b"frame")
    viewer.end()
    viewer.put(b"late")
    queued = [viewer.frames.get_nowait() for _ in range(viewer.frames.qsize())]
    assert queued[-1] == b""
    assert b"late" not in queued


async def test_recording_lease_shares_and_releases_only_its_viewer(
    live: TendLiveStream,
    open_session: AsyncMock,
) -> None:
    async with live.frames() as first:
        async with live.frames() as second:
            open_session.assert_awaited_once()
            live._on_frame(SPS + PPS + IDR)
            assert await first.get() == await second.get() == SPS + PPS + IDR
        assert len(live._viewers) == 1
        live._on_frame(PFRAME)
        assert await first.get() == PFRAME
    assert not live._viewers


def test_slow_consumer_ends_instead_of_dropping_a_reference_frame() -> None:
    viewer = _Viewer()
    for _ in range(61):
        viewer.put(PFRAME)
    assert viewer.ended
    assert viewer.frames.get_nowait() == b""
    assert viewer.frames.empty()


async def test_prepare_runs_once_for_concurrent_consumers_and_again_for_reconnect(
    open_session: AsyncMock,
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    async def prepare() -> TendCameraTarget:
        entered.set()
        await release.wait()
        return TendCameraTarget(destination="alias:mac1")

    preparation = AsyncMock(side_effect=prepare)
    stream = TendLiveStream(preparation, AsyncMock(return_value="token"))
    try:
        first = asyncio.create_task(stream._subscribe())
        await entered.wait()
        second = asyncio.create_task(stream._subscribe())
        await asyncio.sleep(0)
        preparation.assert_awaited_once()
        open_session.assert_not_awaited()
        release.set()
        viewers = await asyncio.gather(first, second)
        assert len(set(viewers)) == 2
        preparation.assert_awaited_once()
        open_session.assert_awaited_once()
        assert stream._session is not None
        stream._session.ended = True
        await stream._subscribe()
        assert preparation.await_count == 2
        assert open_session.await_count == 2
    finally:
        await stream.close()


async def test_preparation_is_passive_until_a_consumer_subscribes(
    socket_enabled: None,
    open_session: AsyncMock,
) -> None:
    del socket_enabled
    prepare = AsyncMock()
    token = AsyncMock(return_value="token")
    stream = TendLiveStream(prepare, token)
    try:
        assert (await stream.source_url()).startswith("http://127.0.0.1:")
        prepare.assert_not_awaited()
        token.assert_not_awaited()
        open_session.assert_not_awaited()
    finally:
        await stream.close()


async def test_close_cancels_pending_wake_before_token_or_camera_session(
    open_session: AsyncMock,
) -> None:
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def prepare() -> TendCameraTarget:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()
        return TendCameraTarget(destination="alias:mac1")

    token = AsyncMock(return_value="token")
    stream = TendLiveStream(prepare, token)
    subscribe = asyncio.create_task(stream._subscribe())
    await started.wait()
    await asyncio.wait_for(stream.close(), 1)
    with pytest.raises(asyncio.CancelledError):
        await subscribe
    assert stopped.is_set()
    assert stream._target_task is None
    token.assert_not_awaited()
    open_session.assert_not_awaited()


async def test_cancelled_subscriber_allows_next_consumer_to_prepare(
    open_session: AsyncMock,
) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def prepare() -> TendCameraTarget:
        started.set()
        await release.wait()
        return TendCameraTarget(destination="alias:mac1")

    preparation = AsyncMock(side_effect=prepare)
    stream = TendLiveStream(preparation, AsyncMock(return_value="token"))
    first = asyncio.create_task(stream._subscribe())
    await started.wait()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    assert stream._target_task is None
    open_session.assert_not_awaited()
    try:
        release.set()
        await stream._subscribe()
        assert preparation.await_count == 2
        open_session.assert_awaited_once()
    finally:
        await stream.close()


async def test_failed_preparation_is_sanitized_and_does_not_open_video(
    open_session: AsyncMock,
) -> None:
    from custom_components.myq.exceptions import MyQApiError

    token = AsyncMock(return_value="token")
    stream = TendLiveStream(AsyncMock(side_effect=MyQApiError("private")), token)
    try:
        with pytest.raises(TendStreamError, match="prepare for live video") as error:
            await stream._subscribe()
        assert "private" not in str(error.value)
        token.assert_not_awaited()
        open_session.assert_not_awaited()
    finally:
        await stream.close()


async def test_close_during_old_session_cleanup_prevents_reconnect_wake(
    open_session: AsyncMock,
) -> None:
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()

    async def cleanup() -> None:
        cleanup_started.set()
        await release_cleanup.wait()

    prepare = AsyncMock()
    token = AsyncMock(return_value="token")
    stream = TendLiveStream(prepare, token)
    stream._session = MagicMock(ended=True, close=AsyncMock(side_effect=cleanup))
    subscribe = asyncio.create_task(stream._subscribe())
    await cleanup_started.wait()
    closing = asyncio.create_task(stream.close())
    await asyncio.sleep(0)
    assert stream._closed
    release_cleanup.set()
    with pytest.raises(TendStreamError, match="closed"):
        await asyncio.wait_for(subscribe, 1)
    await asyncio.wait_for(closing, 1)
    prepare.assert_not_awaited()
    token.assert_not_awaited()
    open_session.assert_not_awaited()


async def test_keypad_lifecycle_reports_session_measures_and_cancellation(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    from dataclasses import replace

    from custom_components.myq.keypad_state import KeypadState

    state = KeypadState()
    one_viewer = asyncio.Event()

    def observe(event: str, value: str | float | int | None) -> None:
        state.stream_event(event, value)
        if event == "consumers" and value == 1:
            one_viewer.set()

    live._on_diagnostic = observe
    open_session.return_value.media_path = "unknown"
    url = await live.source_url()
    assert replace(state).phase == "idle" and state.active_consumers == 0
    async with ClientSession() as client:
        first, second = await asyncio.gather(client.get(url), client.get(url))
        assert replace(state).phase == "connecting" and state.active_consumers == 2
        open_session.assert_awaited_once()
        live._on_frame(PFRAME)
        assert replace(state).first_frame_seconds is None
        open_session.return_value.media_path = "lan"
        live._on_frame(SPS + PPS + IDR)
        assert replace(state).session_active and replace(state).first_frame_seconds is not None
        assert replace(state).transport == "lan" and state.last_transport == "lan"
        one_viewer.clear()
        first.close()
        await asyncio.wait_for(one_viewer.wait(), 1)
        assert replace(state).active_consumers == 1 and state.session_active
        live._on_frame(b"")
        live._on_frame(b"")
        assert replace(state).session_errors == 1 and state.last_failure == "VideoEnded"
        assert replace(state).phase == "error" and not replace(state).session_active
        second.close()
    await live.close()


async def test_diagnostic_callback_failure_preserves_media_and_idle_cleanup(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    def fail(event: str, value: object) -> None:
        raise RuntimeError("synthetic diagnostic failure")

    closed = asyncio.Event()
    open_session.return_value.close.side_effect = closed.set
    live._on_diagnostic = fail
    open_session.return_value.media_path = "lan"
    with patch("custom_components.myq.tend_stream._IDLE_SECONDS", 0):
        async with ClientSession() as client:
            response = await client.get(await live.source_url())
            live._on_frame(SPS + PPS + IDR)
            assert await response.content.readexactly(len(SPS + PPS + IDR)) == SPS + PPS + IDR
            response.close()
        await asyncio.wait_for(closed.wait(), 1)
    open_session.return_value.close.assert_awaited_once()


async def test_lan_only_applies_to_every_new_session(open_session: AsyncMock) -> None:
    stream = TendLiveStream(
        AsyncMock(return_value=TendCameraTarget(opener_serial="door-1")),
        AsyncMock(return_value="token"),
        lan_only=True,
    )
    try:
        await stream._subscribe()
        assert open_session.await_args is not None
        assert open_session.await_args.kwargs == {
            "lan_only": True,
            "fallback_target_supplier": None,
        }
        open_session.return_value.ended = True
        await stream._subscribe()
        assert open_session.await_count == 2
        assert open_session.await_args.kwargs == {
            "lan_only": True,
            "fallback_target_supplier": None,
        }
    finally:
        await stream.close()


async def test_shared_session_passes_lazy_alias_lookup_without_calling_it(
    open_session: AsyncMock,
) -> None:
    fallback = AsyncMock(return_value=TendCameraTarget(destination="alias:mac1"))
    stream = TendLiveStream(
        AsyncMock(return_value=TendCameraTarget(opener_serial="door-1")),
        AsyncMock(return_value="token"),
        fallback_target_supplier=fallback,
    )
    try:
        await asyncio.gather(stream._subscribe(), stream._subscribe())
        open_session.assert_awaited_once()
        assert open_session.await_args is not None
        assert open_session.await_args.kwargs["fallback_target_supplier"] is fallback
        fallback.assert_not_awaited()
    finally:
        await stream.close()


async def test_recording_only_timeout_opens_fresh_session(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    previous = open_session.return_value
    with pytest.raises(TimeoutError):
        async with live.frames() as queue:
            async with asyncio.timeout(0.01):
                await queue.get()
    open_session.return_value = MagicMock(ended=False, close=AsyncMock())
    async with live.frames():
        assert open_session.await_count == 2
        previous.close.assert_awaited_once()


async def test_cancelled_recording_lease_preserves_shared_session(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    async with live.frames() as other:
        with pytest.raises(asyncio.CancelledError):
            async with live.frames():
                raise asyncio.CancelledError
        assert not open_session.return_value.ended
        assert other.empty()
        open_session.return_value.close.assert_not_awaited()


async def test_ha_playback_waits_for_wake_before_opening_http_source(
    live: TendLiveStream, open_session: AsyncMock
) -> None:
    from homeassistant.components.camera import Camera

    from custom_components.myq.camera import MyQCameraEntity
    from custom_components.myq.models import MyQCamera

    camera = MyQCamera("TC-0001-12345678", True, "vkp-camera")
    entity = MyQCameraEntity(MagicMock(cameras={camera.serial_number: camera}), camera)
    entity._live_stream = live
    url = await live.source_url()
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_prepare() -> TendCameraTarget:
        entered.set()
        await release.wait()
        return TendCameraTarget(destination="test:camera")

    live._target_supplier = slow_prepare
    with patch.object(Camera, "async_create_stream", new_callable=AsyncMock):
        playback = asyncio.create_task(entity.async_create_stream())
        await entered.wait()
        assert not playback.done()
        release.set()
        await playback
    async with ClientSession() as http, http.get(url) as response:
        assert response.status == 200
    open_session.assert_awaited_once()


@pytest.mark.parametrize(
    "failure_name", ["rate_limit", "authentication", "network", "wake_timeout"]
)
async def test_preparation_error_preserves_cooldown_and_category(
    live: TendLiveStream, failure_name: str
) -> None:
    from custom_components.myq.exceptions import (
        MyQAuthenticationError,
        MyQRateLimitError,
        MyQWakeTimeoutError,
    )

    failure, expected = {
        "rate_limit": (MyQRateLimitError(90), "retry after 90s"),
        "authentication": (MyQAuthenticationError("private"), "MyQAuthenticationError"),
        "network": (OSError("private"), "OSError"),
        "wake_timeout": (MyQWakeTimeoutError("private"), "MyQWakeTimeoutError"),
    }[failure_name]
    live._target_supplier = AsyncMock(side_effect=failure)
    with pytest.raises(TendStreamError, match=expected) as result:
        await live._subscribe()
    assert "private" not in str(result.value)
