"""Device isolation tests against the real provider with explicit MA boundary mocks."""

from __future__ import annotations

import asyncio
import importlib
import logging
import sys
import unittest
from dataclasses import asdict
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest
from aiohttp import WSMessage, WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from music_assistant_models.config_entries import PlayerConfig, ProviderConfig
from music_assistant_models.enums import (
    ContentType,
    CrossfadeMode,
    IdentifierType,
    MediaType,
    PlayerFeature,
    ProviderType,
    VolumeNormalizationMode,
)
from music_assistant_models.errors import AudioError, PlayerCommandFailed
from music_assistant_models.media_items import AudioFormat
from music_assistant_models.provider import ProviderManifest

from music_assistant.providers.mashin_stream.devices import DeviceBinding, DeviceRegistry
from music_assistant.providers.mashin_stream.models import (
    AudioHello,
    AudioProfileId,
    ClientCapabilities,
    Hello,
    OutputFormat,
    PlayerState,
    Welcome,
    encode_message,
    parse_model,
)
from music_assistant.providers.mashin_stream.wire import ProtocolViolation

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

    from music_assistant_models.player import PlayerMedia
    from music_assistant_models.queue_item import QueueItem

    from music_assistant.providers.mashin_stream.adapter import MAAdapter, PlaybackContext
    from music_assistant.providers.mashin_stream.player import MashinStreamPlayer
    from music_assistant.providers.mashin_stream.provider import (
        MashinStreamDevice,
        MashinStreamProvider,
    )
    from music_assistant.providers.mashin_stream.session import SendControl


class TestProvider(unittest.IsolatedAsyncioTestCase):
    """Keep actual devices, players and sessions while mocking MA controller calls."""

    async def asyncSetUp(self) -> None:
        """Require the real server imports rather than pretending missing dependencies work."""
        if sys.platform == "win32":
            self.skipTest("Complete MA runtime requires POSIX signals (SIGKILL)")
        try:
            module = importlib.import_module("music_assistant.providers.mashin_stream.provider")
        except ModuleNotFoundError as err:
            if err.name is None or err.name.startswith("music_assistant"):
                raise
            self.skipTest(f"Complete MA runtime required: missing {err.name}")
        self.mass = Mock()
        self.mass.create_task.side_effect = asyncio.ensure_future
        self.mass.players.register = AsyncMock()
        self.mass.players.unregister = AsyncMock()
        self.registered_protocols: dict[str, object] = {}

        def attach(protocol: MashinStreamPlayer) -> None:
            self.registered_protocols[protocol.protocol_id] = protocol
            protocol.set_player(
                Mock(player_id=f"player-{protocol.protocol_id}", state=Mock(group_members=[]))
            )

        self.mass.players.register.side_effect = attach
        self.mass.players.get_protocol.side_effect = self.registered_protocols.get
        self.mass.player_queues.stop = AsyncMock()
        self.mass.player_queues.queue_id_for.side_effect = lambda player_id: f"queue-{player_id}"
        del self.mass.config.get_raw_player_config_value
        self.disabled_players: set[str] = set()
        self.mass.config.get_protocol_record.return_value = None
        self.mass.config.get_base_protocol_config.side_effect = lambda protocol_id, provider: (
            PlayerConfig({}, provider, protocol_id)
        )
        self.mass.config.get_base_player_config.side_effect = lambda player_id, provider: (
            PlayerConfig({}, provider, player_id, enabled=player_id not in self.disabled_players)
        )
        self.provider = cast(
            "MashinStreamProvider",
            module.MashinStreamProvider(
                self.mass,
                ProviderManifest(ProviderType.PLAYER, "mashin_stream", "Mashin Stream", "Test", []),
                ProviderConfig({}, ProviderType.PLAYER, "mashin_stream", "mashin_stream_instance"),
            ),
        )
        self.provider.server_revision = "test"
        self.provider.unloading = False
        self.provider.max_sockets = 128
        self.provider.removers = []
        self.provider.sockets = set()
        self.provider.registry = DeviceRegistry(None, Mock(), self.provider._create_device)

    async def asyncTearDown(self) -> None:
        """Cancel real session workers even when an isolation assertion fails."""
        if hasattr(self, "provider"):
            await self.provider.unload()

    async def test_socket_quota_rejects_before_upgrade(self) -> None:
        """Connection slots are checked before accepting another WebSocket."""
        self.provider.max_sockets = 1
        socket = AsyncMock()
        socket.prepared = True
        self.provider.sockets.add(socket)
        with pytest.raises(web.HTTPTooManyRequests):
            await self.provider._route(
                make_mocked_request("GET", "/mashin-stream/v3/control"), audio=False
            )
        assert len(self.provider.sockets) == 1

    async def test_setup_uses_cached_build_revision_or_server_version(self) -> None:
        """Setup does not require the optional build-info helper on older server bases."""
        self.mass.version = "2.17.0"
        for build, expected in (({"revision": "abc123"}, "abc123"), (None, "2.17.0")):
            with self.subTest(build=build):
                self.mass.build_info = build
                with (
                    patch(
                        "music_assistant.providers.mashin_stream.provider.check_ffmpeg_version",
                        AsyncMock(),
                    ),
                    patch.object(self.provider, "get_setup_value", return_value=None),
                ):
                    await self.provider.handle_async_init()
                assert self.provider.server_revision == expected
        del self.mass.build_info
        with (
            patch(
                "music_assistant.providers.mashin_stream.provider.check_ffmpeg_version", AsyncMock()
            ),
            patch.object(self.provider, "get_setup_value", return_value=None),
        ):
            await self.provider.handle_async_init()
        assert self.provider.server_revision == "2.17.0"

    async def test_each_client_gets_its_own_player_and_device_info(self) -> None:
        """Shared provider ownership does not imply shared player or transport state."""
        first, second = await self._device("desktop"), await self._device("phone")
        assert first.player.player_id != second.player.player_id
        assert first.player.protocol_id != first.player.player_id
        assert first.player.queue_id != first.player.player_id
        assert first.player.provider_id == second.player.provider_id
        assert first.session is not second.session
        assert first.session.buffer is not second.session.buffer
        assert first.tasks is not second.tasks
        assert first.handshake_lock is not second.handshake_lock
        assert first.player.device_info.identifiers[IdentifierType.UNKNOWN] == "desktop"
        assert second.player.device_info.identifiers[IdentifierType.UNKNOWN] == "phone"
        assert PlayerFeature.SET_MEMBERS not in first.player.supported_features
        assert not first.player.can_group_with

    async def test_disabled_player_is_not_registered(self) -> None:
        """Reject a player disabled in storage before it is registered with MA."""
        binding = DeviceBinding("desktop", "Desktop")
        player_id = f"player-{binding.player_id}"
        self.mass.config.get_protocol_record.return_value = {"player_id": player_id}
        self.disabled_players.add(player_id)
        with pytest.raises(ProtocolViolation, match="Mashin player is disabled"):
            await self.provider._create_device(binding)
        self.mass.players.register.assert_not_awaited()

    async def test_legacy_queue_uses_attached_player_id(self) -> None:
        """MA 2.11.1 has no separate queue ID lookup."""
        del self.mass.player_queues.queue_id_for
        device = await self._device("desktop")
        assert device.player.queue_id == device.player.player_id
        assert device.player.queue_id != device.player.protocol_id
        await device._local_stop()
        self.mass.player_queues.stop.assert_awaited_once_with(device.player.player_id)

    async def test_unattached_protocol_is_not_accepted(self) -> None:
        """A successful register call is not enough to accept the handshake."""
        self.mass.players.register.side_effect = None
        with pytest.raises(ProtocolViolation, match="Mashin player was not attached"):
            await self.provider.registry.register("desktop", "Desktop")
        assert not self.provider.registry.devices
        self.mass.subscribe.assert_not_called()

    async def test_player_commands_target_only_their_own_session(self) -> None:
        """A player's command must not flow through a provider-global session."""
        first, second = await self._device("desktop"), await self._device("phone")
        with (
            patch.object(first.session, "control", AsyncMock()) as first_control,
            patch.object(second.session, "control", AsyncMock()) as second_control,
        ):
            await first.player.volume_set(30)
            first_control.assert_awaited_once_with("set_volume", 30)
            second_control.assert_not_awaited()
        second.player.connected(True)
        first.player.connected(False)
        assert second.player.available
        assert not first.player.available

    async def test_http_and_https_requests_need_no_token_or_proxy(self) -> None:
        """Transport security and forwarded headers do not gate LAN connections."""
        for secure in (False, True):
            with self.subTest(secure=secure):
                request = Mock(secure=secure, query_string="", headers={})
                self.provider.check_request(request)
        self.mass.webserver.auth.authenticate_with_token.assert_not_called()
        with pytest.raises(web.HTTPBadRequest):
            self.provider.check_request(Mock(query_string="token=secret"))
        self.provider.unloading = True
        with pytest.raises(web.HTTPServiceUnavailable):
            self.provider.check_request(Mock(query_string=""))

    async def test_token_free_websocket_control_and_audio_handshake(self) -> None:
        """Real WS upgrades bind Audio to Control without an Authorization header."""
        app = web.Application()
        app.router.add_get("/mashin-stream/v3/control", self.provider._control_route)
        app.router.add_get("/mashin-stream/v3/audio", self.provider._audio_route)
        capabilities = ClientCapabilities(list(AudioProfileId), [48000], [16], 2, True, True, True)
        async with (
            TestClient(TestServer(app)) as client,
            client.ws_connect("/mashin-stream/v3/control") as control,
        ):
            await control.send_json(
                {
                    "protocol_version": 3,
                    "type": "hello",
                    "message_id": str(uuid4()),
                    "connection_epoch": None,
                    "payload": asdict(
                        Hello(
                            "desktop",
                            "Desktop",
                            "0.1.0",
                            None,
                            capabilities,
                            AudioProfileId.FLAC,
                        )
                    ),
                }
            )
            response = await asyncio.wait_for(control.receive_json(), 1)
            assert response["type"] == "welcome"
            welcome = parse_model(Welcome, response["payload"])
            async with client.ws_connect("/mashin-stream/v3/audio") as audio:
                await audio.send_str(
                    encode_message(
                        "audio_hello",
                        str(uuid4()),
                        response["connection_epoch"],
                        AudioHello("desktop", welcome.audio_binding_id, 1, []),
                    )
                )
                ready = await asyncio.wait_for(audio.receive_json(), 1)
                assert ready["type"] == "audio_ready"
                assert self.provider.registry.devices["desktop"].session.buffer.ready

    async def test_rejected_resume_sends_error_before_welcome(self) -> None:
        """A rejected resume reaches the new socket without an old Control sender."""
        device = await self._device("desktop")
        app = web.Application()
        app.router.add_get("/mashin-stream/v3/control", self.provider._control_route)
        capabilities = ClientCapabilities(list(AudioProfileId), [48000], [16], 2, True, True, True)
        with patch.object(
            device.session,
            "connect",
            side_effect=ProtocolViolation("stale_playback", "Playback is no longer current"),
        ):
            async with (
                TestClient(TestServer(app)) as client,
                client.ws_connect("/mashin-stream/v3/control") as control,
            ):
                await control.send_json(
                    {
                        "protocol_version": 3,
                        "type": "hello",
                        "message_id": str(uuid4()),
                        "connection_epoch": None,
                        "payload": asdict(
                            Hello(
                                "desktop",
                                "Desktop",
                                "0.1.0",
                                None,
                                capabilities,
                                AudioProfileId.FLAC,
                            )
                        ),
                    }
                )
                response = await asyncio.wait_for(control.receive_json(), 1)
                assert response["type"] == "error"
                assert response["connection_epoch"] is None
                assert response["payload"]["error"]["code"] == "stale_playback"

    async def test_restart_reconciles_idle_state_with_available_player(self) -> None:
        """A new client process can stop stale MA playback before receiving welcome."""
        device = await self._device("desktop")
        device.player.connected(False)
        observed: list[bool] = []
        connect = device.session.connect

        async def reconcile(hello: Hello, send: SendControl, revision: str) -> Welcome:
            observed.append(device.player.available)
            await device._local_stop()
            return await connect(hello, send, revision)

        async def stop(queue_id: str) -> None:
            assert queue_id == device.player.queue_id
            assert device.player.available

        self.mass.player_queues.stop.side_effect = stop
        app = web.Application()
        app.router.add_get("/mashin-stream/v3/control", self.provider._control_route)
        with patch.object(device.session, "connect", side_effect=reconcile):
            async with (
                TestClient(TestServer(app)) as client,
                client.ws_connect("/mashin-stream/v3/control") as control,
            ):
                await control.send_json(
                    {
                        "protocol_version": 3,
                        "type": "hello",
                        "message_id": str(uuid4()),
                        "connection_epoch": None,
                        "payload": {
                            "device_id": "desktop",
                            "client_name": "Desktop",
                            "client_version": "0.1.0",
                            "resume_state": {
                                "current_stream_id": None,
                                "output_revision": 0,
                                "output_state": "idle",
                                "position_frame": 0,
                                "volume_percent": 100,
                                "is_muted": False,
                                "media_revision": 0,
                                "received_streams": [],
                            },
                            "capabilities": asdict(
                                ClientCapabilities(
                                    list(AudioProfileId), [48000], [16], 2, True, True, True
                                )
                            ),
                            "audio_profile": "flac",
                        },
                    }
                )
                response = await asyncio.wait_for(control.receive_json(), 1)
                assert response["type"] == "welcome"
                assert observed == [True]
                self.mass.player_queues.stop.assert_awaited_once_with(device.player.queue_id)

    async def test_fallback_uses_own_queue_without_user_scopes(self) -> None:
        """LAN recovery can seek its player while retaining the requested pause."""
        device = await self._device("desktop")
        device.control_socket = AsyncMock()
        device.control_request = make_mocked_request("GET", "/mashin-stream/v3/control")
        self.mass.player_queues.seek = AsyncMock()
        self.mass.player_queues.pause = AsyncMock()
        await device._fallback(42, True)
        self.mass.player_queues.seek.assert_awaited_once_with(device.player.queue_id, 42)
        self.mass.player_queues.pause.assert_awaited_once_with(device.player.queue_id)
        self.disabled_players.add(device.player.player_id)
        with pytest.raises(web.HTTPForbidden):
            await device._check_connection(device.control_request)

    async def test_stop_failure_still_closes_only_the_disabled_device(self) -> None:
        """A failing MA stop does not leave the disabled client's transports alive."""
        first, second = await self._device("desktop"), await self._device("phone")
        first.control_socket, first.audio_socket = AsyncMock(), AsyncMock()
        second.control_socket, second.audio_socket = AsyncMock(), AsyncMock()
        control, audio = first.control_socket, first.audio_socket
        self.mass.player_queues.stop.side_effect = RuntimeError("MA stop failed")
        with pytest.raises(RuntimeError, match="MA stop failed"):
            await first._disable()
        control.close.assert_awaited_once()
        audio.close.assert_awaited_once()
        second.control_socket.close.assert_not_awaited()
        second.audio_socket.close.assert_not_awaited()

    async def test_control_reconnect_does_not_wait_for_retired_sockets(self) -> None:
        """A silent old connection cannot delay the replacement welcome."""
        device = await self._device("desktop")
        old_control, old_audio, replacement = AsyncMock(), AsyncMock(), AsyncMock()
        release, welcomed, receive = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def close(**_kwargs: object) -> None:
            await release.wait()

        async def send(_data: str) -> None:
            welcomed.set()

        async def messages() -> AsyncGenerator[WSMessage]:
            await receive.wait()
            yield WSMessage(WSMsgType.CLOSE, 1000, "")

        old_control.close.side_effect = old_audio.close.side_effect = close
        replacement.send_str.side_effect = send
        replacement.__aiter__.side_effect = messages
        device.control_socket, device.audio_socket = old_control, old_audio
        capabilities = ClientCapabilities(list(AudioProfileId), [48000], [16], 2, True, True, True)
        hello = Hello("desktop", "Desktop", "0.1.0", None, capabilities, AudioProfileId.FLAC)
        with patch.object(device, "_check_connection", AsyncMock()):
            task = asyncio.ensure_future(device._control_route(Mock(), replacement, hello))
            try:
                await asyncio.wait_for(welcomed.wait(), 1)
                assert device.control_socket is replacement
                assert len(device.retired_sockets) == 2
                assert device.session.send_control is not None
            finally:
                release.set()
                receive.set()
                await asyncio.wait_for(task, 1)
        await asyncio.gather(*list(device.retired_sockets.values()))
        assert not device.retired_sockets

    async def test_audio_replacement_ready_precedes_old_socket_close(self) -> None:
        """Audio rebind can complete while the previous Audio close is blocked."""
        device = await self._device("desktop")
        capabilities = ClientCapabilities(list(AudioProfileId), [48000], [16], 2, True, True, True)
        welcome = await device.session.connect(
            Hello("desktop", "Desktop", "0.1.0", None, capabilities, AudioProfileId.FLAC),
            AsyncMock(),
            "test",
        )
        assert device.session.epoch is not None
        epoch = device.session.epoch
        previous, replacement = AsyncMock(), AsyncMock()
        release, ready, receive = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def close(**_kwargs: object) -> None:
            await release.wait()

        async def send(_data: str) -> None:
            ready.set()

        async def messages() -> AsyncGenerator[WSMessage]:
            await receive.wait()
            yield WSMessage(WSMsgType.CLOSE, 1000, "")

        previous.close.side_effect = close
        replacement.send_str.side_effect = send
        replacement.__aiter__.side_effect = messages
        device.audio_socket = previous
        with patch.object(device, "_check_connection", AsyncMock()):
            task = asyncio.ensure_future(
                device._audio_route(
                    Mock(),
                    replacement,
                    AudioHello("desktop", welcome.audio_binding_id, 1, []),
                    epoch,
                )
            )
            try:
                await asyncio.wait_for(ready.wait(), 1)
                assert device.audio_socket is replacement
                assert device.session.buffer.ready
                assert previous in device.retired_sockets
            finally:
                release.set()
                receive.set()
                await asyncio.wait_for(task, 1)

    async def test_retired_close_is_deduplicated_bounded_and_releases_transport(self) -> None:
        """A missing close reply cannot retain a socket admission slot forever."""
        device = await self._device("desktop")
        socket, request = AsyncMock(), Mock()
        self.provider.sockets.add(socket)
        blocked = asyncio.Event()
        timeout = asyncio.timeout

        async def close(**_kwargs: object) -> None:
            await blocked.wait()

        socket.close.side_effect = close
        with patch(
            "music_assistant.providers.mashin_stream.provider.asyncio.timeout", lambda _: timeout(0)
        ):
            device._retire_socket(socket, request)
            device._retire_socket(socket, request)
            assert len(device.retired_sockets) == 1
            await asyncio.gather(*list(device.retired_sockets.values()))
        socket.close.assert_awaited_once_with(drain=False)
        request.transport.close.assert_called_once_with()
        assert not device.retired_sockets
        assert socket not in self.provider.sockets

    async def test_old_ping_errors_cannot_disconnect_or_disable_replacement(self) -> None:
        """A superseded ping cannot mutate the replacement connection authority."""
        device = await self._device("desktop")
        for error in (ConnectionError(), web.HTTPForbidden()):
            with self.subTest(error=type(error).__name__):
                old, replacement = AsyncMock(), AsyncMock()
                device.control_socket = old

                async def fail(
                    _data: object,
                    target: web.WebSocketResponse = replacement,
                    failure: Exception = error,
                ) -> None:
                    device.control_socket = target
                    raise failure

                if isinstance(error, ConnectionError):
                    old.ping.side_effect = fail
                with (
                    patch(
                        "music_assistant.providers.mashin_stream.provider.asyncio.sleep",
                        AsyncMock(),
                    ),
                    patch.object(device, "_check_connection", AsyncMock(side_effect=fail)),
                    patch.object(device, "_disable", AsyncMock()) as disable,
                    patch.object(device.session, "control_lost", AsyncMock()) as lost,
                ):
                    await device._pings(Mock(), old, [], asyncio.Event())
                    disable.assert_not_awaited()
                    lost.assert_not_awaited()
                assert device.control_socket is replacement

    async def test_audio_epoch_is_rechecked_after_lock_wait(self) -> None:
        """A waiting Audio hello cannot bind after Control has replaced its epoch."""
        device = await self._device("desktop")
        capabilities = ClientCapabilities(list(AudioProfileId), [48000], [16], 2, True, True, True)
        welcome = await device.session.connect(
            Hello("desktop", "Desktop", "0.1.0", None, capabilities, AudioProfileId.FLAC),
            AsyncMock(),
            "test",
        )
        assert device.session.epoch is not None
        old_epoch = device.session.epoch
        socket = AsyncMock()
        authorized = asyncio.Event()

        async def authorize(_request: object) -> None:
            authorized.set()

        with (
            patch.object(device, "_check_connection", authorize),
            patch.object(device.session, "bind_audio", Mock()) as bind,
        ):
            await device.handshake_lock.acquire()
            task = asyncio.ensure_future(
                device._audio_route(
                    Mock(),
                    socket,
                    AudioHello("desktop", welcome.audio_binding_id, 1, []),
                    old_epoch,
                )
            )
            try:
                await authorized.wait()
                device.session.epoch = str(uuid4())
                device.handshake_lock.release()
                await task
            finally:
                if device.handshake_lock.locked():
                    device.handshake_lock.release()
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            bind.assert_not_called()
            socket.close.assert_awaited_once()
            assert device.audio_socket is None

    async def test_registration_failure_cleans_up_the_partial_device(self) -> None:
        """Aborting player registration cannot leave session workers or a player behind."""
        self.mass.players.register.side_effect = RuntimeError("Registration failed")
        binding = DeviceBinding("desktop", "Desktop")
        with pytest.raises(RuntimeError, match="Registration failed"):
            await self.provider.registry.register("desktop", "Desktop")
        self.mass.players.unregister.assert_awaited_once_with(binding.player_id)
        assert not self.provider.registry.devices
        assert self.provider.registry.bindings["desktop"] == binding

    async def test_provider_unload_cancels_all_device_workers(self) -> None:
        """Provider teardown stops all clients without leaving their workers running."""
        first, second = await self._device("desktop"), await self._device("phone")
        tasks = [*first.tasks, *second.tasks]
        assert tasks
        await self.provider.unload()
        assert all(task.done() for task in tasks)
        assert self.provider.registry.closed
        self.mass.players.unregister.assert_any_await(first.player.protocol_id)
        self.mass.players.unregister.assert_any_await(second.player.protocol_id)
        self.provider.registry.devices.clear()

    async def test_old_cleanup_cannot_unregister_replacement_player(self) -> None:
        """A reloaded provider's player must survive a previous cleanup task."""
        device = await self._device("desktop")
        self.registered_protocols[device.player.protocol_id] = object()
        await device.unload()
        self.mass.players.unregister.assert_not_awaited()

    async def test_slow_shutdown_retains_owned_cleanup_after_deadline(self) -> None:
        """Unload returns at its deadline without abandoning slow cleanup work."""
        device = await self._device("desktop")
        started, finish = asyncio.Event(), asyncio.Event()

        async def shutdown() -> None:
            started.set()
            await finish.wait()

        async def deadline(
            tasks: list[asyncio.Task[None]], **_kwargs: object
        ) -> tuple[set[asyncio.Task[None]], set[asyncio.Task[None]]]:
            await started.wait()
            return set(), set(tasks)

        with (
            patch.object(device.session, "shutdown", shutdown),
            patch("music_assistant.providers.mashin_stream.provider.asyncio.wait", deadline),
        ):
            try:
                await device.unload()
                assert device.session.closed
                assert not device.session.buffer.enabled
                assert device.cleanup_task is not None
                assert not device.cleanup_task.done()
            finally:
                finish.set()
                if device.cleanup_task is not None:
                    await asyncio.wait_for(device.cleanup_task, 1)
        self.mass.players.unregister.assert_awaited_once_with(device.player.protocol_id)

    async def test_missing_successor_is_refreshed_after_welcome_and_queue_updates(self) -> None:
        """A retained current item can recover a lost MA successor handover."""
        device = await self._device("desktop")
        context = SimpleNamespace(queue_id=device.player.player_id, item=Mock())
        device.session.current = Mock(context=context, ended=False, error=None)
        device.session.next = None
        device.session.pending = None
        device.session.send_control = AsyncMock()
        self.mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
            queue=SimpleNamespace(current_item=context.item)
        )
        with (
            patch.object(device.session.adapter, "valid", return_value=True),
            patch.object(device.session, "after_welcome", AsyncMock()),
        ):
            for output_state in ("playing", "buffering"):
                device.session.output_state = output_state
                self.mass.player_queues.update_next_item_on_player.reset_mock()
                await device._after_welcome()
                self.mass.player_queues.update_next_item_on_player.assert_called_once_with(
                    context.queue_id, force=True
                )
                self.mass.player_queues.update_next_item_on_player.reset_mock()
                await device._queue_changed()
                self.mass.player_queues.update_next_item_on_player.assert_not_called()
                device.successor_refresh_key = None
        device.session.current = None

    async def test_successor_reports_do_not_debounce_pending_handover(self) -> None:
        """Frequent state reports leave the scheduled MA successor handover intact."""
        device = await self._device("desktop")
        context = SimpleNamespace(queue_id=device.player.player_id, item=Mock())
        device.session.current = Mock(context=context, ended=False, error=None)
        device.session.send_control = AsyncMock()
        device.session.output_state = "buffering"
        self.mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
            queue=SimpleNamespace(current_item=context.item)
        )
        with patch.object(device.session.adapter, "valid", return_value=True):
            for _ in range(40):
                await device._queue_changed()
            self.mass.player_queues.update_next_item_on_player.assert_called_once_with(
                context.queue_id, force=True
            )
            device.successor_refresh_after = 0
            await device._queue_changed()
            assert self.mass.player_queues.update_next_item_on_player.call_count == 2
            device.session.epoch = "new-connection"
            await device._queue_changed()
            assert self.mass.player_queues.update_next_item_on_player.call_count == 3
        device.session.current = None

    async def test_successor_refresh_does_not_override_commands_or_stale_playback(self) -> None:
        """Only a connected, settled current queue item may request another handover."""
        device = await self._device("desktop")
        context = SimpleNamespace(queue_id=device.player.player_id, item=Mock())
        with patch.object(device.session.adapter, "valid", return_value=True):
            for condition in (
                "disconnected",
                "pending",
                "paused",
                "stale",
                "prepared",
                "preparing",
            ):
                with self.subTest(condition=condition):
                    device.successor_preparing = condition == "preparing"
                    device.session.current = Mock(context=context, ended=False, error=None)
                    device.session.next = Mock(context=context) if condition == "prepared" else None
                    device.session.pending = Mock() if condition == "pending" else None
                    device.session.send_control = (
                        None if condition == "disconnected" else AsyncMock()
                    )
                    device.session.output_state = "paused" if condition == "paused" else "buffering"
                    self.mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
                        queue=SimpleNamespace(
                            current_item=Mock() if condition == "stale" else context.item
                        )
                    )
                    self.mass.player_queues.update_next_item_on_player.reset_mock()
                    await device._queue_changed()
                    self.mass.player_queues.update_next_item_on_player.assert_not_called()
        device.session.current = device.session.next = device.session.pending = None

    async def test_confirmed_queue_end_stops_waiting_instead_of_refreshing(self) -> None:
        """A fully played final queue item is not left buffering indefinitely."""
        device = await self._device("desktop")
        context = SimpleNamespace(
            queue_id=device.player.player_id, queue_item_id="last-item", item=Mock()
        )
        device.session.current = Mock(context=context, ended=True, error=None)
        device.session.next = None
        device.session.send_control = AsyncMock()
        device.session.output_state = "buffering"
        self.mass.player_queues.queue_data_or_none.return_value = SimpleNamespace(
            queue=SimpleNamespace(current_item=context.item)
        )
        self.mass.player_queues.get_next_item.return_value = None
        with (
            patch.object(device.session.adapter, "valid", return_value=True),
            patch.object(device.session, "control", AsyncMock()) as stop,
        ):
            await device._queue_changed()
            stop.assert_awaited_once_with("stop")
            self.mass.player_queues.update_next_item_on_player.assert_not_called()
        device.session.current = None

    async def test_player_report_retries_successor_refresh_without_a_queue_change(self) -> None:
        """Repeated valid state reports recover a handover the core could not deliver."""
        device = await self._device("desktop")
        socket = Mock()
        device.control_socket = socket
        reports: asyncio.Queue[tuple[int, object]] = asyncio.Queue()
        report = PlayerState(1, "stream", 0, "buffering", 48000, 50, False, None)
        await reports.put((1, report))
        refreshed = asyncio.Event()

        async def refresh() -> None:
            refreshed.set()

        with (
            patch.object(device.session, "report", AsyncMock()) as accept,
            patch.object(device, "_queue_changed", side_effect=refresh) as retry,
        ):
            task = asyncio.create_task(device._reports(socket, reports))
            try:
                await asyncio.wait_for(refreshed.wait(), 1)
                accept.assert_awaited_once_with(report, received_order=1)
                retry.assert_awaited_once()
            finally:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                device.control_socket = None

    async def test_report_transport_failure_closes_only_its_control_epoch(self) -> None:
        """A failed report worker cannot strand reports or close a replacement connection."""
        device = await self._device("desktop")
        for replaced in (False, True):
            with self.subTest(replaced=replaced):
                socket = AsyncMock()
                device.control_socket = socket
                reports: asyncio.Queue[tuple[int, object]] = asyncio.Queue()
                await reports.put((1, object()))

                async def fail(
                    *_args: object, is_replaced: bool = replaced, **_kwargs: object
                ) -> None:
                    if is_replaced:
                        device.control_socket = AsyncMock()
                    raise ConnectionResetError("Cannot write to closing transport")

                with (
                    patch.object(device.session, "report", side_effect=fail),
                    patch.object(device, "_close_control", AsyncMock()) as close_control,
                    patch.object(device, "_close_audio", AsyncMock()) as close_audio,
                    patch.object(device, "_retire_socket") as retire,
                ):
                    await device._reports(socket, reports)
                    await asyncio.wait_for(reports.join(), 1)
                    if replaced:
                        close_control.assert_not_awaited()
                        close_audio.assert_not_awaited()
                    else:
                        close_control.assert_awaited_once()
                        close_audio.assert_awaited_once()
                    retire.assert_called_once_with(socket)
        device.control_socket = None

    async def test_capture_verbose_identifies_rejected_queue_context(self) -> None:
        """Rejected contexts log discriminating fields without exposing source URLs."""
        module = importlib.import_module("music_assistant.providers.mashin_stream.adapter")
        player = Mock(player_id="mashin_test", queue_id="mashin_test", is_grouped=False)
        player.logger = logging.getLogger("mashin.test.capture")
        adapter = module.MAAdapter(self.mass, player)
        media = Mock(source_id="mashin_test", queue_item_id="next_item", queue_session_id="session")
        self.mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
        for condition, expected in (
            ("details", "details_present=False"),
            ("session", "session_matches=False"),
            ("duration", "duration=0"),
            ("flow", "flow_mode=True"),
            ("missing_item", "item_present=False"),
        ):
            with self.subTest(condition=condition):
                data = SimpleNamespace(session_id="session", queue=SimpleNamespace(flow_mode=False))
                item = SimpleNamespace(
                    streamdetails=None if condition == "details" else Mock(),
                    media_type=MediaType.TRACK,
                    duration=0 if condition == "duration" else 300,
                    available=True,
                    extra_attributes={},
                    uri="https://example.invalid/private-audio?token=not-for-logs",
                )
                if condition == "session":
                    data.session_id = "other"
                if condition == "flow":
                    data.queue.flow_mode = True
                self.mass.player_queues.queue_data_or_none.return_value = data
                self.mass.player_queues.get_item.return_value = (
                    None if condition == "missing_item" else item
                )
                with (
                    patch.object(module, "overlay_active", return_value=False),
                    self.assertLogs(player.logger, level=5) as captured,
                    pytest.raises(
                        ProtocolViolation, match="Unsupported playback or stale MA context"
                    ),
                ):
                    adapter.capture(media)
                output = "\n".join(captured.output)
                assert expected in output
                assert "item=next_item" in output
                assert item.uri not in output
                assert "not-for-logs" not in output
        self.mass.streams.audio.get_stream_details.assert_not_called()
        self.mass.streams.audio.get_audio_buffer.assert_not_called()

    async def test_next_context_resolves_only_missing_details(self) -> None:
        """A newly enqueued successor gains details without starting PCM production."""
        for details_present in (False, True):
            with self.subTest(details_present=details_present):
                adapter, media, current = self._next_context(details_present=details_present)
                context = await adapter.capture_next(media, current)
                queues = self.mass.player_queues
                assert context.item is queues.get_next_item.return_value
                assert context.queue_item_id == "next_item"
                assert context.seek_seconds == 0
                if details_present:
                    queues.load_next_queue_item.assert_not_awaited()
                else:
                    queues.load_next_queue_item.assert_awaited_once_with(
                        "mashin_test", "current_item"
                    )
                self.mass.streams.audio.get_audio_buffer.assert_not_called()
                self.mass.streams.audio.get_queue_item_stream.assert_not_called()

    async def test_next_context_rejects_changed_session_during_resolution(self) -> None:
        """Resolved details from an earlier queue session cannot authorize B."""
        adapter, media, current = self._next_context()
        queues = self.mass.player_queues

        async def resolve(_queue_id: str, _current_item_id: str) -> QueueItem:
            queues.queue_data_or_none.return_value.session_id = "replacement"
            return cast("QueueItem", queues.get_next_item.return_value)

        queues.load_next_queue_item.side_effect = resolve
        with pytest.raises(ProtocolViolation, match="MA successor changed"):
            await adapter.capture_next(media, current)

    async def test_next_context_rejects_changed_successor_during_resolution(self) -> None:
        """A queue edit during details loading invalidates the original successor."""
        adapter, media, current = self._next_context()
        queues = self.mass.player_queues

        async def resolve(_queue_id: str, _current_item_id: str) -> QueueItem:
            requested = queues.get_next_item.return_value
            queues.get_next_item.return_value = Mock(queue_item_id="replacement")
            return cast("QueueItem", requested)

        queues.load_next_queue_item.side_effect = resolve
        with pytest.raises(ProtocolViolation, match="MA successor changed"):
            await adapter.capture_next(media, current)

    async def test_next_context_rejects_substituted_or_unauthorized_successor(self) -> None:
        """Skipped items never silently reuse the requested B identity."""
        adapter, media, current = self._next_context()
        queues = self.mass.player_queues
        queues.load_next_queue_item.return_value = Mock(queue_item_id="different_item")
        queues.load_next_queue_item.side_effect = None
        with pytest.raises(ProtocolViolation, match="MA selected a different successor"):
            await adapter.capture_next(media, current)
        queues.load_next_queue_item.reset_mock()
        media.queue_item_id = "unauthorized_item"
        with pytest.raises(ProtocolViolation, match="Not the authorized MA successor"):
            await adapter.capture_next(media, current)
        queues.load_next_queue_item.assert_not_awaited()

    async def test_enqueue_rejects_playback_change_during_details_resolution(self) -> None:
        """A reset or stream replacement cannot send prepare_next after an await."""
        device = await self._device("desktop")
        session = device.session
        for mutation in ("current", "generation"):
            with self.subTest(mutation=mutation):

                async def resolve(
                    _media: PlayerMedia, _current: PlaybackContext, *, change: str = mutation
                ) -> PlaybackContext:
                    if change == "current":
                        session.current = None
                    else:
                        session.generation += 1
                    return cast("PlaybackContext", Mock())

                with (
                    patch.object(session, "current", Mock()),
                    patch.object(session.adapter, "capture_next", AsyncMock(side_effect=resolve)),
                    patch.object(session, "prepare", AsyncMock()) as prepare,
                    pytest.raises(PlayerCommandFailed, match="Playback changed"),
                ):
                    await device.player.enqueue_next_media(Mock())
                prepare.assert_not_awaited()

    async def test_pcm_source_uses_provider_pacing_without_repair_burst(self) -> None:
        """FFmpeg uses the Mashin budget and never grants a new repair burst."""
        module = importlib.import_module("music_assistant.providers.mashin_stream.adapter")
        adapter = Mock()
        adapter.valid.return_value = True
        pcm = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=48000, channels=2)
        context = module.PlaybackContext(
            media=Mock(),
            queue_id="mashin_test",
            queue_item_id="item",
            session_id="session",
            seek_seconds=0,
            item=SimpleNamespace(
                streamdetails=SimpleNamespace(
                    audio_format=pcm,
                    volume_normalization_mode=VolumeNormalizationMode.DISABLED,
                    fade_in=False,
                    is_realtime=False,
                )
            ),
            source_identity=("same", "item", "pcm", 48000, 32, 2, "uri", "", 300),
        )
        adapter.source_identity.return_value = context.source_identity
        audio = adapter.mass.streams.audio
        audio.select_pcm_format = AsyncMock(return_value=pcm)
        audio.get_audio_buffer = AsyncMock(return_value=Mock(cancelled=False))
        audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=[])
        output = OutputFormat(AudioProfileId.FLAC, "flac", "flac", 48000, 16, 2, None, False)
        for realtime, repair, expected in (
            (False, False, ["-readrate", "1.2", "-readrate_initial_burst", "120"]),
            (False, True, ["-readrate", "1.2"]),
            (True, False, ["-readrate", "1.01", "-readrate_initial_burst", "3"]),
            (True, True, ["-readrate", "1.01"]),
        ):
            with self.subTest(realtime=realtime, repair=repair):
                context.item.streamdetails.is_realtime = realtime
                process = Mock(start=AsyncMock(), close=AsyncMock())
                source = module.PCMSource(adapter, context, output)
                with patch.object(module, "FFMpeg", return_value=process) as ffmpeg:
                    try:
                        await source.open(repair=repair)
                        assert ffmpeg.call_args.kwargs["extra_input_args"] == expected
                    finally:
                        await source.close()

    async def test_repair_keeps_ma_processing_without_dsp_precheck(self) -> None:
        """DSP, normalization, fade and conversion cannot preempt the PCM match."""
        module = importlib.import_module("music_assistant.providers.mashin_stream.adapter")
        adapter = Mock()
        adapter.valid.return_value = True
        context = cast(
            "PlaybackContext",
            module.PlaybackContext(
                media=Mock(),
                item=SimpleNamespace(
                    streamdetails=SimpleNamespace(
                        audio_format=AudioFormat(
                            content_type=ContentType.PCM_F32LE, sample_rate=44100, channels=1
                        ),
                        volume_normalization_mode=VolumeNormalizationMode.DYNAMIC,
                        fade_in=True,
                        is_realtime=False,
                    )
                ),
                queue_id="mashin_test",
                session_id="session",
                queue_item_id="item",
                seek_seconds=10,
                source_identity=("same", "item", "pcm", 48000, 32, 2, "uri", "", 300),
            ),
        )
        adapter.source_identity.return_value = context.source_identity
        audio = adapter.mass.streams.audio
        pcm = AudioFormat(content_type=ContentType.PCM_F32LE, sample_rate=44100, channels=1)
        audio.select_pcm_format = AsyncMock(return_value=pcm)
        audio.get_audio_buffer = AsyncMock(return_value=Mock(cancelled=False))
        audio.get_player_output_plan.return_value = SimpleNamespace(filter_params=["volume=2dB"])
        process = Mock()
        process.start = AsyncMock()
        process.read = AsyncMock(return_value=bytes(8))
        process.close = AsyncMock()
        source = module.PCMSource(
            cast("MAAdapter", adapter),
            context,
            OutputFormat(
                profile_id=AudioProfileId.FLAC,
                container="flac",
                codec="flac",
                sample_rate_hz=48000,
                bit_depth=16,
                channels=2,
                target_bitrate_bps=None,
                uses_vbr=False,
            ),
        )
        with patch.object(module, "FFMpeg", return_value=process) as ffmpeg:
            try:
                await source.open(seek_seconds=5, repair=True)
                assert await source.read(8) == bytes(8)
                assert ffmpeg.call_args.kwargs["filter_params"] == ["volume=2dB"]
                assert ffmpeg.call_args.kwargs["input_format"] == pcm
                assert ffmpeg.call_args.kwargs["output_format"].sample_rate == 48000
                assert ffmpeg.call_args.kwargs["output_format"].channels == 2
                adapter.player.logger.info.assert_called_once_with(
                    "PCM repair processing snapshot for player %s: active PCM-altering processing; output_filters=%s normalization=%s fade_in=%s resampling=%s channel_conversion=%s; best-effort matching may fail",
                    adapter.player.player_id,
                    1,
                    VolumeNormalizationMode.DYNAMIC,
                    True,
                    True,
                    True,
                )
                audio.get_audio_buffer.assert_awaited_once_with(
                    context.item,
                    seek_position_ms=5000,
                    reason="mashin_stream_recovery",
                    allow_provider_match=False,
                )
                assert "volume=2dB" not in str(adapter.player.logger.mock_calls)
                adapter.player.logger.info.reset_mock()
                details = context.item.streamdetails
                assert details is not None
                details.fade_in = False
                details.volume_normalization_mode = VolumeNormalizationMode.DISABLED
                details.audio_format = AudioFormat(
                    content_type=ContentType.PCM_F32LE,
                    sample_rate=48000,
                    channels=2,
                )
                audio.select_pcm_format.return_value = details.audio_format
                audio.get_player_output_plan.return_value.filter_params = []
                await source.close()
                await source.open(seek_seconds=5, repair=True)
                adapter.player.logger.info.assert_not_called()
                await source.close()
                adapter.source_identity.return_value = (
                    "reselected",
                    "item",
                    "pcm",
                    48000,
                    32,
                    2,
                    "uri",
                    "",
                    300,
                )
                await source.open()
                assert source.context.source_identity == adapter.source_identity.return_value
                assert context.source_identity[0] == "same"
                await source.close()
                adapter.source_identity.return_value = ("unexpected",)
                with pytest.raises(ValueError, match="source identity changed"):
                    await source.open(repair=True)
            finally:
                await source.close()

    async def test_ma_buffer_release_is_source_loss_not_eof(self) -> None:
        """MA cleanup before or during a read cannot masquerade as normal EOF."""
        module = importlib.import_module("music_assistant.providers.mashin_stream.adapter")
        source = module.PCMSource(Mock(), Mock(), Mock())
        process = Mock()
        process.read = AsyncMock(return_value=bytes(8))
        source.process = process
        buffer = Mock(cancelled=True)
        source.owned_buffer = buffer
        with pytest.raises(AudioError, match="MA PCM buffer was released"):
            await source.read(8)
        process.read.assert_not_awaited()
        buffer.cancelled = False
        assert await source.read(8) == bytes(8)

        async def cancelled_read(_size: int) -> bytes:
            buffer.cancelled = True
            return b""

        process.read.side_effect = cancelled_read
        with pytest.raises(AudioError, match="released during read"):
            await source.read(8)

    async def test_completed_ma_buffer_remains_readable_and_ends_normally(self) -> None:
        """A closed upstream producer does not invalidate its healthy buffered PCM."""
        module = importlib.import_module("music_assistant.providers.mashin_stream.adapter")
        source = module.PCMSource(Mock(), Mock(), Mock())
        source.owned_buffer = Mock(cancelled=False, is_buffering=False, eof=True)
        process = Mock(returncode=0, stdin_feeder_exception=None)
        process.read = AsyncMock(side_effect=[bytes(8), b""])
        process.wait_with_timeout = AsyncMock()
        source.process = process
        assert await source.read(8) == bytes(8)
        assert await source.read(8) == b""
        process.wait_with_timeout.assert_awaited_once_with(5)

    def _next_context(
        self, *, details_present: bool = False
    ) -> tuple[MAAdapter, PlayerMedia, PlaybackContext]:
        module = importlib.import_module("music_assistant.providers.mashin_stream.adapter")
        player = Mock(player_id="mashin_test", queue_id="mashin_test", is_grouped=False)
        adapter = module.MAAdapter(self.mass, player)
        media = Mock(source_id="mashin_test", queue_item_id="next_item", queue_session_id="session")
        current = module.PlaybackContext(
            Mock(),
            "mashin_test",
            "current_item",
            "session",
            0,
            Mock(available=True),
            ("test", "current", "pcm", 48000, 32, 2, "", "", 300),
        )
        details = SimpleNamespace(
            seek_position=0,
            provider="test",
            item_id="next",
            audio_format=AudioFormat(
                content_type=ContentType.PCM_F32LE, sample_rate=48000, channels=2
            ),
        )
        item = Mock(
            queue_item_id="next_item",
            streamdetails=details if details_present else None,
            media_type=MediaType.TRACK,
            duration=201,
            available=True,
            extra_attributes={},
            media_item=None,
        )
        queues = self.mass.player_queues
        queues.queue_data_or_none.return_value = SimpleNamespace(
            session_id="session", queue=SimpleNamespace(flow_mode=False)
        )
        queues.get_item.side_effect = lambda _queue_id, item_id: (
            current.item if item_id == "current_item" else item
        )
        queues.get_next_item.return_value = item

        async def resolve(_queue_id: str, _current_item_id: str) -> QueueItem:
            item.streamdetails = details
            return cast("QueueItem", item)

        queues.load_next_queue_item = AsyncMock(side_effect=resolve)
        self.mass.streams.get_crossfade_mode.return_value = CrossfadeMode.DISABLED
        self.enterContext(patch.object(module, "overlay_active", return_value=False))
        return cast("MAAdapter", adapter), cast("PlayerMedia", media), current

    async def _device(self, device_id: str) -> MashinStreamDevice:
        device = await self.provider.registry.register(device_id, device_id)
        update = patch.object(device.player, "update_state", Mock())
        update.start()
        self.addCleanup(update.stop)
        return device
